"""Compose the online score lists from the evaluation ledger and run registry."""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Any, Awaitable, Callable, Mapping, Protocol, Sequence

from app.application.evaluation_service import EvaluationService
from app.domain.evaluation.models import EvidenceSnapshot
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


class ScoreLedger(Protocol):
    async def query_composite_run_inputs(
        self, keys: Sequence[ScoreKey], *, by_session: bool = False,
        snapshot_at: str | None = None,
    ) -> Sequence[Row]: ...

    async def query_composite_session_page(
        self, *, cursor: str | None = None, limit: int = 50,
        created_from: str | None = None, created_to: str | None = None,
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
        page = await self._evaluations.list_run_scores_page(**filters)
        items = page["items"]
        inputs = await self._ledger.query_composite_run_inputs(
            [(item["target_service"], item["run_id"]) for item in items],
            snapshot_at=page["snapshot_at"],
        )
        inputs_by_run = {(row["target_service"], row["run_id"]): row for row in inputs}
        semaphore = asyncio.Semaphore(8)

        async def project(item: Row) -> dict[str, Any]:
            key = (item["target_service"], item["run_id"])
            row = inputs_by_run.get(key, {})
            async with semaphore:
                run = await self._get_local_run(*key)
                result = await self._score(row, run)
            return {**item, "composite": result}

        return {
            **page,
            "items": await asyncio.gather(*(project(item) for item in items)),
            "score_weights": dict(SCORE_WEIGHTS),
        }

    async def list_session_scores_page(
        self, *, cursor: str | None = None, limit: int = 50,
        created_from: str | None = None, created_to: str | None = None,
    ) -> dict[str, Any]:
        page = await self._ledger.query_composite_session_page(
            cursor=cursor, limit=limit, created_from=created_from, created_to=created_to,
        )
        items = page["items"]
        inputs = await self._ledger.query_composite_run_inputs(
            [(item["target_service"], item["session_id"]) for item in items],
            by_session=True, snapshot_at=page["snapshot_at"],
        )
        inputs_by_session: dict[ScoreKey, list[Row]] = defaultdict(list)
        for row in inputs:
            inputs_by_session[(row["target_service"], row["session_id"])].append(row)
        semaphore = asyncio.Semaphore(8)

        async def project(item: Row) -> dict[str, Any]:
            key = (item["target_service"], item["session_id"])
            scores = {}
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
                eligible = coverage_run_ids(registry) if registry is not None else None
            return {**item, "composite": score_session(scores, eligible)}

        return {
            **page,
            "items": await asyncio.gather(*(project(item) for item in items)),
            "score_weights": dict(SCORE_WEIGHTS),
        }

    async def _score(self, row: Row, run: Row | None) -> dict[str, Any]:
        snapshot = None
        if self._load_snapshot and row.get("snapshot_ref"):
            try:
                snapshot = await self._load_snapshot(row["snapshot_ref"])
            except (ValueError, RuntimeError, OSError) as exc:
                logger.debug("Weighted score evidence unavailable (%s)", type(exc).__name__)
        return score_run(row.get("metrics", ()), snapshot.content if snapshot else None, run)

    async def _get_local_run(self, service: str, run_id: str) -> Row | None:
        if service != LOCAL_SERVICE or self._lookup_run is None:
            return None
        try:
            return await self._lookup_run(run_id)
        except Exception as exc:
            logger.warning("Weighted score run lookup failed (%s)", type(exc).__name__)
            return None

    async def _get_session_runs(self, service: str, session_id: str) -> Sequence[Row] | None:
        if service != LOCAL_SERVICE or self._list_session_runs is None:
            return None
        try:
            return await self._list_session_runs(session_id)
        except Exception as exc:
            logger.warning("Weighted score session lookup failed (%s)", type(exc).__name__)
            return None
