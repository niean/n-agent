"""Compose the online score lists from the evaluation ledger and run registry."""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Any, Awaitable, Callable, Mapping, Protocol, Sequence

from app.application.evaluation_service import EvaluationService
from app.domain.evaluation.models import EvidenceSnapshot, EvaluationValidationError
from app.domain.evaluation.weighted_score import (
    SCORE_WEIGHTS,
    coverage_run_ids,
    score_run,
    score_session,
)

logger = logging.getLogger(__name__)
ScoreKey = tuple[str, str]
Row = Mapping[str, Any]
LOCAL_SERVICE = "n-agent"

# 评分筛选（20261220）：满分/非满分。综合分是投影期计算（非存储列），
# 筛选在 service 投影层判定，按页累积直到取满 limit 或游标耗尽
SCORE_FILTER_VALUES = ("full", "not_full")


def normalize_score_filter(value: Any) -> str | None:
    """评分筛选规范化：None/'' 为不筛选；full=综合分满分，not_full=不满分。"""
    if value is None or value == "":
        return None
    if value not in SCORE_FILTER_VALUES:
        raise EvaluationValidationError("score_filter 必须是 full 或 not_full")
    return value


def _composite_number(composite: Any) -> float | None:
    """综合分可计值时的数值；无值/非数值返回 None（不参与满分筛选匹配）。"""
    if not isinstance(composite, Mapping) or composite.get("status") != "value":
        return None
    value = composite.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _matches_score_filter(composite: Any, score_filter: str | None) -> bool:
    """评分筛选匹配：无综合分值的行不参与满分/非满分匹配（仅全部分数可见）。"""
    if score_filter is None:
        return True
    value = _composite_number(composite)
    if value is None:
        return False
    return value == 1.0 if score_filter == "full" else value < 1.0


def _score_notices(row: Row, evidence: Row) -> list[str]:
    """只投影同源评分的证据范围，不向列表暴露原文、图片或工具参数。"""
    ref = row.get("snapshot_ref")
    notes = []
    for metric in row.get("metrics", ()):
        if (not ref or metric.get("snapshot_ref") != ref
                or metric.get("metric_name") != metric.get("definition_id")
                or metric.get("status") != "value"):
            continue
        name = metric.get("metric_name")
        images = evidence.get("images")
        if (name == "agent.answer_relevance"
                and metric.get("definition_version") in ("v1", "v2", "v3")
                and isinstance(images, (list, tuple)) and images):
            notes.append("text_only_image")
        if (name == "agent.answer_faithfulness"
                and type(metric.get("typed_value")) in (int, float)
                and 0 <= metric["typed_value"] < 1):
            notes.append("unsupported_claims")
    calls = evidence.get("tool_calls")
    if isinstance(calls, (list, tuple)) and any(
        isinstance(call, Mapping) and call.get("tool") == "create_task" for call in calls
    ):
        notes.append("task_request")
    return notes


class ScoreLedger(Protocol):
    async def query_composite_run_inputs(
        self, keys: Sequence[ScoreKey], *, by_session: bool = False,
        snapshot_at: str | None = None, session_id: str | None = None,
    ) -> Sequence[Row]: ...

    async def query_composite_session_page(
        self, *, cursor: str | None = None, limit: int = 50,
        created_from: str | None = None, created_to: str | None = None,
        session_id: str | None = None,
    ) -> Row: ...


class EvaluationScoreService:
    def __init__(
        self,
        ledger: ScoreLedger,
        evaluations: EvaluationService,
        *,
        load_snapshot: Callable[[str], Awaitable[EvidenceSnapshot]] | None = None,
        lookup_run: Callable[[str], Awaitable[Row | None]] | None = None,
        list_session_runs: Callable[[str], Awaitable[Sequence[Row]]] | None = None,
    ) -> None:
        self._ledger = ledger
        self._evaluations = evaluations
        self._load_snapshot = load_snapshot
        self._lookup_run = lookup_run
        self._list_session_runs = list_session_runs

    async def list_run_scores_page(self, **filters: Any) -> dict[str, Any]:
        session_id = filters.get("session_id") or None
        # 归一后的值回写透传 dict，下游 service/store 不再依赖各自重复归一
        filters["session_id"] = session_id
        score_filter = normalize_score_filter(filters.pop("score_filter", None))
        limit = filters.get("limit") or 50
        if score_filter is None:
            page = await self._evaluations.list_run_scores_page(**filters)
            return {
                **page,
                "items": await self._project_run_items(
                    page["items"], page["snapshot_at"], session_id,
                ),
                "score_weights": dict(SCORE_WEIGHTS),
            }
        # 评分筛选：按页累积过滤，直到取满 limit 或游标耗尽；筛选激活时
        # 不返回 total_count/total_pages（计数随筛选变化，前端回落
        # “第 N 页”口径）。score_filter 不进 store 游标指纹（store 白名单
        # 外键），筛选变更时前端重置分页，跨筛选旧游标不复用
        items: list[dict[str, Any]] = []
        cursor = filters.get("cursor")
        snapshot_at = None
        while True:
            page = await self._evaluations.list_run_scores_page(
                **{**filters, "cursor": cursor, "limit": limit})
            projected = await self._project_run_items(
                page["items"], page["snapshot_at"], session_id)
            items.extend(
                item for item in projected
                if _matches_score_filter(item.get("composite"), score_filter))
            cursor = page["next_cursor"]
            snapshot_at = page["snapshot_at"]
            if len(items) >= limit or cursor is None:
                break
        return {
            "items": items[:limit],
            "next_cursor": cursor if len(items) >= limit else None,
            "snapshot_at": snapshot_at,
            "score_weights": dict(SCORE_WEIGHTS),
        }

    async def _project_run_items(
        self, items: Sequence[Row], snapshot_at: str | None,
        session_id: str | None,
    ) -> list[dict[str, Any]]:
        inputs = await self._ledger.query_composite_run_inputs(
            [(item["target_service"], item["run_id"]) for item in items],
            snapshot_at=snapshot_at, session_id=session_id,
        )
        inputs_by_run = {(row["target_service"], row["run_id"]): row for row in inputs}
        semaphore = asyncio.Semaphore(8)

        async def project(item: Row) -> dict[str, Any]:
            key = (item["target_service"], item["run_id"])
            row = inputs_by_run.get(key, {})
            async with semaphore:
                run = await self._get_local_run(*key, session_id=session_id)
                result = await self._score(row, run)
            return {**item, "composite": result}

        return list(await asyncio.gather(*(project(item) for item in items)))

    async def list_session_scores_page(
        self, *, cursor: str | None = None, limit: int = 50,
        created_from: str | None = None, created_to: str | None = None,
        session_id: str | None = None, score_filter: str | None = None,
    ) -> dict[str, Any]:
        score_filter = normalize_score_filter(score_filter)
        if score_filter is None:
            page = await self._ledger.query_composite_session_page(
                cursor=cursor, limit=limit, created_from=created_from,
                created_to=created_to, session_id=session_id,
            )
            return {
                **page,
                "items": await self._project_session_items(
                    page["items"], page["snapshot_at"],
                ),
                "score_weights": dict(SCORE_WEIGHTS),
            }
        # 评分筛选：语义与 run-scores 一致（投影层按页累积过滤，不返回计数）
        items: list[dict[str, Any]] = []
        while True:
            page = await self._ledger.query_composite_session_page(
                cursor=cursor, limit=limit, created_from=created_from,
                created_to=created_to, session_id=session_id,
            )
            projected = await self._project_session_items(
                page["items"], page["snapshot_at"])
            items.extend(
                item for item in projected
                if _matches_score_filter(item.get("composite"), score_filter))
            cursor = page["next_cursor"]
            if len(items) >= limit or cursor is None:
                break
        return {
            "items": items[:limit],
            "next_cursor": cursor if len(items) >= limit else None,
            "snapshot_at": page["snapshot_at"],
            "score_weights": dict(SCORE_WEIGHTS),
        }

    async def _project_session_items(
        self, items: Sequence[Row], snapshot_at: str | None,
    ) -> list[dict[str, Any]]:
        inputs = await self._ledger.query_composite_run_inputs(
            [(item["target_service"], item["session_id"]) for item in items],
            by_session=True, snapshot_at=snapshot_at,
        )
        inputs_by_session: dict[ScoreKey, list[Row]] = defaultdict(list)
        for row in inputs:
            inputs_by_session[(row["target_service"], row["session_id"])].append(row)
        semaphore = asyncio.Semaphore(8)

        async def project(item: Row) -> dict[str, Any]:
            key = (item["target_service"], item["session_id"])
            scores = {}
            notices: set[str] = set()
            async with semaphore:
                registry = await self._get_session_runs(*key)
                runs = {row["id"]: row for row in registry or ()}
                for row in inputs_by_session[key]:
                    run_id = row["run_id"]
                    run = runs.get(run_id)
                    if run and run.get("business_owner_deleted_at") is not None:
                        continue
                    result = await self._score(row, run)
                    if result["status"] == "value":
                        scores[run_id] = result["value"]
                    notices.update(result.get("notices", ()))
                eligible = coverage_run_ids(registry) if registry is not None else None
            composite = score_session(scores, eligible)
            if notices:
                composite["notices"] = sorted(notices)
            return {**item, "composite": composite}

        return list(await asyncio.gather(*(project(item) for item in items)))

    async def _load_score_snapshot(self, ref: str) -> EvidenceSnapshot | None:
        try:
            return await self._load_snapshot(ref)
        except (ValueError, RuntimeError, OSError) as exc:
            logger.debug("Weighted score evidence unavailable (%s)", type(exc).__name__)
            return None

    @staticmethod
    def _task_ownership_verified(row: Row, run: Row | None) -> bool:
        """账本会话归属与本地 run 登记一致时才允许任务指标对话豁免等新判定。"""
        if not isinstance(run, Mapping):
            return False
        ledger_session = row.get("session_id")
        run_session = run.get("session_id")
        return (
            isinstance(ledger_session, str)
            and bool(ledger_session)
            and isinstance(run_session, str)
            and ledger_session == run_session
        )

    async def _score(self, row: Row, run: Row | None) -> dict[str, Any]:
        metrics = row.get("metrics", ())
        task_evidence_verified = (
            run is None or self._task_ownership_verified(row, run)
        )
        run_ref = row.get("snapshot_ref")
        snapshot = None
        snapshot_loaded = False
        if self._load_snapshot and run_ref:
            snapshot = await self._load_score_snapshot(run_ref)
            snapshot_loaded = True
        task_evidence = None
        task_metric = next(
            (
                metric for metric in metrics
                if isinstance(metric, Mapping)
                and metric.get("metric_name") == "agent.task_success"
                and metric.get("definition_id") == "agent.task_success"
            ),
            None,
        )
        if task_metric is not None and self._load_snapshot:
            task_ref = task_metric.get("snapshot_ref")
            if task_ref:
                if task_ref == run_ref and snapshot_loaded:
                    task_snapshot = snapshot
                else:
                    task_snapshot = await self._load_score_snapshot(task_ref)
                if task_snapshot is not None and isinstance(
                    task_snapshot.content, Mapping
                ):
                    task_evidence = {
                        key: task_snapshot.content[key]
                        for key in (
                            "applicability",
                            "expected_side_effects",
                            "side_effect_evidence",
                        )
                        if key in task_snapshot.content
                    }
        result = score_run(
            metrics, snapshot.content if snapshot else None, run,
            task_evidence=task_evidence,
            task_evidence_verified=task_evidence_verified,
        )

        if snapshot is not None and isinstance(snapshot.content, Mapping):
            notes = _score_notices(row, snapshot.content)
            if notes:
                result["notices"] = notes
        return result

    async def _get_local_run(
        self, service: str, run_id: str, session_id: str | None = None,
    ) -> Row | None:
        if service != LOCAL_SERVICE or self._lookup_run is None:
            return None
        try:
            run = await self._lookup_run(run_id)
        except Exception as exc:
            logger.warning("Weighted score run lookup failed (%s)", type(exc).__name__)
            return None
        # 会话筛选非空时，本地 run 证据仅在同会话内生效；缺失或不一致
        # 视为无本地 run 证据计分
        if session_id is not None and (
            run is None or run.get("session_id") != session_id
        ):
            return None
        return run

    async def _get_session_runs(self, service: str, session_id: str) -> Sequence[Row] | None:
        if service != LOCAL_SERVICE or self._list_session_runs is None:
            return None
        try:
            return await self._list_session_runs(session_id)
        except Exception as exc:
            logger.warning("Weighted score session lookup failed (%s)", type(exc).__name__)
            return None
