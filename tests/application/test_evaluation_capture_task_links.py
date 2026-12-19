"""plan T5 S1/S3: 捕获路径任务关联记录（evaluation_capture）失败测试。

覆盖：
- 已选 + create_task 成功结果 -> upsert_task_link（task_id 唯一、
  source=受信会话来源、status=pending、constraint_summary 只落规则
  标识+计数+digest 版本）。
- 未选 / 未准入（白名单外）-> 无关联记录。
- 重复 capture 幂等：不产生重复关联（内容一致不覆盖）。
- 关联写入独立排队：普通样本提交失败不影响关联落库；关联写失败只
  计数（task_link_failed），不补采、不阻断捕获。
- 未装配约束解析能力（T16 直测路径/旧装配）-> 零行为。
- agent_graph 透传：collect_created_tasks 从 working_messages 提取
  create_task 成功结果的 id/goal（失败结果与重复 task_id 排除）。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest

from app.application.evaluation_capture import (
    EvaluationCaptureQueue,
    EvaluationCaptureService,
    EvaluationSamplingPolicy,
)
from app.application.evaluation_constraints import ConstraintParser
from app.domain.agent import AgentState

KEY = b"test-image-copy-key-material"


class FakeEvaluationService:
    def __init__(self, *, fail_submit: bool = False):
        self.requests: list[Any] = []
        self._fail_submit = fail_submit

    async def definitions_for_target(self, target_kind):
        return ()

    async def submit_sample(self, request):
        if self._fail_submit:
            raise RuntimeError("evaluation service down")
        self.requests.append(request)
        return type("SubmitSampleResult", (), {"sample_id": "s-1", "job_ids": ()})()


class FakeLinkEvidenceStore:
    """save_snapshot + task-link CRUD 的最小 fake（模拟 store 幂等语义）。"""

    def __init__(self, *, fail_links: bool = False):
        self.links: dict[str, dict[str, Any]] = {}
        self.calls: list[dict[str, Any]] = []
        self._fail_links = fail_links

    async def save_snapshot(self, target, snapshot):
        return f"snapshots/{len(self.calls):064x}.json"

    async def upsert_task_link(self, link):
        self.calls.append(dict(link))
        if self._fail_links:
            raise RuntimeError("store down")
        task_id = link["task_id"]
        existing = self.links.get(task_id)
        if existing is not None and all(
            existing.get(key) == value for key, value in link.items()
        ):
            return task_id
        self.links[task_id] = dict(link)
        return task_id

    async def get_task_link(self, task_id):
        if task_id not in self.links:
            from app.domain.evaluation.errors import EvaluationNotFoundError

            raise EvaluationNotFoundError(f"task link not found: {task_id}")
        return dict(self.links[task_id])


def make_capture_service(
    *,
    rate: float = 1.0,
    evidence_store=None,
    evaluation_service=None,
    task_constraints=None,
    **kwargs,
) -> EvaluationCaptureService:
    params: dict[str, Any] = {
        "policy": EvaluationSamplingPolicy(rate=rate),
        "queue_maxsize": 100,
        "evidence_store": (
            evidence_store if evidence_store is not None
            else FakeLinkEvidenceStore()
        ),
        "evaluation_service": (
            evaluation_service if evaluation_service is not None
            else FakeEvaluationService()
        ),
        "task_constraints": task_constraints,
    }
    params["task_link_store"] = params["evidence_store"]
    params.update(kwargs)
    return EvaluationCaptureService(**params)


def make_parser() -> ConstraintParser:
    return ConstraintParser(digest_key=KEY, key_version=1)


async def _wait_for(condition_coro_factory, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await condition_coro_factory():
            return True
        await asyncio.sleep(0.01)
    return False


def capture_once(capture, *, source="dashboard", created_tasks=None, **overrides):
    kwargs: dict[str, Any] = {
        "subject_id": "subj-1",
        "session_id": "s1",
        "query": "帮我建个任务",
        "final_answer": "已创建任务",
        "source": source,
        "run_id": "run-1",
        "created_tasks": created_tasks,
    }
    kwargs.update(overrides)
    capture.capture_agent_run(**kwargs)


@pytest.mark.asyncio
async def test_selected_capture_with_created_task_writes_link():
    store = FakeLinkEvidenceStore()
    capture = make_capture_service(
        rate=1.0, evidence_store=store, task_constraints=make_parser(),
    )
    await capture.start()
    try:
        capture_once(capture, created_tasks=[
            {"task_id": "t1", "goal": "交付两个文件 a.md 和 b.md"},
        ])
        async def _written():
            return capture.counters.snapshot()["task_link_written"] == 1
        await _wait_for(_written)
    finally:
        await capture.stop()

    assert len(store.links) == 1
    link = store.links["t1"]
    assert link["task_id"] == "t1"
    assert link["source"] == "dashboard"
    assert link["origin_session_id"] == "s1"
    assert link["parent_run_id"] == "run-1"
    assert link["status"] == "pending"
    assert bool(link["selected"]) is True
    assert link["policy_version"] == EvaluationSamplingPolicy().policy_version
    summary = link["constraint_summary_json"]
    assert summary["digest_key_version"] == 1
    assert summary["counts"]["file_count"] == 2
    # 不落明文路径/预期内容
    assert "a.md" not in json.dumps(summary, ensure_ascii=False)
    assert capture.counters.snapshot()["task_link_written"] == 1
    assert capture.counters.snapshot()["task_link_failed"] == 0


@pytest.mark.asyncio
async def test_unselected_capture_writes_no_link():
    store = FakeLinkEvidenceStore()
    capture = make_capture_service(
        rate=0.0, evidence_store=store, task_constraints=make_parser(),
    )
    await capture.start()
    try:
        capture_once(capture, created_tasks=[
            {"task_id": "t1", "goal": "交付两个文件 a.md 和 b.md"},
        ])
        await asyncio.sleep(0.05)
    finally:
        await capture.stop()
    assert store.calls == []


@pytest.mark.asyncio
async def test_not_admitted_source_writes_no_link():
    store = FakeLinkEvidenceStore()
    capture = make_capture_service(
        evidence_store=store,
        task_constraints=make_parser(),
        policy=EvaluationSamplingPolicy(
            rate=1.0, session_source_allowlist=("cli",),
        ),
    )
    await capture.start()
    try:
        capture_once(capture, source="dashboard", created_tasks=[
            {"task_id": "t1", "goal": "交付两个文件 a.md 和 b.md"},
        ])
        await asyncio.sleep(0.05)
    finally:
        await capture.stop()
    assert store.calls == []


@pytest.mark.asyncio
async def test_repeated_capture_is_idempotent():
    store = FakeLinkEvidenceStore()
    capture = make_capture_service(
        rate=1.0, evidence_store=store, task_constraints=make_parser(),
    )
    await capture.start()
    try:
        for _ in range(2):
            capture_once(capture, created_tasks=[
                {"task_id": "t1", "goal": "交付两个文件 a.md 和 b.md"},
            ])
        async def _written_twice():
            return capture.counters.snapshot()["task_link_written"] == 2
        await _wait_for(_written_twice)
    finally:
        await capture.stop()
    # 两次捕获都尝试写入，但内容一致时 store 幂等去重为一条
    assert len(store.calls) == 2
    assert len(store.links) == 1


@pytest.mark.asyncio
async def test_link_write_failure_only_counts():
    store = FakeLinkEvidenceStore(fail_links=True)
    capture = make_capture_service(
        rate=1.0, evidence_store=store, task_constraints=make_parser(),
    )
    await capture.start()
    try:
        # 捕获入口绝不抛错
        capture_once(capture, created_tasks=[
            {"task_id": "t1", "goal": "交付两个文件 a.md 和 b.md"},
        ])
        async def _failed():
            return capture.counters.snapshot()["task_link_failed"] == 1
        await _wait_for(_failed)
    finally:
        await capture.stop()
    assert capture.counters.snapshot()["task_link_failed"] == 1
    assert capture.counters.snapshot()["task_link_written"] == 0
    # 普通样本捕获不受影响
    assert capture.counters.snapshot()["captured"] == 1


@pytest.mark.asyncio
async def test_link_independent_of_sample_submission_failure():
    store = FakeLinkEvidenceStore()
    capture = make_capture_service(
        rate=1.0,
        evidence_store=store,
        evaluation_service=FakeEvaluationService(fail_submit=True),
        task_constraints=make_parser(),
    )
    await capture.start()
    try:
        capture_once(capture, created_tasks=[
            {"task_id": "t1", "goal": "交付两个文件 a.md 和 b.md"},
        ])
        async def _written():
            return capture.counters.snapshot()["task_link_written"] == 1
        await _wait_for(_written)
    finally:
        await capture.stop()
    # 样本提交失败（capture_error），任务关联仍然落库
    assert capture.counters.snapshot()["capture_error"] == 1
    assert len(store.links) == 1
    assert capture.counters.snapshot()["task_link_written"] == 1


@pytest.mark.asyncio
async def test_stop_drains_pending_links():
    """关停前排空：刚入队未消费的关联在 stop 时有界排空，不静默丢弃。"""
    store = FakeLinkEvidenceStore()
    capture = make_capture_service(
        rate=1.0, evidence_store=store, task_constraints=make_parser(),
    )
    await capture.start()
    capture_once(capture, created_tasks=[
        {"task_id": "t1", "goal": "交付两个文件 a.md 和 b.md"},
    ])
    # 不等待消费者，直接 stop：drain 保证交接
    await capture.stop()
    assert len(store.links) == 1
    assert capture.counters.snapshot()["task_link_written"] == 1


@pytest.mark.asyncio
async def test_no_constraints_capability_backward_compatible():
    store = FakeLinkEvidenceStore()
    capture = make_capture_service(rate=1.0, evidence_store=store)
    await capture.start()
    try:
        capture_once(capture, created_tasks=[
            {"task_id": "t1", "goal": "交付两个文件 a.md 和 b.md"},
        ])
        await asyncio.sleep(0.05)
    finally:
        await capture.stop()
    assert store.calls == []
    assert capture.counters.snapshot()["captured"] == 1


@pytest.mark.asyncio
async def test_invalid_created_task_entries_ignored():
    store = FakeLinkEvidenceStore()
    capture = make_capture_service(
        rate=1.0, evidence_store=store, task_constraints=make_parser(),
    )
    await capture.start()
    try:
        capture_once(capture, created_tasks=[
            {"task_id": "", "goal": "x"},
            {"task_id": "t2", "goal": ""},
            "not-a-mapping",
            None,
        ])
        await asyncio.sleep(0.05)
    finally:
        await capture.stop()
    assert store.calls == []


# ---------------------------------------------------------------------------
# agent_graph 透传（create_task 成功结果 id/goal 提取）
# ---------------------------------------------------------------------------


def _assistant_tool_call(call_id: str, goal: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{
            "id": call_id,
            "type": "function",
            "function": {
                "name": "create_task",
                "arguments": json.dumps({"goal": goal}, ensure_ascii=False),
            },
        }],
    }


def _tool_result(call_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "role": "tool",
        "tool_call_id": call_id,
        "name": "create_task",
        "content": json.dumps({
            "tool_call_id": call_id,
            "name": "create_task",
            "status": "success",
            "content": json.dumps(payload, ensure_ascii=False),
            "duration_ms": 1,
        }, ensure_ascii=False),
    }


def test_collect_created_tasks_extracts_success_results():
    from app.application.agent_graph import collect_created_tasks

    state = AgentState(session_id="s1", input_messages=[
        {"role": "user", "content": "q"},
    ])
    state.working_messages = [
        {"role": "user", "content": "q"},
        _assistant_tool_call("call-1", "交付两个文件 a.md 和 b.md"),
        _tool_result("call-1", {"success": True, "task": {
            "id": "t1", "title": "T", "status": "queued", "goal_mode": False,
        }}),
        {"role": "assistant", "content": "done"},
    ]
    assert collect_created_tasks(state) == [
        {"task_id": "t1", "goal": "交付两个文件 a.md 和 b.md"},
    ]


def test_collect_created_tasks_excludes_failure_and_dedup():
    from app.application.agent_graph import collect_created_tasks

    state = AgentState(session_id="s1", input_messages=[
        {"role": "user", "content": "q"},
    ])
    state.working_messages = [
        _assistant_tool_call("call-1", "g1"),
        _assistant_tool_call("call-2", "g2"),
        _assistant_tool_call("call-3", "g3"),
        # 失败结果排除
        _tool_result("call-1", {"success": False, "error": "task_invalid"}),
        # 成功：同一 task_id 出现两次只保留一条
        _tool_result("call-2", {"success": True, "task": {"id": "t9"}}),
        _tool_result("call-3", {"success": True, "task": {"id": "t9"}}),
        # 与 create_task 无关的工具轨迹不提取
        {
            "role": "tool",
            "tool_call_id": "call-4",
            "name": "calculator",
            "content": json.dumps({"content": '{"success": true, "task": {"id": "tx"}}'}),
        },
    ]
    created = collect_created_tasks(state)
    assert created == [{"task_id": "t9", "goal": "g2"}]


def test_collect_created_tasks_handles_malformed_messages():
    from app.application.agent_graph import collect_created_tasks

    state = AgentState(session_id="s1", input_messages=[])
    state.working_messages = [
        {"role": "assistant", "tool_calls": [{"id": "c", "function": {
            "name": "create_task", "arguments": "{invalid json",
        }}]},
        {"role": "tool", "tool_call_id": "c", "name": "create_task",
         "content": "not json"},
        {"role": "tool", "tool_call_id": "c2", "name": "create_task",
         "content": json.dumps({"status": "success", "content": "inner-broken"})},
    ]
    assert collect_created_tasks(state) == []
