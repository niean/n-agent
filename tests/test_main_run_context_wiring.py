"""T9: run_context 配置开关与组合根接线测试（spec-261214）。

覆盖 plan T9 S1：
- B 类开关 evaluation_run_context_enabled 默认 True，env
  N_AGENT_EVALUATION_RUN_CONTEXT_ENABLED=true 时为 True（pydantic-settings
  既有布尔解析）；
- 默认关闭或 evaluation_enabled=False 时不建立来源副本（收集器/作用域
  缺省，零开销），已冻结有槽内容不得降级外发（Judge 部署级授权来源
  恒注入，开关关闭时返回 False -> redacted_evidence 跳过）；
- 开启时 capture、共享收集器和 JUDGE_EVALUATOR_FACTORIES 各实例获得
  相同授权来源（单一闭包）；来源拒绝（撤权）、捕获关闭（C 类总闸）
  和记忆禁读（cross-session 读权限沿用 settings）均不扩大权限；
- 可变授权读取器模拟在途撤权：闭包逐次读取当前 settings 值，每次
  发送重新读取；B 类配置按部署生效，不假定环境变量热加载；
- 工具字段白名单：生产组合根不注册任何工具
  （TOOL_RESULT_FIELD_ALLOWLIST 保持空），谓词对空白名单 fail-closed。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from app.application.run_context_projection import TOOL_RESULT_FIELD_ALLOWLIST
from app.config import Settings
from app.main import build_application_services


def _settings(
    tmp_path: Path,
    *,
    evaluation_enabled: bool = True,
    **overrides,
) -> Settings:
    skills_root = tmp_path / "skills"
    skills_root.mkdir(exist_ok=True)
    kwargs = dict(
        provider_base_url="",
        provider_api_key="",
        provider_model="",
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        skills_root=str(skills_root),
        scheduler_enabled=False,
        feishu_enabled=False,
        artifacts_enabled=False,
        evaluation_enabled=evaluation_enabled,
        evaluation_ledger_path=str(tmp_path / "evaluations.db"),
        evaluation_snapshots_root=str(tmp_path / "evaluation_snapshots"),
    )
    kwargs.update(overrides)
    return Settings(**kwargs)


def _evaluators(services) -> dict:
    return services.evaluation_worker._evaluator._by_metric


def _runner(services):
    return services.chat_service.graph_runner


# ---------------------------------------------------------------------------
# 配置：B 类开关默认值与 env 解析
# ---------------------------------------------------------------------------


def test_run_context_switch_default_true(monkeypatch):
    monkeypatch.delenv(
        "N_AGENT_EVALUATION_RUN_CONTEXT_ENABLED", raising=False
    )
    settings = Settings(_env_file=None)
    assert settings.evaluation_run_context_enabled is True


def test_run_context_switch_env_true(monkeypatch):
    monkeypatch.setenv("N_AGENT_EVALUATION_RUN_CONTEXT_ENABLED", "true")
    settings = Settings(_env_file=None)
    assert settings.evaluation_run_context_enabled is True


# ---------------------------------------------------------------------------
# 默认关闭 / 评估子域未装配：不建立来源副本
# ---------------------------------------------------------------------------


def test_switch_off_builds_no_source_copy(tmp_path: Path):
    """开关显式关闭（默认已开启）：评估子域装配但收集器/作用域缺省
    （零开销）；Judge 部署级授权来源仍注入（读取当前开关值返回
    False）——已冻结有槽快照按 redacted_evidence 跳过，不降级外发。"""
    services = build_application_services(
        _settings(tmp_path, evaluation_run_context_enabled=False)
    )
    capture = services.evaluation_capture
    runner = _runner(services)
    assert capture._run_context_enabled is False
    assert runner._run_context_enabled is False
    assert runner._run_context_collector is None
    assert runner.context_service.run_context_collector is None
    # 已冻结有槽内容不得降级外发：部署级授权来源恒注入且当前拒绝
    # （按明确 metric 名取键，不依赖 dict 迭代顺序）
    authorized = _evaluators(services)[
        "agent.answer_relevance"
    ]._run_context_authorized
    assert authorized is not None
    assert asyncio.run(authorized()) is False


def test_evaluation_disabled_builds_no_source_copy(tmp_path: Path):
    """B 类开关显式开启但评估总闸关闭：子域未装配，来源副本同样不
    建立（不引用未初始化变量，业务链路无捕获注入）。"""
    subdir = tmp_path / "eval-off"
    subdir.mkdir()
    services = build_application_services(
        _settings(
            subdir,
            evaluation_enabled=False,
            evaluation_run_context_enabled=True,
        )
    )
    assert services.evaluation_capture is None
    runner = _runner(services)
    assert runner._run_context_enabled is False
    assert runner._run_context_collector is None
    assert runner.context_service.run_context_collector is None
    assert runner.evaluation_capture is None


# ---------------------------------------------------------------------------
# 开启：单一授权来源共享
# ---------------------------------------------------------------------------


def test_switch_on_single_authorization_source_shared(tmp_path: Path):
    services = build_application_services(
        _settings(tmp_path, evaluation_run_context_enabled=True)
    )
    capture = services.evaluation_capture
    runner = _runner(services)
    assert capture._run_context_enabled is True
    assert runner._run_context_enabled is True
    collector = runner._run_context_collector
    assert collector is not None
    # ContextService 与 AgentGraphRunner 共享同一收集器
    assert runner.context_service.run_context_collector is collector
    # 共享组合根脱敏器（capture 与 runner 同一 LogSanitizer 实例方法）
    assert runner._run_context_redactor is capture._redactor
    # Judge 各实例获得同一部署级授权来源（单一闭包）
    evaluators = _evaluators(services)
    auths = [e._run_context_authorized for e in evaluators.values()]
    assert all(a is not None for a in auths)
    assert len({id(a) for a in auths}) == 1
    assert asyncio.run(auths[0]()) is True
    # 工具路径许可谓词注入（生产空白名单）
    assert all(e._tool_path_allowed is not None for e in evaluators.values())


def test_capture_closed_does_not_widen_permission(tmp_path: Path):
    """C 类捕获总闸关闭（默认）：run_context 开启也不产生快照——
    捕获关闭不扩大权限（采样策略 None，来源副本仅冻结于获准快照）。"""
    services = build_application_services(
        _settings(tmp_path, evaluation_run_context_enabled=True)
    )
    capture = services.evaluation_capture
    assert capture._run_context_enabled is True
    assert capture._current_policy() is None


def test_memory_read_permission_not_widened(tmp_path: Path):
    """记忆禁读不扩大权限：run_context 接线不改变运行时记忆读权限
    （cross-session 读权限仍逐字沿用 B 类 settings，默认关闭）。"""
    services = build_application_services(
        _settings(tmp_path, evaluation_run_context_enabled=True)
    )
    runtime_memory = _runner(services)._runtime_memory
    assert runtime_memory._cross_session_read_enabled is (
        services.settings.memory_cross_session_read_enabled
    )
    assert services.settings.memory_cross_session_read_enabled is False


# ---------------------------------------------------------------------------
# 在途撤权：授权逐次重读
# ---------------------------------------------------------------------------


def test_authorization_reread_per_send_supports_revocation(tmp_path: Path):
    """可变授权读取器模拟在途撤权：授权闭包逐次读取当前 settings
    值，每次发送（evaluate 前部署级检查）重新执行；B 类配置按部署
    生效，不假定环境变量热加载（撤权经 settings 对象模拟）。"""
    services = build_application_services(
        _settings(tmp_path, evaluation_run_context_enabled=True)
    )
    evaluator = next(iter(_evaluators(services).values()))
    assert asyncio.run(evaluator._run_context_authorized()) is True
    # 撤权：同一闭包下次读取返回 False（不扩大权限）
    services.settings.evaluation_run_context_enabled = False
    assert asyncio.run(evaluator._run_context_authorized()) is False


# ---------------------------------------------------------------------------
# 工具字段白名单：生产组合根不注册任何工具
# ---------------------------------------------------------------------------


def test_production_tool_allowlist_empty_and_predicate_fail_closed(
    tmp_path: Path,
):
    before = dict(TOOL_RESULT_FIELD_ALLOWLIST)
    services = build_application_services(
        _settings(tmp_path, evaluation_run_context_enabled=True)
    )
    # 组合根装配不注册任何工具字段（白名单保持空）
    assert TOOL_RESULT_FIELD_ALLOWLIST == before == {}
    # 空白名单：许可谓词 fail-closed，任意工具/路径一律拒绝
    evaluator = next(iter(_evaluators(services).values()))
    assert evaluator._tool_path_allowed("eval_probe", "result.text") is False
    assert evaluator._tool_path_allowed("any_tool", "any.path") is False
