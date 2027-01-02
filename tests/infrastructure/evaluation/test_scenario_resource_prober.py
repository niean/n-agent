"""场景资源未知归属回查端口（spec 6.1，只查不建）反例与纪律测试。

覆盖：
- acp_process：进程已退出/PID 复用 -> 未命中（活跃资源已不存在）；
  进程仍在且启动时刻匹配 -> 命中（external_id 回填，释放走身份停止）；
  身份缺失/非法 -> 异常（fail-closed manual_attention）。
- cli_conversation：Gateway 会话链接命中 -> 回填 session id；零链接 ->
  确认未创建；引用缺失/端口未接线 -> 异常。
- session：会话存在性回查命中/未命中；external_id 缺失 -> 异常。
- memory_binding：定位命中/未命中；身份非法/端口未接线 -> 异常。
- 未实现资源类型 -> 异常（不猜、不伪装成未创建）。
"""
import asyncio

import pytest

from app.domain.evaluation.scenario_resources import ResourceIntent
from app.infrastructure.evaluation.scenario_adapters import (
    ScenarioResourceProber,
)


def _intent(**overrides) -> ResourceIntent:
    base = dict(
        business_key="exec-1:case-a:session:label",
        execution_id="exec-1",
        case_id="case-a",
        resource_kind="session",
        release_rule="release_active_resources",
        retention_rule="retain_evidence_default",
    )
    base.update(overrides)
    return ResourceIntent(**base)


def _probe(prober, intent):
    return asyncio.run(prober.probe(intent))


def test_acp_process_dead_pid_resolves_uncreated():
    prober = ScenarioResourceProber(alive=lambda pid: None)
    assert _probe(prober, _intent(
        resource_kind="acp_process",
        process_identity="pid=1293:start=1798895147.257",
    )) is None


def test_acp_process_reused_pid_resolves_uncreated():
    # PID 复用：启动时刻不匹配 -> 原进程已退出，不误判为存活
    prober = ScenarioResourceProber(alive=lambda pid: 999.0)
    assert _probe(prober, _intent(
        resource_kind="acp_process",
        process_identity="pid=1293:start=1798895147.257",
    )) is None


def test_acp_process_alive_resolves_owned_with_pid_identity():
    prober = ScenarioResourceProber(alive=lambda pid: 1798895147.5)
    finding = _probe(prober, _intent(
        resource_kind="acp_process",
        process_identity="pid=1293:start=1798895147.257",
        ref="eval-experiment-e1-acp-weather-chat-r0-a0",
    ))
    assert finding == {
        "external_id": "pid-1293",
        "ref": "eval-experiment-e1-acp-weather-chat-r0-a0",
    }


def test_acp_process_invalid_identity_raises():
    # domain 已强制 acp_process intent 携带合法身份；回查端口对直接注入
    # 的非法形状（如历史账目脏数据）仍兜底拒绝（manual_attention），
    # 不猜、不误杀
    class _RawIntent:
        resource_kind = "acp_process"
        process_identity = "junk"
        ref = None

    prober = ScenarioResourceProber(alive=lambda pid: 1.0)
    with pytest.raises(RuntimeError):
        _probe(prober, _RawIntent())


def test_cli_conversation_links_hit_backfills_session_id():
    async def reader(conversation_id):
        assert conversation_id == "eval-experiment-e1-cli-weather-chat-r0-a0"
        return ["sess-abc"]

    prober = ScenarioResourceProber(cli_links_reader=reader)
    finding = _probe(prober, _intent(
        resource_kind="cli_conversation",
        ref="eval-experiment-e1-cli-weather-chat-r0-a0",
    ))
    assert finding == {
        "external_id": "sess-abc",
        "ref": "eval-experiment-e1-cli-weather-chat-r0-a0",
    }


def test_cli_conversation_no_links_resolves_uncreated():
    async def reader(conversation_id):
        return []

    prober = ScenarioResourceProber(cli_links_reader=reader)
    assert _probe(prober, _intent(
        resource_kind="cli_conversation", ref="conv-1",
    )) is None


def test_cli_conversation_missing_ref_or_port_raises():
    prober = ScenarioResourceProber(cli_links_reader=lambda cid: [])
    with pytest.raises(RuntimeError):
        _probe(prober, _intent(resource_kind="cli_conversation", ref=None))
    unwired = ScenarioResourceProber()
    with pytest.raises(RuntimeError):
        _probe(unwired, _intent(resource_kind="cli_conversation", ref="conv-1"))


def test_session_hit_and_miss():
    prober = ScenarioResourceProber(session_reader=lambda sid: sid == "sess-1")
    assert _probe(prober, _intent(
        resource_kind="session", external_id="sess-1", ref="turn-1",
    )) == {"external_id": "sess-1", "ref": "turn-1"}
    assert _probe(prober, _intent(
        resource_kind="session", external_id="sess-gone", ref=None,
    )) is None
    with pytest.raises(RuntimeError):
        _probe(prober, _intent(resource_kind="session", external_id=None))


def test_memory_binding_hit_and_miss():
    def locator(session_id, alias):
        return f"eval-safe-{alias}" if session_id == "sess-1" else None

    prober = ScenarioResourceProber(memory_locator=locator)
    assert _probe(prober, _intent(
        resource_kind="memory_binding",
        external_id="sess-1|file_1",
    )) == {"external_id": "sess-1|file_1", "ref": "eval-safe-file_1"}
    assert _probe(prober, _intent(
        resource_kind="memory_binding",
        external_id="sess-2|mem0-e2e-test",
    )) is None
    with pytest.raises(RuntimeError):
        _probe(prober, _intent(
            resource_kind="memory_binding", external_id="no-separator",
        ))


def test_memory_binding_unwired_port_raises():
    prober = ScenarioResourceProber()
    with pytest.raises(RuntimeError):
        _probe(prober, _intent(
            resource_kind="memory_binding", external_id="sess-1|file_1",
        ))


def test_unknown_resource_kind_raises_instead_of_guessing():
    prober = ScenarioResourceProber(
        cli_links_reader=lambda cid: [],
        session_reader=lambda sid: False,
        memory_locator=lambda s, a: None,
        alive=lambda pid: None,
    )
    with pytest.raises(RuntimeError):
        _probe(prober, _intent(resource_kind="artifact", external_id="art-1"))
