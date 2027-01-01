"""Read-only composite scores from online evaluation facts."""
from __future__ import annotations

from collections import Counter
from math import fsum
from types import MappingProxyType
from typing import Any, Mapping, Sequence

from app.domain.evaluation.state import APPLICABILITY_CONSUMED_VERSIONS

SCORE_WEIGHTS = MappingProxyType({
    "agent.answer_relevance": 30,
    "agent.answer_faithfulness": 35,
    "agent.task_success": 25,
    "agent.tool_contract": 10,
})
_BOOLEAN_METRICS = {"agent.task_success", "agent.tool_contract"}
_TASK_BINDINGS = ("task_run_id", "schedule_execution_id", "delegation_member_id")
_STARTED_TERMINAL_STATES = {"completed", "failed", "cancelled", "interrupted"}
_NOT_APPLICABLE = {
    "agent.answer_relevance": "运行没有回答",
    "agent.answer_faithfulness": "运行未使用检索",
    "agent.task_success": "普通问答没有可验证的副作用要求",
    "agent.tool_contract": "运行未调用工具",
}
_TASK_METRIC = "agent.task_success"
_TASK_DIALOGUE_REASON = "本轮为对话或任务受理，不评价任务执行结果"
_MULTIMODAL_VISION_SKIP_CODES = frozenset({
    "capability_disabled", "policy_denied", "vision_unavailable",
    "price_unknown", "budget_insufficient",
})
_MULTIMODAL_RELEVANCE_REASON = "多模态视觉评估不可用，已按其余可用指标计分"
# 视觉降级分支保留的原始分项状态集合（plan-261222 T27）：等待/故障类
# 非 value 非 insufficient 类终态；降级分支不覆盖组件状态，与
# _component_status 的等待态归并（queued/running/pending → pending）一致
_PRESERVED_RAW_STATUSES = frozenset({"error", "pending", "queued", "running"})
_TASK_SKIP_REASONS = {"v1": "evidence_missing", "v2": "not_applicable"}
_APPLICABILITY_STATUSES = {"applicable", "not_applicable", "unknown"}
_LEGACY = object()

# 评分修订（plan-261222 T5，spec 第 4 节）：显式综合分修订。v1 = 旧记录缺
# 字段的兼容展示口径；online-evidence-v1.1 = 新采集默认修订（视觉缺证与
# 纯受理两处纠偏）。未知修订及同运行修订冲突报 error；修订在同一运行首次
# 采集时冻结，分项、迟到结果和重试继承。
SCORE_REVISION_ONLINE_EVIDENCE = "online-evidence-v1.1"
SCORE_REVISION_V1 = "v1"
KNOWN_SCORE_REVISIONS = frozenset({
    SCORE_REVISION_V1,
    SCORE_REVISION_ONLINE_EVIDENCE,
})
# 综合分状态原因码（API composite 附 revision/reason，HTTP/UI 不重新计分）
_RECEIPT_ONLY_REASON = "receipt_only"
_TASK_INTERNAL_REASON = "task_internal"
# 任务终态快照的专用证据键（task_facts/verification_scope 仅由终态链产出）
_TERMINAL_EVIDENCE_KEYS = ("task_facts", "verification_scope")
_TERMINAL_ONLY_REASON = "任务终态样本仅承载任务终态证据，该指标不适用"
_REVISION_CONFLICT_REASON = "revision_conflict"
_REVISION_UNKNOWN_REASON = "revision_unknown"
_IMAGE_UNAUTHORIZED_REASON = "image_dispatch_unauthorized"


def coverage_run_ids(runs: Sequence[Mapping[str, Any]]) -> set[str]:
    return {
        run["id"] for run in runs
        if run.get("id") and run.get("started_at") is not None
        and run.get("status") in _STARTED_TERMINAL_STATES
        and run.get("business_owner_deleted_at") is None
    }


def _applicability(
    evidence: Mapping[str, Any], run: Mapping[str, Any]
) -> dict[str, bool | None]:
    completeness = evidence.get("capture_completeness")
    if not isinstance(completeness, Mapping):
        completeness = {}
    complete = completeness.get("evidence_drops") == 0
    captured_calls = evidence.get("tool_calls")
    calls = captured_calls if isinstance(captured_calls, list) else []
    tool_names = [
        call["tool"] for call in calls
        if isinstance(call, Mapping) and isinstance(call.get("tool"), str)
    ]
    tools = set(tool_names)
    tool_count = completeness.get("tool_trace_count")
    tools_complete = (
        complete and isinstance(captured_calls, list) and tool_count == len(calls)
        and (run.get("tool_call_count") or 0) <= len(calls)
        and len(tool_names) == len(calls)
    )
    used_tools = bool(tools or tool_count or run.get("tool_call_count"))
    has_context = bool(evidence.get("contexts"))
    retrieval_count = completeness.get("retrieval_count")
    used_retrieval = has_context or bool(retrieval_count) or "search_knowledge" in tools
    expected_effects = bool(evidence.get("side_effect_evidence") or evidence.get("expected_side_effects"))
    task_bound = any(run.get(key) is not None for key in _TASK_BINDINGS)
    answer = evidence.get("answer", evidence.get("final_answer"))
    return {
        "agent.answer_relevance": bool(answer.strip()) if isinstance(answer, str) else None,
        "agent.answer_faithfulness": (
            True if used_retrieval else False
            if complete and retrieval_count == 0 and tools_complete else None
        ),
        "agent.task_success": (
            True if expected_effects or task_bound else False
            if run.get("execution_kind") == "dialogue" and tools_complete
            and tools <= {"search_knowledge"} else None
        ),
        "agent.tool_contract": True if used_tools else False if tools_complete else None,
    }


def _has_side_effect_evidence(evidence: Mapping[str, Any] | None) -> bool:
    return isinstance(evidence, Mapping) and bool(
        evidence.get("side_effect_evidence")
        or evidence.get("expected_side_effects")
    )


def _task_applicability_entry(
    task_evidence: Mapping[str, Any] | None,
) -> tuple[str, str | None]:
    """读取任务指标同源快照的显式适用性条目。

    返回 (state, verdict)：state 为 missing（无快照/旧格式/无条目）、
    valid（合法三态判定）或 invalid（非法条目）。
    """
    if not isinstance(task_evidence, Mapping):
        return "missing", None
    block = task_evidence.get("applicability")
    if not isinstance(block, Mapping) or _TASK_METRIC not in block:
        return "missing", None
    entry = block[_TASK_METRIC]
    if isinstance(entry, str):
        return ("valid", entry) if entry in _APPLICABILITY_STATUSES else ("invalid", None)
    if not isinstance(entry, Mapping):
        return "invalid", None
    if set(entry) - {"applicability", "detail"}:
        return "invalid", None
    verdict = entry.get("applicability")
    if not isinstance(verdict, str) or verdict not in _APPLICABILITY_STATUSES:
        return "invalid", None
    if "detail" in entry:
        detail = entry["detail"]
        if not isinstance(detail, str) or not detail:
            return "invalid", None
    return "valid", verdict


def _normalized_skip_reason(result: Mapping[str, Any]) -> Any:
    reason = result.get("skip_reason")
    return getattr(reason, "value", reason)


def _task_applicability(
    evidence: Mapping[str, Any],
    task_evidence: Mapping[str, Any] | None,
    run: Mapping[str, Any],
    result: Mapping[str, Any],
    *,
    task_evidence_verified: bool = True,
) -> tuple[Any, str | None]:
    """任务指标适用性：正向证据优先，其次按同源显式判定处理任务对话跳过。

    返回 (_LEGACY, None) 表示沿用原推断；否则返回 (True/False/None, 覆盖原因)。
    """
    entry_state, verdict = _task_applicability_entry(task_evidence)
    task_bound = any(run.get(key) is not None for key in _TASK_BINDINGS)
    if (
        task_bound
        or _has_side_effect_evidence(evidence)
        or _has_side_effect_evidence(task_evidence)
        or (entry_state == "valid" and verdict == "applicable")
    ):
        return True, None
    if not task_evidence_verified:
        return _LEGACY, None
    local_dialogue = (
        isinstance(run, Mapping)
        and run.get("execution_kind") == "dialogue"
        and run.get("business_owner_deleted_at") is None
    )
    if not local_dialogue or entry_state == "missing":
        return _LEGACY, None
    status = result.get("status")
    version = result.get("definition_version")
    builtin_skipped = (
        result.get("definition_id") == _TASK_METRIC
        and version in _TASK_SKIP_REASONS
        and status == "skipped"
    )
    if entry_state == "invalid":
        if builtin_skipped:
            return None, None
        if status in {"error", "queued", "running", "pending", "value"}:
            return True, None
        return _LEGACY, None
    if verdict == "not_applicable":
        if status == "skipped":
            if not builtin_skipped:
                return _LEGACY, None
            if _normalized_skip_reason(result) == _TASK_SKIP_REASONS[version]:
                return False, _TASK_DIALOGUE_REASON
            return None, None
        if status in {"error", "queued", "running", "pending", "value"}:
            return True, None
        return _LEGACY, None
    if verdict == "unknown":
        if builtin_skipped:
            return None, None
        if status in {"error", "queued", "running", "pending", "value"}:
            return True, None
        return _LEGACY, None
    return _LEGACY, None


def _component_status(
    metric: str, result: Mapping[str, Any], applicable: bool | None
) -> tuple[str, float | None]:
    if applicable is False:
        return "not_applicable", None
    if applicable is None:
        return "insufficient", None
    status = result.get("status")
    if status == "error":
        return "error", None
    value = result.get("typed_value")
    if status == "value":
        if metric in _BOOLEAN_METRICS and isinstance(value, bool):
            return "value", float(value)
        if metric not in _BOOLEAN_METRICS and type(value) in (int, float) and 0 <= value <= 1:
            return "value", float(value)
    if applicable and status in ("queued", "running", "pending"):
        return "pending", None
    return "insufficient", None


def _component_reason(
    metric: str, status: str, applicable: bool | None,
    result: Mapping[str, Any], evidence: Mapping[str, Any],
    reason_override: str | None = None,
) -> str | None:
    if status == "not_applicable":
        return reason_override or _NOT_APPLICABLE[metric]
    if status == "pending":
        return "评估作业尚未完成"
    if status == "error":
        return "评估作业执行失败"
    if status != "insufficient":
        return None
    # 显式细分原因（视觉缺证/受理归属等）优先于通用缺证文案
    if reason_override:
        return reason_override
    if applicable is None:
        return "缺少判断该指标是否适用的证据"
    if metric == "agent.answer_faithfulness" and not evidence.get("contexts"):
        return "使用了检索，但缺少可评估的检索原文"
    if metric == "agent.task_success" and not evidence.get("side_effect_evidence"):
        return "缺少可验证的任务结果证据"
    if result.get("status") == "skipped":
        return "该检查已跳过，缺少可计入综合分的结果"
    return "尚无可计入综合分的结果"


def _receipt_pattern(facts: Mapping[str, Mapping[str, Any]], task_evidence: Mapping[str, Any] | None,
                     task_decision: Any) -> bool:
    """受理回执形态：与受理轮任务判定同源的内置相关性跳过，不从回答猜测。"""
    metric = "agent.answer_relevance"
    result = facts.get(metric, {})
    ref = result.get("snapshot_ref")
    block = task_evidence.get("applicability") if task_evidence else None
    return (
        task_decision is False
        and isinstance(ref, str) and bool(ref)
        and ref == facts.get(_TASK_METRIC, {}).get("snapshot_ref")
        and result.get("definition_id") == metric
        and result.get("definition_version") in APPLICABILITY_CONSUMED_VERSIONS[metric]
        and result.get("status") == "skipped"
        and _normalized_skip_reason(result) == "not_applicable"
        and isinstance(block, Mapping) and block.get(metric) == "not_applicable"
    )


def _positive_receipt_fact(receipt_fact: Mapping[str, Any] | None) -> bool:
    """受理正向事实：冻结受理事件关联已创建任务，且本轮无执行交付。"""
    return (
        isinstance(receipt_fact, Mapping)
        and receipt_fact.get("task_created") is True
        and receipt_fact.get("execution_delivered") is False
    )


def _image_dispatch_verdict(
    vision_facts: Mapping[str, Any],
) -> tuple[str, str | None]:
    """逐调用绑定核对：以最后一次实际组装出站请求时的图片摘要多重集为
    准，按调用 ID 绑定被采用的 Judge 结果。

    T6 接入实际派发凭据读取前的保守判定口径（刻意设计，不因 T6 未接入
    而放宽）：本函数只依据应用层传入的派发事实计算——
    - dispatches 缺失/空表示"无派发凭据可证实图片实际出站"，按缺证处理，
      不区分业务侧"未派发"与"凭据读取缺失"（应用层注入真实凭据后两种
      情形在事实层不可区分，缺证结论一致）；
    - 事实形状（images_required/required_image_ids/dispatches）由应用层
      保证；required_image_ids 缺失或畸形时归属不可靠，保守按缺证处理，
      不升格为越权 error。

    每个派发调用的出站摘要多重集须与冻结必需图片标识完全一致：
    - 少图/错图 → 缺证（重试间不可拼接，不跨调用合并）；
    - 必需图片全部出站且仍有超集图片 → 越权外发风险（error）；
    - 全部调用一致 → 通过。
    """
    required_raw = vision_facts.get("required_image_ids")
    required = (
        [item for item in required_raw if isinstance(item, str)]
        if isinstance(required_raw, (list, tuple)) else []
    )
    dispatches_raw = vision_facts.get("dispatches")
    dispatches = (
        [item for item in dispatches_raw if isinstance(item, Mapping)]
        if isinstance(dispatches_raw, (list, tuple)) else []
    )
    if not required:
        # 必需图片标识缺失或畸形：归属不可靠，保守缺证，不判越权
        return "missing", "必需图片标识缺失或畸形，保守按缺证处理"
    if not dispatches:
        return "missing", (
            "图像必需但无派发凭据可证实图片实际出站，缺少可计入的视觉证据"
        )
    required_counts = Counter(required)
    has_unauthorized = False
    has_missing = False
    all_empty = True
    for dispatch in dispatches:
        sent_raw = dispatch.get("sent_image_ids")
        sent = (
            [item for item in sent_raw if isinstance(item, str)]
            if isinstance(sent_raw, (list, tuple)) else []
        )
        if sent:
            all_empty = False
        sent_counts = Counter(sent)
        # 少图/错图均缺证（必需图片未实际出站）；仅当必需图片全部出站且
        # 仍有超集图片时按越权外发风险处理
        if required_counts - sent_counts:
            has_missing = True
        elif sent_counts - required_counts:
            has_unauthorized = True
    if has_unauthorized:
        return "unauthorized", "出站图片超出冻结必需标识，存在越权外发风险"
    if has_missing:
        if all_empty:
            return "missing", "仅提供文本替代，未实际发送必需图片，视觉证据缺证"
        return "missing", (
            "必需图片与实际出站摘要不一致，视觉证据缺证（重试间不可拼接）"
        )
    return "ok", None


def score_run(
    metrics: Sequence[Mapping[str, Any]],
    evidence: Mapping[str, Any] | None,
    run: Mapping[str, Any] | None,
    *,
    task_evidence: Mapping[str, Any] | None = None,
    task_evidence_verified: bool = True,
    score_revision: str | None = None,
    revision_conflict: bool = False,
    receipt_fact: Mapping[str, Any] | None = None,
    vision_facts: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """综合分计分（v1 兼容 + online-evidence-v1.1 修订）。

    - score_revision=None：旧记录缺修订，按 v1 展示，行为保持原样；
    - online-evidence-v1.1：先判归属冲突 error，再核实纯受理（须有正向
      受理事实，疑似受理缺归属为 insufficient），其余运行在旧视觉降级前
      检查必需图片（必要性未知保守缺证，装饰图和文本沿用原规则；降级不
      掩盖相关性原始 error/pending）；
    - 任务内部机制轮（execution_kind=task_worker/task_judge）：综合分
      unscored/task_internal（任务质量经任务终态链单独评估，不作为交付
      参与均值）；
    - 任务终态快照样本（task_facts/verification_scope 专用证据形态）：
      task_success 为唯一权威口径，其余指标显式不适用，综合分 = 终态
      判分值；
    - 保留 error/pending；未知修订及同运行修订冲突报 error。

    派发事实（receipt_fact/vision_facts）由应用层按运行加载传入，领域层
    只根据传入事实计算（T6 接实际派发凭据读取）。
    """
    if score_revision is not None and score_revision not in KNOWN_SCORE_REVISIONS:
        return {
            "status": "error", "value": None, "revision": score_revision,
            "reason": _REVISION_UNKNOWN_REASON, "components": [],
        }
    if revision_conflict:
        return {
            "status": "error", "value": None,
            "revision": score_revision or SCORE_REVISION_V1,
            "reason": _REVISION_CONFLICT_REASON, "components": [],
        }
    revision = score_revision or SCORE_REVISION_V1
    revision_v11 = score_revision == SCORE_REVISION_ONLINE_EVIDENCE
    run = run or {}
    if (
        run.get("execution_kind") in ("task_worker", "task_judge")
        and _TERMINAL_EVIDENCE_KEYS[0] not in evidence
        and _TERMINAL_EVIDENCE_KEYS[1] not in evidence
    ):
        # 任务内部机制轮（受理执行 / 判分 fork）的常规样本：任务质量的
        # 权威评估经任务终态链单独产出（目标是任务本身），本 run 样本不
        # 承载 task_success 值，capture 侧对常规采样恒跳过任务指标——若
        # 沿用 task_bound 正向改判将永久"证据不足"。与 receipt_only 同构
        # 按 unscored 展示并排除会话均值；修订冲突 / 未知修订仍优先
        # fail-closed（上方分支）。终态快照样本（task_facts/
        # verification_scope 专用证据形态）不受本分支遮蔽——它是终态链
        # 权威判分本体，综合分 = 终态判分值（下方终态专用分支）。
        return {
            "status": "unscored", "value": None, "revision": revision,
            "reason": _TASK_INTERNAL_REASON, "components": [],
        }
    facts = {row["metric_name"]: row for row in metrics}
    evidence = evidence or {}
    applicability = _applicability(evidence, run)
    task_decision, task_reason = _task_applicability(
        evidence, task_evidence, run, facts.get(_TASK_METRIC, {}),
        task_evidence_verified=task_evidence_verified,
    )
    if task_decision is not _LEGACY:
        applicability[_TASK_METRIC] = task_decision
    reasons = {_TASK_METRIC: task_reason}
    if _TERMINAL_EVIDENCE_KEYS[0] in evidence or _TERMINAL_EVIDENCE_KEYS[1] in evidence:
        # 任务终态快照（终态链专用证据形态，无回答/检索/工具调用）：任务
        # 指标是唯一权威口径（终态判分），其余指标显式不适用，不得按缺证
        # 推理阻断为"证据不足"。快照自带 applicability 块仅含 task_success，
        # 与本口径一致。
        for metric in SCORE_WEIGHTS:
            if metric == _TASK_METRIC:
                continue
            applicability[metric] = False
            reasons[metric] = _TERMINAL_ONLY_REASON
    receipt_pattern = _receipt_pattern(facts, task_evidence, task_decision)
    receipt_verified = False
    if receipt_pattern and not revision_v11:
        # v1 保持原样：同源内置跳过即排除相关性并照常计分
        applicability["agent.answer_relevance"] = False
        reasons["agent.answer_relevance"] = "本轮仅为任务受理回执，不评价回答相关性"
    elif receipt_pattern and revision_v11:
        if _positive_receipt_fact(receipt_fact):
            # 已核实纯受理：综合分 unscored/receipt_only，不要求完成视觉回答
            applicability["agent.answer_relevance"] = False
            reasons["agent.answer_relevance"] = "本轮仅为任务受理回执，不评价回答相关性"
            receipt_verified = True
        else:
            # 疑似受理但归属缺失：insufficient，不能仅靠工具得分
            applicability["agent.answer_relevance"] = None
            reasons["agent.answer_relevance"] = (
                "疑似任务受理回执，但缺少受理正向事实，无法核实归属"
            )
    # v1.1 视觉核对：在旧视觉降级前检查必需图片；装饰图与文本沿用原规则
    image_verdict: str | None = None
    vision: Mapping[str, Any] = (
        vision_facts if isinstance(vision_facts, Mapping) else {}
    )
    images_required = vision.get("images_required")
    has_images = bool(evidence.get("images"))
    vision_handled = False
    if revision_v11 and not receipt_verified:
        if images_required is True:
            vision_handled = True
            verdict, verdict_reason = _image_dispatch_verdict(vision)
            if verdict != "ok":
                # 细分原因：携带视觉评估被拒绝的门禁码（如有）
                detail = facts.get("agent.answer_relevance", {}).get("detail_code")
                if detail in _MULTIMODAL_VISION_SKIP_CODES:
                    verdict_reason += f"（视觉评估拒绝原因：{detail}）"
                # 视觉降级不掩盖相关性原始状态（plan-261222 T14/T27，spec
                # 第 4 节"错误、缺证或等待依次返回 error、insufficient、
                # pending"）：原始等待/故障状态（error/pending/queued/
                # running）优先于缺证降级，仅其余情形置缺证
                # （ok 缺证 → insufficient 与非必需装饰图行为不变）
                relevance_status = facts.get(
                    "agent.answer_relevance", {}
                ).get("status")
                if relevance_status not in _PRESERVED_RAW_STATUSES:
                    applicability["agent.answer_relevance"] = None
                reasons["agent.answer_relevance"] = verdict_reason
                image_verdict = verdict
        elif images_required is None and has_images:
            # 必要性未知保守缺证（守卫与必需图片缺证分支一致，plan-261222
            # T27：无派发凭据时原始等待/故障状态不被缺证降级覆盖）
            vision_handled = True
            relevance_status = facts.get(
                "agent.answer_relevance", {}
            ).get("status")
            if relevance_status not in _PRESERVED_RAW_STATUSES:
                applicability["agent.answer_relevance"] = None
            reasons["agent.answer_relevance"] = (
                "无法判明图片是否必需（必要性未知），保守按缺证处理"
            )
            image_verdict = "missing"
    images = evidence.get("images")
    multimodal_fallback = (
        not vision_handled
        and isinstance(images, (list, tuple)) and bool(images)
        and facts.get("agent.answer_relevance", {}).get("status") == "skipped"
        and facts.get("agent.answer_relevance", {}).get("detail_code")
        in _MULTIMODAL_VISION_SKIP_CODES
    )
    if multimodal_fallback:
        applicability["agent.answer_relevance"] = False
        reasons["agent.answer_relevance"] = _MULTIMODAL_RELEVANCE_REASON
    components = []
    # 相关性被降级（视觉降级或 v1.1 必需图片缺证）时，其余分项若已有实际
    # 值则照常计分（工具契约分项照常可见）
    promote_others = multimodal_fallback or image_verdict == "missing"
    for metric, weight in SCORE_WEIGHTS.items():
        result = facts.get(metric, {})
        applicable = applicability[metric]
        status, value = _component_status(metric, result, applicable)
        if (
            promote_others and metric != "agent.answer_relevance"
            and status == "not_applicable" and result.get("status") == "value"
        ):
            promoted = _component_status(metric, result, True)
            if promoted[0] == "value":
                status, value = promoted
                applicable = True
        components.append({
            "metric_name": metric, "weight": weight, "status": status, "value": value,
            "reason": _component_reason(
                metric, status, applicable, result, evidence,
                reasons.get(metric),
            ),
        })

    statuses = {part["status"] for part in components}
    blocked_status = next(
        (blocked for blocked in ("error", "insufficient", "pending")
         if blocked in statuses),
        None,
    )
    if blocked_status is not None:
        result = {"status": blocked_status, "value": None, "components": components}
    else:
        scored = [part for part in components if part["status"] == "value"]
        value = (
            fsum(part["value"] * part["weight"] for part in scored)
            / sum(part["weight"] for part in scored)
            if scored else None
        )
        result = {
            "status": "value" if scored else "unscored",
            "value": value, "components": components,
        }
    result["revision"] = revision
    if image_verdict == "unauthorized":
        # 额外图片越权外发风险：综合分 error
        result["status"] = "error"
        result["value"] = None
        result["reason"] = _IMAGE_UNAUTHORIZED_REASON
    elif (
        receipt_verified and result["status"] in ("value", "unscored")
    ):
        # 已核实纯受理：回执不作为一次交付参与均值
        result["status"] = "unscored"
        result["value"] = None
        result["reason"] = _RECEIPT_ONLY_REASON
    return result


def score_session(
    scored_runs: Mapping[str, float], eligible_run_ids: set[str] | None
) -> dict[str, Any]:
    count = len(scored_runs)
    known = eligible_run_ids is not None and scored_runs.keys() <= eligible_run_ids
    return {
        "status": "value" if count else "unscored",
        "value": fsum(scored_runs.values()) / count if count else None,
        "scored_runs": count,
        "total_runs": len(eligible_run_ids) if known else None,
    }
