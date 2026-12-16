"""Tests for the opt-in pirateface swarm-seeding integration.

Covers the safety invariants documented in docs/pirateface_seeding.md:
opt-in defaults, credential-free Nomad job, TLS-invariant job submission,
the libtorrent-based seeder's static safety properties + stdlib helpers,
and additive playbook wiring.

The seeder no longer shells out to `pf seed` (which required a running
torrent client). It talks to the Pirate Face API read-only and seeds
directly via libtorrent, so these tests focus on the invariants that must
hold regardless of the engine: no secrets in the job spec, GET-only API
access, never submitting listings, stdlib-only top level (libtorrent loads
lazily so the Ansible collect step runs under a plain system Python), and
PF-standard infohash conformance (verified against canonical hybrid when a
libtorrent-capable interpreter is present).
"""

import ast
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
from unittest import mock

import pytest
import yaml
from jinja2 import Environment, FileSystemLoader

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(BASE_DIR, "..", ".."))
ROLE_DIR = os.path.abspath(os.path.join(REPO_ROOT, "ansible", "roles", "pirateface_seeder"))
TEMPLATE_DIR = os.path.join(ROLE_DIR, "templates")
ROLE_FILES_DIR = os.path.join(ROLE_DIR, "files")
SEEDER_SCRIPT = os.path.join(ROLE_FILES_DIR, "pirateface_seed.py")
SEED_PLAYBOOK = os.path.join(REPO_ROOT, "playbooks", "services", "seed_models_to_ipfs.yaml")
PIRATEFACE_PLAYBOOK = os.path.join(REPO_ROOT, "playbooks", "services", "pirateface_seeding.yaml")

JOB_CONTEXT = {
    "pirateface_job_name": "pirateface-seed",
    "nomad_datacenters": ["dc1"],
    "nomad_namespace": "default",
    "nomad_models_dir": "/opt/unified_fs_backend/models",
    "pirateface_models_dir": "/opt/unified_fs_backend/models",
    "pirateface_staging_dir": "/opt/unified_fs_backend/models/pirateface/staging",
    "pirateface_api": "https://pirateface.co",
    "pirateface_seed_timeout": 0,
    "pirateface_max_runtime": 0,
    "pirateface_enable_dht": True,
    "pirateface_fetch_missing": True,
    "pirateface_key_file": "/etc/pirateface/api_key",
    "pirateface_seed_cpu": 1000,
    "pirateface_seed_memory_mb": 2048,
    # Required: the role resolves this from the pf shim shebang (the env
    # python that bundles libtorrent).
    "pirateface_env_python": "/opt/uv-tools/pirateface/bin/python",
    "target_user": "pipecatapp",
    # PF-standard IPFS web-seed bridge (BEP 19) + static listen port.
    "pirateface_listen_port": 6881,
    "pirateface_ipfs_api": "/ip4/127.0.0.1/tcp/5001",
    "pirateface_gateway_base": "http://10.0.0.5:8092",
    "pirateface_public_gateway_url": "",
    "pirateface_pin_tracking_file": "/opt/unified_fs_backend/models/pirateface/ipfs_pins.txt",
}

FORBIDDEN_TLS_BYPASS = [
    "validate_certs",
    "--insecure",
    "verify=False",
    "CERT_NONE",
    "NODE_TLS_REJECT_UNAUTHORIZED",
]

NOMAD_DAEMON_CERT_REGEX = re.compile(r"NOMAD_CLIENT_(CERT|KEY).*/(cert|key)\.pem")

# Top-level (module-scope) imports of the seeder must all be stdlib so the
# Ansible collect step (`--emit-consul`) runs under a plain system Python.
# libtorrent / pirateface.seed.hybrid are imported lazily inside functions.
ALLOWED_TOP_LEVEL_IMPORTS = {
    "argparse", "hashlib", "json", "os", "re", "signal", "sys", "time",
    "urllib", "warnings",
}

# Candidate interpreters that bundle libtorrent (the pirateface uv-tool env).
# Used by the guarded infohash-conformance integration test; skipped when
# none is present (e.g. a bare CI checkout without the tool env installed).
PF_ENV_PYTHON_CANDIDATES = [
    os.path.expanduser("~/.local/share/uv/tools/pirateface/bin/python"),
    "/opt/uv-tools/pirateface/bin/python",
]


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


def _run_seeder(args, env_extra=None):
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, SEEDER_SCRIPT] + args,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )


def _load_seeder_module():
    """Import the seeder as a module (top level is stdlib-only, so safe)."""
    spec = importlib.util.spec_from_file_location("pirateface_seed_under_test", SEEDER_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _find_pf_env_python():
    """Return a python that can import libtorrent, else None."""
    for candidate in PF_ENV_PYTHON_CANDIDATES:
        if os.path.exists(candidate):
            probe = subprocess.run(
                [candidate, "-c", "import libtorrent"],
                capture_output=True, timeout=60,
            )
            if probe.returncode == 0:
                return candidate
    return None


@pytest.fixture(scope="module")
def seeder_mod():
    return _load_seeder_module()


# --- Nomad job template ---------------------------------------------------


def test_seed_job_renders_as_credential_free_batch_job():
    result = _render("pirateface-seed.nomad.j2", JOB_CONTEXT)

    assert 'job "pirateface-seed"' in result
    assert 'type        = "batch"' in result
    assert 'namespace   = "default"' in result
    assert 'datacenters = ["dc1"]' in result
    assert 'driver = "raw_exec"' in result

    # Runs as the unprivileged job user (ipfs role precedent), never root.
    assert re.search(r'user\s*=\s*"pipecatapp"', result)

    # Worker-scheduled via distinct_hosts + static port + disk gate (never pinned to controller).
    assert "attr.unique.hostname" not in result
    assert 'port "bt"' in result
    assert re.search(r"static\s*=\s*6881", result)
    assert 'operator = "distinct_hosts"' in result
    assert 'value    = "true"' in result

    with open(os.path.join(ROLE_DIR, "templates", "pirateface-seed.nomad.j2"), "r", encoding="utf-8") as handle:
        raw_tpl = handle.read()
    assert "6881" not in raw_tpl

    # Runs under the pirateface env python (bundles libtorrent), invoking the
    # credential-free seeder against model-dir state files (never the repo).
    assert 'command = "/opt/uv-tools/pirateface/bin/python"' in result
    assert re.search(r'args\s*=\s*\["/usr/local/bin/pirateface-seed\.py"\]', result)
    assert "/opt/unified_fs_backend/models/pirateface/seed_manifest.json" in result
    assert "/opt/unified_fs_backend/models/pirateface/seed_results.jsonl" in result
    assert REPO_ROOT not in result
    assert "llama-cluster" not in result

    # Seeder configuration is passed via task env, not shell interpolation.
    assert re.search(r'PF_TIMEOUT\s*=\s*"0"', result)
    assert re.search(r'PF_ENABLE_DHT\s*=\s*"1"', result)
    assert re.search(r'PF_FETCH_MISSING\s*=\s*"1"', result)
    assert re.search(r'PF_API\s*=\s*"https://pirateface\.co"', result)

    # Bounded resources (Level 2: must not OOM or exhaust disk on the node).
    assert re.search(r'cpu\s*=\s*1000', result)
    assert re.search(r'memory\s*=\s*2048', result)
    assert re.search(r'disk\s*=\s*5120', result)


def test_seed_job_template_contains_no_secrets():
    result = _render("pirateface-seed.nomad.j2", JOB_CONTEXT)

    # The account key is referenced by PATH only (PF_KEY_FILE); no env
    # assignment carries credential bytes.
    assert "PF_KEY_FILE" in result
    assert re.search(r"(?i)(token|secret|password|api[_-]?key)\s*=", result) is None
    for needle in ("X-Consul-Token", "NOMAD_CLIENT_", "management_token", "id_rsa", "ssh-"):
        assert needle not in result


def test_seed_job_wires_ipfs_web_seed_env():
    """The PF-standard IPFS web-seed bridge (BEP 19) + static listen port must
    be passed to the seeder through task env (never shell interpolation)."""
    result = _render("pirateface-seed.nomad.j2", JOB_CONTEXT)

    # Static listen port + node-local IPFS daemon API are wired through.
    assert re.search(r'PF_LISTEN_PORT\s*=\s*"6881"', result)
    assert re.search(r'PF_IPFS_API\s*=\s*"/ip4/127\.0\.0\.1/tcp/5001"', result)
    # Internal gateway base populates web_seeds; the public gateway defaults to
    # empty so the torrent url-list is only injected on a deliberate choice.
    assert re.search(r'PF_GATEWAY_BASE\s*=\s*"http://10\.0\.0\.5:8092"', result)
    assert re.search(r'PF_PUBLIC_GATEWAY_URL\s*=\s*""', result)
    # Pin-tracking file keeps scripts/ipfs_cleanup.sh from GCing active DAGs.
    assert re.search(
        r'PF_PIN_TRACKING_FILE\s*=\s*"/opt/unified_fs_backend/models/pirateface/ipfs_pins\.txt"',
        result)


def test_seed_job_web_seed_env_has_safe_fallbacks():
    """With the bridge variables unset the template must still render, falling
    back to libtorrent's default port, the node-local daemon, and no public
    gateway (so no url-list injection)."""
    minimal = dict(JOB_CONTEXT)
    for key in ("pirateface_ipfs_api",
                "pirateface_gateway_base", "pirateface_public_gateway_url",
                "pirateface_pin_tracking_file"):
        minimal.pop(key, None)
    result = _render("pirateface-seed.nomad.j2", minimal)

    assert re.search(r'PF_LISTEN_PORT\s*=\s*"6881"', result)
    assert re.search(r'PF_IPFS_API\s*=\s*"/ip4/127\.0\.0\.1/tcp/5001"', result)
    assert re.search(r'PF_PUBLIC_GATEWAY_URL\s*=\s*""', result)
    # Pin file defaults under the model store even when unset.
    assert "ipfs_pins.txt" in result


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


def test_seeder_top_level_imports_are_stdlib_only():
    with open(SEEDER_SCRIPT, "r", encoding="utf-8") as handle:
        tree = ast.parse(handle.read())

    top_level = set()
    for node in tree.body:  # module scope only; nested imports are lazy
        if isinstance(node, ast.Import):
            top_level.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level.add(node.module.split(".")[0])
    extra = top_level - ALLOWED_TOP_LEVEL_IMPORTS
    assert not extra, f"non-stdlib top-level imports found: {sorted(extra)}"


def test_libtorrent_and_pirateface_are_imported_lazily():
    with open(SEEDER_SCRIPT, "r", encoding="utf-8") as handle:
        source = handle.read()
    tree = ast.parse(source)

    # No module-scope import of libtorrent/pirateface (they must load lazily
    # so the Ansible collect step runs under a plain system Python).
    for node in tree.body:
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            continue
        for name in names:
            assert not name.startswith(("libtorrent", "pirateface")), \
                "libtorrent/pirateface must be imported lazily inside functions"

    # ...but they are imported somewhere (inside the seeding functions).
    assert "import libtorrent" in source
    assert "pirateface.seed" in source


def test_seeder_never_submits_and_issues_only_gets():
    with open(SEEDER_SCRIPT, "r", encoding="utf-8") as handle:
        source = handle.read()
    tree = ast.parse(source)

    # No string constant is exactly "submit" (pf submit is the public act we
    # must never invoke); the seeder only seeds existing listings.
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert node.value.strip() != "submit", "seeder must never submit listings"

    # Every urllib Request is a GET: no request carries a body or method.
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "Request":
                for keyword in node.keywords:
                    assert keyword.arg not in ("data", "method"), \
                        "seeder must only issue GET requests (read-only API)"


# --- Seeder driver: stdlib helpers ----------------------------------------


def test_sha256_of_matches_hashlib(seeder_mod, tmp_path):
    target = tmp_path / "f.bin"
    target.write_bytes(b"hello world")
    assert seeder_mod.sha256_of(str(target)) == hashlib.sha256(b"hello world").hexdigest()


def test_find_model_file_locates_by_basename(seeder_mod, tmp_path):
    nested = tmp_path / "llm" / "sub"
    nested.mkdir(parents=True)
    (nested / "model.gguf").write_bytes(b"x")
    assert seeder_mod.find_model_file(str(tmp_path), "model.gguf") == str(nested / "model.gguf")
    assert seeder_mod.find_model_file(str(tmp_path), "absent.gguf") is None


def test_find_model_file_bounds_search_depth(seeder_mod, tmp_path):
    deep = tmp_path
    for i in range(5):  # well beyond MAX_MODEL_SEARCH_DEPTH
        deep = deep / f"d{i}"
    deep.mkdir(parents=True)
    (deep / "deep.gguf").write_bytes(b"x")
    assert seeder_mod.find_model_file(str(tmp_path), "deep.gguf") is None


def test_hardlink_shares_inode_on_same_filesystem(seeder_mod, tmp_path):
    src = tmp_path / "src.bin"
    src.write_bytes(b"data")
    dst = tmp_path / "dst.bin"
    seeder_mod.hardlink(str(src), str(dst))
    assert dst.read_bytes() == b"data"
    assert os.stat(str(src)).st_ino == os.stat(str(dst)).st_ino


def test_load_api_key_resolution_order(seeder_mod, tmp_path, monkeypatch):
    monkeypatch.delenv("PIRATEFACE_KEY", raising=False)
    # explicit argument wins
    assert seeder_mod.load_api_key(explicit_key="pfct_explicit") == "pfct_explicit"
    # environment next
    monkeypatch.setenv("PIRATEFACE_KEY", "pfct_env")
    assert seeder_mod.load_api_key() == "pfct_env"
    # key file fallback
    monkeypatch.delenv("PIRATEFACE_KEY")
    key_file = tmp_path / "key"
    key_file.write_text("pfct_file\n")
    assert seeder_mod.load_api_key(key_file=str(key_file)) == "pfct_file"
    # absent file -> empty (graceful unattributed seeding)
    assert seeder_mod.load_api_key(key_file=str(tmp_path / "absent")) == ""


def test_build_consul_mapping_sanitizes_and_skips_bad_lines(seeder_mod, tmp_path):
    results = tmp_path / "r.jsonl"
    results.write_text(
        json.dumps({"repo": "owner/repo name!", "status": "seeding"}) + "\n"
        + "not json at all\n"
        + json.dumps({"filename": "orphan.gguf", "status": "error"}) + "\n"
    )
    mapping = seeder_mod.build_consul_mapping(str(results))
    assert set(mapping.keys()) == {
        "models/pirateface/owner_repo_name_",
        "models/pirateface/unknown",
    }


# --- Seeder driver: CLI behavior (stdlib-only paths) ----------------------


def test_seeder_rejects_malformed_manifest(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"targets": "not-a-list"}')
    results = tmp_path / "results.jsonl"

    proc = _run_seeder(["--manifest", str(manifest), "--results", str(results)])
    assert proc.returncode == 2
    assert "invalid manifest" in proc.stderr


def test_seeder_empty_manifest_is_noop(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"targets": []}')
    results = tmp_path / "results.jsonl"

    proc = _run_seeder(["--manifest", str(manifest), "--results", str(results)])
    assert proc.returncode == 0
    assert not results.exists()


def test_seeder_emit_consul_maps_and_sanitizes_results(tmp_path):
    results = tmp_path / "results.jsonl"
    results.write_text(
        json.dumps({"repo": "owner/repo name!", "filename": "m.gguf", "status": "seeding"}) + "\n"
        + "{not json at all\n"
        + json.dumps({"filename": "orphan.gguf", "status": "error"}) + "\n"
    )

    proc = _run_seeder(["--emit-consul", str(results)])
    assert proc.returncode == 0

    mapping = json.loads(proc.stdout)
    assert set(mapping.keys()) == {
        "models/pirateface/owner_repo_name_",
        "models/pirateface/unknown",
    }
    for value in mapping.values():
        assert json.loads(value)["status"] in ("seeding", "error")


def test_seeder_emit_consul_missing_file_is_empty_mapping(tmp_path):
    proc = _run_seeder(["--emit-consul", str(tmp_path / "absent.jsonl")])
    assert proc.returncode == 0
    assert json.loads(proc.stdout) == {}


# --- Seeder driver: PF-standard infohash conformance ----------------------


def test_seeder_infohash_matches_canonical_hybrid():
    """The seeder's v1/v2 infohash functions must agree with pirateface's
    canonical PACKING_SPEC implementation (hybrid.build). Requires a
    libtorrent-capable interpreter; skipped otherwise."""
    pf_python = _find_pf_env_python()
    if pf_python is None:
        pytest.skip("no libtorrent-capable interpreter (pirateface tool env) available")

    snippet = (
        "import sys, os, tempfile\n"
        f"sys.path.insert(0, {ROLE_FILES_DIR!r})\n"
        "import pirateface_seed as ps\n"
        "from pirateface.seed import hybrid\n"
        "d = tempfile.mkdtemp()\n"
        "root = os.path.join(d, 'golden')\n"
        "os.makedirs(os.path.join(root, 'a'))\n"
        "open(os.path.join(root, 'a', 'b'), 'wb').write(b'x' * 16385)\n"
        "open(os.path.join(root, 'a.txt'), 'wb').write(b'hello')\n"
        "tb, v1, v2 = hybrid.build(root, trackers=ps.DEFAULT_TRACKERS)\n"
        "assert ps.v1_infohash(tb) == v1, (ps.v1_infohash(tb), v1)\n"
        "assert ps.v2_infohash(tb) == v2, (ps.v2_infohash(tb), v2)\n"
        "wt1, wt2 = ps.build_pfspec_torrent(root)[1:]\n"
        "assert (wt1, wt2) == (v1, v2)\n"
        "print('OK')\n"
    )
    proc = subprocess.run(
        [pf_python, "-c", snippet], capture_output=True, text=True, timeout=180,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout


# --- IPFS web-seed bridge (BEP 19) ----------------------------------------


def test_build_web_seeds_pure_function(seeder_mod):
    assert seeder_mod.build_web_seeds(
        "bafyroot", "http://10.0.0.5:8092") == ["http://10.0.0.5:8092/ipfs/bafyroot/"]
    # A trailing slash on the gateway base must not produce a double slash.
    assert seeder_mod.build_web_seeds(
        "bafyroot", "http://10.0.0.5:8092/") == ["http://10.0.0.5:8092/ipfs/bafyroot/"]
    # Missing inputs degrade to no web seeds (never block seeding).
    assert seeder_mod.build_web_seeds("", "http://10.0.0.5:8092") == []
    assert seeder_mod.build_web_seeds("bafyroot", "") == []
    assert seeder_mod.build_web_seeds(None, None) == []


def test_record_ipfs_pin_appends_idempotently(seeder_mod, tmp_path):
    pin_file = tmp_path / "sub" / "pins.txt"  # parent dir does not exist yet
    seeder_mod.record_ipfs_pin(str(pin_file), "bafyroot1")
    seeder_mod.record_ipfs_pin(str(pin_file), "bafyroot2")
    seeder_mod.record_ipfs_pin(str(pin_file), "bafyroot1")  # duplicate ignored
    assert pin_file.read_text().split() == ["bafyroot1", "bafyroot2"]
    # No-op inputs are ignored.
    seeder_mod.record_ipfs_pin("", "bafyroot3")
    seeder_mod.record_ipfs_pin(str(pin_file), "")
    assert pin_file.read_text().split() == ["bafyroot1", "bafyroot2"]


def test_build_ipfs_dag_requires_api_and_existing_dir(seeder_mod, tmp_path):
    staged = tmp_path / "Qwen"
    staged.mkdir()
    # No API addr -> no bridge (the feature is opt-in).
    assert seeder_mod.build_ipfs_dag(str(staged), "") is None
    assert seeder_mod.build_ipfs_dag(str(staged), None) is None
    # Missing staged tree -> no bridge.
    assert seeder_mod.build_ipfs_dag(
        str(tmp_path / "absent"), "/ip4/127.0.0.1/tcp/5001") is None


def test_build_ipfs_dag_parses_root_cid(seeder_mod, tmp_path):
    staged = tmp_path / "Qwen"
    staged.mkdir()
    # `ipfs add -r -Q` prints one line per object; the root directory is last.
    fake_stdout = "bafyfile1  /s/Qwen/a.gguf\nbafyfile2  /s/Qwen/b.gguf\nbafyROOT  /s/Qwen\n"
    fake_proc = mock.Mock(returncode=0, stdout=fake_stdout, stderr="")
    with mock.patch("subprocess.run", return_value=fake_proc) as run_mock:
        cid = seeder_mod.build_ipfs_dag(str(staged), "/ip4/127.0.0.1/tcp/5001")
    assert cid == "bafyROOT"
    argv = run_mock.call_args[0][0]
    assert argv[:3] == ["ipfs", "--api", "/ip4/127.0.0.1/tcp/5001"]
    assert "--nocopy" in argv  # reference staged files, don't duplicate them
    assert "-r" in argv  # recursive: the tree becomes a directory DAG


def test_build_ipfs_dag_returns_none_on_daemon_failure(seeder_mod, tmp_path):
    staged = tmp_path / "Qwen"
    staged.mkdir()
    fake_proc = mock.Mock(returncode=1, stdout="", stderr="daemon not running")
    with mock.patch("subprocess.run", return_value=fake_proc):
        assert seeder_mod.build_ipfs_dag(
            str(staged), "/ip4/127.0.0.1/tcp/5001") is None


def test_inject_url_list_preserves_infohash():
    """BEP 19 url-list is a top-level key, so injecting web seeds must not
    change the v1/v2 infohash (the torrent still matches the PF listing).
    Requires a libtorrent-capable interpreter; skipped otherwise."""
    pf_python = _find_pf_env_python()
    if pf_python is None:
        pytest.skip("no libtorrent-capable interpreter (pirateface tool env) available")

    snippet = (
        "import sys, os, tempfile\n"
        f"sys.path.insert(0, {ROLE_FILES_DIR!r})\n"
        "import pirateface_seed as ps\n"
        "from pirateface.seed import hybrid\n"
        "import libtorrent as lt\n"
        "d = tempfile.mkdtemp()\n"
        "root = os.path.join(d, 'golden')\n"
        "os.makedirs(root)\n"
        "open(os.path.join(root, 'a.bin'), 'wb').write(b'x' * 16385)\n"
        "tb, v1, v2 = hybrid.build(root, trackers=ps.DEFAULT_TRACKERS)\n"
        "url = 'http://10.0.0.5:8092/ipfs/bafyroot/'\n"
        "out = ps.inject_url_list(tb, [url])\n"
        "assert ps.v1_infohash(out) == v1, (ps.v1_infohash(out), v1)\n"
        "assert ps.v2_infohash(out) == v2\n"
        "dec = lt.bdecode(out)\n"
        "assert dec[b'url-list'] == [url.encode()], dec.get(b'url-list')\n"
        # Re-injecting the same URL must dedupe, not duplicate.
        "out2 = ps.inject_url_list(out, [url])\n"
        "assert lt.bdecode(out2)[b'url-list'] == [url.encode()]\n"
        # An empty URL list leaves the torrent untouched.
        "assert ps.inject_url_list(tb, []) == tb\n"
        "print('OK')\n"
    )
    proc = subprocess.run(
        [pf_python, "-c", snippet], capture_output=True, text=True, timeout=180,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout


def test_seeder_static_listen_port_applied():
    """The PF-standard static listen port must be applied via listen_interfaces
    in the libtorrent session constructor (the only mechanism that works in
    libtorrent 2.x). Requires a libtorrent-capable interpreter; skipped
    otherwise."""
    pf_python = _find_pf_env_python()
    if pf_python is None:
        pytest.skip("no libtorrent-capable interpreter (pirateface tool env) available")

    snippet = (
        "import sys, os, tempfile\n"
        f"sys.path.insert(0, {ROLE_FILES_DIR!r})\n"
        "import pirateface_seed as ps\n"
        "d = tempfile.mkdtemp()\n"
        "s = ps.Seeder(d, d, enable_dht=False, listen_port=6889)\n"
        "assert s.session.listen_port() == 6889, s.session.listen_port()\n"
        "print('OK')\n"
    )
    proc = subprocess.run(
        [pf_python, "-c", snippet], capture_output=True, text=True, timeout=180,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout


def test_ipfs_cleanup_protects_pirateface_pin_file():
    """scripts/ipfs_cleanup.sh must treat the seeder's pinned IPFS root CIDs as
    active so live web-seed DAGs are never garbage-collected. Without this the
    cleanup script (which only greps /opt/nomad/models, group_vars and ansible)
    would unpin+GC the seeder's IPFS DAGs out from under the swarm."""
    cleanup_script = os.path.join(REPO_ROOT, "scripts", "ipfs_cleanup.sh")
    with open(cleanup_script, "r", encoding="utf-8") as handle:
        text = handle.read()
    # The seeder's pin-tracking file + results JSONL must be scanned for CIDs.
    assert "PIRATEFACE_PIN_FILES" in text
    assert "ipfs_pins.txt" in text
    assert "seed_results.jsonl" in text


# --- Role defaults and task structure -------------------------------------


def test_role_defaults_are_safe_and_pinned():
    defaults = _load_yaml(os.path.join(ROLE_DIR, "defaults", "main.yaml"))

    assert defaults["pirateface_enabled"] is False, "seeding must be opt-in"
    assert re.fullmatch(r"\d+\.\d+\.\d+", str(defaults["pirateface_version"])), \
        "pirateface_version must be pinned to an exact release"
    assert defaults["pirateface_python_version"] == "3.12"
    assert defaults["pirateface_seed_targets"] == []
    assert defaults["pirateface_collect_results"] is False
    assert defaults["pirateface_job_name"] == "pirateface-seed"
    assert defaults["pirateface_consul_prefix"] == "models/pirateface"
    assert defaults["pirateface_seeder_group"] == "worker_nodes"
    assert defaults["pirateface_seeder_disk_mb"] == 5120

    # libtorrent seeder configuration
    assert defaults["pirateface_api"] == "https://pirateface.co"
    assert defaults["pirateface_enable_dht"] is True
    assert defaults["pirateface_fetch_missing"] is True
    # The managed CPython must live in a world-readable path so the
    # unprivileged job user can execute the env python that carries libtorrent.
    assert defaults["pirateface_python_install_dir"] == "/opt/uv-python"

    # The old pf-shellout knobs are gone (the seeder no longer invokes pf).
    assert "pirateface_seed_cmd" not in defaults
    assert "pirateface_seed_budget" not in defaults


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


def test_role_installs_python_into_world_readable_dir():
    tasks = _load_yaml(os.path.join(ROLE_DIR, "tasks", "main.yaml"))

    install = next(
        task for task in _iter_tasks(tasks)
        if task.get("name") == "Install pinned pirateface CLI via uv tool"
    )
    env = install.get("environment", {})
    assert env.get("UV_PYTHON_INSTALL_DIR") == "{{ pirateface_python_install_dir }}"

    # The tool env (and managed python) are made world-readable so the job
    # user can traverse them.
    names = {task.get("name") for task in _iter_tasks(tasks)}
    assert "Make pirateface tool env world-readable for the job user" in names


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
    assert play["hosts"] == "{{ pirateface_seeder_group | default('worker_nodes') }}"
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