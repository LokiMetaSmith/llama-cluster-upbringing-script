import json
import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKTREE_SCRIPT = REPO_ROOT / "scripts" / "agent_worktree.sh"


@pytest.fixture(autouse=True)
def _clean_git_env():
    # git exports stateful env vars when running hooks (e.g. a relative
    # GIT_INDEX_FILE). Inheriting them breaks git subprocesses that run
    # inside the temporary repos these tests create.
    saved = {k: v for k, v in os.environ.items() if k.startswith("GIT_")}
    for k in saved:
        del os.environ[k]
    try:
        yield
    finally:
        os.environ.update(saved)
SAFE_OUTPUTS_SCHEMA = (
    REPO_ROOT
    / "ansible"
    / "roles"
    / "lightweight_auth_proxy"
    / "files"
    / "safe_outputs_schema.json"
)


def test_agent_worktree_session_id_deterministic():
    r1 = subprocess.run(
        [
            str(WORKTREE_SCRIPT),
            "session-id",
            "--repo",
            "org/repo",
            "--issue",
            "42",
            "--stage",
            "implement",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    r2 = subprocess.run(
        [
            str(WORKTREE_SCRIPT),
            "session-id",
            "--repo",
            "org/repo",
            "--issue",
            "42",
            "--stage",
            "implement",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    r3 = subprocess.run(
        [
            str(WORKTREE_SCRIPT),
            "session-id",
            "--repo",
            "org/repo",
            "--issue",
            "43",
            "--stage",
            "implement",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    sid1 = r1.stdout.strip()
    assert len(sid1) == 16
    assert sid1 == r2.stdout.strip()
    assert sid1 != r3.stdout.strip()


def test_agent_worktree_lifecycle(tmp_path: Path):
    # Create a local origin repo with a 'main' branch
    origin_repo = tmp_path / "origin_repo"
    origin_repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=origin_repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@local.mesh"], cwd=origin_repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test Agent"], cwd=origin_repo, check=True)
    (origin_repo / "README.md").write_text("hello\n")
    subprocess.run(["git", "add", "README.md"], cwd=origin_repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=origin_repo, check=True, capture_output=True)

    env = os.environ.copy()
    env["WORKTREE_BASE_DIR"] = str(tmp_path / "agent_factory")

    create_res = subprocess.run(
        [
            str(WORKTREE_SCRIPT),
            "create",
            "--repo",
            "loki/demo",
            "--repo-url",
            str(origin_repo),
            "--issue",
            "7",
            "--stage",
            "plan",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    wt_path = Path(create_res.stdout.strip())
    assert wt_path.is_dir()
    assert (wt_path / "README.md").exists()

    session_file = wt_path / ".agent_session.json"
    assert session_file.is_file()
    session_data = json.loads(session_file.read_text())
    assert session_data["issue_number"] == 7
    assert session_data["stage"] == "plan"
    assert session_data["branch"] == "agent/loki-demo-issue-7-plan"

    # Verify .agent_session.json is ignored by git status
    status_res = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=wt_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert ".agent_session.json" not in status_res.stdout

    # Status subcommand returns session metadata
    st_cmd = subprocess.run(
        [
            str(WORKTREE_SCRIPT),
            "status",
            "--repo",
            "loki/demo",
            "--issue",
            "7",
            "--stage",
            "plan",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(st_cmd.stdout)["session_id"] == session_data["session_id"]

    # Cleanup removes the worktree and branch
    subprocess.run(
        [
            str(WORKTREE_SCRIPT),
            "cleanup",
            "--repo",
            "loki/demo",
            "--issue",
            "7",
            "--stage",
            "plan",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert not wt_path.exists()


def test_safe_outputs_schema_validation():
    schema = json.loads(SAFE_OUTPUTS_SCHEMA.read_text())
    assert schema["title"] == "Safe-Outputs Agent Intent Manifest"

    jsonschema = pytest.importorskip("jsonschema")

    valid_manifest = {
        "schema_version": "1.0",
        "session_id": "0123456789abcdef",
        "repo_slug": "loki/llama-cluster-upbringing-script",
        "issue_number": 12,
        "stage": "implement",
        "limits": {"max_issues": 3, "max_prs": 1},
        "intents": [
            {
                "action": "open_pull_request",
                "title": "feat: add agent worktree wrapper",
                "body": "Implements issue #12.",
                "source_branch": "agent/loki-llama-cluster-issue-12-implement",
                "target_branch": "main",
            }
        ],
    }
    jsonschema.validate(instance=valid_manifest, schema=schema)

    invalid_branch_manifest = json.loads(json.dumps(valid_manifest))
    invalid_branch_manifest["intents"][0]["source_branch"] = "main"
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=invalid_branch_manifest, schema=schema)

    invalid_stage_manifest = json.loads(json.dumps(valid_manifest))
    invalid_stage_manifest["stage"] = "deploy_prod"
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=invalid_stage_manifest, schema=schema)
