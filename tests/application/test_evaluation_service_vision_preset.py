# app.application.evaluation_service 视觉 Judge 预设注册测试（plan-261216 T4 S1）。
#
# 覆盖 plan T4 S1 要点：
# - answer_relevance v4 预设：judge_params 含 context_policy + vision_policy、
#   material_hash 三键（rubric/code/context_policy）、
#   validate_judge_material_consistency 通过；
# - v3 预设冻结不变（旧账本/冻结实验按原语义重放）；
# - 视觉 rubric 常量语义（区分截图文字与对用户说话/按对象与所问属性/
#   三档/编造与指令注入不得满分）；
# - C 类视觉配置字段覆盖 EvaluationConfig、EvaluationConfigOverrides、
#   解析（from_dict）、合并（merge_overrides）、校验
#   （validate_evaluation_config）与 evaluation_routes.py 读写投影；
# - 启动注册幂等、v4 默认不启用。
from __future__ import annotations

import pytest

from app.application.evaluation_config import EvaluationConfigService
from app.application.evaluation_service import (
    ANSWER_RELEVANCE_V4_VISION_RUBRIC,
    EvaluationService,
)
from app.domain.evaluation.config import (
    EVALUATION_CONFIG_FIELDS,
    EvaluationConfig,
    EvaluationConfigOverrides,
    EvaluationConfigValidationError,
    ResolvedEvaluationConfig,
    merge_overrides,
    overrides_from_payload,
    validate_evaluation_config,
)
from app.domain.evaluation.models import (
    ANSWER_RELEVANCE_V3_RUBRIC,
    RUN_CONTEXT_POLICY_VISIBLE_V1,
    VISION_POLICY_SAME_TURN_IMAGES_V1,
    material_digest,
    validate_judge_material_consistency,
)
from app.infrastructure.evaluation.store import SQLiteEvaluationStore
from app.interfaces.http.evaluation_routes import _config_payload


@pytest.fixture
def store(tmp_path):
    return SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))


def make_service(store):
    return EvaluationService(store, enabled=True)


def _answer_relevance_presets():
    return {
        d.version: d
        for d in EvaluationService.preset_definitions("judge-model")
        if d.definition_id == "agent.answer_relevance"
    }


# ---------------------------------------------------------------------------
# v4 视觉预设
# ---------------------------------------------------------------------------


def test_v4_preset_freezes_vision_policy_and_material_hash():
    presets = _answer_relevance_presets()
    assert set(presets) == {"v1", "v2", "v3", "v4"}
    v4 = presets["v4"]
    assert v4.judge_params["vision_policy"] == VISION_POLICY_SAME_TURN_IMAGES_V1
    assert v4.judge_params["context_policy"] == RUN_CONTEXT_POLICY_VISIBLE_V1
    assert v4.judge_params["rubric"] == ANSWER_RELEVANCE_V4_VISION_RUBRIC
    # material_hash 三键：rubric/code/context_policy（code 键冻结 vision_policy 原文摘要）
    assert set(v4.material_hash) == {"rubric", "code", "context_policy"}
    assert v4.material_hash["rubric"] == material_digest(ANSWER_RELEVANCE_V4_VISION_RUBRIC)
    assert v4.material_hash["code"] == material_digest(VISION_POLICY_SAME_TURN_IMAGES_V1)
    assert v4.material_hash["context_policy"] == material_digest(
        RUN_CONTEXT_POLICY_VISIBLE_V1
    )
    # 领域单一权威校验通过（定义构造期已校验，显式重放断言）
    validate_judge_material_consistency(v4.judge_params, v4.material_hash)


def test_v4_rubric_freezes_required_semantics():
    for phrase in (
        "对用户说的话",
        "截图",
        "对象",
        "所问属性",
        "得 1",
        "得 0.5",
        "得 0",
        "编造",
        "指令",
        "不得得满分",
    ):
        assert phrase in ANSWER_RELEVANCE_V4_VISION_RUBRIC, phrase


def test_v3_preset_frozen_unchanged():
    """v3 预设不受 v4 追加影响（旧账本/冻结实验按原语义重放）。"""
    v3 = _answer_relevance_presets()["v3"]
    assert v3.judge_params == {
        "temperature": 0,
        "rubric": ANSWER_RELEVANCE_V3_RUBRIC,
        "context_policy": RUN_CONTEXT_POLICY_VISIBLE_V1,
    }
    assert "vision_policy" not in v3.judge_params
    assert set(v3.material_hash) == {"rubric", "context_policy"}


def test_vision_policy_material_consistency_rejects_drift():
    """vision_policy 携带时 material_hash.code 必须与原文摘要一致；未知
    vision_policy 值拒绝（封闭词表）。"""
    params = {
        "temperature": 0,
        "rubric": ANSWER_RELEVANCE_V4_VISION_RUBRIC,
        "context_policy": RUN_CONTEXT_POLICY_VISIBLE_V1,
        "vision_policy": VISION_POLICY_SAME_TURN_IMAGES_V1,
    }
    good = {
        "rubric": material_digest(ANSWER_RELEVANCE_V4_VISION_RUBRIC),
        "code": material_digest(VISION_POLICY_SAME_TURN_IMAGES_V1),
        "context_policy": material_digest(RUN_CONTEXT_POLICY_VISIBLE_V1),
    }
    validate_judge_material_consistency(params, good)
    drifted = dict(good, code="0" * 64)
    with pytest.raises(Exception):
        validate_judge_material_consistency(params, drifted)
    unknown = dict(params, vision_policy="same_turn_images.v2")
    with pytest.raises(Exception):
        validate_judge_material_consistency(unknown, good)


async def test_register_preset_v4_defaults_disabled_and_idempotent(store):
    service = make_service(store)
    await service.register_preset_definitions("judge-model")
    usage = await store.get_definition_usage("agent.answer_relevance", "v4")
    assert usage is not None
    assert usage["online_enabled"] is False
    # 重复启动幂等：不新增版本
    await service.register_preset_definitions("judge-model")
    candidates = [
        row
        for row in await store.list_definitions(target_kind="agent_run")
        if row["definition_id"] == "agent.answer_relevance"
    ]
    assert {row["version"] for row in candidates} == {"v1", "v2", "v3", "v4"}


# ---------------------------------------------------------------------------
# C 类视觉配置字段（domain 单源 + 服务合并 + 路由读写投影）
# ---------------------------------------------------------------------------


def test_c_class_fields_present_with_safe_defaults():
    cfg = EvaluationConfig()
    assert cfg.evaluation_vision_provider_id == ""
    assert cfg.evaluation_vision_data_release_enabled is False
    assert "evaluation_vision_provider_id" in EVALUATION_CONFIG_FIELDS
    assert "evaluation_vision_data_release_enabled" in EVALUATION_CONFIG_FIELDS
    overrides = EvaluationConfigOverrides()
    assert overrides.evaluation_vision_provider_id is None
    assert overrides.evaluation_vision_data_release_enabled is None


def test_overrides_parse_and_clear_semantics():
    parsed = EvaluationConfigOverrides.from_dict({
        "evaluation_vision_provider_id": "prov-vision-1",
        "evaluation_vision_data_release_enabled": True,
    })
    assert parsed.evaluation_vision_provider_id == "prov-vision-1"
    assert parsed.evaluation_vision_data_release_enabled is True
    assert set(parsed.overridden_fields()) == {
        "evaluation_vision_provider_id",
        "evaluation_vision_data_release_enabled",
    }
    # 空串 = 清除覆盖
    cleared = EvaluationConfigOverrides.from_dict(
        {"evaluation_vision_provider_id": ""}
    )
    assert cleared.evaluation_vision_provider_id is None
    assert cleared.overridden_fields() == ()
    # to_dict 投影（bool / str 原样）
    assert parsed.to_dict() == {
        "evaluation_vision_provider_id": "prov-vision-1",
        "evaluation_vision_data_release_enabled": True,
    }


def test_overrides_parse_rejects_invalid_payload():
    with pytest.raises(Exception):
        EvaluationConfigOverrides.from_dict(
            {"evaluation_vision_data_release_enabled": "yes"}
        )
    with pytest.raises(Exception):
        EvaluationConfigOverrides.from_dict(
            {"evaluation_vision_provider_id": 123}
        )
    with pytest.raises(Exception):
        # 非法 provider id（首尾空白拒绝，不静默 trim）
        EvaluationConfigOverrides.from_dict(
            {"evaluation_vision_provider_id": " prov "}
        )


def test_merge_and_validate_config():
    base = EvaluationConfig()
    overrides = EvaluationConfigOverrides.from_dict({
        "evaluation_vision_provider_id": "prov-vision-1",
        "evaluation_vision_data_release_enabled": True,
    })
    merged = merge_overrides(base, overrides)
    assert merged.evaluation_vision_provider_id == "prov-vision-1"
    assert merged.evaluation_vision_data_release_enabled is True
    validate_evaluation_config(
        merged, worker_max_concurrency=4, judge_configured=False
    )
    # 非布尔释放开关在解析配置校验层拒绝（冻结 dataclass 注入路径防御）
    bad = EvaluationConfig(evaluation_vision_data_release_enabled="yes")
    with pytest.raises(EvaluationConfigValidationError):
        validate_evaluation_config(
            bad, worker_max_concurrency=4, judge_configured=False
        )
    bad_provider = EvaluationConfig(evaluation_vision_provider_id=123)
    with pytest.raises(EvaluationConfigValidationError):
        validate_evaluation_config(
            bad_provider, worker_max_concurrency=4, judge_configured=False
        )


class FakeConfigStore:
    """内存 EvaluationConfigStore fake（CAS 简化）。"""

    def __init__(self):
        self.row = None

    async def get(self):
        return self.row

    async def save(self, overrides, expected_version, updated_by):
        self.row = type(
            "Stored",
            (),
            {
                "overrides": overrides,
                "version": expected_version + 1,
                "updated_at": "2026-12-17T00:00:00+00:00",
                "updated_by": updated_by,
            },
        )()
        return self.row


def _make_settings(tmp_path):
    from app.config import Settings

    return Settings(
        evaluation_ledger_path=str(tmp_path / "evaluations.db"),
        _env_file=None,
    )


async def test_config_service_patch_and_read_projection(tmp_path):
    """C 类视觉字段经服务 patch/读取全链路（解析/合并/校验）。"""
    service = EvaluationConfigService(_make_settings(tmp_path), FakeConfigStore())
    resolved = await service.update(
        {
            "evaluation_vision_provider_id": "prov-vision-1",
            "evaluation_vision_data_release_enabled": True,
        },
        0,
        updated_by="test",
    )
    assert resolved.config.evaluation_vision_provider_id == "prov-vision-1"
    assert resolved.config.evaluation_vision_data_release_enabled is True
    current = await service.current()
    assert current.evaluation_vision_provider_id == "prov-vision-1"
    assert current.evaluation_vision_data_release_enabled is True


def test_routes_config_payload_includes_vision_fields():
    """读投影：_config_payload（asdict）携带新 C 类字段（Dashboard 可读）。"""
    resolved = ResolvedEvaluationConfig(
        config=EvaluationConfig(
            evaluation_vision_provider_id="prov-vision-1",
            evaluation_vision_data_release_enabled=True,
        ),
        version=3,
        overridden_fields=(
            "evaluation_vision_provider_id",
            "evaluation_vision_data_release_enabled",
        ),
    )
    payload = _config_payload(resolved)
    assert payload["config"]["evaluation_vision_provider_id"] == "prov-vision-1"
    assert payload["config"]["evaluation_vision_data_release_enabled"] is True
    assert "evaluation_vision_provider_id" in payload["overridden_fields"]


def test_routes_write_projection_accepts_vision_fields():
    """写投影：PATCH 载荷经 overrides_from_payload 接受视觉字段（未知键
    拒绝语义保持）。"""
    overrides = overrides_from_payload({
        "evaluation_vision_provider_id": "prov-vision-1",
        "evaluation_vision_data_release_enabled": False,
    })
    assert overrides.evaluation_vision_provider_id == "prov-vision-1"
    assert overrides.evaluation_vision_data_release_enabled is False
    with pytest.raises(EvaluationConfigValidationError):
        overrides_from_payload({"evaluation_vision_unknown_field": True})
