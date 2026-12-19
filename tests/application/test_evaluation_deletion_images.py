# app.application.evaluation_deletion 图片副本与任务关联扩展（plan T9 S1）。
#
# 覆盖 plan T9 S1 全部要点：
# - 会话删除级联：关联样本 jobs 撤销 + 图片副本释放 + open task links
#   关闭（迟到终态事件不重建）；
# - 迟到终态事件：notify 对已关闭关联丢弃并计数（task_terminal_* 白名单
#   生效）、scan 不重建、迟到写回被 store tombstone 门禁拒绝；
# - 副本释放失败：计数（image_release_failed）+ 报告 + 级联继续；
# - 并发删除事件幂等安全；
# - 合成哨兵扫描：删除后 DB、日志与双出口均无原图字节/正文哨兵（引用
#   仅限授权证据字段）。
from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet

from app.application.evaluation_capture import EvaluationCaptureCounters
from app.application.evaluation_deletion import EvaluationDeletionService
from app.application.evaluation_image_store import EvaluationImageStore
from app.application.evaluation_task_terminal import (
    EvaluationTaskTerminalService,
)
from app.domain.evaluation.errors import EvaluationDeletionConflictError
from app.domain.evaluation.models import EvaluationTarget, EvidenceSnapshot
from app.infrastructure.evaluation.evidence_store import LocalEvidenceStore
from app.infrastructure.evaluation.store import SQLiteEvaluationStore

_UTC = timezone.utc
NOW = datetime(2026, 12, 16, 12, 0, 0, tzinfo=_UTC)

# 合成哨兵（唯一性强，避免与测试基建内容碰撞）
BODY_SENTINEL = "SENTINEL-BODY-7Q2W9X-must-not-leak"
IMAGE_SENTINEL = b"\x89PNG\r\n\x1a\n" + b"SENTINEL-IMG-4K8Z-RAW" + b"0" * 48


# ---------------------------------------------------------------------------
# Fixtures / payload helpers（形态与 T18 删除测试夹具一致）
# ---------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    return SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))


@pytest.fixture
def clock():
    return lambda: NOW


@pytest.fixture
def counters():
    return EvaluationCaptureCounters()


@pytest.fixture
def image_store(tmp_path, counters):
    return EvaluationImageStore(
        images_root=tmp_path / "snapshots" / "images",
        fernet=Fernet(Fernet.generate_key()),
        counters=counters,
    )


@pytest.fixture
def evidence_store(store, tmp_path):
    return LocalEvidenceStore(tmp_path, store)


def _definition_payload(**overrides) -> dict:
    payload = {
        "definition_id": "def-answer-relevance",
        "version": "v1",
        "metric_name": "answer_relevance",
        "target_kind": "agent_run",
        "method": "deterministic",
        "required_fields": ["query", "answer"],
        "evidence_policy": "snapshot_required",
        "output_type": "number",
        "range_or_categories": [0, 1],
        "direction": "higher_is_better",
        "material_hash": {"rubric": "b" * 64},
        "judge_model": None,
        "judge_params": {},
        "timeout_seconds": 60,
        "budget": None,
        "ci_admissible": True,
    }
    payload.update(overrides)
    return payload


def _sample_payload(**overrides) -> dict:
    """默认样本：会话 s-1 + agent_run r-1 反向索引。"""
    payload = {
        "service": "n-agent",
        "producer_event_id": "evt-1",
        "target": {
            "service": "n-agent",
            "kind": "agent_run",
            "subject_id": "sess-1:abcd",
            "subject_revision": "stop",
        },
        "snapshot_ref": f"snapshots/{'a' * 64}.json",
        "snapshot_hash": "a" * 64,
        "schema_version": "evaluation.sample.v1",
        "captured_at": "2026-11-10T00:00:00+00:00",
        "sample_probability": 1.0,
        "sampling_policy_version": "sp-1",
        "evidence_targets": [
            {
                "source_service": "n-agent",
                "subject_kind": "session",
                "subject_id": "s-1",
                "subject_revision": "",
            },
            {
                "source_service": "n-agent",
                "subject_kind": "agent_run",
                "subject_id": "r-1",
                "subject_revision": "",
            },
        ],
    }
    payload.update(overrides)
    return payload


def _job_payload(sample_id: str, **overrides) -> dict:
    payload = {
        "sample_id": sample_id,
        "definition_id": "def-answer-relevance",
        "definition_version": "v1",
        "requested_by": "eval-worker",
        "idempotency_key": "idem-1",
    }
    payload.update(overrides)
    return payload


def _delivery_specs(sink="langfuse", **overrides) -> list[dict]:
    spec = {
        "sink": sink,
        "projection_version": "score-v1",
        "payload": {"metric": "answer_relevance", "value": 0.87},
    }
    spec.update(overrides)
    return [spec]


def _auto_result_payload(job_id: str, **overrides) -> dict:
    payload = {
        "job_id": job_id,
        "provenance": "automatic",
        "metric_name": "answer_relevance",
        "metric_version": "v1",
        "status": "value",
        "typed_value": 0.87,
        "passed": True,
        "evidence_hash": "c" * 64,
    }
    payload.update(overrides)
    return payload


async def _register_image_sample(
    store,
    evidence_store,
    image_store,
    *,
    session_id: str = "s-1",
    subject_id: str = "sess-1:abcd",
    target_subject: str | None = None,
    evidence_run_subject: str | None = None,
    query: str = BODY_SENTINEL,
    image_data: bytes = IMAGE_SENTINEL,
    producer_event_id: str = "evt-1",
    idempotency_key: str = "idem-1",
) -> dict:
    """真实图片副本 + 含受控引用的快照 + 业务样本行（引用同一 ref）。

    返回 copy_id / subject_binding / sample_id / snapshot_ref / job_id。
    ``target_subject``/``evidence_run_subject`` 覆盖样本 target 与
    agent_run 证据目标（默认均为 subject_id）。"""
    binding = hashlib.sha256(subject_id.encode("utf-8")).hexdigest()
    copy_id, _created = image_store.save(binding, 0, image_data)
    entry = {
        "version": 1,
        "media_type": "image/png",
        "ordinal": 0,
        "digest": hashlib.sha256(image_data).hexdigest(),
        "size": len(image_data),
        "ref": f"eimage:{copy_id}",
    }
    snapshot = EvidenceSnapshot(
        content={
            "schema_version": "evaluation.snapshot.v1",
            "kind": "agent_run",
            "subject_id": subject_id,
            "query": query,
            "final_answer": "ok",
            "images": [entry],
        },
        redaction_version="capture-redaction-v1",
    )
    target = EvaluationTarget(
        service="n-agent",
        kind="agent_run",
        subject_id=target_subject or subject_id,
        subject_revision="stop",
        session_id=session_id,
    )
    ref = await evidence_store.save_snapshot(target, snapshot)
    await store.save_definition(_definition_payload())
    sample_id = await store.save_sample(
        _sample_payload(
            producer_event_id=producer_event_id,
            snapshot_ref=ref,
            snapshot_hash=snapshot.content_sha256,
            target={
                "service": "n-agent",
                "kind": "agent_run",
                "subject_id": target_subject or subject_id,
                "subject_revision": "stop",
            },
            evidence_targets=[
                {
                    "source_service": "n-agent",
                    "subject_kind": "session",
                    "subject_id": session_id,
                    "subject_revision": "",
                },
                {
                    "source_service": "n-agent",
                    "subject_kind": "agent_run",
                    "subject_id": evidence_run_subject or subject_id,
                    "subject_revision": "",
                },
            ],
        )
    )
    job_id = await store.save_job(
        _job_payload(sample_id, idempotency_key=idempotency_key)
    )
    return {
        "sample_id": sample_id,
        "job_id": job_id,
        "copy_id": copy_id,
        "binding": binding,
        "snapshot_ref": ref,
    }


async def _images_dir(tmp_path: Path) -> Path:
    return tmp_path / "snapshots" / "images"


def make_service(store, *, evidence_store=None, image_store=None,
                 deleters=None, clock=None) -> EvaluationDeletionService:
    return EvaluationDeletionService(
        store=store,
        evidence_store=evidence_store,
        image_store=image_store,
        external_deleters=deleters or {},
        clock=clock,
    )


class FakeDeleter:
    """记录调用的外部删除端 fake（deleted + 回读缺席 -> done）。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def delete_external(self, external_id: str) -> str:
        self.calls.append(f"delete:{external_id}")
        return "deleted"

    async def read_back(self, external_id: str) -> dict | None:
        self.calls.append(f"read_back:{external_id}")
        return None


# ---------------------------------------------------------------------------
# 会话删除级联：图片副本释放 + 任务关联关闭 + jobs 撤销
# ---------------------------------------------------------------------------


class TestSessionDeletionImagePropagation:
    async def test_session_deletion_releases_copies_closes_links_revokes_jobs(
        self, store, tmp_path, evidence_store, image_store, clock,
    ):
        built = await _register_image_sample(
            store, evidence_store, image_store,
        )
        await store.upsert_task_link({
            "task_id": "t-1",
            "service": "n-agent",
            "selected": True,
            "source": "cli",
            "origin_session_id": "s-1",
            "parent_run_id": "run-1",
            "protected_goal": "goal",
            "status": "pending",
        })
        # 未删会话对照：样本、副本、关联均不受影响
        other = await _register_image_sample(
            store, evidence_store, image_store,
            session_id="s-other",
            subject_id="sess-2:other",
            producer_event_id="evt-other",
            idempotency_key="idem-other",
        )
        await store.upsert_task_link({
            "task_id": "t-2",
            "service": "n-agent",
            "selected": True,
            "source": "cli",
            "origin_session_id": "s-other",
            "parent_run_id": "run-2",
            "protected_goal": "goal",
            "status": "pending",
        })
        service = make_service(
            store, evidence_store=evidence_store, image_store=image_store,
            clock=clock,
        )
        report = await service.handle_session_deleted("s-1")

        assert built["job_id"] in report["revoked_job_ids"]
        assert other["job_id"] not in report["revoked_job_ids"]
        # 图片副本立即释放（文件删除 + load 拒绝）
        assert report["released_image_copies"] == [built["copy_id"]]
        assert not (
            tmp_path / "snapshots" / "images" / built["copy_id"]
        ).exists()
        assert image_store.load(built["copy_id"], built["binding"]) is None
        # 对照副本不受影响
        assert (
            tmp_path / "snapshots" / "images" / other["copy_id"]
        ).exists()
        # open 任务关联关闭（按 origin_session_id 反查）；未删会话不动
        assert report["task_links_closed"] == ["t-1"]
        link = await store.get_task_link("t-1")
        assert link["status"] == "closed"
        # 删除传播只关闭、不伪造撤权标记（撤权语义归 T6 终态服务）
        assert not link.get("revoked_at")
        other_link = await store.get_task_link("t-2")
        assert other_link["status"] == "pending"
        assert report["errors"] == []

    async def test_late_terminal_events_do_not_rebuild(
        self, store, tmp_path, evidence_store, image_store, clock, counters,
    ):
        built = await _register_image_sample(
            store, evidence_store, image_store,
        )
        await store.upsert_task_link({
            "task_id": "t-1",
            "service": "n-agent",
            "selected": True,
            "source": "cli",
            "origin_session_id": "s-1",
            "parent_run_id": "run-1",
            "protected_goal": "goal",
            "status": "pending",
        })
        service = make_service(
            store, evidence_store=evidence_store, image_store=image_store,
            clock=clock,
        )
        await service.handle_session_deleted("s-1")

        # 迟到终态通知对已关闭关联丢弃并计数（task_terminal_* 白名单生效）
        terminal = EvaluationTaskTerminalService(
            task_reader=object(),
            manifest_reader=object(),
            artifact_port=object(),
            store=store,
            constraints=object(),
            evidence_store=object(),
            evaluation_service=object(),
            counters=counters,
        )
        dropped = await terminal.notify_task_terminal("t-1")
        assert dropped == {"woken": False}
        assert counters.snapshot()["task_terminal_notify_dropped"] == 1
        # 扫描不再看到已关闭关联：不重建评估
        summary = await terminal.scan_once()
        assert summary == {
            "processed": 0, "submitted": 0, "closed": 0, "pending": 0,
        }
        # 迟到终态写回（携已删会话证据目标的新样本）被 tombstone 门禁拒绝
        with pytest.raises(EvaluationDeletionConflictError):
            await store.save_sample(
                _sample_payload(
                    producer_event_id="late-terminal-1",
                    evidence_targets=[
                        {
                            "source_service": "n-agent",
                            "subject_kind": "session",
                            "subject_id": "s-1",
                            "subject_revision": "",
                        },
                    ],
                )
            )

    async def test_concurrent_deletion_events_are_idempotent(
        self, store, tmp_path, evidence_store, image_store, clock,
    ):
        built = await _register_image_sample(
            store, evidence_store, image_store,
        )
        await store.upsert_task_link({
            "task_id": "t-1",
            "service": "n-agent",
            "selected": True,
            "source": "cli",
            "origin_session_id": "s-1",
            "parent_run_id": "run-1",
            "protected_goal": "goal",
            "status": "pending",
        })
        service = make_service(
            store, evidence_store=evidence_store, image_store=image_store,
            clock=clock,
        )
        first, second = await asyncio.gather(
            service.handle_session_deleted("s-1"),
            service.handle_session_deleted("s-1"),
        )
        for report in (first, second):
            assert report["errors"] == []
        # 副本释放幂等：两轮并发各自 release（幂等操作），文件已删
        assert not (
            tmp_path / "snapshots" / "images" / built["copy_id"]
        ).exists()
        # 关联恰好关闭一次
        link = await store.get_task_link("t-1")
        assert link["status"] == "closed"
        closed_union = set(first["task_links_closed"]) | set(
            second["task_links_closed"]
        )
        assert closed_union == {"t-1"}


# ---------------------------------------------------------------------------
# 副本释放失败：计数 + 报告 + 级联继续
# ---------------------------------------------------------------------------


class TestImageReleaseFailure:
    async def test_release_failure_counted_and_cascade_continues(
        self, store, tmp_path, evidence_store, image_store, clock, counters,
    ):
        root = tmp_path / "snapshots" / "images"
        built_a = await _register_image_sample(
            store, evidence_store, image_store,
            producer_event_id="evt-a", idempotency_key="idem-a",
        )
        built_b = await _register_image_sample(
            store, evidence_store, image_store,
            subject_id="sess-1:ef01",
            producer_event_id="evt-b", idempotency_key="idem-b",
        )
        # 制造销毁失败：copy_a 的路径被同名目录占据（unlink 抛
        # IsADirectoryError，模拟文件系统层面的销毁故障）
        (root / built_a["copy_id"]).unlink()
        (root / built_a["copy_id"]).mkdir()
        service = make_service(
            store, evidence_store=evidence_store, image_store=image_store,
            clock=clock,
        )
        report = await service.handle_session_deleted("s-1")

        # 失败计数（image_release_failed）且不中断级联：copy_b 照常释放
        assert counters.snapshot()["image_release_failed"] == 1
        assert not (root / built_b["copy_id"]).exists()
        assert (root / built_a["copy_id"]).exists()
        assert report["released_image_copies"] == [built_b["copy_id"]]
        # 失败按样本隔离进报告（重试删除事件幂等补齐）
        assert len(report["errors"]) == 1
        assert report["errors"][0]["image_copy_id"] == built_a["copy_id"]


# ---------------------------------------------------------------------------
# 合成哨兵扫描：DB / 日志 / 双出口无泄漏
# ---------------------------------------------------------------------------


class TestCompositeSentinelScan:
    async def test_no_sentinel_in_db_logs_or_outbound_after_deletion(
        self, store, tmp_path, evidence_store, image_store, clock, caplog,
    ):
        built = await _register_image_sample(
            store, evidence_store, image_store,
        )
        await store.save_definition(_definition_payload())
        claimed = await store.claim_next_job("test-worker", 300)
        assert claimed["job_id"] == built["job_id"]
        result_id = await store.commit_result_with_deliveries(
            _auto_result_payload(built["job_id"]),
            _delivery_specs(sink="langfuse") + _delivery_specs(sink="otel"),
            lease_token=claimed["lease_token"],
            job_terminal_status="succeeded",
        )
        deliveries = await store.list_deliveries(result_id)
        assert len(deliveries) == 2
        for delivery, external_id in zip(
            deliveries, ("lf-score-1", "otel-score-1")
        ):
            await store.freeze_delivery_payload(
                delivery["delivery_id"],
                external_id=external_id,
                payload={"value": 0.87},
            )
        deleter_langfuse = FakeDeleter()
        deleter_otel = FakeDeleter()
        service = EvaluationDeletionService(
            store=store,
            evidence_store=evidence_store,
            image_store=image_store,
            external_deleters={
                "langfuse": deleter_langfuse,
                "otel": deleter_otel,
            },
            clock=clock,
        )
        with caplog.at_level(logging.DEBUG):
            report = await service.handle_session_deleted("s-1")
            await service.run_external_deletions_once()

        assert report["errors"] == []
        # 副本文件已释放：images 目录无残留明文
        images_dir = tmp_path / "snapshots" / "images"
        assert not list(images_dir.iterdir())
        # DB 无原图字节与正文哨兵（内容只落内容寻址文件且已被 purge），
        # 也无副本密钥材料
        db_bytes = (tmp_path / "evaluations.db").read_bytes()
        assert b"SENTINEL-IMG-4K8Z-RAW" not in db_bytes
        assert BODY_SENTINEL.encode("utf-8") not in db_bytes
        assert image_store._fernet._signing_key not in db_bytes
        # 日志无哨兵（删除传播只记样本 id / external_id / 错误形态）
        for record in caplog.records:
            text = record.getMessage()
            assert "SENTINEL-IMG-4K8Z-RAW" not in text
            assert BODY_SENTINEL not in text
        # 双出口只收到 external_id 引用，绝无原图/正文/密钥
        for deleter in (deleter_langfuse, deleter_otel):
            assert deleter.calls
            for call in deleter.calls:
                assert "SENTINEL-IMG-4K8Z-RAW" not in call
                assert BODY_SENTINEL not in call


# ---------------------------------------------------------------------------
# 任务删除传播（T9/spec 92）：关联关闭 + 作业撤销 + 远端分数撤销
# ---------------------------------------------------------------------------


class TestTaskDeletionPropagation:
    async def _build_terminal_sample_with_score(
        self, store, evidence_store, image_store,
    ) -> dict:
        """终态样本形态（target=agent_run task:t-1）+ queued job +
        committed result + 冻结投递（已登记 external_id 的远端分数）。"""
        built = await _register_image_sample(
            store, evidence_store, image_store,
            session_id="s-1",
            subject_id="task:t-1",
            target_subject="task:t-1",
            evidence_run_subject="t-1",
            producer_event_id="task-terminal:t-1:1",
            idempotency_key="idem-t1",
        )
        claimed = await store.claim_next_job("test-worker", 300)
        assert claimed["job_id"] == built["job_id"]
        result_id = await store.commit_result_with_deliveries(
            _auto_result_payload(built["job_id"]),
            _delivery_specs(sink="langfuse"),
            lease_token=claimed["lease_token"],
            job_terminal_status="succeeded",
        )
        delivery = (await store.list_deliveries(result_id))[0]
        await store.freeze_delivery_payload(
            delivery["delivery_id"],
            external_id="lf-score-task-1",
            payload={"value": 0.87},
        )
        return built

    async def test_task_deletion_closes_link_revokes_jobs_revokes_scores(
        self, store, tmp_path, evidence_store, image_store, clock,
    ):
        # 已出分终态样本（committed + 冻结投递 -> 远端分数撤销路径）
        committed = await self._build_terminal_sample_with_score(
            store, evidence_store, image_store,
        )
        # 待处理终态样本（queued job -> 撤销路径）
        queued = await _register_image_sample(
            store, evidence_store, image_store,
            session_id="s-1",
            subject_id="task:t-1",
            target_subject="task:t-1",
            evidence_run_subject="t-1",
            producer_event_id="task-terminal:t-1:2",
            idempotency_key="idem-t1-2",
        )
        await store.upsert_task_link({
            "task_id": "t-1",
            "service": "n-agent",
            "selected": True,
            "source": "cli",
            "origin_session_id": "s-1",
            "parent_run_id": "t-1",
            "protected_goal": "goal",
            "status": "pending",
        })
        # 未删会话的普通样本（任务删除不得波及）：自己的 job 与副本
        unrelated = await _register_image_sample(
            store, evidence_store, image_store,
            session_id="s-1",
            subject_id="sess-1:abcd",
            producer_event_id="evt-session",
            idempotency_key="idem-session",
        )
        deleter = FakeDeleter()
        service = EvaluationDeletionService(
            store=store,
            evidence_store=evidence_store,
            image_store=image_store,
            external_deleters={"langfuse": deleter},
            clock=clock,
        )
        report = await service.handle_task_deleted("t-1")

        # 任务关联关闭；任务 subject tombstone 生效
        assert report["task_links_closed"] == ["t-1"]
        link = await store.get_task_link("t-1")
        assert link["status"] == "closed"
        assert await store.is_subject_deleted("agent_run", "task:t-1") is True
        # 派生样本：queued job 撤销 + 图片副本立即释放；已出分样本的
        # 副本同样立即释放（级联按样本隔离）
        assert queued["job_id"] in report["revoked_job_ids"]
        assert not (tmp_path / "snapshots" / "images" / queued["copy_id"]).exists()
        assert not (tmp_path / "snapshots" / "images" / committed["copy_id"]).exists()
        # 远端分数按已登记 external_id 撤销（deletion task -> deleter）
        assert report["deletion_tasks"] == 1
        round_report = await service.run_external_deletions_once()
        assert round_report["done"] == 1
        assert "delete:lf-score-task-1" in deleter.calls
        # 未删会话样本不受波及：job 仍 queued、副本仍在
        assert unrelated["job_id"] not in report["revoked_job_ids"]
        job = await store.get_job(unrelated["job_id"])
        assert job["status"] == "queued"
        assert (
            tmp_path / "snapshots" / "images" / unrelated["copy_id"]
        ).exists()
        assert report["errors"] == []

    async def test_concurrent_task_deletion_is_idempotent(
        self, store, tmp_path, evidence_store, image_store, clock,
    ):
        built = await self._build_terminal_sample_with_score(
            store, evidence_store, image_store,
        )
        await store.upsert_task_link({
            "task_id": "t-1",
            "service": "n-agent",
            "selected": True,
            "source": "cli",
            "origin_session_id": "s-1",
            "parent_run_id": "t-1",
            "protected_goal": "goal",
            "status": "pending",
        })
        service = EvaluationDeletionService(
            store=store,
            evidence_store=evidence_store,
            image_store=image_store,
            clock=clock,
        )
        first, second = await asyncio.gather(
            service.handle_task_deleted("t-1"),
            service.handle_task_deleted("t-1"),
        )
        for report in (first, second):
            assert report["errors"] == []
        link = await store.get_task_link("t-1")
        assert link["status"] == "closed"
        closed_union = set(first["task_links_closed"]) | set(
            second["task_links_closed"]
        )
        assert closed_union == {"t-1"}
        assert not (tmp_path / "snapshots" / "images" / built["copy_id"]).exists()

    async def test_late_terminal_events_do_not_rebuild_after_task_deletion(
        self, store, tmp_path, evidence_store, image_store, clock, counters,
    ):
        built = await self._build_terminal_sample_with_score(
            store, evidence_store, image_store,
        )
        await store.upsert_task_link({
            "task_id": "t-1",
            "service": "n-agent",
            "selected": True,
            "source": "cli",
            "origin_session_id": "s-1",
            "parent_run_id": "t-1",
            "protected_goal": "goal",
            "status": "pending",
        })
        service = EvaluationDeletionService(
            store=store,
            evidence_store=evidence_store,
            image_store=image_store,
            clock=clock,
        )
        await service.handle_task_deleted("t-1")

        terminal = EvaluationTaskTerminalService(
            task_reader=object(),
            manifest_reader=object(),
            artifact_port=object(),
            store=store,
            constraints=object(),
            evidence_store=object(),
            evaluation_service=object(),
            counters=counters,
        )
        # 迟到终态通知对已关闭关联丢弃并计数
        assert await terminal.notify_task_terminal("t-1") == {"woken": False}
        assert counters.snapshot()["task_terminal_notify_dropped"] == 1
        assert await terminal.scan_once() == {
            "processed": 0, "submitted": 0, "closed": 0, "pending": 0,
        }
        # 迟到终态写回（携任务 subject tombstone 的新样本）被门禁拒绝
        with pytest.raises(EvaluationDeletionConflictError):
            await store.save_sample(
                _sample_payload(
                    producer_event_id="task-terminal:t-1:2",
                    evidence_targets=[
                        {
                            "source_service": "n-agent",
                            "subject_kind": "agent_run",
                            "subject_id": "task:t-1",
                            "subject_revision": "",
                        },
                    ],
                )
            )


# ---------------------------------------------------------------------------
# TaskService.delete_task 评估传播接线（T9/spec 92）
# ---------------------------------------------------------------------------


class TestTaskServiceDeletionHook:
    async def test_delete_task_invokes_evaluation_handlers(
        self, tmp_path,
    ):
        from test_task_service import FakeMemoryStore, FakeTaskRegistry

        from app.application.task_service import TaskPolicy, TaskService

        registry = FakeTaskRegistry()
        svc = TaskService(
            registry=registry,
            policy=TaskPolicy(),
            memory_store=FakeMemoryStore(),
            attachments_root=tmp_path / "attachments",
        )
        calls: list[str] = []

        async def handler(task_id: str) -> None:
            calls.append(task_id)

        svc.add_task_deleted_handler(handler)
        task = await svc.create_task(title="t", created_by="alice")
        assert await svc.delete_task(task.id) is True
        assert calls == [task.id]

    async def test_handler_failure_does_not_block_deletion(self, tmp_path):
        from test_task_service import FakeMemoryStore, FakeTaskRegistry

        from app.application.task_service import TaskPolicy, TaskService

        registry = FakeTaskRegistry()
        svc = TaskService(
            registry=registry,
            policy=TaskPolicy(),
            memory_store=FakeMemoryStore(),
            attachments_root=tmp_path / "attachments",
        )

        async def broken(task_id: str) -> None:
            raise RuntimeError("evaluation store down")

        svc.add_task_deleted_handler(broken)
        task = await svc.create_task(title="t", created_by="alice")
        assert await svc.delete_task(task.id) is True
        assert await registry.get_task(task.id) is None


# ---------------------------------------------------------------------------
# 附件删除裁决（T9/spec 92）：无主动传播，fail-closed 已由 T6 钉死
# ---------------------------------------------------------------------------


class TestAttachmentDeletionAdjudication:
    async def test_delete_attachment_does_not_invoke_task_deleted_handlers(
        self, tmp_path,
    ):
        """附件删除不触发评估删除传播（行为钉死，24 项质量复审 #4）：
        裁决（spec 92）——评估可见的派生记录是终态核验用的制品注册项
        （上传时复制进 ArtifactService 自有存储），不依赖附件文件，因此
        附件删除不产生待传播内容，delete_attachment 不得调用
        on_task_deleted_handlers（任务删除才走评估传播）。"""
        from test_task_service import FakeMemoryStore, FakeTaskRegistry

        from app.application.task_service import TaskPolicy, TaskService

        registry = FakeTaskRegistry()
        svc = TaskService(
            registry=registry,
            policy=TaskPolicy(),
            memory_store=FakeMemoryStore(),
            attachments_root=tmp_path / "attachments",
        )
        calls: list[str] = []

        async def handler(task_id: str) -> None:
            calls.append(task_id)

        svc.add_task_deleted_handler(handler)
        task = await svc.create_task(title="t", created_by="alice")
        att = await svc.upload_attachment(
            task.id, "report.txt", b"payload", uploaded_by="alice"
        )
        assert await svc.delete_attachment(att.id) is True
        assert calls == []  # 附件删除零评估传播
        # 同一 handler 仍只服务任务删除路径（对照：delete_task 会调用）
        assert await svc.delete_task(task.id) is True
        assert calls == [task.id]


# ---------------------------------------------------------------------------
# capture producer 计数：images_captured / images_rejected_oversized
# ---------------------------------------------------------------------------


class TestCaptureImageCounters:
    def _handover(self, parts: list[dict]):
        from app.application.evaluation_capture import freeze_request_media

        return freeze_request_media([
            {"role": "user", "content": parts},
        ])

    def _image_part(self, data: bytes) -> dict:
        import base64

        return {
            "type": "image_url",
            "image_url": {
                "url": "data:image/png;base64,"
                + base64.b64encode(data).decode("ascii"),
            },
        }

    def test_images_captured_counts_new_copies(self, tmp_path):
        from app.application.evaluation_capture import (
            EvaluationCaptureService,
            EvaluationSamplingPolicy,
        )

        counters = EvaluationCaptureCounters()
        image_store = EvaluationImageStore(
            images_root=tmp_path / "images",
            fernet=Fernet(Fernet.generate_key()),
            counters=counters,
        )
        service = EvaluationCaptureService(
            policy=EvaluationSamplingPolicy(rate=1.0),
            queue_maxsize=10,
            image_store=image_store,
            counters=counters,
        )
        small = b"\x89PNG\r\n\x1a\n" + b"0" * 64
        service.capture_agent_run(
            subject_id="sess-1:abcd",
            session_id="sess-1",
            query="q",
            final_answer="a",
            finish_reason="stop",
            request_media=self._handover([
                self._image_part(small),
                self._image_part(small + b"1"),
            ]),
        )
        snapshot_values = counters.snapshot()
        assert snapshot_values["images_captured"] == 2
        assert snapshot_values["images_rejected_oversized"] == 0

    def test_images_rejected_oversized_counts_limit_rejections(self, tmp_path):
        from app.application.evaluation_capture import (
            EvaluationCaptureService,
            EvaluationSamplingPolicy,
        )

        counters = EvaluationCaptureCounters()
        image_store = EvaluationImageStore(
            images_root=tmp_path / "images",
            fernet=Fernet(Fernet.generate_key()),
            counters=counters,
        )
        service = EvaluationCaptureService(
            policy=EvaluationSamplingPolicy(rate=1.0),
            queue_maxsize=10,
            image_store=image_store,
            counters=counters,
        )
        # 单图字节上限 8MiB：9MiB 触发 per-image image_limit_exceeded
        #（冻结期合计预算 16MiB 内，能到达采集端逐级判定）
        oversized = b"\x89PNG\r\n\x1a\n" + b"0" * (9 * 1024 * 1024)
        service.capture_agent_run(
            subject_id="sess-1:abcd",
            session_id="sess-1",
            query="q",
            final_answer="a",
            finish_reason="stop",
            request_media=self._handover([self._image_part(oversized)]),
        )
        snapshot_values = counters.snapshot()
        assert snapshot_values["images_rejected_oversized"] == 1
        assert snapshot_values["images_captured"] == 0


# ---------------------------------------------------------------------------
# 可观测性补充（Phase 5 扫描修复）：引用解析/关联读取故障不静默
# ---------------------------------------------------------------------------


class _BrokenLinkReadStore(SQLiteEvaluationStore):
    """get_task_link 故障的 store 包装（关联读取故障可观测路径）。"""

    async def get_task_link(self, task_id):
        raise RuntimeError("link store down")


class _BrokenSnapshotEvidenceStore(LocalEvidenceStore):
    """load_snapshot 故障的证据 store 包装（引用解析故障可观测路径）。"""

    async def load_snapshot(self, snapshot_ref):
        raise RuntimeError("snapshot store down")


class TestDeletionObservability:
    async def test_task_link_read_failure_logged_and_reported(
        self, store, tmp_path, evidence_store, image_store, clock, caplog,
    ):
        """任务关联读取故障：warning + 删除报告 errors（task_subject_
        samples），裸 task_id 反查与关闭流程不阻断。"""
        broken_store = _BrokenLinkReadStore(str(tmp_path / "broken.db"))
        await broken_store.upsert_task_link({
            "task_id": "t-1",
            "service": "n-agent",
            "selected": True,
            "source": "cli",
            "origin_session_id": "s-1",
            "parent_run_id": "t-1",
            "status": "pending",
        })
        service = EvaluationDeletionService(
            store=broken_store,
            evidence_store=evidence_store,
            image_store=image_store,
            clock=clock,
        )
        with caplog.at_level(logging.WARNING):
            report = await service.handle_task_deleted("t-1")
        # 关闭流程不阻断：link 照常关闭（get_task_link 只作用于反查路径）
        assert report["task_links_closed"] == ["t-1"]
        entries = [
            e for e in report["errors"]
            if e.get("stage") == "task_subject_samples"
        ]
        assert len(entries) == 1
        assert entries[0]["task_id"] == "t-1"
        assert "link store down" in entries[0]["error"]
        assert any(
            "evaluation task link read failed during task deletion"
            in record.message
            for record in caplog.records
        )

    async def test_image_ref_resolve_failure_logged_and_reported(
        self, store, tmp_path, image_store, clock, caplog,
    ):
        """快照正文不可读：warning + 删除报告 errors
        （image_ref_resolve_failed）；副本保留（TTL sweep 兜底语义
        不变），快照清理不中断。"""
        built = await _register_image_sample(
            store, LocalEvidenceStore(tmp_path, store), image_store,
        )
        broken_evidence = _BrokenSnapshotEvidenceStore(tmp_path, store)
        service = EvaluationDeletionService(
            store=store,
            evidence_store=broken_evidence,
            image_store=image_store,
            clock=clock,
        )
        with caplog.at_level(logging.WARNING):
            report = await service.handle_session_deleted("s-1")
        entries = [
            e for e in report["errors"]
            if e.get("stage") == "image_ref_resolve_failed"
        ]
        assert len(entries) == 1
        assert entries[0]["sample_id"] == built["sample_id"]
        assert entries[0]["snapshot_ref"] == built["snapshot_ref"]
        assert any(
            "evaluation image reference resolve failed during deletion"
            in record.message
            for record in caplog.records
        )
        # TTL sweep 兜底语义不变：副本未被误删
        assert (tmp_path / "snapshots" / "images" / built["copy_id"]).exists()
