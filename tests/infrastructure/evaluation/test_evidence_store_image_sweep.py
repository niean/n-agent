# tests/infrastructure/evaluation/test_evidence_store_image_sweep.py
#
# plan T9 S1：证据 TTL sweep 扩展 images 目录（24h 强制清理）与
# 图片副本失效重放的 judge 细分码。
#
# 覆盖：
# - sweep 清理 >24h 过期副本、保留新鲜副本（报告 images_released）；
# - 销毁失败：计数 image_release_failed + 继续（不中断 sweep，其余副本
#   照常回收；sweep 整体故障也不影响快照回收）；
# - 未注入 image store 时 sweep 兼容（images_released == 0）；
# - 重放已失效副本（TTL 过期）-> skipped(evidence_missing, image_expired)。
from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

import pytest
from cryptography.fernet import Fernet

from app.application.evaluation_capture import EvaluationCaptureCounters
from app.application.evaluation_image_store import EvaluationImageStore
from app.infrastructure.evaluation.evidence_store import LocalEvidenceStore
from app.infrastructure.evaluation.store import SQLiteEvaluationStore

_UTC = timezone.utc
T0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=_UTC)


class MutableClock:
    def __init__(self, start: datetime = T0) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


def make_image_store(tmp_path: Path, clock=None, *, counters=None) -> (
    EvaluationImageStore
):
    return EvaluationImageStore(
        images_root=tmp_path / "snapshots" / "images",
        fernet=Fernet(Fernet.generate_key()),
        clock=clock,
        counters=counters,
    )


def make_evidence_store(store, tmp_path: Path, clock=None, *,
                        image_store=None) -> LocalEvidenceStore:
    return LocalEvidenceStore(
        tmp_path, store, clock=clock, image_store=image_store,
    )


# ---------------------------------------------------------------------------
# sweep 扩展 images 目录（TTL 24h）
# ---------------------------------------------------------------------------


class TestImageSweep:
    async def test_sweep_releases_expired_copies_keeps_fresh(
        self, tmp_path,
    ):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        clock = MutableClock()
        image_store = make_image_store(tmp_path, clock)
        expired_id, _ = image_store.save(
            "a" * 64, 0, b"\x89PNG\r\n\x1a\n" + b"expired-payload"
        )
        # 25h 后：过期副本到期；新鲜副本刚建立
        clock.advance(25 * 3600)
        fresh_id, _ = image_store.save(
            "b" * 64, 0, b"\x89PNG\r\n\x1a\n" + b"fresh-payload"
        )
        evidence_store = make_evidence_store(
            store, tmp_path, clock, image_store=image_store,
        )
        report = await evidence_store.sweep()

        assert report["images_released"] == 1
        assert report["image_sweep_failed"] == 0
        images_root = tmp_path / "snapshots" / "images"
        assert not (images_root / expired_id).exists()
        assert (images_root / fresh_id).exists()
        assert image_store.load(expired_id, "a" * 64) is None
        assert image_store.load(fresh_id, "b" * 64) is not None

    async def test_destruction_failure_counts_and_continues(
        self, tmp_path,
    ):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        clock = MutableClock()
        counters = EvaluationCaptureCounters()
        image_store = make_image_store(tmp_path, clock, counters=counters)
        stuck_id, _ = image_store.save(
            "a" * 64, 0, b"\x89PNG\r\n\x1a\n" + b"stuck-payload"
        )
        other_id, _ = image_store.save(
            "b" * 64, 0, b"\x89PNG\r\n\x1a\n" + b"other-payload"
        )
        clock.advance(25 * 3600)
        # 制造销毁失败：stuck 副本路径被同名目录占据（unlink 抛
        # IsADirectoryError，模拟文件系统层面的销毁故障）
        stuck_path = tmp_path / "snapshots" / "images" / stuck_id
        stuck_path.unlink()
        stuck_path.mkdir()
        evidence_store = make_evidence_store(
            store, tmp_path, clock, image_store=image_store,
        )
        # sweep 不抛错：销毁失败计数后继续回收其余副本
        report = await evidence_store.sweep()

        assert report["images_released"] == 1
        assert counters.snapshot()["image_release_failed"] == 1
        assert stuck_path.exists()
        assert not (tmp_path / "snapshots" / "images" / other_id).exists()
        # 失败副本留待下一轮重试（仍到期，再次 sweep 再次失败并计数）
        await evidence_store.sweep()
        assert counters.snapshot()["image_release_failed"] == 2

    async def test_sweep_without_image_store_is_backward_compatible(
        self, tmp_path,
    ):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        clock = MutableClock()
        image_store = make_image_store(tmp_path, clock)
        image_store.save("a" * 64, 0, b"\x89PNG\r\n\x1a\n" + b"payload")
        clock.advance(25 * 3600)
        # 未注入 image store：快照 sweep 照常工作，images 目录不动
        evidence_store = make_evidence_store(store, tmp_path, clock)
        report = await evidence_store.sweep()

        assert report["images_released"] == 0
        assert report["image_sweep_failed"] == 0
        assert (tmp_path / "snapshots" / "images").is_dir()

    async def test_snapshot_sweep_survives_image_sweep_failure(
        self, tmp_path,
    ):
        """image sweep 整体故障也不影响快照回收（失败进报告继续）。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        clock = MutableClock()

        class ExplodingImageStore:
            def sweep(self, now=None) -> int:
                raise OSError("images dir unavailable")

        image_store = make_image_store(tmp_path, clock)
        image_store.save("a" * 64, 0, b"\x89PNG\r\n\x1a\n" + b"payload")
        clock.advance(25 * 3600)
        evidence_store = make_evidence_store(
            store, tmp_path, clock,
            image_store=ExplodingImageStore(),
        )
        report = await evidence_store.sweep()

        assert report["image_sweep_failed"] == 1
        assert report["images_released"] == 0
        # 快照 sweep 未被中断（报告键集齐全）
        assert "orphan_deleted" in report
        assert "expired_purged" in report


# ---------------------------------------------------------------------------
# 重放已失效副本 -> evidence_missing(image_expired)
# ---------------------------------------------------------------------------


class TestExpiredCopyReplay:
    async def test_replay_expired_copy_skips_with_image_expired(
        self, tmp_path,
    ):
        from test_judge_vision import (
            _base_content,
            _chat_response,
            _gate,
            _make_image_store,
            _make_judge,
            _png_bytes,
            _save_copy,
            _snapshot,
            _vision_supply,
            _v4_definition,
            _VisionSupplyStub,
        )

        import httpx

        clock = MutableClock(datetime.now(timezone.utc))
        # 带可注入 clock 的 image store（TTL 判定随 clock 推进过期）
        from app.application.evaluation_image_store import (
            build_evaluation_image_store,
        )

        store = build_evaluation_image_store(
            configured_key=Fernet.generate_key().decode(),
            ledger_path=tmp_path / "evaluations.db",
            snapshots_root=tmp_path / "snapshots",
            clock=clock,
        )
        entry = _save_copy(store, "subject-a", 0, _png_bytes())
        # 25h 后副本过期
        clock.advance(25 * 3600)
        recorder: list[httpx.Request] = []
        judge = _make_judge(
            recorder,
            lambda request: _chat_response('{"value": 1, "reason": "r"}'),
            image_loader=store.load,
            image_status_loader=store.status_reason,
            vision_supply_resolver=_VisionSupplyStub(_vision_supply()),
            vision_authorized=_gate(None),
        )
        result = await judge.evaluate(
            _v4_definition(), _snapshot(_base_content(images=[entry])),
        )

        assert result["status"] == "skipped"
        assert result["skip_reason"] == "evidence_missing"
        assert result["detail_code"] == "image_expired"
        # 失效重放零网络调用（绝不外发已释放副本）
        assert recorder == []

    async def test_replay_released_copy_keeps_scope_mismatch(
        self, tmp_path,
    ):
        """已释放（非过期）副本重放保持既有 image_scope_mismatch 细分。"""
        from test_judge_vision import (
            _base_content,
            _chat_response,
            _gate,
            _make_image_store,
            _make_judge,
            _png_bytes,
            _save_copy,
            _snapshot,
            _vision_supply,
            _v4_definition,
            _VisionSupplyStub,
        )

        import httpx

        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-a", 0, _png_bytes())
        store.release(entry["ref"].split(":", 1)[1])
        recorder: list[httpx.Request] = []
        judge = _make_judge(
            recorder,
            lambda request: _chat_response('{"value": 1, "reason": "r"}'),
            image_loader=store.load,
            image_status_loader=store.status_reason,
            vision_supply_resolver=_VisionSupplyStub(_vision_supply()),
            vision_authorized=_gate(None),
        )
        result = await judge.evaluate(
            _v4_definition(), _snapshot(_base_content(images=[entry])),
        )

        assert result["status"] == "skipped"
        assert result["detail_code"] == "image_scope_mismatch"
        assert recorder == []




# ---------------------------------------------------------------------------
# 作业终态早期释放（T9/spec 92：成功/终止立即释放，不等 24h TTL）
# ---------------------------------------------------------------------------


class TestEarlyReleaseOnTerminalCommit:
    async def _run_vision_job(
        self, tmp_path, *, evaluator=None, image_store=None,
        **worker_overrides,
    ) -> tuple[Mapping[str, Any], str, Any]:
        """真实受控引用的 vision 作业（价格上界已知 + 预算充足）：
        返回 (结果行, copy_id, image store)。"""
        from decimal import Decimal
        from uuid import uuid4

        from test_judge_vision import (
            _FakeEvidenceStore,
            _make_image_store,
            _make_worker,
            _png_bytes,
            _RecordingEvaluator,
            _result_for_job,
            _save_copy,
            _v4_definition,
            _vision_job_content,
            _wait_terminal,
        )

        from app.application.evaluation_service import (
            DefinitionKey,
            EvaluationService,
            SubmitSampleRequest,
        )
        from app.domain.evaluation.models import (
            EvaluationTarget,
            EvidenceSnapshot,
        )

        store = image_store or _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-w", 0, _png_bytes())
        evidence = _FakeEvidenceStore()
        evaluator = evaluator or _RecordingEvaluator()
        ledger = SQLiteEvaluationStore(
            str(tmp_path / f"eval-{uuid4().hex}.db")
        )
        definition = _v4_definition()
        await EvaluationService(ledger, enabled=True).register_definition(
            definition
        )
        snapshot = EvidenceSnapshot(
            content=dict(_vision_job_content(images=[entry])),
            redaction_version="redaction.v1",
        )
        snapshot_ref = evidence.put(f"snapshots/{uuid4().hex}", snapshot)
        target = EvaluationTarget(
            service="n-agent",
            kind="agent_run",
            subject_id=f"subject-{uuid4().hex[:6]}",
            subject_revision="rev-1",
        )
        outcome = await EvaluationService(ledger, enabled=True).submit_sample(
            SubmitSampleRequest(
                producer_event_id=f"evt-{uuid4().hex[:12]}",
                service="n-agent",
                target=target,
                snapshot_ref=snapshot_ref,
                snapshot_hash=snapshot.content_sha256,
                definitions=(
                    DefinitionKey(definition.definition_id, definition.version),
                ),
                experiment_id=None,
                mode="execute",
            )
        )
        assert len(outcome.job_ids) == 1
        job_id = outcome.job_ids[0]
        worker_kwargs: dict[str, Any] = dict(
            claimant="test-worker",
            lease_seconds=30,
            heartbeat_interval_seconds=None,
            poll_interval_seconds=0.01,
            job_total_deadline_seconds=180.0,
            retry_backoff_seconds=0.0,
            daily_budget_usd=Decimal("100"),
            per_call_cost_estimate=Decimal("0.02"),
            vision_price_provider=lambda: Decimal("1.00"),
        )
        worker_kwargs.update(worker_overrides)
        worker = _make_worker(
            ledger, evaluator, evidence_store=evidence, **worker_kwargs
        )
        await worker.run_once()
        await _wait_terminal(ledger, job_id)
        result = await _result_for_job(ledger, job_id)
        return result, entry["ref"].split(":", 1)[1], store

    async def test_success_commit_releases_copies_immediately(
        self, tmp_path,
    ):
        from test_judge_vision import _make_image_store

        store = _make_image_store(tmp_path)
        result, copy_id, store = await self._run_vision_job(
            tmp_path,
            image_store=store,
            image_copy_releaser=store.release,
        )
        assert result["status"] == "value"
        # 立即释放：终态落库后副本文件已删（不等 24h TTL）
        assert not (tmp_path / "snapshots" / "images" / copy_id).exists()
        binding = hashlib.sha256(b"subject-w").hexdigest()
        assert store.load(copy_id, binding) is None

    async def test_skipped_result_releases_copies(self, tmp_path):
        from test_judge_vision import (
            _make_image_store,
            _RecordingEvaluator,
        )

        store = _make_image_store(tmp_path)
        evaluator = _RecordingEvaluator(raw={
            "status": "skipped",
            "skip_reason": "evidence_missing",
            "explanation": "denied",
            "detail_code": "policy_denied",
        })
        result, copy_id, store = await self._run_vision_job(
            tmp_path,
            evaluator=evaluator,
            image_store=store,
            image_copy_releaser=store.release,
        )
        # skipped 也是终止：副本立即释放
        assert result["status"] == "skipped"
        assert not (tmp_path / "snapshots" / "images" / copy_id).exists()

    async def test_release_failure_counts_and_keeps_job_semantics(
        self, tmp_path,
    ):
        counters = EvaluationCaptureCounters()

        def broken_release(copy_id: str) -> None:
            raise OSError("image store unavailable")

        result, copy_id, store = await self._run_vision_job(
            tmp_path,
            image_copy_releaser=broken_release,
            counters=counters,
        )
        # 失败计数且绝不影响已落库结果语义
        assert result["status"] == "value"
        assert counters.snapshot()["image_release_failed"] == 1
        assert (tmp_path / "snapshots" / "images" / copy_id).exists()

    async def test_post_release_replay_fails_closed(self, tmp_path):
        """早期释放后重放同一快照：judge 走副本失效原因投影 fail-closed
        （skipped(evidence_missing)），零网络外发。

        裁决：image_expired 细分码专指 TTL 到期（副本文件仍在但已过期，
        已由 TestExpiredCopyReplay 钉死）；早期释放（撤权/终态）删除文件，
        status_reason 投影为 missing -> 既有 image_scope_mismatch 收敛，
        同属 evidence_missing 家族，绝不放宽为可发送。"""
        import httpx

        from test_judge_vision import (
            _base_content,
            _chat_response,
            _gate,
            _make_image_store,
            _make_judge,
            _snapshot,
            _vision_supply,
            _v4_definition,
            _VisionSupplyStub,
        )

        store = _make_image_store(tmp_path)
        result, copy_id, store = await self._run_vision_job(
            tmp_path,
            image_store=store,
            image_copy_releaser=store.release,
        )
        assert result["status"] == "value"
        assert not (tmp_path / "snapshots" / "images" / copy_id).exists()
        # 用同一 images 块内容重放（job 重试/迟到的判定路径）
        replay_content = _base_content(images=[{
            "version": 1,
            "media_type": "image/png",
            "ordinal": 0,
            "digest": "0" * 64,
            "size": 0,
            "ref": f"eimage:{copy_id}",
        }])
        recorder: list[httpx.Request] = []
        judge = _make_judge(
            recorder,
            lambda request: _chat_response('{"value": 1, "reason": "r"}'),
            image_loader=store.load,
            image_status_loader=store.status_reason,
            vision_supply_resolver=_VisionSupplyStub(_vision_supply()),
            vision_authorized=_gate(None),
        )
        replay = await judge.evaluate(
            _v4_definition(), _snapshot(replay_content),
        )
        assert replay["status"] == "skipped"
        assert replay["skip_reason"] == "evidence_missing"
        assert recorder == []

    async def test_vision_judge_skip_counts_only_on_accepted_commit(
        self, tmp_path,
    ):
        """judge 侧 vision skip 计数只在提交被接受后发生（24 项质量复审
        #2）：提交被拒（租约丢失/删除冲突）不得计入 vision_skipped_*。
        常规路径钉死：accepted skip 计入细分码。"""
        counters = EvaluationCaptureCounters()
        from test_judge_vision import _make_image_store, _RecordingEvaluator

        store = _make_image_store(tmp_path)
        evaluator = _RecordingEvaluator(raw={
            "status": "skipped",
            "skip_reason": "evidence_missing",
            "explanation": "denied",
            "detail_code": "policy_denied",
        })
        result, copy_id, store = await self._run_vision_job(
            tmp_path,
            evaluator=evaluator,
            image_store=store,
            image_copy_releaser=store.release,
            counters=counters,
        )
        assert result["status"] == "skipped"
        assert counters.snapshot()["vision_skipped_policy_denied"] == 1

    async def test_text_sibling_commit_keeps_copies_for_pending_vision_job(
        self, tmp_path,
    ):
        """同一样本 vision + 纯文本兄弟作业共享同一快照（24 项质量复审
        #1 门 a）：纯文本兄弟先终态提交绝不释放 vision 兄弟仍需的副本；
        vision 作业终态提交才释放。不变式：绝不释放同一样本 pending/
        claimed 兄弟作业可能仍需要的副本（text 不消费 images 块）。"""
        import sqlite3
        from decimal import Decimal
        from uuid import uuid4

        from test_judge_vision import (
            _FakeEvidenceStore,
            _make_image_store,
            _make_worker,
            _png_bytes,
            _RecordingEvaluator,
            _save_copy,
            _v3_definition,
            _v4_definition,
            _vision_job_content,
            _wait_terminal,
        )

        from app.application.evaluation_service import (
            DefinitionKey,
            EvaluationService,
            SubmitSampleRequest,
        )
        from app.domain.evaluation.models import (
            EvaluationTarget,
            EvidenceSnapshot,
        )

        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-sib", 0, _png_bytes())
        copy_id = entry["ref"].split(":", 1)[1]
        binding = hashlib.sha256(b"subject-sib").hexdigest()
        evidence = _FakeEvidenceStore()
        db_path = str(tmp_path / f"eval-{uuid4().hex}.db")
        ledger = SQLiteEvaluationStore(db_path)
        v4 = _v4_definition()
        v3 = _v3_definition()  # 纯文本定义（无 vision_policy）
        service = EvaluationService(ledger, enabled=True)
        await service.register_definition(v4)
        await service.register_definition(v3)
        snapshot = EvidenceSnapshot(
            content=dict(_vision_job_content(images=[entry])),
            redaction_version="redaction.v1",
        )
        snapshot_ref = evidence.put(f"snapshots/{uuid4().hex}", snapshot)
        target = EvaluationTarget(
            service="n-agent",
            kind="agent_run",
            subject_id="subject-sib",
            subject_revision="rev-1",
        )
        outcome = await service.submit_sample(
            SubmitSampleRequest(
                producer_event_id=f"evt-{uuid4().hex[:12]}",
                service="n-agent",
                target=target,
                snapshot_ref=snapshot_ref,
                snapshot_hash=snapshot.content_sha256,
                definitions=(
                    DefinitionKey(v3.definition_id, v3.version),
                    DefinitionKey(v4.definition_id, v4.version),
                ),
                experiment_id=None,
                mode="execute",
            )
        )
        assert len(outcome.job_ids) == 2
        # 两个作业 created_at 相同，claim 次序按 (created_at, job_id)
        # 而 job_id 是随机 uuid——直接钉死 text 作业更早，保证先领取
        conn = sqlite3.connect(db_path)
        with conn:
            conn.execute(
                "UPDATE evaluation_jobs SET created_at = "
                "'2020-01-01T00:00:00+00:00' WHERE definition_version = ?",
                (v3.version,),
            )
        conn.close()

        worker = _make_worker(
            ledger,
            _RecordingEvaluator(),
            evidence_store=evidence,
            claimant="test-worker",
            lease_seconds=30,
            heartbeat_interval_seconds=None,
            poll_interval_seconds=0.01,
            job_total_deadline_seconds=180.0,
            retry_backoff_seconds=0.0,
            daily_budget_usd=Decimal("100"),
            per_call_cost_estimate=Decimal("0.02"),
            vision_price_provider=lambda: Decimal("1.00"),
            image_copy_releaser=store.release,
        )
        jobs = {
            (await ledger.get_job(jid))["definition_version"]: (
                await ledger.get_job(jid)
            )
            for jid in outcome.job_ids
        }
        text_job_id = jobs[v3.version]["job_id"]
        vision_job_id = jobs[v4.version]["job_id"]

        # 第一轮：text 作业先领取并终态提交
        await worker.run_once()
        await _wait_terminal(ledger, text_job_id)
        assert (
            await ledger.get_job(text_job_id)
        )["status"] == "succeeded"
        # vision 兄弟作业仍 queued，且副本完好（绝不饿死兄弟）
        vision_before = await ledger.get_job(vision_job_id)
        assert vision_before["status"] == "queued"
        assert (tmp_path / "snapshots" / "images" / copy_id).exists()
        assert store.load(copy_id, binding) is not None

        # 第二轮：vision 作业终态提交后才释放副本
        await worker.run_once()
        await _wait_terminal(ledger, vision_job_id)
        assert (
            await ledger.get_job(vision_job_id)
        )["status"] == "succeeded"
        assert not (
            tmp_path / "snapshots" / "images" / copy_id
        ).exists()


# ---------------------------------------------------------------------------
# sweep 外来条目：绝不删除、绝不计入 released（只计实际删除）
# ---------------------------------------------------------------------------


class TestSweepForeignEntries:
    async def test_foreign_entries_not_deleted_nor_counted(self, tmp_path):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        clock = MutableClock()
        image_store = make_image_store(tmp_path, clock)
        expired_id, _ = image_store.save(
            "a" * 64, 0, b"\x89PNG\r\n\x1a\n" + b"expired-payload"
        )
        images_root = tmp_path / "snapshots" / "images"
        (images_root / "notes.txt").write_text("foreign file")
        (images_root / "junkdir").mkdir()
        clock.advance(25 * 3600)
        evidence_store = make_evidence_store(
            store, tmp_path, clock, image_store=image_store,
        )
        report = await evidence_store.sweep()

        # 只计实际删除：过期副本 1；外来文件/目录既不删也不计
        assert report["images_released"] == 1
        assert not (images_root / expired_id).exists()
        assert (images_root / "notes.txt").exists()
        assert (images_root / "junkdir").is_dir()
