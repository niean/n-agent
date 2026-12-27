"""双层判定引擎（e2e_verdicts）行为锁定。

覆盖 spec 第 8 节与 Data Model 约定：verdict 优先级（FAIL > BLOCKED >
NOT_EVALUATED/PASS）、层参与规则、必需总数恒等、冻结清单生成、同键幂等与
异载荷冲突、左连接计数、覆盖口径（0 有效、布尔/NaN/域外数值非法、零分母
null、正式资格覆盖、diagnostic_macro_value）与父层重算。
"""
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("e2e_verdicts", Path(__file__).with_name("e2e_verdicts.py"))
verdicts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verdicts)

report_spec = importlib.util.spec_from_file_location(
    "result_report_for_verdicts", Path(__file__).with_name("result_report.py"))
report = importlib.util.module_from_spec(report_spec)
report_spec.loader.exec_module(report)


def make_item(check_id, **overrides):
    item = {"check_id": check_id, "profile": None, "layer": "both", "required": True,
            "dependencies": [], "ac_ref": "AC01", "category": "功能",
            "must_score": False, "metrics": [], "expected_skip": None,
            "negative": False, "out_of_scope": False,
            "resource": "n-agent", "version": "v1"}
    item.update(overrides)
    return item


def make_result(check_id, status="PASS", **overrides):
    result = {"parent_run_id": "all-1", "run_id": "child-1", "check_id": check_id,
              "case_id": None, "attempt": 1, "status": status, "reason": "",
              "exit_code": 0, "target": {}}
    result.update(overrides)
    return result


def evaluate(items, records, **kwargs):
    checklist = {"run_id": "all-1", "suite": "all", "items": items}
    return verdicts.evaluate(checklist, records, **kwargs)


def test_any_actual_failure_takes_priority_over_blocked():
    items = [make_item("ok"),
             make_item("dep", expected_skip={"status": "SKIP", "reason": "dependency_missing"}),
             make_item("bad")]
    records = [make_result("ok"),
               make_result("dep", status="SKIP", reason="dependency_missing"),
               make_result("bad", status="FAIL", reason="断言失败")]
    out = evaluate(items, records)
    assert out["delivery_verdict"] == "FAIL"
    assert out["e2e_verdict"] == "FAIL"
    for layer in out["layers"].values():
        assert layer["failed"] == 1 and layer["blocked"] == 1 and layer["passed"] == 1


def test_dependency_missing_skip_blocks_layer_without_failures():
    items = [make_item("ok"),
             make_item("dep", dependencies=["dedicated-instance"],
                       expected_skip={"status": "SKIP", "reason": "dependency_missing"})]
    records = [make_result("ok"),
               make_result("dep", status="SKIP", reason="dependency_missing")]
    out = evaluate(items, records)
    assert out["e2e_verdict"] == "BLOCKED"
    layer = out["layers"]["e2e"]
    assert layer["failed"] == 0 and layer["blocked"] == 1 and layer["passed"] == 1
    assert layer["blockers"][0]["check_id"] == "dep"
    assert "dedicated-instance" in out["dependencies"]


def test_expected_skip_only_matches_declared_status_and_reason():
    items = [make_item("dep", expected_skip={"status": "SKIP", "reason": "dependency_missing"})]
    records = [make_result("dep", status="SKIP", reason="profile_not_selected")]
    out = evaluate(items, records)
    assert out["e2e_verdict"] == "FAIL"
    assert "预期外跳过" in out["layers"]["e2e"]["failures"][0]["reason"]


def test_missing_result_counts_as_failure_by_left_join():
    out = evaluate([make_item("ghost")], [])
    assert out["e2e_verdict"] == "FAIL"
    failure = out["layers"]["e2e"]["failures"][0]
    assert failure["check_id"] == "ghost"
    assert "缺失" in failure["reason"]


def test_direct_run_delivery_verdict_not_evaluated():
    out = evaluate([make_item("only")], [make_result("only", run_id="direct-1")], scope="partial")
    assert out["delivery_verdict"] == "NOT_EVALUATED"
    assert out["e2e_verdict"] == "PASS"
    assert out["scope"] == "partial"


def test_pass_requires_all_required_passed_and_no_run_faults():
    items = [make_item("a"), make_item("b")]
    records = [make_result("a"), make_result("b")]
    out = evaluate(items, records)
    assert out["delivery_verdict"] == "PASS" and out["e2e_verdict"] == "PASS"
    for fault_class in ("safety", "cleanup", "report"):
        out = evaluate(items, records, faults=[{"class": fault_class, "detail": fault_class}])
        assert out["delivery_verdict"] == "FAIL" and out["e2e_verdict"] == "FAIL"


def test_layer_participation_frozen_deferred_only_e2e():
    # 已冻结延期项仅参与 e2e 层：交付 PASS、完整 BLOCKED（AC18 矩阵）
    items = [make_item("core"),
             make_item("dedicated", layer="e2e", dependencies=["dedicated-instance"],
                       ac_ref="AC06",
                       expected_skip={"status": "SKIP", "reason": "dependency_missing"})]
    records = [make_result("core"),
               make_result("dedicated", status="SKIP", reason="dependency_missing")]
    out = evaluate(items, records)
    assert out["delivery_verdict"] == "PASS"
    assert out["e2e_verdict"] == "BLOCKED"
    assert out["layers"]["delivery"]["required_total"] == 1
    assert out["layers"]["e2e"]["required_total"] == 2


def test_optional_profile_unselected_participates_in_no_layer():
    items = [make_item("core"),
             make_item("vision", profile="vision-real", required=False)]
    records = [make_result("core")]
    out = evaluate(items, records, selected_profiles={"default"})
    assert out["e2e_verdict"] == "PASS"
    assert out["layers"]["e2e"]["required_total"] == 1
    assert out["optional_not_run"] == 0
    # 主动选择即必验：选中后缺失结果按失败处理
    out = evaluate(items, records, selected_profiles={"default", "vision-real"})
    assert out["e2e_verdict"] == "FAIL"
    assert out["optional_not_run"] == 1


def test_required_total_equals_passed_failed_blocked_sum():
    items = [make_item("p1"), make_item("p2"), make_item("f1"),
             make_item("b1", expected_skip={"status": "SKIP", "reason": "dependency_missing"})]
    records = [make_result("p1"), make_result("p2"),
               make_result("f1", status="FAIL"),
               make_result("b1", status="SKIP", reason="dependency_missing")]
    out = evaluate(items, records)
    for layer in out["layers"].values():
        assert layer["required_total"] == 4
        assert layer["required_total"] == layer["passed"] + layer["failed"] + layer["blocked"]


def test_out_of_scope_items_are_excluded():
    items = [make_item("core"), make_item("old", out_of_scope=True)]
    out = evaluate(items, [make_result("core")])
    assert out["e2e_verdict"] == "PASS"
    assert out["layers"]["e2e"]["required_total"] == 1


def test_must_score_requires_legal_value_and_zero_is_legal():
    # T19 评分保险丝：声明指标的 must_score 检查，PASS 记录同时需要合法
    # 分值与有效评分数值证据（0 均为合法/有效值）
    items = [make_item("gate", must_score=True, metrics=["agent.task_success"],
                       category="质量断言")]
    evidence = [{"metric": "agent.task_success", "value": 0, "eligible": True}]
    out = evaluate(items, [make_result("gate")])
    assert out["e2e_verdict"] == "FAIL"
    assert "must_score" in out["layers"]["e2e"]["failures"][0]["reason"]
    out = evaluate(items, [make_result("gate", score=0, metrics=evidence)])
    assert out["e2e_verdict"] == "PASS"
    out = evaluate(items, [make_result("gate", score=None, metrics=evidence)])
    assert out["e2e_verdict"] == "FAIL"


def test_digest_binding_guard_requires_digests_on_pass_records():
    # Minor-3（按 T19 保险丝同模式）：requires_digest 检查（T16 六项经
    # run_local_pytest_checks）的 PASS 记录须携带非空 target.app_digest/
    # tests_digest 绑定本轮代码版本，缺失判 failed
    items = [make_item("local-check", requires_digest=True, category="质量断言")]
    out = evaluate(items, [make_result("local-check")])
    assert out["e2e_verdict"] == "FAIL"
    reason = out["layers"]["e2e"]["failures"][0]["reason"]
    assert "app_digest" in reason and "tests_digest" in reason


def test_digest_binding_guard_rejects_empty_or_partial_digests():
    items = [make_item("local-check", requires_digest=True, category="质量断言")]
    for target in ({"app_digest": "", "tests_digest": None},
                   {"app_digest": "a" * 64},
                   {"app_digest": "  ", "tests_digest": "b" * 64}):
        out = evaluate(items, [make_result("local-check", target=target)])
        assert out["e2e_verdict"] == "FAIL", target
        assert "缺少代码摘要绑定" in out["layers"]["e2e"]["failures"][0]["reason"]


def test_digest_binding_guard_passes_with_complete_digests():
    items = [make_item("local-check", requires_digest=True, category="质量断言")]
    out = evaluate(items, [make_result("local-check", target={
        "app_digest": "a" * 64, "tests_digest": "b" * 64})])
    assert out["e2e_verdict"] == "PASS"


def test_digest_binding_guard_scoped_to_declared_items_only():
    # 未声明 requires_digest 的检查（直跑 shell 检查等 target 无摘要）不受
    # 影响——判定层按清单项声明启用守卫，不按 check_id 集合或 target 存在
    # 性自证，避免误伤
    items = [make_item("shell-check")]
    out = evaluate(items, [make_result("shell-check", target={})])
    assert out["e2e_verdict"] == "PASS"


def test_digest_binding_guard_does_not_override_fail_priority():
    items = [make_item("local-check", requires_digest=True, category="质量断言")]
    out = evaluate(items, [make_result("local-check", status="FAIL",
                                       reason="断言失败")])
    assert out["e2e_verdict"] == "FAIL"
    assert "断言失败" in out["layers"]["e2e"]["failures"][0]["reason"]


def test_retries_do_not_expand_denominator_or_erase_final_state():
    records = [make_result("c1", attempt=1, status="FAIL"),
               make_result("c1", attempt=2, status="PASS")]
    out = evaluate([make_item("c1")], records)
    layer = out["layers"]["e2e"]
    assert layer["required_total"] == 1 and layer["passed"] == 1 and layer["failed"] == 0
    assert out["e2e_verdict"] == "PASS"
    assert out["counts"]["retries"] == 1


def test_same_key_same_payload_idempotent_and_conflict_fails():
    base = make_result("c1")
    out = evaluate([make_item("c1")], [base, dict(base)])
    assert out["conflicts"] == []
    assert out["e2e_verdict"] == "PASS"
    conflicting = dict(base, reason="不同载荷")
    out = evaluate([make_item("c1")], [base, conflicting])
    assert len(out["conflicts"]) == 1
    assert out["e2e_verdict"] == "FAIL"


def test_counts_by_category_and_identity_dimensions():
    items = [make_item("f", category="功能"),
             make_item("e", category="评估证据", metrics=["kb.recall_at_5@v1"]),
             make_item("q", category="质量断言", must_score=True)]
    records = [
        make_result("f", run_id="run-a", case_id="case-1", task_id="task-1"),
        make_result("e", run_id="run-a", case_id="case-2", task_id="task-2",
                    metrics=[{"metric": "kb.recall_at_5@v1", "value": 0.8, "eligible": True}]),
        make_result("q", run_id="run-b", case_id="case-3", score=1),
    ]
    out = evaluate(items, records)
    counts = out["counts"]
    assert counts["categories"]["功能"]["total"] == 1
    assert counts["categories"]["功能"]["passed"] == 1
    assert counts["categories"]["评估证据"]["total"] == 1
    assert counts["categories"]["质量断言"]["total"] == 1
    assert counts["cases"] == 3
    assert counts["runs"] == 2
    assert counts["tasks"] == 2
    assert counts["slots"] == 1


def test_metric_coverage_counts_zero_as_valid_value_and_rejects_bool():
    # T26 收紧：0 为有效值；bool 是 int 子类但不是合法 score（True/False
    # 显式排除，原"0/false 为有效值"口径中 false 分支废除）
    items = [make_item("m1", metrics=["agent.task_success"], category="质量断言"),
             make_item("m2", metrics=["agent.answer_relevance"], category="质量断言")]
    records = [
        make_result("m1", metrics=[{"metric": "agent.task_success", "value": 0, "eligible": True}]),
        make_result("m2", metrics=[{"metric": "agent.answer_relevance", "value": 0, "eligible": True}]),
    ]
    out = evaluate(items, records)
    coverage = out["coverage"]["metric_coverage"]
    assert coverage["filled"] == 2 and coverage["declared"] == 2
    assert coverage["value"] == 1.0
    assert out["coverage"]["formal_eligibility_coverage"]["value"] == 1.0
    # 布尔值不是合法 score：检查判失败且不计有效槽位
    for bad in (True, False):
        out = evaluate(items, [
            make_result("m1", metrics=[
                {"metric": "agent.task_success", "value": bad, "eligible": True}]),
            make_result("m2", metrics=[
                {"metric": "agent.answer_relevance", "value": 0, "eligible": True}]),
        ])
        assert out["e2e_verdict"] == "FAIL", bad
        assert out["coverage"]["metric_coverage"]["filled"] == 1, bad


def test_metric_coverage_missing_slot_and_zero_denominator_null():
    items = [make_item("m1", metrics=["a", "b"], category="质量断言")]
    records = [make_result("m1", metrics=[{"metric": "a", "value": 0.5, "eligible": True}])]
    out = evaluate(items, records)
    coverage = out["coverage"]["metric_coverage"]
    assert coverage["filled"] == 1 and coverage["declared"] == 2
    assert abs(coverage["value"] - 0.5) < 1e-9
    # 零分母 → null
    out = evaluate([make_item("plain")], [make_result("plain")])
    assert out["coverage"]["metric_coverage"]["value"] is None
    # 缺值（None）不算有效值，禁止缺值转零
    records = [make_result("m1", metrics=[{"metric": "a", "value": None, "eligible": True}])]
    out = evaluate([make_item("m1", metrics=["a"], category="质量断言")], records)
    assert out["coverage"]["metric_coverage"]["filled"] == 0


def test_formal_eligibility_coverage_excludes_ineligible_sources():
    items = [make_item("m1", metrics=["a"], category="质量断言")]
    records = [make_result("m1", metrics=[{"metric": "a", "value": 0.9, "eligible": False}])]
    out = evaluate(items, records)
    assert out["coverage"]["metric_coverage"]["value"] == 1.0
    assert out["coverage"]["formal_eligibility_coverage"]["value"] == 0.0


def test_negative_and_expected_skip_do_not_add_positive_coverage():
    items = [make_item("neg", negative=True, metrics=["a"], category="质量断言"),
             make_item("dep", metrics=["b"], category="质量断言",
                       expected_skip={"status": "SKIP", "reason": "dependency_missing"})]
    records = [make_result("neg", metrics=[{"metric": "a", "value": 1, "eligible": True}]),
               make_result("dep", status="SKIP", reason="dependency_missing")]
    out = evaluate(items, records)
    coverage = out["coverage"]["metric_coverage"]
    assert coverage["declared"] == 0
    assert coverage["value"] is None


def test_macro_value_null_when_partial_with_diagnostic_value():
    items = [make_item("g1", must_score=True, metrics=["a"], category="质量断言"),
             make_item("g2", must_score=True, metrics=["b"], category="质量断言")]
    records = [make_result("g1", score=1, macro_value=1.0, macro_complete=True),
               make_result("g2", score=1, macro_value=0.5, macro_complete=False)]
    out = evaluate(items, records)
    assert out["coverage"]["macro_value"] is None
    assert abs(out["coverage"]["diagnostic_macro_value"] - 0.75) < 1e-9
    records = [make_result("g1", score=1, macro_value=1.0, macro_complete=True),
               make_result("g2", score=1, macro_value=0.5, macro_complete=True)]
    out = evaluate(items, records)
    assert abs(out["coverage"]["macro_value"] - 0.75) < 1e-9
    assert out["coverage"]["diagnostic_macro_value"] is None


def test_empty_checklist_never_passes():
    out = evaluate([], [])
    assert out["delivery_verdict"] == "FAIL"
    assert out["e2e_verdict"] == "FAIL"
    with pytest.raises(ValueError):
        verdicts.freeze_checklist("run-1", "all", [])


def test_freeze_checklist_freezes_items_with_digest_and_versions():
    items = [make_item("c1", resource="kb-index", version="kb-smoke-corpus-r1")]
    doc = verdicts.freeze_checklist("run-1", "all", items)
    assert doc["schema_version"] == verdicts.SCHEMA_VERSION
    assert doc["items"][0]["version"] == "kb-smoke-corpus-r1"
    digest = doc["digest"]
    assert verdicts.freeze_checklist("run-1", "all", items)["digest"] == digest
    changed = verdicts.freeze_checklist(
        "run-1", "all", [make_item("c1", resource="kb-index", version="kb-smoke-corpus-r2")])
    assert changed["digest"] != digest
    with pytest.raises(ValueError):
        verdicts.freeze_checklist("run-1", "all", [make_item("c1", layer="bogus")])


def test_parent_recomputes_from_frozen_child_checklists():
    core = {"run_id": "child-1", "suite": "conversations",
            "checklist": verdicts.freeze_checklist("child-1", "conversations", [make_item("core")]),
            "results": [make_result("core", run_id="child-1")]}
    deferred = {"run_id": "child-2", "suite": "evaluation-e2e",
                "checklist": verdicts.freeze_checklist("child-2", "evaluation-e2e", [
                    make_item("dedicated", layer="e2e", dependencies=["dedicated-instance"],
                              expected_skip={"status": "SKIP", "reason": "dependency_missing"})]),
                "results": [make_result("dedicated", run_id="child-2", status="SKIP",
                                        reason="dependency_missing")]}
    out = verdicts.recompute_parent("all-1", [core, deferred])
    assert out["delivery_verdict"] == "PASS"
    assert out["e2e_verdict"] == "BLOCKED"
    failing = {"run_id": "child-3", "suite": "otel-smoke",
               "checklist": verdicts.freeze_checklist("child-3", "otel-smoke", [make_item("bad")]),
               "results": [make_result("bad", run_id="child-3", status="FAIL")]}
    out = verdicts.recompute_parent("all-1", [core, failing])
    assert out["delivery_verdict"] == "FAIL"
    assert out["e2e_verdict"] == "FAIL"
    # 缺失子清单：缺失失败，父层不得凭空通过
    out = verdicts.recompute_parent("all-1", [])
    assert out["e2e_verdict"] == "FAIL"


def test_cli_evaluate_exit_codes_and_json_output(tmp_path):
    tool = str(Path(__file__).with_name("e2e_verdicts.py"))
    checklist = tmp_path / "checklist.json"
    checklist.write_text(json.dumps(
        {"run_id": "all-1", "suite": "all", "items": [make_item("core")]}, ensure_ascii=False),
        encoding="utf-8")
    results = tmp_path / "results.json"
    results.write_text(json.dumps([make_result("core")]), encoding="utf-8")
    done = subprocess.run(["python3", tool, "evaluate", "--checklist", str(checklist),
                           "--results", str(results)], text=True, capture_output=True)
    assert done.returncode == 0, done.stderr
    blob = json.loads(done.stdout)
    assert blob["delivery_verdict"] == "PASS" and blob["e2e_verdict"] == "PASS"
    assert blob["schema_version"] == verdicts.SCHEMA_VERSION

    blocked_checklist = tmp_path / "checklist-blocked.json"
    blocked_checklist.write_text(json.dumps(
        {"run_id": "all-1", "suite": "all",
         "items": [make_item("core"),
                   make_item("dep", dependencies=["d"],
                             expected_skip={"status": "SKIP", "reason": "dependency_missing"})]},
        ensure_ascii=False), encoding="utf-8")
    blocked_results = tmp_path / "results-blocked.json"
    blocked_results.write_text(json.dumps(
        [make_result("core"),
         make_result("dep", status="SKIP", reason="dependency_missing")]), encoding="utf-8")
    done = subprocess.run(["python3", tool, "evaluate", "--checklist", str(blocked_checklist),
                           "--results", str(blocked_results)], text=True, capture_output=True)
    assert done.returncode == 3, done.stdout + done.stderr

    failed_results = tmp_path / "results-failed.json"
    failed_results.write_text(json.dumps(
        [make_result("core", status="FAIL")]), encoding="utf-8")
    done = subprocess.run(["python3", tool, "evaluate", "--checklist", str(checklist),
                           "--results", str(failed_results)], text=True, capture_output=True)
    assert done.returncode == 2, done.stdout + done.stderr


def test_cli_freeze_prints_digest_and_rejects_empty_list(tmp_path):
    tool = str(Path(__file__).with_name("e2e_verdicts.py"))
    items = tmp_path / "items.json"
    items.write_text(json.dumps([make_item("core")], ensure_ascii=False), encoding="utf-8")
    done = subprocess.run(["python3", tool, "freeze", "--suite", "all", "--run-id", "run-1",
                           "--items", str(items)], text=True, capture_output=True)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["digest"]
    empty = tmp_path / "empty.json"
    empty.write_text("[]", encoding="utf-8")
    done = subprocess.run(["python3", tool, "freeze", "--suite", "all", "--run-id", "run-1",
                           "--items", str(empty)], text=True, capture_output=True)
    assert done.returncode == 2
    assert "空清单" in done.stderr


def test_record_evidence_and_timing_fields_flow_through_verdicts():
    records = [make_result("c1", exit_code=0, evidence=["report.json#kb"],
                           started_at="2026-12-22T22:00:00+08:00",
                           deadline_at="2026-12-22T23:00:00+08:00",
                           retries=1, attempt=2, status="PASS")]
    out = evaluate([make_item("c1")], records)
    assert out["e2e_verdict"] == "PASS"
    assert out["counts"]["retries"] == 1
    # 证据/时间等载荷字段参与同键幂等与冲突判定
    deduped, conflicts = verdicts.dedupe_records([records[0], dict(records[0])])
    assert len(deduped) == 1 and conflicts == []
    altered = dict(records[0], evidence=["report.json#other"])
    _, conflicts = verdicts.dedupe_records([records[0], altered])
    assert len(conflicts) == 1


def test_parent_recompute_missing_child_checklist_fails_run():
    ok = {"run_id": "child-1", "suite": "conversations",
          "checklist": verdicts.freeze_checklist("child-1", "conversations", [make_item("core")]),
          "results": [make_result("core", run_id="child-1")]}
    # 子清单缺失：注入合成失败项，父层不得静默丢弃后判通过
    broken = {"run_id": "child-2", "suite": "evaluation-e2e"}
    out = verdicts.recompute_parent("all-1", [ok, broken])
    assert out["delivery_verdict"] == "FAIL" and out["e2e_verdict"] == "FAIL"
    assert any("子清单缺失" in failure["reason"] for failure in out["layers"]["e2e"]["failures"])
    # items 为空或损坏的子清单同样不得通过
    empty = {"run_id": "child-3", "suite": "otel-smoke",
             "checklist": {"run_id": "child-3", "suite": "otel-smoke", "items": []}}
    out = verdicts.recompute_parent("all-1", [ok, empty])
    assert out["e2e_verdict"] == "FAIL"


def test_freeze_checklist_rejects_duplicate_check_ids_and_missing_fields():
    with pytest.raises(ValueError):
        verdicts.freeze_checklist("run-1", "all", [make_item("c1"), make_item("c1")])
    no_required = make_item("c2")
    no_required.pop("required")
    with pytest.raises(ValueError):
        verdicts.freeze_checklist("run-1", "all", [no_required])
    no_category = make_item("c3")
    no_category.pop("category")
    with pytest.raises(ValueError):
        verdicts.freeze_checklist("run-1", "all", [no_category])
    with pytest.raises(ValueError):
        verdicts.freeze_checklist("run-1", "all", [make_item("c4", category="")])


def test_freeze_digest_covers_extra_declarations():
    items = [make_item("c1")]
    base = verdicts.freeze_checklist("run-1", "all", items)
    with_extra = verdicts.freeze_checklist("run-1", "all", items, extra={"deferred": ["D135"]})
    assert with_extra["digest"] != base["digest"]
    assert verdicts.freeze_checklist("run-1", "all", items,
                                     extra={"deferred": ["D135"]})["digest"] == with_extra["digest"]


def test_run_level_stats_follow_delivery_scope_and_exclude_deferred_items():
    # 运行级统计（counts 与 macro_value）按 delivery 口径采集：已冻结延期项
    # （仅 e2e 层）不计入用例/运行/任务/槽位与宏平均
    items = [make_item("core", must_score=True, metrics=["m1"], category="质量断言"),
             make_item("deferred", layer="e2e", must_score=True, metrics=["m2"],
                       category="质量断言", ac_ref="AC06",
                       expected_skip={"status": "SKIP", "reason": "dependency_missing"})]
    records = [make_result("core", run_id="run-a", case_id="case-1", task_id="task-1",
                           score=1, macro_value=1.0, macro_complete=True,
                           metrics=[{"metric": "m1", "value": 1, "eligible": True}]),
               make_result("deferred", status="SKIP", reason="dependency_missing")]
    out = evaluate(items, records)
    assert out["delivery_verdict"] == "PASS" and out["e2e_verdict"] == "BLOCKED"
    assert out["counts"]["cases"] == 1
    assert out["counts"]["runs"] == 1
    assert out["counts"]["tasks"] == 1
    assert out["counts"]["slots"] == 1
    assert out["coverage"]["metric_coverage"]["declared"] == 1
    assert out["coverage"]["macro_value"] == 1.0


def test_delivery_layer_fail_closed_when_no_items_participate():
    # 全 e2e 层套件按整期口径（scope=full）计算 delivery 层时无参与项：
    # 判 FAIL 属 fail-closed 设计，不得判通过；直跑用 scope=partial 显式声明
    items = [make_item("only-e2e", layer="e2e")]
    records = [make_result("only-e2e")]
    out = evaluate(items, records)
    assert out["delivery_verdict"] == "FAIL"
    assert out["e2e_verdict"] == "PASS"
    out = evaluate(items, records, scope="partial")
    assert out["delivery_verdict"] == "NOT_EVALUATED"
    assert out["e2e_verdict"] == "PASS"


def test_faults_input_fail_closed_for_non_list_payload():
    out = evaluate([make_item("c1")], [make_result("c1")],
                   faults={"class": "cleanup", "detail": "清理失败"})
    assert out["e2e_verdict"] == "FAIL"
    assert out["faults"][0]["class"] == "cleanup"
    out = evaluate([make_item("c1")], [make_result("c1")], faults=["清理失败"])
    assert out["e2e_verdict"] == "FAIL"
    assert out["faults"][0]["class"] == "unknown"
    assert evaluate([make_item("c1")], [make_result("c1")], faults=[])["e2e_verdict"] == "PASS"


def test_cli_scope_partial_exit_zero_and_faults_fail_closed(tmp_path):
    tool = str(Path(__file__).with_name("e2e_verdicts.py"))
    checklist = tmp_path / "checklist.json"
    checklist.write_text(json.dumps(
        {"run_id": "all-1", "suite": "all", "items": [make_item("core")]}, ensure_ascii=False),
        encoding="utf-8")
    results = tmp_path / "results.json"
    results.write_text(json.dumps([make_result("core")]), encoding="utf-8")
    done = subprocess.run(["python3", tool, "evaluate", "--checklist", str(checklist),
                           "--results", str(results), "--scope", "partial"],
                          text=True, capture_output=True)
    assert done.returncode == 0, done.stdout + done.stderr
    blob = json.loads(done.stdout)
    assert blob["delivery_verdict"] == "NOT_EVALUATED" and blob["e2e_verdict"] == "PASS"
    # --faults 传非列表 JSON：fail-closed，非空即有故障
    faults = tmp_path / "faults.json"
    faults.write_text(json.dumps({"class": "cleanup", "detail": "清理失败"}), encoding="utf-8")
    done = subprocess.run(["python3", tool, "evaluate", "--checklist", str(checklist),
                           "--results", str(results), "--faults", str(faults)],
                          text=True, capture_output=True)
    assert done.returncode == 2, done.stdout + done.stderr
    assert json.loads(done.stdout)["faults"][0]["class"] == "cleanup"


def verdict_blob(**overrides):
    """双层判定引擎输出的合成样例（结构以 e2e_verdicts.evaluate 为准）。"""
    blob = {
        "schema_version": 2, "scope": "full",
        "delivery_verdict": "PASS", "e2e_verdict": "BLOCKED",
        "layers": {
            "delivery": {"verdict": "PASS", "required_total": 18, "passed": 18,
                         "failed": 0, "blocked": 0, "failures": [], "blockers": []},
            "e2e": {"verdict": "BLOCKED", "required_total": 19, "passed": 18,
                    "failed": 0, "blocked": 1, "failures": [],
                    "blockers": [{"check_id": "dedicated-vision", "reason": "dependency_missing",
                                  "dependencies": ["dedicated-instance"]}]},
        },
        "dependencies": ["dedicated-instance"],
        "missing_required": 1, "optional_not_run": 2,
        "counts": {"categories": {"功能": {"total": 10, "passed": 10},
                                  "评估证据": {"total": 5, "passed": 5},
                                  "质量断言": {"total": 4, "passed": 3}},
                   "cases": 19, "runs": 3, "tasks": 4, "slots": 17, "retries": 0},
        "coverage": {"metric_coverage": {"value": 1.0, "filled": 17, "declared": 17},
                     "formal_eligibility_coverage": {"value": 1.0, "filled": 17, "declared": 17},
                     "macro_value": None, "diagnostic_macro_value": 0.99},
        "conflicts": [], "faults": [],
    }
    blob.update(overrides)
    return blob


def test_report_json_preserves_extended_check_fields(tmp_path):
    state = report.new_evaluation_report("eval-1")
    state["cases"][0].update({
        "check_id": "reconciliation", "profile": "default", "layer": "both",
        "dependencies": [], "ac_ref": "AC11", "expected": "3 条对账会话",
        "actual": "3 条对账会话", "reason": "", "verdict": "PASS", "attempt": 1})
    report.finish(state, "", 0)
    report.write_report(tmp_path, state)
    saved = json.loads((tmp_path / "report.json").read_text())
    case = saved["cases"][0]
    for key in ("check_id", "profile", "layer", "dependencies", "ac_ref",
                "expected", "actual", "reason", "verdict", "attempt"):
        assert key in case, key
    assert saved["schema_version"] == report.SCHEMA_VERSION


def test_new_reports_carry_schema_version():
    assert report.new_report("r")["schema_version"] == report.SCHEMA_VERSION
    assert report.new_checks_report("r", ["artifacts"])["schema_version"] == report.SCHEMA_VERSION
    assert report.new_evaluation_report("r")["schema_version"] == report.SCHEMA_VERSION


def test_old_report_json_renders_unchanged_without_verdict_claims(tmp_path):
    old = {"run_id": "legacy", "suite": "otel-smoke", "exit_code": 0, "cases": [
        {"category": "OTel", "id": "good", "name": "成功", "result": "PASS",
         "trace_id": None, "trace_url": None, "reason": ""}]}
    report.write_report(tmp_path, old)
    markdown = (tmp_path / "result.md").read_text()
    # 历史缺字段显示未知：既不渲染双层判定，也不虚构任何 PASS 判定或覆盖
    assert "双层判定" not in markdown
    assert "本期交付" not in markdown and "完整 E2E" not in markdown
    assert "应评指标覆盖" not in markdown
    assert "| OTel | 成功 | PASS | 无 | 无 |" in markdown


def test_verdict_section_always_shows_both_layers_with_blockers_and_coverage(tmp_path):
    state = report.new_evaluation_report("eval-1")
    report.finish(state, "", 0)
    report.apply_verdict(state, verdict_blob())
    report.write_report(tmp_path, state)
    markdown = (tmp_path / "result.md").read_text()
    assert "## 双层判定" in markdown
    assert "| 双层判定 | 本期交付 | 完整 E2E |" in markdown
    # 禁止单独展示绿色 PASS：两层结论始终同时输出
    assert "| 结论 | PASS | BLOCKED |" in markdown
    assert "阻断原因（完整 E2E）：dedicated-vision" in markdown
    assert "dedicated-instance" in markdown
    assert "必需缺失：1" in markdown
    assert "可选未执行：2" in markdown
    assert "应评指标覆盖：17/17" in markdown
    assert "正式资格覆盖：17/17" in markdown
    assert "正式宏平均：未知" in markdown
    assert "诊断宏平均：0.99" in markdown
    # 首屏：双层判定位于结果汇总之前
    assert markdown.index("## 双层判定") < markdown.index("## 结果汇总")
    saved = json.loads((tmp_path / "report.json").read_text())
    assert saved["delivery_verdict"] == "PASS"
    assert saved["e2e_verdict"] == "BLOCKED"
    assert saved["scope"] == "full"
    assert saved["dependencies"] == ["dedicated-instance"]


def test_verdict_section_shows_not_evaluated_for_partial_scope():
    blob = verdict_blob(scope="partial", delivery_verdict="NOT_EVALUATED", e2e_verdict="PASS")
    section = report.render_verdict_section({"verdict": blob})
    assert "| 结论 | NOT_EVALUATED | PASS |" in section


def test_zero_denominator_and_missing_verdict_fields_render_unknown():
    blob = {"scope": "full", "delivery_verdict": None, "e2e_verdict": None,
            "layers": {}, "coverage": {"metric_coverage": {"value": None, "filled": 0, "declared": 0}}}
    section = report.render_verdict_section({"verdict": blob})
    # 历史缺字段显示未知，不作为新轮成功凭据
    assert "| 结论 | 未知 | 未知 |" in section
    assert "应评指标覆盖：未知" in section


def test_terminal_prints_two_layer_verdict_line(tmp_path, monkeypatch, capsys):
    import sys
    state = report.new_evaluation_report("eval-1")
    report.finish(state, "", 0)
    report.apply_verdict(state, verdict_blob())
    report.write_report(tmp_path, state)
    monkeypatch.setattr(sys, "argv", ["result_report.py", str(tmp_path), "finish", "", "0"])
    report.main()
    out = capsys.readouterr().out
    assert "双层判定：本期交付 PASS；完整 E2E BLOCKED" in out
    assert "阻断原因" in out


# ---------------------------------------------------------------------------
# T4 调度模拟用例：run.sh 收集后统一判定、双层退出码与预登记绑定。沙箱复用
# T2 的 WiringSandbox（临时副本仓库 + 命令记录桩），套件以可配置桩替换，
# 全程不触达真实 Docker、网络与真实套件执行。
# ---------------------------------------------------------------------------

import test_e2e_isolation as wiring  # noqa: E402

SCHED_STUB = r'''#!/usr/bin/env bash
suite="$(basename "$0" .sh)"
printf '{"suite":"%s"}\n' "$suite" >> "$DOCKER_STUB_LOG"
python3 - "$suite" "$(dirname "$0")" <<'PY'
import json, os, pathlib, signal, subprocess, sys, time

suite, script_dir = sys.argv[1], sys.argv[2]
log = os.environ["DOCKER_STUB_LOG"]
specs_path = os.environ.get("N_AGENT_E2E_SUITE_SPECS", "")
spec = {}
if specs_path and pathlib.Path(specs_path).exists():
    spec = json.loads(pathlib.Path(specs_path).read_text(encoding="utf-8")).get(suite, {})


def record(entry):
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


record({"suite_env": {
    "suite": suite,
    "budget": os.environ.get("N_AGENT_E2E_BUDGET_TOTAL_SECONDS"),
    "deadline": os.environ.get("N_AGENT_E2E_DEADLINE_MONOTONIC"),
    "remaining": os.environ.get("N_AGENT_E2E_REMAINING_SECONDS"),
    "expected_dir": os.environ.get("N_AGENT_E2E_EXPECTED_REPORT_DIR")}})

if spec.get("reset_deadline"):
    # 子进程尝试重置截止；调度层在每次派发前以父进程冻结值重导出
    os.environ["N_AGENT_E2E_DEADLINE_MONOTONIC"] = "123456.0"

if spec.get("kill_parent"):
    # 异常中断模拟：终止父调度进程（桩 shell 的父进程即 run.sh 内层实例；
    # python 的直接父进程是套件 shell，需经 ps 上溯一级）。调度被中断后
    # 不得发布最终报告，incomplete 现场保留。
    suite_shell = os.getppid()
    out = subprocess.run(["ps", "-o", "ppid=", "-p", str(suite_shell)],
                         capture_output=True, text=True).stdout.strip()
    scheduler_pid = int(out.split()[-1])
    os.kill(scheduler_pid, signal.SIGTERM)
    time.sleep(2)

run_id = os.environ.get("N_AGENT_E2E_RUN_ID", "run")
expected = os.environ.get("N_AGENT_E2E_EXPECTED_REPORT_DIR", "")
if expected and not spec.get("skip_report"):
    d = pathlib.Path(expected)
    if spec.get("escape_dir"):
        # 路径越界模拟：把报告写到本轮登记目录之外，并从日志声明该路径
        d = pathlib.Path(spec["escape_dir"])
    if spec.get("leak_secrets"):
        # 敏感标记注入（AC01）：凭证格式敏感标记进入 stdout/stderr，持久化
        # 日志必须经脱敏管道后无泄漏
        print("Authorization: Bearer SENTINELSECRET123")
        print("api_key=SENTINELSECRET123&x=1", file=sys.stderr)
    d.mkdir(parents=True, exist_ok=True)
    exit_code = spec.get("exit", 0)
    if spec.get("garbage_report"):
        (d / "report.json").write_text("not-json", encoding="utf-8")
    else:
        freeze_suite = spec.get("freeze_suite", suite)
        report_run_id = spec.get("report_run_id", run_id)
        status = spec.get("status", "PASS")
        blocked = bool(spec.get("blocked"))
        # 套件默认检查项：评估套件带原三项（三元对账/实验/未采样迟到边界）、
        # 对账套件带线上会话对账，与真实套件冻结清单同构（T12 入口清单校验）
        extra_ids = {
            "evaluation_e2e": ["recon-ledger-results", "experiment-replay",
                               "unlinked-real-run-projection"],
            "evaluation_reconciliation": ["online-session-reconciliation"],
        }.get(suite, [])
        omit = set(spec.get("omit_checks") or [])
        if blocked:
            items = [{"check_id": suite + "-core", "required": True, "category": "功能",
                      "dependencies": ["dedicated-instance"],
                      "expected_skip": {"status": "SKIP", "reason": "dependency_missing"}}]
            status = "SKIP"
        else:
            items = spec.get("items") or [
                {"check_id": suite + "-core", "required": True, "category": "功能"}]
        items = items + [{"check_id": cid, "required": True, "category": "评估证据"}
                         for cid in extra_ids if cid not in omit]
        if blocked:
            for item in items[1:]:
                item["expected_skip"] = {"status": "SKIP", "reason": "dependency_missing"}
        (d / "items.json").write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        with open(d / "checklist.json", "w", encoding="utf-8") as fh:
            subprocess.run([sys.executable, pathlib.Path(script_dir) / "e2e_verdicts.py",
                            "freeze", "--suite", freeze_suite, "--run-id", report_run_id,
                            "--items", str(d / "items.json")], stdout=fh, check=True)
        checklist = json.loads((d / "checklist.json").read_text(encoding="utf-8"))
        if spec.get("tamper_digest"):
            checklist["digest"] = "0" * 64
        (d / "checklist.json").write_text(json.dumps(checklist, ensure_ascii=False), encoding="utf-8")
        if spec.get("tamper_entry_checklist"):
            entry_path = pathlib.Path(os.environ["N_AGENT_E2E_REPORT_DIR"]) / "entry-checklist.json"
            entry = json.loads(entry_path.read_text(encoding="utf-8"))
            entry["items"] = entry["items"][1:]
            entry_path.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
        reason = "dependency_missing" if blocked else (
            "" if status == "PASS" else "断言失败")
        records = [{"parent_run_id": run_id, "run_id": run_id,
                    "check_id": item["check_id"], "case_id": item["check_id"],
                    "attempt": 1, "status": status, "reason": reason,
                    "exit_code": exit_code, "target": {}}
                   for item in items]
        (d / "results.json").write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
        (d / "report.json").write_text(json.dumps(
            {"run_id": report_run_id, "suite": freeze_suite,
             "exit_code": spec.get("report_exit", exit_code), "cases": []},
            ensure_ascii=False), encoding="utf-8")
    print("REPORT_DIR %s" % d)
sys.exit(int(spec.get("exit", 0)))
PY
'''


def sched_sandbox(tmp_path):
    sandbox = wiring.WiringSandbox(tmp_path)
    sandbox.install_run_sh()
    for name in ("conversations", "artifacts", "otel_smoke", "evaluation_e2e",
                 "evaluation_reconciliation"):
        sandbox.write_script(name + ".sh", SCHED_STUB)
    return sandbox


def sched_run(sandbox, specs=None, extra_env=None, suite="all"):
    env = sandbox.env(containers=[[wiring.WIRING_CONTAINER, 8201]])
    if specs is not None:
        specs_path = sandbox.tmp / "suite-specs.json"
        specs_path.write_text(json.dumps(specs, ensure_ascii=False), encoding="utf-8")
        env["N_AGENT_E2E_SUITE_SPECS"] = str(specs_path)
    if extra_env:
        env.update(extra_env)
    return sandbox.run("run.sh", (suite,), env=env)


def sched_verdict(sandbox):
    report_dir, _ = sandbox.manifests()[0]
    blob = json.loads((report_dir / "verdict.json").read_text(encoding="utf-8"))
    return report_dir, blob


def sched_parent_report(report_dir):
    return json.loads((report_dir / "report.json").read_text(encoding="utf-8"))


def suite_invocations(sandbox):
    return [r["suite"] for r in sandbox.records() if "suite" in r]


# (a) 子项非零后独立检查继续：替换遇首个非零即 break 的旧循环
def test_scheduler_continues_after_subsuite_failure(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"conversations": {"status": "FAIL", "exit": 2}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    assert suite_invocations(sandbox) == [
        "conversations", "artifacts", "otel_smoke", "evaluation_e2e"], (
        "失败后必须继续调度后续独立检查")
    report_dir, blob = sched_verdict(sandbox)
    assert blob["e2e_verdict"] == "FAIL"
    assert any(failure["check_id"] == "conversations/conversations-core"
               for failure in blob["layers"]["e2e"]["failures"]), "失败记录必须保留"
    parent = sched_parent_report(report_dir)
    assert any(p.endswith("conversations-report/report.json") for p in parent["sources"])


# (b) all 仅两层 PASS 退出 0
def test_parent_exit_zero_only_when_both_layers_pass(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    result = sched_run(sandbox)
    assert result.returncode == 0, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert blob["delivery_verdict"] == "PASS" and blob["e2e_verdict"] == "PASS"


# (b)(e) 已声明依赖 BLOCKED 非零（契约退出码 3）保留阻断不升级 FAIL
def test_parent_blocked_exit_three_preserved_not_upgraded(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"evaluation_e2e": {"blocked": True, "exit": 3}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 3, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert blob["delivery_verdict"] == "BLOCKED" and blob["e2e_verdict"] == "BLOCKED"
    assert blob["layers"]["e2e"]["failures"] == []
    assert blob["layers"]["delivery"]["failures"] == []
    blockers = blob["layers"]["e2e"]["blockers"]
    assert blockers and blockers[0]["dependencies"] == ["dedicated-instance"]
    assert blob["dependencies"] == ["dedicated-instance"]
    assert blob["faults"] == []


# (c)(e) 退出码与重算 e2e verdict 不符 → 执行故障；伪造 BLOCKED 不通过
def test_child_exit_code_must_match_recomputed_verdict(tmp_path):
    sandbox = sched_sandbox(tmp_path / "zero-with-fail")
    specs = {"conversations": {"status": "FAIL", "exit": 0}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert any("退出码" in fault["detail"] for fault in blob["faults"])

    sandbox = sched_sandbox(tmp_path / "forged-blocked")
    specs = {"otel_smoke": {"status": "PASS", "exit": 3}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert blob["e2e_verdict"] == "FAIL"
    assert any("与重算 e2e verdict PASS 不符" in fault["detail"]
               for fault in blob["faults"])


# (d) 借用他套件报告：套件名不符拒绝绑定，missing-report 兜底保留
def test_binding_rejects_borrowed_suite_report(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"evaluation_e2e": {"freeze_suite": "conversations"}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    report_dir, blob = sched_verdict(sandbox)
    assert any("套件名不符" in fault["detail"] for fault in blob["faults"])
    assert (report_dir / "evaluation_e2e-missing" / "report.json").exists(), (
        "missing-report 兜底必须保留")
    parent = sched_parent_report(report_dir)
    assert not any("/evaluation_e2e-report/" in p for p in parent["sources"])


# (d) 清单摘要与内容不符拒绝绑定
def test_binding_rejects_tampered_checklist_digest(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"conversations": {"tamper_digest": True}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert any("摘要" in fault["detail"] for fault in blob["faults"])


# (d) 父子 run_id 校验：他轮报告拒绝绑定
def test_binding_rejects_foreign_run_id(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"conversations": {"report_run_id": "20260101-000000-ffffff"}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert any("run_id 与本轮不符" in fault["detail"] for fault in blob["faults"])


# (d) 路径越界：日志 REPORT_DIR 行不被信任，运行目录外报告不得绑定
def test_log_report_dir_line_not_trusted_and_escape_rejected(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    outside = sandbox.tmp / "outside-report"
    specs = {"otel_smoke": {"escape_dir": str(outside)}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    assert (outside / "report.json").exists(), "桩已把报告写到本轮登记目录之外"
    report_dir, blob = sched_verdict(sandbox)
    parent = sched_parent_report(report_dir)
    assert not any(str(outside) in p for p in parent["sources"]), (
        "运行目录外的报告不得绑定")
    assert (report_dir / "otel_smoke-missing" / "report.json").exists()
    assert any("绑定校验失败" in fault["detail"] for fault in blob["faults"])


# (e) 异常退出且无子报告：missing 兜底并另记执行故障
def test_abnormal_exit_without_report_is_execution_fault(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"conversations": {"exit": 130, "skip_report": True}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert blob["e2e_verdict"] == "FAIL"
    assert any("异常退出" in fault["detail"] for fault in blob["faults"])
    assert any("子清单缺失" in failure["reason"]
               for failure in blob["layers"]["e2e"]["failures"])


# (e) 日志写入失败（tee 段非零）另记执行故障
def test_log_write_failure_recorded_as_execution_fault(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    run_id = "20261223-100000-abc123"
    log_dir = sandbox.repo / "locals" / "e2e-reports" / run_id
    (log_dir / "conversations.log").mkdir(parents=True)
    result = sched_run(sandbox, extra_env={"N_AGENT_E2E_RUN_ID": run_id})
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert any("日志写入失败" in fault["detail"] for fault in blob["faults"])
    assert blob["e2e_verdict"] == "FAIL"


# (e) 子报告写失败（不可解析）另记执行故障
def test_garbage_report_is_execution_fault(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"conversations": {"garbage_report": True}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert any("子报告不可解析" in fault["detail"] for fault in blob["faults"])


# 补充验收：先落 incomplete，显式完成后原子发布；异常中断保留现场不发布
def test_incomplete_marker_until_atomic_publish(tmp_path):
    sandbox = sched_sandbox(tmp_path / "published")
    result = sched_run(sandbox)
    assert result.returncode == 0, result.stdout + result.stderr
    report_dir, _ = sched_verdict(sandbox)
    assert (report_dir / "report.json").exists()
    assert (report_dir / "result.md").exists()
    assert (report_dir / "verdict.json").exists()
    assert not (report_dir / "incomplete").exists()
    assert not (report_dir / ".finalizing").exists()

    sandbox = sched_sandbox(tmp_path / "interrupted")
    specs = {"conversations": {"kill_parent": True}}
    result = sched_run(sandbox, specs)
    assert result.returncode != 0
    report_dir, _ = sandbox.manifests()[0]
    assert (report_dir / "incomplete").exists(), "异常中断必须保留 incomplete 现场"
    assert not (report_dir / "report.json").exists(), "中断后不得发布最终报告"
    assert not (report_dir / "verdict.json").exists()


# (f) 父进程冻结总预算与绝对单调截止，派发传递剩余时间，子进程不得重置；
# 创建/消费水位查证由 T8/T9 在请求端接入（调度层仅提供契约环境）
def test_budget_and_deadline_contract_frozen_and_not_resettable(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"conversations": {"reset_deadline": True}}
    result = sched_run(sandbox, specs, extra_env={"N_AGENT_E2E_BUDGET_SECONDS": "7200"})
    assert result.returncode == 0, result.stdout + result.stderr
    envs = {r["suite_env"]["suite"]: r["suite_env"]
            for r in sandbox.records() if "suite_env" in r}
    assert set(envs) == {"conversations", "artifacts", "otel_smoke", "evaluation_e2e"}
    for entry in envs.values():
        assert entry["budget"] == "7200", "总预算必须为父进程冻结值"
    # 绝对单调截止对全部子套件一致：子进程重置不影响后续派发
    assert envs["conversations"]["deadline"] == envs["otel_smoke"]["deadline"]
    assert envs["conversations"]["deadline"] == envs["evaluation_e2e"]["deadline"]
    assert envs["conversations"]["deadline"] != "123456.0"
    remaining = [float(envs[name]["remaining"])
                 for name in ("conversations", "artifacts", "otel_smoke", "evaluation_e2e")]
    assert all(0 < value <= 7200 for value in remaining)
    assert remaining[-1] < remaining[0], "剩余时间随调度单调递减"


# ---------------------------------------------------------------------------
# T12：四入口清单冻结（AC16）、绑定校验函数（AC01）与脱敏管道（Error
# Handling）。绑定校验收敛到 result_report.validate_child_binding（run.sh
# 调 CLI 动作），脱敏收敛到 result_report.redact_secrets（tee 前管道）。
# ---------------------------------------------------------------------------

def make_child_dir(root, *, suite="conversations", run_id="run-1", exit_code=0,
                   check_id="case-1"):
    d = root / ("%s-report" % suite)
    d.mkdir(parents=True, exist_ok=True)
    items = [{"check_id": check_id, "required": True, "category": "对话"}]
    (d / "items.json").write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    checklist = verdicts.freeze_checklist(run_id, suite, items)
    (d / "checklist.json").write_text(json.dumps(checklist, ensure_ascii=False), encoding="utf-8")
    records = [{"parent_run_id": run_id, "run_id": run_id, "check_id": check_id,
                "case_id": check_id, "attempt": 1, "status": "PASS", "reason": "",
                "exit_code": exit_code, "target": {}}]
    (d / "results.json").write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
    (d / "report.json").write_text(json.dumps(
        {"run_id": run_id, "suite": suite, "exit_code": exit_code, "cases": []},
        ensure_ascii=False), encoding="utf-8")
    return d


def bind(child, suite="conversations", run_id="run-1", exit_code=0, bindings=None):
    return report.validate_child_binding(
        child, suite, run_id=run_id, expected_exit=exit_code,
        report_root=child.parent, bindings_path=bindings)


def test_redact_secrets_masks_credential_formats_and_keeps_plain_text():
    text = ("Authorization: Bearer SENTINELSECRET123\n"
            "api_key=SENTINELSECRET123&x=1\n"
            '{"api_key": "SENTINELSECRET123", "password": "hunter2"}\n'
            "token=SENTINELSECRET123\n"
            "POST /chat/sessions HTTP/1.1\n")
    out = report.redact_secrets(text)
    assert "SENTINELSECRET123" not in out
    assert "hunter2" not in out
    assert "[REDACTED]" in out
    # 非敏感内容保留：查询串其余参数、请求行、键名
    assert "x=1" in out
    assert "POST /chat/sessions HTTP/1.1" in out
    assert "api_key" in out


def test_binding_validation_accepts_consistent_child_report_and_records_binding(tmp_path):
    root = tmp_path / "run"
    child = make_child_dir(root)
    bindings = root / "bindings.jsonl"
    assert bind(child, bindings=bindings) is None
    lines = bindings.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["suite"] == "conversations"
    assert entry["dir"].endswith("conversations-report")


def test_binding_validation_rejects_foreign_run_id(tmp_path):
    child = make_child_dir(tmp_path / "run")
    reason = bind(child, run_id="20260101-000000-ffffff")
    assert reason is not None and "run_id" in reason


def test_binding_validation_rejects_tampered_checklist_digest(tmp_path):
    child = make_child_dir(tmp_path / "run")
    checklist = json.loads((child / "checklist.json").read_text(encoding="utf-8"))
    checklist["digest"] = "0" * 64
    (child / "checklist.json").write_text(
        json.dumps(checklist, ensure_ascii=False), encoding="utf-8")
    reason = bind(child)
    assert reason is not None and "摘要" in reason


def test_binding_validation_rejects_exit_code_mismatch(tmp_path):
    child = make_child_dir(tmp_path / "run", exit_code=0)
    reason = bind(child, exit_code=2)
    assert reason is not None and "退出码" in reason


def test_binding_validation_rejects_borrowed_suite_report(tmp_path):
    child = make_child_dir(tmp_path / "run", suite="otel-smoke")
    reason = bind(child, suite="conversations")
    assert reason is not None and "套件名" in reason


def test_binding_validation_rejects_duplicate_report_binding(tmp_path):
    root = tmp_path / "run"
    child = make_child_dir(root, suite="conversations")
    bindings = root / "bindings.jsonl"
    assert bind(child, suite="conversations", bindings=bindings) is None
    # 同一套件绑定第二个目录（重复报告注入）：拒绝
    other = make_child_dir(root / "other", suite="conversations")
    reason = bind(other, suite="conversations", bindings=bindings)
    assert reason is not None and "重复绑定" in reason
    # 同一目录重复绑定同一套件（同轮幂等重放）：允许
    assert bind(child, suite="conversations", bindings=bindings) is None
    lines = bindings.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2, "幂等重放不重复登记"


def test_binding_validation_rejects_escape_and_missing_artifacts(tmp_path):
    root = tmp_path / "run"
    outside = tmp_path / "outside"
    child = make_child_dir(outside)
    reason = report.validate_child_binding(
        child, "conversations", run_id="run-1", expected_exit=0,
        report_root=root, bindings_path=root / "bindings.jsonl")
    assert reason is not None and "越界" in reason
    reason = report.validate_child_binding(
        root / "nope", "conversations", run_id="run-1", expected_exit=0,
        report_root=root, bindings_path=root / "bindings.jsonl")
    assert reason is not None and "不存在" in reason
    child = make_child_dir(root)
    (child / "checklist.json").unlink()
    reason = bind(child)
    assert reason is not None and "子清单缺失" in reason
    child = make_child_dir(root)
    (child / "results.json").unlink()
    reason = bind(child)
    assert reason is not None and "子结果缺失" in reason


# (a) AC16：四入口清单分别冻结；前三者含原三项，仅 all-with-evaluation 与
# evaluation-reconciliation 含线上会话对账
ORIGINAL_THREE = ("evaluation-e2e/recon-ledger-results",
                  "evaluation-e2e/experiment-replay",
                  "evaluation-e2e/unlinked-real-run-projection")
RECON_CHECK = "evaluation_reconciliation/online-session-reconciliation"
ENTRY_SUITES = {
    "all": ("conversations", "artifacts", "otel_smoke", "evaluation_e2e"),
    "all-with-evaluation": ("conversations", "artifacts", "otel_smoke",
                            "evaluation_e2e", "evaluation_reconciliation"),
    "evaluation-e2e": ("evaluation_e2e",),
    "evaluation-reconciliation": ("evaluation_reconciliation",),
}


def entry_checklist(sandbox):
    report_dir, _ = sandbox.manifests()[0]
    doc = json.loads((report_dir / "entry-checklist.json").read_text(encoding="utf-8"))
    return report_dir, doc


@pytest.mark.parametrize("entry", ("all", "all-with-evaluation",
                                   "evaluation-e2e", "evaluation-reconciliation"))
def test_entry_checklist_frozen_per_entry(tmp_path, entry):
    sandbox = sched_sandbox(tmp_path / entry)
    result = sched_run(sandbox, suite=entry)
    assert result.returncode == 0, result.stdout + result.stderr
    _, doc = entry_checklist(sandbox)
    assert doc["digest"]
    assert doc["suite"] == entry
    ids = {item["check_id"] for item in doc["items"]}
    assert set(ENTRY_SUITES[entry]) <= ids, "入口清单必须冻结全部参与套件"
    if entry in ("all", "all-with-evaluation", "evaluation-e2e"):
        assert set(ORIGINAL_THREE) <= ids, "前三入口必须含原三项"
    else:
        assert not (set(ORIGINAL_THREE) & ids)
    if entry in ("all-with-evaluation", "evaluation-reconciliation"):
        assert RECON_CHECK in ids, "该入口必须含线上会话对账"
    else:
        assert RECON_CHECK not in ids


# (b) 清单缺失应有检查不能通过（AC16）：子套件冻结清单缺原三项 → 入口校验失败
def test_entry_missing_required_check_fails(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"evaluation_e2e": {"omit_checks": ["experiment-replay"]}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert blob["e2e_verdict"] == "FAIL"
    assert any("入口清单" in fault["detail"] for fault in blob["faults"])
    assert any("experiment-replay" in fault["detail"] for fault in blob["faults"])


# (b') 入口清单被篡改（删项不重算摘要）：摘要重算校验拒绝
def test_entry_checklist_tamper_fails(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"conversations": {"tamper_entry_checklist": True}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert blob["e2e_verdict"] == "FAIL"
    assert any("入口清单摘要" in fault["detail"] for fault in blob["faults"])


# (c') 绑定层退出码校验：子报告 exit_code 与实际退出码不符拒绝绑定
def test_binding_rejects_report_exit_code_mismatch(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"conversations": {"status": "PASS", "exit": 0, "report_exit": 3}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert any("退出码" in fault["detail"] for fault in blob["faults"])


# (d) 敏感标记注入：全部持久化日志与报告无泄漏（AC01）；脱敏先于 tee
def test_sensitive_markers_never_persisted(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"conversations": {"leak_secrets": True}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 0, result.stdout + result.stderr
    report_dir, _ = sched_verdict(sandbox)
    log = (report_dir / "conversations.log").read_text(encoding="utf-8")
    assert "SENTINELSECRET123" not in log, "凭证格式敏感标记不得进入持久化日志"
    assert "[REDACTED]" in log, "脱敏必须生效（占位符替换）"
    # 子报告同样不得泄漏敏感标记
    child = json.loads((report_dir / "conversations-report" / "report.json")
                       .read_text(encoding="utf-8"))
    assert "SENTINELSECRET123" not in json.dumps(child, ensure_ascii=False)


# 直跑入口（evaluation-e2e）delivery 判 NOT_EVALUATED（AC18：直跑不得宣布
# 本期通过），e2e PASS 时退出 0
def test_direct_entry_delivery_not_evaluated(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    result = sched_run(sandbox, suite="evaluation-e2e")
    assert result.returncode == 0, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert blob["delivery_verdict"] == "NOT_EVALUATED"
    assert blob["e2e_verdict"] == "PASS"
    assert blob["scope"] == "partial"


# ---------------------------------------------------------------------------
# T12 审阅修复：C1 三个直跑单套件入口（历史正式入口，usage 行保留）走同一
# 契约；I1 conversations 契约收口 exit_code 必须在 verdict 之后写入（与
# otel/artifacts 对齐），runner_rc=0 + verdict FAIL 时 report exit_code=2。
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("entry,expected_suite", (
    ("conversations", "conversations"),
    ("artifacts", "artifacts"),
    ("otel-smoke", "otel_smoke"),
))
def test_single_suite_entry_contract(tmp_path, entry, expected_suite):
    sandbox = sched_sandbox(tmp_path / entry)
    result = sched_run(sandbox, suite=entry)
    assert result.returncode == 0, result.stdout + result.stderr
    _, doc = entry_checklist(sandbox)
    assert doc["digest"] and doc["suite"] == entry
    ids = {item["check_id"] for item in doc["items"]}
    assert expected_suite in ids, "单套件入口必须冻结套件级必需项"
    _, blob = sched_verdict(sandbox)
    # 直跑未覆盖整期：delivery NOT_EVALUATED，不得宣布本期通过
    assert blob["delivery_verdict"] == "NOT_EVALUATED"
    assert blob["e2e_verdict"] == "PASS"


def _conversations_sandbox(tmp_path, report_state):
    """真实 conversations.sh 沙箱：docker 桩 + 预写 Runner 报告（编排契约
    收口逻辑端到端验证；Runner 执行由桩退出码承载，报告由测试预写）。"""
    sandbox = wiring.WiringSandbox(tmp_path)
    sandbox.install_scripts("conversations.sh", "environment.sh",
                            "e2e_isolation.py", "new_run_id.sh",
                            "e2e_verdicts.py", "result_report.py")
    dataset = sandbox.e2e / "conversations"
    dataset.mkdir(exist_ok=True)
    (dataset / "case-one.json").write_text(
        json.dumps({"id": "case-one", "schema_version": 1}), encoding="utf-8")
    expected = sandbox.repo / "locals" / "e2e-reports" / "conversations-report"
    expected.mkdir(parents=True)
    (expected / "report.json").write_text(
        json.dumps(report_state, ensure_ascii=False), encoding="utf-8")
    return sandbox, expected


def _run_conversations(sandbox, expected):
    mounts = [
        {"Type": "bind", "Source": str(sandbox.repo.resolve()),
         "Destination": "/workspace", "RW": True},
        {"Type": "bind", "Source": str((sandbox.repo / "locals").resolve()),
         "Destination": "/workspace/locals", "RW": True},
    ]
    fixture = sandbox.tmp / "inspect.json"
    fixture.write_text(json.dumps({"Name": "n-agent", "Mounts": mounts}),
                       encoding="utf-8")
    env = sandbox.env(containers=[[wiring.WIRING_CONTAINER, 8201]],
                      mounts=mounts)
    env["DOCKER_STUB_INSPECT"] = str(fixture)
    env["N_AGENT_E2E_RUN_ID"] = "20261223-120000-abc123"
    env["N_AGENT_E2E_EXPECTED_REPORT_DIR"] = str(expected)
    return sandbox.run("conversations.sh", (), env=env)


def test_conversations_finalize_exit_code_follows_verdict(tmp_path):
    # runner_rc=0 + 用例 FAIL：verdict FAIL → final_rc=2，report.json 的
    # exit_code 必须等于 2（绑定校验一致，真实子报告不得被丢弃换 missing）
    sandbox, expected = _conversations_sandbox(tmp_path, {
        "run_id": "20261223-120000-abc123", "cases": [
            {"id": "case-one", "verdict": "FAIL", "reason": "断言失败",
             "attempt_count": 1}],
        "summary": {"total": 1, "passed": 0, "failed": 1},
        "cleanup": {"kept": False, "deleted": [], "failed": [],
                    "exemptions": []}})
    result = _run_conversations(sandbox, expected)
    assert result.returncode == 2, result.stdout + result.stderr
    report_doc = json.loads((expected / "report.json").read_text(encoding="utf-8"))
    assert report_doc["exit_code"] == 2, "exit_code 必须随 verdict 收口写入"
    assert (expected / "results.json").exists()
    assert (expected / "suite-verdict.json").exists()
    checklist = json.loads((expected / "checklist.json").read_text(encoding="utf-8"))
    assert checklist["suite"] == "conversations"
    assert {i["check_id"] for i in checklist["items"]} >= {"case-one", "suite-cleanup"}
    reason = report.validate_child_binding(
        expected, "conversations", run_id="20261223-120000-abc123",
        expected_exit=2, report_root=expected)
    assert reason is None, "真实子报告必须通过绑定校验"


def test_conversations_finalize_all_pass_exit_zero(tmp_path):
    sandbox, expected = _conversations_sandbox(tmp_path, {
        "run_id": "20261223-120000-abc123", "cases": [
            {"id": "case-one", "verdict": "PASS", "reason": "",
             "attempt_count": 1}],
        "summary": {"total": 1, "passed": 1, "failed": 0},
        "cleanup": {"kept": False, "deleted": [], "failed": [],
                    "exemptions": []}})
    result = _run_conversations(sandbox, expected)
    assert result.returncode == 0, result.stdout + result.stderr
    report_doc = json.loads((expected / "report.json").read_text(encoding="utf-8"))
    assert report_doc["exit_code"] == 0
    reason = report.validate_child_binding(
        expected, "conversations", run_id="20261223-120000-abc123",
        expected_exit=0, report_root=expected)
    assert reason is None


def test_recompute_parent_suite_defaults_to_all_without_env():
    out = verdicts.recompute_parent("all-1", [])
    assert out["suite"] == "all"


def test_recompute_parent_suite_uses_parent_suite_env(monkeypatch):
    # Minor 3：父层合成 checklist suite 硬编码 "all" → PARENT_SUITE 环境变量
    # 或等价透传（run.sh 调用处传真实套件名），直跑 verdict.json suite 真实；
    # 判定语义不动。
    monkeypatch.setenv("PARENT_SUITE", "evaluation-e2e")
    out = verdicts.recompute_parent("all-1", [])
    assert out["suite"] == "evaluation-e2e"
