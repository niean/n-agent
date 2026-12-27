"""宿主单测：e2e_artifact_assert 纯函数（plan-261222 T9，spec-261222 第 5 节）。

不触网、不触 Docker；容器内真实关闭路径由 terminal_disabled_probe 的
宿主集成用例覆盖（真实 SQLiteEvaluationStore + 真实 EvaluationTaskTerminal
Service，enabled=False），Docker 内执行归 Phase 5 实机核验。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "e2e_artifact_assert", Path(__file__).with_name("e2e_artifact_assert.py"))
aaa = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = aaa
_spec.loader.exec_module(aaa)


# ---------------------------------------------------------------------------
# (a) 制品断言 helper：冻结预期 + 下载字节关联断言（spec 第 5 节）
# ---------------------------------------------------------------------------


def _entry(name, mime, content):
    return {"name": name, "mime": mime, "content": content}


class TestFreezeArtifactExpectations:
    def test_freeze_records_digests_not_content(self):
        frozen = aaa.freeze_artifact_expectations(
            "task-1", [_entry("a.md", "text/markdown", b"# hello")],
            frozen_at="2026-12-23T00:00:00+00:00")
        assert frozen["task_id"] == "task-1"
        assert frozen["frozen_at"] == "2026-12-23T00:00:00+00:00"
        assert frozen["expectations"] == [
            {"name": "a.md", "mime": "text/markdown",
             "sha256": hashlib.sha256(b"# hello").hexdigest()}]
        # 冻结摘要不携带原文
        assert "hello" not in json.dumps(frozen)

    def test_freeze_digest_is_content_addressed(self):
        one = aaa.freeze_artifact_expectations(
            "task-1", [_entry("a.md", "text/markdown", b"x")])
        two = aaa.freeze_artifact_expectations(
            "task-1", [_entry("a.md", "text/markdown", b"x")])
        three = aaa.freeze_artifact_expectations(
            "task-1", [_entry("a.md", "text/markdown", b"y")])
        assert one["digest"] == two["digest"]
        assert one["digest"] != three["digest"]

    def test_freeze_rejects_empty_task_id_and_names(self):
        with pytest.raises(aaa.UsageError):
            aaa.freeze_artifact_expectations(
                "", [_entry("a.md", "text/markdown", b"x")])
        with pytest.raises(aaa.UsageError):
            aaa.freeze_artifact_expectations(
                "task-1", [_entry("", "text/markdown", b"x")])

    def test_freeze_rejects_duplicate_names(self):
        with pytest.raises(aaa.UsageError):
            aaa.freeze_artifact_expectations("task-1", [
                _entry("a.md", "text/markdown", b"1"),
                _entry("a.md", "text/markdown", b"2")])


class TestAssertDownloadedArtifacts:
    def _frozen(self):
        return aaa.freeze_artifact_expectations("task-1", [
            _entry("a.md", "text/markdown", b"# a"),
            _entry("b.txt", "text/plain", b"b"),
        ])

    def _download(self, name, mime, content, task_id="task-1",
                  artifact_id="art-1"):
        return {"task_id": task_id, "artifact_id": artifact_id,
                "name": name, "mime": mime, "content": content}

    def test_pass_matches_names_mimes_contents(self):
        verdict = aaa.assert_downloaded_artifacts(self._frozen(), [
            self._download("a.md", "text/markdown", b"# a", artifact_id="a1"),
            self._download("b.txt", "text/plain", b"b", artifact_id="a2"),
        ])
        assert verdict["verdict"] == "pass"
        assert verdict["reasons"] == []
        # 报告只记摘要（digest+size），不落原文
        assert verdict["summaries"] == [
            {"name": "a.md", "mime": "text/markdown",
             "sha256": hashlib.sha256(b"# a").hexdigest(), "size": 3},
            {"name": "b.txt", "mime": "text/plain",
             "sha256": hashlib.sha256(b"b").hexdigest(), "size": 1},
        ]
        assert "content" not in json.dumps(verdict["summaries"])

    def test_same_name_from_other_task_rejected(self):
        # 同名异任务制品不可抵充本任务预期（按 task_id/artifact_id 关联）
        verdict = aaa.assert_downloaded_artifacts(self._frozen(), [
            self._download("a.md", "text/markdown", b"# a", task_id="task-9"),
            self._download("b.txt", "text/plain", b"b"),
        ])
        assert verdict["verdict"] == "fail"
        assert any("task-9" in r for r in verdict["reasons"])

    def test_missing_and_extra_names_rejected(self):
        verdict = aaa.assert_downloaded_artifacts(self._frozen(), [
            self._download("a.md", "text/markdown", b"# a")])
        assert verdict["verdict"] == "fail"
        assert any("b.txt" in r for r in verdict["reasons"])
        verdict = aaa.assert_downloaded_artifacts(self._frozen(), [
            self._download("a.md", "text/markdown", b"# a"),
            self._download("b.txt", "text/plain", b"b"),
            self._download("c.md", "text/markdown", b"c"),
        ])
        assert verdict["verdict"] == "fail"
        assert any("c.md" in r for r in verdict["reasons"])

    def test_mime_mismatch_rejected(self):
        verdict = aaa.assert_downloaded_artifacts(self._frozen(), [
            self._download("a.md", "application/json", b"# a"),
            self._download("b.txt", "text/plain", b"b"),
        ])
        assert verdict["verdict"] == "fail"
        assert any("mime" in r for r in verdict["reasons"])

    def test_content_mismatch_rejected(self):
        verdict = aaa.assert_downloaded_artifacts(self._frozen(), [
            self._download("a.md", "text/markdown", b"# wrong"),
            self._download("b.txt", "text/plain", b"b"),
        ])
        assert verdict["verdict"] == "fail"
        assert any("a.md" in r for r in verdict["reasons"])

    def test_undownloaded_expectation_is_failure(self):
        verdict = aaa.assert_downloaded_artifacts(self._frozen(), [])
        assert verdict["verdict"] == "fail"
        assert len(verdict["reasons"]) >= 1


# ---------------------------------------------------------------------------
# 终态评分行：current 唯一性（重复通知/恢复/重放只认可一个 current）
# ---------------------------------------------------------------------------


def _row(value, *, current=True, revision="1", metric=aaa.METRIC_TASK_SUCCESS):
    return {"metric": metric, "value": value, "current": current,
            "subject_revision": revision}


class TestSelectCurrentTaskSuccess:
    def test_single_current_selected(self):
        got = aaa.select_current_task_success([_row(True)])
        assert got["verdict"] == "ok"
        assert got["value"] is True

    def test_duplicate_replay_same_value_collapses(self):
        # 重复通知/恢复/重放产生同身份同值多行：只认可一个 current
        got = aaa.select_current_task_success(
            [_row(True, revision="7"), _row(True, revision="7"),
             _row(True, revision="7")])
        assert got["verdict"] == "ok"
        assert got["value"] is True

    def test_conflicting_values_same_identity_conflict(self):
        got = aaa.select_current_task_success(
            [_row(True, revision="7"), _row(False, revision="7")])
        assert got["verdict"] == "conflict"
        assert any("评分行冲突" in r for r in got["reasons"])

    def test_multiple_current_identities_conflict(self):
        got = aaa.select_current_task_success(
            [_row(True, revision="7"), _row(True, revision="8")])
        assert got["verdict"] == "conflict"
        assert any("评分行冲突" in r for r in got["reasons"])

    def test_zero_current_is_missing(self):
        got = aaa.select_current_task_success(
            [_row(True, current=False), _row(False, current=False)])
        assert got["verdict"] == "missing"

    def test_other_metrics_ignored(self):
        got = aaa.select_current_task_success(
            [_row(0.5, metric="agent.answer_relevance"), _row(True)])
        assert got["verdict"] == "ok"


class TestJudgeTaskSuccess:
    def test_succeeded_requires_true(self):
        assert aaa.judge_task_success({"value": True}, "succeeded") == \
            {"judged": True, "value": True}
        assert aaa.judge_task_success({"value": False}, "succeeded") == \
            {"judged": True, "value": False}

    def test_known_failure_requires_false(self):
        assert aaa.judge_task_success({"value": False}, "failed") == \
            {"judged": True, "value": False}
        assert aaa.judge_task_success({"value": True}, "failed") == \
            {"judged": True, "value": True}

    def test_cancelled_expired_unknown_not_judged_negative(self):
        for status in ("cancelled", "expired", "something_new"):
            got = aaa.judge_task_success({"value": False}, status)
            assert got == {"judged": False, "value": None}, status

    def test_boolean_only(self):
        # 非布尔值（含真值强转）一律拒绝：非布尔值不可作为任务成功值
        assert aaa.judge_task_success({"value": 1}, "succeeded")["value"] \
            is None
        assert aaa.judge_task_success({"value": "true"}, "succeeded")["value"] \
            is None
        assert aaa.judge_task_success({"value": None}, "succeeded")["value"] \
            is None


# ---------------------------------------------------------------------------
# 轮询预算：每 2 秒、单任务 180 秒与总截止取早、请求/休眠均限剩余时间
# ---------------------------------------------------------------------------


class TestBudgetMath:
    def test_remaining_never_negative(self):
        assert aaa.remaining_seconds(10.0, 12.0) == 0.0
        assert aaa.remaining_seconds(10.0, 8.0) == 2.0

    def test_bounded_interval_caps_at_remaining(self):
        assert aaa.bounded_interval(2.0, 100.0, 90.0) == 2.0
        assert aaa.bounded_interval(2.0, 91.0, 90.0) == 1.0
        assert aaa.bounded_interval(2.0, 90.0, 90.0) == 0.0


class _FakeClock:
    def __init__(self, start=0.0):
        self.now = start
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class TestPollTaskTerminal:
    """假时钟驱动：状态机分类 + 预算边界（spec 第 5 节）。"""

    def _run(self, *, expected_status, frozen, fetch_task, fetch_link,
             fetch_results, fetch_downloads=None, deadline=None,
             task_timeout=None):
        fake = _FakeClock()
        kwargs = {}
        if deadline is not None:
            kwargs["deadline"] = deadline
        if task_timeout is not None:
            kwargs["task_timeout"] = task_timeout
        observation = aaa.poll_task_terminal(
            "task-1", expected_status=expected_status, frozen=frozen,
            fetch_task=fetch_task, fetch_link=fetch_link,
            fetch_results=fetch_results, fetch_downloads=fetch_downloads,
            clock=fake.clock, sleep=fake.sleep, **kwargs)
        return observation, fake

    def _frozen_ok(self):
        return aaa.freeze_artifact_expectations(
            "task-1", [_entry("a.md", "text/markdown", b"# a")])

    def _download_ok(self):
        return [{"task_id": "task-1", "artifact_id": "a1",
                 "name": "a.md", "mime": "text/markdown", "content": b"# a"}]

    def test_invalid_expected_status_rejected(self):
        with pytest.raises(aaa.UsageError):
            self._run(expected_status="queued", frozen=self._frozen_ok(),
                      fetch_task=lambda *a: {"status": "queued"},
                      fetch_link=lambda *a: None,
                      fetch_results=lambda *a: [])

    def test_task_never_terminal_times_out_undetermined(self):
        # 未知、超时不可判负：非终态耗尽预算 -> undetermined，不产生业务判负
        observation, fake = self._run(
            expected_status="succeeded", frozen=self._frozen_ok(),
            fetch_task=lambda *a: {"status": "running"},
            fetch_link=lambda *a: None,
            fetch_results=lambda *a: [],
            task_timeout=180.0)
        assert observation["verdict"] == "undetermined"
        assert observation["class"] == "task_not_terminal"
        assert observation["task_success_value"] is None
        # 每 2 秒一次：180s 预算内恰好 90 次轮询，休眠不越界
        assert all(s <= 2.0 for s in fake.sleeps)
        assert len(fake.sleeps) == 90

    def test_requests_and_sleeps_bounded_by_remaining(self):
        # 总截止早于单任务上限：请求与休眠均不得越过总截止
        calls = []

        def fetch_task(task_id, remaining):
            calls.append(remaining)
            return {"status": "running"}

        observation, fake = self._run(
            expected_status="succeeded", frozen=self._frozen_ok(),
            fetch_task=fetch_task,
            fetch_link=lambda *a: None,
            fetch_results=lambda *a: [],
            deadline=7.0, task_timeout=180.0)
        assert observation["verdict"] == "undetermined"
        # 每次请求都带正的剩余预算，且随轮询递减
        assert calls == [7.0, 5.0, 3.0, 1.0]
        assert sum(fake.sleeps) <= 7.0

    def test_link_pending_until_budget_exhausted(self):
        observation, _ = self._run(
            expected_status="succeeded", frozen=self._frozen_ok(),
            fetch_task=lambda *a: {"status": "succeeded"},
            fetch_link=lambda *a: {"status": "pending",
                                   "terminal_version": None},
            fetch_results=lambda *a: [],
            task_timeout=6.0)
        assert observation["verdict"] == "undetermined"
        assert observation["class"] == "link_pending"

    def test_result_missing_when_link_frozen_without_current_row(self):
        observation, _ = self._run(
            expected_status="succeeded", frozen=self._frozen_ok(),
            fetch_task=lambda *a: {"status": "succeeded"},
            fetch_link=lambda *a: {"status": "closed",
                                   "terminal_version": "3"},
            fetch_results=lambda *a: [],
            task_timeout=4.0)
        assert observation["verdict"] == "undetermined"
        assert observation["class"] == "result_missing"

    def test_success_with_matching_artifacts_passes(self):
        observation, _ = self._run(
            expected_status="succeeded", frozen=self._frozen_ok(),
            fetch_task=lambda *a: {"status": "succeeded"},
            fetch_link=lambda *a: {"status": "closed",
                                   "terminal_version": "3"},
            fetch_results=lambda *a: [_row(True)],
            fetch_downloads=lambda *a: self._download_ok(),
            task_timeout=6.0)
        assert observation["verdict"] == "pass"
        assert observation["class"] == "terminal_pass"
        assert observation["task_success_value"] is True
        assert observation["terminal_version"] == "3"

    def test_success_with_wrong_artifact_only_fails_check(self):
        # 成功但制品错漏只判检查失败：task_success 保持 True，不伪造业务判负
        observation, _ = self._run(
            expected_status="succeeded", frozen=self._frozen_ok(),
            fetch_task=lambda *a: {"status": "succeeded"},
            fetch_link=lambda *a: {"status": "closed",
                                   "terminal_version": "3"},
            fetch_results=lambda *a: [_row(True)],
            fetch_downloads=lambda *a: [
                {"task_id": "task-1", "artifact_id": "a1",
                 "name": "a.md", "mime": "text/markdown",
                 "content": b"# wrong"}],
            task_timeout=6.0)
        assert observation["verdict"] == "fail"
        assert observation["class"] == "artifact_mismatch"
        assert observation["task_success_value"] is True

    def test_duplicate_replay_rows_only_one_current(self):
        # 重复通知、扫描恢复、重放：同身份同值多行收敛为一个 current
        observation, _ = self._run(
            expected_status="succeeded", frozen=self._frozen_ok(),
            fetch_task=lambda *a: {"status": "succeeded"},
            fetch_link=lambda *a: {"status": "closed",
                                   "terminal_version": "3"},
            fetch_results=lambda *a: [_row(True, revision="3")] * 3,
            fetch_downloads=lambda *a: self._download_ok(),
            task_timeout=6.0)
        assert observation["verdict"] == "pass"

    def test_known_failure_with_false_is_expected(self):
        observation, _ = self._run(
            expected_status="failed", frozen=self._frozen_ok(),
            fetch_task=lambda *a: {"status": "failed"},
            fetch_link=lambda *a: {"status": "closed",
                                   "terminal_version": "5"},
            fetch_results=lambda *a: [_row(False)],
            fetch_downloads=lambda *a: [],
            task_timeout=6.0)
        assert observation["verdict"] == "pass"
        assert observation["class"] == "business_false"
        assert observation["task_success_value"] is False

    def test_known_failure_with_true_value_fails(self):
        observation, _ = self._run(
            expected_status="failed", frozen=self._frozen_ok(),
            fetch_task=lambda *a: {"status": "failed"},
            fetch_link=lambda *a: {"status": "closed",
                                   "terminal_version": "5"},
            fetch_results=lambda *a: [_row(True)],
            fetch_downloads=lambda *a: [],
            task_timeout=6.0)
        assert observation["verdict"] == "fail"
        assert observation["class"] == "value_mismatch"

    def test_cancelled_not_judged_negative(self):
        # 撤销/超时终态不可判负：undetermined，绝不产出业务 false
        observation, _ = self._run(
            expected_status="succeeded", frozen=self._frozen_ok(),
            fetch_task=lambda *a: {"status": "cancelled"},
            fetch_link=lambda *a: {"status": "closed",
                                   "terminal_version": "5"},
            fetch_results=lambda *a: [_row(False)],
            fetch_downloads=lambda *a: [],
            task_timeout=6.0)
        assert observation["verdict"] == "undetermined"
        assert observation["task_success_value"] is None

    def test_status_mismatch_is_failure(self):
        # 已知失败任务实际成功：预期错配判失败
        observation, _ = self._run(
            expected_status="failed", frozen=self._frozen_ok(),
            fetch_task=lambda *a: {"status": "succeeded"},
            fetch_link=lambda *a: {"status": "closed",
                                   "terminal_version": "5"},
            fetch_results=lambda *a: [_row(True)],
            fetch_downloads=lambda *a: self._download_ok(),
            task_timeout=6.0)
        assert observation["verdict"] == "fail"
        assert observation["class"] == "status_mismatch"

    def test_task_missing_fails(self):
        observation, _ = self._run(
            expected_status="succeeded", frozen=self._frozen_ok(),
            fetch_task=lambda *a: None,
            fetch_link=lambda *a: None,
            fetch_results=lambda *a: [],
            task_timeout=6.0)
        assert observation["verdict"] == "fail"
        assert observation["class"] == "task_not_found"

    def test_late_result_after_deadline_is_diagnostic_only(self):
        # 截止点后迟到结果只追加诊断，不能改写当轮未决结论：
        # 结果仅在预算耗尽后的诊断读取（remaining=0）出现
        def fetch_results(task_id, remaining):
            if remaining <= 0:
                return [_row(True)]
            return []

        observation, _ = self._run(
            expected_status="succeeded", frozen=self._frozen_ok(),
            fetch_task=lambda *a: {"status": "succeeded"},
            fetch_link=lambda *a: {"status": "closed",
                                   "terminal_version": "3"},
            fetch_results=fetch_results,
            task_timeout=4.0)
        assert observation["verdict"] == "undetermined"
        assert observation["class"] == "result_missing"
        assert observation["diagnostics"].get("late_results")


# ---------------------------------------------------------------------------
# (b) 终态关闭负例：evaluation_task_terminal_enabled=false（本地隔离集成）
# ---------------------------------------------------------------------------


class TestEvaluateTerminalDisabledOutcome:
    _ZERO = {"processed": 0, "submitted": 0, "closed": 0, "pending": 0}

    def _pending(self, task_id="t1", terminal_version=None):
        return {"task_id": task_id, "status": "pending",
                "terminal_version": terminal_version}

    def test_pass_reports_capability_reason(self):
        verdict = aaa.evaluate_terminal_disabled_outcome(
            link_before=self._pending(), link_after=self._pending(),
            scan_summary=dict(self._ZERO), results_before=0, results_after=0,
            counters={"task_terminal_disabled_scan": 1})
        assert verdict["verdict"] == "pass"
        assert verdict["capability_reason"] == \
            "evaluation_task_terminal_enabled=false"
        assert any("pending" in r for r in verdict["evidence"])

    def test_closed_link_fails(self):
        verdict = aaa.evaluate_terminal_disabled_outcome(
            link_before=self._pending(),
            link_after={"task_id": "t1", "status": "closed",
                        "terminal_version": "1"},
            scan_summary=dict(self._ZERO), results_before=0, results_after=1,
            counters={"task_terminal_disabled_scan": 1})
        assert verdict["verdict"] == "fail"
        assert any("closed" in r for r in verdict["reasons"])

    def test_frozen_version_fails(self):
        verdict = aaa.evaluate_terminal_disabled_outcome(
            link_before=self._pending(),
            link_after=self._pending(terminal_version="1"),
            scan_summary=dict(self._ZERO), results_before=0, results_after=0,
            counters={"task_terminal_disabled_scan": 1})
        assert verdict["verdict"] == "fail"

    def test_nonzero_scan_summary_fails(self):
        verdict = aaa.evaluate_terminal_disabled_outcome(
            link_before=self._pending(), link_after=self._pending(),
            scan_summary={"processed": 1, "submitted": 0, "closed": 0,
                          "pending": 0},
            results_before=0, results_after=0,
            counters={"task_terminal_disabled_scan": 1})
        assert verdict["verdict"] == "fail"

    def test_new_result_row_fails(self):
        verdict = aaa.evaluate_terminal_disabled_outcome(
            link_before=self._pending(), link_after=self._pending(),
            scan_summary=dict(self._ZERO), results_before=0, results_after=2,
            counters={"task_terminal_disabled_scan": 1})
        assert verdict["verdict"] == "fail"
        assert any("终态评分" in r or "result" in r for r in verdict["reasons"])

    def test_missing_disabled_counter_fails(self):
        verdict = aaa.evaluate_terminal_disabled_outcome(
            link_before=self._pending(), link_after=self._pending(),
            scan_summary=dict(self._ZERO), results_before=0, results_after=0,
            counters={})
        assert verdict["verdict"] == "fail"
        assert any("能力未启用" in r for r in verdict["reasons"])

    def test_missing_link_fails(self):
        verdict = aaa.evaluate_terminal_disabled_outcome(
            link_before=self._pending(), link_after=None,
            scan_summary=dict(self._ZERO), results_before=0, results_after=0,
            counters={"task_terminal_disabled_scan": 1})
        assert verdict["verdict"] == "fail"


class TestTerminalDisabledProbeIntegration:
    """宿主隔离集成：真实 SQLiteEvaluationStore + 真实服务（enabled=False）
    驱动真实关闭路径；scratch 库为本用例独占临时文件，不触共享实例。"""

    def test_probe_passes_on_real_store_and_service(self, tmp_path):
        db = str(tmp_path / "terminal-disabled.db")
        task_id = "e2e-terminal-disabled-itest"
        verdict = aaa.terminal_disabled_probe(db, task_id)
        assert verdict["verdict"] == "pass", verdict
        assert verdict["capability_reason"] == \
            "evaluation_task_terminal_enabled=false"
        # 真实库中关联保持 pending、无终态评分行
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT status, terminal_version FROM evaluation_task_links "
                "WHERE task_id = ?", (task_id,)).fetchone()
            assert row == ("pending", None)
            results = conn.execute(
                "SELECT COUNT(*) FROM evaluation_results").fetchone()[0]
            assert results == 0
        finally:
            conn.close()

    def test_probe_is_idempotent_across_replay(self, tmp_path):
        # 重放（同 scratch 库重复驱动）仍保持关闭语义：幂等、不产生评分行
        db = str(tmp_path / "terminal-disabled-replay.db")
        task_id = "e2e-terminal-disabled-replay"
        first = aaa.terminal_disabled_probe(db, task_id)
        second = aaa.terminal_disabled_probe(db, task_id)
        assert first["verdict"] == "pass"
        assert second["verdict"] == "pass"
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            assert conn.execute("SELECT COUNT(*) FROM evaluation_results") \
                .fetchone()[0] == 0
        finally:
            conn.close()


class TestCliExitCodes:
    def test_probe_cli_exit_zero_and_json(self, tmp_path, capsys):
        db = str(tmp_path / "cli.db")
        rc = aaa.main(["terminal-disabled-probe", "--scratch-db", db,
                       "--task-id", "e2e-terminal-disabled-cli"])
        out = capsys.readouterr().out
        assert rc == 0
        assert json.loads(out)["verdict"] == "pass"

    def test_probe_cli_missing_args_usage_exit(self, capsys):
        with pytest.raises(SystemExit) as exc:
            aaa.main(["terminal-disabled-probe"])
        assert exc.value.code == aaa.USAGE_EXIT

    def test_probe_cli_exception_maps_to_exit_two(self, tmp_path, capsys,
                                                  monkeypatch):
        # CLI 层映射：探针执行异常 → fail verdict → 退出码 2（不裸 traceback）
        def _boom(scratch_db, task_id):
            raise RuntimeError("scratch db unavailable")

        monkeypatch.setattr(aaa, "terminal_disabled_probe", _boom)
        rc = aaa.main(["terminal-disabled-probe",
                       "--scratch-db", str(tmp_path / "boom.db"),
                       "--task-id", "e2e-terminal-disabled-boom"])
        out = capsys.readouterr().out
        assert rc == aaa.FAIL_EXIT
        verdict = json.loads(out)
        assert verdict["verdict"] == "fail"
        assert "探针执行异常" in verdict["reasons"][0]
        assert verdict["capability_reason"] == \
            "evaluation_task_terminal_enabled=false"
