# app.domain.evaluation.gate_contract
"""评估实验契约模型 GateManifestV2（spec 1 / Data Model 第 1 条，plan T1）。

领域层纯计算：manifest v2 结构、冻结前逐条校验、item 映射一一对应
构建、UTF-8 规范 JSON 摘要（SHA-256）、manifest_json 契约版本判定与
v2 回解析（legacy 标记）。不依赖 application/infrastructure。
"""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace


class ContractError(ValueError):
    """契约校验失败（冻结、映射、摘要）。禁止静默去重或放行。"""


# manifest 契约版本词表：v1 = 旧版仅 case_ids 结构（legacy，仅供查看，
# 门禁按证据不足处理）；v2 = 完整契约（cases 带 slice/适用指标/重复编号、
# item 映射、策略摘要与快照）。
MANIFEST_CONTRACT_VERSION_V1: str = "1"
MANIFEST_CONTRACT_VERSION_V2: str = "2"

# 槽位重跑上限默认值（plan T5，spec 1：冲突槽位授权重跑计入策略声明的
# 上限，初值 2 次；超限单列原因且不可放行）。授权入口（evaluation_service）
# 与门禁装配（evaluation_gate）共用本常量，禁止两份手工拷贝；策略显式
# 声明时由调用方以构造参数覆盖默认值。
DEFAULT_SLOT_RERUN_LIMIT: int = 2


@dataclass(frozen=True)
class GateCase:
    """manifest v2 中的单个 case 规格。

    replicate_numbers 为冻结后的实际重复编号列表；冻结前允许为 None
    表示继承 manifest 顶层的重复计划。
    """

    id: str
    slice: str = ""
    applicable_metrics: tuple[str, ...] = ()
    replicate_numbers: tuple[int, ...] | None = None


@dataclass(frozen=True)
class GateManifestV2:
    """实验冻结契约 v2。

    schema_version 固定 "2"；item_mapping 为 item_id -> (case_id, replicate)
    的一一对应映射；policy_digest_ref 为策略摘要引用；digest 为本契约的
    规范 JSON SHA-256 摘要，该字段自身不参与摘要计算。
    """

    schema_version: str = "2"
    cases: tuple[GateCase, ...] = ()
    item_mapping: Mapping[str, tuple[str, int]] | None = None
    policy_digest_ref: str | None = None
    known_metrics: frozenset[str] = frozenset()
    digest: str | None = None

    @classmethod
    def freeze(
        cls,
        cases: Iterable[GateCase],
        replicates: Iterable[int],
        known_metrics: Iterable[str] | None = None,
        policy_digest_ref: str | None = None,
    ) -> "GateManifestV2":
        """冻结契约：逐条校验并解析顶层重复计划，禁止静默去重。

        known_metrics 为 None 时不校验指标来源；提供时 case 适用列表中的
        每个指标都必须属于 known_metrics。
        """
        top_replicates = tuple(replicates)
        if not top_replicates:
            raise ContractError(f"empty replicate numbers: {top_replicates!r}")
        if len(set(top_replicates)) != len(top_replicates):
            raise ContractError(f"duplicate replicate number in {top_replicates!r}")
        known = frozenset(known_metrics) if known_metrics is not None else None

        seen_case_ids: set[str] = set()
        resolved_cases: list[GateCase] = []
        for entry in cases:
            if entry.id in seen_case_ids:
                raise ContractError(f"duplicate case_id: {entry.id!r}")
            seen_case_ids.add(entry.id)

            numbers = (
                entry.replicate_numbers
                if entry.replicate_numbers is not None
                else top_replicates
            )
            if not numbers:
                raise ContractError(
                    f"empty replicate numbers for case {entry.id!r}"
                )
            if len(set(numbers)) != len(numbers):
                raise ContractError(
                    f"duplicate replicate number for case {entry.id!r}: {numbers!r}"
                )

            seen_metrics: set[str] = set()
            for metric in entry.applicable_metrics:
                if metric in seen_metrics:
                    raise ContractError(
                        f"duplicate metric {metric!r} for case {entry.id!r}"
                    )
                seen_metrics.add(metric)
                if known is not None and metric not in known:
                    raise ContractError(
                        f"undefined metric {metric!r} for case {entry.id!r}"
                    )

            resolved_cases.append(replace(entry, replicate_numbers=numbers))

        return cls(
            cases=tuple(resolved_cases),
            policy_digest_ref=policy_digest_ref,
            known_metrics=known if known is not None else frozenset(),
        )

    def expected_slots(self) -> set[tuple[str, int, str]]:
        """预声明槽位集合：case × replicate × 适用 metric 的唯一展开。"""
        return {
            (case_entry.id, replicate, metric)
            for case_entry in self.cases
            for replicate in case_entry.replicate_numbers or ()
            for metric in case_entry.applicable_metrics
        }

    def build_item_mapping(
        self, items: Iterable[tuple[str, str, int]]
    ) -> dict[str, tuple[str, int]]:
        """按计划 case × replicate 展开校验 item 映射并构建一一对应。

        items 为 (item_id, case_id, replicate) 三元组；拒绝重复 item_id、
        漏映射、多对一与计划外映射。
        """
        planned = {
            (case_entry.id, replicate)
            for case_entry in self.cases
            for replicate in case_entry.replicate_numbers or ()
        }
        mapping: dict[str, tuple[str, int]] = {}
        covered: dict[tuple[str, int], str] = {}
        for item_id, case_id, replicate in items:
            if item_id in mapping:
                raise ContractError(
                    f"duplicate item_id in mapping: {item_id!r}"
                )
            target = (case_id, replicate)
            if target not in planned:
                raise ContractError(
                    f"unplanned mapping {item_id!r} -> {target!r}"
                )
            if target in covered:
                raise ContractError(
                    f"many-to-one mapping: {covered[target]!r} and {item_id!r} "
                    f"both map to {target!r}"
                )
            mapping[item_id] = target
            covered[target] = item_id
        missing = planned - set(covered)
        if missing:
            raise ContractError(f"missing mapping for planned slots: {sorted(missing)!r}")
        return mapping

    def canonical_json(self) -> str:
        """规范 JSON 文本：键排序、紧凑分隔符、UTF-8、禁非有限 float。"""
        payload = {
            "schema_version": self.schema_version,
            "cases": [
                {
                    "id": entry.id,
                    "slice": entry.slice,
                    "applicable_metrics": list(entry.applicable_metrics),
                    "replicate_numbers": list(entry.replicate_numbers or ()),
                }
                for entry in self.cases
            ],
            "item_mapping": (
                None
                if self.item_mapping is None
                else {
                    item_id: [case_id, replicate]
                    for item_id, (case_id, replicate) in self.item_mapping.items()
                }
            ),
            "policy_digest_ref": self.policy_digest_ref,
            "known_metrics": sorted(self.known_metrics),
        }
        return _canonical_json(payload)

    def canonical_digest(self) -> str:
        """契约内容的 SHA-256 hexdigest；digest 字段自身不参与计算。"""
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()

    def with_digest(self, digest: str) -> "GateManifestV2":
        """返回写入摘要字段后的新契约（digest 不参与摘要计算）。"""
        return replace(self, digest=digest)


def canonical_json(payload: object) -> str:
    """任意契约载荷的规范 JSON 文本（键排序、紧凑分隔符、UTF-8、
    禁非有限 float）；与 canonical_digest 共用同一规范形态。"""
    return _canonical_json(payload)


def manifest_contract_version(manifest_json: str) -> str:
    """判定 experiment.manifest_json 的契约版本（plan T2）。

    v2 结构以 "cases"（case 规格列表）与 "item_mapping"（持久化映射）同时
    存在为准——旧版 manifest_json 顶层的 schema_version 是数据集 schema
    版本（"1"/"2"），不能作为契约版本依据，故按结构判定。旧版（仅
    case_ids）与空串返回 "1" 标记 legacy；损坏 JSON 直接拒绝，不静默
    归入 legacy。"""
    if not manifest_json:
        return MANIFEST_CONTRACT_VERSION_V1
    try:
        payload = json.loads(manifest_json)
    except json.JSONDecodeError as exc:
        raise ContractError(f"corrupt manifest json: {exc}") from exc
    if (
        isinstance(payload, dict)
        and isinstance(payload.get("cases"), list)
        and "item_mapping" in payload
    ):
        return MANIFEST_CONTRACT_VERSION_V2
    return MANIFEST_CONTRACT_VERSION_V1


def parse_manifest_v2(manifest_json: str) -> GateManifestV2 | None:
    """将 v2 manifest_json 解析回契约对象；非 v2 结构（legacy）返回 None。

    损坏 JSON 抛 ContractError（由调用方按完整性错误处理）；摘要字段
    不在持久化文本内，解析结果 digest 恒为 None，核验时由调用方将
    存储摘要与内容重算值比对。"""
    if manifest_contract_version(manifest_json) != MANIFEST_CONTRACT_VERSION_V2:
        return None
    payload = json.loads(manifest_json)
    cases: list[GateCase] = []
    for entry in payload["cases"]:
        if not isinstance(entry, dict) or "id" not in entry:
            raise ContractError(f"invalid manifest case entry: {entry!r}")
        cases.append(
            GateCase(
                id=str(entry["id"]),
                slice=str(entry.get("slice") or ""),
                applicable_metrics=tuple(entry.get("applicable_metrics") or ()),
                replicate_numbers=tuple(entry.get("replicate_numbers") or ()),
            )
        )
    raw_mapping = payload.get("item_mapping")
    if not isinstance(raw_mapping, dict):
        raise ContractError(
            f"invalid manifest item_mapping: {raw_mapping!r}"
        )
    item_mapping: dict[str, tuple[str, int]] = {}
    for item_id, target in raw_mapping.items():
        if (
            not isinstance(target, (list, tuple))
            or len(target) != 2
            or not isinstance(target[0], str)
            or isinstance(target[1], bool)
            or not isinstance(target[1], int)
        ):
            raise ContractError(
                f"invalid manifest item mapping entry: {item_id!r} -> {target!r}"
            )
        item_mapping[str(item_id)] = (target[0], target[1])
    return GateManifestV2(
        schema_version=MANIFEST_CONTRACT_VERSION_V2,
        cases=tuple(cases),
        item_mapping=item_mapping,
        policy_digest_ref=payload.get("policy_digest_ref"),
        known_metrics=frozenset(payload.get("known_metrics") or ()),
    )


def _canonical_json(payload: object) -> str:
    """UTF-8 规范 JSON：sort_keys、紧凑分隔符、非有限 float 拒绝。"""
    _reject_non_finite(payload)
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _reject_non_finite(payload: object) -> None:
    """递归校验 payload 中所有 float 均有限，否则拒绝摘要。"""
    if isinstance(payload, float):
        if not math.isfinite(payload):
            raise ContractError(f"non-finite float in contract payload: {payload!r}")
    elif isinstance(payload, Mapping):
        for key, value in payload.items():
            _reject_non_finite(key)
            _reject_non_finite(value)
    elif isinstance(payload, (list, tuple)):
        for value in payload:
            _reject_non_finite(value)


def canonical_digest(payload: object) -> str:
    """任意契约载荷的规范 JSON SHA-256 hexdigest（plan T5 槽位判等复用）。"""
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def coverage_triplet(
    expected_slots: Iterable[tuple[str, int]],
    valid_slots: Iterable[tuple[str, int]],
    decidable_slots: Iterable[tuple[str, int]],
) -> tuple[float | None, float | None, float | None]:
    """单指标三类覆盖（spec 1，plan T3 S3 下沉的领域纯函数）。

    槽位坐标为 (case_id, replicate) 对（调用方按指标切片后传入）：

    - 有效值覆盖 = 有效原始评分槽位 / 预期槽位；
    - 可判定覆盖 = 有效评分或业务判负的槽位 / 预期槽位；
    - 完整用例覆盖 = 全部计划重复均可判定的 case 数 / 预期 case 数。

    三类覆盖分母为零时均返回 None（不伪造 0 或 1）；有效/可判定集合中
    计划外槽位不计入（不得膨胀分子）。"""
    expected = set(expected_slots)
    valid = set(valid_slots) & expected
    decidable = set(decidable_slots) & expected

    slot_denominator = len(expected)
    valid_coverage = (
        len(valid) / slot_denominator if slot_denominator else None
    )
    decidable_coverage = (
        len(decidable) / slot_denominator if slot_denominator else None
    )

    planned_replicates: dict[str, set[int]] = {}
    for case_id, replicate in expected:
        planned_replicates.setdefault(case_id, set()).add(replicate)
    decidable_replicates: dict[str, set[int]] = {}
    for case_id, replicate in decidable:
        decidable_replicates.setdefault(case_id, set()).add(replicate)
    case_denominator = len(planned_replicates)
    complete_cases = (
        sum(
            1
            for case_id, replicates in planned_replicates.items()
            if replicates <= decidable_replicates.get(case_id, set())
        )
        if case_denominator
        else 0
    )
    complete_coverage = (
        complete_cases / case_denominator if case_denominator else None
    )
    return valid_coverage, decidable_coverage, complete_coverage


def slot_content_digest(result: Mapping[str, object]) -> str:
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
    return canonical_digest(payload)
