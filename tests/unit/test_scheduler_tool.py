import pytest
import asyncio
import sys
from unittest.mock import MagicMock, patch

_mock_names = [
    'apscheduler', 'apscheduler.schedulers', 'apscheduler.schedulers.asyncio',
    'apscheduler.triggers', 'apscheduler.triggers.cron',
    'apscheduler.triggers.interval', 'apscheduler.triggers.date',
]
_prior_modules = {name: sys.modules.get(name) for name in _mock_names}
for _name in _mock_names:
    sys.modules[_name] = MagicMock()

from pipecatapp.tools.scheduler_tool import SchedulerTool

# Undo the sys.modules mocks now that the module under test is imported
for _name, _prior in _prior_modules.items():
    if _prior is None:
        sys.modules.pop(_name, None)
    else:
        sys.modules[_name] = _prior

@pytest.fixture(autouse=True)
def isolated_scheduler():
    # conftest mocks apscheduler session-wide (it is not installed), so
    # AsyncIOScheduler's MagicMock return_value is shared across every
    # SchedulerTool instance in the session. Swap in a fresh module mock
    # per test (via sys.modules, since the conftest package mocks are not
    # linked and dotted-path patching would hit the wrong object).
    original = sys.modules['apscheduler.schedulers.asyncio']
    fresh_module = MagicMock()
    sys.modules['apscheduler.schedulers.asyncio'] = fresh_module
    yield fresh_module
    sys.modules['apscheduler.schedulers.asyncio'] = original


def test_scheduler_tool_initialization():
    tool = SchedulerTool()
    assert tool.name == "scheduler"
    # tool.scheduler.start should be called
    tool.scheduler.start.assert_called_once()

def test_add_cron_job_invalid():
    tool = SchedulerTool()
    res = asyncio.run(tool.add_cron_job("msg", "invalid cron"))
    assert "Error: Cron expression must have exactly 5 fields" in res

def test_add_cron_job_success():
    tool = SchedulerTool()
    tool.scheduler.add_job.return_value = MagicMock(id="123", next_run_time="now")

    res = asyncio.run(tool.add_cron_job("my cron", "0 9 * * *"))
    assert "Scheduled cron job" in res
    assert "123" in res

def test_add_interval_job_invalid():
    tool = SchedulerTool()
    res = asyncio.run(tool.add_interval_job("msg", 0, 0, 0))
    assert "Error: Interval must be greater than 0" in res

def test_add_interval_job_success():
    tool = SchedulerTool()
    tool.scheduler.add_job.return_value = MagicMock(id="123", next_run_time="now")

    res = asyncio.run(tool.add_interval_job("my interval", minutes=5))
    assert "Scheduled interval job" in res
    assert "123" in res

def test_list_jobs():
    tool = SchedulerTool()

    # Mock empty
    tool.scheduler.get_jobs.return_value = []
    assert "No scheduled jobs" in tool.list_jobs()

    # Mock with job
    mock_job = MagicMock(id="123", next_run_time="now", args=["test msg"])
    tool.scheduler.get_jobs.return_value = [mock_job]
    res = tool.list_jobs()
    assert "test msg" in res
    assert "123" in res

def test_remove_job():
    tool = SchedulerTool()
    res = tool.remove_job("123")
    assert "removed" in res
    tool.scheduler.remove_job.assert_called_with("123")
