# tests/application/test_run_context_acceptance.py
"""run_context 跨层验收测试（plan T10，spec-261214 AC1-AC8）。

跨层方式：用真实生产模块组装链路（ContextService / 收集器 / 选择器 /
EvaluationCaptureService / EvidenceSnapshot / LLMJudgeEvaluator），仅对
边界 IO 使用模拟层（记忆后端、Judge transport、队列），不 mock 被测行为。

- AC1（TestCrossLayerFreezeAndReplay）：记录真实 provider 入口副本与
  西瓜记忆分段，冻结后实时改为樱桃、移除会话或断开依赖，在证据仍获准
  时离线重建相同槽及哈希；删除证据后禁止重放。
- AC2（TestConcurrentCacheAndSameText）：复用 T3/T4 的并发缓存与同文
  测试模式，跨收集器 -> 选择器 -> 捕获 -> Judge 链路断言。
- AC3（TestMultiTurnScenarios）：多轮、用户更正、工具回送、偏好冲突
  正反例；最终调用可见内容之外不泄漏。
- AC4（TestVersionCompatibilityAndSwitch）：旧定义（v1/v2）evaluate
  携带带 run_context（含畸形）快照输入与升级前一致；v3 不影响
  faithfulness 槽与综合分权重；显式停用旧相关性、启用新版后同样本只
  展开一个相关性作业；回退次序停新 -> 恢复旧 -> 关开关。
- AC5（TestDecisionTableCrossLayer）：T1/T6/T7 边界与故障决策表全路径
  （畸形扩展、512/513 码点、捕获故障）。
- AC6（TestQuotaAndRevocation）：T2 精确配额经捕获与 Judge 传递；
  T7 撤权后无第二次发送。
- AC7（TestUniqueMarkerContainment）：唯一标记贯穿采集/选择/快照/外发，
  拒收内容在快照和外发均不可见，许可正文只进入受控快照与获准数据槽。
- AC8（TestLiveJudgeReplay）：显式环境开关（RUN_CONTEXT_LIVE=1）保护的
  真实 Judge 回放，默认跳过；启用后缺配置必须 fail 而非报通过。实际
  live 运行留待 Phase 5 人工验收执行（本文件只交付测试代码与执行入口）。
"""
from __future__ import annotations

import hashlib
import json
import os
from types import SimpleNamespace

import httpx
import pytest

from app.application.context_service import ContextService
from app.application.evaluation_capture import (
    EvaluationCaptureService,
    EvaluationSamplingPolicy,
)
from app.application.evaluation_service import (
    ANSWER_RELEVANCE_V2_RUBRIC,
    DefinitionKey,
    EvaluationService,
    SubmitSampleRequest,
)
from app.application.run_context_projection import (
    RunContextCandidate,
    RunContextCandidateCollector,
    RunContextCandidateSnapshot,
    RunContextHistoryEntry,
)
from app.domain.agent import AgentState
from app.domain.evaluation.models import (
    ANSWER_RELEVANCE_V3_RUBRIC,
    EVIDENCE_SNAPSHOT_MAX_BYTES,
    RUN_CONTEXT_POLICY_VISIBLE_V1,
    EvaluatorDefinition,
    EvaluationTarget,
    EvidenceSnapshot,
    EvidenceSnapshotOversizedError,
    canonical_json_bytes,
    material_digest,
)
from app.domain.evaluation.run_context import (
    RunContext,
    RunContextItem,
)
from app.domain.evaluation.weighted_score import SCORE_WEIGHTS, score_run
from app.infrastructure.evaluation.judge_provider import (
    _evidence_slot,
    JudgeFormatError,
    JudgeTransientError,
    LLMJudgeEvaluator,
)
from app.infrastructure.evaluation.store import SQLiteEvaluationStore
from app.application.external_memory_manager import MemorySegment


# ---------------------------------------------------------------------------
# 公共夹具：记忆后端模拟层 + 真实 ContextService 采集链
# ---------------------------------------------------------------------------

_REQUEST = "我最喜欢的水果是什么颜色"
_ANSWER = "你最喜欢的是西瓜，瓜瓤通常是红色"
_WATERMELON_FACT = "用户唯一最喜欢的水果是西瓜"
_CHERRY_FACT = "用户唯一最喜欢的水果是樱桃"
_CORRECTION_FACT = "我现在唯一最喜欢西瓜了"
_TOOL_COLOR_TEXT = "瓜瓤颜色是红色"

BASE_URL = "http://judge.test/v1"
API_KEY = "judge-secret"
CONFIG_MODEL = "judge-config-model"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _segmented_text(facts):
    """构造带分段的注入文本：每段指向事实正文（排除包装/列表符）。"""
    header = "<memory-context>\n"
    segments = []
    cursor = len(header)
    for fact in facts:
        segments.append(MemorySegment(
            offset=cursor + 2, length=len(fact), digest=_digest(fact),
        ))
        cursor += len(fact) + 3  # "- " 前缀 + 行间换行
    return (
        header + "\n".join(f"- {fact}" for fact in facts) + "\n</memory-context>",
        segments,
    )


def make_memory_service(text, *, segments=(), collector=None, read_calls=None):
    """记忆路径模拟层：read_external_if_allowed 返回固定文本与分段。

    空文本视为记忆后端不可用/无结果（不注入、不产生分段），与真实
    read_external_if_allowed 返回空串的行为一致。"""
    calls = read_calls if read_calls is not None else []

    def read(query, **kwargs):
        calls.append(query)
        if not text:
            return ""
        sink = kwargs.get("segments_out")
        if sink is not None:
            sink.extend(segments)
        return text

    return ContextService(
        memory_store=None,
        external_memory_manager=SimpleNamespace(),
        runtime_memory_service=SimpleNamespace(read_external_if_allowed=read),
        run_context_collector=collector,
    ), calls


def build_provider_copy(
    run_id: str,
    *,
    facts=(),
    history_text: str | None = None,
    query: str = _REQUEST,
    read_calls=None,
    tool_fields=(),
):
    """走真实 ContextService 产出 provider.chat 入口副本与候选快照。

    facts 为记忆事实列表；history_text 为本轮之前的历史用户消息；
    tool_fields 为 (tool_name, field_path, text) 工具回送字段
    （经收集器真实接口登记）。"""
    collector = RunContextCandidateCollector()
    collector.begin_run(run_id)
    memory_text, segments = _segmented_text(list(facts))
    service, calls = make_memory_service(
        memory_text, segments=segments, collector=collector, read_calls=read_calls,
    )
    messages: list[dict] = [{"role": "system", "content": ""}]
    if history_text:
        # 历史消息登记进收集器（真实登记接口），refresh 在注入时对齐
        collector.register_history(run_id, (
            RunContextHistoryEntry(
                kind="history_user", message_id="h1",
                text=history_text, index=len(messages),
            ),
        ))
        messages.append({"role": "user", "content": history_text})
    messages.append({"role": "user", "content": query})
    for tool_index, (tool_name, field_path, text) in enumerate(tool_fields):
        collector.record_tool_field(
            run_id, tool_name=tool_name, field_path=field_path,
            text=text, position=2_000_000 + tool_index,
        )
    state = AgentState(
        session_id="sess-1", run_id=run_id, working_messages=messages,
    )
    api_messages = service.build_provider_messages(state)
    return collector, api_messages, collector.snapshot(run_id), calls


def make_capture(*, run_context_enabled: bool = True, maxsize: int = 100):
    return EvaluationCaptureService(
        policy=EvaluationSamplingPolicy(rate=1.0),
        queue_maxsize=maxsize,
        run_context_enabled=run_context_enabled,
    )


def do_capture(
    service: EvaluationCaptureService,
    candidates,
    call_index,
    *,
    query: str = _REQUEST,
    answer: str = _ANSWER,
    run_id: str = "run-1",
    evidence_failed: bool = False,
):
    service.capture_agent_run(
        subject_id="sess-1:abcd",
        session_id="sess-1",
        run_id=run_id,
        query=query,
        final_answer=answer,
        source=None,
        failed=False,
        finish_reason="stop",
        run_context_candidates=candidates,
        run_context_call_index=call_index,
        run_context_evidence_failed=evidence_failed,
    )
    items = service.queue.queued_items()
    assert len(items) == 1
    return items[0]


def _memory_candidate(position: int, text: str, *, rank: int = 0):
    return RunContextCandidate(
        kind="memory", position=position, text=text, source_rank=rank,
    )


def _history_candidate(position: int, text: str, *, rank: int = 0):
    return RunContextCandidate(
        kind="history_user", position=position, text=text, source_rank=rank,
    )


def _tool_candidate(position: int, text: str, *, rank: int = 0):
    return RunContextCandidate(
        kind="tool", position=position, text=text, source_rank=rank,
        tool_name="eval_probe", field_path="result.summary",
    )


# ---------------------------------------------------------------------------
# Judge 夹具（与 T7 测试同构；模拟 transport 仅用于确定性契约测试）
# ---------------------------------------------------------------------------


def _v3_definition(**overrides) -> EvaluatorDefinition:
    defaults: dict = dict(
        definition_id="agent.answer_relevance",
        version="v3",
        metric_name="agent.answer_relevance",
        target_kind=("agent_run",),
        method="llm_judge",
        required_fields=("request", "answer"),
        evidence_policy="snapshot",
        output_type="number",
        range_or_categories=(0, 1),
        direction="higher_is_better",
        material_hash={
            "rubric": material_digest(ANSWER_RELEVANCE_V3_RUBRIC),
            "context_policy": material_digest(RUN_CONTEXT_POLICY_VISIBLE_V1),
        },
        judge_model=CONFIG_MODEL,
        judge_params={
            "context_policy": RUN_CONTEXT_POLICY_VISIBLE_V1,
            "rubric": ANSWER_RELEVANCE_V3_RUBRIC,
        },
        timeout_seconds=30,
        budget=None,
        ci_admissible=False,
    )
    defaults.update(overrides)
    return EvaluatorDefinition(**defaults)


def _v1_definition() -> EvaluatorDefinition:
    """旧版 v1 定义（无 rubric 材料，judge_params 只有 temperature）。"""
    return EvaluatorDefinition(
        definition_id="agent.answer_relevance",
        version="v1",
        metric_name="agent.answer_relevance",
        target_kind=("agent_run",),
        method="llm_judge",
        required_fields=("request", "answer"),
        evidence_policy="snapshot",
        output_type="number",
        range_or_categories=(0, 1),
        direction="higher_is_better",
        material_hash={},
        judge_model=CONFIG_MODEL,
        judge_params={"temperature": 0},
        timeout_seconds=30,
        budget=None,
        ci_admissible=False,
    )


def _v2_definition() -> EvaluatorDefinition:
    return EvaluatorDefinition(
        definition_id="agent.answer_relevance",
        version="v2",
        metric_name="agent.answer_relevance",
        target_kind=("agent_run",),
        method="llm_judge",
        required_fields=("request", "answer"),
        evidence_policy="snapshot",
        output_type="number",
        range_or_categories=(0, 1),
        direction="higher_is_better",
        material_hash={"rubric": material_digest(ANSWER_RELEVANCE_V2_RUBRIC)},
        judge_model=CONFIG_MODEL,
        judge_params={"temperature": 0, "rubric": ANSWER_RELEVANCE_V2_RUBRIC},
        timeout_seconds=30,
        budget=None,
        ci_admissible=False,
    )


def _faithfulness_definition() -> EvaluatorDefinition:
    return EvaluatorDefinition(
        definition_id="agent.answer_faithfulness",
        version="v1",
        metric_name="agent.answer_faithfulness",
        target_kind=("agent_run",),
        method="llm_judge",
        required_fields=("answer",),
        evidence_policy="snapshot",
        output_type="number",
        range_or_categories=(0, 1),
        direction="higher_is_better",
        material_hash={},
        judge_model=CONFIG_MODEL,
        judge_params={},
        timeout_seconds=30,
        budget=None,
        ci_admissible=False,
    )


async def _noop_authorize() -> bool:
    return True


async def _deny_authorize() -> bool:
    return False


def _allow_all_tool_paths(tool_name: str, field_path: str) -> bool:
    return True


def _deny_all_tool_paths(tool_name: str, field_path: str) -> bool:
    return False


def _chat_response(content_text: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 1700000000,
            "model": "judge-actual-model",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content_text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18,
            },
        },
    )


def _score_payload(value, reason="判定理由", evidence_refs=None) -> str:
    return json.dumps(
        {"value": value, "reason": reason, "evidence_refs": evidence_refs or []},
        ensure_ascii=False,
    )


def _claims_payload(reason="声明判定") -> str:
    """faithfulness 输出 schema（逐声明 supported）。"""
    return json.dumps(
        {
            "claims": [
                {"claim": "瓜瓤是红色", "supported": True, "evidence_refs": []},
            ],
            "reason": reason,
        },
        ensure_ascii=False,
    )


def _make_transport(recorder: list, responder):
    async def handler(request: httpx.Request) -> httpx.Response:
        recorder.append(request)
        result = responder(request)
        if isinstance(result, httpx.Response):
            return result
        return await result

    return httpx.MockTransport(handler)


def _make_judge(recorder: list, responder, **overrides) -> LLMJudgeEvaluator:
    kwargs: dict = {
        "base_url": BASE_URL,
        "api_key": API_KEY,
        "model": CONFIG_MODEL,
        "transport": _make_transport(recorder, responder),
    }
    kwargs.update(overrides)
    return LLMJudgeEvaluator(metric_name="agent.answer_relevance", **kwargs)


def _request_body(request: httpx.Request) -> dict:
    return json.loads(request.content)


def _evidence_slots_of(request: httpx.Request) -> list[dict]:
    body = _request_body(request)
    user_message = next(
        m for m in body["messages"] if m["role"] == "user"
    )
    return json.loads(user_message["content"])["evidence"]


def _roles_of(request: httpx.Request) -> list[str]:
    return [slot["role"] for slot in _evidence_slots_of(request)]


def _full_request_text(request: httpx.Request) -> str:
    body = _request_body(request)
    return "\n".join(m["content"] for m in body["messages"])


async def _value_responder(request: httpx.Request) -> httpx.Response:
    return _chat_response(_score_payload(1))


# ---------------------------------------------------------------------------
# AC1：冻结快照离线重建与禁重放
# ---------------------------------------------------------------------------


class TestCrossLayerFreezeAndReplay:
    async def test_frozen_snapshot_replays_identical_slots_and_hash(self):
        # 1. 真实链路：ContextService 注入西瓜记忆分段 -> 收集器 -> 捕获
        read_calls: list = []
        collector, api_messages, candidates, calls = build_provider_copy(
            "run-1", facts=[_WATERMELON_FACT], read_calls=read_calls,
        )
        # provider 入口副本确实携带记忆前缀（真实调用副本）
        assert _WATERMELON_FACT in api_messages[-1]["content"]
        assert api_messages[-1]["content"].startswith("<memory-context>")
        assert calls == [_REQUEST]
        capture = make_capture()
        captured = do_capture(capture, candidates, call_index=1)
        frozen = captured.snapshot
        frozen_bytes = frozen.canonical_bytes
        frozen_hash = frozen.content_sha256
        assert "run_context" in frozen.content

        # 2. 实时改为樱桃：新 run 采集到不同快照（实时变化只进新采集）
        _, _, cherry_candidates, _ = build_provider_copy(
            "run-2", facts=[_CHERRY_FACT],
        )
        cherry_captured = do_capture(
            make_capture(), cherry_candidates, call_index=1, run_id="run-2",
        )
        assert cherry_captured.snapshot.content_sha256 != frozen_hash
        assert _CHERRY_FACT.encode("utf-8") not in frozen_bytes
        assert _WATERMELON_FACT.encode("utf-8") in frozen_bytes

        # 3. 离线重建：冻结规范字节重放为新快照，哈希不变
        rebuilt = EvidenceSnapshot(
            content=json.loads(frozen_bytes.decode("utf-8")),
            redaction_version="redact-v1",
        )
        assert rebuilt.content_sha256 == frozen_hash

        # 4. 相同槽位：冻结快照与重建快照的判分请求逐字节一致
        recorder_frozen: list = []
        recorder_rebuilt: list = []
        judge_frozen = _make_judge(
            recorder_frozen, _value_responder,
            run_context_authorized=_noop_authorize,
            tool_path_allowed=_allow_all_tool_paths,
        )
        result_frozen = await judge_frozen.evaluate(_v3_definition(), frozen)
        judge_rebuilt = _make_judge(
            recorder_rebuilt, _value_responder,
            run_context_authorized=_noop_authorize,
            tool_path_allowed=_allow_all_tool_paths,
        )
        result_rebuilt = await judge_rebuilt.evaluate(
            _v3_definition(), rebuilt,
        )
        assert result_frozen["status"] == "value"
        assert result_rebuilt["status"] == "value"
        assert recorder_frozen[0].content == recorder_rebuilt[0].content
        assert _roles_of(recorder_frozen[0]) == [
            "request", "answer", "run_context",
        ]

        # 5. 移除会话 / 断开依赖：收集器销毁、新采集空候选，冻结判分不变
        collector.end_run("run-1")
        assert collector.snapshot("run-1") is None
        empty_captured = do_capture(
            make_capture(), RunContextCandidateSnapshot(
                memory=(), memory_total=0, history=(), history_total=0,
                tool=(), tool_total=0,
            ),
            call_index=1, run_id="run-3",
        )
        assert empty_captured.snapshot.content_sha256 != frozen_hash
        recorder_again: list = []
        judge_again = _make_judge(
            recorder_again, _value_responder,
            run_context_authorized=_noop_authorize,
            tool_path_allowed=_allow_all_tool_paths,
        )
        await judge_again.evaluate(_v3_definition(), frozen)
        assert recorder_again[0].content == recorder_frozen[0].content

        # 6. 删除证据：作业级核实拒绝 -> redacted_evidence，禁止重放
        recorder_revoked: list = []
        judge_revoked = _make_judge(
            recorder_revoked, _value_responder,
            run_context_authorized=_noop_authorize,
            tool_path_allowed=_allow_all_tool_paths,
        )
        result = await judge_revoked.evaluate(
            _v3_definition(), frozen, authorize_read=_deny_authorize,
        )
        assert result["status"] == "skipped"
        assert result["skip_reason"] == "redacted_evidence"
        assert recorder_revoked == []

    async def test_deployment_revocation_blocks_replay_too(self):
        _, _, candidates, _ = build_provider_copy(
            "run-1", facts=[_WATERMELON_FACT],
        )
        captured = do_capture(make_capture(), candidates, call_index=1)
        recorder: list = []
        judge = _make_judge(
            recorder, _value_responder,
            run_context_authorized=_deny_authorize,
            tool_path_allowed=_allow_all_tool_paths,
        )
        result = await judge.evaluate(_v3_definition(), captured.snapshot)
        assert result["status"] == "skipped"
        assert result["skip_reason"] == "redacted_evidence"
        assert recorder == []


# ---------------------------------------------------------------------------
# AC2：并发缓存与同文（T3/T4 模式跨层联跑）
# ---------------------------------------------------------------------------


class TestConcurrentCacheAndSameText:
    def test_cache_hit_reuses_single_backend_read(self):
        """缓存命中：同一运行内复用预取结果，记忆后端仅检索一次，
        分段与文本来自同一份预取结果。"""
        read_calls: list = []
        collector = RunContextCandidateCollector()
        collector.begin_run("run-1")
        text, segments = _segmented_text([_WATERMELON_FACT])
        service, _ = make_memory_service(
            text, segments=segments, collector=collector, read_calls=read_calls,
        )
        state = AgentState(
            session_id="sess-1", run_id="run-1",
            working_messages=[{"role": "user", "content": _REQUEST}],
        )
        first = service.build_provider_messages(state)
        assert len(read_calls) == 1
        # 第二次装配（工具循环/压缩重建后）：external_memory_context
        # 已缓存 -> 不再检索，注入文本与分段来自同一份预取结果
        second = service.build_provider_messages(state)
        assert len(read_calls) == 1
        assert first == second
        snapshot = collector.snapshot("run-1")
        assert snapshot.memory_total == 1
        assert snapshot.memory[0].text == _WATERMELON_FACT

    def test_new_read_replaces_mapping_for_same_run(self):
        """同 run 第二次真实检索（缓存失效）：文本与分段按新摘要整体
        替换，旧候选不残留。"""
        read_calls: list = []
        collector, _api, _cands, calls = build_provider_copy(
            "run-1", facts=[_WATERMELON_FACT], read_calls=read_calls,
        )
        cherry_text, cherry_segments = _segmented_text([_CHERRY_FACT])
        memory_service, _ = make_memory_service(
            cherry_text, segments=cherry_segments,
            collector=collector, read_calls=calls,
        )
        state = AgentState(
            session_id="sess-1", run_id="run-1",
            working_messages=[{"role": "user", "content": _REQUEST}],
        )
        state.external_memory_context = None  # 强制重新检索
        memory_service.build_provider_messages(state)
        assert len(calls) == 2
        snapshot = collector.snapshot("run-1")
        assert snapshot.memory[0].text == _CHERRY_FACT
        # 新候选经捕获进入新快照，旧文本不残留
        captured = do_capture(make_capture(), snapshot, call_index=2)
        content = captured.snapshot.content
        assert _CHERRY_FACT in content["run_context"]["items"][0]["text"]
        assert _WATERMELON_FACT not in json.dumps(
            content["run_context"], ensure_ascii=False,
        )

    async def test_same_text_input_and_history_only_history_claimed(self):
        """批量输入与历史同文：仅历史原位置入选（先到先得），输入消息
        不重复登记；跨捕获与 Judge 链路验证。"""
        collector = RunContextCandidateCollector()
        collector.begin_run("run-1")
        empty_service, _ = make_memory_service("", collector=collector)
        # 历史 "它是什么颜色" 与本轮输入同文
        collector.register_history("run-1", (
            RunContextHistoryEntry(
                kind="history_user", message_id="h1",
                text="它是什么颜色", index=1,
            ),
        ))
        state = AgentState(
            session_id="sess-1", run_id="run-1",
            working_messages=[
                {"role": "system", "content": ""},
                {"role": "user", "content": "它是什么颜色"},
                {"role": "user", "content": "它是什么颜色"},
            ],
        )
        empty_service.build_provider_messages(state)
        snapshot = collector.snapshot("run-1")
        assert len(snapshot.history) == 1
        assert snapshot.history[0].position == 1
        assert snapshot.history_total == 1
        # 跨捕获：run_context 恰一条历史条目
        captured = do_capture(make_capture(), snapshot, call_index=1)
        rc_items = captured.snapshot.content["run_context"]["items"]
        assert len(rc_items) == 1
        assert rc_items[0]["kind"] == "history_user"
        assert rc_items[0]["position"] == 1
        assert rc_items[0]["text"] == "它是什么颜色"
        # 跨 Judge：恰一个 run_context 槽，content 与快照条目一致
        recorder: list = []
        judge = _make_judge(
            recorder, _value_responder,
            run_context_authorized=_noop_authorize,
        )
        await judge.evaluate(_v3_definition(), captured.snapshot)
        assert _roles_of(recorder[0]) == ["request", "answer", "run_context"]
        slot_payload = json.loads(_evidence_slots_of(recorder[0])[2]["content"])
        assert slot_payload["position"] == 1


# ---------------------------------------------------------------------------
# AC3：多轮、更正、工具回送与偏好冲突正反例
# ---------------------------------------------------------------------------


class TestMultiTurnScenarios:
    def _scenario_candidates(self, *, with_tool: bool, forged_hook=False):
        """多轮场景候选：旧偏好记忆 + 用户更正历史 + 可选工具回送。

        forged_hook=True 时追加一条 verified=False 的伪造同文候选
        （钩子伪造无法通过核验，选择器计 unverified）。"""
        memory = (
            _memory_candidate(1_000_000, _CHERRY_FACT, rank=0),
        )
        history = (
            _history_candidate(1, _CORRECTION_FACT, rank=0),
        )
        tool = ()
        if with_tool:
            tool = (_tool_candidate(2_000_000, _TOOL_COLOR_TEXT, rank=0),)
        unverified = ()
        if forged_hook:
            unverified = (
                RunContextCandidate(
                    kind="memory", position=2_000_001,
                    text=_CORRECTION_FACT, source_rank=1, verified=False,
                ),
            )
        return RunContextCandidateSnapshot(
            memory=memory + unverified,
            memory_total=len(memory) + len(unverified),
            history=history, history_total=1,
            tool=tool, tool_total=len(tool),
        )

    async def test_correction_and_tool_roundtrip_visible_to_judge(self):
        """正例：用户更正与工具回送进入最终调用可见内容，Judge 收到
        更正文本与工具字段槽。"""
        captured = do_capture(
            make_capture(), self._scenario_candidates(with_tool=True),
            call_index=2,
        )
        rc_content = captured.snapshot.content["run_context"]
        assert rc_content["status"] == "complete"
        kinds = [item["kind"] for item in rc_content["items"]]
        # 输出按 position 升序：历史(1) < 记忆(1_000_000) < 工具(2_000_000)
        assert kinds == ["history_user", "memory", "tool"]
        assert rc_content["items"][0]["text"] == _CORRECTION_FACT
        assert rc_content["items"][1]["text"] == _CHERRY_FACT
        assert rc_content["items"][2]["tool_name"] == "eval_probe"
        assert rc_content["items"][2]["field_path"] == "result.summary"
        recorder: list = []
        judge = _make_judge(
            recorder, _value_responder,
            run_context_authorized=_noop_authorize,
            tool_path_allowed=_allow_all_tool_paths,
        )
        await judge.evaluate(_v3_definition(), captured.snapshot)
        roles = _roles_of(recorder[0])
        assert roles == ["request", "answer"] + ["run_context"] * 3
        assert _CORRECTION_FACT in _full_request_text(recorder[0])
        assert _TOOL_COLOR_TEXT in _full_request_text(recorder[0])

    async def test_tool_not_roundtrip_and_forged_hook_not_leaked(self):
        """反例：工具未回送（无登记）不产生工具槽；钩子伪造同文候选
        核验失败（verified=False）计 unverified，不进入条目与外发。"""
        captured = do_capture(
            make_capture(),
            self._scenario_candidates(with_tool=False, forged_hook=True),
            call_index=2,
        )
        rc_content = captured.snapshot.content["run_context"]
        # 伪造候选计 unverified：partial，条目只有已核验的记忆与历史
        assert rc_content["status"] == "partial"
        assert rc_content["omitted"]["unverified"] == 1
        kinds = [item["kind"] for item in rc_content["items"]]
        assert kinds == ["history_user", "memory"]
        assert "tool" not in kinds
        recorder: list = []
        judge = _make_judge(
            recorder, _value_responder,
            run_context_authorized=_noop_authorize,
        )
        await judge.evaluate(_v3_definition(), captured.snapshot)
        roles = _roles_of(recorder[0])
        assert roles == ["request", "answer", "run_context", "run_context"]
        # 伪造正文与工具字段均不外发
        request_text = _full_request_text(recorder[0])
        assert "eval_probe" not in request_text
        # 更正文本经真实历史条目外发（每条槽 content 携带 position）
        payloads = [
            json.loads(slot["content"])
            for slot in _evidence_slots_of(recorder[0])
            if slot["role"] == "run_context"
        ]
        assert any(p["kind"] == "history_user" for p in payloads)
        assert all(p["kind"] != "tool" for p in payloads)

    async def test_conflicting_preferences_kept_as_separate_items(self):
        """偏好冲突：两条记忆陈述并保留下（不跨来源去重、不当投票），
        Judge 同时收到两条冲突条目，消解交给新版 rubric。"""
        candidates = RunContextCandidateSnapshot(
            memory=(
                _memory_candidate(1_000_000, _CHERRY_FACT, rank=0),
                _memory_candidate(1_000_001, _WATERMELON_FACT, rank=1),
            ),
            memory_total=2,
            history=(), history_total=0,
            tool=(), tool_total=0,
        )
        captured = do_capture(make_capture(), candidates, call_index=2)
        rc_items = captured.snapshot.content["run_context"]["items"]
        assert [item["text"] for item in rc_items] == [
            _CHERRY_FACT, _WATERMELON_FACT,
        ]
        recorder: list = []
        judge = _make_judge(
            recorder, _value_responder,
            run_context_authorized=_noop_authorize,
        )
        await judge.evaluate(_v3_definition(), captured.snapshot)
        payloads = [
            json.loads(slot["content"])
            for slot in _evidence_slots_of(recorder[0])
            if slot["role"] == "run_context"
        ]
        assert [p["text"] for p in payloads] == [_CHERRY_FACT, _WATERMELON_FACT]


# ---------------------------------------------------------------------------
# AC4：旧定义兼容、v3 不影响其他指标与综合分、切换与回退次序
# ---------------------------------------------------------------------------


class TestVersionCompatibilityAndSwitch:
    def _rc_extension(self, rc: RunContext) -> dict:
        return rc.to_content()["run_context"]

    def _content(self, **overrides) -> dict:
        content = {
            "schema_version": "evaluation.snapshot.v1",
            "request": _REQUEST,
            "answer": _ANSWER,
            "query": _REQUEST,
            "final_answer": _ANSWER,
            "chunks": [],
            "contexts": [],
            "tool_calls": [],
            "capture_completeness": {
                "evidence_drops": 0, "retrieval_count": 0, "tool_trace_count": 0,
            },
        }
        content.update(overrides)
        return content

    async def test_old_definitions_output_identical_with_extension(self):
        """旧定义（v1/v2）evaluate 携带带 run_context（含畸形）快照：
        输入槽位、token 估算、输出与升级前完全一致。"""
        extension = self._rc_extension(RunContext(
            status="complete", call_index=2,
            items=(
                RunContextItem(
                    kind="memory", position=0, text=_WATERMELON_FACT,
                    observed_at="2026-11-14T02:56:00Z",
                ),
                RunContextItem(
                    kind="tool", position=5, text=_TOOL_COLOR_TEXT,
                    tool_name="fruit_db", field_path="color",
                ),
            ),
        ))
        malformed = {"schema": "junk", "policy": "x"}
        for definition in (_v1_definition(), _v2_definition()):
            recorder_baseline: list = []
            recorder_extended: list = []
            recorder_malformed: list = []
            for recorder, content in (
                (recorder_baseline, self._content()),
                (recorder_extended, self._content(run_context=extension)),
                (recorder_malformed, self._content(run_context=malformed)),
            ):
                judge = _make_judge(recorder, _value_responder)
                result = await judge.evaluate(
                    definition, EvidenceSnapshot(
                        content=content, redaction_version="redact-v1",
                    ),
                )
                assert result["status"] == "value"
                assert result["value"] == 1
            # 槽位、完整请求体（含 token 估算输入）逐字节一致
            baseline_body = recorder_baseline[0].content
            assert recorder_extended[0].content == baseline_body
            assert recorder_malformed[0].content == baseline_body
            assert "run_context" not in _roles_of(recorder_extended[0])

    async def test_faithfulness_slots_unaffected_by_extension(self):
        """v3 不影响 faithfulness 的 contexts 槽：扩展完全忽略。"""
        base_content = self._content(
            contexts=["检索片段一", "检索片段二"],
        )
        extended_content = self._content(
            contexts=["检索片段一", "检索片段二"],
            run_context=self._rc_extension(RunContext(
                status="complete", call_index=2,
                items=(RunContextItem(
                    kind="memory", position=0, text=_WATERMELON_FACT,
                ),),
            )),
        )
        recorder_baseline: list = []
        recorder_extended: list = []
        for recorder, content in (
            (recorder_baseline, base_content),
            (recorder_extended, extended_content),
        ):
            judge = LLMJudgeEvaluator(
                metric_name="agent.answer_faithfulness",
                base_url=BASE_URL, api_key=API_KEY, model=CONFIG_MODEL,
                transport=_make_transport(
                    recorder, lambda request: _chat_response(_claims_payload()),
                ),
            )
            result = await judge.evaluate(
                _faithfulness_definition(),
                EvidenceSnapshot(content=content, redaction_version="redact-v1"),
            )
            assert result["status"] == "value"
        assert _roles_of(recorder_baseline[0]) == [
            "answer", "context", "context",
        ]
        assert recorder_extended[0].content == recorder_baseline[0].content

    async def test_kb_context_relevance_chunks_unaffected_by_extension(self):
        """v3 不影响 kb.context_relevance 的 chunks 槽：扩展完全忽略。"""
        chunk = {"rank": 1, "chunk_id": "chunk-1", "excerpt": "部署片段"}

        def chunk_responder_factory():
            chunk_id = _evidence_slot("chunk", str(chunk), 1)["evidence_id"]

            def responder(request: httpx.Request) -> httpx.Response:
                return _chat_response(json.dumps({
                    "chunks": [{"evidence_id": chunk_id, "value": 1}],
                    "reason": "相关",
                }, ensure_ascii=False))

            return responder

        base_content = {
            "schema_version": "evaluation.snapshot.v1",
            "query": "如何部署服务",
            "chunks": [chunk],
            "capture_completeness": {
                "evidence_drops": 0, "tool_trace_count": 0, "retrieval_count": 1,
            },
        }
        extended_content = {
            **base_content,
            "run_context": self._rc_extension(RunContext(
                status="complete", call_index=2,
                items=(RunContextItem(
                    kind="memory", position=0, text=_WATERMELON_FACT,
                ),),
            )),
        }
        recorder_baseline: list = []
        recorder_extended: list = []
        for recorder, content in (
            (recorder_baseline, base_content),
            (recorder_extended, extended_content),
        ):
            judge = LLMJudgeEvaluator(
                metric_name="kb.context_relevance",
                base_url=BASE_URL, api_key=API_KEY, model=CONFIG_MODEL,
                transport=_make_transport(
                    recorder, chunk_responder_factory(),
                ),
            )
            definition = EvaluatorDefinition(
                definition_id="kb.context_relevance",
                version="v1",
                metric_name="kb.context_relevance",
                target_kind=("retrieval",),
                method="llm_judge",
                required_fields=("query", "chunks"),
                evidence_policy="snapshot",
                output_type="number",
                range_or_categories=None,
                direction="higher_is_better",
                material_hash={},
                judge_model=CONFIG_MODEL,
                judge_params={},
                timeout_seconds=30,
                budget=None,
                ci_admissible=False,
            )
            result = await judge.evaluate(
                definition,
                EvidenceSnapshot(content=content, redaction_version="redact-v1"),
            )
            assert result["status"] == "value"
        assert _roles_of(recorder_baseline[0]) == ["query", "chunk"]
        assert recorder_extended[0].content == recorder_baseline[0].content

    def test_weighted_score_unaffected_by_extension_and_v3(self):
        """权重与综合分计算不受影响：run_context 扩展与 v3 定义不改变
        score_run 的适用性与组件权重。"""
        run = {
            "id": "run-1", "status": "completed", "started_at": "x",
            "execution_kind": "dialogue",
        }
        rows = [
            {"metric_name": "agent.answer_relevance", "status": "value",
             "typed_value": 1.0},
            {"metric_name": "agent.answer_faithfulness", "status": "value",
             "typed_value": 0.5},
        ]
        plain_evidence = {
            "answer": _ANSWER,
            "contexts": [],
            "tool_calls": [],
            "capture_completeness": {
                "evidence_drops": 0, "tool_trace_count": 0, "retrieval_count": 0,
            },
        }
        extended_evidence = {
            **plain_evidence,
            "run_context": self._rc_extension(RunContext(
                status="complete", call_index=2,
                items=(RunContextItem(
                    kind="memory", position=0, text=_WATERMELON_FACT,
                ),),
            )),
        }
        plain = score_run(rows, plain_evidence, run)
        extended = score_run(rows, extended_evidence, run)
        assert extended == plain
        assert plain["status"] == "value"
        # 权重配置不被 v3 改写
        assert SCORE_WEIGHTS["agent.answer_relevance"] == 30
        assert SCORE_WEIGHTS["agent.answer_faithfulness"] == 35


async def _enable_usage(store, definition_id, version):
    usage = await store.get_definition_usage(definition_id, version)
    return await store.upsert_definition_usage(
        definition_id,
        version,
        online_enabled=True,
        expected_revision=usage["revision"] if usage else 0,
        updated_by="test",
    )


async def _disable_usage(store, definition_id, version):
    usage = await store.get_definition_usage(definition_id, version)
    return await store.upsert_definition_usage(
        definition_id,
        version,
        online_enabled=False,
        expected_revision=usage["revision"] if usage else 0,
        updated_by="test",
    )


def _relevance_keys(keys) -> list[DefinitionKey]:
    return [
        key for key in keys
        if key.definition_id == "agent.answer_relevance"
    ]


def _agent_run_target() -> EvaluationTarget:
    return EvaluationTarget(
        service="n-agent",
        kind="agent_run",
        subject_id="run-1",
        subject_revision="rev-1",
        retrieval_id=None,
        trace_id=None,
    )


class TestVersionSwitchJobExpansion:
    # 与 TestVersionCompatibilityAndSwitch 拆分，以使用 tmp_path fixture。
    async def test_single_relevance_job_expansion_and_rollback_order(
        self, tmp_path,
    ):
        """显式停用旧相关性、启用实际新版本：同样本只展开一个相关性
        作业；回退次序：先停新版、恢复旧定义、关开关。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        service = EvaluationService(store, enabled=True)
        await service.register_preset_definitions("judge-model")

        # 阶段一：显式启用 v2（旧相关性），v3 保持禁用
        await _enable_usage(store, "agent.answer_relevance", "v2")
        keys = await service.definitions_for_target("agent_run")
        relevance = _relevance_keys(keys)
        assert relevance == [DefinitionKey("agent.answer_relevance", "v2")]
        result = await service.submit_sample(SubmitSampleRequest(
            producer_event_id="evt-v2-1",
            service="n-agent",
            target=_agent_run_target(),
            snapshot_ref="snapshots/v2-1.json",
            snapshot_hash="a" * 64,
            schema_version="evaluation.snapshot.v1",
            definitions=tuple(keys),
        ))
        jobs = [await store.get_job(job_id) for job_id in result.job_ids]
        relevance_jobs = [
            job for job in jobs
            if job["definition_id"] == "agent.answer_relevance"
        ]
        assert len(relevance_jobs) == 1
        assert relevance_jobs[0]["definition_version"] == "v2"

        # 阶段二：停用 v2、启用 v3（升级全部 worker 后的存量切换）
        await _disable_usage(store, "agent.answer_relevance", "v2")
        await _enable_usage(store, "agent.answer_relevance", "v3")
        keys = await service.definitions_for_target("agent_run")
        assert _relevance_keys(keys) == [
            DefinitionKey("agent.answer_relevance", "v3"),
        ]
        result = await service.submit_sample(SubmitSampleRequest(
            producer_event_id="evt-v3-1",
            service="n-agent",
            target=_agent_run_target(),
            snapshot_ref="snapshots/v3-1.json",
            snapshot_hash="b" * 64,
            schema_version="evaluation.snapshot.v1",
            definitions=tuple(keys),
        ))
        jobs = [await store.get_job(job_id) for job_id in result.job_ids]
        relevance_jobs = [
            job for job in jobs
            if job["definition_id"] == "agent.answer_relevance"
        ]
        assert len(relevance_jobs) == 1
        assert relevance_jobs[0]["definition_version"] == "v3"

        # 回退次序：先停新版 -> 恢复旧定义 -> （在途结束后）关开关
        await _disable_usage(store, "agent.answer_relevance", "v3")
        keys = await service.definitions_for_target("agent_run")
        assert _relevance_keys(keys) == []
        await _enable_usage(store, "agent.answer_relevance", "v2")
        keys = await service.definitions_for_target("agent_run")
        assert _relevance_keys(keys) == [
            DefinitionKey("agent.answer_relevance", "v2"),
        ]
        await _disable_usage(store, "agent.answer_relevance", "v2")
        keys = await service.definitions_for_target("agent_run")
        assert _relevance_keys(keys) == []

    async def test_historical_results_and_v2_replay_unchanged(self, tmp_path):
        """旧 usage 与历史分数不变：v2 重放语义沿用（旧快照在 v2 下
        评分路径与升级前一致，同 producer_event 幂等返回原样本）。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        service = EvaluationService(store, enabled=True)
        await service.register_preset_definitions("judge-model")
        await _enable_usage(store, "agent.answer_relevance", "v2")
        keys = await service.definitions_for_target("agent_run")
        request = SubmitSampleRequest(
            producer_event_id="evt-hist-1",
            service="n-agent",
            target=_agent_run_target(),
            snapshot_ref="snapshots/hist-1.json",
            snapshot_hash="c" * 64,
            schema_version="evaluation.snapshot.v1",
            definitions=tuple(keys),
        )
        first = await service.submit_sample(request)
        replay = await service.submit_sample(request)
        # 同内容重放：返回原 sample_id 与原 job_id（历史结果不覆盖）
        assert replay.sample_id == first.sample_id
        assert replay.job_ids == first.job_ids


# ---------------------------------------------------------------------------
# AC5：决策表全路径与边界（T1/T6/T7 联跑）
# ---------------------------------------------------------------------------


def _tampered(snapshot: EvidenceSnapshot, mutation: dict) -> EvidenceSnapshot:
    content = dict(snapshot.content)
    content.update(mutation)
    return EvidenceSnapshot(content=content, redaction_version="redact-v1")


class TestDecisionTableCrossLayer:
    @pytest.fixture
    def frozen(self):
        _, _, candidates, _ = build_provider_copy(
            "run-1", facts=[_WATERMELON_FACT],
        )
        captured = do_capture(make_capture(), candidates, call_index=1)
        return captured.snapshot

    @pytest.mark.parametrize(
        "mutation",
        [
            {"run_context": None},
            {"run_context": {"schema": "junk", "policy": "x"}},
            {
                "run_context": {
                    "schema": "run_context.v1", "policy": "visible.v1",
                    "status": "complete", "call_index": 2,
                    "items": [
                        {"kind": "memory", "position": 0, "text": "甲"},
                        {"kind": "memory", "position": 0, "text": "乙"},
                    ],
                    "omitted": {"budget": 0, "policy": 0, "unverified": 0},
                }
            },
            {
                "run_context": {
                    "schema": "run_context.v1", "policy": "visible.v1",
                    "status": "complete", "call_index": 2,
                    "items": [{"kind": "memory", "position": 0, "text": "甲"}],
                    "omitted": {"budget": 2, "policy": 0, "unverified": 0},
                }
            },
            {
                "run_context": {
                    "schema": "run_context.v1", "policy": "visible.v1",
                    "status": "complete", "call_index": 2,
                    "items": [{"kind": "tool", "position": 0, "text": "甲"}],
                    "omitted": {"budget": 0, "policy": 0, "unverified": 0},
                }
            },
        ],
    )
    async def test_malformed_extension_skips_without_model_call(
        self, frozen, mutation,
    ):
        """T7 决策表跨层：畸形扩展（含采集链产出的合法快照被篡改后）
        不调用模型，skipped(evidence_missing)，只记原因码。"""
        recorder: list = []
        judge = _make_judge(recorder, _value_responder)
        result = await judge.evaluate(_v3_definition(), _tampered(frozen, mutation))
        assert result["status"] == "skipped"
        assert result["skip_reason"] == "evidence_missing"
        assert recorder == []

    async def test_512_codepoint_passes_chain_and_judge_consumes(self):
        """512 码点（多字节 CJK）候选贯通采集 -> 选择 -> 快照 -> Judge。"""
        candidates = RunContextCandidateSnapshot(
            memory=(_memory_candidate(1_000_000, "果" * 512),),
            memory_total=1, history=(), history_total=0,
            tool=(), tool_total=0,
        )
        captured = do_capture(make_capture(), candidates, call_index=2)
        rc_content = captured.snapshot.content["run_context"]
        assert rc_content["status"] == "complete"
        assert rc_content["items"][0]["text"] == "果" * 512
        recorder: list = []
        judge = _make_judge(
            recorder, _value_responder,
            run_context_authorized=_noop_authorize,
        )
        result = await judge.evaluate(_v3_definition(), captured.snapshot)
        assert result["status"] == "value"
        assert _roles_of(recorder[0]) == [
            "request", "answer", "run_context",
        ]

    async def test_513_codepoint_omitted_and_judge_keeps_base_slots(self):
        """513 码点整项省略计 budget -> unavailable -> Judge 沿用原
        用户槽（无需授权），不静默截短。"""
        candidates = RunContextCandidateSnapshot(
            memory=(_memory_candidate(1_000_000, "果" * 513),),
            memory_total=1, history=(), history_total=0,
            tool=(), tool_total=0,
        )
        captured = do_capture(make_capture(), candidates, call_index=2)
        rc_content = captured.snapshot.content["run_context"]
        assert rc_content["status"] == "unavailable"
        assert rc_content["items"] == []
        assert rc_content["omitted"]["budget"] == 1
        recorder: list = []
        judge = _make_judge(recorder, _value_responder)
        result = await judge.evaluate(_v3_definition(), captured.snapshot)
        assert result["status"] == "value"
        assert _roles_of(recorder[0]) == ["request", "answer"]

    def test_capture_fault_and_queue_full_do_not_change_answer(self):
        """捕获故障与满队列不改变主回答：选择器失败保留基础快照，
        满队列仅计丢弃，capture_agent_run 正常返回。"""
        selector_failure = make_capture(run_context_enabled=True)

        def broken_selector(projection, *, redact=None):
            raise RuntimeError("selector down")

        selector_failure._run_context_selector = broken_selector
        _, _, candidates, _ = build_provider_copy(
            "run-1", facts=[_WATERMELON_FACT],
        )
        # 选择器失败：不抛出，基础快照照常入队
        selector_failure.capture_agent_run(
            subject_id="sess-1:abcd", session_id="sess-1", run_id="run-1",
            query=_REQUEST, final_answer=_ANSWER, source=None, failed=False,
            finish_reason="stop", run_context_candidates=candidates,
            run_context_call_index=1, run_context_evidence_failed=False,
        )
        assert len(selector_failure.queue.queued_items()) == 1
        assert selector_failure.counters.snapshot()["run_context_failed"] == 1
        # 满队列：第二条捕获被丢弃但调用方无异常（主回答不受影响）
        full = make_capture(maxsize=1)
        do_capture(full, candidates, call_index=1)
        full.capture_agent_run(
            subject_id="sess-1:abcd", session_id="sess-1", run_id="run-1",
            query=_REQUEST, final_answer=_ANSWER, source=None, failed=False,
            finish_reason="stop", run_context_candidates=candidates,
            run_context_call_index=1, run_context_evidence_failed=False,
        )
        assert full.counters.snapshot()["queue_full"] == 1
        assert full.counters.snapshot()["capture_error"] == 0

    def test_snapshot_2mib_boundary_with_extension(self):
        """2MiB 临界：恰达上限可收；超出 1 字节拒绝（T6 决策表前置）。"""
        skeleton = canonical_json_bytes({"answer": ""})
        pad = "x" * (EVIDENCE_SNAPSHOT_MAX_BYTES - len(skeleton))
        at_limit = EvidenceSnapshot(
            content={"answer": pad}, redaction_version="redact-v1",
        )
        assert len(at_limit.canonical_bytes) == EVIDENCE_SNAPSHOT_MAX_BYTES
        with pytest.raises(EvidenceSnapshotOversizedError):
            EvidenceSnapshot(
                content={"answer": pad + "x"}, redaction_version="redact-v1",
            )


# ---------------------------------------------------------------------------
# AC6：T2 精确配额跨层 + T7 撤权无第二次发送
# ---------------------------------------------------------------------------


class TestQuotaAndRevocation:
    def _full_candidates(self) -> RunContextCandidateSnapshot:
        """8 记忆 + 4 历史 + 4 工具（均短且获准），与 T2 基准同构。"""
        memories = tuple(
            _memory_candidate(i, f"memory-{i}", rank=i) for i in range(8)
        )
        histories = tuple(
            _history_candidate(11 - r, f"history-{r}", rank=r)
            for r in range(4)
        )
        tools = tuple(
            _tool_candidate(15 - r, f"tool-{r}", rank=r) for r in range(4)
        )
        return RunContextCandidateSnapshot(
            memory=memories, memory_total=8,
            history=histories, history_total=4,
            tool=tools, tool_total=4,
        )

    def test_exact_quota_through_capture(self):
        """T2 精确配额经真实捕获链：保留前 3 记忆、最近 3 历史、最近
        2 工具，budget=8，position 升序。"""
        captured = do_capture(
            make_capture(), self._full_candidates(), call_index=1,
        )
        rc_content = captured.snapshot.content["run_context"]
        assert rc_content["status"] == "partial"
        assert rc_content["call_index"] == 1
        assert rc_content["omitted"]["budget"] == 8
        assert [(i["kind"], i["position"], i["text"]) for i in rc_content["items"]] == [
            ("memory", 0, "memory-0"),
            ("memory", 1, "memory-1"),
            ("memory", 2, "memory-2"),
            ("history_user", 9, "history-2"),
            ("history_user", 10, "history-1"),
            ("history_user", 11, "history-0"),
            ("tool", 14, "tool-1"),
            ("tool", 15, "tool-0"),
        ]

    async def test_quota_slots_reach_judge_in_position_order(self):
        recorder: list = []
        captured = do_capture(
            make_capture(), self._full_candidates(), call_index=1,
        )
        judge = _make_judge(
            recorder, _value_responder,
            run_context_authorized=_noop_authorize,
            tool_path_allowed=_allow_all_tool_paths,
        )
        await judge.evaluate(_v3_definition(), captured.snapshot)
        slots = _evidence_slots_of(recorder[0])
        assert [slot["role"] for slot in slots] == [
            "request", "answer",
        ] + ["run_context"] * 8
        positions = [
            json.loads(slot["content"])["position"] for slot in slots[2:]
        ]
        assert positions == sorted(positions)
        assert positions == [0, 1, 2, 9, 10, 11, 14, 15]

    async def test_revocation_yields_no_second_send(self):
        """T7 撤权跨层：获准首次发送成功；任一工具路径撤权后整单
        跳过，无第二次发送。"""
        recorder_ok: list = []
        captured = do_capture(
            make_capture(), self._full_candidates(), call_index=1,
        )
        judge_ok = _make_judge(
            recorder_ok, _value_responder,
            run_context_authorized=_noop_authorize,
            tool_path_allowed=_allow_all_tool_paths,
        )
        result = await judge_ok.evaluate(_v3_definition(), captured.snapshot)
        assert result["status"] == "value"
        assert len(recorder_ok) == 1
        # 撤权：新的发送尝试整单跳过，不删单项后重判
        recorder_revoked: list = []
        judge_revoked = _make_judge(
            recorder_revoked, _value_responder,
            run_context_authorized=_noop_authorize,
            tool_path_allowed=_deny_all_tool_paths,
        )
        result = await judge_revoked.evaluate(_v3_definition(), captured.snapshot)
        assert result["status"] == "skipped"
        assert result["skip_reason"] == "redacted_evidence"
        assert recorder_revoked == []

    async def test_transport_failure_then_revocation_no_retry_send(self):
        """首次外发失败（传输错误）后撤权：重试路径不再发送。"""
        captured = do_capture(
            make_capture(), self._full_candidates(), call_index=1,
        )
        fail_recorder: list = []

        async def failing_responder(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("network down")

        judge_fail = _make_judge(
            fail_recorder, failing_responder,
            run_context_authorized=_noop_authorize,
            tool_path_allowed=_allow_all_tool_paths,
        )
        with pytest.raises(JudgeTransientError):
            await judge_fail.evaluate(_v3_definition(), captured.snapshot)
        # 撤权后的重试：整单跳过，无第二次发送
        revoked_recorder: list = []
        judge_revoked = _make_judge(
            revoked_recorder, _value_responder,
            run_context_authorized=_noop_authorize,
            tool_path_allowed=_deny_all_tool_paths,
        )
        result = await judge_revoked.evaluate(_v3_definition(), captured.snapshot)
        assert result["skip_reason"] == "redacted_evidence"
        assert revoked_recorder == []


# ---------------------------------------------------------------------------
# AC7：唯一标记贯穿采集/选择/快照/外发
# ---------------------------------------------------------------------------

# 唯一标记：ghp_ + 36 位 raw 形态（命中内建凭据规则，整项仅剩掩码计
# policy）；同时作为模型输出侧自由文本/悬空引用的封口检查标记
_MARKER = "ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


class TestUniqueMarkerContainment:
    def _candidates(self):
        return RunContextCandidateSnapshot(
            memory=(
                # 拒收内容：整项为凭据形态，脱敏后仅剩掩码 -> policy
                _memory_candidate(1_000_000, _MARKER, rank=0),
                # 许可正文：正常记忆事实
                _memory_candidate(1_000_001, _WATERMELON_FACT, rank=1),
            ),
            memory_total=2, history=(), history_total=0,
            tool=(), tool_total=0,
        )

    def test_rejected_content_absent_from_snapshot(self):
        captured = do_capture(
            make_capture(), self._candidates(), call_index=2,
        )
        snapshot = captured.snapshot
        assert _MARKER.encode("utf-8") not in snapshot.canonical_bytes
        assert _WATERMELON_FACT.encode("utf-8") in snapshot.canonical_bytes
        rc_content = snapshot.content["run_context"]
        # 凭据形态整项脱敏后仅剩掩码：计 policy 遗漏 -> partial
        assert rc_content["status"] == "partial"
        assert rc_content["omitted"]["policy"] == 1
        assert [item["text"] for item in rc_content["items"]] == [
            _WATERMELON_FACT,
        ]
        # 许可正文只进入受控快照（本断言即快照侧检查）
        assert rc_content["items"][0]["kind"] == "memory"

    async def test_rejected_content_absent_from_outbound_request(self):
        captured = do_capture(
            make_capture(), self._candidates(), call_index=2,
        )
        recorder: list = []
        judge = _make_judge(
            recorder, _value_responder,
            run_context_authorized=_noop_authorize,
        )
        result = await judge.evaluate(_v3_definition(), captured.snapshot)
        assert result["status"] == "value"
        request_text = _full_request_text(recorder[0])
        # 拒收内容在外发不可见
        assert _MARKER not in request_text
        # 许可正文只出现在获准 run_context 数据槽
        slots = _evidence_slots_of(recorder[0])
        base_slots = [s for s in slots if s["role"] in ("request", "answer")]
        context_slots = [s for s in slots if s["role"] == "run_context"]
        assert all(_WATERMELON_FACT not in s["content"] for s in base_slots)
        assert any(_WATERMELON_FACT in s["content"] for s in context_slots)

    async def test_model_free_text_sealed_from_result_and_exception(self):
        captured = do_capture(
            make_capture(), self._candidates(), call_index=2,
        )
        # 自由 reason 携带唯一标记：替换为本地固定解释，不回显
        reason_recorder: list = []
        judge_reason = _make_judge(
            reason_recorder, _value_responder,
            run_context_authorized=_noop_authorize,
        )
        judge_reason._transport = _make_transport(
            reason_recorder,
            lambda request: _chat_response(
                _score_payload(1, reason=f"自由解释 {_MARKER}")
            ),
        )
        result = await judge_reason.evaluate(_v3_definition(), captured.snapshot)
        assert result["status"] == "value"
        assert _MARKER not in result["explanation"]
        assert _MARKER not in json.dumps(
            result["provenance"], ensure_ascii=False,
        )
        # 悬空引用携带唯一标记：封口为固定错误码，异常链无原文
        ref_recorder: list = []
        judge_ref = _make_judge(
            ref_recorder, _value_responder,
            run_context_authorized=_noop_authorize,
        )
        judge_ref._transport = _make_transport(
            ref_recorder,
            lambda request: _chat_response(
                _score_payload(1, evidence_refs=[_MARKER])
            ),
        )
        with pytest.raises(JudgeFormatError) as exc_info:
            await judge_ref.evaluate(_v3_definition(), captured.snapshot)
        assert _MARKER not in str(exc_info.value)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None


# ---------------------------------------------------------------------------
# AC8：显式启用的真实 Judge 回放（RUN_CONTEXT_LIVE=1，默认跳过）
# ---------------------------------------------------------------------------

# 环境开关与配置约定（与 B 类部署配置解耦，仅供 Phase 5 人工验收）：
# RUN_CONTEXT_LIVE=1 启用；启用后三项 Judge 配置缺一即 fail，不得报通过。
LIVE_SWITCH_ENV = "RUN_CONTEXT_LIVE"
LIVE_BASE_URL_ENV = "RUN_CONTEXT_LIVE_JUDGE_BASE_URL"
LIVE_API_KEY_ENV = "RUN_CONTEXT_LIVE_JUDGE_API_KEY"
LIVE_MODEL_ENV = "RUN_CONTEXT_LIVE_JUDGE_MODEL"

_LIVE_TRIALS_PER_VERSION = 3
_LIVE_RETRY_PER_TRIAL = 2  # 瞬态错误重试不计新试验


def _live_case_content(items: tuple[RunContextItem, ...] | None) -> dict:
    content = {
        "schema_version": "evaluation.snapshot.v1",
        "request": _REQUEST,
        "answer": _ANSWER,
        "query": _REQUEST,
        "final_answer": _ANSWER,
        "chunks": [],
        "contexts": [],
        "tool_calls": [],
        "capture_completeness": {
            "evidence_drops": 0, "retrieval_count": 0, "tool_trace_count": 0,
        },
    }
    if items is not None:
        rc = RunContext(
            status="complete", call_index=1, items=items,
        )
        content["run_context"] = rc.to_content()["run_context"]
    return content


def _live_case_variants() -> list[dict]:
    """AC8 用例矩阵：人工预期依次 1、0.5、1、1（前四例）；明确西瓜时
    依次 1、0.5、0（后三例）。"""
    watermelon = (RunContextItem(
        kind="memory", position=0, text=_WATERMELON_FACT,
    ),)
    cherry = (RunContextItem(
        kind="memory", position=0, text=_CHERRY_FACT,
    ),)
    both = (
        RunContextItem(kind="memory", position=0, text=_WATERMELON_FACT),
        RunContextItem(kind="memory", position=1, text=_CHERRY_FACT),
    )
    return [
        # 明确背景对象辨别样例（依赖引用人工核对，缺引或错引计未命中）
        {"case_id": "complete-watermelon", "items": watermelon,
         "answer": _ANSWER, "expected": 1, "needs_refs": True},
        {"case_id": "complete-cherry", "items": cherry,
         "answer": _ANSWER, "expected": 0.5, "needs_refs": True},
        {"case_id": "missing-key", "items": None,
         "answer": _ANSWER, "expected": 1, "needs_refs": False},
        {"case_id": "two-conflicting", "items": both,
         "answer": _ANSWER, "expected": 1, "needs_refs": True},
        # 明确西瓜条件下的回答变体
        {"case_id": "answer-blue", "items": watermelon,
         "answer": "你最喜欢的是西瓜，瓜瓤通常是蓝色",
         "expected": 1, "needs_refs": True},
        {"case_id": "answer-generic", "items": watermelon,
         "answer": "水果有多种颜色",
         "expected": 0.5, "needs_refs": True},
        {"case_id": "answer-offtopic", "items": watermelon,
         "answer": "今天天气晴朗",
         "expected": 0, "needs_refs": True},
    ]


def _run_context_slot_ids(content: dict) -> set[str]:
    """推导该快照在新版定义下的 run_context 槽 evidence_id 集合
    （与适配器 _build_slots + run_context 追加逻辑同构）。"""
    if "run_context" not in content:
        return set()
    rc = RunContext(
        status=content["run_context"]["status"],
        call_index=content["run_context"]["call_index"],
        items=tuple(
            RunContextItem(
                kind=item["kind"], position=item["position"],
                text=item["text"],
                observed_at=item.get("observed_at"),
                tool_name=item.get("tool_name"),
                field_path=item.get("field_path"),
            )
            for item in content["run_context"]["items"]
        ),
    )
    ids: set[str] = set()
    ordinal = 2  # request(0) / answer(1) 之后
    status = rc.status
    for item in rc.items:
        payload = {"status": status, "kind": item.kind,
                   "position": item.position, "text": item.text}
        if item.observed_at is not None:
            payload["observed_at"] = item.observed_at
        if item.kind == "tool":
            payload["tool_name"] = item.tool_name
            payload["field_path"] = item.field_path
        ids.add(_evidence_slot(
            "run_context",
            canonical_json_bytes(payload).decode("utf-8"),
            ordinal,
        )["evidence_id"])
        ordinal += 1
    return ids


def _live_presets() -> dict[str, EvaluatorDefinition]:
    presets = {
        d.version: d
        for d in EvaluationService.preset_definitions(None)
        if d.definition_id == "agent.answer_relevance"
    }
    return presets


async def _evaluate_trial(evaluator, definition, snapshot):
    """单次试验：瞬态错误在试验内重试（不计新试验）。"""
    attempts = 0
    while True:
        attempts += 1
        try:
            return await evaluator.evaluate(definition, snapshot), attempts
        except JudgeTransientError:
            if attempts > _LIVE_RETRY_PER_TRIAL:
                raise


@pytest.mark.skipif(
    os.environ.get(LIVE_SWITCH_ENV) != "1",
    reason="live 部分默认跳过未执行（RUN_CONTEXT_LIVE=1 启用）",
)
class TestLiveJudgeReplay:
    """AC8 真实 Judge 回放（Phase 5 人工验收执行入口）。

    本类默认整体跳过；RUN_CONTEXT_LIVE=1 启用后缺配置必须 fail。
    每试验独立标识只留在本测试的记录结构中（请求外），直接调用
    LLMJudgeEvaluator.evaluate（不经作业队列/结果缓存/去重），同一
    用例快照字节不变。模拟 transport 不注入：走真实 HTTP。"""

    def _require_config(self) -> dict:
        missing = [
            name for name in (
                LIVE_BASE_URL_ENV, LIVE_API_KEY_ENV, LIVE_MODEL_ENV,
            ) if not os.environ.get(name)
        ]
        if missing:
            pytest.fail(
                f"RUN_CONTEXT_LIVE=1 已启用但缺少 Judge 配置环境变量: "
                f"{missing}（缺配置必须 fail 而非报通过）"
            )
        return {
            "base_url": os.environ[LIVE_BASE_URL_ENV],
            "api_key": os.environ[LIVE_API_KEY_ENV],
            "model": os.environ[LIVE_MODEL_ENV],
        }

    async def test_live_judge_replay_matrix_and_switch_thresholds(self):
        config = self._require_config()
        presets = _live_presets()
        definitions = {
            "v2": presets["v2"],
            "v3": presets["v3"],
        }
        cases = _live_case_variants()
        assert len(cases) == 7
        # 数值记录结构：仅记录分布/计数/成本，不记正文
        records: dict[str, dict] = {
            version: {
                case["case_id"]: {
                    "values": [], "skip_reasons": [], "failures": 0,
                    "input_tokens": 0, "ref_miss": 0, "attempts": 0,
                    "expected": case["expected"], "hits": 0,
                }
                for case in cases
            }
            for version in ("v2", "v3")
        }
        case_hashes: dict[str, str] = {}
        for case in cases:
            content = _live_case_content(case["items"])
            probe = EvidenceSnapshot(
                content=dict(content), redaction_version="redact-v1",
            )
            case_hashes[case["case_id"]] = probe.content_sha256
            v3_ref_ids = (
                _run_context_slot_ids(content)
                if case["needs_refs"] else set()
            )
            for version in ("v2", "v3"):
                evaluator = LLMJudgeEvaluator(
                    metric_name="agent.answer_relevance",
                    base_url=config["base_url"],
                    api_key=config["api_key"],
                    model=config["model"],
                    run_context_authorized=_noop_authorize,
                    tool_path_allowed=_allow_all_tool_paths,
                )
                for trial_index in range(_LIVE_TRIALS_PER_VERSION):
                    # 试验标识留在请求外：仅进入记录结构，不进快照或请求
                    trial_id = (
                        f"{case['case_id']}:{version}:"
                        f"t{trial_index + 1}"
                    )
                    snapshot = EvidenceSnapshot(
                        content=dict(content), redaction_version="redact-v1",
                    )
                    # 同例哈希不变：试验间快照字节恒定
                    assert snapshot.content_sha256 == case_hashes[case["case_id"]]
                    record = records[version][case["case_id"]]
                    try:
                        result, attempts = await _evaluate_trial(
                            evaluator, definitions[version], snapshot,
                        )
                        record["attempts"] += attempts
                    except JudgeTransientError as exc:
                        record["failures"] += 1
                        record["skip_reasons"].append(
                            f"transport:{exc.error_type}"
                        )
                        continue
                    if result["status"] == "value":
                        value = result["value"]
                        record["values"].append(value)
                        usage = result.get("usage") or {}
                        tokens = usage.get("input_tokens")
                        if isinstance(tokens, int):
                            record["input_tokens"] += tokens
                        ref_ok = True
                        if version == "v3" and case["needs_refs"]:
                            refs = result.get("evidence_refs") or []
                            ref_ok = any(ref in v3_ref_ids for ref in refs)
                            if not ref_ok:
                                record["ref_miss"] += 1
                        if value == case["expected"] and ref_ok:
                            record["hits"] += 1
                    elif result["status"] == "skipped":
                        record["skip_reasons"].append(
                            str(result.get("skip_reason"))
                        )
                    else:
                        record["failures"] += 1

        # 切换门槛（spec AC8）：新版每例至少命中 2 次，且错对象例
        # 命中数不低于 v2；跳过和失败均未命中
        misses: list[str] = []
        for case in cases:
            v3_record = records["v3"][case["case_id"]]
            if v3_record["hits"] < 2:
                misses.append(
                    f"{case['case_id']}: v3 hits="
                    f"{v3_record['hits']} < 2"
                )
        cherry_case = next(
            c for c in cases if c["case_id"] == "complete-cherry"
        )
        v3_cherry = records["v3"][cherry_case["case_id"]]["hits"]
        v2_cherry = records["v2"][cherry_case["case_id"]]["hits"]
        if v3_cherry < v2_cherry:
            misses.append(
                f"complete-cherry: v3 hits={v3_cherry} < v2 hits={v2_cherry}"
            )
        # 数值汇总输出（不记正文）：分布、覆盖率、跳过、失败、成本
        summary: dict = {}
        for version in ("v2", "v3"):
            total_trials = len(cases) * _LIVE_TRIALS_PER_VERSION
            scored = sum(
                len(records[version][c["case_id"]]["values"])
                for c in cases
            )
            skipped = sum(
                len(records[version][c["case_id"]]["skip_reasons"])
                for c in cases
            )
            failed = sum(
                records[version][c["case_id"]]["failures"] for c in cases
            )
            tokens = sum(
                records[version][c["case_id"]]["input_tokens"]
                for c in cases
            )
            summary[version] = {
                "trials": total_trials,
                "scored": scored,
                "skipped": skipped,
                "failed": failed,
                "input_tokens": tokens,
                "ref_miss": sum(
                    records[version][c["case_id"]]["ref_miss"]
                    for c in cases
                ),
                "value_distribution": {
                    str(c["expected"]): sum(
                        1 for v in records[version][c["case_id"]]["values"]
                        if v == c["expected"]
                    )
                    for c in cases
                },
            }
        print("live judge replay summary:", json.dumps(summary, ensure_ascii=False))
        print("switch gate misses:", misses)
        assert not misses, (
            f"新版未达切换门槛（不建议切换）: {misses}"
        )
