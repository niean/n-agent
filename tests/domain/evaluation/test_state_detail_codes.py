# app/domain/evaluation 契约测试：detail_code 词表与快照块形状
"""T1 域契约测试：detail_code 封闭词表、快照 images/applicability 块形状。

- DETAIL_CODES（app/domain/evaluation/state.py）：结果行 detail_code 的
  封闭词表，覆盖计划决策 1 全集（22 码）；detail_code 不进 EvaluationValue
  （既有值对象不变），仅落结果行。
- EvidenceSnapshot（app/domain/evaluation/models.py）：content 内可选
  images / applicability 块仅做形状校验（不引入新聚合）；旧快照缺块
  完全兼容；快照图片条目只允许受控引用 eimage:{copy_id}，拒绝 URL /
  base64 直址；applicability 状态与 detail 原因均按封闭词表校验。
"""
from __future__ import annotations

import dataclasses

import pytest

from app.domain.evaluation.state import SkipReason


def _models():
    # 延迟导入：目标行为缺失时按测试逐个失败（模块仍可收集，RED 可判定）
    from app.domain.evaluation import models

    return models


def _detail_codes():
    from app.domain.evaluation.state import DETAIL_CODES

    return DETAIL_CODES


# 计划决策 1 的 detail_code 全集（封闭、22 码，不预留扩展）
EXPECTED_DETAIL_CODES: set[str] = {
    "capability_disabled",
    "policy_denied",
    "vision_unavailable",
    "image_missing",
    "image_invalid",
    "image_scope_mismatch",
    "image_digest_mismatch",
    "image_limit_exceeded",
    "image_expired",
    "price_unknown",
    "budget_insufficient",
    "run_context_invalid",
    "constraint_unparsed",
    "retrieval_failed",
    "retrieval_empty",
    "retrieval_lost",
    "intent_unknown",
    "scenario_evidence_missing",
    "manifest_unknown",
    "artifact_unreadable",
    "ownership_unknown",
    "revision_unknown",
}


def _image_entry(**overrides) -> dict:
    """快照 images 块的合法条目（version/media_type/ordinal/digest/ref）。"""
    entry = {
        "version": 1,
        "media_type": "image/png",
        "ordinal": 0,
        "digest": "a" * 64,
        "ref": "eimage:" + "b" * 32,
    }
    entry.update(overrides)
    return entry


class TestDetailCodeVocabulary:
    def test_detail_codes_is_closed_frozenset_covering_full_set(self) -> None:
        detail_codes = _detail_codes()
        assert isinstance(detail_codes, frozenset)
        assert detail_codes == frozenset(EXPECTED_DETAIL_CODES)

    def test_evaluation_value_unchanged_no_detail_code_field(self) -> None:
        models = _models()
        # detail_code 不进 EvaluationValue，仅落结果行
        assert "detail_code" not in {
            field.name for field in dataclasses.fields(models.EvaluationValue)
        }
        # 既有构造行为不变：value 携带标量、skipped 携带 SkipReason
        value = models.EvaluationValue(0.9, "value")
        assert value.typed_value == 0.9
        skipped = models.EvaluationValue(
            None, "skipped", skip_reason=SkipReason.evidence_missing
        )
        assert skipped.skip_reason is SkipReason.evidence_missing


class TestSnapshotImagesBlockShape:
    def test_valid_images_block_accepted(self) -> None:
        models = _models()
        snapshot = models.EvidenceSnapshot(
            content={
                "images": [
                    _image_entry(ordinal=0),
                    _image_entry(
                        ordinal=1,
                        media_type="image/jpeg",
                        ref="eimage:" + "c" * 32,
                    ),
                ],
            },
            redaction_version="v1",
        )
        assert snapshot.content["images"][1]["ordinal"] == 1

    def test_snapshot_without_blocks_still_valid(self) -> None:
        # 旧快照缺块完全兼容
        models = _models()
        snapshot = models.EvidenceSnapshot(content={"a": 1}, redaction_version="v1")
        assert snapshot.content_sha256

    def test_images_block_must_be_sequence_of_mappings(self) -> None:
        models = _models()
        for bad in (
            "not-a-list",
            {"ordinal": 0},
            [_image_entry(), "not-a-mapping"],
        ):
            with pytest.raises(models.EvaluationValidationError):
                models.EvidenceSnapshot(
                    content={"images": bad}, redaction_version="v1"
                )

    @pytest.mark.parametrize(
        "overrides",
        [
            {"version": 0},  # 版本必须是正整数
            {"version": True},
            {"version": "1"},
            {"version": None},
            {"media_type": "text/plain"},  # 模态必须是 image/*
            {"media_type": ""},
            {"media_type": None},
            {"ordinal": -1},  # 位置必须是非负整数
            {"ordinal": True},
            {"ordinal": "0"},
            {"digest": "z" * 64},  # 摘要必须是 64 位小写 hex
            {"digest": "a" * 63},
            {"digest": None},
            {"ref": "https://example.com/a.png"},  # 直址 URL 拒绝
            {"ref": "data:image/png;base64,AAAA"},  # data URL 拒绝
            {"ref": "AAAAbase64blob"},  # 裸 base64 拒绝
            {"ref": "eimage:"},  # 空 copy_id 拒绝
            {"ref": None},
            {"url": "https://example.com/a.png"},  # 禁止直址键
            {"base64": "AAAA"},
        ],
    )
    def test_invalid_image_entry_rejected(self, overrides: dict) -> None:
        models = _models()
        with pytest.raises(models.EvaluationValidationError):
            models.EvidenceSnapshot(
                content={"images": [_image_entry(**overrides)]},
                redaction_version="v1",
            )

    def test_image_entry_missing_required_field_rejected(self) -> None:
        models = _models()
        entry = _image_entry()
        for key in ("version", "media_type", "ordinal", "digest", "ref"):
            broken = {k: v for k, v in entry.items() if k != key}
            with pytest.raises(models.EvaluationValidationError):
                models.EvidenceSnapshot(
                    content={"images": [broken]}, redaction_version="v1"
                )

    def test_duplicate_ordinals_rejected(self) -> None:
        models = _models()
        with pytest.raises(models.EvaluationValidationError):
            models.EvidenceSnapshot(
                content={
                    "images": [_image_entry(ordinal=0), _image_entry(ordinal=0)]
                },
                redaction_version="v1",
            )

    def test_extra_entry_keys_allowed(self) -> None:
        # 形状校验不拒绝额外键（采集端可携带 size 等元数据）
        models = _models()
        snapshot = models.EvidenceSnapshot(
            content={"images": [_image_entry(size=1234)]},
            redaction_version="v1",
        )
        assert snapshot.content["images"][0]["size"] == 1234


class TestSnapshotApplicabilityBlockShape:
    def test_applicability_values_constants(self) -> None:
        models = _models()
        assert models.APPLICABILITY_VALUES == (
            "applicable",
            "not_applicable",
            "unknown",
        )

    def test_plain_status_values_accepted(self) -> None:
        models = _models()
        snapshot = models.EvidenceSnapshot(
            content={
                "applicability": {
                    "agent.answer_relevance": "applicable",
                    "agent.task_success": "not_applicable",
                    "agent.answer_faithfulness": "unknown",
                },
            },
            redaction_version="v1",
        )
        assert snapshot.content["applicability"]["agent.task_success"] == (
            "not_applicable"
        )

    def test_nested_entry_with_detail_code_accepted(self) -> None:
        models = _models()
        snapshot = models.EvidenceSnapshot(
            content={
                "applicability": {
                    "agent.answer_faithfulness": {
                        "applicability": "unknown",
                        "detail": "retrieval_lost",
                    },
                },
            },
            redaction_version="v1",
        )
        assert snapshot.content["applicability"][
            "agent.answer_faithfulness"
        ]["detail"] == "retrieval_lost"

    def test_applicability_block_must_be_mapping(self) -> None:
        models = _models()
        for bad in ("applicable", ["applicable"], None):
            with pytest.raises(models.EvaluationValidationError):
                models.EvidenceSnapshot(
                    content={"applicability": bad}, redaction_version="v1"
                )

    def test_invalid_status_value_rejected(self) -> None:
        models = _models()
        with pytest.raises(models.EvaluationValidationError):
            models.EvidenceSnapshot(
                content={
                    "applicability": {"agent.answer_relevance": "maybe"}
                },
                redaction_version="v1",
            )

    def test_invalid_detail_code_rejected(self) -> None:
        models = _models()
        with pytest.raises(models.EvaluationValidationError):
            models.EvidenceSnapshot(
                content={
                    "applicability": {
                        "agent.answer_faithfulness": {
                            "applicability": "unknown",
                            "detail": "made_up_code",
                        }
                    }
                },
                redaction_version="v1",
            )

    def test_nested_entry_missing_status_rejected(self) -> None:
        models = _models()
        with pytest.raises(models.EvaluationValidationError):
            models.EvidenceSnapshot(
                content={
                    "applicability": {
                        "agent.answer_relevance": {"detail": "retrieval_lost"}
                    }
                },
                redaction_version="v1",
            )

    def test_empty_detail_rejected(self) -> None:
        models = _models()
        with pytest.raises(models.EvaluationValidationError):
            models.EvidenceSnapshot(
                content={
                    "applicability": {
                        "agent.answer_relevance": {
                            "applicability": "unknown",
                            "detail": "",
                        }
                    }
                },
                redaction_version="v1",
            )

    def test_all_detail_codes_usable_as_applicability_detail(self) -> None:
        # applicability detail 与 DETAIL_CODES 词表共享同一封闭全集
        models = _models()
        detail_codes = _detail_codes()
        snapshot = models.EvidenceSnapshot(
            content={
                "applicability": {
                    code: {"applicability": "unknown", "detail": code}
                    for code in sorted(detail_codes)
                }
            },
            redaction_version="v1",
        )
        assert len(snapshot.content["applicability"]) == len(
            EXPECTED_DETAIL_CODES
        )
