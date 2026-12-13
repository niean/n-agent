import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.application.information_flow_service import ReleaseResult
from app.application.schedule_run_service import ScheduleRunService
from app.application.scheduled_agent_executor import ScheduledAgentResult
from app.domain.gateway_policy import GatewayPolicy
from app.domain.information_flow import (
    InformationReleaseDecision,
    ReleaseTarget,
)
from app.domain.policy import PolicyOutcome
from app.domain.schedule import (
    DeliveryResult,
    DeliveryTarget,
    DeliveryTargetType,
    ScheduledTask,
    ScheduledTaskClaim,
    ScheduledTaskExecutionStatus,
    ScheduleExpression,
    ScheduleTimezone,
)


NOW = datetime(2026, 6, 16, 0, 0, tzinfo=timezone.utc)


def _task(*, next_run_at=None, delivery_target=None):
    return ScheduledTask(
        id="task-1",
        name="Daily",
        prompt="summarize",
        schedule=ScheduleExpression("* * * * *"),
        timezone=ScheduleTimezone("UTC"),
        session_id="session-1",
        delivery_target=delivery_target or DeliveryTarget.dashboard(),
        next_run_at=next_run_at or NOW,
    )


def _claim(*, claimed_next_run_at=None, task=None, skipped=False):
    """Build a claim.  claimed_next_run_at defaults to NOW (on-time).

    For skipped_missed tests, pass claimed_next_run_at in the past
    (beyond missed_grace_seconds=300).
    """
    task = task or _task()
    ct = claimed_next_run_at or task.next_run_at
    return ScheduledTaskClaim(
        task,
        "claim-1",
        "owner-1",
        NOW + timedelta(seconds=900),
        ct,
        ct,
        "due",
        skipped,
    )


class FakeRegistry:
    def __init__(self, claim=None, stale=False):
        self.claim = claim
        self.started = []
        self.completed = []
        self.delivered = []
        self.stale = stale
        self.dashboard_unread = False
        self.recover_stale_calls = []

    async def claim_task_for_run_now(self, task_id, now, lease_seconds):
        return self.claim

    async def claim_due_tasks(self, now, limit, lease_seconds):
        return [self.claim] if self.claim else []

    async def record_execution_started(self, execution):
        self.started.append(execution)
        return execution

    async def record_execution_completed(self, execution):
        self.completed.append(execution)
        return not self.stale

    async def record_delivery_result(self, execution):
        self.delivered.append(execution)
        return not self.stale

    async def recover_stale_executions(self, now):
        self.recover_stale_calls.append(now)
        return 0

    async def mark_dashboard_unread(self, task_id, claim_id, lease_owner):
        self.dashboard_unread = True
        return True


class FakeExecutor:
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def run(self, task):
        self.calls.append(task)
        return self.result


class FakeDelivery:
    def __init__(self):
        self.contents = []

    async def deliver(self, target, content):
        self.contents.append(content)
        return DeliveryResult("success")


@pytest.mark.asyncio
async def test_explicit_agent_cancel_completes_schedule_without_delivery():
    from app.domain.agent_run import RunCancelledError

    class CancelledExecutor:
        async def run(self, task):
            raise RunCancelledError("agent-run")

    registry = FakeRegistry(_claim())
    delivery = FakeDelivery()
    service = ScheduleRunService(registry, CancelledExecutor(), delivery)
    result = await service.run_claim(_claim(), now=NOW)
    assert result["status"] == "cancelled"
    assert registry.completed[0].status.value == "cancelled"
    assert delivery.contents == []


@pytest.mark.asyncio
async def test_shutdown_cancellation_keeps_schedule_result_unknown():
    started = asyncio.Event()

    class ShutdownExecutor:
        async def run(self, task):
            started.set()
            await asyncio.Future()

    registry = FakeRegistry(_claim())
    service = ScheduleRunService(registry, ShutdownExecutor(), FakeDelivery())
    running = asyncio.create_task(service.run_claim(_claim(), now=NOW))
    await started.wait()
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert registry.completed == []


@pytest.mark.asyncio
async def test_executor_cancellation_completes_claim_and_runs_next_claim():
    class BatchRegistry(FakeRegistry):
        async def claim_due_tasks(self, now, limit, lease_seconds):
            next_task = replace(_task(), id="task-2")
            return [_claim(), replace(_claim(task=next_task), claim_id="claim-2")]

    class FencedExecutor(FakeExecutor):
        async def run(self, task):
            if not self.calls:
                self.calls.append(task)
                asyncio.current_task().cancel()
                await asyncio.sleep(0)
            return await super().run(task)

    registry = BatchRegistry()
    delivery = FakeDelivery()
    service = ScheduleRunService(
        registry,
        FencedExecutor(ScheduledAgentResult(ScheduledTaskExecutionStatus.SUCCEEDED, output="done")),
        delivery,
    )

    assert [result["status"] for result in await service.run_due_claims(NOW)] == [
        "cancelled", "succeeded",
    ]
    assert [execution.status.value for execution in registry.completed] == ["cancelled", "succeeded"]
    assert [execution.task_id for execution in registry.completed] == ["task-1", "task-2"]
    assert delivery.contents == ["done"]


@pytest.mark.asyncio
async def test_schedule_passes_exact_persisted_business_execution_identity():
    class LinkedExecutor:
        received = None

        async def run_for_execution(self, task, *, execution_id, parent_run_id):
            self.received = (execution_id, parent_run_id)
            return ScheduledAgentResult(ScheduledTaskExecutionStatus.SUCCEEDED, output="done")

    registry = FakeRegistry(_claim())
    executor = LinkedExecutor()
    service = ScheduleRunService(registry, executor, FakeDelivery())
    await service.run_claim(_claim(), now=NOW, trigger_run_id="manual-trigger")
    assert executor.received == (registry.started[0].id, "manual-trigger")
    assert registry.started[0].trigger_run_id == "manual-trigger"
    assert registry.completed[0].trigger_run_id == "manual-trigger"


@pytest.mark.asyncio
async def test_run_due_claims_recovers_missing_origin_sessions_before_claiming():
    registry = FakeRegistry(_claim())
    recovered = []

    async def recover():
        recovered.append(True)

    service = ScheduleRunService(
        registry,
        FakeExecutor(ScheduledAgentResult(status=ScheduledTaskExecutionStatus.SUCCEEDED, output="done")),
        FakeDelivery(),
        recover_missing_origin_sessions=recover,
    )

    await service.run_due_claims(now=NOW)

    assert recovered == [True]


@pytest.mark.asyncio
async def test_run_claim_records_failed_and_completes_on_executor_timeout():
    registry = FakeRegistry(_claim())

    class HangingExecutor:
        async def run(self, task):
            await asyncio.sleep(10)
            return ScheduledAgentResult(ScheduledTaskExecutionStatus.SUCCEEDED, output="never")

    service = ScheduleRunService(
        registry,
        HangingExecutor(),
        FakeDelivery(),
        execution_timeout_seconds=0.05,
    )

    await service.run_claim(_claim(), now=NOW)

    assert registry.completed
    assert registry.completed[0].status is ScheduledTaskExecutionStatus.FAILED
    assert "timed out" in (registry.completed[0].error or "")


@pytest.mark.asyncio
async def test_run_claim_records_failed_on_executor_exception():
    registry = FakeRegistry(_claim())

    class RaisingExecutor:
        async def run(self, task):
            raise RuntimeError("boom")

    service = ScheduleRunService(registry, RaisingExecutor(), FakeDelivery())

    await service.run_claim(_claim(), now=NOW)

    assert registry.completed
    assert registry.completed[0].status is ScheduledTaskExecutionStatus.FAILED
    assert "boom" in (registry.completed[0].error or "")


@pytest.mark.asyncio
async def test_run_now_and_run_due_claims_recover_stale_executions_before_claim():
    registry = FakeRegistry(None)
    service = ScheduleRunService(
        registry,
        FakeExecutor(ScheduledAgentResult(ScheduledTaskExecutionStatus.SUCCEEDED, output="done")),
        FakeDelivery(),
    )

    await service.run_now("task-1", now=NOW)
    await service.run_due_claims(now=NOW)

    assert registry.recover_stale_calls == [NOW, NOW]


@pytest.mark.asyncio
async def test_run_now_claims_and_runs_shared_path():
    registry = FakeRegistry(_claim())
    delivery = FakeDelivery()
    service = ScheduleRunService(
        registry,
        FakeExecutor(ScheduledAgentResult(status=ScheduledTaskExecutionStatus.SUCCEEDED, output="done")),
        delivery,
    )

    result = await service.run_now("task-1", now=NOW)

    await _wait_for(lambda: bool(registry.completed))
    assert result["status"] == "triggered"
    assert result["claim_id"] == "claim-1"
    assert registry.started
    assert registry.completed[0].status is ScheduledTaskExecutionStatus.SUCCEEDED
    assert delivery.contents == ["done"]
    assert registry.dashboard_unread is True


@pytest.mark.asyncio
async def test_skipped_missed_does_not_execute_or_deliver():
    """Two-segment model: SchedulePolicy detects past grace post-claim."""
    past = NOW - timedelta(seconds=301)
    registry = FakeRegistry(_claim(claimed_next_run_at=past))
    executor = FakeExecutor(ScheduledAgentResult(status=ScheduledTaskExecutionStatus.SUCCEEDED, output="done"))
    delivery = FakeDelivery()
    service = ScheduleRunService(registry, executor, delivery, missed_grace_seconds=300)

    await service.run_due_claims(now=NOW)

    assert executor.calls == []
    assert delivery.contents == []
    assert registry.completed[0].status is ScheduledTaskExecutionStatus.SKIPPED_MISSED


@pytest.mark.asyncio
async def test_blocked_execution_delivers_safety_summary():
    registry = FakeRegistry(_claim())
    delivery = FakeDelivery()
    service = ScheduleRunService(
        registry,
        FakeExecutor(ScheduledAgentResult(status=ScheduledTaskExecutionStatus.BLOCKED, error="blocked prompt")),
        delivery,
    )

    await service.run_due_claims(now=NOW)

    assert registry.completed[0].status is ScheduledTaskExecutionStatus.BLOCKED
    assert "blocked prompt" in delivery.contents[0]


@pytest.mark.asyncio
async def test_stale_completion_does_not_deliver():
    registry = FakeRegistry(_claim(), stale=True)
    delivery = FakeDelivery()
    service = ScheduleRunService(
        registry,
        FakeExecutor(ScheduledAgentResult(status=ScheduledTaskExecutionStatus.SUCCEEDED, output="done")),
        delivery,
    )

    await service.run_due_claims(now=NOW)

    assert delivery.contents == []


@pytest.mark.asyncio
async def test_silent_delivery_ends_before_outbound_call():
    """silent delivery_mode -> no outbound client call."""
    task = _task(delivery_target=DeliveryTarget.silent())
    registry = FakeRegistry(_claim(task=task))
    delivery = FakeDelivery()
    service = ScheduleRunService(
        registry,
        FakeExecutor(ScheduledAgentResult(status=ScheduledTaskExecutionStatus.SUCCEEDED, output="done")),
        delivery,
    )

    await service.run_due_claims(now=NOW)

    assert delivery.contents == []
    assert registry.completed[0].status is ScheduledTaskExecutionStatus.SUCCEEDED
    assert registry.dashboard_unread is False


@pytest.mark.asyncio
async def test_deny_records_blocked_and_completes_claim():
    """Post-claim deny -> record BLOCKED + complete claim normally."""
    from app.domain.schedule import ScheduledTaskStatus

    task = ScheduledTask(
        **{**_task().__dict__, "enabled": False, "status": ScheduledTaskStatus.PAUSED}
    )
    registry = FakeRegistry(_claim(task=task))
    executor = FakeExecutor(ScheduledAgentResult(status=ScheduledTaskExecutionStatus.SUCCEEDED, output="done"))
    delivery = FakeDelivery()
    service = ScheduleRunService(registry, executor, delivery)

    await service.run_due_claims(now=NOW)

    assert executor.calls == []
    assert delivery.contents == []
    assert registry.completed[0].status is ScheduledTaskExecutionStatus.BLOCKED


# ---------------------------------------------------------------------------
# S6: ORIGIN delivery pipeline tests (InformationFlow -> GatewayPolicy -> Outbound)
# ---------------------------------------------------------------------------


class FakeInformationFlow:
    """Spy for InformationFlowService.release()."""

    def __init__(self, *, allowed: bool = True, sanitized_content: str | None = None):
        self._allowed = allowed
        self._sanitized = sanitized_content
        self.release_calls: list[dict] = []

    def release(self, content, target, *, classification=None, origin="", labels=frozenset()):
        self.release_calls.append({"content": content, "target": target, "origin": origin})
        if self._allowed:
            return ReleaseResult(
                allowed=True,
                content=self._sanitized if self._sanitized is not None else content,
                error=None,
                decision=InformationReleaseDecision(
                    verdict=PolicyOutcome.ALLOW,
                    transform=None,
                    allowed_fields=frozenset(),
                    retention="raw",
                    audit_level="summary",
                    reason="test_allow",
                ),
            )
        return ReleaseResult(
            allowed=False,
            content=None,
            error="denied",
            decision=InformationReleaseDecision(
                verdict=PolicyOutcome.DENY,
                transform=None,
                allowed_fields=frozenset(),
                retention="none",
                audit_level="summary",
                reason="test_deny",
            ),
        )


def _origin_task(*, origin=None, target_ctx=None):
    """Build a task with ORIGIN delivery target and matching origin context."""
    ctx = origin or {"platform": "feishu", "receive_id": "oc_1", "receive_id_type": "chat_id", "thread_id": ""}
    return ScheduledTask(
        id="task-1",
        name="Daily",
        prompt="summarize",
        schedule=ScheduleExpression("* * * * *"),
        timezone=ScheduleTimezone("UTC"),
        session_id="session-1",
        delivery_target=DeliveryTarget.origin(target_ctx or ctx),
        next_run_at=NOW,
        origin=dict(ctx),
    )


@pytest.mark.asyncio
async def test_origin_delivery_full_pipeline():
    """ORIGIN delivery: InformationFlow release -> GatewayPolicy allow -> OutboundDelivery called."""
    info_flow = FakeInformationFlow(sanitized_content="sanitized:done")
    delivery = FakeDelivery()
    service = ScheduleRunService(
        FakeRegistry(_claim(task=_origin_task())),
        FakeExecutor(ScheduledAgentResult(status=ScheduledTaskExecutionStatus.SUCCEEDED, output="done")),
        delivery,
        information_flow_service=info_flow,
        gateway_policy=GatewayPolicy(),
    )

    await service.run_due_claims(now=NOW)

    # InformationFlow.release called with GATEWAY target
    assert len(info_flow.release_calls) == 1
    assert info_flow.release_calls[0]["target"] is ReleaseTarget.GATEWAY
    assert info_flow.release_calls[0]["content"] == "done"

    # OutboundDelivery called with sanitized content (not original)
    assert delivery.contents == ["sanitized:done"]

    # Delivery recorded as success
    assert registry_delivered_status(service) == "success"


@pytest.mark.asyncio
async def test_origin_delivery_gateway_denied():
    """ORIGIN delivery: GatewayPolicy denies on origin mismatch -> OutboundDelivery NOT called."""
    origin_ctx = {"platform": "feishu", "receive_id": "oc_1", "receive_id_type": "chat_id", "thread_id": ""}
    target_ctx = {"platform": "feishu", "receive_id": "oc_different", "receive_id_type": "chat_id", "thread_id": ""}
    info_flow = FakeInformationFlow()
    delivery = FakeDelivery()
    service = ScheduleRunService(
        FakeRegistry(_claim(task=_origin_task(origin=origin_ctx, target_ctx=target_ctx))),
        FakeExecutor(ScheduledAgentResult(status=ScheduledTaskExecutionStatus.SUCCEEDED, output="done")),
        delivery,
        information_flow_service=info_flow,
        gateway_policy=GatewayPolicy(),
    )

    await service.run_due_claims(now=NOW)

    # InformationFlow was called (release happens before gateway check)
    assert len(info_flow.release_calls) == 1

    # OutboundDelivery NOT called (gateway denied)
    assert delivery.contents == []

    # Delivery recorded as failed with gateway_denied
    status = registry_delivered_status(service)
    assert status == "failed"
    assert "gateway_denied" in (registry_delivered_error(service) or "")


@pytest.mark.asyncio
async def test_origin_delivery_information_flow_denied():
    """ORIGIN delivery: InformationFlow denies -> OutboundDelivery NOT called."""
    info_flow = FakeInformationFlow(allowed=False)
    delivery = FakeDelivery()
    service = ScheduleRunService(
        FakeRegistry(_claim(task=_origin_task())),
        FakeExecutor(ScheduledAgentResult(status=ScheduledTaskExecutionStatus.SUCCEEDED, output="done")),
        delivery,
        information_flow_service=info_flow,
        gateway_policy=GatewayPolicy(),
    )

    await service.run_due_claims(now=NOW)

    # InformationFlow was called
    assert len(info_flow.release_calls) == 1

    # OutboundDelivery NOT called (information flow denied)
    assert delivery.contents == []

    # Delivery recorded as failed with information_flow_denied
    status = registry_delivered_status(service)
    assert status == "failed"
    assert "information_flow_denied" in (registry_delivered_error(service) or "")


def registry_delivered_status(service: ScheduleRunService) -> str | None:
    """Extract delivery_status from the last delivered execution."""
    delivered = service.registry.delivered  # type: ignore[attr-defined]
    if not delivered:
        return None
    return delivered[-1].delivery_status


def registry_delivered_error(service: ScheduleRunService) -> str | None:
    """Extract delivery_error from the last delivered execution."""
    delivered = service.registry.delivered  # type: ignore[attr-defined]
    if not delivered:
        return None
    return delivered[-1].delivery_error


async def _wait_for(predicate, attempts: int = 20) -> None:
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("background scheduled task did not finish")


def _feishu_target():
    return DeliveryTarget.feishu({"conversation_id": "conv", "platform": "feishu",
                                  "receive_id": "oc_selected", "receive_id_type": "chat_id"})


class VerifiedDelivery:
    def __init__(self, code=None):
        self.code = code
        self.targets = []

    async def validate_snapshot(self, target):
        from app.application.schedule_delivery_service import ScheduleDeliveryError
        self.targets.append(target)
        if self.code:
            raise ScheduleDeliveryError(self.code)
        return target


@pytest.mark.asyncio
@pytest.mark.parametrize("code,reason", [(None, None),
    ("conversation_not_found", "target_deleted"), ("platform_unavailable", "platform_unavailable"),
    ("unsupported_address_type", "target_unverified"), ("snapshot_mismatch", "target_mismatch")])
async def test_explicit_feishu_verified_without_origin_and_failure_preserves_execution(code, reason):
    task = _task(delivery_target=_feishu_target())
    registry = FakeRegistry(_claim(task=task))
    delivery = FakeDelivery()
    resolver = VerifiedDelivery(code)
    service = ScheduleRunService(registry,
        FakeExecutor(ScheduledAgentResult(ScheduledTaskExecutionStatus.SUCCEEDED, output="saved dialogue")),
        delivery, delivery_service=resolver)
    await service.run_due_claims(now=NOW)
    assert delivery.contents == ([] if reason else ["saved dialogue"])
    assert resolver.targets == [task.delivery_target]
    assert registry.completed[0].output == "saved dialogue"
    assert registry.completed[0].status is ScheduledTaskExecutionStatus.SUCCEEDED
    assert registry.delivered[0].delivery_error == reason
    assert registry.dashboard_unread is False


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["resolver", "authorization", "information_flow"])
async def test_explicit_feishu_fails_closed_before_sending(failure):
    from app.domain.policy import PolicyDecision
    registry = FakeRegistry(_claim(task=_task(delivery_target=_feishu_target())))
    delivery = FakeDelivery()
    flow = FakeInformationFlow(allowed=failure != "information_flow")
    service = ScheduleRunService(registry,
        FakeExecutor(ScheduledAgentResult(ScheduledTaskExecutionStatus.SUCCEEDED, output="done")),
        delivery, information_flow_service=flow,
        delivery_service=None if failure == "resolver" else VerifiedDelivery())
    if failure == "authorization":
        class Deny:
            def evaluate(self, request):
                return PolicyDecision(PolicyOutcome.DENY, "denied")
        service._delivery_authorization_policy = Deny()
    await service.run_due_claims(now=NOW)
    assert delivery.contents == []
    assert registry.delivered[0].delivery_error == {
        "resolver": "target_unverified", "authorization": "authorization_denied",
        "information_flow": "information_flow_denied"}[failure]
    assert registry.dashboard_unread is False


@pytest.mark.asyncio
async def test_explicit_delivery_uses_claim_snapshot_and_keeps_dialogue_on_send_failure():
    from dataclasses import replace

    task = _task(delivery_target=_feishu_target())
    claim = _claim(task=task)
    registry = FakeRegistry(claim)
    resolver = VerifiedDelivery()

    class EditingExecutor:
        async def run(self, claimed_task):
            registry.claim = _claim(task=replace(task, delivery_target=DeliveryTarget.dashboard()))
            return ScheduledAgentResult(ScheduledTaskExecutionStatus.SUCCEEDED, output="saved dialogue")

    class FailedDelivery:
        async def deliver(self, target, content):
            assert target == task.delivery_target
            assert content == "saved dialogue"
            raise RuntimeError("secret oc_selected")

    service = ScheduleRunService(registry, EditingExecutor(), FailedDelivery(), delivery_service=resolver)
    await service.run_claim(claim, now=NOW)
    assert resolver.targets == [task.delivery_target]
    assert registry.completed[0].output == "saved dialogue"
    assert registry.delivered[0].delivery_error == "send_failed"
    assert registry.delivered[0].status is ScheduledTaskExecutionStatus.SUCCEEDED
    assert registry.dashboard_unread is False


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["due", "manual"])
async def test_schedule_span_contains_agent_and_delivery(monkeypatch, entry):
    from app.application import telemetry_details as td
    from app.infrastructure.observability.sanitizer import LogSanitizer
    monkeypatch.setattr(td, "_config", (LogSanitizer().sanitize, 2048))
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from app.application import telemetry_semantics as ts

    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(ts, "get_tracer", lambda: provider.get_tracer("test"))
    contexts = []

    class Executor:
        async def run(self, task):
            with ts.invoke_agent_span(session_id=task.session_id, source="schedule"):
                contexts.append(trace.get_current_span().get_span_context())
            return ScheduledAgentResult(ScheduledTaskExecutionStatus.SUCCEEDED, output="done")

    class Delivery:
        async def deliver(self, target, content):
            contexts.append(trace.get_current_span().get_span_context())
            return DeliveryResult("success")

    registry = FakeRegistry(_claim())
    service = ScheduleRunService(registry, Executor(), Delivery())
    try:
        if entry == "manual":
            await service.run_now("task-1", now=NOW)
            await _wait_for(lambda: bool(registry.delivered))
        else:
            await service.run_due_claims(now=NOW)
        spans = exporter.get_finished_spans()
        schedule = next((s for s in spans if s.name == "schedule.run"), None)
        assert schedule is not None, "scheduled execution must have an entry span"
        agent = next(s for s in spans if s.name == "invoke_agent n-agent")
        assert agent.parent.span_id == schedule.context.span_id
        assert contexts[0].trace_id == contexts[1].trace_id == schedule.context.trace_id
        assert contexts[1].span_id == schedule.context.span_id
        assert schedule.attributes["nagent.schedule.task_id"] == "task-1"
        assert schedule.attributes["nagent.schedule.outcome"] == "success"
        assert "summarize" in schedule.attributes["nagent.content.input_messages"]
        assert "done" in schedule.attributes["nagent.content.output_messages"]
        assert not trace.get_current_span().get_span_context().is_valid
    finally:
        provider.shutdown()
