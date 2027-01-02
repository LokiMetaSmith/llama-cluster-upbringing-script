#!/usr/bin/env python3
"""Deterministic anti-lock-in inventory for this repository.

Reports, without any network or vendor API access, whether the five
anti-lock-in pillars still hold:

1. State/memory/context lives in version-controlled repo files.
2. The harness is decoupled from the model (harness shims + a router).
3. Local/open-weight fallback exists (llama.cpp / vLLM roles).
4. A self-hosted forge is present (Forgejo) instead of a hosted-only one.
5. Isolated worktrees exist so harnesses can run side by side.

CLI over MCP: this is intentionally a plain script with ``--help``,
not an MCP server, so any harness (or human) can run it.

Usage:
    python3 scripts/harness_inventory.py [--root DIR] [--format text|json]
        [--strict]

``--strict`` exits 1 when any required check is missing; without it
the report is informational and always exits 0.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache", ".ruff_cache"}
TEXT_SUFFIXES = {".yaml", ".yml", ".py", ".j2", ".json", ".md", ".sh"}


def _is_file(root: Path, rel: str) -> bool:
    return (root / rel).is_file()


def _is_dir(root: Path, rel: str) -> bool:
    return (root / rel).is_dir()


def _contains(root: Path, markers: tuple[str, ...], scan_dirs: tuple[str, ...]) -> bool:
    """True if any marker (case-insensitive) appears in a text file under scan_dirs."""
    lowered = tuple(m.lower() for m in markers)
    for rel_dir in scan_dirs:
        base = root / rel_dir
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file() or path.suffix not in TEXT_SUFFIXES:
                continue
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore").lower()
            except OSError:
                continue
            if any(marker in text for marker in lowered):
                return True
    return False


def _check(name: str, present: bool, detail: str, required: bool = True) -> dict:
    return {"check": name, "present": bool(present), "required": required, "detail": detail}


def inventory(root: Path) -> dict:
    """Return a JSON-serialisable report for the repo at ``root``."""
    root = Path(root)
    agents_md = root / "AGENTS.md"
    agents_text = agents_md.read_text(encoding="utf-8", errors="ignore").lower() if agents_md.is_file() else ""
    checks = [
        _check("canonical_state", _is_file(root, "AGENTS.md") and _is_file(root, "README.md"),
               "AGENTS.md + README.md are the harness-agnostic source of truth"),
        _check("harness_shims",
               _is_file(root, "GEMINI.md") and _is_file(root, "CLAUDE.md")
               and _is_file(root, ".opencode/opencode.json"),
               "GEMINI.md, CLAUDE.md and .opencode/opencode.json all point at AGENTS.md / the local router"),
        _check("no_vendor_memory_rule", "vendor memory" in agents_text or "lock-in" in agents_text,
               "AGENTS.md forbids vendor-cloud memory; learnings go to repo files"),
        _check("provider_router",
               _contains(root, ("litellm",), ("group_vars", "ansible"))
               and _contains(root, ("openrouter",), ("group_vars", "ansible")),
               "LiteLLM proxy + OpenRouter configured in group_vars/ansible, not hardcoded in app code"),
        _check("local_open_weight_fallback",
               _is_dir(root, "ansible/roles/llama_cpp") or _is_dir(root, "ansible/roles/vllm"),
               "ansible/roles/llama_cpp and/or ansible/roles/vllm provide an offline fallback"),
        _check("self_hosted_forge",
               _is_dir(root, "ansible/roles/forgejo")
               or _contains(root, ("forgejo",), ("group_vars",)),
               "Forgejo role / group_vars provide a self-hosted forge"),
        _check("isolated_worktrees", _is_file(root, "scripts/agent_worktree.sh"),
               "scripts/agent_worktree.sh isolates concurrent harness runs"),
    ]
    return {
        "root": str(root),
        "checks": checks,
        "missing_required": [c["check"] for c in checks if c["required"] and not c["present"]],
    }


def render_text(report: dict) -> str:
    lines = [f"Anti-lock-in inventory: {report['root']}"]
    for check in report["checks"]:
        mark = "ok  " if check["present"] else "MISS"
        lines.append(f"[{mark}] {check['check']}: {check['detail']}")
    if report["missing_required"]:
        lines.append(f"Missing required: {', '.join(report['missing_required'])}")
    else:
        lines.append("All required checks present.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report anti-lock-in posture of this repo (offline, stdlib only).")
    parser.add_argument("--root", default=Path(__file__).resolve().parent.parent, help="repository root (default: parent of scripts/)")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any required check is missing")
    args = parser.parse_args(argv)

    report = inventory(Path(args.root))
    print(json.dumps(report, indent=2) if args.format == "json" else render_text(report))
    if args.strict and report["missing_required"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
