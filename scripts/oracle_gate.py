#!/usr/bin/env python3
"""Deterministic diff-ratchet and test-suite verification oracle.

Provides an immutable gate for both human developers and autonomous Pi loops:
1. Nomad TLS & Privilege Invariant check across `playbooks/` and `ansible/`.
2. TLS/SSL verification bypass check on added lines in non-test diffs.
3. Python bytecode compilation audit (`python3 -m compileall`).
4. Diff-scoped static ratchet (`bash -n`, `shellcheck`, `mypy`, `vulture`, `yamllint`)
   on changed files only so pre-existing repo debt never masks new regressions.
5. Full (or filtered) `pytest` unit test run with structured fitness scoreboard.
"""

import argparse
from datetime import datetime, timezone
import json
import os
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

NOMAD_TLS_PATTERN = re.compile(r"NOMAD_CLIENT_(CERT|KEY).*/(cert|key)\.pem")
NOMAD_SCAN_EXTS = {".yaml", ".yml", ".j2", ".sh", ".py", ".nomad"}

TLS_BYPASS_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    ("validate_certs: no/false", re.compile(r"validate_certs\s*:\s*(no|false)\b", re.IGNORECASE)),
    ("verify=False", re.compile(r"verify\s*=\s*False\b")),
    ("NODE_TLS_REJECT_UNAUTHORIZED=0", re.compile(r"NODE_TLS_REJECT_UNAUTHORIZED\s*=\s*0\b")),
    ("curl -k/--insecure", re.compile(r"\bcurl\b[^\n]*(\s-k\b|\s--insecure\b)")),
]


def find_venv_tool(name: str, repo_root: str = REPO_ROOT) -> Optional[str]:
    """Locate a CLI tool in `repo_root/.venv/bin`, then `REPO_ROOT/.venv/bin`, then PATH."""
    for root in (repo_root, REPO_ROOT):
        candidate = os.path.join(root, ".venv", "bin", name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which(name)


def find_python(repo_root: str = REPO_ROOT) -> str:
    """Return `.venv/bin/python` (in `repo_root` or `REPO_ROOT`) if executable, else `sys.executable`."""
    for root in (repo_root, REPO_ROOT):
        candidate = os.path.join(root, ".venv", "bin", "python")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return sys.executable


def _is_test_or_doc_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    if norm == "scripts/oracle_gate.py":
        return True
    if norm.startswith(("tests/", "pipecatapp/tests/", "docs/")):
        return True
    return norm.endswith(".md")


def get_changed_files(base_ref: str = "HEAD", repo_root: str = REPO_ROOT) -> List[str]:
    """Collect modified, added, and untracked files relative to `base_ref`."""
    cmds = [
        ["git", "diff", "--name-only", "--diff-filter=ACMR", base_ref],
        ["git", "ls-files", "--others", "--exclude-standard"],
    ]
    if base_ref == "HEAD":
        cmds.insert(1, ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"])

    seen = set()
    files: List[str] = []
    for cmd in cmds:
        res = subprocess.run(cmd, cwd=repo_root, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            continue
        for raw_line in res.stdout.splitlines():
            rel = raw_line.strip()
            if not rel or rel in seen:
                continue
            if os.path.isfile(os.path.join(repo_root, rel)):
                seen.add(rel)
                files.append(rel)
    return sorted(files)


def _parse_unified0_diff(diff_text: str) -> Dict[str, List[str]]:
    added: Dict[str, List[str]] = {}
    current_file: Optional[str] = None
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target == "/dev/null":
                current_file = None
            else:
                current_file = target[2:] if target.startswith("b/") else target
                added.setdefault(current_file, [])
        elif line.startswith("+") and not line.startswith("+++") and current_file is not None:
            added[current_file].append(line[1:])
    return added


def get_added_diff_lines(base_ref: str = "HEAD", repo_root: str = REPO_ROOT) -> Dict[str, List[str]]:
    """Return newly added lines per changed/untracked file relative to `base_ref`."""
    added: Dict[str, List[str]] = {}
    diff_cmds = [["git", "diff", "--unified=0", base_ref]]
    if base_ref == "HEAD":
        diff_cmds.append(["git", "diff", "--cached", "--unified=0"])

    for cmd in diff_cmds:
        res = subprocess.run(cmd, cwd=repo_root, capture_output=True, text=True, check=False)
        if res.returncode == 0:
            for path, lines in _parse_unified0_diff(res.stdout).items():
                added.setdefault(path, []).extend(lines)

    untracked_res = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if untracked_res.returncode == 0:
        for raw_line in untracked_res.stdout.splitlines():
            rel = raw_line.strip()
            if not rel or _is_test_or_doc_path(rel):
                continue
            abs_path = os.path.join(repo_root, rel)
            if os.path.isfile(abs_path):
                try:
                    with open(abs_path, "r", encoding="utf-8", errors="ignore") as handle:
                        added.setdefault(rel, []).extend(handle.read().splitlines())
                except OSError:
                    continue
    return added


def check_nomad_tls_invariant(repo_root: str = REPO_ROOT) -> Dict[str, Any]:
    """Verify no file under `playbooks/` or `ansible/` points Nomad CLI certs at daemon certs."""
    start = time.monotonic()
    violations: List[str] = []
    for root_dir in ("playbooks", "ansible"):
        base_dir = os.path.join(repo_root, root_dir)
        if not os.path.isdir(base_dir):
            continue
        for dirpath, _, filenames in os.walk(base_dir):
            for fname in sorted(filenames):
                if os.path.splitext(fname)[1] not in NOMAD_SCAN_EXTS:
                    continue
                fpath = os.path.join(dirpath, fname)
                rel = os.path.relpath(fpath, repo_root)
                try:
                    with open(fpath, "r", encoding="utf-8", errors="ignore") as handle:
                        for idx, line in enumerate(handle, start=1):
                            if NOMAD_TLS_PATTERN.search(line):
                                violations.append(f"{rel}:{idx}: {line.strip()}")
                except OSError:
                    continue

    return {
        "passed": len(violations) == 0,
        "duration_s": round(time.monotonic() - start, 3),
        "violations": violations,
    }


def check_tls_bypass_diff(added_lines_by_file: Dict[str, List[str]]) -> Dict[str, Any]:
    """Reject newly added TLS/SSL validation bypasses in non-test files."""
    start = time.monotonic()
    violations: List[str] = []
    for rel_path, lines in sorted(added_lines_by_file.items()):
        if _is_test_or_doc_path(rel_path):
            continue
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            for label, pattern in TLS_BYPASS_PATTERNS:
                if pattern.search(line):
                    violations.append(f"{rel_path} [{label}]: {stripped}")

    return {
        "passed": len(violations) == 0,
        "duration_s": round(time.monotonic() - start, 3),
        "violations": violations,
    }


def check_python_compileall(repo_root: str = REPO_ROOT) -> Dict[str, Any]:
    """Run `python -m compileall -q` across `pipecatapp` and `scripts`."""
    start = time.monotonic()
    targets = [d for d in ("pipecatapp", "scripts") if os.path.isdir(os.path.join(repo_root, d))]
    if not targets:
        return {"passed": True, "duration_s": round(time.monotonic() - start, 3), "errors": []}

    python_exe = find_python(repo_root)
    res = subprocess.run(
        [python_exe, "-m", "compileall", "-q", *targets],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    output = (res.stdout + "\n" + res.stderr).strip()
    errors = output.splitlines() if res.returncode != 0 and output else []
    return {
        "passed": res.returncode == 0,
        "duration_s": round(time.monotonic() - start, 3),
        "errors": errors,
    }


def _load_vulture_ignore_names(repo_root: str) -> List[str]:
    names = {"args", "kwargs"}
    whitelist_path = os.path.join(repo_root, ".vulture_whitelist.py")
    if os.path.isfile(whitelist_path):
        try:
            with open(whitelist_path, "r", encoding="utf-8") as handle:
                for raw in handle:
                    token = raw.strip()
                    if token and token.isidentifier():
                        names.add(token)
        except OSError:
            pass
    return sorted(names)


def check_diff_static_ratchet(changed_files: List[str], repo_root: str = REPO_ROOT) -> Dict[str, Any]:
    """Run targeted syntax and static checks on changed files only."""
    start = time.monotonic()
    existing = [f for f in changed_files if os.path.isfile(os.path.join(repo_root, f))]
    sh_files = [f for f in existing if f.endswith(".sh")]
    py_files = [
        f for f in existing
        if f.endswith(".py")
        and not _is_test_or_doc_path(f)
        and os.path.basename(f) != ".vulture_whitelist.py"
    ]
    yaml_files = [f for f in existing if f.endswith((".yaml", ".yml")) and not _is_test_or_doc_path(f)]

    tool_results: Dict[str, Any] = {}
    errors: List[str] = []

    if sh_files:
        bash_res = subprocess.run(
            ["bash", "-n", *sh_files],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        tool_results["bash_n"] = {"passed": bash_res.returncode == 0, "files": sh_files}
        if bash_res.returncode != 0:
            errors.append((bash_res.stdout + bash_res.stderr).strip())

        shellcheck_bin = find_venv_tool("shellcheck", repo_root)
        if shellcheck_bin:
            sc_res = subprocess.run(
                [shellcheck_bin, *sh_files],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            tool_results["shellcheck"] = {"passed": sc_res.returncode == 0, "files": sh_files}
            if sc_res.returncode != 0:
                errors.append((sc_res.stdout + sc_res.stderr).strip())

    if py_files:
        mypy_bin = find_venv_tool("mypy", repo_root)
        if mypy_bin:
            mypy_res = subprocess.run(
                [mypy_bin, *py_files],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            tool_results["mypy"] = {"passed": mypy_res.returncode == 0, "files": py_files}
            if mypy_res.returncode != 0:
                errors.append((mypy_res.stdout + mypy_res.stderr).strip())

        vulture_bin = find_venv_tool("vulture", repo_root)
        if vulture_bin:
            ignore_names = _load_vulture_ignore_names(repo_root)
            vulture_cmd = [vulture_bin, "--ignore-names", ",".join(ignore_names), *py_files]
            vulture_res = subprocess.run(
                vulture_cmd,
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            tool_results["vulture"] = {"passed": vulture_res.returncode == 0, "files": py_files}
            if vulture_res.returncode != 0:
                errors.append((vulture_res.stdout + vulture_res.stderr).strip())

    if yaml_files:
        yamllint_bin = find_venv_tool("yamllint", repo_root)
        if yamllint_bin:
            yaml_res = subprocess.run(
                [yamllint_bin, "-f", "parsable", *yaml_files],
                cwd=repo_root,
                capture_output=True,
                text=True,
                check=False,
            )
            error_lines = [ln for ln in (yaml_res.stdout + "\n" + yaml_res.stderr).splitlines() if "[error]" in ln]
            yaml_passed = len(error_lines) == 0
            tool_results["yamllint"] = {"passed": yaml_passed, "files": yaml_files}
            if not yaml_passed:
                errors.extend(error_lines)

    return {
        "passed": len(errors) == 0,
        "duration_s": round(time.monotonic() - start, 3),
        "files_checked": sorted(set(sh_files + py_files + yaml_files)),
        "tools": tool_results,
        "errors": [e for e in errors if e],
    }


def parse_pytest_summary(output: str) -> Dict[str, int]:
    """Extract test counts from pytest output."""
    counts = {
        "passed_count": 0,
        "failed_count": 0,
        "error_count": 0,
        "skipped_count": 0,
        "xfailed_count": 0,
    }
    patterns = {
        "passed_count": r"(\d+)\s+passed\b",
        "failed_count": r"(\d+)\s+failed\b",
        "error_count": r"(\d+)\s+errors?\b",
        "skipped_count": r"(\d+)\s+skipped\b",
        "xfailed_count": r"(\d+)\s+xfailed\b",
    }
    for key, pattern in patterns.items():
        matches = re.findall(pattern, output)
        if matches:
            counts[key] = int(matches[-1])
    return counts


def check_unit_tests(
    pytest_args: Optional[List[str]] = None,
    repo_root: str = REPO_ROOT,
) -> Dict[str, Any]:
    """Run pytest on `tests/unit/` (or provided args) and collect fitness metrics."""
    start = time.monotonic()
    python_exe = find_python(repo_root)
    targets = pytest_args if pytest_args else ["tests/unit/"]

    env = os.environ.copy()
    python_paths = [
        os.path.join(repo_root, "pipecatapp"),
        os.path.join(repo_root, "pipecatapp", "tools"),
        repo_root,
    ]
    if env.get("PYTHONPATH"):
        python_paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.path.pathsep.join(python_paths)
    env.setdefault("MPLBACKEND", "Agg")

    res = subprocess.run(
        [python_exe, "-m", "pytest", *targets],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = (res.stdout or "") + ("\n" + res.stderr if res.stderr else "")
    counts = parse_pytest_summary(combined)
    result: Dict[str, Any] = {
        "passed": res.returncode == 0,
        "returncode": res.returncode,
        "duration_s": round(time.monotonic() - start, 3),
        **counts,
    }
    if res.returncode != 0:
        result["tail"] = combined.splitlines()[-30:]
    return result


def run_oracle(
    base_ref: str = "HEAD",
    files: Optional[List[str]] = None,
    skip_tests: bool = False,
    pytest_args: Optional[List[str]] = None,
    repo_root: str = REPO_ROOT,
) -> Dict[str, Any]:
    """Execute all oracle gates and return a structured fitness scoreboard."""
    start = time.monotonic()
    changed_files = files if files is not None else get_changed_files(base_ref, repo_root)
    added_lines = get_added_diff_lines(base_ref, repo_root)

    checks: Dict[str, Dict[str, Any]] = {
        "nomad_tls_invariant": check_nomad_tls_invariant(repo_root),
        "tls_bypass_diff": check_tls_bypass_diff(added_lines),
        "python_compileall": check_python_compileall(repo_root),
        "diff_static_ratchet": check_diff_static_ratchet(changed_files, repo_root),
    }
    if not skip_tests:
        checks["unit_tests"] = check_unit_tests(pytest_args, repo_root)

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "base_ref": base_ref,
        "passed": all(bool(item["passed"]) for item in checks.values()),
        "total_duration_s": round(time.monotonic() - start, 3),
        "checks": checks,
    }


def _print_human_summary(report: Dict[str, Any]) -> None:
    print("=========================================")
    print("           ORACLE GATE SUMMARY           ")
    print("=========================================")
    for name, data in report["checks"].items():
        status = "PASS" if data["passed"] else "FAIL"
        extra = ""
        if name == "unit_tests":
            extra = (
                f" ({data['passed_count']} passed, {data['failed_count']} failed, "
                f"{data['error_count']} errors, {data['skipped_count']} skipped)"
            )
        elif name == "diff_static_ratchet":
            extra = f" ({len(data['files_checked'])} changed file(s))"
        print(f"  [{status}] {name} ({data['duration_s']}s){extra}")
        for violation in data.get("violations", [])[:10]:
            print(f"         -> {violation}")
        for err in data.get("errors", [])[:10]:
            print(f"         -> {err}")
        for line in data.get("tail", [])[-15:]:
            print(f"         {line}")
    print("=========================================")
    overall = "PASSED" if report["passed"] else "FAILED"
    print(f"Overall Oracle Status: {overall} ({report['total_duration_s']}s)")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Deterministic diff-ratchet and unit test oracle.")
    parser.add_argument("--repo-root", default=REPO_ROOT, help="Repository or worktree root to verify.")
    parser.add_argument("--base", default="HEAD", help="Git ref to diff against (default: HEAD).")
    parser.add_argument("--files", nargs="+", default=None, help="Explicit file list for diff-ratchet.")
    parser.add_argument("--skip-tests", action="store_true", help="Skip pytest and run invariant/static gates only.")
    parser.add_argument("--json", action="store_true", help="Emit JSON scoreboard to stdout.")
    parser.add_argument("--record", default=None, help="Append JSON scoreboard line to the specified JSONL file.")

    args, unknown_pytest_args = parser.parse_known_args(argv)
    target_root = os.path.abspath(args.repo_root)
    report = run_oracle(
        base_ref=args.base,
        files=args.files,
        skip_tests=args.skip_tests,
        pytest_args=unknown_pytest_args or None,
        repo_root=target_root,
    )

    if args.record:
        record_path = args.record if os.path.isabs(args.record) else os.path.join(target_root, args.record)
        os.makedirs(os.path.dirname(record_path) or ".", exist_ok=True)
        with open(record_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(report) + "\n")

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_human_summary(report)

    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
