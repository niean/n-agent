"""Compose the online score lists from the evaluation ledger and run registry."""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Any, Awaitable, Callable, Mapping, Protocol, Sequence

from app.application.evaluation_service import EvaluationService
from app.domain.evaluation.models import EvidenceSnapshot, EvaluationValidationError
from app.domain.evaluation.weighted_score import (
    SCORE_REVISION_V1,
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


def _resolve_run_revision(row: Row, metrics: Sequence[Row]) -> tuple[str | None, bool]:
    """按运行解析评分修订（plan-261222 T5）。

    绑定表（运行行 score_revision）为权威归属；结果行修订仅作继承投影。

    返回 (score_revision, revision_conflict)：
    - 绑定存在且结果行修订一致（或缺失）→ (绑定值, False)；
    - 同运行修订冲突（结果行修订互相不一致或与绑定不一致）→ (绑定值, True)；
    - 结果行带修订而运行无绑定（归属不全）→ (None, True)，投影为 error，
      新采集缺失不得回退；
    - 绑定与结果行修订均缺失 → (None, False)，旧记录按 v1 展示。
    """
    binding = row.get("score_revision")
    if not isinstance(binding, str) or not binding:
        binding = None
    metric_revisions = {
        metric["score_revision"] for metric in metrics
        if isinstance(metric, Mapping)
        and isinstance(metric.get("score_revision"), str)
        and metric["score_revision"]
    }
    if binding is None:
        if metric_revisions:
            return None, True
        return None, False
    if len(metric_revisions) > 1 or (
        metric_revisions and binding not in metric_revisions
    ):
        return binding, True
    return binding, False


def _session_composite(
    revision_scores: Mapping[str, Mapping[str, float]],
    run_revision: Mapping[str, str],
    eligible: set[str] | None,
) -> dict[str, Any]:
    """会话综合分按修订分组（plan-261222 T5，spec 第 4 节）。

    修订归属仅由有值运行构成（20261227 语义精化）：无值运行（受理/
    缺证据跳过/失败）不归属任何修订——修订分组只描述"实际产出的分值
    属于哪个修订"，避免无值运行把有值会话误判为混合修订。

    - 单一修订（含全部为 v1）：等权均值 + 覆盖率（分母 = coverage_run_ids
      全部合格运行，含合格受理轮；分子 = 其中有数值的不同运行数）；
    - 混合修订（至少两个修订均有值运行）：顶层不合并（value=null），仅
      返回分组详情，各组按各自可计分运行等权平均，无值 null。

    混合修订分组的分母口径差异（刻意保守，M-2 声明）：仅按有值运行的
    样本输入行归属修订——有本地登记（coverage_run_ids 命中）但本轮无
    样本输入行或无值的合格运行不落入任何修订分组，各组分母合计可小于
    单修订口径的 total_runs。混合会话顶层本就无合并值（value=null），
    该差异不影响任何合并结论；未知修订运行归组会引入无法验证的归属
    猜测，不做。
    """
    # 分组判定只看实际产出分值的修订（20261227 语义精化）：无值运行不
    # 构成修订分组归属，避免幽灵分组把有值会话误判为混合修订（顶层
    # unscored + 覆盖率未知）；无值会话的顶层修订回退仍尊重采集归属。
    scored_revisions = {
        revision for revision, values in revision_scores.items() if values
    }
    if len(scored_revisions) <= 1:
        if scored_revisions:
            revision = next(iter(scored_revisions))
        else:
            attributions = set(run_revision.values())
            revision = (
                next(iter(attributions)) if len(attributions) == 1
                else SCORE_REVISION_V1)
        scores: dict[str, float] = {}
        for values in revision_scores.values():
            scores.update(values)
        composite = score_session(scores, eligible)
        composite["revision"] = revision
        return composite
    groups = []
    for revision in sorted(scored_revisions):
        group_eligible = (
            {run_id for run_id in eligible if run_revision.get(run_id) == revision}
            if eligible is not None else None
        )
        group = score_session(revision_scores.get(revision, {}), group_eligible)
        group["revision"] = revision
        groups.append(group)
    return {
        "status": "unscored", "value": None, "revision": None,
        "revision_groups": groups,
    }


class ScoreLedger(Protocol):
    async def query_composite_run_inputs(
        self, keys: Sequence[ScoreKey], *, by_session: bool = False,
        snapshot_at: str | None = None, session_id: str | None = None,
    ) -> Sequence[Row]: ...

    async def query_composite_session_page(
        self, *, cursor: str | None = None, limit: int = 50,
        created_from: str | None = None, created_to: str | None = None,
        session_id: str | None = None,
        traffic: str = "all", score_filter: str | None = None,
    ) -> Row: ...


def _dispatch_facts_from_ledger(
    ledger: ScoreLedger,
) -> Callable[[str, str], Awaitable[Mapping[str, Any] | None]]:
    """T6 默认派发凭据读取（plan-261222 T6）：未显式注入 load_dispatch_
    facts 时经账本读取链路装配（ScoreLedger 可选端口
    load_vision_dispatch_facts）。账本无该端口（测试桩/旧适配）返回
    None——评分侧按既有保守口径处理，不推断已发送。"""
    async def _load(service: str, run_id: str) -> Mapping[str, Any] | None:
        method = getattr(ledger, "load_vision_dispatch_facts", None)
        if method is None:
            return None
        return await method(service, run_id)
    return _load


def _receipt_fact_from_ledger(
    ledger: ScoreLedger,
) -> Callable[[str, str], Awaitable[Mapping[str, Any] | None]]:
    """T15 默认受理事实读取（plan-261222 T15，2026-12-23 用户裁决解除
    T12 显式冻结）：未显式注入 load_receipt_fact 时经账本读取链路装配
    （ScoreLedger 可选端口 load_receipt_fact——SQLiteEvaluationStore 按
    受理事件关联（parent_run_id）join 执行交付事实记录装配受理正向事实）。
    账本无该端口（测试桩/旧适配）或事实记录缺失时返回 None——评分侧
    维持保守 insufficient 判定，不推测。"""
    async def _load(service: str, run_id: str) -> Mapping[str, Any] | None:
        method = getattr(ledger, "load_receipt_fact", None)
        if method is None:
            return None
        return await method(service, run_id)
    return _load


class EvaluationScoreService:
    def __init__(
        self,
        ledger: ScoreLedger,
        evaluations: EvaluationService,
        *,
        load_snapshot: Callable[[str], Awaitable[EvidenceSnapshot]] | None = None,
        lookup_run: Callable[[str], Awaitable[Row | None]] | None = None,
        list_session_runs: Callable[[str], Awaitable[Sequence[Row]]] | None = None,
        load_receipt_fact: (
            Callable[[str, str], Awaitable[Mapping[str, Any] | None]] | None
        ) = None,
        load_dispatch_facts: (
            Callable[[str, str], Awaitable[Mapping[str, Any] | None]] | None
        ) = None,
    ) -> None:
        self._ledger = ledger
        self._evaluations = evaluations
        self._load_snapshot = load_snapshot
        self._lookup_run = lookup_run
        self._list_session_runs = list_session_runs
        # 受理正向事实与派发事实加载器（plan-261222 T5/T6/T15）：应用层
        # 按运行加载可验证事实传入领域计分，HTTP/UI 不重新计分。
        # T6 已接派发凭据读取：load_dispatch_facts 未显式注入时经账本
        # 读取链路装配（SQLiteEvaluationStore.load_vision_dispatch_facts，
        # 按调用 ID 读取被采纳 vision 结果的冻结必需图片标识与实际出站
        # 摘要多重集，不从实验快照推断已发送）；账本无该端口时返回 None。
        #   load_receipt_fact：冻结受理事件（关联已创建任务）+ 本轮无执行
        #     交付 → {"task_created": True, "execution_delivered": False}；
        # T12 显式冻结已解除（plan-261222 T15，2026-12-23 用户裁决）：账本
        # 侧执行交付事实源已建立（v16 evaluation_execution_facts 表，受理
        # 关联任务入账时同事务落库有无独立执行运行、任务终态状态），
        # load_receipt_fact 未显式注入时经账本读取链路装配
        # （SQLiteEvaluationStore.load_receipt_fact）；事实记录缺失时返回
        # None，评分侧维持保守 insufficient 并按缺证口径标注，不降级为
        # 满分或推测。
        self._load_receipt_fact = (
            load_receipt_fact
            if load_receipt_fact is not None
            else _receipt_fact_from_ledger(ledger)
        )
        self._load_dispatch_facts = (
            load_dispatch_facts
            if load_dispatch_facts is not None
            else _dispatch_facts_from_ledger(ledger)
        )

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
        traffic: str = "all",
    ) -> dict[str, Any]:
        score_filter = normalize_score_filter(score_filter)
        if score_filter is None:
            page = await self._ledger.query_composite_session_page(
                cursor=cursor, limit=limit, created_from=created_from,
                created_to=created_to, session_id=session_id,
                traffic=traffic, score_filter=score_filter,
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
                cursor=cursor, limit=limit - len(items), created_from=created_from,
                created_to=created_to, session_id=session_id,
                traffic=traffic, score_filter=score_filter,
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
            notices: set[str] = set()
            revision_scores: dict[str, dict[str, float]] = defaultdict(dict)
            run_revision: dict[str, str] = {}
            async with semaphore:
                registry = await self._get_session_runs(*key)
                runs = {row["id"]: row for row in registry or ()}
                for row in inputs_by_session[key]:
                    run_id = row["run_id"]
                    run = runs.get(run_id)
                    if run and run.get("business_owner_deleted_at") is not None:
                        continue
                    result = await self._score(row, run)
                    run_revision[run_id] = result.get("revision") or SCORE_REVISION_V1
                    if result["status"] == "value":
                        revision_scores[run_revision[run_id]][run_id] = result["value"]
                    notices.update(result.get("notices", ()))
                eligible = coverage_run_ids(registry) if registry is not None else None
            composite = _session_composite(revision_scores, run_revision, eligible)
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
        # 评分修订解析（绑定权威，结果列仅投影）：冲突/归属不全 → error
        score_revision, revision_conflict = _resolve_run_revision(row, metrics)
        receipt_fact: Mapping[str, Any] | None = None
        vision_facts: Mapping[str, Any] | None = None
        service = row.get("target_service")
        run_id = row.get("run_id")
        # 受理正向事实（T15 默认端口）/派发事实（T6 默认端口）读取
        # fail-soft（与相邻 lookup_run/list_session_runs 同口径）：读取故障
        # 降级为无事实 → 领域层按既有保守口径判定（疑似受理缺归属
        # insufficient、必需图片缺证），不让观测/凭据读取故障使整页投影
        # 失败
        if self._load_receipt_fact is not None:
            try:
                receipt_fact = await self._load_receipt_fact(service, run_id)
            except Exception as exc:
                logger.warning(
                    "Weighted score receipt fact load failed (%s)",
                    type(exc).__name__,
                )
                receipt_fact = None
        if self._load_dispatch_facts is not None:
            try:
                vision_facts = await self._load_dispatch_facts(service, run_id)
            except Exception as exc:
                logger.warning(
                    "Weighted score dispatch facts load failed (%s)",
                    type(exc).__name__,
                )
                vision_facts = None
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
            score_revision=score_revision,
            revision_conflict=revision_conflict,
            receipt_fact=receipt_fact,
            vision_facts=vision_facts,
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
