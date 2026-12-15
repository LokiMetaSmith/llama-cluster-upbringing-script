#!/usr/bin/env python3
"""Unified distribution manifest — the single source of truth for model identity.

Every model / distribution unit is described by ONE Consul KV record that
carries every channel needed to fetch it, so the internal IPFS network and the
external BitTorrent swarm can serve the same bytes interchangeably:

    models/unified/<repo_slug>/<filename>  ->  JSON {
        "name",            # human/model name (filename or repo slug)
        "repo",            # Hugging Face repo id ("" when not HF-backed)
        "category",        # llm | vllm | stt | tts | vision | embedding | ...
        "ipfs_cid",        # IPFS CID (file CID, or directory CID for a tree)
        "ipfs_rel_path",   # path within the IPFS directory tree ("" = whole CID)
        "bt_infohash",     # BitTorrent v1 infohash (40-hex) — hybrid torrents
        "bt_v2_infohash",  # BitTorrent v2 infohash (64-hex)
        "magnet",          # magnet URI (xt=urn:btih + dn + tr + ws)
        "sha256",          # content sha256 (hex) when known
        "web_seeds",       # [url, ...] BEP 19 web seeds (IPFS gateway base URL)
        "files",           # [{"path","sha256","size"}, ...] for multi-file units
        "updated"          # unix ts of the last write
    }

``unified_download.py`` and ``unified_fs_agent.py`` resolve
``{ipfs_cid, bt_infohash, magnet}`` from this record so a model can be streamed
via IPFS (internal cluster) or BitTorrent (swarm) with equal ease.

Design constraints (see AGENTS.md):
  * Zero TLS bypasses. Every Consul connection is verified against the cluster
    CA (``/etc/consul.d/ca.pem``). Verification is never disabled and no
    unverified-context helper is used, anywhere in this module.
  * Stdlib only. This module must import cleanly under the pipecatapp venv, the
    system python, and the pirateface uv-tool env alike (no third-party deps).
  * The seeder job stays credential-free: it *builds* records but never writes
    to Consul. The Consul write happens in a credentialed step (this module's
    CLI, invoked by Ansible with the management token + client certs).
  * Writes are additive merges: seed_models contributes ``ipfs_cid``, the
    torrent step contributes ``bt_infohash``/``magnet``/``web_seeds``, and the
    fields converge into a single record without clobbering each other.
  * Keys are ``<repo_slug>/<filename>`` so two repos sharing a filename
    (``config.json``, ``mmproj-*.gguf``, sharded ``.safetensors``) never
    clobber one another's record.
  * The CA path and Consul endpoint are fixed constants (never env overrides
    or the system trust store); the writer token is scoped to
    ``models/unified/*`` (+ ``models/ipfs/*`` for legacy reads).
"""

import argparse
import json
import os
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request

# ---------------------------------------------------------------------------
# Constants / defaults
# ---------------------------------------------------------------------------

CONSUL_PREFIX = "models/unified"
# Pinned constants, not env-overridable: the writer must trust the internal CA
# bundle explicitly (BEST_PRACTICES.md §4) and talk only to the local agent on
# loopback. An attacker-controllable CONSUL_CA_PATH / CONSUL_ADDR must never be
# able to redirect certificate verification or the endpoint.
DEFAULT_CONSUL_ADDR = "https://127.0.0.1:8501"
DEFAULT_CA_PATH = "/etc/consul.d/ca.pem"
DEFAULT_TOKEN_PATH = "/etc/consul.d/management_token"

# Record fields, in canonical order. Anything outside this set is ignored on
# merge so stray keys cannot creep into the source of truth.
RECORD_FIELDS = (
    "name", "repo", "category",
    "ipfs_cid", "ipfs_rel_path",
    "bt_infohash", "bt_v2_infohash", "magnet",
    "sha256", "web_seeds", "files",
)


class ManifestError(RuntimeError):
    """Raised for unrecoverable manifest operations (e.g. missing CA)."""


# ---------------------------------------------------------------------------
# Key / record helpers
# ---------------------------------------------------------------------------

def sanitize(name):
    """Turn a repo id or filename into a Consul-safe key segment.

    ``jc-builds/Qwen3.5-9B-Q4_K_M-GGUF`` -> ``jc-builds_Qwen3.5-9B-Q4_K_M-GGUF``
    Mirrors the pirateface role's repo-sanitizing rule so the two namespaces
    line up.
    """
    return re.sub(r"[^A-Za-z0-9._-]", "_", (name or "").strip().strip("/"))


# Matches an HF resolve/raw URL and captures the ``<org>/<repo>`` namespace.
_HF_REPO_RE = re.compile(
    r"^https?://(?:[^/]*\.)?(?:huggingface\.co|hf\.co)/([^/]+/[^/]+)",
    re.IGNORECASE)


def derive_repo(repo_id=None, source_url=None):
    """Derive the unified-manifest repo namespace for a model.

    Hub-based models carry an explicit ``repo_id``; URL-based models carry an
    HF resolve/raw URL from which ``<org>/<repo>`` is extracted. Non-HF URLs
    fall back to the URL itself (``sanitize`` turns it into a stable key
    segment downstream). Returns "" when neither is available.
    """
    if repo_id and repo_id.strip():
        return repo_id.strip()
    url = (source_url or "").strip()
    if url:
        match = _HF_REPO_RE.match(url)
        if match:
            return match.group(1)
        return url
    return ""


def build_magnet(infohash, name=None, trackers=None, web_seeds=None):
    """Construct a magnet URI from a v1 infohash plus optional parts.

    Uses ``xt=urn:btih`` (v1) which every client understands; ``dn``, repeated
    ``tr`` (trackers) and repeated ``ws`` (BEP 19 web seeds) are appended when
    provided. Returns "" for an empty infohash.
    """
    if not infohash:
        return ""
    parts = ["xt=urn:btih:%s" % infohash.strip().lower()]
    if name:
        parts.append("dn=%s" % urllib.parse.quote(name))
    for tracker in (trackers or []):
        parts.append("tr=%s" % urllib.parse.quote(tracker, safe=""))
    for seed in (web_seeds or []):
        parts.append("ws=%s" % urllib.parse.quote(seed, safe=""))
    return "magnet:?" + "&".join(parts)


def build_record(name=None, repo=None, category=None, ipfs_cid=None,
                 ipfs_rel_path=None, bt_infohash=None, bt_v2_infohash=None,
                 magnet=None, sha256=None, web_seeds=None, files=None):
    """Assemble a canonical unified-manifest record (fresh, no merge).

    ``magnet`` is derived from ``bt_infohash`` + name/trackers/web_seeds when
    not supplied explicitly.
    """
    if magnet is None and bt_infohash:
        magnet = build_magnet(bt_infohash, name=name or repo, web_seeds=web_seeds)
    record = {
        "name": name or repo or "",
        "repo": repo or "",
        "category": category or "",
        "ipfs_cid": ipfs_cid or "",
        "ipfs_rel_path": ipfs_rel_path or "",
        "bt_infohash": bt_infohash or "",
        "bt_v2_infohash": bt_v2_infohash or "",
        "magnet": magnet or "",
        "sha256": sha256 or "",
        "web_seeds": list(web_seeds or []),
        "files": list(files or []),
    }
    return record


# ---------------------------------------------------------------------------
# Consul I/O (CA-verified, stdlib only)
# ---------------------------------------------------------------------------

def _load_token(token_path=DEFAULT_TOKEN_PATH):
    """Read the Consul management token; "" when the file is absent."""
    try:
        with open(token_path, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def _ssl_context(ca_path=DEFAULT_CA_PATH):
    """Build an SSL context verified against the cluster CA.

    Never disables verification. Raises :class:`ManifestError` when the CA is
    missing so a write can never silently fall back to an unverified channel.
    """
    if not os.path.exists(ca_path):
        raise ManifestError(
            "Consul CA not found at %s; refusing unverified connection." % ca_path)
    return ssl.create_default_context(cafile=ca_path)


def _request(key, method="GET", value=None, addr=DEFAULT_CONSUL_ADDR,
             ca_path=DEFAULT_CA_PATH, token_path=DEFAULT_TOKEN_PATH, timeout=10):
    """Low-level Consul KV request. Returns (status, body_text)."""
    url = "%s/v1/kv/%s" % (addr.rstrip("/"), key.lstrip("/"))
    data = value.encode("utf-8") if value is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    token = _load_token(token_path)
    if token:
        req.add_header("X-Consul-Token", token)
    ctx = _ssl_context(ca_path)
    with urllib.request.urlopen(req, context=ctx, timeout=timeout) as response:
        return response.status, response.read().decode("utf-8")


def consul_get(key, **kwargs):
    """Read a raw Consul KV value. Returns None when absent or unreachable."""
    try:
        status, body = _request(key, method="GET", **kwargs)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        print("Consul GET %s failed: HTTP %s" % (key, exc.code), file=sys.stderr)
        return None
    except ManifestError:
        raise
    except Exception as exc:  # noqa: BLE001 - read path degrades gracefully
        print("Consul GET %s failed: %s" % (key, exc), file=sys.stderr)
        return None
    if status != 200 or not body.strip():
        return None
    return body


def consul_put(key, value, **kwargs):
    """Write a raw Consul KV value. Raises on failure (writes never skip)."""
    status, _body = _request(key, method="PUT", value=value, **kwargs)
    if status != 200:
        raise ManifestError("Consul PUT %s returned HTTP %s" % (key, status))
    return True


# ---------------------------------------------------------------------------
# Manifest read / write / resolve
# ---------------------------------------------------------------------------

def manifest_key(repo, filename=None, prefix=CONSUL_PREFIX):
    """Build the Consul key for a model record.

    File-level records are keyed ``<repo_slug>/<filename>`` so two repos that
    share a filename (``config.json``, ``mmproj-*.gguf``, sharded
    ``.safetensors``) never collide in ``models/unified/*``. Omit ``filename``
    for a repo-level record.
    """
    parts = [prefix.rstrip("/"), sanitize(repo)]
    if filename:
        parts.append(sanitize(filename))
    return "/".join(parts)


def read_manifest(repo, filename=None, prefix=CONSUL_PREFIX, **kwargs):
    """Read + parse the unified record for a model.

    Returns the record dict, or None when absent/unparseable.
    """
    raw = consul_get(manifest_key(repo, filename, prefix), **kwargs)
    if raw is None:
        return None
    try:
        record = json.loads(raw)
    except json.JSONDecodeError as exc:
        print("Manifest %s is not valid JSON: %s" % (repo, exc), file=sys.stderr)
        return None
    return record if isinstance(record, dict) else None


def write_manifest(repo, filename=None, updates=None, prefix=CONSUL_PREFIX, **kwargs):
    """Merge ``updates`` into the existing record for a model and write it.

    Only non-None update values are applied, so independent producers
    (IPFS pin step vs torrent step) can each contribute their fields without
    clobbering one another. Returns the merged record.
    """
    updates = updates or {}
    record = read_manifest(repo, filename, prefix, **kwargs) or {}
    for field, value in updates.items():
        if field in RECORD_FIELDS and value is not None:
            record[field] = value
    # Preserve identity fields even when merging into an empty record.
    record.setdefault("name", "")
    record.setdefault("repo", repo or "")
    record.setdefault("category", "")
    record["updated"] = int(time.time())
    # Normalise to the canonical field set + order.
    ordered = {field: record.get(field, "" if field not in ("web_seeds", "files") else [])
               for field in RECORD_FIELDS}
    ordered["updated"] = record["updated"]
    consul_put(manifest_key(repo, filename, prefix),
               json.dumps(ordered, sort_keys=True), **kwargs)
    return ordered


def resolve(repo, filename=None, prefix=CONSUL_PREFIX, **kwargs):
    """Resolve the fetch channels for a model from the unified manifest.

    Returns ``{ipfs_cid, bt_infohash, bt_v2_infohash, magnet, web_seeds}`` or
    None when no record exists. This is the shape both unified_download.py and
    unified_fs_agent.py consume.
    """
    record = read_manifest(repo, filename, prefix, **kwargs)
    if not record:
        return None
    return {
        "ipfs_cid": record.get("ipfs_cid") or None,
        "bt_infohash": record.get("bt_infohash") or None,
        "bt_v2_infohash": record.get("bt_v2_infohash") or None,
        "magnet": record.get("magnet") or None,
        "web_seeds": record.get("web_seeds") or [],
        "record": record,
    }


# ---------------------------------------------------------------------------
# CLI (credentialed operations; the seeder never calls these)
# ---------------------------------------------------------------------------

def _cli_build(args):
    record = build_record(
        name=args.name, repo=args.repo, category=args.category,
        ipfs_cid=args.ipfs_cid, ipfs_rel_path=args.ipfs_rel_path,
        bt_infohash=args.bt_infohash, bt_v2_infohash=args.bt_v2_infohash,
        magnet=args.magnet, sha256=args.sha256,
        web_seeds=args.web_seed or [], files=args.files_json,
    )
    json.dump(record, sys.stdout, sort_keys=True)
    return 0


def _cli_put(args):
    updates = json.loads(args.updates) if args.updates else {}
    if not isinstance(updates, dict):
        print("--updates must be a JSON object", file=sys.stderr)
        return 2
    record = write_manifest(args.repo, args.filename, updates, prefix=args.prefix)
    json.dump(record, sys.stdout, sort_keys=True)
    return 0


def _cli_get(args):
    record = read_manifest(args.repo, args.filename, prefix=args.prefix)
    if record is None:
        return 1
    json.dump(record, sys.stdout, sort_keys=True)
    return 0


def _cli_resolve(args):
    resolved = resolve(args.repo, args.filename, prefix=args.prefix)
    if resolved is None:
        return 1
    json.dump(resolved, sys.stdout, sort_keys=True)
    return 0


def _cli_pin(args):
    repo = derive_repo(repo_id=args.repo_id, source_url=args.source_url)
    if not repo:
        print("pin requires --repo-id or --source-url", file=sys.stderr)
        return 2
    updates = {"ipfs_cid": args.cid, "repo": repo}
    if args.category:
        updates["category"] = args.category
    if args.ipfs_rel_path:
        updates["ipfs_rel_path"] = args.ipfs_rel_path
    record = write_manifest(repo, args.filename, updates, prefix=args.prefix)
    json.dump(record, sys.stdout, sort_keys=True)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Unified distribution manifest (single source of truth "
                    "for {ipfs_cid, bt_infohash, magnet}).")
    parser.add_argument("--prefix", default=CONSUL_PREFIX,
                        help="Consul KV namespace (default: %(default)s)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build", help="build a record and print it (no write)")
    p_build.add_argument("--name")
    p_build.add_argument("--repo")
    p_build.add_argument("--category")
    p_build.add_argument("--ipfs-cid", dest="ipfs_cid")
    p_build.add_argument("--ipfs-rel-path", dest="ipfs_rel_path")
    p_build.add_argument("--bt-infohash", dest="bt_infohash")
    p_build.add_argument("--bt-v2-infohash", dest="bt_v2_infohash")
    p_build.add_argument("--magnet")
    p_build.add_argument("--sha256")
    p_build.add_argument("--web-seed", dest="web_seed", action="append")
    p_build.add_argument("--files-json", dest="files_json",
                         help="JSON array of {path,sha256,size} file objects")
    p_build.set_defaults(func=_cli_build)

    p_put = sub.add_parser("put", help="merge updates into a record and write it")
    p_put.add_argument("repo", help="HF repo id (the record's namespace)")
    p_put.add_argument("filename", nargs="?", default=None,
                       help="filename for a file-level record (omit for repo-level)")
    p_put.add_argument("--updates", help="JSON object of field updates")
    p_put.set_defaults(func=_cli_put)

    p_get = sub.add_parser("get", help="read a record")
    p_get.add_argument("repo")
    p_get.add_argument("filename", nargs="?", default=None)
    p_get.set_defaults(func=_cli_get)

    p_resolve = sub.add_parser("resolve", help="resolve fetch channels for a model")
    p_resolve.add_argument("repo")
    p_resolve.add_argument("filename", nargs="?", default=None)
    p_resolve.set_defaults(func=_cli_resolve)

    p_pin = sub.add_parser(
        "pin",
        help="record an IPFS pin (derives the repo from --repo-id or --source-url)")
    p_pin.add_argument("--repo-id", dest="repo_id",
                       help="HF repo id for Hub-based models")
    p_pin.add_argument("--source-url", dest="source_url",
                       help="HF resolve/raw URL for URL-based models")
    p_pin.add_argument("--filename", required=True,
                       help="filename (URL-based) or repo dir name (Hub-based)")
    p_pin.add_argument("--cid", required=True, help="IPFS CID to record")
    p_pin.add_argument("--category", help="model category (llm, vllm, stt, ...)")
    p_pin.add_argument("--ipfs-rel-path", dest="ipfs_rel_path",
                       help="path within an IPFS directory tree (usually empty)")
    p_pin.set_defaults(func=_cli_pin)

    args = parser.parse_args(argv)
    if getattr(args, "files_json", None):
        try:
            args.files_json = json.loads(args.files_json)
        except json.JSONDecodeError as exc:
            print("--files-json is not valid JSON: %s" % exc, file=sys.stderr)
            return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())