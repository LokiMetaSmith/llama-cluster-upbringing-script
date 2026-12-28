"""Every role in the app_services include loop must be tag-selectable.

The loop's tags only filter which roles run under --tags, so a role
missing from the tag list (e.g. moe_gateway) can never be deployed
that way. Also guards the moe-gateway health wait against the
loopback-cert hang.
"""

import os

import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _load_app_services():
    with open(os.path.join(REPO_ROOT, "playbooks/services/app_services.yaml")) as handle:
        return yaml.safe_load(handle)


def test_include_loop_roles_all_have_tags():
    plays = _load_app_services()
    for play in plays:
        for task in play.get("tasks", []):
            if isinstance(task, dict) and "include_role" in str(task.get("ansible.builtin.include_role", "")):
                role = task["ansible.builtin.include_role"]
                if isinstance(role, dict) and "name" in role and "loop" in task:
                    missing = [r for r in task["loop"] if r not in task.get("tags", [])]
                    assert not missing, f"roles missing from loop tags: {missing}"


def _walk_tasks(tasks):
    for task in tasks or []:
        if isinstance(task, dict):
            yield task
            yield from _walk_tasks(task.get("block"))
            yield from _walk_tasks(task.get("rescue"))


def test_moe_gateway_health_wait_uses_cluster_ip_and_timeout():
    with open(
        os.path.join(REPO_ROOT, "ansible/roles/moe_gateway/tasks/main.yaml")
    ) as handle:
        tasks = yaml.safe_load(handle)
    waits = [
        t for t in _walk_tasks(tasks)
        if isinstance(t, dict) and t.get("name", "").startswith("Wait for the moe-gateway")
    ]
    assert len(waits) == 1
    uri = waits[0]["ansible.builtin.uri"]
    assert "127.0.0.1" not in uri["url"]
    assert "cluster_ip" in uri["url"]
    assert uri.get("timeout", 0) <= 10
    assert uri.get("validate_certs") is True
