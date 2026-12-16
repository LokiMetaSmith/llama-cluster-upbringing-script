#!/usr/bin/env python3
"""Federated PR & mirror sync helper across Forgejo, GitHub, and Radicle peers.

Supports bidirectional PR movement without weakening branch protection or TLS
verification:
- ``peers``: inspect configured git remotes and federated Forgejo/Radicle peers.
- ``list-prs``: list pull requests on a Forgejo peer.
- ``sync-mirror``: pull an upstream branch (e.g. GitHub ``origin/main``) down
  into local Forgejo.
- ``pull-pr``: fetch a Forgejo PR into a local review branch (``peer/forgejo-pr-<N>``)
  and optionally verify it via ``scripts/oracle_gate.py`` in an isolated worktree.
- ``push-pr``: oracle-gate a reviewed branch/ref and push it to a non-protected
  branch on GitHub or another federated peer (optionally opening a GitHub PR
  via ``gh``).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional

import requests

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_REPO_SLUG = "LokiMetaSmith/llama-cluster-upbringing-script"
DEFAULT_FORGEJO_URL = "http://100.64.0.1:3002"
DEFAULT_TOKEN_FILE = "/var/lib/agent-factory/forgejo_token"
PROTECTED_BRANCHES = frozenset({"main", "master", "production"})

_GITHUB_URL_RE = re.compile(
    r"(?:git@github\.com:|https?://[^/]*github\.com/)([A-Za-z0-9._-]+/[A-Za-z0-9._-]+?)(?:\.git)?$"
)


def _find_python(repo_root: str = REPO_ROOT) -> str:
    candidate = os.path.join(repo_root, ".venv", "bin", "python")
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return sys.executable


def resolve_forgejo_token(token_file: Optional[str] = None) -> str:
    """Resolve Forgejo API token from env vars or FORGEJO_TOKEN_FILE."""
    for var_name in ("FORGEJO_TOKEN", "FORGEJO_API_TOKEN"):
        val = os.environ.get(var_name, "").strip()
        if val:
            return val
    candidate_path = (
        token_file
        or os.environ.get("FORGEJO_TOKEN_FILE", "").strip()
        or DEFAULT_TOKEN_FILE
    )
    if candidate_path and os.path.isfile(candidate_path):
        try:
            with open(candidate_path, "r", encoding="utf-8") as handle:
                for line in handle:
                    cleaned = line.strip()
                    if cleaned:
                        return cleaned
        except OSError:
            return ""
    return ""


def _is_protected_branch(branch: str) -> bool:
    cleaned = branch.strip()
    if cleaned.startswith("refs/heads/"):
        cleaned = cleaned[len("refs/heads/"):]
    return cleaned in PROTECTED_BRANCHES


def _git_http_env(token: str) -> Dict[str, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    clean_token = token.strip()
    if clean_token:
        basic_b64 = base64.b64encode(f"x-access-token:{clean_token}".encode("utf-8")).decode("ascii")
        env.update(
            {
                "GIT_CONFIG_COUNT": "2",
                "GIT_CONFIG_KEY_0": "credential.helper",
                "GIT_CONFIG_VALUE_0": "",
                "GIT_CONFIG_KEY_1": "http.extraHeader",
                "GIT_CONFIG_VALUE_1": f"Authorization: Basic {basic_b64}",
            }
        )
    return env


def _classify_peer_url(name: str, url: str) -> Dict[str, str]:
    lower_url = url.lower()
    lower_name = name.lower()
    if lower_url.startswith("rad://") or lower_name in {"rad", "radicle"}:
        return {"kind": "radicle", "trust_policy": "selective_oracle_gated"}
    if "github.com" in lower_url:
        return {"kind": "github", "trust_policy": "selective_review"}
    if ":3002" in lower_url or "forgejo" in lower_url or lower_name == "forgejo":
        return {"kind": "forgejo", "trust_policy": "oracle_gated"}
    return {"kind": "git", "trust_policy": "selective_review"}


def discover_peers(
    repo_root: str = REPO_ROOT,
    forgejo_url: str = DEFAULT_FORGEJO_URL,
    repo_slug: str = DEFAULT_REPO_SLUG,
) -> List[Dict[str, Any]]:
    """List configured git remotes and federated Forgejo/Radicle peers."""
    peers: List[Dict[str, Any]] = []
    seen_urls = set()

    res = subprocess.run(
        ["git", "remote", "-v"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode == 0:
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) < 3 or "(fetch)" not in parts[2]:
                continue
            rname, rurl = parts[0], parts[1]
            meta = _classify_peer_url(rname, rurl)
            peers.append({"name": rname, "url": rurl, **meta})
            seen_urls.add(rurl.rstrip("/"))

    clean_forgejo = forgejo_url.strip().rstrip("/")
    clean_slug = repo_slug.strip().strip("/")
    if clean_forgejo and clean_slug:
        fj_git_url = f"{clean_forgejo}/{clean_slug}.git"
        if fj_git_url not in seen_urls:
            peers.append(
                {
                    "name": "forgejo",
                    "url": fj_git_url,
                    "kind": "forgejo",
                    "trust_policy": "oracle_gated",
                }
            )
    return peers


def verify_ref_with_oracle(
    ref: str,
    repo_root: str = REPO_ROOT,
    base_ref: str = "main",
    skip_tests: bool = False,
) -> Dict[str, Any]:
    """Run ``scripts/oracle_gate.py`` against ``ref`` in a detached temp worktree."""
    tmp_wt = tempfile.mkdtemp(prefix="fed-verify-")
    try:
        add_res = subprocess.run(
            ["git", "worktree", "add", "--detach", tmp_wt, ref],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if add_res.returncode != 0:
            return {
                "passed": False,
                "reason": "worktree_add_failed",
                "stderr": (add_res.stderr or add_res.stdout).strip(),
            }

        python_exe = _find_python(repo_root)
        oracle_script = os.path.join(repo_root, "scripts", "oracle_gate.py")
        cmd = [
            python_exe,
            oracle_script,
            "--repo-root",
            tmp_wt,
            "--base",
            base_ref,
            "--json",
        ]
        if skip_tests:
            cmd.append("--skip-tests")

        res = subprocess.run(
            cmd,
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        try:
            report = json.loads(res.stdout)
            if isinstance(report, dict):
                return report
        except json.JSONDecodeError:
            pass
        return {
            "passed": False,
            "returncode": res.returncode,
            "stderr": (res.stderr or res.stdout).strip(),
        }
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", tmp_wt],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        shutil.rmtree(tmp_wt, ignore_errors=True)


def list_forgejo_prs(
    forgejo_url: str,
    repo_slug: str,
    token: str = "",
    state: str = "open",
    timeout: int = 15,
) -> List[Dict[str, Any]]:
    """List pull requests from a Forgejo repository using strict TLS."""
    base = forgejo_url.strip().rstrip("/")
    slug = repo_slug.strip().strip("/")
    headers: Dict[str, str] = {"Accept": "application/json"}
    if token.strip():
        headers["Authorization"] = f"token {token.strip()}"
    url = f"{base}/api/v1/repos/{slug}/pulls"
    resp = requests.get(url, headers=headers, params={"state": state}, timeout=timeout)
    resp.raise_for_status()
    raw = resp.json()
    if not isinstance(raw, list):
        return []

    items: List[Dict[str, Any]] = []
    for pr in raw:
        if not isinstance(pr, dict):
            continue
        raw_head = pr.get("head")
        head: Dict[str, Any] = raw_head if isinstance(raw_head, dict) else {}
        raw_base = pr.get("base")
        base_obj: Dict[str, Any] = raw_base if isinstance(raw_base, dict) else {}
        raw_user = pr.get("user")
        user: Dict[str, Any] = raw_user if isinstance(raw_user, dict) else {}
        items.append(
            {
                "number": pr.get("number"),
                "state": pr.get("state"),
                "title": pr.get("title"),
                "head_branch": head.get("ref"),
                "base_branch": base_obj.get("ref"),
                "author": user.get("login"),
                "updated_at": pr.get("updated_at"),
                "html_url": pr.get("html_url"),
            }
        )
    return items


def sync_mirror(
    repo_root: str,
    source_remote: str,
    source_branch: str,
    target_url: str,
    repo_slug: str,
    target_branch: str,
    token: str,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Fetch ``source_remote/source_branch`` and mirror it down to Forgejo."""
    fetch_res = subprocess.run(
        ["git", "fetch", source_remote, source_branch],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if fetch_res.returncode != 0:
        return {
            "ok": False,
            "error": "fetch_failed",
            "stderr": (fetch_res.stderr or fetch_res.stdout).strip(),
        }

    sha_res = subprocess.run(
        ["git", "rev-parse", "FETCH_HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    commit = sha_res.stdout.strip()
    clean_url = target_url.strip().rstrip("/")
    clean_slug = repo_slug.strip().strip("/")
    dest_git = f"{clean_url}/{clean_slug}.git"

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "commit": commit,
            "source": f"{source_remote}/{source_branch}",
            "target": dest_git,
            "target_branch": target_branch,
        }

    if not token.strip():
        return {
            "ok": False,
            "error": "Forgejo token is required to push mirror.",
            "commit": commit,
        }

    push_res = subprocess.run(
        ["git", "push", dest_git, f"FETCH_HEAD:refs/heads/{target_branch}"],
        cwd=repo_root,
        env=_git_http_env(token),
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        "ok": push_res.returncode == 0,
        "dry_run": False,
        "commit": commit,
        "source": f"{source_remote}/{source_branch}",
        "target": dest_git,
        "target_branch": target_branch,
        "stderr": (push_res.stderr or push_res.stdout).strip(),
    }


def pull_forgejo_pr(
    repo_root: str,
    forgejo_url: str,
    repo_slug: str,
    pr_number: int,
    token: str,
    local_branch: Optional[str] = None,
    verify: bool = False,
    skip_tests: bool = False,
) -> Dict[str, Any]:
    """Fetch a Forgejo PR head into a local non-protected review branch."""
    branch = (local_branch or f"peer/forgejo-pr-{pr_number}").strip()
    if _is_protected_branch(branch):
        raise ValueError(f"Refusing to overwrite protected local branch '{branch}'.")

    clean_url = forgejo_url.strip().rstrip("/")
    clean_slug = repo_slug.strip().strip("/")
    src_git = f"{clean_url}/{clean_slug}.git"

    fetch_res = subprocess.run(
        ["git", "fetch", "--force", src_git, f"refs/pull/{pr_number}/head:refs/heads/{branch}"],
        cwd=repo_root,
        env=_git_http_env(token),
        capture_output=True,
        text=True,
        check=False,
    )
    if fetch_res.returncode != 0:
        return {
            "ok": False,
            "pr_number": pr_number,
            "local_branch": branch,
            "decision": "fetch_failed",
            "stderr": (fetch_res.stderr or fetch_res.stdout).strip(),
        }

    sha_res = subprocess.run(
        ["git", "rev-parse", f"refs/heads/{branch}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    commit = sha_res.stdout.strip()

    result: Dict[str, Any] = {
        "ok": True,
        "pr_number": pr_number,
        "local_branch": branch,
        "commit": commit,
        "decision": "review_required",
    }
    if verify:
        oracle = verify_ref_with_oracle(branch, repo_root=repo_root, skip_tests=skip_tests)
        result["oracle"] = oracle
        passed = bool(oracle.get("passed"))
        result["ok"] = passed
        result["decision"] = "accept_candidate" if passed else "reject_oracle_failed"
    return result


def _github_compare_url(remote_url: str, base_branch: str, target_branch: str) -> Optional[str]:
    match = _GITHUB_URL_RE.search(remote_url.strip())
    if not match:
        return None
    slug = match.group(1)
    return f"https://github.com/{slug}/compare/{base_branch}...{target_branch}?expand=1"


def push_pr_upstream(
    repo_root: str,
    ref: str,
    target_remote: str,
    target_branch: str,
    base_branch: str = "main",
    verify: bool = True,
    skip_tests: bool = False,
    open_github_pr: bool = False,
    title: Optional[str] = None,
    body: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Verify and promote a branch/ref upstream to a non-protected branch."""
    clean_branch = target_branch.strip()
    if not clean_branch or _is_protected_branch(clean_branch):
        return {
            "ok": False,
            "error": f"Refusing to push directly to protected branch '{clean_branch}'.",
            "decision": "blocked_protected_branch",
        }

    rev_res = subprocess.run(
        ["git", "rev-parse", ref],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if rev_res.returncode != 0:
        return {
            "ok": False,
            "error": f"Unable to resolve ref '{ref}'.",
            "stderr": (rev_res.stderr or rev_res.stdout).strip(),
        }
    commit = rev_res.stdout.strip()

    oracle: Optional[Dict[str, Any]] = None
    if verify:
        oracle = verify_ref_with_oracle(
            ref,
            repo_root=repo_root,
            base_ref=base_branch,
            skip_tests=skip_tests,
        )
        if not oracle.get("passed"):
            return {
                "ok": False,
                "commit": commit,
                "target_remote": target_remote,
                "target_branch": clean_branch,
                "decision": "blocked_oracle_failed",
                "oracle": oracle,
            }

    url_res = subprocess.run(
        ["git", "remote", "get-url", target_remote],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    remote_url = url_res.stdout.strip() if url_res.returncode == 0 else target_remote
    compare_url = _github_compare_url(remote_url, base_branch, clean_branch)

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "commit": commit,
            "target_remote": target_remote,
            "target_branch": clean_branch,
            "compare_url": compare_url,
            "oracle": oracle,
        }

    push_res = subprocess.run(
        ["git", "push", target_remote, f"{commit}:refs/heads/{clean_branch}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if push_res.returncode != 0:
        return {
            "ok": False,
            "commit": commit,
            "target_remote": target_remote,
            "target_branch": clean_branch,
            "stderr": (push_res.stderr or push_res.stdout).strip(),
            "oracle": oracle,
        }

    pr_url: Optional[str] = None
    if open_github_pr:
        gh_bin = shutil.which("gh")
        if gh_bin:
            gh_res = subprocess.run(
                [
                    gh_bin,
                    "pr",
                    "create",
                    "--base",
                    base_branch,
                    "--head",
                    clean_branch,
                    "--title",
                    title or f"Promote {clean_branch}",
                    "--body",
                    body or f"Promoted verified commit `{commit[:12]}` via `scripts/federated_pr_sync.py`.",
                ],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            if gh_res.returncode == 0 and gh_res.stdout.strip():
                pr_url = gh_res.stdout.strip().splitlines()[-1].strip()

    return {
        "ok": True,
        "dry_run": False,
        "commit": commit,
        "target_remote": target_remote,
        "target_branch": clean_branch,
        "compare_url": compare_url,
        "pr_url": pr_url,
        "oracle": oracle,
    }


def _print_output(payload: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
    elif isinstance(payload, list):
        for item in payload:
            print(json.dumps(item))
    else:
        print(json.dumps(payload, indent=2))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pull/push PRs and sync mirrors across Forgejo, GitHub, and Radicle peers."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_peers = sub.add_parser("peers", help="List configured git remotes and federated peers.")
    p_peers.add_argument("--forgejo-url", default=os.environ.get("FORGEJO_URL", DEFAULT_FORGEJO_URL))
    p_peers.add_argument("--repo-slug", default=DEFAULT_REPO_SLUG)
    p_peers.add_argument("--json", action="store_true")

    p_list = sub.add_parser("list-prs", help="List pull requests on Forgejo.")
    p_list.add_argument("--forgejo-url", default=os.environ.get("FORGEJO_URL", DEFAULT_FORGEJO_URL))
    p_list.add_argument("--repo-slug", default=DEFAULT_REPO_SLUG)
    p_list.add_argument("--state", choices=("open", "closed", "all"), default="open")
    p_list.add_argument("--json", action="store_true")

    p_sync = sub.add_parser("sync-mirror", help="Pull upstream branch down into local Forgejo.")
    p_sync.add_argument("--source-remote", default="origin")
    p_sync.add_argument("--source-branch", default="main")
    p_sync.add_argument("--forgejo-url", default=os.environ.get("FORGEJO_URL", DEFAULT_FORGEJO_URL))
    p_sync.add_argument("--repo-slug", default=DEFAULT_REPO_SLUG)
    p_sync.add_argument("--target-branch", default="main")
    p_sync.add_argument("--dry-run", action="store_true")
    p_sync.add_argument("--json", action="store_true")

    p_pull = sub.add_parser("pull-pr", help="Pull a Forgejo PR into a local review branch.")
    p_pull.add_argument("pr_number", type=int)
    p_pull.add_argument("--forgejo-url", default=os.environ.get("FORGEJO_URL", DEFAULT_FORGEJO_URL))
    p_pull.add_argument("--repo-slug", default=DEFAULT_REPO_SLUG)
    p_pull.add_argument("--local-branch", default=None)
    p_pull.add_argument("--verify", action="store_true")
    p_pull.add_argument("--skip-tests", action="store_true")
    p_pull.add_argument("--json", action="store_true")

    p_push = sub.add_parser("push-pr", help="Verify and push a PR branch upstream to a peer.")
    p_push.add_argument("ref")
    p_push.add_argument("--target-branch", required=True)
    p_push.add_argument("--target-remote", default="origin")
    p_push.add_argument("--base", default="main")
    p_push.add_argument("--no-verify", action="store_true")
    p_push.add_argument("--skip-tests", action="store_true")
    p_push.add_argument("--open-github-pr", action="store_true")
    p_push.add_argument("--title", default=None)
    p_push.add_argument("--body", default=None)
    p_push.add_argument("--dry-run", action="store_true")
    p_push.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    token = resolve_forgejo_token()

    if args.command == "peers":
        peers = discover_peers(REPO_ROOT, forgejo_url=args.forgejo_url, repo_slug=args.repo_slug)
        _print_output({"peers": peers}, args.json)
        return 0

    if args.command == "list-prs":
        prs = list_forgejo_prs(args.forgejo_url, args.repo_slug, token=token, state=args.state)
        _print_output({"pulls": prs}, args.json)
        return 0

    if args.command == "sync-mirror":
        res = sync_mirror(
            repo_root=REPO_ROOT,
            source_remote=args.source_remote,
            source_branch=args.source_branch,
            target_url=args.forgejo_url,
            repo_slug=args.repo_slug,
            target_branch=args.target_branch,
            token=token,
            dry_run=args.dry_run,
        )
        _print_output(res, args.json)
        return 0 if res.get("ok") else 1

    if args.command == "pull-pr":
        res = pull_forgejo_pr(
            repo_root=REPO_ROOT,
            forgejo_url=args.forgejo_url,
            repo_slug=args.repo_slug,
            pr_number=args.pr_number,
            token=token,
            local_branch=args.local_branch,
            verify=args.verify,
            skip_tests=args.skip_tests,
        )
        _print_output(res, args.json)
        return 0 if res.get("ok") else 1

    res = push_pr_upstream(
        repo_root=REPO_ROOT,
        ref=args.ref,
        target_remote=args.target_remote,
        target_branch=args.target_branch,
        base_branch=args.base,
        verify=not args.no_verify,
        skip_tests=args.skip_tests,
        open_github_pr=args.open_github_pr,
        title=args.title,
        body=args.body,
        dry_run=args.dry_run,
    )
    _print_output(res, args.json)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
