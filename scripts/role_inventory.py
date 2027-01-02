#!/usr/bin/env python3
"""Audit Ansible role wiring and generate docs/ROLE_INVENTORY.md.

Classifies every directory under ``ansible/roles/`` as:

* ``playbook``         -- referenced by a playbook's ``roles:`` list or by
  ``include_role``/``import_role`` from a playbook file.
* ``role-dependency``  -- referenced by another role's tasks or meta
  ``dependencies:`` (but by no playbook).
* ``unwired``          -- referenced by nothing. These are standalone or
  deprecated candidates and are called out explicitly in the inventory.

Usage:
    python3 scripts/role_inventory.py           # regenerate docs/ROLE_INVENTORY.md
    python3 scripts/role_inventory.py --check   # fail if the file is stale
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROLE_DIR = Path("ansible/roles")
PLAYBOOK_DIRS = (Path("playbooks"), Path("ansible/playbooks"))
OUTPUT = Path("docs/ROLE_INVENTORY.md")

# (include|import)_role: followed by a `name:` key (next line, any indent).
INCLUDE_ROLE_RE = re.compile(
    r"(?:include|import)_role:\s*(?:\n\s*name:\s*(\S+)|name:\s*(\S+))"
)
# `- name: foo` / `- role: foo` / `- foo` entries.
ENTRY_RE = re.compile(r"^\s*-\s*(?:(?:name|role):\s*)?([A-Za-z0-9_][\w.-]*)\s*(?:#.*)?$")
BLOCK_KEY_RE = re.compile(r"^(\s*)(roles|dependencies):\s*$")
TOP_KEY_RE = re.compile(r"^\S")
FIRST_TASK_RE = re.compile(r"^\s*-\s*name:\s*(.+?)\s*$", re.MULTILINE)


def _block_entries(text: str, keys: tuple[str, ...]) -> set[str]:
    """Collect role names listed under top-level ``roles:``/``dependencies:`` blocks."""
    entries: set[str] = set()
    in_block = False
    for line in text.splitlines():
        m = BLOCK_KEY_RE.match(line)
        if m and m.group(2) in keys and not m.group(1):
            in_block = True
            continue
        if in_block and TOP_KEY_RE.match(line):
            in_block = False
        if in_block:
            em = ENTRY_RE.match(line)
            if em:
                entries.add(em.group(1).strip("\"'"))
    return entries


def _yaml_files(*dirs: Path) -> list[Path]:
    files: list[Path] = []
    for d in dirs:
        if d.is_dir():
            files.extend(sorted(d.rglob("*.yaml")) + sorted(d.rglob("*.yml")))
    return files


def discover_roles(root: Path = ROLE_DIR) -> list[str]:
    """Return sorted role directory names that contain role content."""
    if not root.is_dir():
        return []
    roles = []
    for child in sorted(root.iterdir()):
        if child.is_dir() and any(
            (child / sub).exists() for sub in ("tasks", "defaults", "templates", "files", "meta")
        ):
            roles.append(child.name)
    return roles


def _include_role_refs(text: str) -> set[str]:
    refs = set()
    for m in INCLUDE_ROLE_RE.finditer(text):
        value = (m.group(1) or m.group(2)).strip("\"'")
        if "{{" not in value:  # templated names are resolved via loop blocks
            refs.add(value)
    return refs


def _loop_dispatched_roles(text: str) -> set[str]:
    """Roles dispatched via `include_role: name: "{{ var }}"` + a `loop:` list."""
    lines = text.splitlines()
    refs: set[str] = set()
    for i, line in enumerate(lines):
        if not re.search(r"(?:include|import)_role:", line):
            continue
        if "{{" not in "\n".join(lines[i : i + 3]):
            continue
        for j in range(i + 1, min(i + 9, len(lines))):
            if not re.match(r"\s*loop:\s*$", lines[j]):
                continue
            indent = len(lines[j]) - len(lines[j].lstrip())
            for k in range(j + 1, len(lines)):
                if not lines[k].strip():
                    continue
                if len(lines[k]) - len(lines[k].lstrip()) <= indent:
                    break
                m = ENTRY_RE.match(lines[k])
                if m and "{{" not in lines[k]:
                    refs.add(m.group(1).strip("\"'"))
            break
    return refs


def collect_references(root: Path = Path(".")) -> tuple[set[str], set[str]]:
    """Return (playbook_refs, role_refs) across the repo rooted at ``root``."""
    playbook_refs: set[str] = set()
    for path in _yaml_files(*(root / d for d in PLAYBOOK_DIRS)):
        text = path.read_text(encoding="utf-8", errors="replace")
        playbook_refs |= _block_entries(text, ("roles",))
        playbook_refs |= _include_role_refs(text)
        playbook_refs |= _loop_dispatched_roles(text)

    role_refs: set[str] = set()
    roles_root = root / ROLE_DIR
    for path in _yaml_files(roles_root):
        text = path.read_text(encoding="utf-8", errors="replace")
        if "meta" in path.parts:
            role_refs |= _block_entries(text, ("dependencies",))
        else:
            role_refs |= _include_role_refs(text)
    return playbook_refs, role_refs


def first_task_name(role: str, root: Path = Path(".")) -> str:
    """First ``- name:`` in tasks/main.yaml, used as a factual purpose hint."""
    task_file = root / ROLE_DIR / role / "tasks" / "main.yaml"
    if task_file.is_file():
        m = FIRST_TASK_RE.search(task_file.read_text(encoding="utf-8", errors="replace"))
        if m:
            return m.group(1).strip("\"'").replace("|", r"\|")
    return "—"


def classify(roles: list[str], playbook_refs: set[str], role_refs: set[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for role in roles:
        if role in playbook_refs:
            result[role] = "playbook"
        elif role in role_refs:
            result[role] = "role-dependency"
        else:
            result[role] = "unwired"
    return result


def render_inventory(root: Path = Path(".")) -> str:
    roles = discover_roles(root / ROLE_DIR)
    playbook_refs, role_refs = collect_references(root)
    statuses = classify(roles, playbook_refs, role_refs)

    groups = {
        "playbook": "Playbook-wired roles",
        "role-dependency": "Role-dependency roles",
        "unwired": "Unwired roles",
    }
    lines = [
        "# Ansible Role Inventory",
        "",
        "Generated by `scripts/role_inventory.py` — do not edit by hand; run the",
        "script to regenerate. A role is **playbook-wired** when a playbook lists",
        "it under `roles:` or pulls it in with `include_role`/`import_role`;",
        "**role-dependency** when only another role references it; **unwired**",
        "when nothing references it (standalone or deprecated candidate).",
        "Purpose is the role's first task name in `tasks/main.yaml`.",
        "",
        f"Total roles: **{len(roles)}**",
        "",
    ]
    for status, heading in groups.items():
        members = [r for r in roles if statuses[r] == status]
        lines += [f"## {heading} ({len(members)})", ""]
        if status == "unwired":
            lines += [
                "Referenced by no playbook and no other role. Confirm each is an",
                "intentionally standalone tool or a deprecation candidate before",
                "relying on it; wire it into a playbook or remove it.",
                "",
            ]
        lines += ["| Role | Purpose (first task) |", "| --- | --- |"]
        for role in members:
            lines.append(f"| `{role}` | {first_task_name(role, root)} |")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    rendered = render_inventory()
    if "--check" in argv:
        current = OUTPUT.read_text(encoding="utf-8") if OUTPUT.is_file() else ""
        if current != rendered:
            print(f"ERROR: {OUTPUT} is stale; run `python3 scripts/role_inventory.py`", file=sys.stderr)
            return 1
        print(f"{OUTPUT} is up to date.")
        return 0
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(rendered, encoding="utf-8")
    print(f"Wrote {OUTPUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
