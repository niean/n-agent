"""评分修订 online-evidence-v1.1 的领域计分用例（plan T5 S1）。

- (a) 常量 SCORE_REVISION_ONLINE_EVIDENCE 与 score_run 修订入参/输出；
- (b) 视觉缺证分支：图像必需（冻结请求标记）但未实际提供图像/能力关闭/
  策略禁止/图片丢失/仅文本替代 → 相关性 insufficient、value=null、细分原因，
  综合分 insufficient（AC05 负例；工具契约分项照常可见）；
- (c) receipt_only：纯受理且正向受理事实 → 综合分 unscored/receipt_only；
  普通双不适用不得标 receipt_only（疑似受理缺归属为 insufficient）；
- (d) 图片核对：冻结必需图片标识 vs 实际出站摘要多重集逐调用绑定，
  少图/错图/额外图片分别缺证或越权失败，重试间不可拼接；
- (e) 修订冻结：同运行冲突 error、未知修订 error；
- (f) 旧记录缺修订按 v1 展示（AC15），v1 行为保持原样。
"""
import pytest

from app.domain.evaluation.weighted_score import (
    SCORE_REVISION_ONLINE_EVIDENCE,
    score_run,
)


def _evidence(*, tools=(), retrievals=1, drops=0, images=()):
    return {
        "answer": "answer", "contexts": ["context"] if retrievals else [],
        "tool_calls": [{"tool": name} for name in tools],
        "images": [{"ref": ref} for ref in images],
        "capture_completeness": {
            "tool_trace_count": len(tools), "retrieval_count": retrievals,
            "evidence_drops": drops,
        },
    }


def _metric(metric, value=None, status="value"):
    return {"metric_name": "agent." + metric, "status": status, "typed_value": value}


_DIALOGUE = {"execution_kind": "dialogue"}
_V11 = SCORE_REVISION_ONLINE_EVIDENCE


def _component(result, metric):
    return next(
        part for part in result["components"]
        if part["metric_name"] == metric
    )


def _vision_facts(*, required, image_ids=(), dispatches=()):
    return {
        "images_required": required,
        "required_image_ids": list(image_ids),
        "dispatches": [
            {"call_id": call_id, "sent_image_ids": list(sent)}
            for call_id, sent in dispatches
        ],
    }


def _vision_skipped_relevance(detail_code, version="v4"):
    return {
        "metric_name": "agent.answer_relevance", "status": "skipped",
        "typed_value": None, "skip_reason": "evidence_missing",
        "detail_code": detail_code,
        "definition_id": "agent.answer_relevance",
        "definition_version": version,
    }


def _task_not_applicable(version="v2", reason="not_applicable"):
    return {
        "metric_name": "agent.task_success", "status": "skipped",
        "typed_value": None, "skip_reason": reason,
        "definition_id": "agent.task_success", "definition_version": version,
    }


def _receipt_metrics(*, relevance_version="v6", snapshot_ref="a"):
    relevance = dict(
        _metric("answer_relevance", status="skipped"),
        definition_id="agent.answer_relevance",
        definition_version=relevance_version,
        skip_reason="not_applicable", snapshot_ref=snapshot_ref,
    )
    task = dict(
        _metric("task_success", status="skipped"),
        definition_id="agent.task_success", definition_version="v2",
        skip_reason="not_applicable", snapshot_ref=snapshot_ref,
    )
    return [relevance, task, _metric("tool_contract", True)]


def _receipt_evidence():
    evidence = _evidence(tools=("create_task",), retrievals=0)
    evidence["applicability"] = {
        "agent.answer_relevance": "not_applicable",
        "agent.task_success": "not_applicable",
    }
    return evidence


# ---------------------------------------------------------------------------
# (a) 常量与修订入参/输出
# ---------------------------------------------------------------------------


def test_score_revision_constant_is_online_evidence_v11():
    assert SCORE_REVISION_ONLINE_EVIDENCE == "online-evidence-v1.1"


def test_score_run_reports_requested_revision():
    result = score_run(
        [_metric("answer_relevance", .9)], _evidence(retrievals=0), _DIALOGUE,
        score_revision=_V11,
    )
    assert result["revision"] == _V11
    assert result["status"] == "value"


def test_score_run_without_revision_displays_v1():
    # 旧记录缺修订按 v1 展示（AC15）
    result = score_run(
        [_metric("answer_relevance", .9)], _evidence(retrievals=0), _DIALOGUE,
    )
    assert result["revision"] == "v1"
    assert result["status"] == "value"


# ---------------------------------------------------------------------------
# (b) 视觉缺证分支（AC05 负例）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("detail_code", [
    "capability_disabled", "policy_denied", "vision_unavailable",
    "budget_insufficient", "price_unknown",
])
def test_required_images_with_vision_gate_skip_is_insufficient(detail_code):
    """图像必需确认 + 视觉门禁跳过：相关性 insufficient、细分原因，
    综合分 insufficient、value=null；工具契约分项照常可见。"""
    result = score_run(
        [_vision_skipped_relevance(detail_code), _metric("tool_contract", True),
         _task_not_applicable()],
        _evidence(retrievals=0, images=("eimage:a",)), _DIALOGUE,
        task_evidence=_evidence(retrievals=0),
        score_revision=_V11,
        vision_facts=_vision_facts(required=True, image_ids=("eimage:a",)),
    )
    assert result["status"] == "insufficient"
    assert result["value"] is None
    relevance = _component(result, "agent.answer_relevance")
    assert relevance["status"] == "insufficient"
    assert relevance["value"] is None
    assert detail_code in relevance["reason"]
    tool = _component(result, "agent.tool_contract")
    assert tool["status"] == "value"
    assert tool["value"] == 1.0


def test_required_images_without_dispatch_credentials_is_insufficient():
    """图像必需但无派发凭据可证实实际出站：相关性缺证，综合分 insufficient。
    T6 接入真实凭据读取前，"未派发"与"凭据缺失"在领域层不可区分，统一
    保守缺证（不区分文案口径为刻意设计）。"""
    result = score_run(
        [_vision_skipped_relevance("capability_disabled"),
         _metric("tool_contract", True)],
        _evidence(retrievals=0, images=("eimage:a",)), _DIALOGUE,
        score_revision=_V11,
        vision_facts=_vision_facts(required=True, image_ids=("eimage:a",)),
    )
    assert result["status"] == "insufficient"
    relevance = _component(result, "agent.answer_relevance")
    assert relevance["status"] == "insufficient"
    assert "派发凭据" in relevance["reason"]


@pytest.mark.parametrize("required_ids", [None, [], "bad", [1, 2]])
def test_required_image_ids_malformed_is_conservative_missing(required_ids):
    """必需图片标识缺失/畸形：归属不可靠，保守按缺证处理，不升格越权。"""
    result = score_run(
        [_metric("answer_relevance", .8), _metric("tool_contract", True)],
        _evidence(retrievals=0, images=("eimage:a",)), _DIALOGUE,
        score_revision=_V11,
        vision_facts={
            "images_required": True,
            "required_image_ids": required_ids,
            "dispatches": [{"call_id": "call-1", "sent_image_ids": ["eimage:a"]}],
        },
    )
    assert result["status"] == "insufficient"
    relevance = _component(result, "agent.answer_relevance")
    assert relevance["status"] == "insufficient"
    assert "保守按缺证" in relevance["reason"]


def test_required_images_text_only_substitution_is_insufficient():
    """仅文本替代：出站派发不含任何图片 → 缺证。"""
    result = score_run(
        [_vision_skipped_relevance("capability_disabled"),
         _metric("tool_contract", True)],
        _evidence(retrievals=0, images=("eimage:a",)), _DIALOGUE,
        score_revision=_V11,
        vision_facts=_vision_facts(
            required=True, image_ids=("eimage:a",),
            dispatches=(("call-1", ()),),
        ),
    )
    assert result["status"] == "insufficient"
    relevance = _component(result, "agent.answer_relevance")
    assert relevance["status"] == "insufficient"
    assert "文本替代" in relevance["reason"]


def test_required_images_lost_is_insufficient():
    """图片丢失（出站摘要与冻结必需标识不一致）：错图按缺证处理。"""
    result = score_run(
        [_vision_skipped_relevance("capability_disabled"),
         _metric("tool_contract", True)],
        _evidence(retrievals=0, images=("eimage:a",)), _DIALOGUE,
        score_revision=_V11,
        vision_facts=_vision_facts(
            required=True, image_ids=("eimage:a",),
            dispatches=(("call-1", ("eimage:other",)),),
        ),
    )
    assert result["status"] == "insufficient"
    relevance = _component(result, "agent.answer_relevance")
    assert relevance["status"] == "insufficient"
    assert "缺证" in relevance["reason"]


def test_v11_unknown_image_necessity_is_conservatively_insufficient():
    """必要性未知保守缺证：有图片但冻结请求未判明必要性。"""
    result = score_run(
        [_metric("answer_relevance", .9), _metric("tool_contract", True)],
        _evidence(retrievals=0, images=("eimage:a",)), _DIALOGUE,
        score_revision=_V11,
        vision_facts=_vision_facts(required=None),
    )
    assert result["status"] == "insufficient"
    relevance = _component(result, "agent.answer_relevance")
    assert relevance["status"] == "insufficient"
    assert "必要性" in relevance["reason"]


def test_v11_decorative_images_and_text_follow_v1_rules():
    """装饰图（非必需）与纯文本沿用 v1 规则：视觉降级分支保持原行为。"""
    evidence = _evidence(retrievals=0, images=("eimage:a",))
    evidence["applicability"] = {"agent.task_success": "not_applicable"}
    result = score_run(
        [_vision_skipped_relevance("capability_disabled"),
         _metric("tool_contract", True), _task_not_applicable()],
        evidence, _DIALOGUE,
        task_evidence=evidence,
        score_revision=_V11,
        vision_facts=_vision_facts(required=False),
    )
    # 装饰图沿用原规则：相关性降级为不适用，其余可用指标照常计分
    assert result["status"] == "value"
    assert result["value"] == 1.0
    assert _component(result, "agent.answer_relevance")["status"] == "not_applicable"

    text_only = score_run(
        [_metric("answer_relevance", .9)], _evidence(retrievals=0), _DIALOGUE,
        score_revision=_V11,
        vision_facts=_vision_facts(required=None),
    )
    assert text_only["status"] == "value"
    assert text_only["value"] == pytest.approx(.9)


def test_v11_verified_receipt_round_skips_vision_check():
    """已核实纯受理不要求本轮完成视觉回答（受理先于视觉检查）。"""
    result = score_run(
        _receipt_metrics(), _receipt_evidence(), _DIALOGUE,
        task_evidence=_receipt_evidence(),
        score_revision=_V11,
        receipt_fact={"task_created": True, "execution_delivered": False},
        vision_facts=_vision_facts(required=True, image_ids=("eimage:a",)),
    )
    assert result["status"] == "unscored"
    assert result["reason"] == "receipt_only"


# ---------------------------------------------------------------------------
# (b 补充，plan-261222 T27) 等待/故障原始状态不被两处视觉降级分支掩盖
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw_status,expected", [
    ("error", "error"),
    ("pending", "pending"),
    # queued/running 属等待态，经 _component_status 等待态归并映射 pending
    ("queued", "pending"),
    ("running", "pending"),
])
def test_v11_no_vision_facts_keeps_raw_waiting_or_error(raw_status, expected):
    """无派发凭据（vision_facts=None，store 无派发行 fail-soft）走
    "必要性未知保守缺证"分支时，相关性原始 error/pending/queued/running
    不得被系统性改写为 insufficient：spec 第 4 节"错误、缺证或等待依次
    返回 error、insufficient、pending，禁止补零"。"""
    result = score_run(
        [_metric("answer_relevance", status=raw_status),
         _metric("tool_contract", True)],
        _evidence(retrievals=0, images=("eimage:a",)), _DIALOGUE,
        score_revision=_V11,
        vision_facts=None,
    )
    assert result["status"] == expected
    assert result["value"] is None
    relevance = _component(result, "agent.answer_relevance")
    assert relevance["status"] == expected
    assert relevance["value"] is None


@pytest.mark.parametrize("raw_status", ["queued", "running"])
def test_v11_dispatch_missing_keeps_waiting_pending(raw_status):
    """图像必需但派发凭据为空（缺证降级分支）时，相关性原始
    queued/running 属等待态，组件归并映射 pending，不被改写为
    insufficient（T14 已保留 error/pending，本例补等待态）。"""
    result = score_run(
        [_metric("answer_relevance", status=raw_status),
         _metric("tool_contract", True)],
        _evidence(retrievals=0, images=("eimage:a",)), _DIALOGUE,
        score_revision=_V11,
        vision_facts=_vision_facts(
            required=True, image_ids=("eimage:a",), dispatches=(),
        ),
    )
    assert result["status"] == "pending"
    assert result["value"] is None
    relevance = _component(result, "agent.answer_relevance")
    assert relevance["status"] == "pending"
    assert relevance["value"] is None


# ---------------------------------------------------------------------------
# (c) receipt_only
# ---------------------------------------------------------------------------


def test_verified_receipt_with_positive_fact_is_receipt_only():
    """纯受理且正向受理事实（冻结受理事件关联已创建任务且本轮无执行交付）
    → 综合分 unscored、value=null、reason=receipt_only。"""
    result = score_run(
        _receipt_metrics(), _receipt_evidence(), _DIALOGUE,
        task_evidence=_receipt_evidence(),
        score_revision=_V11,
        receipt_fact={"task_created": True, "execution_delivered": False},
    )
    assert result["status"] == "unscored"
    assert result["value"] is None
    assert result["reason"] == "receipt_only"
    assert result["revision"] == _V11
    # 受理作业与工具契约照常记录
    assert _component(result, "agent.tool_contract")["status"] == "value"


def test_receipt_like_without_positive_fact_is_insufficient():
    """普通双不适用不得标 receipt_only：疑似受理但归属缺失 → insufficient，
    不能仅靠工具得分。"""
    result = score_run(
        _receipt_metrics(), _receipt_evidence(), _DIALOGUE,
        task_evidence=_receipt_evidence(),
        score_revision=_V11,
        receipt_fact=None,
    )
    assert result["status"] == "insufficient"
    assert result.get("reason") != "receipt_only"
    assert _component(result, "agent.answer_relevance")["status"] == "insufficient"
    assert _component(result, "agent.tool_contract")["status"] == "value"


def test_receipt_fact_with_execution_delivery_is_not_receipt_only():
    """本轮已有执行交付时不按纯受理处理：缺失归属 → insufficient。"""
    result = score_run(
        _receipt_metrics(), _receipt_evidence(), _DIALOGUE,
        task_evidence=_receipt_evidence(),
        score_revision=_V11,
        receipt_fact={"task_created": True, "execution_delivered": True},
    )
    assert result["status"] == "insufficient"
    assert result.get("reason") != "receipt_only"


def test_v1_receipt_keeps_legacy_scoring():
    """v1 保持原样：同快照双跳过仍按旧口径把相关性排除并照常计分。"""
    result = score_run(
        _receipt_metrics(), _receipt_evidence(), _DIALOGUE,
        task_evidence=_receipt_evidence(),
        score_revision=None,
    )
    assert result["status"] == "value"
    assert result["value"] == 1.0
    assert result.get("reason") is None


# ---------------------------------------------------------------------------
# (d) 图片核对：逐调用绑定
# ---------------------------------------------------------------------------


def test_image_dispatch_exact_match_scores_relevance():
    """出站摘要多重集与冻结必需图片一致：相关性照常计分。"""
    result = score_run(
        [_metric("answer_relevance", .8), _metric("tool_contract", True)],
        _evidence(retrievals=0, images=("eimage:a", "eimage:b")), _DIALOGUE,
        score_revision=_V11,
        vision_facts=_vision_facts(
            required=True, image_ids=("eimage:a", "eimage:b"),
            dispatches=(("call-1", ("eimage:a", "eimage:b")),),
        ),
    )
    assert result["status"] == "value"
    assert result["value"] == pytest.approx(.8)
    assert _component(result, "agent.answer_relevance")["status"] == "value"


def test_image_dispatch_missing_image_is_insufficient():
    result = score_run(
        [_metric("answer_relevance", .8), _metric("tool_contract", True)],
        _evidence(retrievals=0, images=("eimage:a", "eimage:b")), _DIALOGUE,
        score_revision=_V11,
        vision_facts=_vision_facts(
            required=True, image_ids=("eimage:a", "eimage:b"),
            dispatches=(("call-1", ("eimage:a",)),),
        ),
    )
    assert result["status"] == "insufficient"
    relevance = _component(result, "agent.answer_relevance")
    assert relevance["status"] == "insufficient"
    assert "缺证" in relevance["reason"]


def test_image_dispatch_extra_image_is_unauthorized_error():
    """额外图片视为越权外发风险：综合分 error。"""
    result = score_run(
        [_metric("answer_relevance", .8), _metric("tool_contract", True)],
        _evidence(retrievals=0, images=("eimage:a",)), _DIALOGUE,
        score_revision=_V11,
        vision_facts=_vision_facts(
            required=True, image_ids=("eimage:a",),
            dispatches=(("call-1", ("eimage:a", "eimage:extra",)),),
        ),
    )
    assert result["status"] == "error"
    assert result.get("reason") == "image_dispatch_unauthorized"


def test_image_dispatch_retries_are_not_merged():
    """重试间不可拼接：两次尝试各缺不同图片，合并视为齐全的拼接被拒绝。"""
    result = score_run(
        [_metric("answer_relevance", .8), _metric("tool_contract", True)],
        _evidence(retrievals=0, images=("eimage:a", "eimage:b")), _DIALOGUE,
        score_revision=_V11,
        vision_facts=_vision_facts(
            required=True, image_ids=("eimage:a", "eimage:b"),
            dispatches=(("call-1", ("eimage:a",)), ("call-2", ("eimage:b",))),
        ),
    )
    assert result["status"] == "insufficient"
    relevance = _component(result, "agent.answer_relevance")
    assert relevance["status"] == "insufficient"


# ---------------------------------------------------------------------------
# (e) 修订冻结：冲突与未知修订
# ---------------------------------------------------------------------------


def test_revision_conflict_is_error():
    result = score_run(
        [_metric("answer_relevance", .9)], _evidence(retrievals=0), _DIALOGUE,
        score_revision=_V11, revision_conflict=True,
    )
    assert result["status"] == "error"
    assert result["value"] is None
    assert result["reason"] == "revision_conflict"


def test_unknown_revision_is_error():
    result = score_run(
        [_metric("answer_relevance", .9)], _evidence(retrievals=0), _DIALOGUE,
        score_revision="online-evidence-v9",
    )
    assert result["status"] == "error"
    assert result["value"] is None
    assert result["reason"] == "revision_unknown"


# ---------------------------------------------------------------------------
# (f) 旧记录缺修订按 v1 展示（AC15）：v1 行为保持原样
# ---------------------------------------------------------------------------


def test_v1_multimodal_fallback_kept_for_legacy_records():
    evidence = _evidence(retrievals=0, images=("eimage:copy",))
    evidence["applicability"] = {"agent.task_success": "not_applicable"}
    result = score_run(
        [_vision_skipped_relevance("capability_disabled"),
         _metric("tool_contract", True), _task_not_applicable()],
        evidence, _DIALOGUE, task_evidence=evidence,
    )
    assert result["status"] == "value"
    assert result["value"] == 1.0
    assert result["revision"] == "v1"
    assert _component(result, "agent.answer_relevance")["status"] == "not_applicable"


def test_v11_receipt_and_vision_preserve_error_and_pending():
    """保留 error/pending：v1.1 下作业执行失败仍报 error、进行中报 pending。"""
    error = score_run(
        [_metric("answer_relevance", status="error"), _metric("tool_contract", True)],
        _evidence(retrievals=0), _DIALOGUE, score_revision=_V11,
        vision_facts=_vision_facts(required=False),
    )
    assert error["status"] == "error"
    pending = score_run(
        [_metric("answer_relevance", status="pending"), _metric("tool_contract", True)],
        _evidence(retrievals=0), _DIALOGUE, score_revision=_V11,
        vision_facts=_vision_facts(required=False),
    )
    assert pending["status"] == "pending"


# ---------------------------------------------------------------------------
# (b 补充，plan-261222 T14) 视觉降级不掩盖相关性原始 error/pending
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw_status,expected", [
    ("error", "error"),
    ("pending", "pending"),
])
def test_v11_required_images_missing_keeps_raw_error_and_pending(
    raw_status, expected,
):
    """图像必需且缺证（走降级分支）时，相关性原始 error/pending 保留为
    综合状态：spec 第 4 节"其余必需项有错误、缺证或等待时依次返回
    error、insufficient、pending"，禁止被降级系统性改写为 insufficient。"""
    result = score_run(
        [_metric("answer_relevance", status=raw_status),
         _metric("tool_contract", True)],
        _evidence(retrievals=0, images=("eimage:a",)), _DIALOGUE,
        score_revision=_V11,
        vision_facts=_vision_facts(required=True, image_ids=("eimage:a",)),
    )
    assert result["status"] == expected
    assert result["value"] is None
    relevance = _component(result, "agent.answer_relevance")
    assert relevance["status"] == expected
    assert relevance["value"] is None


# ---------------------------------------------------------------------------
# (g) 任务内部机制轮（task_worker/task_judge）：unscored/task_internal
# ---------------------------------------------------------------------------


def _task_internal_run(kind):
    return {
        "execution_kind": kind, "task_run_id": 611,
        "session_id": "s", "business_owner_deleted_at": None,
    }


@pytest.mark.parametrize("kind", ["task_worker", "task_judge"])
def test_task_internal_runs_are_unscored(kind):
    """任务内部机制轮的综合分为 unscored/task_internal：任务质量的权威
    评估经任务终态链产出（目标是任务本身），本 run 样本不承载
    task_success 值，不得以"证据不足"阻断展示，也不作为交付参与均值。"""
    result = score_run(
        [_metric("answer_relevance", 1.0), _metric("tool_contract", True)],
        _evidence(), _task_internal_run(kind), score_revision=_V11,
    )
    assert result["status"] == "unscored"
    assert result["value"] is None
    assert result["reason"] == "task_internal"
    assert result["revision"] == _V11
    assert result["components"] == []


def test_task_internal_run_reports_revision_conflict():
    """修订冲突优先于任务内部判定（fail-closed 顺序不变）。"""
    result = score_run(
        [_metric("answer_relevance", 1.0)], _evidence(),
        _task_internal_run("task_worker"),
        score_revision=_V11, revision_conflict=True,
    )
    assert result["status"] == "error"
    assert result["reason"] == "revision_conflict"


def test_task_internal_run_reports_unknown_revision():
    """未知修订优先于任务内部判定（fail-closed 顺序不变）。"""
    result = score_run(
        [_metric("answer_relevance", 1.0)], _evidence(),
        _task_internal_run("task_judge"),
        score_revision="future-revision",
    )
    assert result["status"] == "error"
    assert result["reason"] == "revision_unknown"


def test_dialogue_run_not_marked_task_internal():
    """普通对话轮不受任务内部判定影响，照常计分。"""
    result = score_run(
        [_metric("answer_relevance", 1.0), _metric("tool_contract", True)],
        _evidence(retrievals=0), _DIALOGUE, score_revision=_V11,
    )
    assert result["status"] == "value"


# ---------------------------------------------------------------------------
# (h) 任务终态快照样本：任务指标为唯一权威口径，其余指标显式不适用
# ---------------------------------------------------------------------------


def _terminal_evidence(*, verified=True):
    return {
        "task_facts": {"status": "succeeded"},
        "verification_scope": "status_only",
        "side_effect_evidence": {
            "expected": ["terminal_success"],
            "verified": ["terminal_success"] if verified else [],
        },
        "applicability": {"agent.task_success": "applicable"},
    }


def _terminal_metrics(*, task_value):
    task = dict(_metric("task_success", task_value), definition_id="agent.task_success")
    return [
        task,
        dict(_metric("answer_relevance", status="skipped"), skip_reason="evidence_missing"),
        dict(_metric("answer_faithfulness", status="skipped"), skip_reason="evidence_missing"),
        dict(_metric("tool_contract", status="skipped"), skip_reason="evidence_missing"),
    ]


def test_terminal_evidence_snapshot_scores_task_only():
    """终态快照仅承载任务终态证据：综合分 = task_success 值，其余指标
    显式不适用（不得按缺证阻断为"证据不足"）。"""
    result = score_run(
        _terminal_metrics(task_value=True), _terminal_evidence(), {},
        score_revision=_V11,
    )
    assert result["status"] == "value"
    assert result["value"] == 1.0
    assert result["components"] != []
    for metric in ("agent.answer_relevance", "agent.answer_faithfulness",
                   "agent.tool_contract"):
        part = _component(result, metric)
        assert part["status"] == "not_applicable", metric
        assert part["reason"], metric


def test_terminal_evidence_snapshot_beats_task_internal_round():
    """终态快照绑定真实执行 run（task_worker）时不被任务内部轮判定遮蔽：
    终态判分是任务质量唯一权威口径，优先于 task_internal 早退分支——
    否则终态样本综合分恒 unscored/task_internal，终态链权威判分在
    run-scores/会话综合分中永久不可见。"""
    result = score_run(
        _terminal_metrics(task_value=True), _terminal_evidence(),
        _task_internal_run("task_worker"),
        score_revision=_V11,
    )
    assert result["status"] == "value"
    assert result["value"] == 1.0
    assert "reason" not in result or result.get("reason") != "task_internal"


def test_task_internal_regular_samples_still_unscored():
    """任务内部轮的常规样本（无终态证据键）仍按 task_internal 不参与均值。"""
    result = score_run(
        [_metric("answer_relevance", 1.0)], _evidence(retrievals=0),
        _task_internal_run("task_worker"),
        score_revision=_V11,
    )
    assert result["status"] == "unscored"
    assert result["reason"] == "task_internal"


def test_terminal_evidence_failed_task_scores_zero():
    """终态判分 false（交付未成功）：综合分 value 0.0，不是缺证。"""
    result = score_run(
        _terminal_metrics(task_value=False), _terminal_evidence(verified=False),
        {}, score_revision=_V11,
    )
    assert result["status"] == "value"
    assert result["value"] == 0.0


def test_regular_snapshot_inference_unchanged():
    """普通快照（无终态证据键）不触发终态专用口径，维持既有推理。"""
    result = score_run(
        [_metric("answer_relevance", 1.0), _metric("tool_contract", True)],
        _evidence(retrievals=0), _DIALOGUE, score_revision=_V11,
    )
    assert result["status"] == "value"
