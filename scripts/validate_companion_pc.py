#!/home/loki/Projects/llama-cluster-upbringing-script/.venv/bin/python
"""Standalone 7-point self-validation CLI for companion PCs and laptops."""

from __future__ import annotations

import argparse
import json
import os
import sys

import httpx

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from pipecatapp.companion_onboarding import validate_local_pc  # noqa: E402
from pipecatapp.federation_profile import load_machine_profile  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Validate companion PC readiness against the Pipecat swarm")
    parser.add_argument("--cluster-url", default=None)
    parser.add_argument("--report", action="store_true", help="POST validation report to /api/onboard/report")
    args = parser.parse_args(argv)

    prof = load_machine_profile()
    api_url = (args.cluster_url or prof.cluster_api_url).rstrip("/")
    report = validate_local_pc(cluster_api_url=api_url)
    print(json.dumps(report, indent=2))

    if args.report:
        try:
            with httpx.Client(timeout=4.0) as client:
                r = client.post(f"{api_url}/api/onboard/report", json=report)
                r.raise_for_status()
        except Exception as exc:
            print(f"Warning: could not post report to {api_url}: {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
