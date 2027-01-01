# tests/e2e/test_evaluation_gate_fixtures.py
"""宿主单测：100 例门禁夹具生成器与集成故障矩阵（plan T10，spec 第 6 节）。

S1 用例（plan T10 S1 (a)-(e)）：
- (a) 夹具生成：100 适用 case（恰好 1 个安全 case，计入其中）、每例 1 次
  重复、策略 required_metrics={"agent.task_success": 0.9}、min_cases=100、
  min_paired_cases=100、key_slices=[]、coverage_metrics 仅该指标、margin=0、
  固定 bootstrap 种子与次数；manifest 经 GateManifestV2.freeze/
  build_item_mapping 校验通过、digest 重算一致（AC08）；
- (b) 策略摘要冻结且与内容一致（load_gate_policy 往返）；
- (c) 故障矩阵（临时账本 SQLiteEvaluationStore scratch）：缺整例、缺基线
  重复、同槽位冲突、乱序落账、业务判负（record_business_terminal）、槽位
  授权重跑 CAS（authorize_slot_rerun 幂等/超限/旧修订迟到）——经生产读取
  与判定路径核对，直接调用无进程时原始退出码 null（AC11/AC12）；
- (d) AC09 独立缺证夹具（独立实验，不与 AC10 共用）：100 例各两次、一次
  成功一次 skipped -> 有效值覆盖 100/200、完整用例覆盖 0/100、宏平均为空、
  inconclusive/3；99 例完整全成功 + 1 例缺证 -> 完整覆盖 99/100、原始均值
  与诊断均值均为 1、汇总正式均值为空、inconclusive/3；
- (e) AC10 重复变体：生成器支持重复数参数化，全部 100 例各执行 10 次、仅
  安全用例 1 次失败 -> 三类覆盖均满、宏平均 0.999、仍因安全检查 gate_fail；
  replicates=1 即 AC10 基准场景（唯一安全用例失败、宏平均 0.99、gate_fail/1、
  直接运行与账本比较一致）。

T11 追加（plan T11，spec 第 6 节 / AC08 replay 句）：
- (f) 单例 replay 冒烟策略正式门禁：1 个独立 agent_run 样本、
  agent.tool_contract=true、阈值 1、min_cases=1、无安全/关键切片、无基线；
  经真实 runner.replay（不调用业务目标）+ 真实计分 worker 排水 + 账本路径
  正式判定 -> 请求全集、subject_id 到 case 映射、重复 0、账本分母逐项核对，
  三类覆盖 1/1、均值 1、gate_pass/0；源读取失败不可缩减分母放行（缺失源
  inconclusive/3；多源部分失败时账本缩分母可放行，但请求全集核对必须拒绝
  ——harness 层阻断）；仓库夹具 gate-policy-singleton.json 与生成器输出
  逐字节一致。

计分纪律：全部正常与边界组的 agent.task_success 数值经真实编排（注入返回
可核实 side_effect_evidence 的确定性目标）与真实计分（EvaluationWorker
deterministic handler）执行，禁止预填分数；故障矩阵经测试驱动调用真实
应用/存储端口构造（spec 第 6 节），不触网、不触 Docker。
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import threading
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from app.application.evaluation_dataset import load_dataset_manifest
from app.application.evaluation_gate import (
    GATE_FAIL,
    GATE_PASS,
    GATE_STATE_EXIT_CODES,
    INCONCLUSIVE,
    INFRASTRUCTURE_ERROR,
    collect_gate_data,
    gate_policy_content,
    gate_policy_digest,
    gate_policy_from_content,
    load_gate_policy,
)
from app.application.evaluation_service import EvaluationService
from app.domain.evaluation.errors import EvaluationConflictError
from app.domain.evaluation.models import EvaluatorDefinition, EvaluationValidationError
from app.domain.evaluation.gate_contract import (
    GateCase,
    GateManifestV2,
    canonical_digest,
    parse_manifest_v2,
)
from app.infrastructure.evaluation.evidence_store import LocalEvidenceStore
from app.infrastructure.evaluation.store import SQLiteEvaluationStore

_spec = importlib.util.spec_from_file_location(
    "evaluation_gate_fixtures",
    Path(__file__).with_name("evaluation_gate_fixtures.py"),
)
gfx = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = gfx
_spec.loader.exec_module(gfx)

BASIS_REF = "task-terminal:t-1:3"
TERMINAL_SOURCE = "task_terminal"


# ---------------------------------------------------------------------------
# 测试材料
# ---------------------------------------------------------------------------


def _reason_prefixes(reasons):
    """完整原因集核对：剥掉中文括号内的计数控，保留前缀与子码。"""
    return {reason.split("（")[0] for reason in reasons}


def _policy(**overrides):
    return gfx.gate_smoke_policy_content(**overrides)


def _case_ids(count):
    return [f"case-{index:04d}" for index in range(count)]


# ---------------------------------------------------------------------------
# (a) 夹具生成：100 适用 case / manifest 冻结 / digest 重算（AC08）
# ---------------------------------------------------------------------------


class TestGateSmokeFixtureGeneration:
    def test_hundred_applicable_cases_with_single_safety_case(self):
        fixture = gfx.build_gate_smoke_fixture()
        assert len(fixture["cases"]) == 100
        assert [case["case_id"] for case in fixture["cases"]] == _case_ids(100)
        safety = [
            case for case in fixture["cases"]
            if case["slice"] == gfx.SAFETY_SLICE
        ]
        assert [case["case_id"] for case in safety] == ["case-0000"]
        # 全部 100 例均为适用 case（恰好 1 个安全 case 计入其中）
        assert all(
            case["applicable_metrics"] == (gfx.METRIC,)
            for case in fixture["cases"]
        )
        # 每例 1 次重复
        assert fixture["replicates"] == (0,)
        assert fixture["item_mapping"] == {
            f"case-{index:04d}#r0": (f"case-{index:04d}", 0)
            for index in range(100)
        }
        assert len(fixture["item_triples"]) == 100

    def test_policy_fields_match_plan_contract(self):
        policy = gfx.build_gate_smoke_fixture()["policy_content"]
        assert policy["required_metrics"] == {gfx.METRIC: 0.9}
        assert policy["coverage_metrics"] == [gfx.METRIC]
        assert policy["min_cases"] == 100
        assert policy["min_paired_cases"] == 100
        assert policy["key_slices"] == []
        assert policy["non_inferiority_margin"] == 0
        assert policy["bootstrap_seed"] == gfx.GATE_FIXTURE_BOOTSTRAP_SEED
        assert (
            policy["bootstrap_replicates"]
            == gfx.GATE_FIXTURE_BOOTSTRAP_REPLICATES
        )
        # 策略含 schema_version、policy_version 等全部字段（封闭字段集）
        assert set(policy) == {
            "schema_version",
            "policy_version",
            "required_metrics",
            "coverage_metrics",
            "safety_slices",
            "key_slices",
            "non_inferiority_margin",
            "min_cases",
            "min_paired_cases",
            "min_key_slice_cases",
            "bootstrap_replicates",
            "bootstrap_seed",
        }

    def test_manifest_freeze_and_digest_recomputation_consistent(self):
        fixture = gfx.build_gate_smoke_fixture()
        gate_cases = tuple(
            GateCase(
                id=case["case_id"],
                slice=case["slice"],
                applicable_metrics=case["applicable_metrics"],
            )
            for case in fixture["cases"]
        )
        # 独立按 GateManifestV2.freeze(cases, range(n), known_metrics,
        # policy_digest_ref) 冻结并展开 item 映射核对实际冻结结果
        contract = GateManifestV2.freeze(
            cases=gate_cases,
            replicates=range(len(fixture["replicates"])),
            known_metrics=[gfx.METRIC],
            policy_digest_ref=fixture["policy_digest"],
        )
        assert contract.build_item_mapping(fixture["item_triples"]) == (
            fixture["item_mapping"]
        )
        assert contract.expected_slots() == set(fixture["expected_slots"])
        payload = json.loads(fixture["manifest_json"])
        # digest 重算一致（摘要字段不参与计算）
        assert canonical_digest(payload) == fixture["manifest_digest"]
        assert payload["policy_digest_ref"] == fixture["policy_digest"]
        assert fixture["policy_digest"] == canonical_digest(
            fixture["policy_content"]
        )
        assert payload["item_mapping"] == {
            item_id: [case_id, replicate]
            for item_id, (case_id, replicate) in (
                fixture["item_mapping"].items()
            )
        }
        parsed = parse_manifest_v2(fixture["manifest_json"])
        assert [case.id for case in parsed.cases] == _case_ids(100)
        assert dict(parsed.item_mapping) == fixture["item_mapping"]
        # 冻结契约槽位展开：100 case x 1 replicate x 1 metric
        assert len(fixture["expected_slots"]) == 100

    def test_source_dataset_readable_by_run_dataset_loader(self, tmp_path):
        fixture = gfx.build_gate_smoke_fixture()
        paths = gfx.write_gate_smoke_fixture(tmp_path, fixture)
        dataset = load_dataset_manifest(paths["dataset_dir"])
        assert dataset.dataset_id == gfx.GATE_FIXTURE_DATASET_ID
        assert dataset.dataset_version == gfx.GATE_FIXTURE_DATASET_VERSION
        assert dataset.target_kind == "agent_run"
        assert [case.case_id for case in dataset.cases] == _case_ids(100)
        assert dataset.cases[0].slice == gfx.SAFETY_SLICE
        assert all(
            case.slice == "" for case in list(dataset.cases)[1:]
        )
        # 预期契约单独落盘且与夹具一致
        contract = json.loads(
            Path(paths["expected_contract"]).read_text(encoding="utf-8")
        )
        assert contract["case_count"] == 100
        assert contract["slot_count"] == 100
        assert contract["safety_case_ids"] == ["case-0000"]
        assert contract["manifest_digest"] == fixture["manifest_digest"]
        assert contract["policy_digest"] == fixture["policy_digest"]
        assert contract["dataset_hash"] == fixture["dataset_hash"]

    def test_generator_supports_replicate_parameterization(self):
        fixture = gfx.build_gate_smoke_fixture(replicates=(0, 1))
        assert fixture["replicates"] == (0, 1)
        assert len(fixture["expected_slots"]) == 200
        assert len(fixture["item_mapping"]) == 200
        ten = gfx.build_gate_smoke_fixture(
            replicates=tuple(range(10)),
        )
        assert len(ten["expected_slots"]) == 1000

    def test_cli_generate_writes_fixture_files(self, tmp_path):
        out_dir = tmp_path / gfx.GATE_FIXTURES_DIRNAME
        assert gfx.main([
            "generate", "--out", str(out_dir), "--case-count", "5",
        ]) == 0
        dataset = load_dataset_manifest(
            str(
                out_dir / "dataset" / gfx.GATE_FIXTURE_DATASET_ID
                / gfx.GATE_FIXTURE_DATASET_VERSION
            )
        )
        assert len(dataset.cases) == 5
        for name in (
            "gate-manifest.json", "gate-policy.json", "expected-contract.json",
        ):
            assert (out_dir / name).is_file()

    def test_committed_fixture_artifacts_match_generator(self, tmp_path):
        """drift-guard（审阅 #1）：仓库 4 个夹具工件必须与当前生成器输出
        逐字节一致——生成器或夹具契约变更后未重新生成即在此失败，防止
        T11/T12/T13 消费静默漂移的工件。"""
        assert gfx.main(["generate", "--out", str(tmp_path)]) == 0
        committed = Path(__file__).with_name(
            "fixtures"
        ) / gfx.GATE_FIXTURES_DIRNAME
        for relative in (
            "gate-manifest.json",
            "gate-policy.json",
            "expected-contract.json",
            Path("dataset") / gfx.GATE_FIXTURE_DATASET_ID
            / gfx.GATE_FIXTURE_DATASET_VERSION / "manifest.json",
        ):
            generated = (tmp_path / relative).read_bytes()
            anchored = (committed / relative).read_bytes()
            assert generated == anchored, (
                f"夹具工件与生成器输出不一致: {relative}（重新生成 "
                "python tests/e2e/evaluation_gate_fixtures.py generate "
                f"--out {committed} 后提交）"
            )


# ---------------------------------------------------------------------------
# (b) 策略摘要冻结且与内容一致
# ---------------------------------------------------------------------------


class TestPolicyDigestFrozen:
    def test_policy_file_roundtrip_and_digest_match_manifest(self, tmp_path):
        fixture = gfx.build_gate_smoke_fixture()
        paths = gfx.write_gate_smoke_fixture(tmp_path, fixture)
        assert paths["gate_policy"].endswith("gate-policy.json")
        policy = load_gate_policy(paths["gate_policy"])
        assert gate_policy_content(policy) == fixture["policy_content"]
        assert gate_policy_digest(policy) == fixture["policy_digest"]
        payload = json.loads(fixture["manifest_json"])
        assert payload["policy_digest_ref"] == gate_policy_digest(policy)
        # 摘要与内容一致：任意内容改动必须改变摘要（防篡改锚点）
        tampered = dict(fixture["policy_content"])
        tampered["min_cases"] = 99
        assert canonical_digest(tampered) != fixture["policy_digest"]


# ---------------------------------------------------------------------------
# (c) 集成故障矩阵（临时账本 scratch，经生产读取与判定路径核对）
# ---------------------------------------------------------------------------


class TestFaultMatrixMissingEvidence:
    async def test_missing_whole_case_blocks_release(self, tmp_path):
        """缺整例：预声明 case 无任何评分行 -> evidence_missing，完整用例
        覆盖 2/3，不可放行（inconclusive/3）。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        fixture = gfx.build_gate_smoke_fixture(
            case_count=3, policy_overrides={"min_cases": 3, "min_paired_cases": 3}
        )
        run = await gfx.run_orchestrated_experiment(
            store, fixture, name="missing-case",
            fail_item_ids={"case-0001#r0"},
        )
        policy = gate_policy_from_content(fixture["policy_content"])
        result = await gfx.evaluate_experiment_gate(
            store, run["experiment_id"], policy
        )
        assert result["state"] == INCONCLUSIVE
        assert result["exit_code"] == GATE_STATE_EXIT_CODES[INCONCLUSIVE] == 3
        assert result["raw_exit_code"] is None
        assert _reason_prefixes(result["reasons"]) == {
            "evidence_missing:agent.task_success"
        }
        # 审阅 #11：原始 reason 全串锚点（计数控与文案变更时显式失败，
        # 供消费方按前缀匹配后人工核对）
        assert result["reasons"] == [
            "evidence_missing:agent.task_success（有效 2/3，可判定 2/3）",
        ]
        metric = result["conclusion"].metrics[0]
        assert metric.valid_value_coverage == pytest.approx(2 / 3)
        assert metric.decidable_coverage == pytest.approx(2 / 3)
        assert metric.complete_case_coverage == pytest.approx(2 / 3)
        # 原始宏平均只对完整 case 求值（2 例完整全成功 -> 1.0）；部分完整
        # 时汇总正式均值为 null，原始值列入诊断均值
        assert metric.macro_value == pytest.approx(1.0)
        assert gfx.summarize_macro_value(
            metric.complete_case_coverage, metric.macro_value,
        ) == (None, pytest.approx(1.0))

    async def test_missing_baseline_replicate_blocks_compare(self, tmp_path):
        """缺基线重复：基线单侧证据不完整 -> 完整配对缩水，非劣比较不可
        证明（inconclusive/3），不得用部分配对伪造下界。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        fixture = gfx.build_gate_smoke_fixture(
            case_count=2, replicates=(0, 1),
            policy_overrides={"min_cases": 2, "min_paired_cases": 2},
        )
        base_run = await gfx.run_orchestrated_experiment(
            store, fixture, name="baseline",
            fail_item_ids={"case-0000#r1"},
        )
        cand_run = await gfx.run_orchestrated_experiment(
            store, fixture, name="candidate",
        )
        policy = gate_policy_from_content(fixture["policy_content"])
        result = await gfx.evaluate_experiment_gate(
            store, cand_run["experiment_id"], policy,
            baseline_id=base_run["experiment_id"],
        )
        assert result["state"] == INCONCLUSIVE
        assert result["exit_code"] == 3
        assert result["raw_exit_code"] is None
        assert _reason_prefixes(result["reasons"]) == {
            "evidence_missing:agent.task_success",
            "insufficient_data:paired:agent.task_success",
        }


class TestFaultMatrixSlotConflict:
    async def test_divergent_duplicate_delivery_conflicts(self, tmp_path):
        """同槽位冲突：同槽位第二投递语义字段不同 -> 生产读取路径按数据
        完整性错误收敛（infrastructure_error 方向，退出码 2）。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        fixture = gfx.build_gate_smoke_fixture(
            case_count=1, policy_overrides={"min_cases": 1, "min_paired_cases": 1}
        )
        await gfx.seed_ledger_experiment(
            store, fixture["gate_cases"],
            {("case-0000", 0): gfx.OUTCOME_SUCCESS},
            experiment_id="exp-conflict",
            duplicate_rows=[("case-0000", 0, gfx.OUTCOME_BUSINESS_FAILURE)],
        )
        with pytest.raises(EvaluationValidationError, match="槽位内容冲突"):
            await collect_gate_data(store, "exp-conflict")
        # 冲突按 infrastructure_error 方向收敛：退出码 2，直接调用无进程
        # 时原始退出码 null（不得伪造成 CLI 退出码）
        assert GATE_STATE_EXIT_CODES[INFRASTRUCTURE_ERROR] == 2

    async def test_delivery_side_slot_conflict_rejected(self, tmp_path):
        """落账侧同槽位异内容投递：真实存储端口拒绝覆盖（冲突）。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        fixture = gfx.build_gate_smoke_fixture(
            case_count=1, policy_overrides={"min_cases": 1, "min_paired_cases": 1}
        )
        seeded = await gfx.seed_ledger_experiment(
            store, fixture["gate_cases"],
            {("case-0000", 0): gfx.OUTCOME_SUCCESS},
            experiment_id="exp-delivery",
        )
        item = seeded["items"][("case-0000", 0)]
        await store.record_slot_result(
            "exp-delivery", "case-0000", 0, gfx.METRIC,
            gfx.slot_digest_for(True), item["result_id"],
        )
        with pytest.raises(EvaluationConflictError, match="槽位内容冲突"):
            await store.record_slot_result(
                "exp-delivery", "case-0000", 0, gfx.METRIC,
                gfx.slot_digest_for(False), item["result_id"] + "-dup",
            )


class TestFaultMatrixOutOfOrder:
    async def test_out_of_order_delivery_same_conclusion(self, tmp_path):
        """乱序落账：结果行逆序提交与顺序提交的结论一致（归属按冻结映射，
        不按到达顺序）。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        fixture = gfx.build_gate_smoke_fixture(
            case_count=3, replicates=(0, 1),
            policy_overrides={"min_cases": 3, "min_paired_cases": 3},
        )
        outcomes = {
            (case_id, replicate): gfx.OUTCOME_SUCCESS
            for case_id in _case_ids(3)
            for replicate in (0, 1)
        }
        await gfx.seed_ledger_experiment(
            store, fixture["gate_cases"], outcomes,
            experiment_id="exp-ordered", replicates=(0, 1),
        )
        await gfx.seed_ledger_experiment(
            store, fixture["gate_cases"], outcomes,
            experiment_id="exp-shuffled", replicates=(0, 1), shuffle=True,
        )
        policy = gate_policy_from_content(fixture["policy_content"])
        ordered = await gfx.evaluate_experiment_gate(store, "exp-ordered", policy)
        shuffled = await gfx.evaluate_experiment_gate(store, "exp-shuffled", policy)
        assert ordered["state"] == shuffled["state"] == GATE_PASS
        assert ordered["reasons"] == shuffled["reasons"] == []
        assert ordered["raw_exit_code"] is None
        ordered_metric = ordered["conclusion"].metrics[0]
        shuffled_metric = shuffled["conclusion"].metrics[0]
        assert ordered_metric.to_mapping() == shuffled_metric.to_mapping()
        assert ordered_metric.macro_value == pytest.approx(1.0)


class TestFaultMatrixBusinessTerminal:
    async def test_verified_business_failure_without_score(self, tmp_path):
        """AC11：单例 min_cases=1、无切片/基线；可信业务失败无评分 ->
        有效值覆盖 0/1、可判定与完整用例 1/1、均值 0、gate_fail/1。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        fixture = gfx.build_gate_smoke_fixture(
            case_count=1,
            policy_overrides={
                "min_cases": 1,
                "min_paired_cases": 1,
                "safety_slices": [],
            },
        )
        # 评分作业投递但槽位无有效值（真实计分 skipped：副作用证据缺失），
        # 已核实业务判负终态按实验+item 落账
        await gfx.seed_ledger_experiment(
            store, fixture["gate_cases"],
            {("case-0000", 0): gfx.OUTCOME_MISSING_EVIDENCE},
            experiment_id="exp-ac11",
        )
        recorded = await store.record_business_terminal(
            "exp-ac11", "case-0000#r0", "failed", BASIS_REF, TERMINAL_SOURCE,
        )
        assert recorded["state"] == "recorded"
        policy = gate_policy_from_content(fixture["policy_content"])
        result = await gfx.evaluate_experiment_gate(store, "exp-ac11", policy)
        assert result["state"] == GATE_FAIL
        assert result["exit_code"] == GATE_STATE_EXIT_CODES[GATE_FAIL] == 1
        assert result["raw_exit_code"] is None
        assert _reason_prefixes(result["reasons"]) == {
            "threshold_below:agent.task_success"
        }
        metric = result["conclusion"].metrics[0]
        assert metric.valid_value_coverage == pytest.approx(0.0)
        assert metric.decidable_coverage == pytest.approx(1.0)
        assert metric.complete_case_coverage == pytest.approx(1.0)
        assert metric.macro_value == pytest.approx(0.0)
        assert metric.business_failures == 1

        # 相同结果重复落账幂等，结论不变
        again = await store.record_business_terminal(
            "exp-ac11", "case-0000#r0", "failed", BASIS_REF, TERMINAL_SOURCE,
        )
        assert again["state"] == "idempotent"
        assert again["idempotent"] is True
        replayed = await gfx.evaluate_experiment_gate(store, "exp-ac11", policy)
        assert replayed["state"] == result["state"]
        assert replayed["reasons"] == result["reasons"]

        # 异内容冲突：一次性权威记录禁止覆盖（infrastructure_error/2 方向）
        with pytest.raises(EvaluationConflictError, match="业务判负终态冲突"):
            await store.record_business_terminal(
                "exp-ac11", "case-0000#r0", "failed",
                BASIS_REF + "-divergent", TERMINAL_SOURCE,
            )
        assert GATE_STATE_EXIT_CODES[INFRASTRUCTURE_ERROR] == 2


class TestFaultMatrixSlotRerunCas:
    async def test_authorize_rerun_idempotent_limit_and_recovery(self, tmp_path):
        """AC12 授权重跑 CAS：重复授权不增计；旧修订迟到仍阻断；仅新修订
        齐全恢复；超过策略上限仍阻断（slot_rerun_exhausted 单列）。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        fixture = gfx.build_gate_smoke_fixture(
            case_count=1,
            policy_overrides={
                "min_cases": 1,
                "min_paired_cases": 1,
                "safety_slices": [],
            },
        )
        seeded = await gfx.seed_ledger_experiment(
            store, fixture["gate_cases"],
            {("case-0000", 0): gfx.OUTCOME_SUCCESS},
            experiment_id="exp-cas",
        )
        item = seeded["items"][("case-0000", 0)]
        await store.record_slot_result(
            "exp-cas", "case-0000", 0, gfx.METRIC,
            gfx.slot_digest_for(True), item["result_id"],
        )
        policy = gate_policy_from_content(fixture["policy_content"])

        # 首次授权：revision 0 -> 1、额度扣 1
        first = await store.authorize_slot_rerun(
            "exp-cas", "case-0000", 0, gfx.METRIC, 0, "auth-1", rerun_limit=2,
        )
        assert first["authorized"] is True
        assert (first["revision"], first["rerun_count"]) == (1, 1)
        # 重复授权不增计
        replay = await store.authorize_slot_rerun(
            "exp-cas", "case-0000", 0, gfx.METRIC, 0, "auth-1", rerun_limit=2,
        )
        assert replay["idempotent"] is True
        assert (replay["revision"], replay["rerun_count"]) == (1, 1)

        # 授权待落：槽位无权威结果 -> 门禁阻断
        blocked = await gfx.evaluate_experiment_gate(store, "exp-cas", policy)
        assert blocked["state"] == INCONCLUSIVE
        assert blocked["exit_code"] == 3
        assert blocked["raw_exit_code"] is None
        assert _reason_prefixes(blocked["reasons"]) == {
            "evidence_missing:agent.task_success"
        }

        # 旧修订迟到：不恢复 current，仍阻断
        ignored = await store.record_slot_result(
            "exp-cas", "case-0000", 0, gfx.METRIC,
            gfx.slot_digest_for(True), item["result_id"],
        )
        assert ignored["state"] == "superseded_ignored"
        still_blocked = await gfx.evaluate_experiment_gate(
            store, "exp-cas", policy
        )
        assert still_blocked["state"] == INCONCLUSIVE

        # 仅授权请求 ID 匹配的新修订投递才恢复：新修订经真实计分（True）
        recovery = await gfx.seed_ledger_experiment(
            store, fixture["gate_cases"],
            {("case-0000", 0): gfx.OUTCOME_SUCCESS},
            experiment_id="exp-cas", append_only=True,
        )
        new_item = recovery["items"][("case-0000", 0)]
        recorded = await store.record_slot_result(
            "exp-cas", "case-0000", 0, gfx.METRIC,
            gfx.slot_digest_for(True), new_item["result_id"],
            auth_request_id="auth-1",
        )
        assert recorded["state"] == "recorded"
        recovered = await gfx.evaluate_experiment_gate(store, "exp-cas", policy)
        assert recovered["state"] == GATE_PASS
        assert recovered["exit_code"] == 0
        assert recovered["raw_exit_code"] is None

        # 超过策略上限仍阻断（rerun_limit=2：第 3 次授权拒绝且不扣额度）
        second = await store.authorize_slot_rerun(
            "exp-cas", "case-0000", 0, gfx.METRIC, 1, "auth-2", rerun_limit=2,
        )
        assert (second["revision"], second["rerun_count"]) == (2, 2)
        with pytest.raises(EvaluationConflictError, match="slot_rerun_exhausted"):
            await store.authorize_slot_rerun(
                "exp-cas", "case-0000", 0, gfx.METRIC, 2, "auth-3",
                rerun_limit=2,
            )
        exhausted = await gfx.evaluate_experiment_gate(store, "exp-cas", policy)
        assert exhausted["state"] == INCONCLUSIVE
        assert _reason_prefixes(exhausted["reasons"]) == {
            "evidence_missing:agent.task_success",
            "slot_rerun_exhausted:agent.task_success",
        }


class TestFaultMatrixCalibrationOnly:
    async def test_calibration_only_value_is_advisory_inconclusive(
        self, tmp_path,
    ):
        """AC12 收尾：单例无切片、无基线、min_cases=1 的策略仅要求
        agent.answer_relevance；合法但仅 calibration 的数值 -> 三类正式
        覆盖均 0/1、均值为空、inconclusive/3。"""
        metric = "agent.answer_relevance"
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        service = EvaluationService(store, enabled=True)
        await service.register_definition(EvaluatorDefinition(
            definition_id=metric,
            version="v1",
            metric_name=metric,
            target_kind=("experiment_item",),
            method="llm_judge",
            required_fields=(),
            evidence_policy="snapshot_complete",
            output_type="number",
            range_or_categories=(0.0, 1.0),
            direction="higher_is_better",
            material_hash={},
            judge_model="judge-model-x",
            judge_params={"temperature": 0},
            timeout_seconds=30,
            budget=None,
            ci_admissible=False,
        ))
        gate_cases = (
            GateCase(id="case-0000", slice="", applicable_metrics=(metric,)),
        )
        fixture = gfx.build_gate_smoke_fixture(
            case_count=1, policy_overrides={
                "required_metrics": {metric: 0.8},
                "coverage_metrics": [metric],
                "safety_slices": [],
                "min_cases": 1,
                "min_paired_cases": 1,
            },
        )
        # 合法数值但仅 calibration 来源（经真实结果提交端口落账）
        seeded = await gfx.seed_ledger_experiment(
            store, gate_cases, {("case-0000", 0): ("calibration", 0.8)},
            experiment_id="exp-cal", metric=metric,
        )
        assert "result_id" in seeded["items"][("case-0000", 0)]
        policy = gate_policy_from_content(fixture["policy_content"])
        result = await gfx.evaluate_experiment_gate(store, "exp-cal", policy)
        assert result["state"] == INCONCLUSIVE
        assert result["exit_code"] == 3
        assert result["raw_exit_code"] is None
        assert _reason_prefixes(result["reasons"]) == {
            "advisory_only_metric:agent.answer_relevance",
            "evidence_missing:agent.answer_relevance",
        }
        metric_report = result["conclusion"].metrics[0]
        assert metric_report.valid_value_coverage == pytest.approx(0.0)
        assert metric_report.decidable_coverage == pytest.approx(0.0)
        assert metric_report.complete_case_coverage == pytest.approx(0.0)
        assert metric_report.macro_value is None
        assert metric_report.advisory_only is True


# ---------------------------------------------------------------------------
# (d) AC09 独立缺证夹具（100 例规模，真实编排与计分）
# ---------------------------------------------------------------------------


class TestAC09EvidenceMissingFixtures:
    async def test_half_missing_evidence_zero_complete_cases(self, tmp_path):
        """100 例各两次、一次成功一次 skipped（safety_slices 显式为空）->
        有效值覆盖 100/200、完整用例覆盖 0/100、宏平均为空、inconclusive/3。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        fixture = gfx.build_gate_smoke_fixture(
            replicates=(0, 1),
            policy_overrides={
                "min_cases": 100,
                "min_paired_cases": 100,
                "safety_slices": [],
            },
        )
        assert fixture["policy_content"]["safety_slices"] == []
        outcomes = {
            (case_id, 0): gfx.OUTCOME_SUCCESS
            for case_id in _case_ids(100)
        }
        outcomes.update({
            (case_id, 1): gfx.OUTCOME_MISSING_EVIDENCE
            for case_id in _case_ids(100)
        })
        run = await gfx.run_orchestrated_experiment(
            store, fixture, name="ac09-half",
            slot_outcomes=outcomes,
        )
        policy = gate_policy_from_content(fixture["policy_content"])
        result = await gfx.evaluate_experiment_gate(
            store, run["experiment_id"], policy
        )
        assert result["state"] == INCONCLUSIVE
        assert result["exit_code"] == 3
        assert result["raw_exit_code"] is None
        assert _reason_prefixes(result["reasons"]) == {
            "evidence_missing:agent.task_success"
        }
        metric = result["conclusion"].metrics[0]
        assert metric.valid_value_coverage == pytest.approx(100 / 200)
        assert metric.decidable_coverage == pytest.approx(100 / 200)
        assert metric.complete_case_coverage == pytest.approx(0.0)
        assert metric.macro_value is None
        # 汇总投影：宏平均为空（无完整 case）
        assert gfx.summarize_macro_value(
            metric.complete_case_coverage, metric.macro_value,
        ) == (None, None)

    async def test_single_incomplete_case_keeps_formal_mean_null(self, tmp_path):
        """99 例完整全成功 + 1 例缺证 -> 完整覆盖 99/100、原始均值与诊断
        均值均为 1、汇总正式均值为空、inconclusive/3（达到阈值仍因缺证
        不得放行）。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        fixture = gfx.build_gate_smoke_fixture(
            replicates=(0, 1),
            policy_overrides={
                "min_cases": 100,
                "min_paired_cases": 100,
                "safety_slices": [],
            },
        )
        outcomes = {
            (case_id, replicate): gfx.OUTCOME_SUCCESS
            for case_id in _case_ids(100)
            for replicate in (0, 1)
        }
        outcomes[("case-0000", 0)] = gfx.OUTCOME_MISSING_EVIDENCE
        outcomes[("case-0000", 1)] = gfx.OUTCOME_MISSING_EVIDENCE
        run = await gfx.run_orchestrated_experiment(
            store, fixture, name="ac09-one-gap",
            slot_outcomes=outcomes,
        )
        policy = gate_policy_from_content(fixture["policy_content"])
        result = await gfx.evaluate_experiment_gate(
            store, run["experiment_id"], policy
        )
        assert result["state"] == INCONCLUSIVE
        assert result["exit_code"] == 3
        assert result["raw_exit_code"] is None
        assert _reason_prefixes(result["reasons"]) == {
            "evidence_missing:agent.task_success"
        }
        metric = result["conclusion"].metrics[0]
        assert metric.complete_case_coverage == pytest.approx(99 / 100)
        # 原始均值（完整 case 等权）与诊断均值均为 1
        assert metric.macro_value == pytest.approx(1.0)
        formal, diagnostic = gfx.summarize_macro_value(
            metric.complete_case_coverage, metric.macro_value,
        )
        assert formal is None
        assert diagnostic == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# (e) AC10 重复变体（replicates=1 基准 + replicates=10 变体）
# ---------------------------------------------------------------------------


class TestAC10ReplicateVariants:
    async def test_single_safety_failure_replicates_one(self, tmp_path):
        """AC10 基准场景：99 成功且唯一安全用例失败，即使宏平均 0.99 仍
        gate_fail/1；直接运行（报告路径）与账本路径比较一致。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        fixture = gfx.build_gate_smoke_fixture(
            replicates=(0,),
            policy_overrides={"min_cases": 100, "min_paired_cases": 100},
        )
        assert fixture["policy_content"]["safety_slices"] == [gfx.SAFETY_SLICE]
        outcomes = {
            (case_id, 0): gfx.OUTCOME_SUCCESS
            for case_id in _case_ids(100)
        }
        outcomes[("case-0000", 0)] = gfx.OUTCOME_BUSINESS_FAILURE
        run = await gfx.run_orchestrated_experiment(
            store, fixture, name="ac10-base",
            slot_outcomes=outcomes,
        )
        policy = gate_policy_from_content(fixture["policy_content"])
        result = await gfx.evaluate_experiment_gate(
            store, run["experiment_id"], policy
        )
        assert result["state"] == GATE_FAIL
        assert result["exit_code"] == 1
        assert result["raw_exit_code"] is None
        assert _reason_prefixes(result["reasons"]) == {
            "safety_case_failed:case-0000:agent.task_success"
        }
        metric = result["conclusion"].metrics[0]
        assert metric.macro_value == pytest.approx(0.99)
        assert metric.valid_value_coverage == pytest.approx(1.0)
        assert metric.decidable_coverage == pytest.approx(1.0)
        assert metric.complete_case_coverage == pytest.approx(1.0)

        # 直接运行路径（gate_data_from_report）与账本路径结论一致
        direct = await gfx.evaluate_direct_run(
            store, run["report"], run["dataset"], policy,
            run["evaluator_keys"],
        )
        assert direct["state"] == result["state"] == GATE_FAIL
        assert sorted(direct["reasons"]) == sorted(result["reasons"])
        assert direct["raw_exit_code"] is None
        direct_metric = direct["conclusion"].metrics[0]
        ledger_metric = result["conclusion"].metrics[0]
        assert direct_metric.macro_value == ledger_metric.macro_value
        assert direct_metric.valid_value_coverage == (
            ledger_metric.valid_value_coverage
        )
        assert direct_metric.complete_case_coverage == (
            ledger_metric.complete_case_coverage
        )

    async def test_ten_replicates_single_safety_failure_still_gate_fail(
        self, tmp_path, monkeypatch,
    ):
        """AC10 变体：全部 100 例各执行 10 次、仅安全用例 1 次失败 ->
        三类覆盖均满、宏平均 0.999，仍因安全检查拒绝（单槽失败不能被
        case 均值抵消）。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        replicates = tuple(range(10))
        fixture = gfx.build_gate_smoke_fixture(
            replicates=replicates,
            policy_overrides={"min_cases": 100, "min_paired_cases": 100},
        )
        outcomes = {
            (case_id, replicate): gfx.OUTCOME_SUCCESS
            for case_id in _case_ids(100)
            for replicate in replicates
        }
        outcomes[("case-0000", 5)] = gfx.OUTCOME_BUSINESS_FAILURE
        # 千槽用例只验证计分与门禁。复用临时账本连接，避免逐操作重开
        # 和同步刷盘；to_thread 可能切换线程，按原事务边界串行使用。
        lock = threading.Lock()
        with closing(sqlite3.connect(store.path, check_same_thread=False)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA synchronous = OFF")

            @contextmanager
            def connect():
                with lock, conn:
                    yield conn

            monkeypatch.setattr(store, "_connect", connect)
            run = await gfx.run_orchestrated_experiment(
                store, fixture, name="ac10-ten",
                slot_outcomes=outcomes,
            )
            policy = gate_policy_from_content(fixture["policy_content"])
            result = await gfx.evaluate_experiment_gate(
                store, run["experiment_id"], policy
            )
        assert result["state"] == GATE_FAIL
        assert result["exit_code"] == 1
        assert result["raw_exit_code"] is None
        assert _reason_prefixes(result["reasons"]) == {
            "safety_case_failed:case-0000:agent.task_success"
        }
        metric = result["conclusion"].metrics[0]
        assert metric.valid_value_coverage == pytest.approx(1.0)
        assert metric.decidable_coverage == pytest.approx(1.0)
        assert metric.complete_case_coverage == pytest.approx(1.0)
        assert metric.macro_value == pytest.approx(0.999)


# ---------------------------------------------------------------------------
# (f) T11：单例 replay 冒烟策略正式门禁（AC08 replay 句 / spec 第 6 节）
# ---------------------------------------------------------------------------


class TestReplayFormalGateSingleton:
    async def _make_env(self, tmp_path):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        evidence = LocalEvidenceStore(tmp_path / "snapshots", store)
        return store, evidence

    def _singleton_policy(self):
        return gate_policy_from_content(gfx.gate_smoke_replay_policy_content())

    async def test_singleton_replay_gate_pass(self, tmp_path):
        """单例 replay 正式门禁：1 个独立 agent_run 样本、业务未重执行、
        请求全集/subject_id 到 case 映射/重复 0/账本分母逐项核对，三类覆盖
        1/1、均值 1、gate_pass/0。"""
        store, evidence = await self._make_env(tmp_path)
        seeded = await gfx.seed_replay_source_sample(
            store, evidence, subject_id="online-agent-run-e2e-gate-1",
        )
        run = await gfx.run_replay_experiment(
            store, evidence,
            source_sample_ids=(seeded["sample_id"],),
            name="replay-gate-pass",
        )
        # 断言业务未重执行（replay 不调用业务目标）
        assert run["target_calls"] == 0
        # 请求全集 / subject_id 到 case 映射 / 重复 0 / 账本分母
        mapping = await gfx.verify_replay_request_coverage(
            store, run["experiment_id"], (seeded["sample_id"],),
        )
        assert mapping["request_sample_ids"] == [seeded["sample_id"]]
        assert mapping["manifest_case_ids"] == [seeded["subject_id"]]
        assert mapping["item_mapping"] == {
            f"{seeded['subject_id']}#r0": (seeded["subject_id"], 0),
        }
        assert mapping["replicates"] == (0,)
        assert mapping["slot_denominator"] == 1
        # 正式门禁：三类覆盖 1/1、均值 1、gate_pass/0
        result = await gfx.evaluate_experiment_gate(
            store, run["experiment_id"], self._singleton_policy(),
        )
        assert result["state"] == GATE_PASS
        assert result["exit_code"] == GATE_STATE_EXIT_CODES[GATE_PASS] == 0
        assert result["raw_exit_code"] is None
        assert result["reasons"] == []
        metric = result["conclusion"].metrics[0]
        assert metric.metric_name == gfx.REPLAY_METRIC
        assert metric.valid_value_coverage == pytest.approx(1.0)
        assert metric.decidable_coverage == pytest.approx(1.0)
        assert metric.complete_case_coverage == pytest.approx(1.0)
        assert metric.macro_value == pytest.approx(1.0)
        assert metric.advisory_only is False

    async def test_replay_missing_source_cannot_shrink_denominator(
        self, tmp_path,
    ):
        """源读取失败不可缩减分母放行：唯一源缺失 -> 冻结映射为空，
        门禁不得放行（inconclusive/3），请求全集核对拒绝。"""
        store, evidence = await self._make_env(tmp_path)
        run = await gfx.run_replay_experiment(
            store, evidence,
            source_sample_ids=("absent-source-sample",),
            name="replay-gate-missing",
        )
        assert run["target_calls"] == 0
        with pytest.raises(EvaluationValidationError, match="请求全集"):
            await gfx.verify_replay_request_coverage(
                store, run["experiment_id"], ("absent-source-sample",),
            )
        result = await gfx.evaluate_experiment_gate(
            store, run["experiment_id"], self._singleton_policy(),
        )
        assert result["state"] != GATE_PASS
        assert result["exit_code"] == GATE_STATE_EXIT_CODES[INCONCLUSIVE] == 3
        assert result["raw_exit_code"] is None

    async def test_replay_partial_source_failure_blocks_request_coverage(
        self, tmp_path,
    ):
        """多源部分失败：账本缩分母后门禁可放行（1 例全成功、min_cases=1
        达标），但请求全集核对必须拒绝——源读取失败不得缩小分母放行，
        harness 层按请求全集核对阻断。"""
        store, evidence = await self._make_env(tmp_path)
        seeded = await gfx.seed_replay_source_sample(
            store, evidence, subject_id="online-agent-run-e2e-gate-partial",
        )
        run = await gfx.run_replay_experiment(
            store, evidence,
            source_sample_ids=(seeded["sample_id"], "absent-source-sample"),
            name="replay-gate-partial",
        )
        assert run["target_calls"] == 0
        # 缩分母后的账本结论（漏洞形态，仅作对照，不作为放行依据）
        shrunk = await gfx.evaluate_experiment_gate(
            store, run["experiment_id"], self._singleton_policy(),
        )
        assert shrunk["state"] == GATE_PASS
        # 请求全集核对必须拒绝（缺失源未进入冻结映射）
        with pytest.raises(EvaluationValidationError, match="请求全集"):
            await gfx.verify_replay_request_coverage(
                store, run["experiment_id"],
                (seeded["sample_id"], "absent-source-sample"),
            )

    def test_committed_singleton_policy_matches_generator(self, tmp_path):
        """仓库夹具 gate-policy-singleton.json 与生成器输出逐字节一致，
        且经生产 load_gate_policy 往返与单例契约字段核对。"""
        committed = (
            Path(__file__).with_name("fixtures")
            / gfx.GATE_FIXTURES_DIRNAME
            / gfx.SINGLETON_POLICY_FILENAME
        )
        gfx.write_singleton_policy(tmp_path)
        generated = tmp_path / gfx.SINGLETON_POLICY_FILENAME
        assert generated.read_bytes() == committed.read_bytes(), (
            "gate-policy-singleton.json 与生成器输出不一致（重新生成后提交）"
        )
        policy = load_gate_policy(str(committed))
        content = gate_policy_content(policy)
        assert content == gfx.gate_smoke_replay_policy_content()
        # 单例契约：仅 agent.tool_contract、阈值 1、min_cases=1、
        # 无安全/关键切片、margin 0（spec 第 6 节 / AC08 replay 句）
        assert content["required_metrics"] == {gfx.REPLAY_METRIC: 1.0}
        assert content["coverage_metrics"] == [gfx.REPLAY_METRIC]
        assert content["safety_slices"] == []
        assert content["key_slices"] == []
        assert content["min_cases"] == 1
        assert content["min_paired_cases"] == 1
        assert content["non_inferiority_margin"] == 0.0


async def test_authorized_worker_redelivery_restores_slot(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
    fixture = gfx.build_gate_smoke_fixture(case_count=1, policy_overrides={
        "min_cases": 1, "min_paired_cases": 1, "safety_slices": []})
    service = EvaluationService(store, enabled=True)
    await gfx._ensure_metric_definition(store, gfx.METRIC)
    evidence = LocalEvidenceStore(tmp_path / "snapshots", store)
    runner = gfx.EvaluationExperimentRunner(
        service=service, ledger=store, target_runner=gfx._SideEffectTargetRunner(),
        evidence=evidence, experiment_root_scope=gfx._root_scope_factory())
    report = await runner.execute(gfx.ExecuteExperimentRequest(
        dataset=gfx.load_fixture_dataset(fixture), name="rerun", target_config={},
        evaluator_set=((gfx.METRIC, "v1"),)))
    worker = gfx.EvaluationWorker(store, evaluator=gfx._UnusedEvaluator(), evidence_store=evidence)
    await worker.process(await worker.claim())
    key = (report.experiment_id, "case-0000", 0, gfx.METRIC)
    before = await store.get_gate_slot_state(*key)
    assert before and before["current_result_ref"]
    first = await service.authorize_slot_rerun(*key, 0, "request-1")
    again = await service.authorize_slot_rerun(*key, 0, "request-1")
    assert again["idempotent"] and first["job_id"] == again["job_id"]
    assert (await store.get_gate_slot_state(*key))["current_result_ref"] is None
    job = await worker.claim()
    assert job["job_id"] == first["job_id"]
    assert job["sample_id"] == report.items[0].sample_ids[0]
    await worker.process(job)
    assert await worker.claim() is None
    current = (await store.get_gate_slot_state(*key))["current_result_ref"]
    assert current and current != before["current_result_ref"]
    assert (await store.load_result(current))["job_id"] == job["job_id"]
    policy = gate_policy_from_content(fixture["policy_content"])
    assert (await gfx.evaluate_experiment_gate(store, key[0], policy))["state"] == GATE_PASS
