"""Read-only composite scores from online evaluation facts."""
from __future__ import annotations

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
_TASK_SKIP_REASONS = {"v1": "evidence_missing", "v2": "not_applicable"}
_APPLICABILITY_STATUSES = {"applicable", "not_applicable", "unknown"}
_LEGACY = object()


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
    if applicable is None:
        return "缺少判断该指标是否适用的证据"
    if metric == "agent.answer_faithfulness" and not evidence.get("contexts"):
        return "使用了检索，但缺少可评估的检索原文"
    if metric == "agent.task_success" and not evidence.get("side_effect_evidence"):
        return "缺少可验证的任务结果证据"
    if result.get("status") == "skipped":
        return "该检查已跳过，缺少可计入综合分的结果"
    return "尚无可计入综合分的结果"


def _verified_receipt(
    facts: Mapping[str, Mapping[str, Any]], task_evidence: Mapping[str, Any] | None,
    task_decision: Any,
) -> bool:
    """只接受与受理轮任务判定同源的内置相关性跳过，不从回答猜测。"""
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


def score_run(
    metrics: Sequence[Mapping[str, Any]],
    evidence: Mapping[str, Any] | None,
    run: Mapping[str, Any] | None,
    *,
    task_evidence: Mapping[str, Any] | None = None,
    task_evidence_verified: bool = True,
) -> dict[str, Any]:
    facts = {row["metric_name"]: row for row in metrics}
    evidence = evidence or {}
    run = run or {}
    applicability = _applicability(evidence, run)
    task_decision, task_reason = _task_applicability(
        evidence, task_evidence, run, facts.get(_TASK_METRIC, {}),
        task_evidence_verified=task_evidence_verified,
    )
    if task_decision is not _LEGACY:
        applicability[_TASK_METRIC] = task_decision
    reasons = {_TASK_METRIC: task_reason}
    if _verified_receipt(facts, task_evidence, task_decision):
        applicability["agent.answer_relevance"] = False
        reasons["agent.answer_relevance"] = "本轮仅为任务受理回执，不评价回答相关性"
    images = evidence.get("images")
    multimodal_fallback = (
        isinstance(images, (list, tuple)) and bool(images)
        and facts.get("agent.answer_relevance", {}).get("status") == "skipped"
        and facts.get("agent.answer_relevance", {}).get("detail_code")
        in _MULTIMODAL_VISION_SKIP_CODES
    )
    if multimodal_fallback:
        applicability["agent.answer_relevance"] = False
        reasons["agent.answer_relevance"] = _MULTIMODAL_RELEVANCE_REASON
    components = []
    for metric, weight in SCORE_WEIGHTS.items():
        result = facts.get(metric, {})
        applicable = applicability[metric]
        status, value = _component_status(metric, result, applicable)
        if (
            multimodal_fallback and metric != "agent.answer_relevance"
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
    for blocked in ("error", "insufficient", "pending"):
        if blocked in statuses:
            return {"status": blocked, "value": None, "components": components}
    scored = [part for part in components if part["status"] == "value"]
    value = (
        fsum(part["value"] * part["weight"] for part in scored)
        / sum(part["weight"] for part in scored)
        if scored else None
    )
    return {"status": "value" if scored else "unscored", "value": value, "components": components}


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
