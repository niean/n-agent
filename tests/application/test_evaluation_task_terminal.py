"""plan T6 S1: 任务终态 reconciler 与三态判分失败测试。

spec-261216 3（任务终态）与决策 5/9/10：仅成功且需制品的任务等待完成
信号或权威原子终态清单（重查期 10 分钟绝对截止持久化）；failed/
cancelled/expired 判 false；已确认违反判 false；未知项传
side_effect_evidence=None 记 skipped(evidence_missing) + 子码；
subject_id=task:{task_id}、subject_revision=首次确认终态冻结版本；
producer_event_id=task-terminal:{task_id}:{version} 唯一写入不改历史；
同会话并发任务独立唯一写入；乱序由补查收敛；决策 10 子任务独立建链。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from app.application.evaluation_constraints import ConstraintParser
from app.application.evaluation_task_terminal import (
    count_report_codepoints,
    EvaluationTaskTerminalService,
)
from app.domain.evaluation.errors import EvaluationNotFoundError
from app.domain.task import Task, TaskStatus

KEY = b"test-image-copy-key-material"
BASE_NOW = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
GOAL_WC = "以制品形式交付报告，报告不超过200字"


# ---------------------------------------------------------------------------
# Fakes（镜像真实依赖的最小语义）
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self, start: datetime = BASE_NOW) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


class FakeTerminalStore:
    """镜像真实 store 的 task-link 语义：upsert 全列写入（内容一致幂等
    不改写），close 幂等。"""

    COLUMNS = (
        "service", "owner", "selected", "parent_task_id", "protected_goal",
        "terminal_version", "frozen_submission", "revoked_at", "source",
        "origin_session_id", "parent_run_id", "policy_version",
        "constraint_summary_json", "status", "terminal_deadline_at",
    )

    def __init__(self, *, fail_close_times: int = 0) -> None:
        self.links: dict[str, dict[str, Any]] = {}
        self.close_calls: list[str] = []
        self._fail_close_times = fail_close_times

    def seed(self, link: dict[str, Any]) -> None:
        self.links[link["task_id"]] = dict(link)

    async def upsert_task_link(self, link: dict[str, Any]) -> str:
        task_id = link["task_id"]
        values = {c: link.get(c) for c in self.COLUMNS}
        existing = self.links.get(task_id)
        if existing is not None and all(
            existing.get(c) == values[c] for c in self.COLUMNS
        ):
            return task_id  # 内容一致：幂等不改写
        row = {"task_id": task_id, **values}
        self.links[task_id] = row
        return task_id

    async def insert_task_link_if_absent(self, link: dict[str, Any]) -> bool:
        if link["task_id"] in self.links:
            return False
        await self.upsert_task_link(link)
        return True

    async def get_task_link(self, task_id: str) -> dict[str, Any]:
        if task_id not in self.links:
            raise EvaluationNotFoundError(f"task link not found: {task_id}")
        return dict(self.links[task_id])

    async def list_open_task_links(self) -> list[dict[str, Any]]:
        return [
            dict(self.links[tid])
            for tid in sorted(self.links)
            if self.links[tid].get("status", "pending") == "pending"
        ]

    async def close_task_link(
        self, task_id: str, *, status: str = "closed",
    ) -> bool:
        self.close_calls.append(task_id)
        if self._fail_close_times > 0:
            self._fail_close_times -= 1
            raise RuntimeError("store down on close")
        link = self.links.get(task_id)
        if link is None or link.get("status") == status:
            return False
        link["status"] = status
        return True

    async def freeze_task_link(
        self,
        task_id: str,
        *,
        terminal_version: str,
        terminal_deadline_at: str | None = None,
    ) -> bool:
        """镜像真实 store 条件冻结语义：仅 pending 且未冻结版本（提供
        deadline 时还要求未冻结截止）才写入；列级更新，绝不复活已关闭
        链接、不换键、不延长截止。"""
        link = self.links.get(task_id)
        if link is None or link.get("status", "pending") != "pending":
            return False
        if link.get("terminal_version") is not None:
            return False
        if (
            terminal_deadline_at is not None
            and link.get("terminal_deadline_at") is not None
        ):
            return False
        link["terminal_version"] = terminal_version
        if terminal_deadline_at is not None:
            link["terminal_deadline_at"] = terminal_deadline_at
        return True


class FakeTaskReader:
    def __init__(self, tasks: dict[str, Task]) -> None:
        self.tasks = tasks

    async def get_task(self, task_id: str) -> Task | None:
        return self.tasks.get(task_id)


class FakeManifestReader:
    def __init__(
        self,
        manifests: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.manifests = manifests or {}
        self.calls: list[str] = []

    async def load(self, task_id: str) -> dict[str, Any] | None:
        self.calls.append(task_id)
        return self.manifests.get(task_id)


class FakeArtifactPort:
    """按键核验端口 fake：按 task_id 列出已注册制品 + 提交版本内容读取。

    unreadable 集合中的 artifact_id 读取抛错（存储不可读/拒读场景）。"""

    def __init__(self) -> None:
        self.by_task: dict[str, list[dict[str, Any]]] = {}
        self.contents: dict[str, bytes] = {}
        self.unreadable: set[str] = set()

    def add(
        self,
        task_id: str,
        artifact_id: str,
        name: str,
        content: str,
        *,
        mime: str = "text/markdown",
        kind: str = "text",
        source_context_ref: str | None = None,
        ordinal: int | None = None,
    ) -> None:
        entries = self.by_task.setdefault(task_id, [])
        # source_ref 采用真实注册格式，提交序号供清单条目按序对齐
        position = len(entries) if ordinal is None else ordinal
        entries.append({
            "artifact_id": artifact_id,
            "name": name,
            "mime": mime,
            "kind": kind,
            "size": len(content.encode("utf-8")),
            "checksum": "sha256:" + artifact_id,
            "revision_id": f"rev-{artifact_id}",
            "source_ref": f"task:{task_id}:run:7:artifact:{position}",
            "source_context_ref": source_context_ref or task_id,
        })
        self.contents[artifact_id] = content.encode("utf-8")

    async def task_registered_artifacts(
        self, task_id: str,
    ) -> tuple[dict[str, Any], ...]:
        return tuple(self.by_task.get(task_id, ()))

    async def read_task_submission_content(self, artifact_id: str) -> bytes:
        if artifact_id in self.unreadable:
            raise RuntimeError("content store unavailable")
        if artifact_id not in self.contents:
            raise RuntimeError("artifact content missing")
        return self.contents[artifact_id]


class FakeEvidenceStore:
    def __init__(self) -> None:
        self.saved: list[tuple[Any, Any]] = []
        self.save_calls = 0

    async def save_snapshot(self, target: Any, snapshot: Any) -> str:
        self.save_calls += 1
        self.saved.append((target, snapshot))
        return f"snapshots/{snapshot.content_sha256}.json"


class FakeEvaluationService:
    def __init__(
        self,
        *,
        definitions: tuple[tuple[str, str], ...] = (
            ("agent.task_success", "v2"),
        ),
        fail_times: int = 0,
    ) -> None:
        self.definitions = definitions
        self.requests: list[Any] = []
        self._fail_times = fail_times

    async def definitions_for_target(self, target_kind: str):
        if target_kind != "agent_run":
            return ()
        return tuple(
            type("DefinitionKey", (), {
                "definition_id": d,
                "definition_version": v,
            })()
            for d, v in self.definitions
        )

    async def submit_sample(self, request: Any):
        if self._fail_times > 0:
            self._fail_times -= 1
            raise RuntimeError("transient submit failure")
        self.requests.append(request)
        return type("Result", (), {
            "sample_id": "s1",
            "job_ids": tuple(
                f"j{i}" for i, _ in enumerate(request.definitions)
            ),
        })()


def make_task(**overrides: Any) -> Task:
    fields: dict[str, Any] = {
        "id": "t1",
        "title": "T",
        "body": GOAL_WC,
        "status": TaskStatus.SUCCEEDED,
        "version": 5,
        "result": "任务完成",
        "created_by": "user1",
        "origin_session_id": "sess-1",
    }
    fields.update(overrides)
    return Task(**fields)


def make_link(
    task_id: str = "t1",
    *,
    protected_goal: str | None = GOAL_WC,
    **overrides: Any,
) -> dict[str, Any]:
    link: dict[str, Any] = {
        "task_id": task_id,
        "service": "n-agent",
        "owner": "user1",
        "selected": True,
        "parent_task_id": None,
        "protected_goal": protected_goal,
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
    link.update(overrides)
    return link


def build_service(
    store: FakeTerminalStore,
    tasks: dict[str, Task],
    *,
    manifests: dict[str, dict[str, Any]] | None = None,
    artifacts: FakeArtifactPort | None = None,
    clock: FakeClock | None = None,
    evaluation: FakeEvaluationService | None = None,
    enabled: bool = True,
    verify_window_seconds: int = 600,
    execution_run_resolver: Any = None,
) -> tuple[EvaluationTaskTerminalService, FakeEvaluationService, FakeEvidenceStore]:
    clock = clock or FakeClock()
    evaluation = evaluation or FakeEvaluationService()
    evidence = FakeEvidenceStore()
    service = EvaluationTaskTerminalService(
        task_reader=FakeTaskReader(tasks),
        manifest_reader=FakeManifestReader(manifests or {}),
        artifact_port=artifacts or FakeArtifactPort(),
        store=store,
        constraints=ConstraintParser(digest_key=KEY, key_version=1),
        evidence_store=evidence,
        evaluation_service=evaluation,
        clock=clock,
        service="n-agent",
        enabled=enabled,
        scan_seconds=30.0,
        verify_window_seconds=verify_window_seconds,
        execution_run_resolver=execution_run_resolver,
    )
    return service, evaluation, evidence


def fake_execution_run_resolver(mapping: dict[str, str | None]) -> Any:
    """清单 run_id -> 真实执行 agent_run 的假解析端口（未命中返回 None）。"""

    async def resolve(value: str) -> str | None:
        return mapping.get(value)

    return resolve


def manifest_for(
    *,
    completion_reported: bool = True,
    summary: str = "任务完成",
    artifacts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "task_id": "t1",
        "completion_reported": completion_reported,
        "summary": summary,
        "artifacts": artifacts
        if artifacts is not None
        else [{"name": "report.md", "storage_ref": "workspace:report.md",
               "mime": "text/markdown", "size": 100}],
        "run_id": 7,
    }


def snapshot_content_of(evidence: FakeEvidenceStore, index: int = 0):
    return evidence.saved[index][1].content


def target_of(evidence: FakeEvidenceStore, index: int = 0):
    return evidence.saved[index][0]


# ---------------------------------------------------------------------------
# 码点计数（BOM / LF 统一 / 首尾空白 / 内部空白 / 200-201 边界）
# ---------------------------------------------------------------------------


def test_report_codepoint_counting_rules():
    # BOM 不计；CRLF/CR 统一 LF；首尾空白不计；内部空白与单个 LF 计入
    assert count_report_codepoints("﻿a b\r\n") == 3
    # 首部空白包裹的 BOM 同样不计（先去空白再去 BOM）
    assert count_report_codepoints(" ﻿a") == 1
    assert count_report_codepoints("﻿ a b ") == 3
    assert count_report_codepoints("  a  b  \r\n") == 4
    assert count_report_codepoints("a\nb") == 3
    assert count_report_codepoints("a" * 200) == 200
    assert count_report_codepoints("a" * 201) == 201
    assert count_report_codepoints("﻿" + "a" * 199 + "\r\n") == 199


# ---------------------------------------------------------------------------
# succeeded + word_count：true / false
# ---------------------------------------------------------------------------


def report_content(codepoints: int) -> str:
    # 制造规范化后恰好 codepoints 码点的正文：BOM 前缀、CRLF 行、首尾空白、
    # 内部双空格、末尾单个 LF（规范化后不计）
    return (
        "﻿ " + "a" * (codepoints - 3) + "  b\r\n" + "\n"
        if codepoints >= 4
        else "a" * codepoints
    )


@pytest.mark.asyncio
async def test_succeeded_within_word_count_judges_true():
    tasks = {"t1": make_task()}
    store = FakeTerminalStore()
    store.seed(make_link())
    artifacts = FakeArtifactPort()
    artifacts.add("t1", "a1", "report.md", report_content(181))
    service, evaluation, evidence = build_service(
        store, tasks, manifests={"t1": manifest_for()}, artifacts=artifacts,
    )
    await service.scan_once()
    assert len(evaluation.requests) == 1
    request = evaluation.requests[0]
    assert request.producer_event_id == "task-terminal:t1:5"
    assert request.target.subject_id == "task:t1"
    assert request.target.subject_revision == "5"
    content = snapshot_content_of(evidence)
    side_effect = content["side_effect_evidence"]
    assert set(side_effect["expected"]) == {
        "terminal_success", "wc:report", "delivery",
    }
    assert set(side_effect["verified"]) == set(side_effect["expected"])
    assert content["applicability"]["agent.task_success"] == "applicable"
    assert content["task_facts"] == {
        "task_id": "t1", "terminal_status": "succeeded", "version": "5",
    }
    # 提交成功后 link 关闭
    assert store.links["t1"]["status"] == "closed"
    # 绑定执行 run 身份：无解析端口时绝不写任务域 ID（清单 run_id=7 是
    # task_runs.id），回落创建关联父 run（业务关联身份）
    assert request.target.run_id == "run-9"
    assert request.target.session_id == "sess-1"
    assert request.target.trace_id is None
    assert request.target.span_id is None
    assert request.definitions  # 在线启用定义展开作业


@pytest.mark.asyncio
async def test_succeeded_over_word_count_confirmed_violation_false():
    tasks = {"t1": make_task()}
    store = FakeTerminalStore()
    store.seed(make_link())
    artifacts = FakeArtifactPort()
    artifacts.add("t1", "a1", "report.md", report_content(201))
    service, evaluation, evidence = build_service(
        store, tasks, manifests={"t1": manifest_for()}, artifacts=artifacts,
    )
    await service.scan_once()
    content = snapshot_content_of(evidence)
    side_effect = content["side_effect_evidence"]
    # 已确认违反判 false：verified 缺失 wc 项但 expected 含之
    assert "wc:report" in set(side_effect["expected"])
    assert "wc:report" not in set(side_effect["verified"])
    assert "terminal_success" in set(side_effect["verified"])
    assert content["applicability"]["agent.task_success"] == "applicable"


# ---------------------------------------------------------------------------
# 缺陷 4（P1）：真实 fixture 约束串的字数边界（199/200/201 码点）——
# "200字以内" 形态必须解析出 wc:report 并经终态核验路径判分
# ---------------------------------------------------------------------------


def _fixture_chat_goal() -> str:
    corpus_path = (
        Path(__file__).resolve().parents[2]
        / "tests/e2e/conversations/task-artifact-chat.json"
    )
    corpus = json.loads(corpus_path.read_text(encoding="utf-8"))
    return corpus["messages"][0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "codepoints,within", [(199, True), (200, True), (201, False)]
)
async def test_fixture_goal_word_count_boundary(codepoints, within):
    goal = _fixture_chat_goal()
    tasks = {"t1": make_task(body=goal)}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal=goal))
    artifacts = FakeArtifactPort()
    artifacts.add("t1", "a1", "report.md", report_content(codepoints))
    service, evaluation, evidence = build_service(
        store, tasks, manifests={"t1": manifest_for()}, artifacts=artifacts,
    )
    await service.scan_once()
    content = snapshot_content_of(evidence)
    side_effect = content["side_effect_evidence"]
    # 期望恒含 wc:report（真实 fixture 解析出 word_count(200)）
    assert "wc:report" in set(side_effect["expected"])
    assert ("wc:report" in set(side_effect["verified"])) is within
    assert "terminal_success" in set(side_effect["verified"])


# ---------------------------------------------------------------------------
# 制品未就绪：deadline 前重查、绝对截止持久化、超时 skipped
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_artifact_pending_waits_with_persisted_deadline():
    clock = FakeClock()
    tasks = {"t1": make_task()}
    store = FakeTerminalStore()
    store.seed(make_link())
    service, evaluation, evidence = build_service(
        store, tasks, manifests={}, clock=clock,
    )
    await service.scan_once()
    # 不提交，仅清单未完成时 deadline 前重查
    assert evaluation.requests == []
    assert evidence.saved == []
    link = store.links["t1"]
    assert link["status"] == "pending"
    # 绝对截止持久化 + 首次确认版本冻结
    assert link["terminal_version"] == "5"
    assert link["terminal_deadline_at"] == (
        clock.now + timedelta(seconds=600)
    ).isoformat()
    # deadline 前重查：不延长、不提交
    clock.advance(300)
    await service.scan_once()
    assert evaluation.requests == []
    assert store.links["t1"]["terminal_deadline_at"] == (
        BASE_NOW + timedelta(seconds=600)
    ).isoformat()


@pytest.mark.asyncio
async def test_deadline_expiry_submits_skipped_evidence_missing():
    clock = FakeClock()
    tasks = {"t1": make_task()}
    store = FakeTerminalStore()
    store.seed(make_link())
    service, evaluation, evidence = build_service(
        store, tasks, manifests={}, clock=clock,
    )
    await service.scan_once()
    clock.advance(601)
    await service.scan_once()
    assert len(evaluation.requests) == 1
    content = snapshot_content_of(evidence)
    assert content["side_effect_evidence"] is None
    applicability = content["applicability"]["agent.task_success"]
    assert applicability["applicability"] == "unknown"
    assert applicability["detail"] == "manifest_unknown"
    assert store.links["t1"]["status"] == "closed"


@pytest.mark.asyncio
async def test_deadline_not_extended_across_restart():
    """重启不续期：新服务实例（模拟重启）沿用持久化绝对截止。"""
    clock = FakeClock()
    tasks = {"t1": make_task()}
    store = FakeTerminalStore()
    store.seed(make_link())
    service, _, _ = build_service(store, tasks, manifests={}, clock=clock)
    await service.scan_once()
    frozen = store.links["t1"]["terminal_deadline_at"]
    # 重启：新实例 + 时钟大幅前进（越过原截止）
    clock.advance(3600)
    restarted, evaluation, evidence = build_service(
        store, tasks, manifests={}, clock=clock,
    )
    await restarted.scan_once()
    # 不续期：仍以冻结截止判定超时 -> skipped
    assert len(evaluation.requests) == 1
    assert store.links["t1"]["terminal_deadline_at"] == frozen
    assert store.links["t1"]["status"] == "closed"


@pytest.mark.asyncio
async def test_non_terminal_tasks_never_time_out():
    clock = FakeClock()
    tasks = {
        "t1": make_task(status=TaskStatus.RUNNING),
        "t2": make_task(id="t2", status=TaskStatus.QUEUED),
        "t3": make_task(id="t3", status=TaskStatus.WAITING_APPROVAL),
    }
    store = FakeTerminalStore()
    for tid in ("t1", "t2", "t3"):
        store.seed(make_link(task_id=tid))
    service, evaluation, evidence = build_service(
        store, tasks, manifests={}, clock=clock,
    )
    clock.advance(10 ** 6)
    await service.scan_once()
    assert evaluation.requests == []
    assert evidence.saved == []
    for tid in ("t1", "t2", "t3"):
        link = store.links[tid]
        assert link["status"] == "pending"
        assert link["terminal_deadline_at"] is None
        assert link["terminal_version"] is None


# ---------------------------------------------------------------------------
# failed / cancelled / expired → false
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status", [TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.EXPIRED],
)
async def test_failed_terminal_states_judge_false(status):
    tasks = {"t1": make_task(status=status, version=4)}
    store = FakeTerminalStore()
    store.seed(make_link())
    service, evaluation, evidence = build_service(store, tasks)
    await service.scan_once()
    content = snapshot_content_of(evidence)
    side_effect = content["side_effect_evidence"]
    assert set(side_effect["expected"]) == {"terminal_success"}
    assert side_effect["verified"] == []
    assert content["completion_reported"] is False
    assert content["task_facts"]["terminal_status"] == status.value
    assert content["task_facts"]["version"] == "4"
    assert store.links["t1"]["status"] == "closed"


# ---------------------------------------------------------------------------
# 无额外要求：仅验状态并标范围
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_extra_requirements_judges_status_only():
    tasks = {"t1": make_task(body="整理会议纪要")}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal="整理会议纪要"))
    service, evaluation, evidence = build_service(store, tasks)
    await service.scan_once()
    content = snapshot_content_of(evidence)
    side_effect = content["side_effect_evidence"]
    assert set(side_effect["expected"]) == {"terminal_success"}
    assert set(side_effect["verified"]) == {"terminal_success"}
    assert content["verification_scope"] == "status_only"


@pytest.mark.asyncio
async def test_disabled_definitions_expand_no_jobs():
    tasks = {"t1": make_task(body="整理会议纪要")}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal="整理会议纪要"))
    evaluation = FakeEvaluationService(definitions=())
    service, evaluation, evidence = build_service(
        store, tasks, evaluation=evaluation,
    )
    await service.scan_once()
    assert evaluation.requests[0].definitions == ()
    assert evidence.saved  # 样本仍登记，作业零展开


# ---------------------------------------------------------------------------
# 唯一写入与历史不变（A5）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_duplicate_scan_same_terminal_version_single_write_key():
    """提交成功但关闭瞬时失败 -> 重扫复用同一 producer_event_id。"""
    tasks = {"t1": make_task(body="整理会议纪要")}
    store = FakeTerminalStore(fail_close_times=1)
    store.seed(make_link(protected_goal="整理会议纪要"))
    service, evaluation, evidence = build_service(store, tasks)
    await service.scan_once()
    await service.scan_once()
    event_ids = [r.producer_event_id for r in evaluation.requests]
    assert event_ids == ["task-terminal:t1:5", "task-terminal:t1:5"]
    assert store.links["t1"]["status"] == "closed"


@pytest.mark.asyncio
async def test_metadata_update_after_freeze_does_not_change_key():
    """首次确认冻结版本后，元数据更新（version+1）不换键。"""
    clock = FakeClock()
    tasks = {"t1": make_task()}
    store = FakeTerminalStore()
    store.seed(make_link())
    service, _, _ = build_service(store, tasks, manifests={}, clock=clock)
    await service.scan_once()  # 首次确认冻结 version=5 + deadline
    tasks["t1"] = make_task(version=6)  # 元数据更新
    store.links["t1"]["terminal_deadline_at"] = (
        BASE_NOW - timedelta(seconds=1)
    ).isoformat()  # 越过截止 -> skipped 提交
    service, evaluation, evidence = build_service(
        store, tasks, manifests={}, clock=clock,
    )
    await service.scan_once()
    assert evaluation.requests[0].producer_event_id == "task-terminal:t1:5"
    assert evaluation.requests[0].target.subject_revision == "5"
    content = snapshot_content_of(evidence)
    assert content["task_facts"]["version"] == "5"


@pytest.mark.asyncio
async def test_rescan_after_close_never_rewrites_history():
    tasks = {"t1": make_task(body="整理会议纪要")}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal="整理会议纪要"))
    service, evaluation, evidence = build_service(store, tasks)
    await service.scan_once()
    # 重启补扫：已关闭 link 不再出现在 open 集合，历史不重写
    restarted, evaluation2, evidence2 = build_service(store, tasks)
    await restarted.scan_once()
    assert len(evaluation.requests) == 1
    assert evaluation2.requests == []
    assert evidence2.saved == []


# ---------------------------------------------------------------------------
# 制品核验：缺件 / 错内容 / 拒读 / 归属（spec 3 判定表）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_named_file_confirmed_false():
    tasks = {"t1": make_task(body="交付两个文件 a.md 和 b.md")}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal="交付两个文件 a.md 和 b.md"))
    artifacts = FakeArtifactPort()
    artifacts.add("t1", "a1", "a.md", "hello")
    service, evaluation, evidence = build_service(
        store, tasks,
        manifests={"t1": manifest_for(artifacts=[
            {"name": "a.md", "storage_ref": "workspace:a.md"},
        ])},
        artifacts=artifacts,
    )
    await service.scan_once()
    content = snapshot_content_of(evidence)
    side_effect = content["side_effect_evidence"]
    assert "files" in set(side_effect["expected"])
    assert "files" not in set(side_effect["verified"])
    assert content["applicability"]["agent.task_success"] == "applicable"


@pytest.mark.asyncio
async def test_both_named_files_present_true():
    tasks = {"t1": make_task(body="交付两个文件 a.md 和 b.md")}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal="交付两个文件 a.md 和 b.md"))
    artifacts = FakeArtifactPort()
    artifacts.add("t1", "a1", "a.md", "hello")
    artifacts.add("t1", "a2", "b.md", "world")
    service, evaluation, evidence = build_service(
        store, tasks,
        manifests={"t1": manifest_for(artifacts=[
            {"name": "a.md", "storage_ref": "workspace:a.md"},
            {"name": "b.md", "storage_ref": "workspace:b.md"},
        ])},
        artifacts=artifacts,
    )
    await service.scan_once()
    content = snapshot_content_of(evidence)
    side_effect = content["side_effect_evidence"]
    assert set(side_effect["verified"]) == set(side_effect["expected"])
    assert store.links["t1"]["status"] == "closed"


@pytest.mark.asyncio
async def test_same_registered_artifact_cannot_count_twice():
    tasks = {"t1": make_task(body="交付两个文件 a.md 和 b.md")}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal="交付两个文件 a.md 和 b.md"))
    artifacts = FakeArtifactPort()
    artifacts.add("t1", "a1", "a.md", "hello")
    service, evaluation, evidence = build_service(
        store, tasks,
        manifests={"t1": manifest_for(artifacts=[
            {"name": "a.md", "storage_ref": "workspace:a.md"},
        ])},
        artifacts=artifacts,
    )
    await service.scan_once()
    side_effect = snapshot_content_of(evidence)["side_effect_evidence"]
    assert "files" not in set(side_effect["verified"])


@pytest.mark.asyncio
async def test_wrong_content_digest_confirmed_false():
    body = "文件 x.md 内容必须为 'AB'"
    tasks = {"t1": make_task(body=body)}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal=body))
    artifacts = FakeArtifactPort()
    artifacts.add("t1", "a1", "x.md", "XY")
    service, evaluation, evidence = build_service(
        store, tasks,
        manifests={"t1": manifest_for(artifacts=[
            {"name": "x.md", "storage_ref": "workspace:x.md"},
        ])},
        artifacts=artifacts,
    )
    await service.scan_once()
    side_effect = snapshot_content_of(evidence)["side_effect_evidence"]
    assert "content:x.md" in set(side_effect["expected"])
    assert "content:x.md" not in set(side_effect["verified"])


@pytest.mark.asyncio
async def test_exact_content_digest_true():
    body = "文件 x.md 内容必须为 'AB'"
    tasks = {"t1": make_task(body=body)}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal=body))
    artifacts = FakeArtifactPort()
    artifacts.add("t1", "a1", "x.md", "AB")
    service, evaluation, evidence = build_service(
        store, tasks,
        manifests={"t1": manifest_for(artifacts=[
            {"name": "x.md", "storage_ref": "workspace:x.md"},
        ])},
        artifacts=artifacts,
    )
    await service.scan_once()
    side_effect = snapshot_content_of(evidence)["side_effect_evidence"]
    assert set(side_effect["verified"]) == set(side_effect["expected"])


@pytest.mark.asyncio
async def test_unreadable_storage_is_evidence_missing_not_false():
    body = "交付两个文件 a.md 和 b.md。文件 b.md 内容必须为 'OK'"
    tasks = {"t1": make_task(body=body)}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal=body))
    artifacts = FakeArtifactPort()
    artifacts.add("t1", "a1", "a.md", "hello")
    artifacts.add("t1", "a2", "b.md", "OK")
    artifacts.unreadable.add("a2")
    service, evaluation, evidence = build_service(
        store, tasks,
        manifests={"t1": manifest_for(artifacts=[
            {"name": "a.md", "storage_ref": "workspace:a.md"},
            {"name": "b.md", "storage_ref": "workspace:b.md"},
        ])},
        artifacts=artifacts,
    )
    await service.scan_once()
    content = snapshot_content_of(evidence)
    # 存储不可读不能推定失败：缺证 skipped，不是 false
    assert content["side_effect_evidence"] is None
    applicability = content["applicability"]["agent.task_success"]
    assert applicability["applicability"] == "unknown"
    assert applicability["detail"] == "artifact_unreadable"
    assert store.links["t1"]["status"] == "closed"


@pytest.mark.asyncio
async def test_ownership_mismatch_is_evidence_missing():
    tasks = {"t1": make_task(body="交付两个文件 a.md 和 b.md")}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal="交付两个文件 a.md 和 b.md"))
    artifacts = FakeArtifactPort()
    artifacts.add("t1", "a1", "a.md", "hello")
    # 注册项归属另一任务（错归属）：不可借作交付证据
    artifacts.add(
        "t1", "a2", "b.md", "world", source_context_ref="t-other",
    )
    service, evaluation, evidence = build_service(
        store, tasks,
        manifests={"t1": manifest_for(artifacts=[
            {"name": "a.md", "storage_ref": "workspace:a.md"},
            {"name": "b.md", "storage_ref": "workspace:b.md"},
        ])},
        artifacts=artifacts,
    )
    await service.scan_once()
    content = snapshot_content_of(evidence)
    assert content["side_effect_evidence"] is None
    applicability = content["applicability"]["agent.task_success"]
    assert applicability["applicability"] == "unknown"
    assert applicability["detail"] == "ownership_unknown"


@pytest.mark.asyncio
async def test_wrong_ownership_confirmed_missing_is_false():
    """错归属确定时得 false：清单声明 b.md，本任务名下无 b.md 注册项。"""
    tasks = {"t1": make_task(body="交付两个文件 a.md 和 b.md")}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal="交付两个文件 a.md 和 b.md"))
    artifacts = FakeArtifactPort()
    artifacts.add("t1", "a1", "a.md", "hello")
    service, evaluation, evidence = build_service(
        store, tasks,
        manifests={"t1": manifest_for(artifacts=[
            {"name": "a.md", "storage_ref": "workspace:a.md"},
            {"name": "b.md", "storage_ref": "workspace:b.md"},
        ])},
        artifacts=artifacts,
    )
    await service.scan_once()
    side_effect = snapshot_content_of(evidence)["side_effect_evidence"]
    assert "files" not in set(side_effect["verified"])


# ---------------------------------------------------------------------------
# 约束部分未知（A5）
# ---------------------------------------------------------------------------


UNPARSED_GOAL = "以制品形式交付报告，报告不超过200字。必须提供质量保证承诺"


@pytest.mark.asyncio
async def test_unparsed_with_rest_passed_not_true():
    tasks = {"t1": make_task(body=UNPARSED_GOAL)}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal=UNPARSED_GOAL))
    artifacts = FakeArtifactPort()
    artifacts.add("t1", "a1", "report.md", report_content(181))
    service, evaluation, evidence = build_service(
        store, tasks, manifests={"t1": manifest_for()}, artifacts=artifacts,
    )
    await service.scan_once()
    content = snapshot_content_of(evidence)
    # unparsed 不计 verified：不判 true
    assert content["side_effect_evidence"] is None
    applicability = content["applicability"]["agent.task_success"]
    assert applicability["applicability"] == "unknown"
    assert applicability["detail"] == "constraint_unparsed"


@pytest.mark.asyncio
async def test_unparsed_with_rest_violated_false():
    tasks = {"t1": make_task(body=UNPARSED_GOAL)}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal=UNPARSED_GOAL))
    artifacts = FakeArtifactPort()
    artifacts.add("t1", "a1", "report.md", report_content(201))
    service, evaluation, evidence = build_service(
        store, tasks, manifests={"t1": manifest_for()}, artifacts=artifacts,
    )
    await service.scan_once()
    side_effect = snapshot_content_of(evidence)["side_effect_evidence"]
    assert side_effect is not None
    assert "wc:report" not in set(side_effect["verified"])


# ---------------------------------------------------------------------------
# link 状态推进与开关
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transient_submit_failure_keeps_link_retryable():
    tasks = {"t1": make_task(body="整理会议纪要")}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal="整理会议纪要"))
    evaluation = FakeEvaluationService(fail_times=1)
    service, evaluation, evidence = build_service(
        store, tasks, evaluation=evaluation,
    )
    await service.scan_once()
    assert evaluation.requests == []
    assert store.links["t1"]["status"] == "pending"
    await service.scan_once()
    assert len(evaluation.requests) == 1
    assert store.links["t1"]["status"] == "closed"


@pytest.mark.asyncio
async def test_disabled_service_never_starts_loop_or_scans():
    tasks = {"t1": make_task(body="整理会议纪要")}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal="整理会议纪要"))
    service, evaluation, evidence = build_service(
        store, tasks, enabled=False,
    )
    await service.scan_once()
    summary = await service.scan_once()  # 关闭态重复扫描输出一致的键集合
    assert evaluation.requests == []
    assert evidence.saved == []
    assert store.links["t1"]["status"] == "pending"
    assert set(summary) == {"processed", "submitted", "closed", "pending"}
    assert all(summary[key] == 0 for key in summary)
    await service.start()
    try:
        assert service.loop_task is None  # B 类关闭：循环永不启动
    finally:
        await service.stop()


# ---------------------------------------------------------------------------
# 决策 10：独立子任务 / 同会话无关任务 / 未选父任务 / 撤销后迟到创建
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subtask_independent_link_and_no_borrowing():
    """子任务独立建链：仅认明确关联到自身的制品，不借父任务制品。"""
    tasks = {
        "parent": make_task(id="parent", body="交付两个文件 a.md 和 b.md"),
        "child": make_task(id="child", body="交付两个文件 a.md 和 b.md"),
    }
    store = FakeTerminalStore()
    store.seed(make_link(task_id="child", parent_task_id="parent"))
    artifacts = FakeArtifactPort()
    # 父任务名下两件齐全；子任务名下仅一件
    artifacts.add("parent", "p1", "a.md", "hello")
    artifacts.add("parent", "p2", "b.md", "world")
    artifacts.add("child", "c1", "a.md", "child-a")
    service, evaluation, evidence = build_service(
        store,
        {"child": tasks["child"]},
        manifests={"child": manifest_for(artifacts=[
            {"name": "a.md", "storage_ref": "workspace:a.md"},
        ])},
        artifacts=artifacts,
    )
    await service.scan_once()
    request = evaluation.requests[0]
    assert request.producer_event_id == "task-terminal:child:5"
    assert request.target.subject_id == "task:child"
    side_effect = snapshot_content_of(evidence)["side_effect_evidence"]
    # 不借父任务制品：child 缺 b.md 确认缺件
    assert "files" not in set(side_effect["verified"])


@pytest.mark.asyncio
async def test_same_session_unrelated_task_without_link_not_evaluated():
    tasks = {
        "t1": make_task(body="整理会议纪要"),
        "t2": make_task(id="t2", body="整理会议纪要"),
    }
    store = FakeTerminalStore()
    store.seed(make_link(task_id="t1", protected_goal="整理会议纪要"))  # 仅 t1 被选中建链
    service, evaluation, evidence = build_service(store, tasks)
    await service.scan_once()
    assert [r.target.subject_id for r in evaluation.requests] == ["task:t1"]


@pytest.mark.asyncio
async def test_unselected_parent_subtask_still_evaluated():
    """未选父任务不建链不评分；子任务按自身契约独立评分（决策 10）。"""
    tasks = {
        "parent": make_task(id="parent", body="交付两个文件 a.md 和 b.md"),
        "child": make_task(id="child", body="整理会议纪要"),
    }
    store = FakeTerminalStore()
    # 父任务未选中：无 link；子任务独立建链
    store.seed(make_link(task_id="child", protected_goal="整理会议纪要"))
    service, evaluation, evidence = build_service(
        store, tasks, manifests={},
    )
    await service.scan_once()
    subjects = [r.target.subject_id for r in evaluation.requests]
    assert subjects == ["task:child"]
    assert all(s != "task:parent" for s in subjects)


@pytest.mark.asyncio
async def test_revoked_link_late_creation_never_evaluates():
    tasks = {"t1": make_task(body="整理会议纪要")}
    store = FakeTerminalStore()
    store.seed(make_link(
        protected_goal="整理会议纪要",
        revoked_at=BASE_NOW.isoformat(),
    ))
    service, evaluation, evidence = build_service(store, tasks)
    await service.scan_once()
    assert evaluation.requests == []
    assert evidence.saved == []
    # 已撤销 link 直接关闭，迟到创建不重建评估
    assert store.links["t1"]["status"] == "closed"


# ---------------------------------------------------------------------------
# A5：同会话并发任务独立唯一写入；乱序由补查收敛
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_same_session_tasks_independent_writes():
    tasks = {
        "t1": make_task(body="整理会议纪要", version=3),
        "t2": make_task(id="t2", body="整理会议纪要", version=8),
    }
    store = FakeTerminalStore()
    store.seed(make_link(task_id="t1", protected_goal="整理会议纪要"))
    store.seed(make_link(task_id="t2", protected_goal="整理会议纪要"))
    service, evaluation, evidence = build_service(store, tasks)
    await service.scan_once()
    event_ids = sorted(r.producer_event_id for r in evaluation.requests)
    assert event_ids == ["task-terminal:t1:3", "task-terminal:t2:8"]
    subjects = sorted(r.target.subject_id for r in evaluation.requests)
    assert subjects == ["task:t1", "task:t2"]
    assert store.links["t1"]["status"] == "closed"
    assert store.links["t2"]["status"] == "closed"


@pytest.mark.asyncio
async def test_out_of_order_terminal_before_link_converges():
    """先到终态后写 link：补查收敛（终态事件不缓存，link 落库后重查）。"""
    tasks = {"t1": make_task(body="整理会议纪要")}
    store = FakeTerminalStore()
    artifacts = FakeArtifactPort()
    service, evaluation, evidence = build_service(
        store, tasks,
        manifests={"t1": manifest_for()},
        artifacts=artifacts,
    )
    # 终态先到：无 link，零行为（不缓存事件）
    await service.scan_once()
    assert evaluation.requests == []
    # link 落库后（唤醒）重查收敛
    store.seed(make_link(protected_goal="整理会议纪要"))
    service.wake_link("t1")
    await service.scan_once()
    assert len(evaluation.requests) == 1


# ---------------------------------------------------------------------------
# 唤醒语义
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_terminal_notification_wakes_only_valid_links():
    tasks = {"t1": make_task(body="整理会议纪要")}
    store = FakeTerminalStore()
    store.seed(make_link(task_id="t1", protected_goal="整理会议纪要"))
    service, _, _ = build_service(store, tasks)
    # 有效关联：唤醒
    woken = await service.notify_task_terminal("t1")
    assert woken["woken"] is True
    # 未知任务（无关联）：丢弃
    dropped = await service.notify_task_terminal("ghost")
    assert dropped["woken"] is False
    # 已关闭关联：不唤醒
    store.links["t1"]["status"] = "closed"
    closed = await service.notify_task_terminal("t1")
    assert closed["woken"] is False


@pytest.mark.asyncio
async def test_lifespan_loop_scans_on_start_and_stops():
    tasks = {"t1": make_task(body="整理会议纪要")}
    store = FakeTerminalStore()
    store.seed(make_link(task_id="t1", protected_goal="整理会议纪要"))
    service, evaluation, _ = build_service(store, tasks)
    service.scan_seconds = 0.05
    await service.start()
    try:
        await asyncio_sleep(0.2)
        assert evaluation.requests  # 启动即扫一次
        assert service.loop_task is not None
    finally:
        await service.stop()
    assert service.loop_task is None


async def asyncio_sleep(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)


# ---------------------------------------------------------------------------
# 评审修复回归（spec 评审 reproduced defects + binding gap）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delivery_rule_zero_registered_artifacts_confirmed_false():
    """缺陷 1 回归：交付规则 + 零注册制品 + 完成信号可见 -> 确认缺件
    判 false（不崩溃、不悬挂 pending）。"""
    body = "以制品形式交付报告"
    tasks = {"t1": make_task(body=body)}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal=body))
    service, evaluation, evidence = build_service(
        store, tasks,
        manifests={"t1": manifest_for(
            summary="报告已完成", artifacts=[],
        )},
        artifacts=FakeArtifactPort(),  # 零注册项
    )
    await service.scan_once()
    assert len(evaluation.requests) == 1  # 不崩溃、不悬挂
    side_effect = snapshot_content_of(evidence)["side_effect_evidence"]
    assert "delivery" in set(side_effect["expected"])
    assert "delivery" not in set(side_effect["verified"])
    content = snapshot_content_of(evidence)
    assert content["applicability"]["agent.task_success"] == "applicable"
    assert store.links["t1"]["status"] == "closed"


@pytest.mark.asyncio
async def test_word_count_report_without_artifacts_is_evidence_missing():
    """缺陷 2 回归：wc:report 绑定制品，零制品时绝不回落完成摘要判
    true —— 证据缺失（不判 verified）。"""
    body = "报告不超过200字"
    tasks = {"t1": make_task(body=body)}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal=body))
    service, evaluation, evidence = build_service(
        store, tasks,
        manifests={"t1": manifest_for(
            summary="这是一份非常短的完成摘要", artifacts=[],
        )},
        artifacts=FakeArtifactPort(),  # 零注册项
    )
    await service.scan_once()
    content = snapshot_content_of(evidence)
    assert content["side_effect_evidence"] is None
    applicability = content["applicability"]["agent.task_success"]
    assert applicability["applicability"] == "unknown"
    assert store.links["t1"]["status"] == "closed"


@pytest.mark.asyncio
async def test_word_count_answer_uses_summary_unchanged():
    """wc:answer 语义保持：完成摘要即其预期载体，可判 true/false。"""
    body = "回答不超过100字"
    tasks = {"t1": make_task(body=body)}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal=body))
    service, evaluation, evidence = build_service(
        store, tasks,
        manifests={"t1": manifest_for(
            summary="简短回答", artifacts=[],
        )},
        artifacts=FakeArtifactPort(),
    )
    await service.scan_once()
    side_effect = snapshot_content_of(evidence)["side_effect_evidence"]
    assert set(side_effect["verified"]) == set(side_effect["expected"])
    assert "wc:answer" in set(side_effect["verified"])

    # 超限 -> false
    store2 = FakeTerminalStore()
    store2.seed(make_link(protected_goal=body))
    tasks2 = {"t1": make_task(body=body)}
    service2, evaluation2, evidence2 = build_service(
        store2, tasks2,
        manifests={"t1": manifest_for(
            summary="超" * 101, artifacts=[],
        )},
        artifacts=FakeArtifactPort(),
    )
    await service2.scan_once()
    side_effect2 = snapshot_content_of(evidence2)["side_effect_evidence"]
    assert "wc:answer" not in set(side_effect2["verified"])


@pytest.mark.asyncio
async def test_status_only_success_freezes_version_across_retry():
    """缺陷 3 回归：状态仅验成功路径同样在首次确认冻结终态版本 ——
    提交瞬时失败 + 元数据版本递增后重扫仍用首次确认版本键（单键唯一
    写入，不换键）。"""
    tasks = {"t1": make_task(body="整理会议纪要", version=5)}
    store = FakeTerminalStore()
    store.seed(make_link(task_id="t1", protected_goal="整理会议纪要"))
    evaluation = FakeEvaluationService(fail_times=1)
    service, evaluation, _ = build_service(
        store, tasks, evaluation=evaluation,
    )
    await service.scan_once()  # 提交失败，link 保持 pending
    assert evaluation.requests == []
    assert store.links["t1"]["status"] == "pending"
    # 首次确认即冻结版本
    assert store.links["t1"]["terminal_version"] == "5"

    tasks["t1"] = make_task(body="整理会议纪要", version=6)  # 元数据更新
    service2, evaluation2, _ = build_service(
        store, tasks, evaluation=evaluation,
    )
    await service2.scan_once()
    event_ids = [r.producer_event_id for r in evaluation.requests]
    # 提交失败不落请求：重试复用同一首次确认版本键，单键唯一写入
    assert event_ids == ["task-terminal:t1:5"]
    assert evaluation2.requests[0].target.subject_revision == "5"
    assert store.links["t1"]["status"] == "closed"


@pytest.mark.asyncio
async def test_worker_identity_bound_when_manifest_exposes():
    """绑定缺口回归：完成清单携带 worker 执行 run 与 W3C traceparent
    时，提交请求绑定真实执行 run 与真实 trace/span。

    清单 run_id 是任务域 ID（task_runs.id=42）：经解析端口映射为真实
    执行 agent_run，不把任务域 ID 写进 kind=agent_run 的运行身份。"""
    trace_id = "a" * 32
    span_id = "b" * 16
    manifest = manifest_for()
    manifest["run_id"] = 42
    manifest["traceparent"] = f"00-{trace_id}-{span_id}-01"
    tasks = {"t1": make_task(body="整理会议纪要")}
    store = FakeTerminalStore()
    store.seed(make_link(task_id="t1", protected_goal="整理会议纪要"))
    service, evaluation, _ = build_service(
        store, tasks, manifests={"t1": manifest},
        execution_run_resolver=fake_execution_run_resolver({"42": "task-run-abc"}),
    )
    await service.scan_once()
    target = evaluation.requests[0].target
    assert target.run_id == "task-run-abc"
    assert target.trace_id == trace_id
    assert target.span_id == span_id


@pytest.mark.asyncio
async def test_worker_identity_resolution_failure_falls_back_to_parent_run():
    """解析端口未命中（任务域 run_id 无对应 agent_run）时回落创建关联
    父 run，绝不把任务域 ID 写进 kind=agent_run 的运行身份。"""
    tasks = {"t1": make_task(body="整理会议纪要")}
    store = FakeTerminalStore()
    store.seed(make_link(task_id="t1", protected_goal="整理会议纪要"))
    service, evaluation, _ = build_service(
        store, tasks,
        manifests={"t1": manifest_for()},
        execution_run_resolver=fake_execution_run_resolver({}),
    )
    await service.scan_once()
    target = evaluation.requests[0].target
    assert target.run_id == "run-9"
    assert target.session_id == "sess-1"


@pytest.mark.asyncio
async def test_worker_identity_resolver_crash_falls_back_to_parent_run():
    """解析端口故障 fail-soft：异常视为未命中，回落父 run 不中断提交。"""

    async def broken(value: str) -> str | None:
        raise RuntimeError("registry unavailable")

    tasks = {"t1": make_task(body="整理会议纪要")}
    store = FakeTerminalStore()
    store.seed(make_link(task_id="t1", protected_goal="整理会议纪要"))
    service, evaluation, _ = build_service(
        store, tasks,
        manifests={"t1": manifest_for()},
        execution_run_resolver=broken,
    )
    await service.scan_once()
    assert len(evaluation.requests) == 1
    assert evaluation.requests[0].target.run_id == "run-9"
    assert store.links["t1"]["status"] == "closed"


@pytest.mark.asyncio
async def test_worker_identity_missing_left_empty():
    """清单未暴露执行身份时留空（run 回落创建关联父 run，不构造假 ID）。"""
    tasks = {"t1": make_task(body="整理会议纪要")}
    store = FakeTerminalStore()
    store.seed(make_link(task_id="t1", protected_goal="整理会议纪要"))
    service, evaluation, _ = build_service(
        store, tasks,
        manifests={"t1": manifest_for()},  # 无 traceparent
    )
    await service.scan_once()
    target = evaluation.requests[0].target
    assert target.trace_id is None
    assert target.span_id is None
    # 清单 run_id=7 是任务域 ID，无解析端口时回落创建关联父 run
    assert target.run_id == "run-9"


@pytest.mark.asyncio
async def test_declared_type_mismatch_not_counted():
    """核对声明的存储类型：清单声明的 mime 与注册项不符 -> 不可抵充。"""
    body = "交付两个文件 a.md 和 b.md"
    tasks = {"t1": make_task(body=body)}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal=body))
    artifacts = FakeArtifactPort()
    artifacts.add("t1", "a1", "a.md", "hello")
    artifacts.add("t1", "a2", "b.md", "world")
    service, evaluation, evidence = build_service(
        store, tasks,
        manifests={"t1": manifest_for(artifacts=[
            {"name": "a.md", "storage_ref": "workspace:a.md",
             "mime": "text/markdown"},
            # 声明为 PDF，注册项却是 Markdown：类型不符不可抵充
            {"name": "b.md", "storage_ref": "workspace:b.md",
             "mime": "application/pdf"},
        ])},
        artifacts=artifacts,
    )
    await service.scan_once()
    side_effect = snapshot_content_of(evidence)["side_effect_evidence"]
    assert "files" in set(side_effect["expected"])
    assert "files" not in set(side_effect["verified"])


@pytest.mark.asyncio
async def test_same_basename_different_dirs_no_cross_match():
    """任务内相对路径逐件匹配：子目录同名文件不抵充根级声明。"""
    body = "交付两个文件 a.md 和 b.md"
    tasks = {"t1": make_task(body=body)}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal=body))
    artifacts = FakeArtifactPort()
    artifacts.add("t1", "a1", "a.md", "hello")
    artifacts.add("t1", "a2", "b.md", "world")
    service, evaluation, evidence = build_service(
        store, tasks,
        manifests={"t1": manifest_for(artifacts=[
            # 实际交付在子目录：声明的根级 a.md/b.md 未按相对路径交付
            {"name": "a.md", "storage_ref": "workspace:sub/a.md"},
            {"name": "b.md", "storage_ref": "workspace:other/b.md"},
        ])},
        artifacts=artifacts,
    )
    await service.scan_once()
    side_effect = snapshot_content_of(evidence)["side_effect_evidence"]
    assert "files" not in set(side_effect["verified"])


# ---------------------------------------------------------------------------
# Round 2 修复回归：条件冻结 / 通知异常传播 / 快照去重 / 坏截止 / 空摘要
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_conditional_freeze_never_resurrects_closed_or_extends():
    """条件冻结语义：首次可冻结；冻结后换键/延长拒绝；关闭后冻结拒绝，
    已关闭链接不可复活（并发扫描持整行旧快照也无整行写路径可复活）。"""
    store = FakeTerminalStore()
    store.seed(make_link())
    assert await store.freeze_task_link("t1", terminal_version="5") is True
    assert await store.freeze_task_link("t1", terminal_version="6") is False
    assert await store.freeze_task_link(
        "t1", terminal_version="5",
        terminal_deadline_at="2026-01-01T00:00:00+00:00",
    ) is False
    assert await store.close_task_link("t1") is True
    assert await store.freeze_task_link("t1", terminal_version="7") is False
    link = store.links["t1"]
    assert link["status"] == "closed"
    assert link["terminal_version"] == "5"
    assert link["terminal_deadline_at"] is None


@pytest.mark.asyncio
async def test_naive_deadline_normalized_as_utc():
    """存储的 naive ISO 截止按 UTC 对齐：过去时刻视为已到期，不悬挂。"""
    clock = FakeClock()  # BASE_NOW = 2026-12-16T12:00:00+00:00
    tasks = {"t1": make_task(body="报告不超过200字")}
    store = FakeTerminalStore()
    link = make_link(protected_goal="报告不超过200字")
    link["terminal_deadline_at"] = "2026-12-16T10:00:00"  # naive
    store.seed(link)
    service, evaluation, evidence = build_service(
        store, tasks, manifests={}, clock=clock,
    )
    await service.scan_once()
    assert len(evidence.saved) == 1
    assert store.links["t1"]["status"] == "closed"


@pytest.mark.asyncio
async def test_corrupt_deadline_treated_as_expired_not_stuck():
    """截止字段损坏（不可解析）视为已到期：提交 skipped 并关闭，不悬挂。"""
    tasks = {"t1": make_task(body="报告不超过200字")}
    store = FakeTerminalStore()
    link = make_link(protected_goal="报告不超过200字")
    link["terminal_deadline_at"] = "not-a-date"
    store.seed(link)
    service, evaluation, evidence = build_service(
        store, tasks, manifests={},
    )
    await service.scan_once()
    assert len(evidence.saved) == 1
    assert store.links["t1"]["status"] == "closed"


@pytest.mark.asyncio
async def test_empty_summary_wc_answer_is_evidence_missing():
    """空摘要不再判 true：码点为 0 视为证据缺失（unknown），不判 verified。"""
    body = "回答不超过100字"
    tasks = {"t1": make_task(body=body)}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal=body))
    service, evaluation, evidence = build_service(
        store, tasks,
        manifests={"t1": manifest_for(summary="", artifacts=[])},
        artifacts=FakeArtifactPort(),
    )
    await service.scan_once()
    content = snapshot_content_of(evidence)
    assert content["side_effect_evidence"] is None
    applicability = content["applicability"]["agent.task_success"]
    assert applicability["applicability"] == "unknown"
    assert store.links["t1"]["status"] == "closed"


@pytest.mark.asyncio
async def test_retry_reuses_snapshot_without_resaving():
    """提交瞬态失败重试时按事件 ID 复用快照引用：不重复落盘、幂等提交。"""
    body = "整理会议纪要"
    tasks = {"t1": make_task(body=body)}
    store = FakeTerminalStore()
    store.seed(make_link(protected_goal=body))
    evaluation = FakeEvaluationService(fail_times=1)
    service, evaluation, evidence = build_service(
        store, tasks, manifests={}, evaluation=evaluation,
    )
    await service.scan_once()
    assert evidence.save_calls == 1
    assert evaluation.requests == []  # 首次提交失败
    await service.scan_once()
    assert evidence.save_calls == 1  # 快照按事件 ID 复用，未重复保存
    assert len(evaluation.requests) == 1
    assert store.links["t1"]["status"] == "closed"


@pytest.mark.asyncio
async def test_notify_store_error_propagates_not_swallowed():
    """通知路径区分存储故障与无链接：非 NotFound 的存储异常必须传播。"""
    class FailingStore(FakeTerminalStore):
        async def get_task_link(self, task_id: str):
            raise RuntimeError("store outage")

    tasks = {"t1": make_task(body="整理会议纪要")}
    service, evaluation, evidence = build_service(
        FailingStore(), tasks, manifests={},
    )
    with pytest.raises(RuntimeError):
        await service.notify_task_terminal("t1")
