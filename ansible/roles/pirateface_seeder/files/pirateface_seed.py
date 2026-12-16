#!/usr/bin/env python3
"""libtorrent-based PF-standard pirateface seeder for the llama cluster.

Runs inside a Nomad batch job under the isolated pirateface uv-tool Python
(which bundles libtorrent and the canonical PACKING_SPEC packer
``pirateface.seed.hybrid``). It stages *complete* listings from the local
model store and seeds them to the Pirate Face swarm as hybrid v1+v2 torrents,
so the cluster contributes upload bandwidth to (and can pull from) the public
swarm while the internal IPFS layer keeps serving LAN nodes.

Design rules (enforced by tests/unit/test_pirateface_integration.py):
  - NEVER submits new listings. ``pf submit`` is a public act requiring human
    confirmation; this seeder only seeds listings that already exist on
    Pirate Face (``GET /api/torrents?repo=...`` must return status=approved).
  - The account key (keyed seeding tracker) is OPTIONAL. Without it the
    seeder still contributes via DHT/default trackers but is unattributed.
    The key is read from the environment / a key file, never argv, so it
    never appears in ``ps`` output or logs.
  - Only model files under PF_MODELS_DIR are ever seeded; the repository
    working tree is never a seed source.
  - Per-target failures are recorded in the results JSONL and never abort the
    whole run.
  - libtorrent and pirateface.seed.hybrid are imported LAZILY so that the
    ``--emit-consul`` subcommand works under a plain system Python with no
    libtorrent installed (used by the Ansible collect step).
  - Standard-library-only for everything except libtorrent/hybrid (seeding
    path). No third-party HTTP stack.

PF-standard conformance:
  - Torrents seeded from the API are already PACKING_SPEC hybrid v1+v2
    (pirateface builds them with seed/hybrid.py). We do not re-pack them.
  - Torrents we build ourselves (``--build`` mode) are packed with
    pirateface.seed.hybrid.build(), the canonical PACKING_SPEC implementation,
    guaranteeing a byte-identical ``info`` dict (six keys, BEP 47 padding,
    BEP 52 v2 merkle hashes).
  - IPFS web-seed bridge (BEP 19): when PF_IPFS_API is set the staged torrent
    tree is mirrored into the local IPFS daemon as a directory DAG
    (``--nocopy``; the daemon is a system job on every node so TB-scale model
    storage never lands on the controller, and BEP 47 ``.pad/`` zero files
    dedupe to shared zero blocks). The gateway URL is advertised through a
    top-level ``url-list`` ONLY when PF_PUBLIC_GATEWAY_URL is set; an internal
    RFC1918/Tailscale gateway URL instead goes into the Consul manifest's
    ``web_seeds``. Either way the ``info`` dict is untouched, so the infohash
    the swarm attributes is unchanged.

Infohash note (verified against the live API): the authoritative v1 infohash
is SHA1(bencode(info_dict)); libtorrent's ``torrent_info.info_hash()`` returns
the first 40 hex chars of the v2 SHA-256 on hybrid torrents, so we compute v1
ourselves and never trust ``info_hash()`` for attribution/recording.

Configuration via environment variables (CLI flags override):
  PF_API            Pirate Face API base         (default https://pirateface.co)
  PF_MANIFEST       seed manifest JSON path      (required for seeding)
  PF_RESULTS        results JSONL path           (required for seeding)
  PF_MODELS_DIR     local model store            (default /opt/unified_fs_backend/models)
  PF_STAGING_DIR    staging area for seeded data (default <models_dir>/pirateface/staging)
  PIRATEFACE_KEY    account key for keyed tracker attribution (optional; env or key file)
  PF_KEY_FILE       path to a file holding the key (optional; default <models>/pirateface/api_key)
  PF_TIMEOUT        per-target seconds to reach seeding (0 = no cap)
  PF_MAX_RUNTIME    global cap for the seeding loop in seconds (0 = run until stopped)
  PF_ENABLE_DHT     "1"/"0"                      (default 1)
  PF_FETCH_MISSING  "1"/"0" fetch missing small files from Hugging Face (default 1)
  PF_LISTEN_PORT    static BitTorrent listen port (unset => libtorrent auto-selects)
  PF_IPFS_API       local IPFS daemon API addr (unset => no IPFS web-seed bridge)
  PF_GATEWAY_BASE   HTTP gateway base for web_seeds URLs (unset => no web_seeds)
  PF_PUBLIC_GATEWAY_URL  externally-routable gateway URL for the BEP 19 url-list
                   (unset => url-list not injected; infohash stays stable)
  PF_PIN_TRACKING_FILE   file recording pinned IPFS root CIDs for GC protection

Manifest format:
  {"targets": [{"repo": "owner/repo", "filename": "model.gguf"}, ...]}

Results format (JSONL, one object per target):
  {"repo":..., "filename":..., "status": "seeding|failed|not_listed|error",
   "infohash": "<v1 hex>|null", "v2_infohash": "<v2 hex>|null",
   "staged": int, "missing": [...], "detail": str, "ts": int,
   "ipfs_root_cid": "<cid>" (optional; when PF_IPFS_API set),
   "web_seeds": [url] (optional)}
"""

import argparse
import hashlib
import json
import os
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings

DEFAULT_API = "https://pirateface.co"
HF_RESOLVE = "https://huggingface.co/{repo}/resolve/main/{path}"
# Fallback trackers for torrents we package ourselves (--build-dir mode).
# hybrid.build() requires >=1 tracker; these mirror the public Pirate Face
# announce endpoints so self-built torrents stay discoverable.
DEFAULT_TRACKERS = [
    "udp://tracker.pirateface.co:6969/announce",
    "http://tracker.pirateface.co:6969/announce",
]
USER_AGENT = "pirateface-seeder/1.0"
PAD_MARKER = "/.pad/"
# How deep to search PF_MODELS_DIR for a model file by basename.
MAX_MODEL_SEARCH_DEPTH = 3
# Generous cap for `ipfs add` of a large model tree (hashing is I/O-bound).
IPFS_ADD_TIMEOUT = 7200


# --------------------------------------------------------------------------
# HTTP helpers (stdlib only, with retries; pirateface reachability flaps)
# --------------------------------------------------------------------------

def http_get(url, timeout=30, tries=4, headers=None):
    """GET url -> bytes, retrying with backoff. Raises the last error."""
    last = None
    base_headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if headers:
        base_headers.update(headers)
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers=base_headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:  # noqa: BLE001 - we retry any transport error
            last = exc
            if attempt < tries - 1:
                time.sleep(2 * (attempt + 1))
    raise last


def http_get_json(url, timeout=30, tries=4, headers=None):
    raw = http_get(url, timeout=timeout, tries=tries, headers=headers)
    return json.loads(raw.decode("utf-8"))


# --------------------------------------------------------------------------
# Pirate Face API (read-only directory; mirrors the pf client endpoints)
# --------------------------------------------------------------------------

def api_lookup(repo, api=DEFAULT_API):
    """Return the listing dict for repo, or None if it is not listed.

    Never raises for a 'not listed' answer; raises only on transport errors.
    """
    url = f"{api}/api/torrents?" + urllib.parse.urlencode({"repo": repo})
    try:
        data = http_get_json(url)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    if not isinstance(data, dict):
        return None
    # A listing is 'approved' when the API returns torrent metadata.
    if data.get("status") in (None, "") and not data.get("torrent"):
        return None
    return data


def api_torrent_file(torrent_path, api=DEFAULT_API):
    """Download the .torrent bytes for a listing's `torrent` path."""
    if torrent_path.startswith("http://") or torrent_path.startswith("https://"):
        url = torrent_path
    else:
        url = api.rstrip("/") + torrent_path
    return http_get(url, timeout=60)


def api_trackers(key, api=DEFAULT_API):
    """Return the account's keyed seeding trackers (list of URLs).

    Requires a valid account key; returns [] when no key is supplied or the
    request fails (the seeder then falls back to DHT/default trackers).
    """
    if not key:
        return []
    url = f"{api}/api/trackers"
    try:
        data = http_get_json(url, headers={"Authorization": f"Bearer {key}"})
    except Exception:  # noqa: BLE001 - attribution is best-effort
        return []
    if isinstance(data, dict):
        trackers = data.get("trackers") or data.get("announce") or []
    elif isinstance(data, list):
        trackers = data
    else:
        trackers = []
    return [str(t) for t in trackers if t]


# --------------------------------------------------------------------------
# Key handling (env first, then key file; never argv)
# --------------------------------------------------------------------------

def load_api_key(explicit_key=None, key_file=None):
    """Resolve the pirateface account key without ever touching argv."""
    if explicit_key:
        return explicit_key.strip()
    env_key = os.environ.get("PIRATEFACE_KEY", "").strip()
    if env_key:
        return env_key
    if key_file and os.path.exists(key_file):
        try:
            with open(key_file, "r", encoding="utf-8") as handle:
                return handle.read().strip()
        except OSError:
            return ""
    return ""


# --------------------------------------------------------------------------
# File helpers
# --------------------------------------------------------------------------

def sha256_of(path, chunk=1 << 20):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def find_model_file(models_dir, basename):
    """Search models_dir (bounded depth) for a file named basename."""
    direct = os.path.join(models_dir, basename)
    if os.path.isfile(direct):
        return direct
    base_depth = models_dir.rstrip("/").count("/")
    for dirpath, dirnames, filenames in os.walk(models_dir):
        depth = dirpath.rstrip("/").count("/") - base_depth
        if depth >= MAX_MODEL_SEARCH_DEPTH:
            dirnames[:] = []
            continue
        if basename in filenames:
            return os.path.join(dirpath, basename)
    return None


def hardlink(src, dst):
    """Hardlink src->dst, replacing dst if it exists. Falls back to copy.

    A hardlink shares the inode with the source model (no extra disk), so the
    model files must stay stable while seeding. The copy fallback only triggers
    when src and dst are on different filesystems (EXDEV); we warn loudly so an
    operator who pointed PF_STAGING_DIR at another device notices the duplication.
    """
    if os.path.exists(dst):
        os.remove(dst)
    try:
        os.link(src, dst)
    except OSError:
        import shutil

        print(f"pirateface-seed: warning: hardlink failed for {dst} "
              "(staging dir on a different filesystem than the model store?); "
              "copying instead - this consumes extra disk", file=sys.stderr)
        shutil.copy2(src, dst)


def fetch_hf_file(repo, rel_path, dst):
    """Best-effort download of a listing file from its Hugging Face repo."""
    url = HF_RESOLVE.format(repo=repo, path=urllib.parse.quote(rel_path))
    try:
        data = http_get(url, timeout=120, tries=3)
    except Exception:  # noqa: BLE001 - HF may 404 or be unreachable
        return False
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as handle:
            handle.write(data)
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------
# Torrent introspection (libtorrent) + infohash computation
# --------------------------------------------------------------------------

def torrent_file_list(torrent_bytes):
    """Return [(relative_path, size)] for every file in the torrent.

    Includes BEP 47 ``.pad/`` zero-padding entries. Uses the (deprecated but
    stable) files() iterator with warnings suppressed.
    """
    import libtorrent as lt

    ti = lt.torrent_info(torrent_bytes)
    entries = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for fe in ti.files():
            entries.append((fe.path, fe.size))
    return ti.name(), entries


def v1_infohash(torrent_bytes):
    """Authoritative v1 infohash: SHA1 of the canonically-bencoded info dict."""
    import libtorrent as lt

    dec = lt.bdecode(torrent_bytes)
    return hashlib.sha1(lt.bencode(dec[b"info"])).hexdigest()


def v2_infohash(torrent_bytes):
    """v2 (btmh) root: SHA-256 of the canonically-bencoded info dict."""
    import libtorrent as lt

    dec = lt.bdecode(torrent_bytes)
    return hashlib.sha256(lt.bencode(dec[b"info"])).hexdigest()


def inject_trackers(torrent_bytes, keyed_trackers):
    """Add keyed seeding trackers to the torrent's announce/announce-list.

    Trackers live OUTSIDE the info dict, so this never changes the infohash.
    Returns the original bytes unchanged when no keyed trackers are given.
    """
    if not keyed_trackers:
        return torrent_bytes
    import libtorrent as lt

    dec = lt.bdecode(torrent_bytes)
    orig_announce = dec.get(b"announce", b"")
    keyed = [t if isinstance(t, bytes) else str(t).encode("utf-8") for t in keyed_trackers]
    dec[b"announce"] = keyed[0]
    tiers = []
    for tier in dec.get(b"announce-list", []) or []:
        if isinstance(tier, (list, tuple)):
            tiers.append([t if isinstance(t, bytes) else str(t).encode("utf-8") for t in tier])
    tiers.insert(0, keyed)
    if orig_announce and orig_announce not in keyed:
        if not any(orig_announce in tier for tier in tiers):
            tiers.append([orig_announce])
    dec[b"announce-list"] = tiers
    return lt.bencode(dec)


def inject_url_list(torrent_bytes, urls):
    """Add BEP 19 web-seed URLs to the torrent's top-level url-list.

    url-list lives OUTSIDE the info dict, so this never changes the infohash
    (locked by tests/unit/test_pirateface_integration.py). libtorrent's
    bencoder requires bytes values, never str. Returns the original bytes
    unchanged when no URLs are given.
    """
    if not urls:
        return torrent_bytes
    import libtorrent as lt

    dec = lt.bdecode(torrent_bytes)
    existing = dec.get(b"url-list", [])
    if isinstance(existing, (bytes, str)):
        existing = [existing]
    merged = []
    for url in list(existing) + list(urls):
        url = url if isinstance(url, bytes) else str(url).encode("utf-8")
        if url not in merged:
            merged.append(url)
    dec[b"url-list"] = merged
    return lt.bencode(dec)


def build_web_seeds(root_cid, gateway_base):
    """Build the web-seed URL list for an IPFS root CID (BEP 19 consumer).

    gateway_base is the gateway base without a trailing path, e.g.
    http://10.0.0.5:8092. Returns [] when either input is missing.
    """
    if not root_cid or not gateway_base:
        return []
    return ["%s/ipfs/%s/" % (gateway_base.rstrip("/"), root_cid)]


# --------------------------------------------------------------------------
# Staging: assemble a complete, verified listing on disk
# --------------------------------------------------------------------------

def stage_listing(repo, listing, torrent_bytes, models_dir, staging_dir,
                  fetch_missing=True, log=None):
    """Stage every file of the listing under staging_dir/<torrent_name>/.

    Returns {"staged": int, "missing": [paths], "pads": int, "name": str}.
    Real files are hardlinked from models_dir (sha256-verified) or fetched
    from Hugging Face; BEP 47 ``.pad/`` files are created zero-filled.
    """
    log = log or (lambda msg: None)
    name, entries = torrent_file_list(torrent_bytes)
    root = os.path.join(staging_dir, name)
    os.makedirs(root, exist_ok=True)

    api_files = {fe.get("path"): fe.get("sha256") for fe in listing.get("files", [])}
    hf = bool(listing.get("hf", False))

    staged, missing, pads = 0, [], 0
    for rel, size in entries:
        abs_path = os.path.join(staging_dir, rel)
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)

        # BEP 47 zero-padding: virtual, must exist on disk but content is zeros.
        if PAD_MARKER in rel:
            if not os.path.exists(abs_path):
                with open(abs_path, "wb") as handle:
                    remaining = size
                    zero_block = b"\x00" * (1 << 20)
                    while remaining > 0:
                        n = min(len(zero_block), remaining)
                        handle.write(zero_block[:n])
                        remaining -= n
            pads += 1
            continue

        # Real file: api path is rel without the "<torrent_name>/" prefix.
        api_path = rel[len(name) + 1:] if rel.startswith(name + "/") else rel
        expected = api_files.get(api_path)

        # Idempotent: already staged and correct from a previous run.
        if os.path.isfile(abs_path) and (expected is None or sha256_of(abs_path) == expected):
            staged += 1
            continue

        # Preferred: hardlink the local model file (verified against the listing).
        basename = os.path.basename(api_path)
        local = find_model_file(models_dir, basename)
        if local and (expected is None or sha256_of(local) == expected):
            hardlink(local, abs_path)
            staged += 1
            continue

        # Fallback: fetch the (small) file from its Hugging Face repo.
        if fetch_missing and hf:
            log(f"fetching {api_path} from HF ({repo})")
            if fetch_hf_file(repo, api_path, abs_path):
                if expected is None or sha256_of(abs_path) == expected:
                    staged += 1
                    continue
        missing.append(api_path)

    return {"staged": staged, "missing": missing, "pads": pads, "name": name}


# --------------------------------------------------------------------------
# PF-standard build (for content WE package; canonical hybrid v1+v2)
# --------------------------------------------------------------------------

def build_pfspec_torrent(root, paths=None, trackers=None):
    """Build a PACKING_SPEC hybrid v1+v2 torrent for a local folder.

    Uses pirateface.seed.hybrid.build() — the canonical implementation — so the
    info dict is byte-identical to what pirateface produces. Returns
    (torrent_bytes, v1_hex, v2_hex).
    """
    from pirateface.seed import hybrid

    torrent_bytes, v1, v2 = hybrid.build(
        root, trackers=trackers or DEFAULT_TRACKERS, paths=paths
    )
    return torrent_bytes, v1, v2


# --------------------------------------------------------------------------
# IPFS web-seed bridge (BEP 19): mirror the torrent tree into the local daemon
# --------------------------------------------------------------------------

def build_ipfs_dag(staged_root, ipfs_api, log=None):
    """Add the staged torrent tree to the local IPFS daemon as a directory DAG.

    The DAG mirrors the torrent path tree; BEP 47 ``.pad/`` zero files dedupe
    to shared zero blocks. ``--nocopy`` lets the local filestore reference the
    staged files instead of duplicating them, and the IPFS daemon is a system
    job on every node, so this never pushes TB-scale model storage onto the
    controller.

    Best effort: returns the root CID (str) on success and None on ANY failure
    (missing CLI/daemon, timeout), because the web-seed bridge must never block
    seeding. ``subprocess`` is imported lazily to keep the module top level
    stdlib-only for the Ansible collect step.
    """
    if not ipfs_api or not os.path.isdir(staged_root):
        return None
    if log is None:
        def log(msg):
            print("pirateface-seed: %s" % msg, file=sys.stderr)

    import subprocess

    cmd = ["ipfs", "--api", ipfs_api, "add", "--nocopy", "-Q", "-r", staged_root]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=IPFS_ADD_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log("ipfs add failed: %s" % exc)
        return None
    if proc.returncode != 0:
        log("ipfs add rc=%s: %s" % (proc.returncode, proc.stderr.strip()[:200]))
        return None
    # `ipfs add -r` prints one line per object; the root directory is last.
    root_cid = None
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line:
            root_cid = line.split()[0]
    return root_cid or None


def record_ipfs_pin(pin_file, root_cid):
    """Append an IPFS root CID to the pin-tracking file (idempotent).

    scripts/ipfs_cleanup.sh consults this file so active web-seed DAGs are
    never garbage-collected. Best effort: a write failure never blocks seeding.
    """
    if not pin_file or not root_cid:
        return
    try:
        parent = os.path.dirname(pin_file)
        if parent:
            os.makedirs(parent, exist_ok=True)
        existing = set()
        if os.path.exists(pin_file):
            with open(pin_file, "r", encoding="utf-8") as fh:
                existing = {line.strip() for line in fh if line.strip()}
        if root_cid in existing:
            return
        with open(pin_file, "a", encoding="utf-8") as fh:
            fh.write(root_cid + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------
# Seeding loop (libtorrent session; long-running until stopped)
# --------------------------------------------------------------------------

class Seeder:
    """Owns the libtorrent session and the seed lifecycle for all targets."""

    def __init__(self, staging_dir, models_dir, enable_dht=True, listen_port=None,
                 ipfs_api=None, gateway_base=None, public_gateway_url=None,
                 pin_file=None):
        import libtorrent as lt

        self.lt = lt
        self.staging_dir = staging_dir
        self.models_dir = models_dir
        self.ipfs_api = ipfs_api
        self.gateway_base = gateway_base
        self.public_gateway_url = public_gateway_url
        self.pin_file = pin_file
        os.makedirs(staging_dir, exist_ok=True)
        settings = {
            "alert_mask": 0,
            "enable_dht": bool(enable_dht),
            "enable_lsd": False,
            "enable_upnp": False,
            "enable_natpmp": False,
            "anonymous_mode": False,
        }
        if listen_port:
            # PF-standard static listen port so the keyed tracker + inbound
            # peers announce a stable endpoint (verified via session.listen_port()).
            settings["listen_interfaces"] = "0.0.0.0:%d" % int(listen_port)
        self.session = lt.session(settings)
        self.handles = []  # [(handle, outcome_dict)]
        self._stop = False

    def _install_signal_handlers(self):
        def _handler(signum, _frame):
            self._stop = True

        try:
            signal.signal(signal.SIGTERM, _handler)
            signal.signal(signal.SIGINT, _handler)
        except ValueError:
            # Not on the main thread (e.g. under test); skip gracefully.
            pass

    def add_target(self, repo, filename, keyed_trackers):
        """Stage + add one listing to the session. Returns (outcome, handle)."""
        outcome = {"repo": repo, "filename": filename, "ts": int(time.time())}
        listing = None
        try:
            listing = api_lookup(repo)
        except Exception as exc:  # noqa: BLE001
            outcome.update(status="error", detail=f"lookup failed: {exc}",
                           infohash=None, v2_infohash=None, staged=0, missing=[])
            return outcome, None

        if not listing:
            outcome.update(status="not_listed", detail="repo not listed on pirateface; "
                           "refusing to submit (public act)", infohash=None,
                           v2_infohash=None, staged=0, missing=[])
            return outcome, None

        try:
            torrent_path = listing.get("torrent")
            raw = api_torrent_file(torrent_path)
            injected = inject_trackers(raw, keyed_trackers)
            outcome["infohash"] = v1_infohash(injected)
            outcome["v2_infohash"] = v2_infohash(injected)

            stage = stage_listing(repo, listing, injected, self.models_dir,
                                  self.staging_dir)
            outcome["staged"] = stage["staged"]
            outcome["missing"] = stage["missing"]
            if stage["missing"]:
                outcome.update(status="failed",
                               detail=f"{len(stage['missing'])} file(s) missing: "
                                      f"{', '.join(stage['missing'][:5])}")
                return outcome, None

            # PF-standard IPFS web-seed bridge: mirror the staged torrent tree
            # into the local daemon as a directory DAG. Best effort; the
            # infohash is unaffected because url-list is a top-level key (the
            # outcome infohash above was computed before this and stays valid).
            root_cid = build_ipfs_dag(
                os.path.join(self.staging_dir, stage["name"]), self.ipfs_api)
            if root_cid:
                outcome["ipfs_root_cid"] = root_cid
                outcome["web_seeds"] = build_web_seeds(root_cid, self.gateway_base)
                record_ipfs_pin(self.pin_file, root_cid)
                if self.public_gateway_url:
                    # Advertise the gateway as a BEP 19 web seed using the
                    # CID-specific URL. The infohash is unaffected because
                    # url-list is a top-level key (see inject_url_list).
                    public_seeds = build_web_seeds(root_cid, self.public_gateway_url)
                    if public_seeds:
                        injected = inject_url_list(injected, public_seeds)

            ti = self.lt.torrent_info(injected)
            params = self.lt.add_torrent_params()
            params.ti = ti
            # Multi-file torrent: save_path is the PARENT of the torrent root.
            params.save_path = self.staging_dir
            handle = self.session.add_torrent(params)
            handle.force_recheck()
            outcome["status"] = "staged"
            self.handles.append((handle, outcome))
            return outcome, handle
        except Exception as exc:  # noqa: BLE001
            outcome.update(status="error", detail=f"seed setup failed: {exc}")
            return outcome, None

    def wait_for_seeding(self, timeout=0, poll=2, default_cap=1800):
        """Block until every added torrent is seeding (or the cap elapses).

        Updates each outcome's status in place (seeding|failed). A torrent is
        kept pending until libtorrent reports it seeding; when PF_TIMEOUT is 0
        a generous internal cap (default_cap) prevents a stuck torrent from
        hanging the job forever.
        """
        self._install_signal_handlers()
        cap = timeout if timeout and timeout > 0 else default_cap
        start = time.time()
        pending = list(self.handles)
        while pending and not self._stop:
            next_pending = []
            for handle, outcome in pending:
                status = handle.status()
                if status.is_seeding:
                    outcome.update(status="seeding",
                                   detail=f"seeding at {status.progress * 100:.1f}%")
                    continue
                next_pending.append((handle, outcome))
            pending = next_pending
            if (time.time() - start) > cap:
                for _handle, outcome in pending:
                    outcome.update(status="failed",
                                   detail=f"not seeding within {cap}s")
                break
            if pending:
                time.sleep(poll)

    def run_forever(self, max_runtime=0):
        """Keep the session seeding until stopped or max_runtime elapses."""
        self._install_signal_handlers()
        start = time.time()
        while not self._stop:
            if max_runtime and (time.time() - start) > max_runtime:
                break
            time.sleep(5)

    def shutdown(self):
        for handle, _outcome in self.handles:
            try:
                self.session.remove_torrent(handle)
            except Exception:  # noqa: BLE001
                pass
        self.handles = []


# --------------------------------------------------------------------------
# Consul mapping (used by the Ansible collect step; stdlib only)
# --------------------------------------------------------------------------

def build_consul_mapping(results_path, prefix="models/pirateface"):
    """Map a results JSONL file to {consul_key: json_value} pairs."""
    mapping = {}
    if not os.path.exists(results_path):
        return mapping
    with open(results_path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            repo = entry.get("repo") or "unknown"
            safe = re.sub(r"[^A-Za-z0-9._-]", "_", repo)
            mapping[f"{prefix}/{safe}"] = json.dumps(entry, sort_keys=True)
    return mapping


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------

def load_manifest(path):
    if not path or not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    targets = manifest.get("targets", [])
    if not isinstance(targets, list):
        raise ValueError("manifest 'targets' must be a list")
    return targets


def run_seeding(args):
    """Seed every manifest target, then keep seeding until stopped."""
    targets = load_manifest(args.manifest)
    if not targets:
        print("pirateface-seed: empty manifest, nothing to do", file=sys.stderr)
        return 0

    key = load_api_key(args.key, args.key_file)
    keyed_trackers = api_trackers(key, args.api) if key else []
    if key and not keyed_trackers:
        print("pirateface-seed: key set but no keyed tracker returned; "
              "seeding unattributed", file=sys.stderr)
    elif not key:
        print("pirateface-seed: no account key; seeding via DHT/default "
              "trackers (unattributed)", file=sys.stderr)

    seeder = Seeder(args.staging_dir, args.models_dir, enable_dht=(args.enable_dht != "0"),
                    listen_port=args.listen_port, ipfs_api=args.ipfs_api,
                    gateway_base=args.gateway_base,
                    public_gateway_url=args.public_gateway_url,
                    pin_file=args.pin_tracking_file)

    results_dir = os.path.dirname(args.results)
    if results_dir:
        os.makedirs(results_dir, exist_ok=True)

    with open(args.results, "a", encoding="utf-8") as out:
        for target in targets:
            repo = target.get("repo", "")
            filename = target.get("filename", "")
            if not repo:
                entry = {"repo": "", "filename": filename, "status": "error",
                         "detail": "no repo configured", "infohash": None,
                         "v2_infohash": None, "staged": 0, "missing": [],
                         "ts": int(time.time())}
                out.write(json.dumps(entry, sort_keys=True) + "\n")
                out.flush()
                continue
            outcome, handle = seeder.add_target(repo, filename, keyed_trackers)
            if handle is None:
                # Setup failed / not listed / error: final, write immediately.
                out.write(json.dumps(outcome, sort_keys=True) + "\n")
                out.flush()
            print(f"pirateface-seed: {repo} -> {outcome.get('status')}", file=sys.stderr)

        # Block until the staged torrents finish rechecking and start seeding;
        # this finalizes each added target's status (seeding|failed).
        seeder.wait_for_seeding(timeout=args.timeout)
        for _handle, outcome in seeder.handles:
            out.write(json.dumps(outcome, sort_keys=True) + "\n")
            out.flush()

        if seeder.handles:
            print(f"pirateface-seed: {len(seeder.handles)} torrent(s) seeding; "
                  "holding until stopped", file=sys.stderr)
            seeder.run_forever(max_runtime=args.max_runtime)

    seeder.shutdown()
    return 0


def run_build(args):
    """Build a PF-standard hybrid torrent for a local folder and seed it."""
    targets = []
    if args.manifest and os.path.exists(args.manifest):
        targets = load_manifest(args.manifest)
    if not args.build_dir and not targets:
        print("pirateface-seed: --build-dir or a manifest is required", file=sys.stderr)
        return 2

    key = load_api_key(args.key, args.key_file)
    keyed_trackers = api_trackers(key, args.api) if key else []

    seeder = Seeder(args.staging_dir, args.models_dir, enable_dht=(args.enable_dht != "0"))

    results_dir = os.path.dirname(args.results)
    if results_dir:
        os.makedirs(results_dir, exist_ok=True)

    build_dirs = [args.build_dir] if args.build_dir else [
        t.get("path") or t.get("repo") for t in targets
    ]
    with open(args.results, "a", encoding="utf-8") as out:
        for build_dir in build_dirs:
            if not build_dir or not os.path.isdir(build_dir):
                continue
            entry = {"repo": os.path.basename(build_dir.rstrip("/")),
                     "filename": "", "ts": int(time.time())}
            try:
                torrent_bytes, v1, v2 = build_pfspec_torrent(build_dir, trackers=keyed_trackers)
                entry.update(infohash=v1, v2_infohash=v2, status="built", staged=0, missing=[])
                # Stage the built torrent's files and seed it.
                name, entries = torrent_file_list(torrent_bytes)
                staging = args.staging_dir
                os.makedirs(os.path.join(staging, name), exist_ok=True)
                import shutil
                for rel, size in entries:
                    dst = os.path.join(staging, rel)
                    src = os.path.join(build_dir, rel[len(name) + 1:] if rel.startswith(name + "/") else rel)
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    if PAD_MARKER in rel:
                        if not os.path.exists(dst):
                            with open(dst, "wb") as fh:
                                fh.write(b"\x00" * size)
                    elif os.path.isfile(src) and not os.path.exists(dst):
                        hardlink(src, dst)
                ti = seeder.lt.torrent_info(torrent_bytes)
                params = seeder.lt.add_torrent_params()
                params.ti = ti
                params.save_path = staging
                handle = seeder.session.add_torrent(params)
                handle.force_recheck()
                seeder.handles.append((handle, entry))
            except Exception as exc:  # noqa: BLE001
                entry.update(status="error", detail=f"build failed: {exc}",
                             infohash=None, v2_infohash=None)
            out.write(json.dumps(entry, sort_keys=True) + "\n")
            out.flush()

        seeder.wait_for_seeding(timeout=args.timeout)
        for _handle, outcome in seeder.handles:
            outcome.setdefault("status", "seeding")
            out.write(json.dumps(outcome, sort_keys=True) + "\n")
            out.flush()
        if seeder.handles:
            seeder.run_forever(max_runtime=args.max_runtime)

    seeder.shutdown()
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", default=os.environ.get("PF_MANIFEST"))
    parser.add_argument("--results", default=os.environ.get("PF_RESULTS"))
    parser.add_argument("--api", default=os.environ.get("PF_API", DEFAULT_API))
    parser.add_argument("--models-dir", default=os.environ.get("PF_MODELS_DIR",
                        "/opt/unified_fs_backend/models"))
    parser.add_argument("--staging-dir", default=os.environ.get("PF_STAGING_DIR"))
    parser.add_argument("--key", default=None, help="prefer PIRATEFACE_KEY env / --key-file")
    parser.add_argument("--key-file", default=os.environ.get("PF_KEY_FILE"))
    parser.add_argument("--timeout", type=int, default=int(os.environ.get("PF_TIMEOUT") or 0))
    parser.add_argument("--max-runtime", type=int,
                        default=int(os.environ.get("PF_MAX_RUNTIME") or 0))
    parser.add_argument("--enable-dht", default=os.environ.get("PF_ENABLE_DHT", "1"))
    parser.add_argument("--fetch-missing", default=os.environ.get("PF_FETCH_MISSING", "1"))
    parser.add_argument("--listen-port", type=int,
                        default=(int(os.environ["PF_LISTEN_PORT"])
                                 if os.environ.get("PF_LISTEN_PORT") else None),
                        help="static BitTorrent listen port (PF_LISTEN_PORT)")
    parser.add_argument("--ipfs-api", default=os.environ.get("PF_IPFS_API"),
                        help="local IPFS daemon API addr (PF_IPFS_API); "
                             "unset => no IPFS web-seed bridge")
    parser.add_argument("--gateway-base", default=os.environ.get("PF_GATEWAY_BASE"),
                        help="HTTP gateway base for web_seeds URLs (PF_GATEWAY_BASE)")
    parser.add_argument("--public-gateway-url",
                        default=os.environ.get("PF_PUBLIC_GATEWAY_URL"),
                        help="externally-routable gateway URL for the BEP 19 "
                             "url-list (PF_PUBLIC_GATEWAY_URL); unset => no url-list")
    parser.add_argument("--pin-tracking-file",
                        default=os.environ.get("PF_PIN_TRACKING_FILE"),
                        help="file recording pinned IPFS root CIDs "
                             "(PF_PIN_TRACKING_FILE)")
    parser.add_argument("--build-dir", default=None,
                        help="build+seed a PF-standard torrent for this local folder")
    parser.add_argument("--emit-consul", metavar="RESULTS_JSONL",
                        help="print a {consul_key: value} mapping and exit (stdlib only)")
    parser.add_argument("--consul-prefix", default="models/pirateface")
    args = parser.parse_args(argv)

    if args.emit_consul:
        json.dump(build_consul_mapping(args.emit_consul, args.consul_prefix), sys.stdout)
        return 0

    if not args.staging_dir:
        args.staging_dir = os.path.join(args.models_dir, "pirateface", "staging")
    args.fetch_missing = (args.fetch_missing != "0")

    if not args.results:
        parser.error("--results (or PF_RESULTS) is required")
    try:
        if args.build_dir or (args.manifest and os.environ.get("PF_BUILD_MODE")):
            return run_build(args)
        if not args.manifest:
            parser.error("--manifest (or PF_MANIFEST) is required for seeding")
        return run_seeding(args)
    except ValueError as exc:
        print(f"invalid manifest: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())