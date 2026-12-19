import pytest

from app.domain.evaluation.weighted_score import score_run, score_session


def _evidence(*, tools=(), retrievals=1, drops=0):
    return {
        "answer": "answer", "contexts": ["context"] if retrievals else [],
        "tool_calls": [{"tool": name} for name in tools],
        "capture_completeness": {
            "tool_trace_count": len(tools), "retrieval_count": retrievals,
            "evidence_drops": drops,
        },
    }


def _metric(metric, value=None, status="value"):
    return {"metric_name": "agent." + metric, "status": status, "typed_value": value}


_DIALOGUE = {"execution_kind": "dialogue"}
_QUALITY = [_metric("answer_relevance", 1), _metric("answer_faithfulness", .75)]


def test_run_weighted_average_renormalizes_only_inapplicable_metrics():
    result = score_run(_QUALITY, _evidence(), _DIALOGUE)
    assert result["value"] == pytest.approx(.5625 / .65)
    assert [part["status"] for part in result["components"]] == [
        "value", "value", "not_applicable", "not_applicable",
    ]


@pytest.mark.parametrize(("passed", "expected"), [(True, .6625 / .75), (False, .5625 / .75)])
def test_run_includes_tool_contract_and_boolean_failure(passed, expected):
    result = score_run(
        [*_QUALITY, _metric("tool_contract", passed)],
        _evidence(tools=("search_knowledge",)), _DIALOGUE,
    )
    assert result["value"] == pytest.approx(expected)


@pytest.mark.parametrize(
    ("evidence", "metrics", "status"),
    [
        (_evidence(tools=("search_knowledge",), retrievals=0),
         [_metric("answer_faithfulness", status="skipped")], "insufficient"),
        (_evidence(retrievals=0, drops=1), [], "insufficient"),
        (_evidence(tools=("write_file",)), _QUALITY, "insufficient"),
        (_evidence(), [_metric("answer_relevance", status="pending"),
                       _metric("answer_faithfulness", status="error")], "error"),
        (_evidence(), [_metric("answer_relevance", 1),
                       _metric("answer_faithfulness", status="pending")], "pending"),
        (None, [], "insufficient"),
    ],
)
def test_run_reports_blockers(evidence, metrics, status):
    assert score_run(metrics, evidence, _DIALOGUE)["status"] == status


def test_pure_dialogue_can_be_scored():
    result = score_run([_metric("answer_relevance", .9)], _evidence(retrievals=0), _DIALOGUE)
    assert result["status"] == "value"
    assert result["value"] == pytest.approx(.9)


def test_session_mean_and_coverage_include_unsampled_run():
    assert score_session({"a": .9, "b": .6}, {"a", "b", "unsampled"}) == {
        "status": "value", "value": .75, "scored_runs": 2, "total_runs": 3,
    }
    assert score_session({"legacy": .9}, {"a"})["total_runs"] is None
    assert score_session({}, {"a"}) == {
        "status": "unscored", "value": None, "scored_runs": 0, "total_runs": 1,
    }


_TASK_DIALOGUE_REASON = "本轮为对话或任务受理，不评价任务执行结果"


def _snapshot(*, applicability=None, tools=(), retrievals=1, drops=0, answer="answer"):
    evidence = _evidence(tools=tools, retrievals=retrievals, drops=drops)
    evidence["answer"] = answer
    if applicability is not None:
        evidence["applicability"] = applicability
    return evidence


def _task_result(
    *, status="skipped", value=None, reason="evidence_missing",
    version="v1", definition_id="agent.task_success",
):
    return {
        "metric_name": "agent.task_success", "status": status,
        "typed_value": value, "skip_reason": reason,
        "definition_id": definition_id, "definition_version": version,
    }


def _task_component(result):
    return next(part for part in result["components"] if part["metric_name"] == "agent.task_success")


@pytest.mark.parametrize(
    ("verdict", "version", "reason"),
    [
        ("not_applicable", "v1", "evidence_missing"),
        ({"applicability": "not_applicable", "detail": "intent_unknown"}, "v1", "evidence_missing"),
        ({"applicability": "not_applicable"}, "v2", "not_applicable"),
    ],
)
def test_explicit_task_not_applicable_excludes_dialogue_and_sets_reason(verdict, version, reason):
    result = score_run(
        [*_QUALITY, _task_result(version=version, reason=reason)],
        _snapshot(applicability={"agent.task_success": verdict}),
        _DIALOGUE,
        task_evidence=_snapshot(applicability={"agent.task_success": verdict}),
    )
    assert result["status"] == "value"
    assert result["value"] == pytest.approx(.5625 / .65)
    component = _task_component(result)
    assert component["status"] == "not_applicable"
    assert component["value"] is None
    assert component["reason"] == _TASK_DIALOGUE_REASON


def test_positive_binding_or_side_effect_evidence_overrides_chat_label():
    explicit = {"agent.task_success": {"applicability": "not_applicable"}}
    skipped = _task_result()
    cases = [
        (_snapshot(applicability=explicit), _snapshot(applicability=explicit), {"execution_kind": "dialogue", "task_run_id": 7}),
        ({**_snapshot(applicability=explicit), "expected_side_effects": ["artifact"]}, _snapshot(applicability=explicit), _DIALOGUE),
        ({**_snapshot(applicability=explicit), "side_effect_evidence": {"expected": ["x"], "verified": ["x"]}}, _snapshot(applicability=explicit), _DIALOGUE),
        (_snapshot(applicability=explicit), {**_snapshot(applicability=explicit), "side_effect_evidence": {"expected": ["y"], "verified": ["y"]}}, _DIALOGUE),
    ]
    for evidence, task_evidence, run in cases:
        result = score_run([*_QUALITY, skipped], evidence, run, task_evidence=task_evidence)
        assert result["status"] == "insufficient"
        assert _task_component(result)["status"] == "insufficient"


def test_same_source_applicable_and_boolean_false_is_zero():
    applicable = {"agent.task_success": {"applicability": "applicable"}}
    skipped = score_run(
        [*_QUALITY, _task_result()], _snapshot(applicability=applicable), _DIALOGUE,
        task_evidence=_snapshot(applicability=applicable),
    )
    assert skipped["status"] == "insufficient"
    assert _task_component(skipped)["status"] == "insufficient"

    failed = score_run(
        [*_QUALITY, _task_result(status="value", value=False, reason=None)],
        _snapshot(applicability=applicable), _DIALOGUE,
        task_evidence=_snapshot(applicability=applicable),
    )
    assert failed["status"] == "value"
    component = _task_component(failed)
    assert (component["status"], component["value"]) == ("value", 0.0)
    assert failed["value"] == pytest.approx(.5625 / .9)


@pytest.mark.parametrize(
    ("verdict", "version", "reason"),
    [
        ("unknown", "v1", "evidence_missing"),
        ("unknown", "v2", "not_applicable"),
        ("maybe", "v1", "evidence_missing"),
        ({"applicability": "unknown"}, "v2", "not_applicable"),
        ({"applicability": "not_applicable", "extra": 1}, "v1", "evidence_missing"),
        (123, "v1", "evidence_missing"),
        ("not_applicable", "v1", "not_applicable"),
        ({"applicability": "not_applicable"}, "v2", "evidence_missing"),
    ],
)
def test_explicit_unknown_invalid_or_conflicting_skip_reason_is_insufficient(verdict, version, reason):
    applicability = {"agent.task_success": verdict}
    result = score_run(
        [*_QUALITY, _task_result(version=version, reason=reason)],
        _snapshot(applicability=applicability), _DIALOGUE,
        task_evidence=_snapshot(applicability=applicability),
    )
    assert result["status"] == "insufficient"
    assert _task_component(result)["status"] == "insufficient"


@pytest.mark.parametrize(
    ("status", "value", "expected_status"),
    [
        ("error", None, "error"),
        ("pending", None, "pending"),
        ("queued", None, "pending"),
        ("value", True, "value"),
    ],
)
def test_explicit_task_label_does_not_swallow_error_pending_or_existing_value(status, value, expected_status):
    applicability = {"agent.task_success": {"applicability": "not_applicable"}}
    result = score_run(
        [*_QUALITY, _task_result(status=status, value=value, reason=None)],
        _snapshot(applicability=applicability), _DIALOGUE,
        task_evidence=_snapshot(applicability=applicability),
    )
    assert _task_component(result)["status"] == expected_status
    assert result["status"] == expected_status


def test_missing_entry_or_unverifiable_run_keeps_legacy_inference():
    # 旧格式无条目或任务快照不可读：沿用旧推断，纯聊天可排除、write_file 仍缺证
    pure = score_run(
        [*_QUALITY, _task_result()], _snapshot(), _DIALOGUE,
    )
    assert _task_component(pure)["status"] == "not_applicable"
    assert _task_component(pure)["reason"] == "普通问答没有可验证的副作用要求"
    write_file = score_run(
        [_metric("answer_relevance", 1), _task_result()],
        _snapshot(tools=("write_file",)), _DIALOGUE,
    )
    assert write_file["status"] == "insufficient"

    explicit = {"agent.task_success": "not_applicable"}
    no_registration = score_run(
        [_metric("answer_relevance", 1), _task_result()],
        _snapshot(tools=("write_file",), applicability=explicit), None,
        task_evidence=_snapshot(applicability=explicit),
    )
    assert no_registration["status"] == "insufficient"
    no_kind = score_run(
        [_metric("answer_relevance", 1), _task_result()],
        _snapshot(tools=("write_file",), applicability=explicit), {},
        task_evidence=_snapshot(applicability=explicit),
    )
    assert no_kind["status"] == "insufficient"
    deleted = score_run(
        [_metric("answer_relevance", 1), _task_result()],
        _snapshot(tools=("write_file",), applicability=explicit),
        {"execution_kind": "dialogue", "business_owner_deleted_at": 2},
        task_evidence=_snapshot(applicability=explicit),
    )
    assert deleted["status"] == "insufficient"


def test_other_missing_evidence_and_all_not_applicable_remain_unscored():
    explicit = {"agent.task_success": "not_applicable"}
    missing_other = score_run(
        [_metric("answer_relevance", 1), _metric("answer_faithfulness", status="skipped"), _task_result()],
        _snapshot(tools=("search_knowledge",), retrievals=0, applicability=explicit),
        _DIALOGUE, task_evidence=_snapshot(applicability=explicit),
    )
    assert missing_other["status"] == "insufficient"

    all_na = score_run(
        [_task_result()],
        _snapshot(answer="", retrievals=0, applicability=explicit),
        _DIALOGUE, task_evidence=_snapshot(applicability=explicit),
    )
    assert all_na["status"] == "unscored"
    assert all_na["value"] is None
    assert {part["status"] for part in all_na["components"]} == {"not_applicable"}


@pytest.mark.parametrize(
    "change",
    ["valid-v6", "valid-v5", "valid-v4", "v3", "missing", "mismatch", "other", "unverified"],
)
def test_only_verified_receipt_skip_excludes_relevance(change):
    """收据校验按历史消费版本集合判定：v4/v5（历史消费版本）与 v6（当前
    消费版本）的 not_applicable 收据均有效；从未消费适用性的 v3 无效——
    评估器升版不得追溯作废按旧消费版本产出的收据。"""
    evidence = _evidence(tools=["create_task"], retrievals=0)
    evidence["applicability"] = {"agent.answer_relevance": "not_applicable",
                                 "agent.task_success": "not_applicable"}
    relevance = dict(_metric("answer_relevance", status="skipped"),
                     definition_id="agent.answer_relevance", definition_version="v6",
                     skip_reason="not_applicable", snapshot_ref="a")
    if change == "valid-v5":
        relevance["definition_version"] = "v5"
    if change == "valid-v4":
        relevance["definition_version"] = "v4"
    if change == "v3":
        relevance["definition_version"] = "v3"
    if change == "missing":
        relevance["skip_reason"] = "evidence_missing"
    if change == "mismatch":
        relevance["snapshot_ref"] = "b"
    if change == "other":
        relevance["definition_id"] = "custom"
    task = dict(_metric("task_success", status="skipped"), definition_id="agent.task_success",
                definition_version="v2", skip_reason="not_applicable", snapshot_ref="a")
    result = score_run([relevance, task, _metric("tool_contract", True)], evidence,
                       _DIALOGUE, task_evidence=evidence, task_evidence_verified=change != "unverified")
    if change.startswith("valid"):
        assert result["value"] == 1
        assert "回执" in result["components"][0]["reason"]
    else:
        assert result["status"] == "insufficient"


@pytest.mark.parametrize(
    ("detail_code", "skip_reason", "version", "result_reason"),
    [
        ("capability_disabled", "evidence_missing", "v2", "not_applicable"),
        ("price_unknown", "budget_exhausted", "v2", "not_applicable"),
    ],
)
def test_multimodal_vision_skip_scores_available_values_without_unscored(
    detail_code, skip_reason, version, result_reason,
):
    evidence = _evidence(retrievals=0)
    evidence["images"] = [{"ref": "eimage:copy"}]
    evidence["applicability"] = {"agent.task_success": "not_applicable"}
    task = _task_result(version=version, reason=result_reason)
    relevance = {
        "metric_name": "agent.answer_relevance", "status": "skipped",
        "typed_value": None, "skip_reason": skip_reason, "detail_code": detail_code,
        "definition_id": "agent.answer_relevance", "definition_version": "v4",
    }
    result = score_run(
        [relevance, _metric("tool_contract", True), task],
        evidence, _DIALOGUE, task_evidence=_snapshot(
            applicability={"agent.task_success": "not_applicable"}),
    )
    assert result["status"] == "value"
    assert result["value"] == 1.0
    components = {part["metric_name"]: part for part in result["components"]}
    assert components["agent.answer_relevance"]["status"] == "not_applicable"
    assert components["agent.tool_contract"]["status"] == "value"
    assert components["agent.tool_contract"]["value"] == 1.0


def test_non_multimodal_vision_skip_stays_insufficient():
    evidence = _evidence(retrievals=0)
    relevance = {
        "metric_name": "agent.answer_relevance", "status": "skipped",
        "typed_value": None, "skip_reason": "evidence_missing",
        "detail_code": "capability_disabled",
    }
    result = score_run([relevance, _metric("tool_contract", True)], evidence, _DIALOGUE)
    assert result["status"] == "insufficient"
