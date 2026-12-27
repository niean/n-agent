# app.interfaces.cli.commands.evaluate 用例测试（plan T14，spec 9.2）。
#
# TDD 严格 RED -> GREEN；本文件覆盖 plan T14 S1 的 CLI 要点：
# - evaluate 命令组注册在 app/interfaces/cli/main.py 的 build_parser 与
#   _DISPATCH 分发中（对齐 commands/task.py 的 run(args) -> int 模式）；
# - 子命令 run/replay/show/compare/retry-delivery 全部可解析、可分发；
# - 复用 Application 服务（经模块级 _load_evaluation_runtime 间接层注入，
#   测试 monkeypatch）；
# - 门禁四态 -> CLI 退出码 0/1/3/2；
# - --json 输出结构化结果（稳定字段名）；
# - runner 未接线时明确报告并以 infrastructure_error 退出码返回。
from __future__ import annotations

import json

import pytest

from app.interfaces.cli.commands import evaluate as evaluate_cmd
from app.interfaces.cli.main import _DISPATCH, build_parser, main
from app.application.evaluation_gate import (
    GATE_FAIL,
    GATE_PASS,
    INFRASTRUCTURE_ERROR,
    INCONCLUSIVE,
    GATE_STATE_EXIT_CODES,
    GateConclusion,
)


# ---------------------------------------------------------------------------
# 测试材料
# ---------------------------------------------------------------------------


class FakeRunner:
    def __init__(self, report=None):
        self._report = report
        self.calls = []

    async def execute(self, request):
        self.calls.append(("execute", request))
        if self._report is None:
            raise RuntimeError("fake runner report missing")
        return self._report

    async def replay(self, request):
        self.calls.append(("replay", request))
        if self._report is None:
            raise RuntimeError("fake runner report missing")
        return self._report


class FakeStore:
    """账本分数收集的假端口：collect_experiment_scores 直接读 query_results_page。"""

    def __init__(self, rows=None):
        self._rows = rows or []

    async def query_results_page(self, **kwargs):
        return list(self._rows), None

    async def get_job(self, job_id):
        return {"sample_id": f"sample-{job_id}"}


class FakeService:
    def __init__(self, results=None, retry_result=None, error=None,
                 list_error=None):
        self._results = results or []
        self._retry_result = retry_result or {}
        self._error = error
        self._list_error = list_error
        self.calls = []

    async def list_results(self, **kwargs):
        self.calls.append(("list_results", kwargs))
        if self._list_error is not None:
            raise self._list_error
        from app.application.evaluation_service import ResultsPage

        return ResultsPage(items=tuple(self._results), next_cursor=None)

    async def retry_delivery(self, sink, result_id):
        self.calls.append(("retry_delivery", sink, result_id))
        if self._error is not None:
            raise self._error
        return dict(self._retry_result, sink=sink, result_id=result_id)


class FakeGate:
    def __init__(self, conclusion=None):
        self._conclusion = conclusion
        self.requests = []

    async def evaluate(self, request):
        import dataclasses

        self.requests.append(request)
        assert self._conclusion is not None
        # 投递状态单列与实验身份由真实 gate 从请求透传（结论 experiment_id
        # 取候选、baseline_experiment_id 取基线），fake 保持同一契约
        return dataclasses.replace(
            self._conclusion,
            delivery_status_counts=dict(request.delivery_status_counts),
            experiment_id=request.candidate.experiment_id,
            baseline_experiment_id=(
                request.baseline.experiment_id
                if request.baseline is not None
                else None
            ),
        )


class FakeRuntime:
    def __init__(self, *, runner=None, store=None, service=None, gate=None):
        self.experiment_runner = runner
        self.store = store
        self.service = service
        self.gate = gate


def _conclusion(state: str, experiment_id: str = "exp-1") -> GateConclusion:
    return GateConclusion(
        state=state,
        reasons=(),
        metrics=(),
        policy_version="default-v1",
        insufficient_data=state == INCONCLUSIVE,
        experiment_id=experiment_id,
        baseline_experiment_id=None,
        delivery_status_counts={},
    )


def _write_manifest(root) -> str:
    """写一份最小合法数据集 manifest，返回 --dataset 路径。"""
    from app.application.evaluation_dataset import compute_dataset_hash

    content = {
        "schema_version": "1",
        "dataset_id": "ds-cli",
        "dataset_version": "v1",
        "target_kind": "agent_run",
        "cases": [
            {"case_id": f"c{i:03d}", "input": {"message": "hi"},
             "target_kind": "agent_run", "expected_output": "ok",
             "allowed_side_effects": []}
            for i in range(2)
        ],
    }
    content["dataset_hash"] = compute_dataset_hash(content)
    dataset_dir = root / "ds-cli"
    dataset_dir.mkdir(parents=True, exist_ok=True)
    (dataset_dir / "manifest.json").write_text(
        json.dumps(content, ensure_ascii=False), encoding="utf-8"
    )
    return str(dataset_dir)


@pytest.fixture
def dataset_path(tmp_path):
    return _write_manifest(tmp_path)


@pytest.fixture
def policy_path(tmp_path):
    """默认门禁策略文件（spec 9.2 初始阈值）。"""
    path = tmp_path / "gate-policy.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": "1",
                "policy_version": "default-v1",
                "required_metrics": {
                    "agent.task_success": 0.90,
                    "kb.recall_at_5": 0.80,
                    "kb.ndcg_at_5": 0.75,
                    "agent.answer_faithfulness": 0.90,
                },
                "coverage_metrics": [
                    "agent.task_success",
                    "kb.recall_at_5",
                    "kb.ndcg_at_5",
                    "agent.answer_faithfulness",
                ],
                "safety_slices": [],
                "key_slices": [],
                "non_inferiority_margin": -0.02,
                "min_cases": 100,
                "min_paired_cases": 100,
                "min_key_slice_cases": 10,
                "bootstrap_replicates": 300,
                "bootstrap_seed": 20261111,
            }
        ),
        encoding="utf-8",
    )
    return str(path)


class _RuntimeInstaller:
    def __init__(self, monkeypatch):
        self._monkeypatch = monkeypatch

    def install(self, **kwargs) -> FakeRuntime:
        rt = FakeRuntime(**kwargs)
        # T6 起 _load_evaluation_runtime 带 read_only 关键字（show/compare
        # 只读诊断路径）；FakeRuntime 对两种装配模式同样适用
        self._monkeypatch.setattr(
            evaluate_cmd, "_load_evaluation_runtime", lambda **kwargs: rt
        )
        return rt


@pytest.fixture
def runtime(monkeypatch):
    return _RuntimeInstaller(monkeypatch)


# ---------------------------------------------------------------------------
# 注册与分发
# ---------------------------------------------------------------------------


def test_evaluate_registered_in_parser():
    parser = build_parser()
    args = parser.parse_args(["evaluate", "show", "--experiment-id", "e1"])
    assert args.command == "evaluate"
    assert args.evaluate_command == "show"
    assert args.experiment_id == "e1"


def test_all_subcommands_parse():
    parser = build_parser()
    run_args = parser.parse_args(
        [
            "evaluate", "run",
            "--dataset", "evaluations/datasets/x",
            "--name", "nightly",
            "--evaluator", "agent.task_success@v1",
        ]
    )
    assert run_args.evaluate_command == "run"
    assert run_args.replicates == 1
    replay_args = parser.parse_args(
        [
            "evaluate", "replay",
            "--name", "nightly",
            "--source-sample-ids", "s1,s2",
            "--evaluator", "agent.task_success@v1",
            "--dataset-id", "ds",
            "--dataset-version", "v1",
            "--dataset-hash", "a" * 64,
        ]
    )
    assert replay_args.evaluate_command == "replay"
    compare_args = parser.parse_args(
        [
            "evaluate", "compare",
            "--candidate-id", "cand",
            "--baseline-id", "base",
            "--policy", "gate-policy.json",
        ]
    )
    assert compare_args.evaluate_command == "compare"
    retry_args = parser.parse_args(
        [
            "evaluate", "retry-delivery",
            "--sink", "langfuse",
            "--result-id", "r1",
        ]
    )
    assert retry_args.evaluate_command == "retry-delivery"


def test_evaluate_registered_in_dispatch():
    assert _DISPATCH.get("evaluate") is evaluate_cmd.run
    dispatch = evaluate_cmd.run
    assert callable(dispatch)


def test_run_dispatches_to_subcommand_handlers(monkeypatch):
    seen = {}

    def fake_handler(args):
        seen["cmd"] = args.evaluate_command
        return 0

    monkeypatch.setattr(evaluate_cmd, "_cmd_run", fake_handler)
    args = build_parser().parse_args(
        [
            "evaluate", "run",
            "--dataset", "d",
            "--name", "n",
            "--evaluator", "m@v1",
        ]
    )
    assert evaluate_cmd.run(args) == 0
    assert seen["cmd"] == "run"


def test_unknown_evaluate_subcommand_returns_2():
    args = build_parser().parse_args(
        ["evaluate", "show", "--experiment-id", "e1"]
    )
    args.evaluate_command = "nope"
    assert evaluate_cmd.run(args) == 2


# ---------------------------------------------------------------------------
# run：复用 runner + 账本分数 + 门禁，退出码映射四态
# ---------------------------------------------------------------------------


def _run_argv(dataset: str, policy: str):
    return [
        "evaluate", "run",
        "--dataset", dataset,
        "--name", "nightly",
        "--evaluator", "agent.task_success@v1",
        "--policy", policy,
    ]


def test_run_returns_gate_pass_exit_code(runtime, dataset_path, policy_path, capsys):
    from app.application.evaluation_experiment import ExperimentRunReport

    runtime.install(
        runner=FakeRunner(
            ExperimentRunReport(
                experiment_id="exp-1",
                mode="execute",
                name="nightly",
                frozen_snapshot={},
                metrics=("agent.task_success",),
                items=(),
            )
        ),
        store=FakeStore(),
        service=FakeService(),
        gate=FakeGate(_conclusion(GATE_PASS)),
    )
    code = main(_run_argv(dataset_path, policy_path))
    assert code == 0


@pytest.mark.parametrize(
    "state,expected_code",
    [
        (GATE_PASS, 0),
        (GATE_FAIL, 1),
        (INFRASTRUCTURE_ERROR, 2),
        (INCONCLUSIVE, 3),
    ],
)
def test_run_exit_codes_follow_gate_state(
    runtime, dataset_path, policy_path, state, expected_code
):
    from app.application.evaluation_experiment import ExperimentRunReport

    runtime.install(
        runner=FakeRunner(
            ExperimentRunReport(
                experiment_id="exp-1",
                mode="execute",
                name="nightly",
                frozen_snapshot={},
                metrics=("agent.task_success",),
                items=(),
            )
        ),
        store=FakeStore(),
        service=FakeService(),
        gate=FakeGate(_conclusion(state)),
    )
    code = main(_run_argv(dataset_path, policy_path))
    assert code == expected_code
    assert GATE_STATE_EXIT_CODES[state] == expected_code


def test_run_without_policy_prints_report_and_exits_zero(
    runtime, dataset_path, capsys
):  # noqa: D401
    from app.application.evaluation_experiment import ExperimentRunReport

    runtime.install(
        runner=FakeRunner(
            ExperimentRunReport(
                experiment_id="exp-1",
                mode="execute",
                name="nightly",
                frozen_snapshot={},
                metrics=("agent.task_success",),
                items=(),
            )
        ),
        store=FakeStore(),
        service=FakeService(),
        gate=FakeGate(_conclusion(GATE_PASS)),
    )
    argv = [
        "evaluate", "run",
        "--dataset", dataset_path,
        "--name", "nightly",
        "--evaluator", "agent.task_success@v1",
    ]
    code = main(argv)
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["experiment_id"] == "exp-1"


def test_run_json_output_is_structured_gate_conclusion(
    runtime, dataset_path, policy_path, capsys
):
    from app.application.evaluation_experiment import ExperimentRunReport

    runtime.install(
        runner=FakeRunner(
            ExperimentRunReport(
                experiment_id="exp-1",
                mode="execute",
                name="nightly",
                frozen_snapshot={},
                metrics=("agent.task_success",),
                items=(),
            )
        ),
        store=FakeStore(),
        service=FakeService(),
        gate=FakeGate(_conclusion(GATE_PASS)),
    )
    code = main(_run_argv(dataset_path, policy_path))
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "gate_pass"
    assert payload["policy_version"] == "default-v1"
    for field in ("reasons", "metrics", "insufficient_data",
                  "delivery_status_counts", "experiment_id",
                  "denominator_basis"):
        assert field in payload


def test_run_with_unwired_runner_reports_and_returns_2(
    runtime, dataset_path, policy_path, capsys
):
    runtime.install(runner=None, store=FakeStore(), service=FakeService(),
                    gate=FakeGate())
    code = main(_run_argv(dataset_path, policy_path))
    assert code == 2
    err = capsys.readouterr().err
    assert "runner" in err


def test_run_unknown_dataset_exits_2_not_gate_fail(runtime, capsys):
    # 操作型失败（manifest 不存在）与 gate_fail 必须可区分：统一退 2
    runtime.install(
        runner=FakeRunner(),
        store=FakeStore(),
        service=FakeService(),
        gate=FakeGate(_conclusion(GATE_PASS)),
    )
    code = main(_run_argv("evaluations/datasets/absent-ds", "p.json"))
    assert code == 2
    assert "error:" in capsys.readouterr().err


def test_compare_without_policy_exits_2(runtime, capsys):
    runtime.install(
        runner=FakeRunner(),
        store=FakeStore(),
        service=FakeService(),
        gate=FakeGate(_conclusion(GATE_PASS)),
    )
    argv = [
        "evaluate", "compare",
        "--candidate-id", "cand",
        "--baseline-id", "base",
    ]
    code = main(argv)
    assert code == 2
    assert "--policy" in capsys.readouterr().err


def test_compare_ledger_failure_exits_2(runtime, policy_path, capsys):
    # compare 账本读取失败（操作型失败，非门禁结论）-> 统一退 2
    class BrokenStore(FakeStore):
        async def query_results_page(self, **kwargs):
            raise RuntimeError("ledger unavailable")

    runtime.install(
        runner=FakeRunner(),
        store=BrokenStore(),
        service=FakeService(),
        gate=FakeGate(_conclusion(GATE_PASS)),
    )
    argv = [
        "evaluate", "compare",
        "--candidate-id", "cand",
        "--baseline-id", "base",
        "--policy", str(policy_path),
    ]
    code = main(argv)
    assert code == 2
    assert "error:" in capsys.readouterr().err


def test_run_passes_evaluator_keys_and_replicates_to_runner(
    runtime, dataset_path, capsys
):
    from app.application.evaluation_experiment import ExperimentRunReport

    runner = FakeRunner(
        ExperimentRunReport(
            experiment_id="exp-1",
            mode="execute",
            name="nightly",
            frozen_snapshot={},
            metrics=("agent.task_success",),
            items=(),
        )
    )
    runtime.install(
        runner=runner,
        store=FakeStore(),
        service=FakeService(),
        gate=FakeGate(_conclusion(GATE_PASS)),
    )
    argv = [
        "evaluate", "run",
        "--dataset", dataset_path,
        "--name", "nightly",
        "--evaluator", "agent.task_success@v1",
        "--replicates", "3",
        "--baseline-id", "base-1",
    ]
    code = main(argv)
    assert code == 0
    request = runner.calls[0][1]
    assert request.replicates == 3
    assert request.baseline_id == "base-1"
    assert request.evaluator_set[0].definition_id == "agent.task_success"


# ---------------------------------------------------------------------------
# replay / show / compare / retry-delivery
# ---------------------------------------------------------------------------


def test_replay_uses_replay_path_and_gate(runtime, policy_path, capsys):
    from app.application.evaluation_experiment import ExperimentRunReport

    runner = FakeRunner(
        ExperimentRunReport(
            experiment_id="exp-r",
            mode="replay",
            name="nightly-replay",
            frozen_snapshot={},
            metrics=("agent.task_success",),
            items=(),
        )
    )
    runtime.install(
        runner=runner,
        store=FakeStore(),
        service=FakeService(),
        gate=FakeGate(_conclusion(GATE_FAIL)),
    )
    argv = [
        "evaluate", "replay",
        "--name", "nightly",
        "--source-sample-ids", "s1,s2",
        "--evaluator", "agent.task_success@v1",
        "--dataset-id", "ds",
        "--dataset-version", "v1",
        "--dataset-hash", "a" * 64,
        "--policy", str(policy_path),
    ]
    code = main(argv)
    assert code == 1
    assert runner.calls[0][0] == "replay"
    request = runner.calls[0][1]
    assert request.source_sample_ids == ("s1", "s2")


def test_replay_waits_for_terminal_jobs_before_gate(
    runtime, policy_path, capsys
):
    # 24 项三方审阅 #20：replay 评分作业异步入队，门禁前必须等待终态
    from app.application.evaluation_experiment import ExperimentRunReport

    class CountingStore(FakeStore):
        def __init__(self):
            super().__init__()
            self.count_calls = []

        async def experiment_job_status_counts(self, experiment_id):
            self.count_calls.append(experiment_id)
            return {"succeeded": 2}

    store = CountingStore()
    runner = FakeRunner(
        ExperimentRunReport(
            experiment_id="exp-r",
            mode="replay",
            name="nightly-replay",
            frozen_snapshot={},
            metrics=("agent.task_success",),
            items=(),
        )
    )
    runtime.install(
        runner=runner,
        store=store,
        service=FakeService(),
        gate=FakeGate(_conclusion(GATE_PASS)),
    )
    argv = [
        "evaluate", "replay",
        "--name", "nightly",
        "--source-sample-ids", "s1,s2",
        "--evaluator", "agent.task_success@v1",
        "--dataset-id", "ds",
        "--dataset-version", "v1",
        "--dataset-hash", "a" * 64,
        "--policy", str(policy_path),
    ]
    code = main(argv)
    assert code == 0
    assert store.count_calls == ["exp-r"]


def test_show_lists_experiment_results_as_json(runtime, capsys):
    service = FakeService(
        results=[
            {
                "result_id": "r1",
                "metric_name": "agent.task_success",
                "status": "value",
                "typed_value": True,
                "provenance": "automatic",
            }
        ]
    )
    runtime.install(
        runner=FakeRunner(),
        store=FakeStore(),
        service=service,
        gate=FakeGate(),
    )
    argv = [
        "evaluate", "show",
        "--experiment-id", "exp-1",
        "--json",
    ]
    code = main(argv)
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["experiment_id"] == "exp-1"
    assert payload["items"][0]["result_id"] == "r1"
    assert service.calls[0][1]["experiment_id"] == "exp-1"


def test_show_service_failure_exits_2_operational(runtime, capsys):
    # show 与 compare/show 同为只读诊断：账本不可用属操作型失败，
    # 统一走 _operational_failure 退 2（区别于 gate_fail 退 1）
    service = FakeService(list_error=RuntimeError("ledger unavailable"))
    runtime.install(
        runner=FakeRunner(),
        store=FakeStore(),
        service=service,
        gate=FakeGate(),
    )
    code = main(
        ["evaluate", "show", "--experiment-id", "exp-1"]
    )
    assert code == 2
    assert "error:" in capsys.readouterr().err


def test_compare_evaluates_gate_with_baseline(runtime, policy_path, capsys):
    gate = FakeGate(_conclusion(INCONCLUSIVE))
    runtime.install(
        runner=FakeRunner(),
        store=FakeStore(),
        service=FakeService(),
        gate=gate,
    )
    argv = [
        "evaluate", "compare",
        "--candidate-id", "cand",
        "--baseline-id", "base",
        "--policy", str(policy_path),
    ]
    code = main(argv)
    assert code == 3
    request = gate.requests[0]
    assert request.candidate.experiment_id == "cand"
    assert request.baseline is not None
    assert request.baseline.experiment_id == "base"


def test_run_lists_pending_deliveries_without_blocking(
    runtime, dataset_path, policy_path, capsys
):
    # Langfuse 不可用（投递全部 pending）：投递状态单列进入 --json 输出，
    # 不改变门禁结论（gate 由 FakeGate 返回 gate_pass）
    from app.application.evaluation_experiment import ExperimentRunReport

    class DeliveryStore(FakeStore):
        def __init__(self):
            super().__init__(
                rows=[
                    {
                        "result_id": "r1",
                        "job_id": "j1",
                        "metric_name": "agent.task_success",
                        "status": "value",
                        "typed_value": True,
                        "passed": True,
                        "provenance": "automatic",
                    }
                ]
            )

        async def list_deliveries(self, result_id):
            return [
                {"sink": "langfuse", "status": "pending"},
                {"sink": "langfuse", "status": "pending"},
            ]

    runtime.install(
        runner=FakeRunner(
            ExperimentRunReport(
                experiment_id="exp-1",
                mode="execute",
                name="nightly",
                frozen_snapshot={},
                metrics=("agent.task_success",),
                items=(),
            )
        ),
        store=DeliveryStore(),
        service=FakeService(),
        gate=FakeGate(_conclusion(GATE_PASS)),
    )
    code = main(_run_argv(dataset_path, policy_path))
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["delivery_status_counts"] == {"langfuse": {"pending": 2}}
    assert payload["state"] == "gate_pass"



def test_retry_delivery_calls_service(runtime, capsys):
    service = FakeService(retry_result={"status": "pending"})
    runtime.install(
        runner=FakeRunner(),
        store=FakeStore(),
        service=service,
        gate=FakeGate(),
    )
    argv = [
        "evaluate", "retry-delivery",
        "--sink", "langfuse",
        "--result-id", "r1",
    ]
    code = main(argv)
    assert code == 0
    assert service.calls[0] == ("retry_delivery", "langfuse", "r1")
    payload = json.loads(capsys.readouterr().out)
    assert payload["result_id"] == "r1"


def test_retry_delivery_missing_returns_1(runtime, capsys):
    from app.domain.evaluation.errors import EvaluationNotFoundError

    service = FakeService(
        error=EvaluationNotFoundError("delivery not found")
    )
    runtime.install(
        runner=FakeRunner(),
        store=FakeStore(),
        service=service,
        gate=FakeGate(),
    )
    argv = [
        "evaluate", "retry-delivery",
        "--sink", "langfuse",
        "--result-id", "r1",
    ]
    code = main(argv)
    assert code == 1


# ---------------------------------------------------------------------------
# #4 等待评分终态 / #23 baseline 参与当次门禁 / #22 show 翻页
# ---------------------------------------------------------------------------


class CountingStore(FakeStore):
    """带 experiment_job_status_counts 的 store fake（#4 等待端口）。"""

    def __init__(self, sequences):
        super().__init__()
        self._sequences = list(sequences)
        self.count_calls: list[str] = []

    async def experiment_job_status_counts(self, experiment_id):
        self.count_calls.append(experiment_id)
        if len(self._sequences) > 1:
            return self._sequences.pop(0)
        return self._sequences[0]


def test_run_waits_for_terminal_jobs_before_gate(
    runtime, dataset_path, policy_path
):
    from app.application.evaluation_experiment import ExperimentRunReport

    store = CountingStore([{"succeeded": 2, "skipped": 1}])
    gate = FakeGate(_conclusion(GATE_PASS))
    runtime.install(
        runner=FakeRunner(
            ExperimentRunReport(
                experiment_id="exp-1",
                mode="execute",
                name="nightly",
                frozen_snapshot={},
                metrics=("agent.task_success",),
                items=(),
            )
        ),
        store=store,
        service=FakeService(),
        gate=gate,
    )
    code = main(_run_argv(dataset_path, policy_path))
    assert code == 0
    assert store.count_calls == ["exp-1"]
    assert len(gate.requests) == 1


def test_run_timeout_on_pending_jobs_exits_2_not_gate_fail(
    runtime, dataset_path, policy_path
):
    """评分作业未在超时内终态：操作失败退 2（不是 gate_fail 退 1），
    门禁不基于缺失分母下结论。"""
    from app.application.evaluation_experiment import ExperimentRunReport

    store = CountingStore([{"pending": 1}])
    gate = FakeGate(_conclusion(GATE_PASS))
    runtime.install(
        runner=FakeRunner(
            ExperimentRunReport(
                experiment_id="exp-1",
                mode="execute",
                name="nightly",
                frozen_snapshot={},
                metrics=("agent.task_success",),
                items=(),
            )
        ),
        store=store,
        service=FakeService(),
        gate=gate,
    )
    argv = _run_argv(dataset_path, policy_path) + ["--wait-timeout", "0"]
    code = main(argv)
    assert code == 2
    assert gate.requests == []


def test_run_baseline_id_collects_gate_data(runtime, dataset_path, policy_path):
    """#23：显式 --baseline-id 时基线门禁数据参与当次配对比较。"""
    from app.application.evaluation_experiment import ExperimentRunReport

    gate = FakeGate(_conclusion(GATE_PASS))
    runtime.install(
        runner=FakeRunner(
            ExperimentRunReport(
                experiment_id="exp-1",
                mode="execute",
                name="nightly",
                frozen_snapshot={},
                metrics=("agent.task_success",),
                items=(),
            )
        ),
        store=FakeStore(),
        service=FakeService(),
        gate=gate,
    )
    argv = _run_argv(dataset_path, policy_path) + ["--baseline-id", "base-1"]
    code = main(argv)
    assert code == 0
    request = gate.requests[0]
    assert request.baseline is not None
    assert request.baseline.experiment_id == "base-1"


def test_show_passes_cursor_to_service(runtime, capsys):
    """#22：show --cursor 翻页续读。"""
    service = FakeService()
    runtime.install(
        runner=FakeRunner(),
        store=FakeStore(),
        service=service,
        gate=FakeGate(_conclusion(GATE_PASS)),
    )
    code = main([
        "evaluate", "show", "--experiment-id", "exp-1",
        "--cursor", "cursor-token-1",
    ])
    assert code == 0
    assert service.calls[0][0] == "list_results"
    assert service.calls[0][1]["cursor"] == "cursor-token-1"


# ---------------------------------------------------------------------------
# T6：组合根判版一致与只读诊断（v9 multi-target 账本）
# ---------------------------------------------------------------------------


def _install_real_composition_root(monkeypatch, tmp_path):
    """真实组合根 + 临时账本路径：monkeypatch app.main.Settings，让
    evaluate CLI 的 _load_evaluation_runtime -> build_evaluation_services
    走真实装配（与 HTTP 组合根同一 store 判版入口）。"""
    from app.config import Settings as AppSettings

    settings = AppSettings(
        provider_base_url="",
        provider_api_key="",
        provider_model="",
        sqlite_path=str(tmp_path / "sessions.db"),
        workspace_root=str(tmp_path),
        evaluation_ledger_path=str(tmp_path / "evaluations.db"),
        evaluation_snapshots_root=str(tmp_path / "snapshots"),
    )
    monkeypatch.setattr("app.main.Settings", lambda: settings)
    return tmp_path / "evaluations.db"


def _build_legacy_v8_ledger(db_path):
    """构造旧账本（v9 当前库降版：一行历史定义 + user_version=8）。"""
    import asyncio
    import sqlite3

    from app.application.evaluation_service import (
        EvaluationService,
        definition_to_mapping,
    )
    from app.domain.evaluation.models import EvaluatorDefinition
    from app.infrastructure.evaluation.store import SQLiteEvaluationStore

    store = SQLiteEvaluationStore(str(db_path))
    definition = EvaluatorDefinition(
        definition_id="legacy.metric",
        version="v1",
        metric_name="legacy.metric",
        target_kind=("agent_run",),
        method="deterministic",
        required_fields=(),
        evidence_policy="snapshot",
        output_type="number",
        range_or_categories=(0.0, 1.0),
        direction="higher_is_better",
        material_hash={},
        judge_model=None,
        judge_params={},
        timeout_seconds=30,
        budget=None,
        ci_admissible=False,
    )
    asyncio.run(
        store.save_definition(definition_to_mapping(definition))
    )
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "DELETE FROM evaluation_schema_migrations "
            "WHERE version >= 9 AND version < 1000"
        )
        conn.execute("PRAGMA user_version = 8")
        conn.commit()
    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 8
    finally:
        conn.close()


def _read_user_version(db_path) -> int:
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def _legacy_row_count(db_path) -> int:
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM evaluation_definitions "
            "WHERE definition_id = 'legacy.metric'"
        ).fetchone()[0]
    finally:
        conn.close()


def test_v9_cli_write_runtime_judges_ledger_like_http_composition_root(
    monkeypatch, tmp_path
):
    """T6：CLI 写运行时（run/replay 路径）与 HTTP 组合根一致判版——
    旧账本重置为当前版本（旧历史清除），未来版本拒绝打开且内容原样。"""
    import sqlite3

    from app.infrastructure.evaluation.store import (
        SCHEMA_VERSION,
        EvaluationStoreError,
    )

    db_path = _install_real_composition_root(monkeypatch, tmp_path)
    _build_legacy_v8_ledger(db_path)
    runtime = evaluate_cmd._load_evaluation_runtime()
    assert runtime.store is not None
    assert _read_user_version(db_path) == SCHEMA_VERSION
    assert _legacy_row_count(db_path) == 0, "旧账本历史定义应随重置清除"
    with sqlite3.connect(str(db_path)) as conn:
        versions = {
            row[0]
            for row in conn.execute(
                "SELECT version FROM evaluation_schema_migrations"
            )
        }
    assert SCHEMA_VERSION in versions
    # 未来版本：拒绝打开（与 HTTP 组合根同款 EvaluationStoreError）
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        conn.commit()
    with pytest.raises(EvaluationStoreError):
        evaluate_cmd._load_evaluation_runtime()


def test_v9_cli_readonly_show_does_not_reset_legacy_ledger(
    monkeypatch, tmp_path, capsys
):
    """T6：只读诊断 evaluate show 走只读装配——旧账本不重置
    （user_version 保持 8、历史行原样），只报告不兼容 schema 错误。"""
    db_path = _install_real_composition_root(monkeypatch, tmp_path)
    _build_legacy_v8_ledger(db_path)
    code = main(["evaluate", "show", "--experiment-id", "e1", "--json"])
    assert code != 0
    assert "error:" in capsys.readouterr().err
    assert _read_user_version(db_path) == 8, "只读诊断不得重置旧账本"
    assert _legacy_row_count(db_path) == 1, "只读诊断不得清除历史数据"


def test_v9_cli_readonly_diagnostics_do_not_create_missing_ledger(
    monkeypatch, tmp_path, policy_path, capsys
):
    """T6：只读诊断（show/compare）在账本缺失时报告错误且不创建
    库文件（与写路径 build_evaluation_services 的建库行为区分）。"""
    db_path = _install_real_composition_root(monkeypatch, tmp_path)
    code = main(["evaluate", "show", "--experiment-id", "e1"])
    assert code != 0
    assert "error:" in capsys.readouterr().err
    assert not db_path.exists(), "只读诊断不得创建缺失账本"
    compare_code = main([
        "evaluate", "compare",
        "--candidate-id", "cand",
        "--baseline-id", "base",
        "--policy", str(policy_path),
    ])
    assert compare_code != 0
    capsys.readouterr()
    assert not db_path.exists()


def test_v9_cli_readonly_show_reads_current_ledger_without_write_surface(
    monkeypatch, tmp_path, capsys
):
    """T6：当前 v9 账本上只读诊断正常工作——mode=ro 连接完成读路径
    （分页投影），不触发 schema 补建/重置；诊断输出与写运行时一致。"""
    import json as _json
    import sqlite3 as _sqlite3

    from app.infrastructure.evaluation.store import SCHEMA_VERSION

    db_path = _install_real_composition_root(monkeypatch, tmp_path)
    _build_legacy_v8_ledger(db_path)
    # 先由写入口完成账本升级（服务启动同款判版）
    evaluate_cmd._load_evaluation_runtime()
    assert _read_user_version(db_path) == SCHEMA_VERSION
    schema_sql = _sqlite3.connect(str(db_path)).execute(
        "SELECT sql FROM sqlite_master WHERE name = 'evaluation_definitions'"
    ).fetchone()[0]
    code = main(["evaluate", "show", "--experiment-id", "absent", "--json"])
    assert code == 0
    payload = _json.loads(capsys.readouterr().out)
    assert payload["experiment_id"] == "absent"
    assert payload["items"] == []
    assert _read_user_version(db_path) == SCHEMA_VERSION
    # 只读诊断不改写 schema（表 DDL 原样）
    assert _sqlite3.connect(str(db_path)).execute(
        "SELECT sql FROM sqlite_master WHERE name = 'evaluation_definitions'"
    ).fetchone()[0] == schema_sql


# ---------------------------------------------------------------------------
# T11（c）：CLI JSON 纪律（plan T11，spec 第 6 节）—— 只解析 stdout、
# stderr 单独脱敏、验明身份与结论结构后才匹配退出码；同码异常按结构甄别。
#
# 真实组合根 + 临时账本 + 真实评分 worker 后台排水执行 evaluate replay
# --policy 单例策略全链路；单例策略经 T11 夹具生成器产出
# （tests/e2e/evaluation_gate_fixtures.py，与 tests/e2e/
# test_evaluation_gate_fixtures.py 同一加载方式）。
# ---------------------------------------------------------------------------
import importlib.util as _importlib_util
import json as _json
import sys as _sys
import threading as _threading
from pathlib import Path as _Path

_gfx_spec = _importlib_util.spec_from_file_location(
    "evaluation_gate_fixtures",
    _Path(__file__).resolve().parents[2]
    / "tests/e2e/evaluation_gate_fixtures.py",
)
gfx = _importlib_util.module_from_spec(_gfx_spec)
_sys.modules[_gfx_spec.name] = gfx
_gfx_spec.loader.exec_module(gfx)


def _drain_evaluation_worker(store, evidence, stop_event):
    """真实 EvaluationWorker 后台排水线程（与 CLI 运行时同一账本/证据库）。"""
    import asyncio

    worker = gfx._make_worker(store, evidence)

    async def loop():
        while not stop_event.is_set():
            job = await worker.claim()
            if job is None:
                await asyncio.sleep(0.02)
                continue
            await worker.process(job)

    asyncio.run(loop())


class TestGateCliJsonDiscipline:
    def _install_runtime(self, monkeypatch, tmp_path):
        from app.infrastructure.evaluation.evidence_store import (
            LocalEvidenceStore,
        )

        db_path = _install_real_composition_root(monkeypatch, tmp_path)
        runtime = evaluate_cmd._load_evaluation_runtime()
        evidence = LocalEvidenceStore(
            tmp_path / "snapshots", runtime.store
        )
        return runtime, evidence

    def test_replay_singleton_gate_stdout_json_identity_and_structure(
        self, monkeypatch, tmp_path, capsys
    ):
        """AC08 replay 句（CLI 路径）：真实 evaluate replay --policy 单例
        策略 -> 退出码 0；stdout 恰为一份完整结论 JSON（截断/污染即解析
        失败），验明身份（experiment_id 与账本实验行/冻结映射一致）与结论
        结构后才匹配退出码；happy path stderr 为空（stderr 单独脱敏的
        输入为空）。"""
        runtime, evidence = self._install_runtime(monkeypatch, tmp_path)
        import asyncio as _asyncio

        seeded = _asyncio.run(gfx.seed_replay_source_sample(
            runtime.store, evidence,
            subject_id="online-agent-run-cli-gate-1",
        ))
        policy_path = tmp_path / gfx.SINGLETON_POLICY_FILENAME
        gfx.write_singleton_policy(tmp_path)

        stop = _threading.Event()
        worker_thread = _threading.Thread(
            target=_drain_evaluation_worker,
            args=(runtime.store, evidence, stop),
            daemon=True,
        )
        worker_thread.start()
        try:
            code = main([
                "evaluate", "replay",
                "--name", "cli-gate-replay",
                "--source-sample-ids", seeded["sample_id"],
                "--evaluator", "agent.tool_contract@v1",
                "--dataset-id", "e2e-gate-replay-smoke",
                "--dataset-version", "v1",
                "--dataset-hash", "b" * 64,
                "--policy", str(policy_path),
                "--wait-timeout", "60",
                "--json",
            ])
        finally:
            stop.set()
            worker_thread.join(timeout=10)
        captured = capsys.readouterr()
        # 退出码：结论结构核验通过后匹配（gate_pass -> 0）
        assert code == 0
        # stderr 单独脱敏：happy path 无任何 stderr 输出
        assert captured.err == ""
        # stdout 恰为一份完整结论 JSON（空/截断/污染 -> json.loads 失败）
        payload = _json.loads(captured.out)
        assert payload["schema_version"] == "2"
        assert payload["state"] == "gate_pass"
        assert payload["policy_version"] == "gate-smoke-replay-v1"
        # 验明身份：experiment_id 非空且与账本实验行/冻结映射一致
        experiment_id = payload["experiment_id"]
        assert experiment_id
        row = _asyncio.run(
            runtime.store.get_experiment(experiment_id)
        )
        assert row["experiment_id"] == experiment_id
        manifest = _json.loads(row["manifest_json"])
        assert manifest["case_ids"] == [seeded["subject_id"]]
        assert manifest["item_mapping"] == {
            f"{seeded['subject_id']}#r0": [seeded["subject_id"], 0],
        }
        # 结论结构：三覆盖、均值、指标与正式资格
        metric = payload["metrics"][0]
        assert metric["metric_name"] == gfx.REPLAY_METRIC
        assert metric["valid_value_coverage"] == 1.0
        assert metric["decidable_coverage"] == 1.0
        assert metric["complete_case_coverage"] == 1.0
        assert metric["macro_value"] == 1.0
        assert metric["gate_eligible"] is True
        assert metric["advisory_only"] is False

    def test_operational_failure_stdout_has_no_conclusion_json(
        self, monkeypatch, tmp_path, capsys
    ):
        """同码异常甄别：操作型失败（策略文件缺失）退 2，stdout 无任何
        结论 JSON（结构甄别不误判为结论），stderr 单独带 error 脱敏输出。"""
        self._install_runtime(monkeypatch, tmp_path)
        code = main([
            "evaluate", "replay",
            "--name", "cli-gate-operational",
            "--source-sample-ids", "absent-sample",
            "--evaluator", "agent.tool_contract@v1",
            "--dataset-id", "e2e-gate-replay-smoke",
            "--dataset-version", "v1",
            "--dataset-hash", "b" * 64,
            "--policy", str(tmp_path / "absent-policy.json"),
            "--json",
        ])
        captured = capsys.readouterr()
        assert code == 2
        assert captured.out.strip() == ""
        assert "error:" in captured.err


def test_infrastructure_error_conclusion_stdout_distinguishable(
    runtime, capsys, dataset_path, policy_path,
):
    """同码异常甄别：infrastructure_error 结论退 2 但 stdout 携带完整
    结论 JSON（state/experiment_id 结构可验）——与操作型失败（stdout
    空）结构可区分，harness 先验结构再匹配退出码。"""
    from app.application.evaluation_experiment import ExperimentRunReport

    runtime.install(
        runner=FakeRunner(
            ExperimentRunReport(
                experiment_id="exp-infra",
                mode="execute",
                name="nightly",
                frozen_snapshot={},
                metrics=("agent.task_success",),
                items=(),
            )
        ),
        store=FakeStore(),
        service=FakeService(),
        gate=FakeGate(_conclusion(INFRASTRUCTURE_ERROR)),
    )
    code = main(_run_argv(dataset_path, policy_path))
    captured = capsys.readouterr()
    assert code == 2
    payload = _json.loads(captured.out)
    assert payload["state"] == "infrastructure_error"
    assert payload["experiment_id"] == "exp-infra"
    assert captured.err == ""


class TestGateCliJsonDisciplineWiring:
    """evaluation_e2e.sh 实验段接线锁定（T11 S3；宿主无 Docker，结构合同
    静态断言）：CLI JSON 只解析 stdout（禁止 2>&1 混流后当 JSON 解析）、
    正式单例 replay 门禁经预检与延期分类接线。"""

    SCRIPT = (
        _Path(__file__).resolve().parents[2] / "tests/e2e/evaluation_e2e.sh"
    )

    def _content(self) -> str:
        return self.SCRIPT.read_text(encoding="utf-8")

    def test_replay_cli_json_parses_stdout_only(self) -> None:
        content = self._content()
        # 纪律：CLI JSON 只解析 stdout —— 禁止 2>&1 混流后当 JSON 解析
        assert "--json 2>&1" not in content
        # 结构/身份核验入口存在（先核验后匹配退出码）
        assert "verify_gate_cli_output" in content

    def test_formal_singleton_replay_gate_wired_with_policy_fixture(
        self,
    ) -> None:
        content = self._content()
        # 正式单例 replay 门禁接线（经预检与延期分类）+ 仓库夹具策略
        assert "experiment-replay-gate" in content
        assert "gate-policy-singleton.json" in content


class TestGateSkipDetectionSemantics:
    """T11 审阅 Issue 1 修复锚定：experiment-replay-gate SKIP 记录存在且
    状态为 SKIP 时，experiment 用例必须判通过（report_case pass 被执行）。

    record_check 的真实 JSONL 字段序为 parent_run_id, run_id, check_id,
    case_id, attempt, status, ...——单段 grep 同时匹配 check_id 与 status
    永远失配（case_id/attempt 夹在中间）。测试从 evaluation_e2e.sh 提取
    report_case pass experiment 的守卫块原样执行：合法 SKIP 记录必须放行，
    PASS 记录（非 SKIP）与无记录不得放行。"""

    SCRIPT = (
        _Path(__file__).resolve().parents[2] / "tests/e2e/evaluation_e2e.sh"
    )

    def _guard_block(self) -> str:
        import re as _re

        content = self.SCRIPT.read_text(encoding="utf-8")
        match = _re.search(
            r'(if \[ "\$REPLAY_COUNT" -ge 1 \] && \{.*?report_case pass'
            r" experiment\nfi)",
            content,
            _re.S,
        )
        assert match, "evaluation_e2e.sh 缺少 report_case pass experiment 守卫块"
        return match.group(1)

    @staticmethod
    def _record(status: str) -> str:
        return _json.dumps(
            {
                "parent_run_id": None,
                "run_id": "run-1",
                "check_id": "experiment-replay-gate",
                "case_id": None,
                "attempt": 1,
                "status": status,
                "expected": "gate_pass/0",
                "actual": status,
                "reason": "dependency_missing",
                "target": {},
            },
            ensure_ascii=False,
        )

    def _run_guard(self, tmp_path, *, status, gate_ok) -> str:
        import subprocess as _subprocess

        results = tmp_path / "results.jsonl"
        if status is not None:
            results.write_text(
                self._record(status) + "\n", encoding="utf-8"
            )
        script = "\n".join([
            "set -uo pipefail",
            'RESULTS_JSONL="$1"; REPLAY_COUNT="$2"; GATE_GATE_OK="$3"',
            'report_case() { printf "PASSED\\n"; }',
            self._guard_block(),
        ])
        proc = _subprocess.run(
            ["bash", "-c", script, "_", str(results), "1", ("1" if gate_ok else "0")],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        return proc.stdout

    def test_skip_record_executes_report_case_pass(self, tmp_path):
        assert self._run_guard(tmp_path, status="SKIP", gate_ok=False) == (
            "PASSED\n"
        )

    def test_pass_record_does_not_execute_report_case_pass(self, tmp_path):
        assert self._run_guard(tmp_path, status="PASS", gate_ok=False) == ""

    def test_no_record_gate_ok_executes_report_case_pass(self, tmp_path):
        assert self._run_guard(tmp_path, status=None, gate_ok=True) == (
            "PASSED\n"
        )

    def test_no_record_gate_not_ok_does_not_execute(self, tmp_path):
        assert self._run_guard(tmp_path, status=None, gate_ok=False) == ""
