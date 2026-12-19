# tests/infrastructure/evaluation/test_judge_vision.py
"""T4: 视觉 Judge（多模态出站 + vision supply 旁路 + 发送前图像管线）测试。

覆盖 plan T4 S1 要点：
- 纯文本快照走原文本路径；旧定义（v3）忽略 images 块（回归）；
- 非法路径全部零 httpx 调用（transport spy 断言 0 请求）：
  * 含图缺项 / 旧快照模态未知 -> skipped(evidence_missing, image_missing)；
  * B 类关闭 / 能力未装配（loader/授权缺省）-> capability_disabled/policy_denied；
  * 数据释放策略未授权 -> policy_denied；vision 不支持/供给缺失 ->
    vision_unavailable；
  * 图损坏/Pillow 解码失败 -> image_invalid；
  * 跨会话替换图片（digest 不符/错轮/spec A3）-> image_scope_mismatch；
  * 像素/字节超限 -> skipped(evidence_oversized, image_limit_exceeded)；
- 四条件 AND 门（B 开关/C 释放策略/Provider 就绪/预算）组合真值表；
- 合法路径：user content 脱敏文本与图片按原位置序交错（visible.v1 与
  真实回答在证据文本中），data URL 对应规范重编码结果（EXIF 转正去除，
  Pillow 断言）、vision supply 冻结（单次 evaluate 恰解析一次）；
- worker：vision 价格未知 -> skipped(budget_exhausted, price_unknown)；
  真实预算耗尽（reserve 拒绝）-> skipped(budget_exhausted,
  budget_insufficient)；图片价格上界并入文本预留量（重试共享）；
  evaluator skipped 的 detail_code 透传结果行。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
from decimal import Decimal
from io import BytesIO
from typing import Any, Mapping
from uuid import uuid4

import httpx
import pytest
from PIL import Image

from app.application.evaluation_image_store import build_evaluation_image_store
from app.application.evaluation_service import (
    ANSWER_RELEVANCE_V4_VISION_RUBRIC,
    DefinitionKey,
    EvaluationService,
    SubmitSampleRequest,
)
from app.application.evaluation_worker import EvaluationWorker
from app.domain.evaluation.models import (
    ANSWER_RELEVANCE_V3_RUBRIC,
    IMAGE_MAX_BYTES_TOTAL,
    IMAGE_MAX_PIXELS,
    RUN_CONTEXT_POLICY_VISIBLE_V1,
    VISION_POLICY_SAME_TURN_IMAGES_V1,
    EvaluatorDefinition,
    EvaluationTarget,
    EvidenceSnapshot,
    material_digest,
)
from app.domain.evaluation.run_context import RunContext, RunContextItem
from app.infrastructure.evaluation.judge_provider import (
    VISION_PREPROCESS_VERSION,
    JudgeVisionSupply,
    LLMJudgeEvaluator,
    _VisionImageLimits,
)
from app.infrastructure.evaluation.store import SQLiteEvaluationStore

BASE_URL = "http://judge.test/v1"
VISION_BASE_URL = "http://vision.test/v1"
CONFIG_MODEL = "judge-config-model"
VISION_MODEL = "vision-model-x"


# ---------------------------------------------------------------------------
# 夹具构造
# ---------------------------------------------------------------------------


def _v4_definition(**overrides) -> EvaluatorDefinition:
    """携带 context_policy + vision_policy 的 v4 视觉相关性定义。"""
    defaults: dict = dict(
        definition_id="agent.answer_relevance",
        version="v4",
        metric_name="agent.answer_relevance",
        target_kind=("agent_run",),
        method="llm_judge",
        required_fields=("request", "answer"),
        evidence_policy="snapshot",
        output_type="number",
        range_or_categories=(0, 1),
        direction="higher_is_better",
        material_hash={
            "rubric": material_digest(ANSWER_RELEVANCE_V4_VISION_RUBRIC),
            "code": material_digest(VISION_POLICY_SAME_TURN_IMAGES_V1),
            "context_policy": material_digest(RUN_CONTEXT_POLICY_VISIBLE_V1),
        },
        judge_model=CONFIG_MODEL,
        judge_params={
            "temperature": 0,
            "rubric": ANSWER_RELEVANCE_V4_VISION_RUBRIC,
            "context_policy": RUN_CONTEXT_POLICY_VISIBLE_V1,
            "vision_policy": VISION_POLICY_SAME_TURN_IMAGES_V1,
        },
        timeout_seconds=30,
        budget=None,
        ci_admissible=False,
    )
    defaults.update(overrides)
    return EvaluatorDefinition(**defaults)


def _v3_definition(**overrides) -> EvaluatorDefinition:
    """旧版 v3 定义（无 vision_policy）：images 块必须被完全忽略。"""
    defaults: dict = dict(
        definition_id="agent.answer_relevance",
        version="v3",
        metric_name="agent.answer_relevance",
        target_kind=("agent_run",),
        method="llm_judge",
        required_fields=("request", "answer"),
        evidence_policy="snapshot",
        output_type="number",
        range_or_categories=(0, 1),
        direction="higher_is_better",
        material_hash={
            "rubric": material_digest(ANSWER_RELEVANCE_V3_RUBRIC),
            "context_policy": material_digest(RUN_CONTEXT_POLICY_VISIBLE_V1),
        },
        judge_model=CONFIG_MODEL,
        judge_params={
            "temperature": 0,
            "rubric": ANSWER_RELEVANCE_V3_RUBRIC,
            "context_policy": RUN_CONTEXT_POLICY_VISIBLE_V1,
        },
        timeout_seconds=30,
        budget=None,
        ci_admissible=False,
    )
    defaults.update(overrides)
    return EvaluatorDefinition(**defaults)


def _snapshot(content: dict) -> EvidenceSnapshot:
    return EvidenceSnapshot(content=content, redaction_version="redact-v1")


def _base_content(**overrides) -> dict:
    content = {
        "request": "这张截图里的报错是什么",
        "answer": "截图显示连接超时错误",
        "subject_id": "subject-a",
    }
    content.update(overrides)
    return content


# -- 图片字节构造 -----------------------------------------------------------


def _jpeg_bytes_with_exif(width: int = 4, height: int = 2) -> bytes:
    img = Image.new("RGB", (width, height), (200, 30, 30))
    exif = Image.Exif()
    exif[274] = 6  # Orientation: 需旋转 90° 转正
    buf = BytesIO()
    img.save(buf, "JPEG", exif=exif.tobytes())
    return buf.getvalue()


def _png_bytes(width: int = 4, height: int = 2) -> bytes:
    img = Image.new("RGB", (width, height), (30, 200, 30))
    buf = BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _make_image_store(tmp_path):
    from cryptography.fernet import Fernet

    return build_evaluation_image_store(
        configured_key=Fernet.generate_key().decode(),
        ledger_path=tmp_path / "evaluations.db",
        snapshots_root=tmp_path / "snapshots",
    )


def _save_copy(store, subject_id: str, ordinal: int, data: bytes) -> dict:
    """按采集端同一绑定规则（sha256(subject_id)）保存副本并产出 images
    块条目（真实受控引用形状）。"""
    binding = hashlib.sha256(subject_id.encode("utf-8")).hexdigest()
    copy_id, _created = store.save(binding, ordinal, data)
    return {
        "version": 1,
        "media_type": "image/jpeg" if data[:3] == b"\xff\xd8\xff" else "image/png",
        "ordinal": ordinal,
        "digest": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "ref": f"eimage:{copy_id}",
    }


def _marker_entry(ordinal: int, detail_code: str) -> dict:
    return {
        "version": 1,
        "media_type": "image/unknown",
        "ordinal": ordinal,
        "digest": hashlib.sha256(
            f"unavailable:{detail_code}:{ordinal}".encode("utf-8")
        ).hexdigest(),
        "size": 0,
        "ref": f"eimage:missing-{ordinal}",
        "detail_code": detail_code,
    }


# -- 供给 / 授权 / 传输缝 ---------------------------------------------------


class _VisionSupplyStub:
    """计数 vision supply resolver 缝：单次 evaluate 恰解析一次。"""

    def __init__(self, supply: JudgeVisionSupply | None, *, error: bool = False):
        self.supply = supply
        self.error = error
        self.calls = 0

    async def __call__(self) -> JudgeVisionSupply | None:
        self.calls += 1
        if self.error:
            raise RuntimeError("supply resolution failed")
        return self.supply


def _vision_supply() -> JudgeVisionSupply:
    return JudgeVisionSupply(
        provider_id="prov-vision",
        base_url=VISION_BASE_URL,
        api_key="vision-secret",
        model=VISION_MODEL,
        supports_vision=True,
    )


def _gate(code: str | None):
    """四条件门 fake：code=None 表示全部通过；否则返回 (False, code)。"""

    async def _authorized() -> tuple[bool, str | None]:
        return (True, None) if code is None else (False, code)

    return _authorized


def _chat_response(
    content_text: str,
    *,
    model: str = "vision-actual-model",
    usage: tuple[int, int, int] = (11, 7, 18),
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 1700000000,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content_text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": usage[0],
                "completion_tokens": usage[1],
                "total_tokens": usage[2],
            },
        },
    )


def _score_payload(
    value, reason: str = "判定理由", evidence_refs: list[str] | None = None
) -> str:
    return json.dumps(
        {"value": value, "reason": reason, "evidence_refs": evidence_refs or []},
        ensure_ascii=False,
    )


def _make_transport(recorder: list[httpx.Request], responder):
    async def handler(request: httpx.Request) -> httpx.Response:
        recorder.append(request)
        result = responder(request)
        if isinstance(result, httpx.Response):
            return result
        return await result

    return httpx.MockTransport(handler)


def _make_judge(recorder: list[httpx.Request] | None, responder, **overrides) -> LLMJudgeEvaluator:
    kwargs: dict = {
        "base_url": BASE_URL,
        "api_key": API_KEY,
        "model": CONFIG_MODEL,
    }
    kwargs.update(overrides)
    if "transport" not in kwargs and "transport_factory" not in kwargs:
        kwargs["transport"] = _make_transport(recorder, responder)
    return LLMJudgeEvaluator(metric_name="agent.answer_relevance", **kwargs)


API_KEY = "judge-secret"


async def _noop_authorize() -> bool:
    return True


# ---------------------------------------------------------------------------
# 非法路径：零 httpx + 明确 skip 语义
# ---------------------------------------------------------------------------


class TestVisionSkipPaths:
    async def _assert_skip(
        self,
        tmp_path,
        content: dict,
        *,
        expect_reason: str,
        expect_detail: str,
        **judge_overrides,
    ) -> Mapping[str, Any]:
        # 归属核验等场景需要与外部 image store 共享实例：以 kwargs 形式
        # 覆盖构造参数，而非传入预构建 judge——recorder 始终由本 helper
        # 创建并注入 transport，零调用断言在两种模式下都真实生效。
        recorder: list[httpx.Request] = []
        judge_overrides.setdefault(
            "image_loader", _make_image_store(tmp_path).load
        )
        judge_overrides.setdefault(
            "vision_supply_resolver", _VisionSupplyStub(_vision_supply())
        )
        judge_overrides.setdefault("vision_authorized", _gate(None))
        judge = _make_judge(
            recorder,
            lambda request: _chat_response(_score_payload(1)),
            **judge_overrides,
        )
        result = await judge.evaluate(_v4_definition(), _snapshot(content))
        assert result["status"] == "skipped"
        assert result["skip_reason"] == expect_reason
        assert result["detail_code"] == expect_detail
        # 全部非法路径零 httpx 调用
        assert recorder == []
        return result

    async def test_pure_text_snapshot_uses_plain_text_path(self, tmp_path):
        """明确纯文本（无 images 块）走原文本路径：user content 是字符串。"""
        recorder: list[httpx.Request] = []
        judge = _make_judge(
            recorder, lambda request: _chat_response(_score_payload(1))
        )
        result = await judge.evaluate(_v4_definition(), _snapshot(_base_content()))
        assert result["status"] == "value"
        assert len(recorder) == 1
        body = json.loads(recorder[0].content)
        assert isinstance(body["messages"][1]["content"], str)

    async def test_v3_definition_ignores_images_block(self, tmp_path):
        """旧定义（无 vision_policy）忽略 images 块：文本路径不受影响。"""
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-a", 0, _png_bytes())
        recorder: list[httpx.Request] = []
        judge = _make_judge(recorder, lambda request: _chat_response(_score_payload(1)))
        result = await judge.evaluate(
            _v3_definition(), _snapshot(_base_content(images=[entry]))
        )
        assert result["status"] == "value"
        assert len(recorder) == 1
        body = json.loads(recorder[0].content)
        assert isinstance(body["messages"][1]["content"], str)

    async def test_marker_image_missing_skips(self, tmp_path):
        await self._assert_skip(
            tmp_path,
            _base_content(images=[_marker_entry(0, "image_missing")]),
            expect_reason="evidence_missing",
            expect_detail="image_missing",
        )

    async def test_unknown_modality_skips(self, tmp_path):
        """旧快照模态未知（image/unknown）-> image_missing。"""
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-a", 0, _png_bytes())
        entry["media_type"] = "image/unknown"
        await self._assert_skip(
            tmp_path,
            _base_content(images=[entry]),
            expect_reason="evidence_missing",
            expect_detail="image_missing",
        )

    async def test_marker_digest_mismatch_skips(self, tmp_path):
        """图序错位（采集端边界核验标记）-> image_digest_mismatch。"""
        await self._assert_skip(
            tmp_path,
            _base_content(images=[_marker_entry(0, "image_digest_mismatch")]),
            expect_reason="evidence_missing",
            expect_detail="image_digest_mismatch",
        )

    async def test_marker_limit_exceeded_skips_oversized(self, tmp_path):
        """超限标记 -> evidence_oversized + image_limit_exceeded。"""
        await self._assert_skip(
            tmp_path,
            _base_content(images=[_marker_entry(0, "image_limit_exceeded")]),
            expect_reason="evidence_oversized",
            expect_detail="image_limit_exceeded",
        )

    async def test_marker_capability_disabled_skips(self, tmp_path):
        await self._assert_skip(
            tmp_path,
            _base_content(images=[_marker_entry(0, "capability_disabled")]),
            expect_reason="evidence_missing",
            expect_detail="capability_disabled",
        )

    async def test_image_loader_not_assembled_policy_denied(self, tmp_path):
        """image_loader 缺省（能力未装配）-> policy_denied；真实副本条目
        在能力装配判定前不外发。"""
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-a", 0, _png_bytes())
        await self._assert_skip(
            tmp_path,
            _base_content(images=[entry]),
            expect_reason="evidence_missing",
            expect_detail="policy_denied",
            image_loader=None,
            vision_supply_resolver=_VisionSupplyStub(_vision_supply()),
            vision_authorized=_gate(None),
        )

    async def test_gate_denials_map_to_codes(self, tmp_path):
        """门条件逐项关闭：capability_disabled / policy_denied /
        vision_unavailable 分别落对应码。"""
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-a", 0, _png_bytes())
        content = _base_content(images=[entry])
        for code in ("capability_disabled", "policy_denied", "vision_unavailable"):
            await self._assert_skip(
                tmp_path,
                content,
                expect_reason="evidence_missing",
                expect_detail=code,
                image_loader=store.load,
                vision_supply_resolver=_VisionSupplyStub(_vision_supply()),
                vision_authorized=_gate(code),
            )

    async def test_budget_insufficient_denial_maps_to_budget_skip(self, tmp_path):
        """复审 2（Low）：预算门拒绝码对齐 DETAIL_CODES 词表
        （budget_insufficient），不再被非词表码重映射吞成 policy_denied
        ——budget 分支可达：skip_reason=budget_exhausted + detail=
        budget_insufficient。"""
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-a", 0, _png_bytes())
        await self._assert_skip(
            tmp_path,
            _base_content(images=[entry]),
            expect_reason="budget_exhausted",
            expect_detail="budget_insufficient",
            image_loader=store.load,
            vision_supply_resolver=_VisionSupplyStub(_vision_supply()),
            vision_authorized=_gate("budget_insufficient"),
        )

    async def test_missing_authorization_fail_closed(self, tmp_path):
        """授权闭包缺省 -> fail-closed policy_denied。"""
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-a", 0, _png_bytes())
        await self._assert_skip(
            tmp_path,
            _base_content(images=[entry]),
            expect_reason="evidence_missing",
            expect_detail="policy_denied",
            image_loader=store.load,
            vision_supply_resolver=_VisionSupplyStub(_vision_supply()),
            vision_authorized=None,
        )

    async def test_vision_supply_unavailable(self, tmp_path):
        """供给缺失（provider 未就绪）-> vision_unavailable。"""
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-a", 0, _png_bytes())
        for stub in (
            _VisionSupplyStub(None),
            _VisionSupplyStub(None, error=True),
        ):
            await self._assert_skip(
                tmp_path,
                _base_content(images=[entry]),
                expect_reason="evidence_missing",
                expect_detail="vision_unavailable",
                image_loader=store.load,
                vision_supply_resolver=stub,
                vision_authorized=_gate(None),
            )

    async def test_scope_mismatch_wrong_subject(self, tmp_path):
        """跨会话替换（subject 绑定不符，spec A3）-> image_scope_mismatch。"""
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-a", 0, _png_bytes())
        # 快照 subject 换成另一会话：副本绑定不符，load 返回 None
        await self._assert_skip(
            tmp_path,
            _base_content(subject_id="subject-b", images=[entry]),
            expect_reason="evidence_missing",
            expect_detail="image_scope_mismatch",
        )

    async def test_scope_mismatch_digest_swap(self, tmp_path):
        """副本字节被替换（digest 不符，spec A3）-> image_scope_mismatch。"""
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-a", 0, _png_bytes())
        other = _png_bytes(width=8, height=8)
        binding = hashlib.sha256("subject-a".encode("utf-8")).hexdigest()
        swap_id, _ = store.save(binding, 99, other)
        entry["ref"] = f"eimage:{swap_id}"  # 错轮副本，digest 仍声明为原图
        await self._assert_skip(
            tmp_path,
            _base_content(images=[entry]),
            expect_reason="evidence_missing",
            expect_detail="image_scope_mismatch",
        )

    async def test_loader_io_error_skips_zero_httpx(self, tmp_path):
        """image_loader 抛异常（副本存储读取故障）-> fail-closed skip
        （evidence_missing/image_missing），零 httpx 调用——与副本不可读
        （TTL 过期返回 None）同属证据缺失语义，不按网络错误重试。"""
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-a", 0, _png_bytes())

        def _boom(copy_id: str, binding: str) -> bytes | None:
            raise IOError("image copy store read failed")

        await self._assert_skip(
            tmp_path,
            _base_content(images=[entry]),
            expect_reason="evidence_missing",
            expect_detail="image_missing",
            image_loader=_boom,
        )

    async def test_status_loader_error_fail_closed_and_debug_logged(
        self, tmp_path, caplog,
    ):
        """image_status_loader 抛异常（Phase 5 扫描修复：查询故障可观测
        而非静默）-> debug 日志 + 下游 fail-closed 结论不变
        （image_scope_mismatch 收敛，绝不放宽为可发送），零 httpx 调用。"""
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-a", 0, _png_bytes())

        def _none_loader(copy_id: str, binding: str) -> bytes | None:
            # 副本不可读（模拟 TTL 释放/丢失）-> 触发 status 投影查询
            return None

        def _boom_status(copy_id: str, binding: str) -> str | None:
            raise IOError("image status store read failed")

        with caplog.at_level(logging.DEBUG, logger="app.infrastructure.evaluation.judge_provider"):
            await self._assert_skip(
                tmp_path,
                _base_content(images=[entry]),
                expect_reason="evidence_missing",
                expect_detail="image_scope_mismatch",
                image_loader=_none_loader,
                image_status_loader=_boom_status,
            )
        assert any(
            "image status loader failed" in record.message
            for record in caplog.records
        )

    async def test_corrupt_image_invalid(self, tmp_path):
        """图损坏（非 PNG/JPEG 魔数，digest 自洽）-> image_invalid。"""
        store = _make_image_store(tmp_path)
        garbage = b"this-is-not-an-image" + b"\x00" * 16
        entry = _save_copy(store, "subject-a", 0, garbage)
        entry["media_type"] = "image/png"
        await self._assert_skip(
            tmp_path,
            _base_content(images=[entry]),
            expect_reason="evidence_missing",
            expect_detail="image_invalid",
            image_loader=store.load,
            vision_supply_resolver=_VisionSupplyStub(_vision_supply()),
            vision_authorized=_gate(None),
        )

    async def test_prepare_images_pixel_cap(self, tmp_path):
        """像素上限（头部尺寸先行，不解码像素）-> evidence_oversized。"""
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-a", 0, _png_bytes())
        content = _base_content(images=[entry])
        judge = _make_judge(None, lambda request: _chat_response(_score_payload(1)))
        limits = _VisionImageLimits(
            per_image_bytes=8 * 1024 * 1024,
            total_bytes=IMAGE_MAX_BYTES_TOTAL,
            max_pixels=4,
        )
        images, skip = judge._prepare_images(content, store.load, limits=limits)
        assert images is None
        reason, code, _detail = skip
        assert (reason.value, code) == ("evidence_oversized", "image_limit_exceeded")

    async def test_prepare_images_byte_cap(self, tmp_path):
        """重编码字节上限复检 -> evidence_oversized + image_limit_exceeded。"""
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-a", 0, _png_bytes())
        content = _base_content(images=[entry])
        judge = _make_judge(None, lambda request: _chat_response(_score_payload(1)))
        limits = _VisionImageLimits(
            per_image_bytes=4,
            total_bytes=IMAGE_MAX_BYTES_TOTAL,
            max_pixels=IMAGE_MAX_PIXELS,
        )
        images, skip = judge._prepare_images(content, store.load, limits=limits)
        assert images is None
        reason, code, _detail = skip
        assert (reason.value, code) == ("evidence_oversized", "image_limit_exceeded")


# ---------------------------------------------------------------------------
# 四条件 AND 门真值表（组合根单一权威函数）
# ---------------------------------------------------------------------------


class TestVisionGateTruthTable:
    def test_each_condition_off_maps_to_its_code(self):
        from app.main import _evaluation_vision_gate

        assert _evaluation_vision_gate(
            vision_enabled=False, data_release_enabled=True,
            provider_ready=True, budget_sufficient=True,
        ) == (False, "capability_disabled")
        assert _evaluation_vision_gate(
            vision_enabled=True, data_release_enabled=False,
            provider_ready=True, budget_sufficient=True,
        ) == (False, "policy_denied")
        assert _evaluation_vision_gate(
            vision_enabled=True, data_release_enabled=True,
            provider_ready=False, budget_sufficient=True,
        ) == (False, "vision_unavailable")
        assert _evaluation_vision_gate(
            vision_enabled=True, data_release_enabled=True,
            provider_ready=True, budget_sufficient=False,
        ) == (False, "budget_insufficient")

    def test_combined_off_precedence_and_all_on(self):
        from app.main import _evaluation_vision_gate

        # 组合关闭：按条件顺序取最早失败项
        assert _evaluation_vision_gate(
            vision_enabled=False, data_release_enabled=False,
            provider_ready=False, budget_sufficient=False,
        ) == (False, "capability_disabled")
        assert _evaluation_vision_gate(
            vision_enabled=True, data_release_enabled=False,
            provider_ready=False, budget_sufficient=False,
        ) == (False, "policy_denied")
        assert _evaluation_vision_gate(
            vision_enabled=True, data_release_enabled=True,
            provider_ready=False, budget_sufficient=False,
        ) == (False, "vision_unavailable")
        assert _evaluation_vision_gate(
            vision_enabled=True, data_release_enabled=True,
            provider_ready=True, budget_sufficient=True,
        ) == (True, None)

    def test_evaluation_disabled_denies_policy_denied(self):
        """缺陷 5：C 类运行开关 evaluation_enabled=False 时四条件门拒绝
        （policy_denied），且默认参数不改变既有四条件真值表（回归）。"""
        from app.main import _evaluation_vision_gate

        assert _evaluation_vision_gate(
            evaluation_enabled=False, vision_enabled=True,
            data_release_enabled=True, provider_ready=True,
            budget_sufficient=True,
        ) == (False, "policy_denied")
        assert _evaluation_vision_gate(
            evaluation_enabled=False, vision_enabled=False,
            data_release_enabled=False, provider_ready=False,
            budget_sufficient=False,
        ) == (False, "policy_denied")


# ---------------------------------------------------------------------------
# 缺陷 5（P1）：授权与出站目标同源（冻结供给三元组）
# ---------------------------------------------------------------------------


class TestVisionFrozenSupply:
    async def test_send_uses_authorized_snapshot_not_resolver_reread(
        self, tmp_path,
    ):
        """授权与发送之间配置漂移：vision_authorized 返回冻结供给三元组
        （授权快照 Provider A）时，即使供给 resolver 二次解析返回漂移后
        的 Provider B，出站请求也必须使用授权快照的 Provider 身份，且
        resolver 不被再次调用（无重读窗口）。"""
        recorder: list[httpx.Request] = []
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-a", 0, _png_bytes())
        frozen_supply = JudgeVisionSupply(
            provider_id="prov-authorized",
            base_url="http://authorized.test/v1",
            api_key="authorized-secret",
            model="authorized-model",
            supports_vision=True,
        )
        drifted_supply = JudgeVisionSupply(
            provider_id="prov-drifted",
            base_url=VISION_BASE_URL,
            api_key="vision-secret",
            model=VISION_MODEL,
            supports_vision=True,
        )
        resolver = _VisionSupplyStub(drifted_supply)

        async def authorize_with_frozen_supply():
            return (True, None, frozen_supply)

        judge = _make_judge(
            recorder, lambda request: _chat_response(_score_payload(1)),
            image_loader=store.load,
            vision_supply_resolver=resolver,
            vision_authorized=authorize_with_frozen_supply,
        )
        result = await judge.evaluate(
            _v4_definition(), _snapshot(_base_content(images=[entry]))
        )
        assert result["status"] == "value"
        # 授权后供给 resolver 不再被调用（单次解析，无漂移窗口）
        assert resolver.calls == 0
        assert len(recorder) == 1
        body = json.loads(recorder[0].content)
        assert body["model"] == "authorized-model"
        assert str(recorder[0].url).startswith("http://authorized.test/v1")
        provenance = result["provenance"]["vision"]
        assert provenance["provider_id"] == "prov-authorized"
        assert provenance["model"] == "authorized-model"

    async def test_authorized_tuple_without_supply_fails_closed(self, tmp_path):
        """三元组授权通过但冻结供给缺失（快照失效）：fail-closed 落
        vision_unavailable，不回落独立供给 resolver 二次解析。"""
        recorder: list[httpx.Request] = []
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-a", 0, _png_bytes())
        resolver = _VisionSupplyStub(_vision_supply())

        async def authorize_without_supply():
            return (True, None, None)

        judge = _make_judge(
            recorder, lambda request: _chat_response(_score_payload(1)),
            image_loader=store.load,
            vision_supply_resolver=resolver,
            vision_authorized=authorize_without_supply,
        )
        result = await judge.evaluate(
            _v4_definition(), _snapshot(_base_content(images=[entry]))
        )
        assert result["status"] == "skipped"
        assert result["detail_code"] == "vision_unavailable"
        assert resolver.calls == 0
        assert recorder == []

    async def test_denial_tuple_with_supply_still_denied(self, tmp_path):
        """三元组拒绝（携带冻结供给）：既有真值表拒绝语义不变，供给
        resolver 不被调用、零网络请求。"""
        recorder: list[httpx.Request] = []
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-a", 0, _png_bytes())
        resolver = _VisionSupplyStub(_vision_supply())

        async def deny_with_supply():
            return (False, "policy_denied", _vision_supply())

        judge = _make_judge(
            recorder, lambda request: _chat_response(_score_payload(1)),
            image_loader=store.load,
            vision_supply_resolver=resolver,
            vision_authorized=deny_with_supply,
        )
        result = await judge.evaluate(
            _v4_definition(), _snapshot(_base_content(images=[entry]))
        )
        assert result["status"] == "skipped"
        assert result["detail_code"] == "policy_denied"
        assert resolver.calls == 0
        assert recorder == []


# ---------------------------------------------------------------------------
# 合法路径：多模态出站、重编码、供给冻结
# ---------------------------------------------------------------------------


class TestVisionLegalPath:
    async def test_interleaves_redacted_text_and_reencoded_images(self, tmp_path):
        recorder: list[httpx.Request] = []
        store = _make_image_store(tmp_path)
        jpeg = _jpeg_bytes_with_exif(width=4, height=2)
        png = _png_bytes(width=3, height=3)
        entries = [
            _save_copy(store, "subject-a", 0, jpeg),
            _save_copy(store, "subject-a", 2, png),
        ]
        rc = RunContext(
            status="complete",
            call_index=1,
            items=(RunContextItem(kind="memory", position=0, text="用户目前喜欢西瓜"),),
        )
        content = _base_content(images=entries, **rc.to_content())
        snapshot = _snapshot(content)
        supply_stub = _VisionSupplyStub(_vision_supply())
        judge = _make_judge(
            recorder, lambda request: _chat_response(_score_payload(1)),
            image_loader=store.load,
            vision_supply_resolver=supply_stub,
            vision_authorized=_gate(None),
            run_context_authorized=_noop_authorize,
        )
        result = await judge.evaluate(_v4_definition(), snapshot)
        assert result["status"] == "value"
        assert result["value"] == 1
        # vision supply 冻结：单次 evaluate 恰解析一次
        assert supply_stub.calls == 1
        assert len(recorder) == 1
        body = json.loads(recorder[0].content)
        assert body["model"] == VISION_MODEL
        assert body["messages"][0]["role"] == "system"
        user_content = body["messages"][1]["content"]
        assert isinstance(user_content, list)
        text_parts = [p for p in user_content if p["type"] == "text"]
        image_parts = [p for p in user_content if p["type"] == "image_url"]
        joined = "".join(p["text"] for p in text_parts)
        # 脱敏文本与真实回答、visible.v1 运行上下文槽在证据文本中
        assert "这张截图里的报错是什么" in joined
        assert "截图显示连接超时错误" in joined
        assert '"role": "run_context"' in joined
        # 图片按原始位置序交错（ordinal 0 在 ordinal 2 之前）；标注编号
        # 用快照 ordinal 而非列表枚举序（稀疏 ordinal 不误导模型）
        assert len(image_parts) == 2
        assert "第 0 张原始图片" in joined
        assert "第 2 张原始图片" in joined
        assert "第 1 张原始图片" not in joined
        urls = [p["image_url"]["url"] for p in image_parts]
        assert urls[0].startswith("data:image/jpeg;base64,")
        assert urls[1].startswith("data:image/png;base64,")
        # data URL 对应规范重编码结果：EXIF 转正 + 无 EXIF
        jpeg_raw = base64.b64decode(urls[0].split(",", 1)[1])
        jpeg_img = Image.open(BytesIO(jpeg_raw))
        assert jpeg_img.format == "JPEG"
        assert not jpeg_img.getexif()
        assert jpeg_img.size == (2, 4)  # orientation 6 -> 转正后尺寸互换
        png_raw = base64.b64decode(urls[1].split(",", 1)[1])
        png_img = Image.open(BytesIO(png_raw))
        assert png_img.format == "PNG"
        assert not png_img.getexif()
        assert png_img.size == (3, 3)
        # provenance 冻结供给与预处理版本
        vision_meta = result["provenance"]["vision"]
        assert vision_meta["provider_id"] == "prov-vision"
        assert vision_meta["model"] == VISION_MODEL
        assert vision_meta["preprocess_version"] == VISION_PREPROCESS_VERSION
        assert vision_meta["vision_policy"] == VISION_POLICY_SAME_TURN_IMAGES_V1
        # 请求模型为 vision 供给模型；响应 model 为服务端实际模型
        assert result["provenance"]["judge_model"] == VISION_MODEL
        assert result["model"] == "vision-actual-model"
        # 解释脱敏：固定解释，不透传模型自由文本
        assert result["explanation"] and "判定理由" not in result["explanation"]

    async def test_supply_resolved_once_per_evaluate(self, tmp_path):
        """两次独立 evaluate 各自恰解析一次（按次冻结，不跨调用缓存）。"""
        recorder: list[httpx.Request] = []
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-a", 0, _png_bytes())
        supply_stub = _VisionSupplyStub(_vision_supply())
        judge = _make_judge(
            recorder, lambda request: _chat_response(_score_payload(1)),
            image_loader=store.load,
            vision_supply_resolver=supply_stub,
            vision_authorized=_gate(None),
        )
        snapshot = _snapshot(_base_content(images=[entry]))
        await judge.evaluate(_v4_definition(), snapshot)
        await judge.evaluate(_v4_definition(), snapshot)
        assert supply_stub.calls == 2


# ---------------------------------------------------------------------------
# worker：vision 价格上界 / 预算语义 / detail_code 透传
# ---------------------------------------------------------------------------


class _FakeEvidenceStore:
    def __init__(self):
        self._snapshots: dict[str, EvidenceSnapshot] = {}

    def put(self, ref: str, snapshot: EvidenceSnapshot) -> str:
        self._snapshots[ref] = snapshot
        return ref

    async def load_snapshot(self, snapshot_ref: str) -> EvidenceSnapshot:
        return self._snapshots[snapshot_ref]


class _RecordingEvaluator:
    def __init__(self, raw: Mapping[str, Any] | None = None):
        self.raw = raw or {
            "value": 0.9,
            "model": "judge-x",
            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            "cost_usd": "0.0200",
            "explanation": "fine",
        }
        self.calls: list[dict[str, Any]] = []

    async def evaluate(self, definition, snapshot, **kwargs) -> Mapping[str, Any]:
        self.calls.append({"definition": definition, "snapshot": snapshot})
        return dict(self.raw)


class _BudgetSpyStore:
    def __init__(self, inner):
        self._inner = inner
        self.reserve_calls = 0
        self.reserve_kwargs: list[Mapping[str, Any]] = []

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def reserve_daily_budget(self, *args, **kwargs):
        self.reserve_calls += 1
        self.reserve_kwargs.append(kwargs)
        return await self._inner.reserve_daily_budget(*args, **kwargs)


def _make_worker(store, evaluator, *, evidence_store, **overrides) -> EvaluationWorker:
    defaults: dict[str, Any] = dict(
        claimant="test-worker",
        lease_seconds=30,
        heartbeat_interval_seconds=None,
        poll_interval_seconds=0.01,
        job_total_deadline_seconds=180.0,
        retry_backoff_seconds=0.0,
    )
    defaults.update(overrides)
    return EvaluationWorker(
        store,
        evaluator=evaluator,
        evidence_store=evidence_store,
        **defaults,
    )


async def _create_job(store, service, definition, *, content, evidence) -> str:
    await service.register_definition(definition)
    snapshot = EvidenceSnapshot(
        content=dict(content), redaction_version="redaction.v1"
    )
    snapshot_ref = evidence.put(f"snapshots/{uuid4().hex}", snapshot)
    target = EvaluationTarget(
        service="n-agent",
        kind="agent_run",
        subject_id=f"subject-{uuid4().hex[:6]}",
        subject_revision="rev-1",
    )
    outcome = await service.submit_sample(
        SubmitSampleRequest(
            producer_event_id=f"evt-{uuid4().hex[:12]}",
            service="n-agent",
            target=target,
            snapshot_ref=snapshot_ref,
            snapshot_hash=snapshot.content_sha256,
            definitions=(DefinitionKey(definition.definition_id, definition.version),),
            experiment_id=None,
            mode="execute",
        )
    )
    assert len(outcome.job_ids) == 1
    return outcome.job_ids[0]


async def _result_for_job(store, job_id: str) -> Mapping[str, Any]:
    rows = await store.list_current_results(limit=1000)
    matches = [r for r in rows if r["job_id"] == job_id]
    assert matches, f"result row missing for job {job_id}"
    return matches[0]


async def _wait_terminal(store, job_id: str, timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    terminal = {"succeeded", "skipped", "error", "cancelled"}
    while loop.time() < deadline:
        row = await store.get_job(job_id)
        if row["status"] in terminal:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("job did not reach terminal state in time")


@pytest.fixture
def ledger(tmp_path):
    return SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))


def _vision_job_content(*, with_images: bool = True, images: list | None = None) -> dict:
    content: dict = {
        "request": "q",
        "answer": "a",
        "subject_id": "subject-w",
        "applicability": {"agent.answer_relevance": "applicable"},
    }
    if with_images:
        content["images"] = (
            images if images is not None
            else [_marker_entry(0, "image_missing")]
        )
    return content


class TestWorkerVisionBudget:
    async def test_pure_text_snapshot_under_v4_takes_text_path(self, ledger):
        """vision 策略定义 + 纯文本快照（无 images 块）：不触发图片价格
        门——reserve 照常执行，evaluator 到达并产出数值终态（v4 在线启
        用后核心自动指标不被静默禁用）。"""
        evidence = _FakeEvidenceStore()
        spy = _BudgetSpyStore(ledger)
        evaluator = _RecordingEvaluator()
        job_id = await _create_job(
            ledger, EvaluationService(ledger, enabled=True), _v4_definition(),
            content=_vision_job_content(with_images=False), evidence=evidence,
        )
        worker = _make_worker(
            spy, evaluator, evidence_store=evidence,
            daily_budget_usd=Decimal("100"),
            per_call_cost_estimate=Decimal("0.02"),
        )
        await worker.run_once()
        await _wait_terminal(spy, job_id)
        result = await _result_for_job(spy, job_id)
        assert result["status"] == "value"
        assert result["typed_value"] == 0.9
        assert len(evaluator.calls) == 1
        assert spy.reserve_calls == 1
        # 纯文本路径按文本估价预留，不并入图片价格上界
        assert spy.reserve_kwargs[0]["usd"] == Decimal("0.06")

    async def test_price_unknown_skips_without_reserve_or_judge(
        self, ledger, tmp_path,
    ):
        """真实受控引用图片作业：价格未知 -> skipped(budget_exhausted,
        price_unknown)，不预留、不调用 Judge。"""
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-w", 0, _png_bytes())
        evidence = _FakeEvidenceStore()
        spy = _BudgetSpyStore(ledger)
        evaluator = _RecordingEvaluator()
        job_id = await _create_job(
            ledger, EvaluationService(ledger, enabled=True), _v4_definition(),
            content=_vision_job_content(images=[entry]), evidence=evidence,
        )
        worker = _make_worker(spy, evaluator, evidence_store=evidence)
        await worker.run_once()
        await _wait_terminal(spy, job_id)
        result = await _result_for_job(spy, job_id)
        assert result["status"] == "skipped"
        assert result["skip_reason"] == "budget_exhausted"
        assert result["detail_code"] == "price_unknown"
        assert evaluator.calls == []
        assert spy.reserve_calls == 0

    async def test_vision_gate_disabled_skips_capability_disabled_before_price(
        self, ledger, tmp_path,
    ):
        """部署级视觉能力关闭（四条件门拒绝 capability_disabled）：worker
        在价格门前消费同一授权门，落 skipped(evidence_missing,
        capability_disabled)，不预留预算、不调用 Judge、不误记
        price_unknown（verify 5.2）。"""
        from app.application.evaluation_capture import EvaluationCaptureCounters

        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-w", 0, _png_bytes())
        evidence = _FakeEvidenceStore()
        spy = _BudgetSpyStore(ledger)
        evaluator = _RecordingEvaluator()
        counters = EvaluationCaptureCounters()
        job_id = await _create_job(
            ledger, EvaluationService(ledger, enabled=True), _v4_definition(),
            content=_vision_job_content(images=[entry]), evidence=evidence,
        )

        async def _deny():
            return (False, "capability_disabled", None)

        worker = _make_worker(
            spy, evaluator, evidence_store=evidence,
            vision_authorized=_deny,
            counters=counters,
        )
        await worker.run_once()
        await _wait_terminal(spy, job_id)
        result = await _result_for_job(spy, job_id)
        assert result["status"] == "skipped"
        assert result["skip_reason"] == "evidence_missing"
        assert result["detail_code"] == "capability_disabled"
        assert evaluator.calls == []
        assert spy.reserve_calls == 0
        assert (
            counters.snapshot()["vision_skipped_capability_disabled"] == 1
        )

    async def test_vision_gate_allowed_falls_through_to_price_gate(
        self, ledger, tmp_path,
    ):
        """授权门通过但未注入价格上界：仍按 price_unknown 跳过（价格门
        顺序在授权门之后，不被跳过）。"""
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-w", 0, _png_bytes())
        evidence = _FakeEvidenceStore()
        spy = _BudgetSpyStore(ledger)
        evaluator = _RecordingEvaluator()
        job_id = await _create_job(
            ledger, EvaluationService(ledger, enabled=True), _v4_definition(),
            content=_vision_job_content(images=[entry]), evidence=evidence,
        )

        async def _allow():
            return (True, None, None)

        worker = _make_worker(
            spy, evaluator, evidence_store=evidence,
            vision_authorized=_allow,
        )
        await worker.run_once()
        await _wait_terminal(spy, job_id)
        result = await _result_for_job(spy, job_id)
        assert result["status"] == "skipped"
        assert result["skip_reason"] == "budget_exhausted"
        assert result["detail_code"] == "price_unknown"
        assert evaluator.calls == []
        assert spy.reserve_calls == 0

    async def test_vision_gate_error_fails_closed_policy_denied(
        self, ledger, tmp_path,
    ):
        """授权门检查异常 fail-closed 为 policy_denied，不预售不派发。"""
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-w", 0, _png_bytes())
        evidence = _FakeEvidenceStore()
        spy = _BudgetSpyStore(ledger)
        evaluator = _RecordingEvaluator()
        job_id = await _create_job(
            ledger, EvaluationService(ledger, enabled=True), _v4_definition(),
            content=_vision_job_content(images=[entry]), evidence=evidence,
        )

        async def _broken():
            raise RuntimeError("config store down")

        worker = _make_worker(
            spy, evaluator, evidence_store=evidence,
            vision_authorized=_broken,
        )
        await worker.run_once()
        await _wait_terminal(spy, job_id)
        result = await _result_for_job(spy, job_id)
        assert result["status"] == "skipped"
        assert result["skip_reason"] == "evidence_missing"
        assert result["detail_code"] == "policy_denied"
        assert evaluator.calls == []
        assert spy.reserve_calls == 0

    async def test_marker_only_images_block_not_price_gated(self, ledger):
        """vision 策略定义 + 仅采集端核验标记的 images 块（eimage:missing-*
        / detail_code 条目）：不进价格门——作业派发到 Judge，由其零成本
        skip（evidence_missing/image_missing），skip 原因不被误归属为
        price_unknown。"""
        evidence = _FakeEvidenceStore()
        evaluator = _RecordingEvaluator(raw={
            "status": "skipped",
            "skip_reason": "evidence_missing",
            "explanation": "judge-side zero-cost skip",
            "detail_code": "image_missing",
        })
        job_id = await _create_job(
            ledger, EvaluationService(ledger, enabled=True), _v4_definition(),
            content=_vision_job_content(), evidence=evidence,
        )
        worker = _make_worker(ledger, evaluator, evidence_store=evidence)
        await worker.run_once()
        await _wait_terminal(ledger, job_id)
        result = await _result_for_job(ledger, job_id)
        # 价格门未触发（无 price_unknown），Judge 被派发并落零成本 skip
        assert result["status"] == "skipped"
        assert result["skip_reason"] == "evidence_missing"
        assert result["detail_code"] == "image_missing"
        assert len(evaluator.calls) == 1

    async def test_budget_rejected_skips_with_budget_insufficient(
        self, ledger, tmp_path,
    ):
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-w", 0, _png_bytes())
        evidence = _FakeEvidenceStore()
        spy = _BudgetSpyStore(ledger)
        evaluator = _RecordingEvaluator()
        job_id = await _create_job(
            ledger, EvaluationService(ledger, enabled=True), _v4_definition(),
            content=_vision_job_content(images=[entry]), evidence=evidence,
        )
        worker = _make_worker(
            spy, evaluator, evidence_store=evidence,
            daily_budget_usd=Decimal("0.01"),
            per_call_cost_estimate=Decimal("0.02"),
            vision_price_provider=lambda: Decimal("1.00"),
        )
        await worker.run_once()
        await _wait_terminal(spy, job_id)
        result = await _result_for_job(spy, job_id)
        assert result["status"] == "skipped"
        assert result["skip_reason"] == "budget_exhausted"
        assert result["detail_code"] == "budget_insufficient"
        assert evaluator.calls == []
        assert spy.reserve_calls == 1

    async def test_price_upper_bound_joins_shared_reserve(
        self, ledger, tmp_path,
    ):
        """图片价格上界并入文本预留：usd = (文本估价 + 图片上界) × 总调用
        上限（重试共享同预留）。"""
        store = _make_image_store(tmp_path)
        entry = _save_copy(store, "subject-w", 0, _png_bytes())
        evidence = _FakeEvidenceStore()
        spy = _BudgetSpyStore(ledger)
        evaluator = _RecordingEvaluator()
        job_id = await _create_job(
            ledger, EvaluationService(ledger, enabled=True), _v4_definition(),
            content=_vision_job_content(images=[entry]), evidence=evidence,
        )
        worker = _make_worker(
            spy, evaluator, evidence_store=evidence,
            daily_budget_usd=Decimal("100"),
            per_call_cost_estimate=Decimal("0.02"),
            vision_price_provider=lambda: Decimal("1.00"),
        )
        await worker.run_once()
        await _wait_terminal(spy, job_id)
        assert evaluator.calls, "vision job should reach evaluator"
        assert spy.reserve_calls == 1
        assert spy.reserve_kwargs[0]["usd"] == Decimal("3.06")

    async def test_evaluator_detail_code_reaches_result_row(self, ledger):
        evidence = _FakeEvidenceStore()
        evaluator = _RecordingEvaluator(
            raw={
                "status": "skipped",
                "skip_reason": "evidence_missing",
                "explanation": "denied",
                "detail_code": "policy_denied",
            }
        )
        from app.domain.evaluation.models import EvaluatorDefinition as _ED

        plain_definition = _ED(
            definition_id="agent.answer_relevance",
            version="v2",
            metric_name="agent.answer_relevance",
            target_kind=("agent_run",),
            method="llm_judge",
            required_fields=("request", "answer"),
            evidence_policy="snapshot",
            output_type="number",
            range_or_categories=None,
            direction="higher_is_better",
            material_hash={},
            judge_model="judge-model-x",
            judge_params={"temperature": 0},
            timeout_seconds=60,
            budget=None,
            ci_admissible=False,
        )
        content = {
            "request": "q",
            "answer": "a",
            "applicability": {"agent.answer_relevance": "applicable"},
        }
        job_id = await _create_job(
            ledger, EvaluationService(ledger, enabled=True), plain_definition,
            content=content, evidence=evidence,
        )
        worker = _make_worker(ledger, evaluator, evidence_store=evidence)
        await worker.run_once()
        await _wait_terminal(ledger, job_id)
        result = await _result_for_job(ledger, job_id)
        assert result["status"] == "skipped"
        assert result["detail_code"] == "policy_denied"
