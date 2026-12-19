"""plan T6 S1: 终态清单按键持久化与核验端口失败测试。

spec 3：仅成功且需制品的任务等待"制品提交完成标记或权威的原子终态
清单"。终态清单、提交摘要与完成信号由完成意图注册回调持久化（单条
原子事件），按键核验端口提供：

- TaskService.task_terminal_manifest(task_id)：投影最近一次完成意图
  事件为清单（完成信号 + 提交摘要 + 声明制品安全投影，不携带制品
  正文内容）；失败/取消路径无完成清单（None）。
- ArtifactService.task_registered_artifacts(task_id)：任务归属的已
  注册制品按键投影（注册状态/数量/类型/版本/校验和）。
- ArtifactService.read_task_submission_content(artifact_id)：按终态
  提交时固化的初始修订读取内容（不用后来改写的文件判分），修订行
  缺失、内容缺失或校验和不符一律拒绝（无法证明提交版本 -> 缺证）。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

import pytest

from app.application.artifact_service import (
    ArtifactService,
    ArtifactServiceConfig,
)
from app.application.task_service import TaskService
from app.domain.artifact import Artifact, ArtifactRevision
from app.domain.task import Task, TaskStatus, TaskEvent
from app.domain.task_policy import TaskPolicy


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeArtifactRegistry:
    def __init__(self) -> None:
        self.artifacts: dict[str, Artifact] = {}
        self.revisions: dict[str, dict[str, ArtifactRevision]] = {}
        self.current_revision: dict[str, str] = {}

    async def get_artifact(self, artifact_id: str) -> Artifact | None:
        return self.artifacts.get(artifact_id)

    async def list_artifacts(self, **filters: Any):
        from app.domain.artifact import ArtifactListPage

        items = list(self.artifacts.values())
        source_kind = filters.get("source_kind")
        context = filters.get("source_context_ref")
        if source_kind is not None:
            items = [a for a in items if a.source_kind is source_kind]
        if context is not None:
            items = [a for a in items if a.source_context_ref == context]
        items.sort(key=lambda a: a.id)
        return ArtifactListPage(items=tuple(items), next_cursor=None)

    async def get_revision(
        self, artifact_id: str, revision_id: str,
    ) -> ArtifactRevision | None:
        return self.revisions.get(artifact_id, {}).get(revision_id)

    async def list_revisions(self, artifact_id: str, **kwargs: Any):
        from app.domain.artifact import ArtifactListPage, RevisionListCursor
        from app.domain.artifact import RevisionListPage

        revs = sorted(
            self.revisions.get(artifact_id, {}).values(),
            key=lambda r: r.revision_number,
            reverse=True,
        )
        return RevisionListPage(items=tuple(revs), next_cursor=None)


class FakeContentStore:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    async def read(self, content_ref: str, *, max_bytes: int) -> bytes:
        if content_ref not in self.files:
            from app.domain.artifact import ArtifactContentUnavailableError

            raise ArtifactContentUnavailableError(
                f"unreadable: {content_ref}"
            )
        data = self.files[content_ref]
        return data[:max_bytes] if max_bytes >= 0 else data


def make_artifact(artifact_id: str, task_id: str, name: str) -> Artifact:
    from app.domain.artifact import ArtifactSource

    return Artifact(
        id=artifact_id,
        name=name,
        kind="text",
        mime="text/markdown",
        content_ref=None,
        inline_content="",
        size=0,
        checksum="sha256:" + "0" * 64,
        source_kind=ArtifactSource.TASK_ARTIFACT,
        source_ref=f"task_artifact:{task_id}:1:0",
        source_context_ref=task_id,
        source_session_id=None,
        summary="",
        created_by="worker",
    )


def make_revision(
    artifact_id: str, revision_id: str, number: int, content: str,
) -> ArtifactRevision:
    import hashlib

    data = content.encode("utf-8")
    return ArtifactRevision(
        id=revision_id,
        artifact_id=artifact_id,
        revision_number=number,
        parent_revision_id=None,
        rollback_from_revision_id=None,
        content_ref=None,
        inline_content=content,
        size=len(data),
        checksum="sha256:" + hashlib.sha256(data).hexdigest(),
        mime="text/markdown",
        kind="text",
        created_at=datetime.now(timezone.utc),
        change_summary="",
        created_by="worker",
        source_session_id=None,
        source_run_id=None,
    )


class FakeTaskRegistry:
    def __init__(self) -> None:
        self.tasks: dict[str, Task] = {}
        self._events: list[TaskEvent] = []
        self._event_seq = 0

    def seed(self, task: Task) -> None:
        self.tasks[task.id] = task

    async def get_task(self, task_id: str) -> Task | None:
        return self.tasks.get(task_id)

    async def update_task(self, task: Task, expected_version: int | None = None):
        self.tasks[task.id] = task
        return task

    async def append_event(self, task_id, kind, payload, run_id=None):
        self._event_seq += 1
        event = TaskEvent(
            id=self._event_seq, task_id=task_id, kind=kind,
            payload=dict(payload), run_id=run_id,
            created_at=datetime.now(timezone.utc),
        )
        self._events.append(event)
        return event

    async def list_events(self, task_id, since=0, limit=100):
        return tuple(
            e for e in self._events
            if e.task_id == task_id and e.id > since
        )[:limit]


def make_task(task_id: str = "t1") -> Task:
    return Task(
        id=task_id,
        title="T",
        body="以制品形式交付报告",
        status=TaskStatus.RUNNING,
        version=2,
        claim_lock="lock-1",
        current_run_id=7,
    )


# ---------------------------------------------------------------------------
# 终态清单按键核验端口（TaskService）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_complete_persists_manifest_readable_by_key():
    registry = FakeTaskRegistry()
    registry.seed(make_task())
    service = TaskService(registry=registry, policy=TaskPolicy())
    await service.complete(
        "t1",
        "报告已完成",
        {},
        [
            {"name": "report.md", "storage_ref": "workspace:report.md",
             "mime": "text/markdown", "size": 123},
        ],
    )
    manifest = await service.task_terminal_manifest("t1")
    assert manifest is not None
    # 完成信号 + 提交摘要 + 终态清单
    assert manifest["completion_reported"] is True
    assert manifest["summary"] == "报告已完成"
    assert [a["name"] for a in manifest["artifacts"]] == ["report.md"]
    assert manifest["artifacts"][0]["storage_ref"] == "workspace:report.md"
    assert manifest["run_id"] == 7


@pytest.mark.asyncio
async def test_manifest_projection_never_carries_artifact_content():
    """清单安全投影：制品正文 content/summary 不落核验端口。"""
    registry = FakeTaskRegistry()
    registry.seed(make_task())
    service = TaskService(registry=registry, policy=TaskPolicy())
    await service.complete(
        "t1", "done", {},
        [{
            "name": "report.md", "storage_ref": "workspace:report.md",
            "mime": "text/markdown", "size": 10,
            "content": "SECRET-REPORT-BODY", "summary": "SECRET-SUMMARY",
        }],
    )
    manifest = await service.task_terminal_manifest("t1")
    entry = manifest["artifacts"][0]
    assert "content" not in entry
    assert "summary" not in entry
    serialized = repr(manifest)
    assert "SECRET-REPORT-BODY" not in serialized
    assert "SECRET-SUMMARY" not in serialized


@pytest.mark.asyncio
async def test_manifest_latest_intent_wins():
    registry = FakeTaskRegistry()
    registry.seed(make_task())
    service = TaskService(registry=registry, policy=TaskPolicy())
    await service.complete("t1", "first", {}, [])
    await service.complete(
        "t1", "second", {},
        [{"name": "final.md", "storage_ref": "workspace:final.md"}],
    )
    manifest = await service.task_terminal_manifest("t1")
    assert manifest["summary"] == "second"
    assert [a["name"] for a in manifest["artifacts"]] == ["final.md"]


@pytest.mark.asyncio
async def test_no_completion_intent_manifest_is_none():
    registry = FakeTaskRegistry()
    registry.seed(make_task())
    service = TaskService(registry=registry, policy=TaskPolicy())
    assert await service.task_terminal_manifest("t1") is None
    # fail 意图不是完成信号：无完成清单
    await service.fail("t1", "cannot proceed")
    assert await service.task_terminal_manifest("t1") is None


@pytest.mark.asyncio
async def test_manifest_projects_worker_trace_carrier():
    """完成意图 metadata 中的 W3C traceparent 投影进清单（绑定真实
    worker trace/span 用）；缺失为 None，绝不构造假 ID。"""
    trace_id = "a" * 32
    span_id = "b" * 16
    registry = FakeTaskRegistry()
    registry.seed(make_task())
    service = TaskService(registry=registry, policy=TaskPolicy())
    await service.complete(
        "t1", "done",
        {"traceparent": f"00-{trace_id}-{span_id}-01"},
        [],
    )
    manifest = await service.task_terminal_manifest("t1")
    assert manifest["traceparent"] == f"00-{trace_id}-{span_id}-01"

    registry2 = FakeTaskRegistry()
    registry2.seed(make_task("t2"))
    service2 = TaskService(registry=registry2, policy=TaskPolicy())
    await service2.complete("t2", "done", {}, [])
    manifest2 = await service2.task_terminal_manifest("t2")
    assert manifest2["traceparent"] is None


# ---------------------------------------------------------------------------
# 已注册制品按键核验端口（ArtifactService）
# ---------------------------------------------------------------------------


def build_artifact_service(
    registry: FakeArtifactRegistry,
) -> ArtifactService:
    from app.domain.artifact_policy import ArtifactPolicy

    return ArtifactService(
        registry=registry,
        content_store=FakeContentStore(),
        policy=ArtifactPolicy(),
        information_flow_service=None,
        policy_audit_service=None,
        config=ArtifactServiceConfig(),
        convert_to_html=lambda text: text,
    )


@pytest.mark.asyncio
async def test_task_registered_artifacts_projection():
    registry = FakeArtifactRegistry()
    service = build_artifact_service(registry)
    artifact = make_artifact("a1", "t1", "report.md")
    rev = make_revision("a1", "r1", 1, "hello")
    registry.artifacts["a1"] = artifact
    registry.revisions["a1"] = {"r1": rev}
    registry.current_revision["a1"] = "r1"
    artifact = replace(artifact, current_revision_id="r1")
    registry.artifacts["a1"] = artifact

    entries = await service.task_registered_artifacts("t1")
    assert len(entries) == 1
    entry = entries[0]
    assert entry["artifact_id"] == "a1"
    assert entry["name"] == "report.md"
    assert entry["kind"] == "text"
    assert entry["mime"] == "text/markdown"
    assert entry["revision_id"] == "r1"
    assert entry["source_context_ref"] == "t1"
    # 其他任务的注册项不出现在本任务清单（不借子任务/父任务制品）
    other = make_artifact("a2", "t-other", "b.md")
    registry.artifacts["a2"] = other
    entries = await service.task_registered_artifacts("t1")
    assert [e["artifact_id"] for e in entries] == ["a1"]


@pytest.mark.asyncio
async def test_submission_content_reads_immutable_first_revision():
    """不用后来改写的文件判分：覆盖后仍按提交版本（修订 1）读取。"""
    registry = FakeArtifactRegistry()
    service = build_artifact_service(registry)
    artifact = make_artifact("a1", "t1", "report.md")
    submitted = make_revision("a1", "r1", 1, "submitted-body")
    overwritten = make_revision("a1", "r2", 2, "later-overwrite-body")
    registry.artifacts["a1"] = artifact
    registry.revisions["a1"] = {"r1": submitted, "r2": overwritten}
    registry.current_revision["a1"] = "r2"
    artifact = replace(artifact, current_revision_id="r2")
    registry.artifacts["a1"] = artifact

    data = await service.read_task_submission_content("a1")
    assert data == b"submitted-body"


@pytest.mark.asyncio
async def test_submission_content_rejects_tampered_revision():
    registry = FakeArtifactRegistry()
    service = build_artifact_service(registry)
    artifact = make_artifact("a1", "t1", "report.md")
    rev = make_revision("a1", "r1", 1, "body")
    # 校验和不符：无法证明提交版本
    rev = replace(rev, checksum="sha256:" + "0" * 64)
    registry.artifacts["a1"] = artifact
    registry.revisions["a1"] = {"r1": rev}
    registry.current_revision["a1"] = "r1"
    artifact = replace(artifact, current_revision_id="r1")
    registry.artifacts["a1"] = artifact

    from app.domain.artifact import ArtifactContentUnavailableError

    with pytest.raises(ArtifactContentUnavailableError):
        await service.read_task_submission_content("a1")


@pytest.mark.asyncio
async def test_submission_content_missing_revision_is_unavailable():
    registry = FakeArtifactRegistry()
    service = build_artifact_service(registry)
    artifact = make_artifact("a1", "t1", "report.md")
    artifact = replace(artifact, current_revision_id="gone")
    registry.artifacts["a1"] = artifact

    from app.domain.artifact import ArtifactContentUnavailableError

    with pytest.raises(ArtifactContentUnavailableError):
        await service.read_task_submission_content("a1")


@pytest.mark.asyncio
async def test_submission_content_missing_artifact_raises_not_found():
    registry = FakeArtifactRegistry()
    service = build_artifact_service(registry)
    from app.domain.artifact import ArtifactNotFoundError

    with pytest.raises(ArtifactNotFoundError):
        await service.read_task_submission_content("ghost")


# ---------------------------------------------------------------------------
# Round 2 回归：日志尾部读取（>100 事件任务仍能读到完成意图）
# ---------------------------------------------------------------------------


class AscOnlyTaskRegistry(FakeTaskRegistry):
    """模拟旧注册表：无 list_events_tail 尾部端口（走翻页回退路径）。"""

    list_events_tail = None  # type: ignore[assignment]


async def _seed_long_log(registry, *, summary: str = "done") -> None:
    """追加 120 条 heartbeat 续约事件 + 1 条完成意图事件（日志尾部）。"""
    for i in range(120):
        await registry.append_event("t1", "heartbeat", {"seq": i})
    await registry.append_event(
        "t1",
        "complete_requested",
        {"summary": summary, "artifacts": [{"name": "a.md"}]},
        run_id=9,
    )


@pytest.mark.asyncio
async def test_manifest_found_beyond_hundred_events():
    """评审缺陷 1 回归：长日志任务（120 次 heartbeat 续约 + 1 条完成意图）
    经尾部读取仍能看到 complete_requested，不会被 ASC 窗口截断。"""
    registry = FakeTaskRegistry()
    registry.seed(make_task())
    await _seed_long_log(registry, summary="late-intent")
    service = TaskService(registry=registry, policy=TaskPolicy())
    manifest = await service.task_terminal_manifest("t1")
    assert manifest is not None
    assert manifest["summary"] == "late-intent"
    assert manifest["run_id"] == 9


@pytest.mark.asyncio
async def test_manifest_fallback_pages_to_log_tail():
    """无尾部端口的注册表：翻页回退同样读到日志尾部的完成意图。"""
    registry = AscOnlyTaskRegistry()
    registry.seed(make_task())
    await _seed_long_log(registry, summary="fallback-intent")
    service = TaskService(registry=registry, policy=TaskPolicy())
    manifest = await service.task_terminal_manifest("t1")
    assert manifest is not None
    assert manifest["summary"] == "fallback-intent"


@pytest.mark.asyncio
async def test_real_registry_tail_read_finds_manifest(tmp_path):
    """真实 SQLiteTaskRegistry：list_events_tail 按 id 倒序读到完成意图。"""
    from app.infrastructure.registry.sqlite_task_registry import (
        SQLiteTaskRegistry,
    )

    registry = SQLiteTaskRegistry(str(tmp_path / "tasks.db"))
    await registry.create_task(make_task())
    await _seed_long_log(registry, summary="real-intent")
    service = TaskService(registry=registry, policy=TaskPolicy())
    manifest = await service.task_terminal_manifest("t1")
    assert manifest is not None
    assert manifest["summary"] == "real-intent"
    assert manifest["run_id"] == 9


# ---------------------------------------------------------------------------
# 真实账本 store：条件冻结（列级 UPDATE，绝不复活已关闭链接 / 延长截止）
# ---------------------------------------------------------------------------


def make_link_row(task_id: str = "t1") -> dict[str, Any]:
    return {
        "task_id": task_id,
        "service": "n-agent",
        "owner": "user1",
        "selected": True,
        "parent_task_id": None,
        "protected_goal": "整理会议纪要",
        "terminal_version": None,
        "frozen_submission": None,
        "revoked_at": None,
        "source": "chat",
        "origin_session_id": "sess-1",
        "parent_run_id": "run-9",
        "policy_version": "policy-v1",
        "constraint_summary_json": {"schema_version": 1, "rules": []},
        "status": "pending",
        "terminal_deadline_at": None,
    }


@pytest.mark.asyncio
async def test_real_store_freeze_task_link_conditional(tmp_path):
    from app.infrastructure.evaluation.store import SQLiteEvaluationStore as EvaluationStore

    store = EvaluationStore(str(tmp_path / "ledger.db"))
    await store.insert_task_link_if_absent(make_link_row())

    # 首次冻结版本：成功
    assert await store.freeze_task_link("t1", terminal_version="5") is True
    link = await store.get_task_link("t1")
    assert link["terminal_version"] == "5"
    assert link["terminal_deadline_at"] is None
    assert link["status"] == "pending"

    # 已冻结：换版本拒绝（键稳定性）
    assert await store.freeze_task_link("t1", terminal_version="6") is False
    assert (await store.get_task_link("t1"))["terminal_version"] == "5"

    # 已冻结：补冻结截止拒绝（不延长 / 不换键）
    assert await store.freeze_task_link(
        "t1", terminal_version="5",
        terminal_deadline_at="2026-01-01T00:00:00+00:00",
    ) is False
    assert (await store.get_task_link("t1"))["terminal_deadline_at"] is None

    # 关闭后：冻结拒绝，closed 状态不复活
    assert await store.close_task_link("t1") is True
    assert await store.freeze_task_link("t1", terminal_version="7") is False
    link = await store.get_task_link("t1")
    assert link["status"] == "closed"
    assert link["terminal_version"] == "5"


@pytest.mark.asyncio
async def test_real_store_freeze_deadline_atomic_and_immutable(tmp_path):
    from app.infrastructure.evaluation.store import SQLiteEvaluationStore as EvaluationStore

    store = EvaluationStore(str(tmp_path / "ledger.db"))
    await store.insert_task_link_if_absent(make_link_row())

    # 版本 + 截止原子冻结：成功
    assert await store.freeze_task_link(
        "t1", terminal_version="5",
        terminal_deadline_at="2026-12-16T12:10:00+00:00",
    ) is True
    link = await store.get_task_link("t1")
    assert link["terminal_version"] == "5"
    assert link["terminal_deadline_at"] == "2026-12-16T12:10:00+00:00"

    # 已冻结截止：延长尝试拒绝
    assert await store.freeze_task_link(
        "t1", terminal_version="5",
        terminal_deadline_at="2027-01-01T00:00:00+00:00",
    ) is False
    assert (
        await store.get_task_link("t1")
    )["terminal_deadline_at"] == "2026-12-16T12:10:00+00:00"

    # 并发扫描持整行旧快照（status=pending / terminal_version=None）做
    # 全列 upsert 的旧路径会复活关闭行；条件冻结端口不存在该写路径：
    # close 之后 upsert 是采集端建链语义，reconciler 冻结一律走条件
    # UPDATE——这里证明条件冻结在 closed 行上无效果。
    assert await store.close_task_link("t1") is True
    assert await store.freeze_task_link(
        "t1", terminal_version="9",
        terminal_deadline_at="2028-01-01T00:00:00+00:00",
    ) is False
    link = await store.get_task_link("t1")
    assert link["status"] == "closed"
    assert link["terminal_version"] == "5"
    assert link["terminal_deadline_at"] == "2026-12-16T12:10:00+00:00"
