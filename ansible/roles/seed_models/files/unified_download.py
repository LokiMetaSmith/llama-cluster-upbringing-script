#!/usr/bin/env python3

import argparse
import sys
import os
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
import ssl

def run_command(cmd, env=None):
    print(f"Running: {' '.join(cmd)}")
    result = subprocess.run(cmd, env=env, text=True, capture_output=True)
    if result.returncode != 0:
        print(f"Command failed with exit code {result.returncode}")
        print(f"stdout: {result.stdout}")
        print(f"stderr: {result.stderr}")
        return False, result.stderr
    return True, result.stdout

def get_consul_cid(consul_key):
    """Attempt to fetch an existing IPFS CID from Consul KV."""
    try:
        # Check if the token file exists
        token = ""
        token_path = "/etc/consul.d/management_token"
        if os.path.exists(token_path):
            with open(token_path, "r") as f:
                token = f.read().strip()

        # The Consul agent certificate carries SANs for 127.0.0.1 and
        # localhost, so it is fully verifiable against the cluster CA. Never
        # disable verification (AGENTS.md zero-tolerance for TLS bypasses).
        ca_path = "/etc/consul.d/ca.pem"
        if not os.path.exists(ca_path):
            print(f"Consul CA not found at {ca_path}; skipping CID lookup.")
            return None

        url = f"https://127.0.0.1:8501/v1/kv/{consul_key}?raw=true"

        req = urllib.request.Request(url)
        if token:
            req.add_header("X-Consul-Token", token)

        ctx = ssl.create_default_context(cafile=ca_path)

        try:
            with urllib.request.urlopen(req, context=ctx, timeout=5) as response:
                if response.status == 200:
                    cid = response.read().decode('utf-8').strip()
                    if cid:
                        print(f"Found existing CID in Consul for key {consul_key}: {cid}")
                        return cid
        except urllib.error.HTTPError as e:
            if e.code != 404:
                print(f"Consul HTTP error: {e.code}")
        except Exception as e:
            print(f"Error querying Consul: {e}")

    except Exception as e:
        print(f"Unexpected error getting Consul CID: {e}")

    return None

def resolve_from_manifest(repo, filename=None):
    """Resolve fetch channels from the unified manifest (single source of truth).

    Returns {ipfs_cid, bt_infohash, bt_v2_infohash, magnet, web_seeds} or None.
    The manifest module is stdlib-only and lives alongside this script; it is
    imported lazily so this downloader keeps working if it is ever missing.
    """
    try:
        script_dir = os.path.dirname(os.path.abspath(__file__))
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)
        import unified_manifest
        return unified_manifest.resolve(repo, filename)
    except Exception as e:
        print(f"Unified manifest resolution failed: {e}")
        return None

def extract_web_seeds(magnet_uri):
    """Extract web seeds (ws=) from a magnet URI."""
    parsed = urllib.parse.urlparse(magnet_uri)
    query_params = urllib.parse.parse_qs(parsed.query)
    return query_params.get('ws', [])

def download_ipfs(cid, dest_path, ipfs_path=None):
    """Download using IPFS."""
    print(f"Downloading from IPFS CID: {cid}")
    env = os.environ.copy()
    if ipfs_path:
        env["IPFS_PATH"] = ipfs_path

    cmd = ["ipfs", "get", cid, "-o", dest_path]
    success, _ = run_command(cmd, env)
    return success

def download_http(url, dest_dir, filename=None):
    """Download a file over HTTP(S)/FTP using the standard library."""
    if filename:
        dest_path = os.path.join(dest_dir, filename)
    else:
        base = os.path.basename(urllib.parse.urlparse(url).path)
        dest_path = os.path.join(dest_dir, base or "download")

    print(f"Downloading {url} -> {dest_path}")
    os.makedirs(dest_dir, exist_ok=True)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "unified-download/1.0"})
        with urllib.request.urlopen(req, timeout=60) as response, open(dest_path, "wb") as out:
            shutil.copyfileobj(response, out, length=1 << 20)
        return True
    except Exception as e:
        print(f"HTTP download failed: {e}")
        if os.path.exists(dest_path):
            try:
                os.remove(dest_path)
            except OSError:
                pass
        return False


def download_torrent(uri, dest_dir, filename=None):
    """Download a BitTorrent magnet/torrent via libtorrent (the PF-standard engine).

    Falls back to HTTP web-seeds (``ws=``) when libtorrent is unavailable or
    the peer-to-peer transfer fails, so magnet links remain usable on hosts
    without a libtorrent runtime.
    """
    web_seeds = extract_web_seeds(uri) if uri.startswith("magnet:") else []

    try:
        import libtorrent as lt
    except ImportError:
        lt = None

    if lt is not None:
        try:
            return _download_with_libtorrent(lt, uri, dest_dir)
        except Exception as e:
            print(f"libtorrent download failed: {e}")

    for ws in web_seeds:
        print(f"Trying web-seed: {ws}")
        if download_http(ws, dest_dir, filename):
            return True

    if lt is None:
        print("libtorrent not installed; P2P magnet/torrent download unavailable.")
    elif not web_seeds:
        print("No web-seeds available for torrent fallback.")
    return False


def _download_with_libtorrent(lt, uri, dest_dir, timeout=0):
    """Block until a magnet/torrent finishes downloading (download-only)."""
    settings = {
        "alert_mask": 0,
        "enable_dht": True,
        "enable_lsd": False,
        "enable_upnp": False,
        "enable_natpmp": False,
        "anonymous_mode": False,
    }
    session = lt.session(settings)

    if uri.startswith("magnet:"):
        # parse_magnet_uri returns add_torrent_params with .ti already set.
        params = lt.parse_magnet_uri(uri)
    else:
        params = lt.add_torrent_params()
        params.ti = lt.torrent_info(uri)
    params.save_path = dest_dir

    handle = session.add_torrent(params)
    start = time.time()
    while True:
        status = handle.status()
        if status.progress >= 1.0:
            print(f"Torrent download complete: {status.name or uri}")
            return True
        if timeout and (time.time() - start) > timeout:
            print(f"Torrent download timed out after {timeout}s.")
            return False
        time.sleep(2)

def download_hf(repo_id, dest_dir):
    """Download a Hugging Face repo using snapshot_download."""
    print(f"Downloading Hugging Face repo: {repo_id}")
    try:
        from huggingface_hub import snapshot_download
        snapshot_download(
            repo_id=repo_id,
            local_dir=dest_dir,
            local_dir_use_symlinks=False,
            resume_download=True
        )
        return True
    except ImportError:
        print("huggingface_hub not installed. Trying to run via python module if available.")
        cmd = [sys.executable, "-c", f"from huggingface_hub import snapshot_download; snapshot_download(repo_id='{repo_id}', local_dir='{dest_dir}', local_dir_use_symlinks=False, resume_download=True)"]
        success, _ = run_command(cmd)
        return success
    except Exception as e:
        print(f"HF download failed: {e}")
        return False

def main():
    parser = argparse.ArgumentParser(description="Unified downloader for URLs, magnets, IPFS CIDs, and HF repos.")
    parser.add_argument("--uri", type=str, required=True, help="The URI to download (http, magnet, ipfs, hf).")
    parser.add_argument("--dest-dir", type=str, required=True, help="Destination directory.")
    parser.add_argument("--filename", type=str, help="Expected filename (for single file downloads).")
    parser.add_argument("--consul-key", type=str, help="Consul KV key to check for existing IPFS CID.")
    parser.add_argument("--manifest-repo", type=str, help="HF repo id for unified-manifest resolution; combined with --filename it keys models/unified/<repo_slug>/<filename> and resolves {ipfs_cid, bt_infohash, magnet} from the single source of truth.")
    parser.add_argument("--ipfs-path", type=str, help="IPFS_PATH environment variable.")

    args = parser.parse_args()

    os.makedirs(args.dest_dir, exist_ok=True)
    dest_path = os.path.join(args.dest_dir, args.filename) if args.filename else args.dest_dir

    # Check if the target file/dir already exists and isn't empty
    if os.path.exists(dest_path):
        if os.path.isfile(dest_path) and os.path.getsize(dest_path) > 0:
            print(f"File {dest_path} already exists. Skipping download.")
            return
        elif os.path.isdir(dest_path) and len(os.listdir(dest_path)) > 0:
            print(f"Directory {dest_path} already exists and is not empty. Skipping download.")
            return

    # 0. Try the unified distribution manifest (single source of truth):
    #    IPFS first (internal cluster), then BitTorrent (swarm + web seeds).
    if args.manifest_repo:
        resolved = resolve_from_manifest(args.manifest_repo, args.filename)
        if resolved:
            if resolved.get("ipfs_cid"):
                print(f"Unified manifest IPFS CID {resolved['ipfs_cid']} for {args.manifest_repo}/{args.filename}. Trying IPFS.")
                if download_ipfs(resolved["ipfs_cid"], dest_path, args.ipfs_path):
                    print(f"Successfully downloaded {args.uri} via IPFS (unified manifest).")
                    return
            if resolved.get("magnet"):
                print(f"Unified manifest magnet for {args.manifest_repo}/{args.filename}. Trying BitTorrent.")
                if download_torrent(resolved["magnet"], args.dest_dir, args.filename):
                    print(f"Successfully downloaded {args.uri} via BitTorrent (unified manifest).")
                    return
            print("Unified manifest channels exhausted; falling back to URI source.")

    # 1. Try local IPFS via Consul CID
    if args.consul_key:
        cid = get_consul_cid(args.consul_key)
        if cid:
            print(f"Found IPFS CID {cid} for {args.consul_key}. Trying IPFS download.")
            if download_ipfs(cid, dest_path, args.ipfs_path):
                print(f"Successfully downloaded {args.uri} via IPFS caching.")
                return
            else:
                print("IPFS local cache download failed. Falling back to URI source.")

    uri = args.uri
    success = False

    # 2. Route based on URI scheme
    if uri.startswith("magnet:"):
        print(f"Attempting magnet download: {uri}")
        # download_torrent handles libtorrent + web-seed fallback internally.
        success = download_torrent(uri, args.dest_dir, args.filename)

    elif uri.startswith("hf://"):
        repo_id = uri[5:]
        success = download_hf(repo_id, args.dest_dir)

    elif uri.startswith("ipfs://"):
        cid = uri[7:]
        success = download_ipfs(cid, dest_path, args.ipfs_path)

    elif uri.startswith("http://") or uri.startswith("https://") or uri.startswith("ftp://"):
        print(f"Attempting direct download: {uri}")
        success = download_http(uri, args.dest_dir, args.filename)

    else:
        print(f"Unsupported URI scheme: {uri}")
        sys.exit(1)

    if not success:
        print(f"Failed to download {uri}")
        sys.exit(1)

    print(f"Successfully downloaded {uri}")

if __name__ == "__main__":
    main()
