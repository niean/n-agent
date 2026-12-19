# app/application/evaluation_constraints.py
"""任务约束解析（plan T5，spec 决策 8/11）：确定性规则抽取 + 受保护内容摘要。

单一职责：从任务目标文本（聊天以原始请求为准，工具不得放宽）与可选
structured 精确字段中解析出可核验的交付约束，并给出仅含规则标识、计数
与 digest 密钥版本的投影（``ParsedConstraints.summary``）——投影绝不
携带明文预期内容与文件路径，可安全落入任务关联记录
（evaluation_task_links.constraint_summary_json）。

规则种类（封闭词表）：
  - ``delivery``      以制品形式交付 / 作为 artifacts 提交
  - ``word_count``    字数上限（target: report/answer，max 为整数上界）
  - ``file_names``    命名文件集合（完整规则保留文件名，投影仅计数）
  - ``content``       精确内容摘要（完整规则保留文件名+HMAC 摘要，投影仅
                      密钥版本；摘要密钥经 ``derive_constraint_digest_key``
                      单一权威公式派生，密钥版本随摘要存储）
  - ``unparsed``      含显式要求语气词但无法解析为已知规则的句子；混合
                      句部分识别时按剥离已解析跨度后的剩余文本记 unparsed
                      （完整规则保留句子/剩余文本 sha256，投影仅标识）

内容摘要归一化（预期与实际同一公式）：文本 UTF-8 编码，CRLF/CR 统一为
LF，最多剥一个末尾 LF，然后对归一化后的全串做 HMAC-SHA256——比对是
全串摘要等值（hmac.compare_digest），天然禁止子串匹配。

解析是确定性的：同一 (goal_text, structured, key_version, digest_key)
永远产出相同规则与摘要。所有正则匹配纯函数、零 IO。
"""
from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass
from typing import Any, Mapping

from app.application.evaluation_image_store import derive_constraint_digest_key

CONSTRAINT_SUMMARY_SCHEMA_VERSION = 1
DEFAULT_DIGEST_KEY_VERSION = 1

RULE_KIND_DELIVERY = "delivery"
RULE_KIND_WORD_COUNT = "word_count"
RULE_KIND_FILE_NAMES = "file_names"
RULE_KIND_CONTENT = "content"
RULE_KIND_UNPARSED = "unparsed"

RULE_KINDS: tuple[str, ...] = (
    RULE_KIND_DELIVERY,
    RULE_KIND_WORD_COUNT,
    RULE_KIND_FILE_NAMES,
    RULE_KIND_CONTENT,
    RULE_KIND_UNPARSED,
)

# 字数上限语气（确定性的常见中文形态，全部归一为 word_count 规则、
# limit=N 上界）：不超过/不得超过/不能超过/至多 N字；N字以内/以下；
# 限N字。"至少/超过 N字" 等下界不产出 word_count 规则，落入 unparsed
# 通道。多别名重叠命中同一上限（如 "限200字以内"）按 (target, max) 去重。
# 裸数字形态（以内/以下/限N字）排除散文指代（复审 1）："第N字" 是位置
# 序数、"N字以内的X" 是定语描述（描述既有材料而非交付约束）——均不产出
# 硬门规则；"控制在N字以内" 等正常表达不受影响
_WORD_COUNT_RE = re.compile(
    r"(?:不超过|不得超过|不能超过|至多)\s*(\d{1,6})\s*字"
    r"|(?<!第)(\d{1,6})\s*字\s*(?:以内|以下)(?!\s*的)"
    r"|限\s*(\d{1,6})\s*字(?!\s*(?:以内|以下))(?!\s*的)"
)

# 交付（制品）语气：中文"以制品（形式）交付"、英文 artifacts 提交
_DELIVERY_RE = re.compile(
    r"以制品(?:形式)?(?:交付|提交)|交付制品|作为\s*artifacts?\s*提交"
    r"|以\s*artifacts?\s*(?:形式\s*)?提交",
    re.IGNORECASE,
)

# 文件名形态：basename 不含路径分隔符，扩展名为 1-8 个字母；
# 前向断言避免把 "e.g."、版本号、句尾标点误判为文件名；后向断言
# `(?!\.?\w)` 允许句末单个英文句点（"文件名为 a.md." 仍解析出 a.md），
# 同时拒绝 "a.md2" 与缩写后接词的 "e.g. word" 形态
_FILENAME_RE = re.compile(
    r"(?<![\w./\-])([A-Za-z0-9][A-Za-z0-9_.\-]*\.[A-Za-z]{1,8})(?!\.?\w)"
)

# 精确内容：括号语法 `文件名（内容为 X）` 与句式 `文件 X 内容(必须)?为 Y`
_BRACKET_CONTENT_RE = re.compile(
    r"([A-Za-z0-9][A-Za-z0-9_.\-]*)\s*[（(]\s*内容(?:必须|应|需要)?为\s*([^）)]+?)\s*[）)]"
)
_SENTENCE_CONTENT_RE = re.compile(
    r"文件\s*(?P<name>[A-Za-z0-9][A-Za-z0-9_.\-]*)\s*内容(?:必须|应|需要)?为\s*"
    r"(?P<quote>['\"`])?(?P<content>[^'\"`（）)。，；]+?)(?P<close>['\"`])?(?=[（）)。，；]|$)"
)

# 显式要求语气词：出现即视为存在要求；无法归入已知规则时记 unparsed
_REQUIREMENT_CUE_RE = re.compile(r"必须|不得|不能|不超过|至少|禁止|要求|仅限|只许")

# 文件交付语气词：仅用于判定句中的文件名是否属于交付要求（不参与
# unparsed 判定）。防止把纯分析语境（"分析 config.py 里的报错"）误判
# 为交付约束
_FILE_DELIVERY_CUE_RE = re.compile(
    r"交付|创建|生成|写入|导出|输出|提交"
)

# 句子边界：句号/分号/叹号/问号/换行（逗号不切分，字数与交付常以逗号并列）
_SENTENCE_SPLIT_RE = re.compile(r"[。；！?\n]+")


def normalize_deliverable_content(text: Any) -> str:
    """预期/实际内容的统一归一化：CRLF/CR -> LF，最多剥一个末尾 LF。"""
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if text.endswith("\n"):
        text = text[:-1]
    return text


def content_digest(text: Any, *, digest_key: bytes) -> str:
    """归一化内容的 HMAC-SHA256 摘要（密钥经单一权威公式派生）。

    全串摘要：比对走 :func:`verify_content_digest`，天然禁止子串匹配。
    digest_key 必须非空（空密钥静默成功会产出不可核验的摘要）。
    """
    key = _validate_digest_key(digest_key)
    payload = normalize_deliverable_content(text).encode("utf-8")
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def verify_content_digest(
    actual_text: Any, expected_digest: str, *, digest_key: bytes,
) -> bool:
    """按密钥派生公式全串比对实际内容摘要；任何形态错误一律 False。"""
    if not isinstance(expected_digest, str):
        return False
    candidate = expected_digest.strip().lower()
    if len(candidate) != 64 or any(c not in "0123456789abcdef" for c in candidate):
        return False
    return hmac.compare_digest(
        content_digest(actual_text, digest_key=digest_key), candidate,
    )


def _validate_digest_key(digest_key: Any) -> bytes:
    if not isinstance(digest_key, (bytes, bytearray)):
        raise TypeError("digest_key 必须是 bytes")
    key = bytes(digest_key)
    if not key:
        raise ValueError("digest_key 不能为空（空密钥产出的摘要不可核验）")
    return derive_constraint_digest_key(key)


def _strip_wrapping_quotes(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"`":
        return text[1:-1]
    return text


def _split_sentences(text: str) -> list[str]:
    return [s for s in _SENTENCE_SPLIT_RE.split(text) if s.strip()]


def _word_count_target(sentence: str, match_start: int) -> str:
    # 匹配点之前 12 个字符内的目标词；"报告" -> report，其余归 answer
    context = sentence[max(0, match_start - 12):match_start]
    return "report" if "报告" in context else "answer"


def _word_count_limit(match: re.Match[str]) -> int:
    # 多别名正则各有独立捕获组，取第一个命中的数字组
    for group in match.groups():
        if group is not None:
            return int(group)
    raise ValueError("word_count 匹配缺少数字组")


def _unrecognized_requirement_residual(
    sentence: str, parsed_spans: list[tuple[int, int]],
) -> str | None:
    """混合句部分识别时的未解析要求剩余（缺陷 4b）。

    剥离已解析约束跨度后的剩余文本中，要求语气词之后仍有实质内容
    （字母/数字/汉字）才视为"约束语气但无法解析"——语气词悬空（其
    后无宾语，如"报告必须不超过200字"剥出 "报告必须"）是已解析约束
    的修饰语，不重复触发 unparsed。返回剥离后的剩余文本；无未解析
    要求返回 None。"""
    residual = ""
    cursor = 0
    for start, end in sorted(parsed_spans):
        residual += sentence[cursor:start]
        cursor = max(cursor, end)
    residual += sentence[cursor:]
    for match in _REQUIREMENT_CUE_RE.finditer(residual):
        tail = residual[match.end():]
        if any(ch.isalnum() for ch in tail):
            return residual.strip()
    return None


@dataclass(frozen=True)
class ParsedConstraints:
    """解析结果：完整规则（含受保护字段）+ 密钥版本。

    ``rules`` 仅供内存消费方（终态核验）使用；落库/投影一律走
    ``summary``（仅规则标识 + 计数 + digest 密钥版本）。
    """

    rules: tuple[Mapping[str, Any], ...]
    key_version: int

    @property
    def is_empty(self) -> bool:
        return not self.rules

    @property
    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = {kind: 0 for kind in RULE_KINDS}
        file_count = 0
        for rule in self.rules:
            kind = rule["kind"]
            if kind in counts:
                counts[kind] += 1
            if kind == RULE_KIND_FILE_NAMES:
                file_count += int(rule.get("count", 0))
        counts["file_count"] = file_count
        counts["total"] = len(self.rules)
        return counts

    @property
    def summary(self) -> dict[str, Any]:
        """安全投影：规则标识 + 计数 + digest 密钥版本。

        绝不包含：明文预期内容、文件路径、目标原文。word_count 的
        target 为固定词表（report/answer），max 为整数上界，均非受保护
        内容。
        """
        projected: list[dict[str, Any]] = []
        for rule in self.rules:
            kind = rule["kind"]
            if kind == RULE_KIND_DELIVERY:
                projected.append({"kind": RULE_KIND_DELIVERY})
            elif kind == RULE_KIND_WORD_COUNT:
                projected.append({
                    "kind": RULE_KIND_WORD_COUNT,
                    "target": rule["target"],
                    "max": rule["max"],
                })
            elif kind == RULE_KIND_FILE_NAMES:
                projected.append({
                    "kind": RULE_KIND_FILE_NAMES,
                    "count": rule["count"],
                })
            elif kind == RULE_KIND_CONTENT:
                projected.append({
                    "kind": RULE_KIND_CONTENT,
                    "key_version": rule["key_version"],
                })
            else:  # unparsed
                projected.append({"kind": RULE_KIND_UNPARSED})
        return {
            "schema_version": CONSTRAINT_SUMMARY_SCHEMA_VERSION,
            "rules": projected,
            "counts": self.counts,
            "digest_key_version": self.key_version,
        }


def _text_rules(text: str, *, digest_key: bytes, key_version: int) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []
    all_names: list[str] = []
    for sentence in _split_sentences(text):
        sentence_rules = 0
        parsed_spans: list[tuple[int, int]] = []
        delivery_match = _DELIVERY_RE.search(sentence)
        if delivery_match is not None:
            rules.append({"kind": RULE_KIND_DELIVERY})
            parsed_spans.append(
                (delivery_match.start(), delivery_match.end())
            )
            sentence_rules += 1
        # 多别名重叠命中按 (target, max) 去重（"限200字以内" 只落一条）
        wc_seen: set[tuple[str, int]] = set()
        for match in _WORD_COUNT_RE.finditer(sentence):
            limit = _word_count_limit(match)
            target = _word_count_target(sentence, match.start())
            parsed_spans.append((match.start(), match.end()))
            if (target, limit) in wc_seen:
                continue
            wc_seen.add((target, limit))
            rules.append({
                "kind": RULE_KIND_WORD_COUNT,
                "target": target,
                "max": limit,
            })
            sentence_rules += 1
        sentence_names = _FILENAME_RE.findall(sentence)
        contents: list[tuple[str, str]] = []
        for match in _BRACKET_CONTENT_RE.finditer(sentence):
            contents.append((match.group(1), match.group(2)))
            parsed_spans.append((match.start(), match.end()))
        for match in _SENTENCE_CONTENT_RE.finditer(sentence):
            contents.append((match.group("name"), match.group("content")))
            parsed_spans.append((match.start(), match.end()))
        seen_files: set[str] = set()
        for name, raw in contents:
            if name in seen_files:
                continue
            seen_files.add(name)
            expected = _strip_wrapping_quotes(raw)
            if not expected:
                continue
            rules.append({
                "kind": RULE_KIND_CONTENT,
                "file": name,
                "digest": content_digest(expected, digest_key=digest_key),
                "key_version": key_version,
            })
            sentence_rules += 1

        # 文件名只从"交付语境"句中保留：句子产出了其他规则（delivery/
        # word_count/content）或含要求/交付语气词。纯分析语境提及文件名
        # （"分析 config.py 里的报错"）不构成交付约束。
        if (
            sentence_rules
            or _REQUIREMENT_CUE_RE.search(sentence)
            or _FILE_DELIVERY_CUE_RE.search(sentence)
        ):
            all_names.extend(sentence_names)

        if sentence_rules == 0:
            # 整句无已知规则但含要求语气词：整句记 unparsed（既有语义）
            if _REQUIREMENT_CUE_RE.search(sentence):
                rules.append({
                    "kind": RULE_KIND_UNPARSED,
                    "text_digest": hashlib.sha256(
                        sentence.encode("utf-8"),
                    ).hexdigest(),
                })
        else:
            # 混合句部分识别（缺陷 4b）：剥离已解析跨度后剩余文本中的
            # 要求语气不被静默丢弃，按剩余文本记 unparsed
            residual = _unrecognized_requirement_residual(
                sentence, parsed_spans,
            )
            if residual:
                rules.append({
                    "kind": RULE_KIND_UNPARSED,
                    "text_digest": hashlib.sha256(
                        residual.encode("utf-8"),
                    ).hexdigest(),
                })

    # 文件名集合规则：整份目标去重后的命名文件集合（含内容规则涉及的
    # 文件——它们同样是必须交付的命名产物）
    unique_names = sorted(dict.fromkeys(all_names))
    for content_rule in rules:
        if content_rule["kind"] == RULE_KIND_CONTENT:
            name = content_rule["file"]
            if name not in unique_names:
                unique_names.append(name)
    if unique_names:
        rules.append({
            "kind": RULE_KIND_FILE_NAMES,
            "names": tuple(unique_names),
            "count": len(unique_names),
        })
    return rules


def _merge_structured(
    rules: list[dict[str, Any]],
    structured: Mapping[str, Any],
    *,
    digest_key: bytes,
    key_version: int,
) -> list[dict[str, Any]]:
    """合并 structured 精确字段：union / 取更严；文本规则不得被放宽。"""
    merged = list(rules)

    def _has(kind: str) -> bool:
        return any(rule["kind"] == kind for rule in merged)

    if structured.get("delivery") and not _has(RULE_KIND_DELIVERY):
        merged.append({"kind": RULE_KIND_DELIVERY})

    max_bound = structured.get("word_count_max")
    if isinstance(max_bound, int) and not isinstance(max_bound, bool) and max_bound > 0:
        existing = [r for r in merged if r["kind"] == RULE_KIND_WORD_COUNT]
        if existing:
            strictest = min(existing, key=lambda r: r["max"])
            if max_bound < strictest["max"]:
                strictest["max"] = max_bound
        else:
            merged.append({
                "kind": RULE_KIND_WORD_COUNT,
                "target": "answer",
                "max": max_bound,
            })

    names = structured.get("file_names")
    if isinstance(names, (list, tuple)):
        extra = [
            str(n) for n in names
            if isinstance(n, str) and n.strip()
        ]
        if extra:
            file_rule = next(
                (r for r in merged if r["kind"] == RULE_KIND_FILE_NAMES),
                None,
            )
            if file_rule is None:
                merged.append({
                    "kind": RULE_KIND_FILE_NAMES,
                    "names": tuple(sorted(set(extra))),
                    "count": len(set(extra)),
                })
            else:
                combined = set(file_rule["names"]) | set(extra)
                file_rule["names"] = tuple(sorted(combined))
                file_rule["count"] = len(combined)

    expectations = structured.get("content_expectations")
    if isinstance(expectations, Mapping):
        existing_files = {
            rule["file"]
            for rule in merged if rule["kind"] == RULE_KIND_CONTENT
        }
        for name, expected in expectations.items():
            if not isinstance(name, str) or not name.strip():
                continue
            # 原始请求权威：文本已给出精确内容的文件不被 structured 放宽
            if name in existing_files:
                continue
            text = "" if expected is None else str(expected)
            if not text:
                continue
            merged.append({
                "kind": RULE_KIND_CONTENT,
                "file": name,
                "digest": content_digest(text, digest_key=digest_key),
                "key_version": key_version,
            })
    return merged


def parse_constraints(
    goal_text: Any,
    *,
    structured: Mapping[str, Any] | None = None,
    key_version: int = DEFAULT_DIGEST_KEY_VERSION,
    digest_key: bytes,
) -> ParsedConstraints:
    """确定性解析任务约束（spec 决策 8/11）。

    - 聊天以原始请求文本为准；工具不得放宽（调用方必须传原始 goal）。
    - ``structured`` 是受信创建入口的精确字段（file_names / delivery /
      word_count_max / content_expectations），按 union / 取更严合并；
      文本已给出的精确内容不被 structured 覆盖。
    - ``digest_key`` 为镜像副本密钥材料（摘要密钥经
      ``derive_constraint_digest_key`` 派生），``key_version`` 随摘要
      存储以支持密钥轮换比对。
    """
    if not isinstance(digest_key, (bytes, bytearray)) or not digest_key:
        raise ValueError(
            "digest_key 必须是非空 bytes（空密钥产出的摘要不可核验）"
        )
    text = goal_text if isinstance(goal_text, str) else ("" if goal_text is None else str(goal_text))
    rules = _text_rules(text, digest_key=bytes(digest_key), key_version=key_version)
    if structured:
        rules = _merge_structured(
            rules, structured, digest_key=bytes(digest_key),
            key_version=key_version,
        )
    return ParsedConstraints(rules=tuple(rules), key_version=key_version)


class ConstraintParser:
    """绑定 digest_key/key_version 的确定性解析器。

    捕获服务、task_api 直接创建监听器与终态核验服务共用同一实例，保证
    同一部署内摘要口径一致（密钥版本随摘要存储）。
    """

    def __init__(self, *, digest_key: bytes, key_version: int = DEFAULT_DIGEST_KEY_VERSION):
        if not isinstance(digest_key, (bytes, bytearray)) or not digest_key:
            raise ValueError("digest_key 必须是非空 bytes")
        self.digest_key = bytes(digest_key)
        self.key_version = int(key_version)

    def parse(
        self, goal_text: Any, *, structured: Mapping[str, Any] | None = None,
    ) -> ParsedConstraints:
        return parse_constraints(
            goal_text,
            structured=structured,
            key_version=self.key_version,
            digest_key=self.digest_key,
        )
