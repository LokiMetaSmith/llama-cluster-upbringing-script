"""Tests for the aria2-free unified downloader (seed_models role).

Stage 2 of the distribution refactor removes aria2c entirely:

* HTTP(S)/FTP downloads use the standard library (``urllib``),
* magnet/torrent downloads route through libtorrent (the PF-standard engine)
  with a graceful HTTP web-seed fallback,
* the Consul CID lookup verifies TLS against the cluster CA instead of
  disabling verification (AGENTS.md zero-tolerance for TLS bypasses).

The role script is not an importable package, so it is loaded directly via
importlib. The real download paths are exercised against a throwaway local
HTTP server; the libtorrent paths are exercised with mocks because libtorrent
is not installed in the unit-test interpreter (which is exactly the condition
the web-seed fallback must handle).
"""

import ast
import functools
import importlib.util
import os
import sys
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import pytest
import yaml

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(BASE_DIR, "..", ".."))
ROLE_DIR = os.path.abspath(os.path.join(REPO_ROOT, "ansible", "roles", "seed_models"))
UD_SCRIPT = os.path.join(ROLE_DIR, "files", "unified_download.py")
SYSTEM_DEPS_TASKS = os.path.join(
    REPO_ROOT, "ansible", "roles", "system_deps", "tasks", "main.yaml"
)


def _load_ud_module():
    spec = importlib.util.spec_from_file_location("unified_download_under_test", UD_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def ud():
    return _load_ud_module()


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


@pytest.fixture
def local_http_server(tmp_path):
    """Serve a throwaway directory over HTTP; yields (base_url, serve_dir)."""
    serve_dir = tmp_path / "serve"
    serve_dir.mkdir()
    handler = functools.partial(_QuietHandler, directory=str(serve_dir))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", serve_dir
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def _read_source():
    with open(UD_SCRIPT, "r", encoding="utf-8") as handle:
        return handle.read()


# --- static invariants ------------------------------------------------------


def test_source_has_no_aria2():
    assert "aria2" not in _read_source()


def test_source_has_no_tls_bypass():
    src = _read_source()
    assert "CERT_NONE" not in src
    assert "check_hostname = False" not in src
    assert "_create_unverified_context" not in src


def test_consul_lookup_verifies_against_cluster_ca():
    assert "ssl.create_default_context(cafile=ca_path)" in _read_source()


def _top_level_imports(tree):
    names = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
    return names


def test_libtorrent_is_lazily_imported():
    tree = ast.parse(_read_source())
    assert "libtorrent" not in _top_level_imports(tree)
    # ...and it really is imported lazily inside a function body.
    assert "import libtorrent" in _read_source()


def test_dead_json_import_removed():
    tree = ast.parse(_read_source())
    assert "json" not in _top_level_imports(tree)


def test_system_deps_no_longer_installs_aria2():
    with open(SYSTEM_DEPS_TASKS, "r", encoding="utf-8") as handle:
        tasks = yaml.safe_load(handle)
    pkg_names = set()
    for task in tasks:
        if not isinstance(task, dict):
            continue
        apt = task.get("apt") or task.get("ansible.builtin.apt")
        if isinstance(apt, dict):
            names = apt.get("name")
            if isinstance(names, list):
                pkg_names.update(n for n in names if isinstance(n, str))
            elif isinstance(names, str):
                pkg_names.add(names)
    assert "aria2" not in pkg_names


# --- download_http ----------------------------------------------------------


def test_download_http_success(ud, local_http_server, tmp_path):
    base, serve_dir = local_http_server
    (serve_dir / "model.gguf").write_bytes(b"hello world model")
    dest = str(tmp_path / "dest")
    assert ud.download_http(f"{base}/model.gguf", dest, "model.gguf") is True
    with open(os.path.join(dest, "model.gguf"), "rb") as handle:
        assert handle.read() == b"hello world model"


def test_download_http_404_leaves_no_partial(ud, local_http_server, tmp_path):
    base, _ = local_http_server
    dest = str(tmp_path / "dest")
    assert ud.download_http(f"{base}/does_not_exist.bin", dest, "missing.bin") is False
    assert not os.path.exists(os.path.join(dest, "missing.bin"))


# --- download_torrent -------------------------------------------------------


def test_download_torrent_falls_back_to_webseeds(ud, local_http_server, tmp_path):
    base, serve_dir = local_http_server
    (serve_dir / "model.gguf").write_bytes(b"seeded via webseed")
    dest = str(tmp_path / "dest")
    magnet = "magnet:?xt=urn:btih:" + "0" * 40 + f"&ws={base}/model.gguf"
    # Force the libtorrent import to fail -> the web-seed fallback must carry it.
    with patch.dict(sys.modules, {"libtorrent": None}):
        assert ud.download_torrent(magnet, dest, "model.gguf") is True
    with open(os.path.join(dest, "model.gguf"), "rb") as handle:
        assert handle.read() == b"seeded via webseed"


def test_download_torrent_uses_libtorrent_when_available(ud, tmp_path):
    dest = str(tmp_path / "dest")
    magnet = "magnet:?xt=urn:btih:" + "0" * 40
    fake_lt = MagicMock(name="libtorrent")
    with patch.dict(sys.modules, {"libtorrent": fake_lt}), patch.object(
        ud, "_download_with_libtorrent", return_value=True
    ) as mock_dl:
        assert ud.download_torrent(magnet, dest) is True
    mock_dl.assert_called_once()
    assert mock_dl.call_args[0][0] is fake_lt


def test_download_with_libtorrent_success(ud, tmp_path):
    lt = MagicMock(name="lt")
    status = MagicMock()
    status.progress = 1.0
    status.name = "qwen3.5"
    handle = MagicMock()
    handle.status.return_value = status
    lt.session.return_value.add_torrent.return_value = handle
    dest = str(tmp_path / "dest")
    magnet = "magnet:?xt=urn:btih:" + "0" * 40
    assert ud._download_with_libtorrent(lt, magnet, dest) is True
    lt.session.assert_called_once()
    lt.parse_magnet_uri.assert_called_once_with(magnet)


def test_download_with_libtorrent_timeout(ud, tmp_path):
    lt = MagicMock(name="lt")
    status = MagicMock()
    status.progress = 0.5  # never completes
    handle = MagicMock()
    handle.status.return_value = status
    lt.session.return_value.add_torrent.return_value = handle
    dest = str(tmp_path / "dest")
    magnet = "magnet:?xt=urn:btih:" + "0" * 40
    fake_time = MagicMock()
    fake_time.time.side_effect = [0.0, 1000.0]  # start, then the timeout check
    with patch.object(ud, "time", fake_time):
        assert ud._download_with_libtorrent(lt, magnet, dest, timeout=10) is False
    fake_time.sleep.assert_not_called()  # the timeout trips before any sleep


# --- get_consul_cid / extract_web_seeds -------------------------------------


def test_get_consul_cid_skips_when_no_ca(ud):
    # On a dev/test host there is no Consul CA; the lookup must skip (never
    # bypass TLS) and return None rather than raise or connect.
    if os.path.exists("/etc/consul.d/ca.pem"):
        pytest.skip("Consul CA present on this host")
    assert ud.get_consul_cid("models/nonexistent") is None


def test_extract_web_seeds(ud):
    magnet = "magnet:?xt=urn:btih:" + "0" * 40 + "&ws=http://a/file&ws=http://b/file"
    assert ud.extract_web_seeds(magnet) == ["http://a/file", "http://b/file"]


# --- unified manifest integration (stage 3a) --------------------------------


def test_main_tries_manifest_ipfs_then_torrent(ud, tmp_path):
    record = {"ipfs_cid": "bafy123", "bt_infohash": "abc",
              "magnet": "magnet:?xt=urn:btih:abc", "web_seeds": []}
    argv = ["prog", "--uri", "https://hf.co/x/model.gguf",
            "--dest-dir", str(tmp_path / "dest"),
            "--filename", "model.gguf", "--manifest-repo", "repo"]
    with patch.object(ud, "resolve_from_manifest", return_value=record) as mock_resolve, \
            patch.object(ud, "download_ipfs", return_value=False) as mock_ipfs, \
            patch.object(ud, "download_torrent", return_value=True) as mock_torrent, \
            patch.object(sys, "argv", argv):
        ud.main()
    mock_resolve.assert_called_once_with("repo", "model.gguf")
    mock_ipfs.assert_called_once()      # IPFS tried first (internal cluster)
    mock_torrent.assert_called_once()   # then BitTorrent carried it


def test_manifest_ipfs_success_skips_torrent(ud, tmp_path):
    record = {"ipfs_cid": "bafy123", "bt_infohash": "abc",
              "magnet": "magnet:?xt=urn:btih:abc", "web_seeds": []}
    argv = ["prog", "--uri", "https://hf.co/x/model.gguf",
            "--dest-dir", str(tmp_path / "dest"),
            "--filename", "model.gguf", "--manifest-repo", "repo"]
    with patch.object(ud, "resolve_from_manifest", return_value=record), \
            patch.object(ud, "download_ipfs", return_value=True) as mock_ipfs, \
            patch.object(ud, "download_torrent", return_value=False) as mock_torrent, \
            patch.object(sys, "argv", argv):
        ud.main()
    mock_ipfs.assert_called_once()
    mock_torrent.assert_not_called()    # IPFS succeeded; swarm not needed


def test_resolve_from_manifest_graceful_none(ud, monkeypatch):
    import types
    fake = types.ModuleType("unified_manifest")

    def boom(repo, filename=None):
        raise RuntimeError("consul unreachable")

    fake.resolve = boom
    monkeypatch.setitem(sys.modules, "unified_manifest", fake)
    assert ud.resolve_from_manifest("repo", "x") is None


def test_no_manifest_repo_skips_manifest_block(ud, tmp_path):
    argv = ["prog", "--uri", "https://hf.co/x/model.gguf",
            "--dest-dir", str(tmp_path / "dest"),
            "--filename", "model.gguf"]
    with patch.object(ud, "resolve_from_manifest") as mock_resolve, \
            patch.object(ud, "download_http", return_value=True) as mock_http, \
            patch.object(sys, "argv", argv):
        ud.main()
    mock_resolve.assert_not_called()    # backward compat: legacy URI path
    mock_http.assert_called_once()