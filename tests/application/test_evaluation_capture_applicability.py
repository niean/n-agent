# app.application.evaluation_capture 适用性判定用例测试（plan-261216 T3 S1）。
#
# 覆盖 plan T3 S1 全部要点（spec-261216 准入与适用性 1）：
# - 采集端 _compute_applicability 纯函数逐指标规则（确定性、进入 Judge 前）：
#   * agent.answer_faithfulness：仅明确无检索意图且无调用才 not_applicable；
#     有可用证据评可判部分（applicable）；检索失败/空/丢失/意图未知记
#     unknown + 对应子码（retrieval_failed / retrieval_empty /
#     retrieval_lost / intent_unknown）；工具可见性不能证明意图
#   * agent.task_success：普通聊天样本 not_applicable（终态快照由 T6
#     单独产出 applicable，本任务不实现终态路径）
#   * agent.scenario_assertions / agent.scenario_quality：单查断言 /
#     单查 rubric；仅场景名两者均 not_applicable；单项契约不激活另一项；
#     声明后缺执行证据记 unknown(scenario_evidence_missing)
#   * agent.answer_relevance：普通回答 applicable；receipt-only 回合（本轮
#     受信 create_task 成功记录非空且整段回答仅命中封闭回执模板集）→
#     not_applicable（T3b）；其他指标判定不受 receipt 回合影响；tool_contract
#     独立运行不写块
# - 服务级门禁交互：默认排除（未启用定义不写块仅低基数计数）、显式开启、
#   采样率零（不查询适用性策略）、无策略（拒采并计数）、关闭（总闸先于
#   适用性策略）、来源白名单行为不变、未接线 provider 的旧路径兼容
from __future__ import annotations

from typing import Any, Mapping

import pytest

from app.application.evaluation_capture import (
    APPLICABILITY_KNOWN_DEFINITIONS,
    EvaluationCaptureService,
    EvaluationSamplingPolicy,
    _compute_applicability,
)


# ---------------------------------------------------------------------------
# 纯函数规则（spec 1 指标表逐行）
# ---------------------------------------------------------------------------


def _retrieval_record(chunks: list[Mapping[str, Any]]) -> dict[str, Any]:
    return {
        "kb_id": "kb-1",
        "query": "q",
        "retrieval_id": "r-1",
        "chunks": [dict(c) for c in chunks],
    }


def _chunk(chunk_id: str = "c1") -> dict[str, Any]:
    return {"rank": 1, "chunk_id": chunk_id, "excerpt": "evidence text"}


def _tool_trace(tool: str, status: str = "success") -> dict[str, Any]:
    return {"call_id": "call-1", "tool": tool, "status": status}


def _verdict_of(block: Mapping[str, Any], definition_id: str) -> tuple[str, str | None]:
    """取块内判定并归一为 (status, detail)。"""
    entry = block[definition_id]
    if isinstance(entry, str):
        return entry, None
    return entry["applicability"], entry.get("detail")


class TestFaithfulnessRules:
    def test_usable_chunks_applicable(self):
        block, _ = _compute_applicability(
            evidence={"retrievals": [_retrieval_record([_chunk()])], "tools": []},
            enabled_definitions={"agent.answer_faithfulness"},
        )
        assert _verdict_of(block, "agent.answer_faithfulness") == ("applicable", None)

    def test_all_chunks_empty_unknown_retrieval_empty(self):
        block, _ = _compute_applicability(
            evidence={"retrievals": [_retrieval_record([])], "tools": []},
            enabled_definitions={"agent.answer_faithfulness"},
        )
        assert _verdict_of(block, "agent.answer_faithfulness") == (
            "unknown", "retrieval_empty",
        )

    def test_failed_call_without_records_unknown_retrieval_failed(self):
        block, _ = _compute_applicability(
            evidence={
                "retrievals": [],
                "tools": [_tool_trace("search_knowledge", "error")],
            },
            enabled_definitions={"agent.answer_faithfulness"},
        )
        assert _verdict_of(block, "agent.answer_faithfulness") == (
            "unknown", "retrieval_failed",
        )

    def test_successful_call_without_records_unknown_retrieval_lost(self):
        block, _ = _compute_applicability(
            evidence={
                "retrievals": [],
                "tools": [_tool_trace("search_knowledge", "success")],
            },
            enabled_definitions={"agent.answer_faithfulness"},
        )
        assert _verdict_of(block, "agent.answer_faithfulness") == (
            "unknown", "retrieval_lost",
        )

    def test_explicit_no_intent_without_calls_not_applicable(self):
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_faithfulness"},
            retrieval_intent="none",
        )
        assert _verdict_of(block, "agent.answer_faithfulness") == (
            "not_applicable", None,
        )

    def test_unknown_intent_without_calls_unknown_intent_unknown(self):
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_faithfulness"},
        )
        assert _verdict_of(block, "agent.answer_faithfulness") == (
            "unknown", "intent_unknown",
        )

    def test_tool_visibility_does_not_prove_intent(self):
        """非检索工具轨迹与检索工具可见性都不能证明检索意图：无调用无
        记录时仍按意图未知处理，绝不判 retrieval_failed/lost。"""
        block, _ = _compute_applicability(
            evidence={
                "retrievals": [],
                "tools": [_tool_trace("browser_navigate", "success")],
            },
            enabled_definitions={"agent.answer_faithfulness"},
        )
        assert _verdict_of(block, "agent.answer_faithfulness") == (
            "unknown", "intent_unknown",
        )

    def test_partial_usable_evidence_keeps_judgeable_part(self):
        """有可用证据评可判部分：混合失败调用与有效片段仍 applicable。"""
        block, _ = _compute_applicability(
            evidence={
                "retrievals": [_retrieval_record([_chunk("c2")])],
                "tools": [_tool_trace("search_knowledge", "error")],
            },
            enabled_definitions={"agent.answer_faithfulness"},
        )
        assert _verdict_of(block, "agent.answer_faithfulness") == ("applicable", None)


class TestTaskSuccessAndRelevanceRules:
    def test_task_success_not_applicable_for_ordinary_chat(self):
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.task_success"},
        )
        assert _verdict_of(block, "agent.task_success") == (
            "not_applicable", None,
        )

    def test_answer_relevance_applicable_for_ordinary_answer(self):
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
        )
        assert _verdict_of(block, "agent.answer_relevance") == ("applicable", None)

    def test_tool_contract_independent_no_entry(self):
        """tool_contract 独立运行：不写 applicability 条目。"""
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.tool_contract"},
        )
        assert "agent.tool_contract" not in block


class TestScenarioRules:
    def _contract(self, **overrides: Any) -> dict[str, Any]:
        contract: dict[str, Any] = {"scenario_name": "checkout-flow"}
        contract.update(overrides)
        return contract

    def _block(self, contract: Mapping[str, Any] | None, enabled=None, **evidence_extra):
        enabled = enabled if enabled is not None else {
            "agent.scenario_assertions", "agent.scenario_quality",
        }
        evidence = {"retrievals": [], "tools": []}
        evidence.update(evidence_extra)
        block, _ = _compute_applicability(
            evidence=evidence,
            enabled_definitions=enabled,
            scenario_contract=contract,
        )
        return block

    def test_no_contract_both_not_applicable(self):
        block = self._block(None)
        assert _verdict_of(block, "agent.scenario_assertions") == (
            "not_applicable", None,
        )
        assert _verdict_of(block, "agent.scenario_quality") == (
            "not_applicable", None,
        )

    def test_scenario_name_only_both_not_applicable(self):
        block = self._block(self._contract())
        assert _verdict_of(block, "agent.scenario_assertions") == (
            "not_applicable", None,
        )
        assert _verdict_of(block, "agent.scenario_quality") == (
            "not_applicable", None,
        )

    def test_assertions_contract_does_not_activate_quality(self):
        contract = self._contract(assertions=[{"kind": "tool_succeeded"}])
        block = self._block(contract, scenario_evidence={"steps": []})
        assert _verdict_of(block, "agent.scenario_assertions") == ("applicable", None)
        assert _verdict_of(block, "agent.scenario_quality") == (
            "not_applicable", None,
        )

    def test_rubric_contract_does_not_activate_assertions(self):
        contract = self._contract(rubric="评分规则")
        block = self._block(contract, scenario_evidence={"steps": []})
        assert _verdict_of(block, "agent.scenario_assertions") == (
            "not_applicable", None,
        )
        assert _verdict_of(block, "agent.scenario_quality") == ("applicable", None)

    def test_both_declared_both_applicable(self):
        contract = self._contract(
            assertions=[{"kind": "tool_succeeded"}], rubric="评分规则",
        )
        block = self._block(contract, scenario_evidence={"steps": []})
        assert _verdict_of(block, "agent.scenario_assertions") == ("applicable", None)
        assert _verdict_of(block, "agent.scenario_quality") == ("applicable", None)

    def test_declared_without_execution_evidence_unknown(self):
        """声明后缺执行证据记 unknown(scenario_evidence_missing)。"""
        contract = self._contract(assertions=[{"kind": "tool_succeeded"}])
        block = self._block(contract, enabled={"agent.scenario_assertions"})
        assert _verdict_of(block, "agent.scenario_assertions") == (
            "unknown", "scenario_evidence_missing",
        )
        contract = self._contract(rubric="评分规则")
        block = self._block(contract, enabled={"agent.scenario_quality"})
        assert _verdict_of(block, "agent.scenario_quality") == (
            "unknown", "scenario_evidence_missing",
        )

    def test_declared_with_execution_evidence_applicable(self):
        contract = self._contract(assertions=[{"kind": "tool_succeeded"}])
        block, _ = _compute_applicability(
            evidence={
                "retrievals": [],
                "tools": [],
                "scenario_evidence": {"steps": []},
            },
            enabled_definitions={"agent.scenario_assertions"},
            scenario_contract=contract,
        )
        assert _verdict_of(block, "agent.scenario_assertions") == ("applicable", None)


class TestUnselectedDefinitions:
    def test_unselected_known_definitions_counted_not_written(self):
        block, unselected = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
        )
        assert list(block.keys()) == ["agent.answer_relevance"]
        assert unselected == tuple(
            d for d in APPLICABILITY_KNOWN_DEFINITIONS
            if d != "agent.answer_relevance"
        )

    def test_unknown_enabled_definitions_ignored(self):
        """启用集合中的未知定义不写块、不计未选。"""
        block, unselected = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"some.custom.metric"},
        )
        assert block == {}
        assert unselected == APPLICABILITY_KNOWN_DEFINITIONS


# ---------------------------------------------------------------------------
# receipt-only 判定（plan-261216 T3b，spec-261216 answer_relevance 行）。
# 规则（确定性、只看本轮客观事实）：
# 1. 本轮受信 create_task 成功记录非空（created_task_ids 来自 T5 的
#    collect_created_tasks 提取，绝不从答案文本解析）；
# 2. 整段答案逐行命中封闭回执模板集（回执短语 + 可选受限任务描述：
#    引号包裹短语任意内容，或冒号后 <=40 字符且不含句读的裸短语）。
# 伪造（无受信记录）、跨轮（本轮未创建）、含独立回答、模板外内容均
# 正常评（applicable）。空答案不豁免（无法确认 -> 按普通回答处理）。
# ---------------------------------------------------------------------------


class TestReceiptOnlyRules:
    def test_receipt_only_with_trusted_ids_not_applicable(self):
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
            created_task_ids=("t_abc12345",),
            answer_text="已为你创建任务「写周报」。",
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "not_applicable", None,
        )

    def test_receipt_only_bare_colon_descriptor_not_applicable(self):
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
            created_task_ids=("t_abc12345",),
            answer_text="已创建任务：写周报。",
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "not_applicable", None,
        )

    def test_receipt_quoted_block_with_punctuation_applicable(self):
        """引号块含句读（实质性回答内容）-> 不豁免，正常评。"""
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
            created_task_ids=("t_abc12345",),
            answer_text=(
                "已创建任务「GIL是CPython的全局解释器锁，"
                "它限制了多线程的并行执行能力。」"
            ),
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "applicable", None,
        )

    def test_receipt_quoted_block_over_bound_applicable(self):
        """引号块超过 40 字符内容界 -> 不豁免，正常评。"""
        long_title = "写周报整理明日晨会会议纪要生成项目进度周报摘要文档待办清单同步全员周知并归档到知识库"
        assert len(long_title) > 40
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
            created_task_ids=("t_abc12345",),
            answer_text=f"已创建任务「{long_title}」",
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "applicable", None,
        )

    def test_receipt_mismatched_quote_pair_applicable(self):
        """引号不成对（「…” 错对）-> 不豁免，正常评。"""
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
            created_task_ids=("t_abc12345",),
            answer_text="已创建任务「写周报”",
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "applicable", None,
        )

    def test_english_no_colon_substantive_tail_applicable(self):
        """英文无冒号回执句后跟模板外内容 -> 不豁免，正常评。"""
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
            created_task_ids=("t_abc12345",),
            answer_text="The deployment task created a lot of logs",
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "applicable", None,
        )

    def test_chinese_no_colon_substantive_tail_applicable(self):
        """中文无冒号回执句后跟模板外内容 -> 不豁免，正常评。"""
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
            created_task_ids=("t_abc12345",),
            answer_text="任务已创建三个分支",
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "applicable", None,
        )

    def test_receipt_only_english_template_not_applicable(self):
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
            created_task_ids=("t_abc12345",),
            answer_text="I've created a background task: weekly report",
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "not_applicable", None,
        )

    def test_receipt_only_multiline_multi_task_not_applicable(self):
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
            created_task_ids=("t_abc12345", "t_def67890"),
            answer_text="已创建任务「写周报」\n已创建任务「发邮件」",
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "not_applicable", None,
        )

    def test_forged_receipt_without_created_tasks_applicable(self):
        """伪造：答案自称创建成功但本轮无受信创建记录 -> 正常评。"""
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
            created_task_ids=(),
            answer_text="已为你创建任务「写周报」。",
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "applicable", None,
        )

    def test_cross_turn_receipt_ids_empty_applicable(self):
        """跨轮：上一轮创建的任务、本轮回答仍是回执但本轮未创建 -> 正常评。"""
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
            answer_text="任务已创建「写周报」。",
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "applicable", None,
        )

    def test_receipt_with_independent_answer_applicable(self):
        """短答含独立回答（一句话）-> 正常评，不豁免。"""
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
            created_task_ids=("t_abc12345",),
            answer_text="已为你创建任务「写周报」。另外，今天天气晴朗。",
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "applicable", None,
        )

    def test_receipt_with_substantive_tail_applicable(self):
        """回执后跟实质性跟进承诺（逗号连接）-> 正常评。"""
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
            created_task_ids=("t_abc12345",),
            answer_text="已创建任务「写周报」，我会持续跟进进展并及时汇报。",
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "applicable", None,
        )

    def test_receipt_requires_template_match_applicable(self):
        """受信记录存在但答案与回执模板不符 -> 正常评。"""
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
            created_task_ids=("t_abc12345",),
            answer_text="今天的天气很好，适合出门。",
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "applicable", None,
        )

    def test_empty_answer_not_exempt_applicable(self):
        """空答案无法确认（spec：无法确认时按普通回答处理）-> 正常评。"""
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
            created_task_ids=("t_abc12345",),
            answer_text="",
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "applicable", None,
        )

    def test_formatting_only_answer_not_exempt_applicable(self):
        """纯格式回答（仅列表/加粗标记）剥除后无任何行命中模板 -> 不豁免。"""
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
            created_task_ids=("t_abc12345",),
            answer_text="***\n*\n----\n**",
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "applicable", None,
        )

    def test_bullet_marked_receipt_line_exempt(self):
        """行首 markdown 列表符号剥除后命中模板 -> 豁免。"""
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
            created_task_ids=("t_abc12345",),
            answer_text="- 已创建任务「写周报」",
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "not_applicable", None,
        )

    def test_bold_marked_receipt_line_exempt(self):
        """加粗标记剥除后命中模板 -> 豁免。"""
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={"agent.answer_relevance"},
            created_task_ids=("t_abc12345",),
            answer_text="**任务已创建**",
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "not_applicable", None,
        )

    def test_other_metrics_unchanged_on_receipt_turn(self):
        """豁免只作用于 agent.answer_relevance：同回合其他指标判定不变。"""
        block, _ = _compute_applicability(
            evidence={"retrievals": [], "tools": []},
            enabled_definitions={
                "agent.answer_relevance", "agent.answer_faithfulness",
            },
            created_task_ids=("t_abc12345",),
            answer_text="已为你创建任务「写周报」。",
        )
        assert _verdict_of(block, "agent.answer_relevance") == (
            "not_applicable", None,
        )
        assert _verdict_of(block, "agent.answer_faithfulness") == (
            "unknown", "intent_unknown",
        )


class TestCaptureReceiptWiring:
    """capture 写入路径接线（T5 created_tasks -> receipt-only 判定）。"""

    def _service(self, *, rate: float = 1.0, **kwargs):
        return EvaluationCaptureService(
            policy=EvaluationSamplingPolicy(rate=rate),
            queue_maxsize=10,
            applicability_policy_provider=lambda: frozenset({
                "agent.answer_relevance",
            }),
            **kwargs,
        )

    def test_capture_receipt_only_created_tasks_not_applicable(self):
        service = self._service()
        _capture(
            service,
            final_answer="已为你创建任务「写周报」。",
            created_tasks=[{"task_id": "t_abc12345", "goal": "写周报"}],
        )
        block = _last_snapshot_content(service)["applicability"]
        assert block == {"agent.answer_relevance": "not_applicable"}

    def test_capture_receipt_answer_without_created_tasks_applicable(self):
        """同一回执答案但本轮无受信创建记录 -> 正常评（伪造不豁免）。"""
        service = self._service()
        _capture(service, final_answer="已为你创建任务「写周报」。")
        block = _last_snapshot_content(service)["applicability"]
        assert block == {"agent.answer_relevance": "applicable"}


class TestCaptureRetrievalIntentWiring:
    """capture 写入路径接线：从本轮请求文本派生检索意图客观事实
    （spec A6 / verify 3.1：无检索调用的普通聊天 not_applicable 而非
    intent_unknown；显式检索请求仍按意图未知可追查）。"""

    def _service(self):
        return EvaluationCaptureService(
            policy=EvaluationSamplingPolicy(rate=1.0),
            queue_maxsize=10,
            applicability_policy_provider=lambda: frozenset({
                "agent.answer_faithfulness",
            }),
        )

    def test_ordinary_chat_without_retrieval_not_applicable(self):
        service = self._service()
        _capture(
            service,
            query="识别图片中的内容。要求：直接回复结果",
            final_answer="图片是一个聊天界面截图。",
        )
        block = _last_snapshot_content(service)["applicability"]
        assert block == {"agent.answer_faithfulness": "not_applicable"}

    def test_explicit_kb_query_without_retrieval_keeps_intent_unknown(self):
        service = self._service()
        _capture(
            service,
            query="请检索知识库中关于部署步骤的文档并回答",
            final_answer="部署步骤见文档。",
        )
        block = _last_snapshot_content(service)["applicability"]
        assert block == {
            "agent.answer_faithfulness": {
                "applicability": "unknown",
                "detail": "intent_unknown",
            },
        }

    def test_english_knowledge_base_query_keeps_intent_unknown(self):
        service = self._service()
        _capture(
            service,
            query="Search the knowledge base for the deployment guide",
            final_answer="The deployment guide is in the knowledge base.",
        )
        block = _last_snapshot_content(service)["applicability"]
        assert block == {
            "agent.answer_faithfulness": {
                "applicability": "unknown",
                "detail": "intent_unknown",
            },
        }

    def test_retrieval_evidence_overrides_derived_intent(self):
        """有可用检索证据时无论请求文本如何都按证据判定 applicable。"""
        service = self._service()
        service.buffer.record_retrieval(
            "sess-1", _retrieval_record([_chunk()]),
        )
        _capture(service, query="你好，介绍一下你自己")
        block = _last_snapshot_content(service)["applicability"]
        assert block == {"agent.answer_faithfulness": "applicable"}

    def test_retrieval_call_failure_keeps_retrieval_failed(self):
        service = self._service()
        service.buffer.record_tool(
            "sess-1", _tool_trace("search_knowledge", "error"),
        )
        _capture(service, query="你好")
        block = _last_snapshot_content(service)["applicability"]
        assert block == {
            "agent.answer_faithfulness": {
                "applicability": "unknown",
                "detail": "retrieval_failed",
            },
        }


# ---------------------------------------------------------------------------
# 服务级门禁交互（准入顺序：总闸 -> 白名单 -> 抽样 -> 适用性策略）
# ---------------------------------------------------------------------------


def _capture(service: EvaluationCaptureService, **overrides: Any) -> None:
    kwargs: dict[str, Any] = {
        "subject_id": "subj-1",
        "session_id": "sess-1",
        "query": "q",
        "final_answer": "a",
        "source": "dashboard",
    }
    kwargs.update(overrides)
    service.capture_agent_run(**kwargs)


def _last_snapshot_content(service: EvaluationCaptureService) -> Mapping[str, Any]:
    envelopes = service.queue.queued_items()
    assert envelopes, "expected a queued capture envelope"
    return envelopes[-1].snapshot.content


class TestCaptureApplicabilityGating:
    def _service(self, *, rate: float = 1.0, policy_provider=None, **kwargs):
        return EvaluationCaptureService(
            policy=EvaluationSamplingPolicy(rate=rate),
            policy_provider=policy_provider,
            queue_maxsize=10,
            **kwargs,
        )

    def test_explicit_enabled_definitions_write_block(self):
        service = self._service(
            applicability_policy_provider=lambda: frozenset({
                "agent.answer_relevance", "agent.task_success",
            }),
        )
        _capture(service)
        block = _last_snapshot_content(service)["applicability"]
        assert block == {
            "agent.answer_relevance": "applicable",
            "agent.task_success": "not_applicable",
        }
        counters = service.counters.snapshot()
        assert counters["applicability_unselected"] == 3
        assert counters["applicability_policy_unavailable"] == 0

    def test_default_exclusion_empty_policy_no_block_only_counter(self):
        """默认排除：未启用定义不写块，仅低基数计数。"""
        service = self._service(
            applicability_policy_provider=lambda: frozenset(),
        )
        _capture(service)
        content = _last_snapshot_content(service)
        assert "applicability" not in content
        counters = service.counters.snapshot()
        assert counters["applicability_unselected"] == len(
            APPLICABILITY_KNOWN_DEFINITIONS
        )
        assert counters["captured"] == 1

    def test_policy_unavailable_refuses_capture_and_counts(self):
        service = self._service(
            applicability_policy_provider=lambda: None,
        )
        _capture(service)
        counters = service.counters.snapshot()
        assert counters["applicability_policy_unavailable"] == 1
        assert counters["selected"] == 1
        assert counters["captured"] == 0
        assert service.queue.queued_items() == []

    def test_policy_provider_failure_refuses_capture_and_counts(self):
        def broken_provider():
            raise RuntimeError("ledger store down")

        service = self._service(
            applicability_policy_provider=broken_provider,
        )
        _capture(service)
        counters = service.counters.snapshot()
        assert counters["applicability_policy_unavailable"] == 1
        assert counters["captured"] == 0

    def test_sampling_rate_zero_never_consults_policy(self):
        service = self._service(
            rate=0.0,
            applicability_policy_provider=lambda: None,
        )
        _capture(service)
        counters = service.counters.snapshot()
        assert counters["captured"] == 0
        assert counters["applicability_policy_unavailable"] == 0
        assert counters["applicability_unselected"] == 0

    def test_capture_disabled_skips_before_applicability_policy(self):
        """总闸关闭：先于适用性策略返回，不产生适用性计数。"""
        service = self._service(
            policy_provider=lambda: None,
            applicability_policy_provider=lambda: None,
        )
        _capture(service)
        counters = service.counters.snapshot()
        assert counters["eligible"] == 1
        assert counters["selected"] == 0
        assert counters["applicability_policy_unavailable"] == 0

    def test_allowlist_rejection_unchanged(self):
        """来源白名单拒绝语义不变：不进入适用性策略路径。"""
        service = EvaluationCaptureService(
            policy=EvaluationSamplingPolicy(
                rate=1.0, session_source_allowlist=("dashboard",),
            ),
            queue_maxsize=10,
            applicability_policy_provider=lambda: frozenset(),
        )
        _capture(service, source="external-cli")
        counters = service.counters.snapshot()
        assert counters["captured"] == 0
        assert counters["applicability_unselected"] == 0
        assert counters["applicability_policy_unavailable"] == 0

    def test_without_provider_legacy_path_no_block_no_counters(self):
        """未接线 provider（T16 直测路径）：不写 applicability 块、不产生
        适用性计数，快照行为与今日完全一致。"""
        service = self._service()
        _capture(service)
        content = _last_snapshot_content(service)
        assert "applicability" not in content
        counters = service.counters.snapshot()
        assert counters["applicability_unselected"] == 0
        assert counters["applicability_policy_unavailable"] == 0
        assert counters["captured"] == 1


def test_receipt_id_must_match_this_turn_without_extra_claims():
    from app.application.evaluation_capture import _is_receipt_only_answer

    ids = ("t_afbc43078cfd4358",)
    receipt = "已创建后台任务（ID：`t_afbc43078cfd4358`）。"
    assert _is_receipt_only_answer(iter(ids), receipt)
    assert not _is_receipt_only_answer((), receipt)
    assert not _is_receipt_only_answer(ids, receipt.replace("4358", "4359"))
    assert not _is_receipt_only_answer(ids, receipt + "报告已交付。")
    assert not _is_receipt_only_answer(ids, "已创建任务：t_0000000000000000。")


def test_receipt_description_rejects_malformed_task_ids():
    from app.application.evaluation_capture import _is_receipt_only_answer

    task = "t_afbc43078cfd4358"
    for bad in (task + "9", task[:-1], task.upper(), task + "_other"):
        assert not _is_receipt_only_answer((task,), f"已创建任务：{bad}。")
