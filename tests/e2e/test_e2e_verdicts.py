"""单层判定引擎（e2e_verdicts）行为锁定。

覆盖 spec 第 8 节与 Data Model 约定：单一 verdict 优先级（FAIL > BLOCKED >
PASS）、参与规则（profile 未选/out_of_scope 不参与）、必需总数恒等、冻结
清单生成（拒绝携带已废除 layer 字段）、同键幂等与异载荷冲突、左连接计数、
覆盖口径（0 有效、布尔/NaN/域外数值非法、零分母 null、正式资格覆盖、
diagnostic_macro_value）与父层重算。
"""
import importlib.util
import json
import subprocess
from functools import cache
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
    item = {"check_id": check_id, "profile": None, "required": True,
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


def test_engine_v3_all_pass_single_verdict_with_flat_counters():
    items = [make_item("a"), make_item("b")]
    records = [make_result("a"), make_result("b")]
    out = evaluate(items, records)
    assert out["verdict"] == "PASS"
    assert out["schema_version"] == verdicts.SCHEMA_VERSION == 3
    assert out["required_total"] == 2
    assert out["required_total"] == out["passed"] + out["failed"] + out["blocked"]
    assert out["failures"] == [] and out["blockers"] == []
    # 单层输出 blob 形状：无 delivery_verdict/e2e_verdict/layers/scope
    for key in ("delivery_verdict", "e2e_verdict", "layers", "scope"):
        assert key not in out, key


def test_engine_v3_single_check_fail():
    out = evaluate([make_item("bad")],
                   [make_result("bad", status="FAIL", reason="断言失败")])
    assert out["verdict"] == "FAIL"
    assert out["failed"] == 1 and out["passed"] == 0 and out["blocked"] == 0
    assert out["failures"][0]["check_id"] == "bad"
    assert "断言失败" in out["failures"][0]["reason"]


def test_engine_v3_dependency_missing_skip_blocks_without_failures():
    items = [make_item("ok"),
             make_item("dep", dependencies=["dedicated-instance"],
                       expected_skip={"status": "SKIP", "reason": "dependency_missing"})]
    records = [make_result("ok"),
               make_result("dep", status="SKIP", reason="dependency_missing")]
    out = evaluate(items, records)
    assert out["verdict"] == "BLOCKED"
    assert out["failed"] == 0 and out["blocked"] == 1 and out["passed"] == 1
    assert out["failures"] == []
    assert out["blockers"][0]["check_id"] == "dep"
    assert out["blockers"][0]["dependencies"] == ["dedicated-instance"]
    assert "dedicated-instance" in out["dependencies"]


def test_engine_v3_any_actual_failure_takes_priority_over_blocked():
    # 失败与阻断并存：FAIL 优先，计数恒等式仍成立
    items = [make_item("ok"),
             make_item("dep", expected_skip={"status": "SKIP", "reason": "dependency_missing"}),
             make_item("bad")]
    records = [make_result("ok"),
               make_result("dep", status="SKIP", reason="dependency_missing"),
               make_result("bad", status="FAIL", reason="断言失败")]
    out = evaluate(items, records)
    assert out["verdict"] == "FAIL"
    assert out["failed"] == 1 and out["blocked"] == 1 and out["passed"] == 1
    assert out["required_total"] == out["passed"] + out["failed"] + out["blocked"]


def test_engine_v3_expected_skip_only_matches_declared_status_and_reason():
    out = evaluate(
        [make_item("dep", expected_skip={"status": "SKIP", "reason": "dependency_missing"})],
        [make_result("dep", status="SKIP", reason="profile_not_selected")])
    assert out["verdict"] == "FAIL"
    assert "预期外跳过" in out["failures"][0]["reason"]


def test_engine_v3_missing_result_counts_as_failure_and_missing_required():
    # 缺行（左连接缺失）计失败且 missing_required +1
    out = evaluate([make_item("ghost")], [])
    assert out["verdict"] == "FAIL"
    assert out["missing_required"] == 1
    failure = out["failures"][0]
    assert failure["check_id"] == "ghost"
    assert "缺失" in failure["reason"]


def test_engine_v3_empty_checklist_and_zero_required_items_fail():
    out = evaluate([], [])
    assert out["verdict"] == "FAIL"
    # 全部排除（out_of_scope）后零必需项同样 fail-closed 不得通过
    out = evaluate([make_item("old", out_of_scope=True)], [])
    assert out["verdict"] == "FAIL"
    with pytest.raises(ValueError):
        verdicts.freeze_checklist("run-1", "all", [])


def test_engine_v3_optional_check_not_passed_fails_and_counts_optional_not_run():
    items = [make_item("core"),
             make_item("vision", profile="vision-real", required=False)]
    records = [make_result("core")]
    # 未选择：不参与，不影响判定
    out = evaluate(items, records, selected_profiles={"default"})
    assert out["verdict"] == "PASS"
    assert out["optional_not_run"] == 0
    # 主动选择即必验：选中后缺失结果按失败处理，且可选未执行 +1
    out = evaluate(items, records, selected_profiles={"default", "vision-real"})
    assert out["verdict"] == "FAIL"
    assert out["optional_not_run"] == 1
    assert "可选检查" in out["failures"][0]["reason"]
    # 可选未通过写 failures，不额外增加 failed 计数
    out = evaluate(items, records + [make_result("vision", status="FAIL", reason="断言失败")],
                   selected_profiles={"default", "vision-real"})
    assert out["verdict"] == "FAIL"
    assert out["optional_not_run"] == 1
    assert out["failed"] == 0


def test_engine_v3_pass_requires_all_required_passed_and_no_run_faults():
    items = [make_item("a"), make_item("b")]
    records = [make_result("a"), make_result("b")]
    out = evaluate(items, records)
    assert out["verdict"] == "PASS"
    for fault_class in ("safety", "cleanup", "report"):
        out = evaluate(items, records, faults=[{"class": fault_class, "detail": fault_class}])
        assert out["verdict"] == "FAIL"
        assert out["failed"] == 0, "运行故障单独记录，不额外增加 failed 计数"


def test_engine_v3_deferred_required_items_participate_and_count_missing_required():
    # 原延期项（layer=e2e）在单层判定中一律参与：计入必需计数，依赖进入
    # dependencies；阻断与缺行计入 missing_required，普通失败不计
    items = [make_item("core"),
             make_item("dedicated", dependencies=["dedicated-instance"], ac_ref="AC06",
                       expected_skip={"status": "SKIP", "reason": "dependency_missing"})]
    records = [make_result("core"),
               make_result("dedicated", status="SKIP", reason="dependency_missing")]
    out = evaluate(items, records)
    assert out["verdict"] == "BLOCKED"
    assert out["required_total"] == 2
    assert out["blocked"] == 1 and out["passed"] == 1
    assert out["missing_required"] == 1
    assert "dedicated-instance" in out["dependencies"]
    # 缺行（延期项无任何结果记录）同样计入 missing_required
    out = evaluate(items, [make_result("core")])
    assert out["verdict"] == "FAIL"
    assert out["missing_required"] == 1
    # 普通失败不计入 missing_required
    out = evaluate([make_item("bad")], [make_result("bad", status="FAIL", reason="断言失败")])
    assert out["missing_required"] == 0


def test_engine_v3_deferred_items_count_into_category_identity_and_retry_stats():
    # 原延期项现在计入运行级统计：分类、用例/运行/任务身份去重与重试数
    items = [make_item("core"),
             make_item("deferred", category="质量断言", ac_ref="AC06")]
    records = [make_result("core", run_id="run-a", case_id="case-1", task_id="task-1"),
               make_result("deferred", run_id="run-b", case_id="case-2", task_id="task-2",
                           attempt=2)]
    out = evaluate(items, records)
    assert out["verdict"] == "PASS"
    assert out["counts"]["categories"]["质量断言"]["total"] == 1
    assert out["counts"]["categories"]["质量断言"]["passed"] == 1
    assert out["counts"]["cases"] == 2
    assert out["counts"]["runs"] == 2
    assert out["counts"]["tasks"] == 2
    assert out["counts"]["retries"] == 1


def test_engine_v3_duplicate_records_idempotent_counted_once():
    base = make_result("c1")
    out = evaluate([make_item("c1")], [base, dict(base)])
    assert out["conflicts"] == []
    assert out["verdict"] == "PASS"
    assert out["required_total"] == 1 and out["passed"] == 1


def test_engine_v3_same_key_different_payload_conflicts_fail():
    # 同键异载荷：conflicts 非空且判 FAIL；冲突只判 FAIL，不膨胀 failed 计数
    base = make_result("c1")
    conflicting = dict(base, reason="不同载荷")
    out = evaluate([make_item("c1")], [base, conflicting])
    assert len(out["conflicts"]) == 1
    assert out["verdict"] == "FAIL"
    assert out["failed"] == 0 and out["passed"] == 1, "冲突不膨胀 failed 计数"


def test_engine_v3_must_score_requires_legal_value_and_zero_is_legal():
    # T19 评分保险丝：must_score 检查 PASS 记录需合法分值与有效评分数值证据
    # （0 均为合法/有效值；布尔伪数不是合法分值）
    items = [make_item("gate", must_score=True, metrics=["agent.task_success"],
                       category="质量断言")]
    evidence = [{"metric": "agent.task_success", "value": 0, "eligible": True}]
    out = evaluate(items, [make_result("gate")])
    assert out["verdict"] == "FAIL"
    assert "must_score" in out["failures"][0]["reason"]
    out = evaluate(items, [make_result("gate", score=0, metrics=evidence)])
    assert out["verdict"] == "PASS"
    out = evaluate(items, [make_result("gate", score=None, metrics=evidence)])
    assert out["verdict"] == "FAIL"
    out = evaluate(items, [make_result("gate", score=True, metrics=evidence)])
    assert out["verdict"] == "FAIL"


def test_engine_v3_declared_metric_missing_valid_evidence_fails():
    # 声明必需指标的必需检查，PASS 记录缺有效数值证据判失败；eligible=false
    # 是诚实证据不判缺证；声明指标数值域外值（如 1.5）不构成有效证据
    items = [make_item("m", metrics=["agent.answer_relevance"], category="质量断言")]
    bad_evidence = (
        {"metric": "agent.answer_relevance", "value": None, "eligible": True},
        {"metric": "agent.answer_relevance", "value": 1.5, "eligible": True},
        {"metric": "agent.answer_relevance", "value": 0.8, "eligible": "yes"},
        {"metric": "agent.answer_relevance", "value": 0.8},
    )
    for entry in bad_evidence:
        out = evaluate(items, [make_result("m", metrics=[entry])])
        assert out["verdict"] == "FAIL", entry
    out = evaluate(items, [make_result("m", metrics=[
        {"metric": "agent.answer_relevance", "value": 0.8, "eligible": False}])])
    assert out["verdict"] == "PASS"


def test_engine_v3_aggregate_coverage_dead_field_fuse():
    # 聚合保险丝：declared>0 且 filled=0 时不得 PASS，追加单一 <coverage> 失败；
    # 保险丝不膨胀 failed 计数（failed 只来自检查本身，保险丝失败仅进 failures）
    items = [make_item("m", metrics=["a"], category="质量断言")]
    out = evaluate(items, [make_result(
        "m", metrics=[{"metric": "a", "value": None, "eligible": True}])])
    assert out["verdict"] == "FAIL"
    assert any(f["check_id"] == "<coverage>" for f in out["failures"])
    assert out["failed"] == 1, "保险丝失败来自检查本身，不额外膨胀 failed"
    assert len([f for f in out["failures"] if f["check_id"] == "<coverage>"]) == 1
    out = evaluate(items, [make_result(
        "m", metrics=[{"metric": "a", "value": 0, "eligible": True}])])
    assert out["verdict"] == "PASS"
    assert not any(f["check_id"] == "<coverage>" for f in out["failures"])


def test_engine_v3_digest_binding_guard_requires_digests_on_pass_records():
    # Minor-3（按 T19 保险丝同模式）：requires_digest 检查（T16 六项经
    # run_local_pytest_checks）的 PASS 记录须携带非空 target.app_digest/
    # tests_digest 绑定本轮代码版本，缺失判 failed
    items = [make_item("local-check", requires_digest=True, category="质量断言")]
    out = evaluate(items, [make_result("local-check")])
    assert out["verdict"] == "FAIL"
    reason = out["failures"][0]["reason"]
    assert "app_digest" in reason and "tests_digest" in reason


def test_engine_v3_digest_binding_guard_rejects_empty_or_partial_digests():
    items = [make_item("local-check", requires_digest=True, category="质量断言")]
    for target in ({"app_digest": "", "tests_digest": None},
                   {"app_digest": "a" * 64},
                   {"app_digest": "  ", "tests_digest": "b" * 64}):
        out = evaluate(items, [make_result("local-check", target=target)])
        assert out["verdict"] == "FAIL", target
        assert "缺少代码摘要绑定" in out["failures"][0]["reason"]


def test_engine_v3_digest_binding_guard_passes_with_complete_digests():
    items = [make_item("local-check", requires_digest=True, category="质量断言")]
    out = evaluate(items, [make_result("local-check", target={
        "app_digest": "a" * 64, "tests_digest": "b" * 64})])
    assert out["verdict"] == "PASS"


def test_engine_v3_digest_binding_guard_scoped_to_declared_items_only():
    # 未声明 requires_digest 的检查（直跑 shell 检查等 target 无摘要）不受
    # 影响——判定层按清单项声明启用守卫，不按 check_id 集合或 target 存在
    # 性自证，避免误伤
    items = [make_item("shell-check")]
    out = evaluate(items, [make_result("shell-check", target={})])
    assert out["verdict"] == "PASS"


def test_engine_v3_digest_binding_guard_does_not_override_fail_priority():
    items = [make_item("local-check", requires_digest=True, category="质量断言")]
    out = evaluate(items, [make_result("local-check", status="FAIL",
                                       reason="断言失败")])
    assert out["verdict"] == "FAIL"
    assert "断言失败" in out["failures"][0]["reason"]


def test_engine_v3_retries_do_not_expand_denominator_or_erase_final_state():
    records = [make_result("c1", attempt=1, status="FAIL"),
               make_result("c1", attempt=2, status="PASS")]
    out = evaluate([make_item("c1")], records)
    assert out["required_total"] == 1 and out["passed"] == 1 and out["failed"] == 0
    assert out["verdict"] == "PASS"
    assert out["counts"]["retries"] == 1


def test_engine_v3_counts_by_category_and_identity_dimensions():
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


def test_engine_v3_metric_coverage_counts_zero_as_valid_value_and_rejects_bool():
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
        assert out["verdict"] == "FAIL", bad
        assert out["coverage"]["metric_coverage"]["filled"] == 1, bad


def test_engine_v3_metric_coverage_missing_slot_and_zero_denominator_null():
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


def test_engine_v3_formal_eligibility_coverage_excludes_ineligible_sources():
    items = [make_item("m1", metrics=["a"], category="质量断言")]
    records = [make_result("m1", metrics=[{"metric": "a", "value": 0.9, "eligible": False}])]
    out = evaluate(items, records)
    assert out["coverage"]["metric_coverage"]["value"] == 1.0
    assert out["coverage"]["formal_eligibility_coverage"]["value"] == 0.0


def test_engine_v3_negative_and_expected_skip_do_not_add_positive_coverage():
    items = [make_item("neg", negative=True, metrics=["a"], category="质量断言"),
             make_item("dep", metrics=["b"], category="质量断言",
                       expected_skip={"status": "SKIP", "reason": "dependency_missing"})]
    records = [make_result("neg", metrics=[{"metric": "a", "value": 1, "eligible": True}]),
               make_result("dep", status="SKIP", reason="dependency_missing")]
    out = evaluate(items, records)
    coverage = out["coverage"]["metric_coverage"]
    assert coverage["declared"] == 0
    assert coverage["value"] is None


def test_engine_v3_macro_value_null_when_partial_with_diagnostic_value():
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


def test_engine_v3_profile_unselected_not_participating_and_none_admits_all():
    items = [make_item("core"),
             make_item("vision", profile="vision-real")]
    records = [make_result("core"), make_result("vision")]
    # 未传 selected_profiles：全部参与
    out = evaluate(items, records)
    assert out["verdict"] == "PASS"
    assert out["required_total"] == 2
    # 未选中：该项不参与
    out = evaluate(items, records, selected_profiles={"default"})
    assert out["verdict"] == "PASS"
    assert out["required_total"] == 1


def test_engine_v3_empty_selected_profiles_admits_only_profile_free_items():
    # selected_profiles 传空集合：仅无 profile 声明的项参与
    items = [make_item("core"),
             make_item("vision", profile="vision-real")]
    records = [make_result("core"), make_result("vision")]
    out = evaluate(items, records, selected_profiles=set())
    assert out["verdict"] == "PASS"
    assert out["required_total"] == 1


def test_engine_v3_out_of_scope_items_are_excluded():
    items = [make_item("core"), make_item("old", out_of_scope=True)]
    out = evaluate(items, [make_result("core")])
    assert out["verdict"] == "PASS"
    assert out["required_total"] == 1


def test_engine_v3_faults_input_fail_closed_for_non_list_payload():
    out = evaluate([make_item("c1")], [make_result("c1")],
                   faults={"class": "cleanup", "detail": "清理失败"})
    assert out["verdict"] == "FAIL"
    assert out["faults"][0]["class"] == "cleanup"
    out = evaluate([make_item("c1")], [make_result("c1")], faults=["清理失败"])
    assert out["verdict"] == "FAIL"
    assert out["faults"][0]["class"] == "unknown"
    assert evaluate([make_item("c1")], [make_result("c1")], faults=[])["verdict"] == "PASS"


def test_engine_v3_freeze_checklist_freezes_items_with_digest_and_versions():
    items = [make_item("c1", resource="kb-index", version="kb-smoke-corpus-r1")]
    doc = verdicts.freeze_checklist("run-1", "all", items)
    assert doc["schema_version"] == verdicts.SCHEMA_VERSION
    assert doc["items"][0]["version"] == "kb-smoke-corpus-r1"
    digest = doc["digest"]
    assert verdicts.freeze_checklist("run-1", "all", items)["digest"] == digest
    changed = verdicts.freeze_checklist(
        "run-1", "all", [make_item("c1", resource="kb-index", version="kb-smoke-corpus-r2")])
    assert changed["digest"] != digest


def test_engine_v3_freeze_rejects_layer_field_fail_closed():
    # v3 单层判定：清单项携带已废除 layer 字段直接拒绝（fail-closed）
    with pytest.raises(ValueError):
        verdicts.freeze_checklist("run-1", "all", [make_item("c1", layer="both")])
    with pytest.raises(ValueError):
        verdicts.freeze_checklist("run-1", "all", [make_item("c1", layer="e2e")])


def test_engine_v3_freeze_checklist_rejects_duplicate_check_ids_and_missing_fields():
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


def test_engine_v3_freeze_digest_covers_extra_declarations():
    items = [make_item("c1")]
    base = verdicts.freeze_checklist("run-1", "all", items)
    with_extra = verdicts.freeze_checklist("run-1", "all", items, extra={"deferred": ["D135"]})
    assert with_extra["digest"] != base["digest"]
    assert verdicts.freeze_checklist("run-1", "all", items,
                                     extra={"deferred": ["D135"]})["digest"] == with_extra["digest"]


def test_engine_v3_record_evidence_and_timing_fields_flow_through_verdicts():
    records = [make_result("c1", exit_code=0, evidence=["report.json#kb"],
                           started_at="2026-12-22T22:00:00+08:00",
                           deadline_at="2026-12-22T23:00:00+08:00",
                           retries=1, attempt=2, status="PASS")]
    out = evaluate([make_item("c1")], records)
    assert out["verdict"] == "PASS"
    assert out["counts"]["retries"] == 1
    # 证据/时间等载荷字段参与同键幂等与冲突判定
    deduped, conflicts = verdicts.dedupe_records([records[0], dict(records[0])])
    assert len(deduped) == 1 and conflicts == []
    altered = dict(records[0], evidence=["report.json#other"])
    _, conflicts = verdicts.dedupe_records([records[0], altered])
    assert len(conflicts) == 1


def test_engine_v3_recompute_parent_from_frozen_child_checklists():
    core = {"run_id": "child-1", "suite": "conversations",
            "checklist": verdicts.freeze_checklist("child-1", "conversations", [make_item("core")]),
            "results": [make_result("core", run_id="child-1")]}
    deferred = {"run_id": "child-2", "suite": "evaluation-e2e",
                "checklist": verdicts.freeze_checklist("child-2", "evaluation-e2e", [
                    make_item("dedicated", dependencies=["dedicated-instance"],
                              expected_skip={"status": "SKIP", "reason": "dependency_missing"})]),
                "results": [make_result("dedicated", run_id="child-2", status="SKIP",
                                        reason="dependency_missing")]}
    out = verdicts.recompute_parent("all-1", [core, deferred])
    assert out["verdict"] == "BLOCKED"
    assert out["required_total"] == 2
    failing = {"run_id": "child-3", "suite": "otel-e2e",
               "checklist": verdicts.freeze_checklist("child-3", "otel-e2e", [make_item("bad")]),
               "results": [make_result("bad", run_id="child-3", status="FAIL")]}
    out = verdicts.recompute_parent("all-1", [core, failing])
    assert out["verdict"] == "FAIL"
    # 缺失子清单：缺失失败，父层不得凭空通过
    out = verdicts.recompute_parent("all-1", [])
    assert out["verdict"] == "FAIL"


def test_engine_v3_recompute_parent_same_named_checks_prefixed_no_conflict():
    # 同名子检查经 suite 前缀重命名后不冲突，全部计入必需计数
    a = {"run_id": "child-1", "suite": "conversations",
         "checklist": verdicts.freeze_checklist("child-1", "conversations", [make_item("core")]),
         "results": [make_result("core", run_id="child-1")]}
    b = {"run_id": "child-2", "suite": "artifacts",
         "checklist": verdicts.freeze_checklist("child-2", "artifacts", [make_item("core")]),
         "results": [make_result("core", run_id="child-2")]}
    out = verdicts.recompute_parent("all-1", [a, b])
    assert out["verdict"] == "PASS"
    assert out["conflicts"] == []
    assert out["required_total"] == 2


def test_engine_v3_recompute_parent_missing_child_checklist_fails_run():
    ok = {"run_id": "child-1", "suite": "conversations",
          "checklist": verdicts.freeze_checklist("child-1", "conversations", [make_item("core")]),
          "results": [make_result("core", run_id="child-1")]}
    # 子清单缺失：注入合成失败项，父层不得静默丢弃后判通过
    broken = {"run_id": "child-2", "suite": "evaluation-e2e"}
    out = verdicts.recompute_parent("all-1", [ok, broken])
    assert out["verdict"] == "FAIL"
    assert any("子清单缺失" in failure["reason"] for failure in out["failures"])
    # items 为空或损坏的子清单同样不得通过
    empty = {"run_id": "child-3", "suite": "otel-e2e",
             "checklist": {"run_id": "child-3", "suite": "otel-e2e", "items": []}}
    out = verdicts.recompute_parent("all-1", [ok, empty])
    assert out["verdict"] == "FAIL"


def test_engine_v3_recompute_parent_suite_defaults_to_all_without_env():
    out = verdicts.recompute_parent("all-1", [])
    assert out["suite"] == "all"


def test_engine_v3_recompute_parent_suite_uses_parent_suite_env(monkeypatch):
    # Minor 3：父层合成 checklist suite 硬编码 "all" → PARENT_SUITE 环境变量
    # 或等价透传（run.sh 调用处传真实套件名），直跑 verdict.json suite 真实；
    # 判定语义不动。
    monkeypatch.setenv("PARENT_SUITE", "evaluation-e2e")
    out = verdicts.recompute_parent("all-1", [])
    assert out["suite"] == "evaluation-e2e"


def test_engine_v3_cli_exit_codes_map_verdict_and_reject_old_scope(tmp_path):
    tool = str(Path(__file__).with_name("e2e_verdicts.py"))
    checklist = tmp_path / "checklist.json"
    checklist.write_text(json.dumps(
        {"run_id": "all-1", "suite": "all", "items": [make_item("core")]}, ensure_ascii=False),
        encoding="utf-8")
    results = tmp_path / "results.json"
    results.write_text(json.dumps([make_result("core")]), encoding="utf-8")
    # PASS -> 0
    done = subprocess.run(["python3", tool, "evaluate", "--checklist", str(checklist),
                           "--results", str(results)], text=True, capture_output=True)
    assert done.returncode == 0, done.stderr
    blob = json.loads(done.stdout)
    assert blob["verdict"] == "PASS"
    assert blob["schema_version"] == verdicts.SCHEMA_VERSION == 3
    # BLOCKED -> 3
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
    # FAIL -> 2
    failed_results = tmp_path / "results-failed.json"
    failed_results.write_text(json.dumps(
        [make_result("core", status="FAIL")]), encoding="utf-8")
    done = subprocess.run(["python3", tool, "evaluate", "--checklist", str(checklist),
                           "--results", str(failed_results)], text=True, capture_output=True)
    assert done.returncode == 2, done.stdout + done.stderr
    # 旧 --scope 参数已废除：拒绝并返回 2
    done = subprocess.run(["python3", tool, "evaluate", "--checklist", str(checklist),
                           "--results", str(results), "--scope", "partial"],
                          text=True, capture_output=True)
    assert done.returncode == 2, done.stdout + done.stderr


def test_engine_v3_cli_freeze_prints_digest_and_rejects_empty_list(tmp_path):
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


def verdict_blob(**overrides):
    """v3 单层判定样例（结构以 e2e_verdicts.evaluate 输出为准），供报告渲染
    与终端用例消费（result_report.apply_verdict 白名单平铺到报告顶层）。"""
    blob = {
        "schema_version": 3, "run_id": "all-1", "suite": "all",
        "verdict": "BLOCKED",
        "required_total": 19, "passed": 18, "failed": 0, "blocked": 1,
        "failures": [],
        "blockers": [{"check_id": "dedicated-vision",
                      "reason": "必需依赖缺失: dedicated-instance",
                      "dependencies": ["dedicated-instance"]}],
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


def test_report_v3_report_json_preserves_extended_check_fields(tmp_path):
    state = report.new_evaluation_report("eval-1")
    state["cases"][0].update({
        "check_id": "reconciliation", "profile": "default",
        "dependencies": [], "ac_ref": "AC11", "expected": "3 条对账会话",
        "actual": "3 条对账会话", "reason": "", "verdict": "PASS", "attempt": 1})
    report.finish(state, "", 0)
    report.write_report(tmp_path, state)
    saved = json.loads((tmp_path / "report.json").read_text())
    case = saved["cases"][0]
    for key in ("check_id", "profile", "dependencies", "ac_ref",
                "expected", "actual", "reason", "verdict", "attempt"):
        assert key in case, key
    assert saved["schema_version"] == report.SCHEMA_VERSION == 3


def test_report_v3_new_reports_carry_schema_version():
    assert report.SCHEMA_VERSION == 3
    assert report.new_report("r")["schema_version"] == report.SCHEMA_VERSION
    assert report.new_checks_report("r", ["artifacts"])["schema_version"] == report.SCHEMA_VERSION
    assert report.new_evaluation_report("r")["schema_version"] == report.SCHEMA_VERSION


def test_report_v3_old_report_json_renders_unchanged_without_verdict_claims(tmp_path):
    old = {"run_id": "legacy", "suite": "otel-e2e", "exit_code": 0, "cases": [
        {"category": "OTel", "id": "good", "name": "成功", "result": "PASS",
         "trace_id": None, "trace_url": None, "reason": ""}]}
    report.write_report(tmp_path, old)
    markdown = (tmp_path / "result.md").read_text()
    # 历史缺字段显示未知：不渲染判定结论块，也不虚构任何 PASS 判定或覆盖
    assert "判定：" not in markdown
    assert "双层判定" not in markdown
    assert "本期交付" not in markdown and "完整 E2E" not in markdown
    assert "应评指标覆盖" not in markdown
    assert "### 检查明细" not in markdown
    assert "| OTel | 成功 | PASS | 无 | 无 |" in markdown


def test_report_v3_verdict_block_shows_single_verdict_with_blockers_and_coverage(tmp_path):
    state = report.new_evaluation_report("eval-1")
    report.finish(state, "", 0)
    report.apply_verdict(state, verdict_blob())
    report.write_report(tmp_path, state)
    markdown = (tmp_path / "result.md").read_text()
    # v3 渲染收缩：无双层首屏，单一结论块在结果汇总节（另列于用例统计表后）
    assert "## 双层判定" not in markdown
    assert "| 双层判定 |" not in markdown
    summary = markdown.split("## 结果详情")[0]
    assert "判定：BLOCKED" in summary
    assert "必需" not in summary and "阻断 1" not in summary, (
        "判定结论行不附检查项计数（结果展示只使用测试用例一个口径）")
    assert "阻断原因" not in summary and "依赖清单" not in summary, (
        "结果汇总只保留单一判定结论行")
    assert "必需缺失" not in summary and "应评指标覆盖" not in summary
    assert "宏平均" not in summary, "覆盖/宏平均等扩展行不进 result.md"
    detail = markdown.split("## 结果详情\n\n")[1].split("## 重试记录\n\n")[0]
    assert "### 检查明细" not in detail, "检查明细不进 result.md"
    # 顶层平铺：单一 verdict 字符串，无 legacy 双层键；身份字段不被覆盖
    saved = json.loads((tmp_path / "report.json").read_text())
    assert saved["verdict"] == "BLOCKED" and isinstance(saved["verdict"], str)
    assert saved["schema_version"] == 3
    for key in ("delivery_verdict", "e2e_verdict", "scope", "layers"):
        assert key not in saved, key
    assert saved["dependencies"] == ["dedicated-instance"]
    assert saved["run_id"] == "eval-1" and saved["suite"] == "evaluation-e2e"


def test_report_v3_zero_denominator_and_missing_verdict_fields_render_unknown(tmp_path):
    # v3 部分 blob（缺计数）：判定结论行不附计数（结果展示只使用测试用例
    # 一个口径）；覆盖等扩展字段不进 result.md（单一判定结论行边界）。
    blob = {"verdict": "PASS",
            "coverage": {"metric_coverage": {"value": None, "filled": 0, "declared": 0}}}
    state = report.new_evaluation_report("eval-1")
    report.finish(state, "", 0)
    report.apply_verdict(state, blob)
    report.write_report(tmp_path, state)
    markdown = (tmp_path / "result.md").read_text()
    summary = markdown.split("## 结果详情")[0]
    assert "判定：PASS" in summary
    assert "必需" not in summary and "未知" not in summary, (
        "判定结论行不附检查项计数，也不虚构计数占位")
    assert "应评指标覆盖" not in summary and "必需缺失" not in summary


def test_report_v3_terminal_prints_single_verdict_line(tmp_path, monkeypatch, capsys):
    import sys
    state = report.new_evaluation_report("eval-1")
    report.finish(state, "", 0)
    report.apply_verdict(state, verdict_blob())
    report.write_report(tmp_path, state)
    monkeypatch.setattr(sys, "argv", ["result_report.py", str(tmp_path), "finish", "", "0"])
    report.main()
    out = capsys.readouterr().out
    assert "判定：BLOCKED；失败 0；阻断 1" in out
    assert "阻断原因：dedicated-vision" in out
    assert "双层判定" not in out and "本期交付" not in out


# ---------------------------------------------------------------------------
# T4 调度模拟用例：run.sh 收集后统一判定、判定退出码（0=PASS/3=BLOCKED/
# 2=FAIL，v3 单层）与预登记绑定。沙箱复用 T2 的 WiringSandbox（临时副本仓库
# + 命令记录桩），套件以可配置桩替换，全程不触达真实 Docker、网络与真实套
# 件执行。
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
    for name in ("conversations", "artifacts", "otel_e2e", "evaluation_e2e",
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


@pytest.fixture(scope="module")
def default_sched_run(tmp_path_factory):
    """同一入口的默认调度只运行一次，供只读合同断言共享。故障注入仍用独立沙箱。"""
    @cache
    def run(entry):
        sandbox = sched_sandbox(tmp_path_factory.mktemp(f"sched-{entry}"))
        return sandbox, sched_run(sandbox, suite=entry)

    return run


def sched_verdict(sandbox):
    report_dir, _ = sandbox.manifests()[0]
    blob = json.loads((report_dir / "verdict.json").read_text(encoding="utf-8"))
    return report_dir, blob


def sched_parent_report(report_dir):
    return json.loads((report_dir / "report.json").read_text(encoding="utf-8"))


def suite_invocations(sandbox):
    return [r["suite"] for r in sandbox.records() if "suite" in r]


# (a) 子项非零后独立检查继续：替换遇首个非零即 break 的旧循环
def test_parent_v3_scheduler_continues_after_subsuite_failure(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"conversations": {"status": "FAIL", "exit": 2}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    assert suite_invocations(sandbox) == [
        "conversations", "artifacts", "otel_e2e"], (
        "失败后必须继续调度后续独立检查")
    report_dir, blob = sched_verdict(sandbox)
    assert blob["verdict"] == "FAIL"
    assert any(failure["check_id"] == "conversations/conversations-core"
               for failure in blob["failures"]), "失败记录必须保留"
    parent = sched_parent_report(report_dir)
    assert parent["verdict"] == blob["verdict"], "同轮 report.json 与 verdict.json 结论一致"
    assert any(p.endswith("conversations-report/report.json") for p in parent["sources"])
    # 正常发布含有效 FAIL：incomplete 移除，无 staging 残留
    assert (report_dir / "result.md").exists()
    assert not (report_dir / "incomplete").exists()
    assert not (report_dir / ".finalizing").exists()


# (b) all 判定 PASS 退出 0（v3 单层，无双层 verdict 字段）
def test_parent_v3_parent_exit_zero_only_when_verdict_pass(default_sched_run):
    sandbox, result = default_sched_run("all")
    assert result.returncode == 0, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert blob["verdict"] == "PASS"


# (b)(e) 已声明依赖 BLOCKED 非零（契约退出码 3）保留阻断不升级 FAIL
def test_parent_v3_parent_blocked_exit_three_preserved_not_upgraded(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"evaluation_e2e": {"blocked": True, "exit": 3}}
    result = sched_run(sandbox, specs, suite="evaluation-e2e")
    assert result.returncode == 3, result.stdout + result.stderr
    report_dir, blob = sched_verdict(sandbox)
    assert blob["verdict"] == "BLOCKED"
    assert blob["failures"] == []
    assert blob["blockers"] and blob["blockers"][0]["dependencies"] == ["dedicated-instance"]
    assert blob["dependencies"] == ["dedicated-instance"]
    assert blob["faults"] == []
    parent = sched_parent_report(report_dir)
    assert parent["verdict"] == "BLOCKED", "同轮 report.json 与 verdict.json 结论一致"
    # 正常发布含有效 BLOCKED：incomplete 移除
    assert (report_dir / "result.md").exists()
    assert not (report_dir / "incomplete").exists()


# (c)(e) 退出码与重算 verdict 不符 → 执行故障；伪造 BLOCKED 不通过
def test_parent_v3_child_exit_code_must_match_recomputed_verdict(tmp_path):
    sandbox = sched_sandbox(tmp_path / "zero-with-fail")
    specs = {"conversations": {"status": "FAIL", "exit": 0}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert any("退出码" in fault["detail"] for fault in blob["faults"])

    sandbox = sched_sandbox(tmp_path / "forged-blocked")
    specs = {"otel_e2e": {"status": "PASS", "exit": 3}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert blob["verdict"] == "FAIL"
    assert any("与重算 verdict PASS 不符" in fault["detail"]
               for fault in blob["faults"])


# (d) 借用他套件报告：套件名不符拒绝绑定，missing-report 兜底保留
def test_parent_v3_binding_rejects_borrowed_suite_report(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"evaluation_e2e": {"freeze_suite": "conversations"}}
    result = sched_run(sandbox, specs, suite="evaluation-e2e")
    assert result.returncode == 2, result.stdout + result.stderr
    report_dir, blob = sched_verdict(sandbox)
    assert any("套件名不符" in fault["detail"] for fault in blob["faults"])
    assert (report_dir / "evaluation_e2e-missing" / "report.json").exists(), (
        "missing-report 兜底必须保留")
    parent = sched_parent_report(report_dir)
    assert not any("/evaluation_e2e-report/" in p for p in parent["sources"])


# (d) 清单摘要与内容不符拒绝绑定
def test_parent_v3_binding_rejects_tampered_checklist_digest(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"conversations": {"tamper_digest": True}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert any("摘要" in fault["detail"] for fault in blob["faults"])


# (d) 父子 run_id 校验：他轮报告拒绝绑定
def test_parent_v3_binding_rejects_foreign_run_id(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"conversations": {"report_run_id": "20260101-000000-ffffff"}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert any("run_id 与本轮不符" in fault["detail"] for fault in blob["faults"])


# (d) 路径越界：日志 REPORT_DIR 行不被信任，运行目录外报告不得绑定
def test_parent_v3_log_report_dir_line_not_trusted_and_escape_rejected(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    outside = sandbox.tmp / "outside-report"
    specs = {"otel_e2e": {"escape_dir": str(outside)}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    assert (outside / "report.json").exists(), "桩已把报告写到本轮登记目录之外"
    report_dir, blob = sched_verdict(sandbox)
    parent = sched_parent_report(report_dir)
    assert not any(str(outside) in p for p in parent["sources"]), (
        "运行目录外的报告不得绑定")
    assert (report_dir / "otel_e2e-missing" / "report.json").exists()
    assert any("绑定校验失败" in fault["detail"] for fault in blob["faults"])


# (e) 异常退出且无子报告：missing 兜底并另记执行故障
def test_parent_v3_abnormal_exit_without_report_is_execution_fault(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"conversations": {"exit": 130, "skip_report": True}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert blob["verdict"] == "FAIL"
    assert any("异常退出" in fault["detail"] for fault in blob["faults"])
    # 缺清单合成失败项进入父层顶层 failures（父层不得凭空通过）
    assert any("子清单缺失" in failure["reason"] for failure in blob["failures"])


# (e) 日志写入失败（tee 段非零）另记执行故障
def test_parent_v3_log_write_failure_recorded_as_execution_fault(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    run_id = "20261223-100000-abc123"
    log_dir = sandbox.repo / "locals" / "e2e-reports" / run_id
    (log_dir / "conversations.log").mkdir(parents=True)
    result = sched_run(sandbox, extra_env={"N_AGENT_E2E_RUN_ID": run_id})
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert any("日志写入失败" in fault["detail"] for fault in blob["faults"])
    assert blob["verdict"] == "FAIL"


# (e) 子报告写失败（不可解析）另记执行故障
def test_parent_v3_garbage_report_is_execution_fault(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"conversations": {"garbage_report": True}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert any("子报告不可解析" in fault["detail"] for fault in blob["faults"])


# 补充验收：先落 incomplete，显式完成后原子发布；异常中断保留现场不发布
def test_parent_v3_incomplete_marker_until_atomic_publish(tmp_path, default_sched_run):
    sandbox, result = default_sched_run("all")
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
def test_parent_v3_budget_and_deadline_contract_frozen_and_not_resettable(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"conversations": {"reset_deadline": True}}
    result = sched_run(sandbox, specs, extra_env={"N_AGENT_E2E_BUDGET_SECONDS": "7200"})
    assert result.returncode == 0, result.stdout + result.stderr
    envs = {r["suite_env"]["suite"]: r["suite_env"]
            for r in sandbox.records() if "suite_env" in r}
    assert set(envs) == {"conversations", "artifacts", "otel_e2e"}
    for entry in envs.values():
        assert entry["budget"] == "7200", "总预算必须为父进程冻结值"
    # 绝对单调截止对全部子套件一致：子进程重置不影响后续派发
    assert envs["conversations"]["deadline"] == envs["otel_e2e"]["deadline"]
    assert envs["conversations"]["deadline"] == envs["artifacts"]["deadline"]
    assert envs["conversations"]["deadline"] != "123456.0"
    remaining = [float(envs[name]["remaining"])
                 for name in ("conversations", "artifacts", "otel_e2e")]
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


def test_parent_v3_redact_secrets_masks_credential_formats_and_keeps_plain_text():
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


def test_parent_v3_binding_validation_accepts_consistent_child_report_and_records_binding(tmp_path):
    root = tmp_path / "run"
    child = make_child_dir(root)
    bindings = root / "bindings.jsonl"
    assert bind(child, bindings=bindings) is None
    lines = bindings.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["suite"] == "conversations"
    assert entry["dir"].endswith("conversations-report")


def test_parent_v3_binding_validation_rejects_foreign_run_id(tmp_path):
    child = make_child_dir(tmp_path / "run")
    reason = bind(child, run_id="20260101-000000-ffffff")
    assert reason is not None and "run_id" in reason


def test_parent_v3_binding_validation_rejects_tampered_checklist_digest(tmp_path):
    child = make_child_dir(tmp_path / "run")
    checklist = json.loads((child / "checklist.json").read_text(encoding="utf-8"))
    checklist["digest"] = "0" * 64
    (child / "checklist.json").write_text(
        json.dumps(checklist, ensure_ascii=False), encoding="utf-8")
    reason = bind(child)
    assert reason is not None and "摘要" in reason


def test_parent_v3_binding_validation_rejects_exit_code_mismatch(tmp_path):
    child = make_child_dir(tmp_path / "run", exit_code=0)
    reason = bind(child, exit_code=2)
    assert reason is not None and "退出码" in reason


def test_parent_v3_binding_validation_rejects_borrowed_suite_report(tmp_path):
    child = make_child_dir(tmp_path / "run", suite="otel-e2e")
    reason = bind(child, suite="conversations")
    assert reason is not None and "套件名" in reason


def test_parent_v3_binding_validation_rejects_duplicate_report_binding(tmp_path):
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


def test_parent_v3_binding_validation_rejects_escape_and_missing_artifacts(tmp_path):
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


# (a) AC16：四入口清单分别冻结；all 仅含对话/制品/OTel（默认不测评估），
# all-with-evaluation 与 evaluation-e2e 含原三项，仅 all-with-evaluation 与
# evaluation-reconciliation 含线上会话对账
ORIGINAL_THREE = ("evaluation-e2e/recon-ledger-results",
                  "evaluation-e2e/experiment-replay",
                  "evaluation-e2e/unlinked-real-run-projection")
RECON_CHECK = "evaluation_reconciliation/online-session-reconciliation"
ENTRY_SUITES = {
    "all": ("conversations", "artifacts", "otel_e2e"),
    "all-with-evaluation": ("conversations", "artifacts", "otel_e2e",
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
def test_parent_v3_entry_checklist_frozen_per_entry(default_sched_run, entry):
    sandbox, result = default_sched_run(entry)
    assert result.returncode == 0, result.stdout + result.stderr
    _, doc = entry_checklist(sandbox)
    assert doc["digest"]
    assert doc["suite"] == entry
    ids = {item["check_id"] for item in doc["items"]}
    assert set(ENTRY_SUITES[entry]) <= ids, "入口清单必须冻结全部参与套件"
    if entry in ("all-with-evaluation", "evaluation-e2e"):
        assert set(ORIGINAL_THREE) <= ids, "评估入口必须含原三项"
    else:
        assert not (set(ORIGINAL_THREE) & ids), "非评估入口不得含原三项"
    if entry in ("all-with-evaluation", "evaluation-reconciliation"):
        assert RECON_CHECK in ids, "该入口必须含线上会话对账"
    else:
        assert RECON_CHECK not in ids


# (b) 清单缺失应有检查不能通过（AC16）：子套件冻结清单缺原三项 → 入口校验失败
def test_parent_v3_entry_missing_required_check_fails(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"evaluation_e2e": {"omit_checks": ["experiment-replay"]}}
    result = sched_run(sandbox, specs, suite="evaluation-e2e")
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert blob["verdict"] == "FAIL"
    assert any("入口清单" in fault["detail"] for fault in blob["faults"])
    assert any("experiment-replay" in fault["detail"] for fault in blob["faults"])


# (b') 入口清单被篡改（删项不重算摘要）：摘要重算校验拒绝
def test_parent_v3_entry_checklist_tamper_fails(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"conversations": {"tamper_entry_checklist": True}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert blob["verdict"] == "FAIL"
    assert any("入口清单摘要" in fault["detail"] for fault in blob["faults"])


# (c') 绑定层退出码校验：子报告 exit_code 与实际退出码不符拒绝绑定
def test_parent_v3_binding_rejects_report_exit_code_mismatch(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    specs = {"conversations": {"status": "PASS", "exit": 0, "report_exit": 3}}
    result = sched_run(sandbox, specs)
    assert result.returncode == 2, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert any("退出码" in fault["detail"] for fault in blob["faults"])


# (d) 敏感标记注入：全部持久化日志与报告无泄漏（AC01）；脱敏先于 tee
def test_parent_v3_sensitive_markers_never_persisted(tmp_path):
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


# 直跑入口（evaluation-e2e）与编排入口走同一 v3 契约：单一 verdict、真实套
# 件名（PARENT_SUITE 透传），PASS 时退出 0（原 delivery NOT_EVALUATED 概念
# 随双层判定废除）
def test_parent_v3_direct_entry_single_verdict_pass_exit_zero(default_sched_run):
    sandbox, result = default_sched_run("evaluation-e2e")
    assert result.returncode == 0, result.stdout + result.stderr
    _, blob = sched_verdict(sandbox)
    assert blob["verdict"] == "PASS"
    assert blob["suite"] == "evaluation-e2e"
    assert blob["schema_version"] == 3
    for key in ("delivery_verdict", "e2e_verdict", "scope", "layers"):
        assert key not in blob, key


# ---------------------------------------------------------------------------
# T12 审阅修复：C1 三个直跑单套件入口（历史正式入口，usage 行保留）走同一
# 契约；I1 conversations 契约收口 exit_code 必须在 verdict 之后写入（与
# otel/artifacts 对齐），runner_rc=0 + verdict FAIL 时 report exit_code=2。
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("entry,expected_suite", (
    ("conversations", "conversations"),
    ("artifacts", "artifacts"),
    ("otel-e2e", "otel_e2e"),
))
def test_parent_v3_single_suite_entry_contract(default_sched_run, entry, expected_suite):
    sandbox, result = default_sched_run(entry)
    assert result.returncode == 0, result.stdout + result.stderr
    _, doc = entry_checklist(sandbox)
    assert doc["digest"] and doc["suite"] == entry
    ids = {item["check_id"] for item in doc["items"]}
    assert expected_suite in ids, "单套件入口必须冻结套件级必需项"
    assert all("layer" not in item for item in doc["items"]), "入口清单不得携带 layer 字段"
    _, blob = sched_verdict(sandbox)
    # v3 单层判定：直跑入口与编排入口同一契约，单一 verdict（原 delivery
    # NOT_EVALUATED 概念废除）
    assert blob["verdict"] == "PASS"
    assert blob["suite"] == entry
    assert blob["schema_version"] == 3


# ---------------------------------------------------------------------------
# T4 S1 七入口合同与父层判定注入反例：run.sh 收缩为单一 verdict 后，七种
# 入口（all、all-with-evaluation、conversations、artifacts、otel-e2e、
# evaluation-e2e、evaluation-reconciliation）统一核对真实套件、v3 清单、
# 同轮 verdict.json/report.json 一致性与 0/3/2 退出码；父层判定输出异常
# （空输出/坏 JSON/错误版本/非法结论/码值不符）与发布失败必须 fail-closed。
# ---------------------------------------------------------------------------

SEVEN_ENTRIES = ("all", "all-with-evaluation", "conversations", "artifacts",
                 "otel-e2e", "evaluation-e2e", "evaluation-reconciliation")

ENTRY_CHILD_STEMS = {
    "all": ("conversations", "artifacts", "otel_e2e"),
    "all-with-evaluation": ("conversations", "artifacts", "otel_e2e",
                            "evaluation_e2e", "evaluation_reconciliation"),
    "conversations": ("conversations",),
    "artifacts": ("artifacts",),
    "otel-e2e": ("otel_e2e",),
    "evaluation-e2e": ("evaluation_e2e",),
    "evaluation-reconciliation": ("evaluation_reconciliation",),
}


@pytest.mark.parametrize("entry", SEVEN_ENTRIES)
def test_parent_v3_seven_entries_single_verdict_v3_contract(default_sched_run, entry):
    sandbox, result = default_sched_run(entry)
    assert result.returncode == 0, result.stdout + result.stderr
    report_dir, _ = sandbox.manifests()[0]
    # 入口清单：v3、无 layer 字段、套件名真实
    entry_doc = json.loads((report_dir / "entry-checklist.json").read_text(encoding="utf-8"))
    assert entry_doc["schema_version"] == 3
    assert entry_doc["suite"] == entry
    assert all("layer" not in item for item in entry_doc["items"]), "入口清单不得携带 layer 字段"
    # 父子清单同为 v3
    parent_ck = json.loads((report_dir / "parent-checklist.json").read_text(encoding="utf-8"))
    assert parent_ck["schema_version"] == 3
    assert parent_ck["suite"] == entry
    for stem in ENTRY_CHILD_STEMS[entry]:
        child_ck = json.loads((report_dir / ("%s-report" % stem) / "checklist.json")
                              .read_text(encoding="utf-8"))
        assert child_ck["schema_version"] == 3, stem
    # 同轮 verdict.json 与 report.json 字符串结论一致；计数与全部明细一致
    blob = json.loads((report_dir / "verdict.json").read_text(encoding="utf-8"))
    parent = json.loads((report_dir / "report.json").read_text(encoding="utf-8"))
    assert blob["schema_version"] == 3 and blob["verdict"] == "PASS"
    assert blob["suite"] == entry
    assert parent["verdict"] == blob["verdict"]
    for key in ("required_total", "passed", "failed", "blocked", "failures", "blockers"):
        assert parent[key] == blob[key], key
    assert blob["required_total"] == blob["passed"] + blob["failed"] + blob["blocked"]
    assert blob["required_total"] > 0, "七入口合并后的父清单必须非空"
    # 正常发布移除 incomplete，无 staging 残留
    assert (report_dir / "result.md").exists()
    assert not (report_dir / "incomplete").exists()
    assert not (report_dir / ".finalizing").exists()


def sched_faults(report_dir):
    path = report_dir / "execution-faults.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


# 父层判定注入桩：仅对 parent-checklist 的 evaluate CLI 调用按
# N_AGENT_E2E_PARENT_INJECT 注入异常输出；其余调用（子套件 freeze 等）透传
# 真实 e2e_verdicts.py。模块级先加载真实模块并转出公开 API：run.sh 判定输
# 入构建器会把本文件按模块 import（调用 freeze_checklist/evaluate），
# validate_child_binding 也按模块加载本文件，主逻辑必须收在 __main__ 下。
PARENT_EVAL_SHIM = '''#!/usr/bin/env python3
"""父层判定注入桩（测试专用）：按 N_AGENT_E2E_PARENT_INJECT 注入异常输出。"""
import importlib.util as _ilu
import json
import os
import subprocess
import sys

_here = os.path.dirname(os.path.abspath(__file__))
_real_path = os.path.join(_here, "e2e_verdicts_real.py")
_spec = _ilu.spec_from_file_location("_e2e_verdicts_real_for_shim", _real_path)
_real = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_real)
# 白名单转出公开 API（run.sh 判定输入构建器/入口清单校验按模块 import 本
# 文件时使用）：全量 re-export 会用真实模块的 os/sys/json 等同名属性覆盖
# shim 自身导入，禁止。
for _name in ("SCHEMA_VERSION", "freeze_checklist", "evaluate"):
    globals()[_name] = getattr(_real, _name)

if __name__ == "__main__":
    inject = os.environ.get("N_AGENT_E2E_PARENT_INJECT", "")
    is_parent = any(arg.endswith("parent-checklist.json") for arg in sys.argv)
    if not (is_parent and inject):
        sys.exit(subprocess.run([sys.executable, _real_path, *sys.argv[1:]]).returncode)
    if inject == "empty":
        sys.exit(0)
    if inject == "bad-json":
        sys.stdout.write("not-json{")
        sys.exit(0)
    blob = {"schema_version": 3, "run_id": "run", "suite": "all",
            "verdict": "PASS", "required_total": 1, "passed": 1,
            "failed": 0, "blocked": 0, "failures": [], "blockers": [],
            "dependencies": [], "missing_required": 0, "optional_not_run": 0,
            "counts": {}, "coverage": {}, "conflicts": [], "faults": []}
    exit_code = 0
    if inject == "wrong-version":
        blob["schema_version"] = 2
    elif inject == "illegal-verdict":
        blob["verdict"] = "MAYBE"
    elif inject == "mismatch-pass-exit-3":
        exit_code = 3
    elif inject == "mismatch-blocked-exit-0":
        blob["verdict"] = "BLOCKED"
        blob["passed"] = 0
        blob["blocked"] = 1
    print(json.dumps(blob, ensure_ascii=False))
    sys.exit(exit_code)
'''


def install_parent_eval_shim(sandbox):
    real = sandbox.e2e / "e2e_verdicts.py"
    real.rename(sandbox.e2e / "e2e_verdicts_real.py")
    (sandbox.e2e / "e2e_verdicts.py").write_text(PARENT_EVAL_SHIM, encoding="utf-8")


# aggregate 注入桩：按 N_AGENT_E2E_AGGREGATE_FAIL 注入聚合失败；其余动作
# （validate-binding/missing 等）透传真实 result_report.py。
AGGREGATE_SHIM = '''#!/usr/bin/env python3
"""aggregate 注入桩（测试专用）：按 N_AGENT_E2E_AGGREGATE_FAIL 注入聚合失败。"""
import importlib.util as _ilu
import os
import subprocess
import sys

# 模块级加载真实 result_report 并按白名单转出：run.sh 日志脱敏管道按模块
# import 本文件取 redact_secrets，未转出会令脱敏段 ImportError（退出 120）
# 产生伪故障；全量 re-export 会覆盖 shim 自身 os/subprocess/sys 导入，禁止。
_here = os.path.dirname(os.path.abspath(__file__))
_real_path = os.path.join(_here, "result_report_real.py")
_spec = _ilu.spec_from_file_location("_result_report_real_for_shim", _real_path)
_real = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_real)
for _name in ("redact_secrets",):
    globals()[_name] = getattr(_real, _name)

if __name__ == "__main__":
    if (os.environ.get("N_AGENT_E2E_AGGREGATE_FAIL") == "1"
            and len(sys.argv) > 2 and sys.argv[2] == "aggregate"):
        sys.stderr.write("aggregate injected failure\\n")
        sys.exit(1)
    sys.exit(subprocess.run([sys.executable, _real_path, *sys.argv[1:]]).returncode)
'''


def install_aggregate_shim(sandbox):
    real = sandbox.e2e / "result_report.py"
    real.rename(sandbox.e2e / "result_report_real.py")
    (sandbox.e2e / "result_report.py").write_text(AGGREGATE_SHIM, encoding="utf-8")


def test_parent_v3_same_named_child_checks_suite_prefixed_no_conflict(tmp_path):
    # 同名子检查经 suite 前缀重命名后不冲突：父层合并判定 PASS，无冲突
    sandbox = sched_sandbox(tmp_path)
    specs = {
        "conversations": {"items": [{"check_id": "core", "required": True,
                                     "category": "功能"}]},
        "artifacts": {"items": [{"check_id": "core", "required": True,
                                 "category": "功能"}]},
    }
    result = sched_run(sandbox, specs)
    assert result.returncode == 0, result.stdout + result.stderr
    report_dir, blob = sched_verdict(sandbox)
    assert blob["verdict"] == "PASS"
    assert blob["conflicts"] == []
    parent_ck = json.loads((report_dir / "parent-checklist.json").read_text(encoding="utf-8"))
    ids = {item["check_id"] for item in parent_ck["items"]}
    assert {"conversations/core", "artifacts/core"} <= ids


def test_parent_v3_parent_evaluate_empty_output_fails_closed(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    install_parent_eval_shim(sandbox)
    result = sched_run(sandbox, extra_env={"N_AGENT_E2E_PARENT_INJECT": "empty"})
    assert result.returncode == 2, result.stdout + result.stderr
    report_dir, _ = sandbox.manifests()[0]
    assert (report_dir / "incomplete").exists(), "判定未产出必须保留 incomplete 现场"
    assert not (report_dir / "verdict.json").exists()
    assert any("判定未产出结果" in fault["detail"] for fault in sched_faults(report_dir))


@pytest.mark.parametrize("inject", ("bad-json", "wrong-version", "illegal-verdict"))
def test_parent_v3_parent_verdict_validation_fails_closed(tmp_path, inject):
    # v3 判定核验（aggregate 前）：坏 JSON、错误 schema 版本、非法结论一律
    # 保留 incomplete 并退出 2，禁止发布判定或报告
    sandbox = sched_sandbox(tmp_path / inject)
    install_parent_eval_shim(sandbox)
    result = sched_run(sandbox, extra_env={"N_AGENT_E2E_PARENT_INJECT": inject})
    assert result.returncode == 2, result.stdout + result.stderr
    report_dir, _ = sandbox.manifests()[0]
    assert (report_dir / "incomplete").exists()
    assert not (report_dir / "verdict.json").exists(), "核验失败不得发布判定"
    assert not (report_dir / "report.json").exists()
    assert any("判定核验失败" in fault["detail"] for fault in sched_faults(report_dir))


@pytest.mark.parametrize("inject", ("mismatch-pass-exit-3", "mismatch-blocked-exit-0"))
def test_parent_v3_verdict_exit_code_mismatch_fails_closed(tmp_path, inject):
    # 码值不符（判定与退出码映射 PASS=0/BLOCKED=3/FAIL=2 冲突）：fail-closed
    sandbox = sched_sandbox(tmp_path / inject)
    install_parent_eval_shim(sandbox)
    result = sched_run(sandbox, extra_env={"N_AGENT_E2E_PARENT_INJECT": inject})
    assert result.returncode == 2, result.stdout + result.stderr
    report_dir, _ = sandbox.manifests()[0]
    assert (report_dir / "incomplete").exists()
    assert not (report_dir / "verdict.json").exists()
    faults = sched_faults(report_dir)
    assert any("判定核验失败" in fault["detail"] for fault in faults)
    assert any("不符" in fault["detail"] for fault in faults)


def test_parent_v3_aggregate_failure_keeps_incomplete(tmp_path):
    sandbox = sched_sandbox(tmp_path)
    install_aggregate_shim(sandbox)
    result = sched_run(sandbox, extra_env={"N_AGENT_E2E_AGGREGATE_FAIL": "1"})
    assert result.returncode == 2, result.stdout + result.stderr
    report_dir, _ = sandbox.manifests()[0]
    assert (report_dir / "incomplete").exists(), "发布失败必须保留 incomplete 现场"
    assert not (report_dir / "report.json").exists()
    assert not (report_dir / ".finalizing").exists()
    assert any("发布失败" in fault["detail"] for fault in sched_faults(report_dir))


def test_parent_v3_publish_move_failure_keeps_incomplete(tmp_path):
    # 发布移动失败（mv 非零）：不按用例通过兜底，保留 incomplete 与现场。
    # 注入方式：运行目录预置同名 report.json 目录，mv 把同名文件移入目录
    # 位置时 rename(file, dir) 失败，mv 以非零退出。
    run_id = "20261223-110000-def456"
    sandbox = sched_sandbox(tmp_path)
    report_dir = sandbox.repo / "locals" / "e2e-reports" / run_id
    staged = report_dir / "report.json"
    staged.mkdir(parents=True)
    result = sched_run(sandbox, extra_env={"N_AGENT_E2E_RUN_ID": run_id})
    assert result.returncode == 2, result.stdout + result.stderr
    assert (report_dir / "incomplete").exists(), "发布失败必须保留 incomplete 现场"
    assert staged.is_dir(), "mv 失败的现场保留"
    assert not (report_dir / ".finalizing").exists()
    assert any("发布失败" in fault["detail"] for fault in sched_faults(report_dir))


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


def test_parent_v3_conversations_finalize_exit_code_follows_verdict(tmp_path):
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


def test_parent_v3_conversations_finalize_all_pass_exit_zero(tmp_path):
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


