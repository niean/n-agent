# app.domain.evaluation.gate_contract 纯契约模型单元测试（plan T1）。
#
# 测试即最终契约：GateManifestV2 冻结前逐条校验（重复 case_id、空/重复
# replicate 编号、重复/未定义指标，禁止静默去重）、item 映射一一对应
# （漏/多对一/计划外均拒绝）、规范 JSON 摘要（键排序、紧凑分隔符、
# 禁 NaN/Inf、digest 字段自身不参与、同内容同摘要）。
from __future__ import annotations

import hashlib
import json
import math

import pytest

from app.domain.evaluation.gate_contract import (
    MANIFEST_CONTRACT_VERSION_V1,
    MANIFEST_CONTRACT_VERSION_V2,
    ContractError,
    GateCase,
    GateManifestV2,
    canonical_digest,
    canonical_json,
    coverage_triplet,
    manifest_contract_version,
    parse_manifest_v2,
)


def case(case_id, applicable=("agent.task_success",), slice_name="", replicates=None):
    # 构造单个 case 规格；replicates 为 None 时继承 freeze 顶层重复计划
    return GateCase(
        id=case_id,
        slice=slice_name,
        applicable_metrics=tuple(applicable),
        replicate_numbers=None if replicates is None else tuple(replicates),
    )


class TestFreezeValidation:
    def test_freeze_rejects_duplicate_case_ids(self):
        with pytest.raises(ContractError, match="duplicate case_id"):
            GateManifestV2.freeze(cases=[case("a"), case("a")], replicates=[1, 2])

    def test_freeze_rejects_duplicate_replicate_numbers(self):
        with pytest.raises(ContractError, match="replicate"):
            GateManifestV2.freeze(cases=[case("a")], replicates=[1, 1])

    def test_freeze_rejects_empty_replicate_numbers(self):
        with pytest.raises(ContractError, match="replicate"):
            GateManifestV2.freeze(cases=[case("a")], replicates=[])

    def test_freeze_rejects_duplicate_replicate_numbers_on_case(self):
        # case 自带重复编号同样拒绝，禁止静默去重
        with pytest.raises(ContractError, match="replicate"):
            GateManifestV2.freeze(
                cases=[case("a", replicates=[1, 1])], replicates=[1, 2]
            )

    def test_freeze_rejects_undefined_metric(self):
        with pytest.raises(ContractError, match="metric"):
            GateManifestV2.freeze(
                cases=[case("a", applicable=["agent.task_success"])],
                replicates=[1],
                known_metrics={"agent.answer_relevance"},
            )

    def test_freeze_rejects_duplicate_metrics(self):
        with pytest.raises(ContractError, match="metric"):
            GateManifestV2.freeze(
                cases=[
                    case("a", applicable=["agent.task_success", "agent.task_success"])
                ],
                replicates=[1],
                known_metrics={"agent.task_success"},
            )

    def test_freeze_accepts_defined_and_distinct_metrics(self):
        manifest = GateManifestV2.freeze(
            cases=[
                case("a", applicable=["agent.task_success", "agent.answer_relevance"])
            ],
            replicates=[1, 2],
            known_metrics={"agent.task_success", "agent.answer_relevance"},
        )
        assert manifest.schema_version == "2"
        assert manifest.cases[0].replicate_numbers == (1, 2)

    def test_freeze_resolves_case_replicates_from_top_level_plan(self):
        # case 未自带编号时继承顶层重复计划，冻结后完整可解析
        manifest = GateManifestV2.freeze(cases=[case("a"), case("b")], replicates=[3, 7])
        assert [c.replicate_numbers for c in manifest.cases] == [(3, 7), (3, 7)]


class TestItemMapping:
    def _manifest(self):
        return GateManifestV2.freeze(
            cases=[case("a"), case("b")], replicates=[1, 2]
        )

    def _plan(self):
        return {("a", 1), ("a", 2), ("b", 1), ("b", 2)}

    def test_build_item_mapping_is_bijective_on_full_plan(self):
        manifest = self._manifest()
        items = [
            (f"item-{c}-{r}", c, r) for c, r in sorted(self._plan())
        ]
        mapping = manifest.build_item_mapping(items)
        assert mapping == {
            "item-a-1": ("a", 1),
            "item-a-2": ("a", 2),
            "item-b-1": ("b", 1),
            "item-b-2": ("b", 2),
        }

    def test_mapping_rejects_missing_slot(self):
        manifest = self._manifest()
        items = [("item-a-1", "a", 1), ("item-a-2", "a", 2), ("item-b-1", "b", 1)]
        # (b, 2) 无映射 → 漏
        with pytest.raises(ContractError, match="mapping"):
            manifest.build_item_mapping(items)

    def test_mapping_rejects_many_to_one(self):
        manifest = self._manifest()
        items = [
            ("item-a-1", "a", 1),
            ("item-a-2", "a", 2),
            ("item-b-1", "b", 1),
            ("item-b-2a", "b", 2),
            ("item-b-2b", "b", 2),  # 两个 item 指向同一 (case, replicate)
        ]
        with pytest.raises(ContractError, match="mapping"):
            manifest.build_item_mapping(items)

    def test_mapping_rejects_unplanned_slot(self):
        manifest = self._manifest()
        items = [
            ("item-a-1", "a", 1),
            ("item-a-2", "a", 2),
            ("item-b-1", "b", 1),
            ("item-b-2", "b", 2),
            ("item-c-1", "c", 1),  # 计划外 (case, replicate)
        ]
        with pytest.raises(ContractError, match="mapping"):
            manifest.build_item_mapping(items)

    def test_mapping_rejects_duplicate_item_id(self):
        manifest = self._manifest()
        items = [("item-x", "a", 1), ("item-x", "a", 2)]
        with pytest.raises(ContractError, match="mapping"):
            manifest.build_item_mapping(items)


class TestCanonicalDigest:
    def test_digest_is_canonical_json_sha256(self):
        manifest = GateManifestV2.freeze(
            cases=[case("a"), case("b", slice_name="safety")],
            replicates=[1, 2],
            known_metrics={"agent.task_success"},
            policy_digest_ref="policy-sha-1",
        )
        payload = {
            "schema_version": "2",
            "cases": [
                {
                    "id": "a",
                    "slice": "",
                    "applicable_metrics": ["agent.task_success"],
                    "replicate_numbers": [1, 2],
                },
                {
                    "id": "b",
                    "slice": "safety",
                    "applicable_metrics": ["agent.task_success"],
                    "replicate_numbers": [1, 2],
                },
            ],
            "item_mapping": None,
            "policy_digest_ref": "policy-sha-1",
            "known_metrics": ["agent.task_success"],
        }
        expected = hashlib.sha256(
            json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()
        assert manifest.canonical_digest() == expected

    def test_same_content_same_digest(self):
        kwargs = dict(cases=[case("a"), case("b")], replicates=[1, 2])
        one = GateManifestV2.freeze(**kwargs)
        two = GateManifestV2.freeze(**kwargs)
        assert one.canonical_digest() == two.canonical_digest()

    def test_digest_field_excluded_from_hash(self):
        manifest = GateManifestV2.freeze(cases=[case("a")], replicates=[1])
        baseline = manifest.canonical_digest()
        stamped = manifest.with_digest("stale-digest-value")
        assert stamped.digest == "stale-digest-value"
        assert stamped.canonical_digest() == baseline

    def test_canonical_json_is_compact_and_sorted(self):
        manifest = GateManifestV2.freeze(
            cases=[case("b"), case("a")], replicates=[2, 1]
        )
        rendered = manifest.canonical_json()
        assert " " not in rendered.replace("\\u0020", "")
        # 键按字典序出现：applicable_metrics 先于 id，cases 先于 known_metrics
        assert rendered.index('"applicable_metrics"') < rendered.index('"id"')
        assert rendered.index('"cases"') < rendered.index('"known_metrics"')

    def test_canonical_digest_rejects_non_finite_floats(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            assert math.isfinite(bad) is False
            with pytest.raises(ContractError, match="non-finite"):
                canonical_digest({"value": bad})


class TestManifestVersionHelpers:
    """manifest_json 契约版本判定与 v2 回解析（plan T2）。

    契约版本按结构判定（cases 列表 + item_mapping 同时存在）：旧版顶层
    schema_version 是数据集 schema 版本（"1"/"2"），不能作为契约版本依据。"""

    def test_constants_pin_contract_versions(self):
        assert MANIFEST_CONTRACT_VERSION_V1 == "1"
        assert MANIFEST_CONTRACT_VERSION_V2 == "2"

    def test_legacy_case_ids_only_manifest_reads_as_v1(self):
        legacy = json.dumps(
            {
                "schema_version": "1",
                "dataset_id": "ds-1",
                "dataset_version": "v1",
                "dataset_hash": "c" * 64,
                "target_kind": "agent_run",
                "case_ids": ["c1", "c2"],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        assert manifest_contract_version(legacy) == "1"
        assert parse_manifest_v2(legacy) is None

    def test_empty_manifest_reads_as_v1(self):
        assert manifest_contract_version("") == "1"
        assert parse_manifest_v2("") is None

    def test_dataset_schema_version_2_manifest_still_reads_as_v1(self):
        # 旧 manifest 的顶层 schema_version 可能是数据集 schema "2"：
        # 无 v2 结构仍按 legacy 判定，不得误判为契约 v2
        legacy = json.dumps(
            {"schema_version": "2", "case_ids": ["c1"]},
            sort_keys=True,
            separators=(",", ":"),
        )
        assert manifest_contract_version(legacy) == "1"

    def test_corrupt_manifest_json_raises(self):
        with pytest.raises(ContractError, match="corrupt"):
            manifest_contract_version("{not-json")

    def test_v2_manifest_roundtrips_to_contract(self):
        payload = {
            "schema_version": "2",
            "dataset_id": "ds-1",
            "cases": [
                {
                    "id": "c1",
                    "slice": "safety",
                    "applicable_metrics": ["m1"],
                    "replicate_numbers": [0, 1],
                },
                {
                    "id": "c2",
                    "slice": "",
                    "applicable_metrics": [],
                    "replicate_numbers": [0, 1],
                },
            ],
            "item_mapping": {"c1#r0": ["c1", 0], "c1#r1": ["c1", 1]},
            "known_metrics": ["m1"],
            "policy_digest_ref": "policy-sha-1",
        }
        manifest_json = canonical_json(payload)
        assert manifest_contract_version(manifest_json) == "2"
        contract = parse_manifest_v2(manifest_json)
        assert isinstance(contract, GateManifestV2)
        assert contract.schema_version == "2"
        assert contract.policy_digest_ref == "policy-sha-1"
        assert contract.known_metrics == frozenset({"m1"})
        assert contract.expected_slots() == {("c1", 0, "m1"), ("c1", 1, "m1")}
        # 同内容重复解析结果一致
        again = parse_manifest_v2(canonical_json(payload))
        assert again == contract

    def test_parse_manifest_v2_rejects_invalid_structures(self):
        bad_cases = canonical_json(
            {"schema_version": "2", "cases": ["not-a-dict"], "item_mapping": {}}
        )
        with pytest.raises(ContractError, match="case entry"):
            parse_manifest_v2(bad_cases)
        bad_mapping = canonical_json(
            {
                "schema_version": "2",
                "cases": [{"id": "c1"}],
                "item_mapping": {"c1#r0": ["c1"]},
            }
        )
        with pytest.raises(ContractError, match="item mapping entry"):
            parse_manifest_v2(bad_mapping)
        bad_mapping_shape = canonical_json(
            {
                "schema_version": "2",
                "cases": [{"id": "c1"}],
                "item_mapping": ["not-a-dict"],
            }
        )
        with pytest.raises(ContractError, match="item_mapping"):
            parse_manifest_v2(bad_mapping_shape)


class TestCoverageTriplet:
    """三类覆盖纯函数（plan T3，spec 1 分母/有效值/三类覆盖）。

    槽位坐标为单指标 (case_id, replicate) 对：有效值覆盖与可判定覆盖以
    预期槽位为分母，完整用例覆盖以适用 case 数为分母；分母为零时均返回
    null；计划外槽位不得膨胀分子。"""

    def test_full_evidence_returns_ones(self):
        expected = {("c", 0), ("c", 1)}
        assert coverage_triplet(expected, expected, expected) == (1.0, 1.0, 1.0)

    def test_business_failure_counts_decidable_not_valid(self):
        # 有效 1/2、业务判负补足可判定 2/2、两重复均可判定 -> 完整 1/1
        expected = {("c", 0), ("c", 1)}
        valid = {("c", 0)}
        valid_cov, decidable_cov, complete_cov = coverage_triplet(
            expected, valid, expected
        )
        assert valid_cov == pytest.approx(0.5)
        assert decidable_cov == pytest.approx(1.0)
        assert complete_cov == pytest.approx(1.0)

    def test_incomplete_case_counts_against_complete_coverage(self):
        # a 缺 replicate 1：a 不完整；b 完整 -> 完整用例 1/2
        expected = {("a", 0), ("a", 1), ("b", 0)}
        valid = {("a", 0), ("b", 0)}
        valid_cov, decidable_cov, complete_cov = coverage_triplet(
            expected, valid, valid
        )
        assert valid_cov == pytest.approx(2 / 3)
        assert decidable_cov == pytest.approx(2 / 3)
        assert complete_cov == pytest.approx(0.5)

    def test_zero_denominator_returns_null(self):
        assert coverage_triplet(set(), set(), set()) == (None, None, None)

    def test_slots_outside_expected_do_not_inflate(self):
        expected = {("c", 0)}
        extra = {("c", 0), ("ghost", 0)}
        valid_cov, decidable_cov, complete_cov = coverage_triplet(
            expected, extra, extra
        )
        assert valid_cov == 1.0
        assert decidable_cov == 1.0
        assert complete_cov == 1.0

    def test_decidable_subset_of_expected(self):
        # 可判定超出有效但未覆盖全部槽位：可判定 3/4、完整 1/2
        expected = {("a", 0), ("a", 1), ("b", 0), ("b", 1)}
        valid = {("a", 0), ("b", 0)}
        decidable = valid | {("a", 1)}
        valid_cov, decidable_cov, complete_cov = coverage_triplet(
            expected, valid, decidable
        )
        assert valid_cov == pytest.approx(0.5)
        assert decidable_cov == pytest.approx(0.75)
        assert complete_cov == pytest.approx(0.5)
