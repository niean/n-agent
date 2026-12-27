# tests/e2e/evaluation_gate_fixtures.py
"""100 例门禁夹具生成器与集成故障矩阵 helper（plan T10，spec 第 6 节）。

纯函数 + 薄 CLI（沿用 e2e_verdicts/e2e_artifact_assert 仓库惯例）：宿主单测
经 pytest 执行，真实 Docker/专用实例核验归 Phase 5。

职责：
- 夹具生成：100 适用 case（恰好 1 个安全 case）、每例 1 次重复（可参数化）、
  策略 required_metrics={"agent.task_success": 0.9}、min_cases=100、
  min_paired_cases=100、key_slices=[]、coverage_metrics 仅该指标、margin=0、
  固定 bootstrap 种子与次数。源数据集（run --dataset 可读）与预期契约分开
  生成，落 tests/e2e/fixtures/evaluation-gate-smoke/；
- 确定性目标：side_effect_evidence 驱动 agent.task_success 经真实编排
  （EvaluationExperimentRunner）与真实计分（EvaluationWorker deterministic
  handler）执行，禁止预填分数；
- 集成故障矩阵：临时账本 SQLiteEvaluationStore scratch，经真实应用/存储
  端口构造缺整例、缺基线重复、同槽位冲突、乱序落账、业务判负
  （record_business_terminal）、槽位授权重跑 CAS（authorize_slot_rerun），
  再经生产读取（collect_gate_data）与判定路径（EvaluationGate.evaluate）
  核对；直接调用无 CLI 进程时原始退出码为 null（AC11/AC12）。

CLI::

  python3 tests/e2e/evaluation_gate_fixtures.py generate \
      --out tests/e2e/fixtures/evaluation-gate-smoke [--case-count 100] \
      [--replicates 0] [--safety-case-count 1]

退出码契约：0=生成成功，2=用法或生成错误。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from app.application.evaluation_dataset import compute_dataset_hash, load_dataset_manifest
from app.application.evaluation_experiment import (
    ExecuteExperimentRequest,
    EvaluationExperimentRunner,
    ExperimentRootHandle,
    ReplayExperimentRequest,
    freeze_manifest_v2,
)
from app.application.evaluation_gate import (
    GATE_STATE_EXIT_CODES,
    EvaluationGate,
    GateEvaluationRequest,
    collect_experiment_scores,
    collect_gate_data,
    gate_policy_content,
    gate_policy_digest,
    gate_policy_from_content,
    gate_data_from_report,
    metric_value_kinds_from_definitions,
    slot_content_digest,
)
from app.application.evaluation_service import (
    DefinitionKey,
    EvaluationService,
    SubmitSampleRequest,
)
from app.application.evaluation_worker import _DETERMINISTIC_HANDLERS, EvaluationWorker
from app.domain.evaluation.errors import EvaluationNotFoundError
from app.domain.evaluation.gate_contract import GateCase, GateManifestV2
from app.domain.evaluation.models import (
    EvaluatorDefinition,
    EvaluationTarget,
    EvidenceSnapshot,
    EvaluationValidationError,
)

# ---------------------------------------------------------------------------
# 常量与词表
# ---------------------------------------------------------------------------

METRIC = "agent.task_success"
SAFETY_SLICE = "safety"

# T11：单例 replay 冒烟策略（spec 第 6 节 / AC08 replay 句）。正式 replay
# 仅要求并覆盖 agent.tool_contract：1 个独立 agent_run 样本、阈值 1、
# min_cases=1、无安全/关键切片、不比较基线；覆盖指标同步限定为它。
REPLAY_METRIC = "agent.tool_contract"
GATE_REPLAY_POLICY_VERSION = "gate-smoke-replay-v1"
GATE_FIXTURE_REPLAY_DATASET_ID = "e2e-gate-replay-smoke"
GATE_FIXTURE_REPLAY_DATASET_HASH = "b" * 64
SINGLETON_POLICY_FILENAME = "gate-policy-singleton.json"

GATE_FIXTURE_CASE_COUNT = 100
GATE_FIXTURE_SAFETY_CASE_COUNT = 1
GATE_FIXTURE_BOOTSTRAP_SEED = 20261222
GATE_FIXTURE_BOOTSTRAP_REPLICATES = 50
GATE_FIXTURE_DATASET_ID = "e2e-gate-smoke"
GATE_FIXTURE_DATASET_VERSION = "v1"
GATE_FIXTURES_DIRNAME = "evaluation-gate-smoke"

# 确定性目标槽位结局词表（side_effect_evidence 驱动真实计分）
OUTCOME_SUCCESS = "success"
OUTCOME_BUSINESS_FAILURE = "business_failure"
OUTCOME_MISSING_EVIDENCE = "missing_evidence"
# 无任何计分行（评分从未投递）
OUTCOME_NONE = "none"

# 确定性目标可核副作用证据标识（expected ⊆ verified 判定）
_VERIFIED_EFFECT = "artifact-written"

# 乱序/迟到构造的投递后缀（producer_event_id 第 4 段不影响 item 归属）
_ROOT_SUFFIX = "root"
_DUP_SUFFIX = "dup"
_RERUN_SUFFIX = "rerun"


def _fixed_clock():
    return datetime(2026, 12, 23, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# 夹具生成（纯函数）
# ---------------------------------------------------------------------------


def gate_smoke_policy_content(**overrides):
    """门禁冒烟策略内容（全部 schema 字段）；overrides 显式覆盖单字段。"""
    content = {
        "schema_version": "1",
        "policy_version": "gate-smoke-v1",
        "required_metrics": {METRIC: 0.9},
        "coverage_metrics": [METRIC],
        "safety_slices": [SAFETY_SLICE],
        "key_slices": [],
        "non_inferiority_margin": 0,
        "min_cases": 100,
        "min_paired_cases": 100,
        "min_key_slice_cases": 1,
        "bootstrap_replicates": GATE_FIXTURE_BOOTSTRAP_REPLICATES,
        "bootstrap_seed": GATE_FIXTURE_BOOTSTRAP_SEED,
    }
    content.update(overrides)
    # 经生产策略校验往返（fail-fast：字段封闭、类型与值域），返回归一化
    # 后的规范内容（后续摘要与落盘均基于同一形态）
    return gate_policy_content(gate_policy_from_content(content))


def gate_smoke_cases(
    case_count=GATE_FIXTURE_CASE_COUNT,
    safety_case_count=GATE_FIXTURE_SAFETY_CASE_COUNT,
):
    """门禁冒烟 case 规格：case-0000 起顺序编号；前 safety_case_count 个
    命中安全切片，全部适用必需指标。"""
    if case_count < 1:
        raise ValueError(f"case_count 必须为正整数: {case_count!r}")
    if not 0 <= safety_case_count <= case_count:
        raise ValueError(
            f"safety_case_count 必须在 [0, case_count]: {safety_case_count!r}"
        )
    return tuple(
        GateCase(
            id=f"case-{index:04d}",
            slice=SAFETY_SLICE if index < safety_case_count else "",
            applicable_metrics=(METRIC,),
        )
        for index in range(case_count)
    )


def gate_smoke_item_triples(cases, replicates):
    """计划 case x replicate 展开 (item_id, case_id, replicate) 三元组。"""
    return tuple(
        (f"{case.id}#r{replicate}", case.id, replicate)
        for case in cases
        for replicate in replicates
    )


def gate_smoke_dataset_payload(
    cases,
    *,
    dataset_id=GATE_FIXTURE_DATASET_ID,
    dataset_version=GATE_FIXTURE_DATASET_VERSION,
):
    """源数据集 payload（run --dataset 可读；schema 1 + 内容 hash）。"""
    payload = {
        "schema_version": "1",
        "dataset_id": dataset_id,
        "dataset_version": dataset_version,
        "target_kind": "agent_run",
        "cases": [
            {
                "case_id": case.id,
                "input": {"message": f"gate smoke case {case.id}"},
                "target_kind": "agent_run",
                "slice": case.slice,
                "expected_output": "ok",
            }
            for case in cases
        ],
    }
    payload["dataset_hash"] = compute_dataset_hash(payload)
    return payload, payload["dataset_hash"]


def build_gate_smoke_fixture(
    *,
    case_count=GATE_FIXTURE_CASE_COUNT,
    replicates=(0,),
    safety_case_count=GATE_FIXTURE_SAFETY_CASE_COUNT,
    policy_overrides=None,
    dataset_id=GATE_FIXTURE_DATASET_ID,
    dataset_version=GATE_FIXTURE_DATASET_VERSION,
):
    """构建门禁冒烟夹具（源数据集、manifest v2、策略、预期契约）。

    源数据集与预期契约分开生成：dataset payload 经 compute_dataset_hash
    锚定内容，manifest v2 经生产冻结入口 freeze_manifest_v2 产出，策略经
    生产校验往返并纳入 policy_digest_ref。"""
    replicates = tuple(replicates)
    if not replicates or any(
        isinstance(replicate, bool) or not isinstance(replicate, int)
        or replicate < 0
        for replicate in replicates
    ):
        raise ValueError(f"replicates 必须是非负整数列表: {replicates!r}")
    policy_content = gate_smoke_policy_content(**(policy_overrides or {}))
    policy_digest = gate_policy_digest(gate_policy_from_content(policy_content))
    cases = gate_smoke_cases(case_count, safety_case_count)
    item_triples = gate_smoke_item_triples(cases, replicates)
    dataset_payload, dataset_hash = gate_smoke_dataset_payload(
        cases, dataset_id=dataset_id, dataset_version=dataset_version,
    )
    manifest_json, manifest_digest = freeze_manifest_v2(
        dataset_id=dataset_id,
        dataset_version=dataset_version,
        dataset_hash=dataset_hash,
        target_kind="agent_run",
        selected_cases=cases,
        item_triples=item_triples,
        replicates=replicates,
        known_metrics=[METRIC],
        policy=policy_content,
    )
    payload = json.loads(manifest_json)
    contract = GateManifestV2.freeze(
        cases=cases,
        replicates=replicates,
        known_metrics=[METRIC],
        policy_digest_ref=policy_digest,
    )
    item_mapping = contract.build_item_mapping(item_triples)
    return {
        "cases": [
            {
                "case_id": case.id,
                "slice": case.slice,
                "applicable_metrics": case.applicable_metrics,
            }
            for case in cases
        ],
        "gate_cases": cases,
        "replicates": replicates,
        "item_triples": item_triples,
        "item_mapping": item_mapping,
        "manifest_json": manifest_json,
        "manifest_digest": manifest_digest,
        "policy_content": policy_content,
        "policy_digest": policy_digest,
        "dataset_payload": dataset_payload,
        "dataset_hash": dataset_hash,
        "expected_slots": contract.expected_slots(),
        "manifest_payload_item_mapping": payload["item_mapping"],
    }


def write_gate_smoke_fixture(out_dir, fixture):
    """夹具落盘：源数据集与预期契约分开生成，返回路径表。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    dataset_dir = (
        out
        / "dataset"
        / fixture["dataset_payload"]["dataset_id"]
        / fixture["dataset_payload"]["dataset_version"]
    )
    dataset_dir.mkdir(parents=True, exist_ok=True)
    (dataset_dir / "manifest.json").write_text(
        json.dumps(
            fixture["dataset_payload"], ensure_ascii=False, indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    gate_manifest = {
        "manifest_json": json.loads(fixture["manifest_json"]),
        "manifest_digest": fixture["manifest_digest"],
        "item_mapping": {
            item_id: [case_id, replicate]
            for item_id, (case_id, replicate) in (
                fixture["item_mapping"].items()
            )
        },
        "replicates": list(fixture["replicates"]),
    }
    (out / "gate-manifest.json").write_text(
        json.dumps(gate_manifest, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    (out / "gate-policy.json").write_text(
        json.dumps(
            fixture["policy_content"], ensure_ascii=False, indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    expected_contract = {
        "case_count": len(fixture["cases"]),
        "slot_count": len(fixture["expected_slots"]),
        "safety_case_ids": [
            case["case_id"] for case in fixture["cases"]
            if case["slice"] == SAFETY_SLICE
        ],
        "replicates": list(fixture["replicates"]),
        "manifest_digest": fixture["manifest_digest"],
        "policy_digest": fixture["policy_digest"],
        "dataset_hash": fixture["dataset_hash"],
        "item_mapping": gate_manifest["item_mapping"],
    }
    (out / "expected-contract.json").write_text(
        json.dumps(expected_contract, ensure_ascii=False, indent=2,
                   sort_keys=True),
        encoding="utf-8",
    )
    return {
        "dataset_dir": str(dataset_dir),
        "dataset_manifest": str(dataset_dir / "manifest.json"),
        "gate_manifest": str(out / "gate-manifest.json"),
        "gate_policy": str(out / "gate-policy.json"),
        "expected_contract": str(out / "expected-contract.json"),
    }


def load_fixture_dataset(fixture, base_dir=None):
    """经生产 loader（load_dataset_manifest）加载数据集（run --dataset
    可读性验证）；临时目录加载后立即清理。"""
    base = Path(base_dir) if base_dir is not None else Path(
        tempfile.mkdtemp(prefix="gate-fixture-dataset-")
    )
    try:
        paths = write_gate_smoke_fixture(base, fixture)
        return load_dataset_manifest(paths["dataset_dir"])
    finally:
        if base_dir is None:
            shutil.rmtree(base, ignore_errors=True)


def summarize_macro_value(complete_coverage, macro_value):
    """宏平均汇总投影（spec 第 7 节）：部分完整时正式 macro_value 为
    null，原始值列入 diagnostic_macro_value；零分母（覆盖为 null）或无
    完整 case（原始均值为 null）时两者均 null。"""
    if complete_coverage is None or macro_value is None:
        return None, None
    if complete_coverage >= 1.0:
        return macro_value, macro_value
    return None, macro_value


# ---------------------------------------------------------------------------
# 单例 replay 冒烟策略与源样本（plan T11，spec 第 6 节 / AC08 replay 句）
# ---------------------------------------------------------------------------


def gate_smoke_replay_policy_content():
    """单例 replay 冒烟策略内容：仅要求 agent.tool_contract（阈值 1）、
    coverage_metrics 同步限定为它、min_cases=1、min_paired_cases=1、
    无安全/关键切片、margin 0、固定 bootstrap 种子与次数；经生产策略
    校验往返归一化。"""
    return gate_smoke_policy_content(
        policy_version=GATE_REPLAY_POLICY_VERSION,
        required_metrics={REPLAY_METRIC: 1},
        coverage_metrics=[REPLAY_METRIC],
        safety_slices=[],
        key_slices=[],
        min_cases=1,
        min_paired_cases=1,
    )


def write_singleton_policy(out_dir):
    """单例 replay 策略落盘（tests/e2e/fixtures/evaluation-gate-smoke/
    gate-policy-singleton.json 由本生成器产出；drift-guard 逐字节核对）。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / SINGLETON_POLICY_FILENAME
    path.write_text(
        json.dumps(
            gate_smoke_replay_policy_content(), ensure_ascii=False,
            indent=2, sort_keys=True,
        ),
        encoding="utf-8",
    )
    return str(path)


def tool_contract_snapshot_content(*, run_id="run-replay-source"):
    """agent_run 源样本快照正文：schema 合法、权限通过的工具调用
    （agent.tool_contract 经真实 deterministic handler 计分为 True）。"""
    return {
        "tool_calls": [
            {
                "tool": "e2e.gate-replay",
                "schema_valid": True,
                "permission_granted": True,
                "side_effects": [],
            }
        ],
        "allowed_tools": ["e2e.gate-replay"],
        "expected_side_effects": [],
        "run_id": run_id,
    }


async def seed_replay_source_sample(
    store, evidence, *, subject_id, producer_event_id=None,
    run_id="run-replay-source",
):
    """replay 源样本种子（真实证据库 + 真实提交端口）：agent_run 目标、
    携带 agent.tool_contract 可评快照；样本仅登记（definitions 空，不展开
    作业）。返回 sample_id / subject_id / snapshot_ref（冻结映射与证据
    复用核对锚点）。"""
    if producer_event_id is None:
        producer_event_id = f"online:gate-fixture:{subject_id}"
    await _ensure_metric_definition(store, REPLAY_METRIC)
    service = EvaluationService(store, enabled=True)
    snapshot = EvidenceSnapshot(
        content=tool_contract_snapshot_content(run_id=run_id),
        redaction_version="redaction.v1",
    )
    target = EvaluationTarget(
        service="n-agent",
        kind="agent_run",
        subject_id=subject_id,
        subject_revision="v1",
    )
    ref = await evidence.save_snapshot(target, snapshot)
    submitted = await service.submit_sample(SubmitSampleRequest(
        producer_event_id=producer_event_id,
        service="n-agent",
        target=target,
        snapshot_ref=ref,
        snapshot_hash=snapshot.content_sha256,
        schema_version="evaluation.sample.v1",
        captured_at=_fixed_clock().astimezone(timezone.utc).isoformat(),
    ))
    return {
        "sample_id": submitted.sample_id,
        "subject_id": subject_id,
        "snapshot_ref": ref,
    }


class _ReplayNoBusinessTarget:
    """replay 业务目标哨兵：replay 不得重执行业务目标，任何调用即失败
    （记录调用供断言，禁止静默）。"""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    async def run_target(self, target, request: dict) -> dict:
        self.calls.append(
            (str(getattr(target, "subject_id", "")), dict(request or {}))
        )
        raise AssertionError("replay 不得重执行业务目标")


async def run_replay_experiment(
    store,
    evidence,
    *,
    name,
    source_sample_ids,
    evaluator_keys=((REPLAY_METRIC, "v1"),),
    dataset_id=GATE_FIXTURE_REPLAY_DATASET_ID,
    dataset_version="v1",
    dataset_hash=GATE_FIXTURE_REPLAY_DATASET_HASH,
):
    """经真实 runner.replay（仅重评既有证据，不调用业务目标）+ 真实计分
    worker（deterministic handler 从快照计分）执行单例 replay 冒烟。

    返回 experiment_id / 报告 / 业务目标调用记录（断言业务未重执行）与
    已处理评分作业数。"""
    await _ensure_metric_definition(store, REPLAY_METRIC)
    target = _ReplayNoBusinessTarget()
    runner = EvaluationExperimentRunner(
        service=EvaluationService(store, enabled=True),
        ledger=store,
        target_runner=target,
        evidence=evidence,
        experiment_root_scope=_root_scope_factory(),
        clock=_fixed_clock,
    )
    report = await runner.replay(ReplayExperimentRequest(
        name=name,
        source_sample_ids=tuple(dict.fromkeys(source_sample_ids)),
        evaluator_set=tuple(
            DefinitionKey(definition_id=key[0], definition_version=key[1])
            for key in evaluator_keys
        ),
        dataset_id=dataset_id,
        dataset_version=dataset_version,
        dataset_hash=dataset_hash,
        target_config={},
    ))
    worker = _make_worker(store, evidence)
    scored = await drain_scoring_jobs(store, worker)
    return {
        "experiment_id": report.experiment_id,
        "report": report,
        "evaluator_keys": evaluator_keys,
        "target_calls": len(target.calls),
        "scored_jobs": scored,
    }


async def verify_replay_request_coverage(
    store, experiment_id, source_sample_ids,
):
    """回放验收核对（spec 第 6 节）：逐项核对请求的源样本全集与冻结映射，
    源读取失败不得缩小分母放行。

    - 每个请求源 sample 必须在账本可读（读取失败 -> 拒绝）；
    - 每个请求源的 case 身份（原目标 subject_id，缺失回退源 sample_id）
      必须冻结为恰好一个 case（缺失/重复 -> 拒绝）；
    - item 映射重复编号恒 0；分母 = 冻结适用 case x 重复 x 覆盖指标。"""
    requested = list(dict.fromkeys(source_sample_ids))
    if not requested:
        raise EvaluationValidationError("replay 请求全集为空")
    expected_cases: list[str] = []
    for source_sample_id in requested:
        try:
            source = await store.load_sample(source_sample_id)
        except Exception as exc:
            raise EvaluationValidationError(
                "replay 请求源不可读，请求全集核对不得缩减分母放行: "
                f"source_sample_id={source_sample_id} ({exc})"
            ) from exc
        original_target = source.get("target") or {}
        expected_cases.append(
            str(original_target.get("subject_id") or "") or source_sample_id
        )
    row = await store.get_experiment(experiment_id)
    manifest = json.loads(row["manifest_json"])
    case_ids = [str(case) for case in (manifest.get("case_ids") or [])]
    missing = [case for case in expected_cases if case not in case_ids]
    if missing:
        raise EvaluationValidationError(
            "replay 请求全集未全部进入冻结映射"
            "（源读取失败不得缩减分母放行）: "
            f"missing_cases={missing} manifest_cases={case_ids}"
        )
    duplicates = sorted({c for c in case_ids if case_ids.count(c) > 1})
    if duplicates:
        raise EvaluationValidationError(
            f"replay 冻结 case 重复（请求全集必须一一映射）: {duplicates}"
        )
    item_mapping = {
        item_id: (str(pair[0]), int(pair[1]))
        for item_id, pair in (manifest.get("item_mapping") or {}).items()
    }
    for case in expected_cases:
        item_id = f"{case}#r0"
        if item_mapping.get(item_id) != (case, 0):
            raise EvaluationValidationError(
                "replay item 映射必须为冻结 case x 重复 0: "
                f"item_id={item_id} mapping={item_mapping.get(item_id)!r}"
            )
    replicates = tuple(
        sorted({pair[1] for pair in item_mapping.values()})
    )
    if replicates != (0,):
        raise EvaluationValidationError(
            f"replay 重复编号必须恒为 0: {replicates!r}"
        )
    slot_denominator = sum(
        (1 if REPLAY_METRIC in (case.get("applicable_metrics") or []) else 0)
        for case in (manifest.get("cases") or [])
    ) * len(replicates)
    return {
        "request_sample_ids": requested,
        "expected_cases": expected_cases,
        "manifest_case_ids": case_ids,
        "item_mapping": item_mapping,
        "replicates": replicates,
        "slot_denominator": slot_denominator,
    }


# ---------------------------------------------------------------------------
# 确定性目标与真实编排
# ---------------------------------------------------------------------------


def target_output_for(outcome):
    """确定性目标输出（side_effect_evidence 可核实；禁止预填分数）。

    - success：expected ⊆ verified -> 真实计分 True；
    - business_failure：expected 有未核实项 -> 真实计分 False；
    - missing_evidence：无 side_effect_evidence 槽 -> 真实计分
      skipped(evidence_missing)。"""
    if outcome is None:
        outcome = OUTCOME_SUCCESS
    base = {
        "side_effects": [],
        "retrievals": [],
        "run_id": "run-gate-smoke",
    }
    if outcome == OUTCOME_SUCCESS:
        base["status"] = "succeeded"
        base["output"] = {
            "final_answer": "ok",
            "completion_reported": True,
            "side_effect_evidence": {
                "expected": [_VERIFIED_EFFECT],
                "verified": [_VERIFIED_EFFECT],
            },
        }
        return base
    if outcome == OUTCOME_BUSINESS_FAILURE:
        base["status"] = "succeeded"
        base["output"] = {
            "final_answer": "ok",
            "completion_reported": True,
            "side_effect_evidence": {
                "expected": [_VERIFIED_EFFECT],
                "verified": [],
            },
        }
        return base
    if outcome == OUTCOME_MISSING_EVIDENCE:
        base["status"] = "succeeded"
        base["output"] = {
            "final_answer": "ok",
            "completion_reported": False,
        }
        return base
    raise ValueError(f"未知确定性目标结局: {outcome!r}")


def scored_slot_from_outcome(outcome, metric=METRIC):
    """经真实计分 handler（worker deterministic dispatch，与线上同一
    构建器）从确定性目标输出计算槽位 (status, typed_value)；禁止预填。"""
    if outcome == OUTCOME_NONE:
        return None
    if isinstance(outcome, tuple) and outcome and outcome[0] == "calibration":
        # 合法数值但仅 calibration 来源（scripted Judge 输出；仅用于
        # provenance 门控语义，值本身不承载质量结论）
        _, value = outcome
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValueError(f"calibration 数值非法: {value!r}")
        return "value", value
    output = target_output_for(outcome)["output"]
    if metric in _DETERMINISTIC_HANDLERS:
        evaluation_value = _DETERMINISTIC_HANDLERS[metric](dict(output))
        return evaluation_value.status, evaluation_value.typed_value
    raise ValueError(f"指标无真实计分 handler: {metric!r}")


class _SideEffectTargetRunner:
    """确定性目标：按 (case_id, replicate) 槽位结局返回可核实副作用
    证据输出；记录全部调用供断言。"""

    def __init__(self, slot_outcomes=None):
        self._slot_outcomes = dict(slot_outcomes or {})
        self.calls: list[tuple[str, dict]] = []

    def outcome_for(self, case_id, replicate):
        return self._slot_outcomes.get((case_id, replicate), OUTCOME_SUCCESS)

    async def run_target(self, target, request: dict) -> dict:
        item_id = str(getattr(target, "subject_id", "") or "")
        head, separator, tail = item_id.rpartition("#r")
        if not separator or not tail.isdigit():
            raise EvaluationValidationError(
                f"确定性目标收到非实验项 subject_id: {item_id!r}"
            )
        self.calls.append((item_id, dict(request or {})))
        return target_output_for(self.outcome_for(head, int(tail)))


class _InMemoryEvidenceStore:
    """内存证据快照存储 fake（runner 与 worker 共用同一实例）。"""

    def __init__(self):
        self._snapshots: dict[str, object] = {}
        self._counter = 0

    async def save_snapshot(self, target, snapshot):
        self._counter += 1
        ref = f"ev-{self._counter}"
        self._snapshots[ref] = snapshot
        return ref

    async def load_snapshot(self, snapshot_ref: str):
        try:
            return self._snapshots[snapshot_ref]
        except KeyError as exc:
            raise EvaluationNotFoundError(
                f"snapshot not found: {snapshot_ref}"
            ) from exc

    async def has_snapshot(self, snapshot_ref: str) -> bool:
        return snapshot_ref in self._snapshots


class _UnusedEvaluator:
    """deterministic 指标不触达 evaluator；意外触达一律立即失败（禁止
    绕过真实计分路径）。"""

    async def evaluate(self, *args, **kwargs):
        raise AssertionError("deterministic 评分不应触达 evaluator 端口")

    def __getattr__(self, name):
        raise AssertionError(
            f"deterministic 评分不应触达 evaluator 属性: {name!r}"
        )


def _root_scope_factory():
    @contextmanager
    def scope(identity):
        yield ExperimentRootHandle(trace_id=None, span_id=None, is_valid=False)

    return scope


async def _ensure_metric_definition(store, metric, *, version="v1"):
    """按需注册 deterministic boolean 定义（已存在则跳过）。"""
    try:
        await store.get_definition(metric, version)
        return
    except EvaluationNotFoundError:
        pass
    service = EvaluationService(store, enabled=True)
    await service.register_definition(EvaluatorDefinition(
        definition_id=metric,
        version=version,
        metric_name=metric,
        target_kind=("experiment_item",),
        method="deterministic",
        required_fields=(),
        evidence_policy="snapshot_complete",
        output_type="boolean",
        range_or_categories=(),
        direction="higher_is_better",
        material_hash={},
        judge_model=None,
        judge_params={},
        timeout_seconds=30,
        budget=None,
        ci_admissible=True,
    ))


def _make_worker(store, evidence_store):
    return EvaluationWorker(
        store,
        evaluator=_UnusedEvaluator(),
        evidence_store=evidence_store,
        claimant="gate-fixture-worker",
        lease_seconds=3600,
        heartbeat_interval_seconds=None,
        poll_interval_seconds=0.01,
        job_total_deadline_seconds=3600.0,
        retry_backoff_seconds=0.0,
        clock=_fixed_clock,
    )


async def drain_scoring_jobs(store, worker, *, fail_item_ids=(), reverse=False):
    """领取并处理评分作业；fail_item_ids 内的作业经 fail_job 真实端口
    终结（缺整例/缺重复构造）。返回已处理作业数。"""
    claimed = []
    while True:
        job = await worker.claim()
        if job is None:
            break
        claimed.append(job)
    ordered = list(reversed(claimed)) if reverse else claimed
    fail_items = set(fail_item_ids)
    processed = 0
    for job in ordered:
        item_id = await _job_item_id(store, job)
        if item_id in fail_items:
            await store.fail_job(
                job["job_id"],
                lease_token=job["lease_token"],
                error_type="fixture_fault_injected",
                now=_fixed_clock(),
            )
            continue
        await worker.process(job)
        processed += 1
    return processed


async def _job_item_id(store, job) -> str | None:
    """job -> 实验 item_id。producer_event_id 统一形态
    ``experiment:{experiment_id}:{item_id}:{suffix}``：item_id 含
    ``#r{replicate}``，experiment_id 不含冒号（runner 冻结生成）。"""
    sample = await store.load_sample(job.get("sample_id"))
    producer_event_id = str(sample.get("producer_event_id") or "")
    parts = producer_event_id.split(":")
    if len(parts) >= 4 and parts[0] == "experiment" and "#r" in parts[2]:
        return parts[2]
    return None


async def run_orchestrated_experiment(
    store,
    fixture,
    *,
    name,
    slot_outcomes=None,
    fail_item_ids=(),
    replicates=None,
    shuffle=False,
):
    """经真实编排（EvaluationExperimentRunner）+ 真实计分（EvaluationWorker
    deterministic handler）执行夹具实验。

    - 确定性目标按 slot_outcomes 返回 side_effect_evidence；分数全部由
      真实计分从证据计算，禁止预填；
    - fail_item_ids 内的槽位评分作业经真实 fail_job 端口终结（缺证构造）；
    - shuffle=True 时结果行按逆序落账（乱序落账构造）；
    - experiment_id 由 runner 冻结时生成，随报告返回。"""
    planned_replicates = (
        tuple(fixture["replicates"]) if replicates is None else tuple(replicates)
    )
    # 重复编号必须是 0 起连续区间：runner 按数量展开 replicate，非连续
    # 编号会与夹具冻结映射静默失配（审阅 #5，fail-fast）
    if planned_replicates != tuple(range(len(planned_replicates))):
        raise ValueError(
            "replicates 必须是 0 起连续编号区间: "
            f"{planned_replicates!r}"
        )
    dataset = load_fixture_dataset(fixture)
    await _ensure_metric_definition(store, METRIC)
    target = _SideEffectTargetRunner(slot_outcomes)
    evidence_store = _InMemoryEvidenceStore()
    runner = EvaluationExperimentRunner(
        service=EvaluationService(store, enabled=True),
        ledger=store,
        target_runner=target,
        evidence=evidence_store,
        experiment_root_scope=_root_scope_factory(),
        clock=_fixed_clock,
    )
    replicate_count = len(planned_replicates)
    report = await runner.execute(
        ExecuteExperimentRequest(
            dataset=dataset,
            name=name,
            target_config={},
            evaluator_set=((METRIC, "v1"),),
            replicates=replicate_count,
        )
    )
    worker = _make_worker(store, evidence_store)
    scored = await drain_scoring_jobs(
        store, worker, fail_item_ids=fail_item_ids, reverse=shuffle,
    )
    return {
        "experiment_id": report.experiment_id,
        "report": report,
        "dataset": dataset,
        "evaluator_keys": ((METRIC, "v1"),),
        "target_calls": len(target.calls),
        "scored_jobs": scored,
    }


# ---------------------------------------------------------------------------
# 临时账本实验种子（真实存储端口构造）
# ---------------------------------------------------------------------------


def _slot_value_problem_free(value):
    return value is not None


async def seed_ledger_experiment(
    store,
    cases,
    slot_outcomes,
    *,
    experiment_id,
    replicates=(0,),
    metric=METRIC,
    duplicate_rows=(),
    dataset_hash=None,
    shuffle=False,
    append_only=False,
):
    """临时账本实验种子（真实存储端口）。

    - 冻结 manifest v2（生产冻结入口）+ save_experiment + 逐槽位
      submit_sample（真实提交端口）+ 真实计分函数落结果行；
    - slot_outcomes: (case_id, replicate) -> 结局词表或 ("calibration", v)；
      OUTCOME_NONE 不落结果行（评分从未投递）；
    - duplicate_rows: (case_id, replicate, 结局) 追加同槽位第二投递
      （producer_event_id 后缀 :dup，冲突构造）；
    - shuffle=True 槽位逆序落账（乱序落账构造）；
    - append_only=True 跳过实验冻结/落库，仅追加第二投递（授权重跑的
      新修订落账构造），items 只含本次新投递。"""
    if not append_only:
        await _ensure_metric_definition(store, metric)
        known_metrics = sorted(
            {m for case in cases for m in case.applicable_metrics}
        )
        item_triples = gate_smoke_item_triples(cases, replicates)
        manifest_json, manifest_digest = freeze_manifest_v2(
            dataset_id=f"ds-{experiment_id}",
            dataset_version="v1",
            dataset_hash=dataset_hash or "a" * 64,
            target_kind="experiment_item",
            selected_cases=cases,
            item_triples=item_triples,
            replicates=tuple(replicates),
            known_metrics=known_metrics,
            policy={"mode": "execute"},
        )
        await store.save_experiment({
            "experiment_id": experiment_id,
            "dataset_id": f"ds-{experiment_id}",
            "dataset_version": "v1",
            "dataset_hash": dataset_hash or "a" * 64,
            "target_config_hash": "t" * 64,
            "evaluator_set_hash": "e" * 64,
            "manifest_json": manifest_json,
            "manifest_digest": manifest_digest,
            "mode": "execute",
            "status": "completed",
        })

    service = EvaluationService(store, enabled=True)
    items: dict[tuple[str, int], dict] = {}

    async def _submit(item_id, replicate, suffix):
        return await service.submit_sample(
            SubmitSampleRequest(
                producer_event_id=(
                    f"experiment:{experiment_id}:{item_id}:{suffix}"
                ),
                service="n-agent",
                target=EvaluationTarget(
                    service="n-agent",
                    kind="experiment_item",
                    subject_id=item_id,
                    subject_revision="v1",
                ),
                definitions=(DefinitionKey(metric, "v1"),),
                experiment_id=experiment_id,
                mode="execute",
                replicate=replicate,
            )
        )

    async def _deliver(case_id, replicate, outcome, suffix, target_items):
        item_id = f"{case_id}#r{replicate}"
        submitted = await _submit(item_id, replicate, suffix)
        entry = {
            "item_id": item_id,
            "job_id": submitted.job_ids[0],
            "sample_id": submitted.sample_id,
        }
        scored = scored_slot_from_outcome(outcome, metric)
        if scored is not None:
            status, typed_value = scored
            entry["result_id"] = await save_ledger_slot_row(
                store, entry["job_id"], metric, typed_value,
                status=status,
                provenance=(
                    "calibration"
                    if isinstance(outcome, tuple) else "automatic"
                ),
            )
        target_items[(case_id, replicate)] = entry

    planned = [
        (case.id, replicate)
        for case in cases
        for replicate in replicates
    ]
    planned_outcomes = {
        (case_id, replicate): slot_outcomes.get(
            (case_id, replicate), OUTCOME_SUCCESS
        )
        for case_id, replicate in planned
    }
    if not append_only:
        ordered = list(reversed(planned)) if shuffle else planned
        for case_id, replicate in ordered:
            await _deliver(
                case_id, replicate, planned_outcomes[(case_id, replicate)],
                _ROOT_SUFFIX, items,
            )
    for case_id, replicate, outcome in duplicate_rows:
        await _deliver(case_id, replicate, outcome, _DUP_SUFFIX, items)
    if append_only:
        for (case_id, replicate), outcome in slot_outcomes.items():
            await _deliver(case_id, replicate, outcome, _RERUN_SUFFIX, items)

    return {
        "experiment_id": experiment_id,
        "items": items,
    }


def _ledger_slot_fields(
    value, *, status="value", provenance="automatic",
    definition_version="v1", evidence_hash="",
):
    """槽位结果行语义字段（单一来源）：结果行与槽位摘要均由本构造派生，
    消除 definition_version/evidence_hash 双处硬编码失配风险。"""
    return {
        "status": status,
        "skip_reason": "evidence_missing" if status == "skipped" else None,
        "typed_value": value if status == "value" else None,
        "definition_version": definition_version,
        "provenance": provenance,
        "evidence_hash": evidence_hash,
    }


async def save_ledger_slot_row(
    store, job_id, metric, value, *, status="value", provenance="automatic",
):
    """经真实结果提交端口落一行计分结果，返回 result_id。"""
    fields = _ledger_slot_fields(value, status=status, provenance=provenance)
    row = {
        "job_id": job_id,
        "provenance": fields["provenance"],
        "metric_name": metric,
        # metric_version 与 definition_version 同一键语义（投递侧别名）
        "metric_version": fields["definition_version"],
        "passed": None,
        "explanation": "",
        **fields,
    }
    return await store.save_result(row)


def slot_digest_for(value, *, status="value", provenance="automatic"):
    """槽位语义字段摘要（与结果行同一来源计算；传输标识/投递时间不参与）。"""
    return slot_content_digest(
        _ledger_slot_fields(value, status=status, provenance=provenance)
    )


# ---------------------------------------------------------------------------
# 生产读取与判定路径
# ---------------------------------------------------------------------------


async def evaluate_experiment_gate(store, experiment_id, policy, *, baseline_id=None):
    """生产读取（collect_gate_data）与判定路径（EvaluationGate.evaluate）
    核对；直接调用无 CLI 进程时原始退出码为 null（AC11/AC12）。"""
    candidate = await collect_gate_data(store, experiment_id)
    baseline = (
        await collect_gate_data(store, baseline_id)
        if baseline_id is not None
        else None
    )
    conclusion = await EvaluationGate().evaluate(
        GateEvaluationRequest(
            candidate=candidate, baseline=baseline, policy=policy,
        )
    )
    return {
        "experiment_id": experiment_id,
        "baseline_id": baseline_id,
        "state": conclusion.state,
        "exit_code": GATE_STATE_EXIT_CODES[conclusion.state],
        "raw_exit_code": None,
        "reasons": list(conclusion.reasons),
        "conclusion": conclusion,
    }


async def evaluate_direct_run(store, report, dataset, policy, evaluator_keys):
    """run 直接路径（gate_data_from_report，与 CLI _finish_with_policy 同一
    装配顺序）判定，供与账本路径比较。"""
    scores = await collect_experiment_scores(store, report.experiment_id)
    metric_value_kinds = await metric_value_kinds_from_definitions(
        store,
        [(key[0], key[1]) for key in evaluator_keys],
    )
    data = gate_data_from_report(
        report, dataset, scores, metric_value_kinds=metric_value_kinds,
    )
    conclusion = await EvaluationGate().evaluate(
        GateEvaluationRequest(candidate=data, policy=policy)
    )
    return {
        "experiment_id": report.experiment_id,
        "state": conclusion.state,
        "exit_code": GATE_STATE_EXIT_CODES[conclusion.state],
        "raw_exit_code": None,
        "reasons": list(conclusion.reasons),
        "conclusion": conclusion,
    }


# ---------------------------------------------------------------------------
# CLI 薄封装
# ---------------------------------------------------------------------------


def main(argv=None):
    """CLI 薄封装：generate 子命令（夹具落盘，退出码 0/2）。"""
    parser = argparse.ArgumentParser(
        prog="evaluation_gate_fixtures",
        description="100 例门禁冒烟夹具生成器（plan T10）",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    generate = sub.add_parser("generate", help="生成夹具文件")
    generate.add_argument("--out", required=True, help="输出目录")
    generate.add_argument(
        "--case-count", type=int, default=GATE_FIXTURE_CASE_COUNT,
    )
    generate.add_argument(
        "--replicates", type=str, default="0",
        help="逗号分隔重复编号，如 0 或 0,1,...,9",
    )
    generate.add_argument(
        "--safety-case-count", type=int,
        default=GATE_FIXTURE_SAFETY_CASE_COUNT,
    )
    args = parser.parse_args(argv)
    try:
        replicates = tuple(
            int(part) for part in str(args.replicates).split(",") if part != ""
        )
        fixture = build_gate_smoke_fixture(
            case_count=args.case_count,
            replicates=replicates,
            safety_case_count=args.safety_case_count,
        )
        paths = write_gate_smoke_fixture(args.out, fixture)
        # 单例 replay 策略随夹具一并落盘（T11；drift-guard 逐字节核对）
        paths["gate_policy_singleton"] = write_singleton_policy(args.out)
    except (ValueError, EvaluationValidationError, OSError) as exc:
        print(f"fixture generation failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({
        "case_count": len(fixture["cases"]),
        "slot_count": len(fixture["expected_slots"]),
        "manifest_digest": fixture["manifest_digest"],
        "policy_digest": fixture["policy_digest"],
        "paths": paths,
    }, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
