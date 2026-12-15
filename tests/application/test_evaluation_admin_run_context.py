# app.application.evaluation_admin 运行上下文管理准入测试（plan T8 S2）。
#
# 覆盖：
# - _JUDGE_PARAM_KEYS 含 context_policy；
# - create_definition 仅允许 agent.answer_relevance + llm_judge + 目标含
#   agent_run 携带 context_policy="visible.v1"，且必须搭配新版 rubric；
# - 其他指标 / 仅实验目标 / 非法策略值 / 缺新版 rubric / 错误 rubric /
#   新 rubric 缺策略 / 策略显式 null 均拒绝；
# - 管理入口与预设共用 models 单一来源的材料摘要函数；
# - 构造与 definition_from_mapping 回读两侧的两份摘要缺失、篡改、
#   策略显式 null 校验；旧格式无策略自定义规则仍按旧格式回读。
from __future__ import annotations

import pytest

import app.application.evaluation_admin as evaluation_admin_module
from app.application.evaluation_admin import EvaluationAdminService, _JUDGE_PARAM_KEYS
from app.application.evaluation_service import definition_from_mapping
from app.domain.evaluation.models import (
    ANSWER_RELEVANCE_V3_RUBRIC,
    RUN_CONTEXT_POLICY_VISIBLE_V1,
    EvaluationValidationError,
    material_digest,
    validate_judge_material_consistency,
)
from app.infrastructure.evaluation.store import SQLiteEvaluationStore


@pytest.fixture
def store(tmp_path):
    return SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))


@pytest.fixture
def admin(store):
    async def _judge_ready() -> bool:
        return False

    return EvaluationAdminService(
        store, judge_ready=_judge_ready, service="dashboard"
    )


def policy_payload(**overrides):
    payload = {
        "definition_id": "agent.answer_relevance",
        "version": "v-c1",
        "metric_name": "agent.answer_relevance",
        "target_kind": "agent_run",
        "method": "llm_judge",
        "output_type": "number",
        "judge_model": "judge-model-a",
        "judge_params": {
            "temperature": 0,
            "rubric": ANSWER_RELEVANCE_V3_RUBRIC,
            "context_policy": RUN_CONTEXT_POLICY_VISIBLE_V1,
        },
        "required_fields": ["request", "answer"],
    }
    payload.update(overrides)
    return payload


def test_judge_param_keys_include_context_policy():
    assert "context_policy" in _JUDGE_PARAM_KEYS


def test_admin_shares_domain_material_functions():
    # 管理入口与预设共用 models 单一来源的材料摘要与一致性校验函数
    assert evaluation_admin_module.material_digest is material_digest
    assert (
        evaluation_admin_module.validate_judge_material_consistency
        is validate_judge_material_consistency
    )


async def test_create_definition_accepts_policy_combo(admin):
    outcome = await admin.create_definition(policy_payload())
    definition = outcome["definition"]
    assert definition["judge_params"] == {
        "temperature": 0,
        "rubric": ANSWER_RELEVANCE_V3_RUBRIC,
        "context_policy": RUN_CONTEXT_POLICY_VISIBLE_V1,
    }
    assert definition["material_hash"] == {
        "rubric": material_digest(ANSWER_RELEVANCE_V3_RUBRIC),
        "context_policy": material_digest(RUN_CONTEXT_POLICY_VISIBLE_V1),
    }
    # 双目标正本同样放行（目标含 agent_run 即可）
    await admin.create_definition(policy_payload(target_kind=["agent_run", "experiment_item"], version="v-c2"))
    # 回读：服务端映射经 definition_from_mapping 还原领域 VO
    row = await admin._store.get_definition("agent.answer_relevance", "v-c1")
    restored = definition_from_mapping(row["definition"])
    assert restored.judge_params["context_policy"] == RUN_CONTEXT_POLICY_VISIBLE_V1


async def test_create_definition_rejects_other_metric(admin):
    with pytest.raises(EvaluationValidationError):
        await admin.create_definition(
            policy_payload(
                definition_id="agent.answer_faithfulness",
                metric_name="agent.answer_faithfulness",
                required_fields=["answer", "contexts"],
            )
        )


async def test_create_definition_rejects_experiment_only_target(admin):
    with pytest.raises(EvaluationValidationError):
        await admin.create_definition(policy_payload(target_kind=["experiment_item"]))


async def test_create_definition_rejects_non_visible_policy_value(admin):
    with pytest.raises(EvaluationValidationError):
        await admin.create_definition(
            policy_payload(judge_params={
                "temperature": 0,
                "rubric": ANSWER_RELEVANCE_V3_RUBRIC,
                "context_policy": "hidden.v1",
            })
        )


async def test_create_definition_rejects_missing_new_rubric(admin):
    # 携带策略但缺新版 rubric
    with pytest.raises(EvaluationValidationError):
        await admin.create_definition(
            policy_payload(judge_params={
                "temperature": 0,
                "context_policy": RUN_CONTEXT_POLICY_VISIBLE_V1,
            })
        )
    # 携带策略但 rubric 为自定义旧规则
    with pytest.raises(EvaluationValidationError):
        await admin.create_definition(
            policy_payload(judge_params={
                "temperature": 0,
                "rubric": "自定义旧规则",
                "context_policy": RUN_CONTEXT_POLICY_VISIBLE_V1,
            })
        )


async def test_create_definition_rejects_new_rubric_without_policy(admin):
    # 新版 rubric 必须与 context_policy 一同提交
    with pytest.raises(EvaluationValidationError):
        await admin.create_definition(
            policy_payload(judge_params={"temperature": 0, "rubric": ANSWER_RELEVANCE_V3_RUBRIC})
        )


async def test_create_definition_rejects_policy_explicit_null(admin):
    with pytest.raises(EvaluationValidationError):
        await admin.create_definition(
            policy_payload(judge_params={
                "temperature": 0,
                "rubric": ANSWER_RELEVANCE_V3_RUBRIC,
                "context_policy": None,
            })
        )


async def test_legacy_custom_rubric_still_read_back_in_old_format(admin):
    # 既有无策略自定义规则仍以旧格式回读
    outcome = await admin.create_definition(
        policy_payload(
            version="v-old",
            judge_params={"temperature": 0, "rubric": "旧自定义规则"},
        )
    )
    assert outcome["definition"]["material_hash"] == {
        "rubric": material_digest("旧自定义规则"),
    }
    restored = definition_from_mapping(outcome["definition"])
    assert restored.judge_params == {"temperature": 0, "rubric": "旧自定义规则"}


async def test_read_back_rejects_missing_and_tampered_digests(admin):
    await admin.create_definition(policy_payload())
    row = await admin._store.get_definition("agent.answer_relevance", "v-c1")
    mapping = dict(row["definition"])
    # 两份摘要缺失
    broken = dict(mapping)
    broken["material_hash"] = {}
    with pytest.raises(EvaluationValidationError):
        definition_from_mapping(broken)
    # rubric 摘要被篡改
    broken = dict(mapping)
    broken["material_hash"] = dict(mapping["material_hash"])
    broken["material_hash"]["rubric"] = "0" * 64
    with pytest.raises(EvaluationValidationError):
        definition_from_mapping(broken)
    # context_policy 摘要被篡改
    broken = dict(mapping)
    broken["material_hash"] = dict(mapping["material_hash"])
    broken["material_hash"]["context_policy"] = "0" * 64
    with pytest.raises(EvaluationValidationError):
        definition_from_mapping(broken)
    # 策略显式 null
    broken = dict(mapping)
    broken["judge_params"] = dict(mapping["judge_params"])
    broken["judge_params"]["context_policy"] = None
    with pytest.raises(EvaluationValidationError):
        definition_from_mapping(broken)
