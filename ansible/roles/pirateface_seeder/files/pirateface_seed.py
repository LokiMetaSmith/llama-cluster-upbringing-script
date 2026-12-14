#!/usr/bin/env python3
"""Dumb pirateface seeder for the llama cluster.

Runs unprivileged inside a Nomad batch job with NO cluster credentials.
Reads a manifest of seed targets, invokes the pirateface CLI (`pf`) for
each one, and appends one JSON line per model to the results file.

Design rules (enforced by tests/unit/test_pirateface_integration.py):
  - Standard library only; no network calls of its own (the `pf` CLI owns
    all swarm/API traffic).
  - Never submits new listings (`pf submit`); only seeds existing ones.
  - Continues past per-model failures; each outcome is recorded.

Configuration via environment variables:
  PF_BIN        path to the pirateface CLI        (default /usr/local/bin/pf)
  PF_MANIFEST   path to the seed manifest JSON    (required)
  PF_RESULTS    path to append JSONL results      (required)
  PF_CMD        seed command template             (default "seed {repo}")
  PF_BUDGET     optional seed budget cap          (default "" = uncapped)
  PF_TIMEOUT    per-model wall-clock seconds      (default 0 = no cap)

Manifest format:
  {"targets": [{"repo": "owner/repo", "filename": "model.gguf"}, ...]}

Results format (JSONL, one object per line):
  {"repo": ..., "filename": ..., "status": "seeded|failed|missing|error",
   "exit_code": int|null, "detail": str, "ts": int}
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time

INFOHASH_RE = re.compile(r"\b[0-9a-fA-F]{40}\b")


def extract_infohash(text):
    """Best-effort extraction of a 40-hex v1 infohash from CLI output."""
    match = INFOHASH_RE.search(text or "")
    return match.group(0).lower() if match else None


def load_manifest(path):
    """Load and validate the seed manifest. Missing file => empty targets."""
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    targets = manifest.get("targets", [])
    if not isinstance(targets, list):
        raise ValueError("manifest 'targets' must be a list")
    return targets


def seed_entry(pf_bin, repo, cmd_template="seed {repo}", timeout=0, budget=""):
    """Seed one listing via the pf CLI. Never raises for CLI failures."""
    if not repo:
        return {"status": "missing", "exit_code": None, "detail": "no repo configured"}
    command = [pf_bin] + cmd_template.format(repo=repo).split()
    if budget:
        command += ["--budget", budget]
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            command,
            capture_output=True,
            text=True,
            timeout=timeout or None,
        )
    except subprocess.TimeoutExpired:
        return {"status": "failed", "exit_code": None, "detail": "timed out"}
    except FileNotFoundError:
        return {"status": "error", "exit_code": None, "detail": f"pf binary not found: {pf_bin}"}
    output = (proc.stdout or "") + (proc.stderr or "")
    infohash = extract_infohash(output)
    return {
        "status": "seeded" if proc.returncode == 0 else "failed",
        "exit_code": proc.returncode,
        "detail": output[-500:],
        "infohash": infohash,
    }


def build_consul_mapping(results_path, prefix="models/pirateface"):
    """Map a results JSONL file to {consul_key: json_value} pairs.

    Used by the Ansible collect step, which holds the Consul credentials;
    this function itself performs no I/O beyond reading the results file.
    """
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", default=os.environ.get("PF_MANIFEST"))
    parser.add_argument("--results", default=os.environ.get("PF_RESULTS"))
    parser.add_argument("--pf-bin", default=os.environ.get("PF_BIN", "/usr/local/bin/pf"))
    parser.add_argument("--cmd", default=os.environ.get("PF_CMD") or "seed {repo}")
    parser.add_argument("--budget", default=os.environ.get("PF_BUDGET") or "")
    parser.add_argument("--timeout", type=int, default=int(os.environ.get("PF_TIMEOUT") or 0))
    parser.add_argument(
        "--emit-consul",
        metavar="RESULTS_JSONL",
        help="print a {consul_key: value} mapping for the given results file and exit",
    )
    parser.add_argument("--consul-prefix", default="models/pirateface")
    args = parser.parse_args(argv)

    if args.emit_consul:
        json.dump(build_consul_mapping(args.emit_consul, args.consul_prefix), sys.stdout)
        return 0

    if not args.manifest or not args.results:
        parser.error("--manifest and --results (or PF_MANIFEST/PF_RESULTS) are required")

    try:
        targets = load_manifest(args.manifest)
    except (json.JSONDecodeError, ValueError, OSError) as exc:
        print(f"pirateface-seed: invalid manifest {args.manifest}: {exc}", file=sys.stderr)
        return 2

    if not targets:
        print("pirateface-seed: empty manifest, nothing to do", file=sys.stderr)
        return 0

    results_dir = os.path.dirname(args.results)
    if results_dir:
        os.makedirs(results_dir, exist_ok=True)

    with open(args.results, "a", encoding="utf-8") as out:
        for target in targets:
            repo = target.get("repo", "")
            entry = {
                "repo": repo,
                "filename": target.get("filename", ""),
                "ts": int(time.time()),
            }
            outcome = seed_entry(args.pf_bin, repo, args.cmd, args.timeout, args.budget)
            entry.update(outcome)
            out.write(json.dumps(entry, sort_keys=True) + "\n")
            out.flush()
            print(f"pirateface-seed: {repo or '<missing>'} -> {outcome['status']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())