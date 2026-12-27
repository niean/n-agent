# tests/application/test_evaluation_compare.py
"""compare 双侧完整性、bootstrap 策略摘要与配对规则（plan T8，spec 1
比较条目）。

S1 用例 (a)-(g)：
- (a) 双侧要求 case、切片、适用矩阵、重复编号一致（扩展现有可比性检查）；
- (b) 种子/轮数/边际纳入策略摘要，两侧一致校验，摘要损坏（重算不一致）
  -> infrastructure_error 方向（AC15）；
- (c) 跨侧只比策略摘要与可比配置，不比含实验 ID/结果的报告摘要
  （AC15 首句）；
- (d) case_id UTF-8 字节序排列配对差值，乱序输入下界一致；
- (e) 每指标独立重置策略种子（指标间随机流不耦合、与求值顺序无关）；
- (f) 任一侧该指标不完整 -> 报告实际完整配对数、下界与非劣结论 null，
  即使达到配对下限也不得只配完整子集（AC28：双侧各 3 例、配对下限 2、
  基线缺一例 -> 配对数 2、null 下界、inconclusive）；
- (g) 基线低分不阻断候选。

T11 追加（plan T11，AC08 compare 句）：compare 用例用 T10 夹具（100 例
execute 及同契约 compare）——
- (h) 基线/候选同策略（T10 冻结策略）真实编排配对 100、差值下界 0
  （等价全成功），compare CLI 同契约（双侧账本路径）与 run --policy
  --baseline-id 同装配（候选报告路径 + 基线账本路径）配对数与下界一致；
- (i) 0.90 通过 / 0.89 失败两组单边 run --policy（不指定基线、不做非劣
  比较，全局分母 100）：10/11 个非安全失败经真实编排，直接运行路径
  （CLI run --policy 同装配）gate_pass/0 与 gate_fail/1，账本路径一致。
"""
from __future__ import annotations

import asyncio
import dataclasses
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from app.application.evaluation_experiment import (
    ExperimentItemRecord,
    freeze_manifest_v2,
)
from app.application.evaluation_gate import (
    GATE_FAIL,
    GATE_PASS,
    GATE_STATE_EXIT_CODES,
    INCONCLUSIVE,
    BaselineConfigMismatchError,
    EvaluationGate,
    GateEvaluationRequest,
    GateScore,
    collect_experiment_scores,
    collect_gate_data,
    gate_data_from_report,
    gate_policy_content,
    gate_policy_digest,
    gate_policy_from_content,
    metric_value_kinds_from_definitions,
    paired_bootstrap_ci_lower,
    validate_baseline_config,
)
from app.domain.evaluation.gate_contract import (
    GateCase,
    canonical_digest,
    canonical_json,
)
from app.domain.evaluation.models import (
    DatasetCase,
    DatasetManifest,
    EvaluationValidationError,
)
from app.infrastructure.evaluation.store import SQLiteEvaluationStore

# T10 门禁夹具模块（compare 用例的真实编排来源；与
# tests/e2e/test_evaluation_gate_fixtures.py 同一加载方式）
_gfx_spec = importlib.util.spec_from_file_location(
    "evaluation_gate_fixtures",
    Path(__file__).resolve().parents[2]
    / "tests/e2e/evaluation_gate_fixtures.py",
)
gfx = importlib.util.module_from_spec(_gfx_spec)
sys.modules[_gfx_spec.name] = gfx
_gfx_spec.loader.exec_module(gfx)

METRIC = "agent.task_success"
ALPHA = "metric.alpha"
BETA = "metric.beta"

# 计划槽位缺证据哨兵（item 存在但无评分行）
_MISSING = object()


# ---------------------------------------------------------------------------
# 测试材料
# ---------------------------------------------------------------------------


def _policy_content(**overrides) -> dict:
    """compare 用窄策略（小样本/少轮次，保持确定性；阈值 0.0 避免阈值
    失败干扰配对断言）。"""
    content = {
        "schema_version": "1",
        "policy_version": "compare-v1",
        "required_metrics": {METRIC: 0.0},
        "coverage_metrics": [METRIC],
        "safety_slices": [],
        "key_slices": [],
        "non_inferiority_margin": -0.02,
        "min_cases": 3,
        "min_paired_cases": 2,
        "min_key_slice_cases": 1,
        "bootstrap_replicates": 300,
        "bootstrap_seed": 20261111,
    }
    content.update(overrides)
    return content


def _case(case_id: str, *, slice_: str = "") -> DatasetCase:
    return DatasetCase(
        case_id=case_id,
        input={"message": "hello"},
        target_kind="agent_run",
        slice=slice_,
        expected_output="ok",
        no_answer=False,
        metric_applicability=None,
    )


def _manifest(cases: tuple[DatasetCase, ...]) -> DatasetManifest:
    return DatasetManifest(
        schema_version="1",
        dataset_id="ds-1",
        dataset_version="v1",
        dataset_hash="a" * 64,
        target_kind=cases[0].target_kind,
        cases=cases,
    )


def _item(
    case_id: str,
    *,
    sample_ids: tuple[str, ...] = (),
    item_id: str | None = None,
) -> ExperimentItemRecord:
    return ExperimentItemRecord(
        item_id=item_id or f"{case_id}#r0",
        case_id=case_id,
        replicate=0,
        outcome="scored",
        analysis_available=False,
        root_trace_id=None,
        root_span_id=None,
        sample_ids=sample_ids,
        attempts=(),
        cleanup_status="not_required",
    )


def _score(metric_name: str, value) -> GateScore:
    return GateScore(
        metric_name=metric_name,
        status="value",
        value=value,
        passed=value if isinstance(value, bool) else None,
        provenance="automatic",
    )


def _report(
    items: tuple[ExperimentItemRecord, ...],
    metrics: tuple[str, ...],
    *,
    experiment_id: str = "exp-1",
) -> object:
    from app.application.evaluation_experiment import ExperimentRunReport

    return ExperimentRunReport(
        experiment_id=experiment_id,
        mode="execute",
        name="compare-it",
        frozen_snapshot={
            "mode": "execute",
            "dataset_hash": "a" * 64,
            "judge_config_hash": "j" * 64,
            "evaluator_set_hash": "e" * 64,
        },
        metrics=metrics,
        items=items,
    )


def _build_side(
    *,
    experiment_id: str,
    metrics: tuple[str, ...],
    case_values: dict[str, dict[str, object]],
    case_slices: dict[str, str] | None = None,
):
    """报告路径构造单侧门禁数据：每 case 一个 replicate-0 item。

    case_values[case][metric] 为槽位评分值；_MISSING 表示该槽位缺证据
    （计划内 item 存在但无评分行）。"""
    slices = case_slices or {}
    cases = tuple(
        _case(case_id, slice_=slices.get(case_id, ""))
        for case_id in sorted(case_values)
    )
    items: list[ExperimentItemRecord] = []
    scores: dict[str, dict[str, GateScore]] = {}
    for case_id in sorted(case_values):
        sample_id = f"{experiment_id}:{case_id}:r0"
        per_metric: dict[str, GateScore] = {}
        for metric_name, value in case_values[case_id].items():
            if value is _MISSING:
                continue
            per_metric[metric_name] = _score(metric_name, value)
        scores[sample_id] = per_metric
        items.append(
            _item(case_id, sample_ids=(sample_id,),
                  item_id=f"{case_id}#r0")
        )
    report = _report(tuple(items), metrics, experiment_id=experiment_id)
    return gate_data_from_report(report, _manifest(cases), scores)


def _evaluate_pair(candidate, baseline, policy=None):
    gate = EvaluationGate()
    request = GateEvaluationRequest(
        candidate=candidate,
        baseline=baseline,
        policy=policy or gate_policy_from_content(_policy_content()),
    )
    return asyncio.run(gate.evaluate(request))


def _metric_report(conclusion, metric_name):
    return next(
        report
        for report in conclusion.metrics
        if report.metric_name == metric_name
    )


def _standard_pair():
    """双侧各 3 例、单指标、双侧完整：候选全 1.0，基线 0.0/1.0/0.5。"""
    candidate = _build_side(
        experiment_id="exp-c",
        metrics=(METRIC,),
        case_values={
            "case-0": {METRIC: 1.0},
            "case-1": {METRIC: 1.0},
            "case-2": {METRIC: 1.0},
        },
    )
    baseline = _build_side(
        experiment_id="exp-b",
        metrics=(METRIC,),
        case_values={
            "case-0": {METRIC: 0.0},
            "case-1": {METRIC: 1.0},
            "case-2": {METRIC: 0.5},
        },
    )
    return candidate, baseline


# ---------------------------------------------------------------------------
# 账本路径材料（v2 冻结策略快照接线与篡改核验）
# ---------------------------------------------------------------------------


class _FakeLedger:
    """compare 账本 fake：结果行分页 + job/sample/experiment/definition
    读取（GateSampleLedger 形状）。"""

    def __init__(
        self,
        *,
        experiment_row,
        rows=(),
        jobs=None,
        samples=None,
        definitions=None,
    ):
        self.experiment_row = experiment_row
        self._rows = list(rows)
        self._jobs = dict(jobs or {})
        self._samples = dict(samples or {})
        self._definitions = dict(definitions or {})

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


def _result_row(row_id, job_id, metric, *, value=None):
    return {
        "result_id": row_id,
        "job_id": job_id,
        "metric_name": metric,
        "status": "value",
        "typed_value": value,
        "passed": None,
        "provenance": "automatic",
    }


def _row_chain(experiment_id, case_id, replicate, metric, *, value=None):
    """一行结果 + 对应 job/sample 三件套（producer_event_id 与统一前缀
    形态一致）。"""
    item_id = f"{case_id}#r{replicate}"
    row_id = f"{case_id}-{replicate}"
    job_id = f"job-{row_id}"
    sample_id = f"sample-{row_id}"
    row = _result_row(row_id, job_id, metric, value=value)
    jobs = {
        job_id: {
            "sample_id": sample_id,
            "definition_id": metric,
            "definition_version": "v1",
        }
    }
    samples = {
        sample_id: {
            "producer_event_id": f"experiment:{experiment_id}:{item_id}:root",
        }
    }
    return row, jobs, samples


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


def _experiment_row(manifest_json, manifest_digest):
    return {
        "experiment_id": "exp-1",
        "dataset_hash": "a" * 64,
        "evaluator_set_hash": "e" * 64,
        "target_config_hash": "t" * 64,
        "manifest_json": manifest_json,
        "manifest_digest": manifest_digest,
    }


def _freeze_v2(cases, *, replicates=(0,), policy):
    """与 execute/replay 生产路径同一冻结入口（freeze_manifest_v2）。"""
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
        policy=policy,
    )


# ---------------------------------------------------------------------------
# (a) 双侧要求 case、切片、适用矩阵、重复编号一致
# ---------------------------------------------------------------------------


class TestPlanComparability:
    def test_identical_plans_accepted(self):
        candidate, baseline = _standard_pair()
        # 不 raise 即通过
        validate_baseline_config(candidate, baseline)

    def test_slice_mismatch_rejected(self):
        candidate, baseline = _standard_pair()
        drifted = dataclasses.replace(
            baseline,
            case_slices={**baseline.case_slices, "case-0": "safety"},
        )
        with pytest.raises(
            EvaluationValidationError, match="切片"
        ):
            validate_baseline_config(candidate, drifted)

    def test_applicability_matrix_mismatch_rejected(self):
        candidate, baseline = _standard_pair()
        drifted = dataclasses.replace(
            baseline,
            applicable_cases={
                METRIC: baseline.applicable_cases[METRIC][:2],
            },
        )
        with pytest.raises(
            EvaluationValidationError, match="适用矩阵"
        ):
            validate_baseline_config(candidate, drifted)

    def test_replicate_plan_mismatch_rejected(self):
        candidate, baseline = _standard_pair()
        drifted = dataclasses.replace(
            baseline,
            expected_replicates={
                **baseline.expected_replicates,
                "case-0": 2,
            },
        )
        with pytest.raises(
            EvaluationValidationError, match="重复编号"
        ):
            validate_baseline_config(candidate, drifted)

    def test_legacy_sides_skip_structural_check(self):
        # legacy/observed 契约完整性不可证明（门禁按 legacy_manifest 收敛，
        # 仅供查看），结构可比性无从核验——不做结构比对（描述性对比兼容）
        candidate, baseline = _standard_pair()
        drifted = dataclasses.replace(
            dataclasses.replace(
                baseline,
                case_slices={**baseline.case_slices, "case-0": "safety"},
            ),
            legacy_manifest=True,
            denominator_basis="observed",
        )
        candidate_legacy = dataclasses.replace(
            candidate, legacy_manifest=True, denominator_basis="observed"
        )
        validate_baseline_config(candidate_legacy, drifted)


# ---------------------------------------------------------------------------
# (b) 种子/轮数/边际入策略摘要；两侧一致校验；损坏 -> infrastructure_error
# ---------------------------------------------------------------------------


class TestPolicySummary:
    def test_policy_content_covers_seed_replicates_margin(self):
        policy = gate_policy_from_content(_policy_content())
        content = gate_policy_content(policy)
        assert content["bootstrap_seed"] == policy.bootstrap_seed
        assert content["bootstrap_replicates"] == policy.bootstrap_replicates
        assert (
            content["non_inferiority_margin"]
            == policy.non_inferiority_margin
        )

    def test_digest_round_trip_and_key_order_independent(self):
        policy = gate_policy_from_content(_policy_content())
        digest = gate_policy_digest(policy)
        assert digest == gate_policy_digest(
            gate_policy_from_content(gate_policy_content(policy))
        )
        reordered = dict(reversed(list(gate_policy_content(policy).items())))
        assert gate_policy_digest(gate_policy_from_content(reordered)) == (
            digest
        )

    def test_digest_sensitive_to_seed_replicates_margin(self):
        digest = gate_policy_digest(gate_policy_from_content(_policy_content()))
        for field, value in (
            ("bootstrap_seed", 20261112),
            ("bootstrap_replicates", 301),
            ("non_inferiority_margin", -0.03),
        ):
            drifted = gate_policy_digest(
                gate_policy_from_content(_policy_content(**{field: value}))
            )
            assert drifted != digest, field

    def test_cross_side_policy_digest_mismatch_rejected(self):
        candidate, baseline = _standard_pair()
        content_a = _policy_content()
        content_b = _policy_content(bootstrap_seed=999)
        candidate = dataclasses.replace(
            candidate,
            policy_snapshot=content_a,
            policy_digest=canonical_digest(content_a),
        )
        baseline = dataclasses.replace(
            baseline,
            policy_snapshot=content_b,
            policy_digest=canonical_digest(content_b),
        )
        with pytest.raises(
            EvaluationValidationError, match="冻结策略摘要不一致"
        ):
            validate_baseline_config(candidate, baseline)

    def test_policy_freeze_tamper_rejected_in_validation(self):
        # 篡改冻结策略内容而保留摘要：重算不一致 -> infrastructure_error
        # 方向（AC15）
        candidate, baseline = _standard_pair()
        drifted = dataclasses.replace(
            baseline,
            policy_snapshot={"mode": "execute"},
            policy_digest=canonical_digest({"mode": "tampered"}),
        )
        with pytest.raises(
            EvaluationValidationError, match="重算不一致"
        ):
            validate_baseline_config(candidate, drifted)

    def test_policy_freeze_requires_content_and_digest_pair(self):
        candidate, baseline = _standard_pair()
        digest_only = dataclasses.replace(baseline, policy_digest="x" * 64)
        with pytest.raises(EvaluationValidationError, match="冻结策略"):
            validate_baseline_config(candidate, digest_only)
        content_only = dataclasses.replace(
            baseline, policy_snapshot={"mode": "execute"}
        )
        with pytest.raises(EvaluationValidationError, match="冻结策略"):
            validate_baseline_config(candidate, content_only)

    async def test_policy_freeze_wired_from_manifest(self):
        # 账本路径：manifest v2 冻结策略快照与独立留存摘要装配进门禁数据
        policy_content = {"mode": "execute", "seed": "abc"}
        manifest_json, manifest_digest = _freeze_v2(
            [("c000", "", (METRIC,))], policy=policy_content
        )
        row, jobs, samples = _row_chain(
            "exp-1", "c000", 0, METRIC, value=True
        )
        ledger = _FakeLedger(
            experiment_row=_experiment_row(manifest_json, manifest_digest),
            rows=[row],
            jobs=jobs,
            samples=samples,
            definitions={(METRIC, "v1"): _definition_row(METRIC, "boolean")},
        )
        data = await collect_gate_data(ledger, "exp-1")
        assert data.policy_snapshot == policy_content
        assert data.policy_digest == canonical_digest(policy_content)

    async def test_tampered_policy_freeze_rejected_at_assembly(self):
        # AC15：篡改冻结策略内容、重算 manifest 摘要但保留 policy_digest_ref
        # -> infrastructure_error 方向拒绝
        manifest_json, manifest_digest = _freeze_v2(
            [("c000", "", (METRIC,))], policy={"mode": "execute"}
        )
        payload = json.loads(manifest_json)
        payload["policy"]["mode"] = "tampered"
        tampered_json = canonical_json(payload)
        forged_digest = canonical_digest(payload)
        row, jobs, samples = _row_chain(
            "exp-1", "c000", 0, METRIC, value=True
        )
        ledger = _FakeLedger(
            experiment_row=_experiment_row(tampered_json, forged_digest),
            rows=[row],
            jobs=jobs,
            samples=samples,
            definitions={(METRIC, "v1"): _definition_row(METRIC, "boolean")},
        )
        with pytest.raises(
            EvaluationValidationError, match="冻结策略摘要"
        ):
            await collect_gate_data(ledger, "exp-1")


# ---------------------------------------------------------------------------
# (c) 跨侧只比策略摘要与可比配置，不比含实验 ID/结果的报告摘要
# ---------------------------------------------------------------------------


class TestCrossSideComparisonScope:
    def test_report_level_differences_do_not_block_pairing(self):
        # 不同实验 ID、报告摘要（frozen_snapshot 内非可比字段）不同仍可配对
        candidate, baseline = _standard_pair()
        shared_content = _policy_content()
        shared_digest = canonical_digest(shared_content)
        candidate = dataclasses.replace(
            candidate,
            experiment_id="exp-candidate-001",
            frozen_snapshot={
                **candidate.frozen_snapshot,
                "report_digest": "report-c" * 8,
            },
            policy_snapshot=shared_content,
            policy_digest=shared_digest,
        )
        baseline = dataclasses.replace(
            baseline,
            experiment_id="exp-baseline-002",
            frozen_snapshot={
                **baseline.frozen_snapshot,
                "report_digest": "report-b" * 8,
            },
            policy_snapshot=shared_content,
            policy_digest=shared_digest,
        )
        assert (
            candidate.experiment_id != baseline.experiment_id
        )
        assert (
            candidate.frozen_snapshot["report_digest"]
            != baseline.frozen_snapshot["report_digest"]
        )
        validate_baseline_config(candidate, baseline)
        conclusion = _evaluate_pair(candidate, baseline)
        metric = _metric_report(conclusion, METRIC)
        assert metric.paired_cases == 3
        assert metric.non_inferiority_ok is True


# ---------------------------------------------------------------------------
# (d) case_id UTF-8 字节序排列配对差值，乱序输入下界一致
# ---------------------------------------------------------------------------


class TestPairingOrder:
    def test_domain_explicit_byte_order_matches_default(self):
        diffs = {"b": (1.0,), "a": (-0.5,), "c": (0.25,)}
        default = paired_bootstrap_ci_lower(
            diffs, seed=7, replicates=100
        )
        explicit = paired_bootstrap_ci_lower(
            diffs, seed=7, replicates=100,
            ordered_cases=["a", "b", "c"],
        )
        assert explicit == default

    def test_domain_explicit_order_drives_resampling_pool(self, monkeypatch):
        # 显式配对序列是重采样池构造顺序（字节序排列是承载语义的调用方
        # 责任）：replicates=1、case_count=2 时共 2 次抽簇，下界即该轮
        # 统计量，脚本化 RNG 使两种顺序结果可区分（-1.0 vs 1.0）
        import app.domain.evaluation.gate_stats as gate_stats

        class _ScriptedRandom:
            def __init__(self, script):
                self._draws = iter(script)

            def randrange(self, n):
                return next(self._draws)

        monkeypatch.setattr(
            gate_stats.random,
            "Random",
            lambda seed: _ScriptedRandom([1, 1]),
        )
        lower_ab = paired_bootstrap_ci_lower(
            {"a": (1.0,), "b": (-1.0,)}, seed=0, replicates=1,
            ordered_cases=["a", "b"],
        )
        monkeypatch.setattr(
            gate_stats.random,
            "Random",
            lambda seed: _ScriptedRandom([1, 1]),
        )
        lower_ba = paired_bootstrap_ci_lower(
            {"a": (1.0,), "b": (-1.0,)}, seed=0, replicates=1,
            ordered_cases=["b", "a"],
        )
        assert lower_ab == -1.0
        assert lower_ba == 1.0

    def test_domain_ordered_cases_must_match_case_set(self):
        diffs = {"a": (1.0,), "b": (0.0,), "c": (0.5,)}
        with pytest.raises(ValueError):
            paired_bootstrap_ci_lower(
                diffs, seed=1, replicates=10, ordered_cases=["a", "b"]
            )
        with pytest.raises(ValueError):
            paired_bootstrap_ci_lower(
                diffs, seed=1, replicates=10,
                ordered_cases=["a", "b", "c", "d"],
            )
        with pytest.raises(ValueError):
            paired_bootstrap_ci_lower(
                diffs, seed=1, replicates=10,
                ordered_cases=["a", "a", "b", "c"],
            )

    def test_lower_bound_invariant_to_input_order(self):
        # 同一数据集按不同 case_id 输入顺序装配：乱序输入下界一致
        forward_values = {
            "case-0": {METRIC: 1.0},
            "case-1": {METRIC: 0.0},
            "case-2": {METRIC: 1.0},
        }
        reverse_values = {
            "case-2": {METRIC: 1.0},
            "case-1": {METRIC: 0.0},
            "case-0": {METRIC: 1.0},
        }
        baseline_forward = _build_side(
            experiment_id="exp-b", metrics=(METRIC,),
            case_values={
                "case-0": {METRIC: 0.0},
                "case-1": {METRIC: 1.0},
                "case-2": {METRIC: 0.5},
            },
        )
        baseline_reverse = _build_side(
            experiment_id="exp-b", metrics=(METRIC,),
            case_values={
                "case-2": {METRIC: 0.5},
                "case-1": {METRIC: 1.0},
                "case-0": {METRIC: 0.0},
            },
        )
        candidate_forward = _build_side(
            experiment_id="exp-c", metrics=(METRIC,),
            case_values=forward_values,
        )
        candidate_reverse = _build_side(
            experiment_id="exp-c", metrics=(METRIC,),
            case_values=reverse_values,
        )
        forward = _evaluate_pair(candidate_forward, baseline_forward)
        reverse = _evaluate_pair(candidate_reverse, baseline_reverse)
        metric_forward = _metric_report(forward, METRIC)
        metric_reverse = _metric_report(reverse, METRIC)
        assert metric_forward.bootstrap_ci_lower is not None
        assert (
            metric_forward.bootstrap_ci_lower
            == metric_reverse.bootstrap_ci_lower
        )
        assert metric_forward.paired_cases == metric_reverse.paired_cases


# ---------------------------------------------------------------------------
# (e) 每指标独立重置策略种子
# ---------------------------------------------------------------------------


class TestPerMetricSeedIndependence:
    def _policy(self):
        return gate_policy_from_content(
            _policy_content(
                required_metrics={ALPHA: 0.0, BETA: 0.0},
                coverage_metrics=[ALPHA, BETA],
            )
        )

    def _two_metric_pair(self, *, include_alpha=True):
        candidate_values = {
            "case-0": {ALPHA: 1.0, BETA: 0.2},
            "case-1": {ALPHA: 0.0, BETA: 0.8},
            "case-2": {ALPHA: 1.0, BETA: 0.5},
        }
        if not include_alpha:
            candidate_values = {
                case_id: {BETA: values[BETA]}
                for case_id, values in candidate_values.items()
            }
        baseline_values = {
            "case-0": {ALPHA: 0.0, BETA: 1.0},
            "case-1": {ALPHA: 0.0, BETA: 1.0},
            "case-2": {ALPHA: 0.0, BETA: 1.0},
        }
        candidate = _build_side(
            experiment_id="exp-c",
            metrics=(ALPHA, BETA) if include_alpha else (BETA,),
            case_values=candidate_values,
        )
        baseline = _build_side(
            experiment_id="exp-b",
            metrics=(ALPHA, BETA),
            case_values=baseline_values,
        )
        return candidate, baseline

    def test_beta_lower_independent_of_alpha_presence(self):
        # 两指标同数据不同值：beta 的下界不因 alpha 是否先求值（共用
        # 顺序化随机流）而产生耦合
        s1 = _evaluate_pair(
            *self._two_metric_pair(include_alpha=True),
            policy=self._policy(),
        )
        s2 = _evaluate_pair(
            *self._two_metric_pair(include_alpha=False),
            policy=self._policy(),
        )
        beta1 = _metric_report(s1, BETA)
        beta2 = _metric_report(s2, BETA)
        assert beta1.bootstrap_ci_lower is not None
        assert beta1.paired_cases == beta2.paired_cases == 3
        assert beta1.bootstrap_ci_lower == beta2.bootstrap_ci_lower

    def test_each_metric_derives_distinct_seed(self, monkeypatch):
        # 每指标独立重置策略种子：同策略下两指标的 bootstrap 种子不同，
        # 且派生确定（同数据复算种子一致）
        import app.application.evaluation_gate as gate_module

        real_lower = gate_module.paired_bootstrap_ci_lower
        recorded: list[int] = []

        def spy(case_differences, *, seed, replicates, **kwargs):
            recorded.append(seed)
            return real_lower(
                case_differences, seed=seed, replicates=replicates,
                **kwargs,
            )

        monkeypatch.setattr(
            gate_module, "paired_bootstrap_ci_lower", spy
        )
        _evaluate_pair(
            *self._two_metric_pair(include_alpha=True),
            policy=self._policy(),
        )
        assert len(recorded) == 2
        first_run_seeds = list(recorded)
        assert first_run_seeds[0] != first_run_seeds[1]
        recorded.clear()
        _evaluate_pair(
            *self._two_metric_pair(include_alpha=True),
            policy=self._policy(),
        )
        assert recorded == first_run_seeds


# ---------------------------------------------------------------------------
# (f) 任一侧指标不完整 -> 实际完整配对数、null 下界与结论（AC28）
# ---------------------------------------------------------------------------


class TestIncompleteSideRules:
    def test_baseline_incomplete_reports_null_lower(self):
        # AC28：双侧各 3 例、配对下限 2、基线缺一例 -> 配对数 2、
        # 下界与非劣结论均为 null，候选无独立失败则 inconclusive
        candidate = _build_side(
            experiment_id="exp-c",
            metrics=(METRIC,),
            case_values={
                "case-0": {METRIC: 1.0},
                "case-1": {METRIC: 1.0},
                "case-2": {METRIC: 1.0},
            },
        )
        baseline = _build_side(
            experiment_id="exp-b",
            metrics=(METRIC,),
            case_values={
                "case-0": {METRIC: _MISSING},
                "case-1": {METRIC: 1.0},
                "case-2": {METRIC: 1.0},
            },
        )
        conclusion = _evaluate_pair(candidate, baseline)
        metric = _metric_report(conclusion, METRIC)
        assert metric.paired_cases == 2
        assert metric.bootstrap_ci_lower is None
        assert metric.non_inferiority_ok is None
        assert conclusion.state == INCONCLUSIVE
        assert any(
            reason.startswith("evidence_missing")
            for reason in conclusion.reasons
        )
        assert not any(
            reason.startswith("non_inferiority_unproven")
            for reason in conclusion.reasons
        )

    def test_candidate_incomplete_does_not_pair_complete_subset(self):
        # 候选缺一例、基线完整：配对下限已达到（2 >= 2）也不得只配完整
        # 子集计算下界——下界与非劣结论 null
        candidate = _build_side(
            experiment_id="exp-c",
            metrics=(METRIC,),
            case_values={
                "case-0": {METRIC: _MISSING},
                "case-1": {METRIC: 1.0},
                "case-2": {METRIC: 1.0},
            },
        )
        baseline = _build_side(
            experiment_id="exp-b",
            metrics=(METRIC,),
            case_values={
                "case-0": {METRIC: 1.0},
                "case-1": {METRIC: 1.0},
                "case-2": {METRIC: 1.0},
            },
        )
        conclusion = _evaluate_pair(candidate, baseline)
        metric = _metric_report(conclusion, METRIC)
        assert metric.paired_cases == 2
        assert metric.bootstrap_ci_lower is None
        assert metric.non_inferiority_ok is None
        assert conclusion.state == INCONCLUSIVE
        assert any(
            reason.startswith("evidence_missing")
            for reason in conclusion.reasons
        )

    def test_incomplete_with_insufficient_pairs_reports_both_reasons(self):
        # 不完整且完整配对数不足：evidence_missing 与 insufficient_data
        # 均单列（实际完整配对数入原因文本）
        candidate = _build_side(
            experiment_id="exp-c",
            metrics=(METRIC,),
            case_values={
                "case-0": {METRIC: 1.0},
                "case-1": {METRIC: _MISSING},
                "case-2": {METRIC: _MISSING},
            },
        )
        baseline = _build_side(
            experiment_id="exp-b",
            metrics=(METRIC,),
            case_values={
                "case-0": {METRIC: 1.0},
                "case-1": {METRIC: 1.0},
                "case-2": {METRIC: 1.0},
            },
        )
        conclusion = _evaluate_pair(candidate, baseline)
        metric = _metric_report(conclusion, METRIC)
        assert metric.paired_cases == 1
        assert metric.bootstrap_ci_lower is None
        assert metric.non_inferiority_ok is None
        assert any(
            reason.startswith("evidence_missing")
            for reason in conclusion.reasons
        )
        assert any(
            reason.startswith("insufficient_data:paired")
            for reason in conclusion.reasons
        )


# ---------------------------------------------------------------------------
# (g) 基线低分不阻断候选
# ---------------------------------------------------------------------------


class TestBaselineLowScore:
    def test_baseline_low_scores_do_not_block_candidate(self):
        candidate = _build_side(
            experiment_id="exp-c",
            metrics=(METRIC,),
            case_values={
                "case-0": {METRIC: 1.0},
                "case-1": {METRIC: 1.0},
                "case-2": {METRIC: 1.0},
            },
        )
        baseline = _build_side(
            experiment_id="exp-b",
            metrics=(METRIC,),
            case_values={
                "case-0": {METRIC: 0.0},
                "case-1": {METRIC: 0.0},
                "case-2": {METRIC: 0.0},
            },
        )
        conclusion = _evaluate_pair(candidate, baseline)
        metric = _metric_report(conclusion, METRIC)
        assert conclusion.state == GATE_PASS
        assert metric.paired_cases == 3
        assert metric.non_inferiority_ok is True
        assert metric.bootstrap_ci_lower == pytest.approx(1.0)
        assert not any(
            reason.startswith("non_inferiority_unproven")
            or reason.startswith("threshold_below")
            for reason in conclusion.reasons
        )


# ---------------------------------------------------------------------------
# (h) T11/AC08：T10 夹具 100 例真实编排 compare（同策略配对 100、下界 0）
# ---------------------------------------------------------------------------


class TestGateSmokeCompareContract:
    async def test_equivalent_all_success_pair_paired_100_lower_zero(
        self, tmp_path,
    ):
        """等价全成功：先真实编排基线，再同策略编排候选（两个不同 ID），
        compare CLI 同契约（双侧账本路径）配对 100、差值下界 0、
        gate_pass/0；run --policy --baseline-id 同装配（候选报告路径 +
        基线账本路径）配对数与下界一致。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        fixture = gfx.build_gate_smoke_fixture()
        base_run = await gfx.run_orchestrated_experiment(
            store, fixture, name="cmp-baseline",
        )
        cand_run = await gfx.run_orchestrated_experiment(
            store, fixture, name="cmp-candidate",
        )
        assert cand_run["experiment_id"] != base_run["experiment_id"]
        policy = gate_policy_from_content(fixture["policy_content"])
        # compare CLI 同契约：双侧账本路径
        cand = await collect_gate_data(store, cand_run["experiment_id"])
        base = await collect_gate_data(store, base_run["experiment_id"])
        conclusion = await EvaluationGate().evaluate(GateEvaluationRequest(
            candidate=cand, baseline=base, policy=policy,
        ))
        assert conclusion.state == GATE_PASS
        assert (
            GATE_STATE_EXIT_CODES[conclusion.state] == 0
        )
        assert conclusion.experiment_id == cand_run["experiment_id"]
        assert conclusion.baseline_experiment_id == base_run["experiment_id"]
        metric = conclusion.metrics[0]
        assert metric.paired_cases == 100
        assert metric.bootstrap_ci_lower == pytest.approx(0.0)
        assert metric.non_inferiority_ok is True
        assert metric.macro_value == pytest.approx(1.0)
        # run --policy --baseline-id 同装配：候选报告路径 + 基线账本路径
        metric_kinds = await metric_value_kinds_from_definitions(
            store, [(gfx.METRIC, "v1")],
        )
        scores = await collect_experiment_scores(
            store, cand_run["experiment_id"]
        )
        cand_report_data = gate_data_from_report(
            cand_run["report"], cand_run["dataset"], scores,
            metric_value_kinds=metric_kinds,
        )
        conclusion2 = await EvaluationGate().evaluate(GateEvaluationRequest(
            candidate=cand_report_data, baseline=base, policy=policy,
        ))
        assert conclusion2.state == GATE_PASS
        metric2 = conclusion2.metrics[0]
        assert metric2.paired_cases == metric.paired_cases == 100
        assert metric2.bootstrap_ci_lower == pytest.approx(
            metric.bootstrap_ci_lower
        )
        assert metric2.non_inferiority_ok is True


# ---------------------------------------------------------------------------
# (i) T11/AC08：0.90 通过 / 0.89 失败两组单边 run --policy（全局分母 100）
# ---------------------------------------------------------------------------


class TestGateSmokeThresholdBoundaryRuns:
    async def _threshold_run(self, tmp_path, fail_count):
        """真实编排单边实验：fail_count 个非安全失败（安全用例成功），
        直接运行路径（CLI run --policy 同装配）与账本路径双判定。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        fixture = gfx.build_gate_smoke_fixture()
        failed = {f"case-{index:04d}" for index in range(1, 1 + fail_count)}
        outcomes = {
            (f"case-{index:04d}", 0): (
                gfx.OUTCOME_BUSINESS_FAILURE
                if f"case-{index:04d}" in failed
                else gfx.OUTCOME_SUCCESS
            )
            for index in range(100)
        }
        run = await gfx.run_orchestrated_experiment(
            store, fixture, name=f"threshold-{fail_count}",
            slot_outcomes=outcomes,
        )
        policy = gate_policy_from_content(fixture["policy_content"])
        direct = await gfx.evaluate_direct_run(
            store, run["report"], run["dataset"], policy,
            run["evaluator_keys"],
        )
        ledger = await gfx.evaluate_experiment_gate(
            store, run["experiment_id"], policy,
        )
        return direct, ledger

    async def test_macro_threshold_090_passes_single_sided_run(self, tmp_path):
        """10 个非安全失败（均值 0.90 达阈值）：单边 run --policy（不带
        基线、不做非劣比较）gate_pass/0，全局分母 100，账本路径一致。"""
        direct, ledger = await self._threshold_run(tmp_path, 10)
        assert direct["state"] == GATE_PASS
        assert direct["exit_code"] == 0
        assert direct["raw_exit_code"] is None
        assert direct["reasons"] == []
        metric = direct["conclusion"].metrics[0]
        assert metric.macro_value == pytest.approx(0.9)
        # 全局分母 100：三类覆盖均满
        assert metric.valid_value_coverage == pytest.approx(1.0)
        assert metric.decidable_coverage == pytest.approx(1.0)
        assert metric.complete_case_coverage == pytest.approx(1.0)
        # 账本路径一致
        assert ledger["state"] == GATE_PASS
        assert ledger["exit_code"] == 0
        assert ledger["raw_exit_code"] is None

    async def test_macro_threshold_089_fails_single_sided_run(self, tmp_path):
        """11 个非安全失败（均值 0.89 低于阈值）：单边 run --policy
        gate_fail/1（threshold_below），全局分母 100，账本路径一致。"""
        direct, ledger = await self._threshold_run(tmp_path, 11)
        assert direct["state"] == GATE_FAIL
        assert direct["exit_code"] == 1
        assert direct["raw_exit_code"] is None
        metric = direct["conclusion"].metrics[0]
        assert metric.macro_value == pytest.approx(0.89)
        assert metric.valid_value_coverage == pytest.approx(1.0)
        assert metric.decidable_coverage == pytest.approx(1.0)
        assert metric.complete_case_coverage == pytest.approx(1.0)
        assert any(
            reason.startswith("threshold_below:agent.task_success")
            for reason in direct["reasons"]
        )
        # 账本路径一致
        assert ledger["state"] == GATE_FAIL
        assert ledger["exit_code"] == 1
