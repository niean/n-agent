import asyncio
from unittest.mock import AsyncMock

import pytest

from app.application.evaluation_capture import EvaluationCaptureService, EvaluationSamplingPolicy


@pytest.mark.asyncio
@pytest.mark.parametrize("rate", [None, 0, 1])
async def test_registered_sources(rate, caplog):
    registry = {"e2e-d": "dashboard", "cli-c": "cli", "acp-a": "acp", "cli-wrong": "cli"}
    ready = asyncio.Event()

    async def lookup(service, session_id):
        await ready.wait()
        assert service == "n-agent"
        if session_id.startswith(("cli-error", "e2e-error")):
            raise OSError()
        return registry.get(session_id)

    query = AsyncMock(side_effect=lookup)
    store = AsyncMock()
    capture = EvaluationCaptureService(
        policy_provider=lambda: None if rate is None else EvaluationSamplingPolicy(
            rate=rate, session_source_allowlist=("dashboard",),
        ),
        e2e_session_source=query,
        evidence_store=store,
    )
    await capture.start()
    try:
        for session, source in [
            ("e2e-d", "dashboard"), ("cli-c", "cli"), ("acp-a", "acp"),
            ("cli-wrong", "dashboard"), ("plain", "cli"), ("plain2", "acp"),
            ("e2e-otel-x", "dashboard"), ("e2e-langfuse-x", "dashboard"),
            ("e2e-x", "dashboard"), ("eval-e2e-x", "dashboard"),
            ("cli-error", "cli"), ("e2e-error", "dashboard"), ("error-d", "dashboard"),
        ]:
            capture.capture_agent_run(subject_id=session, session_id=session,
                                      query="hello", final_answer="world", source=source)
        ready.set()
        await capture.drain()
        saved = sorted(call.args[0].session_id for call in store.save_snapshot.await_args_list)
        assert saved == (["acp-a", "cli-c", "e2e-d", "error-d", "eval-e2e-x"] if rate else [])
        if rate:
            assert "E2E registration lookup failed" in caplog.text
            assert not any(c.args[1].startswith(("e2e-otel-", "e2e-langfuse-"))
                           for c in query.await_args_list)
        if rate is None:
            query.assert_not_called()
    finally:
        await capture.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("rate", [0, 1])
async def test_ordinary_evidence_survives_sampling_or_unavailable_policy(rate):
    capture = EvaluationCaptureService(
        policy=EvaluationSamplingPolicy(rate=rate, session_source_allowlist=("dashboard",)),
        e2e_session_source=AsyncMock(return_value=None),
        applicability_policy_provider=lambda: None,
    )
    capture.buffer.record_tool("cli-production", {"tool": "read"})
    capture.capture_agent_run(
        subject_id="run", session_id="cli-production", source="dashboard",
        query="hello", final_answer="world",
    )
    await capture.drain()
    assert capture.buffer.drain("cli-production")["tools"] == [{"tool": "read"}]
    assert capture.counters.snapshot()["selected"] == rate
