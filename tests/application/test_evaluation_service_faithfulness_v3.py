"""app/application 忠实度 v3 预设（plan T7，RAG 范围校准）单元测试。

覆盖：
- v3 预设注册：FAITHFULNESS_SCOPE_RUBRIC 范围校准 rubric 冻结进
  judge_params，contexts_projection 指向新版投影
  （faithfulness-contexts.v3），material_hash=rubric+code 双键；
- v2 定义冻结不受影响：v1/v2 保持来源溯源原语义（旧投影版本与原
  rubric），已存在实验重放走 v2 原路径；
- 注册幂等与冲突豁免：faithfulness v1/v2 冲突豁免（自定义旧版保留，
  不派生新版），v3 预设按正本注册；
- v3 投影（evaluation_source_projection.project_contexts_v3）：检索投影
  仅供脱敏来源、可见条目、调用隔离 ID、边界和完整性标记；v2 投影输出
  保持不变；
- 采集侧：快照携带 v3 投影版本，登记记录标注正文截断。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace

import pytest

from app.domain.evaluation.models import material_digest
from app.domain.knowledge import (
    KnowledgeBaseType,
    KnowledgeSearchResult,
    KnowledgeSnippet,
)

from app.application.evaluation_capture import (
    MAX_RECORD_FIELD_CHARS,
    EvaluationCaptureService,
    EvaluationSamplingPolicy,
    retrieval_record_from_result,
)
from app.application.evaluation_service import (
    FAITHFULNESS_PROVENANCE_RUBRIC,
    FAITHFULNESS_SCOPE_RUBRIC,
    EvaluationService,
)
from app.application.evaluation_source_projection import (
    SOURCE_PROJECTION_VERSION,
    SOURCE_PROJECTION_VERSION_V3,
    project_contexts,
    project_contexts_v3,
)
from app.infrastructure.evaluation.store import SQLiteEvaluationStore


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    return SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))


def make_service(store):
    return EvaluationService(store, enabled=True)


async def _enable_usage(store, definition_id: str, version: str) -> None:
    usage = await store.get_definition_usage(definition_id, version)
    await store.upsert_definition_usage(
        definition_id,
        version,
        online_enabled=True,
        expected_revision=usage["revision"] if usage else 0,
        updated_by="test",
    )


def _faithfulness_versions() -> dict:
    return {
        d.version: d
        for d in EvaluationService.preset_definitions("judge-model-a")
        if d.definition_id == "agent.answer_faithfulness"
    }


class FakeEvidenceStore:
    def __init__(self):
        self.saved: list = []

    async def save_snapshot(self, target, snapshot):
        ref = f"snapshots/{len(self.saved):064x}.json"
        self.saved.append((target, snapshot, ref))
        return ref


class FakeEvaluationService:
    def __init__(self):
        self.definitions_by_kind: dict = {}

    async def definitions_for_target(self, target_kind):
        return self.definitions_by_kind.get(target_kind, ())

    async def submit_sample(self, request):  # pragma: no cover - 不触达
        raise AssertionError("本用例不应展开作业")


async def _wait_until(condition, timeout: float = 2.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.01)
    return False


# ---------------------------------------------------------------------------
# 预设注册：v3 冻结范围 rubric 与新版投影；v1/v2 冻结不受影响
# ---------------------------------------------------------------------------


def test_faithfulness_v3_preset_freezes_scope_rubric_and_new_projection():
    """v3 预设冻结 FAITHFULNESS_SCOPE_RUBRIC 与新版投影版本
    （faithfulness-contexts.v3），material_hash=rubric+code 双键；
    v1/v2 冻结不受影响：v1 无冻结 rubric，v2 保持来源溯源 rubric 与
    原投影版本（已存在实验重放走 v2 原路径）。"""
    versions = _faithfulness_versions()
    assert set(versions) == {"v1", "v2", "v3"}
    v1, v2, v3 = versions["v1"], versions["v2"], versions["v3"]

    # v1 语义不漂移：无冻结 rubric、无材料摘要（适配器默认规则）
    assert v1.judge_params == {"temperature": 0}
    assert v1.material_hash == {}
    # v2 冻结不受影响：投影版本钉死原 v2 字面量（冻结实验按定义携带
    # 的版本重放，不随 v3 升版漂移）
    assert v2.judge_params["rubric"] == FAITHFULNESS_PROVENANCE_RUBRIC
    assert v2.judge_params["contexts_projection"] == SOURCE_PROJECTION_VERSION
    assert SOURCE_PROJECTION_VERSION == "faithfulness-contexts.v2"
    assert v2.material_hash == {
        "rubric": material_digest(FAITHFULNESS_PROVENANCE_RUBRIC),
        "code": material_digest("faithfulness-contexts.v2"),
    }

    # v3：方法/字段/目标正本沿用 v1/v2，rubric 与投影版本随定义冻结
    assert v3.method == "llm_judge"
    assert v3.required_fields == v2.required_fields == (
        "answer",
        "contexts",
    )
    assert v3.target_kind == v1.target_kind
    assert v3.judge_model == "judge-model-a"
    assert v3.judge_params["temperature"] == 0
    assert v3.judge_params["rubric"] == FAITHFULNESS_SCOPE_RUBRIC
    assert v3.judge_params["contexts_projection"] == SOURCE_PROJECTION_VERSION_V3
    assert SOURCE_PROJECTION_VERSION_V3 == "faithfulness-contexts.v3"
    assert v3.material_hash == {
        "rubric": material_digest(FAITHFULNESS_SCOPE_RUBRIC),
        "code": material_digest("faithfulness-contexts.v3"),
    }


def test_faithfulness_v3_scope_rubric_freeze_pin():
    """范围 rubric 冻结锚点（freeze-pin，非语义覆盖）：逐子串锁定
    rubric 原文的范围规则与禁止访问链接声明，rubric 随 v3 定义进入
    material_hash，任何文本漂移都会使本用例失败——漂移必须走升版，
    不得原地改写。"""
    rubric = FAITHFULNESS_SCOPE_RUBRIC
    # 规则一：局部否定需目标条目边界明确且该范围完整
    assert "局部否定" in rubric
    assert "目标条目边界明确" in rubric
    assert "该范围完整" in rubric
    # 规则二：全库否定不可由有限检索推出
    assert "全库否定" in rubric
    assert "不可由有限检索推出" in rubric
    # 规则三：截断不得以缺失证否定
    assert "截断" in rubric
    assert "不得以缺失证否定" in rubric
    # 禁止访问链接声明
    assert "禁止访问链接" in rubric
    # 检索投影仅供脱敏来源、可见条目、调用隔离 ID、边界和完整性标记，
    # 配脱敏回答或声明
    for term in ("脱敏", "可见条目", "调用隔离", "完整性标记"):
        assert term in rubric, term
    # 跨调用须全部完整（证据 ID 按调用隔离，不得以一次完整返回替代）
    assert "全部检索调用" in rubric
    assert "调用隔离" in rubric
    # 逐声明核对且不固定声明数
    assert "全部声明" in rubric
    assert "数量可变" in rubric
    # 部分证据保留其余声明（混杂反例只影响对应声明）
    assert "保留其余可判断的声明" in rubric
    # 全无证据不虚构（完全没有可用证据才整体跳过）
    assert "没有任何可用证据" in rubric


async def test_faithfulness_v3_registration_idempotent_v1_v2_exempt(store):
    """v3 注册幂等；v1/v2 冲突豁免同现有模式：自定义旧版保留且不派生
    新版，v3 预设按正本注册，重放注册不新增版本。"""
    service = make_service(store)
    metric = "agent.answer_faithfulness"
    presets = _faithfulness_versions()
    custom_v1 = replace(
        presets["v1"],
        judge_params={"temperature": 0, "rubric": "custom-v1"},
        material_hash={
            "rubric": hashlib.sha256(b"custom-v1").hexdigest()
        },
    )
    custom_v2 = replace(
        presets["v2"],
        judge_params={"temperature": 0, "rubric": "custom-v2"},
        material_hash={
            "rubric": hashlib.sha256(b"custom-v2").hexdigest()
        },
    )
    await service.register_definition(custom_v1)
    await service.register_definition(custom_v2)
    await _enable_usage(store, metric, "v1")
    await service.register_preset_definitions("judge")
    await service.register_preset_definitions("judge")
    # 自定义 v1/v2 原样保留（豁免，不派生新版）
    stored_v1 = await store.get_definition(metric, "v1")
    assert stored_v1["definition"]["judge_params"] == {
        "temperature": 0,
        "rubric": "custom-v1",
    }
    stored_v2 = await store.get_definition(metric, "v2")
    assert stored_v2["definition"]["judge_params"] == {
        "temperature": 0,
        "rubric": "custom-v2",
    }
    # v3 预设正本注册：材料即 v3 预设材料（rubric + 新投影版本摘要）
    stored_v3 = await store.get_definition(metric, "v3")
    assert stored_v3["definition"]["material_hash"] == (
        presets["v3"].material_hash
    )
    rows = await store.list_definitions()
    assert [
        row["version"]
        for row in rows
        if row["definition_id"] == metric
    ] == ["v1", "v2", "v3"]


# ---------------------------------------------------------------------------
# v3 投影：调用标记（边界/完整性）、调用隔离 ID、截断标记；v2 不变
# ---------------------------------------------------------------------------


def _v3_sample_records() -> list[dict]:
    return [
        {
            "kb_id": "legacy-n-kb",
            "kb_name": "Legacy N-KB",
            "backend_type": "n_kb",
            "retrieval_id": "ret-1",
            "chunks": [
                {"rank": 1, "excerpt": "alpha content", "source": "a.pdf"},
                {"rank": 2, "excerpt": "   "},
            ],
        },
        {
            "kb_name": "KB Two",
            "backend_type": "n_kb",
            "chunks": ["beta text"],
        },
        {"kb_name": "KB Three", "backend_type": "n_kb", "chunks": []},
    ]


def test_project_contexts_v3_supplies_call_markers_and_isolation_ids():
    """v3 投影：每个检索调用先出调用标记（调用隔离 ID + 条目总数/
    可见条目数 + 完整性），条目携带同一调用隔离 ID 与 rank 边界；
    调用隔离 ID 按确定性序号派生，内部身份（retrieval_id）不得进入
    投影输出；空结果调用仍出标记（entries_total=0）；非列表输入与
    非 mapping 记录跳过。"""
    parsed = [
        json.loads(item)
        for item in project_contexts_v3(_v3_sample_records())
    ]
    # 调用一：2 条登记、1 条可见、不完整
    assert parsed[0] == {
        "call_id": "call-1",
        "entries_total": 2,
        "entries_visible": 1,
        "complete": False,
    }
    assert list(parsed[0].keys()) == [
        "call_id",
        "entries_total",
        "entries_visible",
        "complete",
    ]
    # 条目带调用隔离 ID 与 rank 边界；脱敏元数据沿用 v2 规则
    assert parsed[1] == {
        "call_id": "call-1",
        "rank": 1,
        "kb_name": "Legacy N-KB",
        "backend_type": "n_kb",
        "kb_alias": "N-KB",
        "source": "a.pdf",
        "text": "alpha content",
    }
    assert list(parsed[1].keys()) == [
        "call_id",
        "rank",
        "kb_name",
        "backend_type",
        "kb_alias",
        "source",
        "text",
    ]
    # 调用二：完整
    assert parsed[2] == {
        "call_id": "call-2",
        "entries_total": 1,
        "entries_visible": 1,
        "complete": True,
    }
    assert parsed[3] == {
        "call_id": "call-2",
        "kb_name": "KB Two",
        "backend_type": "n_kb",
        "text": "beta text",
    }
    # 调用三：空结果调用仍出标记（该范围可证"未返回条目"）
    assert parsed[4] == {
        "call_id": "call-3",
        "entries_total": 0,
        "entries_visible": 0,
        "complete": True,
    }
    # 非列表输入与非 mapping 记录跳过
    assert project_contexts_v3(None) == []
    assert project_contexts_v3(["not-a-record", 1, None]) == []
    # 来源溯源边界：内部身份（retrieval_id）不得进入投影输出
    joined = "\n".join(project_contexts_v3(_v3_sample_records()))
    assert "ret-1" not in joined


def test_project_contexts_v3_excludes_nonconforming_chunks_from_totals():
    """非规范片段（None/数值/容器）不计入 entries_total（生产登记只
    产出字符串/对象片段）：垃圾项既不产生条目也不进入完整性记账，
    不再以 total 虚增迫使 complete=false。"""
    records = [{
        "kb_name": "KB",
        "backend_type": "n_kb",
        "chunks": [
            {"rank": 1, "excerpt": "real text"},
            None,
            42,
            ["nested"],
            {"rank": 2, "excerpt": "   "},
        ],
    }]
    parsed = [json.loads(item) for item in project_contexts_v3(records)]
    assert parsed[0] == {
        "call_id": "call-1",
        "entries_total": 2,
        "entries_visible": 1,
        "complete": False,
    }
    assert len(parsed) == 2
    assert parsed[1]["text"] == "real text"


def test_project_contexts_v3_empty_chunks_does_not_fall_back_to_results():
    """锁定 v3 选取行为：chunks 为空列表时不回退 results（与 v2 的
    有意差异）——零结果调用只产出调用标记（entries_total=0），results
    条目不消费。该差异由 _select_chunk_list_v3 文档引用本用例锁定。"""
    records = [{
        "kb_name": "KB",
        "backend_type": "n_kb",
        "chunks": [],
        "results": [{"content": "results body", "source": "b.pdf"}],
    }]
    parsed = [json.loads(item) for item in project_contexts_v3(records)]
    assert parsed == [{
        "call_id": "call-1",
        "entries_total": 0,
        "entries_visible": 0,
        "complete": True,
    }]
    # 对照：v2 同输入回退 results 产出条目（行为分叉的冻结锚点）
    v2_parsed = [json.loads(item) for item in project_contexts(records)]
    assert [item["text"] for item in v2_parsed] == ["results body"]


def test_project_contexts_v3_marks_truncated_entries():
    """登记期截断的条目带 truncated 标记（截断不得以缺失证否定的
    事实依据）；未截断条目不携带该键。"""
    records = [
        {
            "kb_name": "KB",
            "backend_type": "n_kb",
            "retrieval_id": "ret-9",
            "chunks": [
                {"rank": 1, "excerpt": "cut text", "excerpt_truncated": True},
                {"rank": 2, "excerpt": "whole text"},
            ],
        },
    ]
    parsed = [
        json.loads(item) for item in project_contexts_v3(records)
    ]
    assert parsed[0] == {
        "call_id": "call-1",
        "entries_total": 2,
        "entries_visible": 2,
        "complete": True,
    }
    assert parsed[1]["truncated"] is True
    assert parsed[1]["text"] == "cut text"
    assert list(parsed[1].keys()) == [
        "call_id",
        "rank",
        "kb_name",
        "backend_type",
        "truncated",
        "text",
    ]
    assert "truncated" not in parsed[2]


def test_project_contexts_v2_output_unchanged_for_new_records():
    """v2 投影冻结：对携带新标记字段的登记记录输出与既有语义完全
    一致（无调用标记、无 call_id/rank/truncated 键），冻结实验重放
    的原投影路径不受 v3 升版影响。"""
    out = project_contexts(_v3_sample_records())
    parsed = [json.loads(item) for item in out]
    assert len(parsed) == 2
    for item in parsed:
        assert "call_id" not in item
        assert "rank" not in item
        assert "truncated" not in item
        assert "entries_total" not in item
    assert parsed[0]["text"] == "alpha content"
    assert parsed[0]["source"] == "a.pdf"
    assert parsed[1]["text"] == "beta text"


# ---------------------------------------------------------------------------
# 采集侧：快照携带 v3 投影；登记记录标注正文截断
# ---------------------------------------------------------------------------


async def test_capture_emits_v3_projection_with_call_markers():
    """采集快照：contexts_projection 指向 v3 投影版本，contexts 由
    project_contexts_v3 生成（调用标记先行、条目带调用隔离 ID）；
    chunks 槽保持纯文本解耦。"""
    evidence = FakeEvidenceStore()
    service = EvaluationCaptureService(
        policy=EvaluationSamplingPolicy(rate=1.0),
        queue_maxsize=100,
        evidence_store=evidence,
        evaluation_service=FakeEvaluationService(),
    )
    service.buffer.record_retrieval("sess-1", {
        "kb_id": "kb-1",
        "kb_name": "KB One",
        "backend_type": "n_kb",
        "query": "deploy",
        "retrieval_id": "ret-1",
        "corpus_revision": "corpus-r1",
        "chunks": [
            {"rank": 1, "chunk_id": "c1", "document_id": "doc-1",
             "document_revision": "r2", "content_hash": "c" * 64,
             "score": 0.9, "excerpt": "deploy content", "source": "doc-1.pdf"},
            {"rank": 2, "chunk_id": "c2", "document_id": "doc-1",
             "document_revision": "r2", "content_hash": "c" * 64,
             "score": 0.8},
        ],
    })
    await service.start()
    try:
        service.capture_agent_run(
            subject_id="sess-1:abcd",
            session_id="sess-1",
            run_id="run-1",
            query="q",
            final_answer="a",
            failed=False,
            finish_reason="stop",
        )
        assert await _wait_until(lambda: len(evidence.saved) == 1)
        content = evidence.saved[0][1].content
        assert content["contexts_projection"] == SOURCE_PROJECTION_VERSION_V3
        parsed = [json.loads(item) for item in content["contexts"]]
        assert parsed[0] == {
            "call_id": "call-1",
            "entries_total": 2,
            "entries_visible": 1,
            "complete": False,
        }
        assert parsed[1]["call_id"] == "call-1"
        assert parsed[1]["text"] == "deploy content"
        assert parsed[1]["source"] == "doc-1.pdf"
        # chunks 保持纯文本：excerpt 优先、缺失时 chunk_id 兜底
        assert content["chunks"] == ["deploy content", "c2"]
    finally:
        await service.stop()


def test_retrieval_record_marks_excerpt_truncation():
    """登记期正文被截断的 chunk 标注 excerpt_truncated（v3 投影的
    完整性标记事实依据）；未截断不写键。"""
    long_result = KnowledgeSearchResult(
        kb_id="kb-1",
        kb_name="KB One",
        base_type=KnowledgeBaseType.N_KB,
        query="q",
        results=[
            KnowledgeSnippet(
                id="s1",
                title=None,
                content="x" * (MAX_RECORD_FIELD_CHARS + 10),
                score=None,
                source=None,
            ),
        ],
    )
    record = retrieval_record_from_result(long_result)
    chunk = record["chunks"][0]
    assert chunk["excerpt_truncated"] is True
    assert chunk["excerpt"] == "x" * MAX_RECORD_FIELD_CHARS

    short_result = KnowledgeSearchResult(
        kb_id="kb-1",
        kb_name="KB One",
        base_type=KnowledgeBaseType.N_KB,
        query="q",
        results=[
            KnowledgeSnippet(
                id="s2", title=None, content="short", score=None, source=None,
            ),
        ],
    )
    short_record = retrieval_record_from_result(short_result)
    assert "excerpt_truncated" not in short_record["chunks"][0]
