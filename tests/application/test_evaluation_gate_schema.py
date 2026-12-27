# app.application.evaluation_gate 报告与 CLI 序列化契约用例（plan T9，
# spec 9.2 / Data Model 第 3 条 / Error Handling / UI Design 空值约束）。
#
# TDD 严格 RED -> GREEN；本文件覆盖 plan T9 S1 全部要点：
# - (a) v2 报告含 schema_version=2（CLI --json 顶层同样携带）、全部原因码
#   可序列化（spec Error Handling 七码位 + 本轮新增 data_integrity/
#   slot_rerun_exhausted/insufficient_data:safety_slice 类）、槽位计数、
#   三类覆盖（AC18）；
# - (b) 三类覆盖分母 0 -> JSON null，兼容序列化不得显示为 0 或 pass
#   （AC01/AC18）；
# - (c) macro_value 未完整为 null（AC03/AC13）；
# - (d) CLI 退出码 0/1/2/3 不变（gate_pass/gate_fail/infrastructure_error/
#   inconclusive）；
# - (e) 旧实验（v1 manifest）仅供查看、门禁 inconclusive legacy_manifest。
from __future__ import annotations

import asyncio
import json

import pytest

import app.application.evaluation_gate as evaluation_gate
from app.application.evaluation_experiment import (
    ExperimentItemRecord,
    ExperimentRunReport,
)
from app.application.evaluation_gate import (
    GATE_FAIL,
    GATE_PASS,
    GATE_REPORT_SCHEMA_VERSION,
    GATE_STATE_EXIT_CODES,
    INFRASTRUCTURE_ERROR,
    INCONCLUSIVE,
    EvaluationGate,
    GateConclusion,
    GateEvaluationRequest,
    GateMetricReport,
    GateScore,
    collect_gate_data,
    gate_data_from_report,
    gate_policy_from_content,
)
from app.domain.evaluation.models import DatasetCase, DatasetManifest
from app.interfaces.cli.commands import evaluate as evaluate_cmd
from app.interfaces.cli.main import main

METRIC = "agent.task_success"


# ---------------------------------------------------------------------------
# 测试材料（序列化单元 + 行为级最小实验材料）
# ---------------------------------------------------------------------------


def _metric(**overrides) -> GateMetricReport:
    fields = dict(
        metric_name=METRIC,
        threshold=0.9,
        macro_value=1.0,
        denominator=2,
        passed_count=2,
        value_count=2,
        coverage=1.0,
        wilson_ci=(0.5, 1.0),
        gate_eligible=True,
        advisory_only=False,
        business_failures=0,
        judge_errors=0,
        paired_cases=None,
        bootstrap_ci_lower=None,
        non_inferiority_ok=None,
        valid_value_coverage=1.0,
        decidable_coverage=1.0,
        complete_case_coverage=1.0,
        required=True,
    )
    fields.update(overrides)
    return GateMetricReport(**fields)


def _conclusion(reasons=(), metrics=(), state=INCONCLUSIVE) -> GateConclusion:
    return GateConclusion(
        state=state,
        reasons=tuple(reasons),
        metrics=tuple(metrics),
        policy_version="default-v1",
        insufficient_data=state == INCONCLUSIVE,
        experiment_id="exp-1",
        baseline_experiment_id=None,
        delivery_status_counts={},
    )


def _run_gate(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _case(
    case_id: str,
    *,
    applicability: dict | None = None,
) -> DatasetCase:
    return DatasetCase(
        case_id=case_id,
        input={"message": "hello"},
        target_kind="agent_run",
        slice="",
        expected_output="ok",
        no_answer=False,
        metric_applicability=applicability,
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


def _score(metric_name: str, value, *, status: str = "value") -> GateScore:
    return GateScore(
        metric_name=metric_name,
        status=status,
        value=value,
        passed=value if isinstance(value, bool) and status == "value" else None,
        provenance="automatic",
    )


def _report(
    items: tuple[ExperimentItemRecord, ...],
    metrics: tuple[str, ...],
) -> ExperimentRunReport:
    return ExperimentRunReport(
        experiment_id="exp-1",
        mode="execute",
        name="gate-it",
        frozen_snapshot={
            "mode": "execute",
            "dataset_hash": "a" * 64,
            "judge_config_hash": "j" * 64,
            "evaluator_set_hash": "e" * 64,
        },
        metrics=metrics,
        items=items,
    )


def _narrow_policy(**policy_overrides):
    content = {
        "schema_version": "1",
        "policy_version": "schema-v1",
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
    content.update(policy_overrides)
    return gate_policy_from_content(content)


def _evaluate(report, dataset, scores, **policy_overrides) -> GateConclusion:
    return _run_gate(
        EvaluationGate().evaluate(
            GateEvaluationRequest(
                candidate=gate_data_from_report(report, dataset, scores),
                policy=_narrow_policy(**policy_overrides),
            )
        )
    )


# ---------------------------------------------------------------------------
# (a) v2 报告 schema_version=2 与原因码可序列化
# ---------------------------------------------------------------------------


class TestV2SchemaVersion:
    def test_conclusion_to_mapping_has_schema_version_two(self):
        mapping = _conclusion(reasons=("legacy_manifest",)).to_mapping()
        assert mapping["schema_version"] == "2"
        assert GATE_REPORT_SCHEMA_VERSION == "2"
        # 序列化契约：整份 mapping 必须 JSON 可 dump
        json.dumps(mapping, ensure_ascii=False)

    def test_metric_report_keeps_slot_counts_and_coverage_triplet(self):
        mapping = _metric().to_mapping()
        # 槽位计数（AC18）
        assert mapping["denominator"] == 2
        assert mapping["passed_count"] == 2
        assert mapping["value_count"] == 2
        # 三类覆盖
        assert mapping["valid_value_coverage"] == 1.0
        assert mapping["decidable_coverage"] == 1.0
        assert mapping["complete_case_coverage"] == 1.0


# spec Error Handling 全部码位 + plan 本轮新增码位（S3 盘点清单的测试锁定）
REQUIRED_SPEC_REASON_CODES = (
    "missing_slot",
    "advisory_only",
    "slice_unknown",
    "legacy_manifest",
    "not_comparable",
    "evidence_missing",
    "low_coverage",
    "data_integrity",
    "slot_rerun_exhausted",
)

# 门禁实际产出的原因串（构造与消费两侧同一词汇，序列化后原样保留）
PRODUCED_REASON_CASES = [
    (INCONCLUSIVE, "missing_metric:kb.recall_at_5"),
    (INCONCLUSIVE, "no_applicable_cases:agent.task_success"),
    (INCONCLUSIVE, "advisory_only_metric:agent.task_success"),
    (INCONCLUSIVE, "legacy_manifest"),
    (INCONCLUSIVE, "evidence_missing:agent.task_success（有效 1/2，可判定 1/2）"),
    (
        INCONCLUSIVE,
        "evidence_missing:agent.task_success（基线侧证据不完整，完整配对 3）",
    ),
    (INCONCLUSIVE, "insufficient_data:paired:agent.task_success（1 < 100）"),
    (INCONCLUSIVE, "insufficient_data:total_cases（1 < 100）"),
    (INCONCLUSIVE, "insufficient_data:key_slice:pay（1 < 10）"),
    (INCONCLUSIVE, "insufficient_data:safety_slice:safety"),
    (
        INFRASTRUCTURE_ERROR,
        "data_integrity:agent.task_success（数值槽位收到布尔 true）",
    ),
    (
        INCONCLUSIVE,
        "slot_rerun_exhausted:agent.task_success（2 个槽位重跑额度耗尽"
        "仍未判定，上限 2）",
    ),
    (INFRASTRUCTURE_ERROR, "judge_error:agent.task_success"),
    (INFRASTRUCTURE_ERROR, "item_error:agent.task_success"),
    (GATE_FAIL, "threshold_below:agent.task_success（0.5000 < 0.9）"),
    (GATE_FAIL, "safety_case_failed:c000:agent.task_success"),
    (INCONCLUSIVE, "safety_case_advisory:c000:agent.task_success"),
    (
        INCONCLUSIVE,
        "non_inferiority_unproven:agent.task_success（CI 下界 -0.0300 < -0.02）",
    ),
]


class TestReasonCodeSerialization:
    @pytest.mark.parametrize(
        "state,reason", PRODUCED_REASON_CASES, ids=[r for _s, r in PRODUCED_REASON_CASES]
    )
    def test_produced_reason_code_serializes(self, state, reason):
        mapping = _conclusion(reasons=(reason,), state=state).to_mapping()
        assert reason in mapping["reasons"]
        payload = json.loads(json.dumps(mapping, ensure_ascii=False))
        assert reason in payload["reasons"]

    def test_spec_reason_code_inventory_covers_error_handling(self):
        """S3 盘点：spec Error Handling 全部码位可产出或标注为预留。"""
        inventory = evaluation_gate.REASON_CODE_INVENTORY
        for code in REQUIRED_SPEC_REASON_CODES:
            assert code in inventory, f"spec 码位缺少载体登记: {code}"
        prefixes = {
            value
            for name, value in vars(evaluation_gate).items()
            if name.startswith("REASON_PREFIX_")
        }
        for code, carrier in inventory.items():
            if carrier.startswith("reason:"):
                head = carrier[len("reason:"):].split(":")[0]
                assert head in prefixes, f"{code}: 载体前缀未定义: {head}"
            elif carrier.startswith("error:"):
                assert hasattr(
                    evaluation_gate, carrier.split(":", 1)[1]
                ), f"{code}: 错误载体不存在: {carrier}"
            else:
                # 预留码位：不得定义为可产出原因
                assert carrier.startswith("reserved:"), (
                    f"{code}: 非法载体 {carrier!r}（reason:/error:/reserved:）"
                )
                assert f"REASON_PREFIX_{code.upper()}" not in vars(
                    evaluation_gate
                ), f"{code}: 预留码位不得产出"


# ---------------------------------------------------------------------------
# (b) 三类覆盖分母 0 -> JSON null；兼容序列化不得显示为 0 或 pass
# ---------------------------------------------------------------------------


class TestNullSemantics:
    def test_zero_denominator_coverage_serializes_as_null(self):
        mapping = _metric(
            denominator=0,
            passed_count=0,
            value_count=0,
            coverage=None,
            wilson_ci=None,
            valid_value_coverage=None,
            decidable_coverage=None,
            complete_case_coverage=None,
        ).to_mapping()
        assert mapping["coverage"] is None
        assert mapping["valid_value_coverage"] is None
        assert mapping["decidable_coverage"] is None
        assert mapping["complete_case_coverage"] is None
        text = json.dumps(mapping, ensure_ascii=False)
        for field in (
            "coverage",
            "valid_value_coverage",
            "decidable_coverage",
            "complete_case_coverage",
        ):
            assert f'"{field}": null' in text
            # 兼容约束（AC01/AC18）：不得把 null 显示为 0
            assert f'"{field}": 0' not in text
            assert f'"{field}": 0.0' not in text

    def test_gate_zero_applicable_denominator_is_inconclusive_not_pass(self):
        # 行为级：manifest 声明该指标不适用 -> 分母 0、覆盖 null、结论
        # 不得是 gate_pass（"兼容序列化不得显示为 0 或 pass"）
        items = (_item("c000", sample_ids=("s0",)),)
        scores = {"s0": {METRIC: _score(METRIC, True)}}
        dataset = _manifest(
            (_case("c000", applicability={METRIC: False}),)
        )
        conclusion = _evaluate(_report(items, (METRIC,)), dataset, scores)
        assert conclusion.state == INCONCLUSIVE
        mapping = conclusion.to_mapping()
        report = mapping["metrics"][0]
        assert report["denominator"] == 0
        assert report["coverage"] is None
        assert report["valid_value_coverage"] is None
        assert report["decidable_coverage"] is None
        assert report["complete_case_coverage"] is None
        assert any(
            reason.startswith("no_applicable_cases")
            for reason in mapping["reasons"]
        )

    def test_macro_value_null_when_case_incomplete(self):
        # (c) AC03/AC13：case 内任一计划重复不可判定 -> 该 case 不产出
        # 正式均值；全部 case 不完整 -> macro_value null（非 0）
        items = (
            _item("c000", replicate=0, sample_ids=("s0",)),
            _item("c000", replicate=1, sample_ids=("s1",)),
        )
        scores = {
            "s0": {METRIC: _score(METRIC, True)},
            "s1": {METRIC: _score(METRIC, None, status="skipped")},
        }
        dataset = _manifest((_case("c000"),))
        conclusion = _evaluate(_report(items, (METRIC,)), dataset, scores)
        mapping = conclusion.to_mapping()
        report = mapping["metrics"][0]
        assert report["macro_value"] is None
        assert report["denominator"] == 2
        assert report["valid_value_coverage"] == 0.5
        text = json.dumps(mapping, ensure_ascii=False)
        assert '"macro_value": null' in text
        assert '"macro_value": 0' not in text

    def test_unpaired_bootstrap_fields_serialize_null(self):
        mapping = _metric(
            paired_cases=2,
            bootstrap_ci_lower=None,
            non_inferiority_ok=None,
        ).to_mapping()
        assert mapping["bootstrap_ci_lower"] is None
        assert mapping["non_inferiority_ok"] is None
        text = json.dumps(mapping, ensure_ascii=False)
        assert '"bootstrap_ci_lower": null' in text
        assert '"non_inferiority_ok": null' in text


# ---------------------------------------------------------------------------
# (d) CLI 退出码 0/1/2/3 不变
# ---------------------------------------------------------------------------


class TestExitCodesUnchanged:
    def test_gate_state_exit_codes_mapping_unchanged(self):
        assert GATE_STATE_EXIT_CODES == {
            GATE_PASS: 0,
            GATE_FAIL: 1,
            INFRASTRUCTURE_ERROR: 2,
            INCONCLUSIVE: 3,
        }


class FakeRunner:
    def __init__(self):
        self.calls = []

    async def execute(self, request):
        self.calls.append(("execute", request))
        return ExperimentRunReport(
            experiment_id="exp-1",
            mode="execute",
            name="nightly",
            frozen_snapshot={},
            metrics=(METRIC,),
            items=(),
        )

    async def replay(self, request):
        self.calls.append(("replay", request))
        return ExperimentRunReport(
            experiment_id="exp-1",
            mode="replay",
            name="nightly",
            frozen_snapshot={},
            metrics=(METRIC,),
            items=(),
        )


class FakeStore:
    async def query_results_page(self, **kwargs):
        return [], None

    async def get_job(self, job_id):
        return {"sample_id": f"sample-{job_id}"}


class FakeService:
    async def list_results(self, **kwargs):
        from app.application.evaluation_service import ResultsPage

        return ResultsPage(items=(), next_cursor=None)


class FakeGate:
    def __init__(self, conclusion):
        self._conclusion = conclusion

    async def evaluate(self, request):
        import dataclasses

        return dataclasses.replace(
            self._conclusion,
            delivery_status_counts=dict(request.delivery_status_counts),
        )


class FakeRuntime:
    def __init__(self, *, runner=None, store=None, service=None, gate=None):
        self.experiment_runner = runner
        self.store = store
        self.service = service
        self.gate = gate


def _install_runtime(monkeypatch, runtime):
    monkeypatch.setattr(
        evaluate_cmd, "_load_evaluation_runtime", lambda **kwargs: runtime
    )


def _write_manifest(tmp_path) -> str:
    from app.application.evaluation_dataset import compute_dataset_hash

    content = {
        "schema_version": "1",
        "dataset_id": "ds-schema",
        "dataset_version": "v1",
        "target_kind": "agent_run",
        "cases": [
            {"case_id": "c000", "input": {"message": "hi"},
             "target_kind": "agent_run", "expected_output": "ok",
             "allowed_side_effects": []}
        ],
    }
    content["dataset_hash"] = compute_dataset_hash(content)
    dataset_dir = tmp_path / "ds-schema"
    dataset_dir.mkdir(parents=True, exist_ok=True)
    (dataset_dir / "manifest.json").write_text(
        json.dumps(content, ensure_ascii=False), encoding="utf-8"
    )
    return str(dataset_dir)


def _write_policy(tmp_path) -> str:
    path = tmp_path / "gate-policy.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": "1",
                "policy_version": "default-v1",
                "required_metrics": {METRIC: 0.90},
                "coverage_metrics": [METRIC],
                "safety_slices": [],
                "key_slices": [],
                "non_inferiority_margin": -0.02,
                "min_cases": 1,
                "min_paired_cases": 1,
                "min_key_slice_cases": 1,
                "bootstrap_replicates": 300,
                "bootstrap_seed": 20261111,
            }
        ),
        encoding="utf-8",
    )
    return str(path)


def _run_argv(dataset: str, policy: str):
    return [
        "evaluate", "run",
        "--dataset", dataset,
        "--name", "nightly",
        "--evaluator", f"{METRIC}@v1",
        "--policy", policy,
    ]


@pytest.mark.parametrize(
    "state,expected_code",
    [
        (GATE_PASS, 0),
        (GATE_FAIL, 1),
        (INFRASTRUCTURE_ERROR, 2),
        (INCONCLUSIVE, 3),
    ],
)
def test_cli_exit_codes_follow_gate_state(
    monkeypatch, tmp_path, state, expected_code, capsys
):
    runtime = FakeRuntime(
        runner=FakeRunner(),
        store=FakeStore(),
        service=FakeService(),
        gate=FakeGate(_conclusion(state=state)),
    )
    _install_runtime(monkeypatch, runtime)
    code = main(_run_argv(_write_manifest(tmp_path), _write_policy(tmp_path)))
    assert code == expected_code


def test_cli_json_top_level_schema_version_two(monkeypatch, tmp_path, capsys):
    runtime = FakeRuntime(
        runner=FakeRunner(),
        store=FakeStore(),
        service=FakeService(),
        gate=FakeGate(_conclusion(state=INCONCLUSIVE, reasons=("legacy_manifest",))),
    )
    _install_runtime(monkeypatch, runtime)
    code = main(_run_argv(_write_manifest(tmp_path), _write_policy(tmp_path)))
    assert code == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == "2"
    assert payload["state"] == INCONCLUSIVE


# ---------------------------------------------------------------------------
# (e) 旧实验（v1 manifest）仅供查看、门禁 inconclusive legacy_manifest
# ---------------------------------------------------------------------------


class FakeLegacyLedger:
    """compare 账本 fake：v1 manifest（仅 case_ids）的实验行 + 结果分页。"""

    def __init__(self, *, experiment_row, rows=(), jobs=None, samples=None):
        self.experiment_row = experiment_row
        self._rows = list(rows)
        self._jobs = dict(jobs or {})
        self._samples = dict(samples or {})

    async def query_results_page(self, **kwargs):
        return list(self._rows), None

    async def get_job(self, job_id):
        return self._jobs.get(job_id, {})

    async def load_sample(self, sample_id):
        return self._samples.get(sample_id, {})

    async def get_experiment(self, experiment_id):
        return dict(self.experiment_row)


def test_v1_manifest_experiment_is_view_only_inconclusive_legacy():
    manifest_json = json.dumps({
        "schema_version": "1",
        "dataset_id": "ds-1",
        "dataset_version": "v1",
        "dataset_hash": "a" * 64,
        "target_kind": "agent_run",
        "case_ids": ["c000"],
    })
    ledger = FakeLegacyLedger(
        experiment_row={
            "experiment_id": "exp-legacy",
            "dataset_hash": "a" * 64,
            "evaluator_set_hash": "e" * 64,
            "target_config_hash": "t" * 64,
            "manifest_json": manifest_json,
            "manifest_digest": "",
        },
        rows=[{
            "result_id": "c000-0",
            "job_id": "job-c000-0",
            "metric_name": METRIC,
            "status": "value",
            "typed_value": True,
            "passed": True,
            "provenance": "automatic",
        }],
        jobs={"job-c000-0": {
            "sample_id": "sample-c000-0",
            "definition_id": METRIC,
            "definition_version": "v1",
        }},
        samples={"sample-c000-0": {
            "producer_event_id": "experiment:exp-legacy:c000#r0:root",
        }},
    )
    data = _run_gate(collect_gate_data(ledger, "exp-legacy"))
    # 旧实验仅供查看：契约完整性不可证明
    assert data.legacy_manifest is True
    policy = _narrow_policy()
    conclusion = _run_gate(
        EvaluationGate().evaluate(
            GateEvaluationRequest(candidate=data, policy=policy)
        )
    )
    assert conclusion.state == INCONCLUSIVE
    assert "legacy_manifest" in conclusion.reasons
    mapping = conclusion.to_mapping()
    assert mapping["schema_version"] == "2"
    assert "legacy_manifest" in mapping["reasons"]
