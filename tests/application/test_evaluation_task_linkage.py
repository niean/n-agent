"""plan T5 S4: task_api 直接创建路径准入（evaluation_task_linkage）失败测试。

design decision 11：聊天工具创建跟随父 run 决策（capture 路径）；仅
task_api 直接创建按受信入口 + task_id 独立准入。未知来源拒绝并计数；
task_api 创建不虚构对话来源（parent_run_id 为空，仅建关联与后续终态
样本）。ACP 无独立 task_api 创建路径（ACP 会话内建任务经聊天
create_task 工具走 capture 链路），不在本测试范围。

覆盖：
- EvaluationTaskLinkageListener：B 类关闭（policy_provider 返回 None）
  零行为；enabled + creation_source=dashboard + allowlist 含 dashboard +
  task_id 命中采样 -> upsert_task_link（source=dashboard、constraint_
  summary 按 task.body 解析、parent_run_id 空）；allowlist 不含 -> 仅
  计数不落库；采样未命中 -> 仅计数不落库；已存在聊天路径 link ->
  created=False 跳过不覆盖；写失败隔离只计数。
- TaskService.create_task：creation_source 参数 + task_created_listener
  构造器注入（创建成功后 put_nowait、后台消费、异常隔离计数不阻断
  创建；无 creation_source 不调用监听器）。
- task_routes / CLI 创建入口实际调用断言：dashboard / cli 来源透传。
- 聊天工具路径分流：UserTaskToolExecutor create_task 不传
  creation_source（归属 capture 链路）。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.evaluation_constraints import ConstraintParser
from app.application.evaluation_capture import EvaluationSamplingPolicy
from app.application.evaluation_task_linkage import (
    DEFAULT_CREATION_SOURCE_ALLOWLIST,
    EvaluationTaskLinkageListener,
)
from app.application.task_service import TaskService
from app.domain.evaluation.errors import EvaluationNotFoundError
from app.domain.task import Task
from app.domain.task_policy import TaskPolicy
from app.interfaces.http.dashboard import create_dashboard_router

KEY = b"test-image-copy-key-material"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeLinkStore:
    """模拟真实 store 语义的 fake：upsert 内容差异即 UPDATE；insert-only
    冲突不写。``hide_existing`` 模拟监听器查询发生在聊天写入之前、插入
    发生在其之后的 TOCTOU 竞态窗口（get 报 NotFound，insert 看到既有行）。"""

    def __init__(self, *, fail_upsert: bool = False, hide_existing: bool = False,
                 fail_insert: bool = False):
        self.links: dict[str, dict[str, Any]] = {}
        self.calls: list[dict[str, Any]] = []
        self.upsert_calls = 0
        self.insert_calls = 0
        self._fail_upsert = fail_upsert
        self._fail_insert = fail_insert
        self._hide_existing = hide_existing

    async def upsert_task_link(self, link):
        self.calls.append(dict(link))
        self.upsert_calls += 1
        if self._fail_upsert:
            raise RuntimeError("store down")
        # 真实 store 语义：内容差异 -> UPDATE（覆盖既有行）
        self.links[link["task_id"]] = dict(link)
        return link["task_id"]

    async def insert_task_link_if_absent(self, link):
        self.insert_calls += 1
        if self._fail_insert:
            raise RuntimeError("store down")
        if link["task_id"] in self.links:
            return False
        self.links[link["task_id"]] = dict(link)
        return True

    async def get_task_link(self, task_id):
        if self._hide_existing or task_id not in self.links:
            raise EvaluationNotFoundError(f"task link not found: {task_id}")
        return dict(self.links[task_id])


class FakeTaskRegistry:
    def __init__(self):
        self.tasks: list[Task] = []
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    async def create_task(self, task: Task) -> Task:
        self.tasks.append(task)
        return task

    async def append_event(self, task_id, kind, payload, run_id=None):
        self.events.append((task_id, kind, payload))


def make_listener(
    store=None,
    *,
    rate: float = 1.0,
    allowlist: tuple[str, ...] = DEFAULT_CREATION_SOURCE_ALLOWLIST,
    counters=None,
) -> EvaluationTaskLinkageListener:
    policy = EvaluationSamplingPolicy(rate=rate) if rate is not None else None

    def policy_provider():
        return policy

    return EvaluationTaskLinkageListener(
        policy_provider=policy_provider,
        constraints=ConstraintParser(digest_key=KEY, key_version=1),
        store=store if store is not None else FakeLinkStore(),
        counters=counters,
        creation_source_allowlist=allowlist,
    )


def make_task(**overrides) -> Task:
    fields: dict[str, Any] = {
        "id": "t1",
        "title": "T",
        "body": "以制品形式交付报告，报告不超过200字",
        "created_by": "user1",
    }
    fields.update(overrides)
    return Task(**fields)


async def _drain() -> None:
    await asyncio.sleep(0.02)


# ---------------------------------------------------------------------------
# Listener（task_api 直接创建路径准入）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disabled_policy_zero_behavior():
    store = FakeLinkStore()
    listener = make_listener(store, rate=None)
    result = await listener.on_task_created(make_task(), "dashboard")
    assert result["created"] is False
    # 零行为：全部计数保持 0
    assert all(
        value == 0 for value in listener.counters.snapshot().values()
    )


@pytest.mark.asyncio
async def test_race_window_never_overwrites_chat_link():
    """TOCTOU 竞态：查询时聊天链接尚不存在、插入时已存在 -> 绝不覆盖。

    hide_existing=True 模拟"get 在聊天写入前、insert 在其之后"的窗口。
    监听器必须走 insert-only 路径（upsert_calls == 0），既有聊天链接的
    会话/run 身份保持不变。"""
    store = FakeLinkStore(hide_existing=True)
    chat_link = {
        "task_id": "t1",
        "service": "n-agent",
        "selected": True,
        "source": "dashboard",
        "origin_session_id": "sess-1",
        "parent_run_id": "run-9",
        "policy_version": EvaluationSamplingPolicy().policy_version,
        "constraint_summary_json": {"schema_version": 1, "rules": []},
        "status": "pending",
    }
    await store.upsert_task_link(chat_link)
    listener = make_listener(store)
    result = await listener.on_task_created(make_task(), "dashboard")
    assert result["created"] is False
    assert result["reason"] == "already_linked"
    # 绝不调用 upsert（insert-only 是唯一写入通道）
    assert store.insert_calls == 1
    assert store.upsert_calls == 1  # 仅测试预置聊天链接那一次
    assert listener.counters.snapshot()["task_link_existed"] == 1
    link = store.links["t1"]
    assert link["origin_session_id"] == "sess-1"
    assert link["parent_run_id"] == "run-9"


@pytest.mark.asyncio
async def test_default_allowlist_admits_dashboard_and_cli():
    """回归：构造默认 allowlist 是平铺的 ("dashboard","cli")，不是嵌套元组。

    缺陷历史：默认值曾被包成 ((\"dashboard\",\"cli\"),)，任何依赖默认值
    的调用方都会拒绝全部受信来源。本测试以"不传 allowlist"构造，断言
    dashboard 与 cli 都能通过来源门禁（到达采样/落库阶段而非 refused）。"""
    store = FakeLinkStore()
    policy = EvaluationSamplingPolicy(rate=1.0)
    listener = EvaluationTaskLinkageListener(
        policy_provider=lambda: policy,
        constraints=ConstraintParser(digest_key=KEY, key_version=1),
        store=store,
    )
    assert DEFAULT_CREATION_SOURCE_ALLOWLIST == ("dashboard", "cli")

    dashboard = await listener.on_task_created(make_task(), "dashboard")
    assert dashboard["created"] is True
    assert dashboard["reason"] != "source_not_allowed"

    cli = await listener.on_task_created(
        make_task(id="t2", created_by="u2"), "cli",
    )
    assert cli["created"] is True
    assert cli["reason"] != "source_not_allowed"
    assert store.links["t1"]["source"] == "dashboard"
    assert store.links["t2"]["source"] == "cli"
    assert listener.counters.snapshot()["task_link_refused"] == 0


@pytest.mark.asyncio
async def test_dashboard_allowed_sampled_creates_link():
    store = FakeLinkStore()
    listener = make_listener(store)
    result = await listener.on_task_created(make_task(), "dashboard")
    assert result["created"] is True
    assert len(store.links) == 1
    link = store.links["t1"]
    assert link["source"] == "dashboard"
    assert link["status"] == "pending"
    assert bool(link["selected"]) is True
    # 不虚构对话来源：parent_run_id 为空；origin_session_id 只取任务真实值
    assert link["parent_run_id"] is None
    assert link["origin_session_id"] is None
    summary = link["constraint_summary_json"]
    kinds = [rule["kind"] for rule in summary["rules"]]
    assert "delivery" in kinds
    assert "word_count" in kinds
    assert summary["counts"]["word_count"] == 1
    listener_counters = listener.counters.snapshot()
    assert listener_counters["task_link_written"] == 1
    assert listener_counters["task_link_refused"] == 0


@pytest.mark.asyncio
async def test_allowlist_miss_counts_only():
    store = FakeLinkStore()
    listener = make_listener(store)
    result = await listener.on_task_created(make_task(), "feishu")
    assert result["created"] is False
    assert store.calls == []
    assert listener.counters.snapshot()["task_link_refused"] == 1


@pytest.mark.asyncio
async def test_sampling_miss_counts_only():
    store = FakeLinkStore()
    listener = make_listener(store, rate=0.0)
    result = await listener.on_task_created(make_task(), "dashboard")
    assert result["created"] is False
    assert store.calls == []
    assert listener.counters.snapshot()["task_link_unsampled"] == 1


@pytest.mark.asyncio
async def test_existing_chat_link_not_overwritten():
    store = FakeLinkStore()
    chat_link = {
        "task_id": "t1",
        "service": "n-agent",
        "selected": True,
        "source": "dashboard",
        "origin_session_id": "sess-1",
        "parent_run_id": "run-9",
        "policy_version": EvaluationSamplingPolicy().policy_version,
        "constraint_summary_json": {"schema_version": 1, "rules": []},
        "status": "pending",
    }
    await store.upsert_task_link(chat_link)
    listener = make_listener(store)
    result = await listener.on_task_created(make_task(), "dashboard")
    assert result["created"] is False
    # 不覆盖：聊天路径 link 的会话与 run 身份保持不变
    link = store.links["t1"]
    assert link["origin_session_id"] == "sess-1"
    assert link["parent_run_id"] == "run-9"
    assert listener.counters.snapshot()["task_link_existed"] == 1


@pytest.mark.asyncio
async def test_upsert_failure_isolated_and_counted():
    store = FakeLinkStore(fail_insert=True)
    listener = make_listener(store)
    result = await listener.on_task_created(make_task(), "dashboard")
    assert result["created"] is False
    assert listener.counters.snapshot()["task_link_failed"] == 1


@pytest.mark.asyncio
async def test_task_created_during_session_keeps_real_origin():
    store = FakeLinkStore()
    listener = make_listener(store)
    task = make_task(origin_session_id="sess-7")
    await listener.on_task_created(task, "dashboard")
    assert store.links["t1"]["origin_session_id"] == "sess-7"


@pytest.mark.asyncio
async def test_listener_callable_alias():
    listener = make_listener()
    result = await listener(make_task(), "dashboard")
    assert result["created"] is True


# ---------------------------------------------------------------------------
# TaskService：creation_source + task_created_listener
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_service_invokes_listener_with_creation_source():
    calls: list[tuple[str, str]] = []

    async def listener(task, creation_source):
        calls.append((task.id, creation_source))

    registry = FakeTaskRegistry()
    service = TaskService(
        registry=registry,
        policy=TaskPolicy(),
        task_created_listener=listener,
    )
    task = await service.create_task(
        title="T", body="b", created_by="u", creation_source="dashboard",
    )
    await service.flush_task_created()
    await service.stop_task_created_consumer()
    assert calls == [(task.id, "dashboard")]

    # 无 creation_source（聊天工具路径等）不触发监听器
    await service.create_task(title="T2", created_by="u")
    await service.flush_task_created()
    await service.stop_task_created_consumer()
    assert calls == [(task.id, "dashboard")]


@pytest.mark.asyncio
async def test_task_service_listener_exception_does_not_block_creation():
    async def bad_listener(task, creation_source):
        raise RuntimeError("listener down")

    registry = FakeTaskRegistry()
    service = TaskService(
        registry=registry,
        policy=TaskPolicy(),
        task_created_listener=bad_listener,
    )
    task = await service.create_task(
        title="T", created_by="u", creation_source="cli",
    )
    await service.flush_task_created()
    await service.stop_task_created_consumer()
    assert task.id
    assert len(registry.tasks) == 1
    assert service.task_listener_errors == 1


@pytest.mark.asyncio
async def test_task_service_without_listener_backward_compatible():
    service = TaskService(registry=FakeTaskRegistry(), policy=TaskPolicy())
    task = await service.create_task(title="T", created_by="u")
    assert task.id
    await service.flush_task_created()


@pytest.mark.asyncio
async def test_end_to_end_service_to_listener_writes_link():
    store = FakeLinkStore()
    listener = make_listener(store)
    service = TaskService(
        registry=FakeTaskRegistry(),
        policy=TaskPolicy(),
        task_created_listener=listener,
    )
    task = await service.create_task(
        title="任务：产出制品",
        body="以制品形式交付报告，报告不超过200字",
        created_by="user1",
        creation_source="dashboard",
    )
    await service.flush_task_created()
    await service.stop_task_created_consumer()
    link = store.links[task.id]
    assert link["source"] == "dashboard"
    assert link["parent_run_id"] is None
    assert link["constraint_summary_json"]["counts"]["delivery"] == 1


# ---------------------------------------------------------------------------
# 创建入口透传 creation_source
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_routes_pass_dashboard_source():
    registry = FakeTaskRegistry()
    service = TaskService(registry=registry, policy=TaskPolicy())
    calls: list[dict[str, Any]] = []
    original = service.create_task

    async def spy(**kwargs):
        calls.append(kwargs)
        return await original(**kwargs)

    service.create_task = spy  # type: ignore[method-assign]
    app = FastAPI()
    app.include_router(create_dashboard_router(
        session_service=None,
        tool_service=None,
        model_service=None,
        health_provider=lambda: {},
        task_service=service,
        task_run_service=None,
    ))
    client = TestClient(app)
    resp = client.post("/chat/tasks", json={"title": "T", "body": "x"})
    assert resp.status_code == 200
    assert calls and calls[0]["creation_source"] == "dashboard"


def test_cli_create_passes_cli_source(capsys):
    from app.interfaces.cli.commands import task as task_cli

    received: dict[str, Any] = {}

    class FakeCliService:
        def __init__(self):
            self.flushed = False

        async def create_task(self, **kwargs):
            received.update(kwargs)
            return Task(id="t1", title=kwargs["title"])

        async def flush_task_created(self, timeout: float = 5.0) -> None:
            self.flushed = True

    service = FakeCliService()
    args = SimpleNamespace(
        title="T", body=None, priority=None, goal=False,
        goal_max_turns=None, max_runtime=None, max_retries=None,
        scheduled_at=None, created_by="u", yaml=False, form=False,
    )
    facts = {"details": {}}
    rc = task_cli._create_task(args, service, facts)
    assert rc == 0
    assert received["creation_source"] == "cli"
    # 退出前确认交接：flush 在同一事件循环内被调用
    assert service.flushed is True
    capsys.readouterr()


@pytest.mark.asyncio
async def test_chat_tool_path_does_not_pass_creation_source():
    from app.domain.tool import ToolCallRequest, ToolExecutionContext
    from app.infrastructure.tools.user_task_management import UserTaskToolExecutor

    received: dict[str, Any] = {}

    class FakeToolService:
        async def create_task(self, **kwargs):
            received.update(kwargs)
            return Task(id="t1", title="T")

    executor = UserTaskToolExecutor(FakeToolService())
    request = ToolCallRequest(
        id="req-1",
        name="create_task",
        arguments={"goal": "交付两个文件 a.md 和 b.md"},
    )
    context = ToolExecutionContext(session_id="s1")
    result = await executor.execute(request, context)
    assert '"success": true' in result.content or '"success":true' in result.content
    # 分流：聊天工具路径不携带 creation_source（归属 capture 链路）
    assert "creation_source" not in received


# ---------------------------------------------------------------------------
# wake_link 后填充接线（T11，评审修复 1）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wake_link_called_after_insert_success():
    """listener 持有 terminal_service 时：关联 insert 成功后按键唤醒。"""
    store = FakeLinkStore()
    listener = make_listener(store)
    woken: list[str] = []

    class _Terminal:
        def wake_link(self, task_id):
            woken.append(task_id)

    listener.set_terminal_service(_Terminal())
    result = await listener.on_task_created(make_task(), "dashboard")
    assert result["created"] is True
    assert woken == ["t1"]


@pytest.mark.asyncio
async def test_wake_link_skipped_without_terminal_service():
    """未接线（None，终态 B 类关闭时的组合根后填充语义）：insert 结果
    不受影响，零唤醒。"""
    store = FakeLinkStore()
    listener = make_listener(store)
    assert listener._terminal_service is None
    result = await listener.on_task_created(make_task(), "dashboard")
    assert result["created"] is True
    assert len(store.links) == 1


@pytest.mark.asyncio
async def test_wake_link_failure_does_not_affect_insert():
    """唤醒抛异常：隔离为日志，insert 结果与返回值不受影响。"""
    store = FakeLinkStore()
    listener = make_listener(store)

    class _BrokenTerminal:
        def wake_link(self, task_id):
            raise RuntimeError("terminal down")

    listener.set_terminal_service(_BrokenTerminal())
    result = await listener.on_task_created(make_task(), "dashboard")
    assert result["created"] is True
    assert len(store.links) == 1
    assert listener.counters.snapshot()["task_link_written"] == 1


@pytest.mark.asyncio
async def test_wake_link_not_called_without_insert():
    """未落库（来源拒绝/竞态败者）：零唤醒；仅 insert 成功唤醒一次。"""
    woken: list[str] = []

    class _Terminal:
        def wake_link(self, task_id):
            woken.append(task_id)

    listener = make_listener(FakeLinkStore())
    listener.set_terminal_service(_Terminal())
    # 来源拒绝：不落库不唤醒
    assert (
        await listener.on_task_created(make_task(), "unknown")
    )["created"] is False
    assert woken == []
    # 落库成功：唤醒一次
    assert (
        await listener.on_task_created(make_task(), "dashboard")
    )["created"] is True
    assert woken == ["t1"]

    # 竞态败者（insert 冲突不写）：不唤醒
    store2 = FakeLinkStore()
    store2.links["t1"] = {"task_id": "t1"}
    listener2 = make_listener(store2)
    listener2.set_terminal_service(_Terminal())
    result = await listener2.on_task_created(make_task(), "dashboard")
    assert result["created"] is False
    assert woken == ["t1"]
