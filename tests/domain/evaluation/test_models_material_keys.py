# app.domain.evaluation.models 材料键与材料摘要一致性校验测试（plan T8）。
#
# 覆盖：
# - MATERIAL_KEYS 词表增加 context_policy；
# - 旧格式定义（无 context_policy）构造校验不受影响；
# - 携带 context_policy 的新格式定义：两份摘要缺失、篡改、策略显式 null、
#   缺 rubric 原文均在构造期拒绝；
# - material_digest 按原文 UTF-8 独立计算 SHA-256（单一权威公式）。
from __future__ import annotations

import pytest

from app.domain.evaluation.models import (
    ANSWER_RELEVANCE_V3_RUBRIC,
    MATERIAL_KEYS,
    RUN_CONTEXT_POLICY_VISIBLE_V1,
    EvaluatorDefinition,
    EvaluationValidationError,
    material_digest,
)


def make_definition(**overrides) -> EvaluatorDefinition:
    defaults = dict(
        definition_id="agent.answer_relevance",
        version="v-c1",
        metric_name="agent.answer_relevance",
        target_kind=("agent_run", "experiment_item"),
        method="llm_judge",
        required_fields=("request", "answer"),
        evidence_policy="snapshot",
        output_type="number",
        range_or_categories=None,
        direction="higher_is_better",
        material_hash={},
        judge_model=None,
        judge_params={"temperature": 0},
        timeout_seconds=60,
        budget=None,
        ci_admissible=False,
    )
    defaults.update(overrides)
    return EvaluatorDefinition(**defaults)


def new_format_judge_params(**overrides):
    params = {
        "temperature": 0,
        "rubric": ANSWER_RELEVANCE_V3_RUBRIC,
        "context_policy": RUN_CONTEXT_POLICY_VISIBLE_V1,
    }
    params.update(overrides)
    return params


def new_format_material_hash(**overrides):
    material = {
        "rubric": material_digest(ANSWER_RELEVANCE_V3_RUBRIC),
        "context_policy": material_digest(RUN_CONTEXT_POLICY_VISIBLE_V1),
    }
    material.update(overrides)
    return material


def test_material_keys_include_context_policy():
    assert "context_policy" in MATERIAL_KEYS


def test_legacy_rubric_only_material_hash_still_valid():
    # 旧格式：仅 rubric 摘要、无 context_policy —— 一致性不强制
    rubric = "自定义评审标准"
    definition = make_definition(
        judge_params={"temperature": 0, "rubric": rubric},
        material_hash={"rubric": material_digest(rubric)},
    )
    assert definition.material_hash["rubric"] == material_digest(rubric)


def test_legacy_empty_material_hash_still_valid():
    # 旧格式：judge_params 无 rubric、material_hash 为空 —— 不受影响
    definition = make_definition(judge_params={"temperature": 0})
    assert definition.material_hash == {}


def test_new_format_accepts_consistent_material_hash():
    material = new_format_material_hash()
    definition = make_definition(
        judge_params=new_format_judge_params(),
        material_hash=material,
    )
    assert dict(definition.material_hash) == material


def test_new_format_rejects_missing_digests():
    # 两份摘要全部缺失
    with pytest.raises(EvaluationValidationError):
        make_definition(
            judge_params=new_format_judge_params(),
            material_hash={},
        )
    # 仅缺 context_policy 摘要
    with pytest.raises(EvaluationValidationError):
        make_definition(
            judge_params=new_format_judge_params(),
            material_hash={"rubric": material_digest(ANSWER_RELEVANCE_V3_RUBRIC)},
        )


def test_new_format_rejects_tampered_digest():
    # rubric 摘要被篡改
    with pytest.raises(EvaluationValidationError):
        make_definition(
            judge_params=new_format_judge_params(),
            material_hash=new_format_material_hash(rubric="0" * 64),
        )
    # context_policy 摘要被篡改
    with pytest.raises(EvaluationValidationError):
        make_definition(
            judge_params=new_format_judge_params(),
            material_hash=new_format_material_hash(context_policy="0" * 64),
        )


def test_new_format_rejects_policy_explicit_null():
    with pytest.raises(EvaluationValidationError):
        make_definition(
            judge_params=new_format_judge_params(context_policy=None),
            material_hash=new_format_material_hash(),
        )


def test_new_format_rejects_missing_rubric_text():
    # 携带 context_policy 但缺 rubric 原文：摘要无法对原文校验
    with pytest.raises(EvaluationValidationError):
        make_definition(
            judge_params={
                "temperature": 0,
                "context_policy": RUN_CONTEXT_POLICY_VISIBLE_V1,
            },
            material_hash=new_format_material_hash(),
        )


def test_material_digest_independent_per_raw_text():
    # 两份摘要按各自原文独立计算，互不相同
    assert material_digest(ANSWER_RELEVANCE_V3_RUBRIC) != material_digest(
        RUN_CONTEXT_POLICY_VISIBLE_V1
    )
    assert material_digest("abc") == material_digest("abc")
    # 已知值硬编码：钉死按原文 UTF-8 计算 SHA-256 的公式，
    # 防止公式被静默改成带前缀/规范化/其他哈希变体
    assert material_digest("abc") == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )
    assert material_digest("回答质量评估") == (
        "10162dfaf52f4e2390296a80d79fd2ecc03c51bc19d56a2b761515581b85c60e"
    )
