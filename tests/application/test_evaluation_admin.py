# app.application.evaluation_admin 用例测试（plan-261112 Task 5 S1）。
#
# 覆盖评估器管理用例：
# - capabilities()：能力目录（deterministic 六指标固定组合 / llm_judge 就绪
#   门控 / human online_forbidden），未注册组合不得宣称可执行
# - create_definition：服务端构造 EvaluatorDefinition（白名单、未知参数拒
#   绝、material_hash 服务端生成）、unsupported_capability、幂等与冲突
# - list_definitions：定义 + usage 联合投影、method/target_kind 过滤、
#   cursor 分页、脱敏
# - get_definition_detail：完整契约 + usage + 只读校准摘要（passed/advisory/
#   未校准 None）
# - set_definition_usage：human 禁启用、CAS 经 store、返回新 usage
from __future__ import annotations

import hashlib

import pytest

from app.application.evaluation_admin import EvaluationAdminService
from app.application.evaluation_service import definition_from_mapping
from app.application.evaluation_calibration import calibration_definition_hash
from app.domain.evaluation.errors import (
    EvaluationConflictError,
    EvaluationNotFoundError,
)
from app.domain.evaluation.models import EvaluationValidationError
from app.infrastructure.evaluation.store import SQLiteEvaluationStore


UTC_TS = "2026-11-12T00:00:00+00:00"


@pytest.fixture
def store(tmp_path):
    return SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))


@pytest.fixture
def admin(store):
    # T4：judge_ready 改为 async callable（组合根供给判定含 Provider
    # secret 异步读取，无同步变体）
    async def _judge_ready() -> bool:
        return False

    return EvaluationAdminService(
        store, judge_ready=_judge_ready, service="dashboard"
    )


def deterministic_payload(**overrides):
    payload = {
        "definition_id": "kb.recall_at_5",
        "version": "v1",
        "metric_name": "kb.recall_at_5",
        "target_kind": "retrieval",
        "method": "deterministic",
        "output_type": "number",
        "range_or_categories": [0.0, 1.0],
    }
    payload.update(overrides)
    return payload


def judge_payload(**overrides):
    payload = {
        "definition_id": "agent.answer_relevance",
        "version": "v1",
        "metric_name": "agent.answer_relevance",
        "target_kind": "agent_run",
        "method": "llm_judge",
        "output_type": "number",
        "judge_model": "judge-model-a",
        "judge_params": {"temperature": 0},
        "required_fields": ["request", "answer"],
    }
    payload.update(overrides)
    return payload


def human_payload(**overrides):
    payload = {
        "definition_id": "review.manual_score",
        "version": "v1",
        "metric_name": "review.manual_score",
        "target_kind": "agent_run",
        "method": "human",
        "output_type": "number",
        "range_or_categories": [0.0, 5.0],
    }
    payload.update(overrides)
    return payload


async def _enable_usage(store, definition_id, version):
    """显式启用 usage（注册已写 revision=1 的 disabled 行，CAS 用当前 revision）。"""
    usage = await store.get_definition_usage(definition_id, version)
    return await store.upsert_definition_usage(
        definition_id,
        version,
        online_enabled=True,
        expected_revision=usage["revision"] if usage else 0,
        updated_by="test",
    )


# ---------------------------------------------------------------------------
# capabilities
# ---------------------------------------------------------------------------


class TestCapabilities:
    async def test_deterministic_entries_fixed_combos(self, admin):
        catalog = await admin.capabilities()
        deterministic = [
            e for e in catalog["entries"] if e["method"] == "deterministic"
        ]
        got = {
            (e["metric_name"], tuple(e["target_kind"]), e["output_type"])
            for e in deterministic
        }
        # metrics_deterministic 六指标的目标适配（kb.* -> retrieval /
        # agent.* -> agent_run + experiment_item 多值正本，T4 目录投影
        # 为数组），与 worker _DETERMINISTIC_HANDLERS 一致
        assert got == {
            ("kb.recall_at_5", ("retrieval",), "number"),
            ("kb.ndcg_at_5", ("retrieval",), "number"),
            ("kb.mrr_at_5", ("retrieval",), "number"),
            (
                "agent.task_success",
                ("agent_run", "experiment_item"),
                "boolean",
            ),
            (
                "agent.tool_contract",
                ("agent_run", "experiment_item"),
                "boolean",
            ),
            (
                "agent.scenario_assertions",
                ("agent_run", "experiment_item"),
                "boolean",
            ),
        }
        assert all(
            e["executable"] is True and e["judge_required"] is False
            for e in deterministic
        )

    async def test_judge_entries_gated_on_judge_ready(self, store):
        async def _off() -> bool:
            return False

        admin_off = EvaluationAdminService(
            store, judge_ready=_off, service="dashboard"
        )
        catalog = await admin_off.capabilities()
        judge = [e for e in catalog["entries"] if e["method"] == "llm_judge"]
        assert judge
        assert all(e["judge_required"] is True for e in judge)
        assert all(e["executable"] is False for e in judge)
        assert catalog["judge_configured"] is False

        async def _on() -> bool:
            return True

        admin_on = EvaluationAdminService(
            store, judge_ready=_on, service="dashboard"
        )
        catalog_on = await admin_on.capabilities()
        judge_on = [
            e for e in catalog_on["entries"] if e["method"] == "llm_judge"
        ]
        assert all(e["executable"] is True for e in judge_on)
        assert catalog_on["judge_configured"] is True

    async def test_human_entries_forbidden_online(self, admin):
        catalog = await admin.capabilities()
        human = [e for e in catalog["entries"] if e["method"] == "human"]
        # T4：human 按三种 output_type 各一条记录，每条声明完整目标数组
        assert len(human) == 3
        assert {e["output_type"] for e in human} == {
            "number",
            "boolean",
            "categorical",
        }
        assert all(
            e["target_kind"] == ["agent_run", "retrieval"] for e in human
        )
        assert all(e["online_forbidden"] is True for e in human)
        assert all(e["executable"] is False for e in human)

    async def test_capability_catalog_ordering_multi_target(self, admin):
        """目录排序（T4）：方法 LLM Judge > 确定性公式 > 人工评分；维度
        正确 > 完整 > 相关 > 忠实 > 其它，kb.context_relevance 固定在
        LLM Judge 组末尾；目标数组不破坏确定性排序。"""
        catalog = await admin.capabilities()
        entries = catalog["entries"]
        methods = [e["method"] for e in entries]
        # 方法分组顺序：llm_judge 全部在前，human 全部在后
        assert methods == sorted(
            methods,
            key=lambda m: {"llm_judge": 0, "deterministic": 1, "human": 2}[m],
        )
        judge_metrics = [
            e["metric_name"] for e in entries if e["method"] == "llm_judge"
        ]
        # kb.context_relevance 固定在 LLM Judge 组末尾（产品排序要求）
        assert judge_metrics[-1] == "kb.context_relevance"
        # 目标均为数组投影
        assert all(isinstance(e["target_kind"], list) for e in entries)

    async def test_no_unregistered_combo_claimed_executable(self, admin):
        catalog = await admin.capabilities()
        executable = {
            (e["metric_name"], e["method"], tuple(e["target_kind"]))
            for e in catalog["entries"]
            if e["executable"]
        }
        # judge_ready=False：可执行组合只有 deterministic 六指标（目标为
        # 数组正本：agent.* 双目标、kb.* retrieval）
        assert executable == {
            ("kb.recall_at_5", "deterministic", ("retrieval",)),
            ("kb.ndcg_at_5", "deterministic", ("retrieval",)),
            ("kb.mrr_at_5", "deterministic", ("retrieval",)),
            (
                "agent.task_success",
                "deterministic",
                ("agent_run", "experiment_item"),
            ),
            (
                "agent.tool_contract",
                "deterministic",
                ("agent_run", "experiment_item"),
            ),
            (
                "agent.scenario_assertions",
                "deterministic",
                ("agent_run", "experiment_item"),
            ),
        }


# ---------------------------------------------------------------------------
# create_definition
# ---------------------------------------------------------------------------


class TestCreateDefinition:
    async def test_creates_definition_with_latest_usage_enabled(self, admin, store):
        outcome = await admin.create_definition(deterministic_payload())

        definition = outcome["definition"]
        assert definition["definition_id"] == "kb.recall_at_5"
        assert definition["version"] == "v1"
        assert definition["method"] == "deterministic"
        assert definition["target_kind"] == ["retrieval"]
        assert definition["output_type"] == "number"
        # 服务端生成 material_hash（deterministic 无外部材料 -> 空）
        assert definition["material_hash"] == {}

        usage = outcome["usage"]
        assert usage["definition_id"] == "kb.recall_at_5"
        assert usage["definition_version"] == "v1"
        assert usage["online_enabled"] is True
        assert usage["revision"] == 1
        assert usage["updated_by"] == "dashboard"
        stored = await store.get_definition_usage("kb.recall_at_5", "v1")
        assert stored is not None
        assert stored["online_enabled"] is True

    async def test_upgrade_new_version_defaults_enabled_and_retires_old(
        self, admin, store
    ):
        """最新版本始终在线启用：首次注册与升级新版都自动启用，同 ID
        旧版本同事务自动停用。"""
        first = await admin.create_definition(deterministic_payload())
        assert first["usage"]["online_enabled"] is True

        second = await admin.create_definition(
            deterministic_payload(version="v2", timeout_seconds=120)
        )
        assert second["usage"]["online_enabled"] is True
        assert second["usage"]["revision"] == 1
        old_usage = await store.get_definition_usage("kb.recall_at_5", "v1")
        assert old_usage["online_enabled"] is False
        assert old_usage["revision"] == 2

    async def test_upgrade_human_new_version_stays_disabled(self, admin, store):
        """human 方法升级到新版不默认启用（人工评估不进在线统计）。"""
        await admin.create_definition(human_payload())
        second = await admin.create_definition(human_payload(version="v2"))
        assert second["usage"]["online_enabled"] is False
        stored = await store.get_definition_usage("review.manual_score", "v2")
        assert stored is not None
        assert stored["online_enabled"] is False

    async def test_unknown_params_rejected(self, admin):
        with pytest.raises(EvaluationValidationError):
            await admin.create_definition(
                deterministic_payload(code="print('hi')")
            )

    async def test_material_hash_server_side_for_judge_rubric(self, admin):
        rubric = "回答必须直接解决请求"
        outcome = await admin.create_definition(
            judge_payload(judge_params={"temperature": 0, "rubric": rubric})
        )
        expected = hashlib.sha256(rubric.encode("utf-8")).hexdigest()
        assert outcome["definition"]["material_hash"] == {"rubric": expected}
        # 客户端伪造 material_hash 属未知参数
        with pytest.raises(EvaluationValidationError):
            await admin.create_definition(
                judge_payload(material_hash={"rubric": "f" * 64})
            )

    async def test_deterministic_only_builtin_combos(self, admin):
        # 组合不在能力目录：metric 不认识
        with pytest.raises(EvaluationValidationError) as exc:
            await admin.create_definition(
                deterministic_payload(
                    definition_id="custom.metric",
                    version="v1",
                    metric_name="custom.metric",
                )
            )
        assert getattr(exc.value, "code", None) == "unsupported_capability"
        # 组合不在能力目录：目标错配
        with pytest.raises(EvaluationValidationError) as exc:
            await admin.create_definition(
                deterministic_payload(target_kind="agent_run")
            )
        assert getattr(exc.value, "code", None) == "unsupported_capability"
        # deterministic 不接收 judge 材料 / 额外 required_fields
        with pytest.raises(EvaluationValidationError):
            await admin.create_definition(
                deterministic_payload(judge_model="judge-model-a")
            )
        with pytest.raises(EvaluationValidationError):
            await admin.create_definition(
                deterministic_payload(required_fields=["query"])
            )

    async def test_llm_judge_validations(self, admin):
        # 显式空串仍拒绝（空串 = 未声明，不是跟随默认；T4 起 None 合法）
        with pytest.raises(EvaluationValidationError):
            await admin.create_definition(judge_payload(judge_model=""))
        # 未知 judge 参数拒绝
        with pytest.raises(EvaluationValidationError):
            await admin.create_definition(
                judge_payload(judge_params={"temperature": 0, "foo": 1})
            )
        # temperature 越界
        with pytest.raises(EvaluationValidationError):
            await admin.create_definition(
                judge_payload(judge_params={"temperature": 3})
            )
        # 组合不在能力目录（metric 不认识 / 目标错配）
        with pytest.raises(EvaluationValidationError) as exc:
            await admin.create_definition(
                judge_payload(
                    definition_id="custom.judge",
                    metric_name="custom.judge",
                )
            )
        assert getattr(exc.value, "code", None) == "unsupported_capability"
        with pytest.raises(EvaluationValidationError) as exc:
            await admin.create_definition(
                judge_payload(
                    definition_id="kb.context_relevance",
                    metric_name="kb.context_relevance",
                    target_kind="agent_run",
                )
            )
        assert getattr(exc.value, "code", None) == "unsupported_capability"
        # 合法创建
        outcome = await admin.create_definition(judge_payload())
        assert outcome["definition"]["judge_model"] == "judge-model-a"

    async def test_judge_params_boundaries(self, admin):
        # temperature=2 为合法上界
        outcome = await admin.create_definition(
            judge_payload(version="v-t2", judge_params={"temperature": 2})
        )
        assert outcome["definition"]["judge_params"] == {"temperature": 2}
        # temperature=True 拒绝（bool 不是数值）
        with pytest.raises(EvaluationValidationError):
            await admin.create_definition(
                judge_payload(judge_params={"temperature": True})
            )
        # rubric 空白串拒绝
        with pytest.raises(EvaluationValidationError):
            await admin.create_definition(
                judge_payload(judge_params={"rubric": "  "})
            )
        # self_judge 非布尔拒绝
        with pytest.raises(EvaluationValidationError):
            await admin.create_definition(
                judge_payload(judge_params={"self_judge": "yes"})
            )

    async def test_human_evidence_policy_strict(self, admin):
        """human evidence_policy：缺省 actor_submission；显式传入必须为
        非空字符串，非字符串与空串/空白串显式拒绝（不静默强转或映射默认）。"""
        with pytest.raises(EvaluationValidationError):
            await admin.create_definition(human_payload(evidence_policy=123))
        with pytest.raises(EvaluationValidationError):
            await admin.create_definition(human_payload(evidence_policy=""))
        with pytest.raises(EvaluationValidationError):
            await admin.create_definition(human_payload(evidence_policy="  "))
        outcome = await admin.create_definition(
            human_payload(
                version="v-ep",
                evidence_policy="actor_submission",
                range_or_categories=[0.0, 5.0],
            )
        )
        assert outcome["definition"]["evidence_policy"] == "actor_submission"

    async def test_human_allows_three_output_types(self, admin):
        for output_type, extra in (
            ("number", {"range_or_categories": [0.0, 5.0]}),
            ("boolean", {"range_or_categories": None}),
            ("categorical", {"range_or_categories": ["good", "bad"]}),
        ):
            outcome = await admin.create_definition(
                human_payload(
                    version=f"v-{output_type}",
                    output_type=output_type,
                    **extra,
                )
            )
            assert outcome["definition"]["output_type"] == output_type
        # human 不接收 judge 材料
        with pytest.raises(EvaluationValidationError):
            await admin.create_definition(
                human_payload(judge_params={"temperature": 0})
            )

    async def test_ci_admissible_registered_as_declared(self, admin):
        outcome = await admin.create_definition(
            deterministic_payload(ci_admissible=True)
        )
        assert outcome["definition"]["ci_admissible"] is True

    async def test_idempotent_same_content_returns_existing_usage(self, admin, store):
        first = await admin.create_definition(deterministic_payload())
        # 用户显式启用后重放注册：停用状态不被复活
        await _enable_usage(store, "kb.recall_at_5", "v1")
        replay = await admin.create_definition(deterministic_payload())
        assert replay["definition"]["definition_id"] == "kb.recall_at_5"
        assert replay["definition"]["version"] == "v1"
        assert replay["usage"]["online_enabled"] is True
        assert replay["usage"]["revision"] == 2
        assert first["definition"]["timeout_seconds"]

    async def test_same_version_different_content_conflicts(self, admin):
        await admin.create_definition(deterministic_payload())
        with pytest.raises(EvaluationConflictError):
            await admin.create_definition(
                deterministic_payload(timeout_seconds=99)
            )

    async def test_fixed_branches_reject_ignored_fields(self, admin):
        """deterministic/llm_judge 的 evidence_policy/range_or_categories 为
        服务端固定值：非空传入显式拒绝，不静默忽略（白名单允许仅为 human
        传参）；显式 None 与"未传"等价，仍可创建。"""
        # deterministic：evidence_policy 固定 snapshot
        with pytest.raises(EvaluationValidationError):
            await admin.create_definition(
                deterministic_payload(evidence_policy="actor_submission")
            )
        # llm_judge：evidence_policy 固定 snapshot、range_or_categories 固定 None
        with pytest.raises(EvaluationValidationError):
            await admin.create_definition(
                judge_payload(evidence_policy="actor_submission")
            )
        with pytest.raises(EvaluationValidationError):
            await admin.create_definition(
                judge_payload(range_or_categories=[0.0, 1.0])
            )
        # 显式 None 仍允许
        outcome = await admin.create_definition(
            judge_payload(evidence_policy=None, range_or_categories=None)
        )
        assert outcome["definition"]["evidence_policy"] == "snapshot"
        assert outcome["definition"]["range_or_categories"] is None

    async def test_multi_target_string_equals_single_element_array(
        self, admin, store
    ):
        """T4 创建归一：单字符串与单元素数组等价（同内容幂等，不冲突）。"""
        first = await admin.create_definition(deterministic_payload())
        assert first["definition"]["target_kind"] == ["retrieval"]
        await _enable_usage(store, "kb.recall_at_5", "v1")
        replay = await admin.create_definition(
            deterministic_payload(target_kind=["retrieval"])
        )
        # 数组载荷命中同一不可变版本：usage 不被复活（仍是启用态）
        assert replay["usage"]["online_enabled"] is True
        assert replay["usage"]["revision"] == 2

    async def test_multi_target_reorder_idempotent_and_hetero_conflict(
        self, admin
    ):
        """T4 创建归一：数组重排得到相同身份（幂等不冲突）；同版本异内容
        保持 409 冲突方向。"""
        first = await admin.create_definition(
            deterministic_payload(
                definition_id="agent.task_success",
                metric_name="agent.task_success",
                output_type="boolean",
                range_or_categories=None,
                target_kind=["agent_run", "experiment_item"],
            )
        )
        assert first["definition"]["target_kind"] == [
            "agent_run",
            "experiment_item",
        ]
        replay = await admin.create_definition(
            deterministic_payload(
                definition_id="agent.task_success",
                metric_name="agent.task_success",
                output_type="boolean",
                range_or_categories=None,
                target_kind=["experiment_item", "agent_run"],
            )
        )
        assert replay["usage"]["revision"] == 1
        # 同版本异内容（多一个目标成员）冲突
        with pytest.raises(EvaluationConflictError):
            await admin.create_definition(
                deterministic_payload(
                    definition_id="agent.task_success",
                    metric_name="agent.task_success",
                    output_type="boolean",
                    range_or_categories=None,
                    target_kind=["agent_run"],
                )
            )

    async def test_multi_target_invalid_payload_shapes_rejected(self, admin):
        """T4 创建归一：空数组、重复成员、非字符串成员、未知成员、非法
        形状均协议错误（422 protocol_invalid 方向），不落账。"""
        bad_shapes = (
            deterministic_payload(target_kind=[]),
            deterministic_payload(target_kind=["retrieval", "retrieval"]),
            deterministic_payload(target_kind=[123]),
            deterministic_payload(target_kind=[None]),
            deterministic_payload(target_kind=123),
            deterministic_payload(target_kind=("retrieval",)),
            deterministic_payload(target_kind="   "),
        )
        for payload in bad_shapes:
            # 严格类型断言：7 组形状错误全部走 EvaluationValidationError
            # （HTTP 层映射 422 protocol_invalid），无默认值兜底
            with pytest.raises(EvaluationValidationError):
                await admin.create_definition(payload)
        # 未知成员保留 UnsupportedCapabilityError 类型化错误码
        with pytest.raises(EvaluationValidationError) as exc:
            await admin.create_definition(
                deterministic_payload(target_kind="bogus_kind")
            )
        assert getattr(exc.value, "code", None) == "unsupported_capability"
        page = await admin.list_definitions()
        assert page["items"] == []

    async def test_multi_target_whole_order_rejection_no_partial_write(
        self, admin, store
    ):
        """T4 整单拒绝：数组中任一成员超出所选方法能力即拒绝整个请求
        （部分匹配不算命中），定义与 usage 均不落账。"""
        # deterministic：retrieval 合法 + agent_run 超出 kb.recall_at_5 能力
        with pytest.raises(EvaluationValidationError) as exc:
            await admin.create_definition(
                deterministic_payload(target_kind=["retrieval", "agent_run"])
            )
        assert getattr(exc.value, "code", None) == "unsupported_capability"
        # llm_judge：agent.answer_relevance 仅支持 agent_run/experiment_item
        # （T3 双目标正本），retrieval 成员整单拒绝
        with pytest.raises(EvaluationValidationError) as exc:
            await admin.create_definition(
                judge_payload(target_kind=["agent_run", "retrieval"])
            )
        assert getattr(exc.value, "code", None) == "unsupported_capability"
        # human：白名单仅 agent_run/retrieval，session_feedback 整单拒绝
        with pytest.raises(EvaluationValidationError) as exc:
            await admin.create_definition(
                human_payload(target_kind=["agent_run", "session_feedback"])
            )
        assert getattr(exc.value, "code", None) == "unsupported_capability"
        # 定义与 usage 均未新增（部分匹配不落账）
        page = await admin.list_definitions()
        assert page["items"] == []
        assert await store.get_definition_usage("kb.recall_at_5", "v1") is None


# ---------------------------------------------------------------------------
# list_definitions
# ---------------------------------------------------------------------------


class TestListDefinitions:
    async def test_filters_method_and_kind_with_usage_projection(self, admin):
        await admin.create_definition(deterministic_payload())
        await admin.create_definition(
            judge_payload(
                definition_id="agent.answer_faithfulness",
                metric_name="agent.answer_faithfulness",
            )
        )
        await admin.create_definition(human_payload())

        page = await admin.list_definitions()
        assert len(page["items"]) == 3
        assert page["next_cursor"] is None
        by_id = {i["definition_id"]: i for i in page["items"]}
        # 定义 + usage 联合投影
        assert by_id["kb.recall_at_5"]["usage"]["online_enabled"] is True
        assert by_id["kb.recall_at_5"]["method"] == "deterministic"

        retrieval = await admin.list_definitions(target_kind="retrieval")
        assert {i["definition_id"] for i in retrieval["items"]} == {
            "kb.recall_at_5"
        }
        judged = await admin.list_definitions(method="llm_judge")
        assert {i["definition_id"] for i in judged["items"]} == {
            "agent.answer_faithfulness"
        }
        assert (page["total_count"], page["total_pages"]) == (3, 1)
        assert (retrieval["total_count"], retrieval["total_pages"]) == (1, 1)
        assert (judged["total_count"], judged["total_pages"]) == (1, 1)
        empty = await admin.list_definitions(method="missing", limit=2)
        assert (empty["total_count"], empty["total_pages"]) == (0, 1)

    async def test_invalid_cursor_rejected(self, admin):
        with pytest.raises(EvaluationValidationError):
            await admin.list_definitions(cursor="@@@")
        # 边界形态逐项拒绝：未来格式版本、JSON 数组载荷、缺 o 键、
        # 非 int / 负数偏移（bool 是 int 子类，须显式排除）
        import base64 as _base64
        import json as _json

        def _cursor(payload) -> str:
            return _base64.urlsafe_b64encode(
                _json.dumps(payload).encode("utf-8")
            ).decode("ascii")

        for payload in (
            {"v": 2, "o": 0},
            {"v": 0, "o": 0},
            [1, 2],
            {"v": 1},
            {"v": 1, "o": "1"},
            {"v": 1, "o": True},
            {"v": 1, "o": -1},
            {"v": 1, "o": 1.5},
        ):
            with pytest.raises(EvaluationValidationError):
                await admin.list_definitions(cursor=_cursor(payload))

    async def test_cursor_offset_beyond_total_returns_empty_page(self, admin):
        """超大偏移不报错：返回空页与真实总数（锁定现有行为）。"""
        await admin.create_definition(deterministic_payload())
        page = await admin.list_definitions(
            limit=2,
            cursor=EvaluationAdminService._encode_list_cursor(99),
        )
        assert page["items"] == []
        assert page["total_count"] == 1
        assert page["next_cursor"] is None

    async def test_cursor_pagination(self, admin):
        for idx, metric in enumerate(
            ("kb.recall_at_5", "kb.ndcg_at_5", "kb.mrr_at_5")
        ):
            await admin.create_definition(
                deterministic_payload(
                    definition_id=metric,
                    version="v1",
                    metric_name=metric,
                )
            )
        first = await admin.list_definitions(limit=2)
        assert len(first["items"]) == 2
        assert first["next_cursor"] is not None
        second = await admin.list_definitions(limit=2, cursor=first["next_cursor"])
        assert len(second["items"]) == 1
        assert second["next_cursor"] is None
        assert (first["total_count"], first["total_pages"]) == (3, 2)
        assert (second["total_count"], second["total_pages"]) == (3, 2)
        all_ids = [i["definition_id"] for i in first["items"]] + [
            i["definition_id"] for i in second["items"]
        ]
        assert all_ids == ["kb.mrr_at_5", "kb.ndcg_at_5", "kb.recall_at_5"]

    async def test_projection_is_sanitized(self, admin):
        await admin.create_definition(deterministic_payload())
        page = await admin.list_definitions()
        item = page["items"][0]
        allowed_keys = {
            "definition_id",
            "version",
            "metric_name",
            "target_kind",
            "method",
            "usage",
            "version_count",
            "history_version_count",
        }
        assert set(item.keys()) <= allowed_keys
        assert set(item["usage"].keys()) == {
            "online_enabled",
            "revision",
            "updated_at",
            "updated_by",
        }

    async def test_versions_grouped_to_latest_only(self, admin):
        # 同 definition_id 多版本：列表默认仅展示自然序最新版本，
        # 附 version_count（匹配计数）与 history_version_count（完整版本数）
        await admin.create_definition(deterministic_payload(version="v2"))
        await admin.create_definition(deterministic_payload(version="v10"))
        await admin.create_definition(deterministic_payload(version="v1"))
        page = await admin.list_definitions()
        assert len(page["items"]) == 1
        item = page["items"][0]
        assert item["version"] == "v10"
        assert item["version_count"] == 3
        assert item["history_version_count"] == 3
        assert item["target_kind"] == ["retrieval"]
        assert (page["total_count"], page["total_pages"]) == (1, 1)

        # definition_id 参数：返回全部版本，自然序新到旧，不分页
        history = await admin.list_definitions(
            definition_id="kb.recall_at_5")
        assert [i["version"] for i in history["items"]] == [
            "v10", "v2", "v1",
        ]
        assert history["next_cursor"] is None
        assert history["total_count"] == 3

    async def test_multi_target_same_id_aggregates_across_target_kinds(
        self, admin
    ):
        """T4 聚合键改为 definition_id：同 ID 多版本不同目标归同一聚合行，
        无筛选返回自然序最新匹配版本；目标筛选返回该成员命中的版本，
        version_count 只计匹配版本，history_version_count 始终为完整数。"""
        await admin.create_definition(
            deterministic_payload(
                definition_id="agent.task_success",
                metric_name="agent.task_success",
                output_type="boolean",
                range_or_categories=None,
                version="v1",
                target_kind="agent_run",
            )
        )
        await admin.create_definition(
            deterministic_payload(
                definition_id="agent.task_success",
                metric_name="agent.task_success",
                output_type="boolean",
                range_or_categories=None,
                version="v2",
                target_kind=["experiment_item"],
            )
        )
        # 无筛选：聚合为一行，取自然序最新匹配版本 v2
        page = await admin.list_definitions()
        assert len(page["items"]) == 1
        item = page["items"][0]
        assert (item["definition_id"], item["version"]) == (
            "agent.task_success",
            "v2",
        )
        assert item["target_kind"] == ["experiment_item"]
        assert item["version_count"] == 2
        assert item["history_version_count"] == 2
        assert (page["total_count"], page["total_pages"]) == (1, 1)
        # agent_run 筛选：返回 v1，version_count 只计匹配版本，
        # history_version_count 保持完整数 2
        filtered = await admin.list_definitions(target_kind="agent_run")
        assert len(filtered["items"]) == 1
        item = filtered["items"][0]
        assert item["version"] == "v1"
        assert item["target_kind"] == ["agent_run"]
        assert item["version_count"] == 1
        assert item["history_version_count"] == 2

    async def test_multi_target_pagination_natural_order_and_legacy_cursor(
        self, admin
    ):
        """T4 聚合后分页：v10 自然序压过 v2/v1，聚合行按 definition_id
        自然序分页；旧格式游标（无格式版本）按协议错误拒绝。"""
        import base64
        import json

        await admin.create_definition(
            deterministic_payload(
                definition_id="agent.task_success",
                metric_name="agent.task_success",
                output_type="boolean",
                range_or_categories=None,
                version="v1",
                target_kind="agent_run",
            )
        )
        await admin.create_definition(
            deterministic_payload(
                definition_id="agent.task_success",
                metric_name="agent.task_success",
                output_type="boolean",
                range_or_categories=None,
                version="v2",
                target_kind=["experiment_item"],
            )
        )
        await admin.create_definition(deterministic_payload(version="v1"))
        await admin.create_definition(deterministic_payload(version="v10"))
        # 聚合后 2 行：agent.task_success（v2 最新）+ kb.recall_at_5（v10）
        page = await admin.list_definitions()
        assert [i["definition_id"] for i in page["items"]] == [
            "agent.task_success",
            "kb.recall_at_5",
        ]
        assert page["items"][0]["version"] == "v2"
        assert page["items"][1]["version"] == "v10"
        assert page["items"][1]["version_count"] == 2
        assert (page["total_count"], page["total_pages"]) == (2, 1)
        # 聚合后翻页：limit=1 逐页取聚合行
        first = await admin.list_definitions(limit=1)
        assert [i["definition_id"] for i in first["items"]] == [
            "agent.task_success",
        ]
        assert first["next_cursor"] is not None
        assert (first["total_count"], first["total_pages"]) == (2, 2)
        second = await admin.list_definitions(
            limit=1, cursor=first["next_cursor"]
        )
        assert [i["definition_id"] for i in second["items"]] == [
            "kb.recall_at_5",
        ]
        assert second["next_cursor"] is None
        # 目标筛选：agent.task_success（无 retrieval 成员）被过滤出聚合
        retrieval = await admin.list_definitions(target_kind="retrieval")
        assert [i["definition_id"] for i in retrieval["items"]] == [
            "kb.recall_at_5",
        ]
        assert (retrieval["total_count"], retrieval["total_pages"]) == (1, 1)
        # 旧格式游标（无格式版本字段）：协议错误拒绝
        legacy_cursor = base64.urlsafe_b64encode(
            json.dumps({"o": 1}).encode("utf-8")
        ).decode("ascii")
        with pytest.raises(EvaluationValidationError):
            await admin.list_definitions(limit=1, cursor=legacy_cursor)

    async def test_multi_target_definition_id_path_full_timeline_and_join(
        self, admin
    ):
        """T4 历史 modal：definition_id 参数返回完整时间线（新到旧自然序
        不变）；显式目标/方法继续与 ID 取交集。"""
        await admin.create_definition(
            deterministic_payload(
                definition_id="agent.task_success",
                metric_name="agent.task_success",
                output_type="boolean",
                range_or_categories=None,
                version="v1",
                target_kind="agent_run",
            )
        )
        await admin.create_definition(
            deterministic_payload(
                definition_id="agent.task_success",
                metric_name="agent.task_success",
                output_type="boolean",
                range_or_categories=None,
                version="v2",
                target_kind=["experiment_item"],
            )
        )
        await admin.create_definition(
            deterministic_payload(
                definition_id="agent.task_success",
                metric_name="agent.task_success",
                output_type="boolean",
                range_or_categories=None,
                version="v3",
                target_kind=["agent_run", "experiment_item"],
            )
        )
        # 完整时间线：自然序新到旧，不分页
        history = await admin.list_definitions(
            definition_id="agent.task_success"
        )
        assert [i["version"] for i in history["items"]] == ["v3", "v2", "v1"]
        assert history["next_cursor"] is None
        assert history["total_count"] == 3
        # 显式目标交集：agent_run 命中 v1/v3
        joined = await admin.list_definitions(
            definition_id="agent.task_success", target_kind="agent_run"
        )
        assert [i["version"] for i in joined["items"]] == ["v3", "v1"]
        joined_item = await admin.list_definitions(
            definition_id="agent.task_success",
            target_kind="experiment_item",
        )
        assert [i["version"] for i in joined_item["items"]] == ["v3", "v2"]

    async def test_multi_target_variant_joined_into_same_aggregate(
        self, admin
    ):
        """T4 语义翻转：实验目标版本不再自成聚合行——同 definition_id
        不同目标的版本归入同一聚合行与同一历史时间线。"""
        from app.application.evaluation_service import EvaluationService
        from app.domain.evaluation.models import EvaluatorDefinition

        await admin.create_definition(deterministic_payload())
        variant = EvaluatorDefinition(
            definition_id="kb.recall_at_5",
            version="experiment-v1",
            metric_name="kb.recall_at_5",
            target_kind=("experiment_item",),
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
            ci_admissible=True,
        )
        await EvaluationService(
            admin._store
        ).register_definition(variant)
        # 单聚合行：experiment-v1 自然序在 v1 之前，最新为 v1
        page = await admin.list_definitions()
        assert len(page["items"]) == 1
        item = page["items"][0]
        assert item["version"] == "v1"
        assert item["target_kind"] == ["retrieval"]
        assert item["version_count"] == 2
        assert item["history_version_count"] == 2
        # 同一历史时间线包含两版本
        history = await admin.list_definitions(
            definition_id="kb.recall_at_5")
        assert [i["version"] for i in history["items"]] == [
            "v1", "experiment-v1",
        ]
        # 显式目标交集仍生效
        joined = await admin.list_definitions(
            definition_id="kb.recall_at_5", target_kind="retrieval")
        assert [i["version"] for i in joined["items"]] == ["v1"]

    async def test_invalid_definition_id_rejected(self, admin):
        with pytest.raises(EvaluationValidationError):
            await admin.list_definitions(definition_id="   ")


# ---------------------------------------------------------------------------
# get_definition_detail
# ---------------------------------------------------------------------------


class TestGetDefinitionDetail:
    async def test_detail_contract_usage_calibration_none(self, admin):
        await admin.create_definition(judge_payload())
        detail = await admin.get_definition_detail(
            "agent.answer_relevance", "v1"
        )
        definition = detail["definition"]
        assert definition["judge_model"] == "judge-model-a"
        assert definition["judge_params"] == {"temperature": 0}
        assert definition["required_fields"] == ["request", "answer"]
        assert detail["usage"]["online_enabled"] is True
        # 未校准：calibration 为 None
        assert detail["calibration"] is None

    async def test_detail_calibration_passed(self, admin, store):
        await admin.create_definition(judge_payload())
        row = await store.get_definition("agent.answer_relevance", "v1")
        definition = definition_from_mapping(row["definition"])
        definition_hash = calibration_definition_hash(definition)
        await store.save_calibration_report(
            {
                "cache_key": "ck-1",
                "metric_name": "agent.answer_relevance",
                "definition_id": "agent.answer_relevance",
                "definition_hash": definition_hash,
                "status": "passed",
                "failures": [],
                "calibration_set_id": "cal-1",
                "calibration_set_hash": "c" * 64,
                "regression_set_id": "reg-1",
                "regression_set_hash": "d" * 64,
                "sample_count": 8,
                "consistency": {},
                "repeatability": {},
                "repeatability_samples": 2,
                "repeatability_runs": 2,
                "created_at": UTC_TS,
            }
        )
        detail = await admin.get_definition_detail(
            "agent.answer_relevance", "v1"
        )
        calibration = detail["calibration"]
        assert calibration is not None
        assert calibration["effective_state"] == "passed"
        assert calibration["status"] == "passed"
        assert calibration["definition_hash"] == definition_hash
        assert calibration["calibration_set_hash"] == "c" * 64
        assert calibration["regression_set_hash"] == "d" * 64
        assert calibration["created_at"] == UTC_TS
        assert "message" not in calibration

    async def test_detail_calibration_advisory_shows_message(self, admin, store):
        await admin.create_definition(judge_payload())
        row = await store.get_definition("agent.answer_relevance", "v1")
        definition = definition_from_mapping(row["definition"])
        definition_hash = calibration_definition_hash(definition)
        await store.save_calibration_report(
            {
                "cache_key": "ck-2",
                "metric_name": "agent.answer_relevance",
                "definition_id": "agent.answer_relevance",
                "definition_hash": definition_hash,
                "status": "advisory",
                "failures": ["consistency_below_threshold"],
                "calibration_set_id": "cal-1",
                "calibration_set_hash": "c" * 64,
                "regression_set_id": "reg-1",
                "regression_set_hash": "d" * 64,
                "sample_count": 8,
                "consistency": {},
                "repeatability": {},
                "repeatability_samples": 2,
                "repeatability_runs": 2,
                "created_at": UTC_TS,
            }
        )
        detail = await admin.get_definition_detail(
            "agent.answer_relevance", "v1"
        )
        calibration = detail["calibration"]
        assert calibration["effective_state"] == "advisory"
        assert calibration["status"] == "advisory"
        assert "未校准" in calibration["message"]
        assert "材料已变更" in calibration["message"]
        assert calibration["failures"] == ["consistency_below_threshold"]

    async def test_detail_calibration_miss_after_hash_change(self, admin, store):
        """definition hash 变化（rubric/模型等材料变更）后旧报告按缓存键
        失效：未命中返回 calibration None（不显示"已校准"）。"""
        await admin.create_definition(judge_payload())
        await store.save_calibration_report(
            {
                "cache_key": "ck-3",
                "metric_name": "agent.answer_relevance",
                "definition_id": "agent.answer_relevance",
                "definition_hash": "a" * 64,  # 与当前定义 hash 不一致
                "status": "passed",
                "failures": [],
                "calibration_set_id": "cal-1",
                "calibration_set_hash": "c" * 64,
                "regression_set_id": "reg-1",
                "regression_set_hash": "d" * 64,
                "sample_count": 8,
                "consistency": {},
                "repeatability": {},
                "repeatability_samples": 2,
                "repeatability_runs": 2,
                "created_at": UTC_TS,
            }
        )
        detail = await admin.get_definition_detail(
            "agent.answer_relevance", "v1"
        )
        # hash 不匹配 -> 报告未命中（视为未校准）
        assert detail["calibration"] is None

    async def test_detail_not_found(self, admin):
        with pytest.raises(EvaluationNotFoundError):
            await admin.get_definition_detail("nope.metric", "v1")


# ---------------------------------------------------------------------------
# set_definition_usage
# ---------------------------------------------------------------------------


class TestSetDefinitionUsage:
    async def test_enable_then_disable_with_revision_cas(self, admin, store):
        await admin.create_definition(deterministic_payload())
        # 注册已自动启用最新版（revision=1）；停用 CAS 从 1 起
        usage = await admin.set_definition_usage(
            "kb.recall_at_5", "v1", online_enabled=False, expected_revision=1
        )
        assert usage["online_enabled"] is False
        assert usage["revision"] == 2
        usage = await admin.set_definition_usage(
            "kb.recall_at_5", "v1", online_enabled=True, expected_revision=2
        )
        assert usage["online_enabled"] is True
        assert usage["revision"] == 3
        stored = await store.get_definition_usage("kb.recall_at_5", "v1")
        assert stored["online_enabled"] is True

    async def test_enable_old_version_rejected(self, admin, store):
        await admin.create_definition(deterministic_payload())
        await admin.create_definition(
            deterministic_payload(version="v2", timeout_seconds=120)
        )
        old_usage = await store.get_definition_usage("kb.recall_at_5", "v1")
        assert old_usage["online_enabled"] is False
        with pytest.raises(EvaluationValidationError, match="仅最新版本"):
            await admin.set_definition_usage(
                "kb.recall_at_5",
                "v1",
                online_enabled=True,
                expected_revision=old_usage["revision"],
            )

    async def test_human_enable_rejected(self, admin):
        await admin.create_definition(human_payload())
        with pytest.raises(EvaluationValidationError):
            await admin.set_definition_usage(
                "review.manual_score", "v1",
                online_enabled=True, expected_revision=0,
            )

    async def test_stale_revision_conflicts(self, admin):
        await admin.create_definition(deterministic_payload())
        with pytest.raises(EvaluationConflictError):
            await admin.set_definition_usage(
                "kb.recall_at_5", "v1",
                online_enabled=True, expected_revision=5,
            )

    async def test_unknown_definition_not_found(self, admin):
        with pytest.raises(EvaluationNotFoundError):
            await admin.set_definition_usage(
                "ghost.metric", "v1",
                online_enabled=True, expected_revision=0,
            )


# ---------------------------------------------------------------------------
# T5: llm_judge judge_model 新写入口校验（validate_model_name_string 单一来源）
# ---------------------------------------------------------------------------


class TestLlmJudgeModelNameValidation:
    """judge_model 只在新写入口（create_definition）校验：非空字符串、
    <=200 codepoints、无控制字符、无首尾空白；历史/冻结定义加载不重新
    校验（load 路径不因规则收紧而破裂）。"""

    @pytest.mark.parametrize(
        "bad",
        [
            " ",        # 全空白 -> 既有"必须声明"错误
            "",         # 空串 -> 既有"必须声明"错误（空串 != 跟随默认）
            " x",       # 首部空白 -> 校验器拒绝
            "x ",       # 尾部空白 -> 校验器拒绝
            "a\nb",     # 控制字符 -> 校验器拒绝
            "x" * 201,  # 超长（BMP）
            "a" * 200 + "\U00020000",  # 超长含非 BMP（按 codepoints 计）
            123,        # 非字符串
            True,
        ],
    )
    async def test_invalid_judge_model_rejected(
        self, admin, bad
    ) -> None:
        with pytest.raises(EvaluationValidationError):
            await admin.create_definition(judge_payload(judge_model=bad))

    async def test_none_judge_model_follows_default(self, admin) -> None:
        """T4：judge_model=None（载荷缺省）= 跟随组合根默认供给，创建
        成功且定义材料不含模型（后续 Provider 热切换不影响该定义）。"""
        outcome = await admin.create_definition(
            judge_payload(judge_model=None)
        )
        assert outcome["definition"]["judge_model"] is None
        # 显式缺省（键不存在）同语义
        payload = judge_payload()
        payload.pop("judge_model")
        omitted = await admin.create_definition(payload)
        assert omitted["definition"]["judge_model"] is None

    async def test_valid_judge_model_unchanged_behavior(self, admin) -> None:
        outcome = await admin.create_definition(
            judge_payload(judge_model="judge-model.v2-x")
        )
        # 原值保留：不静默 trim、不改写
        assert outcome["definition"]["judge_model"] == "judge-model.v2-x"

    async def test_material_independent_of_default_config(self, admin) -> None:
        """默认模型配置变化不影响定义材料：judge_model 由载荷锁定，
        material_hash 只含 rubric，两版本同材料 -> 同 hash。"""
        first = await admin.create_definition(
            judge_payload(
                judge_params={"temperature": 0, "rubric": "same rubric"}
            )
        )
        second = await admin.create_definition(
            judge_payload(
                version="v2",
                judge_params={"temperature": 0, "rubric": "same rubric"},
            )
        )
        assert first["definition"]["material_hash"] == (
            second["definition"]["material_hash"]
        )
        assert first["definition"]["judge_model"] == (
            second["definition"]["judge_model"]
        )

    async def test_frozen_definitions_not_revalidated_on_load(
        self, admin
    ) -> None:
        """历史定义（judge_model 含首尾空白，新规则下非法写入）加载不
        重新校验：list/detail 正常返回原值。"""
        from app.domain.evaluation.models import EvaluatorDefinition

        legacy = EvaluatorDefinition(
            definition_id="legacy.judge",
            version="v1",
            metric_name="agent.answer_relevance",
            target_kind=("agent_run",),
            method="llm_judge",
            required_fields=("request", "answer"),
            evidence_policy="snapshot",
            output_type="number",
            range_or_categories=None,
            direction="higher_is_better",
            material_hash={},
            judge_model=" legacy-model ",
            judge_params={},
            timeout_seconds=60,
            budget=None,
            ci_admissible=False,
        )
        await admin._evaluation_service.register_definition(legacy)
        listed = await admin.list_definitions(method="llm_judge")
        assert any(
            item["definition_id"] == "legacy.judge"
            for item in listed["items"]
        )
        detail = await admin.get_definition_detail("legacy.judge", "v1")
        assert detail["definition"]["judge_model"] == " legacy-model "
