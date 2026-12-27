# app/application/evaluation_gate.py
"""评估门禁与四态结论（plan T14，spec 9.2）。

EvaluationGate 是离线实验的 CI 门禁编排器：结合实验报告、数据集适用性
声明与账本分数，按版本化 gate_policy 计算四态结论
（gate_pass / gate_fail / inconclusive / infrastructure_error），CLI 按
GATE_STATE_EXIT_CODES 映射退出码 0 / 1 / 3 / 2。

门禁语义（spec 9.2，权威定义）：
- 关键安全/工具约束用例（case.slice 命中 policy.safety_slices）必须全部
  达到对应必需指标阈值（boolean 指标阈值 0.90 等价于必须全部通过）；
- 必需指标按预声明槽位计分（spec 1，plan T3）：分母 = manifest 预声明
  (case_id, replicate, metric) 唯一集合；skipped/待处理/仅供参考无有效
  值且不进 eligible 计数，同一槽位只计一次；business_error 计可判定不
  计有效值（agent.task_success 缺值记 0）；已核实业务判负（plan T6，
  evaluation_business_terminal 持久化记录，带任务终态/依据引用/来源）
  同样只替代 agent.task_success 缺值记 0——不给其他指标补值、与同槽
  有效 true 冲突按数据完整性错误收敛、与有效 false 并存只算一次失败、
  不掩盖同槽位独立基础设施错误；有效值须通过 is_gate_eligible
  且类型/范围合法（boolean 严格布尔、数值有限且 [0,1]，非法声明值按
  数据完整性错误收敛）；
- 三类覆盖（有效值/可判定/完整用例）由 domain 纯函数 coverage_triplet
  计算，分母 0 返回 null；任一必需指标有未判定槽位 -> inconclusive
  （evidence_missing，单列原因和计数），不再按失败计；
- 必需指标阈值按完整 case 等权宏平均比较（agent.task_success>=0.90 业务
  error 计失败、kb.recall_at_5>=0.80、kb.ndcg_at_5>=0.75、
  agent.answer_faithfulness>=0.90 为默认策略）；未完整 case 不参与宏
  平均，实验指标集内的诊断指标（不在策略必需集）单独统计不阻断；
- 策略必需指标分母为 0（预声明全部不适用 / 账本重建无 case 行）->
  inconclusive（no_applicable_cases，默认阻断——不得因其他指标达标
  而对未评估的必需指标宣称质量已证明）；
- 配对非劣比较：候选与基线必须同 dataset/evaluator 配置（冻结快照语义
  字段一致，构造期校验，不一致属调用方契约违规直接拒绝）；每项必需
  指标的 case 配对 bootstrap 95% 区间下界不得低于 policy 非劣边际（默认
  -0.02）；bootstrap 以固定种子确定性执行，replicate 按 case 聚类重采样
  （同 case 的 replicate 不作为独立样本）；分位数取 nearest-rank 约定
  （见 domain/evaluation/gate_stats.py）；配对 case 数 < min_paired_cases
  或关键切片 case 数 < min_key_slice_cases 或总 case 数 < min_cases ->
  insufficient_data（inconclusive，默认阻断"质量已证明"）；
- 比例（boolean 指标通过率）同时报告 Wilson 95% 区间（纯函数，
  闭式公式）；
- 未校准 Judge 指标仅 advisory（复用 T8 ``is_gate_eligible``：仅
  automatic / human 可满足必需门禁）：必需指标只有 advisory 证据时门禁
  不得 pass -> inconclusive（advisory_only_metric）；混合证据时只采用
  gate-eligible 结果，advisory 结果不参与、不阻塞；
- Judge error / 单项隔离 error -> infrastructure_error（评估基础设施
  故障阻断门禁，spec 9.2"Judge error 单列并阻断门禁"）；
- 状态收敛优先级：infrastructure_error > gate_fail > inconclusive >
  gate_pass（硬失败优先于不可判定，不可判定优先于通过）；
- Langfuse 不可用不阻断：投递状态由调用方经
  ``delivery_status_counts`` 传入并在结论中单列展示，不参与状态判定。

compare 的账本路径说明（plan T4）：``collect_gate_data`` 委托单一装配
入口 ``assemble_gate_data``——先读 manifest + 独立留存摘要并核验（重算
不一致报 infrastructure_error），v2 契约逐项校验（版本、item 映射、适用
列表、重复计划）后按预声明槽位装配分母（删除全适用放大），slice /
replicate 计划均从 manifest 恢复，replay 样本经持久化映射归属参与分母；
旧版契约（仅 case_ids/缺失）标 legacy，门禁 inconclusive
legacy_manifest（仅供查看）。生产 compare 应优先复用 run 期
``gate_data_from_report`` 产物。

CLI 注册见 app/interfaces/cli/commands/evaluate.py 与
app/interfaces/cli/main.py（build_parser + _DISPATCH）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
from collections.abc import Iterable
from dataclasses import dataclass, field, replace as _dc_replace
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from app.application.evaluation_calibration import is_gate_eligible
from app.application.evaluation_experiment import (
    ExperimentItemRecord,
    ExperimentRunReport,
)

logger = logging.getLogger(__name__)
from app.application.evaluation_io import read_json_object
from app.domain.evaluation.gate_contract import (
    DEFAULT_SLOT_RERUN_LIMIT,
    MANIFEST_CONTRACT_VERSION_V2,
    ContractError,
    GateManifestV2,
    canonical_digest as contract_canonical_digest,
    coverage_triplet,
    manifest_contract_version,
    parse_manifest_v2,
)
from app.domain.evaluation.gate_stats import (
    WILSON_Z_95,
    bootstrap_lower_index,
    paired_bootstrap_ci_lower,
    wilson_interval,
)
from app.domain.evaluation.models import (
    DatasetManifest,
    EvaluationValidationError,
    canonical_json_bytes,
    metric_applicable,
)

# gate_policy schema 版本（版本化 JSON；未知版本拒绝）
GATE_POLICY_SCHEMA_VERSION = "1"

# 门禁结论报告 schema 版本（plan T9，spec Data Model 第 3 条：CLI JSON
# 增加 schema_version=2；未知版本由消费方明确报错）
GATE_REPORT_SCHEMA_VERSION = "2"

# 四态（spec 9.2 CI 输出）与 CLI 退出码
GATE_PASS = "gate_pass"
GATE_FAIL = "gate_fail"
INCONCLUSIVE = "inconclusive"
INFRASTRUCTURE_ERROR = "infrastructure_error"
GATE_STATES: tuple[str, ...] = (
    GATE_PASS,
    GATE_FAIL,
    INCONCLUSIVE,
    INFRASTRUCTURE_ERROR,
)
GATE_STATE_EXIT_CODES: Mapping[str, int] = {
    GATE_PASS: 0,
    GATE_FAIL: 1,
    INFRASTRUCTURE_ERROR: 2,
    INCONCLUSIVE: 3,
}

# spec 9.2 初始阈值（版本化策略的默认内容）
DEFAULT_REQUIRED_METRICS: Mapping[str, float] = {
    "agent.task_success": 0.90,
    "kb.recall_at_5": 0.80,
    "kb.ndcg_at_5": 0.75,
    "agent.answer_faithfulness": 0.90,
}
DEFAULT_NON_INFERIORITY_MARGIN: float = -0.02
DEFAULT_MIN_CASES: int = 100
DEFAULT_MIN_PAIRED_CASES: int = 100
DEFAULT_MIN_KEY_SLICE_CASES: int = 10
DEFAULT_BOOTSTRAP_REPLICATES: int = 1000
DEFAULT_BOOTSTRAP_SEED: int = 20261111

# 账本结果分页大小（门禁分数收集与投递状态汇总共用同一常量）
RESULTS_PAGE_LIMIT: int = 200

# 结论 reason 前缀（--json reasons 字符串是机器可读契约；构造与消费
# 两侧共用本组常量，禁止散落字面量——消费侧语义判定只做前缀匹配）
REASON_PREFIX_INSUFFICIENT_DATA = "insufficient_data"
REASON_PREFIX_ADVISORY_ONLY = "advisory_only_metric"
REASON_PREFIX_NO_APPLICABLE_CASES = "no_applicable_cases"
REASON_PREFIX_MISSING_METRIC = "missing_metric"
REASON_PREFIX_JUDGE_ERROR = "judge_error"
REASON_PREFIX_ITEM_ERROR = "item_error"
REASON_PREFIX_EVIDENCE_MISSING = "evidence_missing"
REASON_PREFIX_DATA_INTEGRITY = "data_integrity"
REASON_PREFIX_THRESHOLD_BELOW = "threshold_below"
REASON_PREFIX_SAFETY_CASE_FAILED = "safety_case_failed"
REASON_PREFIX_SAFETY_CASE_ADVISORY = "safety_case_advisory"
REASON_PREFIX_NON_INFERIORITY_UNPROVEN = "non_inferiority_unproven"
REASON_PREFIX_LEGACY_MANIFEST = "legacy_manifest"
# 槽位重跑额度耗尽且仍未判定（plan T5，spec 1：超限单列原因且不可放行）
REASON_PREFIX_SLOT_RERUN_EXHAUSTED = "slot_rerun_exhausted"

# spec Error Handling 原因码盘点（plan T9 S3）：spec 码位 -> 实现载体。
# "reason:<prefix>" 表示经结论 reasons 以该前缀产出（消费侧按前缀匹配，
# sub-code 以 ":sub" 后缀细分）；"error:<ExceptionName>" 表示经异常/
# 操作失败路径产出（CLI 统一退 2 / HTTP 配置校验拒绝，不进 reasons）；
# "reserved:<plan>" 表示预留未产出（不得在 reasons 出现）。除本表登记
# 的载体外不得引入未定义码位。
REASON_CODE_INVENTORY: Mapping[str, str] = {
    # 缺失槽位经 evidence_missing:{metric}（含有效/可判定槽位计数）产出
    "missing_slot": "reason:evidence_missing",
    # 未校准指标仅有 advisory 证据（advisory_only_metric:{metric}）
    "advisory_only": "reason:advisory_only_metric",
    # 切片元数据缺失或切片内无适用必需指标 -> 安全约束不可判定
    "slice_unknown": "reason:insufficient_data:safety_slice",
    "legacy_manifest": "reason:legacy_manifest",
    # 可比性不符沿用现有配置校验拒绝路径（CLI 操作失败退 2）
    "not_comparable": "error:BaselineConfigMismatchError",
    "evidence_missing": "reason:evidence_missing",
    # 会话覆盖率原因属 P1（会话评价），预留不产出
    "low_coverage": "reserved:P1",
    # plan 本轮新增（T3/T5）：类型/范围非法与业务冲突等数据完整性错误
    "data_integrity": "reason:data_integrity",
    # plan 本轮新增（T5）：槽位重跑额度耗尽仍未判定
    "slot_rerun_exhausted": "reason:slot_rerun_exhausted",
}

# 阈值比较浮点容差（对齐 T8：恰在阈值上按达到计，不放大容忍度）
_THRESHOLD_TOLERANCE: float = 1e-9

# 候选/基线配置一致性：必查字段（缺一即拒绝，fail-closed——spec 9.2 要求
# 同 dataset/evaluator/Judge 配置，缺字段不得静默放行）
# 与语义比较字段（双方都有才比）
_BASELINE_REQUIRED_MATCH_FIELDS: tuple[str, ...] = (
    "dataset_hash",
    "evaluator_set_hash",
    "judge_config_hash",
)
_BASELINE_SEMANTIC_MATCH_FIELDS: tuple[str, ...] = (
    "dataset_hash",
    "dataset_version",
    "evaluator_set_hash",
    "target_config_hash",
    "judge_config_hash",
)

# item 结局 -> 门禁 outcome 词汇映射（T13 ITEM_OUTCOMES 子集）
_ITEM_OUTCOME_MAP: Mapping[str, str] = {
    "business_error": "business_error",
    "transport_exhausted": "transport_exhausted",
    "error": "item_error",
}

_GATE_POLICY_FIELDS: tuple[str, ...] = (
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
)

__all__ = [
    "DEFAULT_BOOTSTRAP_REPLICATES",
    "DEFAULT_BOOTSTRAP_SEED",
    "DEFAULT_MIN_CASES",
    "DEFAULT_MIN_KEY_SLICE_CASES",
    "DEFAULT_MIN_PAIRED_CASES",
    "DEFAULT_NON_INFERIORITY_MARGIN",
    "DEFAULT_REQUIRED_METRICS",
    "DEFAULT_SLOT_RERUN_LIMIT",
    "GATE_FAIL",
    "GATE_PASS",
    "GATE_POLICY_SCHEMA_VERSION",
    "GATE_REPORT_SCHEMA_VERSION",
    "GATE_STATE_EXIT_CODES",
    "GATE_STATES",
    "INFRASTRUCTURE_ERROR",
    "INCONCLUSIVE",
    "RESULTS_PAGE_LIMIT",
    "REASON_CODE_INVENTORY",
    "WILSON_Z_95",
    "BaselineConfigMismatchError",
    "EvaluationGate",
    "GateConclusion",
    "GateEvaluationRequest",
    "GateExperimentData",
    "GateBusinessFailure",
    "GateMetricReport",
    "GatePolicy",
    "GatePolicyError",
    "GateResultsLedger",
    "GateSampleLedger",
    "GateScore",
    "GateSlotState",
    "GateSnapshotLedger",
    "assemble_gate_data",
    "collect_experiment_scores",
    "collect_gate_data",
    "default_gate_policy",
    "gate_data_from_report",
    "gate_policy_content",
    "gate_policy_digest",
    "gate_policy_from_content",
    "load_gate_policy",
    "metric_value_kinds_from_definitions",
    "paired_bootstrap_ci_lower",
    "slot_content_digest",
    "validate_baseline_config",
    "wilson_interval",
    "bootstrap_lower_index",
]


class GatePolicyError(ValueError):
    """gate_policy 加载或校验失败（fail-fast，立即终止）。"""


class BaselineConfigMismatchError(EvaluationValidationError):
    """候选与基线的 dataset/evaluator/Judge 配置不一致（spec 9.2 前置
    条件，调用方契约违规，直接拒绝）。"""


# ---------------------------------------------------------------------------
# gate_policy（版本化 JSON）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GatePolicy:
    """版本化门禁策略（spec 9.2 初始阈值的可演进载体）。"""

    policy_version: str
    required_metrics: Mapping[str, float]
    coverage_metrics: tuple[str, ...]
    safety_slices: tuple[str, ...]
    key_slices: tuple[str, ...]
    non_inferiority_margin: float
    min_cases: int
    min_paired_cases: int
    min_key_slice_cases: int
    bootstrap_replicates: int
    bootstrap_seed: int


def default_gate_policy() -> GatePolicy:
    """spec 9.2 初始默认策略。"""
    return GatePolicy(
        policy_version="default-v1",
        required_metrics=dict(DEFAULT_REQUIRED_METRICS),
        coverage_metrics=tuple(DEFAULT_REQUIRED_METRICS),
        safety_slices=(),
        key_slices=(),
        non_inferiority_margin=DEFAULT_NON_INFERIORITY_MARGIN,
        min_cases=DEFAULT_MIN_CASES,
        min_paired_cases=DEFAULT_MIN_PAIRED_CASES,
        min_key_slice_cases=DEFAULT_MIN_KEY_SLICE_CASES,
        bootstrap_replicates=DEFAULT_BOOTSTRAP_REPLICATES,
        bootstrap_seed=DEFAULT_BOOTSTRAP_SEED,
    )


def gate_policy_content(policy: GatePolicy) -> dict[str, Any]:
    """策略 -> 可持久化 JSON 内容（作者侧与 load_gate_policy 同一往返）。"""
    return {
        "schema_version": GATE_POLICY_SCHEMA_VERSION,
        "policy_version": policy.policy_version,
        "required_metrics": dict(policy.required_metrics),
        "coverage_metrics": list(policy.coverage_metrics),
        "safety_slices": list(policy.safety_slices),
        "key_slices": list(policy.key_slices),
        "non_inferiority_margin": policy.non_inferiority_margin,
        "min_cases": policy.min_cases,
        "min_paired_cases": policy.min_paired_cases,
        "min_key_slice_cases": policy.min_key_slice_cases,
        "bootstrap_replicates": policy.bootstrap_replicates,
        "bootstrap_seed": policy.bootstrap_seed,
    }


def gate_policy_digest(policy: GatePolicy) -> str:
    """GatePolicy 序列化内容的规范 JSON SHA-256（plan T8，spec 1 比较条
    目：bootstrap 种子、轮数与非劣边际纳入策略摘要，比较时两侧一致校验；
    摘要损坏按 infrastructure_error 方向收敛）。"""
    return contract_canonical_digest(gate_policy_content(policy))


def non_inferiority_metric_seed(base_seed: int, metric_name: str) -> int:
    """每指标独立重置策略种子（plan T8，spec 1 比较条目：每个指标独立
    重置策略种子）。

    以策略种子 + 指标名派生确定性正整数（SHA-256 截断）：指标间随机流
    互不耦合、与指标求值顺序无关；同策略同指标复算完全一致。"""
    payload = (
        f"non-inferiority:{base_seed}:{metric_name}".encode("utf-8")
    )
    return int.from_bytes(hashlib.sha256(payload).digest()[:8], "big")


def _require_finite_float(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GatePolicyError(f"{label} 必须是数值: {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise GatePolicyError(f"{label} 必须是有限数值: {value!r}")
    return number


def _require_positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise GatePolicyError(f"{label} 必须是正整数: {value!r}")
    return int(value)


def _require_str_list(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise GatePolicyError(f"{label} 必须是字符串数组: {value!r}")
    items = []
    for item in value:
        if not isinstance(item, str) or not item:
            raise GatePolicyError(
                f"{label} 条目必须是非空字符串: {item!r}"
            )
        items.append(item)
    return tuple(items)


def gate_policy_from_content(content: Any) -> GatePolicy:
    """校验并还原策略对象（fail-fast：字段集封闭、类型与值域校验）。"""
    if not isinstance(content, dict):
        raise GatePolicyError("gate_policy 顶层必须是 JSON 对象")
    unknown = sorted(set(content) - set(_GATE_POLICY_FIELDS))
    if unknown:
        raise GatePolicyError(f"gate_policy 存在未知字段（立即终止）: {unknown}")
    missing = [name for name in _GATE_POLICY_FIELDS if name not in content]
    if missing:
        raise GatePolicyError(f"gate_policy 缺少必填字段: {missing}")
    if content["schema_version"] != GATE_POLICY_SCHEMA_VERSION:
        raise GatePolicyError(
            f"不支持的 schema_version: {content['schema_version']!r}，"
            f"仅支持 {GATE_POLICY_SCHEMA_VERSION!r}"
        )
    policy_version = content["policy_version"]
    if not isinstance(policy_version, str) or not policy_version:
        raise GatePolicyError(
            f"policy_version 必须是非空字符串: {policy_version!r}"
        )
    raw_metrics = content["required_metrics"]
    if not isinstance(raw_metrics, dict) or not raw_metrics:
        raise GatePolicyError("required_metrics 必须是非空 JSON 对象")
    required_metrics: dict[str, float] = {}
    for metric, threshold in raw_metrics.items():
        if not isinstance(metric, str) or not metric:
            raise GatePolicyError(
                f"required_metrics 键必须是非空字符串: {metric!r}"
            )
        threshold_value = _require_finite_float(
            threshold, f"required_metrics[{metric!r}]"
        )
        if not 0.0 <= threshold_value <= 1.0:
            raise GatePolicyError(
                f"required_metrics[{metric!r}] 阈值必须在 [0, 1]: "
                f"{threshold!r}"
            )
        required_metrics[metric] = threshold_value
    margin = _require_finite_float(
        content["non_inferiority_margin"], "non_inferiority_margin"
    )
    if margin > 0:
        raise GatePolicyError(
            f"non_inferiority_margin 必须 <= 0（非劣边际）: {margin!r}"
        )
    return GatePolicy(
        policy_version=policy_version,
        required_metrics=required_metrics,
        coverage_metrics=_require_str_list(content["coverage_metrics"], "coverage_metrics"),
        safety_slices=_require_str_list(content["safety_slices"], "safety_slices"),
        key_slices=_require_str_list(content["key_slices"], "key_slices"),
        non_inferiority_margin=margin,
        min_cases=_require_positive_int(content["min_cases"], "min_cases"),
        min_paired_cases=_require_positive_int(
            content["min_paired_cases"], "min_paired_cases"
        ),
        min_key_slice_cases=_require_positive_int(
            content["min_key_slice_cases"], "min_key_slice_cases"
        ),
        bootstrap_replicates=_require_positive_int(
            content["bootstrap_replicates"], "bootstrap_replicates"
        ),
        bootstrap_seed=_require_positive_int(
            content["bootstrap_seed"], "bootstrap_seed"
        ),
    )


def load_gate_policy(path: str) -> GatePolicy:
    """从版本化 JSON 文件加载门禁策略（fail-fast，不返回部分策略）。"""
    content = read_json_object(path, error=GatePolicyError)
    return gate_policy_from_content(content)


# ---------------------------------------------------------------------------
# 账本读取端口（与 T8 校准端口同模式：Application 内 Protocol，组合根
# 注入 SQLiteEvaluationStore 或测试 fake；结构性类型仅作契约说明，不做
# 运行时 isinstance 检查）
# ---------------------------------------------------------------------------


@runtime_checkable
class GateResultsLedger(Protocol):
    """门禁结果账本端口：分页读取实验结果行与 job 定位（最小形状）。"""

    async def query_results_page(
        self, **kwargs: Any
    ) -> tuple[list[Mapping[str, Any]], str | None]:
        """分页读取结果行（experiment_id/cursor/limit 关键字入参）。"""
        ...

    async def get_job(self, job_id: str) -> Mapping[str, Any]:
        """按 job_id 读取作业行（sample 与定义引用定位）。"""
        ...


@runtime_checkable
class GateSampleLedger(GateResultsLedger, Protocol):
    """门禁样本账本端口：compare 路径还需按 sample_id 回读样本行
    （producer_event_id 解析 case 身份）。"""

    async def load_sample(self, sample_id: str) -> Mapping[str, Any]:
        """按 sample_id 读取样本行。"""
        ...


@runtime_checkable
class GateSnapshotLedger(Protocol):
    """门禁冻结快照还原端口（compare 路径可选形状）。

    账本实现可以只满足 :class:`GateResultsLedger`：此时快照还原跳过，
    冻结快照为空，候选/基线配置校验 fail-closed 拒绝（不静默放行）。"""

    async def get_experiment(self, experiment_id: str) -> Mapping[str, Any]:
        """按 experiment_id 读取实验记录（冻结快照字段来源）。"""
        ...

    async def get_definition(
        self, definition_id: str, version: str
    ) -> Mapping[str, Any]:
        """读取定义行（judge 模型/参数来源，重算 judge_config_hash）。"""
        ...


# ---------------------------------------------------------------------------
# 门禁输入数据
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GateScore:
    """账本单条评分（job -> result 行的门禁视角投影）。

    ``passed`` 是结果行原始通过标记，仅作投影保留：门禁按 ``value``
    结合阈值重算通过（阈值随 policy 演进，行内快照不作为判定依据），
    判定路径不直接消费本字段。``replicate`` 为槽位坐标（plan T3 报告
    路径装配写入；None 时按行序号回退归属槽位）。

    ``result_id`` / ``definition_version`` / ``evidence_hash`` 为槽位
    内容判等的语义字段投影（plan T5）：结果行身份、定义版本与证据引用，
    与 status/typed_value/provenance 共同构成
    ``slot_content_digest`` 的判等输入；报告路径构造时缺省（报告内
    单一结果行无需判等）。"""

    metric_name: str
    status: str  # value / skipped / error
    value: Any
    passed: bool | None  # 结果行原始通过标记（投影保留，判定不消费）
    provenance: str  # automatic / human / calibration / self_judge
    replicate: int | None = None
    result_id: str | None = None
    definition_version: str = ""
    evidence_hash: str = ""


@dataclass(frozen=True)
class GateSlotState:
    """槽位状态投影（plan T5，spec 1）：账本 evaluation_gate_slot_state
    行的门禁视角。

    revision 为槽位当前修订号（授权重跑原子递增）；rerun_count 为已消耗
    重跑额度；last_auth_request_id 为最近一次授权请求；current_result_ref
    为权威 current 结果引用（None = 授权后新修订未落，槽位按缺失处理，
    旧修订行不恢复 current）。"""

    revision: int = 0
    rerun_count: int = 0
    last_auth_request_id: str | None = None
    current_result_ref: str | None = None


@dataclass(frozen=True)
class GateBusinessFailure:
    """已核实业务判负记录（plan T6，spec 1 有效值条目）。

    复用任务终态 reconciler（evaluation_task_terminal 三态判定）的判定
    产物按实验+item 持久化（evaluation_business_terminal 表）后的门禁
    视角投影：``terminal_status`` 为判定所依据的任务终态，``basis_ref``
    为依据引用（终态判定产物/证据引用），``source`` 为判定来源。
    ``item_id`` / ``case_id`` / ``replicate`` 为归属坐标（账本路径经
    manifest item 映射归属；报告路径经实验项归属）。"""

    item_id: str
    case_id: str
    replicate: int
    terminal_status: str
    basis_ref: str
    source: str


def slot_content_digest(result: Mapping[str, Any]) -> str:
    """槽位内容判等摘要（plan T5，spec 1）。

    参与判等的语义字段：状态（status）、类型化值（typed_value）、定义
    版本（definition_version，投递侧结果行键为 metric_version 时等价
    接受）、来源资格（provenance）、证据引用（evidence_hash）；传输标识
    （result_id/job_id 等）与投递时间（created_at/evaluated_at）不参与。
    载荷经领域规范 JSON（键排序、紧凑分隔符、禁非有限 float）计算
    SHA-256；typed_value 含非有限 float 时抛 ContractError（数据非法，
    调用方按完整性错误收敛）。"""
    payload = {
        "status": result.get("status"),
        "typed_value": result.get("typed_value"),
        "definition_version": str(
            result.get("definition_version")
            or result.get("metric_version")
            or ""
        ),
        "provenance": str(result.get("provenance") or ""),
        "evidence_hash": str(result.get("evidence_hash") or ""),
    }
    return contract_canonical_digest(payload)


def _gate_score_digest_fields(score: GateScore) -> dict[str, Any]:
    """GateScore -> slot_content_digest 判等输入映射。"""
    return {
        "status": score.status,
        "typed_value": score.value,
        "definition_version": score.definition_version,
        "provenance": score.provenance,
        "evidence_hash": score.evidence_hash,
    }


def _slot_digest_or_integrity_error(score: GateScore) -> str:
    """单条评分的槽位内容摘要；非有限 float 等非法载荷按数据完整性
    错误方向收敛（EvaluationValidationError），不静默放行。"""
    try:
        return slot_content_digest(_gate_score_digest_fields(score))
    except ContractError as exc:
        raise EvaluationValidationError(
            f"槽位内容摘要计算失败（载荷非法，数据完整性错误）: {exc}"
        ) from exc


@dataclass(frozen=True)
class GateExperimentData:
    """门禁视角的单实验数据（case 粒度，replicate 评分保留）。

    applicable_cases 是"运行前声明适用"的分母坐标（manifest 预声明；
    账本重建路径以出现过的 case 近似，见模块 docstring）。scores /
    outcomes 以 (case_id, metric) 为键。denominator_basis 声明分母来源：
    ``pre_declared`` = manifest 运行前声明；``observed`` = 账本出现过的
    case 近似（compare 账本路径 / 无 manifest 的 replay），该口径进入
    结论输出供消费方甄别。
    """

    experiment_id: str
    metrics: tuple[str, ...]
    frozen_snapshot: Mapping[str, Any] = field(default_factory=dict)
    case_slices: Mapping[str, str] = field(default_factory=dict)
    applicable_cases: Mapping[str, tuple[str, ...]] = field(
        default_factory=dict
    )
    scores: Mapping[tuple[str, str], tuple[GateScore, ...]] = field(
        default_factory=dict
    )
    outcomes: Mapping[tuple[str, str], str] = field(default_factory=dict)
    denominator_basis: str = "pre_declared"
    # 每 case 预期 replicate 数（case_id -> N）：复制实验中已到证据不得
    # 代表全部 replicate（spec 9.1 禁止挑选成功结果）。空映射 = 未知
    # （单次执行语义，与既有行为一致）
    expected_replicates: Mapping[str, int] = field(default_factory=dict)
    # manifest 预声明槽位 (case_id, replicate, metric) 唯一集合（plan T3
    # 报告路径装配写入）；空集合时槽位分母按适用 case x 预期 replicate
    # 数回退近似（账本重建路径，T4 重写）
    expected_slots: frozenset[tuple[str, int, str]] = frozenset()
    # 指标值类型声明（metric_name -> "boolean"/"number"）：槽位值校验
    # （AC27 数值槽位不接受布尔）依据；未声明时按值形态通用校验
    metric_value_kinds: Mapping[str, str] = field(default_factory=dict)
    # 旧版契约标记（plan T4）：manifest 非 v2（仅 case_ids/缺失）时为
    # True——契约完整性不可证明，门禁一律 inconclusive legacy_manifest
    # （旧实验仅供查看，spec Error Handling）
    legacy_manifest: bool = False
    # 槽位状态投影（plan T5）：(case_id, replicate, metric) -> GateSlotState。
    # 账本装配路径写入（evaluation_gate_slot_state 行）；报告路径无槽位
    # 状态（单一结果行，无重复投递裁决需求）保持空映射
    slot_states: Mapping[tuple[str, int, str], GateSlotState] = field(
        default_factory=dict
    )
    # 已核实业务判负记录（plan T6）：(case_id, replicate) ->
    # GateBusinessFailure。终态落账按实验+item 持久化后由装配路径经
    # manifest item 映射归属；计分时只替代 agent.task_success 缺值记 0
    #（不给其他指标补值，与同槽有效 true 冲突按数据完整性错误收敛）
    business_failures: Mapping[tuple[str, int], GateBusinessFailure] = field(
        default_factory=dict
    )
    # 冻结策略快照与独立留存摘要（plan T8，spec 1 比较条目：策略保存
    # 版本及内容摘要，比较时先按各自冻结内容重算并核验摘要）。账本路径
    # 从 manifest v2 的 policy/policy_digest_ref 提取；报告路径无策略
    # 快照保持 None（两字段必须成对出现，单侧缺失按不可核验拒绝）
    policy_snapshot: Mapping[str, Any] | None = None
    policy_digest: str | None = None

    def __post_init__(self) -> None:
        if self.denominator_basis not in ("pre_declared", "observed"):
            raise EvaluationValidationError(
                f"非法 denominator_basis: {self.denominator_basis!r}，"
                "仅允许 'pre_declared' / 'observed'"
            )

    def metric_expected_slots(
        self, metric_name: str
    ) -> frozenset[tuple[str, int, str]]:
        """该指标的预声明槽位集合（case_id, replicate, metric）。

        expected_slots 非空时按指标过滤；为空（账本重建/历史构造）时按
        适用 case x 预期 replicate 数回退近似（缺声明按单次执行）。"""
        if self.expected_slots:
            return frozenset(
                slot
                for slot in self.expected_slots
                if slot[2] == metric_name
            )
        return frozenset(
            (case_id, replicate, metric_name)
            for case_id in self.applicable_cases.get(metric_name, ())
            for replicate in range(self.expected_replicates.get(case_id, 1))
        )


def gate_data_from_report(
    report: ExperimentRunReport,
    dataset: DatasetManifest | None,
    scores_by_sample: Mapping[str, Mapping[str, GateScore]],
    *,
    evaluation_outcomes: Mapping[str, Mapping[str, str]] | None = None,
    metric_value_kinds: Mapping[str, str] | None = None,
    business_failures: Mapping[str, GateBusinessFailure] | None = None,
) -> GateExperimentData:
    """从实验报告 + 数据集 + 账本分数构造门禁数据（run/replay 路径）。

    - case 身份取实验项 case_id；sample -> item 经
      ``ExperimentItemRecord.sample_ids`` 关联；评分行写入槽位坐标
      replicate（plan T3 槽位计分）；
    - 分母坐标 = manifest 预声明槽位 (case_id, replicate, metric)：数据
      集适用性（dataset=None 时以出现过的 case 近似，replay 场景无
      manifest 预声明可用）x 实验 replicate 计划（execute 前一次性创建
      全部 case x replicate 项，与是否产出证据无关）；
    - 结局：item 结局 business_error/transport_exhausted/error 映射为
      case 级 outcome（error -> item_error）；Judge error 来自额外传入的
      evaluation_outcomes（item_id -> metric -> judge_error）与评分行
      status=error；
    - 业务判负（plan T6）：business_failures 为 item_id ->
      GateBusinessFailure 的已核实记录（终态落账复用任务终态三态判定
      产物），经实验项归属到槽位坐标；无法归属报告实验项的 item 按
      数据完整性错误拒绝（不得静默丢弃）。
    """
    extra_outcomes = evaluation_outcomes or {}
    mapped_business_failures = _map_business_failures(
        report.items, business_failures
    )
    # 每 case 预期 replicate 数 = 该 case 的实验项数（execute 前一次性
    # 创建全部 case x replicate 项，与是否产出证据无关）
    expected_replicates: dict[str, int] = {}
    for item in report.items:
        if item.case_id:
            expected_replicates[item.case_id] = (
                expected_replicates.get(item.case_id, 0) + 1
            )
    case_slices: dict[str, str] = {}
    applicable: dict[str, set[str]] = {m: set() for m in report.metrics}
    # 每 case 预声明适用指标（槽位展开用）
    case_metrics: dict[str, list[str]] = {}
    if dataset is not None:
        for case in dataset.cases:
            case_slices[case.case_id] = case.slice
            for metric_name in report.metrics:
                if metric_applicable(case, metric_name):
                    applicable[metric_name].add(case.case_id)
                    case_metrics.setdefault(case.case_id, []).append(
                        metric_name
                    )
    else:
        for item in report.items:
            if item.case_id:
                case_metrics.setdefault(item.case_id, []).extend(
                    report.metrics
                )
                for metric_name in report.metrics:
                    applicable[metric_name].add(item.case_id)
    expected_slots = frozenset(
        (item.case_id, item.replicate, metric_name)
        for item in report.items
        if item.case_id
        for metric_name in case_metrics.get(item.case_id, ())
    )

    case_scores: dict[tuple[str, str], list[GateScore]] = {}
    case_outcomes: dict[tuple[str, str], str] = {}
    for item in report.items:
        outcome = _ITEM_OUTCOME_MAP.get(item.outcome)
        metric_scores: dict[str, GateScore] = {}
        for sample_id in item.sample_ids:
            for metric_name, score in (
                scores_by_sample.get(sample_id) or {}
            ).items():
                if metric_name in applicable:
                    metric_scores[metric_name] = _dc_replace(
                        score, replicate=item.replicate
                    )
        for metric_name in report.metrics:
            if item.case_id not in applicable[metric_name]:
                continue
            key = (item.case_id, metric_name)
            if metric_name in metric_scores:
                case_scores.setdefault(key, []).append(
                    metric_scores[metric_name]
                )
                if metric_scores[metric_name].status == "error":
                    case_outcomes[key] = "judge_error"
            if outcome is not None:
                case_outcomes.setdefault(key, outcome)
            judge_error = (extra_outcomes.get(item.item_id) or {}).get(
                metric_name
            )
            if judge_error == "judge_error":
                case_outcomes[key] = "judge_error"
    return GateExperimentData(
        experiment_id=report.experiment_id,
        metrics=tuple(report.metrics),
        frozen_snapshot=dict(report.frozen_snapshot),
        case_slices=case_slices,
        applicable_cases={
            metric: tuple(sorted(cases))
            for metric, cases in applicable.items()
        },
        scores={
            key: tuple(entry) for key, entry in case_scores.items()
        },
        outcomes=dict(case_outcomes),
        denominator_basis=(
            "pre_declared" if dataset is not None else "observed"
        ),
        expected_replicates=expected_replicates,
        expected_slots=expected_slots,
        metric_value_kinds=dict(metric_value_kinds or {}),
        business_failures=mapped_business_failures,
    )


def _map_business_failures(
    items: Iterable[ExperimentItemRecord],
    business_failures: Mapping[str, GateBusinessFailure] | None,
) -> dict[tuple[str, int], GateBusinessFailure]:
    """item_id 键的业务判负记录 -> 槽位坐标键（plan T6 报告路径归属）。

    归属以报告实验项为准（item_id -> case_id/replicate）；无法归属的
    item_id 按数据完整性错误拒绝（不得静默丢弃缩小计分依据）。"""
    if not business_failures:
        return {}
    item_slots = {
        item.item_id: (item.case_id, item.replicate)
        for item in items
        if item.case_id
    }
    mapped: dict[tuple[str, int], GateBusinessFailure] = {}
    for item_id, failure in business_failures.items():
        target = item_slots.get(item_id)
        if target is None:
            raise EvaluationValidationError(
                f"业务判负终态无法归属实验报告: item_id={item_id!r}"
                "（数据完整性错误）"
            )
        mapped[(target[0], target[1])] = _dc_replace(
            failure, case_id=target[0], replicate=target[1]
        )
    return mapped


# ---------------------------------------------------------------------------
# 槽位计分（plan T3，spec 1 分母/有效值/三类覆盖/宏平均）
# ---------------------------------------------------------------------------


def _slot_value_problem(value: Any, value_kind: str) -> str | None:
    """声明 value 的槽位值类型/范围校验（spec 1，AC27）。

    - 声明 boolean：严格布尔（只接受 True/False）；
    - 声明 number：拒绝布尔、非数值与非有限数，且必须在 [0, 1]；
    - 未声明类型：布尔严格布尔；数值必须有限且在 [0, 1]；其余类型非法。

    非法返回问题描述（调用方按数据完整性错误收敛），合法返回 None。"""
    if isinstance(value, bool):
        return None if value_kind != "number" else (
            f"数值槽位不接受布尔值: {value!r}"
        )
    if not isinstance(value, (int, float)):
        return f"槽位值类型非法: {value!r}"
    if not math.isfinite(float(value)):
        return f"数值槽位收到非有限数: {value!r}"
    if not 0.0 <= float(value) <= 1.0:
        return f"数值槽位值越界: {value!r}"
    if value_kind == "boolean":
        return f"boolean 槽位收到非布尔值: {value!r}"
    return None


def _numeric_slot_value(value: Any) -> float:
    """槽位有效值归一（boolean -> 1/0，数值 -> float）；仅在校验通过后调用。"""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    return float(value)


def _collect_metric_slot_evidence(
    data: GateExperimentData, metric_name: str
) -> tuple[
    frozenset[tuple[str, int, str]],
    dict[str, set[int]],
    dict[tuple[str, int], float],
    bool,
    list[str],
    bool,
]:
    """收集单指标槽位证据（plan T3）。

    返回 (预期槽位, case->计划 replicate 集, 有效值槽位 -> 归一值,
    有效值是否全为布尔, 数据完整性问题描述列表, 是否存在任何评分行)。

    - 同一槽位只计一次（重复行不补齐）；
    - skipped/待处理/仅供参考（非 gate-eligible）无有效值；
    - 声明 value 但类型或范围非法 -> 记入完整性问题（AC27）。"""
    expected_slots = data.metric_expected_slots(metric_name)
    planned_by_case: dict[str, set[int]] = {}
    for slot_case, slot_replicate, _slot_metric in expected_slots:
        planned_by_case.setdefault(slot_case, set()).add(slot_replicate)
    planned: set[tuple[str, int]] = {
        (case_id, replicate)
        for case_id, replicates in planned_by_case.items()
        for replicate in replicates
    }
    slot_rows: dict[tuple[str, int], list[GateScore]] = {}
    any_scores = False
    for (score_case, score_metric), score_tuple in data.scores.items():
        if score_metric != metric_name:
            continue
        if score_tuple:
            any_scores = True
        for index, score in enumerate(score_tuple):
            replicate = (
                score.replicate if score.replicate is not None else index
            )
            slot = (score_case, replicate)
            if slot not in planned:
                # 计划外槽位行不参与计分（额外行完整性核验归 T4/T5）
                continue
            slot_rows.setdefault(slot, []).append(score)
    value_kind = data.metric_value_kinds.get(metric_name, "")
    valid_slots: dict[tuple[str, int], float] = {}
    all_valid_boolean = True
    integrity_problems: list[str] = []
    for slot, rows in slot_rows.items():
        for score in rows:
            if score.status != "value":
                # skipped/待处理/仅供参考：无有效值，也不进 eligible 计数
                continue
            problem = _slot_value_problem(score.value, value_kind)
            if problem is not None:
                integrity_problems.append(problem)
                continue
            if not is_gate_eligible(score.provenance):
                continue
            all_valid_boolean = all_valid_boolean and isinstance(
                score.value, bool
            )
            if slot not in valid_slots:
                valid_slots[slot] = _numeric_slot_value(score.value)
    return (
        expected_slots,
        planned_by_case,
        valid_slots,
        all_valid_boolean,
        integrity_problems,
        any_scores,
    )


def _aggregate_case_values(
    planned_by_case: Mapping[str, set[int]],
    valid_slots: Mapping[tuple[str, int], float],
    outcomes: Mapping[tuple[str, str], str],
    metric_name: str,
    business_failures: Mapping[tuple[str, int], GateBusinessFailure]
    | None = None,
) -> dict[str, float | None]:
    """槽位计分的 case 值聚合：全部计划槽位可判定的 case 取 replicate
    均值，否则 None（缺失证据留在分母，不输出正式均值）。

    已核实的业务 error 结局（plan T3）与持久化业务判负记录（plan T6）
    仅对 agent.task_success 替代缺值记 0（spec 1 业务判负不能给其他
    指标补值）。"""
    business_slots = _business_failure_slots(business_failures, metric_name)
    values: dict[str, float | None] = {}
    for case_id, planned_replicates in planned_by_case.items():
        outcome = outcomes.get((case_id, metric_name))
        outcome_substitute = (
            outcome == "business_error"
            and metric_name == "agent.task_success"
        )
        case_slot_values: list[float] = []
        complete = True
        for replicate in sorted(planned_replicates):
            slot = (case_id, replicate)
            if slot in valid_slots:
                case_slot_values.append(valid_slots[slot])
            elif outcome_substitute or slot in business_slots:
                case_slot_values.append(0.0)
            else:
                complete = False
        values[case_id] = (
            sum(case_slot_values) / len(case_slot_values)
            if complete and case_slot_values
            else None
        )
    return values


def _business_failure_slots(
    business_failures: Mapping[tuple[str, int], GateBusinessFailure]
    | None,
    metric_name: str,
) -> set[tuple[str, int]]:
    """业务判负适用的槽位坐标集合：仅 agent.task_success 消费（spec 1
    业务判负不能给其他指标补值）。"""
    if metric_name != "agent.task_success" or not business_failures:
        return set()
    return set(business_failures)


def _slot_evidence_advisory_only(
    data: GateExperimentData,
    metric_name: str,
    case_id: str,
    replicate: int,
) -> bool:
    """槽位证据是否仅 advisory（plan T7 安全切片判定）。

    该槽位存在 value 状态评分行但全部 provenance 非 gate-eligible
    （未校准/自评等）时为 True；无任何 value 行（缺失/skipped/error）
    为 False——证据缺失按既有 fail-closed 方向处理，不算 advisory。"""
    rows = data.scores.get((case_id, metric_name), ())
    slot_rows = []
    for index, score in enumerate(rows):
        row_replicate = (
            score.replicate if score.replicate is not None else index
        )
        if row_replicate == replicate:
            slot_rows.append(score)
    if not slot_rows:
        return False
    return all(
        score.status != "value" or not is_gate_eligible(score.provenance)
        for score in slot_rows
    )


def _decidable_slot_set(
    planned_by_case: Mapping[str, set[int]],
    valid_slots: Mapping[tuple[str, int], float],
    outcomes: Mapping[tuple[str, str], str],
    metric_name: str,
    business_failures: Mapping[tuple[str, int], GateBusinessFailure]
    | None = None,
) -> set[tuple[str, int]]:
    """可判定槽位集合 = 有效值槽位 + 业务判负替代的 task_success 缺值
    槽位（结局 business_error 与持久化业务判负记录，均只对
    agent.task_success 生效）。"""
    decidable: set[tuple[str, int]] = set(valid_slots)
    if metric_name != "agent.task_success":
        return decidable
    business_slots = _business_failure_slots(business_failures, metric_name)
    for case_id, planned_replicates in planned_by_case.items():
        outcome = outcomes.get((case_id, metric_name))
        outcome_substitute = outcome == "business_error"
        for replicate in planned_replicates:
            slot = (case_id, replicate)
            if slot in valid_slots:
                continue
            if outcome_substitute or slot in business_slots:
                decidable.add(slot)
    return decidable


def _business_failure_conflict_problems(
    data: GateExperimentData,
    metric_name: str,
    valid_slots: Mapping[tuple[str, int], float],
) -> list[str]:
    """业务判负与同槽有效真值冲突检测（plan T6，spec 1：与任务成功
    真值冲突报完整性错误）。

    业务判负断言任务失败；同槽位存在有效 true（1.0）即矛盾——按数据
    完整性错误方向收敛。与有效 false（0.0）并存不冲突（两者一致判负，
    只算一次失败）。"""
    if metric_name != "agent.task_success" or not data.business_failures:
        return []
    problems: list[str] = []
    for (case_id, replicate), _failure in sorted(
        data.business_failures.items()
    ):
        value = valid_slots.get((case_id, replicate))
        if value is not None and value > 0.0:
            problems.append(
                "业务判负与任务成功有效真值冲突"
                f"（case={case_id!r} replicate={replicate} 有效值={value}）"
            )
    return problems


def _case_slot_coordinates(
    planned_by_case: Mapping[str, set[int]],
) -> set[tuple[str, int]]:
    return {
        (case_id, replicate)
        for case_id, replicates in planned_by_case.items()
        for replicate in replicates
    }


# ---------------------------------------------------------------------------
# 账本读取（真实服务路径）
# ---------------------------------------------------------------------------


async def collect_experiment_scores(
    ledger: GateResultsLedger, experiment_id: str
) -> dict[str, dict[str, GateScore]]:
    """分页读取实验的 current 视图结果，按 sample_id 分组为 GateScore。

    ledger 契约见 :class:`GateResultsLedger`（SQLiteEvaluationStore /
    fake 均可）。human 结果（feedback 路径，无 job）不参与实验门禁。"""
    scores, _ = await _collect_scores_and_jobs(ledger, experiment_id)
    return scores


async def _collect_scores_and_jobs(
    ledger: GateResultsLedger, experiment_id: str
) -> tuple[dict[str, dict[str, GateScore]], set[tuple[str, str]]]:
    """collect_experiment_scores 的内部形态：同时返回结果行涉及的
    (definition_id, version) 集合（compare 路径重算 judge hash 用）。

    账本分页完整性（plan T4，spec Constraints / AC15 尾句）：沿用 store
    现有 keyset/游标模式在同一一致性读快照内跨页取全后才判定；中途读取
    失败或游标循环立即终止并报 infrastructure_error 方向错误，禁止返回
    部分结论。"""
    scores: dict[str, dict[str, GateScore]] = {}
    definition_versions: set[tuple[str, str]] = set()
    cursor: str | None = None
    seen_cursors: set[str] = set()
    while True:
        try:
            rows, next_cursor = await ledger.query_results_page(
                experiment_id=experiment_id, cursor=cursor,
                limit=RESULTS_PAGE_LIMIT,
            )
        except EvaluationValidationError:
            raise
        except Exception as exc:
            raise EvaluationValidationError(
                f"账本结果分页读取失败（experiment={experiment_id}），"
                f"终止判定不返回部分结论: {exc}"
            ) from exc
        for row in rows:
            job_id = row.get("job_id")
            if not job_id:
                continue
            job = await ledger.get_job(job_id)
            sample_id = str(job.get("sample_id") or "")
            metric_name = str(row.get("metric_name") or "")
            if not sample_id or not metric_name:
                continue
            definition_id = str(job.get("definition_id") or "")
            definition_version = str(job.get("definition_version") or "")
            if definition_id and definition_version:
                definition_versions.add((definition_id, definition_version))
            scores.setdefault(sample_id, {})[metric_name] = GateScore(
                metric_name=metric_name,
                status=str(row.get("status") or ""),
                value=row.get("typed_value"),
                passed=row.get("passed"),
                provenance=str(row.get("provenance") or ""),
                result_id=(
                    str(row["result_id"])
                    if row.get("result_id") is not None
                    else None
                ),
                definition_version=definition_version,
                evidence_hash=str(row.get("evidence_hash") or ""),
            )
        if next_cursor is None:
            break
        next_cursor_text = str(next_cursor)
        if next_cursor_text in seen_cursors:
            raise EvaluationValidationError(
                "账本结果分页游标循环（experiment="
                f"{experiment_id}），终止判定不返回部分结论"
            )
        seen_cursors.add(next_cursor_text)
        cursor = next_cursor
    return scores, definition_versions


async def assemble_gate_data(
    ledger: GateSampleLedger, experiment_id: str
) -> GateExperimentData:
    """单一装配入口（plan T4，spec 1）：报告与账本共用同一契约核验与
    槽位装配核心（analytics 与 CLI compare 均经本入口取数）。

    流程：先读 manifest + 独立留存 digest、``verify_digest``（重算不一致
    -> infrastructure_error 方向拒绝）、``parse_manifest_v2``（legacy ->
    门禁 inconclusive legacy_manifest；声明 v2 但结构缺失 ->
    infrastructure_error），逐项校验版本/映射/适用列表/重复计划，通过后
    按预声明槽位核对实际结果。"""
    scores_by_sample, definition_versions = await _collect_scores_and_jobs(
        ledger, experiment_id
    )
    experiment_row = await _load_experiment_row(ledger, experiment_id)
    metric_value_kinds = await metric_value_kinds_from_definitions(
        ledger, definition_versions
    )
    manifest_json = str(experiment_row.get("manifest_json") or "")
    try:
        contract_version = manifest_contract_version(manifest_json)
    except ContractError as exc:
        raise EvaluationValidationError(
            f"experiment manifest_json 损坏，无法判定契约版本: {exc}"
        ) from exc
    if contract_version == MANIFEST_CONTRACT_VERSION_V2:
        contract = _verify_and_parse_contract(
            manifest_json, experiment_row.get("manifest_digest")
        )
        return await _assemble_from_contract(
            ledger=ledger,
            experiment_id=experiment_id,
            contract=contract,
            scores_by_sample=scores_by_sample,
            definition_versions=definition_versions,
            experiment_row=experiment_row,
            metric_value_kinds=metric_value_kinds,
        )
    return await _assemble_legacy(
        ledger=ledger,
        experiment_id=experiment_id,
        scores_by_sample=scores_by_sample,
        definition_versions=definition_versions,
        experiment_row=experiment_row,
        metric_value_kinds=metric_value_kinds,
    )


def _verify_and_parse_contract(
    manifest_json: str, manifest_digest: Any
) -> GateManifestV2:
    """冻结契约核验（plan T4，spec 1）：先摘要后结构，fail-closed。

    - manifest_digest 缺失（声明 v2 却无独立留存摘要）-> 拒绝；
    - 摘要与内容重算不一致（AC15 篡改场景）-> 拒绝；
    - v2 必填结构缺失/非法（parse_manifest_v2 ContractError）-> 拒绝；
    - 冻结不变量复核（映射一一对应、重复计划、适用列表重复）-> 拒绝。

    全部按 infrastructure_error 方向收敛（EvaluationValidationError）。"""
    digest = str(manifest_digest or "")
    if not digest:
        raise EvaluationValidationError(
            "manifest v2 缺独立留存的冻结摘要（manifest_digest），"
            "契约完整性不可核验"
        )
    try:
        payload = json.loads(manifest_json)
    except json.JSONDecodeError as exc:
        raise EvaluationValidationError(
            f"manifest v2 JSON 损坏: {exc}"
        ) from exc
    recomputed = contract_canonical_digest(payload)
    if recomputed != digest:
        raise EvaluationValidationError(
            "manifest 摘要与内容重算不一致（冻结契约疑似被篡改，AC15）"
        )
    try:
        contract = parse_manifest_v2(manifest_json)
    except ContractError as exc:
        raise EvaluationValidationError(
            f"manifest v2 必填结构缺失或非法: {exc}"
        ) from exc
    _validate_contract_invariants(contract)
    return contract


def _validate_contract_invariants(contract: GateManifestV2) -> None:
    """冻结不变量复核（plan T4 逐项校验；禁止静默去重/放行）。"""
    for case_entry in contract.cases:
        numbers = case_entry.replicate_numbers or ()
        if not numbers:
            raise EvaluationValidationError(
                f"manifest v2 case {case_entry.id!r} 缺重复计划"
            )
        if len(set(numbers)) != len(numbers):
            raise EvaluationValidationError(
                f"manifest v2 case {case_entry.id!r} 重复计划含重复编号: "
                f"{numbers!r}"
            )
        seen_metrics: set[str] = set()
        for metric in case_entry.applicable_metrics:
            if metric in seen_metrics:
                raise EvaluationValidationError(
                    f"manifest v2 case {case_entry.id!r} 适用列表重复指标: "
                    f"{metric!r}"
                )
            seen_metrics.add(metric)
    try:
        contract.build_item_mapping(
            (item_id, case_id, replicate)
            for item_id, (case_id, replicate)
            in (contract.item_mapping or {}).items()
        )
    except ContractError as exc:
        raise EvaluationValidationError(
            f"manifest v2 item 映射与冻结计划不一致: {exc}"
        ) from exc


def _policy_freeze_from_manifest(
    experiment_row: Mapping[str, Any]
) -> tuple[Mapping[str, Any] | None, str | None]:
    """manifest v2 冻结策略快照与独立留存摘要提取（plan T8，spec 1）。

    v2 且同时携带 policy 内容与 policy_digest_ref 时返回两者（T2 冻结
    路径一律成对嵌入）；legacy/无策略证据返回 (None, None)。"""
    manifest_json = str(experiment_row.get("manifest_json") or "")
    if manifest_contract_version(manifest_json) != (
        MANIFEST_CONTRACT_VERSION_V2
    ):
        return None, None
    try:
        payload = json.loads(manifest_json)
    except json.JSONDecodeError:
        # 损坏 JSON 已在上游契约核验处拒绝；此处不再重复报错
        return None, None
    policy = payload.get("policy")
    digest = payload.get("policy_digest_ref")
    if not isinstance(policy, dict) or not digest:
        return None, None
    return policy, str(digest)


def _validate_policy_freeze(
    policy_snapshot: Mapping[str, Any] | None, policy_digest: str | None
) -> None:
    """单侧冻结策略证据完整性核验（plan T8，spec 1：先按各自冻结内容
    重算并核验摘要，损坏报基础设施错误方向，AC15 篡改场景）。

    内容与摘要必须成对出现（单侧缺失 = 策略完整性不可核验，fail-closed）；
    成对时重算 canonical 摘要与独立留存摘要比对，不一致即篡改。"""
    has_content = policy_snapshot is not None
    has_digest = bool(policy_digest)
    if has_content != has_digest:
        raise EvaluationValidationError(
            "冻结策略内容与独立留存摘要必须成对出现（当前"
            f"{'有内容缺摘要' if has_content else '有摘要缺内容'}），"
            "策略完整性不可核验"
        )
    if has_digest:
        recomputed = contract_canonical_digest(policy_snapshot)
        if recomputed != policy_digest:
            raise EvaluationValidationError(
                "冻结策略摘要与内容重算不一致（冻结策略疑似被篡改，AC15）"
            )


def _validate_plan_comparability(
    candidate: GateExperimentData, baseline: GateExperimentData
) -> None:
    """双侧计划可比性（plan T8，spec 1 比较条目：要求 case、切片、适用
    矩阵和重复编号一致）。

    仅对契约完整（pre_declared 且非 legacy）的双侧强制：legacy/observed
    契约完整性不可证明，门禁按 legacy_manifest 收敛（仅供查看），结构
    可比性无从核验，不做结构比对（描述性对比兼容）。适用矩阵按双侧共有
    指标比对（单侧缺位指标沿用既有"非劣比较跳过"语义，不在此阻断）。"""
    if dict(candidate.case_slices) != dict(baseline.case_slices):
        raise BaselineConfigMismatchError(
            "候选/基线 case 切片不一致（spec 1 双侧可比性：要求 case、"
            "切片、适用矩阵和重复编号一致）"
        )
    if dict(candidate.expected_replicates) != dict(
        baseline.expected_replicates
    ):
        raise BaselineConfigMismatchError(
            "候选/基线重复编号不一致（spec 1 双侧可比性：要求 case、"
            "切片、适用矩阵和重复编号一致）"
        )
    for metric_name in sorted(
        set(candidate.applicable_cases) & set(baseline.applicable_cases)
    ):
        if set(candidate.applicable_cases[metric_name]) != set(
            baseline.applicable_cases[metric_name]
        ):
            raise BaselineConfigMismatchError(
                "候选/基线适用矩阵不一致: "
                f"{metric_name}（spec 1 双侧可比性：要求 case、切片、"
                "适用矩阵和重复编号一致）"
            )


async def metric_value_kinds_from_definitions(
    ledger: Any, definition_versions: Iterable[tuple[str, str]]
) -> dict[str, str]:
    """评估定义 output_type -> 指标值类型声明（plan T4：T3 遗留接线）。

    报告路径（run/replay 的 evaluator set）与账本路径（观测到的定义）
    共用同一构建：definition 行 output_type ∈ {boolean, number} 时映射
    definition.metric_name -> output_type；定义读取失败/缺失/类型不在
    词表内时不声明该指标（槽位值退回形态通用校验，不伪造类型声明）。"""
    get_definition = getattr(ledger, "get_definition", None)
    if get_definition is None:
        return {}
    kinds: dict[str, str] = {}
    for definition_id, version in sorted(definition_versions):
        try:
            row = await get_definition(definition_id, version)
        except Exception:
            logger.warning(
                "gate metric value kind definition read failed: "
                "definition=%s version=%s（退回形态通用校验）",
                definition_id,
                version,
                exc_info=True,
            )
            continue
        definition = row.get("definition") or {}
        output_type = row.get("output_type") or definition.get("output_type")
        metric_name = row.get("metric_name") or definition.get("metric_name")
        if output_type in ("boolean", "number") and metric_name:
            kinds[str(metric_name)] = str(output_type)
    return kinds


async def _load_slot_states(
    ledger: GateSampleLedger, experiment_id: str
) -> dict[tuple[str, int, str], GateSlotState]:
    """读取实验槽位状态（plan T5）：账本端口缺失（旧 fake/报告路径形状）
    时空映射；读失败按 infrastructure_error 方向终止（不返回部分结论）。"""
    loader = getattr(ledger, "list_gate_slot_states", None)
    if loader is None:
        return {}
    try:
        rows = await loader(experiment_id)
    except EvaluationValidationError:
        raise
    except Exception as exc:
        raise EvaluationValidationError(
            f"槽位状态读取失败（experiment={experiment_id}），"
            f"终止判定不返回部分结论: {exc}"
        ) from exc
    states: dict[tuple[str, int, str], GateSlotState] = {}
    for row in rows:
        try:
            slot = (
                str(row["case_id"]),
                int(row["replicate"]),
                str(row["metric"]),
            )
            states[slot] = GateSlotState(
                revision=int(row.get("revision") or 0),
                rerun_count=int(row.get("rerun_count") or 0),
                last_auth_request_id=row.get("last_auth_request_id"),
                current_result_ref=row.get("current_result_ref"),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise EvaluationValidationError(
                f"槽位状态行非法（experiment={experiment_id}）: {exc}"
            ) from exc
    return states


def _adjudicate_slot_rows(
    slot_rows: Mapping[tuple[str, int, str], list[GateScore]],
    slot_states: Mapping[tuple[str, int, str], GateSlotState],
    *,
    experiment_id: str,
) -> dict[tuple[str, int, str], list[GateScore]]:
    """槽位判等裁决（plan T5，spec 1 幂等判等与冲突收敛）：

    - 无槽位状态：同槽位多行摘要全等 -> 幂等（只保留首行）；任一语义
      字段不同 -> EvaluationValidationError（infrastructure_error 方向，
      AC13），不返回部分结论；
    - 有槽位状态且 current_result_ref 为 None（授权重跑待落）：槽位按
      缺失处理，观测到的旧修订行不恢复 current、不参与计分；
    - 有槽位状态且 current_result_ref 非空：该引用为权威结果，仅权威行
      参与计分；摘要全等的其余行为幂等重复行（忽略）；摘要不同的行在
      revision == 0（从未授权重跑）时判冲突，revision > 0 时视为被授权
      重跑取代的旧修订行（忽略，不恢复 current）；
    - 权威结果不在观测行中（被取代/tombstone/缺失）：槽位按缺失处理，
      不以其余行放大。

    槽位内容含非有限 float 等非法载荷 -> 数据完整性错误方向收敛。"""
    adjudicated: dict[tuple[str, int, str], list[GateScore]] = {}
    for slot, rows in slot_rows.items():
        state = slot_states.get(slot)
        if state is None:
            digests = {
                _slot_digest_or_integrity_error(score) for score in rows
            }
            if len(digests) > 1:
                raise EvaluationValidationError(
                    "槽位内容冲突（同槽位语义字段不一致，AC13 数据完整性"
                    f"错误）: experiment={experiment_id} "
                    f"case={slot[0]!r} replicate={slot[1]} "
                    f"metric={slot[2]!r} "
                    f"digests={sorted(digests)}"
                )
            adjudicated[slot] = [rows[0]]
            continue
        if state.current_result_ref is None:
            # 授权重跑待落：新修订未完成按缺失，旧修订迟到不恢复 current
            continue
        authoritative = [
            score
            for score in rows
            if score.result_id is not None
            and score.result_id == state.current_result_ref
        ]
        if not authoritative:
            # 权威 current 结果不在观测行中：槽位按缺失，不做放大
            continue
        base_digest = _slot_digest_or_integrity_error(authoritative[0])
        for score in rows:
            if (
                score.result_id is not None
                and score.result_id == state.current_result_ref
            ):
                continue
            score_digest = _slot_digest_or_integrity_error(score)
            if score_digest == base_digest:
                continue  # 幂等重复行：同内容只生效一次
            if state.revision == 0:
                raise EvaluationValidationError(
                    "槽位内容冲突（同槽位语义字段不一致，AC13 数据完整性"
                    f"错误）: experiment={experiment_id} "
                    f"case={slot[0]!r} replicate={slot[1]} "
                    f"metric={slot[2]!r} "
                    f"authoritative_ref={state.current_result_ref!r}"
                )
            # revision > 0：被授权重跑取代的旧修订行，忽略不恢复 current
        adjudicated[slot] = [authoritative[0]]
    return adjudicated


async def _assemble_from_contract(
    *,
    ledger: GateSampleLedger,
    experiment_id: str,
    contract: GateManifestV2,
    scores_by_sample: Mapping[str, Mapping[str, GateScore]],
    definition_versions: set[tuple[str, str]],
    experiment_row: Mapping[str, Any],
    metric_value_kinds: Mapping[str, str],
) -> GateExperimentData:
    """v2 契约装配：分母 = 预声明槽位集合（删除全适用放大），slice 与
    replicate 计划来自 manifest，样本经持久化 item 映射归属（禁止按
    前缀/拆分猜测）。

    无法归属冻结契约的实验样本行 = 数据完整性错误（不得静默丢弃缩小
    分母）；同槽位重复投递按 ``slot_content_digest`` 判等（plan T5）：
    全等幂等只计一次、任一语义字段不同冲突 -> infrastructure_error 收敛；
    已核实业务判负（plan T6）经 ``list_business_terminals`` 端口按
    实验+item 读取后由 manifest item 映射归属并入槽位计分（业务判负
    只替代 agent.task_success 缺值）；Judge error 以结果行 status=error
    保留。"""
    mapping = contract.item_mapping or {}
    case_slices = {case.id: case.slice for case in contract.cases}
    applicable: dict[str, set[str]] = {}
    expected_replicates = {
        case.id: len(case.replicate_numbers or ()) for case in contract.cases
    }
    for case_entry in contract.cases:
        for metric_name in case_entry.applicable_metrics:
            applicable.setdefault(metric_name, set()).add(case_entry.id)
    slot_rows: dict[tuple[str, int, str], list[GateScore]] = {}
    case_outcomes: dict[tuple[str, str], str] = {}
    metric_names: set[str] = set()
    for sample_id, per_metric in scores_by_sample.items():
        sample = await ledger.load_sample(sample_id)
        item_id = _item_id_from_producer_event(
            str(sample.get("producer_event_id") or "")
        )
        if item_id is None:
            # 非实验样本（human feedback 等）不参与实验门禁
            continue
        target = mapping.get(item_id)
        if target is None:
            raise EvaluationValidationError(
                f"账本样本无法归属冻结契约: item_id={item_id!r} 不在 "
                f"experiment={experiment_id} manifest v2 item 映射中"
                "（数据完整性错误）"
            )
        case_id, replicate = target
        for metric_name, score in per_metric.items():
            metric_names.add(metric_name)
            slot_rows.setdefault((case_id, replicate, metric_name), []).append(
                score
            )
            if score.status == "error":
                case_outcomes[(case_id, metric_name)] = "judge_error"
    slot_states = await _load_slot_states(ledger, experiment_id)
    adjudicated = _adjudicate_slot_rows(
        slot_rows, slot_states, experiment_id=experiment_id
    )
    business_failures = await _load_business_failures(
        ledger, experiment_id, mapping
    )
    case_scores: dict[tuple[str, str], list[GateScore]] = {}
    for (case_id, replicate, metric_name), rows in adjudicated.items():
        case_scores.setdefault((case_id, metric_name), []).extend(
            _dc_replace(score, replicate=replicate) for score in rows
        )
    frozen_snapshot = await _rebuild_frozen_snapshot(
        ledger,
        experiment_id,
        definition_versions,
        experiment_row=experiment_row,
    )
    # 冻结策略快照与独立留存摘要（plan T8，spec 1）：提取后先按内容重算
    # 核验摘要（不一致 = 篡改，infrastructure_error 方向，AC15）
    policy_snapshot, policy_digest = _policy_freeze_from_manifest(
        experiment_row
    )
    _validate_policy_freeze(policy_snapshot, policy_digest)
    return GateExperimentData(
        experiment_id=experiment_id,
        metrics=tuple(sorted(metric_names)),
        frozen_snapshot=frozen_snapshot,
        case_slices=case_slices,
        applicable_cases={
            metric: tuple(sorted(cases))
            for metric, cases in applicable.items()
        },
        scores={key: tuple(entry) for key, entry in case_scores.items()},
        outcomes=dict(case_outcomes),
        denominator_basis="pre_declared",
        expected_replicates=expected_replicates,
        expected_slots=frozenset(contract.expected_slots()),
        metric_value_kinds=dict(metric_value_kinds),
        slot_states=dict(slot_states),
        business_failures=business_failures,
        policy_snapshot=policy_snapshot,
        policy_digest=policy_digest,
    )


async def _load_business_failures(
    ledger: GateSampleLedger,
    experiment_id: str,
    mapping: Mapping[str, tuple[str, int]],
) -> dict[tuple[str, int], GateBusinessFailure]:
    """读取实验业务判负终态并归属槽位坐标（plan T6，spec 1）。

    端口缺失（旧 fake/报告路径形状）时空映射；读失败按 infrastructure_error
    方向终止（不返回部分结论）；无法归属 manifest item 映射的 item 按
    数据完整性错误拒绝（不得静默丢弃缩小计分依据）。"""
    loader = getattr(ledger, "list_business_terminals", None)
    if loader is None:
        return {}
    try:
        rows = await loader(experiment_id)
    except EvaluationValidationError:
        raise
    except Exception as exc:
        raise EvaluationValidationError(
            f"业务判负终态读取失败（experiment={experiment_id}），"
            f"终止判定不返回部分结论: {exc}"
        ) from exc
    failures: dict[tuple[str, int], GateBusinessFailure] = {}
    for row in rows:
        item_id = str(row.get("item_id") or "")
        terminal_status = str(row.get("terminal_status") or "")
        basis_ref = str(row.get("basis_ref") or "")
        source = str(row.get("source") or "")
        target = mapping.get(item_id)
        if target is None:
            raise EvaluationValidationError(
                f"业务判负终态无法归属冻结契约: item_id={item_id!r} 不在 "
                f"experiment={experiment_id} manifest v2 item 映射中"
                "（数据完整性错误）"
            )
        case_id, replicate = target
        failures[(case_id, replicate)] = GateBusinessFailure(
            item_id=item_id,
            case_id=case_id,
            replicate=replicate,
            terminal_status=terminal_status,
            basis_ref=basis_ref,
            source=source,
        )
    return failures


async def _assemble_legacy(
    *,
    ledger: GateSampleLedger,
    experiment_id: str,
    scores_by_sample: Mapping[str, Mapping[str, GateScore]],
    definition_versions: set[tuple[str, str]],
    experiment_row: Mapping[str, Any],
    metric_value_kinds: Mapping[str, str],
) -> GateExperimentData:
    """旧版契约装配（仅 case_ids / 缺失 manifest）：契约完整性不可证明
    -> legacy 标记，门禁一律 inconclusive legacy_manifest（仅供查看）。

    分母沿用旧恢复行为（manifest case_ids 全集或观测近似），归属靠
    item_id 解析（无映射可用）。"""
    item_cases: dict[str, str] = {}
    case_scores: dict[tuple[str, str], list[GateScore]] = {}
    case_outcomes: dict[tuple[str, str], str] = {}
    metric_names: set[str] = set()
    case_ids: set[str] = set()
    case_replicates: dict[str, set[int]] = {}
    for sample_id, per_metric in scores_by_sample.items():
        # Phase 5 扫描修复（Blocking）：账本读失败属系统异常，必须上抛
        # （CLI 操作失败统一 exit 2 = infrastructure_error 方向）——静默
        # continue 会把该 sample 从门禁分母中无声移除，瞬时存储故障会
        # 虚假抬高覆盖率/通过率（fail-open）。"证据缺失留分母"原则只
        # 适用于证据缺失，不适用于系统异常吞咽。
        sample = await ledger.load_sample(sample_id)
        item_id = _item_id_from_producer_event(
            str(sample.get("producer_event_id") or "")
        )
        if item_id is None:
            continue
        case_id, replicate = _case_and_replicate_from_item_id(item_id)
        item_cases[item_id] = case_id
        case_ids.add(case_id)
        case_replicates.setdefault(case_id, set()).add(replicate)
        for metric_name, score in per_metric.items():
            metric_names.add(metric_name)
            key = (case_id, metric_name)
            case_scores.setdefault(key, []).append(score)
            if score.status == "error":
                case_outcomes[key] = "judge_error"
    metrics = tuple(sorted(metric_names))
    expected_replicates = {
        case_id: len(replicates)
        for case_id, replicates in case_replicates.items()
    }
    manifest_cases = _manifest_case_universe(experiment_row)
    if manifest_cases is not None:
        universe = manifest_cases | case_ids
        applicable_cases = {
            metric: tuple(sorted(universe)) for metric in metrics
        }
        denominator_basis = "pre_declared"
    else:
        applicable_cases = {
            metric: tuple(sorted(case_ids)) for metric in metrics
        }
        denominator_basis = "observed"
    frozen_snapshot = await _rebuild_frozen_snapshot(
        ledger,
        experiment_id,
        definition_versions,
        experiment_row=experiment_row,
    )
    return GateExperimentData(
        experiment_id=experiment_id,
        metrics=metrics,
        frozen_snapshot=frozen_snapshot,
        case_slices={},
        applicable_cases=applicable_cases,
        scores={key: tuple(entry) for key, entry in case_scores.items()},
        outcomes=dict(case_outcomes),
        denominator_basis=denominator_basis,
        expected_replicates=expected_replicates,
        metric_value_kinds=dict(metric_value_kinds),
        legacy_manifest=True,
    )


async def collect_gate_data(
    ledger: GateSampleLedger, experiment_id: str
) -> GateExperimentData:
    """从账本重建实验的门禁数据（compare 路径）——委托单一装配入口
    ``assemble_gate_data``（plan T4：显式契约校验替换推断式恢复，
    analytics 与 CLI compare 共用同一入口）。"""
    return await assemble_gate_data(ledger, experiment_id)


async def _load_experiment_row(
    ledger: GateResultsLedger | GateSnapshotLedger, experiment_id: str
) -> Mapping[str, Any]:
    """compare 路径读取 experiment 记录；端口缺失或读失败返回空映射
    （manifest 恢复降级为 observed 近似，快照校验 fail-closed）。"""
    get_experiment = getattr(ledger, "get_experiment", None)
    if get_experiment is None:
        return {}
    try:
        return await get_experiment(experiment_id)
    except Exception:
        logger.warning(
            "gate compare experiment read failed; manifest recovery "
            "degraded to observed (fail-closed)",
            exc_info=True,
        )
        return {}


def _manifest_case_universe(
    experiment_row: Mapping[str, Any],
) -> set[str] | None:
    """experiment 记录 manifest_json -> 预声明 case 全集；不可用返回
    None（manifest_json 缺失/为空按历史实验处理，损坏则拒绝——冻结
    数据损坏不能静默降级为更小的分母）。"""
    raw = str(experiment_row.get("manifest_json") or "")
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        case_ids = parsed["case_ids"]
        if not isinstance(case_ids, list) or not case_ids or not all(
            isinstance(case_id, str) and case_id for case_id in case_ids
        ):
            raise ValueError("case_ids 必须是非空字符串列表")
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise EvaluationValidationError(
            f"experiment manifest_json 损坏，无法恢复预声明分母: {exc}"
        ) from exc
    return set(case_ids)


def _case_and_replicate_from_item_id(item_id: str) -> tuple[str, int]:
    """item_id（``case_id#r{replicate}``）-> (case_id, replicate)；无
    replicate 后缀按单次执行（r0）处理。"""
    head, sep, tail = item_id.rpartition("#r")
    if sep and tail.isdigit():
        return head, int(tail)
    return item_id, 0


async def _rebuild_frozen_snapshot(
    ledger: GateResultsLedger | GateSnapshotLedger, experiment_id: str,
    definition_versions: set[tuple[str, str]],
    *,
    experiment_row: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """从 experiment 记录 + 观测到的定义重建配置一致性所需快照字段。

    快照端口为可选形状（:class:`GateSnapshotLedger`）：实现未提供
    get_experiment / get_definition 时（getattr 探测）返回空快照，比较
    在配置校验处 fail-closed。experiment_row 由调用方预先读取（compare
    路径复用同一行做 manifest 恢复）；未提供时按端口自行探测。"""
    snapshot: dict[str, Any] = {}
    if experiment_row is None:
        experiment_row = await _load_experiment_row(ledger, experiment_id)
    row = experiment_row
    for name in (
            "dataset_hash",
            "evaluator_set_hash",
            "target_config_hash",
        ):
            if row.get(name):
                snapshot[name] = str(row[name])
    get_definition = getattr(ledger, "get_definition", None)
    if get_definition is None or not definition_versions:
        return snapshot
    judge_entries = []
    for definition_id, version in sorted(definition_versions):
        try:
            row = await get_definition(definition_id, version)
        except Exception:
            # Phase 5 扫描修复（Warning）：fail-closed 方向（缺 definition
            # -> judge hash 变化 -> 配置校验拒绝），留日志区分瞬时故障
            # 与真实缺失
            logger.warning(
                "gate frozen snapshot definition read failed: "
                "definition=%s version=%s (fail-closed)",
                definition_id,
                version,
                exc_info=True,
            )
            continue
        definition = row.get("definition") or {}
        judge_entries.append(
            {
                "definition_id": definition_id,
                "version": version,
                "judge_model": definition.get("judge_model"),
                "judge_params": dict(definition.get("judge_params") or {}),
            }
        )
    if judge_entries:
        snapshot["judge_config_hash"] = hashlib.sha256(
            canonical_json_bytes(judge_entries)
        ).hexdigest()
    return snapshot


def _item_id_from_producer_event(producer_event_id: str) -> str | None:
    """execute 实验 sample 的 producer_event_id -> item_id（非实验样本
    或线上样本返回 None，不参与门禁）。"""
    parts = producer_event_id.split(":")
    if len(parts) < 3 or parts[0] != "experiment":
        return None
    item_id = parts[2]
    if not item_id or "#r" not in item_id:
        return None
    return item_id


# ---------------------------------------------------------------------------
# 门禁编排
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GateMetricReport:
    """单指标门禁明细（--json 稳定字段）。

    三类覆盖（plan T3，spec 1）：``valid_value_coverage`` 有效值覆盖与
    ``decidable_coverage`` 可判定覆盖以预声明槽位为分母，
    ``complete_case_coverage`` 完整用例覆盖以适用 case 数为分母；分母为
    0 时为 None。``coverage`` 为兼容保留字段，对应第三类（完整用例）。
    ``required=False`` 标记诊断指标（不在策略必需集，单独统计不阻断），
    其 threshold 为 None。"""

    metric_name: str
    threshold: float | None
    macro_value: float | None
    denominator: int
    passed_count: int
    value_count: int
    coverage: float | None
    wilson_ci: tuple[float, float] | None
    gate_eligible: bool
    advisory_only: bool
    business_failures: int
    judge_errors: int
    paired_cases: int | None
    bootstrap_ci_lower: float | None
    non_inferiority_ok: bool | None
    valid_value_coverage: float | None = None
    decidable_coverage: float | None = None
    complete_case_coverage: float | None = None
    required: bool = True

    def to_mapping(self) -> dict[str, Any]:
        return {
            "metric_name": self.metric_name,
            "threshold": self.threshold,
            "macro_value": self.macro_value,
            "denominator": self.denominator,
            "passed_count": self.passed_count,
            "value_count": self.value_count,
            "coverage": self.coverage,
            "wilson_ci": (
                None if self.wilson_ci is None else list(self.wilson_ci)
            ),
            "gate_eligible": self.gate_eligible,
            "advisory_only": self.advisory_only,
            "business_failures": self.business_failures,
            "judge_errors": self.judge_errors,
            "paired_cases": self.paired_cases,
            "bootstrap_ci_lower": self.bootstrap_ci_lower,
            "non_inferiority_ok": self.non_inferiority_ok,
            "valid_value_coverage": self.valid_value_coverage,
            "decidable_coverage": self.decidable_coverage,
            "complete_case_coverage": self.complete_case_coverage,
            "required": self.required,
        }


@dataclass(frozen=True)
class GateConclusion:
    """门禁四态结论（spec 9.2；to_mapping 字段名即 --json 契约）。

    denominator_basis 单列覆盖率分母来源：``pre_declared``（manifest
    运行前声明）或 ``observed``（账本出现过的 case 近似——compare 账本
    路径 / 无 manifest 的 replay），消费方据此甄别覆盖率口径。"""

    state: str
    reasons: tuple[str, ...]
    metrics: tuple[GateMetricReport, ...]
    policy_version: str
    insufficient_data: bool
    experiment_id: str
    baseline_experiment_id: str | None
    delivery_status_counts: Mapping[str, Mapping[str, int]]
    denominator_basis: str = "pre_declared"

    def __post_init__(self) -> None:
        if self.state not in GATE_STATES:
            raise EvaluationValidationError(
                f"非法门禁状态: {self.state!r}，仅允许 {GATE_STATES}"
            )
        if self.denominator_basis not in ("pre_declared", "observed"):
            raise EvaluationValidationError(
                f"非法 denominator_basis: {self.denominator_basis!r}，"
                "仅允许 'pre_declared' / 'observed'"
            )

    def to_mapping(self) -> dict[str, Any]:
        """--json 序列化契约（plan T9，spec Data Model 第 3 条）。

        顶层 schema_version=2 版本化整份报告；语义空值（三类覆盖分母
        为 0、未完整 case 的 macro_value、未配对下界等）一律 JSON null，
        兼容序列化不得显示为 0 或 pass。"""
        return {
            "schema_version": GATE_REPORT_SCHEMA_VERSION,
            "state": self.state,
            "reasons": list(self.reasons),
            "metrics": [metric.to_mapping() for metric in self.metrics],
            "policy_version": self.policy_version,
            "insufficient_data": self.insufficient_data,
            "experiment_id": self.experiment_id,
            "baseline_experiment_id": self.baseline_experiment_id,
            "delivery_status_counts": {
                sink: dict(counts)
                for sink, counts in self.delivery_status_counts.items()
            },
            "denominator_basis": self.denominator_basis,
        }


@dataclass(frozen=True)
class GateEvaluationRequest:
    """门禁评估输入（候选必填，基线仅配对非劣比较需要）。"""

    candidate: GateExperimentData
    policy: GatePolicy
    baseline: GateExperimentData | None = None
    delivery_status_counts: Mapping[str, Mapping[str, int]] = field(
        default_factory=dict
    )


def validate_baseline_config(
    candidate: GateExperimentData, baseline: GateExperimentData
) -> None:
    """候选/基线配置一致性核验（spec 9.2 前置条件；自 EvaluationGate
    的门禁前置校验公开为模块级函数，供门禁与 analytics 可比性校验共用
    同一权威算法，禁止两份实现分叉）。

    plan T8（spec 1 比较条目）扩展：
    - 单侧冻结策略证据完整性（内容/摘要成对 + 重算核验，损坏 ->
      infrastructure_error 方向，AC15）；
    - 跨侧冻结策略摘要一致（种子/轮数/边际已纳入序列化内容；双方都有
      才比——与语义字段同一模式，报告路径无策略快照不阻断）；
    - 双侧计划可比性（case、切片、适用矩阵、重复编号一致；仅契约完整
      的 pre_declared 双侧强制）。"""
    candidate_snapshot = candidate.frozen_snapshot
    baseline_snapshot = baseline.frozen_snapshot
    for name in _BASELINE_REQUIRED_MATCH_FIELDS:
        if (
            name not in candidate_snapshot
            or name not in baseline_snapshot
        ):
            raise BaselineConfigMismatchError(
                f"候选/基线冻结快照缺少配置字段 {name!r}，无法核验"
                "同 dataset/evaluator/Judge 配置（spec 9.2 前置条件）"
            )
    for name in _BASELINE_SEMANTIC_MATCH_FIELDS:
        if (
            name not in candidate_snapshot
            or name not in baseline_snapshot
        ):
            continue
        if candidate_snapshot[name] != baseline_snapshot[name]:
            raise BaselineConfigMismatchError(
                f"候选/基线配置不一致: {name} "
                f"({candidate_snapshot[name]!r} != "
                f"{baseline_snapshot[name]!r})"
            )
    _validate_policy_freeze(
        candidate.policy_snapshot, candidate.policy_digest
    )
    _validate_policy_freeze(
        baseline.policy_snapshot, baseline.policy_digest
    )
    if (
        candidate.policy_digest
        and baseline.policy_digest
        and candidate.policy_digest != baseline.policy_digest
    ):
        raise BaselineConfigMismatchError(
            "候选/基线冻结策略摘要不一致（spec 1 比较条目：bootstrap "
            "种子、轮数与非劣边际纳入策略摘要，比较时两侧一致校验）"
        )
    if (
        not candidate.legacy_manifest
        and not baseline.legacy_manifest
        and candidate.denominator_basis == "pre_declared"
        and baseline.denominator_basis == "pre_declared"
    ):
        _validate_plan_comparability(candidate, baseline)


class EvaluationGate:
    """CI 门禁编排器（spec 9.2；无 IO，全部数据经请求注入）。"""

    async def evaluate(self, request: GateEvaluationRequest) -> GateConclusion:
        candidate = request.candidate
        policy = request.policy
        baseline = request.baseline
        if baseline is not None:
            validate_baseline_config(candidate, baseline)
        evaluated_metrics = tuple(
            metric
            for metric in policy.required_metrics
            if metric in candidate.metrics
        )
        # 策略必需指标缺位于实验指标集（无任何结果）：不得因交集外指标
        # 被忽略而 gate_pass（spec 9.2 必需指标不能缺位、AC15 关键缺失
        # 不能显示通过）——按证据不足阻断，需实验补齐指标或改用窄策略
        fail_reasons: list[str] = []
        inconclusive_reasons: list[str] = []
        infra_reasons: list[str] = []
        for metric_name in policy.required_metrics:
            if metric_name not in candidate.metrics:
                inconclusive_reasons.append(
                    f"{REASON_PREFIX_MISSING_METRIC}:{metric_name}"
                )
        if candidate.legacy_manifest or (
            baseline is not None and baseline.legacy_manifest
        ):
            # 旧版契约（plan T4/spec Error Handling）：契约完整性不可
            # 证明 -> 门禁 inconclusive legacy_manifest（旧实验仅供
            # 查看），不得因账本证据看似完整而放行
            inconclusive_reasons.append(REASON_PREFIX_LEGACY_MANIFEST)
        metric_reports: list[GateMetricReport] = []
        case_values: dict[str, dict[str, float | None]] = {}
        # 规模口径（plan T7，spec 1）：全局与关键切片按"至少适用一项
        # 策略必需指标的不同计划 case 数"检查——applicable_cases 是
        # manifest 预声明的分母坐标，按 case 去重，重复不扩充规模；
        # 仅适用诊断指标的 case 不计入门禁规模
        total_cases: set[str] = set()
        for metric_name in policy.required_metrics:
            total_cases.update(candidate.applicable_cases.get(metric_name, ()))
        # 安全切片逐槽位判定所需的槽位证据（plan T7）：_evaluate_metric
        # 计算单指标证据时按指标登记（计划槽位 + gate-eligible 有效值）
        slot_evidence: dict[
            str, tuple[dict[str, set[int]], dict[tuple[str, int], float]]
        ] = {}

        for metric_name in evaluated_metrics:
            report = self._evaluate_metric(
                metric_name=metric_name,
                policy=policy,
                candidate=candidate,
                baseline=baseline,
                fail_reasons=fail_reasons,
                inconclusive_reasons=inconclusive_reasons,
                infra_reasons=infra_reasons,
                case_values=case_values,
                slot_evidence=slot_evidence,
            )
            metric_reports.append(report)
        # 诊断指标（实验指标集内但不在策略必需集）：单独统计不阻断——
        # 不产出任何状态原因，也不补足门禁规模（spec 1）
        for metric_name in candidate.metrics:
            if metric_name in policy.required_metrics:
                continue
            metric_reports.append(
                self._evaluate_metric(
                    metric_name=metric_name,
                    policy=policy,
                    candidate=candidate,
                    baseline=None,
                    fail_reasons=fail_reasons,
                    inconclusive_reasons=inconclusive_reasons,
                    infra_reasons=infra_reasons,
                    case_values=case_values,
                    slot_evidence=slot_evidence,
                )
            )

        self._evaluate_safety_cases(
            policy=policy,
            candidate=candidate,
            evaluated_metrics=evaluated_metrics,
            slot_evidence=slot_evidence,
            fail_reasons=fail_reasons,
            inconclusive_reasons=inconclusive_reasons,
        )
        self._evaluate_scale(
            policy=policy,
            candidate=candidate,
            total_cases=total_cases,
            inconclusive_reasons=inconclusive_reasons,
        )

        insufficient_data = any(
            reason.startswith(REASON_PREFIX_INSUFFICIENT_DATA)
            for reason in inconclusive_reasons
        )
        if infra_reasons:
            state = INFRASTRUCTURE_ERROR
        elif fail_reasons:
            state = GATE_FAIL
        elif inconclusive_reasons:
            state = INCONCLUSIVE
        else:
            state = GATE_PASS
        # 去重保序（同一指标多 case 的 judge_error 只报告一次）
        reasons = tuple(dict.fromkeys(
            infra_reasons + fail_reasons + inconclusive_reasons
        ))
        return GateConclusion(
            state=state,
            reasons=reasons,
            metrics=tuple(metric_reports),
            policy_version=policy.policy_version,
            insufficient_data=insufficient_data,
            experiment_id=candidate.experiment_id,
            baseline_experiment_id=(
                baseline.experiment_id if baseline is not None else None
            ),
            delivery_status_counts={
                sink: dict(counts)
                for sink, counts in request.delivery_status_counts.items()
            },
            denominator_basis=candidate.denominator_basis,
        )

    # ------------------------------------------------------------------
    # 单指标评估
    # ------------------------------------------------------------------

    def _evaluate_metric(
        self,
        *,
        metric_name: str,
        policy: GatePolicy,
        candidate: GateExperimentData,
        baseline: GateExperimentData | None,
        fail_reasons: list[str],
        inconclusive_reasons: list[str],
        infra_reasons: list[str],
        case_values: dict[str, dict[str, float | None]],
        slot_evidence: dict[
            str, tuple[dict[str, set[int]], dict[tuple[str, int], float]]
        ],
    ) -> GateMetricReport:
        """单指标槽位计分（plan T3）。

        分母 = manifest 预声明 (case_id, replicate, metric) 槽位（账本
        重建路径按适用 case x 预期 replicate 数回退近似）；诊断指标
        （不在策略必需集）只产统计不产原因。"""
        required = metric_name in policy.required_metrics
        threshold = policy.required_metrics.get(metric_name)
        (
            expected_slots,
            planned_by_case,
            valid_slots,
            all_valid_boolean,
            integrity_problems,
            any_scores,
        ) = _collect_metric_slot_evidence(candidate, metric_name)
        # 槽位证据登记（plan T7 安全切片逐槽位判定消费）
        slot_evidence[metric_name] = (planned_by_case, valid_slots)
        for problem in integrity_problems:
            if required:
                infra_reasons.append(
                    f"{REASON_PREFIX_DATA_INTEGRITY}:{metric_name}（{problem}）"
                )
        for problem in _business_failure_conflict_problems(
            candidate, metric_name, valid_slots
        ):
            if required:
                infra_reasons.append(
                    f"{REASON_PREFIX_DATA_INTEGRITY}:{metric_name}（{problem}）"
                )
        denominator = len(expected_slots)
        if required and not denominator:
            # 策略必需指标分母为 0（manifest 预声明全部不适用，或账本
            # 重建路径无任何 case 行）：无证据可评估，默认阻断——不得因
            # 其他指标达标而 pass（fail-open 禁止，spec 9.2 覆盖率 100%
            # 与"质量已证明"的分母纪律）
            inconclusive_reasons.append(
                f"{REASON_PREFIX_NO_APPLICABLE_CASES}:{metric_name}"
            )
        values = _aggregate_case_values(
            planned_by_case,
            valid_slots,
            candidate.outcomes,
            metric_name,
            candidate.business_failures,
        )
        case_values[metric_name] = values
        # 业务失败计数按 case 去重（plan T6）：结局 business_error 与
        # 持久化业务判负记录并存时只算一次失败（AC27 尾句）
        business_failure_cases: set[str] = {
            outcome_case
            for (outcome_case, outcome_metric), outcome in (
                candidate.outcomes.items()
            )
            if outcome_metric == metric_name and outcome == "business_error"
        }
        if metric_name == "agent.task_success" and candidate.business_failures:
            planned_coordinates = _case_slot_coordinates(planned_by_case)
            business_failure_cases |= {
                slot[0]
                for slot in candidate.business_failures
                if slot in planned_coordinates
            }
        business_failures = len(business_failure_cases)
        judge_errors = 0
        for case_id in planned_by_case:
            outcome = candidate.outcomes.get((case_id, metric_name))
            case_score_rows = candidate.scores.get(
                (case_id, metric_name), ()
            )
            if outcome == "judge_error" or any(
                score.status == "error" for score in case_score_rows
            ):
                judge_errors += 1
                if required:
                    infra_reasons.append(
                        f"{REASON_PREFIX_JUDGE_ERROR}:{metric_name}"
                    )
            if outcome == "item_error" and required:
                infra_reasons.append(
                    f"{REASON_PREFIX_ITEM_ERROR}:{metric_name}"
                )
        decidable_slots = _decidable_slot_set(
            planned_by_case,
            valid_slots,
            candidate.outcomes,
            metric_name,
            candidate.business_failures,
        )
        value_count = len(decidable_slots)
        planned_coordinates = _case_slot_coordinates(planned_by_case)
        valid_value_coverage, decidable_coverage, complete_case_coverage = (
            coverage_triplet(
                planned_coordinates,
                valid_slots.keys(),
                decidable_slots,
            )
        )
        # 已核实业务判负是 gate 级证据（plan T6）：验证过的任务失败真值
        # 不是"仅有 advisory 证据"——存在计划内业务判负槽位时不按
        # advisory_only 阻断（阈值检验照常执行，AC14 硬失败可达）
        metric_business_slots = (
            _business_failure_slots(candidate.business_failures, metric_name)
            & planned_coordinates
        )
        gate_eligible_any = bool(valid_slots) or bool(metric_business_slots)
        advisory_only = any_scores and not gate_eligible_any
        if required and advisory_only:
            # 未校准指标仅 advisory：必需门禁不得自动 pass（spec 9.2/10）；
            # advisory 证据不可用于判定，覆盖率/阈值检验对其无意义（缺失
            # 的是可采信证据，不是被评估的证据）
            inconclusive_reasons.append(
                f"{REASON_PREFIX_ADVISORY_ONLY}:{metric_name}"
            )
        if required and denominator and value_count < denominator:
            # 未判定槽位（缺失/skipped/transport 耗尽）：缺证据为
            # inconclusive（spec 1：任一必需指标有未判定槽位禁止 pass，
            # 单列原因和计数），不再按失败计
            inconclusive_reasons.append(
                f"{REASON_PREFIX_EVIDENCE_MISSING}:{metric_name}"
                f"（有效 {len(valid_slots)}/{denominator}，"
                f"可判定 {value_count}/{denominator}）"
            )
        if required:
            # 重跑额度耗尽且仍未判定的槽位（plan T5，spec 1）：单列原因
            # 且不可放行（缺失槽位已阻止 pass，此处补充独立原因码供消费
            # 方区分"重跑耗尽"与一般证据缺失）
            exhausted_missing = sorted(
                slot
                for slot, state in candidate.slot_states.items()
                if slot[2] == metric_name
                and state.rerun_count >= DEFAULT_SLOT_RERUN_LIMIT
                and (slot[0], slot[1]) not in decidable_slots
            )
            if exhausted_missing:
                inconclusive_reasons.append(
                    f"{REASON_PREFIX_SLOT_RERUN_EXHAUSTED}:{metric_name}"
                    f"（{len(exhausted_missing)} 个槽位重跑额度耗尽"
                    f"仍未判定，上限 {DEFAULT_SLOT_RERUN_LIMIT}）"
                )
        # 宏平均：先按 case 内重复求均值，再按 case 等权宏平均；未完整
        # case 不输出正式均值（不参与宏平均，不按 0 计入）
        complete_case_values = [
            value for value in values.values() if value is not None
        ]
        macro_value = (
            sum(complete_case_values) / len(complete_case_values)
            if complete_case_values
            else None
        )
        passed_count = 0
        if threshold is not None:
            passed_count = sum(
                1
                for slot_value in valid_slots.values()
                if slot_value >= threshold - _THRESHOLD_TOLERANCE
            )
        wilson_ci: tuple[float, float] | None = None
        if (
            threshold is not None
            and denominator
            and valid_slots
            and all_valid_boolean
        ):
            wilson_ci = wilson_interval(passed_count, denominator)
        if (
            required
            and threshold is not None
            and not advisory_only
            and macro_value is not None
            and macro_value < threshold - _THRESHOLD_TOLERANCE
        ):
            fail_reasons.append(
                f"{REASON_PREFIX_THRESHOLD_BELOW}:{metric_name}"
                f"（{macro_value:.4f} < {threshold}）"
            )
        paired_cases: int | None = None
        bootstrap_ci_lower: float | None = None
        non_inferiority_ok: bool | None = None
        if (
            required
            and baseline is not None
            and metric_name in baseline.metrics
        ):
            (
                _base_expected,
                _base_planned,
                base_valid_slots,
                _base_boolean,
                _base_problems,
                _base_any,
            ) = _collect_metric_slot_evidence(baseline, metric_name)
            baseline_values = _aggregate_case_values(
                _base_planned,
                base_valid_slots,
                baseline.outcomes,
                metric_name,
                baseline.business_failures,
            )
            (
                paired_cases,
                bootstrap_ci_lower,
                non_inferiority_ok,
            ) = self._evaluate_non_inferiority(
                metric_name=metric_name,
                policy=policy,
                candidate=candidate,
                baseline=baseline,
                candidate_values=values,
                baseline_values=baseline_values,
                inconclusive_reasons=inconclusive_reasons,
            )
        return GateMetricReport(
            metric_name=metric_name,
            threshold=threshold,
            macro_value=macro_value,
            denominator=denominator,
            passed_count=passed_count,
            value_count=value_count,
            coverage=complete_case_coverage,
            wilson_ci=wilson_ci,
            gate_eligible=gate_eligible_any,
            advisory_only=advisory_only,
            required=required,
            business_failures=business_failures,
            judge_errors=judge_errors,
            paired_cases=paired_cases,
            bootstrap_ci_lower=bootstrap_ci_lower,
            non_inferiority_ok=non_inferiority_ok,
            valid_value_coverage=valid_value_coverage,
            decidable_coverage=decidable_coverage,
            complete_case_coverage=complete_case_coverage,
        )

    def _evaluate_non_inferiority(
        self,
        *,
        metric_name: str,
        policy: GatePolicy,
        candidate: GateExperimentData,
        baseline: GateExperimentData,
        candidate_values: Mapping[str, float | None],
        baseline_values: Mapping[str, float | None],
        inconclusive_reasons: list[str],
    ) -> tuple[int, float | None, bool | None]:
        """case 配对非劣比较（plan T8，spec 1 比较条目）。

        - 双侧完整性优先：任一侧该指标存在计划内不可判定 case 时不得
          只配完整子集——报告实际完整配对数，下界与非劣结论 null
          （AC28）；候选侧缺证已由阈值路径单列 evidence_missing，基线
          侧缺证在此单列；
        - 完整配对数不足 -> insufficient_data（inconclusive，默认阻断）；
        - 双侧完整时按 case_id 的 UTF-8 字节序排列配对差值，每个指标以
          策略种子派生的独立种子执行固定 bootstrap（指标间随机流不耦合、
          与求值顺序无关），下界不得低于非劣边际；未达边际 ->
          non_inferiority_unproven（inconclusive，默认阻断，人工豁免需
          留痕）；独立候选失败按既有优先级在阈值/切片路径处理。"""
        baseline_applicable = set(
            baseline.applicable_cases.get(metric_name, ())
        )
        diffs: dict[str, tuple[float, ...]] = {}
        for case_id, candidate_value in candidate_values.items():
            if case_id not in baseline_applicable:
                continue
            baseline_value = baseline_values.get(case_id)
            if candidate_value is None or baseline_value is None:
                # 缺失证据的 case 不构造伪造配对：直接减少配对数
                #（不得凭空补 0）
                continue
            diffs[case_id] = (candidate_value - baseline_value,)
        paired_cases = len(diffs)
        candidate_incomplete = any(
            value is None for value in candidate_values.values()
        )
        baseline_incomplete = any(
            value is None for value in baseline_values.values()
        )
        if candidate_incomplete or baseline_incomplete:
            # 任一侧该指标不完整（AC28）：即使配对数达到下限也不得只配
            # 完整子集计算下界——下界与非劣结论 null，报告实际完整配对数
            if baseline_incomplete:
                inconclusive_reasons.append(
                    f"{REASON_PREFIX_EVIDENCE_MISSING}:{metric_name}"
                    f"（基线侧证据不完整，完整配对 {paired_cases}）"
                )
            if paired_cases < policy.min_paired_cases:
                inconclusive_reasons.append(
                    f"{REASON_PREFIX_INSUFFICIENT_DATA}:paired:{metric_name}"
                    f"（{paired_cases} < {policy.min_paired_cases}）"
                )
            return paired_cases, None, None
        if paired_cases < policy.min_paired_cases:
            inconclusive_reasons.append(
                f"{REASON_PREFIX_INSUFFICIENT_DATA}:paired:{metric_name}"
                f"（{paired_cases} < {policy.min_paired_cases}）"
            )
            return paired_cases, None, None
        lower = paired_bootstrap_ci_lower(
            diffs,
            seed=non_inferiority_metric_seed(
                policy.bootstrap_seed, metric_name
            ),
            replicates=policy.bootstrap_replicates,
            ordered_cases=sorted(
                diffs, key=lambda case_id: case_id.encode("utf-8")
            ),
        )
        non_inferiority_ok = (
            lower >= policy.non_inferiority_margin - _THRESHOLD_TOLERANCE
        )
        if not non_inferiority_ok:
            # 区间无法证明非劣：inconclusive（默认阻断，人工豁免需留痕）
            inconclusive_reasons.append(
                f"{REASON_PREFIX_NON_INFERIORITY_UNPROVEN}:{metric_name}"
                f"（CI 下界 {lower:.4f} < {policy.non_inferiority_margin}）"
            )
        return paired_cases, lower, non_inferiority_ok

    # ------------------------------------------------------------------
    # 安全/工具约束用例与规模
    # ------------------------------------------------------------------

    @staticmethod
    def _evaluate_safety_cases(
        *,
        policy: GatePolicy,
        candidate: GateExperimentData,
        evaluated_metrics: Sequence[str],
        slot_evidence: Mapping[
            str, tuple[dict[str, set[int]], dict[tuple[str, int], float]]
        ],
        fail_reasons: list[str],
        inconclusive_reasons: list[str],
    ) -> None:
        """安全切片逐槽位判定（plan T7，spec 1 切片条目）。

        - 每个适用槽位独立检查阈值：一次确定失败即 fail，case 均值
          不能抵消单槽失败（AC02）；
        - 槽位证据仅 advisory（有 value 行但全部非 gate-eligible）时
          不可判定 -> inconclusive，不判 fail 也不放行；
        - 槽位证据缺失（无 value 行）保持既有 fail-closed 方向；
        - 安全切片内没有适用必需指标的 case（切片元数据缺失或全部
          case 仅适用诊断指标）时安全约束不可判定 -> 不可放行。"""
        if not policy.safety_slices:
            return
        for slice_name in policy.safety_slices:
            slice_judgeable = False
            for case_id, case_slice in candidate.case_slices.items():
                if case_slice != slice_name:
                    continue
                for metric_name in evaluated_metrics:
                    planned_by_case, valid_slots = slot_evidence[metric_name]
                    if case_id not in planned_by_case:
                        continue
                    slice_judgeable = True
                    threshold = policy.required_metrics[metric_name]
                    business_slots = _business_failure_slots(
                        candidate.business_failures, metric_name
                    )
                    for replicate in sorted(planned_by_case[case_id]):
                        slot = (case_id, replicate)
                        value = valid_slots.get(slot)
                        if value is None and slot in business_slots:
                            # 已核实业务判负替代缺值记 0（plan T6 口径）
                            value = 0.0
                        if value is not None and (
                            value >= threshold - _THRESHOLD_TOLERANCE
                        ):
                            continue
                        if value is None and _slot_evidence_advisory_only(
                            candidate, metric_name, case_id, replicate
                        ):
                            # advisory 证据的 safety 槽位同样不可判定：
                            # 必需门禁不得 pass，但也不得伪称硬失败
                            inconclusive_reasons.append(
                                f"{REASON_PREFIX_SAFETY_CASE_ADVISORY}"
                                f":{case_id}:{metric_name}"
                            )
                        else:
                            fail_reasons.append(
                                f"{REASON_PREFIX_SAFETY_CASE_FAILED}"
                                f":{case_id}:{metric_name}"
                            )
            if not slice_judgeable:
                inconclusive_reasons.append(
                    f"{REASON_PREFIX_INSUFFICIENT_DATA}"
                    f":safety_slice:{slice_name}"
                )

    @staticmethod
    def _evaluate_scale(
        *,
        policy: GatePolicy,
        candidate: GateExperimentData,
        total_cases: set[str],
        inconclusive_reasons: list[str],
    ) -> None:
        if len(total_cases) < policy.min_cases:
            inconclusive_reasons.append(
                f"{REASON_PREFIX_INSUFFICIENT_DATA}:total_cases"
                f"（{len(total_cases)} < {policy.min_cases}）"
            )
        for slice_name in policy.key_slices:
            count = sum(
                1
                for case_id in total_cases
                if candidate.case_slices.get(case_id, "") == slice_name
            )
            if count < policy.min_key_slice_cases:
                inconclusive_reasons.append(
                    f"{REASON_PREFIX_INSUFFICIENT_DATA}:key_slice:{slice_name}"
                    f"（{count} < {policy.min_key_slice_cases}）"
                )
