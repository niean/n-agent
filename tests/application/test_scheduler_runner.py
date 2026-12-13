import asyncio
from datetime import datetime, timezone

import pytest

from app.application.scheduler_runner import SchedulerRunner


class FakeRunService:
    def __init__(self):
        self.calls = []

    async def run_due_claims(self, now=None):
        self.calls.append(now)
        return [{"status": "ok"}]


@pytest.mark.asyncio
async def test_scheduler_runner_run_due_once_delegates_to_run_service():
    service = FakeRunService()
    runner = SchedulerRunner(service, tick_seconds=0.01)
    now = datetime(2026, 6, 16, tzinfo=timezone.utc)

    result = await runner.run_due_once(now)

    assert result == [{"status": "ok"}]
    assert service.calls == [now]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_scheduler_retries_failed_tick_and_reports_health(error):
    statuses = []

    class FailingRunService:
        async def run_due_claims(self, now=None):
            statuses.append(runner.status)
            if len(statuses) == 1:
                raise error("tick failed")
            runner.stop()
            return []

    runner = SchedulerRunner(FailingRunService(), tick_seconds=0.01)
    assert runner.status == "stopped"
    await asyncio.wait_for(runner.run(), timeout=1)
    assert statuses == ["starting", "recovering"]
    assert runner.status == "stopped"
