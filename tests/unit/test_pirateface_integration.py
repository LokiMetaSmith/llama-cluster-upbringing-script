"""Tests for the opt-in pirateface swarm-seeding integration.

Covers the safety invariants documented in docs/pirateface_seeding.md:
opt-in defaults, credential-free Nomad job, TLS-invariant job submission,
stdlib-only seeder driver behavior, and additive playbook wiring.
"""

import ast
import json
import os
import re
import subprocess
import sys

import yaml
from jinja2 import Environment, FileSystemLoader

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(BASE_DIR, "..", ".."))
ROLE_DIR = os.path.abspath(os.path.join(REPO_ROOT, "ansible", "roles", "pirateface_seeder"))
TEMPLATE_DIR = os.path.join(ROLE_DIR, "templates")
SEEDER_SCRIPT = os.path.join(ROLE_DIR, "files", "pirateface_seed.py")
SEED_PLAYBOOK = os.path.join(REPO_ROOT, "playbooks", "services", "seed_models_to_ipfs.yaml")
PIRATEFACE_PLAYBOOK = os.path.join(REPO_ROOT, "playbooks", "services", "pirateface_seeding.yaml")

JOB_CONTEXT = {
    "pirateface_job_name": "pirateface-seed",
    "nomad_datacenters": ["dc1"],
    "nomad_namespace": "default",
    "nomad_models_dir": "/opt/unified_fs_backend/models",
    "pirateface_bin_dir": "/usr/local/bin",
    "pirateface_seed_cmd": "seed {repo}",
    "pirateface_seed_budget": "10GiB",
    "pirateface_seed_timeout": 0,
}

FORBIDDEN_TLS_BYPASS = [
    "validate_certs",
    "--insecure",
    "verify=False",
    "CERT_NONE",
    "NODE_TLS_REJECT_UNAUTHORIZED",
]

NOMAD_DAEMON_CERT_REGEX = re.compile(r"NOMAD_CLIENT_(CERT|KEY).*/(cert|key)\.pem")


def _render(template_name, context):
    env = Environment(loader=FileSystemLoader(TEMPLATE_DIR), trim_blocks=True)
    env.filters["to_json"] = json.dumps
    env.filters["to_nice_json"] = lambda obj: json.dumps(obj, indent=4)
    env.globals["lookup"] = lambda *args, **kwargs: "test-controller"
    return env.get_template(template_name).render(context)


def _load_yaml(path):
    with open(path, "r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _iter_tasks(node):
    """Yield every task mapping in an Ansible task list, descending into blocks."""
    if isinstance(node, list):
        for item in node:
            yield from _iter_tasks(item)
    elif isinstance(node, dict):
        yield node
        yield from _iter_tasks(node.get("block", []))


def _make_pf_stub(tmp_path, body, name="pf-stub"):
    stub = tmp_path / name
    stub.write_text("#!/bin/sh\n" + body)
    stub.chmod(0o755)
    return str(stub)


def _run_seeder(args, tmp_path, env_extra=None):
    env = dict(os.environ)
    env["PF_STUB_LOG"] = str(tmp_path / "stub_args.log")
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, SEEDER_SCRIPT] + args,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )


# --- Nomad job template ---------------------------------------------------


def test_seed_job_renders_as_credential_free_batch_job():
    result = _render("pirateface-seed.nomad.j2", JOB_CONTEXT)

    assert 'job "pirateface-seed"' in result
    assert 'type        = "batch"' in result
    assert 'namespace   = "default"' in result
    assert 'datacenters = ["dc1"]' in result
    assert 'driver = "raw_exec"' in result

    # Pinned to the controller node where the models live.
    assert 'attribute = "${attr.unique.hostname}"' in result
    assert 'value     = "test-controller"' in result

    # Seeder invocation points at the credential-free driver and the
    # model-dir state files (never the repo tree).
    assert "/usr/local/bin/pirateface-seed.py" in result
    assert "/opt/unified_fs_backend/models/pirateface/seed_manifest.json" in result
    assert "/opt/unified_fs_backend/models/pirateface/seed_results.jsonl" in result
    assert REPO_ROOT not in result
    assert "llama-cluster" not in result

    # Seeder configuration is passed via task env, not shell interpolation.
    assert 'PF_BIN     = "/usr/local/bin/pf"' in result
    assert 'PF_CMD     = "seed {repo}"' in result
    assert 'PF_BUDGET  = "10GiB"' in result
    assert 'PF_TIMEOUT = "0"' in result

    # Bounded resources (Level 2: must not OOM the node).
    assert "cpu    = 500" in result
    assert "memory = 512" in result


def test_seed_job_template_contains_no_secrets():
    result = _render("pirateface-seed.nomad.j2", JOB_CONTEXT)

    # No env assignment that looks like a credential.
    assert re.search(r"(?i)(token|secret|password|api[_-]?key)\s*=", result) is None
    for needle in ("X-Consul-Token", "NOMAD_CLIENT_", "management_token", "id_rsa", "ssh-"):
        assert needle not in result


# --- Manifest template ----------------------------------------------------


def test_seed_manifest_template_renders_valid_json():
    targets = [
        {"repo": "owner/one", "filename": "a.gguf"},
        {"repo": "owner/two", "filename": "b.gguf"},
    ]
    result = _render("seed_manifest.json.j2", {"pirateface_seed_targets": targets})
    manifest = json.loads(result)
    assert manifest["targets"] == targets


def test_seed_manifest_template_defaults_to_empty_targets():
    result = _render("seed_manifest.json.j2", {})
    assert json.loads(result)["targets"] == []


# --- Seeder driver: static safety properties ------------------------------


def test_seeder_driver_is_stdlib_only():
    with open(SEEDER_SCRIPT, "r", encoding="utf-8") as handle:
        tree = ast.parse(handle.read())

    allowed = {"argparse", "json", "os", "re", "subprocess", "sys", "time"}
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])
    assert imported <= allowed, f"seeder must stay stdlib-only, found: {sorted(imported - allowed)}"


def test_seeder_driver_never_submits_listings():
    with open(SEEDER_SCRIPT, "r", encoding="utf-8") as handle:
        source = handle.read()
    tree = ast.parse(source)

    # No string constant in the code is exactly "submit" (pf submit is the
    # public act we must never invoke); the default command seeds instead.
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert node.value.strip() != "submit", "seeder must never invoke pf submit"
    assert 'or "seed {repo}"' in source


# --- Seeder driver: functional behavior -----------------------------------


def test_seeder_seeds_targets_and_records_results(tmp_path):
    stub = _make_pf_stub(
        tmp_path,
        'echo "args: $@" >> "$PF_STUB_LOG"\n'
        "echo 'listing seeded, infohash 0123456789abcdef0123456789abcdef01234567'\n",
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"targets": [
        {"repo": "owner/repo", "filename": "m.gguf"},
        {"repo": "", "filename": ""},
    ]}))
    results = tmp_path / "results.jsonl"

    proc = _run_seeder(
        ["--manifest", str(manifest), "--results", str(results), "--pf-bin", stub],
        tmp_path,
    )
    assert proc.returncode == 0

    lines = [json.loads(line) for line in results.read_text().splitlines()]
    assert len(lines) == 2
    assert lines[0]["status"] == "seeded"
    assert lines[0]["exit_code"] == 0
    assert lines[0]["infohash"] == "0123456789abcdef0123456789abcdef01234567"
    assert lines[1]["status"] == "missing"

    # The cmd template must substitute the repo into the pf invocation.
    assert "seed owner/repo" in (tmp_path / "stub_args.log").read_text()


def test_seeder_appends_budget_flag(tmp_path):
    stub = _make_pf_stub(tmp_path, 'echo "args: $@" >> "$PF_STUB_LOG"\nexit 0\n')
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"targets": [{"repo": "owner/repo", "filename": "m.gguf"}]}))
    results = tmp_path / "results.jsonl"

    proc = _run_seeder(
        ["--manifest", str(manifest), "--results", str(results),
         "--pf-bin", stub, "--budget", "1GiB"],
        tmp_path,
    )
    assert proc.returncode == 0
    assert "seed owner/repo --budget 1GiB" in (tmp_path / "stub_args.log").read_text()


def test_seeder_records_timeout_as_failure(tmp_path):
    stub = _make_pf_stub(tmp_path, "sleep 5\n")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"targets": [{"repo": "owner/repo", "filename": "m.gguf"}]}))
    results = tmp_path / "results.jsonl"

    proc = _run_seeder(
        ["--manifest", str(manifest), "--results", str(results),
         "--pf-bin", stub, "--timeout", "1"],
        tmp_path,
    )
    assert proc.returncode == 0

    entry = json.loads(results.read_text().splitlines()[0])
    assert entry["status"] == "failed"
    assert entry["detail"] == "timed out"


def test_seeder_records_missing_binary_as_error(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"targets": [{"repo": "owner/repo", "filename": "m.gguf"}]}))
    results = tmp_path / "results.jsonl"

    proc = _run_seeder(
        ["--manifest", str(manifest), "--results", str(results),
         "--pf-bin", "/nonexistent/pf-binary"],
        tmp_path,
    )
    assert proc.returncode == 0

    entry = json.loads(results.read_text().splitlines()[0])
    assert entry["status"] == "error"
    assert "not found" in entry["detail"]


def test_seeder_rejects_malformed_manifest(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"targets": "not-a-list"}')
    results = tmp_path / "results.jsonl"

    proc = _run_seeder(
        ["--manifest", str(manifest), "--results", str(results),
         "--pf-bin", "/nonexistent/pf-binary"],
        tmp_path,
    )
    assert proc.returncode == 2
    assert "invalid manifest" in proc.stderr


def test_seeder_empty_manifest_is_noop(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"targets": []}')
    results = tmp_path / "results.jsonl"

    proc = _run_seeder(
        ["--manifest", str(manifest), "--results", str(results),
         "--pf-bin", "/nonexistent/pf-binary"],
        tmp_path,
    )
    assert proc.returncode == 0
    assert not results.exists()


def test_seeder_emit_consul_maps_and_sanitizes_results(tmp_path):
    results = tmp_path / "results.jsonl"
    results.write_text(
        json.dumps({"repo": "owner/repo name!", "filename": "m.gguf", "status": "seeded"}) + "\n"
        + "{not json at all\n"
        + json.dumps({"filename": "orphan.gguf", "status": "missing"}) + "\n"
    )

    proc = _run_seeder(["--emit-consul", str(results)], tmp_path)
    assert proc.returncode == 0

    mapping = json.loads(proc.stdout)
    assert set(mapping.keys()) == {
        "models/pirateface/owner_repo_name_",
        "models/pirateface/unknown",
    }
    for value in mapping.values():
        assert json.loads(value)["status"] in ("seeded", "missing")


def test_seeder_emit_consul_missing_file_is_empty_mapping(tmp_path):
    proc = _run_seeder(["--emit-consul", str(tmp_path / "absent.jsonl")], tmp_path)
    assert proc.returncode == 0
    assert json.loads(proc.stdout) == {}


# --- Role defaults and task structure -------------------------------------


def test_role_defaults_are_safe_and_pinned():
    defaults = _load_yaml(os.path.join(ROLE_DIR, "defaults", "main.yaml"))

    assert defaults["pirateface_enabled"] is False, "seeding must be opt-in"
    assert re.fullmatch(r"\d+\.\d+\.\d+", str(defaults["pirateface_version"])), \
        "pirateface_version must be pinned to an exact release"
    assert defaults["pirateface_python_version"] == "3.12"
    assert defaults["pirateface_seed_targets"] == []
    assert defaults["pirateface_seed_cmd"] == "seed {repo}"
    assert defaults["pirateface_collect_results"] is False
    assert defaults["pirateface_job_name"] == "pirateface-seed"
    assert defaults["pirateface_consul_prefix"] == "models/pirateface"


def test_nomad_submit_task_uses_cli_cert_env_without_become():
    tasks = _load_yaml(os.path.join(ROLE_DIR, "tasks", "main.yaml"))

    submit = next(
        task for task in _iter_tasks(tasks)
        if task.get("name") == "Submit pirateface seed job"
    )
    # TLS invariant: single source of truth (cli.cert.pem/cli.key.pem via
    # nomad_cli_env), run as target_user — never become, never daemon certs.
    assert submit["environment"] == "{{ nomad_cli_env }}"
    assert submit.get("become") is False
    assert "nomad job run -detach" in submit["ansible.builtin.command"]["cmd"]

    locate_uv = next(
        task for task in _iter_tasks(tasks)
        if task.get("name") == "Locate uv"
    )
    assert locate_uv.get("become") is False, "uv is per-user; must not resolve under root PATH"


def test_integration_files_contain_no_tls_bypasses_or_daemon_cert_refs():
    text_extensions = (".yaml", ".yml", ".j2", ".py", ".cfg", ".md")
    files = [SEED_PLAYBOOK, PIRATEFACE_PLAYBOOK]
    for root, _dirs, names in os.walk(ROLE_DIR):
        for name in names:
            if name.endswith(text_extensions):
                files.append(os.path.join(root, name))

    for path in files:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
        for pattern in FORBIDDEN_TLS_BYPASS:
            assert pattern not in text, f"{path} contains forbidden TLS bypass '{pattern}'"
        assert NOMAD_DAEMON_CERT_REGEX.search(text) is None, \
            f"{path} must not point Nomad CLI env at daemon cert.pem/key.pem"


# --- Additive playbook wiring ---------------------------------------------


def test_seed_models_playbook_wiring_is_additive_and_opt_in():
    plays = _load_yaml(SEED_PLAYBOOK)
    play = plays[0]

    # Primary distribution path untouched.
    role_names = [role["role"] if isinstance(role, dict) else role for role in play["roles"]]
    assert "seed_models" in role_names

    # Pirateface is wired as an opt-in post_task only.
    post_tasks = play.get("post_tasks", [])
    pirateface = next(
        task for task in post_tasks
        if isinstance(task, dict)
        and task.get("ansible.builtin.include_role", {}).get("name") == "pirateface_seeder"
    )
    assert "pirateface_enabled" in pirateface["when"]


def test_standalone_playbook_has_no_play_level_become():
    plays = _load_yaml(PIRATEFACE_PLAYBOOK)
    assert len(plays) == 1
    play = plays[0]

    role_names = [role["role"] if isinstance(role, dict) else role for role in play["roles"]]
    assert "pirateface_seeder" in role_names
    # Least privilege: the role uses per-task become; no play-level become.
    assert "become" not in play


def test_docs_and_role_index_reference_the_integration():
    docs_index = os.path.join(REPO_ROOT, "docs", "README.md")
    roles_index = os.path.join(REPO_ROOT, "ansible", "roles", "README.md")
    doc = os.path.join(REPO_ROOT, "docs", "pirateface_seeding.md")

    assert os.path.exists(doc)
    with open(docs_index, "r", encoding="utf-8") as handle:
        assert "pirateface_seeding.md" in handle.read()
    with open(roles_index, "r", encoding="utf-8") as handle:
        assert "pirateface_seeder" in handle.read()