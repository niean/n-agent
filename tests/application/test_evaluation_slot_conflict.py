# tests/application/test_evaluation_slot_conflict.py
"""幂等判等与冲突槽位授权重跑（plan T5，spec 1 第二条）。

S1 用例（plan T5 S1 (a)-(f)）：
- (a) 同槽位语义字段全等（状态、类型化值、定义版本、来源资格、证据
  引用）但传输标识/投递时间不同 -> 幂等不报冲突；
- (b) 任一语义字段不同 -> 冲突 -> infrastructure_error 收敛（AC13）；
- (c) 并发两个授权请求绑定同一预期旧修订 -> 条件更新仅一个胜者、额度
  扣一次（AC27 首句）；
- (d) 过期授权（旧修订已非 current）拒绝且不扣额度；
- (e) 重跑超上限（初值 2）-> 单列原因 slot_rerun_exhausted 不可放行；
- (f) 新修订未完成按缺失、旧修订迟到不恢复 current。
"""
from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.application.evaluation_experiment import freeze_manifest_v2
from app.application.evaluation_gate import (
    EvaluationGate,
    GateEvaluationRequest,
    GateSlotState,
    collect_gate_data,
    gate_policy_from_content,
    slot_content_digest,
)
from app.application.evaluation_service import EvaluationService
from app.domain.evaluation.errors import (
    EvaluationConflictError,
    EvaluationNotFoundError,
)
from app.domain.evaluation.gate_contract import (
    DEFAULT_SLOT_RERUN_LIMIT,
    GateCase,
)
from app.domain.evaluation.models import EvaluationValidationError
from app.infrastructure.evaluation.store import (
    SCHEMA_VERSION,
    SQLiteEvaluationStore,
)

METRIC = "agent.task_success"


# ---------------------------------------------------------------------------
# 测试材料
# ---------------------------------------------------------------------------


def _v2_freeze(cases, *, replicates=(0,)):
    """cases: [(case_id, slice, (metrics...)), ...] -> (manifest_json, digest)。

    与 execute/replay 生产路径同一冻结入口（freeze_manifest_v2）。"""
    cases_spec = [
        GateCase(id=cid, slice=slc, applicable_metrics=tuple(mets))
        for cid, slc, mets in cases
    ]
    item_triples = [
        (f"{cid}#r{replicate}", cid, replicate)
        for cid, _slc, _mets in cases
        for replicate in replicates
    ]
    return freeze_manifest_v2(
        dataset_id="ds-1",
        dataset_version="v1",
        dataset_hash="a" * 64,
        target_kind="experiment_item",
        selected_cases=cases_spec,
        item_triples=item_triples,
        replicates=tuple(replicates),
        known_metrics=sorted({m for _c, _s, mets in cases for m in mets}),
        policy={"mode": "execute"},
    )


def _experiment_row(manifest_json, manifest_digest):
    return {
        "experiment_id": "exp-1",
        "dataset_hash": "a" * 64,
        "evaluator_set_hash": "e" * 64,
        "target_config_hash": "t" * 64,
        "manifest_json": manifest_json,
        "manifest_digest": manifest_digest,
    }


def _result_row(
    row_id,
    job_id,
    metric,
    *,
    status="value",
    value=None,
    provenance="automatic",
    definition_version="v1",
    evidence_hash="",
):
    return {
        "result_id": row_id,
        "job_id": job_id,
        "metric_name": metric,
        "status": status,
        "typed_value": value,
        "passed": None,
        "provenance": provenance,
        "definition_version": definition_version,
        "evidence_hash": evidence_hash,
    }


def _definition_row(metric, output_type):
    return {
        "definition_id": metric,
        "version": "v1",
        "metric_name": metric,
        "output_type": output_type,
        "definition": {
            "output_type": output_type,
            "judge_model": "judge-model",
            "judge_params": {},
        },
    }


def _policy_content(**overrides) -> dict:
    content = {
        "schema_version": "1",
        "policy_version": "slot-v1",
        "required_metrics": {METRIC: 0.9},
        "coverage_metrics": [METRIC],
        "safety_slices": [],
        "key_slices": [],
        "non_inferiority_margin": -0.02,
        "min_cases": 1,
        "min_paired_cases": 1,
        "min_key_slice_cases": 1,
        "bootstrap_replicates": 50,
        "bootstrap_seed": 20261112,
    }
    content.update(overrides)
    return content


def _row_chain(
    experiment_id,
    case_id,
    replicate,
    metric,
    *,
    row_id=None,
    **row_kwargs,
):
    """一行结果 + 对应 job/sample 三件套（producer_event_id 与 T2 统一
    前缀形态一致）；row_id 缺省按槽位坐标派生，多投递场景显式传入不同
    row_id 模拟不同传输标识。"""
    item_id = f"{case_id}#r{replicate}"
    row_id = row_id or f"{case_id}-{replicate}"
    job_id = f"job-{row_id}"
    sample_id = f"sample-{row_id}"
    row = _result_row(row_id, job_id, metric, **row_kwargs)
    jobs = {job_id: {
        "sample_id": sample_id,
        "definition_id": metric,
        "definition_version": "v1",
    }}
    samples = {sample_id: {
        "producer_event_id": f"experiment:{experiment_id}:{item_id}:root",
    }}
    return row, jobs, samples


def _slot_state_row(
    experiment_id, case_id, replicate, metric, *, revision=0, rerun_count=0,
    last_auth_request_id=None, current_result_ref=None,
):
    return {
        "experiment_id": experiment_id,
        "case_id": case_id,
        "replicate": replicate,
        "metric": metric,
        "revision": revision,
        "rerun_count": rerun_count,
        "last_auth_request_id": last_auth_request_id,
        "current_result_ref": current_result_ref,
    }


class FakeLedger:
    """compare 账本 fake：结果行分页 + job/sample/experiment/definition
    读取 + 槽位状态读取（GateSampleLedger + T5 槽位端口形状）。"""

    def __init__(
        self,
        *,
        experiment_row,
        rows=(),
        jobs=None,
        samples=None,
        definitions=None,
        slot_states=(),
    ):
        self.experiment_row = experiment_row
        self._rows = list(rows)
        self._jobs = dict(jobs or {})
        self._samples = dict(samples or {})
        self._definitions = dict(definitions or {})
        self._slot_states = list(slot_states)

    async def query_results_page(self, **kwargs):
        return list(self._rows), None

    async def get_job(self, job_id):
        return self._jobs.get(job_id, {})

    async def load_sample(self, sample_id):
        return self._samples.get(sample_id, {})

    async def get_experiment(self, experiment_id):
        return dict(self.experiment_row)

    async def get_definition(self, definition_id, version):
        return self._definitions[(definition_id, version)]

    async def list_gate_slot_states(self, experiment_id):
        return list(self._slot_states)


# ---------------------------------------------------------------------------
# slot_content_digest：语义字段判等摘要
# ---------------------------------------------------------------------------


class TestSlotContentDigest:
    def test_transport_identity_and_delivery_time_ignored(self):
        """(a) 前提：传输标识（result_id/job_id）与投递时间不参与判等。"""
        base = {
            "result_id": "r-1",
            "job_id": "job-1",
            "created_at": "2026-12-21T00:00:00+00:00",
            "evaluated_at": "2026-12-21T00:00:01+00:00",
            "status": "value",
            "typed_value": True,
            "definition_version": "v1",
            "provenance": "automatic",
            "evidence_hash": "e" * 64,
        }
        redelivered = {
            "result_id": "r-2",
            "job_id": "job-2",
            "created_at": "2026-12-22T12:00:00+00:00",
            "evaluated_at": "2026-12-22T12:00:01+00:00",
            "status": "value",
            "typed_value": True,
            "definition_version": "v1",
            "provenance": "automatic",
            "evidence_hash": "e" * 64,
        }
        assert slot_content_digest(base) == slot_content_digest(redelivered)

    @pytest.mark.parametrize(
        "field, changed",
        [
            ("status", "skipped"),
            ("typed_value", False),
            ("definition_version", "v2"),
            ("provenance", "calibration"),
            ("evidence_hash", "f" * 64),
        ],
    )
    def test_any_semantic_field_change_changes_digest(self, field, changed):
        """(b) 前提：任一语义字段（状态、类型化值、定义版本、来源资格、
        证据引用）不同即摘要不同。"""
        base = {
            "status": "value",
            "typed_value": True,
            "definition_version": "v1",
            "provenance": "automatic",
            "evidence_hash": "e" * 64,
        }
        divergent = dict(base)
        divergent[field] = changed
        assert slot_content_digest(base) != slot_content_digest(divergent)

    def test_digest_stable_across_key_order(self):
        first = slot_content_digest({
            "status": "value",
            "typed_value": 0.9,
            "definition_version": "v1",
            "provenance": "automatic",
            "evidence_hash": "",
        })
        second = slot_content_digest({
            "evidence_hash": "",
            "provenance": "automatic",
            "definition_version": "v1",
            "typed_value": 0.9,
            "status": "value",
        })
        assert first == second

    def test_metric_version_alias_matches_definition_version(self):
        """投递侧（worker 结果行）用 metric_version、账本侧用
        definition_version：同一键语义，摘要必须一致。"""
        worker = {
            "status": "value",
            "typed_value": 0.9,
            "metric_version": "v4",
            "provenance": "automatic",
            "evidence_hash": "e" * 64,
        }
        ledger = {
            "status": "value",
            "typed_value": 0.9,
            "definition_version": "v4",
            "provenance": "automatic",
            "evidence_hash": "e" * 64,
        }
        assert slot_content_digest(worker) == slot_content_digest(ledger)


# ---------------------------------------------------------------------------
# store：槽位状态表与落账侧幂等/冲突/授权
# ---------------------------------------------------------------------------


def _digest_for(**overrides) -> str:
    base = {
        "status": "value",
        "typed_value": True,
        "definition_version": "v1",
        "provenance": "automatic",
        "evidence_hash": "e" * 64,
    }
    base.update(overrides)
    return slot_content_digest(base)


class TestSlotStateStore:
    async def test_record_first_result_and_idempotent_redelivery(self, tmp_path):
        """(a) 同槽位同摘要重复投递只生效一次，不报冲突；传输标识
        （result_ref）不同也不改写既有 current。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        digest = _digest_for()
        first = await store.record_slot_result(
            "exp-1", "c000", 0, METRIC, digest, "result-1"
        )
        assert first["state"] == "recorded"
        assert first["revision"] == 0

        again = await store.record_slot_result(
            "exp-1", "c000", 0, METRIC, digest, "result-2"
        )
        assert again["state"] == "idempotent"
        assert again["idempotent"] is True

        state = await store.get_gate_slot_state("exp-1", "c000", 0, METRIC)
        # 同摘要只生效一次：保留首个 current_result_ref
        assert state["current_result_ref"] == "result-1"
        assert state["revision"] == 0
        assert state["rerun_count"] == 0

    async def test_divergent_content_conflicts_and_state_unchanged(
        self, tmp_path
    ):
        """(b) 任一语义字段不同 -> 冲突拒绝落账，槽位状态保持不变。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await store.record_slot_result(
            "exp-1", "c000", 0, METRIC, _digest_for(), "result-1"
        )
        with pytest.raises(EvaluationConflictError, match="槽位内容冲突"):
            await store.record_slot_result(
                "exp-1", "c000", 0, METRIC, _digest_for(typed_value=False),
                "result-2",
            )
        state = await store.get_gate_slot_state("exp-1", "c000", 0, METRIC)
        assert state["current_result_ref"] == "result-1"
        assert state["revision"] == 0

    async def test_authorize_cas_concurrent_single_winner(self, tmp_path):
        """(c) 并发两个授权请求绑定同一预期旧修订：条件更新仅一个胜者、
        额度扣一次（AC27 首句）。断言最终状态而非时序。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await store.record_slot_result(
            "exp-1", "c000", 0, METRIC, _digest_for(), "result-1"
        )

        def _authorize(auth_request_id):
            async def run():
                return await store.authorize_slot_rerun(
                    "exp-1", "c000", 0, METRIC, 0, auth_request_id,
                    rerun_limit=DEFAULT_SLOT_RERUN_LIMIT,
                )

            return asyncio.run(run())

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(_authorize, "auth-a"),
                pool.submit(_authorize, "auth-b"),
            ]
            outcomes = []
            for future in futures:
                try:
                    outcomes.append(("ok", future.result()))
                except EvaluationConflictError as exc:
                    outcomes.append(("conflict", exc))

        winners = [entry for entry in outcomes if entry[0] == "ok"]
        losers = [entry for entry in outcomes if entry[0] == "conflict"]
        assert len(winners) == 1
        assert len(losers) == 1

        state = await store.get_gate_slot_state("exp-1", "c000", 0, METRIC)
        # 额度扣一次：并发竞争只递增一次
        assert state["revision"] == 1
        assert state["rerun_count"] == 1
        assert state["last_auth_request_id"] == winners[0][1]["auth_request_id"]
        # 授权后 current 清空：新修订未落前槽位无权威结果
        assert state["current_result_ref"] is None

    async def test_authorize_idempotent_same_request_consumes_once(
        self, tmp_path
    ):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await store.record_slot_result(
            "exp-1", "c000", 0, METRIC, _digest_for(), "result-1"
        )
        first = await store.authorize_slot_rerun(
            "exp-1", "c000", 0, METRIC, 0, "auth-1", rerun_limit=2
        )
        assert first["authorized"] is True
        assert first["idempotent"] is False

        # 同一 auth_request_id 重试：幂等返回首次结果，额度不再消耗
        again = await store.authorize_slot_rerun(
            "exp-1", "c000", 0, METRIC, 0, "auth-1", rerun_limit=2
        )
        assert again["idempotent"] is True
        assert again["revision"] == first["revision"]
        assert again["rerun_count"] == first["rerun_count"]

        state = await store.get_gate_slot_state("exp-1", "c000", 0, METRIC)
        assert state["revision"] == 1
        assert state["rerun_count"] == 1

    async def test_authorize_expired_rejected_without_quota(self, tmp_path):
        """(d) 过期授权（旧修订已非 current）拒绝且不扣额度。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await store.record_slot_result(
            "exp-1", "c000", 0, METRIC, _digest_for(), "result-1"
        )
        await store.authorize_slot_rerun(
            "exp-1", "c000", 0, METRIC, 0, "auth-1", rerun_limit=2
        )
        with pytest.raises(EvaluationConflictError, match="过期"):
            await store.authorize_slot_rerun(
                "exp-1", "c000", 0, METRIC, 0, "auth-2", rerun_limit=2
            )
        state = await store.get_gate_slot_state("exp-1", "c000", 0, METRIC)
        assert state["revision"] == 1
        assert state["rerun_count"] == 1
        assert state["last_auth_request_id"] == "auth-1"

    async def test_authorize_over_limit_rejected(self, tmp_path):
        """(e) 重跑超上限（初值 2）拒绝，额度不再消耗，原因单列。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await store.record_slot_result(
            "exp-1", "c000", 0, METRIC, _digest_for(), "result-1"
        )
        first = await store.authorize_slot_rerun(
            "exp-1", "c000", 0, METRIC, 0, "auth-1", rerun_limit=2
        )
        second = await store.authorize_slot_rerun(
            "exp-1", "c000", 0, METRIC, first["revision"], "auth-2",
            rerun_limit=2,
        )
        assert second["rerun_count"] == 2
        with pytest.raises(
            EvaluationConflictError, match="slot_rerun_exhausted"
        ):
            await store.authorize_slot_rerun(
                "exp-1", "c000", 0, METRIC, second["revision"], "auth-3",
                rerun_limit=2,
            )
        state = await store.get_gate_slot_state("exp-1", "c000", 0, METRIC)
        assert state["rerun_count"] == 2
        assert state["last_auth_request_id"] == "auth-2"

    async def test_rerun_pending_ignores_late_old_revision_delivery(
        self, tmp_path
    ):
        """(f) 授权后新修订未落：旧修订（无授权上下文）迟到投递不得
        恢复 current，槽位保持无权威结果。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        old_digest = _digest_for()
        await store.record_slot_result(
            "exp-1", "c000", 0, METRIC, old_digest, "result-old"
        )
        await store.authorize_slot_rerun(
            "exp-1", "c000", 0, METRIC, 0, "auth-1", rerun_limit=2
        )
        # 旧修订迟到重投（同内容同摘要、无授权上下文）：不得恢复 current
        ignored = await store.record_slot_result(
            "exp-1", "c000", 0, METRIC, old_digest, "result-old-late"
        )
        assert ignored["state"] == "superseded_ignored"
        state = await store.get_gate_slot_state("exp-1", "c000", 0, METRIC)
        assert state["current_result_ref"] is None

        # 授权上下文匹配的新修订投递才成为新 current
        new_digest = _digest_for(typed_value=False)
        recorded = await store.record_slot_result(
            "exp-1", "c000", 0, METRIC, new_digest, "result-new",
            auth_request_id="auth-1",
        )
        assert recorded["state"] == "recorded"
        state = await store.get_gate_slot_state("exp-1", "c000", 0, METRIC)
        assert state["current_result_ref"] == "result-new"
        assert state["content_digest"] == new_digest
        assert state["revision"] == 1

        # 新 current 落定后再来的异内容投递（无授权）仍判冲突
        with pytest.raises(EvaluationConflictError, match="槽位内容冲突"):
            await store.record_slot_result(
                "exp-1", "c000", 0, METRIC, old_digest, "result-rogue"
            )

    async def test_schema_v12_migration_preserves_history(self, tmp_path):
        """schema v12 增量迁移（沿用 v11 模式）：v11 旧库升 v12 保留历史、
        槽位状态表补建、不重置账本。"""
        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(str(db_path))
        await store.save_experiment({
            "experiment_id": "exp-legacy",
            "dataset_id": "ds-1",
            "dataset_version": "v1",
            "dataset_hash": "a" * 64,
            "target_config_hash": "t" * 64,
            "evaluator_set_hash": "e" * 64,
            "manifest_json": "",
            "manifest_digest": "",
            "mode": "execute",
            "status": "created",
        })
        # 降级为 v11 形态：去掉 v12 增量（槽位状态表）、回退 user_version、
        # 清除 v12 迁移标记
        with __import__("sqlite3").connect(str(db_path)) as conn:
            conn.execute("DROP TABLE evaluation_gate_slot_state")
            conn.execute("DROP INDEX IF EXISTS idx_gate_slot_state_experiment")
            conn.execute(
                "DELETE FROM evaluation_schema_migrations WHERE version = ?",
                (SCHEMA_VERSION,),
            )
            conn.execute("PRAGMA user_version = 11")
            conn.commit()

        reopened = SQLiteEvaluationStore(str(db_path))
        assert SCHEMA_VERSION == 16
        assert reopened.SCHEMA_VERSION == 16
        with __import__("sqlite3").connect(str(db_path)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            columns = {
                row[1]
                for row in conn.execute(
                    "PRAGMA table_info(evaluation_gate_slot_state)"
                ).fetchall()
            }
            experiment = conn.execute(
                "SELECT experiment_id FROM evaluation_experiments "
                "WHERE experiment_id = 'exp-legacy'"
            ).fetchone()
        assert version == 16
        assert {
            "experiment_id", "case_id", "replicate", "metric",
            "revision", "rerun_count", "last_auth_request_id",
            "current_result_ref", "content_digest", "updated_at",
        } <= columns
        # 历史保留：实验行未被重置
        assert experiment is not None


class TestAuthorizeSlotRerunService:
    def _service(self, store, **overrides) -> EvaluationService:
        return EvaluationService(store, enabled=True, **overrides)

    async def _seed_slot(self, store):
        sample = await store.save_sample({
            "service": "n-agent", "producer_event_id": "experiment:exp-1:c000#r0:root",
            "snapshot_ref": "snapshots/source.json",
        })
        job = await store.save_job({
            "sample_id": sample, "definition_id": METRIC, "definition_version": "v1",
            "experiment_id": "exp-1", "status": "succeeded",
        })
        await store.save_result({
            "result_id": "result-1", "job_id": job, "metric_name": METRIC,
            "metric_version": "v1", "provenance": "automatic", "status": "value",
            "typed_value": True,
        })
        await store.record_slot_result(
            "exp-1", "c000", 0, METRIC, _digest_for(), "result-1"
        )

    async def test_authorize_delegates_with_policy_limit(self, tmp_path):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await self._seed_slot(store)
        service = self._service(store, slot_rerun_limit=2)
        result = await service.authorize_slot_rerun(
            "exp-1", "c000", 0, METRIC, 0, "auth-1"
        )
        assert result["authorized"] is True
        assert result["revision"] == 1
        assert result["rerun_count"] == 1
        # current 已清空：新修订未落
        assert result["current_result_ref"] is None

    async def test_authorize_idempotent_by_request_id(self, tmp_path):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await self._seed_slot(store)
        service = self._service(store)
        first = await service.authorize_slot_rerun(
            "exp-1", "c000", 0, METRIC, 0, "auth-1"
        )
        again = await service.authorize_slot_rerun(
            "exp-1", "c000", 0, METRIC, 0, "auth-1"
        )
        assert again["idempotent"] is True
        assert again["revision"] == first["revision"]
        assert again["rerun_count"] == first["rerun_count"]

    async def test_authorize_over_limit_single_reason(self, tmp_path):
        """(e) 服务入口：重跑超上限拒绝且错误携带单列原因码。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await self._seed_slot(store)
        service = self._service(store, slot_rerun_limit=2)
        first = await service.authorize_slot_rerun(
            "exp-1", "c000", 0, METRIC, 0, "auth-1"
        )
        await store.record_slot_result(
            "exp-1", "c000", 0, METRIC, _digest_for(), "result-1", auth_request_id="auth-1")
        second = await service.authorize_slot_rerun(
            "exp-1", "c000", 0, METRIC, first["revision"], "auth-2"
        )
        with pytest.raises(
            EvaluationConflictError, match="slot_rerun_exhausted"
        ):
            await service.authorize_slot_rerun(
                "exp-1", "c000", 0, METRIC, second["revision"], "auth-3"
            )

    async def test_authorize_expired_rejected_no_quota(self, tmp_path):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await self._seed_slot(store)
        service = self._service(store)
        await service.authorize_slot_rerun(
            "exp-1", "c000", 0, METRIC, 0, "auth-1"
        )
        with pytest.raises(EvaluationConflictError, match="过期"):
            await service.authorize_slot_rerun(
                "exp-1", "c000", 0, METRIC, 0, "auth-2"
            )
        state = await store.get_gate_slot_state("exp-1", "c000", 0, METRIC)
        assert state["rerun_count"] == 1

    async def test_authorize_missing_slot_not_found(self, tmp_path):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        service = self._service(store)
        with pytest.raises(EvaluationNotFoundError):
            await service.authorize_slot_rerun(
                "exp-1", "c000", 0, METRIC, 0, "auth-1"
            )

    async def test_authorize_rejects_invalid_input(self, tmp_path):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await self._seed_slot(store)
        service = self._service(store)
        with pytest.raises(EvaluationValidationError):
            await service.authorize_slot_rerun(
                "", "c000", 0, METRIC, 0, "auth-1"
            )
        with pytest.raises(EvaluationValidationError):
            await service.authorize_slot_rerun(
                "exp-1", "c000", True, METRIC, 0, "auth-1"
            )
        with pytest.raises(EvaluationValidationError):
            await service.authorize_slot_rerun(
                "exp-1", "c000", 0, METRIC, "0", "auth-1"
            )
        with pytest.raises(EvaluationValidationError):
            await service.authorize_slot_rerun(
                "exp-1", "c000", 0, METRIC, 0, ""
            )

    async def test_rerun_delivery_cross_slot_rejected_and_rolled_back(self, tmp_path):
        """授权重跑投递跨槽位拒绝：rerun 作业结果按授权槽位校验（同源
        约束），坐标漂移（改投 replicate=1 槽位）整体回滚——结果不落库、
        作业未终结、槽位保持授权清空态，不被跨槽位投递污染。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await self._seed_slot(store)
        service = self._service(store)
        auth = await service.authorize_slot_rerun(
            "exp-1", "c000", 0, METRIC, 0, "auth-1"
        )
        job = await store.claim_next_job("worker-1")
        assert job and job["job_id"] == auth["job_id"]
        # 伪造跨槽位投递：同一 rerun 作业改投 replicate=1 槽位
        with __import__("sqlite3").connect(str(tmp_path / "evaluations.db")) as conn:
            conn.execute(
                "UPDATE evaluation_jobs SET replicate = 1 WHERE job_id = ?",
                (job["job_id"],),
            )
        with pytest.raises(
            EvaluationConflictError, match="重跑作业与授权槽位不匹配"
        ):
            await store.commit_result_with_deliveries(
                {
                    "result_id": "result-x", "job_id": job["job_id"],
                    "metric_name": METRIC, "metric_version": "v1",
                    "provenance": "automatic", "status": "value",
                    "typed_value": True,
                },
                lease_token=job["lease_token"],
                job_terminal_status="succeeded",
            )
        # 回滚完整性：无结果落库、作业未被终结、槽位保持授权清空态
        with pytest.raises(EvaluationNotFoundError):
            await store.load_result("result-x")
        with __import__("sqlite3").connect(str(tmp_path / "evaluations.db")) as conn:
            status = conn.execute(
                "SELECT status FROM evaluation_jobs WHERE job_id = ?",
                (job["job_id"],),
            ).fetchone()[0]
        assert status != "succeeded"
        state = await store.get_gate_slot_state("exp-1", "c000", 0, METRIC)
        assert state["revision"] == 1
        assert state["rerun_count"] == 1
        assert state["current_result_ref"] is None

    async def test_authorize_rerun_snapshot_invalidated_rolls_back(self, tmp_path):
        """快照失效事务回滚：槽位源样本快照失效（snapshot_ref 清空）时，
        授权重跑在入队前拒绝且整个授权事务回滚——修订号/重跑额度/槽位
        current 保持授权前状态，无 rerun 作业残留。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await self._seed_slot(store)
        service = self._service(store)
        with __import__("sqlite3").connect(str(tmp_path / "evaluations.db")) as conn:
            conn.execute("UPDATE evaluation_samples SET snapshot_ref = ''")
        with pytest.raises(EvaluationConflictError, match="快照已失效"):
            await service.authorize_slot_rerun(
                "exp-1", "c000", 0, METRIC, 0, "auth-1"
            )
        state = await store.get_gate_slot_state("exp-1", "c000", 0, METRIC)
        assert state["revision"] == 0
        assert state["rerun_count"] == 0
        assert state["current_result_ref"] == "result-1"
        assert state["last_auth_request_id"] is None
        with __import__("sqlite3").connect(str(tmp_path / "evaluations.db")) as conn:
            jobs = conn.execute(
                "SELECT COUNT(*) FROM evaluation_jobs "
                "WHERE idempotency_key LIKE 'slot-rerun:%'"
            ).fetchone()[0]
        assert jobs == 0


# ---------------------------------------------------------------------------
# gate 装配：槽位冲突 infrastructure_error 收敛与重跑超限单列原因
# ---------------------------------------------------------------------------


def _gate_conclusion(data):
    policy = gate_policy_from_content(_policy_content())
    return EvaluationGate().evaluate(
        GateEvaluationRequest(candidate=data, policy=policy)
    )


class TestSlotConflictAssembly:
    async def test_equal_semantics_duplicate_delivery_is_idempotent(self):
        """(a) 同槽位语义字段全等、传输标识不同的两行 -> 幂等：不报冲突、
        槽位只计一次。"""
        manifest_json, manifest_digest = _v2_freeze([("c000", "", (METRIC,))])
        row1, jobs1, samples1 = _row_chain(
            "exp-1", "c000", 0, METRIC, row_id="row-a",
            value=True, evidence_hash="e" * 64,
        )
        row2, jobs2, samples2 = _row_chain(
            "exp-1", "c000", 0, METRIC, row_id="row-b",
            value=True, evidence_hash="e" * 64,
        )
        ledger = FakeLedger(
            experiment_row=_experiment_row(manifest_json, manifest_digest),
            rows=[row1, row2],
            jobs={**jobs1, **jobs2},
            samples={**samples1, **samples2},
            definitions={(METRIC, "v1"): _definition_row(METRIC, "boolean")},
        )
        data = await collect_gate_data(ledger, "exp-1")
        # 幂等：同槽位只保留一个有效评分
        scores = data.scores[("c000", METRIC)]
        assert len(scores) == 1
        assert scores[0].replicate == 0

        conclusion = await _gate_conclusion(data)
        assert conclusion.state == "gate_pass"

    async def test_divergent_slot_content_is_infrastructure_error(self):
        """(b) 任一语义字段不同 -> 冲突 -> infrastructure_error 方向收敛
        （AC13），不返回部分结论。"""
        manifest_json, manifest_digest = _v2_freeze([("c000", "", (METRIC,))])
        row1, jobs1, samples1 = _row_chain(
            "exp-1", "c000", 0, METRIC, row_id="row-a",
            value=True, evidence_hash="e" * 64,
        )
        row2, jobs2, samples2 = _row_chain(
            "exp-1", "c000", 0, METRIC, row_id="row-b",
            value=False, evidence_hash="e" * 64,
        )
        ledger = FakeLedger(
            experiment_row=_experiment_row(manifest_json, manifest_digest),
            rows=[row1, row2],
            jobs={**jobs1, **jobs2},
            samples={**samples1, **samples2},
            definitions={(METRIC, "v1"): _definition_row(METRIC, "boolean")},
        )
        with pytest.raises(EvaluationValidationError, match="槽位内容冲突"):
            await collect_gate_data(ledger, "exp-1")

    async def test_pending_rerun_slot_missing_and_late_old_not_restore(self):
        """(f) 新修订未完成：槽位按缺失（证据缺失留在分母）；旧修订行
        迟到不恢复 current，不参与计分。"""
        manifest_json, manifest_digest = _v2_freeze([("c000", "", (METRIC,))])
        old_row, jobs, samples = _row_chain(
            "exp-1", "c000", 0, METRIC, row_id="row-old",
            value=True, evidence_hash="e" * 64,
        )
        ledger = FakeLedger(
            experiment_row=_experiment_row(manifest_json, manifest_digest),
            rows=[old_row],
            jobs=jobs,
            samples=samples,
            definitions={(METRIC, "v1"): _definition_row(METRIC, "boolean")},
            slot_states=[
                _slot_state_row(
                    "exp-1", "c000", 0, METRIC,
                    revision=1,
                    rerun_count=1,
                    last_auth_request_id="auth-1",
                    current_result_ref=None,
                )
            ],
        )
        data = await collect_gate_data(ledger, "exp-1")
        # 旧修订行不恢复：槽位无有效值
        assert data.scores.get(("c000", METRIC), ()) == ()

        conclusion = await _gate_conclusion(data)
        assert conclusion.state != "gate_pass"
        assert conclusion.state == "inconclusive"
        assert any(
            reason.startswith("evidence_missing:" + METRIC)
            for reason in conclusion.reasons
        )

    async def test_new_revision_lands_authoritative_and_old_ignored(self):
        """(f) 续：新修订落定后，权威 current 参与计分；旧修订行仍在
        账本也不冲突、不恢复。"""
        manifest_json, manifest_digest = _v2_freeze([("c000", "", (METRIC,))])
        old_row, jobs1, samples1 = _row_chain(
            "exp-1", "c000", 0, METRIC, row_id="row-old",
            value=True, evidence_hash="e" * 64,
        )
        new_row, jobs2, samples2 = _row_chain(
            "exp-1", "c000", 0, METRIC, row_id="row-new",
            value=False, evidence_hash="f" * 64,
        )
        ledger = FakeLedger(
            experiment_row=_experiment_row(manifest_json, manifest_digest),
            rows=[old_row, new_row],
            jobs={**jobs1, **jobs2},
            samples={**samples1, **samples2},
            definitions={(METRIC, "v1"): _definition_row(METRIC, "boolean")},
            slot_states=[
                _slot_state_row(
                    "exp-1", "c000", 0, METRIC,
                    revision=1,
                    rerun_count=1,
                    last_auth_request_id="auth-1",
                    current_result_ref="row-new",
                )
            ],
        )
        data = await collect_gate_data(ledger, "exp-1")
        scores = data.scores[("c000", METRIC)]
        assert len(scores) == 1
        assert scores[0].value is False
        assert scores[0].replicate == 0

    async def test_rerun_exhausted_slot_single_reason_not_pass(self):
        """(e) 重跑超上限且槽位仍未判定：单列原因 slot_rerun_exhausted，
        门禁不可放行。"""
        manifest_json, manifest_digest = _v2_freeze([("c000", "", (METRIC,))])
        old_row, jobs, samples = _row_chain(
            "exp-1", "c000", 0, METRIC, row_id="row-old",
            status="skipped",
        )
        ledger = FakeLedger(
            experiment_row=_experiment_row(manifest_json, manifest_digest),
            rows=[old_row],
            jobs=jobs,
            samples=samples,
            definitions={(METRIC, "v1"): _definition_row(METRIC, "boolean")},
            slot_states=[
                _slot_state_row(
                    "exp-1", "c000", 0, METRIC,
                    revision=2,
                    rerun_count=DEFAULT_SLOT_RERUN_LIMIT,
                    last_auth_request_id="auth-2",
                    current_result_ref=None,
                )
            ],
        )
        data = await collect_gate_data(ledger, "exp-1")
        conclusion = await _gate_conclusion(data)
        assert conclusion.state == "inconclusive"
        assert any(
            reason.startswith("slot_rerun_exhausted:" + METRIC)
            for reason in conclusion.reasons
        )

    async def test_exhausted_slot_resolved_by_landed_revision_passes(self):
        """(e) 续：重跑额度耗尽但新修订已落且有效 -> 槽位已判定，不产
        slot_rerun_exhausted 原因。"""
        manifest_json, manifest_digest = _v2_freeze([("c000", "", (METRIC,))])
        new_row, jobs, samples = _row_chain(
            "exp-1", "c000", 0, METRIC, row_id="row-new",
            value=True, evidence_hash="e" * 64,
        )
        ledger = FakeLedger(
            experiment_row=_experiment_row(manifest_json, manifest_digest),
            rows=[new_row],
            jobs=jobs,
            samples=samples,
            definitions={(METRIC, "v1"): _definition_row(METRIC, "boolean")},
            slot_states=[
                _slot_state_row(
                    "exp-1", "c000", 0, METRIC,
                    revision=2,
                    rerun_count=DEFAULT_SLOT_RERUN_LIMIT,
                    last_auth_request_id="auth-2",
                    current_result_ref="row-new",
                )
            ],
        )
        data = await collect_gate_data(ledger, "exp-1")
        conclusion = await _gate_conclusion(data)
        assert conclusion.state == "gate_pass"
        assert not any(
            reason.startswith("slot_rerun_exhausted")
            for reason in conclusion.reasons
        )
