# app/application/evaluation_task_terminal.py
"""任务终态 reconciler 与三态判分（plan T6，spec-261216 3 / 决策 5/9/10）。

单一职责：对已落库且未撤销的选中任务关联（evaluation_task_links，
status='pending'）按键补查任务库权威状态，在任务终态时构建终态评估
快照（kind=agent_run、subject_id=task:{task_id}、subject_revision=首
次确认终态冻结的 Task.version 十进制字符串）并经 EvaluationService
提交样本；仅成功且需制品的任务等待"制品提交完成标记或权威的原子终
态清单"，重查期 10 分钟绝对截止持久化于 link.terminal_deadline_at，
重启不续期。禁遍历任务库重新准入：只从关联记录按键补查。

三态判分（先由本模块区分已证实违反与尚未证实）：
  - 已确认违反（缺件/错内容/字数超限等，完成清单可见时为"确认"）
    -> SideEffectEvidence(expected=全部, verified=仅已证明) -> false；
  - 全部约束已证明 -> expected ⊆ verified -> true；
  - 存在未知项且无确定违反 -> side_effect_evidence=None +
    applicability unknown + detail 子码 -> skipped(evidence_missing)。

制品核验只认本任务名下注册项（按键端口按 source_context_ref 过滤，
不借父/子任务制品），内容按提交修订（revision_number=1）读取并用
提交时校验和核对 —— 不用后来改写的文件判分。约束解析经共享
ConstraintParser 重新解析受保护目标（摘要密钥同源），unparsed 项不
计 verified。

所有外部依赖经构造器注入端口（task_reader / manifest_reader /
artifact_port / store / constraints / evidence_store /
evaluation_service / clock），本模块不 import Infrastructure；
组合根装配（main lifespan 循环 + 启动重查 + 唤醒接线）由 T11 完成
（唤醒经监听器 ``set_terminal_service`` 后填充接线）。
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Mapping, Protocol

from app.application.evaluation_capture import (
    CAPTURE_SNAPSHOT_SCHEMA_VERSION,
    EvaluationCaptureCounters,
    _identity_from_trace_carrier,
)
from app.application.evaluation_constraints import (
    ParsedConstraints,
    RULE_KIND_CONTENT,
    RULE_KIND_DELIVERY,
    RULE_KIND_FILE_NAMES,
    RULE_KIND_UNPARSED,
    RULE_KIND_WORD_COUNT,
    verify_content_digest,
)
from app.application.evaluation_service import (
    SubmitSampleRequest,
    SubmitSampleResult,
)
from app.domain.evaluation.errors import EvaluationNotFoundError
from app.domain.evaluation.models import (
    EvaluationTarget,
    EvidenceSnapshot,
)
from app.domain.task import Task

logger = logging.getLogger(__name__)

# 任务终态状态词表（spec 3：仅成功需制品才等完成清单；其余终态直接判）
TERMINAL_TASK_STATUSES: frozenset[str] = frozenset(
    {"succeeded", "failed", "cancelled", "expired"}
)

# 等待任务终态不设业务超时（spec：重查期限只约束终态后的制品完成确认）
NEVER_TIMED_OUT_STATUSES: frozenset[str] = frozenset(
    {"queued", "running", "waiting_approval"}
)

# 关联记录状态（与 store.TASK_LINK_STATUSES 对齐；不在 application 层
# import Infrastructure，词表按 spec 决策 9 固化）
TASK_LINK_PENDING = "pending"
TASK_LINK_CLOSED = "closed"

# 终态样本幂等键（spec：按服务、任务、终态版本唯一写入，禁止重写回执）
TERMINAL_EVENT_ID_TEMPLATE = "task-terminal:{task_id}:{version}"

# subject_id 前缀（与采集端 task link 采样 subject 约定一致）
TASK_SUBJECT_PREFIX = "task:"

# 终态快照 schema 版本与脱敏版本（与采集端同一脱敏口径声明）
TERMINAL_REDACTION_VERSION = "task-terminal-redaction-v1"

# SideEffectEvidence 的终态成功槽位标识（deterministic 评估器集合覆盖）
SIDE_EFFECT_TERMINAL_SUCCESS = "terminal_success"

# 快照核验范围标识（spec：无额外要求仅验状态并标范围）
SCOPE_STATUS_ONLY = "status_only"
SCOPE_DELIVERABLES = "deliverables"

# 制品提交内容读取的有界上限由 ArtifactServiceConfig.artifact_max_bytes
# 承担（按键端口内部有界读取）；评估核验只读文本类小制品。

# 字数核验对象选择哨兵（确定性优先级；见 _select_word_count_source）
_WC_SOURCE_SUMMARY = object()
_WC_SOURCE_UNKNOWN = object()

# 终态快照去重缓存上限（FIFO 淘汰）
_SNAPSHOT_CACHE_MAX = 256

# 终态清单制品条目到注册项的匹配目标词（word_count target=report）
_REPORT_NAME_TOKENS: tuple[str, ...] = ("report", "报告")


class TaskReader(Protocol):
    """任务库只读端口（main 注入 task_registry 只读适配，T11 接线）。"""

    async def get_task(self, task_id: str) -> Task | None: ...


class TerminalManifestReader(Protocol):
    """完成信号按键端口（TaskService.task_terminal_manifest 投影，
    TaskRunService 直连路径由组合根组合多个读取器，T11 接线）。"""

    async def load(self, task_id: str) -> Mapping[str, Any] | None: ...


class ArtifactVerificationPort(Protocol):
    """制品按键核验端口（ArtifactService 按键核验方法适配，T11 接线）。"""

    async def task_registered_artifacts(
        self, task_id: str,
    ) -> tuple[Mapping[str, Any], ...]: ...

    async def read_task_submission_content(self, artifact_id: str) -> bytes: ...


class TaskLinkStore(Protocol):
    """任务关联记录端口（EvaluationStore v10 task-link CRUD 适配）。"""

    async def list_open_task_links(self) -> list[Mapping[str, Any]]: ...

    async def get_task_link(self, task_id: str) -> Mapping[str, Any]: ...

    async def upsert_task_link(self, link: Mapping[str, Any]) -> str: ...

    async def close_task_link(
        self, task_id: str, *, status: str = TASK_LINK_CLOSED,
    ) -> bool: ...

    async def freeze_task_link(
        self,
        task_id: str,
        *,
        terminal_version: str,
        terminal_deadline_at: str | None = None,
    ) -> bool:
        """条件冻结（列级 UPDATE）：仅 status='pending' 且
        terminal_version IS NULL（提供 deadline 时还要求其 IS NULL）才
        写入；已关闭链接不可复活、已冻结版本/截止不可换键或延长。返回
        是否实际冻结。并发竞争下恰好一个写入者生效。"""
        ...


class SnapshotSink(Protocol):
    """证据快照落盘端口（LocalEvidenceStore.save_snapshot 适配）。"""

    async def save_snapshot(
        self, target: EvaluationTarget, snapshot: EvidenceSnapshot,
    ) -> str: ...


class SubmitSampler(Protocol):
    """样本提交端口（EvaluationService 的两个用例入口）。"""

    async def definitions_for_target(
        self, target_kind: str,
    ) -> tuple[Any, ...]: ...

    async def submit_sample(
        self, request: SubmitSampleRequest,
    ) -> SubmitSampleResult: ...


class ConstraintParserPort(Protocol):
    """约束解析端口（共享 ConstraintParser 实例，摘要密钥同源）。

    ``digest_key`` 为镜像副本密钥材料（内容摘要密钥经
    derive_constraint_digest_key 派生），供 content 规则核验复用。"""

    digest_key: bytes

    def parse(
        self, goal_text: Any, *, structured: Mapping[str, Any] | None = None,
    ) -> ParsedConstraints: ...


# ---------------------------------------------------------------------------
# 报告码点计数（spec：去 BOM、统一 LF、去首尾空白后数 Unicode 码点，
# 保留内部空白；200/201 边界由此函数决定）
# ---------------------------------------------------------------------------


def normalize_report_text(raw: bytes | str) -> str:
    """交付报告文本统一归一化：UTF-8 解码、CRLF/CR -> LF、去 BOM、
    去首尾空白（内部空白保留）。"""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8")
    else:
        text = raw
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # 先剥首尾空白再去 BOM：纯 strip 会让前导空白后的 BOM 幸存并被
    # 计入码点（评审缺陷 7）；BOM 剥除后再剥一次尾部空白
    text = text.strip()
    if text.startswith("﻿"):
        text = text[1:]
    return text.strip()


def count_report_codepoints(raw: bytes | str) -> int:
    """按 spec 口径统计报告 Unicode 码点数（首尾空白不计、内部空白计入）。"""
    return len(normalize_report_text(raw))


# ---------------------------------------------------------------------------
# 约束项标识（SideEffectEvidence 槽位）：确定性、稳定，进入唯一写入证据
# ---------------------------------------------------------------------------


def _rule_key(rule: Mapping[str, Any]) -> str:
    kind = rule.get("kind")
    if kind == RULE_KIND_DELIVERY:
        return "delivery"
    if kind == RULE_KIND_WORD_COUNT:
        return f"wc:{rule.get('target')}"
    if kind == RULE_KIND_FILE_NAMES:
        return "files"
    if kind == RULE_KIND_CONTENT:
        return f"content:{rule.get('file')}"
    return "unparsed"


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse_iso(text: Any) -> datetime | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # 防御归一：store 现写 tz-aware 值；naive 值按 UTC 对齐，绝不
        # 让无时区文本毒化绝对截止比较（评审缺陷 6）
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _status_value(status: Any) -> str:
    value = getattr(status, "value", status)
    return str(value) if value is not None else ""


class EvaluationTaskTerminalService:
    """任务终态 reconciler：按键补查 -> 终态清单核验 -> 三态判分提交。

    生命周期（与 T4/T5 装配方式一致，main 接线在 T11）：
    - ``start()`` / ``stop()`` 管理 lifespan 周期循环；B 类关闭
      （enabled=False）时循环永不启动；
    - ``run_loop()`` 启动即扫一次，随后按 scan_seconds 周期或唤醒事件
      触发 ``scan_once()``；
    - ``wake_link(task_id)``：关联提交立即按键唤醒（组合根经监听器
      ``set_terminal_service`` 后填充接线；task_api 直接创建路径落库后
      调用，失败由调用方隔离）；
    - ``notify_task_terminal(task_id)``：终态通知仅唤醒有效（pending）
      关联，否则丢弃并计数。
    """

    def __init__(
        self,
        *,
        task_reader: TaskReader,
        manifest_reader: TerminalManifestReader,
        artifact_port: ArtifactVerificationPort,
        store: TaskLinkStore,
        constraints: ConstraintParserPort,
        evidence_store: SnapshotSink,
        evaluation_service: SubmitSampler,
        clock: Callable[[], datetime] | None = None,
        service: str = "n-agent",
        enabled: bool = True,
        scan_seconds: float = 30.0,
        verify_window_seconds: int = 600,
        counters: EvaluationCaptureCounters | None = None,
        execution_run_resolver: Callable[[str], Awaitable[str | None]] | None = None,
    ) -> None:
        self._task_reader = task_reader
        self._manifest_reader = manifest_reader
        self._artifact_port = artifact_port
        self._store = store
        self._constraints = constraints
        self._evidence_store = evidence_store
        self._evaluation_service = evaluation_service
        self._execution_run_resolver = execution_run_resolver
        self._clock = clock or (
            lambda: datetime.now(timezone.utc)
        )
        self._service = service
        self._enabled = bool(enabled)
        self.scan_seconds = float(scan_seconds)
        self._verify_window_seconds = int(verify_window_seconds)
        self.counters = counters or EvaluationCaptureCounters()
        self._wakeup = asyncio.Event()
        self._loop_task: asyncio.Task | None = None
        # 终态快照去重缓存（评审缺陷 5）：producer_event_id -> (ref, hash)。
        # 提交重试复用同一快照引用，避免每次重试都重复落盘/登记（同内容
        # 再登记为幂等，但内容变化的历史重试会留下等待 TTL 回收的孤儿）。
        # 进程内生效；跨重启的同内容重放由内容寻址文件与内容键登记幂等
        # 收敛。上限 _SNAPSHOT_CACHE_MAX，FIFO 淘汰。
        self._snapshot_cache: dict[str, tuple[str, str]] = {}

    # -- 生命周期 ------------------------------------------------------------

    @property
    def loop_task(self) -> asyncio.Task | None:
        return self._loop_task

    async def start(self) -> None:
        """启动 lifespan 周期循环（启动即扫一次）。B 类关闭不启动。"""
        if not self._enabled or self._loop_task is not None:
            return
        self._loop_task = asyncio.create_task(self.run_loop())

    async def stop(self) -> None:
        """停止循环（cancel + 等待收敛，不向调用方传播取消异常）。"""
        task = self._loop_task
        self._loop_task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    def wake_link(self, task_id: str) -> None:
        """关联提交立即按键唤醒（周期等待提前进入下一轮扫描）。

        由组合根经 ``EvaluationTaskLinkageListener.set_terminal_service``
        后填充接线（T11）：task_api 直接创建路径关联落库成功后调用；
        聊天工具路径的 capture 链路无唤醒缝，其关联由周期扫描收敛。
        唤醒失败由调用方隔离（仅记日志，不影响落库结果）。"""
        self._wakeup.set()

    async def notify_task_terminal(self, task_id: str) -> dict[str, Any]:
        """终态通知：仅唤醒有效（pending）关联，否则丢弃。

        仅把"关联不存在"（端口文档化的缺省形态）视为无效；存储故障等
        其他异常按独立错误计数后向上传播，绝不与"无有效关联"混同，
        也不吞编程错误（评审缺陷 3）。"""
        try:
            link = await self._store.get_task_link(task_id)
        except EvaluationNotFoundError:
            link = None
        if link is None:
            self._bump("task_terminal_notify_dropped")
            return {"woken": False}
        if (
            link.get("status", TASK_LINK_PENDING) == TASK_LINK_PENDING
            and not link.get("revoked_at")
        ):
            self._wakeup.set()
            return {"woken": True}
        self._bump("task_terminal_notify_dropped")
        return {"woken": False}

    async def run_loop(self) -> None:
        """周期循环：启动即扫一次，随后等待唤醒事件或扫描间隔超时。"""
        while True:
            try:
                await self.scan_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("evaluation task terminal scan failed")
                self._bump("task_terminal_scan_failed")
            try:
                await asyncio.wait_for(
                    self._wakeup.wait(), timeout=self.scan_seconds,
                )
            except asyncio.TimeoutError:
                pass
            self._wakeup.clear()

    # -- 扫描主流程 -----------------------------------------------------------

    def _bump(self, name: str, count: int = 1) -> None:
        try:
            self.counters.bump(name)
        except Exception:
            pass

    async def scan_once(self) -> dict[str, int]:
        """遍历 open 关联，逐条按键补查并处理；异常隔离计数不中断。

        返回统一键集 processed/submitted/closed/pending（B 类关闭时全
        零，键集一致便于消费方聚合，评审缺陷 9）。"""
        if not self._enabled:
            self._bump("task_terminal_disabled_scan")
            return {
                "processed": 0, "submitted": 0, "closed": 0, "pending": 0,
            }
        summary = {"processed": 0, "submitted": 0, "closed": 0, "pending": 0}
        for link in await self._store.list_open_task_links():
            task_id = str(link.get("task_id") or "")
            if not task_id:
                continue
            summary["processed"] += 1
            try:
                outcome = await self._process_link(dict(link))
            except Exception:
                self._bump("task_terminal_failed")
                logger.warning(
                    "evaluation task terminal processing failed: task_id=%s",
                    task_id,
                    exc_info=True,
                )
                summary["pending"] += 1
                continue
            if outcome == "submitted":
                summary["submitted"] += 1
                summary["closed"] += 1
            elif outcome == "closed":
                # 已关闭但未提交（如撤销关联清理）：单独计数，不虚增提交
                summary["closed"] += 1
            else:
                summary["pending"] += 1
        return summary

    async def _process_link(self, link: dict[str, Any]) -> str:
        """处理单条 open 关联；返回 "submitted"（已提交并关闭）、
        "closed"（仅关闭未提交）或 "pending"（保持可重试）。"""
        task_id = str(link.get("task_id") or "")
        if link.get("revoked_at"):
            # 已撤销关联：迟到创建不重建评估，直接离开 open 集合
            #（只关闭、不提交，评审缺陷 4）
            await self._store.close_task_link(task_id)
            self._bump("task_terminal_revoked_closed")
            return "closed"
        task = await self._task_reader.get_task(task_id)
        if task is None:
            # 任务缺失（撤销后迟到创建等）：无法按键补查，保持 pending
            self._bump("task_terminal_task_missing")
            return "pending"
        status = _status_value(getattr(task, "status", ""))
        if status in NEVER_TIMED_OUT_STATUSES:
            # queued/running/waiting_approval 永不超时，保持 pending
            return "pending"
        if status not in TERMINAL_TASK_STATUSES:
            # 未知状态：保守保持 pending（不设业务超时、不推定失败）
            return "pending"

        frozen_version = str(
            link.get("terminal_version") or getattr(task, "version", 1)
        )
        parsed = self._parse_constraints(link, task)
        needs_deliverables = parsed is not None and not parsed.is_empty

        if status != "succeeded":
            # failed / cancelled / expired：按交付未成功计 false（终态单列，
            # 取消不解释为模型错误）。首次确认即条件冻结终态版本（键稳定：
            # 同一执行后续元数据更新不得换键，提交重试也不换键）。
            frozen_version = await self._ensure_frozen_version(
                task_id, frozen_version,
            )
            await self._build_and_submit(
                link=link,
                task=task,
                task_id=task_id,
                frozen_version=frozen_version,
                terminal_status=status,
                completion_reported=False,
                side_effect_evidence={
                    "expected": [SIDE_EFFECT_TERMINAL_SUCCESS],
                    "verified": [],
                },
                applicability={"agent.task_success": "applicable"},
                scope=SCOPE_STATUS_ONLY,
                manifest=None,
            )
            return await self._close_after_submit(task_id)

        # succeeded：等待完成清单（仅成功且需制品的任务）
        manifest = await self._manifest_reader.load(task_id)
        completion_signal = bool(
            manifest is not None and manifest.get("completion_reported")
        )
        if needs_deliverables and not completion_signal:
            deadline = await self._resolve_deadline(
                task_id, link, frozen_version,
            )
            if deadline is None:
                # 冻结未生效（并发竞争者已冻结后 link 被关闭等）：本轮
                # 不提交，保持 pending 由下一轮按权威状态收敛
                return "pending"
            if self._clock() < deadline:
                return "pending"  # deadline 前重查，不提交不延长
            # 绝对截止后仍缺（或持久化截止损坏视为到期，评审缺陷 6：
            # 不悬挂、不续期）-> skipped(evidence_missing, manifest_unknown)
            frozen_version = await self._ensure_frozen_version(
                task_id, frozen_version,
            )
            await self._build_and_submit(
                link=link,
                task=task,
                task_id=task_id,
                frozen_version=frozen_version,
                terminal_status=status,
                completion_reported=False,
                side_effect_evidence=None,
                applicability={
                    "agent.task_success": {
                        "applicability": "unknown",
                        "detail": "manifest_unknown",
                    },
                },
                scope=SCOPE_DELIVERABLES,
                manifest=None,
            )
            return await self._close_after_submit(task_id)

        # 完成清单可见（或无额外交付要求）：核验交付并三态判分。
        # 首次确认即条件冻结终态版本（状态仅验/交付核验路径同样冻结，
        # 保证提交重试与元数据更新不换键）。
        frozen_version = await self._ensure_frozen_version(
            task_id, frozen_version,
        )
        verdict = await self._verify_deliverables(
            parsed=parsed,
            task=task,
            manifest=manifest,
            task_id=task_id,
        )
        side_effect, applicability, scope = verdict
        await self._build_and_submit(
            link=link,
            task=task,
            task_id=task_id,
            frozen_version=frozen_version,
            terminal_status=status,
            completion_reported=completion_signal or not needs_deliverables,
            side_effect_evidence=side_effect,
            applicability=applicability,
            scope=scope,
            manifest=manifest,
        )
        return await self._close_after_submit(task_id)

    async def _reload_link(
        self, task_id: str, fallback: Mapping[str, Any] | None,
    ) -> Mapping[str, Any] | None:
        """按键重读关联权威状态；读取失败回落调用方快照。"""
        try:
            return dict(await self._store.get_task_link(task_id))
        except Exception:
            return fallback

    async def _ensure_frozen_version(
        self, task_id: str, frozen_version: str,
    ) -> str:
        """条件冻结终态版本并返回权威冻结值（评审缺陷 2）。

        条件列级 UPDATE（status='pending' AND terminal_version IS NULL）
        绝不整行覆盖——过期快照的整行写会把 closed 行复活回 pending。
        冻结竞争失败（并发竞争者先冻结）时重读权威值：首次确认版本
        胜出，键稳定。"""
        applied = await self._store.freeze_task_link(
            task_id, terminal_version=frozen_version,
        )
        if applied:
            return frozen_version
        link = await self._reload_link(task_id, None)
        frozen = link.get("terminal_version") if link else None
        return str(frozen) if frozen else frozen_version

    async def _freeze_deadline(self, task_id: str, frozen_version: str) -> None:
        """首次确认条件冻结：版本 + 绝对截止单条条件 UPDATE 原子写入
        （不续期、不复活已关闭链接）。"""
        await self._store.freeze_task_link(
            task_id,
            terminal_version=frozen_version,
            terminal_deadline_at=_iso(
                self._clock() + timedelta(seconds=self._verify_window_seconds)
            ),
        )

    async def _resolve_deadline(
        self, task_id: str, link: Mapping[str, Any], frozen_version: str,
    ) -> datetime | None:
        """解析绝对截止；尚未冻结时执行首次确认条件冻结并重读权威状态
        （并发竞争者可能已冻结：以库内值为准，绝不以过期快照延长）。"""
        deadline_text = link.get("terminal_deadline_at")
        deadline = _parse_iso(deadline_text)
        if deadline_text and deadline is None:
            # 持久化截止损坏（不可解析）：视为到期，不悬挂（评审缺陷 6）
            return self._clock() - timedelta(seconds=1)
        if deadline is not None:
            return deadline
        await self._freeze_deadline(task_id, frozen_version)
        link_now = await self._reload_link(task_id, link)
        deadline = _parse_iso((link_now or {}).get("terminal_deadline_at"))
        # 权威冻结版本由提交前的 _ensure_frozen_version 从库内收敛
        # （并发竞争者先冻结时以其值为准，键稳定）
        return deadline

    def _parse_constraints(
        self, link: Mapping[str, Any], task: Any,
    ) -> ParsedConstraints:
        # 聊天以受保护原始请求为准，task_api 按 task.body；工具改写不放宽。
        # link.frozen_submission 列不被消费：约束解析是确定性的
        # （parse_constraints 对同一 (goal, structured, key_version,
        # digest_key) 恒等产出），按 protected_goal/task.body 重解析与
        # 持久化清单等价；该列保留给未来"封存提交证据"使用，不新增机制。
        goal = link.get("protected_goal") or getattr(task, "body", "") or ""
        return self._constraints.parse(goal)

    async def _close_after_submit(self, task_id: str) -> str:
        await self._store.close_task_link(task_id)
        self._bump("task_terminal_closed")
        return "submitted"

    # -- 交付核验与三态聚合 -----------------------------------------------------

    async def _verify_deliverables(
        self,
        *,
        parsed: ParsedConstraints,
        task: Any,
        manifest: Mapping[str, Any] | None,
        task_id: str,
    ) -> tuple[dict[str, list[str]] | None, dict[str, Any], str]:
        """核验全部约束并聚合三态。

        返回 (side_effect_evidence, applicability, scope)：
        - 确定违反 -> (expected/verified 差集, applicable, deliverables)；
        - 全覆盖 -> (expected == verified, applicable, deliverables)；
        - 未知项且无违反 -> (None, unknown + 子码, deliverables)。
        """
        if parsed is None or parsed.is_empty:
            # 无额外要求：仅验状态并标范围
            return (
                {
                    "expected": [SIDE_EFFECT_TERMINAL_SUCCESS],
                    "verified": [SIDE_EFFECT_TERMINAL_SUCCESS],
                },
                {"agent.task_success": "applicable"},
                SCOPE_STATUS_ONLY,
            )

        registered = list(await self._artifact_port.task_registered_artifacts(task_id))
        # 归属核验：注册项必须归属本任务（错归属不可作证据，也不能据此
        # 判 false —— 归属不明记缺证）
        foreign = [
            e for e in registered
            if str(e.get("source_context_ref") or "") != task_id
        ]
        if foreign:
            return (
                None,
                {
                    "agent.task_success": {
                        "applicability": "unknown",
                        "detail": "ownership_unknown",
                    },
                },
                SCOPE_DELIVERABLES,
            )

        manifest_artifacts = _manifest_artifacts(manifest)
        checks: list[tuple[str, str, str | None]] = []
        # 期望恒含终态成功（succeeded 分支已证明）
        checks.append((SIDE_EFFECT_TERMINAL_SUCCESS, "verified", None))
        matched = _match_declared_files(parsed, registered, manifest_artifacts)

        for rule in parsed.rules:
            key = _rule_key(rule)
            state, detail = await self._verify_rule(
                rule=rule,
                registered=registered,
                manifest=manifest,
                matched=matched,
            )
            checks.append((key, state, detail))

        violated = [c for c in checks if c[1] == "violated"]
        unknown = [c for c in checks if c[1] == "unknown"]
        if violated:
            # 确定违反优先 false（余项未知不影响 false 判定）
            return (
                {
                    "expected": [c[0] for c in checks],
                    "verified": [c[0] for c in checks if c[1] == "verified"],
                },
                {"agent.task_success": "applicable"},
                SCOPE_DELIVERABLES,
            )
        if unknown:
            return (
                None,
                {
                    "agent.task_success": {
                        "applicability": "unknown",
                        "detail": _unknown_detail_code(unknown),
                    },
                },
                SCOPE_DELIVERABLES,
            )
        return (
            {
                "expected": [c[0] for c in checks],
                "verified": [c[0] for c in checks if c[1] == "verified"],
            },
            {"agent.task_success": "applicable"},
            SCOPE_DELIVERABLES,
        )

    async def _verify_rule(
        self,
        *,
        rule: Mapping[str, Any],
        registered: list[Mapping[str, Any]],
        manifest: Mapping[str, Any] | None,
        matched: dict[str, Mapping[str, Any]],
    ) -> tuple[str, str | None]:
        """核验单条约束；返回 (state, detail)，state ∈ verified/violated/
        unknown。"""
        kind = rule.get("kind")
        if kind == RULE_KIND_UNPARSED:
            # 无法解析的显式要求：不计 verified，不推定失败
            return "unknown", "constraint_unparsed"
        if kind == RULE_KIND_DELIVERY:
            # 以制品形式交付：以本任务名下已注册项为准（权威注册集合）。
            # 完成清单可见但注册项为零 -> 确认缺件（少件确定时判 false）；
            # 注意此分支仅在完成信号已可见时到达，绝不能因清单未就绪
            # 误判，也不允许在清单可见却零注册时悬挂等待。
            if registered:
                return "verified", None
            return "violated", None
        if kind == RULE_KIND_FILE_NAMES:
            names = [str(n) for n in rule.get("names") or ()]
            missing = [n for n in names if n not in matched]
            if missing:
                return "violated", None
            return "verified", None
        if kind == RULE_KIND_WORD_COUNT:
            max_bound = rule.get("max")
            if not isinstance(max_bound, int) or isinstance(max_bound, bool):
                return "unknown", None
            target = str(rule.get("target") or "answer")
            source = self._select_word_count_source(
                target, registered, manifest,
            )
            if source is _WC_SOURCE_UNKNOWN:
                return "unknown", None
            if source is _WC_SOURCE_SUMMARY:
                summary = str(
                    (manifest or {}).get("summary") or ""
                ) if isinstance(manifest, Mapping) else ""
                if not summary:
                    # 空完成摘要：无证据可核（绝不以 0 码点虚假通过，
                    # 评审缺陷 11）
                    return "unknown", None
                count = count_report_codepoints(summary)
            else:
                try:
                    raw = await self._artifact_port.read_task_submission_content(
                        str(source["artifact_id"])
                    )
                except Exception:
                    return "unknown", "artifact_unreadable"
                count = count_report_codepoints(raw)
            if count <= max_bound:
                return "verified", None
            return "violated", None
        if kind == RULE_KIND_CONTENT:
            entry = matched.get(str(rule.get("file") or ""))
            if entry is None:
                return "violated", None
            try:
                raw = await self._artifact_port.read_task_submission_content(
                    str(entry["artifact_id"])
                )
            except Exception:
                return "unknown", "artifact_unreadable"
            try:
                ok = verify_content_digest(
                    raw.decode("utf-8"),
                    str(rule.get("digest") or ""),
                    digest_key=self._constraints.digest_key,
                )
            except Exception:
                return "unknown", "artifact_unreadable"
            return ("verified" if ok else "violated"), None
        # 未知规则种类：按缺证处理
        return "unknown", None

    def _select_word_count_source(
        self,
        target: str,
        registered: list[Mapping[str, Any]],
        manifest: Mapping[str, Any] | None,
    ) -> Any:
        """字数核验对象选择（确定性优先级）：
        - 返回注册项 Mapping -> 按提交修订内容计数；
        - 返回 _WC_SOURCE_SUMMARY -> 按完成摘要计数（仅 answer 目标：
          摘要/回答文本即其预期载体）；
        - 返回 _WC_SOURCE_UNKNOWN -> 证据缺失。绑定制品的 wc 目标
          （wc:report 等）绝不回落完成摘要——制品未交付时不得凭摘要
          判 true（摘要不是报告交付本身）。
        """
        if target == "answer":
            return _WC_SOURCE_SUMMARY
        named = [
            e for e in registered
            if any(token in str(e.get("name") or "").lower()
                   for token in _REPORT_NAME_TOKENS)
        ]
        if len(named) == 1:
            return named[0]
        if not named and len(registered) == 1:
            return registered[0]
        return _WC_SOURCE_UNKNOWN

    # -- 终态快照构建与提交 ------------------------------------------------------

    async def _resolve_execution_run(self, value: str) -> str | None:
        """任务域 run_id -> 真实执行 agent_run（fail-soft，见注入端口）。

        解析端口缺失、未命中或故障一律返回 None，由调用方回落创建关联
        父 run；不抛异常、不中断终态提交（与相邻读端口 fail-soft 同口径）。
        """
        resolver = self._execution_run_resolver
        if resolver is None:
            return None
        try:
            return await resolver(value)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "execution run resolution failed for %s (%s)",
                value, type(exc).__name__, exc_info=True,
            )
            return None

    async def _build_and_submit(
        self,
        *,
        link: Mapping[str, Any],
        task: Any,
        task_id: str,
        frozen_version: str,
        terminal_status: str,
        completion_reported: bool,
        side_effect_evidence: dict[str, list[str]] | None,
        applicability: dict[str, Any],
        scope: str,
        manifest: Mapping[str, Any] | None = None,
    ) -> None:
        content: dict[str, Any] = {
            "completion_reported": bool(completion_reported),
            "side_effect_evidence": side_effect_evidence,
            "applicability": applicability,
            "task_facts": {
                "task_id": task_id,
                "terminal_status": terminal_status,
                "version": frozen_version,
            },
            "verification_scope": scope,
        }
        snapshot = EvidenceSnapshot(
            content=content,
            redaction_version=TERMINAL_REDACTION_VERSION,
        )
        # 绑定真实执行 run 与 worker trace/span（spec：关联实际执行身份，
        # 无可用观测身份则留空，绝不构造假 ID）。执行 run 以完成清单的
        # run_id 为准，但清单 run_id 是任务域 ID（task_runs.id），须经
        # 解析端口映射为真实执行 agent_run（agent_runs.id）；解析端口
        # 缺失/未命中/故障时回落创建关联的父 run（业务关联身份），绝不
        # 把任务域 ID 写进 kind=agent_run 的运行身份。trace 身份来自清单
        # 携带的 W3C traceparent 载体（与采集端同一解析权威，非法/缺失
        # 一律留空）。
        exec_run_id = (
            manifest.get("run_id") if isinstance(manifest, Mapping) else None
        )
        if exec_run_id is None or str(exec_run_id) == "":
            exec_run_id = link.get("parent_run_id")
        else:
            resolved = await self._resolve_execution_run(str(exec_run_id))
            exec_run_id = resolved if resolved else link.get("parent_run_id")
        trace_id, span_id = _identity_from_trace_carrier(
            manifest if isinstance(manifest, Mapping) else None,
        )
        target = EvaluationTarget(
            service=self._service,
            kind="agent_run",
            subject_id=f"{TASK_SUBJECT_PREFIX}{task_id}",
            subject_revision=frozen_version,
            run_id=str(exec_run_id) if exec_run_id else None,
            session_id=(
                str(link.get("origin_session_id"))
                if link.get("origin_session_id") else None
            ),
            trace_id=trace_id,
            span_id=span_id,
        )
        # 快照去重（评审缺陷 5）：同 producer_event_id 且内容未变（同
        # content_sha256）的重试复用已登记引用，不重复 save_snapshot；
        # 内容变化（判定输入真的变了）才重新落盘
        event_id = TERMINAL_EVENT_ID_TEMPLATE.format(
            task_id=task_id, version=frozen_version,
        )
        cached = self._snapshot_cache.get(event_id)
        if cached is not None and cached[1] == snapshot.content_sha256:
            snapshot_ref, snapshot_hash = cached
        else:
            snapshot_ref = await self._evidence_store.save_snapshot(
                target, snapshot,
            )
            snapshot_hash = snapshot.content_sha256
            self._snapshot_cache[event_id] = (snapshot_ref, snapshot_hash)
            while len(self._snapshot_cache) > _SNAPSHOT_CACHE_MAX:
                self._snapshot_cache.pop(next(iter(self._snapshot_cache)))
        # 仅展开在线启用的定义（禁用不建作业；未注册时样本仅登记）
        definitions = await self._evaluation_service.definitions_for_target(
            "agent_run"
        )
        request = SubmitSampleRequest(
            producer_event_id=event_id,
            service=self._service,
            target=target,
            definitions=tuple(definitions),
            evidence_targets=self._evidence_targets(link, task_id),
            snapshot_ref=snapshot_ref,
            snapshot_hash=snapshot.content_sha256,
            schema_version=CAPTURE_SNAPSHOT_SCHEMA_VERSION,
            captured_at=_iso(self._clock()),
            sample_probability=1.0,
            sampling_policy_version=str(link.get("policy_version") or ""),
            cohort="random",
        )
        await self._evaluation_service.submit_sample(request)
        self._bump("task_terminal_submitted")

    def _evidence_targets(
        self, link: Mapping[str, Any], task_id: str,
    ) -> tuple[dict[str, str], ...]:
        targets: list[dict[str, str]] = []
        session_id = str(link.get("origin_session_id") or "")
        if session_id:
            targets.append({
                "source_service": self._service,
                "subject_kind": "session",
                "subject_id": session_id,
                "subject_revision": "",
            })
        targets.append({
            "source_service": self._service,
            "subject_kind": "agent_run",
            "subject_id": str(link.get("parent_run_id") or task_id),
            "subject_revision": "",
        })
        return tuple(targets)


def _manifest_artifacts(
    manifest: Mapping[str, Any] | None,
) -> list[Mapping[str, Any]]:
    if not isinstance(manifest, Mapping):
        return []
    raw = manifest.get("artifacts")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def _task_relative_path(item: Mapping[str, Any]) -> str:
    """清单条目的任务内相对路径（workspace: 引用剥前缀，内联制品取名）。"""
    ref = str(item.get("storage_ref") or "")
    if ref.startswith("workspace:"):
        return ref.split("workspace:", 1)[1]
    return str(item.get("name") or ref)


# 注册项 source_ref 的提交序号（task:{tid}:run:{rid}:artifact:{ordinal}）
_SOURCE_REF_ORDINAL_RE = re.compile(r"artifact:(\d+)$")


def _registered_ordinal(entry: Mapping[str, Any]) -> int | None:
    match = _SOURCE_REF_ORDINAL_RE.search(str(entry.get("source_ref") or ""))
    return int(match.group(1)) if match else None


def _match_declared_files(
    parsed: ParsedConstraints,
    registered: list[Mapping[str, Any]],
    manifest_artifacts: list[Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    """声明文件 -> 本任务注册项匹配（spec：按任务内相对路径逐件匹配，
    核对声明的存储类型；同一注册项不可抵充两件）。

    - 声明名与清单任务内相对路径精确相等才匹配：basename 声明不得跨
      目录交叉匹配（sub/a.md 不能抵充声明的 a.md）；
    - 清单条目与注册项按制品名对齐（同名多件按 source_ref 提交序号），
      且清单声明的 mime（存储类型）与注册项 mime 一致才可抵充；
    - 清单未携带制品路径时按注册项名精确匹配兜底。
    """
    declared: set[str] = set()
    for rule in parsed.rules:
        if rule.get("kind") == RULE_KIND_FILE_NAMES:
            declared.update(str(n) for n in rule.get("names") or ())
        elif rule.get("kind") == RULE_KIND_CONTENT:
            declared.add(str(rule.get("file") or ""))
    if not declared:
        return {}
    used: set[str] = set()

    def pick_registered(
        item: Mapping[str, Any], position: int,
    ) -> Mapping[str, Any] | None:
        """清单条目 -> 注册项对齐：按制品名，同名多件按提交序号。"""
        name = str(item.get("name") or "")
        candidates = [
            e for e in registered
            if str(e.get("name") or "") == name
            and str(e.get("artifact_id") or "") not in used
        ]
        if not candidates:
            return None
        # 同名多件按 source_ref 提交序号对齐（清单条目位置即提交序；
        # 用 enumerate 位置而非 dict 等值查找，评审缺陷 8）
        for entry in candidates:
            if _registered_ordinal(entry) == position:
                return entry
        return candidates[0]

    matched: dict[str, Mapping[str, Any]] = {}
    for name in sorted(declared):
        if not name:
            continue
        if manifest_artifacts:
            for position, item in enumerate(manifest_artifacts):
                if _task_relative_path(item) != name:
                    continue  # 跨目录同名不交叉匹配
                entry = pick_registered(item, position)
                if entry is None:
                    continue
                declared_mime = item.get("mime")
                if (
                    declared_mime
                    and str(declared_mime) != str(entry.get("mime") or "")
                ):
                    continue  # 存储类型不符：不可抵充
                matched[name] = entry
                used.add(str(entry.get("artifact_id") or ""))
                break
        else:
            # 清单未声明制品：按注册项名精确匹配（无路径可核对）
            for entry in registered:
                entry_id = str(entry.get("artifact_id") or "")
                if entry_id in used:
                    continue
                if str(entry.get("name") or "") == name:
                    matched[name] = entry
                    used.add(entry_id)
                    break
    return matched


def _unknown_detail_code(
    unknown: list[tuple[str, str, str | None]],
) -> str:
    """未知项子码：unparsed 约束优先，其次制品不可读，最后缺清单。"""
    details = [c[2] for c in unknown if c[2]]
    if "constraint_unparsed" in details:
        return "constraint_unparsed"
    if "artifact_unreadable" in details:
        return "artifact_unreadable"
    if "ownership_unknown" in details:
        return "ownership_unknown"
    return "manifest_unknown"
