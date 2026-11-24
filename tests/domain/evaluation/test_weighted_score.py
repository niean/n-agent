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
