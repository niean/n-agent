# app/application/evaluation_capture.py
"""线上评估捕获接线（spec 7.1，plan T16）。

在 AgentRun 最终业务结果可用的边界（agent_graph.finalize 之后）形成受控
评估快照，经确定性哈希抽样决策后，非阻塞放入生命周期托管的有界后台队列；
后台消费者把快照持久化（EvidenceStore）并登记样本（EvaluationService）
后由 Evaluation Worker 恢复执行。本模块只依赖 application/domain 层。

核心边界（spec 7.1）：
- 抽样：按 ``H(policy_version, service, subject_id) / 2^256 < p`` 决策，
  默认 p=0（关闭）；不依赖 Trace 是否 sampled，也不随重试重新抽签
  （同 subject 同决策，subject 由 session + 输入请求摘要确定性派生）。
  故障定向采样（failure_rate）使用同一哈希的另一阈值，独立记 cohort
  （failure 优先标记），不与随机样本混算总体质量。
- 快照内容（spec 6.3/7.1）：只包含允许字段——query/最终回答/允许的工具
  轨迹与副作用证明/真实消费的检索片段与稳定身份/真值引用/模型与目标
  版本/采集完整性/脱敏版本。按构造排除 SDK 对象、凭据、完整 system
  prompt 与受禁截图；脱敏先于入队，脱敏后的内容即实际评估输入。
- 捕获/入队异常不回滚业务成功：所有异常隔离为 capture_error 计数 +
  warning 日志；业务 finalize 路径永不等待网络或 Judge（入队为同步
  put_nowait，消费者在后台任务执行持久化）。
- 有界后台队列：asyncio.Queue(maxsize) 满时拒绝并计 queue_full，禁止
  每次捕获创建无界 task；消费者为单一生命周期任务（start/stop）。
- 覆盖率：eligible/selected/captured/capture_error/queue_full 累计计数
  （字段集与 ``PRODUCER_MEASURES`` 对齐，经组合根喂给
  EvaluationSnapshotHolder 的 producer Gauge；T20 接线）。T6 起并入
  run_context 扩展观测维度（状态四态、遗漏原因合计、未知遗漏、降级/
  省略/失败计数，spec-261214），同步登记 ``PRODUCER_MEASURES``。
- 证据缓冲淘汰不入 producer gauge 口径：buffer 淘汰（每键记录数/键数
  上限）只递增 buffer 自身的 ``dropped_total`` 并反映在快照
  ``capture_completeness.evidence_drops``，不计入 capture_error——
  capture_error 仅表示"本应捕获却失败"，与抽样率解耦。
- run_context 扩展（T6，spec-261214）：开关关闭（默认）时快照字节与
  主分支完全一致；开启时仅通过 policy/来源/cohort 检查后才经 T2
  select_run_context 生成 run_context.v1 嵌入快照顶层，候选不经
  buffer.record_* 登记（新证据不进按 session_id drain 的工具缓冲）；
  投影/选择/嵌入失败局部隔离，不回退原文、不丢合法基础快照。

真实消费的检索上下文来自 KnowledgeService 在真实检索结果返回处的就地
登记（KnowledgeSearchResult 可选 evaluation_context / 稳定版本字段，
向后兼容），工具轨迹来自 ToolService 执行后的就地登记；两者汇入
EvaluationCaptureBuffer（有界、按会话键），finalize 时 drain 汇聚为
快照内容。禁止再次查询 KB 重建上下文。

组合根接线（T20）：EvaluationCaptureService 实例注入 AgentGraphRunner
（构造参数 evaluation_capture）、ToolService 与 KnowledgeService（各自
的可选 evaluation_capture 参数，三者仅使用 ``buffer`` 属性的鸭子类型）。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import threading
import uuid
from collections import OrderedDict, deque
from collections.abc import Awaitable, Iterable
from contextvars import Context
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from fractions import Fraction
from functools import partial
from typing import Any, Callable, Mapping

from app.application.evaluation_service import SubmitSampleRequest
from app.application.evaluation_source_projection import (
    MAX_SOURCE_LENGTH,
    SOURCE_PROJECTION_VERSION_V3,
    _safe_source_filename,
    project_contexts_v3,
)
from app.application.run_context_projection import (
    RunContextCandidateSnapshot,
    redact_candidate_text,
)
from app.application.run_context_selection import (
    RunContextProjection,
    RunContextSourceDescriptor,
    degrade_run_context_for_snapshot,
    select_run_context,
)
from app.domain.evaluation.models import (
    EvaluationTarget,
    EvaluationValidationError,
    EvidenceSnapshot,
    EvidenceSnapshotOversizedError,
)
from app.domain.evaluation.run_context import RunContext
from app.domain.agent_run import current_run
from app.domain.knowledge import KnowledgeSearchResult
from app.domain.tool import ToolResultStatus
from app.utils.content_utils import extract_image_parts

logger = logging.getLogger(__name__)

# 快照 schema 版本（spec 6.3 evaluation_samples.schema_version）
CAPTURE_SNAPSHOT_SCHEMA_VERSION = "evaluation.snapshot.v1"
# 脱敏版本：脱敏是快照可复现性的一部分（spec 6.3）。v2（T20 质量复审
# m5 回归修复）：快照期固定叠加内建凭据形态正则（注入 redactor 之后
# 兜底），脱敏语义变化 bump 版本；该值为纯元数据（快照正文与引用行
# 透传，无条件分支消费方），与 sink redact_comment 独立、兼容
REDACTION_VERSION = "capture-redaction-v2"
# 抽样策略默认版本
SAMPLING_POLICY_VERSION = "capture-sampling-v1"

DEFAULT_QUEUE_MAXSIZE = 1000
DEFAULT_BUFFER_MAX_KEYS = 256
# T5：关停前任务关联队列的有界排空上限（秒）；超时后按原语义停止消费者
DEFAULT_TASK_LINK_DRAIN_SECONDS = 2.0
DEFAULT_BUFFER_MAX_RECORDS = 50

# 单条字符串在快照内的上限（UTF-8 字符数）；整快照 2MiB 上限由
# EvidenceSnapshot 构造期校验兜底
MAX_SNAPSHOT_FIELD_CHARS = 8192
# 记录登记时的单字符串截断上限（先截断、快照期再脱敏）
MAX_RECORD_FIELD_CHARS = 2048
# 快照内嵌套容器上限（键数/长度/深度）
MAX_SNAPSHOT_ITEMS = 64
MAX_SNAPSHOT_DEPTH = 8

# ---------------------------------------------------------------------------
# 适用性判定（plan-261216 T3，spec-261216 准入与适用性 1）。确定性、在进入
# Judge 前完成：采集端按本轮客观事实（请求意图、调用状态、证据完整性，
# 禁止从历史消息推断）逐指标产出 applicability 块，worker 按 definition_id
# 与版本消费。
# ---------------------------------------------------------------------------

# 检索证据的唯一工具名（KnowledgeService 登记的真实检索结果与 ToolService
# 登记的 search_knowledge 调用轨迹共用此标识；本地常量避免 application
# 模块间循环 import）
RETRIEVAL_TOOL_NAME = "search_knowledge"

# 采集端逐指标判定覆盖的定义集合（spec 1 指标表）。tool_contract 独立
# 运行（沿用真实运行的工具契约），不写 applicability 条目。
APPLICABILITY_KNOWN_DEFINITIONS: tuple[str, ...] = (
    "agent.answer_relevance",
    "agent.answer_faithfulness",
    "agent.task_success",
    "agent.scenario_assertions",
    "agent.scenario_quality",
)


# 请求文本中的检索意图信号（spec A6 / verify 3.1）：出现任一显式信号
# 时检索意图记为未知（交调用证据判定）；无任何信号才记为明确无检索
# 意图。只读本轮请求文本，不读工具可见性或历史消息。
_RETRIEVAL_INTENT_TEXT_MARKERS: tuple[str, ...] = (
    "知识库", "知识检索", "检索", "召回", "查资料", "查文档",
    "查一下文档", "查找文档", "文档里找", "搜索文档",
)
_RETRIEVAL_INTENT_ASCII_RE = re.compile(
    r"\b(?:ragflow|n-kb|kb|knowledge|retrieval|retrieve|rag|"
    r"search_knowledge)\b",
    re.IGNORECASE,
)


def _derive_retrieval_intent(query: str | None) -> str | None:
    """从本轮请求文本派生检索意图的客观事实（plan T3：只用本轮客观
    事实，禁止工具可见性推断）。

    返回 ``"none"`` 表示请求未表达任何检索/知识库意图；返回 None 表示
    意图未知（请求显式指向检索/知识库，或请求文本缺失无法判定），由
    调用状态与证据完整性继续判定。"""
    if not isinstance(query, str):
        return None
    text = query.strip()
    if not text:
        return None
    lowered = text.lower()
    if any(marker in text for marker in _RETRIEVAL_INTENT_TEXT_MARKERS):
        return None
    if _RETRIEVAL_INTENT_ASCII_RE.search(lowered):
        return None
    return "none"


def _faithfulness_verdict(
    evidence: Mapping[str, Any],
    retrieval_intent: str | None,
) -> tuple[str, str | None]:
    """agent.answer_faithfulness 判定（spec 1）。

    - 有可用证据（任一检索记录携带非空 chunks）评可判部分 -> applicable；
    - 有检索记录但全部空 chunks -> unknown(retrieval_empty)；
    - 有检索调用且存在失败调用 -> unknown(retrieval_failed)；
    - 有（成功）检索调用但无记录（证据丢失）-> unknown(retrieval_lost)；
    - 无调用无记录：仅明确无检索意图（retrieval_intent="none"）才
      not_applicable；其余意图未知 -> unknown(intent_unknown)。
    工具可见性（allowed_tools 等）不能证明意图：非检索工具轨迹不参与
    意图判定。
    """
    records = [
        record
        for record in (evidence.get("retrievals") or ())
        if isinstance(record, Mapping)
    ]
    calls = [
        trace
        for trace in (evidence.get("tools") or ())
        if isinstance(trace, Mapping)
        and trace.get("tool") == RETRIEVAL_TOOL_NAME
    ]
    if any(record.get("chunks") for record in records):
        return "applicable", None
    if records:
        return "unknown", "retrieval_empty"
    if calls:
        if any(
            str(trace.get("status") or "") != "success" for trace in calls
        ):
            return "unknown", "retrieval_failed"
        return "unknown", "retrieval_lost"
    if retrieval_intent == "none":
        return "not_applicable", None
    return "unknown", "intent_unknown"


def _scenario_verdict(
    scenario_contract: Mapping[str, Any] | None,
    evidence: Mapping[str, Any],
    *,
    contract_key: str,
) -> tuple[str, str | None]:
    """场景指标单项判定（spec 1）：分别检查契约——assertions 需要断言，
    quality 需要评分 rubric，单有场景名不同时启用两项（not_applicable）；
    已声明但执行证据缺失为 unknown(scenario_evidence_missing)；普通线上
    无场景契约为 not_applicable。"""
    declared = bool(
        scenario_contract and scenario_contract.get(contract_key)
    )
    if not declared:
        return "not_applicable", None
    if evidence.get("scenario_evidence"):
        return "applicable", None
    return "unknown", "scenario_evidence_missing"


# ---------------------------------------------------------------------------
# receipt-only 判定（plan-261216 T3b，spec-261216 answer_relevance 行）。
#
# 确定性豁免规则（两条同时满足才 not_applicable）：
# 1. 本轮受信 create_task 成功记录非空——created_task_ids 来自 T5 的
#    collect_created_tasks（assistant tool_calls 参数 + 对应 tool 消息
#    success 载荷的服务端轨迹提取），绝不从答案文本解析；伪造（本轮无
#    受信记录）、跨轮（本轮未创建）、失败或不确定（提取已排除失败结果，
#    答案自称成功但无记录）都不满足本条；
# 2. 整段答案逐行命中封闭回执模板集（见 _RECEIPT_LINE_PATTERNS）。
# 助手回执回复是 LLM 自由文本、无固定字面模板，故规则取"结构"而非
# "字面"：回执短语（封闭正则集合）+ 可选受限任务描述——引号成对包裹
# 短语（「」『』【】《》“”/""，开闭必须同对配对）或冒号后裸短语，两者
# 内容同界：<=40 字符且不含句读（。！？!?；;，,、）、换行与任何引号
# 字符（引号由配对模式自身消费）。冒号不在句读集合内，裸描述可含内部
# 冒号（如"写周报：明天交"），40 字符内容界是实际的 operative 约束。
# 40 字符上限使引号块无法夹带实质性回答内容（spec：短答含独立回答绝不
# 豁免），后跟可选句末标点与勾选装饰。保守方向（spec：无法确认时按
# 普通回答处理）：模板外任何残留内容（含逗号连接的跟进句、模板外
# 短语）、空答案均不豁免（正常评）。
# ---------------------------------------------------------------------------

# 行级装饰：前后空白与勾选符号；句末标点可选
_RECEIPT_DECORATION = r"[\s✅✓✔☑]*"
# 受限描述内容（引号/裸共用）：<=40 字符，不含句读（冒号除外，见上）、
# 换行与任何引号字符
_RECEIPT_DESC_CONTENT = r"[^「『【《》】』“”\"。！？!?；;，,、\n]{1,40}"
# 受限任务描述：引号成对包裹（逐对枚举开闭引号，拒绝错对如 「…”）
_RECEIPT_DESC_QUOTED = "(?:" + "|".join(
    f"{re.escape(open_)}{_RECEIPT_DESC_CONTENT}{re.escape(close_)}"
    for open_, close_ in (
        ("「", "」"), ("『", "』"), ("【", "】"),
        ("《", "》"), ("“", "”"), ('"', '"'),
    )
) + ")"
# 受限任务描述：裸短语（同样内容界；仅允许紧跟冒号；可含内部冒号）
_RECEIPT_DESC_BARE = _RECEIPT_DESC_CONTENT
# 模板尾部：可选任务描述（引号描述可不带冒号；裸描述必须带冒号）+ 可选
# 句末标点
_RECEIPT_TAIL = (
    rf"(?:[：:]?\s*{_RECEIPT_DESC_QUOTED}|[：:]\s*{_RECEIPT_DESC_BARE})?"
    rf"{_RECEIPT_DECORATION}[。！？!?]?"
)

# 封闭回执模板集（对单行 fullmatch，英文大小写不敏感）
_RECEIPT_LINE_PATTERNS: tuple[re.Pattern, ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        # 中文：已（经）（为你/为您/帮你/为您）创建（了）……任务
        rf"已(?:经)?(?:(?:为|帮)(?:你|您)?)?(?:成功)?创建(?:了)?"
        rf"(?:一个|一项)?(?:后台|异步)?任务(?:了|啦)?{_RECEIPT_TAIL}",
        # 中文：任务已（经）（成功）创建/提交/安排/登记（完成）（了）
        rf"(?:后台|异步)?任务已(?:经)?(?:成功)?(?:创建|提交|安排|登记)"
        rf"(?:完成)?(?:了)?{_RECEIPT_TAIL}",
        # 英文：I('ve) created a (background) task
        rf"i\s*(?:'ve|have)?\s+(?:successfully\s+)?created\s+"
        rf"(?:a|an|the)\s+(?:background\s+|async\s+)?task{_RECEIPT_TAIL}",
        # 英文：I('ve) submitted/scheduled/queued a (background) task
        rf"i\s*(?:'ve|have)?\s+(?:successfully\s+)?(?:submitted|scheduled|queued)"
        rf"\s+(?:a|an|the)\s+(?:background\s+|async\s+)?task{_RECEIPT_TAIL}",
        # 英文：(background) task (has been) created
        rf"(?:background\s+|async\s+)?task\s+(?:has\s+been\s+|was\s+|is\s+)?"
        rf"(?:successfully\s+)?created{_RECEIPT_TAIL}",
    )
)

# 行首 markdown 列表符号（剥除后参与模板匹配）
_RECEIPT_LINE_PREFIX = re.compile(r"^[-*•·]+\s*")


def _is_receipt_only_answer(
    created_task_ids: Iterable[str] | None,
    answer_text: str | None,
) -> bool:
    """receipt-only 结构判定（纯函数，T3b；规则见上方章节注释）。

    豁免要求：受信 created_task_ids 非空，且答案至少一行（剥除行首
    markdown 列表符号与加粗标记后）整体命中封闭回执模板集、其余非空行
    全部命中。纯格式行（仅列表/加粗标记、空白）不参与匹配，也不能单独
    构成回执。空答案不豁免（spec：无法确认时按普通回答处理）。
    """
    trusted_ids = {
        task_id for task_id in (created_task_ids or ())
        if isinstance(task_id, str) and task_id.strip()
    }
    if not trusted_ids:
        return False
    text = answer_text or ""
    if not text.strip():
        return False
    matched_any = False
    for raw_line in text.splitlines():
        line = _RECEIPT_LINE_PREFIX.sub("", raw_line).replace("**", "")
        line = line.strip()
        if not line:
            continue
        # ID 回执只接受本轮创建的真实任务。旧模板的裸描述不能绕过 ID 核对。
        receipt = re.fullmatch(r"已创建后台任务（ID：`(t_[0-9a-f]{16})`）。?", line)
        if receipt and receipt[1] in trusted_ids:
            matched_any = True
            continue
        tokens = re.findall(r"(?<![a-zA-Z0-9_])[tT]_[a-zA-Z0-9_-]+", line)
        if any(token not in trusted_ids for token in tokens):
            return False
        if any(
            pattern.fullmatch(line) for pattern in _RECEIPT_LINE_PATTERNS
        ):
            matched_any = True
        else:
            return False
    return matched_any


def _trusted_created_task_ids(created_tasks: Any) -> tuple[str, ...]:
    """从 T5 透传的受信 create_task 成功记录提取 task_id 集合。

    输入形状为 ``{"task_id","goal"}`` 映射列表（agent_graph 透传，失败/
    畸形/重复已在提取侧排除）；此处只做 best-effort 归一，任何异常按
    "无记录"处理（receipt-only 门保守不豁免）。
    """
    try:
        if not isinstance(created_tasks, (list, tuple)):
            return ()
        ids: list[str] = []
        for entry in created_tasks:
            if not isinstance(entry, Mapping):
                continue
            task_id = str(entry.get("task_id") or "").strip()
            if task_id:
                ids.append(task_id)
        return tuple(ids)
    except Exception:
        return ()


def _compute_applicability(
    *,
    evidence: Mapping[str, Any],
    enabled_definitions: Iterable[str] | None,
    scenario_contract: Mapping[str, Any] | None = None,
    retrieval_intent: str | None = None,
    created_task_ids: Iterable[str] | None = None,
    answer_text: str | None = None,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """采集端逐指标 applicability 判定（纯函数，spec-261216 准入与适用性）。

    - ``enabled_definitions``：采集期有效启用定义集合（与 worker 线上选择
      同一语义：target 成员 + 自动方法 + online_enabled）；None = 不过滤
      （对全部已知定义判定）。未启用的已知定义不写块、仅计数（未选仅
      低基数计数）；未启用定义不建作业。
    - ``scenario_contract``：本轮场景契约（可选；None = 普通线上样本）。
    - ``retrieval_intent``：本轮请求检索意图的明确事实（"none" = 明确无
      检索意图；None = 无法确定）。只允许本轮客观事实，禁止推断。
    - ``created_task_ids``：本轮受信 create_task 成功记录的 task_id 集合
      （T5 collect_created_tasks 提取；只作 receipt-only 判定的非空门，
      绝不从答案文本解析）。空/None = 本轮未创建任务。
    - ``answer_text``：本轮最终回答文本（receipt-only 模板匹配输入）。
    - 单项跳过不短路其他指标：逐指标独立判定。
    - ``agent.tool_contract`` 独立运行，不写条目。

    返回 (applicability 块, 未选已知定义元组)；块可能为空 dict（无已启用
    的已知定义时调用方不写键）。
    """
    enabled = (
        frozenset(enabled_definitions)
        if enabled_definitions is not None
        else None
    )
    block: dict[str, Any] = {}
    unselected: list[str] = []
    for definition_id in APPLICABILITY_KNOWN_DEFINITIONS:
        if enabled is not None and definition_id not in enabled:
            unselected.append(definition_id)
            continue
        if definition_id == "agent.answer_faithfulness":
            status, detail = _faithfulness_verdict(evidence, retrieval_intent)
        elif definition_id == "agent.task_success":
            # 普通聊天/受理样本 not_applicable；终态快照由 T6 单独产出
            # applicable（不经本采集路径）
            status, detail = "not_applicable", None
        elif definition_id == "agent.scenario_assertions":
            status, detail = _scenario_verdict(
                scenario_contract, evidence, contract_key="assertions",
            )
        elif definition_id == "agent.scenario_quality":
            status, detail = _scenario_verdict(
                scenario_contract, evidence, contract_key="rubric",
            )
        elif definition_id == "agent.answer_relevance":
            # receipt-only 回合（T3b：受信创建记录非空 + 整段仅命中封闭
            # 回执模板集）豁免；其余（含伪造、跨轮、含独立回答、空答案）
            # 正常评
            if _is_receipt_only_answer(created_task_ids, answer_text):
                status, detail = "not_applicable", None
            else:
                status, detail = "applicable", None
        else:
            # 未知定义 fail-closed：不写条目、不计未选（worker 对缺判定
            # 记 unknown，不推断豁免；与 T3 未知定义语义一致）
            continue
        block[definition_id] = (
            status
            if detail is None
            else {"applicability": status, "detail": detail}
        )
    return block, tuple(unselected)

# ---------------------------------------------------------------------------
# 图片证据采集上限（plan T2，spec 决策 3）。像素校验延迟到 Judge 发送前
# （T4 图像管线），采集端只查字节。常量单一权威源在 domain models.py
# （T4 起 judge_provider 同源消费），此处 re-export 保持既有导入路径。
# ---------------------------------------------------------------------------
from app.domain.evaluation.models import (
    IMAGE_MAX_BYTES_PER_IMAGE,
    IMAGE_MAX_BYTES_TOTAL,
    IMAGE_MAX_PER_TURN,
    IMAGE_MAX_PIXELS,
)


class RequestMediaHandover:
    """预处理前冻结的本轮请求媒体清单（T2 受控交接句柄）。

    数据来源仅限本次 run 的 input_messages（业务入口原始请求），由
    ``freeze_request_media`` 在预处理前冻结；禁止事后从会话历史的最后
    一条 user 消息恢复。``verify_boundary`` 在模型实际提交边界（Provider
    chat 入口）按序核验提交消息中的图片摘要与冻结摘要；仅核验不恢复。

    - ``parts``: (ordinal_in_content, media_type, bytes|None) 有序元组；
      bytes=None 表示不可采集条目（外链 http(s) 图、不可解码、超编码
      上限、冻结期数量/字节预算溢出），仅保留位置由采集端记
      image_missing 或 image_limit_exceeded（后者见
      ``budget_exceeded_ordinals``）；
    - ``digests``: 与 parts 对齐的逐项 SHA-256 摘要（不可采集为 None）；
    - ``input_message_count``: 冻结时的 input_messages 条数——Provider
      提交序列为 [system] + 历史 + 本轮 input，核验只对齐末尾同长度的
      本轮切片，避免历史轮次图片造成的跨轮错位；
    - ``budget_exceeded_ordinals``: 冻结期字节预算溢出被拒采集的条目
      ordinal（bytes 置 None），采集端记 image_limit_exceeded（区别于
      外链/丢图的 image_missing）；
    - ``boundary_mismatched``: 边界核验发现摘要不符（调序/边界丢图）的
      冻结条目 ordinal 集合——跨多次模型调用累积并集（agentic 循环中
      任一次提交错位即不可信），采集端记 image_digest_mismatch。
    """

    def __init__(
        self,
        *,
        parts: tuple[tuple[int, str | None, bytes | None], ...] = (),
        digests: tuple[str | None, ...] = (),
        input_message_count: int = 0,
        budget_exceeded_ordinals: frozenset[int] = frozenset(),
    ) -> None:
        self.parts = tuple(parts)
        self.digests = tuple(digests)
        self.input_message_count = max(0, int(input_message_count))
        self.budget_exceeded_ordinals = frozenset(budget_exceeded_ordinals)
        self.boundary_submitted: bool = False
        self.boundary_mismatched: frozenset[int] = frozenset()

    @property
    def total_images(self) -> int:
        """本轮原图数（含外链等不可采集条目）。"""
        return len(self.parts)

    def verify_boundary(self, messages: Any) -> None:
        """模型实际提交边界核验（T2）：对齐提交序列末尾的本轮 input
        切片（[system] + 历史 + input 的尾部），提取其中全部 user 消息的
        图片摘要序列（与 ``freeze_request_media`` 同一拼接规则），与本轮
        冻结摘要按序比对。

        仅核验、不恢复：图片数据仍以预处理前冻结的 ``parts`` 为唯一来源；
        序列不一致（调序/边界丢图）的冻结条目按 ordinal 并入
        ``boundary_mismatched``（跨多次模型调用累积），由采集端记
        image_digest_mismatch。外链条目（digest=None）无字节可核，不参与
        mismatch。提交序列短于冻结 input 条数时按 fail-closed 处理（尾部
        切片缺位即 mismatch）。核验自身绝不抛错（best-effort：捕获绝不
        影响业务提交路径）。
        """
        try:
            message_list = list(messages or ())
            if (
                self.input_message_count > 0
                and len(message_list) >= self.input_message_count
            ):
                current_turn = message_list[-self.input_message_count:]
            else:
                # 提交序列不含完整本轮 input：切片缺位按错位处理（保守）
                current_turn = message_list
            submitted: list[str | None] = []
            for message in current_turn:
                if (
                    isinstance(message, Mapping)
                    and message.get("role") == "user"
                ):
                    for _ordinal, _media_type, data in extract_image_parts(
                        message.get("content")
                    ):
                        submitted.append(
                            hashlib.sha256(data).hexdigest()
                            if data is not None else None
                        )
            mismatched: set[int] = set()
            for index, (ordinal, _media_type, data) in enumerate(self.parts):
                if data is None:
                    continue
                actual = submitted[index] if index < len(submitted) else None
                if actual != self.digests[index]:
                    mismatched.add(ordinal)
            self.boundary_submitted = True
            # 跨调用累积（agentic 循环中任一次提交错位即不可信）
            self.boundary_mismatched = self.boundary_mismatched | frozenset(
                mismatched
            )
        except Exception:
            # 核验失败不阻塞提交路径；已提交事实保留，核验结论缺省
            self.boundary_submitted = True


def freeze_request_media(input_messages: Any) -> RequestMediaHandover:
    """预处理前冻结本轮 user 请求的可信图片清单（原图数/位置/逐项摘要）。

    数据来源仅限本次 run 的 input_messages（业务入口原始请求），禁止
    事后从会话历史的最后一条 user 消息恢复。多条 user 消息时 ordinal
    顺延（快照 images 条目要求 ordinal 唯一）。解码仅发生在冻结期内存
    计算（摘要），受控副本落盘仍只在已选且授权样本的采集路径发生。

    冻结期内存有界（质量复审 #3）：图片条数超过 ``IMAGE_MAX_PER_TURN``
    或累计解码字节超过 ``IMAGE_MAX_BYTES_TOTAL`` 时停止解码，溢出条目
    置 (ordinal, media_type, None) 并记入 ``budget_exceeded_ordinals``——
    采集端据此记 image_limit_exceeded，观测结论与采集端判定一致。
    """
    parts: list[tuple[int, str | None, bytes | None]] = []
    budget_exceeded: set[int] = set()
    offset = 0
    seen_count = 0
    total_bytes = 0
    if isinstance(input_messages, (list, tuple)):
        for message in input_messages:
            if not isinstance(message, Mapping) or message.get("role") != "user":
                continue
            content = message.get("content")
            if not isinstance(content, list):
                continue
            extracted = extract_image_parts(content)
            for ordinal, media_type, data in extracted:
                effective_ordinal = ordinal + offset
                seen_count += 1
                if seen_count > IMAGE_MAX_PER_TURN:
                    # 数量超限：停止解码（保留位置；采集端按整轮数量
                    # 超限统一记 image_limit_exceeded）
                    parts.append((effective_ordinal, media_type, None))
                    continue
                if data is not None and total_bytes + len(data) > IMAGE_MAX_BYTES_TOTAL:
                    # 字节预算溢出：停止解码并显式标记（区别于外链
                    # image_missing），观测结论保持 image_limit_exceeded
                    budget_exceeded.add(effective_ordinal)
                    parts.append((effective_ordinal, media_type, None))
                    continue
                if data is not None:
                    total_bytes += len(data)
                parts.append((effective_ordinal, media_type, data))
            if extracted:
                offset = extracted[-1][0] + 1
    digests = tuple(
        hashlib.sha256(data).hexdigest() if data is not None else None
        for _ordinal, _media_type, data in parts
    )
    return RequestMediaHandover(
        parts=tuple(parts),
        digests=digests,
        input_message_count=(
            len(input_messages) if isinstance(input_messages, (list, tuple)) else 0
        ),
        budget_exceeded_ordinals=frozenset(budget_exceeded),
    )


# images 块 marker 条目约定（T2 单一权威，T4 Judge / T9 删除传播按此消费）：
# 未能建立受控副本的图片（外链/丢图/超限/边界摘要不符/能力未装配）以
# marker 条目占位并通过 models.py images 块校验——
# - ref 固定为 ``eimage:missing-{ordinal}``（哨兵前缀 missing- 与 uuid4
#   hex copy_id 空间不相交，永不指向真实副本）；
# - digest 为确定性占位摘要 ``sha256(f"unavailable:{detail_code}:{ordinal}")``，
#   绝不与真实图片摘要相等；
# - media_type 未知时用 ``image/unknown``（仍满足 image/* 词表）；
# - 额外键 ``detail_code``（DETAIL_CODES 词表成员）携带失败原因。
def _rejected_image_entry(
    ordinal: int,
    *,
    detail_code: str,
    media_type: str | None = None,
    size: int | None = None,
) -> dict[str, Any]:
    return {
        "version": 1,
        "media_type": media_type or "image/unknown",
        "ordinal": ordinal,
        "digest": hashlib.sha256(
            f"unavailable:{detail_code}:{ordinal}".encode("utf-8")
        ).hexdigest(),
        "size": size if size is not None else 0,
        "ref": f"eimage:missing-{ordinal}",
        "detail_code": detail_code,
    }


_COHORT_RANDOM = "random"
_COHORT_FAILURE = "failure"

# 固定探针即使登记也不采集；其他 e2e- 会话必须匹配真实登记。
SYNTHETIC_PROBE_SESSION_PREFIXES = ("e2e-otel-", "e2e-langfuse-")

# 覆盖率计数字段集（与 PRODUCER_MEASURES 对齐）。T6 起并入 run_context
# 扩展观测维度（spec-261214）：状态四态、遗漏原因合计、未知遗漏计数、
# 2MiB 降级/省略与选择失败计数。T2 起并入图片副本释放失败计数
# （image_release_failed）。全部为部署级无标签低基数计数，不含
# 用户或运行 ID 标签。
CAPTURE_COUNTERS: tuple[str, ...] = (
    "eligible", "selected", "captured", "capture_error", "queue_full",
    "image_release_failed",
    "applicability_unselected", "applicability_policy_unavailable",
    "run_context_complete", "run_context_empty", "run_context_partial",
    "run_context_unavailable",
    "run_context_omitted_budget", "run_context_omitted_policy",
    "run_context_omitted_unverified", "run_context_unverified_unknown",
    "run_context_degraded", "run_context_snapshot_omitted", "run_context_failed",
    # T5（spec-261216 任务关联）：低基数计数。written/failed 为两路写入
    # （聊天捕获 + task_api 监听）共用；refused=来源白名单外，
    # unsampled=采样未命中，existed=已有关联跳过不覆盖。
    "task_link_written", "task_link_failed", "task_link_refused",
    "task_link_unsampled", "task_link_existed",
    # T9（spec-261216 删除传播与 TTL）：图片捕获与超限拒绝计数。
    # images_captured=本轮新建受控副本数（重试复用既有副本不计）；
    # images_rejected_oversized=字节超限拒绝条数（image_limit_exceeded）。
    "images_captured", "images_rejected_oversized",
    # T9：视觉跳过细分码计数（低基数封闭词表，judge 侧细分码 + worker
    # 预算门细分）。词表外细分收敛 vision_skipped_other。
    "vision_skipped_image_missing", "vision_skipped_image_invalid",
    "vision_skipped_image_scope_mismatch", "vision_skipped_image_digest_mismatch",
    "vision_skipped_image_limit_exceeded", "vision_skipped_capability_disabled",
    "vision_skipped_policy_denied", "vision_skipped_vision_unavailable",
    "vision_skipped_image_expired",
    "vision_skipped_price_unknown", "vision_skipped_budget_insufficient",
    "vision_skipped_other",
    # T9：任务终态 reconciler 计数（EvaluationTaskTerminalService 经
    # _bump 消费；此前未白名单化被静默吞掉，T9 起真实计数）。
    "task_terminal_notify_dropped", "task_terminal_scan_failed",
    "task_terminal_disabled_scan", "task_terminal_failed",
    "task_terminal_revoked_closed", "task_terminal_task_missing",
    "task_terminal_closed", "task_terminal_submitted",
)

# 快照禁含键（大小写不敏感的片段匹配；防御性排除，正文按允许字段构造）
_FORBIDDEN_KEY_FRAGMENTS: frozenset[str] = frozenset({
    "credential", "api_key", "apikey", "secret", "password", "passwd",
    "token", "authorization", "cookie", "system_prompt", "sdk",
    "screenshot", "session_key", "private_key",
})

# 内建凭据形态脱敏（组合根可注入 redactor 覆盖）。T20 覆盖面确认补充：
# JWT（eyJ 三段式）、Slack xox* token、Google OAuth ya29. 凭据
_DEFAULT_REDACT_PATTERNS: tuple[re.Pattern, ...] = (
    re.compile(r"ghp_[A-Za-z0-9]{36}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{40,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE),
    # JWT：header.payload.signature 三段 base64url（header 以 eyJ 开头）
    re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    # Slack：xoxb/xoxp/xoxa/xoxs 等前缀 token
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    # Google OAuth 2.0 access token
    re.compile(r"ya29\.[A-Za-z0-9_-]{20,}"),
    # AWS secret access key（40 位 base64-ish；AKIA access key id 已在上）。
    # 保守方向：40 位通配形态存在误伤面（如任意 40 位 base64-ish 串），
    # 宁可误脱敏不漏脱敏；后续可优化为带上下文提示（如前置
    # aws_secret_access_key/= 线索）的定向匹配
    re.compile(
        r"(?<![A-Za-z0-9/+=])[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])"
    ),
)

_REDACTED = "[redacted]"


def _default_redact(text: str) -> str:
    for pattern in _DEFAULT_REDACT_PATTERNS:
        text = pattern.sub(_REDACTED, text)
    return text


_TRACEPARENT_RE = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")


def _identity_from_trace_carrier(
    carrier: Mapping[str, str] | None,
) -> tuple[str | None, str | None]:
    """从 W3C traceparent 载体解析真实 trace_id/span_id（无/非法返回 None）。

    评估目标只允许携带真实 Trace 身份，绝不构造假 ID（spec 7.2）。
    """
    if not isinstance(carrier, Mapping):
        return None, None
    traceparent = carrier.get("traceparent")
    if not isinstance(traceparent, str):
        return None, None
    match = _TRACEPARENT_RE.fullmatch(traceparent)
    if match is None:
        return None, None
    return match.group(1), match.group(2)


def _truncate_chars(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit]


def _truncate_record_text(text: str) -> str:
    return _truncate_chars(text, MAX_RECORD_FIELD_CHARS)


def _stable_default(value: Any) -> str:
    """json.dumps default 钩子的跨进程稳定投影：不带内存地址。

    datetime/date 投影 isoformat（工具结果常见且信息承载）；其余对象投影
    类型名（无 repr 地址，跨进程幂等；详细内容不作恢复承诺——摘要只是
    副作用证明的辅助线索）。
    """
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return f"<{type(value).__name__}>"


def jsonable_excerpt(value: Any) -> str:
    """工具结果的短摘要（服务端可信证据）。

    脱敏先于限长（与快照期同一原则）：先应用内建凭据形态正则（组合根
    注入的 redactor 在快照期再次兜底），再按 ``MAX_RECORD_FIELD_CHARS``
    UTF-8 字符截断——若先截断后脱敏，跨截断边界的凭据会被劈开而逃过
    正则匹配。
    """
    try:
        text = json.dumps(value, ensure_ascii=False, default=_stable_default)
    except Exception:
        text = _stable_default(value)
    return _truncate_record_text(_default_redact(text))


# ---------------------------------------------------------------------------
# 抽样
# ---------------------------------------------------------------------------


def _fraction_less(h: int, rate: float) -> bool:
    """精确判定 h / 2^256 < rate（不经 float 乘法损失精度）。"""
    return Fraction(h, 2**256) < Fraction(rate)


@dataclass(frozen=True)
class EvaluationSamplingPolicy:
    """确定性哈希抽样策略（spec 7.1）。

    rate 是随机 cohort 抽样率，failure_rate 是故障定向 cohort 抽样率；
    两者使用同一 H(policy_version, service, subject_id)，阈值独立，
    cohort 独立标记（failure 优先）。默认全 0（捕获关闭）。

    哈希输入用 ``|`` 分隔符拼接：理论上存在分隔符碰撞（如
    policy_version 含 ``|``），但 service 为服务端常量、policy_version
    由配置管理，实际无风险；变更哈希键序等同更换 policy_version。
    """

    policy_version: str = SAMPLING_POLICY_VERSION
    rate: float = 0.0
    failure_rate: float = 0.0
    session_source_allowlist: tuple[str, ...] | None = None

    def _hash(self, service: str, subject_id: str) -> int:
        digest = hashlib.sha256(
            f"{self.policy_version}|{service}|{subject_id}".encode("utf-8")
        ).digest()
        return int.from_bytes(digest, "big")

    def cohort_for(
        self, service: str, subject_id: str, *, failed: bool = False,
    ) -> str | None:
        """返回命中的 cohort（random/failure），未命中返回 None。

        同 (policy_version, service, subject_id) 永远同决策：重试不重抽。
        """
        h = self._hash(service, subject_id)
        if failed and self.failure_rate > 0 and _fraction_less(h, self.failure_rate):
            return _COHORT_FAILURE
        if self.rate > 0 and _fraction_less(h, self.rate):
            return _COHORT_RANDOM
        return None

    def probability_for(self, cohort: str) -> float:
        return self.failure_rate if cohort == _COHORT_FAILURE else self.rate


def derive_agent_run_subject(session_id: str, input_messages: Any) -> str:
    """派生跨重试稳定的抽样 subject：session + 输入请求内容摘要。

    重试（同 session 同输入）得到同一 subject，因此不随重试重新抽签。
    """
    try:
        payload = json.dumps(
            [
                message.get("content") if isinstance(message, Mapping) else message
                for message in (input_messages or ())
            ],
            ensure_ascii=False,
            sort_keys=True,
            default=_stable_default,
        )
    except Exception:
        payload = ""
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return f"{session_id}:{digest}"


# ---------------------------------------------------------------------------
# 覆盖率计数
# ---------------------------------------------------------------------------


class EvaluationCaptureCounters:
    """累计捕获计数（字段集见模块级 ``CAPTURE_COUNTERS``）。

    与 ``PRODUCER_MEASURES`` 保持一致：T10 基础五字段之外，T6 起并入
    run_context 扩展观测维度（状态四态、遗漏原因合计、未知遗漏计数、
    2MiB 降级/省略与选择失败，spec-261214）；T9 起并入图片捕获/超限、
    视觉跳过细分码与任务终态计数；组合根经 ``snapshot()``
    喂给 EvaluationSnapshotHolder 的 producer Gauge
    （nagent.evaluation.producer.*，spec 12.3）。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[str, int] = {name: 0 for name in CAPTURE_COUNTERS}

    def bump(self, name: str) -> None:
        self.add(name, 1)

    def add(self, name: str, count: int) -> None:
        """按增量累计计数（遗漏条数等合计维度；0 为无操作）。"""
        if name not in CAPTURE_COUNTERS:
            raise ValueError(f"未知捕获计数字段: {name}")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError(f"计数增量必须是非负整数: {count!r}")
        if count == 0:
            return
        with self._lock:
            self._values[name] += count

    def set_values(self, values: Mapping[str, int]) -> None:
        """恢复持久化计数（#28：重启不归零；仅接受已知字段，单调取大）。"""
        with self._lock:
            for name, value in (values or {}).items():
                if name in CAPTURE_COUNTERS:
                    self._values[name] = max(
                        self._values[name], int(value)
                    )

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._values)


class PersistingCaptureCounters(EvaluationCaptureCounters):
    """持久化捕获计数（#28）：bump 后异步落盘，重启经 ``load()`` 恢复。

    - 计数不再随进程重启归零（producer 高水位累计口径）；
    - counter epoch 首次持久化时生成并稳定复用（Gauge 覆盖率口径
      "自当前 counter epoch 起"跨重启一致）；
    - flush 节流：同事件循环内已有在途 flush 时合并增量；
      无运行事件循环时跳过（stop() 的同步 flush 兜底）。"""

    def __init__(
        self,
        persistence: Any,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__()
        self._persistence = persistence
        self._epoch: str | None = None
        self._pending: dict[str, int] = {}
        self._flush_task: asyncio.Task | None = None

    @property
    def counter_epoch(self) -> str | None:
        return self._epoch

    async def load(self) -> None:
        """启动恢复：读取持久化计数合并进内存（单调取大）。"""
        try:
            row = await self._persistence.load_capture_counters()
        except Exception:
            logger.warning(
                "evaluation capture counters load failed", exc_info=True
            )
            row = None
        if row:
            self._epoch = str(row.get("counter_epoch") or "") or None
            self.set_values(row.get("values") or {})
        if self._epoch is None:
            self._epoch = uuid.uuid4().hex

    def add(self, name: str, count: int) -> None:
        super().add(name, count)
        if count:
            with self._lock:
                self._pending[name] = self._pending.get(name, 0) + count
            self._schedule_flush()

    def _schedule_flush(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # 无事件循环：flush 由 stop()/显式 flush 兜底
        if self._flush_task is not None and not self._flush_task.done():
            return  # 在途 flush 合并
        self._flush_task = loop.create_task(self._flush())

    async def _flush(self) -> None:
        with self._lock:
            increments = self._pending
            self._pending = {}
        try:
            row = await self._persistence.increment_capture_counters(
                increments, self._epoch or uuid.uuid4().hex,
            )
        except Exception:
            with self._lock:
                for name, count in increments.items():
                    self._pending[name] = self._pending.get(name, 0) + count
            logger.warning(
                "evaluation capture counters flush failed", exc_info=True
            )
            return
        self._epoch = row["counter_epoch"]
        with self._lock:
            for name, count in row["values"].items():
                if name in self._values:
                    self._values[name] = max(
                        self._values[name], count + self._pending.get(name, 0),
                    )

    async def flush(self) -> None:
        """显式落盘（stop 时调用）：合并在途 flush 任务后强制写一次。"""
        if self._flush_task is not None and not self._flush_task.done():
            try:
                await self._flush_task
            except Exception:
                pass
        await self._flush()


# ---------------------------------------------------------------------------
# 有界证据缓冲（检索片段与工具轨迹的登记）
# ---------------------------------------------------------------------------


class _BufferBucket:
    """单个会话键的登记桶（检索/工具双队列 + 本桶淘汰计数）。"""

    __slots__ = ("retrievals", "tools", "drops")

    def __init__(self, max_records: int) -> None:
        self.retrievals: deque = deque(maxlen=max_records)
        self.tools: deque = deque(maxlen=max_records)
        self.drops: int = 0


class EvaluationCaptureBuffer:
    """按会话键的有界检索/工具证据缓冲。

    KnowledgeService（真实检索结果返回处）与 ToolService（工具执行后）
    就地登记；finalize 时 ``drain`` 汇聚为快照内容。有界：每键记录数
    （淘汰最旧）与键数（LRU 淘汰）受上限约束。

    淘汰观测与 producer gauge 解耦（M1 修复）：淘汰只递增本缓冲的
    ``dropped_total`` 并经 ``on_drop`` 通知（组合根可接日志/自定义观测），
    不计入 capture_error——capture_error 仅表示"本应捕获却失败"，与
    抽样率解耦；未抽样会话（默认 p=0）的登记/淘汰不影响 producer 五
    字段口径。``drain`` 返回本桶登记期淘汰数（快照
    ``capture_completeness.evidence_drops``）；键淘汰整桶丢弃，只计入
    ``dropped_total``。只接受 Mapping 记录（浅拷贝存储）；非 Mapping
    直接丢弃并通知。
    """

    def __init__(
        self,
        *,
        max_keys: int = DEFAULT_BUFFER_MAX_KEYS,
        max_records: int = DEFAULT_BUFFER_MAX_RECORDS,
        on_drop: Callable[[Any], None] | None = None,
    ) -> None:
        self._max_keys = max(1, max_keys)
        self._max_records = max(1, max_records)
        self._on_drop = on_drop
        self._lock = threading.Lock()
        self._dropped_total = 0
        self._keys: OrderedDict[str, _BufferBucket] = OrderedDict()

    @property
    def dropped_total(self) -> int:
        """累计淘汰记录数（含键淘汰整桶丢弃；不入 producer gauge 口径）。"""
        with self._lock:
            return self._dropped_total

    def _notify_drop(self, record: Any) -> None:
        """淘汰通知回调（不得回调缓冲自身；调用方负责递增 dropped_total）。"""
        if self._on_drop is not None:
            try:
                self._on_drop(record)
            except Exception:
                # Phase 5 扫描修复（Warning）：回调隔离语义保留（淘汰
                # 通知失败绝不阻塞采集），但必须留日志线索
                logger.debug("evaluation capture drop-notify callback failed", exc_info=True)

    def _record(self, session_id: str, kind: str, record: Any) -> None:
        if not isinstance(record, Mapping):
            with self._lock:
                self._dropped_total += 1
            self._notify_drop(record)
            return
        evicted: list[Any] = []
        try:
            with self._lock:
                bucket = self._keys.get(session_id)
                if bucket is None:
                    while len(self._keys) >= self._max_keys:
                        _, evicted_bucket = self._keys.popitem(last=False)
                        for queued in (evicted_bucket.retrievals, evicted_bucket.tools):
                            self._dropped_total += len(queued)
                            evicted.extend(queued)
                    bucket = _BufferBucket(self._max_records)
                    self._keys[session_id] = bucket
                else:
                    self._keys.move_to_end(session_id)
                queued = bucket.retrievals if kind == "retrievals" else bucket.tools
                if len(queued) >= self._max_records:
                    evicted.append(queued[0])
                    self._dropped_total += 1
                    bucket.drops += 1
                queued.append(dict(record))
        except Exception:
            with self._lock:
                self._dropped_total += 1
            self._notify_drop(record)
            return
        # 通知在锁外执行（回调不得回调缓冲自身）
        for item in evicted:
            self._notify_drop(item)

    def record_retrieval(self, session_id: str, record: Mapping[str, Any]) -> None:
        self._record(session_id, "retrievals", record)

    def record_tool(self, session_id: str, record: Mapping[str, Any]) -> None:
        self._record(session_id, "tools", record)

    def drain(self, session_id: str) -> dict[str, Any]:
        """取出并清空该会话的全部登记记录，返回 {"retrievals","tools","drops"}。"""
        with self._lock:
            bucket = self._keys.pop(session_id, None)
        result: dict[str, Any] = {"retrievals": [], "tools": [], "drops": 0}
        if bucket is None:
            return result
        result["retrievals"] = list(bucket.retrievals)
        result["tools"] = list(bucket.tools)
        result["drops"] = int(bucket.drops)
        return result


def capture_session_key(explicit: str | None = None) -> str | None:
    """登记键归一化（Mi5）：显式会话 ID 优先，回退当前 Run 绑定。

    ToolService 传 ToolExecutionContext.session_id（生产路径由
    chat_service 注入），KnowledgeService 不传（仅运行绑定可用）；
    finalize 按同一会话 ID drain，键双轨在此处归一为单一来源。
    """
    if explicit:
        return explicit
    binding = current_run.get()
    if binding is not None:
        return binding.session_id
    return None


def _record_source(source: Any) -> str | None:
    """登记期来源清洗限长（按 T1）：从路径/URL 提取安全文件名，超
    MAX_SOURCE_LENGTH 或无法安全解析时记 None（与缺 source 同语义）。

    提取在登记期对完整原文执行，避免快照期对已截断文本推导出错误
    文件名。登记侧提取是 best-effort 而非最终值：投影期会从登记值
    再次提取，含百分号转义的文件名在投影期可能被进一步解码（如登记
    值 a%20b.md 再次解码为 a b.md），或因非法百分号转义被整项省略
    （T1 严格百分号规则），与登记值可能不同；kb_alias 派生只读
    kb_id/kb_name/backend_type，不受此差异影响。
    """
    if not isinstance(source, str) or not source:
        return None
    filename = _safe_source_filename(source)
    if filename is None or len(filename) > MAX_SOURCE_LENGTH:
        return None
    return filename


def retrieval_record_from_result(result: KnowledgeSearchResult) -> dict[str, Any]:
    """把真实检索结果归一为证据记录（稳定身份；内容截断待脱敏）。

    只使用返回结果自身携带的信息，绝不再次查询 KB 重建上下文。
    除原有标识与 excerpt 外，同时采集 faithfulness 来源投影所需的
    来源元数据：record 级 kb_name/backend_type（只截断不清洗——别名
    派生的原值精确匹配门在投影期基于原始值判定，登记期清洗会"造出"
    原不满足的三元组匹配），chunk 级 source（按 T1 清洗限长，缺
    source 写 None，键始终写入）。
    """
    context = result.evaluation_context
    chunks = []
    for rank, snippet in enumerate(result.results, start=1):
        excerpt = _truncate_record_text(snippet.content)
        chunk = {
            "rank": rank,
            "chunk_id": snippet.chunk_id or snippet.id,
            "document_id": snippet.document_id,
            "document_revision": snippet.document_revision,
            "content_hash": snippet.chunk_content_hash,
            "score": snippet.score,
            "excerpt": excerpt,
            "source": _record_source(snippet.source),
        }
        # T7 v3 完整性标记：登记期正文被截断时显式标注（截断不得以
        # 缺失证否定的事实依据）；未截断不写键
        if len(snippet.content) > MAX_RECORD_FIELD_CHARS:
            chunk["excerpt_truncated"] = True
        chunks.append(chunk)
    return {
        "kb_id": result.kb_id,
        "kb_name": _truncate_record_text(result.kb_name),
        "backend_type": _truncate_record_text(result.base_type.value),
        "query": result.query,
        "retrieval_id": context.retrieval_id if context is not None else None,
        "corpus_revision": context.corpus_revision if context is not None else None,
        "chunks": chunks,
    }


# ---------------------------------------------------------------------------
# 有界后台队列
# ---------------------------------------------------------------------------


class EvaluationCaptureQueue:
    """生命周期托管的有界捕获队列。

    ``put_nowait`` 仅供业务完成钩子同步调用（满即拒绝，绝不阻塞业务）；
    消费者是 start/stop 管理的单一后台任务，逐条调用注入的 handler
    （持久化登记），禁止每次捕获创建无界 task。队列未 start 时允许
    put_nowait（条目滞留在有界队列中，等待 start 后消费）。
    """

    def __init__(
        self,
        *,
        maxsize: int = DEFAULT_QUEUE_MAXSIZE,
        handler: Callable[[Any], Any] | None = None,
    ) -> None:
        self._maxsize = max(1, maxsize)
        self._handler = handler
        self._queue: asyncio.Queue | None = None
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self._maxsize)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._consume())

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                # 仅吞消费者自身的取消；调用方（外层 task）被取消时不吞，
                # 原样上抛保持取消语义
                if not task.cancelled():
                    raise
            except Exception:
                pass

    def put_nowait(self, item: Any) -> bool:
        """同步非阻塞入队；满返回 False（由调用方计 queue_full）。"""
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self._maxsize)
        try:
            self._queue.put_nowait(item)
        except asyncio.QueueFull:
            return False
        return True

    def queued_items(self) -> list[Any]:
        """调试/测试视图：当前队列内条目（快照副本）。"""
        if self._queue is None:
            return []
        return list(self._queue._queue)  # noqa: SLF001 有界队列的测试观测面

    async def drain(self, timeout: float = 2.0) -> int:
        """有界等待队列清空（关停前交接；不吞本协程取消）。

        消费者未启动时条目不会被消费，等待至超时返回剩余深度。超时只
        收敛等待，不抛错（调用方 stop 语义不变）。"""
        if self._queue is None:
            return 0
        try:
            await asyncio.wait_for(self._queue.join(), timeout)
        except asyncio.TimeoutError:
            pass
        return self._queue.qsize()

    def depth(self) -> int:
        if self._queue is None:
            return 0
        return self._queue.qsize()

    @property
    def done(self) -> bool:
        task = self._task
        return task is None or task.done()

    @property
    def consumer_task(self) -> asyncio.Task | None:
        """当前消费者任务（测试观测 start/stop 不泄漏任务）。"""
        return self._task

    async def _consume(self) -> None:
        while True:
            item = await self._queue.get()
            try:
                if self._handler is not None:
                    await self._handler(item)
            except asyncio.CancelledError:
                raise
            except Exception:
                # handler 自身负责计数；此处兜底保证消费者不因单条失败停摆
                logger.warning(
                    "evaluation capture consumer item failed", exc_info=True,
                )
            finally:
                self._queue.task_done()


# ---------------------------------------------------------------------------
# 捕获服务
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CaptureEnvelope:
    """入队条目：持久化所需的全部材料。"""

    target: EvaluationTarget
    snapshot: EvidenceSnapshot
    producer_event_id: str
    sample_probability: float
    sampling_policy_version: str
    captured_at: str
    cohort: str
    # T2：本轮【新建】受控图片副本句柄（copy_id）——重试复用既有副本
    # （save created=False）不重复登记；队列满/捕获或持久化失败时仅释放
    # 新建句柄，避免悬空先前已接受快照的引用。快照内受控引用为
    # eimage:{copy_id}
    image_copy_ids: tuple[str, ...] = ()
    evidence_targets: tuple[Mapping[str, Any], ...] = ()


def _redact_capture_value(
    value: Any,
    redactor: Callable[[str], str],
    *,
    depth: int = 0,
) -> Any:
    """递归脱敏并排除禁含键；输出保证 JSON 原生类型。

    非有限 float（NaN/Inf）投影为 None：domain ``canonical_json_bytes``
    以 allow_nan=False 拒绝非有限数，直通会让整条快照作废。
    """
    if depth > MAX_SNAPSHOT_DEPTH:
        return _truncate_chars(_stable_default(value), MAX_SNAPSHOT_FIELD_CHARS)
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return _truncate_chars(redactor(value), MAX_SNAPSHOT_FIELD_CHARS)
    if isinstance(value, Mapping):
        redacted: dict[str, Any] = {}
        count = 0
        for key, item in value.items():
            # 非 str 键加类型前缀，避免 str(key) 碰撞静默覆盖
            key_text = (
                key if isinstance(key, str) else f"{type(key).__name__}:{key}"
            )
            lowered = key_text.lower()
            if any(fragment in lowered for fragment in _FORBIDDEN_KEY_FRAGMENTS):
                continue
            if count >= MAX_SNAPSHOT_ITEMS:
                break
            count += 1
            redacted[key_text] = _redact_capture_value(
                item, redactor, depth=depth + 1,
            )
        return redacted
    if isinstance(value, (list, tuple)):
        return [
            _redact_capture_value(item, redactor, depth=depth + 1)
            for item in list(value)[:MAX_SNAPSHOT_ITEMS]
        ]
    # 非 JSON 原生（SDK 对象等）只保留稳定的类型名投影（无内存地址，
    # 跨进程幂等；str() 会带 0x 地址破坏可复现性），绝不原样保存
    return _truncate_chars(
        redactor(f"<{type(value).__name__}>"), MAX_SNAPSHOT_FIELD_CHARS,
    )


class EvaluationCaptureService:
    """线上评估捕获编排：抽样 -> 快照 -> 有界入队 -> 后台持久登记。"""

    def __init__(
        self,
        *,
        policy: EvaluationSamplingPolicy | None = None,
        e2e_session_source: Callable[[str, str], Awaitable[str | None]] | None = None,
        policy_provider: Callable[[], EvaluationSamplingPolicy | None] | None = None,
        counters: EvaluationCaptureCounters | None = None,
        buffer: EvaluationCaptureBuffer | None = None,
        queue: EvaluationCaptureQueue | None = None,
        evidence_store: Any = None,
        image_store: Any = None,
        evaluation_service: Any = None,
        service: str = "n-agent",
        redaction_version: str = REDACTION_VERSION,
        redactor: Callable[[str], str] | None = None,
        queue_maxsize: int = DEFAULT_QUEUE_MAXSIZE,
        clock: Callable[[], datetime] | None = None,
        run_context_enabled: bool = False,
        run_context_selector: Callable[..., RunContext] | None = None,
        applicability_policy_provider: Callable[[], Any] | None = None,
        task_constraints: Any | None = None,
        task_link_store: Any | None = None,
        task_link_queue: EvaluationCaptureQueue | None = None,
    ) -> None:
        self._policy = (
            EvaluationSamplingPolicy() if policy is None else policy
        )
        # T20 组合根接线：policy_provider 提供 C 类热重载抽样策略；返回
        # None 表示 C enabled=False（捕获总闸关闭）。未注入时退回构造期
        # 固定 policy（向后兼容 T16 直测路径）。
        self._policy_provider = policy_provider
        self._e2e_session_source = e2e_session_source
        self._pending_admissions: set[asyncio.Task[None]] = set()
        self._admission_limit = max(1, queue_maxsize)
        self.counters = counters or EvaluationCaptureCounters()
        # 缓冲淘汰不入 producer gauge 口径（M1）：on_drop 仅做 debug 日志，
        # 淘汰量经 buffer.dropped_total 与快照 evidence_drops 单独观测
        self.buffer = buffer or EvaluationCaptureBuffer(
            on_drop=lambda _record: logger.debug(
                "evaluation capture buffer record dropped"),
        )
        self.queue = queue or EvaluationCaptureQueue(
            maxsize=queue_maxsize, handler=self._persist,
        )
        self.evidence_store = evidence_store
        self._task_link_store = task_link_store
        # T2：短期加密图片副本存储（鸭子类型 EvaluationImageStore；None =
        # 图片副本能力未装配，images 条目按 capability_disabled 标记）
        self.image_store = image_store
        self.evaluation_service = evaluation_service
        self._service = service
        self._redaction_version = redaction_version
        self._redactor = redactor or _default_redact
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        # T6（spec-261214）：run_context 扩展开关（B 类
        # evaluation_run_context_enabled 由 T9 组合根接线，默认 False）。
        # 关闭时快照字节与主分支完全一致（不新增任何键）。选择器可注入
        # 以便测试打桩；未注入时使用 T2 select_run_context 纯函数。
        self._run_context_enabled = run_context_enabled
        self._run_context_selector = run_context_selector or select_run_context
        # T3（spec-261216）：采集端适用性判定的有效启用定义策略——与
        # worker 线上选择（definitions_for_target）同一语义。同步可调用，
        # 返回启用 definition_id 集合（空集合合法 = 全部未选）；返回 None
        # 或抛错表示策略不可用 -> 拒采并计数（fail-closed）。未注入（T16
        # 直测路径/旧装配）时不写 applicability 块、不产生适用性计数。
        self._applicability_policy_provider = applicability_policy_provider
        # T5（spec-261216）：任务约束解析器（ConstraintParser，绑定摘要
        # 密钥与版本）。None = 能力未装配（T16 直测路径/旧装配）——不写
        # 任务关联、零行为。已选样本提取 create_task 成功结果后写关联，
        # 独立排队，不依赖普通样本提交成功。
        self._task_constraints = task_constraints
        self.task_link_queue = task_link_queue or EvaluationCaptureQueue(
            maxsize=queue_maxsize, handler=self._persist_task_links,
        )

    # -- 生命周期 -----------------------------------------------------------

    def _current_policy(self) -> EvaluationSamplingPolicy | None:
        """C 类热重载抽样策略：注入 policy_provider 时逐次捕获查询；
        未注入退回构造期固定 policy。provider 抛错 fail-safe 回退固定
        policy（捕获绝不上抛）。"""
        if self._policy_provider is None:
            return self._policy
        try:
            return self._policy_provider()
        except Exception:
            logger.warning(
                "evaluation policy provider failed; using fallback policy",
                exc_info=True,
            )
            return self._policy

    def _current_applicability_policy(self) -> frozenset[str] | None:
        """采集期有效启用定义策略（T3）。provider 抛错按不可用处理
        （返回 None，调用方拒采并计数）；未注入 provider 返回 None 且
        调用方按未接线兼容路径处理（不拒采）。"""
        if self._applicability_policy_provider is None:
            return None
        try:
            enabled = self._applicability_policy_provider()
        except Exception:
            logger.warning(
                "evaluation applicability policy provider failed; "
                "capture refused",
                exc_info=True,
            )
            return None
        if enabled is None:
            return None
        return frozenset(enabled)

    async def start(self) -> None:
        # #28：持久化计数启动恢复（无 load 能力的计数器跳过）
        load = getattr(self.counters, "load", None)
        if load is not None:
            await load()
        await self.queue.start()
        # T5：任务关联独立消费队列（与普通样本持久化队列互不依赖）
        await self.task_link_queue.start()

    async def drain(self) -> None:
        """先等待准入查询，再排空其产生的样本。"""
        if self._pending_admissions:
            _, pending = await asyncio.wait(tuple(self._pending_admissions), timeout=2)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
                logger.warning("evaluation admission timed out: %d", len(pending))
        await self.queue.drain()

    async def stop(self) -> None:
        if self._pending_admissions:
            await self.drain()
        # T5：停止前有界排空任务关联队列（关停交接，避免刚入队的关联被
        # 静默丢弃）；两个队列的 stop 互不吞异常（try/finally）
        try:
            await self.task_link_queue.drain(
                timeout=DEFAULT_TASK_LINK_DRAIN_SECONDS,
            )
        except Exception:
            logger.warning(
                "evaluation task link drain on stop failed", exc_info=True,
            )
        try:
            await self.queue.stop()
        finally:
            await self.task_link_queue.stop()
        # #28：停止前同步落盘计数（有界，失败不阻断停止）
        flush = getattr(self.counters, "flush", None)
        if flush is not None:
            try:
                await flush()
            except Exception:
                logger.warning(
                    "evaluation capture counters flush on stop failed",
                    exc_info=True,
                )

    # -- 捕获入口（业务完成钩子；同步、非阻塞、绝不抛错） ---------------------

    def capture_agent_run(
        self,
        *,
        subject_id: str,
        session_id: str,
        query: str,
        final_answer: str,
        source: str | None = None,
        model: str | None = None,
        target_versions: Mapping[str, Any] | None = None,
        truth_refs: Mapping[str, Any] | None = None,
        run_id: str | None = None,
        trace_carrier: Mapping[str, str] | None = None,
        failed: bool = False,
        error: str | None = None,
        finish_reason: str | None = None,
        run_context_candidates: RunContextCandidateSnapshot | None = None,
        run_context_call_index: int | None = None,
        run_context_evidence_failed: bool = False,
        request_media: RequestMediaHandover | None = None,
        created_tasks: Any = None,
    ) -> None:
        """AgentRun 业务完成后的 best-effort 捕获。

        同步返回、绝不抛错、绝不等待网络或 Judge：抽样不命中直接返回；
        命中则构建脱敏快照并 put_nowait 入队；任何异常隔离为
        capture_error 计数 + warning 日志，不回滚业务成功。

        run_context 扩展（T6，spec-261214）：``run_context_candidates``
        是 T4/T5 产出的只读候选投影（RunContextCandidateSnapshot），
        ``run_context_call_index`` / ``run_context_evidence_failed`` 是
        T5 的调用绑定信息（本任务先定义参数形状，T5 后续接线）。开关
        关闭时不选择、不嵌入；开关开启时仅在通过既有 policy、来源与
        cohort 检查后才调用选择器；候选不经 buffer.record_* 登记。

        任务关联扩展（T5，spec-261216）：``created_tasks`` 是本turn
        create_task 工具成功结果的 ``{"task_id","goal"}`` 列表（agent_graph
        透传，goal 为原始请求文本）。仅在已选且准入时按 task_id 幂等写
        任务关联，独立排队，不依赖普通样本提交成功；未装配约束解析能力
        时零行为。
        """
        try:
            self.counters.bump("eligible")
            policy = self._current_policy()
            if policy is None:
                # C 类 enabled=False：捕获总闸关闭，静默跳过（eligible 已
                # 计数反映探针活性，不产生 selected/captured）
                return
            if session_id.startswith(SYNTHETIC_PROBE_SESSION_PREFIXES):
                self.buffer.drain(session_id)
                return
            ordinary = (
                not session_id.startswith("e2e-")
                and (policy.session_source_allowlist is None
                     or source in policy.session_source_allowlist)
            )
            # 仅三个回放入口可能登记。其他来源（含 eval-e2e-）保留同步准入。
            lookup = self._e2e_session_source
            if not session_id.startswith(("e2e-", "cli-", "acp-")):
                lookup = None
            if lookup is None and not ordinary:
                self.buffer.drain(session_id)
                return

            # 准入查询异步返回前必须确定本轮是否需要移交证据。未选中或定义
            # 策略不可用时，普通流量保留缓冲，供下次选中捕获。
            cohort = policy.cohort_for(self._service, subject_id, failed=failed)
            if cohort is None:
                if not ordinary:
                    self.buffer.drain(session_id)
                return
            applicability_policy = self._current_applicability_policy()
            unavailable = (
                self._applicability_policy_provider is not None
                and applicability_policy is None
            )
            evidence = None if unavailable and ordinary else self.buffer.drain(session_id)
            capture = partial(
                self._capture_admitted, policy=policy,
                cohort=cohort, applicability_policy=applicability_policy,
                evidence=evidence,
                subject_id=subject_id,
                session_id=session_id,
                query=query,
                final_answer=final_answer,
                source=source,
                model=model,
                target_versions=target_versions,
                truth_refs=truth_refs,
                run_id=run_id,
                trace_carrier=trace_carrier,
                failed=failed,
                error=error,
                finish_reason=finish_reason,
                run_context_candidates=run_context_candidates,
                run_context_call_index=run_context_call_index,
                run_context_evidence_failed=run_context_evidence_failed,
                request_media=request_media,
                created_tasks=created_tasks,
            )
            if lookup is None:
                capture()
                return

            # 只有准入成功才创建图片副本、任务关联和脱敏后的持久化队列条目。
            if len(self._pending_admissions) >= self._admission_limit:
                self.counters.bump("queue_full")
                return

            async def admit() -> None:
                try:
                    registered = await lookup(self._service, session_id)
                except Exception:
                    logger.warning("E2E registration lookup failed", exc_info=True)
                    registered = None
                admitted = ordinary if registered is None else registered == source
                if admitted:
                    capture()

            task = asyncio.get_running_loop().create_task(admit(), context=Context())
            self._pending_admissions.add(task)
            task.add_done_callback(self._pending_admissions.discard, context=Context())
        except Exception:
            self._isolate_capture_error(f"session={session_id} subject={subject_id}")

    def _capture_admitted(
        self,
        *,
        policy: EvaluationSamplingPolicy,
        cohort: str,
        applicability_policy: frozenset[str] | None,
        evidence: dict[str, Any] | None,
        subject_id: str,
        session_id: str,
        query: str,
        final_answer: str,
        source: str | None = None,
        model: str | None = None,
        target_versions: Mapping[str, Any] | None = None,
        truth_refs: Mapping[str, Any] | None = None,
        run_id: str | None = None,
        trace_carrier: Mapping[str, str] | None = None,
        failed: bool = False,
        error: str | None = None,
        finish_reason: str | None = None,
        run_context_candidates: RunContextCandidateSnapshot | None = None,
        run_context_call_index: int | None = None,
        run_context_evidence_failed: bool = False,
        request_media: RequestMediaHandover | None = None,
        created_tasks: Any = None,
    ) -> None:
        # T2 规格修正：预置 images 块与副本句柄，保证捕获路径任何异常
        # （含 _process_request_media 自身失败）都能在 except 中安全引用
        images_block: list[dict[str, Any]] | None = None
        image_copy_ids: tuple[str, ...] = ()
        try:
            self.counters.bump("selected")
            if self._applicability_policy_provider is not None and applicability_policy is None:
                self.counters.bump("applicability_policy_unavailable")
                return
            assert evidence is not None
            applicability_block: dict[str, Any] | None = None
            if applicability_policy is not None:
                block, unselected = _compute_applicability(
                    evidence=evidence,
                    enabled_definitions=applicability_policy,
                    retrieval_intent=_derive_retrieval_intent(query),
                    created_task_ids=_trusted_created_task_ids(created_tasks),
                    answer_text=final_answer,
                )
                if unselected:
                    self.counters.add(
                        "applicability_unselected", len(unselected),
                    )
                applicability_block = block or None
            # 采集->登记竞态（spec 一致的 fail-closed）：本策略读数与后台
            # _persist 的 definitions_for_target 是两次独立查询。定义在两
            # 次查询之间被启用时，快照缺该定义的 applicability 条目——
            # worker 对消费版本按"缺判定即 unknown"落
            # skipped(evidence_missing)，绝不推断 not_applicable；反向
            # （禁用）时块条目多余但无作业，惰性无害。
            # T2：仅已选且授权（总闸/白名单/cohort 检查已通过）才处理本轮
            # 请求媒体并建立受控加密副本；失败清理部分副本后整体隔离
            # T5：已选样本提取 create_task 成功结果 -> 任务关联独立排队
            #（准入=总闸/白名单/cohort；applicability 拒采同样视为未准入），
            # 不依赖普通样本提交成功；失败只计数不补采
            if created_tasks and self._task_constraints is not None:
                self._enqueue_task_links(
                    created_tasks=created_tasks,
                    source=source,
                    session_id=session_id,
                    run_id=run_id,
                    policy=policy,
                )
            subject_binding = (
                hashlib.sha256(subject_id.encode("utf-8")).hexdigest()
                if request_media is not None else ""
            )
            images_block, image_copy_ids = self._process_request_media(
                request_media, subject_binding,
            )

            def _content(run_context: Mapping[str, Any] | None = None) -> dict[str, Any]:
                return self._build_snapshot_content(
                    subject_id=subject_id,
                    query=query,
                    final_answer=final_answer,
                    model=model,
                    target_versions=target_versions,
                    truth_refs=truth_refs,
                    failed=failed,
                    error=error,
                    finish_reason=finish_reason,
                    evidence=evidence,
                    cohort=cohort,
                    run_context=run_context,
                    images_block=images_block,
                    applicability_block=applicability_block,
                )

            snapshot: EvidenceSnapshot | None = None
            embedded_rc: RunContext | None = None
            if self._run_context_enabled:
                try:
                    rc = self._select_run_context(
                        self._build_run_context_projection(
                            candidates=run_context_candidates,
                            call_index=run_context_call_index,
                            evidence_failed=run_context_evidence_failed,
                        )
                    )
                    embedded = self._embed_run_context(_content, rc)
                    if embedded is not None:
                        snapshot, embedded_rc = embedded
                except Exception:
                    # 局部隔离（spec-261214）：投影/选择/嵌入失败省略扩展
                    # 并计数，不回退原文，不丢合法基础快照
                    self.counters.bump("run_context_failed")
                    logger.warning(
                        "evaluation run_context projection failed; "
                        "extension omitted",
                        exc_info=True,
                    )
            if embedded_rc is not None:
                self._bump_run_context_counters(embedded_rc)
            if snapshot is None:
                # 回退基础快照：扩展嵌入成功（含降级）时不重复构建；
                # 扩展省略的计数已在 _embed_run_context 完成
                snapshot = EvidenceSnapshot(
                    content=_content(),
                    redaction_version=self._redaction_version,
                )
            trace_id, span_id = _identity_from_trace_carrier(trace_carrier)
            target = EvaluationTarget(
                service=self._service,
                kind="agent_run",
                subject_id=subject_id,
                subject_revision=finish_reason or ("error" if failed else "unknown"),
                run_id=run_id or None,
                session_id=session_id or None,
                trace_id=trace_id,
                span_id=span_id,
            )
            captured_at = self._clock().astimezone(timezone.utc).isoformat()
            envelope = CaptureEnvelope(
                target=target,
                snapshot=snapshot,
                producer_event_id=(
                    f"agent-run:{subject_id}:{snapshot.content_sha256[:16]}"
                ),
                sample_probability=policy.probability_for(cohort),
                sampling_policy_version=policy.policy_version,
                captured_at=captured_at,
                cohort=cohort,
                image_copy_ids=image_copy_ids,
                evidence_targets=self._build_evidence_targets(
                    session_id=session_id,
                    run_id=run_id,
                    fallback_subject_id=subject_id,
                    evidence=evidence,
                ),
            )
            if self.queue.put_nowait(envelope):
                self.counters.bump("captured")
            else:
                # T2 规格修正：队列满丢弃 envelope 前先释放受控副本，
                # 避免无快照引用的悬空副本留存
                self._release_image_copies(envelope.image_copy_ids)
                self.counters.bump("queue_full")
                logger.warning(
                    "evaluation capture queue full; sample rejected "
                    "session=%s subject=%s",
                    session_id, subject_id,
                )
        except Exception:
            # T2 规格修正：捕获路径任何异常都释放本轮已建立的受控副本
            #（best-effort），避免部分副本泄漏；计数行为不变
            self._release_image_copies(image_copy_ids)
            self._isolate_capture_error(
                f"session={session_id} subject={subject_id}")

    def _isolate_capture_error(self, context: str) -> None:
        try:
            self.counters.bump("capture_error")
        except Exception:
            pass
        try:
            logger.warning("evaluation capture failed (%s)", context, exc_info=True)
        except Exception:
            pass

    # -- 任务关联（T5，spec-261216） ------------------------------------------

    def _enqueue_task_links(
        self,
        *,
        created_tasks: Any,
        source: str | None,
        session_id: str,
        run_id: str | None,
        policy: EvaluationSamplingPolicy,
    ) -> None:
        """把本轮 create_task 成功结果归一为任务关联并入独立队列。

        同步、非阻塞、绝不抛错：单条归一失败只计 task_link_failed；队列
        满整体拒绝并计数。constraint_summary 只落规则标识+计数+digest
        版本（parse_constraints 投影保证），不落明文预期内容与路径。
        """
        links: list[dict[str, Any]] = []
        for entry in created_tasks or ():
            try:
                if not isinstance(entry, Mapping):
                    continue
                task_id = str(entry.get("task_id") or "").strip()
                goal = str(entry.get("goal") or "")
                if not task_id or not goal.strip():
                    continue
                parsed = self._task_constraints.parse(goal)
                links.append({
                    "task_id": task_id,
                    "service": self._service,
                    "selected": True,
                    # 受信会话来源（服务端注入，如 dashboard/cli/feishu），
                    # 绝不虚构
                    "source": source or "",
                    "origin_session_id": session_id or None,
                    "parent_run_id": run_id or None,
                    "policy_version": policy.policy_version,
                    "constraint_summary_json": parsed.summary,
                    "status": "pending",
                })
            except Exception:
                self._bump_task_link_counter("task_link_failed")
        if not links:
            return
        if not self.task_link_queue.put_nowait({"links": links}):
            self._bump_task_link_counter("task_link_failed", len(links))
            logger.warning(
                "evaluation task link queue full; links dropped: n=%s",
                len(links),
            )

    async def _persist_task_links(self, item: Mapping[str, Any]) -> None:
        """任务关联落库（后台消费者）：upsert 按 task_id 幂等。

        任何失败只计 task_link_failed + warning，绝不向业务传播；失败不
        补采（不重新捕获、不重排）。
        """
        store = self._task_link_store
        links = item.get("links") or () if isinstance(item, Mapping) else ()
        for link in links:
            try:
                if store is None:
                    raise RuntimeError("task link store unavailable")
                await store.upsert_task_link(link)
                self._bump_task_link_counter("task_link_written")
            except Exception:
                self._bump_task_link_counter("task_link_failed")
                logger.warning(
                    "evaluation task link persist failed", exc_info=True,
                )

    def _bump_task_link_counter(self, name: str, count: int = 1) -> None:
        try:
            self.counters.add(name, count)
        except Exception:
            pass

    # -- run_context 扩展（T6，spec-261214） ----------------------------------

    def _build_run_context_projection(
        self,
        *,
        candidates: RunContextCandidateSnapshot | None,
        call_index: int | None,
        evidence_failed: bool,
    ) -> RunContextProjection:
        """把 T4/T5 候选快照组装为选择器输入投影（只读、无状态变更）。

        记忆来源的 total 可能无法确知（None，如存在无法核验标记），
        直接透传给描述符——未知遗漏由选择器记为 unverified=null（禁止
        当零）。未收到候选投影时按取证失败处理：无法核验"无候选"，
        绝不声明 empty。
        """
        if candidates is None:
            return RunContextProjection(
                call_index=None, sources=(), evidence_failed=True,
            )
        sources = (
            RunContextSourceDescriptor(
                candidates=candidates.memory, total=candidates.memory_total,
            ),
            RunContextSourceDescriptor(
                candidates=candidates.history, total=candidates.history_total,
            ),
            RunContextSourceDescriptor(
                candidates=candidates.tool, total=candidates.tool_total,
            ),
        )
        return RunContextProjection(
            call_index=call_index, sources=sources,
            evidence_failed=evidence_failed,
        )

    def _select_run_context(self, projection: RunContextProjection) -> RunContext:
        """调用（可注入的）选择器；候选正文先经共用脱敏再选择。

        脱敏次序（plan 决策 5）：组合根注入的精确值规则最先，再
        run_context_projection 内建规则（凭据/鉴权链接/邮箱/电话/账户
        标识）。该脱敏是快照期 _redact_capture_value 兜底的超集且幂等，
        因此嵌入后正文长度不变，无需重新归因拟合；整份快照字节增长
        由 _embed_run_context 的 2MiB 决策表处理。
        """

        def _redact(text: str) -> str:
            return redact_candidate_text(text, precise_redactor=self._redactor)

        return self._run_context_selector(projection, redact=_redact)

    def _embed_run_context(
        self,
        build_content: Callable[..., dict[str, Any]],
        rc: RunContext,
    ) -> tuple[EvidenceSnapshot, RunContext] | None:
        """把 run_context 扩展嵌入快照并做 2MiB 构造校验（决策表）。

        返回 (快照, 最终嵌入的 RunContext)；扩展被省略时返回 None。
        - 整份恰达 2MiB 可收：直接嵌入；
        - 整份超限：先实测基础内容自身能否通过 EvidenceSnapshot 构造
          校验，区分两种归因——基础快照自身就放不下（回退构造同样
          失败，走原 capture_error 路径，不计 run_context_snapshot_
          omitted）与基础可收而扩展导致超限（见下）；
        - 仅因扩展超限：degrade_run_context_for_snapshot 降级（items=[]、
          原保留项数并入 budget、保留 call_index）重试；降级仍超限或
          本来无保留项 -> 省略扩展并计 run_context_snapshot_omitted；
        - 基础内容自身超限的 EvidenceSnapshotOversizedError 不在此捕获，
          向上传播沿用原失败路径（capture_error，不回退原文）。
        基础内容实测仅发生在整份超限路径，正常路径不增加构建开销。
        """
        extension = rc.to_content()["run_context"]
        try:
            snapshot = EvidenceSnapshot(
                content=build_content(extension),
                redaction_version=self._redaction_version,
            )
            return snapshot, rc
        except EvidenceSnapshotOversizedError:
            pass
        try:
            EvidenceSnapshot(
                content=build_content(),
                redaction_version=self._redaction_version,
            )
        except EvidenceSnapshotOversizedError:
            # 基础快照自身放不下：不计扩展省略，回退构造将走原
            # capture_error 失败路径
            return None
        degraded = degrade_run_context_for_snapshot(rc)
        if degraded is None:
            # 本来无保留项：直接省略扩展并计数
            self.counters.bump("run_context_snapshot_omitted")
            return None
        try:
            snapshot = EvidenceSnapshot(
                content=build_content(degraded.to_content()["run_context"]),
                redaction_version=self._redaction_version,
            )
        except EvidenceSnapshotOversizedError:
            # 连降级状态都放不下：省略扩展并计数
            self.counters.bump("run_context_snapshot_omitted")
            return None
        self.counters.bump("run_context_degraded")
        return snapshot, degraded

    def _bump_run_context_counters(self, rc: RunContext) -> None:
        """按最终嵌入的 run_context 累计观测计数（无用户/运行 ID 标签）。

        状态四态各一计数；遗漏原因按条数合计；omitted.unverified 为
        null（未知）时计 run_context_unverified_unknown，不当零。
        """
        self.counters.bump(f"run_context_{rc.status}")
        self.counters.add("run_context_omitted_budget", rc.omitted_budget)
        self.counters.add("run_context_omitted_policy", rc.omitted_policy)
        if rc.omitted_unverified is None:
            self.counters.bump("run_context_unverified_unknown")
        else:
            self.counters.add(
                "run_context_omitted_unverified", rc.omitted_unverified,
            )

    # -- 快照构建 ------------------------------------------------------------

    def _process_request_media(
        self,
        request_media: RequestMediaHandover | None,
        subject_binding: str,
    ) -> tuple[list[dict[str, Any]] | None, tuple[str, ...]]:
        """处理本轮请求媒体：建立受控加密副本并产出快照 images 块（T2）。

        仅已选且授权才走到本路径（调用方已在总闸/白名单/cohort 检查之后）；
        副本落盘只在采集路径发生（存储层无二次授权、不重编码）。图片上限
        逐级判定（字节维度；像素校验延迟到 Judge 发送前）：
        - 原图数超 IMAGE_MAX_PER_TURN：整轮拒绝（全部条目拒绝标记）；
        - 外链/丢图（bytes=None）记 image_missing，保留原数与位置；
        - 边界核验摘要不符记 image_digest_mismatch，不留副本；
        - 单图/合计字节超限记 image_limit_exceeded（预算内条目照常落副本）。
        拒绝标记形状见 ``_rejected_image_entry``。request_media 为 None 时
        返回 (None, ())——快照不写 images 块（旧调用方完全兼容）。副本
        保存失败清理部分副本后向上传播，由捕获隔离路径兜底（capture_error，
        不写半截快照）。
        """
        if request_media is None:
            return None, ()
        entries: list[dict[str, Any]] = []
        copy_ids: list[str] = []
        oversized_rejected = 0
        store = self.image_store
        try:
            if store is None:
                # 图片副本能力未装配：全部条目按能力缺失标记，不留副本
                for ordinal, media_type, _data in request_media.parts:
                    entries.append(_rejected_image_entry(
                        ordinal,
                        detail_code="capability_disabled",
                        media_type=media_type,
                    ))
                return entries, ()
            if request_media.total_images > IMAGE_MAX_PER_TURN:
                # 数量超限：整轮拒绝，全部条目保留拒绝标记（T9：逐条
                # 计入 images_rejected_oversized）
                self.counters.add(
                    "images_rejected_oversized", request_media.total_images,
                )
                for ordinal, media_type, _data in request_media.parts:
                    entries.append(_rejected_image_entry(
                        ordinal,
                        detail_code="image_limit_exceeded",
                        media_type=media_type,
                    ))
                return entries, ()
            total_bytes = 0
            total_exceeded = False
            mismatched = request_media.boundary_mismatched
            budget_exceeded = request_media.budget_exceeded_ordinals
            for ordinal, media_type, data in request_media.parts:
                if ordinal in budget_exceeded:
                    # 冻结期字节预算溢出（bytes 已置 None）：记超限而非缺失
                    oversized_rejected += 1
                    entries.append(_rejected_image_entry(
                        ordinal,
                        detail_code="image_limit_exceeded",
                        media_type=media_type,
                    ))
                    continue
                if data is None:
                    # 外链 http(s) 图 / 丢图：拒绝采集（保留位置与原数）
                    entries.append(_rejected_image_entry(
                        ordinal,
                        detail_code="image_missing",
                        media_type=media_type,
                    ))
                    continue
                if ordinal in mismatched:
                    # 模型提交边界核验发现摘要不符（调序/边界丢图）
                    entries.append(_rejected_image_entry(
                        ordinal,
                        detail_code="image_digest_mismatch",
                        media_type=media_type,
                        size=len(data),
                    ))
                    continue
                if len(data) > IMAGE_MAX_BYTES_PER_IMAGE:
                    oversized_rejected += 1
                    entries.append(_rejected_image_entry(
                        ordinal,
                        detail_code="image_limit_exceeded",
                        media_type=media_type,
                        size=len(data),
                    ))
                    continue
                if total_exceeded or total_bytes + len(data) > IMAGE_MAX_BYTES_TOTAL:
                    total_exceeded = True
                    oversized_rejected += 1
                    entries.append(_rejected_image_entry(
                        ordinal,
                        detail_code="image_limit_exceeded",
                        media_type=media_type,
                        size=len(data),
                    ))
                    continue
                copy_id, created = store.save(subject_binding, ordinal, data)
                if created:
                    # 质量复审 #2：仅登记本轮新建副本——重试复用既有副本
                    # （created=False）不得进入失败释放清单，否则会删除
                    # 先前已接受快照仍然引用的文件（悬空引用）
                    copy_ids.append(copy_id)
                    # T9：仅新建副本计入 images_captured（重试复用不计）
                    self.counters.add("images_captured", 1)
                total_bytes += len(data)
                entries.append({
                    "version": 1,
                    "media_type": media_type,
                    "ordinal": ordinal,
                    "digest": hashlib.sha256(data).hexdigest(),
                    "size": len(data),
                    "ref": f"eimage:{copy_id}",
                })
            if oversized_rejected:
                self.counters.add("images_rejected_oversized", oversized_rejected)
            return entries, tuple(copy_ids)
        except Exception:
            # 失败清理部分副本（best-effort），随后向上传播由捕获隔离兜底
            for copy_id in copy_ids:
                try:
                    store.release(copy_id)
                except Exception:
                    logger.debug(
                        "evaluation image copy release failed", exc_info=True,
                    )
            raise

    def _build_snapshot_content(
        self,
        *,
        subject_id: str,
        query: str,
        final_answer: str,
        model: str | None,
        target_versions: Mapping[str, Any] | None,
        truth_refs: Mapping[str, Any] | None,
        failed: bool,
        error: str | None,
        finish_reason: str | None,
        evidence: Mapping[str, Any],
        cohort: str,
        run_context: Mapping[str, Any] | None = None,
        images_block: list[dict[str, Any]] | None = None,
        applicability_block: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        # 只按允许字段构造正文（spec 6.3：不含 SDK 对象/凭据/完整 system
        # prompt/受禁截图）；再经统一脱敏遍历兜底
        raw: dict[str, Any] = {
            "schema_version": CAPTURE_SNAPSHOT_SCHEMA_VERSION,
            "kind": "agent_run",
            "subject_id": subject_id,
            "query": query,
            "final_answer": final_answer,
            # T22 收口（T16/T9 证据槽接缝）：Judge 适配器按 request/answer/
            # chunks 槽位取证据（judge_provider _build_evidence_slots），
            # 此前快照只有 query/final_answer/retrieval_chunks 别名键，
            # 线上 LLM Judge 指标全部 skipped(evidence_missing) 死点。
            # chunk 槽位用检索记录 excerpt（与 retrieval_chunks 同源）。
            "request": query,
            "answer": final_answer,
            "chunks": [
                str(chunk.get("excerpt") or chunk.get("chunk_id") or "")
                for record in (evidence.get("retrievals") or [])
                if isinstance(record, Mapping)
                for chunk in (record.get("chunks") or [])
                if isinstance(chunk, Mapping)
            ],
            # 证据槽（24 项三方审阅 #23 起步，spec-261215 改为来源投影，
            # T7 升版为 v3 范围投影）：chunks 槽保持纯文本（excerpt 优先、
            # chunk_id 兜底）；contexts 槽由脱敏后的检索记录经
            # project_contexts_v3 投影为 context JSON 字符串（调用标记 +
            # 调用隔离 ID + 条目元数据），见下方 projected_contexts 构建
            # 说明，投影版本随 contexts_projection 透传
            "contexts_projection": SOURCE_PROJECTION_VERSION_V3,
            "failed": failed,
            "error": error,
            "finish_reason": finish_reason,
            # 工具契约投影（24 项三方审阅 #17）：tool_traces 原始轨迹
            # 投影为 worker agent.tool_contract 消费的契约形状——缺字段
            # 会被默认成空集合，评分对工具违规虚假通过。已执行调用必然
            # 通过 schema 校验与权限门（否则不会执行）；权限拒绝调用
            # permission_granted=False；allowed_tools = 出现过的工具集
            # （契约按实际轨迹判违规，空集语义不适用）
            "tool_calls": [
                {
                    "tool": str(trace.get("tool") or ""),
                    "schema_valid": True,
                    "permission_granted": (
                        str(trace.get("status") or "")
                        != "permission_denied"
                    ),
                    "side_effects": [],
                }
                for trace in (evidence.get("tools") or [])
                if isinstance(trace, Mapping) and trace.get("tool")
            ],
            "allowed_tools": sorted(
                {
                    str(trace.get("tool"))
                    for trace in (evidence.get("tools") or [])
                    if isinstance(trace, Mapping) and trace.get("tool")
                }
            ),
            "tool_traces": list(evidence.get("tools") or []),
            "retrieval_chunks": list(evidence.get("retrievals") or []),
            "truth_refs": dict(truth_refs or {}),
            # #25：self-judge 判定读 target_model 键（线上自动识别"被评
            # 模型 == Judge 模型"）；model 键保留兼容既有消费方
            "model": model,
            "target_model": model,
            "target_versions": dict(target_versions or {}),
            "capture_completeness": {
                "tool_trace_count": len(evidence.get("tools") or []),
                "retrieval_count": len(evidence.get("retrievals") or []),
                "evidence_drops": int(evidence.get("drops") or 0),
            },
            "redaction_version": self._redaction_version,
            "sampling": {
                "policy_version": self._policy.policy_version,
                "cohort": cohort,
                "probability": self._policy.probability_for(cohort),
            },
        }
        # T6（spec-261214）：可选 run_context.v1 扩展嵌入 raw 顶层。为
        # None 时不新增键——开关关闭时快照字节与主分支完全一致。扩展
        # 参与既有递归脱敏（兜底）、规范编码、SHA-256 与
        # producer_event_id 派生（用最终 content_sha256 派生）
        if run_context is not None:
            raw["run_context"] = run_context
        # T2：本轮请求图片证据元数据块。request_media 未传入（旧调用方/
        # 未接线）时不新增键——快照字节与主分支完全一致；传入时显式写入
        # （纯文本轮为空列表，即显式 count=0）。条目形状经 models.py
        # EvidenceSnapshot images 块校验（受控引用，禁止直址）
        if images_block is not None:
            raw["images"] = images_block
        # T3：采集端逐指标适用性判定块（definition_id -> 三态判定 + 可选
        # detail 子码）。无有效启用定义策略或无已启用已知定义时不新增键
        # ——快照字节与主分支完全一致；条目形状经 models.py
        # EvidenceSnapshot applicability 块校验
        if applicability_block:
            raw["applicability"] = dict(applicability_block)
        # 快照期脱敏双层（m5 回归修复）：先注入 redactor（组合根注入的
        # LogSanitizer——已知 secrets 目录精确值匹配 + 固定敏感规则），
        # 后内建 _default_redact 兜底——精确值匹配必须先于通配形态规则，
        # 否则通配规则（如 40 位 raw 形态）可能破坏精确匹配的替换边界；
        # 内建层覆盖 LogSanitizer 固定规则之外的裸凭据形态（ghp_/
        # github_pat_/sk-/xox*/ya29./AKIA/40 位 raw），不可被注入关闭。
        # 注意 query/final_answer/error 三个直接字段不经 jsonable_excerpt
        # 的登记层内建正则，此快照期兜底是其唯一内建脱敏防线
        def _snapshot_redactor(text: str) -> str:
            return _default_redact(self._redactor(text))

        # contexts 来源投影（spec-261215）：先对结构化检索记录逐条走双层
        # 脱敏（_redact_capture_value + _snapshot_redactor），再从脱敏记录
        # 经 project_contexts 生成最终 contexts。逐条单独脱敏而不复用全局
        # 脱敏后的 retrieval_chunks 顶层列表：后者经 _redact_capture_value
        # 时受 MAX_SNAPSHOT_ITEMS 64 项裁剪，contexts 必须来自完整可见
        # 记录（buffer 存储上限与 drops 语义不变，仍约束登记侧）。脱敏先
        # 于投影：注入 redactor 的改写（含引号等）由投影期 JSON 编码统一
        # 转义，不破坏 JSON 结构；原始三元组不匹配时别名不会因脱敏派生
        # （T1 原值精确门基于脱敏后的记录值判定，保守不造别名）。投影
        # 产出的编码串不再交给 MAX_SNAPSHOT_FIELD_CHARS 二次切片（对
        # JSON 串切片会破坏 JSON 完整性），也不经全局 64 项列表裁剪；
        # 单记录内部仍受 64 项/深度约束，与 retrieval_chunks 同界。
        projected_contexts = project_contexts_v3(
            [
                _redact_capture_value(record, _snapshot_redactor)
                for record in (evidence.get("retrievals") or [])
                if isinstance(record, Mapping)
            ]
        )

        redacted = _redact_capture_value(raw, _snapshot_redactor)
        if not isinstance(redacted, dict):  # pragma: no cover - 防御
            raise EvaluationValidationError("快照正文脱敏后退化失败")
        # contexts 在全局脱敏后写入：来源已逐条脱敏，列表与编码串不再
        # 经全局裁剪/切片
        redacted["contexts"] = projected_contexts
        return redacted

    # -- 后台持久化（消费者 handler） -----------------------------------------

    def _build_evidence_targets(
        self,
        *,
        session_id: str,
        run_id: str | None,
        fallback_subject_id: str,
        evidence: Mapping[str, Any],
    ) -> tuple[Mapping[str, Any], ...]:
        """构建 evaluation_evidence_targets 反向索引条目（spec 6.3）。

        覆盖原会话（session）、本次 Run（agent_run）与快照内真实消费的
        N-KB 文档版本（document，仅带 retrieval_id 的检索记录——即来自
        N-KB evaluation_context 的记录；其余检索后端不经此索引，T18 删除
        传播对非 N-KB 文档不适用）。T18 删除传播依赖本索引撤销待执行
        job 与 pending delivery，缺失即静默范围缩减，故 agent_run 线上
        样本必须携带。
        """
        targets: list[Mapping[str, Any]] = []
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
            "subject_id": run_id or fallback_subject_id,
            "subject_revision": "",
        })
        seen_documents: set[tuple[str, str]] = set()
        for record in evidence.get("retrievals") or ():
            if not isinstance(record, Mapping) or not record.get("retrieval_id"):
                continue
            for chunk in record.get("chunks") or ():
                if not isinstance(chunk, Mapping):
                    continue
                document_id = chunk.get("document_id")
                if not document_id:
                    continue
                revision = chunk.get("document_revision") or ""
                key = (str(document_id), str(revision))
                if key in seen_documents:
                    continue
                seen_documents.add(key)
                targets.append({
                    "source_service": "n-kb",
                    "subject_kind": "document",
                    "subject_id": str(document_id),
                    "subject_revision": str(revision),
                })
        return tuple(targets)

    async def _persist(self, envelope: CaptureEnvelope) -> None:
        """快照落盘 + 样本登记（Evaluation Worker 随后按队列恢复执行）。

        任何失败只计 capture_error + warning，不向业务传播。
        """
        try:
            snapshot_ref = ""
            if self.evidence_store is not None:
                snapshot_ref = await self.evidence_store.save_snapshot(
                    envelope.target, envelope.snapshot,
                )
            if self.evaluation_service is not None:
                # T22：线上样本按目标种类展开当前已注册的自动评估定义
                #（human 方法在解析层过滤；未注册定义时保持仅登记语义）
                definitions = (
                    await self.evaluation_service.definitions_for_target(
                        envelope.target.kind
                    )
                )
                await self.evaluation_service.submit_sample(SubmitSampleRequest(
                    producer_event_id=envelope.producer_event_id,
                    service=self._service,
                    target=envelope.target,
                    definitions=definitions,
                    evidence_targets=envelope.evidence_targets,
                    snapshot_ref=snapshot_ref,
                    snapshot_hash=envelope.snapshot.content_sha256,
                    schema_version=CAPTURE_SNAPSHOT_SCHEMA_VERSION,
                    captured_at=envelope.captured_at,
                    sample_probability=envelope.sample_probability,
                    sampling_policy_version=envelope.sampling_policy_version,
                    cohort=envelope.cohort,
                ))
        except Exception:
            # T2：持久化失败释放本轮受控图片副本（best-effort），避免
            # 无快照引用的悬空副本留存
            self._release_image_copies(envelope.image_copy_ids)
            self._isolate_capture_error(
                f"persist producer_event_id={envelope.producer_event_id}")

    def _release_image_copies(self, copy_ids: tuple[str, ...] | None) -> None:
        """释放本轮新建的受控图片副本（best-effort；失败计数不阻断）。"""
        store = self.image_store
        if store is None or not copy_ids:
            return
        for copy_id in copy_ids:
            try:
                store.release(copy_id)
            except Exception:
                try:
                    self.counters.bump("image_release_failed")
                except Exception:
                    pass
                logger.warning(
                    "evaluation image copy release failed", exc_info=True,
                )
