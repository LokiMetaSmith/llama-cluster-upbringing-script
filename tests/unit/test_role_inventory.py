import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "role_inventory", REPO_ROOT / "scripts" / "role_inventory.py"
)
role_inventory = importlib.util.module_from_spec(spec)
sys.modules["role_inventory"] = role_inventory
spec.loader.exec_module(role_inventory)


def test_every_role_directory_is_classified():
    roles = role_inventory.discover_roles(REPO_ROOT / role_inventory.ROLE_DIR)
    assert roles, "expected at least one role under ansible/roles"
    playbook_refs, role_refs = role_inventory.collect_references(REPO_ROOT)
    statuses = role_inventory.classify(roles, playbook_refs, role_refs)
    assert set(statuses) == set(roles)
    assert set(statuses.values()) <= {"playbook", "role-dependency", "unwired"}


def test_rendered_inventory_covers_all_roles():
    rendered = role_inventory.render_inventory(REPO_ROOT)
    for role in role_inventory.discover_roles(REPO_ROOT / role_inventory.ROLE_DIR):
        assert f"| `{role}` |" in rendered, f"role {role} missing from inventory"


def test_committed_inventory_matches_generator():
    committed = (REPO_ROOT / role_inventory.OUTPUT).read_text(encoding="utf-8")
    assert committed == role_inventory.render_inventory(REPO_ROOT), (
        "docs/ROLE_INVENTORY.md is stale; run `python3 scripts/role_inventory.py`"
    )


def test_core_substrate_roles_are_playbook_wired():
    playbook_refs, role_refs = role_inventory.collect_references(REPO_ROOT)
    statuses = role_inventory.classify(
        role_inventory.discover_roles(REPO_ROOT / role_inventory.ROLE_DIR),
        playbook_refs,
        role_refs,
    )
    for role in ("nomad", "consul", "pipecatapp"):
        assert statuses[role] == "playbook", f"{role} should be playbook-wired"


def test_loop_dispatched_roles_are_detected():
    text = """    - name: Dispatch roles
      ansible.builtin.include_role:
        name: "{{ role_name }}"
      loop:
        - alpha_role
        - beta_role
"""
    assert role_inventory._loop_dispatched_roles(text) == {"alpha_role", "beta_role"}
    assert role_inventory._include_role_refs(text) == set()


def test_unwired_roles_are_reported_in_own_section():
    rendered = role_inventory.render_inventory(REPO_ROOT)
    unwired_section = rendered.split("## Unwired roles", 1)[1]
    playbook_refs, role_refs = role_inventory.collect_references(REPO_ROOT)
    statuses = role_inventory.classify(
        role_inventory.discover_roles(REPO_ROOT / role_inventory.ROLE_DIR),
        playbook_refs,
        role_refs,
    )
    for role, status in statuses.items():
        if status == "unwired":
            assert f"| `{role}` |" in unwired_section
