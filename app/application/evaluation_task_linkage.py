# app/application/evaluation_task_linkage.py
"""task_api 直接创建路径的评估准入 + 采样 + 任务关联写入监听器
（plan T5，spec 决策 11）。

design decision 11：聊天工具创建跟随父 run 决策（capture 链路，见
evaluation_capture 的 _enqueue_task_links）；仅 task_api 直接创建按
"受信入口 + task_id 采样命中"独立准入：

  - B 类评估关闭（policy_provider 返回 None）-> 组合根不装配回调，
    监听器运行期也零行为；
  - creation_source 不在受信入口白名单（默认 dashboard/cli）-> 拒绝并
    计数（task_link_refused），不落库；
  - task_id 采样未命中 -> 计数（task_link_unsampled），不落库；
  - 已存在关联（聊天路径先行写入）-> created=False 跳过，绝不覆盖
    （保住聊天路径的会话/run 身份）；
  - task_api 创建不虚构对话来源：parent_run_id 恒为空，
    origin_session_id 只取任务真实值（通常为空）；
  - constraint_summary 按 task.body 解析，仅规则标识+计数+digest 版本；
  - 写失败隔离计数（task_link_failed），绝不阻断任务创建。

被 TaskService 以 ``task_created_listener`` 构造器注入；调用方为
TaskService 的后台消费者（put_nowait 后异步消费）。装配（main 组合根
接线）在 T11 完成，本模块只保证注入依赖即可独立工作。
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Mapping, Protocol

from app.application.evaluation_capture import (
    EvaluationCaptureCounters,
    EvaluationSamplingPolicy,
)
from app.domain.evaluation.errors import EvaluationNotFoundError

logger = logging.getLogger(__name__)

# task 关联的采样 subject 约定（与终态样本 subject_id 一致，T6 复用）
TASK_LINK_SUBJECT_PREFIX = "task:"

# 受信直接创建入口白名单（dashboard HTTP / CLI）。聊天工具路径不传
# creation_source，天然不在白名单（跟随父 run 的 capture 链路）；
# 未知来源拒绝并计数。
DEFAULT_CREATION_SOURCE_ALLOWLIST: tuple[str, ...] = ("dashboard", "cli")


class _TaskLike(Protocol):
    """监听器消费的任务最小投影（真实 Task 满足本协议）。"""

    id: str


class _ConstraintParserLike(Protocol):
    def parse(
        self, goal_text: Any, *, structured: Mapping[str, Any] | None = None,
    ) -> Any: ...


class _TaskLinkStoreLike(Protocol):
    async def upsert_task_link(self, link: Mapping[str, Any]) -> str: ...

    async def insert_task_link_if_absent(
        self, link: Mapping[str, Any],
    ) -> bool: ...

    async def get_task_link(self, task_id: str) -> Mapping[str, Any]: ...


class EvaluationTaskLinkageListener:
    """task_api 直接创建路径的准入 + 采样 + 任务关联写入。

    ``__call__`` 即 ``on_task_created``，可作为 TaskService 的
    ``task_created_listener`` 直接注入。返回 ``{"created": bool,
    "reason": str | None}`` 供测试与调用方观测；任何异常在内部隔离为
    计数（不阻断创建，不上抛）。
    """

    def __init__(
        self,
        *,
        policy_provider: Callable[[], EvaluationSamplingPolicy | None],
        constraints: _ConstraintParserLike,
        store: _TaskLinkStoreLike,
        counters: Any | None = None,
        service: str = "n-agent",
        creation_source_allowlist: tuple[str, ...] = DEFAULT_CREATION_SOURCE_ALLOWLIST,
    ) -> None:
        self._policy_provider = policy_provider
        self._constraints = constraints
        self._store = store
        self._service = service
        self._allowlist = frozenset(creation_source_allowlist)
        self.counters = counters or EvaluationCaptureCounters()
        # 终态 reconciler 引用（组合根后填充，T11；None = 未接线 -> 零
        # 唤醒，行为与未接线一致）
        self._terminal_service: Any | None = None

    # -- 计数（与捕获共用同一低基数词表） ------------------------------------

    def _bump(self, name: str) -> None:
        try:
            self.counters.bump(name)
        except Exception:
            pass

    # -- 准入主流程 -----------------------------------------------------------

    async def on_task_created(
        self, task: _TaskLike, creation_source: str | None,
    ) -> dict[str, Any]:
        """任务创建成功后的准入回调（TaskService 后台消费者调用）。

        B 类关闭（provider 返回 None）直接返回；随后依次检查来源白名单
        （未知来源拒绝计数）、task_id 采样、既有关联（跳过不覆盖），全部
        通过才解析 task.body 约束并幂等落库。
        """
        task_id = str(getattr(task, "id", "") or "")
        if not task_id:
            return {"created": False, "reason": "invalid_task"}
        try:
            return await self._admit(task, task_id, creation_source)
        except Exception:
            self._bump("task_link_failed")
            logger.warning(
                "evaluation task link admission failed: task_id=%s",
                task_id,
                exc_info=True,
            )
            return {"created": False, "reason": "error"}

    __call__ = on_task_created

    async def _admit(
        self, task: _TaskLike, task_id: str, creation_source: str | None,
    ) -> dict[str, Any]:
        policy = self._policy_provider()
        if policy is None:
            # B 类关闭：运行期零行为（组合根本不装配回调；注入兜底防御）
            return {"created": False, "reason": "disabled"}
        source = str(creation_source or "")
        if source not in self._allowlist:
            # 未知来源拒绝并计数；聊天工具路径不传 creation_source，
            # 天然被拒（其关联由父 run 的 capture 链路负责）
            self._bump("task_link_refused")
            return {"created": False, "reason": "source_not_allowed"}
        cohort = policy.cohort_for(
            self._service, f"{TASK_LINK_SUBJECT_PREFIX}{task_id}",
        )
        if cohort is None:
            self._bump("task_link_unsampled")
            return {"created": False, "reason": "not_sampled"}
        try:
            await self._store.get_task_link(task_id)
        except EvaluationNotFoundError:
            pass
        except Exception:
            # 既有状态不可判定（非"未找到"）：保守跳过，绝不覆盖
            self._bump("task_link_failed")
            logger.warning(
                "evaluation task link existence lookup failed: task_id=%s",
                task_id,
                exc_info=True,
            )
            return {"created": False, "reason": "lookup_failed"}
        else:
            self._bump("task_link_existed")
            return {"created": False, "reason": "already_linked"}

        body = getattr(task, "body", "") or ""
        parsed = self._constraints.parse(body)
        # 原子不覆盖：get-then-upsert 存在 TOCTOU 竞态（查询后、写入前
        # 聊天路径 capture 消费者可能先落库，真实 store 的 upsert 会对
        # 内容差异执行 UPDATE，抹掉聊天路径的会话/run 身份）。改用
        # INSERT ON CONFLICT(task_id) DO NOTHING：冲突时不写、不覆盖。
        created = await self._store.insert_task_link_if_absent({
            "task_id": task_id,
            "service": self._service,
            "owner": str(getattr(task, "created_by", "") or ""),
            "selected": True,
            "source": source,
            # 不虚构对话来源：origin_session_id 只取任务真实值（可为空）
            "origin_session_id": getattr(task, "origin_session_id", None)
            or None,
            "parent_run_id": None,
            "policy_version": policy.policy_version,
            "constraint_summary_json": parsed.summary,
            "status": "pending",
        })
        if not created:
            # 竞态败者：查询后聊天路径已写入 -> 计数跳过，绝不覆盖
            self._bump("task_link_existed")
            return {"created": False, "reason": "already_linked"}
        self._bump("task_link_written")
        self._wake_terminal(task_id)
        return {"created": True, "reason": None}

    def _wake_terminal(self, task_id: str) -> None:
        """关联落库立即按键唤醒终态 reconciler（plan T6 S3"关联提交立即
        按键唤醒"）。

        terminal_service 由组合根在终态服务构建后经 ``set_terminal_
        service`` 后填充（不经构造器注入——装配顺序上监听器先于终态
        服务创建；application 层内引用，无分层违规）。未填充（终态 B
        类关闭/评估子域未装配）为 None -> 跳过唤醒，行为与未接线一致；
        唤醒失败隔离（仅记日志，不影响 insert 结果与返回值）。"""
        terminal_service = self._terminal_service
        if terminal_service is None:
            return
        try:
            terminal_service.wake_link(task_id)
        except Exception:
            logger.warning(
                "evaluation task terminal wake failed: task_id=%s",
                task_id,
                exc_info=True,
            )

    def set_terminal_service(self, terminal_service: Any) -> None:
        """组合根后填充终态 reconciler 引用（None = 显式解除接线）。"""
        self._terminal_service = terminal_service
