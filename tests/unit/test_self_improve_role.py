import json
import os

import jinja2
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def test_self_improve_role_and_playbook_yaml_and_nomad_tls_invariants():
    role_tasks_path = os.path.join(REPO_ROOT, "ansible", "roles", "self_improve", "tasks", "main.yaml")
    playbook_path = os.path.join(REPO_ROOT, "playbooks", "services", "self_improve.yaml")

    with open(role_tasks_path, "r", encoding="utf-8") as handle:
        role_tasks = yaml.safe_load(handle)
    with open(playbook_path, "r", encoding="utf-8") as handle:
        playbook = yaml.safe_load(handle)

    assert isinstance(role_tasks, list) and len(role_tasks) >= 5
    assert isinstance(playbook, list) and playbook[0]["roles"] == ["self_improve"]

    nomad_tasks = [
        task for task in role_tasks
        if isinstance(task, dict) and "nomad job run" in str(task.get("ansible.builtin.command", ""))
    ]
    assert len(nomad_tasks) == 1
    assert nomad_tasks[0].get("environment") == "{{ nomad_cli_env }}"
    assert "become" not in nomad_tasks[0]


def test_pi_models_template_renders_valid_json():
    tpl_path = os.path.join(REPO_ROOT, "ansible", "roles", "self_improve", "templates", "pi_models.json.j2")
    env = jinja2.Environment()
    tpl = env.from_string(open(tpl_path, "r", encoding="utf-8").read())

    rendered_default = json.loads(tpl.render(cluster_ip="100.64.0.1", smol_agent_server_port=8091))
    assert "cluster-local" in rendered_default["providers"]
    assert rendered_default["providers"]["cluster-local"]["baseUrl"] == "http://100.64.0.1:8091/v1"
    assert "strix-halo" not in rendered_default["providers"]

    rendered_strix = json.loads(
        tpl.render(
            cluster_ip="100.64.0.1",
            smol_agent_server_port=8091,
            self_improve_strix_halo_base_url="http://192.168.1.229:8080/v1",
        )
    )
    assert "strix-halo" in rendered_strix["providers"]


def test_nomad_templates_have_prestart_and_poststop_tasks():
    for name in ("self-improve-loop.nomad.j2", "meta-reflect.nomad.j2"):
        path = os.path.join(REPO_ROOT, "ansible", "jobs", name)
        content = open(path, "r", encoding="utf-8").read()
        assert 'hook    = "prestart"' in content
        assert 'task "self-configure"' in content
        assert "self_configure.py" in content
        assert "default('auto')" in content
        assert 'hook    = "poststop"' in content
        assert "safe-outputs-sweeper" in content
        assert "--sweep-dir" in content
        assert "cli.cert.pem" in content
        assert "cli.key.pem" in content
        assert "/cert.pem" not in content
        assert "/key.pem" not in content
