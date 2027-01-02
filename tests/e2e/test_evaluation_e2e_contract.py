"""T22 静态合同测试（宿主机，无 Docker 依赖）。

锁定评估 E2E 的编排合同，不执行任何业务逻辑：

- 评估覆盖固定 3 样本三元对账、实验和接入边界，禁止主动启停 Langfuse；
- tests/e2e/run.sh 接入评估用例（all 套件 + 独立入口），保持三节
  报告契约与串行编排约束（无套件并行）；
- result_report.py 支持评估套件报告（评估分类、case 初始化、finish 落
  result.md 表格）。

RED 纪律：本测试先于脚本与接入编写，先真实失败，实现后同命令 GREEN。
"""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

E2E_DIR = Path(__file__).resolve().parent
REPO_ROOT = E2E_DIR.parent.parent


def _read(name: str) -> str:
    return (E2E_DIR / name).read_text(encoding="utf-8")


def _extract_function(content: str, name: str) -> str:
    """逐字提取 shell 函数定义（行为级测试直接执行真实函数体）。"""
    start = content.index(f"{name}() {{")
    end = content.index("\n}", start)
    return content[start:end + 2]


class TestEvaluationScriptExists:
    def test_script_exists_and_executable(self) -> None:
        path = E2E_DIR / "evaluation_e2e.sh"
        assert path.is_file(), "tests/e2e/evaluation_e2e.sh 不存在"
        mode = path.stat().st_mode
        assert mode & stat.S_IXUSR, "evaluation_e2e.sh 缺少可执行位"

    def test_script_bash_syntax_valid(self) -> None:
        path = E2E_DIR / "evaluation_e2e.sh"
        proc = subprocess.run(
            ["bash", "-n", str(path)], capture_output=True, text=True
        )
        assert proc.returncode == 0, proc.stderr

    def test_script_reuses_e2e_environment(self) -> None:
        content = _read("evaluation_e2e.sh")
        assert 'source "$(dirname "${BASH_SOURCE[0]}")/environment.sh"' in content
        assert "e2e_environment default" in content


class TestEvaluationScriptStructure:
    """S1 三个核心用例与补充故障矩阵的结构合同（关键标记逐项锁定）。"""

    def _content(self) -> str:
        return _read("evaluation_e2e.sh")

    def test_compose_override_enables_evaluation(self) -> None:
        content = self._content()
        # B 类总闸与 producer 凭据经 compose override 注入（Docker 内生效）
        assert "N_AGENT_EVALUATION_ENABLED" in content
        assert "N_AGENT_EVALUATION_PRODUCER_TOKEN" in content
        assert "COMPOSE_FILE" in content

    def test_producer_auth_matrix(self) -> None:
        content = self._content()
        # producer 通道 + 错误认证 401 用例
        assert "/evaluation/producer/messages" in content
        assert "401" in content

    def test_three_fixed_samples(self) -> None:
        content = self._content()
        # 固定 3 个已知 sample（对账分母）
        assert re.search(r"e2e-eval-fixed-[0-9]", content)

    def test_ledger_path_shared_with_sessions(self) -> None:
        content = self._content()
        # 共享账本：与会话库同生命周期，经 compose override 注入默认路径，
        # 应用/容器内 CLI/账本探针共用同一配置；不按 RUN_TAG 隔离、不删除
        assert 'EVALUATION_DB="/app/locals/evaluations.db"' in content
        assert "N_AGENT_EVALUATION_LEDGER_PATH" in content
        assert "evaluations-$RUN_TAG" not in content
        assert "INSTALL_ROOT" not in content
        # 账本探针使用同一变量（容器内只读 SQLite）
        assert 'compose exec -T n-agent python - "$EVALUATION_DB"' in content
        # E2E 不注册持久评估器定义，复用共享账本既有定义
        assert "register_definition" not in content

    def test_judge_uses_shared_deployment_config(self) -> None:
        content = self._content()
        # Judge 不注入覆盖，使用共享部署配置并从自检端点取生效模型
        assert "N_AGENT_EVALUATION_JUDGE_PROVIDER_BASE_URL" not in content
        assert "/chat/evaluations/judge-model" in content
        assert "effective_model" in content
        # replay 复用线上启用的 canonical 定义（含 experiment_item 目标），
        # 不再注册 -replay 副本污染共享账本评估器列表
        assert "$METRIC_JUDGE-replay" not in content
        assert "chat/evaluations/evaluators?definition_id=$METRIC_JUDGE" in content
        assert '--evaluator "$METRIC_JUDGE@$REPLAY_EVALUATOR_VERSION"' in content
        assert "$EFFECTIVE_JUDGE_MODEL" in content

    def test_three_way_reconciliation(self) -> None:
        content = self._content()
        # 本地账本（容器内只读 SQLite）+ Langfuse Score API + Loki 事件
        assert "$EVALUATION_DB" in content
        assert "n-langfuse-web:3000/api/public" in content
        assert "gen_ai.evaluation.result" in content

    def test_diff_classification(self) -> None:
        content = self._content()
        # 差额分类（AC11）：unlinked / pending / superseded
        for word in ("unlinked", "pending", "superseded"):
            assert word in content, f"差额分类缺少 {word}"

    def test_execute_replay_experiment_in_container(self) -> None:
        content = self._content()
        # evaluate CLI 必须容器内执行（evaluate replay）；KB execute 检查
        # （T8）拆出整套服务重建初始化路径，经隔离适配器容器内真实编排
        assert "evaluate replay" in content
        assert "evaluation_kb_adapter.py" in content

    def test_kb_execute_runs_via_isolated_adapter_orchestration(self) -> None:
        adapter = _read("evaluation_kb_adapter.py")
        # KB execute 经真实编排执行（KBDirectTargetRunner 注入本轮索引检索
        # 闭包 + EvaluationExperimentRunner），不调用被测计分函数生成期望值
        assert "KBDirectTargetRunner" in adapter
        assert "EvaluationExperimentRunner" in adapter
        assert "run_kb_check" in adapter

    def test_suite_does_not_control_langfuse_stack(self) -> None:
        content = self._content()
        assert "langfuse/restart.sh" not in content
        assert "lf_stack" not in content
        assert "report_case begin fault" not in content

    def test_unsampled_unlinked_case(self) -> None:
        content = self._content()
        # 未采样/无 Trace → unlinked（AC08）
        assert "unlinked" in content

    def test_window_gauge_reconciliation(self) -> None:
        content = self._content()
        # 24h current Gauge 与 current 视图一致（AC11）
        assert "nagent_evaluation_window_" in content

    def test_sentinel_redaction_check(self) -> None:
        content = self._content()
        # 敏感哨兵不得外发（Loki / Langfuse 双出口）
        assert "SENTINEL" in content

    def _sentinel_block(self) -> str:
        content = self._content()
        start = content.index(
            "# 敏感哨兵：凭据形态不出现在 Loki 事件、v3 回读响应与冻结投递 payload")
        rec = content.rindex("record_check sentinel-redaction")
        end = content.index("\nfi", rec)
        line_end = content.index("\n", end + 1)
        return content[start:line_end + 1]

    def _run_sentinel_block(self, recon_ok: str, *, frozen: str = ""):
        """提取脚本哨兵区在 bash 中真实执行（stub ledger_query/record_check），
        锁定 RECON_OK 失败路径行为契约（不止静态文本）。recon_ok=1 时按生产
        前置注入已采集的腿输入（Loki/Langfuse 回读原始载荷）；recon_ok=0 时
        保持未定义——与 201706 轮真实失败路径一致。"""
        block = self._sentinel_block()
        legs = 'LOKI_RAW=""\nLF_BODY="{}"\n' if recon_ok == "1" else ""
        script = (
            "set -uo pipefail\n"
            "RECON_OK=%s\n" % recon_ok
            + legs
            + 'SENTINEL="E2EEVALSENTINEL-credentials"\n'
            + 'RECON_SEED="2026-12-25T00:00:00Z"\n'
            + 'ledger_query() { printf "%s" "$FROZEN_STUB"; }\n'
            + 'record_check() { printf "%s\\n" "$*" >> "$CAPTURE_FILE"; }\n'
            + block
        )
        with tempfile.TemporaryDirectory() as tmp:
            capture = Path(tmp) / "capture.txt"
            script_path = Path(tmp) / "sentinel.sh"
            script_path.write_text(script, encoding="utf-8")
            proc = subprocess.run(
                ["bash", str(script_path)],
                capture_output=True, text=True,
                env={**os.environ, "FROZEN_STUB": frozen,
                     "CAPTURE_FILE": str(capture)},
                check=False, timeout=30,
            )
            lines = (capture.read_text(encoding="utf-8").splitlines()
                     if capture.exists() else [])
        return proc, lines

    def test_sentinel_check_fails_closed_when_recon_not_ok(self) -> None:
        # Important-1（run 20261225-115019-201706 实证）：RECON_OK=0 时
        # Loki/Langfuse 哨兵腿缺输入（LOKI_RAW/LF_BODY 未采集），未知必需
        # 状态必须 FAIL 并注明原因，禁止 unbound variable 后静默 no-op PASS
        proc, lines = self._run_sentinel_block(recon_ok="0")
        assert proc.returncode == 0, proc.stderr
        assert "unbound variable" not in proc.stderr, proc.stderr
        assert lines, "哨兵块未产出 record_check 记录"
        assert lines[0].startswith("sentinel-redaction FAIL"), lines

    def test_sentinel_check_passes_with_clean_legs_when_recon_ok(self) -> None:
        proc, lines = self._run_sentinel_block(recon_ok="1")
        assert proc.returncode == 0, proc.stderr
        assert "unbound variable" not in proc.stderr, proc.stderr
        assert lines and lines[0].startswith("sentinel-redaction PASS"), lines

    def test_sentinel_check_fails_on_frozen_payload_leak(self) -> None:
        proc, lines = self._run_sentinel_block(
            recon_ok="1", frozen="payload E2EEVALSENTINEL-credentials leak")
        assert proc.returncode == 0, proc.stderr
        assert lines and lines[0].startswith("sentinel-redaction FAIL"), lines

    def test_deletion_conflict_case(self) -> None:
        content = self._content()
        # 迟到样本携带已删文档版本 → 409 deletion_conflict（AC19 竞态面）
        assert "deletion_conflict" in content

    def test_idempotent_resubmit_case(self) -> None:
        content = self._content()
        # 同 producer_event_id 重试不重复样本（AC03）
        assert "producer_event_id" in content

    def test_report_lifecycle(self) -> None:
        content = self._content()
        # 两节报告契约：result_report 初始化 + finish 输出 RESULT_FILE/REPORT_DIR
        assert "result_report.py" in content
        assert "init-evaluation" in content
        assert "finish" in content

    def test_environment_restore_trap(self) -> None:
        content = self._content()
        # 环境恢复：退出时还原原 COMPOSE_FILE 部署（不残留评估 override）
        assert "trap" in content
        assert "force-recreate" in content


class TestT8IsolatedKBAndChecklist:
    """T8 交付（plan-261222）：T19 桩删除、KB 拆出重建路径、计数条件改
    check 项、冻结清单落 REPORT_DIR、依赖前置显式登记。"""

    def _content(self) -> str:
        return _read("evaluation_e2e.sh")

    def _adapter(self) -> str:
        return _read("evaluation_kb_adapter.py")

    def test_t19_stub_removed(self) -> None:
        content = self._content()
        # (a) T19 过时提示与计数桩删除（spec 第 3 节）
        assert "T19" not in content, "T19 桩文案仍存在"
        assert "预期 0" not in content
        assert "KB_SCORED" not in content

    def test_kb_precheck_runs_before_service_init(self) -> None:
        content = self._content()
        # (b) 数据集预检在服务初始化（override 注入/重建）之前运行，
        # 预检通过即运行隔离检查，不依赖整套服务重建初始化路径
        assert "evaluation_kb_checker.py" in content
        assert "precheck --dataset-dir" in content
        assert content.index("precheck --dataset-dir") < content.index("OVERRIDE_DIR="), (
            "KB 预检必须在 override/重建初始化之前"
        )

    def test_kb_check_uses_isolated_ledger_and_real_test_index(self) -> None:
        adapter = self._adapter()
        # (b) 隔离账本（本轮 scratch 库）+ 真实测试索引适配器（T7 契约）
        assert "import_index" in adapter
        assert "wait_ready" in adapter
        assert "routed_index_id" in adapter
        assert "N_AGENT_KB_BASE_URL" in adapter
        # routed_index_id != 本轮 index_id 即判默认库回退阻断
        assert "默认库回退" in adapter
        # 首次外部写入前必须先完成只读路由探测（阻断时零写入）
        assert "probe_routing" in adapter

    def test_kb_check_ledger_run_scoped(self) -> None:
        # 跨轮隔离断言：KB 检查账本按本轮 scratch 命名，不复用共享账本
        adapter = self._adapter()
        assert "eval-e2e-kb-ledger" in adapter
        assert "/app/locals/evaluations.db" not in adapter, (
            "KB 隔离检查禁止复用共享账本"
        )
        assert "run_tag" in adapter or "RUN_TAG" in adapter

    def test_count_conditions_judged_via_check_records(self) -> None:
        content = self._content()
        # (c) 计数型成功条件改为经 result_report 判定链路的检查项
        # （expected/actual/verdict 逐项落盘），计数仅作观测
        for check_id in (
            "kb-precheck", "kb-isolated-recall",
            "recon-ledger-results", "recon-delivery-terminal",
            "recon-langfuse-scores", "recon-loki-events",
            "recon-reconciliation-table", "recon-window-gauge",
            "experiment-replay", "producer-auth-401",
            "producer-idempotent-resubmit", "unlinked-real-run-projection",
            "late-sample-deletion-conflict", "sentinel-redaction",
        ):
            assert f"record_check {check_id}" in content, f"缺少检查项记录: {check_id}"
        # 计数不足不再直接终止套件（单项失败不阻断安全独立项）
        for legacy in (
            "个 Judge 结果未在",
            "Langfuse Score 未全部匹配",
            "Loki 评估事件未全部可见",
            "replay 实验未在",
            "投递未在",
        ):
            assert legacy not in content, f"计数型 fail 桩残留: {legacy}"

    def test_suite_checklist_frozen_into_report_dir(self) -> None:
        content = self._content()
        # (d) 冻结清单：suite/代码摘要/镜像/配置摘要/夹具版本/检查清单落
        # REPORT_DIR（AC01）；测试后不可缩小（判定按冻结清单左连接计数）
        assert "checklist.json" in content
        assert "freeze_checklist" in content
        for field in ("code_digest", "worktree_digest", "image_fingerprint",
                      "config_digest", "fixture_versions", "sampling_rate"):
            assert field in content, f"冻结清单缺字段: {field}"
        assert "results.json" in content
        # 判定经 e2e_verdicts 按冻结清单重算（v3 单层直跑，禁止 --scope）
        assert "e2e_verdicts.py" in content
        assert "--scope" not in content, "evaluate 调用不得携带 --scope（v3 单层判定）"

    def test_dedicated_instance_items_registered_dependency_missing(self) -> None:
        content = self._content()
        # (e) 依赖前置项（专用实例相关）显式登记 SKIP(dependency_missing)，
        # 不计通过数，且总判定不得输出 PASS（spec 第 2/8 节）
        assert "vision-positive-dedicated" in content
        assert "task-terminal-dedicated" in content
        assert "spec-261219-dedicated-instance" in content
        assert "dependency_missing" in content

    def test_kb_adapter_host_importable_without_app_deps(self) -> None:
        import importlib.util

        source = self._adapter()
        # 宿主可单测：模块顶层不 import app.*（容器内执行路径惰性导入）
        top_level = source.split("class ")[0]
        assert "from app." not in top_level
        assert "import app" not in top_level
        spec = importlib.util.spec_from_file_location(
            "evaluation_kb_adapter", str(E2E_DIR / "evaluation_kb_adapter.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        assert hasattr(module, "RealKBAdapter")
        assert hasattr(module, "evaluate_routing_probe")

    def test_kb_adapter_routing_probe_blocks_without_route_evidence(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "evaluation_kb_adapter", str(E2E_DIR / "evaluation_kb_adapter.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        index_id = "e2e-kb-index-abc123"
        # 无路由证据（routed_index_id 缺失/不符）→ 默认库回退阻断
        for response in (None, {}, {"evaluation_context": None},
                         {"evaluation_context": {"corpus_revision": "r1"}}):
            verdict = module.evaluate_routing_probe(response, index_id=index_id)
            assert verdict["verdict"] == "blocked", response
            assert any("默认库回退" in reason for reason in verdict["reasons"])
        # 路由证据匹配本轮 index_id → 放行
        ok = module.evaluate_routing_probe(
            {"evaluation_context": {"routed_index_id": index_id}}, index_id=index_id)
        assert ok["verdict"] == "pass"
        assert ok["routed_index_id"] == index_id

    def test_kb_adapter_query_case_mapping_requires_unique_queries(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "evaluation_kb_adapter", str(E2E_DIR / "evaluation_kb_adapter.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        cases = [{"case_id": "c1", "input": {"turns": [{"query": "q1"}]}},
                 {"case_id": "c2", "input": {"turns": [{"query": "q2"}]}}]
        mapping = module.map_queries_to_cases(cases)
        assert mapping == {"q1": "c1", "q2": "c2"}
        # 同名 query 无法唯一归属 → 契约错误（禁止按时间猜配）
        with pytest.raises(ValueError):
            module.map_queries_to_cases([
                {"case_id": "c1", "input": {"turns": [{"query": "q1"}]}},
                {"case_id": "c2", "input": {"turns": [{"query": "q1"}]}}])


    def test_container_wiring_checker_registers_module_in_sys_modules(
            self, tmp_path) -> None:
        """回归（T13 Docker 实跑发现）：ContainerWiring.checker() 经
        module_from_spec 动态加载 checker 时必须先注册 sys.modules——
        checker 含 __future__ annotations + frozen dataclass 时，
        dataclasses._is_type 执行 sys.modules.get(cls.__module__).__dict__
        解析注解；未注册返回 None → AttributeError，kb-isolated-recall
        在容器内全部失败。"""
        adapter = self._adapter_module()
        checker_file = tmp_path / "fake_checker.py"
        checker_file.write_text(
            "from __future__ import annotations\n"
            "from dataclasses import dataclass\n"
            "\n"
            "@dataclass(frozen=True)\n"
            "class Case:\n"
            "    case_id: str\n",
            encoding="utf-8")
        wiring = adapter.ContainerWiring("t-wiring-reg")
        wiring.checker_path = str(checker_file)
        module = wiring.checker()
        assert module.Case(case_id="c1").case_id == "c1"
        assert sys.modules.get("kb_checker") is module

    def _adapter_module(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "evaluation_kb_adapter", str(E2E_DIR / "evaluation_kb_adapter.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_restore_rebuild_rebases_isolation_baseline(self) -> None:
        content = self._content()
        # 基线交接（T22 两段式身份，回归 20261230-224507 判定 PASS 但入口
        # 退出 1）：恢复重建是 cleanup 复核通过后本轮自己的受控重建，成功
        # 后必须以 rebuild-allowed 输出名（isolation-restore-reverify.json）
        # 封口重 derive 基线，父入口 EXIT write-lock 复核随新基线放行；
        # 重建失败与封口失败都不得判通过
        restore_idx = content.index("COMPOSE_FILE=\"$ORIGINAL_FILES\"")
        window = content[restore_idx:content.index(
            "restore_evaluation_config", restore_idx)]
        assert "docker compose up -d --force-recreate" in window
        assert "isolation-restore-reverify.json" in window, (
            "恢复重建成功后必须执行 rebuild-allowed 封口重 derive 基线")
        assert "e2e_isolation_verify" in window
        assert "恢复重建后基线重 derive 失败" in window
        assert "final_rc=2" in window
        assert "final_rc=1" in window

    def test_reconciliation_restore_rebuild_rebases_isolation_baseline(self) -> None:
        content = _read("evaluation_reconciliation.sh")
        # 对账套件 EXIT 恢复同款基线交接：恢复重建成功分支必须执行封口
        # 重 derive；漂移跳过与重建失败分支保持拒绝恢复语义
        assert "isolation-restore-reverify.json" in content
        drift_idx = content.index("isolation-leftover.json")
        restore_idx = content.index("COMPOSE_FILE=\"$restored\"")
        seal_idx = content.index("isolation-restore-reverify.json")
        assert drift_idx < restore_idx < seal_idx, (
            "对账套件恢复序列必须为 复核 -> 恢复重建 -> rebuild-allowed 封口")
        assert "恢复重建后基线重 derive 失败" in content

    def test_fake_provider_install_is_single_site(self) -> None:
        content = self._content()
        # 缺陷 2：fake provider 安装必须单一安装点——重复安装会在共享实例
        # 或已恢复的真实 Provider 上残留 fake 会话（共享实例误配的写入面）
        for name in ("install_fake_llm", "record_original_provider",
                     "install_fake_provider"):
            # 调用点 = 独立成行的裸函数名（定义行带 `() {` 后缀，不算调用）
            call_sites = [ln for ln in content.splitlines()
                          if ln.strip() == name]
            assert len(call_sites) == 1, f"{name} 调用点必须唯一: {call_sites}"
        # 安装点前紧邻所有权复验：漂移即 fail，禁止重复安装掩盖
        lines = content.splitlines()
        install_idx = next(i for i, ln in enumerate(lines)
                           if re.match(r"install_fake_provider\s*$", ln))
        window = "\n".join(lines[max(0, install_idx - 15):install_idx])
        assert "e2e_isolation_verify" in window, (
            "fake provider 安装前必须复验实例所有权")

    def test_cleanup_removes_kb_scratch_ledger(self) -> None:
        content = self._content()
        # 缺陷 3：KB scratch 账本纳入本轮清理列表（跨轮残留即身份污染）；
        # T9：终态关闭负例 scratch 库与 helper 副本同样纳入清理
        instance = _read("evaluation_kb_instance.sh")
        assert "docker run --rm" in instance
        assert "--network none" in instance
        assert 'docker rm -fv "$vector_id"' in instance
        assert "eval-e2e-terminal-$RUN_TAG.db" in content
        assert "eval-e2e-artifact-assert-$RUN_TAG.py" in content

    def test_frozen_digests_cover_scheduling_chain_and_worktree(self) -> None:
        content = self._content()
        # 缺陷 4：code_digest 覆盖调度/判定链全部关键文件（内容变更必改
        # 摘要）；worktree 摘要 = HEAD + git diff HEAD + porcelain 逐文件
        # 内容摘要（同一脏状态的内容再变更也必改摘要）
        code_start = content.index('code_digest="$(cat')
        worktree_start = content.index('worktree_state="$(')
        code_block = content[code_start:worktree_start]
        for name in ("evaluation_e2e.sh", "run.sh", "result_report.py",
                     "e2e_verdicts.py", "e2e_isolation.py", "environment.sh",
                     "evaluation_kb_checker.py", "evaluation_kb_adapter.py",
                     "e2e_artifact_assert.py"):
            assert name in code_block, f"code_digest 未覆盖: {name}"
        worktree_block = content[worktree_start:content.index('git_head="$(git')]
        assert "diff HEAD" in worktree_block
        assert "rev-parse HEAD" in worktree_block
        assert "status --porcelain" in worktree_block
        assert "shasum -a 256" in worktree_block

    def test_kb_adapter_import_index_idempotent(self) -> None:
        import asyncio
        import hashlib

        adapter = self._adapter_module().RealKBAdapter(
            "http://kb.invalid", index_id="idx-1", run_tag="t1")
        paths: list[tuple[str, str]] = []

        def fake_request(method, path, payload=None, *, raw_body=None,
                         content_type=None):
            paths.append((method, path))
            if path == "/retrieval/search":
                return {"evaluation_context": {"routed_index_id": "idx-1", "corpus_revision": "v7"}}
            if path == "/documents":
                assert b"e2e_index_id=idx-1" in raw_body
                return {"id": "doc-1", "status": "indexed",
                        "tags": {"e2e_index_id": "idx-1", "source_revision": "d1"}}
            if path == "/documents/doc-1/chunks":
                return [{"id": "ch-1", "text": "alpha"}]
            return {}

        adapter._request_json = fake_request
        corpus = {"corpus_revision": "r1", "documents": [
            {"document_id": "doc-1", "document_revision": "d1",
             "chunks": [{"chunk_id": "ch-1", "text": "alpha"}]}]}
        first = asyncio.run(adapter.import_index(corpus, index_id="idx-1"))
        assert first["routed_index_id"] == "idx-1"
        assert first["index_version"] == "v7"
        assert first["inventory"] == [{
            "corpus_revision": "v7", "source_revision": "d1",
            "document_revision": hashlib.sha256(b"alpha").hexdigest(),
            "chunk_id": "ch-1", "text": "alpha"}]
        assert len([p for p in paths if p[1] == "/documents"]) == 1
        # 同轮重复导入（checker 内部二次调用）：返回同一结果，零重复写入
        second = asyncio.run(adapter.import_index(corpus, index_id="idx-1"))
        assert second == first
        with pytest.raises(RuntimeError, match="索引不匹配"):
            asyncio.run(adapter.import_index(corpus, index_id="other"))
        assert paths.count(("POST", "/documents")) == 1

    def test_kb_orchestration_imports_index_before_experiment(self) -> None:
        # 缺陷 1 顺序断言：隔离索引导入（含语料上传）必须先于任何检索与
        # 实验执行——实验检索必须打到本轮已导入的真实测试索引
        import asyncio

        module = self._adapter_module()
        events: list[str] = []
        wiring = _OrderRecordingWiring(events)

        report = asyncio.run(module.run_isolated_kb_check("t1", wiring=wiring))
        assert report["verdict"] == "pass", report
        assert events[0] == "probe"
        assert "import" in events
        # 导入先于实验执行与最终核对
        assert events.index("import") < events.index("execute")
        assert events.index("import") < events.index("final_check")
        # 检索只发生在导入之后（不得对空索引/默认库检索）
        retrieves = [i for i, e in enumerate(events)
                     if e.startswith("retrieve:")]
        assert retrieves, "实验阶段应产生检索调用"
        assert min(retrieves) > events.index("import")

    def test_kb_orchestration_import_failure_blocks_experiment(self) -> None:
        # 缺陷 1 fail-closed：隔离导入失败返回 stage=isolation 阻断，
        # 零实验执行、零检索调用
        import asyncio

        module = self._adapter_module()
        events: list[str] = []
        wiring = _OrderRecordingWiring(events, isolation_verdict="blocked")

        report = asyncio.run(module.run_isolated_kb_check("t1", wiring=wiring))
        assert report["verdict"] == "blocked"
        assert report["stage"] == "isolation"
        assert "execute" not in events
        assert "final_check" not in events
        assert not any(e.startswith("retrieve:") for e in events)


    def test_restore_writes_gated_by_restore_blocked(self) -> None:
        content = self._content()
        lines = content.splitlines()
        start = next(i for i, ln in enumerate(lines)
                     if "RESTORE_BLOCKED=0" in ln)
        # I2：两个共享配置写入口（Provider activate/DELETE 与 C 类配置
        # PATCH）必须处于停写门控内——漂移即停写，禁止恢复写掩盖漂移
        for name in ("restore_provider", "restore_evaluation_config"):
            call_idx = next(i for i in range(start, len(lines))
                            if lines[i].strip() == name)
            window = "\n".join(lines[max(0, call_idx - 2):call_idx])
            assert '[ "$RESTORE_BLOCKED" = "0" ]' in window, (
                f"{name} 必须纳入 RESTORE_BLOCKED 门控")
        # stop_fake_llm 是止损（终止本轮 fake 进程）不是配置写：保持无条件
        stop_idx = next(i for i in range(start, len(lines))
                        if lines[i].strip() == "stop_fake_llm")
        assert '[ "$RESTORE_BLOCKED" = "0" ]' not in \
            "\n".join(lines[max(0, stop_idx - 2):stop_idx])

    def test_cleanup_exit_code_and_gauge_env_param(self) -> None:
        content = self._content()
        # M1：cleanup 收口用显式 exit（EXIT trap 内 return 触发隐式 errexit）
        assert 'exit "$final_rc"' in content
        assert 'return "$final_rc"' not in content
        # M6：Gauge 数值判定经 env 传参（禁止字符串插值进 python -c）
        assert 'float(os.environ["GAUGE_CURRENT"]' in content
        assert "float('$GAUGE_VALUE'" not in content

    def test_kb_capture_response_deep_copied_before_stamp(self) -> None:
        # I1：捕获必须深拷贝原始响应——run_target 在 retrieve 返回后对缺失
        # corpus_revision 的 results 行原地盖章（补版本），浅拷贝的行 dict
        # 与调用方共享，盖章会污染"补版本前原始响应"证据
        import asyncio

        adapter = self._adapter_module().RealKBAdapter(
            "http://kb.invalid", index_id="idx-1", run_tag="t1")

        def fake_request(method, path, payload=None, *, raw_body=None,
                         content_type=None):
            assert path == "/retrieval/search"
            return {"evaluation_context": {"routed_index_id": "idx-1",
                                           "retrieval_id": "ret-1"},
                    "results": [{"chunk_id": "ch-1", "score": 0.42}]}

        adapter._request_json = fake_request
        adapter.set_case_mapping({"q1": "c1"})
        result = asyncio.run(adapter.retrieve_with_capture(
            {"query": "q1", "top_k": 5, "filters": {}}))
        assert result["retrieval_id"] == "ret-1"
        assert adapter.captures[0]["item_id"] == "c1"
        # run_target 式原地盖章：缺失 corpus_revision 的行被补版本写入
        for row in result["results"]:
            row.setdefault("corpus_revision", "r-stamped")
        # 捕获证据保持原始响应：不含盖章值
        captured_rows = adapter.captures[0]["response"]["results"]
        assert captured_rows == [{"chunk_id": "ch-1", "score": 0.42}]
        assert all("corpus_revision" not in row for row in captured_rows)

    def test_kb_adapter_wait_ready_fail_closed_on_empty_upload(self) -> None:
        # M2：空上传清单直接判就绪是假绿——wait_ready 必须按实际上传文档
        # ID 校验，没有任何上传文档时 fail-closed，绝不发起就绪轮询；
        # 索引不匹配同样 fail-closed
        import asyncio

        adapter = self._adapter_module().RealKBAdapter(
            "http://kb.invalid", index_id="idx-1", run_tag="t1")

        def no_poll(method, path, payload=None, *, raw_body=None,
                    content_type=None):
            raise AssertionError("空上传清单不得发起就绪轮询请求")

        adapter._request_json = no_poll
        assert asyncio.run(adapter.wait_ready("idx-1", 0.5)) is False
        adapter._document_ids = ["doc-1"]
        assert asyncio.run(adapter.wait_ready("idx-2", 0.5)) is False

    def test_kb_adapter_wait_ready_validates_documents_by_id_and_tags(self) -> None:
        # M2：按实际上传文档 ID 轮询 /documents/{id}，逐文档校验 status
        # 终态与 e2e_index_id 标签归属；缺失与错索引反例一律 False
        import asyncio

        adapter = self._adapter_module().RealKBAdapter(
            "http://kb.invalid", index_id="idx-1", run_tag="t1")
        calls: list[str] = []
        documents = {
            "doc-1": {"id": "doc-1", "status": "indexed",
                      "tags": {"e2e_index_id": "idx-1"}},
            "doc-2": {"id": "doc-2", "status": "indexed",
                      "tags": {"e2e_index_id": "idx-1"}},
        }

        def fake_request(method, path, payload=None, *, raw_body=None,
                         content_type=None):
            calls.append(path)
            return documents[path.rsplit("/", 1)[-1]]

        adapter._request_json = fake_request
        adapter._document_ids = ["doc-1", "doc-2"]
        assert asyncio.run(adapter.wait_ready("idx-1", 5.0)) is True
        assert calls == ["/documents/doc-1", "/documents/doc-2"]
        documents["doc-2"]["id"] = "doc-1"
        assert asyncio.run(adapter.wait_ready("idx-1", 5.0)) is False
        # 错索引反例：文档标签不属于本轮隔离索引 -> 立即 False
        documents["doc-2"] = {"id": "doc-2", "status": "indexed",
                              "tags": {"e2e_index_id": "idx-other"}}
        assert asyncio.run(adapter.wait_ready("idx-1", 5.0)) is False
        # 缺失反例：文档预算内不可读（如 404）-> False
        def missing(method, path, payload=None, *, raw_body=None,
                    content_type=None):
            raise RuntimeError("404 not found")

        adapter._request_json = missing
        assert asyncio.run(adapter.wait_ready("idx-1", 0.3)) is False
        # 失败终态反例：任一文档进入失败终态 -> False
        adapter._request_json = fake_request
        documents["doc-2"] = {"id": "doc-2", "status": "failed",
                              "tags": {"e2e_index_id": "idx-1"}}
        assert asyncio.run(adapter.wait_ready("idx-1", 5.0)) is False


class _OrderRecordingWiring:
    """记录编排事件顺序的假装配：锁定 run_isolated_kb_check 阶段顺序与
    fail-closed 行为（真实装配 ContainerWiring 只做 import 与组装）。"""

    def __init__(self, events, *, isolation_verdict="pass"):
        self.events = events
        self.isolation_verdict = isolation_verdict
        self.index_id = "e2e-kb-index-t1"
        self.dataset_dir = "/tmp/kb-smoke-v1"
        self.readiness_budget_seconds = 5.0

    def ready(self):
        return None

    def checker(self):
        wiring = self

        class _Checker:
            def load_dataset(self, dataset_dir):
                return ({"cases": [{"case_id": "c1", "input": {"turns": [
                    {"query": "q1"}]}}]}, b'{"documents": ["doc"]}')

            async def import_isolated_index(self, adapter, corpus, *,
                                            index_id,
                                            readiness_budget_seconds):
                wiring.events.append("import")
                await adapter.import_index(corpus, index_id=index_id)
                if wiring.isolation_verdict != "pass":
                    return {"verdict": "blocked",
                            "reasons": ["隔离索引导入失败"]}
                return {"verdict": "pass", "reasons": [], "inventory": []}

            async def run_kb_check(self, dataset_dir, *, index_adapter,
                                   query_page, experiment_id, index_id,
                                   captures):
                wiring.events.append("final_check")
                # 真实 checker 会再次导入（命中适配器幂等缓存）
                await index_adapter.import_index({}, index_id=index_id)
                return {"verdict": "pass", "stage": "check", "reasons": [],
                        "stages": {}}

        return _Checker()

    def make_adapter(self):
        wiring = self

        class _Adapter:
            def __init__(self):
                self.captures = []
                self._case_by_query = {}

            def set_case_mapping(self, mapping):
                self._case_by_query = dict(mapping or {})

            async def probe_routing(self):
                wiring.events.append("probe")
                return {"verdict": "pass", "reasons": [],
                        "routed_index_id": wiring.index_id}

            async def import_index(self, corpus_payload, index_id):
                wiring.events.append("import_index")
                return {"index_version": "v1",
                        "routed_index_id": wiring.index_id,
                        "inventory": []}

            async def retrieve_with_capture(self, request):
                wiring.events.append(f"retrieve:{request.get('query')}")
                return {"results": [], "chunks": []}

        return _Adapter()

    def build_runner(self, retrieve):
        wiring = self
        wiring.retrieve_fn = retrieve

        class _Store:
            async def query_results_page(self, *, experiment_id, cursor=None,
                                         limit=200):
                return [], None

        class _Report:
            experiment_id = "exp-1"

        class _Runner:
            async def execute(self, request):
                wiring.events.append("execute")
                await wiring.retrieve_fn({"query": "q1", "top_k": 5,
                                          "filters": {}})
                return _Report()

        return _Runner(), _Store()

    def load_dataset(self, kb, manifest, corpus, isolation):
        return {"cases": [{"case_id": "c1",
                           "input": {"turns": [{"query": "q1"}]}}]}

    async def execute_experiment(self, runner, dataset):
        return await runner.execute(dataset)


class TestT16LocalRequiredChecks:
    """T16（整改轮）：spec §8 闭清单 6 项必跑集成检查进冻结清单并参与
    判定（v3 单层，P0-3 CONFIRMED：6 项从未进 E2E 清单，违反 spec §8 + T12 自定
    标准"不能凭开发期 pytest 通过计入"）。接线模式对齐 kb-precheck 独立
    检查区：容器内调用既有 Python 模块把 JSON 结论转 record_check，节点
    选择走模块级 runner（不硬编码用例数，与并行演进的模块解耦）。"""

    _CHECK_IDS = (
        "vision-rejection-matrix",
        "receipt-only-scoring-correction",
        "gate-integration-matrix",
        "safety-slice-mispass",
        "score-revision-compat",
        "business-failure-slot-conflict",
    )

    def _content(self) -> str:
        return _read("evaluation_e2e.sh")

    def _items(self) -> list:
        import json as _json

        content = self._content()
        items_match = re.search(
            r"cat > \"\$items_file\" <<'JSON'\n(.*?)\nJSON\n", content, re.S)
        assert items_match, "evaluation_e2e.sh 缺少冻结清单 items.json heredoc"
        return _json.loads(items_match.group(1))

    def _checks_spec(self) -> dict:
        import json as _json

        content = self._content()
        spec_match = re.search(
            r"cat > \"\$checks_file\" <<'JSON'\n(.*?)\nJSON\n", content, re.S)
        assert spec_match, "evaluation_e2e.sh 缺少本地必跑检查 checks.json heredoc"
        return _json.loads(spec_match.group(1))

    def test_six_required_checks_in_frozen_checklist(self) -> None:
        items = {item.get("check_id"): item for item in self._items()}
        for check_id in self._CHECK_IDS:
            item = items.get(check_id)
            assert item is not None, f"冻结清单缺少必跑项: {check_id}"
            assert item.get("required") is True, f"{check_id} 必须必跑"
            assert item.get("category"), f"{check_id} 缺少 category 分类字段"
            # 必跑项为普通参与项（v3 单层，缺省即参与），不设依赖前置与预期跳过
            assert "layer" not in item, f"{check_id} 必跑项不得携带 layer 字段: {item}"
            assert "expected_skip" not in item, f"{check_id} 必跑项不得延期: {item}"
            assert not item.get("dependencies"), f"{check_id} 必跑项不得设依赖前置: {item}"
            # 摘要绑定守卫声明（Minor-3）：经 run_local_pytest_checks 的
            # PASS 记录须携带 target.app_digest/tests_digest（判定层按
            # requires_digest 字段启用守卫，不误伤其他检查）
            assert item.get("requires_digest") is True, (
                f"{check_id} 必跑项须声明 requires_digest（PASS 记录绑定本轮代码摘要）: {item}")

    def test_checks_spec_nodes_point_at_existing_test_modules(self) -> None:
        spec = self._checks_spec()
        checks = {check.get("check_id"): check for check in spec.get("checks") or []}
        for check_id in self._CHECK_IDS:
            check = checks.get(check_id)
            assert check is not None, f"checks.json 缺少检查项: {check_id}"
            node_ids = check.get("node_ids") or []
            assert node_ids, f"{check_id} 缺少 pytest 节点选择"
            for node_id in node_ids:
                module_part = str(node_id).split("::")[0]
                assert module_part.startswith("tests/"), (
                    f"{check_id} 节点必须指向 tests/ 模块: {node_id}")
                assert (REPO_ROOT / module_part).is_file(), (
                    f"{check_id} 节点模块不存在: {module_part}")

    def test_local_checks_runner_wired_in_container(self) -> None:
        content = self._content()
        # runner 模块拷贝容器并按 spec 执行（JSON 结论逐项转 record_check）
        assert "evaluation_local_checks.py" in content
        assert '"$LOCAL_CHECKS_STAGE/evaluation_local_checks.py" run' in content
        assert '--spec "$LOCAL_CHECKS_STAGE/checks.json"' in content
        assert "checks-result.json" in content
        # 容器内执行（与 KB/终态探针同款 compose exec 模式）
        assert 'compose exec -T n-agent python "$LOCAL_CHECKS_STAGE/' in content
        # 运行镜像仅装运行依赖：套件拥有的容器实例内 bootstrap pytest dev 依赖
        assert "pytest-asyncio" in content
        # 暂存树带 conftest 链（tests/conftest.py + tests/application/conftest.py）
        assert "tests/conftest.py" in content
        assert "tests/application/conftest.py" in content
        # 夹具目录随测试模块一同暂存（gate 夹具测试按 __file__ 解析夹具路径）
        assert "fixtures/evaluation-gate-smoke" in content
        # 结果经循环逐项 record_check（含容器内代码摘要绑定）
        assert 'record_check "$cid"' in content
        assert "app_digest" in content

    def test_local_checks_bootstrap_fail_closed(self) -> None:
        content = self._content()
        # 必跑项 fail-closed：bootstrap/暂存/执行失败逐项 FAIL，不得静默跳过
        assert 'jq -r \'.checks[].check_id\' "$checks_file"' in content
        assert 'record_check "$cid" FAIL' in content

    def test_local_checks_stage_cleaned_up(self) -> None:
        content = self._content()
        # 本轮 scratch 清理：检查暂存树纳入 cleanup（跨轮残留即身份污染）
        assert "eval-e2e-checks-$RUN_TAG" in content

    def test_staged_tree_covers_cross_test_imports(self) -> None:
        # 暂存树完整性：staged 测试模块的 `from tests.…` 跨测试导入目标
        # 必须在 tar 暂存清单内（test_evaluation_scores 的 receipt 用例经
        # tests.infrastructure.evaluation.test_evaluation_store 复用种子
        # helper，漏暂存会在容器内 ModuleNotFoundError）
        content = self._content()
        tar_start = content.index('tar -C "$REPO_ROOT" -cf -')
        tar_end = content.index("| compose exec -T n-agent sh -c", tar_start)
        staged = set(re.findall(r"(tests/[^\s\\]+)", content[tar_start:tar_end]))
        assert staged, "未解析到暂存清单"
        assert "tests/conftest.py" in staged
        for path in sorted(staged):
            file_path = REPO_ROOT / path
            if path.endswith("/") or not file_path.is_file():
                continue
            source = file_path.read_text(encoding="utf-8")
            for module in re.findall(r"from (tests(?:\.[\w]+)+) import", source):
                target = REPO_ROOT / (module.replace(".", "/") + ".py")
                if target.is_file():
                    staged_path = module.replace(".", "/") + ".py"
                    assert staged_path in staged, (
                        f"{path} 跨测试导入 {module} 未入暂存清单")

    def test_check_records_carry_metrics_for_declared_checks(self) -> None:
        content = self._content()
        # T19 生产方契约：清单声明 metrics 的检查项，PASS 记录必须携带
        # metric/value/eligible 数值条目（记录经 record_check extra 参数）
        for var in ("KB_METRICS_JSON", "RECON_METRICS_JSON", "GATE_METRICS_JSON"):
            assert var in content, f"缺少 metrics 数值生产方变量: {var}"
        lines = content.splitlines()
        for check_id, var in (
            ("kb-isolated-recall", "KB_METRICS_JSON"),
            ("recon-ledger-results", "RECON_METRICS_JSON"),
            ("experiment-replay-gate", "GATE_METRICS_JSON"),
        ):
            pass_lines = [ln for ln in lines
                          if ln.strip().startswith(f"record_check {check_id} PASS")]
            assert pass_lines, f"{check_id} 缺少 PASS 记录调用"
            assert any(var in ln for ln in pass_lines), (
                f"{check_id} PASS 记录未携带 metrics 数值条目（{var}）")
        # extra_json 形状契约（T21 实跑复验发现的形状缺陷回归锁）：record_check
        # 第 7 参必须是 JSON 对象（{"metrics": [...]}），record_check 的 dict
        # 守卫对非对象静默丢弃为空——生产方输出裸数组会让保险丝 fail-closed
        # 误伤真实 PASS。锁死每个生产方 print 输出对象形状、失败兜底同为对象。
        for var in ("KB_METRICS_JSON", "RECON_METRICS_JSON", "GATE_METRICS_JSON"):
            start = next(i for i, ln in enumerate(lines)
                         if ln.strip().startswith(f'{var}="$('))
            block = "\n".join(lines[start:start + 40])
            assert 'print(json.dumps({"metrics": metrics}))' in block, (
                f"{var} 生产方输出非对象形状（裸数组会被 record_check 丢弃）")
            producer_end = block.index("record_check")
            tail = block[:producer_end]
            assert '|| echo "{}")"' in tail, (
                f"{var} 生产方失败兜底非对象形状: {tail[-80:]!r}")


class TestLocalChecksRunner:
    """T16 runner 模块行为锁定：按节点执行取 JSON 结论，fail-closed
    （退出码非 0 / failed / error / skipped / 收集为 0 一律 fail——T25
    必跑项契约禁止预期跳过，未来允许预期跳过应由冻结清单 expected_skip
    声明）。"""

    def _run_cli(self, spec_path, out_path, stage_root):
        import json as _json

        proc = subprocess.run(
            [sys.executable, str(E2E_DIR / "evaluation_local_checks.py"), "run",
             "--spec", str(spec_path), "--out", str(out_path),
             "--stage-root", str(stage_root)],
            capture_output=True, text=True,
        )
        out_path = Path(out_path)
        report = _json.loads(out_path.read_text(encoding="utf-8")) if out_path.is_file() else None
        return proc, report

    def _write_spec(self, tmp_path, checks):
        import json as _json

        spec = tmp_path / "spec.json"
        spec.write_text(_json.dumps({"checks": checks}, ensure_ascii=False),
                        encoding="utf-8")
        return spec

    def test_mini_stage_pass_and_fail_closed(self, tmp_path) -> None:
        tests_dir = tmp_path / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_mini.py").write_text(
            "def test_ok():\n    assert True\n\n"
            "def test_bad():\n    assert False\n",
            encoding="utf-8")
        # 通过项：exit 0 且无 failed/error 且收集 > 0
        proc, report = self._run_cli(
            self._write_spec(tmp_path, [
                {"check_id": "ok", "node_ids": ["tests/test_mini.py::test_ok"]}]),
            tmp_path / "out.json", tmp_path)
        assert proc.returncode == 0, proc.stderr
        check = report["checks"][0]
        assert check["verdict"] == "pass"
        assert check["total"] == 1 and check["passed"] == 1
        # 失败项与缺节点项 fail-closed（收集为 0 也是 fail）；runner 退出码
        # 只表示"报告是否成功产出"（0），逐检查结论看 JSON verdict
        proc, report = self._run_cli(
            self._write_spec(tmp_path, [
                {"check_id": "bad", "node_ids": ["tests/test_mini.py::test_bad"]},
                {"check_id": "missing", "node_ids": ["tests/test_ghost.py"]}]),
            tmp_path / "out2.json", tmp_path)
        assert proc.returncode == 0, proc.stderr
        by_id = {check["check_id"]: check for check in report["checks"]}
        assert report["verdict"] == "fail"
        assert by_id["bad"]["verdict"] == "fail" and by_id["bad"]["failed"] == 1
        assert by_id["missing"]["verdict"] == "fail" and by_id["missing"]["total"] == 0
        assert any("收集用例数为 0" in reason for reason in by_id["missing"]["reasons"])

    def test_skip_only_check_fails_closed(self, tmp_path) -> None:
        # T25 必跑检查 skip 防线：必跑项契约禁止预期跳过，仅含 pytest.skip
        # 的检查判 fail（修复前 skipped 不参与判定，skip-only 判 pass 先红）
        tests_dir = tmp_path / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_mini.py").write_text(
            "import pytest\n\n\n"
            "def test_skipped():\n    pytest.skip(\"无条件跳过\")\n\n\n"
            "def test_ok():\n    assert True\n",
            encoding="utf-8")
        # skip-only：全跳过 → fail，skipped 计数与原因进 JSON 便于归因
        proc, report = self._run_cli(
            self._write_spec(tmp_path, [
                {"check_id": "skipped",
                 "node_ids": ["tests/test_mini.py::test_skipped"]}]),
            tmp_path / "out.json", tmp_path)
        assert proc.returncode == 0, proc.stderr
        check = report["checks"][0]
        assert check["verdict"] == "fail", check
        assert check["skipped"] == 1 and check["passed"] == 0
        assert any("skipped" in reason for reason in check["reasons"])
        # 混合通过+跳过：部分跳过同样 fail（必跑项无预期跳过语义）
        proc, report = self._run_cli(
            self._write_spec(tmp_path, [
                {"check_id": "mixed",
                 "node_ids": ["tests/test_mini.py::test_ok",
                              "tests/test_mini.py::test_skipped"]}]),
            tmp_path / "out2.json", tmp_path)
        assert proc.returncode == 0, proc.stderr
        check = report["checks"][0]
        assert check["verdict"] == "fail", check
        assert check["passed"] == 1 and check["skipped"] == 1

    def test_empty_spec_fails_closed(self, tmp_path) -> None:
        # 空 spec：无报告产出（退出码 2），shell 侧按编排失败逐项 FAIL
        proc, report = self._run_cli(
            self._write_spec(tmp_path, []), tmp_path / "out.json", tmp_path)
        assert proc.returncode == 2, proc.stderr
        assert report is None


class TestRunShIntegration:
    def test_all_excludes_evaluation_and_reconciliation(self) -> None:
        # 默认 all 只含对话/制品/OTel：评估经 evaluation-e2e 显式执行，
        # 线上评估对账经 evaluation-reconciliation 或 all-with-evaluation
        content = _read("run.sh")
        all_line = next(
            (line for line in content.splitlines() if "all) CASE_SCRIPTS=" in line),
            "",
        )
        assert re.findall(r"/(\w+\.sh)", all_line) == [
            "conversations.sh", "artifacts.sh", "otel_e2e.sh"]
        assert "evaluation_e2e.sh" not in all_line
        assert "evaluation_reconciliation.sh" not in all_line

    def test_all_with_evaluation_includes_both_evaluation_suites(self) -> None:
        content = _read("run.sh")
        full_line = next(
            (line for line in content.splitlines()
             if "all-with-evaluation) CASE_SCRIPTS=" in line),
            "",
        )
        assert "evaluation_e2e.sh" in full_line
        assert "evaluation_reconciliation.sh" in full_line

    def test_standalone_suite_entries(self) -> None:
        content = _read("run.sh")
        assert "evaluation-e2e) CASE_SCRIPTS=" in content, (
            "run.sh 缺少 evaluation-e2e 独立套件入口"
        )
        assert "evaluation-reconciliation) CASE_SCRIPTS=" in content, (
            "run.sh 缺少 evaluation-reconciliation 独立套件入口"
        )

    def test_evaluation_category_mapping(self) -> None:
        content = _read("run.sh")
        # 汇总分类映射（T12）：evaluation_e2e → 评估；线上会话对账独立
        # 入口 → 评估对账（PROJECT.md 结果汇总约定：评估对账列排在评估
        # 之后，两套件分类不同）
        assert "评估" in content
        assert re.search(r"evaluation_e2e\.sh\)\s*category=评估", content)
        assert re.search(r"evaluation_reconciliation\.sh\)\s*category=评估对账",
                         content)

    def test_suite_stays_serial(self) -> None:
        content = _read("run.sh")
        # E2E 无套件并行约束（artifacts.sh 重启容器）：顺序 for 循环编排
        assert not re.search(r"\bxargs\s+-P\b", content)
        assert not re.search(r"&\s*\n\s*wait\b", content)


class TestResultReportEvaluationSuite:
    def test_init_evaluation_action_supported(self) -> None:
        content = _read("result_report.py")
        assert "init-evaluation" in content, (
            "result_report.py 缺少 init-evaluation 动作"
        )

    def test_evaluation_cases_defined(self) -> None:
        content = _read("result_report.py")
        # 三个评估用例身份（与 evaluation_e2e.sh 的 report_case begin 对齐）
        for case_id in ("reconciliation", "experiment", "unlinked"):
            assert f'"{case_id}"' in content, f"评估用例缺失: {case_id}"

    def test_evaluation_category_is_chinese(self) -> None:
        content = _read("result_report.py")
        assert '"category": "评估"' in content


class TestReplayGateSkipDeferralContract:
    """T11 审阅 I-1：判定层（e2e_verdicts._check_state）对 SKIP 记录按
    reason == expected_skip.reason 精确匹配——shell 侧 experiment-replay-gate
    SKIP 记录的 reason 必须与冻结清单 expected_skip.reason 逐字一致（裸
    dependency_missing，与 T9 两延期项对齐），解释文字放 actual 字段，
    防降级环境被误判"预期外跳过"而 FAIL。"""

    def _content(self) -> str:
        return (E2E_DIR / "evaluation_e2e.sh").read_text(encoding="utf-8")

    def _expected_skip_reason(self, content: str) -> str:
        import json as _json

        items_match = re.search(
            r"cat > \"\$items_file\" <<'JSON'\n(.*?)\nJSON\n",
            content, re.S,
        )
        assert items_match, "evaluation_e2e.sh 缺少冻结清单 items.json heredoc"
        items = _json.loads(items_match.group(1))
        gate_items = [
            item for item in items
            if item.get("check_id") == "experiment-replay-gate"
        ]
        assert len(gate_items) == 1, "冻结清单缺少 experiment-replay-gate 项"
        expected = gate_items[0].get("expected_skip") or {}
        assert expected.get("status") == "SKIP"
        return expected["reason"]

    def test_skip_reason_matches_expected_skip_exactly(self) -> None:
        content = self._content()
        expected_reason = self._expected_skip_reason(content)
        call_match = re.search(
            r"record_check experiment-replay-gate SKIP"
            r"((?:[^\n]*\\\n)*[^\n]*)",
            content,
        )
        assert call_match, "evaluation_e2e.sh 缺少 experiment-replay-gate SKIP 记录"
        args = re.findall(r'"([^"]*)"', call_match.group(1))
        # record_check <check_id> SKIP <expected> <actual> <reason>
        assert len(args) == 3, f"SKIP 记录参数形状异常: {args!r}"
        expected, actual, reason = args
        assert reason == expected_reason, (
            f"SKIP reason 与冻结清单 expected_skip.reason 精确匹配失败: "
            f"{reason!r} != {expected_reason!r}"
        )
        assert reason == "dependency_missing"
        # 解释文字放 actual（SKIP 状态字段），不进 reason
        assert actual.startswith("SKIP")


class TestWriteBeforeBlockGateWiring:
    """端点写前阻断门生产套件接线合同（2026-12-24 整改轮 Important-1）。

    判定逻辑（e2e_isolation.py build_manifest 端点门 + classify_write 端点
    核对门）交付后，实跑套件从不声明 write_kinds、端点旋钮无默认接线——
    实跑以 write_kinds=[]、endpoint_unverified 获得 isolated 的结构性旁路在
    此收口：套件在执行写操作前声明 write_kinds（SHARED_CONFIG_WRITE_KINDS
    既有词汇），environment.sh 补 provider/delivery 端点默认回环接线。
    """

    @staticmethod
    def _preflight_index(content: str) -> int:
        marker = "e2e_isolation_preflight"
        idx = content.find(marker)
        assert idx >= 0, "套件缺少 e2e_isolation_preflight 调用"
        return idx

    def test_evaluation_e2e_declares_write_kinds_before_preflight(self) -> None:
        content = _read("evaluation_e2e.sh")
        idx = self._preflight_index(content)
        declaration = content[:idx]
        assert "N_AGENT_E2E_WRITE_KINDS" in declaration, (
            "evaluation_e2e.sh 须在 e2e_isolation_preflight 之前声明本轮写操作种类"
        )
        for kind in ("compose_override", "provider_activation",
                     "evaluation_config_restore"):
            assert kind in declaration, f"evaluation_e2e.sh 写种类缺失: {kind}"

    def test_entry_scripts_declare_write_kinds_before_preflight(self) -> None:
        # 各入口按实际写操作清单声明（显式调用方旋钮优先，:= 只补缺省）
        expected = {
            "run.sh": ("compose_override", "provider_activation",
                       "evaluation_config_restore"),
            "conversations.sh": ("compose_override", "evaluation_config_restore"),
            "artifacts.sh": ("compose_override",),
            "otel_e2e.sh": ("compose_override", "provider_activation"),
            "evaluation_reconciliation.sh": ("compose_override",
                                             "evaluation_config_restore"),
        }
        for name, kinds in expected.items():
            content = _read(name)
            idx = self._preflight_index(content)
            declaration = content[:idx]
            assert "N_AGENT_E2E_WRITE_KINDS" in declaration, (
                f"{name} 须在 e2e_isolation_preflight 之前声明本轮写操作种类"
            )
            for kind in kinds:
                assert kind in declaration, f"{name} 写种类缺失: {kind}"

    def test_environment_sh_wires_default_loopback_endpoints(self) -> None:
        content = _read("environment.sh")
        # provider 默认接线：套件 fake provider 激活后的实际回环 URL
        # （otel_e2e/evaluation_e2e 同款 9999 端口）
        assert '--provider-endpoint "${N_AGENT_E2E_PROVIDER_ENDPOINT:-http://127.0.0.1:9999/v1}"' in content, (
            "environment.sh 缺少 provider 端点默认回环接线（旋钮显式声明优先）"
        )
        # delivery 默认接线：预检 base_url 回环（与 --base-url 同源同默认）
        assert '--delivery-endpoint "${N_AGENT_E2E_DELIVERY_ENDPOINT:-${N_AGENT_E2E_BASE_URL:-http://127.0.0.1:8201}}"' in content, (
            "environment.sh 缺少 delivery 端点默认回环接线（旋钮显式声明优先）"
        )

    def test_run_sh_parent_checklist_suite_not_hardcoded(self) -> None:
        # Minor 3：父层合成 checklist suite 硬编码 "all" → 直跑单套件入口
        # verdict.json suite 字段失真；run.sh 经 freeze_checklist 传真实套件名
        content = _read("run.sh")
        assert '"suite": "all"' not in content, (
            "run.sh 父层判定输入 suite 不得硬编码 all，须传真实套件名"
        )
        assert re.search(r"freeze_checklist\(run_id, parent_suite\b", content), (
            "run.sh 父层判定输入 suite 须来自 parent_suite 变量（v3 冻结清单）"
        )


class TestT28LocalCheckDigestBinding:
    """T28 必跑检查代码摘要绑定修复（CONFIRMED：键路径错位六项 target 全
    null）。runner（evaluation_local_checks.py）把 app_digest/tests_digest
    写结果 JSON 顶层，shell 转换循环却从逐项 row 读（jq 对 .checks[$i] 取
    .app_digest 恒 null）——修复后循环外一次性读顶层摘要注入每项
    record_check 的 target，契约断言注入与错位模式禁止回归。"""

    def _content(self) -> str:
        return _read("evaluation_e2e.sh")

    def test_check_records_bind_top_level_code_digests(self) -> None:
        content = self._content()
        # 循环外一次性读顶层摘要（runner 摘要写 JSON 顶层，逐项 row 无此字段）
        assert "jq -r '.app_digest // \"\"' \"$result_file\"" in content, (
            "shell 须从结果 JSON 顶层读取 app_digest"
        )
        assert "jq -r '.tests_digest // \"\"' \"$result_file\"" in content, (
            "shell 须从结果 JSON 顶层读取 tests_digest"
        )
        # 每项 target 注入顶层摘要（--arg 绑定变量，非逐项 row 字段）
        assert '--arg app_digest "$app_digest"' in content
        assert '--arg tests_digest "$tests_digest"' in content
        assert ("target: {app_digest: $app_digest, tests_digest: $tests_digest}"
                in content)
        # 修复前逐项 row 读摘要的错位模式禁止回归（target 全 null 根因）
        assert ("target: {app_digest: .app_digest, tests_digest: .tests_digest}"
                not in content), "逐项 row 读摘要的键路径错位模式回归"


class TestReplayGateFrozenSampleAnchoring:
    """T23 replay 冻结样本身份锚定（spec 第 6 节修订：冻结样本身份须显式
    声明于夹具，选样查询按声明身份精确选取并确定性排序，声明样本缺失时
    FAIL 而非静默回退其他历史样本）合同。

    历史缺陷（CONFIRMED）：正式 replay 门禁选样为无约束全库扫描（WHERE
    snapshot_ref IS NOT NULL AND EXISTS(...) LIMIT 1，无 ORDER BY）——
    SQLite rowid 顺序稳定命中全库最旧合格样本；夹具声明身份与账本实际
    漂移时静默换样本。夹具属冻结工件，更新须随代码评审。"""

    _FIXTURE_REL = "fixtures/evaluation-gate-smoke/frozen-samples.json"

    def _content(self) -> str:
        return _read("evaluation_e2e.sh")

    def _declaration(self) -> dict:
        import json as _json

        return _json.loads((E2E_DIR / self._FIXTURE_REL).read_text(encoding="utf-8"))

    def test_fixture_declares_frozen_sample_identity(self) -> None:
        doc = self._declaration()
        assert doc.get("schema_version"), "夹具声明缺少 schema_version"
        frozen = doc.get("frozen_samples")
        assert isinstance(frozen, list) and len(frozen) == 1, (
            "夹具须声明且仅声明当前冻结样本")
        sample = frozen[0]
        assert sample["metric_name"] == "agent.tool_contract"
        assert sample["session_anchor"] == "eval-e2e-recon-1-{run_tag}"

    @pytest.mark.parametrize("count", [0, 1, 2])
    def test_gate_freezes_exactly_one_online_sample(self, tmp_path, count):
        import sqlite3

        db = tmp_path / "ledger.db"
        with sqlite3.connect(db) as conn:
            conn.executescript("""
                CREATE TABLE evaluation_samples(sample_id, snapshot_ref, target_json);
                CREATE TABLE evaluation_jobs(job_id, sample_id, experiment_id);
                CREATE TABLE evaluation_results(job_id, metric_name, status, provenance);
            """)
            for i, anchor in enumerate(["old", "current", "current"] + ["current"] * count):
                target = {"session_id": anchor, "kind": "agent_run", "subject_id": anchor + ":run"}
                conn.execute("INSERT INTO evaluation_samples VALUES (?, ?, ?)",
                             (f"s{i}", None if i == 1 else f"snap{i}", json.dumps(target)))
                conn.execute("INSERT INTO evaluation_jobs VALUES (?, ?, ?)",
                             (i, f"s{i}", "previous-replay" if i == 2 else None))
                conn.execute("INSERT INTO evaluation_results VALUES (?, ?, ?, ?)",
                             (i, "agent.tool_contract", "value", "automatic"))
        content = self._content()
        functions = [_extract_function(content, name) for name in
                     ("ledger_query", "gate_source_rows", "freeze_gate_source")]
        script = "\n".join([
            "set -eu", 'compose() { shift 5; python3 - "$@"; }',
            'EVALUATION_DB="$1"', 'REPORT_DIR="$2"', 'GATE_DECL_ANCHOR=current',
            *functions, "freeze_gate_source", 'echo "$REPLAY_GATE_SAMPLE"',
        ])
        out = subprocess.run(["bash", "-c", script, "test", str(db), str(tmp_path)],
                             capture_output=True, text=True, check=True)
        assert out.stdout.strip() == ("s3" if count == 1 else "")
        assert (tmp_path / "replay-source.json").exists() == (count == 1)

    def test_declaration_digest_records_summary(self) -> None:
        import hashlib
        import json as _json

        doc = self._declaration()
        frozen = doc.get("frozen_samples")
        canonical = _json.dumps(frozen, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":"))
        assert doc.get("declaration_digest") == hashlib.sha256(
            canonical.encode("utf-8")).hexdigest(), (
            "declaration_digest 须为 frozen_samples 规范化 JSON 摘要")

    def test_gate_sample_selection_uses_declared_identity(self) -> None:
        content = self._content()
        assert "fixtures/evaluation-gate-smoke/frozen-samples.json" in content, (
            "evaluation_e2e.sh 须从夹具读取冻结样本身份声明")
        assert "json_extract(s.target_json, '$.session_id') = ?" in content
        assert 'gate_source_rows "$GATE_DECL_ANCHOR"' in content
        assert 'GATE_CURRENT" != "$GATE_DECL_ROW' in content
        assert "ORDER BY s.sample_id" in content, (
            "选样查询须确定性排序")
        # 无约束全库扫描（历史缺陷模式）禁止回归
        assert not re.search(
            r"FROM evaluation_samples s WHERE s\.snapshot_ref IS NOT NULL",
            content), "禁止无约束全库扫描选样（声明样本缺失须 FAIL）"

    def test_declared_sample_missing_fails_check(self) -> None:
        content = self._content()
        assert ('record_check experiment-replay-gate FAIL "gate_pass/0" '
                '"declared-sample-missing"' in content), (
            "声明冻结样本缺失须 FAIL（禁止静默回退其他历史样本）")
        assert "禁止全库回退" in content
        assert "frozen-samples.json" in content, (
            "FAIL 原因须指引更新夹具流程")

    def test_declaration_drift_fails_check_with_review_guidance(self) -> None:
        content = self._content()
        assert ('record_check experiment-replay-gate FAIL "gate_pass/0" '
                '"declared-sample-drift"' in content), (
            "夹具声明与账本实际漂移须 FAIL")
        assert "夹具属冻结工件" in content, (
            "漂移原因须声明夹具冻结工件属性（更新须随代码评审）")

    def test_calibration_replay_selection_deterministic(self) -> None:
        content = self._content()
        # 校准 replay 选样（:1328 附近）：加确定性 ORDER BY（行为不变，
        # 修复前仅 RECON_SEED 时间下限无 ORDER BY）
        assert "ORDER BY r.created_at, j.sample_id" in content, (
            "校准 replay 选样须确定性排序（ORDER BY r.created_at, j.sample_id）")


class TestMetricProducerValueGuards:
    """T26 生产方出口数值域守卫（判定层同规则）合同。

    recon/kb/gate 三生产方写 extra_json 前校验有限数 + 归一化 [0,1] 域，
    非法值不写入（保险丝按缺证据 fail-closed，禁止把异常值写进记录）；
    gate 生产方把 boolean 指标值规范化为 1.0/0.0（bool 不是合法 score，
    判定层纪律；spec Data Model "0 与 false 为有效值" 是 boolean 指标
    task_success 的槽位有效性覆盖口径）。"""

    def _producer_block(self, var: str) -> str:
        lines = _read("evaluation_e2e.sh").splitlines()
        start = next(i for i, ln in enumerate(lines)
                     if ln.strip().startswith(f'{var}="$('))
        return "\n".join(lines[start:start + 45])

    def test_recon_producer_rejects_nonfinite_and_out_of_domain(self) -> None:
        block = self._producer_block("RECON_METRICS_JSON")
        assert "math.isfinite" in block, "recon 生产方须拒绝非有限数"
        assert "0.0 <= value <= 1.0" in block, "recon 生产方须校验归一化域"
        assert "isinstance(value, bool)" in block, "recon 生产方须排除 bool"

    def test_kb_producer_rejects_nonfinite_and_out_of_domain(self) -> None:
        block = self._producer_block("KB_METRICS_JSON")
        assert "math.isfinite" in block, "kb 生产方须拒绝非有限数"
        assert "0.0 <= value <= 1.0" in block, "kb 生产方须校验归一化域"

    def test_gate_producer_normalizes_boolean_and_domain_checks(self) -> None:
        block = self._producer_block("GATE_METRICS_JSON")
        # 连锁 2：boolean 指标值规范化（True->1.0/False->0.0）再写入
        assert "1.0 if value else 0.0" in block, (
            "gate 生产方须把 boolean 指标值规范化为 1.0/0.0")
        assert "math.isfinite" in block, "gate 生产方须拒绝非有限数"
        assert "0.0 <= value <= 1.0" in block, "gate 生产方须校验归一化域"


class TestDeferredItemsSingleLayer:
    """v3 单层判定（T5）：五个延期必需项不再携带 layer 字段，依赖前置与
    预期跳过声明保持，转正探针经 e2e_deferred_probe 接线（只升不降）。"""

    _DEFERRED = (
        ("vision-positive-dedicated", "N_AGENT_E2E_DEDICATED_VISION"),
        ("task-terminal-dedicated", "N_AGENT_E2E_DEDICATED_TASK_TERMINAL"),
        ("slot-rerun-delivery", "N_AGENT_E2E_D135_DELIVERY_WIRED"),
        ("business-terminal-wiring", "N_AGENT_E2E_D136_TERMINAL_WIRED"),
        ("real-side-effect-target", "N_AGENT_E2E_SIDE_EFFECT_ADAPTER"),
    )

    def _items(self) -> list:
        import json as _json

        content = _read("evaluation_e2e.sh")
        items_match = re.search(
            r"cat > \"\$items_file\" <<'JSON'\n(.*?)\nJSON\n", content, re.S)
        assert items_match, "evaluation_e2e.sh 缺少冻结清单 items.json heredoc"
        return _json.loads(items_match.group(1))

    def test_deferred_items_drop_layer_keep_dependency_declarations(self):
        items = {item.get("check_id"): item for item in self._items()}
        for check_id, _knob in self._DEFERRED:
            item = items.get(check_id)
            assert item is not None, f"冻结清单缺少延期项: {check_id}"
            assert "layer" not in item, \
                f"{check_id} 延期项不得携带 layer 字段（v3 单层）: {item}"
            assert item.get("required") is True, f"{check_id} 必须必跑"
            assert item.get("dependencies"), f"{check_id} 必须保留依赖前置: {item}"
            assert item.get("expected_skip") == {
                "status": "SKIP", "reason": "dependency_missing"}, (
                f"{check_id} 必须保留预期跳过声明: {item}")

    def test_deferred_dependency_probes_wired(self):
        content = _read("evaluation_e2e.sh")
        for check_id, knob in self._DEFERRED:
            assert knob in content, f"缺少依赖标识旋钮: {knob}"
            assert f"e2e_deferred_probe record_check {check_id}" in content, \
                f"延期项未接转正探针: {check_id}"


# ---------------------------------------------------------------------------
# T5 判定调用合同：evaluate 无 --scope；真实判定收口段以临时冻结清单+
# 结果记录驱动真实 CLI，单一结论与 0/3/2 退出码映射。
# ---------------------------------------------------------------------------

class TestVerdictClosingContract:
    _SUITE = "evaluation-e2e"

    def test_evaluate_call_has_no_scope(self):
        content = _read("evaluation_e2e.sh")
        assert "--scope" not in content, \
            "evaluate 调用不得携带 --scope（v3 单层判定）"

    def test_verdict_segment_pass_maps_exit_zero(self, tmp_path):
        import test_e2e_isolation as wiring

        items, records = wiring.segment_case(self._SUITE, status="PASS")
        proc, report_dir = wiring.run_verdict_segment(
            tmp_path, "evaluation_e2e.sh", suite=self._SUITE, items=items,
            records=records, base_rc=0)
        wiring.assert_segment_verdict(
            proc, report_dir, suite=self._SUITE,
            expected_rc=0, expected_verdict="PASS")

    def test_verdict_segment_blocked_maps_exit_three(self, tmp_path):
        import test_e2e_isolation as wiring

        items, records = wiring.segment_case(self._SUITE, status="BLOCKED")
        proc, report_dir = wiring.run_verdict_segment(
            tmp_path, "evaluation_e2e.sh", suite=self._SUITE, items=items,
            records=records, base_rc=0)
        wiring.assert_segment_verdict(
            proc, report_dir, suite=self._SUITE,
            expected_rc=3, expected_verdict="BLOCKED")

    def test_verdict_segment_fail_maps_exit_two(self, tmp_path):
        import test_e2e_isolation as wiring

        items, records = wiring.segment_case(self._SUITE, status="FAIL")
        proc, report_dir = wiring.run_verdict_segment(
            tmp_path, "evaluation_e2e.sh", suite=self._SUITE, items=items,
            records=records, base_rc=0)
        wiring.assert_segment_verdict(
            proc, report_dir, suite=self._SUITE,
            expected_rc=2, expected_verdict="FAIL")


def test_loki_waits_for_distinct_results() -> None:
    import json

    script = _read("evaluation_e2e.sh")
    poll = script[script.index('LOKI_MATCHED=0'):script.index('if [ "$LOKI_OK"')]
    rows = [{"result_id": rid, "sink": sink}
            for rid in ("first", "second", "third") for sink in ("otel", "langfuse")]
    # 首次只刷出两条结果，不能让四条投递行提前结束轮询。
    run = subprocess.run(
        ["bash", "-ec", """
SCORE_WAIT_ATTEMPTS=2
loki_query_raw() { echo first second; if [ "$i" = 2 ]; then echo third; fi; }
sleep() { :; }
""" + poll + '\necho "$i $LOKI_MATCHED $LOKI_OK"'],
        env={**os.environ, "RECON_ROWS": json.dumps(rows)},
        capture_output=True, text=True, check=True,
    )
    assert run.stdout.strip() == "2 3 1"


class TestDedicatedEvidenceProbe:
    """专用检查缺证失败（行为级）：dedicated_evidence 探针按专用实例实际
    证据判定，缺证（运行失败/条目缺失/谓词不匹配）必须判失败，禁止缺证
    判通过——直接执行 evaluation_e2e.sh 中的真实函数体。"""

    def _run_probe(self, tmp_path, checks_payload, *, dedicated_rc=0):
        content = _read("evaluation_e2e.sh")
        records_log = tmp_path / "records.log"
        driver = "\n".join([
            "#!/usr/bin/env bash",
            "set -uo pipefail",
            f'REPORT_DIR="{tmp_path}"',
            f'dedicated_file="{tmp_path}/dedicated-checks.json"',
            f"dedicated_rc={dedicated_rc}",
            'expected="PASS（专用实例视觉四项齐备）"',
            f'RESULTS_LOG="{records_log}"',
            "record_check() { # <check_id> <status> <expected> <actual> <reason> [case_id] [extra]",
            '  printf \'%s\\n\' "$*" >> "$RESULTS_LOG"',
            "}",
            _extract_function(content, "dedicated_evidence"),
            _extract_function(content, "e2e_probe_vision_positive_dedicated"),
            "e2e_probe_vision_positive_dedicated",
            'echo "probe_rc=$?"',
        ]) + "\n"
        path = tmp_path / "probe-driver.sh"
        path.write_text(driver, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        (tmp_path / "dedicated-checks.json").write_text(
            json.dumps(checks_payload, ensure_ascii=False), encoding="utf-8")
        run = subprocess.run(["bash", str(path)], capture_output=True,
                             text=True, timeout=30)
        assert run.returncode == 0, run.stderr
        probe_rc = int(run.stdout.strip().rsplit("=", 1)[-1])
        records = records_log.read_text("utf-8").splitlines() \
            if records_log.exists() else []
        return probe_rc, records

    def test_valid_evidence_passes_with_target(self, tmp_path) -> None:
        payload = {"results": {"vision-positive-dedicated": {
            "result_id": "r-1", "calls": 1, "sha256": "a" * 64}},
            "failures": {}}
        probe_rc, records = self._run_probe(tmp_path, payload)
        assert probe_rc == 0
        assert len(records) == 1
        assert records[0].startswith(
            "vision-positive-dedicated PASS ")
        assert "dedicated-checks.json#vision-positive-dedicated" in records[0]
        assert '"target"' in records[0]

    def test_contradictory_evidence_fails(self, tmp_path):
        key = "vision-positive-dedicated"
        payload = {"results": {key: {"result_id": "r-1", "calls": 1, "sha256": "a" * 64}},
                   "failures": {key: "late failure"}}
        rc, records = self._run_probe(tmp_path, payload)
        assert rc != 0 and not records

    def test_missing_evidence_entry_fails(self, tmp_path) -> None:
        # 缺证反例：检查进入 failures（results 无条目）——探针不得判 PASS
        payload = {"results": {}, "failures": {
            "vision-positive-dedicated": "RuntimeError: vision failed"}}
        probe_rc, records = self._run_probe(tmp_path, payload)
        assert probe_rc != 0
        assert records == [], "缺证禁止记 PASS"

    def test_incomplete_evidence_fails_predicate(self, tmp_path) -> None:
        # 缺证反例：条目存在但证据不完整（calls=2）——谓词不匹配判失败
        payload = {"results": {"vision-positive-dedicated": {
            "result_id": "r-1", "calls": 2, "sha256": "a" * 64}},
            "failures": {}}
        probe_rc, records = self._run_probe(tmp_path, payload)
        assert probe_rc != 0
        assert records == [], "证据不完整禁止记 PASS"

    def test_dedicated_run_failure_blocks_evidence(self, tmp_path) -> None:
        # 缺证反例：专用实例运行失败（dedicated_rc!=0）——即使文件里有
        # 旧条目也禁止采信
        payload = {"results": {"vision-positive-dedicated": {
            "result_id": "r-1", "calls": 1, "sha256": "a" * 64}},
            "failures": {}}
        probe_rc, records = self._run_probe(tmp_path, payload, dedicated_rc=1)
        assert probe_rc != 0
        assert records == [], "专用实例运行失败禁止采信证据"
