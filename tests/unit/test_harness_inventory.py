import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import harness_inventory as hi  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "harness_inventory.py"


def _make_good_tree(root: Path) -> Path:
    (root / "AGENTS.md").write_text("vendor memory forbidden; lock-in policy applies\n")
    (root / "README.md").write_text("# test\n")
    (root / "CLAUDE.md").write_text("see AGENTS.md\n")
    (root / "GEMINI.md").write_text("see AGENTS.md\n")
    (root / ".opencode").mkdir()
    (root / ".opencode" / "opencode.json").write_text("{}")
    (root / "group_vars").mkdir()
    (root / "group_vars" / "all.yaml").write_text("litellm_master_key: x\nopenrouter_api_key: ''\n")
    (root / "ansible" / "roles" / "llama_cpp").mkdir(parents=True)
    (root / "ansible" / "roles" / "forgejo").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "scripts" / "agent_worktree.sh").write_text("#!/bin/sh\n")
    return root


def test_good_tree_has_no_missing_required(tmp_path):
    report = hi.inventory(_make_good_tree(tmp_path))
    assert report["missing_required"] == []
    assert all(c["present"] for c in report["checks"])


def test_empty_tree_reports_all_required_missing(tmp_path):
    report = hi.inventory(tmp_path)
    assert {c["check"] for c in report["checks"]} == set(report["missing_required"])
    assert report["missing_required"]


def test_router_requires_both_litellm_and_openrouter(tmp_path):
    root = _make_good_tree(tmp_path)
    (root / "group_vars" / "all.yaml").write_text("litellm_master_key: x\n")
    report = hi.inventory(root)
    router = next(c for c in report["checks"] if c["check"] == "provider_router")
    assert router["present"] is False


def test_cli_strict_exit_codes(tmp_path):
    good = subprocess.run([sys.executable, str(SCRIPT), "--root", str(_make_good_tree(tmp_path)), "--strict"],
                          capture_output=True, text=True)
    assert good.returncode == 0, good.stdout + good.stderr
    bad = subprocess.run([sys.executable, str(SCRIPT), "--root", str(tmp_path / "nope"), "--strict"],
                         capture_output=True, text=True)
    assert bad.returncode == 1
    lax = subprocess.run([sys.executable, str(SCRIPT), "--root", str(tmp_path / "nope")],
                         capture_output=True, text=True)
    assert lax.returncode == 0  # informational without --strict


def test_cli_json_format(tmp_path):
    out = subprocess.run([sys.executable, str(SCRIPT), "--root", str(_make_good_tree(tmp_path)), "--format", "json"],
                         capture_output=True, text=True)
    assert out.returncode == 0
    assert json.loads(out.stdout)["missing_required"] == []
