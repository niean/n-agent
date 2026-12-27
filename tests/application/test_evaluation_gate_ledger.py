# tests/application/test_evaluation_gate_ledger.py
"""账本路径装配：显式契约校验替换推断式保护（plan T4，spec 1）。

S1 用例（plan T4 S1 (a)-(g)）：
- (a) v2 manifest 账本重建：分母=预声明集合（不再全适用放大）、slice
  恢复（安全切片不再静默跳过、key_slices 不再依赖观测）、replicate
  计划来自 manifest（删除观测恢复）；
- (b) 旧版 manifest（仅 case_ids）-> inconclusive legacy_manifest；
- (c) 声明 v2 但缺必填结构 -> infrastructure_error；
- (d) 摘要与 manifest 内容重算不一致 -> infrastructure_error（AC15
  篡改场景）；
- (e) CLI compare 与 HTTP analytics 对相同账本数据产出相同分母/原因码/
  退出码（AC10/AC12）；
- (f) replay item 经映射归属参与分母（AC12）；
- (g) 账本跨页取全后判定：分页读取中途失败或游标循环 -> 终止报
  infrastructure_error，不返回部分结论（AC15 尾句）。
"""
from __future__ import annotations

import json

import pytest

from app.application.evaluation_analytics import EvaluationAnalyticsService
from app.application.evaluation_experiment import freeze_manifest_v2
from app.application.evaluation_gate import (
    GATE_FAIL,
    GATE_PASS,
    GATE_STATE_EXIT_CODES,
    EvaluationGate,
    GateEvaluationRequest,
    collect_gate_data,
    gate_policy_from_content,
)
from app.application.evaluation_service import (
    DefinitionKey,
    EvaluationService,
    SubmitSampleRequest,
)
from app.domain.evaluation.gate_contract import GateCase, canonical_json
from app.domain.evaluation.models import (
    EvaluationTarget,
    EvaluationValidationError,
)
from app.infrastructure.evaluation.store import SQLiteEvaluationStore

METRIC = "agent.task_success"
RECALL_METRIC = "kb.recall_at_5"


# ---------------------------------------------------------------------------
# 测试材料
# ---------------------------------------------------------------------------


def _v2_freeze(cases, *, replicates=(0, 1), policy_mode="execute"):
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
        policy={"mode": policy_mode},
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
):
    return {
        "result_id": row_id,
        "job_id": job_id,
        "metric_name": metric,
        "status": status,
        "typed_value": value,
        "passed": None,
        "provenance": provenance,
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
        "policy_version": "ledger-v1",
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


class FakeLedger:
    """compare 账本 fake：结果行分页（可配置页失败/游标循环）+
    job/sample/experiment/definition 读取（GateSampleLedger 形状）。"""

    def __init__(
        self,
        *,
        experiment_row,
        rows=(),
        jobs=None,
        samples=None,
        definitions=None,
        pages=None,
        fail_on_page=None,
    ):
        self.experiment_row = experiment_row
        self._rows = list(rows)
        self._jobs = dict(jobs or {})
        self._samples = dict(samples or {})
        self._definitions = dict(definitions or {})
        self._pages = list(pages) if pages is not None else None
        self.fail_on_page = fail_on_page
        self.page_count = 0

    async def query_results_page(self, **kwargs):
        self.page_count += 1
        if self._pages is None:
            return list(self._rows), None
        # 游标循环场景的 fake 自保上限：真实游标循环由实现终止，fake
        # 超过上限自行报错避免测试本身挂死
        if self.page_count > 8:
            raise RuntimeError("fake ledger page guard")
        cursor = kwargs.get("cursor")
        index = 0 if cursor is None else int(cursor)
        if self.fail_on_page is not None and index == self.fail_on_page:
            raise RuntimeError("page read failure")
        rows, next_cursor = self._pages[index]
        return list(rows), next_cursor

    async def get_job(self, job_id):
        return self._jobs.get(job_id, {})

    async def load_sample(self, sample_id):
        return self._samples.get(sample_id, {})

    async def get_experiment(self, experiment_id):
        return dict(self.experiment_row)

    async def get_definition(self, definition_id, version):
        return self._definitions[(definition_id, version)]


def _row_chain(experiment_id, case_id, replicate, metric, **row_kwargs):
    """一行结果 + 对应 job/sample 的三件套（producer_event_id 与 T2
    统一前缀形态一致）。"""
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


# ---------------------------------------------------------------------------
# (a) v2 manifest 账本重建：分母=预声明集合、slice 恢复、replicate 计划
# ---------------------------------------------------------------------------


class TestV2ManifestRebuild:
    async def test_pre_declared_denominator_slices_and_replicates(self):
        manifest_json, manifest_digest = _v2_freeze([
            ("c000", "safety", (METRIC,)),
            ("c001", "", (METRIC,)),
            ("c002", "", (RECALL_METRIC,)),
        ])
        row1, jobs1, samples1 = _row_chain(
            "exp-1", "c000", 0, METRIC, value=True
        )
        row2, jobs2, samples2 = _row_chain(
            "exp-1", "c000", 1, METRIC, status="skipped"
        )
        row3, jobs3, samples3 = _row_chain(
            "exp-1", "c002", 0, RECALL_METRIC, value=0.9
        )
        ledger = FakeLedger(
            experiment_row=_experiment_row(manifest_json, manifest_digest),
            rows=[row1, row2, row3],
            jobs={**jobs1, **jobs2, **jobs3},
            samples={**samples1, **samples2, **samples3},
            definitions={
                (METRIC, "v1"): _definition_row(METRIC, "boolean"),
                (RECALL_METRIC, "v1"): _definition_row(RECALL_METRIC, "number"),
            },
        )
        data = await collect_gate_data(ledger, "exp-1")

        assert data.denominator_basis == "pre_declared"
        assert data.legacy_manifest is False
        # slice 恢复：不再依赖观测（安全切片/key_slices 可判定）
        assert data.case_slices["c000"] == "safety"
        assert data.case_slices["c002"] == ""
        # 分母 = 预声明适用集合（c002 只适用 recall，不再全适用放大）
        assert data.applicable_cases[METRIC] == ("c000", "c001")
        assert data.applicable_cases[RECALL_METRIC] == ("c002",)
        # replicate 计划来自 manifest（c001 无任何观测证据仍为 2 次）
        assert data.expected_replicates == {
            "c000": 2, "c001": 2, "c002": 2,
        }
        assert data.expected_slots == frozenset({
            ("c000", 0, METRIC), ("c000", 1, METRIC),
            ("c001", 0, METRIC), ("c001", 1, METRIC),
            ("c002", 0, RECALL_METRIC), ("c002", 1, RECALL_METRIC),
        })
        # 评分经映射归属槽位坐标
        c000_scores = data.scores[( "c000", METRIC)]
        assert [score.replicate for score in c000_scores] == [0, 1]
        assert c000_scores[0].status == "value"
        assert c000_scores[1].status == "skipped"
        c002_scores = data.scores[("c002", RECALL_METRIC)]
        assert [score.replicate for score in c002_scores] == [0]
        # T3 遗留接线：metric_value_kinds 从评估定义 output_type 构建
        assert data.metric_value_kinds == {
            METRIC: "boolean",
            RECALL_METRIC: "number",
        }

    async def test_safety_slice_enforced_and_key_slices_from_manifest(self):
        # AC02 账本版：10 例 1 安全失败（宏平均 0.9 恰达阈值）——
        # 旧路径 case_slices 为空：安全切片静默跳过、key_slice 计 0；
        # 新路径 slice 从 manifest 恢复：安全失败判 fail、key_slice 不误报
        cases = [("c000", "safety", (METRIC,))] + [
            (f"c{i:03d}", "bulk", (METRIC,)) for i in range(1, 10)
        ]
        manifest_json, manifest_digest = _v2_freeze(cases, replicates=(0,))
        rows, jobs, samples = [], {}, {}
        for index, (case_id, _slice, _mets) in enumerate(cases):
            value = index != 0  # c000 False，其余 True
            row, row_jobs, row_samples = _row_chain(
                "exp-1", case_id, 0, METRIC, value=value
            )
            rows.append(row)
            jobs.update(row_jobs)
            samples.update(row_samples)
        ledger = FakeLedger(
            experiment_row=_experiment_row(manifest_json, manifest_digest),
            rows=rows,
            jobs=jobs,
            samples=samples,
            definitions={(METRIC, "v1"): _definition_row(METRIC, "boolean")},
        )
        data = await collect_gate_data(ledger, "exp-1")
        policy = gate_policy_from_content(_policy_content(
            safety_slices=["safety"],
            key_slices=["bulk"],
            min_cases=10,
        ))
        conclusion = await EvaluationGate().evaluate(
            GateEvaluationRequest(candidate=data, policy=policy)
        )
        assert conclusion.state == GATE_FAIL
        assert any(
            reason.startswith("safety_case_failed:c000")
            for reason in conclusion.reasons
        )
        assert not any(
            reason.startswith("insufficient_data:key_slice")
            for reason in conclusion.reasons
        )


# ---------------------------------------------------------------------------
# (b) 旧版 manifest -> inconclusive legacy_manifest
# ---------------------------------------------------------------------------


class TestLegacyManifest:
    async def test_case_ids_only_manifest_is_inconclusive_legacy(self):
        manifest_json = json.dumps({
            "schema_version": "1",
            "dataset_id": "ds-1",
            "dataset_version": "v1",
            "dataset_hash": "a" * 64,
            "target_kind": "agent_run",
            "case_ids": ["c000", "c001"],
        })
        row1, jobs1, samples1 = _row_chain(
            "exp-1", "c000", 0, METRIC, value=True
        )
        ledger = FakeLedger(
            experiment_row={
                "experiment_id": "exp-1",
                "dataset_hash": "a" * 64,
                "evaluator_set_hash": "e" * 64,
                "target_config_hash": "t" * 64,
                "manifest_json": manifest_json,
                "manifest_digest": "",
            },
            rows=[row1],
            jobs=jobs1,
            samples=samples1,
        )
        data = await collect_gate_data(ledger, "exp-1")
        assert data.legacy_manifest is True

        policy = gate_policy_from_content(_policy_content())
        conclusion = await EvaluationGate().evaluate(
            GateEvaluationRequest(candidate=data, policy=policy)
        )
        # 旧版契约不可证明完整：仅供查看，门禁 inconclusive legacy_manifest
        assert conclusion.state == "inconclusive"
        assert "legacy_manifest" in conclusion.reasons


# ---------------------------------------------------------------------------
# (c) 声明 v2 但缺必填结构 -> infrastructure_error
# ---------------------------------------------------------------------------


def _raw_v2_payload(cases, item_mapping):
    """手工构造 v2 形态 payload（声明 v2 但结构缺失的载体）。"""
    return {
        "schema_version": "2",
        "dataset_id": "ds-1",
        "dataset_version": "v1",
        "dataset_hash": "a" * 64,
        "target_kind": "experiment_item",
        "case_ids": [entry.get("id") for entry in cases],
        "cases": cases,
        "item_mapping": item_mapping,
        "known_metrics": [METRIC],
        "policy_digest_ref": None,
        "policy": {"mode": "execute"},
    }


class TestV2StructuralIntegrity:
    # AC03：损坏契约（缺冻结摘要）返回基础设施错误方向阻断
    async def test_v2_without_frozen_digest_rejected(self):
        manifest_json, _digest = _v2_freeze(
            [("c000", "", (METRIC,))], replicates=(0,)
        )
        ledger = FakeLedger(
            experiment_row=_experiment_row(manifest_json, ""),
        )
        with pytest.raises(EvaluationValidationError, match="冻结摘要"):
            await collect_gate_data(ledger, "exp-1")

    async def test_v2_mapping_missing_planned_slot_rejected(self):
        payload = _raw_v2_payload(
            [{
                "id": "c000",
                "slice": "",
                "applicable_metrics": [METRIC],
                "replicate_numbers": [0, 1],
            }],
            {"c000#r0": ["c000", 0]},
        )
        manifest_json = canonical_json(payload)
        from app.domain.evaluation.gate_contract import canonical_digest

        ledger = FakeLedger(
            experiment_row=_experiment_row(
                manifest_json, canonical_digest(payload)
            ),
        )
        with pytest.raises(EvaluationValidationError, match="映射"):
            await collect_gate_data(ledger, "exp-1")

    async def test_v2_case_entry_missing_id_rejected(self):
        payload = _raw_v2_payload(
            [{
                "slice": "",
                "applicable_metrics": [METRIC],
                "replicate_numbers": [0],
            }],
            {},
        )
        manifest_json = canonical_json(payload)
        from app.domain.evaluation.gate_contract import canonical_digest

        ledger = FakeLedger(
            experiment_row=_experiment_row(
                manifest_json, canonical_digest(payload)
            ),
        )
        with pytest.raises(EvaluationValidationError, match="manifest"):
            await collect_gate_data(ledger, "exp-1")


# ---------------------------------------------------------------------------
# (d) 摘要与内容重算不一致 -> infrastructure_error（AC15 篡改场景）
# ---------------------------------------------------------------------------


class TestDigestVerification:
    async def test_tampered_manifest_content_rejected(self):
        manifest_json, manifest_digest = _v2_freeze(
            [("c000", "", (METRIC,))], replicates=(0,)
        )
        payload = json.loads(manifest_json)
        payload["cases"][0]["slice"] = "tampered"
        tampered_json = canonical_json(payload)
        ledger = FakeLedger(
            experiment_row=_experiment_row(tampered_json, manifest_digest),
        )
        with pytest.raises(EvaluationValidationError, match="摘要"):
            await collect_gate_data(ledger, "exp-1")


# ---------------------------------------------------------------------------
# (e) CLI compare 与 HTTP analytics 结论一致（AC10/AC12，真实账本）
# ---------------------------------------------------------------------------


def _definition_payload(metric, *, output_type):
    return {
        "definition_id": metric,
        "version": "v1",
        "metric_name": metric,
        "target_kind": "experiment_item",
        "method": "llm_judge",
        "required_fields": [],
        "evidence_policy": "snapshot_complete",
        "output_type": output_type,
        "range_or_categories": [],
        "direction": "higher_is_better",
        "material_hash": {},
        "judge_model": "judge-model",
        "judge_params": {"temperature": 0},
        "timeout_seconds": 30,
        "budget": None,
        "ci_admissible": True,
    }


class TestCompareParity:
    async def test_cli_and_http_same_conclusion_on_same_ledger(self, tmp_path):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        service = EvaluationService(store, enabled=True)
        await store.save_definition(
            _definition_payload(METRIC, output_type="boolean")
        )

        async def _seed_v2_experiment(exp_id, values):
            cases = [
                (f"case-{i:04d}", "", (METRIC,)) for i in range(len(values))
            ]
            manifest_json, digest = _v2_freeze(cases, replicates=(0,))
            await store.save_experiment({
                "experiment_id": exp_id,
                "dataset_id": "ds-1",
                "dataset_version": "v1",
                "dataset_hash": "a" * 64,
                "target_config_hash": "t" * 64,
                "evaluator_set_hash": "e" * 64,
                "manifest_json": manifest_json,
                "manifest_digest": digest,
                "mode": "execute",
                "status": "completed",
            })
            for seq, value in enumerate(values):
                item_id = f"case-{seq:04d}#r0"
                submitted = await service.submit_sample(
                    SubmitSampleRequest(
                        producer_event_id=(
                            f"experiment:{exp_id}:{item_id}:root"
                        ),
                        service="n-agent",
                        target=EvaluationTarget(
                            service="n-agent",
                            kind="experiment_item",
                            subject_id=item_id,
                            subject_revision="v1",
                        ),
                        definitions=(
                            DefinitionKey(
                                definition_id=METRIC,
                                definition_version="v1",
                            ),
                        ),
                        experiment_id=exp_id,
                        mode="execute",
                        replicate=0,
                    )
                )
                await store.save_result({
                    "job_id": submitted.job_ids[0],
                    "provenance": "automatic",
                    "metric_name": METRIC,
                    "metric_version": "v1",
                    "status": "value",
                    "skip_reason": None,
                    "typed_value": value,
                    "passed": None,
                    "explanation": "",
                    "evidence_hash": "",
                })

        await _seed_v2_experiment("exp-c", [True, True])
        await _seed_v2_experiment("exp-b", [True, True])

        policy_content = _policy_content(min_cases=2, min_paired_cases=2)
        analytics = EvaluationAnalyticsService(store)
        result = await analytics.compare_experiments(
            "exp-c", "exp-b", policy=policy_content
        )

        candidate = await collect_gate_data(store, "exp-c")
        baseline = await collect_gate_data(store, "exp-b")
        # 分母一致：预声明槽位集合（不再全适用放大）
        assert candidate.denominator_basis == "pre_declared"
        assert candidate.expected_slots == frozenset({
            ("case-0000", 0, METRIC), ("case-0001", 0, METRIC),
        })
        assert baseline.expected_slots == candidate.expected_slots

        cli_conclusion = await EvaluationGate().evaluate(
            GateEvaluationRequest(
                candidate=candidate,
                baseline=baseline,
                policy=gate_policy_from_content(policy_content),
            )
        )
        # 契约完整后不再需要推断式保护降级：两侧结论一致且可放行
        assert result["conclusion"] == cli_conclusion.to_mapping()
        assert cli_conclusion.state == GATE_PASS
        assert (
            GATE_STATE_EXIT_CODES[cli_conclusion.state]
            == GATE_STATE_EXIT_CODES[result["conclusion"]["state"]]
        )


# ---------------------------------------------------------------------------
# (f) replay item 经映射归属参与分母（AC12）
# ---------------------------------------------------------------------------


class TestReplayAttribution:
    async def test_replay_items_join_denominator_via_mapping(self):
        manifest_json, manifest_digest = _v2_freeze(
            [
                ("src-001", "", (METRIC,)),
                ("src-002", "", (METRIC,)),
            ],
            replicates=(0,),
            policy_mode="replay",
        )
        row1, jobs1, samples1 = _row_chain(
            "exp-replay", "src-001", 0, METRIC, value=True
        )
        ledger = FakeLedger(
            experiment_row=_experiment_row(manifest_json, manifest_digest),
            rows=[row1],
            jobs=jobs1,
            samples=samples1,
            definitions={(METRIC, "v1"): _definition_row(METRIC, "boolean")},
        )
        data = await collect_gate_data(ledger, "exp-replay")
        assert data.denominator_basis == "pre_declared"
        assert data.legacy_manifest is False
        # 无结果的计划 case 保留在分母（预声明，不按观测剔除）
        assert data.applicable_cases[METRIC] == ("src-001", "src-002")
        assert data.expected_slots == frozenset({
            ("src-001", 0, METRIC), ("src-002", 0, METRIC),
        })
        scores = data.scores[("src-001", METRIC)]
        assert [score.replicate for score in scores] == [0]


# ---------------------------------------------------------------------------
# (g) 账本跨页取全后判定（AC15 尾句）
# ---------------------------------------------------------------------------


class TestLedgerPaginationIntegrity:
    async def test_page_read_failure_terminates_without_partial_result(self):
        manifest_json, manifest_digest = _v2_freeze(
            [("c000", "", (METRIC,))], replicates=(0,)
        )
        row1, jobs1, samples1 = _row_chain(
            "exp-1", "c000", 0, METRIC, value=True
        )
        ledger = FakeLedger(
            experiment_row=_experiment_row(manifest_json, manifest_digest),
            pages=[([row1], "1")],
            jobs=jobs1,
            samples=samples1,
            fail_on_page=1,
        )
        with pytest.raises(EvaluationValidationError, match="分页读取失败"):
            await collect_gate_data(ledger, "exp-1")

    async def test_cursor_cycle_terminates_without_partial_result(self):
        manifest_json, manifest_digest = _v2_freeze(
            [("c000", "", (METRIC,))], replicates=(0,)
        )
        row1, jobs1, samples1 = _row_chain(
            "exp-1", "c000", 0, METRIC, value=True
        )
        ledger = FakeLedger(
            experiment_row=_experiment_row(manifest_json, manifest_digest),
            # 每页都返回同一游标 -> 游标循环
            pages=[([row1], "0")],
            jobs=jobs1,
            samples=samples1,
        )
        with pytest.raises(EvaluationValidationError, match="游标循环"):
            await collect_gate_data(ledger, "exp-1")

    async def test_multi_page_results_all_collected(self):
        manifest_json, manifest_digest = _v2_freeze(
            [("c000", "", (METRIC,)), ("c001", "", (METRIC,))],
            replicates=(0,),
        )
        row1, jobs1, samples1 = _row_chain(
            "exp-1", "c000", 0, METRIC, value=True
        )
        row2, jobs2, samples2 = _row_chain(
            "exp-1", "c001", 0, METRIC, value=True
        )
        ledger = FakeLedger(
            experiment_row=_experiment_row(manifest_json, manifest_digest),
            pages=[
                ([row1], "1"),
                ([row2], None),
            ],
            jobs={**jobs1, **jobs2},
            samples={**samples1, **samples2},
        )
        data = await collect_gate_data(ledger, "exp-1")
        assert set(data.scores) == {
            ("c000", METRIC), ("c001", METRIC),
        }
        assert ledger.page_count == 2
