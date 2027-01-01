"""T11: 组合根证据闭环装配测试（plan T11，spec-261216 组件 2/3）。

覆盖 plan T11 S1：
- B 类默认（evaluation_vision_enabled/evaluation_task_terminal_enabled 均
  False）：vision 出站与终态循环不装配，但清理与降级报告仍接线
  （image store -> capture/deletion/evidence sweep、judge fail-closed）；
- 视觉开启：judge image_loader/image_status_loader、worker 视觉价格上界
  与受控副本早期释放接线；
- 终态开启：EvaluationTaskTerminalService 端口适配（task_reader /
  manifest_reader 复合 / artifact_port / store / constraints）+ lifespan
  生命周期 + 终态通知经 TaskNotifier 复合适配器；
- EvaluationTaskLinkageListener 注入 TaskService（task_created_listener）；
- 部分启动失败 fail-fast（非法密钥 / 终态依赖子域缺失）；
- Langfuse 四项全空 -> sink 关闭；完整启用闭环全绿。
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.application.evaluation_image_store import (
    EvaluationImageStore,
    resolve_image_copy_key,
)
from app.application.evaluation_task_linkage import (
    EvaluationTaskLinkageListener,
)
from app.application.evaluation_task_terminal import (
    EvaluationTaskTerminalService,
)
from app.config import Settings
from app.domain.task import TaskArtifact
from app.infrastructure.task.outbound import TaskOutboundDelivery
from app.main import (
    _EvaluationTerminalManifestReader,
    _EvaluationTaskTerminalNotifyAdapter,
    build_application_services,
    create_app,
    evaluation_capture_runtime,
)


@pytest.mark.asyncio
async def test_terminal_manifest_waits_for_artifact_registration():
    class Source:
        async def task_terminal_manifest(self, task_id):
            return {"completion_reported": True, "run_id": 7, "artifacts": []}

    class Registry:
        events = [SimpleNamespace(kind="finished", run_id=7, payload={
            "outcome": "completed", "artifact_registration_pending": True,
            "traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01",
        })]

        async def list_events_tail(self, task_id, limit):
            return self.events

    registry = Registry()
    reader = _EvaluationTerminalManifestReader(Source(), registry)
    assert await reader.load("t1") is None
    registry.events.insert(0, SimpleNamespace(
        kind="artifact_registration_finished", run_id=7, payload={},
    ))
    manifest = await reader.load("t1")
    assert manifest["completion_reported"]
    assert manifest["traceparent"] == registry.events[1].payload["traceparent"]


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
        evaluation_ledger_path=str(tmp_path / "evaluations.db"),
        evaluation_snapshots_root=str(tmp_path / "evaluation_snapshots"),
        evaluation_producer_token="tok-n-kb",
        evaluation_enabled=evaluation_enabled,
    )
    kwargs.update(overrides)
    return Settings(**kwargs)


def _judge_evaluators(services) -> list:
    dispatch = services.evaluation_worker._evaluator
    return list(dispatch._by_metric.values())


# ---------------------------------------------------------------------------
# B 类默认：vision/terminal 均不装配，清理与降级报告仍接线
# ---------------------------------------------------------------------------


def test_defaults_wire_image_store_cleanup_and_fail_closed_judge(
    tmp_path: Path,
):
    """默认（vision/terminal 关）：image store 照常装配（清理与降级报告
    闭环仍在），capture/deletion/evidence sweep 接同一实例；judge 视觉
    缝缺省（fail-closed：vision 分支一律 policy_denied）；worker 无视觉
    价格上界；终态服务不装配；服务照常启动。"""
    services = build_application_services(_settings(tmp_path))
    store = services.evaluation_image_store
    assert isinstance(store, EvaluationImageStore)
    # capture / deletion / evidence sweep 接同一副本存储（T9 清理闭环）
    assert services.evaluation_capture.image_store is store
    assert services.evaluation_deletion_service._image_store is store
    assert services.evaluation_evidence_store._image_store is store
    # judge 视觉缝缺省：无 image_loader / image_status_loader（出站拒绝）
    for evaluator in _judge_evaluators(services):
        assert evaluator._image_loader is None
        assert evaluator._image_status_loader is None
    # worker：无视觉价格上界；受控副本早期释放仍接线（vision 作业门在
    # worker 内部，默认关闭时无 vision 作业，releaser 零行为）
    assert services.evaluation_worker._vision_price_provider is None
    # 四条件授权门接线：vision 作业在价格门前消费同一门，部署关闭时报
    # capability_disabled 而非 price_unknown
    assert services.evaluation_worker._vision_authorized is not None
    assert services.evaluation_worker._image_copy_releaser is not None
    # 终态循环不装配
    assert services.evaluation_task_terminal_service is None
    # 计数单源：worker / 终态 / 副本存储与 capture 共用同一计数器
    counters = services.evaluation_capture.counters
    assert services.evaluation_worker._counters is counters
    assert store._counters is counters


@pytest.mark.asyncio
async def test_worker_vision_gate_wired_defaults_capability_disabled(
    tmp_path: Path,
):
    """默认（B 类 vision 关闭）：worker 授权门与 Judge 同源，返回
    capability_disabled（verify 5.2 降级码）。"""
    services = build_application_services(
        _settings(tmp_path, evaluation_capture_enabled=True)
    )
    verdict = await services.evaluation_worker._vision_authorized()
    assert verdict[0] is False
    assert verdict[1] == "capability_disabled"


def test_defaults_app_boots(tmp_path: Path):
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        assert client.get("/health").status_code in (200, 503)


def test_langfuse_four_fields_empty_sink_disabled(tmp_path: Path):
    """Langfuse 四项全空 -> sink 不装配、投递 worker 不装配（既有行为
    钉死）。"""
    services = build_application_services(_settings(tmp_path))
    assert services.evaluation_langfuse_sink is None
    assert services.evaluation_delivery_worker is None


# ---------------------------------------------------------------------------
# 视觉开启：judge / worker 视觉缝接线
# ---------------------------------------------------------------------------


def test_vision_enabled_wires_judge_loaders_and_price(tmp_path: Path):
    services = build_application_services(
        _settings(tmp_path, evaluation_vision_enabled=True)
    )
    store = services.evaluation_image_store
    for evaluator in _judge_evaluators(services):
        assert evaluator._image_loader is not None
        assert evaluator._image_loader.__self__ is store
        assert evaluator._image_status_loader is not None
        assert evaluator._image_status_loader.__self__ is store
    worker = services.evaluation_worker
    assert worker._vision_price_provider is not None
    # 价格上界必须是正的有限值（视觉作业无已知上界不预留即跳过）
    price = worker._vision_price_provider()
    assert price is not None and price > 0
    assert worker._image_copy_releaser is not None


# ---------------------------------------------------------------------------
# 缺陷 5（P1）：授权与出站目标同源（vision_authorized 返回冻结供给三元组）
# ---------------------------------------------------------------------------


def _relevance_judge(services):
    return next(
        e for e in _judge_evaluators(services)
        if e.metric_name == "agent.answer_relevance"
    )


async def _create_vision_provider(services, name: str, base_url: str, model: str):
    from app.application.provider_service import ProviderCreateInput

    return await services.provider_service.create_provider(
        ProviderCreateInput(
            name=name, base_url=base_url, model=model,
            api_key=f"{name}-secret", supports_vision=True,
        )
    )


async def test_vision_authorize_freezes_provider_snapshot(tmp_path: Path):
    """授权闭包单次解析产出冻结供给快照：授权判定与供给同源，三元组
    (allowed, code, supply) 携带 Provider 身份（provider_id/base_url/
    model），Judge 出站消费同一快照。"""
    services = build_application_services(
        _settings(tmp_path, evaluation_vision_enabled=True)
    )
    provider = await _create_vision_provider(
        services, "vision-a", "http://vision-a.test/v1", "vision-a-model",
    )
    await services.evaluation_config_service.update(
        {
            "evaluation_enabled": True,
            "evaluation_vision_provider_id": provider.id,
            "evaluation_vision_data_release_enabled": True,
        },
        expected_version=0, updated_by="test",
    )
    verdict = await _relevance_judge(services)._vision_authorized()
    assert isinstance(verdict, tuple) and len(verdict) == 3
    allowed, code, supply = verdict
    assert allowed is True
    assert code is None
    assert supply is not None
    assert supply.provider_id == provider.id
    assert supply.base_url == "http://vision-a.test/v1"
    assert supply.model == "vision-a-model"
    assert supply.supports_vision is True


async def test_vision_authorize_single_resolution_per_call(
    tmp_path: Path, monkeypatch,
):
    """每次授权恰一次供给解析（provider_id 与授权策略读同一份 cfg）：
    供给快照函数被恰调用一次，且入参 provider_id 来自同一次配置读取。"""
    import app.main as main_module

    services = build_application_services(
        _settings(tmp_path, evaluation_vision_enabled=True)
    )
    provider = await _create_vision_provider(
        services, "vision-a", "http://vision-a.test/v1", "vision-a-model",
    )
    await services.evaluation_config_service.update(
        {
            "evaluation_enabled": True,
            "evaluation_vision_provider_id": provider.id,
            "evaluation_vision_data_release_enabled": True,
        },
        expected_version=0, updated_by="test",
    )
    calls: list[str | None] = []
    real = main_module._judge_vision_supply_snapshot

    async def counting(provider_service, registry, config_service, **kwargs):
        calls.append(kwargs.get("provider_id"))
        return await real(
            provider_service, registry, config_service, **kwargs
        )

    monkeypatch.setattr(
        main_module, "_judge_vision_supply_snapshot", counting
    )
    verdict = await _relevance_judge(services)._vision_authorized()
    assert calls == [provider.id]
    assert verdict[0] is True
    assert verdict[2].provider_id == provider.id


async def test_vision_authorize_denies_when_evaluation_runtime_disabled(
    tmp_path: Path,
):
    """C 类 evaluation_enabled=False：授权闭包拒绝（policy_denied），
    即使 vision Provider 就绪且数据释放允许。"""
    services = build_application_services(
        _settings(tmp_path, evaluation_vision_enabled=True)
    )
    provider = await _create_vision_provider(
        services, "vision-a", "http://vision-a.test/v1", "vision-a-model",
    )
    # 不开 evaluation_enabled（C 类默认 False）
    await services.evaluation_config_service.update(
        {
            "evaluation_vision_provider_id": provider.id,
            "evaluation_vision_data_release_enabled": True,
        },
        expected_version=0, updated_by="test",
    )
    allowed, code, _supply = await _relevance_judge(
        services
    )._vision_authorized()
    assert allowed is False
    assert code == "policy_denied"


def test_invalid_image_copy_key_fails_fast(tmp_path: Path):
    """部分启动失败：非法 Fernet 密钥装配期 fail-fast（B 类启动期绑定）。"""
    with pytest.raises(ValueError, match="Fernet"):
        build_application_services(
            _settings(tmp_path, evaluation_image_copy_key="not-a-fernet-key")
        )


def test_image_copy_key_generated_and_persisted(tmp_path: Path):
    """空密钥 -> 生成并持久化到 {账本目录}/evaluation_image.key（0600）。"""
    services = build_application_services(_settings(tmp_path))
    key_path = tmp_path / "evaluation_image.key"
    assert key_path.is_file()
    resolved = resolve_image_copy_key(
        configured_key="", key_path=key_path
    )
    assert resolved == key_path.read_bytes().strip()
    assert services.evaluation_image_store is not None


# ---------------------------------------------------------------------------
# 终态开启：端口适配 + 生命周期 + 通知接线
# ---------------------------------------------------------------------------


def test_terminal_enabled_assembles_service_with_ports(tmp_path: Path):
    settings = _settings(
        tmp_path,
        evaluation_task_terminal_enabled=True,
        evaluation_task_terminal_scan_seconds=7,
        evaluation_task_terminal_verify_window_seconds=900,
    )
    services = build_application_services(settings)
    terminal = services.evaluation_task_terminal_service
    assert isinstance(terminal, EvaluationTaskTerminalService)
    assert terminal._enabled is True
    assert terminal.scan_seconds == 7.0
    assert terminal._verify_window_seconds == 900
    # 端口适配：task_registry 只读 / evaluation store / 共享约束解析器 /
    # 证据快照 / 样本提交 / 计数单源
    assert terminal._task_reader is services.task_service.registry
    assert terminal._store is services.evaluation_store
    assert terminal._constraints.digest_key == (
        services.evaluation_capture._task_constraints.digest_key
    )
    assert terminal._evidence_store is services.evaluation_evidence_store
    assert terminal._evaluation_service is services.evaluation_ledger_service
    assert terminal.counters is services.evaluation_capture.counters
    # 制品核验端口：ArtifactService 按键核验方法
    assert terminal._artifact_port is services.artifact_service
    # 清单 run_id（task_runs.id）-> 真实执行 agent_run 解析端口已接线
    # （registry 解析功能在 tests/infrastructure/test_agent_run_records.py
    # 以真实种子行验证；service 侧故障 fail-soft 在
    # test_worker_identity_resolver_crash_falls_back_to_parent_run 覆盖；
    # 此处验证端口非空且未命中路径返回 None）
    assert terminal._execution_run_resolver is not None
    assert asyncio.run(terminal._execution_run_resolver("no-such-run")) is None


@pytest.mark.asyncio
async def test_chat_task_links_are_persisted_in_evaluation_ledger(tmp_path: Path):
    services = build_application_services(
        _settings(tmp_path, evaluation_task_terminal_enabled=True)
    )
    await services.evaluation_capture._persist_task_links({"links": [{
        "task_id": "t-chat", "service": "n-agent", "selected": True,
        "source": "dashboard", "origin_session_id": "session-chat",
        "status": "pending",
    }]})
    link = await services.evaluation_store.get_task_link("t-chat")
    assert link["origin_session_id"] == "session-chat"


@pytest.mark.asyncio
async def test_command_capture_drains_before_runtime_exits(tmp_path: Path):
    settings = _settings(tmp_path, evaluation_task_terminal_enabled=True)
    services = build_application_services(settings)
    server = build_application_services(settings)
    await server.evaluation_capture.start()
    async with evaluation_capture_runtime(services):
        assert services.evaluation_capture.task_link_queue.put_nowait({"links": [{
            "task_id": "t-cli", "service": "n-agent", "selected": True,
            "source": "cli", "status": "pending",
        }]})
    server.evaluation_capture.counters.bump("task_link_written")
    await server.evaluation_capture.stop()
    assert (await services.evaluation_store.get_task_link("t-cli"))["source"] == "cli"
    counters = await services.evaluation_store.load_capture_counters()
    assert counters["values"]["task_link_written"] == 2


@pytest.mark.asyncio
async def test_terminal_verifies_registered_submission_content(tmp_path: Path):
    services = build_application_services(
        _settings(tmp_path, evaluation_task_terminal_enabled=True)
    )
    terminal = services.evaluation_task_terminal_service
    submission = TaskArtifact(
        type="report", name="report.md", mime="text/markdown", size=6,
        storage_ref="", source_task_id="t1", summary="", checksum="",
        content="report",
    )
    artifact = await services.artifact_service.register_from_task_artifact(
        submission, "t1", 7, 0,
    )
    assert artifact is not None

    parsed = terminal._constraints.parse("以制品形式交付报告，报告不超过200字")
    evidence, applicability, _ = await terminal._verify_deliverables(
        parsed=parsed, manifest={"artifacts": [{"name": "report.md", "mime": "text/markdown"}]},
        task_id="t1", task={},
    )
    assert applicability == {"agent.task_success": "applicable"}
    assert evidence["expected"] == evidence["verified"]
    assert set(evidence["verified"]) == {"terminal_success", "wc:report", "delivery"}


def test_terminal_enabled_without_artifacts_fails_fast(tmp_path: Path):
    """终态开启但 artifacts 子域关闭 -> fail-fast（闭环装配不全不启动）。"""
    with pytest.raises(ValueError, match="artifact"):
        build_application_services(
            _settings(
                tmp_path,
                evaluation_task_terminal_enabled=True,
                artifacts_enabled=False,
            )
        )


def test_terminal_enabled_without_task_subsystem_fails_fast(tmp_path: Path):
    """终态开启但 task 子域关闭 -> fail-fast。"""
    with pytest.raises(ValueError, match="task"):
        build_application_services(
            _settings(
                tmp_path,
                evaluation_task_terminal_enabled=True,
                task_enabled=False,
            )
        )


def test_terminal_lifespan_start_stop(tmp_path: Path):
    """lifespan 语义：start 启动周期循环（启动即扫一次），stop 有界回收，
    双 start/stop 幂等。"""
    services = build_application_services(
        _settings(tmp_path, evaluation_task_terminal_enabled=True)
    )
    terminal = services.evaluation_task_terminal_service
    assert terminal is not None

    async def _run():
        await terminal.start()
        await terminal.start()
        assert terminal.loop_task is not None
        loop_task = terminal.loop_task
        await terminal.stop()
        await terminal.stop()
        assert terminal.loop_task is None
        assert loop_task.done()

    asyncio.run(_run())


def test_terminal_disabled_no_service_and_notifier_passthrough(
    tmp_path: Path,
):
    """终态关闭：不装配服务，TaskRunService notifier 仍为原投递适配器
    （未包装）。"""
    services = build_application_services(_settings(tmp_path))
    assert services.evaluation_task_terminal_service is None
    assert isinstance(
        services.task_run_service.notifier, TaskOutboundDelivery
    )


async def test_terminal_notifier_adapter_delegates_and_notifies():
    """终态通知复合适配器：先投递原 notifier，再按键唤醒终态服务；
    唤醒失败隔离（不影响投递结果），投递异常原样上抛（既有语义）。"""
    delivered: list[str] = []
    notified: list[str] = []

    class _Inner:
        async def deliver(self, task, terminal_event):
            delivered.append(task.id)
            return object()

    class _Terminal:
        async def notify_task_terminal(self, task_id):
            notified.append(task_id)
            return {"woken": True}

    class _BrokenTerminal:
        async def notify_task_terminal(self, task_id):
            raise RuntimeError("terminal notify down")

    adapter = _EvaluationTaskTerminalNotifyAdapter(
        _Inner(), _Terminal()
    )
    await adapter.deliver(SimpleNamespace(id="t1"), object())
    assert delivered == ["t1"]
    assert notified == ["t1"]

    broken = _EvaluationTaskTerminalNotifyAdapter(
        _Inner(), _BrokenTerminal()
    )
    await broken.deliver(SimpleNamespace(id="t2"), object())
    assert delivered == ["t1", "t2"]


def test_terminal_enabled_wraps_task_notifier(tmp_path: Path):
    """终态开启：TaskRunService notifier 包装为终态通知复合适配器
    （任务终态转移 -> notify_task_terminal；无终态通知管道的路径依赖
    30s 扫描循环收敛）。"""
    services = build_application_services(
        _settings(tmp_path, evaluation_task_terminal_enabled=True)
    )
    assert isinstance(
        services.task_run_service.notifier,
        _EvaluationTaskTerminalNotifyAdapter,
    )
    inner = services.task_run_service.notifier._inner
    assert isinstance(inner, TaskOutboundDelivery)


def test_terminal_enabled_postfills_listener_wake_link(tmp_path: Path):
    """终态开启（评审修复 1）：组合根在终态服务构建后向 task_api 监听
    器后填充 terminal_service——关联落库成功即按键唤醒。"""
    services = build_application_services(
        _settings(tmp_path, evaluation_task_terminal_enabled=True)
    )
    listener = services.task_service._task_created_listener
    assert listener._terminal_service is (
        services.evaluation_task_terminal_service
    )


def test_terminal_disabled_listener_wake_link_unset(tmp_path: Path):
    """终态关闭（评审修复 1）：后填充 None，监听器跳过唤醒（行为与
    未接线一致）。"""
    services = build_application_services(_settings(tmp_path))
    listener = services.task_service._task_created_listener
    assert isinstance(listener, EvaluationTaskLinkageListener)
    assert listener._terminal_service is None


# ---------------------------------------------------------------------------
# task_api 直接创建路径：EvaluationTaskLinkageListener 注入
# ---------------------------------------------------------------------------


def test_enabled_wires_task_linkage_listener(tmp_path: Path):
    services = build_application_services(_settings(tmp_path))
    listener = services.task_service._task_created_listener
    assert isinstance(listener, EvaluationTaskLinkageListener)
    # 与捕获共用同一约束解析器（摘要密钥同源）与账本
    assert listener._constraints is (
        services.evaluation_capture._task_constraints
    )
    assert listener._store is services.evaluation_store


def test_disabled_no_task_linkage_listener(tmp_path: Path):
    """评估子域关闭：TaskService 不注入监听器（零行为）。"""
    services = build_application_services(
        _settings(tmp_path, evaluation_enabled=False)
    )
    assert services.task_service._task_created_listener is None


# ---------------------------------------------------------------------------
# 完整启用：闭环全绿
# ---------------------------------------------------------------------------


def test_full_enable_closed_loop(tmp_path: Path):
    """视觉 + 终态 + Langfuse 全开：capture -> image store -> judge ->
    worker -> terminal -> deletion 闭环对象图完整。"""
    services = build_application_services(
        _settings(
            tmp_path,
            evaluation_vision_enabled=True,
            evaluation_task_terminal_enabled=True,
            evaluation_langfuse_base_url="https://langfuse.example.com",
            evaluation_langfuse_public_key="pk",
            evaluation_langfuse_secret_key="sk",
            evaluation_langfuse_project="proj",
        )
    )
    store = services.evaluation_image_store
    counters = services.evaluation_capture.counters
    # capture -> image store（采集端受控副本）
    assert services.evaluation_capture.image_store is store
    # judge -> image store（vision 出站读取）
    for evaluator in _judge_evaluators(services):
        assert evaluator._image_loader.__self__ is store
    # worker -> 计数单源 + 早期释放 + 价格上界
    worker = services.evaluation_worker
    assert worker._counters is counters
    assert worker._image_copy_releaser is not None
    assert worker._vision_price_provider is not None
    # terminal -> store / artifact port / 计数单源
    terminal = services.evaluation_task_terminal_service
    assert terminal._store is services.evaluation_store
    assert terminal._artifact_port is services.artifact_service
    assert terminal.counters is counters
    # deletion -> image store + langfuse 外部删除端
    assert services.evaluation_deletion_service._image_store is store
    assert services.evaluation_langfuse_sink is not None
    assert services.evaluation_delivery_worker is not None
    # 终态通知包装 + task_api 监听器
    assert isinstance(
        services.task_run_service.notifier,
        _EvaluationTaskTerminalNotifyAdapter,
    )
    assert isinstance(
        services.task_service._task_created_listener,
        EvaluationTaskLinkageListener,
    )


def test_full_enable_app_boots_with_lifespan(tmp_path: Path):
    app = create_app(
        _settings(
            tmp_path,
            evaluation_vision_enabled=True,
            evaluation_task_terminal_enabled=True,
        )
    )
    with TestClient(app) as client:
        assert client.get("/health").status_code in (200, 503)
