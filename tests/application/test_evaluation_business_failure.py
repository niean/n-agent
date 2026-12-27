# tests/application/test_evaluation_business_failure.py
"""已核实业务判负持久化与计分边界（plan T6，spec 1 有效值条目）。

S1 用例（plan T6 S1 (a)-(e)）：
- (a) 已核实业务失败 -> task_success 记 0、business_failure 独立记录带
  来源引用（AC14：有效值覆盖 0/1、可判定 1/1、完整 1/1、均值 0）；
- (b) 不给其他指标补值；
- (c) 与任务成功真值（业务判负 vs 有效 true）冲突 -> 完整性错误；
- (d) 与有效 false 并存只算一次失败（AC27 尾句）；
- (e) 不掩盖同槽位独立基础设施错误。

终态落账（S3）：复用 evaluation_task_terminal 三态判定产物按实验+item
持久化（evaluation_business_terminal 表，schema v13 增量迁移）；gate
装配经账本端口读取后并入槽位计分（业务判负只替代 agent.task_success
缺值——沿用 T3 已限定的口径）。
"""
from __future__ import annotations

import asyncio
import sqlite3

import pytest

from app.application.evaluation_experiment import (
    ExperimentItemRecord,
    ExperimentRunReport,
    freeze_manifest_v2,
)
from app.application.evaluation_gate import (
    GATE_FAIL,
    INFRASTRUCTURE_ERROR,
    EvaluationGate,
    GateBusinessFailure,
    GateEvaluationRequest,
    GateScore,
    collect_gate_data,
    gate_data_from_report,
    gate_policy_from_content,
)
from app.domain.evaluation.errors import EvaluationConflictError
from app.domain.evaluation.gate_contract import GateCase
from app.domain.evaluation.models import (
    DatasetCase,
    DatasetManifest,
    EvaluationValidationError,
)
from app.infrastructure.evaluation.store import (
    SCHEMA_VERSION,
    SQLiteEvaluationStore,
)

METRIC = "agent.task_success"
RECALL = "kb.recall_at_5"
BASIS_REF = "task-terminal:t-1:3"
SOURCE = "task_terminal"


# ---------------------------------------------------------------------------
# 测试材料
# ---------------------------------------------------------------------------


def _case(case_id: str) -> DatasetCase:
    return DatasetCase(
        case_id=case_id,
        input={"message": "hello"},
        target_kind="agent_run",
        expected_output="ok",
    )


def _manifest(cases: tuple[DatasetCase, ...]) -> DatasetManifest:
    return DatasetManifest(
        schema_version="1",
        dataset_id="ds-1",
        dataset_version="v1",
        dataset_hash="a" * 64,
        target_kind="agent_run",
        cases=cases,
    )


def _item(
    case_id: str,
    *,
    replicate: int = 0,
    outcome: str = "scored",
    sample_ids: tuple[str, ...] = (),
) -> ExperimentItemRecord:
    return ExperimentItemRecord(
        item_id=f"{case_id}#r{replicate}",
        case_id=case_id,
        replicate=replicate,
        outcome=outcome,
        analysis_available=False,
        root_trace_id=None,
        root_span_id=None,
        sample_ids=sample_ids,
        attempts=(),
        cleanup_status="not_required",
    )


def _report(
    items: tuple[ExperimentItemRecord, ...],
    metrics: tuple[str, ...],
    *,
    experiment_id: str = "exp-1",
) -> ExperimentRunReport:
    return ExperimentRunReport(
        experiment_id=experiment_id,
        mode="execute",
        name="business-failure-it",
        frozen_snapshot={
            "mode": "execute",
            "dataset_hash": "a" * 64,
            "judge_config_hash": "j" * 64,
            "evaluator_set_hash": "e" * 64,
        },
        metrics=metrics,
        items=items,
    )


def _score(
    metric_name: str,
    value,
    *,
    status: str = "value",
    provenance: str = "automatic",
) -> GateScore:
    return GateScore(
        metric_name=metric_name,
        status=status,
        value=value,
        passed=value if isinstance(value, bool) and status == "value" else None,
        provenance=provenance,
    )


def _failure(
    item_id: str,
    *,
    case_id: str,
    replicate: int = 0,
    terminal_status: str = "succeeded",
    basis_ref: str = BASIS_REF,
    source: str = SOURCE,
) -> GateBusinessFailure:
    return GateBusinessFailure(
        item_id=item_id,
        case_id=case_id,
        replicate=replicate,
        terminal_status=terminal_status,
        basis_ref=basis_ref,
        source=source,
    )


def _candidate(cases, scores, items, business_failures):
    """报告路径装配（含业务判负记录并入）。"""
    metrics = (METRIC, RECALL)
    return gate_data_from_report(
        _report(tuple(items), metrics),
        _manifest(tuple(_case(entry) for entry in cases)),
        scores,
        business_failures=business_failures,
    )


def _conclusion(data, required=(METRIC,)):
    policy = gate_policy_from_content({
        "schema_version": "1",
        "policy_version": "business-failure-v1",
        "required_metrics": {metric: 0.90 for metric in required},
        "coverage_metrics": list(required),
        "safety_slices": [],
        "key_slices": [],
        "non_inferiority_margin": -0.02,
        "min_cases": 1,
        "min_paired_cases": 1,
        "min_key_slice_cases": 1,
        "bootstrap_replicates": 50,
        "bootstrap_seed": 20261112,
    })
    return asyncio.run(
        EvaluationGate().evaluate(
            GateEvaluationRequest(candidate=data, policy=policy)
        )
    )


# ---------------------------------------------------------------------------
# store：业务判负终态持久化（evaluation_business_terminal，schema v13）
# ---------------------------------------------------------------------------


class TestBusinessTerminalStore:
    async def test_record_persists_with_source_reference(self, tmp_path):
        """(a) 前提：已核实业务失败按实验+item 持久化为独立记录，携带
        任务终态、依据引用与来源。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await store.record_business_terminal(
            "exp-1",
            "c000#r0",
            "succeeded",
            BASIS_REF,
            SOURCE,
        )
        rows = await store.list_business_terminals("exp-1")
        assert len(rows) == 1
        row = rows[0]
        assert row["experiment_id"] == "exp-1"
        assert row["item_id"] == "c000#r0"
        assert row["terminal_status"] == "succeeded"
        assert row["basis_ref"] == BASIS_REF
        assert row["source"] == SOURCE

    async def test_record_idempotent_same_content(self, tmp_path):
        """同实验+item 同内容重复落账：幂等只保留一条，不改写既有记录。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        first = await store.record_business_terminal(
            "exp-1", "c000#r0", "succeeded", BASIS_REF, SOURCE
        )
        assert first["state"] == "recorded"
        again = await store.record_business_terminal(
            "exp-1", "c000#r0", "succeeded", BASIS_REF, SOURCE
        )
        assert again["state"] == "idempotent"
        assert again["idempotent"] is True
        rows = await store.list_business_terminals("exp-1")
        assert len(rows) == 1

    async def test_record_divergent_content_conflicts(self, tmp_path):
        """同实验+item 异内容（任务终态/依据引用/来源任一不同）-> 冲突
        拒绝覆盖，既有记录保持不变。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await store.record_business_terminal(
            "exp-1", "c000#r0", "succeeded", BASIS_REF, SOURCE
        )
        with pytest.raises(EvaluationConflictError, match="业务判负终态冲突"):
            await store.record_business_terminal(
                "exp-1", "c000#r0", "failed", BASIS_REF, SOURCE
            )
        rows = await store.list_business_terminals("exp-1")
        assert len(rows) == 1
        assert rows[0]["terminal_status"] == "succeeded"

    async def test_record_rejects_invalid_input(self, tmp_path):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        with pytest.raises(ValueError):
            await store.record_business_terminal(
                "", "c000#r0", "succeeded", BASIS_REF, SOURCE
            )
        with pytest.raises(ValueError):
            await store.record_business_terminal(
                "exp-1", "", "succeeded", BASIS_REF, SOURCE
            )
        with pytest.raises(ValueError):
            await store.record_business_terminal(
                "exp-1", "c000#r0", "", BASIS_REF, SOURCE
            )
        with pytest.raises(ValueError):
            await store.record_business_terminal(
                "exp-1", "c000#r0", "succeeded", "", SOURCE
            )
        with pytest.raises(ValueError):
            await store.record_business_terminal(
                "exp-1", "c000#r0", "succeeded", BASIS_REF, ""
            )

    async def test_list_isolated_by_experiment(self, tmp_path):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await store.record_business_terminal(
            "exp-1", "c000#r0", "succeeded", BASIS_REF, SOURCE
        )
        await store.record_business_terminal(
            "exp-2", "c000#r0", "failed", "task-terminal:t-2:1", SOURCE
        )
        assert len(await store.list_business_terminals("exp-1")) == 1
        rows = await store.list_business_terminals("exp-2")
        assert rows[0]["terminal_status"] == "failed"

    async def test_schema_v13_migration_preserves_history(self, tmp_path):
        """schema v13 增量迁移（沿用 v12 模式）：v12 旧库升 v13 保留历史、
        业务判负终态表补建、不重置账本。"""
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
        # 降级为 v12 形态：去掉 v13 增量（业务判负终态表）、回退
        # user_version、清除 v13 迁移标记
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("DROP TABLE evaluation_business_terminal")
            conn.execute(
                "DROP INDEX IF EXISTS idx_business_terminal_experiment"
            )
            conn.execute(
                "DELETE FROM evaluation_schema_migrations WHERE version = ?",
                (SCHEMA_VERSION,),
            )
            conn.execute("PRAGMA user_version = 12")
            conn.commit()

        reopened = SQLiteEvaluationStore(str(db_path))
        assert SCHEMA_VERSION == 16
        assert reopened.SCHEMA_VERSION == 16
        with sqlite3.connect(str(db_path)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            columns = {
                row[1]
                for row in conn.execute(
                    "PRAGMA table_info(evaluation_business_terminal)"
                ).fetchall()
            }
            experiment = conn.execute(
                "SELECT experiment_id FROM evaluation_experiments "
                "WHERE experiment_id = 'exp-legacy'"
            ).fetchone()
        assert version == 16
        assert {
            "experiment_id", "item_id", "terminal_status",
            "basis_ref", "source", "created_at", "updated_at",
        } <= columns
        # 历史保留：实验行未被重置
        assert experiment is not None


# ---------------------------------------------------------------------------
# gate 计分边界：业务判负只替代 agent.task_success 缺值
# ---------------------------------------------------------------------------


class TestBusinessFailureScoring:
    def _single_failure(self, case_id="c000", replicate=0):
        return {
            f"{case_id}#r{replicate}": _failure(
                f"{case_id}#r{replicate}",
                case_id=case_id,
                replicate=replicate,
            )
        }

    def test_verified_failure_scores_zero_with_source_reference(self):
        """(a) AC14：已核实业务失败 -> task_success 有效值覆盖 0/1、
        可判定 1/1、完整用例 1/1、均值 0 -> 阈值硬失败；business_failure
        独立记录带来源引用。"""
        items = [_item("c000")]
        data = _candidate(
            ["c000"], {}, items, self._single_failure()
        )
        record = data.business_failures[("c000", 0)]
        assert record.basis_ref == BASIS_REF
        assert record.source == SOURCE
        assert record.terminal_status == "succeeded"
        assert record.item_id == "c000#r0"

        conclusion = _conclusion(data)
        metric = conclusion.metrics[0]
        assert metric.valid_value_coverage == pytest.approx(0.0)
        assert metric.decidable_coverage == pytest.approx(1.0)
        assert metric.complete_case_coverage == pytest.approx(1.0)
        assert metric.value_count == 1
        assert metric.business_failures == 1
        assert metric.macro_value == pytest.approx(0.0)
        assert conclusion.state == GATE_FAIL
        assert any(
            reason.startswith("threshold_below:agent.task_success")
            for reason in conclusion.reasons
        )

    def test_business_failure_does_not_backfill_other_metrics(self):
        """(b) 业务判负不给其他指标补值：recall 槽位仍按缺失（可判定 0、
        无 business_failure 计数），证据缺失单列原因。"""
        items = [_item("c000")]
        data = _candidate(
            ["c000"], {}, items, self._single_failure()
        )
        conclusion = _conclusion(data, required=(METRIC, RECALL))
        by_name = {
            metric.metric_name: metric for metric in conclusion.metrics
        }
        task_success = by_name[METRIC]
        recall = by_name[RECALL]
        assert task_success.decidable_coverage == pytest.approx(1.0)
        assert task_success.macro_value == pytest.approx(0.0)
        assert recall.valid_value_coverage == pytest.approx(0.0)
        assert recall.decidable_coverage == pytest.approx(0.0)
        assert recall.value_count == 0
        assert recall.business_failures == 0
        assert any(
            reason.startswith("evidence_missing:kb.recall_at_5")
            for reason in conclusion.reasons
        )
        # 阈值硬失败（task_success 记 0）优先于证据缺失 inconclusive
        assert conclusion.state == GATE_FAIL

    def test_conflict_with_valid_success_is_integrity_error(self):
        """(c) 业务判负与同槽有效 true 冲突 -> 完整性错误（基础设施错误）。"""
        scores = {"s1": {METRIC: _score(METRIC, True)}}
        items = [_item("c000", sample_ids=("s1",))]
        data = _candidate(
            ["c000"], scores, items, self._single_failure()
        )
        conclusion = _conclusion(data)
        assert conclusion.state == INFRASTRUCTURE_ERROR
        assert any(
            reason.startswith("data_integrity:agent.task_success")
            for reason in conclusion.reasons
        )

    def test_coexist_with_valid_false_counts_failure_once(self):
        """(d) AC27 尾句：业务判负与同槽有效 false 并存 -> 有效与可判定
        计数各为 1，失败计 1。"""
        scores = {"s1": {METRIC: _score(METRIC, False)}}
        items = [_item("c000", sample_ids=("s1",))]
        data = _candidate(
            ["c000"], scores, items, self._single_failure()
        )
        conclusion = _conclusion(data)
        metric = conclusion.metrics[0]
        assert metric.valid_value_coverage == pytest.approx(1.0)
        assert metric.decidable_coverage == pytest.approx(1.0)
        assert metric.value_count == 1
        assert metric.business_failures == 1
        assert metric.macro_value == pytest.approx(0.0)
        assert conclusion.state == GATE_FAIL

    def test_does_not_mask_independent_infrastructure_error(self):
        """(e) 同槽位独立基础设施错误不被掩盖：judge error 照常单列、
        状态收敛 infrastructure_error（优先级高于业务判负的阈值失败）。"""
        scores = {"s1": {METRIC: _score(METRIC, None, status="error")}}
        items = [_item("c000", sample_ids=("s1",))]
        data = _candidate(
            ["c000"], scores, items, self._single_failure()
        )
        conclusion = _conclusion(data)
        assert conclusion.state == INFRASTRUCTURE_ERROR
        assert any(
            reason.startswith("judge_error:agent.task_success")
            for reason in conclusion.reasons
        )
        metric = conclusion.metrics[0]
        assert metric.judge_errors == 1
        # 业务判负仍生效（可判定 1/1），但不掩盖基础设施错误
        assert metric.decidable_coverage == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 账本路径装配：业务判负终态经账本端口并入槽位计分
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


def _result_row(row_id, job_id, metric, *, status="value", value=None):
    return {
        "result_id": row_id,
        "job_id": job_id,
        "metric_name": metric,
        "status": status,
        "typed_value": value,
        "passed": None,
        "provenance": "automatic",
        "definition_version": "v1",
        "evidence_hash": "",
    }


def _row_chain(experiment_id, case_id, replicate, metric, **row_kwargs):
    """一行结果 + 对应 job/sample 三件套（producer_event_id 与 T2 统一
    前缀形态一致）。"""
    item_id = f"{case_id}#r{replicate}"
    row_id = f"{case_id}-{replicate}"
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


class FakeLedger:
    """compare 账本 fake：结果行分页 + job/sample/experiment 读取 +
    业务判负终态读取（GateSampleLedger + T6 业务终态端口形状）。"""

    def __init__(
        self,
        *,
        experiment_row,
        rows=(),
        jobs=None,
        samples=None,
        business_terminals=(),
    ):
        self.experiment_row = experiment_row
        self._rows = list(rows)
        self._jobs = dict(jobs or {})
        self._samples = dict(samples or {})
        self._business_terminals = list(business_terminals)

    async def query_results_page(self, **kwargs):
        return list(self._rows), None

    async def get_job(self, job_id):
        return self._jobs.get(job_id, {})

    async def load_sample(self, sample_id):
        return self._samples.get(sample_id, {})

    async def get_experiment(self, experiment_id):
        return dict(self.experiment_row)

    async def list_business_terminals(self, experiment_id):
        return list(self._business_terminals)


class TestBusinessFailureLedgerAssembly:
    async def test_ledger_business_terminal_feeds_slot_scoring(self):
        """(a) 账本路径：业务终态按实验+item 持久化后经装配端口并入
        槽位计分——skipped 评分槽位缺值由业务判负替代记 0。"""
        manifest_json, manifest_digest = _v2_freeze([("c000", "", (METRIC,))])
        row, jobs, samples = _row_chain(
            "exp-1", "c000", 0, METRIC, status="skipped"
        )
        ledger = FakeLedger(
            experiment_row=_experiment_row(manifest_json, manifest_digest),
            rows=[row],
            jobs=jobs,
            samples=samples,
            business_terminals=[{
                "experiment_id": "exp-1",
                "item_id": "c000#r0",
                "terminal_status": "succeeded",
                "basis_ref": BASIS_REF,
                "source": SOURCE,
            }],
        )
        data = await collect_gate_data(ledger, "exp-1")
        record = data.business_failures[("c000", 0)]
        assert record.basis_ref == BASIS_REF
        assert record.source == SOURCE
        assert record.terminal_status == "succeeded"

        policy = gate_policy_from_content({
            "schema_version": "1",
            "policy_version": "business-failure-v1",
            "required_metrics": {METRIC: 0.90},
            "coverage_metrics": [METRIC],
            "safety_slices": [],
            "key_slices": [],
            "non_inferiority_margin": -0.02,
            "min_cases": 1,
            "min_paired_cases": 1,
            "min_key_slice_cases": 1,
            "bootstrap_replicates": 50,
            "bootstrap_seed": 20261112,
        })
        conclusion = await EvaluationGate().evaluate(
            GateEvaluationRequest(candidate=data, policy=policy)
        )
        metric = conclusion.metrics[0]
        assert metric.valid_value_coverage == pytest.approx(0.0)
        assert metric.decidable_coverage == pytest.approx(1.0)
        assert metric.business_failures == 1
        assert metric.macro_value == pytest.approx(0.0)
        assert conclusion.state == GATE_FAIL

    async def test_ledger_business_terminal_unknown_item_is_integrity_error(
        self,
    ):
        """账本业务终态无法归属冻结契约 -> 数据完整性错误方向拒绝，
        不静默丢弃缩小分母。"""
        manifest_json, manifest_digest = _v2_freeze([("c000", "", (METRIC,))])
        ledger = FakeLedger(
            experiment_row=_experiment_row(manifest_json, manifest_digest),
            business_terminals=[{
                "experiment_id": "exp-1",
                "item_id": "c999#r9",
                "terminal_status": "succeeded",
                "basis_ref": BASIS_REF,
                "source": SOURCE,
            }],
        )
        with pytest.raises(
            EvaluationValidationError, match="无法归属冻结契约"
        ):
            await collect_gate_data(ledger, "exp-1")

    async def test_ledger_business_terminal_read_failure_terminates(self):
        """业务终态读取失败 -> infrastructure_error 方向终止，不返回
        部分结论（与槽位状态读取同一收敛方向）。"""
        manifest_json, manifest_digest = _v2_freeze([("c000", "", (METRIC,))])

        class BrokenLedger(FakeLedger):
            async def list_business_terminals(self, experiment_id):
                raise RuntimeError("storage unavailable")

        ledger = BrokenLedger(
            experiment_row=_experiment_row(manifest_json, manifest_digest),
        )
        with pytest.raises(
            EvaluationValidationError, match="业务判负终态读取失败"
        ):
            await collect_gate_data(ledger, "exp-1")
