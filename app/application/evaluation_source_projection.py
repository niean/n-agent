# app/application/evaluation_source_projection.py
"""faithfulness 来源投影（spec-261215）：有序检索记录 -> context JSON 字符串。

每个片段一条确定性 JSON 对象，键序固定 kb_name、backend_type、kb_alias、
source、text；空来源字段与空别名省略键。只接受白名单元数据字段
（kb_name/backend_type/source）的字符串值并剔除控制字符；kb_alias 仅在
kb_id/kb_name/backend_type 三条件同时匹配（legacy-n-kb / Legacy N-KB /
n_kb）时派生为 "N-KB"，拒绝外部传入。source 为路径或 URL 时仅保留安全
文件名（去路径/查询串/片段，URL path percent-decode），无法安全解析或
超长（> MAX_SOURCE_LENGTH 码点）整项省略，优先保留原正文预算。缺正文
片段忽略，不以 ID 代替正文；禁止按数组位置跨列表拼接来源；禁止二次
查询 KB 或从答案补来源。正文内伪造的来源头不得提升为元数据（text 原样
保留）。评估版本记录经 SOURCE_PROJECTION_VERSION 标明投影版本。
T7 增加 v3 范围投影（project_contexts_v3 / SOURCE_PROJECTION_VERSION_V3）：
在同一脱敏规则上为每个检索调用补充调用隔离 ID、边界与完整性标记；
v2 投影输出冻结不变。
"""

import json
import re
import urllib.parse
from typing import Any

SOURCE_PROJECTION_VERSION = "faithfulness-contexts.v2"
# T7（spec-261216 范围校准）：v3 范围投影版本。v2 常量冻结不动——v2
# 预设定义与既有冻结实验重放按定义携带的 v2 版本原路径解析，不随 v3
# 升版漂移；仅新版本定义与新增采集消费 v3。
SOURCE_PROJECTION_VERSION_V3 = "faithfulness-contexts.v3"
MAX_SOURCE_LENGTH = 256

_LEGACY_KB_ID = "legacy-n-kb"
_LEGACY_KB_NAME = "Legacy N-KB"
_LEGACY_BACKEND_TYPE = "n_kb"
_LEGACY_KB_ALIAS = "N-KB"

_CHUNK_TEXT_KEYS = ("text", "excerpt", "content")

# Unicode Cc 控制字符区间
_CONTROL_CHARS_PATTERN = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_URL_SCHEME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")
# 百分号后未紧跟两位十六进制的非法转义
_INVALID_PERCENT_PATTERN = re.compile(r"%(?![0-9A-Fa-f]{2})")


def project_contexts(retrievals: Any) -> list[str]:
    """把有序检索记录投影为确定性 context JSON 字符串列表。

    每个含正文的片段产出一条紧凑 JSON 对象字符串；缺正文的片段忽略，
    无 chunks/results 的记录跳过。chunks 非空时优先消费 chunks，仅在
    chunks 缺失或为空列表时回退到 results；非空 chunks 全部缺正文时不回退。
    实验兼容纯字符串片段（字符串本身即正文，无独立 source）；其余非
    mapping 片段（None/数值/容器）跳过。条目任一字段（正文/元数据/
    来源）含未配对代理字符等无法严格 UTF-8 编码的内容时整条省略
    （降级省略，不抛异常）。片段规范化与 v3 共用 _project_chunk_fields，
    行为以既有测试锁定。
    """
    contexts: list[str] = []
    if not isinstance(retrievals, (list, tuple)):
        return contexts
    for record in retrievals:
        if not isinstance(record, dict):
            continue
        chunks = _select_chunk_list(record)
        if chunks is None:
            continue
        kb_name = _clean_meta(record.get("kb_name"))
        backend_type = _clean_meta(record.get("backend_type"))
        kb_alias = _derive_kb_alias(record)
        for chunk in chunks:
            projected = _project_chunk_fields(
                chunk, kb_name, backend_type, kb_alias
            )
            if projected is None:
                continue
            meta, text, _rank, _truncated = projected
            item: dict[str, str] = dict(meta)
            item["text"] = text
            contexts.append(json.dumps(item, ensure_ascii=False, separators=(",", ":")))
    return contexts


def project_contexts_v3(retrievals: Any) -> list[str]:
    """v3 范围投影（T7，spec-261216）：v2 脱敏规则之上为每个检索调用
    补充调用隔离与完整性记账。

    每个含 chunks/results 键的记录视为一次检索调用，先产出一条调用
    标记 JSON 对象（固定键序 call_id、entries_total、entries_visible、
    complete），再为每个含正文片段产出一条条目 JSON 对象（固定键序
    call_id、rank、kb_name、backend_type、kb_alias、source、truncated、
    text，缺省键省略）：

    - call_id：调用隔离 ID。按记录遍历序号派生"call-{n}"（确定性，仅
      依赖输入顺序）；禁止使用 retrieval_id 等内部身份（来源溯源边界：
      内部身份不得进入投影输出）；
    - entries_total / entries_visible：该调用登记的规范片段（字符串/
      对象）总数与投影可见条目数（缺正文、空白正文、无法严格 UTF-8
      编码的片段计入总数但不产生条目；非规范片段不计入总数——生产
      登记只产出字符串/对象片段）；记账对象是快照可见集合，登记侧
      整记录淘汰（drops）不在此列，由采集端适用性判定兜底；
    - complete：entries_total == entries_visible，即该调用的快照登记
      条目全部可见；
    - rank：片段携带的整数 rank 原样透传（调用内边界序号）；
    - truncated：片段登记期标注 excerpt_truncated=true 时输出
      truncated=true（正文被截断，不得以缺失证否定），其余不写键。

    正文与来源元数据的脱敏、省略、别名派生、UTF-8 安全规则与 v2
    完全一致（片段规范化共用 _project_chunk_fields）；v2 投影
    （project_contexts）输出保持不变，冻结实验重放与 v2 定义不受本
    函数影响。
    """
    contexts: list[str] = []
    if not isinstance(retrievals, (list, tuple)):
        return contexts
    call_ordinal = 0
    for record in retrievals:
        if not isinstance(record, dict):
            continue
        chunks = _select_chunk_list_v3(record)
        if chunks is None:
            continue
        call_ordinal += 1
        call_id = _derive_call_id(call_ordinal)
        kb_name = _clean_meta(record.get("kb_name"))
        backend_type = _clean_meta(record.get("backend_type"))
        kb_alias = _derive_kb_alias(record)
        entries: list[str] = []
        entries_total = 0
        for chunk in chunks:
            if not _chunk_conforming(chunk):
                # 非规范片段（None/数值/容器）不计入总数：生产登记只
                # 产出字符串/对象片段，垃圾项不属于该调用的条目集合
                continue
            entries_total += 1
            projected = _project_chunk_fields(
                chunk, kb_name, backend_type, kb_alias
            )
            if projected is None:
                continue
            meta, text, rank, truncated = projected
            item: dict[str, Any] = {"call_id": call_id}
            if rank is not None:
                item["rank"] = rank
            item.update(meta)
            if truncated:
                item["truncated"] = True
            item["text"] = text
            entries.append(json.dumps(item, ensure_ascii=False, separators=(",", ":")))
        marker = {
            "call_id": call_id,
            "entries_total": entries_total,
            "entries_visible": len(entries),
            "complete": entries_total == len(entries),
        }
        contexts.append(json.dumps(marker, ensure_ascii=False, separators=(",", ":")))
        contexts.extend(entries)
    return contexts


def _chunk_conforming(chunk: Any) -> bool:
    """v3 记账口径：片段是否规范（纯字符串或对象）。非规范片段
    （None/数值/容器）不进入 entries_total。"""
    return isinstance(chunk, (str, dict))


def _project_chunk_fields(
    chunk: Any,
    kb_name: str | None,
    backend_type: str | None,
    kb_alias: str | None,
) -> tuple[dict[str, str], str, int | None, bool] | None:
    """片段规范化（v2/v3 共用）：返回 (元数据条目, 正文, rank, truncated)，
    None 表示该片段不产生条目。

    元数据条目固定键序 kb_name、backend_type、kb_alias、source（缺省键
    省略）；正文缺失（缺正文/纯空白）、非规范片段（None/数值/容器）、
    任一字符串字段（正文/元数据/来源）无法严格 UTF-8 编码（如未配对
    代理字符）时返回 None（降级省略，不抛异常）。rank 为片段携带的
    整数原值（非整数为 None），truncated 为登记期截断标注。"""
    truncated = (
        isinstance(chunk, dict)
        and chunk.get("excerpt_truncated") is True
    )
    if isinstance(chunk, str):
        # 实验兼容：纯字符串片段本身就是正文，无独立 source 元数据
        if not chunk.strip():
            return None
        text = chunk
        source = None
        rank = None
    elif isinstance(chunk, dict):
        text = _chunk_text(chunk)
        if text is None:
            return None
        source = _chunk_source(chunk)
        rank = chunk.get("rank")
        if not isinstance(rank, int) or isinstance(rank, bool):
            rank = None
    else:
        # 非 mapping 且非纯字符串的片段（None/数值/容器）不产生条目
        return None
    if not _is_utf8_safe(text):
        # 正文无法严格 UTF-8 编码（如未配对代理字符）时整条省略
        return None
    meta: dict[str, str] = {}
    if kb_name is not None:
        meta["kb_name"] = kb_name
    if backend_type is not None:
        meta["backend_type"] = backend_type
    if kb_alias is not None:
        meta["kb_alias"] = kb_alias
    if source is not None:
        meta["source"] = source
    # 条目任一字符串字段（元数据/来源）无法严格 UTF-8 编码时整条省略；
    # rank 为透传整数，不参与编码校验
    if not all(_is_utf8_safe(value) for value in meta.values()):
        return None
    return meta, text, rank, truncated


def _derive_call_id(ordinal: int) -> str:
    """调用隔离 ID：按遍历序号派生（call-{n}，确定性，仅依赖输入顺序）。

    禁止使用记录 retrieval_id 等内部身份作隔离 ID（来源溯源边界：内部
    身份不得进入 contexts 投影输出，见线上 provenance 集成回归）；同
    一快照内序号与记录顺序一致，跨调用隔离语义由同标记分组表达。"""
    return f"call-{ordinal}"


def _select_chunk_list_v3(record: dict) -> list | None:
    """v3 调用片段列表选取：chunks 键携带列表时优先——含空列表（零结果
    调用仍产出调用标记，支持"该调用未返回条目"的范围核对），且空列表
    不再回退 results（与 v2 的差异：chunks=[] 且 results 非空时 v3 只
    出调用标记、不消费 results 条目，行为由
    test_project_contexts_v3_empty_chunks_does_not_fall_back_to_results
    锁定）；chunks 缺失或非列表时回退 results；两键均缺时该记录不是
    有效检索调用，跳过。"""
    chunks = record.get("chunks")
    if isinstance(chunks, (list, tuple)):
        return list(chunks)
    results = record.get("results")
    if isinstance(results, (list, tuple)):
        return list(results)
    return None


def _select_chunk_list(record: dict) -> list | None:
    """选取片段列表：chunks 非空时优先，缺失或为空列表时回退 results。"""
    chunks = record.get("chunks")
    if isinstance(chunks, (list, tuple)) and len(chunks) > 0:
        return list(chunks)
    results = record.get("results")
    if isinstance(results, (list, tuple)):
        return list(results)
    return None


def _clean_meta(value: Any) -> str | None:
    """清洗元数据字段：仅接受字符串，剔除控制字符，空值或超长时该字段省略。"""
    if not isinstance(value, str):
        return None
    cleaned = _remove_control_chars(value)
    if not cleaned or len(cleaned) > MAX_SOURCE_LENGTH:
        return None
    return cleaned


def _derive_kb_alias(record: dict) -> str | None:
    """派生 kb_alias：三条件按原值精确匹配，且清洗脱敏后仍匹配才允许。

    仅凭清洗后匹配（如原值携带控制字符）不接受，拒绝清洗造出的匹配；
    chunk/record 外部传入的 kb_alias 一律不读，别名只能由三条件派生。
    """
    kb_id = record.get("kb_id")
    kb_name = record.get("kb_name")
    backend_type = record.get("backend_type")
    if kb_id != _LEGACY_KB_ID or kb_name != _LEGACY_KB_NAME or backend_type != _LEGACY_BACKEND_TYPE:
        return None
    kb_name_clean = _clean_meta(kb_name)
    backend_type_clean = _clean_meta(backend_type)
    if kb_name_clean != _LEGACY_KB_NAME or backend_type_clean != _LEGACY_BACKEND_TYPE:
        return None
    return _LEGACY_KB_ALIAS


def _chunk_text(chunk: dict) -> str | None:
    """按 text -> excerpt -> content 取首个非空纯字符串。

    仅接受 str，跳过 None、数值、容器等候选；strip 只用于判空，
    返回值保留原文空白。全部缺失或缺正文时返回 None。
    """
    for key in _CHUNK_TEXT_KEYS:
        value = chunk.get(key)
        if not isinstance(value, str):
            continue
        if not value.strip():
            continue
        return value
    return None


def _chunk_source(chunk: dict) -> str | None:
    """提取并清洗片段 source；无法安全解析或超长时整项省略该字段。"""
    filename = _safe_source_filename(chunk.get("source"))
    if filename is None or len(filename) > MAX_SOURCE_LENGTH:
        return None
    return filename


def _safe_source_filename(raw: Any) -> str | None:
    """从路径或 URL 中提取安全文件名，任何不安全输入返回 None。

    先剔除控制字符（剩余部分继续参与清洗）；URL 用 urlsplit 分离查询串
    与片段，path 末段严格校验百分号转义并解码；路径统一分隔符后取末段。
    拒绝空值、点段、解码产生的分隔符、带凭据 URL 与解析异常。
    """
    if not isinstance(raw, str):
        return None
    candidate = _remove_control_chars(raw)
    if not candidate:
        return None
    if _URL_SCHEME_PATTERN.match(candidate):
        return _safe_url_filename(candidate)
    return _safe_path_filename(candidate)


def _safe_url_filename(candidate: str) -> str | None:
    """从 URL 中提取 path 末段文件名，带凭据或无文件名时返回 None。"""
    try:
        parsed = urllib.parse.urlsplit(candidate)
    except ValueError:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    path = parsed.path.replace("\\", "/")
    segment = path.rsplit("/", 1)[-1]
    return _finalize_segment(segment)


def _safe_path_filename(candidate: str) -> str | None:
    """从路径中提取末段文件名，Windows 反斜杠统一按分隔符处理。"""
    normalized = candidate.replace("\\", "/")
    segment = normalized.rsplit("/", 1)[-1]
    return _finalize_segment(segment)


def _finalize_segment(segment: str) -> str | None:
    """严格校验百分号转义并解码末段，拒绝空、点段与解码产生的分隔符。"""
    decoded = _percent_decode_strict(segment)
    if decoded is None:
        return None
    decoded = _remove_control_chars(decoded)
    if not decoded or decoded in (".", ".."):
        return None
    if "/" in decoded or "\\" in decoded:
        return None
    return decoded


def _percent_decode_strict(segment: str) -> str | None:
    """严格校验百分号转义与 UTF-8 解码，非法转义或解码失败返回 None。"""
    if "%" not in segment:
        return segment
    if _INVALID_PERCENT_PATTERN.search(segment):
        return None
    try:
        return urllib.parse.unquote(segment, errors="strict")
    except UnicodeDecodeError:
        return None


def _is_utf8_safe(value: str) -> bool:
    """校验字符串可严格 UTF-8 编码，含未配对代理字符等不可编码内容返回 False。"""
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return False
    return True


def _remove_control_chars(value: str) -> str:
    """移除 Unicode Cc 控制字符。"""
    return _CONTROL_CHARS_PATTERN.sub("", value)
