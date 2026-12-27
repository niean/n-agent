"""评分数值保险丝（T19 / spec §8 保险丝条款）行为锁定。

P0-2 CONFIRMED：覆盖率死字段——清单声明 metrics 但无生产方写值、分子结构性
恒 0，判定层对"声明指标却无数值的 PASS"无 fail-closed。审阅场景（实跑轮
20261223-095050-6d6242 的 parent-checklist/records）：kb-isolated-recall
记录翻转为 PASS 后重调 evaluate 得 delivery PASS，而应评指标覆盖 0/3（死
字段）。保险丝条款：声明必需指标的必需检查，其通过记录必须携带有效评分数
值证据（metric、value、eligibility），缺有效数值的 PASS 记录判该检查失败；
死字段使本层不得 PASS。

真实审阅输入快照固化为夹具（tests/e2e/fixtures/verdict-fuse-6d6242/），
测试不依赖 locals/ 运行产物。
"""
import importlib.util
import json
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "e2e_verdicts_fuse", Path(__file__).with_name("e2e_verdicts.py"))
verdicts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verdicts)

FIXTURE_DIR = Path(__file__).with_name("fixtures") / "verdict-fuse-6d6242"
KB_CHECK_ID = "evaluation_e2e/kb-isolated-recall"
RECON_CHECK_ID = "evaluation_e2e/recon-ledger-results"
GATE_CHECK_ID = "evaluation_e2e/experiment-replay-gate"


def _load_inputs():
    checklist = json.loads((FIXTURE_DIR / "checklist.json").read_text(encoding="utf-8"))
    records = json.loads((FIXTURE_DIR / "records.json").read_text(encoding="utf-8"))
    return checklist, records


def _flip_kb_to_pass(records, **overrides):
    flipped = []
    for record in records:
        if record.get("check_id") == KB_CHECK_ID:
            record = dict(record)
            record["status"] = "PASS"
            record["reason"] = ""
            record.update(overrides)
        flipped.append(record)
    return flipped


def _evaluate(checklist, records):
    return verdicts.evaluate(checklist, records, scope="full", faults=None)


def _fill_declared_metrics(records):
    """为三个声明 metrics 的 PASS 记录补有效数值证据（正例基线）。"""
    filled = []
    evidence = {
        KB_CHECK_ID: {"metric": "kb.recall_at_5", "value": 0.8, "eligible": True},
        RECON_CHECK_ID: {"metric": "agent.answer_relevance", "value": 0.9,
                         "eligible": True},
        GATE_CHECK_ID: {"metric": "agent.tool_contract", "value": 1, "eligible": True},
    }
    for record in records:
        if record.get("check_id") in evidence and record.get("status") == "PASS":
            record = dict(record)
            record["metrics"] = [dict(evidence[record["check_id"]])]
        filled.append(record)
    return filled


def test_review_scenario_flip_kb_pass_must_fail_delivery():
    """审阅场景复现：仅翻转 kb-isolated-recall 为 PASS（记录无数值证据）
    重调 evaluate——保险丝生效后 delivery 不得 PASS（修复前实为 PASS）。"""
    checklist, records = _load_inputs()
    records = _flip_kb_to_pass(records)
    out = _evaluate(checklist, records)
    assert out["delivery_verdict"] == "FAIL", out["delivery_verdict"]
    # 失败清单点名声明指标却缺数值证据的检查
    failed_ids = {failure["check_id"] for failure in out["layers"]["delivery"]["failures"]}
    assert KB_CHECK_ID in failed_ids
    assert RECON_CHECK_ID in failed_ids
    assert GATE_CHECK_ID in failed_ids
    # 死字段在覆盖口径可见：声明 3 个指标槽位、有效值 0
    assert out["coverage"]["metric_coverage"]["declared"] == 3
    assert out["coverage"]["metric_coverage"]["filled"] == 0


def test_flip_with_valid_metric_values_passes_delivery():
    """正例：声明指标的全部 PASS 记录携带有效数值（metric/value/eligible）
    后保险丝放行，delivery PASS。"""
    checklist, records = _load_inputs()
    records = _flip_kb_to_pass(records)
    records = _fill_declared_metrics(records)
    out = _evaluate(checklist, records)
    assert out["delivery_verdict"] == "PASS", out["delivery_verdict"]
    assert out["coverage"]["metric_coverage"]["filled"] == 3


def test_zero_is_valid_score_evidence():
    """0 是有效数值（与 T3 覆盖口径一致），不得视为缺值。"""
    checklist, records = _load_inputs()
    records = _flip_kb_to_pass(records)
    records = _fill_declared_metrics(records)
    for record in records:
        if record.get("check_id") == KB_CHECK_ID:
            record["metrics"] = [{"metric": "kb.recall_at_5", "value": 0,
                                  "eligible": True}]
    out = _evaluate(checklist, records)
    assert out["delivery_verdict"] == "PASS", out["delivery_verdict"]


def test_declared_metric_with_null_value_fails_check():
    """value=None（缺值转零禁止）不是有效评分数值证据：PASS 记录判失败。"""
    checklist, records = _load_inputs()
    records = _flip_kb_to_pass(
        records,
        metrics=[{"metric": "kb.recall_at_5", "value": None, "eligible": True}])
    out = _evaluate(checklist, records)
    assert out["delivery_verdict"] == "FAIL"
    failed_ids = {failure["check_id"] for failure in out["layers"]["delivery"]["failures"]}
    assert KB_CHECK_ID in failed_ids


def test_declared_metric_with_non_numeric_value_fails_check():
    """字符串等非数值不是有效评分数值证据。"""
    checklist, records = _load_inputs()
    records = _flip_kb_to_pass(
        records,
        metrics=[{"metric": "kb.recall_at_5", "value": "0.8", "eligible": True}])
    out = _evaluate(checklist, records)
    assert out["delivery_verdict"] == "FAIL"
    failed_ids = {failure["check_id"] for failure in out["layers"]["delivery"]["failures"]}
    assert KB_CHECK_ID in failed_ids


def test_value_outside_normalized_domain_fails_check():
    """T26 数值域校验：value=1.5 超出声明指标归一化 [0,1] 域，保险丝拒绝
    （修复前只判 int/float 类型、1.5 判有效先红）。"""
    checklist, records = _load_inputs()
    records = _flip_kb_to_pass(
        records, metrics=[{"metric": "kb.recall_at_5", "value": 1.5,
                           "eligible": True}])
    out = _evaluate(checklist, records)
    assert out["delivery_verdict"] == "FAIL"
    failed_ids = {failure["check_id"]
                  for failure in out["layers"]["delivery"]["failures"]}
    assert KB_CHECK_ID in failed_ids


def test_nan_and_infinity_values_fail_check():
    """T26 有限数校验：NaN/Infinity 字面量（python json 默认接受）不是
    有效评分数值证据（修复前 float 类型即判有效先红）。"""
    for bad in (float("nan"), float("inf"), float("-inf")):
        checklist, records = _load_inputs()
        records = _flip_kb_to_pass(
            records, metrics=[{"metric": "kb.recall_at_5", "value": bad,
                               "eligible": True}])
        out = _evaluate(checklist, records)
        assert out["delivery_verdict"] == "FAIL", bad
        failed_ids = {failure["check_id"]
                      for failure in out["layers"]["delivery"]["failures"]}
        assert KB_CHECK_ID in failed_ids, bad


def test_bool_value_is_not_legal_score_evidence():
    """T26：bool 是 int 子类但不是合法 score——True/False 显式排除，
    不得作为数值证据（修复前 isinstance(True, int) 判有效先红）。"""
    for bad in (True, False):
        checklist, records = _load_inputs()
        records = _flip_kb_to_pass(
            records, metrics=[{"metric": "kb.recall_at_5", "value": bad,
                               "eligible": True}])
        out = _evaluate(checklist, records)
        assert out["delivery_verdict"] == "FAIL", bad
        failed_ids = {failure["check_id"]
                      for failure in out["layers"]["delivery"]["failures"]}
        assert KB_CHECK_ID in failed_ids, bad


def test_missing_eligibility_fails_check():
    """T26 资格校验：eligible 缺失，证据不满足保险丝条款
    （metric/value/eligibility 三元组），判失败（修复前只校验 value 先红）。"""
    checklist, records = _load_inputs()
    records = _flip_kb_to_pass(
        records, metrics=[{"metric": "kb.recall_at_5", "value": 0.8}])
    out = _evaluate(checklist, records)
    assert out["delivery_verdict"] == "FAIL"
    failed_ids = {failure["check_id"]
                  for failure in out["layers"]["delivery"]["failures"]}
    assert KB_CHECK_ID in failed_ids


def test_non_bool_eligibility_fails_check():
    """T26 资格校验：eligible="yes" 非布尔类型不是有效资格声明，判失败。"""
    checklist, records = _load_inputs()
    records = _flip_kb_to_pass(
        records, metrics=[{"metric": "kb.recall_at_5", "value": 0.8,
                           "eligible": "yes"}])
    out = _evaluate(checklist, records)
    assert out["delivery_verdict"] == "FAIL"
    failed_ids = {failure["check_id"]
                  for failure in out["layers"]["delivery"]["failures"]}
    assert KB_CHECK_ID in failed_ids


def test_ineligible_false_evidence_is_honest_value():
    """T26 生产方收口裁定（连锁 1）：eligible=false + 合法 value 是诚实证据
    ——值在场但非门禁合格来源（校准期 Judge 诊断值，formal 覆盖分子排除
    它），保险丝放行不判缺证。修复前 eligibility 须严格 True，真实轮 recon
    生产方按 provenance≠automatic 记 eligible=false 将永久 fail-closed。
    裁定依据 spec Data Model formal 覆盖口径（分子只含门禁合格来源），
    保险丝要求收窄为"eligibility 字段在场且严格布尔"。"""
    checklist, records = _load_inputs()
    records = _flip_kb_to_pass(records)
    records = _fill_declared_metrics(records)
    for record in records:
        if record.get("check_id") == KB_CHECK_ID:
            record["metrics"] = [{"metric": "kb.recall_at_5", "value": 0.8,
                                  "eligible": False}]
    out = _evaluate(checklist, records)
    assert out["delivery_verdict"] == "PASS", out["delivery_verdict"]
    # 值在（有效数值槽位计满），但 formal 覆盖分子排除非门禁合格来源
    assert out["coverage"]["metric_coverage"]["filled"] == 3
    assert out["coverage"]["formal_eligibility_coverage"]["filled"] == 2


def test_ineligible_false_with_invalid_value_still_fails():
    """eligibility 放宽不豁免数值域：eligible=false + 域外值（1.5）仍缺
    有效数值证据，判失败。"""
    checklist, records = _load_inputs()
    records = _flip_kb_to_pass(
        records, metrics=[{"metric": "kb.recall_at_5", "value": 1.5,
                           "eligible": False}])
    out = _evaluate(checklist, records)
    assert out["delivery_verdict"] == "FAIL"
    failed_ids = {failure["check_id"]
                  for failure in out["layers"]["delivery"]["failures"]}
    assert KB_CHECK_ID in failed_ids


def test_boundary_values_within_domain_pass():
    """T26 不回归锁：合法 0/1/0.5 + eligible=true（三个声明指标域边界内）
    保险丝放行，delivery PASS。"""
    checklist, records = _load_inputs()
    records = _flip_kb_to_pass(records)
    evidence = {
        KB_CHECK_ID: {"metric": "kb.recall_at_5", "value": 1, "eligible": True},
        RECON_CHECK_ID: {"metric": "agent.answer_relevance", "value": 0.5,
                         "eligible": True},
        GATE_CHECK_ID: {"metric": "agent.tool_contract", "value": 0,
                        "eligible": True},
    }
    filled = []
    for record in records:
        if record.get("check_id") in evidence and record.get("status") == "PASS":
            record = dict(record)
            record["metrics"] = [dict(evidence[record["check_id"]])]
        filled.append(record)
    out = _evaluate(checklist, filled)
    assert out["delivery_verdict"] == "PASS", out["delivery_verdict"]
    assert out["coverage"]["metric_coverage"]["filled"] == 3


def test_unrelated_pass_records_without_metrics_stay_pass():
    """未声明 metrics 的检查与预期跳过项不受保险丝影响（既有清单项不回退）。"""
    checklist, records = _load_inputs()
    records = _flip_kb_to_pass(records)
    records = _fill_declared_metrics(records)
    # 预期跳过的延期项按 blocked 计，不因声明指标被计失败
    out = _evaluate(checklist, records)
    blocked_ids = {blocker["check_id"] for blocker in out["layers"]["e2e"]["blockers"]}
    assert "evaluation_e2e/vision-positive-dedicated" in blocked_ids
    failed_ids = {failure["check_id"] for failure in out["layers"]["e2e"]["failures"]}
    assert "evaluation_e2e/vision-positive-dedicated" not in failed_ids
    # 未声明 metrics 的功能 PASS 检查（conversations 子轮）无需数值证据
    assert "conversations/acp-weather-chat" not in failed_ids
