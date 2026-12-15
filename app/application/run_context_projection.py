# app/application/run_context_projection.py
"""run_context 投影：工具字段白名单、候选材料投影与共用脱敏函数。

本模块为线上评估 run_context（spec-261214）提供三块写入侧基础能力：

1. 工具字段采集白名单：生产初始集为空，仅经 ``register_tool_fields``
   显式登记；测试可通过 ``project_tool_result`` 的 ``allowlist`` 参数
   注入局部不可变表，不污染全局状态。参数/附件/截图根路径永久禁止
   注册与采集。
2. ``project_tool_result``：按注册点路径提取工具结果中的字符串叶子，
   生成候选材料（field_path、文本片段、位置、长度、运行内摘要），
   供 T4/T5 采集阶段组装 RunContextCandidate；任何提取失败按拒绝
   处理（跳过该路径），不抛错、不记录正文。
3. ``redact_candidate_text``：选择器最后一道防线的共用脱敏函数，
   依次应用 精确值（注入 redactor）-> 内建凭据 -> 鉴权链接 ->
   邮箱/电话/账户标识；禁止先截短再脱敏，失败交由调用方整项舍弃。
4. ``RunContextCandidateCollector``：按 run_id 隔离的运行局部临时
   收集器（plan T4），由可信调用方创建并注入 ContextService；登记
   记忆/历史/工具字段候选并在装配重建后对齐下标，全部数据保存在
   收集器内部，不进消息、AgentState、会话或 checkpoint。

位置/长度/摘要的口径：position 是字段值序列化 token 在
``canonical_json_bytes(payload)`` 规范字节中的起始偏移；length 是
文本码点数（len(str)）；digest 是文本 UTF-8 的 SHA-256 十六进制摘要。
三者均由同一载荷确定性推导，重复投影逐字节相同。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable, Iterator, Mapping

from app.domain.context import CONTEXT_SUMMARY_PREFIX
from app.domain.evaluation.run_context import RUN_CONTEXT_KINDS
from app.utils.content_utils import extract_text

# 工具字段采集白名单：tool_name -> 注册的点路径元组（保持注册顺序）。
# 生产初始为空，模块加载后不自动登记任何工具。
TOOL_RESULT_FIELD_ALLOWLIST: dict[str, tuple[str, ...]] = {}

# 禁止采集的保留根路径（工具调用参数/附件/截图永不作为候选正文）
_RESERVED_ROOTS: frozenset[str] = frozenset({
    "arguments", "argument", "params", "parameters",
    "attachment", "attachments", "screenshot", "screenshots",
})

# 掩码 token（与快照期内建层一致的小写形态；判定掩码时大小写不敏感）
_REDACTED = "[redacted]"

# 内建凭据形态（对齐 evaluation_capture._DEFAULT_REDACT_PATTERNS 的
# 覆盖面：ghp_/github_pat_/sk-/AKIA/Bearer/JWT/xox*/ya29./40 位 raw）。
# run_context 是独立防线，允许独立演进，不跨模块引私有常量。
_BUILTIN_CREDENTIAL_PATTERNS: tuple[re.Pattern[str], ...] = (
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
    # 40 位 base64-ish raw 形态（保守方向：宁可误脱敏不漏脱敏）
    re.compile(
        r"(?<![A-Za-z0-9/+=])[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])"
    ),
)

# 链接与个人标识形态
_URL_PATTERN = re.compile(r"https?://\S+", re.IGNORECASE)
_AUTH_PARAM_HINT = re.compile(
    r"[?&][^=&]*?(?:token|key|secret|signature|sig|auth|password|passwd"
    r"|credential|session)[^=&]*=",
    re.IGNORECASE,
)
_EMAIL_PATTERN = re.compile(
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
)
_ACCOUNT_FIELD_PATTERN = re.compile(
    r"(?i)\b(account(?:_id)?|user(?:_id|name)?|acct|uid|uin|open_id"
    r"|union_id)(\s*[=:：]\s*)(\"[^\"]*\"|'[^']*'|\S+)"
)
_CN_MOBILE_PATTERN = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_LANDLINE_PATTERN = re.compile(r"(?<!\d)0\d{2,3}-\d{7,8}(?!\d)")


# ---------------------------------------------------------------------------
# 工具字段白名单
# ---------------------------------------------------------------------------

def _validated_tool_name(tool_name: Any) -> str:
    """工具名校验：非空字符串，失败抛 ValueError。"""
    if not isinstance(tool_name, str) or not tool_name.strip():
        raise ValueError(f"tool_name 必须是非空字符串: {tool_name!r}")
    return tool_name


def _validated_field_paths(field_paths: Any) -> tuple[str, ...]:
    """路径集合校验：非空集合、每个元素为非空点路径且根段非保留根。"""
    if isinstance(field_paths, str) or not isinstance(field_paths, Iterable):
        raise ValueError(f"field_paths 必须是路径集合: {field_paths!r}")
    paths = tuple(field_paths)
    if not paths:
        raise ValueError("field_paths 不得为空集合")
    validated: list[str] = []
    for path in paths:
        if not isinstance(path, str) or not path.strip():
            raise ValueError(f"field_path 必须是非空字符串: {path!r}")
        segments = path.split(".")
        if any(not segment for segment in segments):
            raise ValueError(f"field_path 点段不得为空: {path!r}")
        if segments[0] in _RESERVED_ROOTS:
            raise ValueError(
                f"field_path 根段禁止采集（参数/附件/截图）: {path!r}"
            )
        validated.append(path)
    return tuple(validated)


def register_tool_fields(
    tool_name: str,
    field_paths: Iterable[str],
    *,
    replace: bool = False,
) -> None:
    """登记工具可采集字段路径（全局白名单）。

    默认合并语义：新路径追加到既有路径之后并去重；``replace=True``
    整体替换该工具的路径集。校验失败抛 ValueError 且不产生任何变更。
    """
    name = _validated_tool_name(tool_name)
    paths = _validated_field_paths(field_paths)
    existing = () if replace else TOOL_RESULT_FIELD_ALLOWLIST.get(name, ())
    merged = existing + tuple(p for p in paths if p not in existing)
    TOOL_RESULT_FIELD_ALLOWLIST[name] = merged


# ---------------------------------------------------------------------------
# 工具结果候选材料投影
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProjectedToolField:
    """工具字段的候选材料投影（T4/T5 组装 RunContextCandidate 的原料）。

    text 为原文片段（脱敏由选择器内共用脱敏函数兜底，不在本层截短）；
    position/length/digest 用于跨步骤校验同一载荷中该字段仍在原位。
    """

    tool_name: str
    field_path: str
    text: str
    position: int  # 字段值序列化 token 的规范 JSON 字节起始偏移
    length: int  # 文本码点数（len(str)）
    digest: str  # 文本 UTF-8 SHA-256 十六进制摘要


def _token_len(value: Any) -> int:
    """值的 JSON 序列化 token 的 UTF-8 字节长（与 canonical_json_bytes
    同参数：紧凑分隔符、非 ASCII 原样；键序不影响总长）。偏移算术
    全程使用 UTF-8 字节，非 ASCII 兄弟键/值不得使后续叶子漂移。"""
    return len(json.dumps(
        value, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
    ).encode("utf-8"))


def _walk_leaf_spans(
    node: Any, prefix: tuple[str, ...], offset: int,
) -> Iterator[tuple[tuple[str, ...], int, Any]]:
    """按 canonical_json_bytes 的确定性布局遍历，产出叶子三元组
    （点路径段元组、UTF-8 字节起始偏移、叶子值）。

    对象键按 sorted 序遍历（镜像 sort_keys=True）；数组段为十进制
    字符串下标；偏移算术全部按 UTF-8 字节（镜像 canonical_json_bytes
    的 encode），与 json.dumps 的字符数无关；非字符串键的载荷无法与
    规范编码对齐，抛 ValueError 由调用方按映射失败拒绝。
    """
    if isinstance(node, Mapping):
        keys = list(node.keys())
        if any(not isinstance(key, str) for key in keys):
            raise ValueError(f"载荷含非字符串键: {keys!r}")
        pos = offset + 1  # '{'
        for index, key in enumerate(sorted(keys)):
            child = node[key]
            start = (
                pos
                + len(json.dumps(key, ensure_ascii=False).encode("utf-8"))
                + 1  # ':'
            )
            yield from _walk_leaf_spans(child, prefix + (key,), start)
            pos = start + _token_len(child)
            if index < len(keys) - 1:
                pos += 1  # ','
    elif isinstance(node, (list, tuple)):
        pos = offset + 1  # '['
        for index, item in enumerate(node):
            start = pos
            yield from _walk_leaf_spans(
                item, prefix + (str(index),), start,
            )
            pos = start + _token_len(item)
            if index < len(node) - 1:
                pos += 1  # ','
    else:
        # 叶子（str/int/float/bool/None）：值与起始偏移
        yield prefix, offset, node


def project_tool_result(
    tool_name: str,
    result_payload: Any,
    allowlist: Mapping[str, Iterable[str]] | None = None,
) -> tuple[ProjectedToolField, ...]:
    """按注册路径投影工具结果为候选材料元组。

    仅提取字符串叶子；未注册工具、缺字段、非字符串叶子、载荷非
    Mapping 或无法规范化编码一律按拒绝处理返回空元组（不抛错、
    不记录正文）。保留根路径即使出现在注入表中也被拒绝（双保险）。
    """
    if not isinstance(tool_name, str) or not tool_name.strip():
        return ()
    table = (
        TOOL_RESULT_FIELD_ALLOWLIST if allowlist is None else allowlist
    )
    if not isinstance(table, Mapping):
        return ()
    paths = table.get(tool_name)
    if not paths or isinstance(paths, str) or not isinstance(paths, Iterable):
        return ()
    if not isinstance(result_payload, Mapping):
        return ()
    try:
        # 遍历按 canonical_json_bytes 同一布局推导偏移；不可规范化
        # 编码的载荷（非 JSON 原生值、NaN、混合键型）在此一并失败
        spans = {
            path: (start, value)
            for path, start, value in _walk_leaf_spans(
                result_payload, (), 0,
            )
        }
    except (ValueError, TypeError):
        # 非字符串键 / 非 JSON 原生值（含 NaN）等映射失败：整体拒绝
        return ()

    projected: list[ProjectedToolField] = []
    for path in paths:
        if not isinstance(path, str) or not path:
            continue
        segments = tuple(path.split("."))
        if any(not segment for segment in segments):
            continue
        if segments[0] in _RESERVED_ROOTS:
            continue
        hit = spans.get(segments)
        if hit is None:
            continue
        _start, value = hit
        if not isinstance(value, str):
            continue
        projected.append(ProjectedToolField(
            tool_name=tool_name,
            field_path=path,
            text=value,
            position=_start,
            length=len(value),
            digest=hashlib.sha256(value.encode("utf-8")).hexdigest(),
        ))
    return tuple(projected)


# ---------------------------------------------------------------------------
# 共用脱敏函数（选择器最后一道防线）
# ---------------------------------------------------------------------------

def _redact_auth_urls(text: str) -> str:
    """整段掩码带鉴权参数的链接；普通链接保持原样。"""
    def _sub(match: re.Match[str]) -> str:
        url = match.group(0)
        return _REDACTED if _AUTH_PARAM_HINT.search(url) else url

    return _URL_PATTERN.sub(_sub, text)


def redact_candidate_text(
    text: str,
    *,
    precise_redactor: Callable[[str], str] | None = None,
) -> str:
    """候选正文共用脱敏：精确值 -> 内建凭据 -> 鉴权链接 -> 邮箱/
    电话/账户标识，依次全量处理后返回；禁止先截短再脱敏。

    ``precise_redactor`` 为组合根注入的精确值规则（如 LogSanitizer），
    必须最先应用，否则通配形态规则可能破坏精确匹配的替换边界。
    precise_redactor 失败不在此捕获，交由调用方整项舍弃（policy）。
    """
    if not isinstance(text, str):
        raise TypeError(f"候选正文必须是字符串: {text!r}")
    out = precise_redactor(text) if precise_redactor is not None else text
    for pattern in _BUILTIN_CREDENTIAL_PATTERNS:
        out = pattern.sub(_REDACTED, out)
    out = _redact_auth_urls(out)
    out = _EMAIL_PATTERN.sub(_REDACTED, out)
    out = _ACCOUNT_FIELD_PATTERN.sub(
        lambda match: match.group(1) + match.group(2) + _REDACTED,
        out,
    )
    out = _LANDLINE_PATTERN.sub(_REDACTED, out)
    out = _CN_MOBILE_PATTERN.sub(_REDACTED, out)
    return out


# ---------------------------------------------------------------------------
# 已核验候选只读投影（T2 定义，供选择器与收集器共用）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RunContextCandidate:
    """已核验候选的只读投影（进入选择器前已过来源核验）。

    source_rank 是组内选择优先序（0 最先）：记忆按注入顺序编号，
    历史与工具按从近到远编号。verified=False 表示窗口内核验失败，
    选择器将其计为 unverified 并跳过脱敏。position 为该片段在最终
    输入中的零基出现序，由上游按最终副本分配，拒收后不重编号。
    """

    kind: str
    position: int
    text: str
    source_rank: int = 0
    observed_at: str | None = None
    tool_name: str | None = None
    field_path: str | None = None
    verified: bool = True

    def __post_init__(self) -> None:
        if self.kind not in RUN_CONTEXT_KINDS:
            raise ValueError(f"非法 kind: {self.kind!r}，仅允许 {RUN_CONTEXT_KINDS}")
        if (
            isinstance(self.position, bool)
            or not isinstance(self.position, int)
            or self.position < 0
        ):
            raise ValueError(f"position 必须是非负整数: {self.position!r}")
        if (
            isinstance(self.source_rank, bool)
            or not isinstance(self.source_rank, int)
            or self.source_rank < 0
        ):
            raise ValueError(f"source_rank 必须是非负整数: {self.source_rank!r}")
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError(f"text 必须是非空白字符串: {self.text!r}")
        if self.kind == "tool":
            if (
                not isinstance(self.tool_name, str)
                or not self.tool_name
                or not isinstance(self.field_path, str)
                or not self.field_path
            ):
                raise ValueError(
                    "kind=tool 候选必须携带 tool_name 与 field_path"
                )
        elif self.tool_name is not None or self.field_path is not None:
            raise ValueError(f"非 tool 候选不得携带工具字段（kind={self.kind!r}）")


# ---------------------------------------------------------------------------
# run 临时收集器（ContextService 可选注入，plan T4 采集源）
# ---------------------------------------------------------------------------

# 记忆候选 position 步长：记忆文本前置注入到最后一条非摘要 user 消息
# 内部，position = (注入消息下标 + 1) * 步长 + 段在注入文本内的偏移。
# 与历史候选的消息下标（小于步长）不冲突，且保持最终输入中的出现序
# （记忆位于最后一条 user 消息内，晚于全部历史）。
_POSITION_STRIDE = 1_000_000

# 无法核验标记候选的占位正文（T2 unverified 口径：仅作占位，不猜测标题）
_UNVERIFIED_MEMORY_TEXT = "[unverified]"


@dataclass(frozen=True)
class RunContextHistoryEntry:
    """历史候选登记条目（ContextService 从装配后的 context_messages 产出）。

    index 是该消息在最终 working_messages 中的 provider 消息下标
    （含 system 偏移：working_messages[0] 为运行时 system prompt）。
    """

    kind: str
    message_id: str
    text: str
    index: int


@dataclass(frozen=True)
class RunContextCandidateSnapshot:
    """单 run 采集结果只读快照（T4/T5 组装来源描述符的原料）。

    memory_total 为 None 表示记忆总数无法确知（存在无法核验标记，
    禁止当零）；history/tool 的总数即登记条数。
    """

    memory: tuple[RunContextCandidate, ...]
    memory_total: int | None
    history: tuple[RunContextCandidate, ...]
    history_total: int
    tool: tuple[RunContextCandidate, ...]
    tool_total: int


@dataclass
class _HistoryRecord:
    """历史候选的内部可变记录（position 在刷新对齐时更新）。"""

    kind: str
    text: str
    message_id: str
    position: int


class _RunBucket:
    """单 run 的可变采集状态（仅收集器内部持有）。"""

    def __init__(self) -> None:
        self.memory: list[RunContextCandidate] = []
        self.memory_offsets: list[int] = []
        self.memory_digest: str | None = None
        self.memory_unverified: bool = False
        self.history: list[_HistoryRecord] = []
        self.boundary_ids: frozenset[str] | None = None
        self.tool: list[RunContextCandidate] = []


def _provider_candidate_text(message: Mapping) -> str | None:
    """provider 消息中的纯文本候选正文；非候选消息返回 None。

    跳过 system/工具角色、多模态消息、工具调用助手消息与摘要消息，
    与历史候选登记口径一致，保证对齐只发生在纯文本 user/assistant 上。
    """
    role = message.get("role")
    if role not in ("user", "assistant"):
        return None
    content = message.get("content", "")
    if isinstance(content, list):
        return None  # 多模态消息不参与对齐
    if role == "assistant" and isinstance(content, dict):
        if content.get("tool_calls"):
            return None  # 工具调用助手消息
        content = content.get("content", "")
    if not isinstance(content, str):
        return None
    if content.startswith(CONTEXT_SUMMARY_PREFIX):
        return None  # 摘要消息
    return extract_text(content)


class RunContextCandidateCollector:
    """按 run_id 隔离的运行局部候选收集器。

    由可信调用方（组合根/AgentGraphRunner，T5 接线）创建并注入
    ContextService 构造参数；采集启停由"是否注入 + begin_run 建立
    run 作用域"决定，不读 run_options（伪造开关不得启用采集）。
    ``run_options`` 伪造开关、未建立作用域或 run 结束后的登记一律
    忽略。返回签名不变：登记方法只改收集器内部状态。
    """

    def __init__(self) -> None:
        self._buckets: dict[str, _RunBucket] = {}

    def begin_run(self, run_id: str) -> None:
        """建立 run 作用域（同 id 旧数据清空）。"""
        if isinstance(run_id, str) and run_id:
            self._buckets[run_id] = _RunBucket()

    def end_run(self, run_id: str) -> None:
        """结束 run 作用域并丢弃全部运行局部数据。"""
        self._buckets.pop(run_id, None)

    def snapshot(self, run_id: str) -> RunContextCandidateSnapshot | None:
        """读取单 run 采集结果；未建立作用域返回 None。"""
        bucket = self._buckets.get(run_id)
        if bucket is None:
            return None
        history_candidates = tuple(
            RunContextCandidate(
                kind=record.kind,
                position=record.position,
                text=record.text,
                # 历史从近到远：source_rank 0 最近
                source_rank=len(bucket.history) - 1 - idx,
            )
            for idx, record in enumerate(bucket.history)
        )
        return RunContextCandidateSnapshot(
            memory=tuple(bucket.memory),
            memory_total=None if bucket.memory_unverified else len(bucket.memory),
            history=history_candidates,
            history_total=len(history_candidates),
            tool=tuple(bucket.tool),
            tool_total=len(bucket.tool),
        )

    # -- 记忆候选 ------------------------------------------------------

    def note_memory_injection(
        self,
        run_id: str,
        text: str,
        inject_index: int,
        segments: Any,
    ) -> None:
        """记忆文本实际注入时登记/平移候选（ContextService 调用）。

        仅复用 run_id 与注入文本摘要一致的映射；缓存命中但缺分段映射
        或摘要不一致时视为缺失，登记一条 verified=False 的无法核验
        标记候选（T2 unverified 口径），不猜测标题。分段凭 offset/length
        从注入文本切片核对 digest，digest 不匹配或段越界拒收该段。
        """
        bucket = self._buckets.get(run_id)
        if bucket is None or not isinstance(text, str) or not text:
            return
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        base = (inject_index + 1) * _POSITION_STRIDE
        if bucket.memory_digest == digest:
            # 摘要一致：沿用同一份映射，仅按最新注入位置平移
            if bucket.memory_offsets:
                bucket.memory = [
                    replace(candidate, position=base + offset)
                    for candidate, offset in zip(bucket.memory, bucket.memory_offsets)
                ]
            elif bucket.memory:
                bucket.memory = [replace(bucket.memory[0], position=base)]
            return
        verified: list[RunContextCandidate] = []
        offsets: list[int] = []
        for segment in segments or ():
            offset = getattr(segment, "offset", None)
            length = getattr(segment, "length", None)
            seg_digest = getattr(segment, "digest", None)
            if (
                isinstance(offset, bool) or not isinstance(offset, int)
                or isinstance(length, bool) or not isinstance(length, int)
                or offset < 0 or length < 0
                or offset + length > len(text)
            ):
                continue  # 段越界：拒收，不猜测
            slice_text = text[offset:offset + length]
            if not slice_text.strip():
                continue
            if hashlib.sha256(slice_text.encode("utf-8")).hexdigest()[:16] != seg_digest:
                continue  # digest 不匹配：拒收该段
            verified.append(RunContextCandidate(
                kind="memory",
                position=base + offset,
                text=slice_text,
                source_rank=len(verified),  # 记忆按注入顺序编号（正序）
            ))
            offsets.append(offset)
        if verified:
            bucket.memory = verified
            bucket.memory_offsets = offsets
            bucket.memory_unverified = False
        else:
            # 非空注入但缺可靠分段：整段无法核验，登记标记
            bucket.memory = [RunContextCandidate(
                kind="memory",
                position=base,
                text=_UNVERIFIED_MEMORY_TEXT,
                verified=False,
            )]
            bucket.memory_offsets = []
            bucket.memory_unverified = True
        bucket.memory_digest = digest

    # -- 历史候选 ------------------------------------------------------

    def register_history(self, run_id: str, entries: Iterable[RunContextHistoryEntry]) -> None:
        """登记历史候选（build_context_state 装配后调用）。

        首次登记确定本轮历史边界（消息 id 集合）；同一 run 内重建时仅
        保留边界内的消息——并发后来写入与本轮生成不在边界内，永不登记。
        """
        bucket = self._buckets.get(run_id)
        if bucket is None:
            return
        kept = list(entries)
        if bucket.boundary_ids is None:
            bucket.boundary_ids = frozenset(
                entry.message_id for entry in kept
                if isinstance(entry.message_id, str) and entry.message_id
            )
        else:
            kept = [
                entry for entry in kept
                if entry.message_id in bucket.boundary_ids
            ]
        bucket.history = [
            _HistoryRecord(
                kind=entry.kind,
                text=entry.text,
                message_id=entry.message_id,
                position=entry.index,
            )
            for entry in kept
        ]

    def refresh_history(self, run_id: str, working_messages: list) -> None:
        """把已登记历史候选的下标与最新装配对齐（刷新/失效接口）。

        按 role+文本单调对齐：跳过 system/工具/摘要/工具调用助手等非
        候选消息；同文时先到先得（历史原位置在输入之前，优先命中）；
        被后继同文候选跳过的候选视为已移除（压缩吸收），删除且不恢复。
        """
        bucket = self._buckets.get(run_id)
        if bucket is None or not bucket.history:
            return
        records = bucket.history
        matched: list[_HistoryRecord] = []
        cursor = 0
        for index, message in enumerate(working_messages):
            if cursor >= len(records):
                break
            if not isinstance(message, Mapping):
                continue
            text = _provider_candidate_text(message)
            if text is None:
                continue
            # 向前找第一个同文候选；其间候选视为已移除（压缩吸收），丢弃
            j = cursor
            while j < len(records) and records[j].text != text:
                j += 1
            if j >= len(records):
                continue  # 无候选认领该消息（输入/通知等）：跳过不丢弃
            cursor = j
            records[cursor].position = index
            matched.append(records[cursor])
            cursor += 1
        bucket.history = matched

    # -- 工具字段描述符（T5 在 execute_tools 接线） ----------------------

    def record_tool_field(
        self,
        run_id: str,
        *,
        tool_name: str,
        field_path: str,
        text: str,
        position: int,
    ) -> None:
        """按 run_id 关联本 run 的工具结果字段候选（接口骨架）。

        tool_name/field_path/text 由 T5 经 project_tool_result 产出；
        非法组合（缺 tool_name 等）由 RunContextCandidate 构造期校验
        立即拒绝，不入桶。
        """
        bucket = self._buckets.get(run_id)
        if bucket is None:
            return
        bucket.tool.append(RunContextCandidate(
            kind="tool",
            position=position,
            text=text,
            tool_name=tool_name,
            field_path=field_path,
        ))
