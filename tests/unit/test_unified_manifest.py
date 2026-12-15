"""Unit tests for the unified distribution manifest (stage 3a).

The manifest is the single source of truth mapping a model to
{ipfs_cid, bt_infohash, magnet} so IPFS (internal) and BitTorrent (swarm) can
serve the same bytes. These tests lock in the safety + merge semantics:
no TLS bypass, stdlib-only, additive merges that never clobber each other.
"""
import ast
import importlib.util
import json
import os
import urllib.error

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
MANIFEST_SCRIPT = os.path.join(
    REPO_ROOT, "ansible", "roles", "seed_models", "files", "unified_manifest.py")


def _load_manifest_module():
    """Load the role script directly — it is not an importable package."""
    spec = importlib.util.spec_from_file_location(
        "unified_manifest_under_test", MANIFEST_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def um():
    return _load_manifest_module()


@pytest.fixture
def fake_consul(um, monkeypatch):
    """Patch the low-level Consul request with an in-memory store."""
    store = {}

    def fake_request(key, method="GET", value=None, **kwargs):
        if method == "GET":
            if key in store:
                return 200, store[key]
            raise urllib.error.HTTPError(key, 404, "Not Found", {}, None)
        if method == "PUT":
            store[key] = value
            return 200, "true"
        raise AssertionError("unexpected method %s" % method)

    monkeypatch.setattr(um, "_request", fake_request)
    return store


# ---------------------------------------------------------------------------
# Static safety guarantees
# ---------------------------------------------------------------------------

def test_source_has_no_tls_bypass():
    src = open(MANIFEST_SCRIPT, encoding="utf-8").read()
    for banned in ("CERT_NONE", "check_hostname = False", "check_hostname=False",
                   "_create_unverified_context"):
        assert banned not in src, "TLS bypass pattern present: %s" % banned


def test_source_is_stdlib_only():
    """The module must import under pipecatapp venv, system python, and the
    pirateface uv-tool env alike — so it may only use the standard library."""
    tree = ast.parse(open(MANIFEST_SCRIPT, encoding="utf-8").read())
    allowed_roots = {"argparse", "json", "os", "re", "ssl", "sys", "time", "urllib"}
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    imported -= {"__future__"}
    assert imported <= allowed_roots, \
        "non-stdlib imports: %s" % (imported - allowed_roots)


# ---------------------------------------------------------------------------
# Key / record helpers
# ---------------------------------------------------------------------------

def test_sanitize(um):
    assert um.sanitize("jc-builds/Qwen3.5-9B-Q4_K_M-GGUF") == \
        "jc-builds_Qwen3.5-9B-Q4_K_M-GGUF"
    assert um.sanitize("a b/c:d") == "a_b_c_d"
    assert um.sanitize(None) == ""


def test_build_magnet_basic(um):
    magnet = um.build_magnet(
        "F5387C0C564D115F0579526248125450C15AA313",
        name="Qwen3.5-9B",
        trackers=["udp://tracker.pirateface.co:6969/announce"],
        web_seeds=["http://gw/ipfs/bafy123/"],
    )
    assert magnet.startswith("magnet:?xt=urn:btih:f5387c0c564d115f0579526248125450c15aa313")
    assert "dn=Qwen3.5-9B" in magnet
    assert "tr=udp" in magnet
    assert "ws=http" in magnet


def test_build_magnet_empty_infohash(um):
    assert um.build_magnet("") == ""
    assert um.build_magnet(None) == ""


def test_build_record_derives_magnet(um):
    record = um.build_record(name="Qwen", bt_infohash="abc123",
                             web_seeds=["http://gw/"])
    assert record["magnet"].startswith("magnet:?xt=urn:btih:abc123")
    assert record["name"] == "Qwen"


def test_build_record_defaults(um):
    record = um.build_record()
    assert record["name"] == ""
    assert record["repo"] == ""
    assert record["ipfs_cid"] == ""
    assert record["magnet"] == ""
    assert record["web_seeds"] == []
    assert record["files"] == []


# ---------------------------------------------------------------------------
# Consul I/O safety
# ---------------------------------------------------------------------------

def test_ssl_context_requires_ca(um, tmp_path):
    missing = str(tmp_path / "no-such-ca.pem")
    with pytest.raises(um.ManifestError):
        um._ssl_context(ca_path=missing)


def test_consul_get_returns_none_on_404(um, fake_consul):
    assert um.consul_get("models/unified/absent") is None


def test_consul_put_raises_on_non_200(um, monkeypatch):
    monkeypatch.setattr(
        um, "_request",
        lambda key, method="GET", value=None, **kw: (500, ""))
    with pytest.raises(um.ManifestError):
        um.consul_put("models/unified/x", "v")


def test_read_manifest_bad_json_returns_none(um, monkeypatch):
    monkeypatch.setattr(
        um, "_request",
        lambda key, method="GET", value=None, **kw: (200, "not-json{"))
    assert um.read_manifest("x") is None


# ---------------------------------------------------------------------------
# Merge semantics (the whole point of a single source of truth)
# ---------------------------------------------------------------------------

def test_write_manifest_merges_without_clobbering(um, fake_consul):
    um.write_manifest("repo", "x", {"ipfs_cid": "bafy123"})
    um.write_manifest("repo", "x", {"bt_infohash": "abc",
                                 "magnet": "magnet:?xt=urn:btih:abc"})
    record = um.read_manifest("repo", "x")
    assert record["ipfs_cid"] == "bafy123"      # IPFS field survived
    assert record["bt_infohash"] == "abc"       # torrent field added
    assert record["magnet"] == "magnet:?xt=urn:btih:abc"
    assert "updated" in record


def test_write_manifest_ignores_stray_fields(um, fake_consul):
    um.write_manifest("repo", "x", {"ipfs_cid": "bafy", "evil_field": "nope"})
    record = um.read_manifest("repo", "x")
    assert "evil_field" not in record
    assert record["ipfs_cid"] == "bafy"


def test_write_manifest_normalises_to_canonical_fields(um, fake_consul):
    um.write_manifest("repo", "x", {"name": "n", "ipfs_cid": "c"})
    record = um.read_manifest("repo", "x")
    for field in um.RECORD_FIELDS:
        assert field in record, "missing canonical field: %s" % field


# ---------------------------------------------------------------------------
# Resolve (the shape unified_download.py / unified_fs_agent.py consume)
# ---------------------------------------------------------------------------

def test_resolve_shape(um, fake_consul):
    um.write_manifest("repo", "x", {"ipfs_cid": "bafy", "bt_infohash": "abc",
                                 "magnet": "magnet:?xt=urn:btih:abc",
                                 "web_seeds": ["http://gw/"]})
    resolved = um.resolve("repo", "x")
    assert resolved["ipfs_cid"] == "bafy"
    assert resolved["bt_infohash"] == "abc"
    assert resolved["magnet"] == "magnet:?xt=urn:btih:abc"
    assert resolved["web_seeds"] == ["http://gw/"]
    assert resolved["record"]["ipfs_cid"] == "bafy"


def test_resolve_missing_returns_none(um, fake_consul):
    assert um.resolve("does-not-exist") is None


def test_manifest_key_disambiguates_repos(um):
    # BEST_PRACTICES collision guard: the same filename in two repos must not
    # share a key, or an additive merge would clobber the other repo's record.
    k_llama = um.manifest_key("owner/llama", "config.json")
    k_mistral = um.manifest_key("owner/mistral", "config.json")
    assert k_llama != k_mistral
    assert k_llama == "models/unified/owner_llama/config.json"
    assert k_mistral == "models/unified/owner_mistral/config.json"


def test_same_filename_different_repos_no_clobber(um, fake_consul):
    um.write_manifest("owner/llama", "config.json", {"ipfs_cid": "cid-llama"})
    um.write_manifest("owner/mistral", "config.json", {"ipfs_cid": "cid-mistral"})
    assert um.read_manifest("owner/llama", "config.json")["ipfs_cid"] == "cid-llama"
    assert um.read_manifest("owner/mistral", "config.json")["ipfs_cid"] == "cid-mistral"


def test_trust_constants_are_fixed(um):
    # BEST_PRACTICES §4: the CA + endpoint are explicit constants, never env
    # overrides or the system trust store. Guard against re-introducing reads.
    assert um.DEFAULT_CA_PATH == "/etc/consul.d/ca.pem"
    assert um.DEFAULT_CONSUL_ADDR == "https://127.0.0.1:8501"
    assert um.DEFAULT_TOKEN_PATH == "/etc/consul.d/management_token"


# ---------------------------------------------------------------------------
# CLI (credentialed operations)
# ---------------------------------------------------------------------------

def test_cli_build_prints_record(um, capsys):
    rc = um.main(["build", "--name", "Qwen", "--bt-infohash", "abc"])
    assert rc == 0
    record = json.loads(capsys.readouterr().out)
    assert record["name"] == "Qwen"
    assert record["magnet"].startswith("magnet:?xt=urn:btih:abc")


def test_cli_build_with_files(um, capsys):
    files = json.dumps([{"path": "a.gguf", "sha256": "abc", "size": 100}])
    rc = um.main(["build", "--name", "x", "--files-json", files])
    assert rc == 0
    record = json.loads(capsys.readouterr().out)
    assert record["files"][0]["path"] == "a.gguf"


def test_cli_put_then_resolve(um, fake_consul, capsys):
    rc = um.main(["put", "repo", "x", "--updates",
                  json.dumps({"ipfs_cid": "bafy", "bt_infohash": "abc"})])
    assert rc == 0
    capsys.readouterr()
    rc = um.main(["resolve", "repo", "x"])
    assert rc == 0
    resolved = json.loads(capsys.readouterr().out)
    assert resolved["ipfs_cid"] == "bafy"
    assert resolved["bt_infohash"] == "abc"


# ---------------------------------------------------------------------------
# pin subcommand + repo derivation (the seed_models writer path)
# ---------------------------------------------------------------------------

def test_derive_repo_prefers_repo_id(um):
    assert um.derive_repo(repo_id="org/model",
                          source_url="https://huggingface.co/other/x/resolve/main/f") \
        == "org/model"


def test_derive_repo_from_hf_resolve_url(um):
    url = ("https://huggingface.co/LiquidAI/LFM2.5-1.2B-Instruct-GGUF"
           "/resolve/main/LFM2.5-1.2B-Instruct-Q4_K_M.gguf")
    assert um.derive_repo(source_url=url) == "LiquidAI/LFM2.5-1.2B-Instruct-GGUF"


def test_derive_repo_from_hf_co_short_domain(um):
    url = "https://hf.co/bartowski/Phi-3-mini-4k-instruct-GGUF/raw/main/f.gguf"
    assert um.derive_repo(source_url=url) == "bartowski/Phi-3-mini-4k-instruct-GGUF"


def test_derive_repo_non_hf_url_falls_back_to_url(um):
    url = "https://example.com/models/file.gguf"
    assert um.derive_repo(source_url=url) == "https://example.com/models/file.gguf"


def test_derive_repo_empty(um):
    assert um.derive_repo() == ""
    assert um.derive_repo(repo_id="", source_url="") == ""


def test_cli_pin_records_cid_for_url_model(um, fake_consul, capsys):
    url = ("https://huggingface.co/LiquidAI/LFM2.5-1.2B-Instruct-GGUF"
           "/resolve/main/model.gguf")
    assert um.main(["pin", "--source-url", url, "--filename", "model.gguf",
                    "--cid", "bafy123", "--category", "llm"]) == 0
    capsys.readouterr()
    record = um.read_manifest("LiquidAI/LFM2.5-1.2B-Instruct-GGUF", "model.gguf")
    assert record["ipfs_cid"] == "bafy123"
    assert record["repo"] == "LiquidAI/LFM2.5-1.2B-Instruct-GGUF"
    assert record["category"] == "llm"


def test_cli_pin_records_cid_for_hub_model(um, fake_consul, capsys):
    assert um.main(["pin", "--repo-id", "bartowski/Phi-3", "--filename", "Phi-3",
                    "--cid", "bafy456", "--category", "vllm"]) == 0
    capsys.readouterr()
    record = um.read_manifest("bartowski/Phi-3", "Phi-3")
    assert record["ipfs_cid"] == "bafy456"


def test_cli_pin_requires_source(um, capsys):
    assert um.main(["pin", "--filename", "model.gguf", "--cid", "bafy123"]) == 2
    assert "requires" in capsys.readouterr().err