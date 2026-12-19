# 适用性消费版本表合同测试：升版不得追溯作废历史收据。
#
# - APPLICABILITY_CONSUMING_VERSIONS 是 worker 派发/预设升版的最新版单值表；
# - APPLICABILITY_CONSUMED_VERSIONS 是读时收据校验（weighted_score）用的
#   历史消费版本集合，必须包含最新版与生产中按旧消费版本产出的全部版本；
# - 两表按指标 lockstep，禁止消费方复制版本字面量。
from __future__ import annotations

from app.domain.evaluation.state import (
    APPLICABILITY_CONSUMED_VERSIONS,
    APPLICABILITY_CONSUMING_VERSIONS,
)


def test_consumed_versions_cover_every_consuming_metric():
    """每个有消费版本的指标都有历史集合，且集合包含最新消费版本。"""
    assert set(APPLICABILITY_CONSUMED_VERSIONS) == set(APPLICABILITY_CONSUMING_VERSIONS)
    for metric, current in APPLICABILITY_CONSUMING_VERSIONS.items():
        history = APPLICABILITY_CONSUMED_VERSIONS[metric]
        assert isinstance(history, tuple) and history
        assert current in history, metric


def test_answer_relevance_consumed_versions_keep_production_history():
    """answer_relevance 生产中按 v4/v5 消费版本产出的 not_applicable 收据
    在 v6 升版后仍被收据校验接受（升版不追溯作废历史收据）。"""
    assert APPLICABILITY_CONSUMED_VERSIONS["agent.answer_relevance"] == (
        "v4",
        "v5",
        "v6",
    )
