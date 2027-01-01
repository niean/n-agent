# tests/e2e/evaluation_kb_checker.py
"""KB 核对器（plan-261222 T7）：数据集预检、隔离索引、独立复算、账本比对。

纯函数 + 薄 IO 适配，遵循 e2e_isolation.py / e2e_verdicts.py 的既有模式：
纯函数可宿主单测，CLI 入口薄封装，退出码语义明确（0=通过，2=阻断，4=用
法/读取错误，与 e2e_isolation USAGE_EXIT 对齐）。复算实现完全独立于生产计分函数（不 import 任何 app.* 模块），
身份结构与 Recall@5 算法在本模块内按 spec-261222 第 3 节独立实现。

职责（spec-261222 第 3 节 / plan T7）：

- 数据集预检：manifest dataset_hash（canonical SHA-256，去 dataset_hash 键
  重算）、fixture_sha256（语料文件字节 SHA-256）、全部 qrels 的
  corpus_revision/document_revision/chunk_id 可解析（语料中唯一命中），
  错版夹具在计分前阻断。
- 独立 Recall@5 复算：从原始响应行构造 ChunkIdentity，按完整身份去重保留
  首次出现取前五，命中 grade≥1 不同片段数 / 全部 grade≥1 不同标注片段数；
  仅预声明 no-answer 允许零分母（skipped/no_answer），其余零分母为夹具
  错误；数值域 [0,1] 有限数值，拒绝布尔/字符串/缺值转零。
- 质量断言：normal 8 与 partial-relevance 5 各有命中且 13 例合计至少 10 例
  命中，empty-result 4 例原过滤为空且值为 0，分别报 13 例与 17 例宏平均；
  no-answer 3 例不进数值分母。全空受控响应（正确版本）抓取全零不通过。
- 物理映射：按来源片段标识 + 规范内容摘要（SHA-256）+ 文档版本建立可逆
  一一映射；歧义/不可保留时阻断；保留源版并产出另行版本化的派生
  manifest/qrels，重算数据集与映射摘要。
- 隔离索引导入：经注入适配器执行（容器内由 T8 绑定 KB 客户端真实端口，
  宿主单测注入假适配器，不做真实网络调用）；就绪轮询、版本与片段清单读
  取、显式路由校验；无法证明隔离则阻断，禁止默认库回退。
- 请求捕获校验：按 item_id 在适配器补版本前捕获同次实际请求与原始响应
  （禁止二次查询替代）；核对 query、top_k=5、filters、索引、顶层版本及
  全部结果身份，空集同验；换库、未知片段、丢过滤但恰好为空、版本缺失均
  使整组统计无效。
- 账本比对：await query_results_page(experiment_id=..., cursor=...) 解包
  rows/next_cursor 遍历，按冻结槽位（case_id, replicate, metric）比对
  typed_value_json，逐例误差 ≤1e-9。

适配器契约（注入；容器内 T8 绑定 KB 客户端真实端口）::

    adapter.import_index(corpus_payload, index_id) -> {
        "index_version": str,           # 索引版本（缺失 → 阻断）
        "routed_index_id": str,         # 必须等于 index_id（否则视为回退默认库 → 阻断）
        "inventory": [                  # 导入后片段清单（与语料逐片段核对）
            {"corpus_revision", "document_revision", "chunk_id", "text"}, ...],
    }
    adapter.wait_ready(index_id, timeout_seconds) -> bool   # 就绪轮询

CLI::

    python3 tests/e2e/evaluation_kb_checker.py precheck --dataset-dir DIR

退出码：0=预检通过；2=预检阻断；4=用法/读取错误。
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import math
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

# ---------------------------------------------------------------------------
# 常量与异常
# ---------------------------------------------------------------------------

METRIC_KB_RECALL_AT_5 = "kb.recall_at_5"
METRIC_VERSION = "v1"
TOP_K = 5
VALUE_TOLERANCE = 1e-9
MIN_HITS = 10

SLICE_NORMAL = "normal"
SLICE_PARTIAL = "partial-relevance"
SLICE_EMPTY = "empty-result"
SCORED_SLICES = (SLICE_NORMAL, SLICE_PARTIAL)
EMPTY_SLICE = SLICE_EMPTY
SKIP_NO_ANSWER = "no_answer"

_VALID_GRADES = (0, 1, 2)
_MAX_LEDGER_PAGES = 10000


class KBCheckerError(Exception):
    """用法/输入契约错误（CLI 层捕获后以退出码 4 报告，与 USAGE_EXIT 对齐）。"""


class KBCaptureError(KBCheckerError):
    """捕获契约错误：响应行身份字段缺失/非法（整组统计无效）。"""


class KBLedgerError(KBCheckerError):
    """账本读取错误：分页游标异常、行结构非法。"""


def _canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_dataset_hash(manifest: Mapping[str, Any]) -> str:
    """dataset_hash = SHA-256(canonical(manifest 去 dataset_hash 键))。

    与 evaluations/datasets/kb-smoke-v1/manifest.json 现有取值口径一致。
    """
    payload = {k: v for k, v in manifest.items() if k != "dataset_hash"}
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def content_digest(text: str) -> str:
    """规范内容摘要：片段正文 UTF-8 字节 SHA-256。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 检索片段身份（本地独立定义，不依赖生产计分模块）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChunkIdentity:
    """检索片段稳定身份：corpus_revision + document_revision + chunk_id，
    值语义相等即同一身份，frozen 保证可哈希去重。"""

    corpus_revision: str
    document_revision: str
    chunk_id: str

    def __post_init__(self) -> None:
        for label in ("corpus_revision", "document_revision", "chunk_id"):
            value = getattr(self, label)
            if not isinstance(value, str) or not value:
                raise ValueError(f"{label} 必须是非空字符串: {value!r}")


def identity_from_result_row(row: Any) -> ChunkIdentity:
    """从原始响应结果行构造完整身份；任一字段缺失/非法即契约错误。"""
    if not isinstance(row, Mapping):
        raise KBCaptureError(f"结果行必须是对象: {row!r}")
    fields = {}
    for label in ("corpus_revision", "document_revision", "chunk_id"):
        value = row.get(label)
        if not isinstance(value, str) or not value:
            raise KBCaptureError(
                f"结果行缺少完整身份字段 {label}（版本缺失按契约失败，不猜配）: {row!r}")
        fields[label] = value
    return ChunkIdentity(**fields)


# ---------------------------------------------------------------------------
# 数值域校验
# ---------------------------------------------------------------------------


def validate_metric_value(value: Any) -> float:
    """只接受有限数值域 [0,1] 内的数值；拒绝布尔/字符串/None/非有限值。

    缺值不允许转零（spec-261222 第 3 节：拒绝布尔、字符串及缺值转零）。
    """
    if isinstance(value, bool):
        raise ValueError(f"布尔值不是合法指标数值: {value!r}")
    if not isinstance(value, (int, float)):
        raise ValueError(f"指标数值必须是数字: {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"指标数值必须有限: {value!r}")
    if number < 0.0 or number > 1.0:
        raise ValueError(f"指标数值必须在 [0,1] 内: {value!r}")
    return number


def parse_typed_value_json(raw: Any) -> float:
    """解析账本 typed_value_json 为指标数值（域校验同 validate_metric_value）。

    None/空串按缺值处理拒绝（禁止缺值转零）；布尔/字符串/非数值一律拒绝。
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise ValueError(f"typed_value_json 缺值（禁止转零）: {raw!r}")
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"typed_value_json 非法 JSON: {raw!r}") from exc
    return validate_metric_value(parsed)


# ---------------------------------------------------------------------------
# 数据集预检
# ---------------------------------------------------------------------------


def _blocked(reasons: list[str], **extra: Any) -> dict[str, Any]:
    report = {"verdict": "blocked", "reasons": reasons, "scoring_produced": False}
    report.update(extra)
    return report


def _require_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def precheck_dataset(
    manifest: Mapping[str, Any],
    fixture_loader: Callable[[str], bytes],
    *,
    corpus: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """数据集预检（计分前阻断门）。

    校验：manifest 结构与 dataset_hash、各 case 的 fixture_sha256（对
    fixture_loader 读取的语料字节重算）、全部 qrels 的 corpus_revision/
    document_revision/chunk_id 可解析（三身份字段齐全非空且在语料中唯一
    命中，与复算 _validate_qrels 口径一致）、grade 分级合法、no-answer
    适用性一致。任何失败即 blocked，不产生计分。corpus 可由调用方传入已
    解析语料（避免重复 json.loads）；未传入时从 fixture_loader 字节解析。
    """
    reasons: list[str] = []
    if not isinstance(manifest, Mapping):
        return _blocked(["manifest 必须是 JSON 对象"])
    for field in ("dataset_id", "dataset_version", "dataset_hash"):
        if not _require_non_empty_str(manifest.get(field)):
            return _blocked([f"manifest 缺少合法字段 {field}"])
    declared_hash = manifest["dataset_hash"]
    recomputed_hash = compute_dataset_hash(manifest)
    if declared_hash != recomputed_hash:
        reasons.append(
            f"dataset_hash 不匹配: 声明 {declared_hash} != 重算 {recomputed_hash}")

    cases = manifest.get("cases")
    if not isinstance(cases, list) or not cases or not all(isinstance(c, Mapping) for c in cases):
        reasons.append("manifest cases 必须是非空对象列表")
        return _blocked(reasons, dataset_id=manifest.get("dataset_id"), case_count=0,
                        corpus_revision=None)

    # fixture 一致性与字节摘要
    fixture_paths = {c.get("fixture") for c in cases}
    fixture_shas = {c.get("fixture_sha256") for c in cases}
    corpus_bytes: bytes | None = None
    if len(fixture_paths) != 1 or not _require_non_empty_str(next(iter(fixture_paths), None)):
        reasons.append(f"全部 case 必须引用同一 fixture 路径: {sorted(map(str, fixture_paths))}")
    elif len(fixture_shas) != 1 or not _require_non_empty_str(next(iter(fixture_shas), None)):
        reasons.append(f"全部 case 必须声明同一 fixture_sha256: {sorted(map(str, fixture_shas))}")
    else:
        path = next(iter(fixture_paths))
        try:
            corpus_bytes = fixture_loader(path)
        except Exception as exc:  # noqa: BLE001 - 读取失败即阻断
            reasons.append(f"fixture 读取失败 {path}: {exc}")
        else:
            actual_sha = hashlib.sha256(corpus_bytes).hexdigest()
            if actual_sha != next(iter(fixture_shas)):
                reasons.append(
                    f"fixture_sha256 不匹配: 声明 {next(iter(fixture_shas))} != 实际 {actual_sha}")

    # 语料解析与身份索引（调用方已解析时直接复用，避免重复 json.loads）
    corpus_obj: dict[str, Any] | None = corpus
    chunk_index: dict[tuple[str, str], int] = {}
    corpus_revision: str | None = None
    if corpus_obj is None and corpus_bytes is not None:
        try:
            corpus_obj = json.loads(corpus_bytes)
        except ValueError as exc:
            reasons.append(f"语料 JSON 解析失败: {exc}")
            corpus_obj = None
    if isinstance(corpus_obj, dict):
        if not _require_non_empty_str(corpus_obj.get("corpus_revision")) or not isinstance(
                corpus_obj.get("documents"), list):
            reasons.append("语料缺少 corpus_revision 或 documents 列表")
            corpus_obj = None
        else:
            corpus_revision = corpus_obj["corpus_revision"]
            for doc in corpus_obj["documents"]:
                if not isinstance(doc, Mapping):
                    continue
                for chunk in doc.get("chunks") or ():
                    if isinstance(chunk, Mapping):
                        key = (doc.get("document_revision"), chunk.get("chunk_id"))
                        chunk_index[key] = chunk_index.get(key, 0) + 1

    if not reasons:
        # 逐 case 校验
        for case in cases:
            case_id = case.get("case_id")
            if not _require_non_empty_str(case_id):
                reasons.append("case 缺少合法 case_id")
                continue
            case_rev = case.get("corpus_revision")
            if not _require_non_empty_str(case_rev):
                reasons.append(f"{case_id}: corpus_revision 缺失")
            elif corpus_revision is not None and case_rev != corpus_revision:
                reasons.append(
                    f"{case_id}: corpus_revision 与语料不一致: 标注 {case_rev} != 语料 {corpus_revision}")
            qrels = case.get("qrels")
            if not isinstance(qrels, list) or not qrels:
                reasons.append(f"{case_id}: qrels 必须是非空列表")
                continue
            for qrel in qrels:
                if not isinstance(qrel, Mapping):
                    reasons.append(f"{case_id}: qrel 条目必须是对象")
                    continue
                # 三身份字段必须齐全非空（与复算 _validate_qrels 口径一致）
                for field in ("corpus_revision", "document_revision", "chunk_id"):
                    if not _require_non_empty_str(qrel.get(field)):
                        reasons.append(f"{case_id}: qrel 身份字段缺失或非法 {field}（禁止缺字段放行）")
                grade = qrel.get("grade")
                if isinstance(grade, bool) or not isinstance(grade, int) or grade not in _VALID_GRADES:
                    reasons.append(f"{case_id}: grade 分级非法（仅允许 {_VALID_GRADES}）: {grade!r}")
                if _require_non_empty_str(qrel.get("corpus_revision")) and \
                        corpus_revision is not None and \
                        qrel["corpus_revision"] != corpus_revision:
                    reasons.append(
                        f"{case_id}: qrel corpus_revision 与语料不一致: "
                        f"{qrel['corpus_revision']} != {corpus_revision}")
                key = (qrel.get("document_revision"), qrel.get("chunk_id"))
                hits = chunk_index.get(key, 0)
                if hits != 1:
                    reasons.append(
                        f"{case_id}: qrel 身份不可解析（语料中命中 {hits} 次）: "
                        f"document_revision={key[0]!r} chunk_id={key[1]!r}")
            # no-answer 适用性一致性
            is_no_answer = case.get("no_answer", False)
            if not isinstance(is_no_answer, bool):
                reasons.append(f"{case_id}: no_answer 必须是布尔")
            applicability = case.get("metric_applicability")
            recall_declared = (
                applicability.get(METRIC_KB_RECALL_AT_5)
                if isinstance(applicability, Mapping) else None)
            if not isinstance(recall_declared, bool):
                reasons.append(f"{case_id}: metric_applicability 缺少布尔 kb.recall_at_5")
            elif is_no_answer and recall_declared:
                reasons.append(
                    f"{case_id}: no_answer 适用性不一致（no_answer 用例 kb.recall_at_5 必须为 false）")
            elif not is_no_answer and not recall_declared:
                reasons.append(
                    f"{case_id}: no_answer 适用性不一致（计分用例 kb.recall_at_5 必须为 true）")

    report = _blocked(reasons, dataset_id=manifest.get("dataset_id"),
                      case_count=len(cases), corpus_revision=corpus_revision)
    if not reasons:
        report["verdict"] = "pass"
    return report


def load_dataset(dataset_dir: str | Path) -> tuple[dict[str, Any], bytes]:
    """薄 IO：读取数据集 manifest 与语料文件字节。"""
    base = Path(dataset_dir)
    try:
        manifest = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise KBCheckerError(f"无法读取数据集 manifest {base}: {exc}") from exc
    if not isinstance(manifest, dict) or not isinstance(manifest.get("cases"), list) or not manifest["cases"]:
        raise KBCheckerError(f"manifest 结构非法（cases 必须为非空列表）: {base}")
    fixture_paths = {case.get("fixture") for case in manifest["cases"] if isinstance(case, dict)}
    if len(fixture_paths) != 1:
        raise KBCheckerError(f"数据集必须引用唯一 fixture: {sorted(map(str, fixture_paths))}")
    fixture_path = base / next(iter(fixture_paths))
    try:
        corpus_bytes = fixture_path.read_bytes()
    except OSError as exc:
        raise KBCheckerError(f"无法读取语料文件 {fixture_path}: {exc}") from exc
    return manifest, corpus_bytes


# ---------------------------------------------------------------------------
# 独立 Recall@5 复算
# ---------------------------------------------------------------------------


def _validate_qrels(qrels: Sequence[Any]) -> list[tuple[ChunkIdentity, int]]:
    if isinstance(qrels, (str, bytes)) or not isinstance(qrels, Sequence):
        raise KBCheckerError(f"qrels 必须是有序序列: {qrels!r}")
    out: list[tuple[ChunkIdentity, int]] = []
    for qrel in qrels:
        if not isinstance(qrel, Mapping):
            raise KBCheckerError(f"qrel 条目必须是对象: {qrel!r}")
        try:
            identity = ChunkIdentity(
                corpus_revision=qrel["corpus_revision"],
                document_revision=qrel["document_revision"],
                chunk_id=qrel["chunk_id"],
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise KBCheckerError(f"qrel 身份字段非法: {qrel!r}") from exc
        grade = qrel.get("grade")
        if isinstance(grade, bool) or not isinstance(grade, int) or grade not in _VALID_GRADES:
            raise KBCheckerError(f"qrel grade 分级非法（仅允许 {_VALID_GRADES}）: {grade!r}")
        out.append((identity, grade))
    return out


def recompute_recall_at_5(
    result_rows: Sequence[Any],
    qrels: Sequence[Any],
    *,
    no_answer_declared: bool = False,
) -> dict[str, Any]:
    """独立复算 kb.recall_at_5@v1（不依赖生产计分函数）。

    - 从原始响应行构造 ChunkIdentity，按完整身份去重保留首次出现，取前五；
    - 命中的 grade≥1 不同片段数 / 全部 grade≥1 不同标注片段数；
    - 仅预声明 no-answer 允许零分母（skipped/no_answer），其余零分母为
      夹具错误（fixture_error）；
    - 响应行身份字段缺失/非法抛 KBCaptureError（整组统计无效）。
    """
    pairs = _validate_qrels(qrels)
    relevant = {identity for identity, grade in pairs if grade >= 1}
    base = {"metric": METRIC_KB_RECALL_AT_5, "metric_version": METRIC_VERSION}
    if not relevant:
        if no_answer_declared:
            return {**base, "status": "skipped", "skip_reason": SKIP_NO_ANSWER,
                    "value": None, "hits": 0, "relevant_total": 0,
                    "reason": "qrels 无 grade≥1 相关片段，预声明 no-answer，跳过计分"}
        return {**base, "status": "fixture_error", "value": None, "hits": 0,
                "relevant_total": 0,
                "reason": "零分母：qrels 无 grade≥1 相关片段且未预声明 no-answer（夹具错误）"}
    top: list[ChunkIdentity] = []
    seen: set[ChunkIdentity] = set()
    for row in result_rows:
        identity = identity_from_result_row(row)
        if identity in seen:
            continue
        seen.add(identity)
        top.append(identity)
        if len(top) == TOP_K:
            break
    hits = sum(1 for identity in top if identity in relevant)
    value = validate_metric_value(hits / len(relevant))
    return {**base, "status": "value", "value": value, "hits": hits,
            "relevant_total": len(relevant),
            "reason": f"{hits}/{len(relevant)} relevant in top-5"}


# ---------------------------------------------------------------------------
# 账本分页读取与逐例比对
# ---------------------------------------------------------------------------


async def read_ledger_results(
    query_page: Callable[..., Any],
    *,
    experiment_id: str,
    page_limit: int = 200,
) -> list[Mapping[str, Any]]:
    """分页读取账本结果行：await query_results_page(experiment_id=..., cursor=...)
    解包 rows/next_cursor 并遍历；重复游标/结构非法抛 KBLedgerError。"""
    rows_all: list[Mapping[str, Any]] = []
    seen_cursors: set[str] = set()
    cursor: str | None = None
    for _ in range(_MAX_LEDGER_PAGES):
        page_rows, next_cursor = await query_page(
            experiment_id=experiment_id, cursor=cursor, limit=page_limit)
        if not isinstance(page_rows, list):
            raise KBLedgerError(f"账本返回 rows 必须是列表: {type(page_rows)!r}")
        rows_all.extend(page_rows)
        if next_cursor is None:
            return rows_all
        if next_cursor in seen_cursors:
            raise KBLedgerError(f"账本分页出现重复游标: {next_cursor!r}")
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    raise KBLedgerError(f"账本分页超过上限 {_MAX_LEDGER_PAGES} 页，疑似游标循环")


def expected_slots_from_recomputed(
    recomputed_by_case: Mapping[str, Mapping[str, Any]],
    manifest_cases: Sequence[Mapping[str, Any]],
    *,
    replicate: int = 0,
) -> dict[tuple[str, int], dict[str, Any]]:
    """从复算结果构造冻结槽位期望：(case_id, replicate) → {value, no_answer}。"""
    expected: dict[tuple[str, int], dict[str, Any]] = {}
    for case in manifest_cases:
        case_id = case.get("case_id")
        rec = recomputed_by_case.get(case_id) or {}
        expected[(case_id, replicate)] = {
            "value": rec.get("value") if rec.get("status") == "value" else None,
            "no_answer": bool(case.get("no_answer")),
        }
    return expected


_SLOT_PAYLOAD_FIELDS = ("status", "skip_reason", "typed_value_json", "metric_version")


def compare_ledger_rows(
    rows: Sequence[Any],
    expected_slots: Mapping[tuple[str, int], Mapping[str, Any]],
    *,
    metric: str = METRIC_KB_RECALL_AT_5,
    metric_version: str = METRIC_VERSION,
    tolerance: float = VALUE_TOLERANCE,
) -> dict[str, Any]:
    """按冻结槽位逐例比对账本 typed_value_json 与复算值。

    - 只比对 metric_name 匹配的行（同实验的 ndcg/mrr 行忽略）；
    - 指标版本缺失/不一致 → invalid_values；
    - 同槽位同载荷幂等只计一次，异载荷报冲突；
    - 缺槽位/预期外行/超差（>1e-9）均判失败；
    - no-answer 用例只接受 skipped/no_answer 行；计分用例的 skipped 行判失败。
    """
    report: dict[str, Any] = {
        "verdict": "fail", "compared": 0, "mismatches": [], "conflicts": [],
        "missing_slots": [], "invalid_values": [], "unexpected_rows": [], "reasons": [],
    }
    seen: dict[tuple[str, int], str] = {}
    unique_rows: list[tuple[tuple[str, int], Mapping[str, Any]]] = []
    for row in rows or []:
        if not isinstance(row, Mapping):
            report["invalid_values"].append({"reason": f"账本行必须是对象（不静默丢弃）: {row!r}"})
            report["reasons"].append("账本行必须是对象（不静默丢弃）")
            continue
        if row.get("metric_name") != metric:
            continue
        case_id = row.get("case_id")
        if not isinstance(case_id, str) or not case_id:
            report["invalid_values"].append({"reason": f"账本行 case_id 必须是非空字符串: {case_id!r}"})
            report["reasons"].append(f"账本行 case_id 非法: {case_id!r}")
            continue
        replicate = row.get("replicate")
        if isinstance(replicate, bool) or not isinstance(replicate, int):
            report["invalid_values"].append({
                "case_id": case_id,
                "reason": f"账本行 replicate 缺失或非法（不猜配为 0）: {replicate!r}"})
            report["reasons"].append(f"{case_id}: replicate 缺失或非法（不猜配为 0）")
            continue
        slot = (case_id, replicate)
        payload = _canonical({field: row.get(field) for field in _SLOT_PAYLOAD_FIELDS})
        if slot in seen:
            if seen[slot] != payload:
                report["conflicts"].append({"slot": list(slot)})
                report["reasons"].append(
                    f"同槽位异载荷冲突: case_id={slot[0]} replicate={slot[1]}")
            continue
        seen[slot] = payload
        unique_rows.append((slot, row))

    matched_value_slots = 0
    for slot, row in unique_rows:
        case_id = slot[0]
        expected = expected_slots.get(slot)
        if expected is None:
            report["unexpected_rows"].append({"slot": list(slot)})
            report["reasons"].append(f"预期外账本行: case_id={case_id}")
            continue
        row_version = row.get("metric_version")
        if row_version != metric_version:
            report["invalid_values"].append({
                "case_id": case_id,
                "reason": f"指标版本缺失或不一致: {row_version!r} != {metric_version!r}"})
            report["reasons"].append(f"{case_id}: 指标版本缺失或不一致")
            continue
        status = row.get("status")
        if status == "skipped":
            if expected.get("no_answer") and row.get("skip_reason") == SKIP_NO_ANSWER:
                continue  # no-answer 预期排除依据成立
            report["mismatches"].append({
                "case_id": case_id, "expected": "value", "actual": "skipped",
                "reason": f"计分用例被跳过或排除依据不成立: skip_reason={row.get('skip_reason')!r}"})
            report["reasons"].append(f"{case_id}: 计分用例被跳过或排除依据不成立")
            continue
        if status != "value":
            report["mismatches"].append({"case_id": case_id, "actual": status,
                                         "reason": f"未知结果状态: {status!r}"})
            report["reasons"].append(f"{case_id}: 未知结果状态 {status!r}")
            continue
        if expected.get("no_answer"):
            report["mismatches"].append({"case_id": case_id,
                                         "reason": "no-answer 用例产生数值行（不得进数值分母）"})
            report["reasons"].append(f"{case_id}: no-answer 用例产生数值行")
            continue
        try:
            actual = parse_typed_value_json(row.get("typed_value_json"))
        except ValueError as exc:
            report["invalid_values"].append({"case_id": case_id, "reason": str(exc)})
            report["reasons"].append(f"{case_id}: {exc}")
            continue
        expected_value = expected.get("value")
        if expected_value is None:
            report["mismatches"].append({"case_id": case_id, "actual": actual,
                                         "reason": "预期无值（复算为 skipped/缺失）但账本有数值"})
            report["reasons"].append(f"{case_id}: 预期无值但账本有数值")
            continue
        if abs(actual - float(expected_value)) > tolerance:
            report["mismatches"].append({
                "case_id": case_id, "expected": expected_value, "actual": actual,
                "reason": f"复算与账本超差（>{tolerance}）: 复算 {expected_value} vs 账本 {actual}"})
            report["reasons"].append(f"{case_id}: 复算与账本超差 {expected_value} vs {actual}")
            continue
        matched_value_slots += 1

    for slot in expected_slots:
        if slot not in seen:
            report["missing_slots"].append({"slot": list(slot)})
            report["reasons"].append(f"冻结槽位缺行: case_id={slot[0]} replicate={slot[1]}")

    report["compared"] = matched_value_slots
    if not report["reasons"]:
        report["verdict"] = "pass"
    return report


# ---------------------------------------------------------------------------
# 质量断言（切片验收）
# ---------------------------------------------------------------------------


def assert_slice_quality(
    recomputed_by_case: Mapping[str, Mapping[str, Any]],
    manifest_cases: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """切片验收（spec-261222 第 3 节 / AC03/AC04）。

    - normal 8 与 partial-relevance 5 各自至少一例正命中，13 例均须有有效
      数值，合计至少 10 例 Recall@5 > 0；
    - empty-result 4 例有效值为 0（原过滤为空）；
    - no-answer 3 例不进数值分母（复算必须为 skipped/no_answer）；
    - 报 13 例宏平均（macro_scored）与 17 例宏平均（macro_with_empty）。
    全空受控响应（正确版本）抓取全零：命中数 0 < 10，不通过。
    """
    report: dict[str, Any] = {
        "verdict": "fail", "hits": 0, "scored_case_count": 0,
        "macro_scored": None, "macro_with_empty": None, "reasons": [],
    }
    reasons = report["reasons"]
    scored_cases = [c for c in manifest_cases if c.get("slice") in SCORED_SLICES]
    empty_cases = [c for c in manifest_cases if c.get("slice") == EMPTY_SLICE]
    noanswer_cases = [c for c in manifest_cases if c.get("no_answer")]
    report["scored_case_count"] = len(scored_cases)

    scored_values: list[float] = []
    hits_by_slice: dict[str, int] = {}
    for case in scored_cases:
        case_id = case.get("case_id")
        rec = recomputed_by_case.get(case_id)
        if rec is None:
            reasons.append(f"{case_id}: 缺少复算结果（13 例均须有有效数值）")
            continue
        if rec.get("status") != "value":
            reasons.append(f"{case_id}: 无有效数值（status={rec.get('status')!r}）")
            continue
        try:
            value = validate_metric_value(rec.get("value"))
        except ValueError as exc:
            reasons.append(f"{case_id}: {exc}")
            continue
        scored_values.append(value)
        if value > 0.0:
            hits_by_slice[case.get("slice")] = hits_by_slice.get(case.get("slice"), 0) + 1
    report["hits"] = sum(hits_by_slice.values())

    for slice_name in SCORED_SLICES:
        slice_ids = [c.get("case_id") for c in scored_cases if c.get("slice") == slice_name]
        if hits_by_slice.get(slice_name, 0) < 1 and any(
                sid in recomputed_by_case and recomputed_by_case[sid].get("status") == "value"
                for sid in slice_ids):
            reasons.append(f"{slice_name} 切片无一例正命中（两正向切片均须有命中）")
    if scored_values and report["hits"] < MIN_HITS:
        reasons.append(f"命中数 {report['hits']} < 下限 {MIN_HITS}（全零受控响应不通过）")

    empty_values: list[float] = []
    for case in empty_cases:
        case_id = case.get("case_id")
        rec = recomputed_by_case.get(case_id)
        if rec is None or rec.get("status") != "value":
            reasons.append(f"{case_id}: empty-result 用例须有有效数值 0")
            continue
        try:
            value = validate_metric_value(rec.get("value"))
        except ValueError as exc:
            reasons.append(f"{case_id}: {exc}")
            continue
        if value != 0.0:
            reasons.append(f"{case_id}: empty-result 用例有效值必须为 0，实际 {value}")
        empty_values.append(0.0)

    for case in noanswer_cases:
        case_id = case.get("case_id")
        rec = recomputed_by_case.get(case_id)
        if rec is not None and rec.get("status") == "value":
            reasons.append(f"{case_id}: no-answer 用例不进数值分母（不得产生数值）")

    if scored_values and len(scored_values) == len(scored_cases):
        report["macro_scored"] = sum(scored_values) / len(scored_values)
    if scored_values and len(scored_values) == len(scored_cases) and \
            len(empty_values) == len(empty_cases):
        report["macro_with_empty"] = (sum(scored_values) + sum(empty_values)) / (
            len(scored_values) + len(empty_values))
    if not reasons and scored_values:
        report["verdict"] = "pass"
    return report


# ---------------------------------------------------------------------------
# 物理映射与派生 manifest
# ---------------------------------------------------------------------------


def build_physical_mapping(
    source_chunks: Sequence[Mapping[str, Any]],
    physical_entries: Sequence[Mapping[str, Any]],
    annotated: Sequence[tuple[str, str]],
) -> dict[str, Any]:
    """物理 ID 可逆一一映射：来源片段标识 + 规范内容摘要（SHA-256）+ 文档
    版本。歧义（同版本同内容多个物理片段）或不可保留（内容无对应）时阻断。
    """
    report: dict[str, Any] = {
        "verdict": "blocked", "mapping": [], "mapping_digest": None,
        "derived_corpus_revision": None,
        "coverage": {"annotated": len(annotated), "mapped": 0}, "reasons": [],
    }
    reasons = report["reasons"]
    by_content: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    revisions: set[str] = set()
    for entry in physical_entries or []:
        if not isinstance(entry, Mapping) or not all(
                _require_non_empty_str(entry.get(f))
                for f in ("corpus_revision", "document_revision", "chunk_id")) \
                or not isinstance(entry.get("text"), str):
            reasons.append(f"物理片段清单条目非法: {entry!r}")
            continue
        revisions.add(entry["corpus_revision"])
        by_content.setdefault(
            (entry.get("source_revision", entry["document_revision"]), content_digest(entry["text"])), []).append(entry)
    if len(revisions) > 1:
        reasons.append(f"物理片段清单 corpus_revision 不一致: {sorted(revisions)}")

    mapping: list[dict[str, Any]] = []
    used: set[tuple[str, str, str]] = set()
    mapped_source_keys: set[tuple[str, str]] = set()
    for source in source_chunks or []:
        if not isinstance(source, Mapping) or not _require_non_empty_str(
                source.get("chunk_id")) or not _require_non_empty_str(
                source.get("document_revision")) or not isinstance(source.get("text"), str):
            reasons.append(f"来源片段条目非法: {source!r}")
            continue
        key = (source["document_revision"], content_digest(source["text"]))
        candidates = by_content.get(key, [])
        if len(candidates) == 0:
            reasons.append(
                f"来源片段不可保留（物理清单无同版本同内容片段）: "
                f"document_revision={source['document_revision']!r} chunk_id={source['chunk_id']!r}")
            continue
        if len(candidates) > 1:
            reasons.append(
                f"映射歧义（同版本同内容存在多个物理片段，无法一一对应）: "
                f"document_revision={source['document_revision']!r} chunk_id={source['chunk_id']!r}")
            continue
        entry = candidates[0]
        target_key = (entry["corpus_revision"], entry["document_revision"], entry["chunk_id"])
        if target_key in used:
            reasons.append(
                f"映射歧义（多个来源片段映射同一物理片段）: 物理片段 {entry['chunk_id']!r}")
            continue
        used.add(target_key)
        mapped_source_keys.add((source["document_revision"], source["chunk_id"]))
        mapping.append({
            "source": {"document_id": source.get("document_id"),
                       "document_revision": source["document_revision"],
                       "chunk_id": source["chunk_id"]},
            "physical": {"corpus_revision": entry["corpus_revision"],
                         "document_revision": entry["document_revision"],
                         "chunk_id": entry["chunk_id"]},
        })

    missing = [key for key in annotated if key not in mapped_source_keys]
    for key in missing:
        reasons.append(f"映射未覆盖标注片段: document_revision={key[0]!r} chunk_id={key[1]!r}")

    if not reasons and revisions:
        report["derived_corpus_revision"] = next(iter(revisions))
        report["mapping_digest"] = hashlib.sha256(
            _canonical(sorted(mapping, key=lambda m: (m["source"]["document_revision"],
                                                      m["source"]["chunk_id"]))).encode("utf-8")
        ).hexdigest()
        report["coverage"]["mapped"] = len(mapping)
        report["verdict"] = "pass"
    report["mapping"] = mapping
    return report


def derive_versioned_manifest(
    manifest: Mapping[str, Any],
    mapping_result: Mapping[str, Any],
) -> dict[str, Any]:
    """从映射产出另行版本化的派生 manifest/qrels（保留源版不变）。

    派生 corpus_revision 取物理清单版本；qrels 身份替换为物理身份（grade
    保留）；dataset_version 追加映射摘要前缀；dataset_hash 重算。
    """
    if mapping_result.get("verdict") != "pass":
        raise KBCheckerError("映射未通过，禁止派生版本化 manifest")
    derived_revision = mapping_result["derived_corpus_revision"]
    digest = mapping_result["mapping_digest"]
    by_source: dict[tuple[str, str], Mapping[str, Any]] = {
        (m["source"]["document_revision"], m["source"]["chunk_id"]): m["physical"]
        for m in mapping_result["mapping"]
    }
    derived = copy.deepcopy(dict(manifest))
    for case in derived.get("cases") or []:
        case["corpus_revision"] = derived_revision
        mapped_qrels = []
        for qrel in case.get("qrels") or []:
            physical = by_source.get((qrel["document_revision"], qrel["chunk_id"]))
            if physical is None:
                raise KBCheckerError(
                    f"标注片段无映射，禁止派生: {qrel['document_revision']}/{qrel['chunk_id']}")
            mapped_qrels.append({
                "corpus_revision": physical["corpus_revision"],
                "document_revision": physical["document_revision"],
                "chunk_id": physical["chunk_id"],
                "grade": qrel["grade"],
            })
        case["qrels"] = mapped_qrels
    derived["corpus_revision"] = derived_revision
    derived["dataset_version"] = f"{manifest.get('dataset_version')}-phys-{digest[:8]}"
    derived["derived_from_dataset_hash"] = manifest.get("dataset_hash")
    derived["mapping_digest"] = digest
    derived["dataset_hash"] = compute_dataset_hash(derived)
    return derived


# ---------------------------------------------------------------------------
# 隔离索引导入（注入适配器；容器内 T8 绑定 KB 客户端真实端口）
# ---------------------------------------------------------------------------


async def import_isolated_index(
    adapter: Any,
    corpus_payload: Mapping[str, Any],
    *,
    index_id: str,
    readiness_budget_seconds: float = 30.0,
) -> dict[str, Any]:
    """测试索引导入 + 就绪轮询 + 版本/片段清单读取 + 显式路由锁定。

    无法证明隔离（版本缺失、未显式路由、清单与语料不一致、未就绪）一律
    阻断本期，禁止默认库回退。
    """
    report: dict[str, Any] = {
        "verdict": "fail", "index_id": index_id, "index_version": None,
        "inventory_count": 0, "inventory_digest": None, "corpus_revision": None,
        "inventory": [], "reasons": [],
    }
    reasons = report["reasons"]
    if not isinstance(corpus_payload, Mapping) or not _require_non_empty_str(
            corpus_payload.get("corpus_revision")) or not isinstance(
            corpus_payload.get("documents"), list):
        # 显式构造阻断报告（不携带 precheck 专属字段）
        report["verdict"] = "blocked"
        report["reasons"] = ["语料载荷缺少 corpus_revision 或 documents"]
        return report
    try:
        result = await adapter.import_index(corpus_payload, index_id)
    except Exception as exc:  # noqa: BLE001 - 导入失败即阻断（不 traceback）
        report["verdict"] = "blocked"
        report["reasons"] = [f"隔离索引导入失败: {exc}"]
        return report
    if not isinstance(result, Mapping):
        report["verdict"] = "blocked"
        report["reasons"] = ["索引导入返回必须是对象"]
        return report

    index_version = result.get("index_version")
    if not _require_non_empty_str(index_version):
        reasons.append(f"索引版本缺失（空集同验版本，禁止无版本放行）: {index_version!r}")
    routed = result.get("routed_index_id")
    if routed != index_id:
        reasons.append(
            f"无法证明隔离：未显式路由到本轮索引（禁止默认库回退）: routed={routed!r}")

    inventory = result.get("inventory")
    if not isinstance(inventory, list) or not inventory:
        reasons.append(f"片段清单缺失或为空: {type(inventory)!r}")
        inventory = []

    # 就绪轮询（预算内失败即阻断）
    deadline = time.monotonic() + max(readiness_budget_seconds, 0.0)
    ready = False
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            ready = bool(await adapter.wait_ready(index_id, remaining))
        except Exception as exc:  # noqa: BLE001 - 就绪探测失败即阻断
            reasons.append(f"就绪轮询失败: {exc}")
            break
        if ready:
            break
        await asyncio.sleep(min(0.05, max(remaining, 0.0)))
    if not ready and not any("就绪轮询" in r for r in reasons):
        reasons.append(f"测试索引在预算 {readiness_budget_seconds}s 内未就绪")

    # 清单与语料逐片段核对：按 (document_revision, 内容摘要) 键一一对应
    # （物理 ID 可与来源 chunk_id 不同——这正是映射层的处理对象，故不以
    # chunk_id 直接比对；内容摘要+文档版本一致即同一片段）
    expected_chunks: dict[tuple[str, str], str] = {}
    for doc in corpus_payload["documents"]:
        if not isinstance(doc, Mapping):
            continue
        for chunk in doc.get("chunks") or ():
            if isinstance(chunk, Mapping) and isinstance(chunk.get("text"), str):
                expected_chunks[(doc.get("document_revision"),
                                 content_digest(chunk["text"]))] = chunk["text"]
    seen_keys: dict[tuple[str, str], int] = {}
    entry_revisions: set[str] = set()
    canonical_entries: list[Mapping[str, Any]] = []
    for entry in inventory:
        if not isinstance(entry, Mapping):
            reasons.append(f"清单条目非法: {entry!r}")
            continue
        try:
            identity = identity_from_result_row(entry)
        except KBCaptureError as exc:
            reasons.append(f"清单条目身份非法: {exc}")
            continue
        text = entry.get("text")
        if not isinstance(text, str):
            reasons.append(f"清单条目缺少文本: {identity.chunk_id!r}")
            continue
        entry_revisions.add(identity.corpus_revision)
        if "source_revision" in entry and identity.document_revision != content_digest(text):
            reasons.append("物理文档版本与正文摘要不符")
        key = (entry.get("source_revision", identity.document_revision), content_digest(text))
        seen_keys[key] = seen_keys.get(key, 0) + 1
        if key not in expected_chunks:
            reasons.append(
                f"清单存在语料之外的片段（文档版本+内容摘要不匹配）: "
                f"document_revision={identity.document_revision!r} chunk_id={identity.chunk_id!r}")
        canonical_entries.append({
            "corpus_revision": identity.corpus_revision,
            **({"source_revision": entry["source_revision"]} if "source_revision" in entry else {}),
            "document_revision": identity.document_revision,
            "chunk_id": identity.chunk_id,
            "text": text,
        })
    for key in expected_chunks:
        if key not in seen_keys:
            reasons.append(f"片段清单缺口（语料片段未导入）: document_revision={key[0]!r}")
    for key, count in seen_keys.items():
        if count > 1:
            reasons.append(
                f"片段清单重复（同 document_revision+内容摘要出现 {count} 次）: "
                f"document_revision={key[0]!r}")
    if len(entry_revisions) > 1:
        reasons.append(f"清单 corpus_revision 不一致: {sorted(entry_revisions)}")

    report["index_version"] = index_version
    report["inventory"] = canonical_entries
    report["inventory_count"] = len(canonical_entries)
    if canonical_entries:
        report["inventory_digest"] = hashlib.sha256(
            _canonical(sorted(canonical_entries, key=lambda e: (e["document_revision"],
                                                                e["chunk_id"]))).encode("utf-8")
        ).hexdigest()
        report["corpus_revision"] = next(iter(entry_revisions)) if len(entry_revisions) == 1 else None
    if not reasons:
        report["verdict"] = "pass"
    else:
        report["verdict"] = "blocked"
    return report


# ---------------------------------------------------------------------------
# 请求捕获校验
# ---------------------------------------------------------------------------


def verify_captured_requests(
    captures: Sequence[Mapping[str, Any]],
    manifest_cases: Sequence[Mapping[str, Any]],
    *,
    index_id: str,
    corpus_revision: str,
    inventory_identities: set[ChunkIdentity],
) -> dict[str, Any]:
    """逐例核对实际请求与原始响应（同次捕获，禁止二次查询替代）。

    核对 query、top_k=5、filters、索引显式路由、顶层版本与全部结果身份，
    空集同验版本；换库、未知片段、丢过滤但恰好为空、版本缺失均使整组统计
    无效（group_valid=False）。
    """
    report: dict[str, Any] = {
        "verdict": "fail", "group_valid": False, "verified": 0,
        "reasons": [], "missing_cases": [],
    }
    reasons = report["reasons"]
    expected: dict[str, Mapping[str, Any]] = {}
    for case in manifest_cases:
        turns = case.get("input", {}).get("turns") or []
        if not turns or not isinstance(turns[0], Mapping):
            reasons.append(f"{case.get('case_id')}: 清单缺少首轮输入")
            continue
        expected[case.get("case_id")] = {
            "query": turns[0].get("query"),
            "top_k": turns[0].get("top_k", TOP_K),
            "filters": dict(turns[0].get("filters") or {}),
            "case_revision": case.get("corpus_revision"),
            "slice": case.get("slice"),
        }
    by_item: dict[str, Mapping[str, Any]] = {}
    for capture in captures or []:
        if not isinstance(capture, Mapping) or not _require_non_empty_str(capture.get("item_id")):
            reasons.append(f"捕获条目缺少 item_id: {capture!r}")
            continue
        item_id = capture["item_id"]
        if item_id in by_item:
            reasons.append(f"{item_id}: 同一用例重复捕获（必须同次捕获，禁止二次查询）")
            continue
        by_item[item_id] = capture

    missing = [case_id for case_id in expected if case_id not in by_item]
    report["missing_cases"] = missing
    for case_id in missing:
        reasons.append(f"{case_id}: 缺少请求/响应捕获（清单逐例捕获）")
    for item_id in by_item:
        if item_id not in expected:
            reasons.append(f"{item_id}: 捕获用例不在冻结清单中")

    for case_id, want in expected.items():
        capture = by_item.get(case_id)
        if capture is None:
            continue
        case_reasons: list[str] = []  # 逐 case 局部 reasons（避免前缀扫描误计）
        request = capture.get("request")
        response = capture.get("response")
        if not isinstance(request, Mapping) or not isinstance(response, Mapping):
            case_reasons.append(f"{case_id}: 捕获缺少 request/response 对象")
            reasons.extend(case_reasons)
            continue
        if request.get("query") != want["query"]:
            case_reasons.append(f"{case_id}: 实际 query 与清单不一致: {request.get('query')!r}")
        if request.get("top_k") != want["top_k"] or request.get("top_k") != TOP_K:
            case_reasons.append(f"{case_id}: top_k 与清单不一致（必须 top_k=5）: {request.get('top_k')!r}")
        context = response.get("evaluation_context")
        if isinstance(context, Mapping):
            wire = request.get("filters") or {}
            if context.get("routed_index_id") != index_id or set(wire) != {"index_id", "tags"}:
                case_reasons.append(f"{case_id}: 索引路由或过滤结构不符")
            request = {**request, "filters": wire.get("tags"), "index_id": wire.get("index_id")}
            response = {**response, "retrieval_id": context.get("retrieval_id"),
                        "corpus_revision": context.get("corpus_revision")}
        if request.get("filters") != want["filters"]:
            case_reasons.append(
                f"{case_id}: filters 与清单不一致（丢过滤即使恰好返回空集也无效）: "
                f"{request.get('filters')!r} != {want['filters']!r}")
        if request.get("index_id") != index_id:
            case_reasons.append(f"{case_id}: 未锁定显式路由（换库即整组无效）: {request.get('index_id')!r}")
        row_revision = response.get("corpus_revision")
        if not _require_non_empty_str(row_revision):
            case_reasons.append(f"{case_id}: 响应顶层版本缺失（空集同验版本）")
        elif row_revision != corpus_revision:
            case_reasons.append(f"{case_id}: 响应版本与隔离索引不一致（换库）: {row_revision!r}")
        if not _require_non_empty_str(response.get("retrieval_id")):
            case_reasons.append(f"{case_id}: 响应缺少 retrieval_id")
        results = response.get("results")
        if not isinstance(results, list):
            case_reasons.append(f"{case_id}: 响应 results 必须是列表")
            results = []
        if want["slice"] == EMPTY_SLICE and results:
            case_reasons.append(f"{case_id}: empty-result 用例原过滤预期为空，实际返回 {len(results)} 条")
        for row in results:
            try:
                identity = identity_from_result_row(row)
            except KBCaptureError as exc:
                case_reasons.append(f"{case_id}: {exc}")
                continue
            if identity not in inventory_identities:
                case_reasons.append(f"{case_id}: 未知片段（不在隔离索引清单中）: {identity.chunk_id}")
            if _require_non_empty_str(row_revision) and \
                    row.get("corpus_revision") is not None and \
                    row.get("corpus_revision") != row_revision:
                case_reasons.append(f"{case_id}: 结果行版本与顶层版本不一致: {identity.chunk_id}")
        reasons.extend(case_reasons)
        if not case_reasons:
            report["verified"] += 1

    report["group_valid"] = not reasons
    report["verdict"] = "pass" if report["group_valid"] else "fail"
    return report


# ---------------------------------------------------------------------------
# 全流程编排
# ---------------------------------------------------------------------------


def map_imported_chunks(manifest, corpus_obj, isolation):
    source_chunks = []
    for doc in corpus_obj["documents"]:
        for chunk in doc.get("chunks") or ():
            source_chunks.append({"document_id": doc.get("document_id"),
                                  "document_revision": doc.get("document_revision"),
                                  "chunk_id": chunk.get("chunk_id"), "text": chunk.get("text")})
    annotated = [(qrel["document_revision"], qrel["chunk_id"])
                 for case in manifest["cases"] for qrel in case.get("qrels") or []]
    return build_physical_mapping(source_chunks, isolation["inventory"], annotated)


async def run_kb_check(
    dataset_dir: str | Path,
    *,
    index_adapter: Any,
    query_page: Callable[..., Any],
    experiment_id: str,
    index_id: str,
    captures: Sequence[Mapping[str, Any]],
    readiness_budget_seconds: float = 30.0,
) -> dict[str, Any]:
    """KB 核对全流程：预检 → 隔离索引 → 映射 → 捕获校验 → 复算 → 账本比对
    → 切片质量断言。预检/隔离/映射任一阻断即整体验证为 blocked。"""
    manifest, corpus_bytes = load_dataset(dataset_dir)
    try:
        corpus_obj = json.loads(corpus_bytes)
    except ValueError as exc:
        return {"verdict": "blocked", "stage": "precheck",
                "reasons": [f"语料 JSON 解析失败: {exc}"],
                "stages": {"precheck": {"verdict": "blocked", "reasons": [str(exc)],
                                        "scoring_produced": False}}}
    precheck = precheck_dataset(manifest, lambda _path: corpus_bytes, corpus=corpus_obj)
    if precheck["verdict"] != "pass":
        return {"verdict": "blocked", "stage": "precheck", "reasons": precheck["reasons"],
                "stages": {"precheck": precheck}}

    isolation = await import_isolated_index(
        index_adapter, corpus_obj, index_id=index_id,
        readiness_budget_seconds=readiness_budget_seconds)
    if isolation["verdict"] != "pass":
        return {"verdict": "blocked", "stage": "isolation",
                "reasons": isolation["reasons"],
                "stages": {"precheck": precheck,
                           "isolation": {k: v for k, v in isolation.items() if k != "inventory"}}}

    mapping = map_imported_chunks(manifest, corpus_obj, isolation)
    if mapping["verdict"] != "pass":
        return {"verdict": "blocked", "stage": "mapping", "reasons": mapping["reasons"],
                "stages": {"precheck": precheck,
                           "isolation": {k: v for k, v in isolation.items() if k != "inventory"},
                           "mapping": {k: v for k, v in mapping.items() if k != "mapping"}}}
    derived = derive_versioned_manifest(manifest, mapping)

    inventory_identities = {
        ChunkIdentity(entry["corpus_revision"], entry["document_revision"], entry["chunk_id"])
        for entry in isolation["inventory"]
    }
    capture_report = verify_captured_requests(
        captures, manifest["cases"], index_id=index_id,
        corpus_revision=isolation["corpus_revision"],
        inventory_identities=inventory_identities)

    by_item = {c.get("item_id"): c for c in captures or [] if isinstance(c, Mapping)}
    # 复算与期望槽位使用派生 qrels（物理身份形式，I1 方案 a）：映射/派生的
    # 存在意义即处理物理身份与源版不同——目标执行与账本写入均以物理身份
    # 进行；源版 qrels 保留用于预检与映射核对。
    derived_cases_by_id = {c.get("case_id"): c for c in derived.get("cases") or []}
    recomputed: dict[str, dict[str, Any]] = {}
    for case in manifest["cases"]:
        case_id = case["case_id"]
        capture = by_item.get(case_id)
        if capture is None:
            recomputed[case_id] = {"status": "missing", "value": None,
                                   "reason": "缺少捕获，无法复算"}
            continue
        qrels_for = (derived_cases_by_id.get(case_id) or {}).get("qrels") or case.get("qrels") or []
        try:
            recomputed[case_id] = recompute_recall_at_5(
                (capture.get("response") or {}).get("results") or [],
                qrels_for,
                no_answer_declared=bool(case.get("no_answer")),
            )
        except KBCheckerError as exc:  # 含 KBCaptureError：结构化失败，不 traceback
            recomputed[case_id] = {"status": "capture_error", "value": None, "reason": str(exc)}

    expected_slots = expected_slots_from_recomputed(recomputed, manifest["cases"])
    try:
        rows = await read_ledger_results(query_page, experiment_id=experiment_id)
    except KBLedgerError as exc:
        ledger = {"verdict": "fail", "compared": 0, "mismatches": [], "conflicts": [],
                  "missing_slots": [], "invalid_values": [], "unexpected_rows": [],
                  "reasons": [f"账本读取失败: {exc}"]}
    else:
        ledger = compare_ledger_rows(rows, expected_slots)

    quality = assert_slice_quality(recomputed, manifest["cases"])
    passed = (capture_report["verdict"] == "pass" and ledger["verdict"] == "pass"
              and quality["verdict"] == "pass")
    reasons = list(capture_report["reasons"]) + list(ledger["reasons"]) + list(quality["reasons"])
    return {
        "verdict": "pass" if passed else "fail",
        "stage": None,
        "reasons": reasons,
        "stages": {
            "precheck": precheck,
            "isolation": {k: v for k, v in isolation.items() if k != "inventory"},
            "mapping": {k: v for k, v in mapping.items() if k != "mapping"},
            "derived_dataset_hash": derived["dataset_hash"],
            "derived_corpus_revision": derived["corpus_revision"],
            "captures": capture_report,
            "recomputed": recomputed,
            "ledger": ledger,
            "quality": quality,
        },
    }


# ---------------------------------------------------------------------------
# CLI（薄封装，宿主执行）
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：precheck 子命令执行数据集预检。

    退出码：0=预检通过；2=预检阻断；4=用法/读取错误（与 e2e_isolation
    USAGE_EXIT 对齐）。
    """
    import argparse

    parser = argparse.ArgumentParser(
        prog="evaluation_kb_checker", description="KB 核对器：数据集预检（宿主执行）")
    sub = parser.add_subparsers(dest="command", required=True)
    p_pre = sub.add_parser("precheck", help="数据集预检（dataset_hash/fixture_sha256/qrels 可解析）")
    p_pre.add_argument("--dataset-dir", required=True, help="数据集目录（含 manifest.json 与 fixture）")
    args = parser.parse_args(argv)

    try:
        manifest, corpus_bytes = load_dataset(args.dataset_dir)
        report = precheck_dataset(manifest, lambda _path: corpus_bytes)
    except KBCheckerError as exc:
        sys.stderr.write("evaluation_kb_checker: %s\n" % exc)
        return 4  # 用法/读取错误
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if report.get("verdict") == "pass" else 2  # 2=预检阻断


if __name__ == "__main__":
    sys.exit(main())
