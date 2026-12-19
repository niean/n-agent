# tests/infrastructure/evaluation/test_langfuse_verify_binding.py
"""T8: Langfuse 投递绑定核验扩展测试（spec 决策 7 / 验收 A7）。

覆盖 plan T8 S1 全部要点：

- read_back 分页回读 v3 scores 至游标结束（core/subject/details 字段随条目
  返回）：页间重叠按远端记录身份去重（重叠页不判 duplicate）；重复游标
  视为回读失败（readback_failed，不据部分数据下结论）；远端无记录仍为
  None（兼容删除传播存在性检查）；
- verify_detailed 结构化核验（返回 (bool, reason)，禁止对元组判真）：
  - 分目标类型必核绑定字段：observation 必须同时具备真实 traceId +
    observationId（span）+ configId，禁止仅凭 traceId 借父回合身份；
    session 必须 sessionId + configId；缺任一必核字段 -> (False,
    "unverifiable") 严格失败；
  - 同外部 ID 多条独立记录（按远端记录身份去重后）-> (False, "duplicate")；
  - 值/类型/指标版本/目标绑定/远端 id/项目任一不符 -> (False, "mismatch")
    （错绑记 mismatch，不记重复）；
  - 外部 ID 由冻结项目、result_id 与投影版本重算并与远端 id 比对；
  - read_back 为 None（2xx 后暂不可见）-> (False, "missing")；
  - 分页游标重复 -> (False, "readback_failed")；
- 兼容合同：async verify(payload, read_back) -> bool 保留且语义不变
  （返回布尔，不是元组）；
- 对账前置：OTel 关闭或未采样 -> unlinked（零请求）；2xx 仅 accepted。
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.infrastructure.evaluation.langfuse_sink import (
    LangfuseScoreSink,
    compute_external_id,
)
from tests.infrastructure.evaluation.test_langfuse_sink import FakeConfigStore
from tests.infrastructure.evaluation.test_delivery_worker import (
    DeliveryHarness,
    LangfuseTestAPI,
    _langfuse_sink,
    _make_worker,
)

BASE_URL = "http://langfuse.test"
PUBLIC_KEY = "pk-test"
SECRET_KEY = "sk-test-secret"
PROJECT = "n-agent-local-project"

TRACE_ID = "a" * 32
SPAN_ID = "b" * 16

EXPECTED_ID = compute_external_id(
    project=PROJECT, result_id="res-1", projection_version="v1"
)


# ---------------------------------------------------------------------------
# 夹具：分页 v3 回读 fake（页表 / 重复游标模式可注入）
# ---------------------------------------------------------------------------


class PagingLangfuseAPI:
    """MockTransport 处理器：scores/score-configs 同既有合同，v3 回读
    支持分页（meta.page/totalPages/nextPage）与重复游标故障注入。"""

    def __init__(self, *, pages: list[list[dict]] | None = None,
                 mode: str = "pages", read_back_none: bool = False) -> None:
        self.pages = pages or []
        self.mode = mode
        self.read_back_none = read_back_none
        self.requests: list[httpx.Request] = []
        self.posts: list[dict] = []
        self.configs: dict[str, dict] = {}

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "POST" and path == "/api/public/scores":
            body = json.loads(request.content)
            self.posts.append(body)
            return httpx.Response(201, json={"id": body["id"]})
        if request.method == "POST" and path == "/api/public/score-configs":
            body = json.loads(request.content)
            config = {"id": "cfg-1", **body}
            self.configs["cfg-1"] = config
            return httpx.Response(201, json=config)
        if request.method == "GET" and path == "/api/public/score-configs":
            name = request.url.params.get("name")
            hits = [c for c in self.configs.values() if c.get("name") == name]
            return httpx.Response(200, json={"data": hits})
        if request.method == "GET" and path.startswith(
            "/api/public/score-configs/"
        ):
            config_id = path.rsplit("/", 1)[-1]
            if config_id not in self.configs:
                return httpx.Response(404, json={"detail": "not found"})
            return httpx.Response(200, json=self.configs[config_id])
        if request.method == "GET" and path == "/api/public/v3/scores":
            if request.url.params.get("id") is None:
                raise AssertionError("v3 回读必须携带 id 过滤参数")
            if self.read_back_none:
                return httpx.Response(200, json={"data": []})
            if self.mode == "loop":
                # 重复游标：声明 3 页，但 nextPage 恒指向当前页（游标不推进）
                return httpx.Response(200, json={
                    "data": self.pages[0] if self.pages else [],
                    "meta": {"page": 1, "limit": 2, "totalPages": 3,
                             "nextPage": 1},
                })
            if self.mode == "endless":
                # 游标持续推进（页号无限自增）：触发回读安全上界
                page_param = request.url.params.get("page")
                page = 1 if page_param is None else int(page_param)
                return httpx.Response(200, json={
                    "data": self.pages[0] if self.pages else [],
                    "meta": {"page": page, "limit": 2,
                             "nextPage": page + 1},
                })
            if self.mode == "string_meta":
                # 合同外形态：meta.page/totalPages 为字符串 -> 单页合同
                return httpx.Response(200, json={
                    "data": self.pages[0] if self.pages else [],
                    "meta": {"page": "1", "limit": 2, "totalPages": "3"},
                })
            page_param = request.url.params.get("page")
            index = 0 if page_param is None else int(page_param) - 1
            if index >= len(self.pages):
                return httpx.Response(200, json={
                    "data": [],
                    "meta": {"page": index + 1, "limit": 2,
                             "totalPages": len(self.pages)},
                })
            return httpx.Response(200, json={
                "data": self.pages[index],
                "meta": {"page": index + 1, "limit": 2,
                         "totalPages": len(self.pages)},
            })
        raise AssertionError(f"unexpected request: {request.method} {path}")


def _make_sink(api) -> LangfuseScoreSink:
    return LangfuseScoreSink(
        base_url=BASE_URL,
        public_key=PUBLIC_KEY,
        secret_key=SECRET_KEY,
        project=PROJECT,
        config_store=FakeConfigStore(),
        transport=httpx.MockTransport(api),
    )


def _definition() -> dict:
    return {
        "definition_id": "def-recall",
        "version": "v1",
        "metric_name": "kb.recall_at_5",
        "target_kind": "retrieval",
        "method": "deterministic",
        "definition_hash": "d" * 64,
        "definition": {
            "definition_id": "def-recall",
            "version": "v1",
            "metric_name": "kb.recall_at_5",
            "method": "deterministic",
            "output_type": "number",
            "range_or_categories": [0, 1],
        },
    }


async def _deliverable_payload(
    sink: LangfuseScoreSink,
    *,
    kind: str = "observation",
    result_override: dict | None = None,
    definition_override: dict | None = None,
) -> dict:
    """经真实投影构造冻结 payload（含 configId 与目标绑定字段）。"""
    target = (
        {
            "service": "n-agent",
            "kind": "retrieval",
            "subject_id": "sub-1",
            "subject_revision": "r1",
            "trace_id": TRACE_ID,
            "span_id": SPAN_ID,
        }
        if kind == "observation"
        else {
            "service": "n-agent",
            "kind": "session_feedback",
            "subject_id": "sub-1",
            "subject_revision": "r1",
            "session_id": "sess-1",
        }
    )
    definition = _definition()
    if definition_override is not None:
        definition = {**definition, **definition_override}
    result = {
        "result_id": "res-1",
        "job_id": "job-1",
        "provenance": "automatic",
        "metric_name": "kb.recall_at_5",
        "metric_version": "v1",
        "status": "value",
        "typed_value": 0.8,
        "passed": None,
    }
    if result_override is not None:
        result = {**result, **result_override}
    context = {
        "result": result,
        "target": target,
        "definition": definition,
        "linkability": {"otel_enabled": True, "sampled": True},
        "projection_version": "v1",
    }
    projection = await sink.project(context)
    assert projection["outcome"] == "deliverable"
    return projection["payload"]


def _remote_record(payload: dict, **overrides) -> dict:
    """远端 v3 条目（core/subject/details 随条目返回）。overrides 显式
    置 None 表示字段缺失（不可核），非 None 表示覆盖。"""
    record = {
        "id": payload["id"],
        "projectId": PROJECT,
        "timestamp": "2026-11-11T00:00:00.000000Z",
        "source": "API",
        "name": payload.get("name"),
        "value": payload.get("value"),
        "dataType": payload.get("dataType"),
        "environment": "default",
    }
    for field in ("traceId", "observationId", "sessionId", "configId"):
        if payload.get(field) is not None:
            record[field] = payload[field]
    record.update(overrides)
    return record


# ---------------------------------------------------------------------------
# read_back：分页至游标结束 / 重叠页去重 / 重复游标失败
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["observation", "session"])
async def test_read_back_v3_subject_and_cursor(kind):
    api = _make_sink_ready_api()
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink, kind=kind)
    record = _remote_record(payload)
    if kind == "observation":
        subject = {
            "kind": kind, "id": record.pop("observationId"),
            "traceId": record.pop("traceId"),
        }
    else:
        subject = {"kind": kind, "id": record.pop("sessionId")}
    record["subject"] = subject

    def read_scores(request):
        assert request.url.params["id"] == payload["id"]
        assert request.url.params["fields"] == "details,subject"
        assert "page" not in request.url.params
        cursor = request.url.params.get("cursor")
        assert cursor in (None, "opaque-cursor")
        return httpx.Response(200, json={
            "data": [record] if cursor else [],
            "meta": {"limit": 1, "cursor": None if cursor else "opaque-cursor"},
        })

    sink = _make_sink(read_scores)
    read_back = await sink.read_back(payload["id"])
    assert await sink.verify_detailed(payload, read_back) == (True, "verified")


async def test_read_back_paginates_to_cursor_end_with_overlap():
    """分页回读至结束：页间重叠的同一条记录按远端记录身份去重，不判
    duplicate，单条时仍返回记录本体（兼容形状）。"""
    api = _make_sink_ready_api()
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    await sink.send(payload)
    record = _remote_record(payload)
    api.pages = [
        [record, dict(record, timestamp="2026-11-11T00:01:00.000000Z")],
        [record],
    ]
    read_back = await sink.read_back(payload["id"])
    assert isinstance(read_back, dict)
    assert "records" not in read_back
    verified, reason = await sink.verify_detailed(payload, read_back)
    assert verified is True
    assert reason == "verified"


async def test_read_back_repeated_cursor_is_readback_failed():
    """远端翻页游标不推进（重复游标）：回读失败，不据部分数据下结论。"""
    api = _make_sink_ready_api(mode="loop")
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    await sink.send(payload)
    read_back = await sink.read_back(payload["id"])
    assert isinstance(read_back, dict)
    assert read_back.get("readback_failed") is True
    verified, reason = await sink.verify_detailed(payload, read_back)
    assert (verified, reason) == (False, "readback_failed")


async def test_read_back_page_cap_is_readback_failed():
    """回读安全上界（_READBACK_MAX_PAGES）：游标持续推进的异常远端按
    回读失败处理，不无限翻页。"""
    api = _make_sink_ready_api(mode="endless")
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    await sink.send(payload)
    read_back = await sink.read_back(payload["id"])
    assert isinstance(read_back, dict)
    assert read_back.get("readback_failed") is True
    verified, reason = await sink.verify_detailed(payload, read_back)
    assert (verified, reason) == (False, "readback_failed")
    # 恰好在安全上界处停止（不无限翻页）
    page_requests = [
        r for r in api.requests
        if r.method == "GET" and r.url.path == "/api/public/v3/scores"
    ]
    assert len(page_requests) == sink._READBACK_MAX_PAGES


async def test_read_back_string_meta_falls_back_to_single_page():
    """合同外形态：meta.page/totalPages 为字符串（非整数）-> 视为单页
    合同，游标结束（不判回读失败，也不无限翻页）。"""
    api = _make_sink_ready_api(mode="string_meta")
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    await sink.send(payload)
    api.pages = [[_remote_record(payload)]]
    read_back = await sink.read_back(payload["id"])
    assert isinstance(read_back, dict)
    assert "records" not in read_back
    verified, reason = await sink.verify_detailed(payload, read_back)
    assert (verified, reason) == (True, "verified")


async def test_read_back_absent_returns_none():
    """远端无记录（空列表）仍返回 None：兼容删除传播存在性检查与
    “2xx 后暂不可见”的有界等待。"""
    api = _make_sink_ready_api(read_back_none=True)
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    assert await sink.read_back(payload["id"]) is None


async def test_read_back_multi_distinct_records_shape():
    """去重后多条独立记录：以 records 列表返回（duplicate 判定交给
    核验，不在回读阶段丢弃证据）。"""
    api = _make_sink_ready_api()
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    await sink.send(payload)
    first = _remote_record(payload)
    second = _remote_record(payload, value=0.1)
    api.pages = [[first], [second]]
    read_back = await sink.read_back(payload["id"])
    assert isinstance(read_back, dict)
    assert read_back.get("readback_failed") is False
    assert read_back["records"] == [first, second]


def _make_sink_ready_api(**kwargs) -> PagingLangfuseAPI:
    """预置 score-configs 可解析的 fake（project 阶段创建 config）。"""
    return PagingLangfuseAPI(**kwargs)


# ---------------------------------------------------------------------------
# verify_detailed：结构化绑定核验
# ---------------------------------------------------------------------------


async def test_verify_binding_full_match_is_verified():
    api = PagingLangfuseAPI()
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    verified, reason = await sink.verify_detailed(
        payload, _remote_record(payload)
    )
    assert verified is True
    assert reason == "verified"


async def test_verify_binding_full_match_end_to_end():
    """端到端：POST 2xx 后分页回读（含绑定字段）完全匹配 -> verified。"""
    api = PagingLangfuseAPI()
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    await sink.send(payload)
    record = _remote_record(payload)
    api.pages = [[record]]
    read_back = await sink.read_back(payload["id"])
    verified, reason = await sink.verify_detailed(payload, read_back)
    assert (verified, reason) == (True, "verified")


@pytest.mark.parametrize(
    "missing_field", ["traceId", "observationId", "configId"]
)
async def test_verify_missing_binding_field_is_unverifiable(missing_field):
    """缺任一必核绑定字段 -> (False, "unverifiable")：严格失败，禁止仅凭
    ID 和值推断绑定正确。"""
    api = PagingLangfuseAPI()
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    record = _remote_record(payload)
    del record[missing_field]
    verified, reason = await sink.verify_detailed(payload, record)
    assert (verified, reason) == (False, "unverifiable")


@pytest.mark.parametrize(
    "empty_field", ["traceId", "observationId", "configId"]
)
async def test_verify_empty_binding_field_is_unverifiable(empty_field):
    api = PagingLangfuseAPI()
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    record = _remote_record(payload, **{empty_field: ""})
    verified, reason = await sink.verify_detailed(payload, record)
    assert (verified, reason) == (False, "unverifiable")


async def test_verify_trace_without_span_is_unverifiable():
    """observation 评分必须真实 trace+span：远端只有 traceId（缺
    observationId）不得借父回合身份推断绑定正确。"""
    api = PagingLangfuseAPI()
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    record = _remote_record(payload)
    del record["observationId"]
    verified, reason = await sink.verify_detailed(payload, record)
    assert (verified, reason) == (False, "unverifiable")


async def test_verify_session_score_binding():
    """session 评分分目标核验：sessionId + configId 全匹配 -> verified；
    缺 sessionId / 缺 configId -> unverifiable。"""
    api = PagingLangfuseAPI()
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink, kind="session")
    verified, reason = await sink.verify_detailed(
        payload, _remote_record(payload)
    )
    assert (verified, reason) == (True, "verified")
    no_session = _remote_record(payload)
    del no_session["sessionId"]
    assert await sink.verify_detailed(payload, no_session) == (
        False,
        "unverifiable",
    )
    no_config = _remote_record(payload)
    del no_config["configId"]
    assert await sink.verify_detailed(payload, no_config) == (
        False,
        "unverifiable",
    )


async def test_verify_duplicate_distinct_records():
    """同外部 ID 不同记录（按远端记录身份去重后仍多条）-> duplicate。"""
    api = PagingLangfuseAPI()
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    records = [
        _remote_record(payload),
        _remote_record(payload, value=0.1),
    ]
    verified, reason = await sink.verify_detailed(
        payload, {"records": records}
    )
    assert (verified, reason) == (False, "duplicate")


async def test_verify_identical_record_copies_are_not_duplicate():
    """完全相同的记录副本（页间重叠直传）不算 duplicate。"""
    api = PagingLangfuseAPI()
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    record = _remote_record(payload)
    verified, reason = await sink.verify_detailed(
        payload, {"records": [record, dict(record)]}
    )
    assert (verified, reason) == (True, "verified")


@pytest.mark.parametrize(
    "mutation",
    [
        {"value": 0.1},
        {"dataType": "BOOLEAN"},
        {"name": "kb.recall_at_5.v2"},
        {"traceId": "c" * 32},
        {"observationId": "d" * 16},
        {"configId": "cfg-9"},
        {"sessionId": "sess-9"},
    ],
)
async def test_verify_field_or_binding_drift_is_mismatch(mutation):
    """值/类型/指标版本/目标绑定任一不符 -> mismatch（错绑不记重复）。"""
    api = PagingLangfuseAPI()
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    record = _remote_record(payload, **mutation)
    verified, reason = await sink.verify_detailed(payload, record)
    assert (verified, reason) == (False, "mismatch")


async def test_verify_remote_id_or_project_drift_is_mismatch():
    api = PagingLangfuseAPI()
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    assert await sink.verify_detailed(
        payload, _remote_record(payload, id="other-id")
    ) == (False, "mismatch")
    assert await sink.verify_detailed(
        payload, _remote_record(payload, projectId="other-project")
    ) == (False, "mismatch")


async def test_verify_recomputed_external_id_checked():
    """外部 ID 由冻结项目、result_id 与投影版本重算并与远端 id 比对：
    payload.id 与重算值分叉（冻结 payload 身份损坏）或远端 id 不符均
    mismatch。"""
    api = PagingLangfuseAPI()
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    record = _remote_record(payload)
    # 正常路径：重算值与 payload/远端一致
    assert await sink.verify_detailed(
        payload, record, result_id="res-1", projection_version="v1"
    ) == (True, "verified")
    # 冻结 payload 身份损坏（id 被改写）
    tampered = dict(payload, id="tampered-id")
    assert await sink.verify_detailed(
        tampered, record, result_id="res-1", projection_version="v1"
    ) == (False, "mismatch")
    # 远端 id 与重算外部 ID 不符
    assert await sink.verify_detailed(
        payload,
        _remote_record(payload, id="remote-other"),
        result_id="res-1",
        projection_version="v1",
    ) == (False, "mismatch")


async def test_verify_pair_args_required_together():
    """result_id 与 projection_version 必须成对提供（重算外部 ID 的
    双输入）：只传其一抛 ValueError，不静默回退 payload["id"]。"""
    api = PagingLangfuseAPI()
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    record = _remote_record(payload)
    with pytest.raises(ValueError):
        await sink.verify_detailed(
            payload, record, result_id="res-1"
        )
    with pytest.raises(ValueError):
        await sink.verify_detailed(
            payload, record, projection_version="v1"
        )


async def test_verify_boolean_value_round_trip():
    """BOOLEAN 回读往返：本地 payload 恒为 int 0/1（_convert_value），
    远端 value 为 True/False（JSON bool）按 Python 相等比较判匹配；
    dataType 单独核对。"""
    api = PagingLangfuseAPI()
    sink = _make_sink(api)
    payload = await _deliverable_payload(
        sink,
        result_override={"typed_value": True, "passed": True},
        definition_override={
            "definition": {
                "definition_id": "def-bool",
                "version": "v1",
                "metric_name": "kb.recall_at_5",
                "method": "deterministic",
                "output_type": "boolean",
                "range_or_categories": None,
            },
        },
    )
    assert payload["value"] == 1
    assert payload["dataType"] == "BOOLEAN"
    remote = _remote_record(payload, value=True)
    verified, reason = await sink.verify_detailed(
        payload, remote, result_id="res-1", projection_version="v1"
    )
    assert (verified, reason) == (True, "verified")
    # 数值漂移仍 mismatch
    assert await sink.verify_detailed(
        payload, _remote_record(payload, value=False)
    ) == (False, "mismatch")


async def test_verify_missing_when_read_back_none():
    """2xx 后暂不可见（回读 None）-> (False, "missing")：按原策略同 ID
    退避重试，不 verified。"""
    api = PagingLangfuseAPI()
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    assert await sink.verify_detailed(payload, None) == (False, "missing")
    assert await sink.verify_detailed(
        payload, {"readback_failed": False, "records": []}
    ) == (False, "missing")


async def test_verify_readback_failed_flag_reason():
    api = PagingLangfuseAPI()
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    verified, reason = await sink.verify_detailed(
        payload, {"readback_failed": True, "records": []}
    )
    assert (verified, reason) == (False, "readback_failed")


async def test_verify_bool_method_contract_preserved():
    """兼容合同：async verify(payload, read_back) -> bool 保留且语义不变
    （返回布尔而非元组，禁止消费方对元组判真）。"""
    api = PagingLangfuseAPI()
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    result = await sink.verify(payload, _remote_record(payload))
    assert isinstance(result, bool) and result is True
    # 缺绑定字段的降级四字段匹配：bool verify 按既有兼容语义仍 True
    legacy_record = {
        "id": payload["id"],
        "name": payload["name"],
        "value": payload["value"],
        "dataType": payload["dataType"],
    }
    legacy = await sink.verify(payload, legacy_record)
    assert isinstance(legacy, bool) and legacy is True
    assert await sink.verify(payload, None) is False


# ---------------------------------------------------------------------------
# 对账前置：unlinked / 2xx 仅 accepted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("flag", ["sampled", "otel_enabled"])
async def test_unlinked_when_otel_disabled_or_unsampled(flag):
    api = PagingLangfuseAPI()
    sink = _make_sink(api)

    context = {
        "result": {
            "result_id": "res-1",
            "job_id": "job-1",
            "provenance": "automatic",
            "metric_name": "kb.recall_at_5",
            "metric_version": "v1",
            "status": "value",
            "typed_value": 0.8,
            "passed": None,
        },
        "target": {
            "service": "n-agent",
            "kind": "retrieval",
            "subject_id": "sub-1",
            "subject_revision": "r1",
            "trace_id": TRACE_ID,
            "span_id": SPAN_ID,
        },
        "definition": _definition(),
        "linkability": {"otel_enabled": True, "sampled": True, flag: False},
        "projection_version": "v1",
    }
    projection = await sink.project(context)
    assert projection["outcome"] == "unlinked"
    assert api.requests == []


async def test_send_2xx_is_accepted_only():
    """2xx 仅 accepted：回读暂不可见时核验为 missing，等待关联由调度器
    同 ID 有界重试，绝不跳级 verified。"""
    api = _make_sink_ready_api(read_back_none=True)
    sink = _make_sink(api)
    payload = await _deliverable_payload(sink)
    external_id = await sink.send(payload)
    assert external_id == payload["id"]
    read_back = await sink.read_back(external_id)
    assert read_back is None
    assert await sink.verify_detailed(payload, read_back) == (
        False,
        "missing",
    )


# ---------------------------------------------------------------------------
# worker：结构化核验显式消费（同 ID 退避重试，不 verified 不 dead_letter）
# ---------------------------------------------------------------------------


async def test_worker_unverifiable_readback_stays_unverified(tmp_path):
    """回读缺绑定字段（旧版降级条目）：worker 结构化核验判 unverifiable，
    不 verified，按原策略同 ID 退避重试。"""
    harness = DeliveryHarness(tmp_path)
    rows = await harness.seed()
    delivery_id = rows[0]["delivery_id"]
    # 名/值/类型均匹配但无绑定字段：专测缺绑定字段 -> unverifiable
    degraded = {
        "name": "kb.recall_at_5.v1",
        "value": 0.8,
        "dataType": "NUMERIC",
    }
    api = LangfuseTestAPI(read_back=degraded)
    worker = _make_worker(harness.store, {"langfuse": _langfuse_sink(api)})
    await worker.run_once()
    row = await harness.store.get_delivery(delivery_id)
    assert row["status"] == "retry_wait"
    assert row["last_error_type"] == "verify_pending"


class DuplicateReadbackAPI(LangfuseTestAPI):
    """v3 回读返回同外部 ID 两条不同记录（duplicate 注入）。"""

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == (
            "/api/public/v3/scores"
        ):
            external_id = request.url.params.get("id")
            if not self.posts:
                return httpx.Response(200, json={"data": []})
            record = LangfuseTestAPI._read_back_body(
                self.posts[-1], external_id
            )
            divergent = dict(record, value=0.1)
            return httpx.Response(
                200, json={"data": [record, divergent]}
            )
        return await super().__call__(request)


async def test_worker_duplicate_readback_stays_unverified(tmp_path):
    """同外部 ID 多条独立记录：worker 判 duplicate，不 verified，退避
    重试同 ID。"""
    harness = DeliveryHarness(tmp_path)
    rows = await harness.seed()
    delivery_id = rows[0]["delivery_id"]
    api = DuplicateReadbackAPI()
    worker = _make_worker(harness.store, {"langfuse": _langfuse_sink(api)})
    await worker.run_once()
    row = await harness.store.get_delivery(delivery_id)
    assert row["status"] == "retry_wait"
    assert row["last_error_type"] == "verify_pending"


async def test_worker_not_yet_visible_recovers_same_id(tmp_path):
    """2xx 暂不可见 + 停机恢复：首次回读为空 -> retry_wait(verify_pending)；
    重启后（新 worker、回读可见）同 ID 重投收敛 verified。"""
    harness = DeliveryHarness(tmp_path)
    rows = await harness.seed()
    delivery_id = rows[0]["delivery_id"]
    api = LangfuseTestAPI(read_back=None)
    worker = _make_worker(
        harness.store,
        {"langfuse": _langfuse_sink(api)},
        retry_backoff_base_seconds=0.01,
        retry_backoff_max_seconds=0.05,
    )
    await worker.run_once()
    row = await harness.store.get_delivery(delivery_id)
    assert row["status"] == "retry_wait"
    assert row["last_error_type"] == "verify_pending"
    frozen_id = row["external_id"]
    # 停机恢复：退避到期后由新 worker 实例重领，同 ID 收敛 verified
    await asyncio.sleep(0.06)
    recovery_api = LangfuseTestAPI()
    recovery_worker = _make_worker(
        harness.store, {"langfuse": _langfuse_sink(recovery_api)}
    )
    assert await recovery_worker.run_once() == delivery_id
    final = await harness.store.get_delivery(delivery_id)
    assert final["status"] == "verified"
    assert final["external_id"] == frozen_id
    assert len(recovery_api.score_posts()) == 1
