"""KB 核对器（plan-261222 T7）宿主单测。

覆盖：数据集预检（dataset_hash / fixture_sha256 / qrels 身份可解析）、错版
夹具在计分前阻断、独立 Recall@5 复算（本地身份结构，不 import 生产计分
函数）、数值域校验（拒绝布尔/字符串/缺值转零）、账本 typed_value_json 逐
例比对与 query_results_page 分页读取、全空受控响应质量断言抓取全零、切片
验收（13 例数值 / ≥10 命中 / 空切片为 0 / no-answer 仅接受 skipped/
no_answer）、物理映射可逆一一映射与派生 manifest/qrels、隔离索引导入（注
入适配器：就绪轮询、版本与片段清单、显式路由，禁止默认库回退）与请求捕获
校验（丢过滤但恰为空 / 换库 / 未知片段 / 版本缺失均使整组统计无效）。

Docker 内真实索引验证归 plan T8 / Phase 5；本文件全部使用注入假适配器，
不做真实网络调用。
"""
import copy
import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "evaluation_kb_checker", Path(__file__).with_name("evaluation_kb_checker.py")
)
checker = importlib.util.module_from_spec(_spec)
sys.modules["evaluation_kb_checker"] = checker  # dataclass 解析需要模块已注册
_spec.loader.exec_module(checker)

REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_DATASET_DIR = REPO_ROOT / "evaluations" / "datasets" / "kb-smoke-v1"
INDEX_ID = "kb-e2e-t7"


# ---------------------------------------------------------------------------
# 夹具辅助
# ---------------------------------------------------------------------------


def _canon(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _rehash(manifest):
    """重算 dataset_hash（去 dataset_hash 键后 canonical SHA-256）。"""
    return hashlib.sha256(
        _canon({k: v for k, v in manifest.items() if k != "dataset_hash"}).encode("utf-8")
    ).hexdigest()


def _load_real():
    manifest = json.loads((REAL_DATASET_DIR / "manifest.json").read_text(encoding="utf-8"))
    corpus_bytes = (REAL_DATASET_DIR / "fixtures" / "test-corpus.json").read_bytes()
    return manifest, corpus_bytes


def _write_dataset(tmp_path, manifest, corpus_bytes):
    d = tmp_path / "kb-smoke-v1"
    (d / "fixtures").mkdir(parents=True)
    (d / "manifest.json").write_bytes(_canon(manifest).encode("utf-8"))
    (d / "fixtures" / "test-corpus.json").write_bytes(corpus_bytes)
    return d


def _relevant(corpus_obj, case):
    return [(q["document_revision"], q["chunk_id"]) for q in case["qrels"] if q["grade"] >= 1]


def _build_captures(manifest, corpus_obj, index_id=INDEX_ID, physical_revision=None, chunk_prefix=""):
    """按清单逐例构造捕获：非 no-answer/empty 用例返回全部相关片段（命中），
    no-answer 与 empty-result 用例返回空集（同验版本）。physical_revision/
    chunk_prefix 用于构造物理身份形式（映射/派生全链路场景）。"""
    captures = []
    for case in manifest["cases"]:
        turn = case["input"]["turns"][0]
        revision = physical_revision or case["corpus_revision"]
        if case.get("no_answer") or case["slice"] == "empty-result":
            picked = []
        else:
            picked = _relevant(corpus_obj, case)
        captures.append({
            "item_id": case["case_id"],
            "request": {
                "query": turn["query"],
                "top_k": turn["top_k"],
                "filters": dict(turn["filters"]),
                "index_id": index_id,
            },
            "response": {
                "corpus_revision": revision,
                "retrieval_id": "ret-%s" % case["case_id"],
                "results": [
                    {"corpus_revision": revision,
                     "document_revision": drev, "chunk_id": chunk_prefix + cid}
                    for drev, cid in picked
                ],
            },
        })
    return captures


def _recompute_all(manifest, captures):
    by_item = {c["item_id"]: c for c in captures}
    out = {}
    for case in manifest["cases"]:
        cap = by_item[case["case_id"]]
        out[case["case_id"]] = checker.recompute_recall_at_5(
            cap["response"]["results"], case["qrels"],
            no_answer_declared=bool(case.get("no_answer")),
        )
    return out


def _fake_ledger(recomputed, manifest):
    """注入假账本：按 (experiment_id, cursor) 分两页返回 recall 结果行。"""
    noanswer = {c["case_id"] for c in manifest["cases"] if c.get("no_answer")}
    rows = []
    for cid in (c["case_id"] for c in manifest["cases"]):
        rec = recomputed[cid]
        if cid in noanswer:
            rows.append({"case_id": cid, "replicate": 0, "metric_name": "kb.recall_at_5",
                         "metric_version": "v1", "status": "skipped",
                         "skip_reason": "no_answer", "typed_value_json": None})
        else:
            rows.append({"case_id": cid, "replicate": 0, "metric_name": "kb.recall_at_5",
                         "metric_version": "v1", "status": "value",
                         "skip_reason": None, "typed_value_json": json.dumps(rec["value"])})

    async def query_page(**kwargs):
        if kwargs.get("experiment_id") != "exp-t7":
            raise AssertionError("experiment_id 必须显式路由: %r" % kwargs)
        cursor = kwargs.get("cursor")
        if cursor is None:
            return rows[:10], "page-2"
        if cursor == "page-2":
            return rows[10:], None
        raise AssertionError("未知游标: %r" % cursor)

    return query_page


class FakeIndexAdapter:
    """注入假隔离索引适配器（容器内 T8 换 KB 客户端真实端口实现）。"""

    def __init__(self, corpus_obj, *, ready=True, index_version="idx-v1",
                 routed=None, inventory=None, physical_revision=None,
                 prefix_ids=False, import_error=None):
        self._corpus = corpus_obj
        self._ready = ready
        self._version = index_version
        self._routed = routed
        self._physical_revision = physical_revision
        self._prefix_ids = prefix_ids
        self._inventory = inventory
        self.import_error = import_error
        self.import_calls = []
        self.ready_calls = []

    def _default_inventory(self):
        rev = self._physical_revision or self._corpus["corpus_revision"]
        entries = []
        for doc in self._corpus["documents"]:
            for chunk in doc["chunks"]:
                cid = ("phys-" + chunk["chunk_id"]) if self._prefix_ids else chunk["chunk_id"]
                entries.append({
                    "corpus_revision": rev,
                    "document_revision": doc["document_revision"],
                    "chunk_id": cid,
                    "text": chunk["text"],
                })
        return entries

    async def import_index(self, corpus_payload, index_id):
        self.import_calls.append((corpus_payload, index_id))
        if self.import_error is not None:
            raise self.import_error
        inventory = self._inventory if self._inventory is not None else self._default_inventory()
        return {
            "index_version": self._version,
            "routed_index_id": self._routed if self._routed is not None else index_id,
            "inventory": inventory,
        }

    async def wait_ready(self, index_id, timeout_seconds):
        self.ready_calls.append((index_id, timeout_seconds))
        return self._ready


# ---------------------------------------------------------------------------
# (a) 数据集预检
# ---------------------------------------------------------------------------


def test_precheck_real_dataset_passes():
    manifest, corpus_bytes = _load_real()
    report = checker.precheck_dataset(manifest, lambda _path: corpus_bytes)
    assert report["verdict"] == "pass", report["reasons"]
    assert report["dataset_id"] == "kb-smoke-v1"
    assert report["case_count"] == 20
    assert report["corpus_revision"] == "kb-smoke-corpus-r1"
    assert report["scoring_produced"] is False


def test_precheck_dataset_hash_mismatch_blocked():
    manifest, corpus_bytes = _load_real()
    manifest["cases"][0]["input"]["turns"][0]["query"] = "被篡改的查询"
    report = checker.precheck_dataset(manifest, lambda _path: corpus_bytes)
    assert report["verdict"] == "blocked"
    assert report["scoring_produced"] is False
    assert any("dataset_hash" in r for r in report["reasons"])


def test_precheck_fixture_sha256_mismatch_blocked(tmp_path):
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    corpus_obj["documents"][0]["chunks"][0]["text"] = "被篡改的片段内容"
    tampered = json.dumps(corpus_obj, ensure_ascii=False, indent=2).encode("utf-8")
    # 只篡改语料字节，声明 fixture_sha256/dataset_hash 保持原值 → 摘要不匹配
    report = checker.precheck_dataset(manifest, lambda _path: tampered)
    assert report["verdict"] == "blocked"
    assert any("fixture_sha256" in r for r in report["reasons"])


def test_precheck_unresolvable_qrel_chunk_blocked():
    manifest, corpus_bytes = _load_real()
    manifest["cases"][0]["qrels"][0]["chunk_id"] = "smoke-doc-notes-c99"
    manifest["dataset_hash"] = _rehash(manifest)
    report = checker.precheck_dataset(manifest, lambda _path: corpus_bytes)
    assert report["verdict"] == "blocked"
    assert any("smoke-doc-notes-c99" in r for r in report["reasons"])


def test_precheck_invalid_grade_blocked():
    manifest, corpus_bytes = _load_real()
    manifest["cases"][0]["qrels"][0]["grade"] = 3
    manifest["dataset_hash"] = _rehash(manifest)
    report = checker.precheck_dataset(manifest, lambda _path: corpus_bytes)
    assert report["verdict"] == "blocked"
    assert any("grade" in r for r in report["reasons"])


def test_precheck_noanswer_applicability_mismatch_blocked():
    manifest, corpus_bytes = _load_real()
    for case in manifest["cases"]:
        if case.get("no_answer"):
            case["metric_applicability"]["kb.recall_at_5"] = True
            break
    manifest["dataset_hash"] = _rehash(manifest)
    report = checker.precheck_dataset(manifest, lambda _path: corpus_bytes)
    assert report["verdict"] == "blocked"
    assert any("no_answer" in r or "applicability" in r for r in report["reasons"])


# ---------------------------------------------------------------------------
# (b) 错版夹具：计分前阻断
# ---------------------------------------------------------------------------


def test_precheck_corpus_revision_mismatch_blocks_before_scoring(tmp_path):
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    corpus_obj["corpus_revision"] = "kb-smoke-corpus-r2"
    tampered = json.dumps(corpus_obj, ensure_ascii=False, indent=2).encode("utf-8")
    sha = hashlib.sha256(tampered).hexdigest()
    for case in manifest["cases"]:
        case["fixture_sha256"] = sha
    manifest["dataset_hash"] = _rehash(manifest)
    report = checker.precheck_dataset(manifest, lambda _path: tampered)
    assert report["verdict"] == "blocked"
    assert report["scoring_produced"] is False
    assert any("corpus_revision" in r for r in report["reasons"])
    assert "kb-smoke-corpus-r2" in " ".join(report["reasons"])


# ---------------------------------------------------------------------------
# (c) 独立 Recall@5 复算
# ---------------------------------------------------------------------------


def test_recompute_recall_dedup_top5():
    qrels = [
        {"corpus_revision": "r", "document_revision": "d1", "chunk_id": "a", "grade": 2},
        {"corpus_revision": "r", "document_revision": "d1", "chunk_id": "b", "grade": 1},
    ]

    def rows(ids):
        return [{"corpus_revision": "r", "document_revision": "d1", "chunk_id": i} for i in ids]

    # 去重保留首次出现，取前五：a, x, y, b, z → 命中 a/b → 2/2
    rec = checker.recompute_recall_at_5(rows(["a", "a", "x", "y", "b", "z"]), qrels)
    assert rec["status"] == "value" and rec["value"] == 1.0
    assert rec["hits"] == 2 and rec["relevant_total"] == 2
    # 第 6 位的相关片段被截断：a, x, y, z, w（b 在第 6 位）→ 1/2
    rec = checker.recompute_recall_at_5(rows(["a", "x", "y", "z", "w", "b"]), qrels)
    assert rec["value"] == 0.5
    # 全不命中 → 0（有效值，不是 skipped）
    rec = checker.recompute_recall_at_5(rows(["x", "y", "z", "w", "v"]), qrels)
    assert rec["value"] == 0.0 and rec["status"] == "value"


def test_recompute_zero_denominator_no_answer_declared_skips():
    qrels = [{"corpus_revision": "r", "document_revision": "d1", "chunk_id": "a", "grade": 0}]
    rec = checker.recompute_recall_at_5(
        [{"corpus_revision": "r", "document_revision": "d1", "chunk_id": "a"}],
        qrels, no_answer_declared=True)
    assert rec["status"] == "skipped"
    assert rec["skip_reason"] == "no_answer"
    assert rec["value"] is None


def test_recompute_zero_denominator_without_declaration_fixture_error():
    qrels = [{"corpus_revision": "r", "document_revision": "d1", "chunk_id": "a", "grade": 0}]
    rec = checker.recompute_recall_at_5([], qrels)
    assert rec["status"] == "fixture_error"
    assert rec["value"] is None
    assert "零分母" in rec["reason"]


def test_recompute_missing_version_in_row_contract_error():
    qrels = [{"corpus_revision": "r", "document_revision": "d1", "chunk_id": "a", "grade": 1}]
    with pytest.raises(checker.KBCaptureError):
        checker.recompute_recall_at_5(
            [{"document_revision": "d1", "chunk_id": "a"}], qrels)


def test_value_domain_validation():
    for bad in (True, False, "0.5", None, float("nan"), float("inf"), 1.5, -0.1):
        with pytest.raises(ValueError):
            checker.validate_metric_value(bad)
    for good, expected in ((0, 0.0), (1, 1.0), (0.5, 0.5)):
        assert checker.validate_metric_value(good) == expected


def test_parse_typed_value_json_rejects_bool_string_missing():
    assert checker.parse_typed_value_json("0.5") == 0.5
    assert checker.parse_typed_value_json("0") == 0.0
    for bad in ("true", '"0.5"', "null", "[0.5]", None, ""):
        with pytest.raises(ValueError):
            checker.parse_typed_value_json(bad)


def test_read_ledger_pagination_and_duplicate_cursor():
    captured = []

    rows = [{"case_id": "c1", "replicate": 0, "metric_name": "kb.recall_at_5",
             "metric_version": "v1", "status": "value", "typed_value_json": "0.5"}]

    def two_pages():
        async def query_page(**kw):
            captured.append(kw)
            assert kw.get("experiment_id") == "exp-x"
            if kw.get("cursor") is None:
                return rows, "p2"
            if kw.get("cursor") == "p2":
                return rows, None
            raise AssertionError("unexpected cursor %r" % kw.get("cursor"))
        return query_page

    import asyncio
    out = asyncio.run(checker.read_ledger_results(two_pages(), experiment_id="exp-x"))
    assert len(out) == 2
    assert captured[0].get("cursor") is None
    assert captured[1].get("cursor") == "p2"

    # 重复游标 → 账本错误（不无限循环）
    def loop_pages():
        async def query_page(**kw):
            return rows, "p2"
        return query_page
    with pytest.raises(checker.KBLedgerError):
        asyncio.run(checker.read_ledger_results(loop_pages(), experiment_id="exp-x"))


def test_compare_ledger_rows_tolerance_and_mismatch():
    manifest, corpus_bytes = _load_real()
    captures = _build_captures(manifest, json.loads(corpus_bytes))
    recomputed = _recompute_all(manifest, captures)
    expected = checker.expected_slots_from_recomputed(recomputed, manifest["cases"])

    good_rows = []
    for cid, rec in recomputed.items():
        good_rows.append({"case_id": cid, "replicate": 0, "metric_name": "kb.recall_at_5",
                          "metric_version": "v1",
                          "status": "skipped" if rec["status"] == "skipped" else "value",
                          "skip_reason": "no_answer" if rec["status"] == "skipped" else None,
                          "typed_value_json": None if rec["status"] == "skipped" else json.dumps(rec["value"])})
    report = checker.compare_ledger_rows(good_rows, expected)
    assert report["verdict"] == "pass", report["reasons"]
    assert report["compared"] == 17

    # 误差 ≤1e-9 接受（向下漂移，保持 [0,1] 值域）
    drifted = copy.deepcopy(good_rows)
    for row in drifted:
        if row["status"] == "value":
            row["typed_value_json"] = json.dumps(json.loads(row["typed_value_json"]) - 5e-10)
            break
    report = checker.compare_ledger_rows(drifted, expected)
    assert report["verdict"] == "pass", report["reasons"]

    # 超差判失败（向下漂移 1e-6，仍在值域内但超差）
    drifted = copy.deepcopy(good_rows)
    for row in drifted:
        if row["status"] == "value" and json.loads(row["typed_value_json"]) != 0.0:
            row["typed_value_json"] = json.dumps(json.loads(row["typed_value_json"]) - 1e-6)
            break
    report = checker.compare_ledger_rows(drifted, expected)
    assert report["verdict"] == "fail"
    assert report["mismatches"]


def test_compare_ledger_missing_slot_and_conflict_fail():
    expected = {("c1", 0): {"value": 0.5, "no_answer": False}}

    def row(cid, value_json, extra=None):
        base = {"case_id": cid, "replicate": 0, "metric_name": "kb.recall_at_5",
                "metric_version": "v1", "status": "value", "skip_reason": None,
                "typed_value_json": value_json}
        if extra:
            base.update(extra)
        return base

    # 缺槽位（期望 c1 有行但账本缺失，且 c2 为预期外行）→ 失败
    report = checker.compare_ledger_rows([row("c2", "0.5")], expected)
    assert report["verdict"] == "fail" and report["missing_slots"]
    assert report["unexpected_rows"]

    # 同键异载荷冲突 → 失败
    report = checker.compare_ledger_rows(
        [row("c1", "0.5"), row("c1", "0.9")], expected)
    assert report["verdict"] == "fail" and report["conflicts"]

    # 同键同载荷幂等只计一次
    report = checker.compare_ledger_rows([row("c1", "0.5"), row("c1", "0.5")], expected)
    assert report["verdict"] == "pass" and report["compared"] == 1

    # 指标版本缺失 → 无效值
    report = checker.compare_ledger_rows(
        [row("c1", "0.5", {"metric_version": ""})], expected)
    assert report["verdict"] == "fail" and report["invalid_values"]

    # 缺值转零（typed_value_json 缺失）→ 失败
    report = checker.compare_ledger_rows(
        [row("c1", None)], expected)
    assert report["verdict"] == "fail"


def test_compare_ledger_no_answer_row_rules():
    expected = {
        ("c-na", 0): {"value": None, "no_answer": True},
        ("c-scored", 0): {"value": 0.5, "no_answer": False},
    }

    def row(cid, status, skip_reason, value_json):
        return {"case_id": cid, "replicate": 0, "metric_name": "kb.recall_at_5",
                "metric_version": "v1", "status": status,
                "skip_reason": skip_reason, "typed_value_json": value_json}

    # no-answer 仅接受 skipped/no_answer；scored 必须有值
    ok = [row("c-na", "skipped", "no_answer", None),
          row("c-scored", "value", None, "0.5")]
    report = checker.compare_ledger_rows(ok, expected)
    assert report["verdict"] == "pass", report["reasons"]

    # no-answer 产生数值行 → 失败
    bad = [row("c-na", "value", None, "1.0"),
           row("c-scored", "value", None, "0.5")]
    report = checker.compare_ledger_rows(bad, expected)
    assert report["verdict"] == "fail"

    # scored 用例被跳过 → 失败
    bad = [row("c-na", "skipped", "no_answer", None),
           row("c-scored", "skipped", "no_answer", None)]
    report = checker.compare_ledger_rows(bad, expected)
    assert report["verdict"] == "fail"


# ---------------------------------------------------------------------------
# (d) 质量断言：全空受控响应抓取全零
# ---------------------------------------------------------------------------


def _recomputed_hand(manifest, value_plan):
    out = {}
    for case in manifest["cases"]:
        cid = case["case_id"]
        if case.get("no_answer"):
            out[cid] = {"status": "skipped", "skip_reason": "no_answer", "value": None}
        elif case["slice"] == "empty-result":
            out[cid] = {"status": "value", "value": 0.0}
        else:
            v = value_plan.get(cid, 1.0)
            out[cid] = {"status": "value", "value": v}
    return out


def test_quality_all_zero_controlled_response_fails():
    manifest, _ = _load_real()
    recomputed = _recomputed_hand(manifest, {c["case_id"]: 0.0 for c in manifest["cases"]
                                             if not c.get("no_answer") and c["slice"] != "empty-result"})
    report = checker.assert_slice_quality(recomputed, manifest["cases"])
    assert report["verdict"] == "fail"
    assert report["hits"] == 0
    assert any("10" in r for r in report["reasons"])


def test_quality_pass_with_expected_counts():
    manifest, _ = _load_real()
    # 零值例按 case_id 显式指定（normal 切片内），消除清单顺序隐式依赖
    zero_ids = ("kb-smoke-normal-01", "kb-smoke-normal-07")
    plan = {c["case_id"]: (0.0 if c["case_id"] in zero_ids else 1.0)
            for c in manifest["cases"]
            if not c.get("no_answer") and c["slice"] != "empty-result"}
    recomputed = _recomputed_hand(manifest, plan)
    report = checker.assert_slice_quality(recomputed, manifest["cases"])
    assert report["verdict"] == "pass", report["reasons"]
    assert report["scored_case_count"] == 13
    assert report["hits"] == 11
    scored_values = [recomputed[c["case_id"]]["value"] for c in manifest["cases"]
                     if not c.get("no_answer") and c["slice"] != "empty-result"]
    expected_macro_scored = sum(scored_values) / 13
    assert abs(report["macro_scored"] - expected_macro_scored) < 1e-12
    assert abs(report["macro_with_empty"] - (sum(scored_values) / 17)) < 1e-12


def test_quality_partial_slice_without_hit_fails():
    manifest, _ = _load_real()
    plan = {}
    for case in manifest["cases"]:
        if not case.get("no_answer") and case["slice"] != "empty-result":
            plan[case["case_id"]] = 0.0 if case["slice"] == "partial-relevance" else 1.0
    recomputed = _recomputed_hand(manifest, plan)
    report = checker.assert_slice_quality(recomputed, manifest["cases"])
    assert report["verdict"] == "fail"
    assert any("partial-relevance" in r for r in report["reasons"])


def test_quality_empty_result_nonzero_fails():
    manifest, _ = _load_real()
    recomputed = _recomputed_hand(manifest, {})
    empty_id = next(c["case_id"] for c in manifest["cases"] if c["slice"] == "empty-result")
    recomputed[empty_id] = {"status": "value", "value": 0.5}
    report = checker.assert_slice_quality(recomputed, manifest["cases"])
    assert report["verdict"] == "fail"
    assert any(empty_id in r for r in report["reasons"])


def test_quality_missing_valid_value_fails():
    manifest, _ = _load_real()
    recomputed = _recomputed_hand(manifest, {})
    scored_id = next(c["case_id"] for c in manifest["cases"]
                     if not c.get("no_answer") and c["slice"] != "empty-result")
    recomputed[scored_id] = {"status": "skipped", "skip_reason": "evidence_missing", "value": None}
    report = checker.assert_slice_quality(recomputed, manifest["cases"])
    assert report["verdict"] == "fail"
    assert any(scored_id in r for r in report["reasons"])


# ---------------------------------------------------------------------------
# (e) 物理映射：可逆一一映射与派生 manifest/qrels
# ---------------------------------------------------------------------------


def _source_chunks(corpus_obj):
    out = []
    for doc in corpus_obj["documents"]:
        for chunk in doc["chunks"]:
            out.append({"document_id": doc["document_id"],
                        "document_revision": doc["document_revision"],
                        "chunk_id": chunk["chunk_id"], "text": chunk["text"]})
    return out


def test_mapping_roundtrip_and_derived_manifest():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    sources = _source_chunks(corpus_obj)
    physical = [{"corpus_revision": "kb-smoke-corpus-r1-phys",
                 "document_revision": s["document_revision"],
                 "chunk_id": "phys-" + s["chunk_id"], "text": s["text"]}
                for s in sources]
    annotated = [(q["document_revision"], q["chunk_id"])
                 for case in manifest["cases"] for q in case["qrels"]]
    report = checker.build_physical_mapping(sources, physical, annotated)
    assert report["verdict"] == "pass", report["reasons"]
    assert len(report["mapping"]) == len(sources)
    # 可逆：物理目标无重复
    targets = [tuple(sorted(m["physical"].items())) for m in report["mapping"]]
    assert len(targets) == len(set(targets))
    assert report["mapping_digest"]
    assert report["derived_corpus_revision"] == "kb-smoke-corpus-r1-phys"

    source_snapshot = copy.deepcopy(manifest)
    derived = checker.derive_versioned_manifest(manifest, report)
    assert manifest == source_snapshot  # 派生不篡改源 manifest（源版保留）
    assert derived["dataset_hash"] != manifest["dataset_hash"]
    assert derived["dataset_hash"] == checker.compute_dataset_hash(derived)
    assert derived["mapping_digest"] == report["mapping_digest"]
    assert derived["cases"][0]["corpus_revision"] == "kb-smoke-corpus-r1-phys"
    derived_first = derived["cases"][0]["qrels"][0]
    assert derived_first["chunk_id"] == "phys-" + manifest["cases"][0]["qrels"][0]["chunk_id"]
    assert derived_first["grade"] == manifest["cases"][0]["qrels"][0]["grade"]


def test_mapping_ambiguity_blocked():
    sources = [
        {"document_id": "d1", "document_revision": "r1", "chunk_id": "a", "text": "同文"},
        {"document_id": "d1", "document_revision": "r1", "chunk_id": "b", "text": "同文"},
    ]
    physical = [
        {"corpus_revision": "rp", "document_revision": "r1", "chunk_id": "p1", "text": "同文"},
        {"corpus_revision": "rp", "document_revision": "r1", "chunk_id": "p2", "text": "同文"},
    ]
    report = checker.build_physical_mapping(sources, physical, [("r1", "a")])
    assert report["verdict"] == "blocked"
    assert any("歧义" in r for r in report["reasons"])


def test_mapping_missing_annotated_coverage_blocked():
    sources = [{"document_id": "d1", "document_revision": "r1",
                "chunk_id": "a", "text": "内容甲"}]
    physical = [{"corpus_revision": "rp", "document_revision": "r1",
                 "chunk_id": "p1", "text": "内容甲"}]
    report = checker.build_physical_mapping(sources, physical, [("r1", "a"), ("r1", "missing")])
    assert report["verdict"] == "blocked"
    assert any("missing" in r for r in report["reasons"])


# ---------------------------------------------------------------------------
# 隔离索引导入（注入适配器）
# ---------------------------------------------------------------------------


def test_import_isolated_index_passes():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    adapter = FakeIndexAdapter(corpus_obj)
    import asyncio
    report = asyncio.run(checker.import_isolated_index(
        adapter, corpus_obj, index_id=INDEX_ID))
    assert report["verdict"] == "pass", report["reasons"]
    assert report["index_id"] == INDEX_ID
    assert report["index_version"] == "idx-v1"
    assert report["inventory_count"] == 30
    assert report["corpus_revision"] == "kb-smoke-corpus-r1"
    assert len(adapter.import_calls) == 1
    # 显式路由：查询必须绑定该索引
    assert adapter.import_calls[0][1] == INDEX_ID


def test_import_index_missing_version_blocked():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    adapter = FakeIndexAdapter(corpus_obj, index_version="")
    import asyncio
    report = asyncio.run(checker.import_isolated_index(
        adapter, corpus_obj, index_id=INDEX_ID))
    assert report["verdict"] == "blocked"
    assert any("版本" in r for r in report["reasons"])


def test_import_index_default_fallback_blocked():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    adapter = FakeIndexAdapter(corpus_obj, routed="default-kb")
    import asyncio
    report = asyncio.run(checker.import_isolated_index(
        adapter, corpus_obj, index_id=INDEX_ID))
    assert report["verdict"] == "blocked"
    assert any("回退" in r or "隔离" in r for r in report["reasons"])


def test_import_index_not_ready_blocked():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    adapter = FakeIndexAdapter(corpus_obj, ready=False)
    import asyncio
    report = asyncio.run(checker.import_isolated_index(
        adapter, corpus_obj, index_id=INDEX_ID, readiness_budget_seconds=0.05))
    assert report["verdict"] == "blocked"
    assert any("就绪" in r for r in report["reasons"])


def test_import_index_inventory_gap_blocked():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    adapter = FakeIndexAdapter(corpus_obj)
    # 从默认清单中抽走一个片段 → 清单缺口
    adapter._inventory = adapter._default_inventory()[:-1]
    import asyncio
    report = asyncio.run(checker.import_isolated_index(
        adapter, corpus_obj, index_id=INDEX_ID))
    assert report["verdict"] == "blocked"
    assert any("清单" in r or "片段" in r for r in report["reasons"])


# ---------------------------------------------------------------------------
# 请求捕获校验
# ---------------------------------------------------------------------------


def _verify_args(manifest, corpus_obj):
    return {
        "index_id": INDEX_ID,
        "corpus_revision": corpus_obj["corpus_revision"],
        "inventory_identities": set(
            checker.ChunkIdentity(corpus_obj["corpus_revision"], doc["document_revision"], c["chunk_id"])
            for doc in corpus_obj["documents"] for c in doc["chunks"]
        ),
    }


def test_verify_captures_valid_group():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    captures = _build_captures(manifest, corpus_obj)
    report = checker.verify_captured_requests(captures, manifest["cases"], **_verify_args(manifest, corpus_obj))
    assert report["verdict"] == "pass", report["reasons"]
    assert report["group_valid"] is True
    assert report["verified"] == 20


def test_verify_captures_missing_version_invalidates_group():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    captures = _build_captures(manifest, corpus_obj)
    captures[0]["response"]["corpus_revision"] = None
    report = checker.verify_captured_requests(captures, manifest["cases"], **_verify_args(manifest, corpus_obj))
    assert report["verdict"] == "fail"
    assert report["group_valid"] is False
    assert any("版本" in r for r in report["reasons"])


def test_verify_captures_unknown_chunk_invalidates_group():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    captures = _build_captures(manifest, corpus_obj)
    captures[0]["response"]["results"].append(
        {"corpus_revision": corpus_obj["corpus_revision"],
         "document_revision": "r1", "chunk_id": "unknown-chunk-x"})
    report = checker.verify_captured_requests(captures, manifest["cases"], **_verify_args(manifest, corpus_obj))
    assert report["verdict"] == "fail"
    assert report["group_valid"] is False
    assert any("unknown-chunk-x" in r for r in report["reasons"])


def test_verify_captures_dropped_filter_with_empty_results_invalidates_group():
    """AC04 注入负例：请求过滤条件丢失但碰巧返回空集 → 整组无效。"""
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    captures = _build_captures(manifest, corpus_obj)
    empty_case = next(c for c in manifest["cases"] if c["slice"] == "empty-result")
    cap = next(c for c in captures if c["item_id"] == empty_case["case_id"])
    assert cap["response"]["results"] == []
    cap["request"]["filters"] = {}  # 丢过滤，响应恰好为空
    report = checker.verify_captured_requests(captures, manifest["cases"], **_verify_args(manifest, corpus_obj))
    assert report["verdict"] == "fail"
    assert report["group_valid"] is False
    assert any(cap["item_id"] in r for r in report["reasons"])


def test_verify_captures_topk_mismatch_invalidates_group():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    captures = _build_captures(manifest, corpus_obj)
    captures[0]["request"]["top_k"] = 3
    report = checker.verify_captured_requests(captures, manifest["cases"], **_verify_args(manifest, corpus_obj))
    assert report["verdict"] == "fail"
    assert any("top_k" in r for r in report["reasons"])


def test_verify_captures_missing_capture_invalidates_group():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    captures = _build_captures(manifest, corpus_obj)[:-1]
    report = checker.verify_captured_requests(captures, manifest["cases"], **_verify_args(manifest, corpus_obj))
    assert report["verdict"] == "fail"
    assert report["missing_cases"]


def test_verify_captures_nonempty_forbidden_for_empty_slice():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    captures = _build_captures(manifest, corpus_obj)
    empty_case = next(c for c in manifest["cases"] if c["slice"] == "empty-result")
    cap = next(c for c in captures if c["item_id"] == empty_case["case_id"])
    cap["response"]["results"].append(
        {"corpus_revision": corpus_obj["corpus_revision"],
         "document_revision": "r1", "chunk_id": "smoke-doc-notes-c01"})
    report = checker.verify_captured_requests(captures, manifest["cases"], **_verify_args(manifest, corpus_obj))
    assert report["verdict"] == "fail"


# ---------------------------------------------------------------------------
# 全流程编排与模块独立性
# ---------------------------------------------------------------------------


def test_run_kb_check_end_to_end_pass():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    adapter = FakeIndexAdapter(corpus_obj)
    captures = _build_captures(manifest, corpus_obj)
    recomputed = _recompute_all(manifest, captures)
    query_page = _fake_ledger(recomputed, manifest)
    import asyncio
    report = asyncio.run(checker.run_kb_check(
        REAL_DATASET_DIR, index_adapter=adapter, query_page=query_page,
        experiment_id="exp-t7", index_id=INDEX_ID, captures=captures))
    assert report["verdict"] == "pass", report
    quality = report["stages"]["quality"]
    assert quality["hits"] == 13
    assert quality["scored_case_count"] == 13
    assert abs(quality["macro_scored"] - 1.0) < 1e-12
    assert abs(quality["macro_with_empty"] - 13.0 / 17) < 1e-12
    assert report["stages"]["ledger"]["compared"] == 17


def test_run_kb_check_ledger_mismatch_fails():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    adapter = FakeIndexAdapter(corpus_obj)
    captures = _build_captures(manifest, corpus_obj)
    recomputed = _recompute_all(manifest, captures)
    # 篡改一个账本数值（向下漂移出复算值域容差）→ 比对失败
    scored_id = next(cid for cid, rec in recomputed.items() if rec["status"] == "value")
    recomputed[scored_id]["value"] = recomputed[scored_id]["value"] - 0.2
    query_page = _fake_ledger(recomputed, manifest)
    import asyncio
    report = asyncio.run(checker.run_kb_check(
        REAL_DATASET_DIR, index_adapter=adapter, query_page=query_page,
        experiment_id="exp-t7", index_id=INDEX_ID, captures=captures))
    assert report["verdict"] == "fail"
    assert report["stages"]["ledger"]["mismatches"]


def test_module_independent_of_production_scorer():
    src = Path(checker.__file__).read_text(encoding="utf-8")
    assert "metrics_deterministic" not in src
    assert "from app" not in src
    assert "import app" not in src


def test_cli_precheck_exit_codes(tmp_path):
    # 真实数据集 → 通过，退出 0
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("evaluation_kb_checker.py")),
         "precheck", "--dataset-dir", str(REAL_DATASET_DIR)],
        capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["verdict"] == "pass"

    # 篡改 dataset_hash → 阻断，退出 2
    manifest, corpus_bytes = _load_real()
    manifest["cases"][0]["qrels"][0]["chunk_id"] = "smoke-doc-notes-c99"
    d = _write_dataset(tmp_path, manifest, corpus_bytes)
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("evaluation_kb_checker.py")),
         "precheck", "--dataset-dir", str(d)],
        capture_output=True, text=True)
    assert proc.returncode == 2
    out = json.loads(proc.stdout)
    assert out["verdict"] == "blocked"


# ---------------------------------------------------------------------------
# 审阅修复（plan-261222 T7 质量审阅）：C1 / I1 / I2 / spec 遗留 / Minor
# ---------------------------------------------------------------------------


# C1：import_isolated_index 三条早退路径不得 traceback（阻断诊断可用）
def test_import_index_import_error_blocked():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    adapter = FakeIndexAdapter(corpus_obj, import_error=RuntimeError("导入网络失败"))
    import asyncio
    report = asyncio.run(checker.import_isolated_index(
        adapter, corpus_obj, index_id=INDEX_ID))
    assert report["verdict"] == "blocked"
    assert any("导入失败" in r for r in report["reasons"])


def test_import_index_bad_corpus_payload_blocked():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    adapter = FakeIndexAdapter(corpus_obj)
    import asyncio
    report = asyncio.run(checker.import_isolated_index(
        adapter, {"documents": []}, index_id=INDEX_ID))
    assert report["verdict"] == "blocked"
    assert report["reasons"]


def test_import_index_non_mapping_return_blocked():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)

    class ListAdapter(FakeIndexAdapter):
        async def import_index(self, corpus_payload, index_id):
            return ["not-a-mapping"]

    adapter = ListAdapter(corpus_obj)
    import asyncio
    report = asyncio.run(checker.import_isolated_index(
        adapter, corpus_obj, index_id=INDEX_ID))
    assert report["verdict"] == "blocked"
    assert any("对象" in r for r in report["reasons"])


# I1 方案 (a)：复算与期望槽位改用派生 qrels（物理身份形式）——
# 物理 corpus_revision 带后缀 + chunk_id 加前缀的正向全链路
def test_run_kb_check_physical_identity_end_to_end_pass():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    phys_rev = "kb-smoke-corpus-r1-phys"
    adapter = FakeIndexAdapter(corpus_obj, prefix_ids=True, physical_revision=phys_rev)
    captures = _build_captures(manifest, corpus_obj, index_id=INDEX_ID,
                               physical_revision=phys_rev, chunk_prefix="phys-")
    # 派生 qrels（与 run_kb_check 内部一致地构造）
    annotated = [(q["document_revision"], q["chunk_id"])
                 for case in manifest["cases"] for q in case["qrels"]]
    mapping = checker.build_physical_mapping(
        _source_chunks(corpus_obj), adapter._default_inventory(), annotated)
    assert mapping["verdict"] == "pass", mapping["reasons"]
    derived = checker.derive_versioned_manifest(manifest, mapping)
    derived_by_id = {c["case_id"]: c for c in derived["cases"]}
    recomputed = {}
    for case in manifest["cases"]:
        cap = next(c for c in captures if c["item_id"] == case["case_id"])
        recomputed[case["case_id"]] = checker.recompute_recall_at_5(
            cap["response"]["results"], derived_by_id[case["case_id"]]["qrels"],
            no_answer_declared=bool(case.get("no_answer")))
    query_page = _fake_ledger(recomputed, manifest)
    import asyncio
    report = asyncio.run(checker.run_kb_check(
        REAL_DATASET_DIR, index_adapter=adapter, query_page=query_page,
        experiment_id="exp-t7", index_id=INDEX_ID, captures=captures))
    assert report["verdict"] == "pass", report
    quality = report["stages"]["quality"]
    assert quality["hits"] == 13
    assert report["stages"]["ledger"]["compared"] == 17


# I2：precheck 与复算必填字段口径一致（qrel 三身份字段必须齐全非空）
def test_precheck_qrel_missing_identity_field_blocked():
    manifest, corpus_bytes = _load_real()
    del manifest["cases"][0]["qrels"][0]["corpus_revision"]
    manifest["dataset_hash"] = _rehash(manifest)
    report = checker.precheck_dataset(manifest, lambda _path: corpus_bytes)
    assert report["verdict"] == "blocked"
    assert any("corpus_revision" in r for r in report["reasons"])


# spec 遗留：捕获校验层"换库"直接负例
def test_verify_captures_swapped_index_request_tamper_invalidates_group():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    captures = _build_captures(manifest, corpus_obj)
    captures[0]["request"]["index_id"] = "kb-other-index"
    report = checker.verify_captured_requests(captures, manifest["cases"], **_verify_args(manifest, corpus_obj))
    assert report["verdict"] == "fail"
    assert report["group_valid"] is False
    assert any(captures[0]["item_id"] in r and ("路由" in r or "换库" in r) for r in report["reasons"])


def test_verify_captures_swapped_corpus_response_revision_invalidates_group():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    captures = _build_captures(manifest, corpus_obj)
    captures[0]["response"]["corpus_revision"] = "kb-smoke-corpus-r9"
    report = checker.verify_captured_requests(captures, manifest["cases"], **_verify_args(manifest, corpus_obj))
    assert report["verdict"] == "fail"
    assert report["group_valid"] is False
    assert any("换库" in r or "不一致" in r for r in report["reasons"])


# spec 遗留：容差边界值钉住（|diff| ≤1e-9 接受、略大于 1e-9 拒绝）
def test_compare_ledger_tolerance_boundary_pinned():
    # 0.25-1e-9 的 float 表示差 9.999999994736442e-10 ≤ 1e-9 → 接受（容差内最近表示）
    expected_low = {("c1", 0): {"value": 0.25, "no_answer": False}}
    report = checker.compare_ledger_rows(
        [{"case_id": "c1", "replicate": 0, "metric_name": "kb.recall_at_5",
          "metric_version": "v1", "status": "value", "skip_reason": None,
          "typed_value_json": json.dumps(0.25 - 1e-9)}], expected_low)
    assert report["verdict"] == "pass", report["reasons"]
    # 0.5-1e-9 的 float 表示差 1.0000000027e-9 > 1e-9 → 拒绝（刚超出边界）
    expected_high = {("c1", 0): {"value": 0.5, "no_answer": False}}
    report = checker.compare_ledger_rows(
        [{"case_id": "c1", "replicate": 0, "metric_name": "kb.recall_at_5",
          "metric_version": "v1", "status": "value", "skip_reason": None,
          "typed_value_json": json.dumps(0.5 - 1e-9)}], expected_high)
    assert report["verdict"] == "fail"
    assert report["mismatches"]


# M1：compare_ledger_rows 防非法类型（不静默丢弃不猜配）
def test_compare_ledger_rejects_malformed_rows():
    expected = {("c1", 0): {"value": 0.5, "no_answer": False}}

    def row(cid, replicate="present", value_json="0.5"):
        base = {"case_id": cid, "metric_name": "kb.recall_at_5",
                "metric_version": "v1", "status": "value", "skip_reason": None,
                "typed_value_json": value_json}
        if replicate != "present":
            base["replicate"] = replicate
        return base

    # 非 Mapping 行
    report = checker.compare_ledger_rows(["not-a-row", row("c1")], expected)
    assert report["verdict"] == "fail"
    assert report["invalid_values"]
    assert any("对象" in r for r in report["reasons"])

    # case_id 非字符串
    report = checker.compare_ledger_rows([row(123)], expected)
    assert report["verdict"] == "fail"
    assert report["invalid_values"]

    # replicate 缺失（不猜配为 0）
    report = checker.compare_ledger_rows([row("c1")], expected)
    assert report["verdict"] == "fail"
    assert report["invalid_values"]
    assert any("replicate" in r for r in report["reasons"])


# M2：隔离索引清单重复片段 → 追加阻断理由
def test_import_index_duplicate_inventory_entries_blocked():
    manifest, corpus_bytes = _load_real()
    corpus_obj = json.loads(corpus_bytes)
    adapter = FakeIndexAdapter(corpus_obj)
    inventory = adapter._default_inventory()
    inventory.append(copy.deepcopy(inventory[0]))
    adapter._inventory = inventory
    import asyncio
    report = asyncio.run(checker.import_isolated_index(
        adapter, corpus_obj, index_id=INDEX_ID))
    assert report["verdict"] == "blocked"
    assert any("重复" in r for r in report["reasons"])


# M3：退出码三档化（用法/读取错误 4，与 e2e_isolation USAGE_EXIT 对齐）
def test_cli_usage_read_error_exit_code():
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("evaluation_kb_checker.py")),
         "precheck", "--dataset-dir", "/nonexistent-dataset-dir-t7"],
        capture_output=True, text=True)
    assert proc.returncode == 4
    assert "evaluation_kb_checker" in proc.stderr
