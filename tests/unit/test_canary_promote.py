import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../scripts")))

import canary_promote


def test_classify_tier_a_and_b():
    tier_a = canary_promote.classify_tier(["pipecatapp/app.py", "tests/unit/test_app.py"])
    assert tier_a["tier"] == "A"
    assert tier_a["requires_human_approval"] is False

    for sensitive in (
        "scripts/oracle_gate.py",
        "bootstrap.sh",
        "AGENTS.md",
        "ansible/roles/nomad/tasks/main.yaml",
    ):
        tier_b = canary_promote.classify_tier(["pipecatapp/app.py", sensitive])
        assert tier_b["tier"] == "B"
        assert tier_b["requires_human_approval"] is True
        assert sensitive in tier_b["tier_b_files"]


def test_tier_b_blocks_apply_without_human_approval():
    res_blocked = canary_promote.run_canary(
        ["scripts/oracle_gate.py"],
        apply=True,
        human_approved=False,
    )
    assert res_blocked["passed"] is False
    assert res_blocked["status"] == "blocked_tier_b"

    with patch("canary_promote.get_nomad_job_version", return_value=4), \
         patch("canary_promote.subprocess.run", return_value=MagicMock(returncode=0, stdout="ok", stderr="")):
        res_approved = canary_promote.run_canary(
            ["scripts/oracle_gate.py"],
            apply=True,
            human_approved=True,
        )
        assert res_approved["passed"] is True
        assert res_approved["status"] == "promoted"


def test_tier_a_apply_reverts_on_deploy_failure_with_cli_certs():
    with patch("canary_promote.get_nomad_job_version", return_value=7), \
         patch("canary_promote.subprocess.run", return_value=MagicMock(returncode=1, stdout="", stderr="oom")), \
         patch("canary_promote.revert_nomad_job", return_value=True) as mock_revert:
        res = canary_promote.run_canary(["pipecatapp/web_server.py"], job_name="pipecat-app", apply=True)
        assert res["passed"] is False
        assert res["status"] == "rolled_back"
        assert res["reverted"] is True
        mock_revert.assert_called_once()
        assert mock_revert.call_args.args[0] == "pipecat-app"
        assert mock_revert.call_args.args[1] == 7
        env = mock_revert.call_args.args[2]
        assert env["NOMAD_CLIENT_CERT"].endswith("cli.cert.pem")
        assert env["NOMAD_CLIENT_KEY"].endswith("cli.key.pem")
