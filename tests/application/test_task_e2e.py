"""T4: end-to-end Task lifecycle (Manus-aligned 7-state machine).

Wires real Domain + Infrastructure + Application services together (only the
LLM-bearing ChatCompletionService is faked, so no real provider call). Verifies
the orchestration path: create -> dispatch claim -> worker runs -> task_complete
intent -> CAS finalize -> SUCCEEDED, with events and run record persisted.

NOTE: task_run_service.py / task_agent_executor.py are adapted in T5/T6; this
e2e file only covers the subset that TaskService itself can drive. Full
propose/approve/reject e2e is covered by test_task_run_service.py (T5) and
the Docker E2E suite.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.application.task_service import TaskService
from app.domain.task import Task, TaskStatus
from app.domain.task_policy import TaskPolicy
from app.infrastructure.registry.sqlite_task_registry import SQLiteTaskRegistry


def _make_services(tmp_path):
    registry = SQLiteTaskRegistry(str(tmp_path / "e2e.db"))
    policy = TaskPolicy()
    service = TaskService(
        registry=registry, policy=policy, memory_store=None,
        attachments_root=tmp_path / "atts",
        attachment_max_bytes=1024 * 1024,
        attachment_task_max_bytes=10 * 1024 * 1024,
    )
    return service, registry


@pytest.mark.asyncio
async def test_create_task_defaults_to_queued(tmp_path):
    service, registry = _make_services(tmp_path)
    task = await service.create_task(title="E2E lifecycle", created_by="e2e")
    assert task.status == TaskStatus.QUEUED
    assert task.is_archived is False

    fetched = await registry.get_task(task.id)
    assert fetched is not None
    assert fetched.status == TaskStatus.QUEUED

    events = await registry.list_events(task.id)
    assert any(e.kind == "created" for e in events)


@pytest.mark.asyncio
async def test_claim_transitions_queued_to_running(tmp_path):
    service, registry = _make_services(tmp_path)
    task = await service.create_task(title="claim me", created_by="e2e")

    result = await registry.claim_task(task.id, "lock-1", 900)
    assert result is not None
    assert result.task.status == TaskStatus.RUNNING
    assert result.run.id is not None
    assert result.task.current_run_id == result.run.id

    fetched = await registry.get_task(task.id)
    assert fetched.status == TaskStatus.RUNNING
    assert fetched.claim_lock == "lock-1"


@pytest.mark.asyncio
async def test_finish_run_completed_transitions_to_succeeded(tmp_path):
    service, registry = _make_services(tmp_path)
    task = await service.create_task(title="finish me", created_by="e2e")
    claim = await registry.claim_task(task.id, "lock-1", 900)
    from app.domain.task import FinishRunCommand, TaskRunOutcome
    result = await registry.finish_run(FinishRunCommand(
        task_id=task.id, run_id=claim.run.id, claim_lock="lock-1",
        outcome=TaskRunOutcome.COMPLETED, summary="all done",
        target_task_status=TaskStatus.SUCCEEDED,
    ))
    assert result.task.status == TaskStatus.SUCCEEDED
    assert result.task.result == "all done"
    assert result.task.consecutive_failures == 0

    runs = await registry.list_runs(task.id)
    assert len(runs) >= 1
    assert runs[0].outcome == TaskRunOutcome.COMPLETED


@pytest.mark.asyncio
async def test_propose_approve_cycle(tmp_path):
    """propose_change -> WAITING_APPROVAL; approve -> QUEUED."""
    service, registry = _make_services(tmp_path)
    task = await service.create_task(title="propose me", created_by="e2e")
    claim = await registry.claim_task(task.id, "lock-1", 900)

    # Worker proposes a change
    result = await service.propose_change(
        task.id, "switch to plan B", run_id=claim.run.id,
    )
    assert result["outcome"] == "waiting_approval"

    # Task is now WAITING_APPROVAL (claim released by the state transition;
    # in production T5's run finalization releases the claim atomically, but
    # the TaskService.propose_change path writes the event and advances state
    # regardless).
    events = await registry.list_events(task.id)
    assert any(e.kind == "change_proposed" for e in events)

    # Simulate run finalization releasing the claim (T5 would do this via
    # TaskRunService.finish_run with outcome=WAITING_APPROVAL).
    from app.domain.task import FinishRunCommand, TaskRunOutcome
    await registry.finish_run(FinishRunCommand(
        task_id=task.id, run_id=claim.run.id, claim_lock="lock-1",
        outcome=TaskRunOutcome.WAITING_APPROVAL,
        target_task_status=TaskStatus.WAITING_APPROVAL,
    ))

    # User approves
    approve_result = await service.approve_change(task.id)
    assert approve_result["decision"] == "approved"

    fetched = await registry.get_task(task.id)
    assert fetched.status == TaskStatus.QUEUED

    events = await registry.list_events(task.id)
    assert any(e.kind == "change_approved" for e in events)


@pytest.mark.asyncio
async def test_retry_failed_task(tmp_path):
    service, registry = _make_services(tmp_path)
    task = await service.create_task(title="flaky", created_by="e2e")
    # Directly place in FAILED (bypass run path)
    await registry.update_task(
        task.id, {"status": TaskStatus.FAILED}, expected_version=1,
    )
    await service.retry_task(task.id)
    fetched = await registry.get_task(task.id)
    assert fetched.status == TaskStatus.QUEUED


@pytest.mark.asyncio
async def test_cancel_queued_task(tmp_path):
    service, registry = _make_services(tmp_path)
    task = await service.create_task(title="cancel me", created_by="e2e")
    await service.cancel_task(task.id)
    fetched = await registry.get_task(task.id)
    assert fetched.status == TaskStatus.CANCELLED
    events = await registry.list_events(task.id)
    assert any(e.kind == "cancelled" for e in events)


# ---------------------------------------------------------------------------
# Cancel convergence with real TaskRunner + TaskRunService (20261231 bug)
# ---------------------------------------------------------------------------

import asyncio


class _InflightWaitingApprovalExecutor:
    """Executor 替身：worker 长时间在途（模拟真实 LLM 调用中），若不被
    asyncio 取消则最终以 WAITING_APPROVAL 收尾。"""

    def __init__(self):
        self.finished_naturally = False

    async def run(self, task, run_id, claim_lock):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            raise
        self.finished_naturally = True
        return TaskAgentResult(
            status=TaskRunOutcome.WAITING_APPROVAL, output="need approval",
        )

    async def run_goal_loop(self, task, run_id, claim_lock):
        return await self.run(task, run_id, claim_lock)


@pytest.mark.asyncio
async def test_cancel_running_task_converges_cancelled_despite_inflight_worker(
    tmp_path,
):
    """全链路复现 20261231 artifacts E2E 失败：RUNNING 任务在 worker 在途
    时被 cancel，必须真实取消 in-process worker 并收敛为 CANCELLED；
    API 返回 cancelled 时 DB 必须已是 CANCELLED。"""
    from app.application.task_run_service import TaskRunService
    from app.application.task_runner import TaskRunner
    from app.application.task_agent_executor import TaskAgentResult
    from app.domain.task import (
        FinishRunCommand, TaskConflictError, TaskRunOutcome, TaskRunStatus,
    )

    registry = SQLiteTaskRegistry(str(tmp_path / "cancel.db"))
    policy = TaskPolicy()
    runner = TaskRunner(interval_seconds=30, shutdown_grace_seconds=5)
    executor = _InflightWaitingApprovalExecutor()
    run_service = TaskRunService(
        registry=registry,
        dispatcher=runner,
        executor=executor,
        policy=policy,
        lease_seconds=900,
        max_runtime_seconds=3600,
    )
    runner.set_run_service(run_service)
    service = TaskService(
        registry=registry, policy=policy, memory_store=None,
        attachments_root=tmp_path / "atts",
        attachment_max_bytes=1024 * 1024,
        attachment_task_max_bytes=10 * 1024 * 1024,
    )
    service.set_run_service(run_service)

    task = await service.create_task(title="cancel me mid-flight", created_by="e2e")
    await run_service.dispatch_once()
    claimed = await registry.get_task(task.id)
    assert claimed.status == TaskStatus.RUNNING
    assert claimed.current_run_id is not None

    result = await service.cancel_task(task.id)
    assert result["status"] == "cancelled"

    final = await registry.get_task(task.id)
    assert final.status == TaskStatus.CANCELLED
    # in-process worker 已被真实取消（不再活跃）
    snapshot = await runner.inspect()
    assert snapshot["active"] == []
    assert not executor.finished_naturally

    # 迟到的 waiting_approval 收尾（claim 字段仍在任务行上）不得覆盖取消
    with pytest.raises(TaskConflictError):
        await registry.finish_run(FinishRunCommand(
            task_id=task.id, run_id=claimed.current_run_id,
            claim_lock=claimed.claim_lock,
            outcome=TaskRunOutcome.WAITING_APPROVAL,
            target_task_status=TaskStatus.WAITING_APPROVAL,
        ))
    assert (await registry.get_task(task.id)).status == TaskStatus.CANCELLED
    runs = await registry.list_runs(task.id)
    # terminate 已真实取消 worker 并将 run 收敛为 TERMINATED
    assert runs[0].status == TaskRunStatus.TERMINATED
