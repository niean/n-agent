"""Read-only composite scores from online evaluation facts."""
from __future__ import annotations

from math import fsum
from types import MappingProxyType
from typing import Any, Mapping, Sequence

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
) -> str | None:
    if status == "not_applicable":
        return _NOT_APPLICABLE[metric]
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


def score_run(
    metrics: Sequence[Mapping[str, Any]],
    evidence: Mapping[str, Any] | None,
    run: Mapping[str, Any] | None,
) -> dict[str, Any]:
    facts = {row["metric_name"]: row for row in metrics}
    evidence = evidence or {}
    applicability = _applicability(evidence, run or {})
    components = []
    for metric, weight in SCORE_WEIGHTS.items():
        result = facts.get(metric, {})
        applicable = applicability[metric]
        status, value = _component_status(metric, result, applicable)
        components.append({
            "metric_name": metric, "weight": weight, "status": status, "value": value,
            "reason": _component_reason(metric, status, applicable, result, evidence),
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
