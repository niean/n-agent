# app.application.evaluation_experiment 冻结接线测试（plan T2，spec 1 / Data Model 第 1 条）。
#
# TDD 严格 RED -> GREEN；本文件覆盖 plan T2 S1 全部要点：
# - (a) execute 与 replay 冻结的 manifest_json 均为 v2 完整结构（cases 带
#   slice/适用指标/重复编号、item 映射、known_metrics、策略快照嵌入），且
#   manifest_digest 与内容规范 JSON 重算一致；
# - (b) replay 独立 experiment_id（不复用源实验身份）；
# - (c) item_id 统一前缀：replay 不再用 "replay:"，两路径均为
#   ``{case_id}#r{replicate}`` 格式，producer_event_id 统一 ``experiment:``
#   前缀，归属靠持久化 item 映射不靠前缀解析；
# - (d) 冻结前重复 case_id / 重复编号 / 未定义指标 / 漏映射拒绝；
# - (e) 旧 manifest_json（仅 case_ids）读出 schema_version=1 标记 legacy；
# - schema v11 增量迁移：旧库（v10）升 v11 保留历史数据、manifest_digest
#   列可写读（迁移测试归属本文件，plan File Structure 约定）。
#
# 测试遵循 tests/application/test_evaluation_experiment.py 的 fake/构造方式：
# 全部用注入 fake 的 EvaluationExperimentRunner + SQLiteEvaluationStore 宿主机单测。
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest

from app.application.evaluation_experiment import (
    ExecuteExperimentRequest,
    ExperimentRootHandle,
    ReplayExperimentRequest,
    experiment_item_id,
    freeze_manifest_v2,
    EvaluationExperimentRunner,
)
from app.application.evaluation_gate import _item_id_from_producer_event
from app.application.evaluation_service import EvaluationService
from app.domain.evaluation.errors import EvaluationNotFoundError
from app.domain.evaluation.gate_contract import (
    GateCase,
    GateManifestV2,
    canonical_digest,
    canonical_json,
    manifest_contract_version,
    parse_manifest_v2,
)
from app.domain.evaluation.models import (
    DatasetCase,
    DatasetManifest,
    EvaluatorDefinition,
    EvaluationValidationError,
)
from app.infrastructure.evaluation.store import (
    SCHEMA_VERSION,
    SQLiteEvaluationStore,
)


HEX32 = "a" * 32
HEX16 = "b" * 16


# ---------------------------------------------------------------------------
# 测试材料（与 test_evaluation_experiment.py 同构的最小 fake/构造）
# ---------------------------------------------------------------------------


def _definition(metric_name: str) -> EvaluatorDefinition:
    return EvaluatorDefinition(
        definition_id=metric_name,
        version="v1",
        metric_name=metric_name,
        target_kind=("experiment_item",),
        method="deterministic",
        required_fields=(),
        evidence_policy="snapshot_complete",
        output_type="boolean",
        range_or_categories=(),
        direction="higher_is_better",
        material_hash={},
        judge_model=None,
        judge_params={},
        timeout_seconds=30,
        budget=None,
        ci_admissible=True,
    )


def _agent_case(case_id: str = "case-1") -> DatasetCase:
    return DatasetCase(
        case_id=case_id,
        input={"message": "hello"},
        target_kind="agent_run",
        expected_output="ok",
    )


def _manifest(*cases: DatasetCase) -> DatasetManifest:
    return DatasetManifest(
        schema_version="1",
        dataset_id="ds-1",
        dataset_version="v1",
        dataset_hash="c" * 64,
        target_kind="agent_run",
        cases=cases,
    )


class FakeTargetRunner:
    """按序弹出预置结果的目标执行 fake；记录全部调用。"""

    def __init__(self) -> None:
        self.calls: list[tuple[object, dict]] = []

    async def run_target(self, target, request: dict) -> dict:
        self.calls.append((target, request))
        return {
            "status": "succeeded",
            "output": {
                "completion_reported": True,
                "final_answer": "answer",
                "tool_calls": [],
                "side_effect_evidence": None,
                "allowed_tools": [],
            },
            "side_effects": [],
            "retrievals": [],
            "run_id": "run-1",
        }


class FakeEvidence:
    """内存证据存储 fake。"""

    def __init__(self) -> None:
        self.saved: list[tuple[str, object]] = []

    async def save_snapshot(self, target, snapshot):
        ref = f"ev-{len(self.saved)}"
        self.saved.append((ref, snapshot))
        return ref

    async def load_snapshot(self, snapshot_ref: str):
        for ref, snapshot in self.saved:
            if ref == snapshot_ref:
                return snapshot
        raise EvaluationNotFoundError(f"snapshot not found: {snapshot_ref}")

    async def has_snapshot(self, snapshot_ref: str) -> bool:
        return any(ref == snapshot_ref for ref, _ in self.saved)


class FakeRootScopeFactory:
    """实验项根 scope fake：记录 identity，返回有效句柄。"""

    def __init__(self) -> None:
        self.identities: list[dict] = []

    def __call__(self, identity: dict):
        return self._scope(identity)

    @contextmanager
    def _scope(self, identity: dict):
        self.identities.append(dict(identity))
        yield ExperimentRootHandle(trace_id=HEX32, span_id=HEX16, is_valid=True)


def _runner(
    store: SQLiteEvaluationStore,
    target_runner: FakeTargetRunner,
    *,
    evidence: FakeEvidence | None = None,
) -> EvaluationExperimentRunner:
    return EvaluationExperimentRunner(
        service=EvaluationService(store, enabled=True),
        ledger=store,
        target_runner=target_runner,
        evidence=evidence or FakeEvidence(),
        experiment_root_scope=FakeRootScopeFactory(),
        environment_fingerprint=None,
        cleanup_executor=None,
        clock=lambda: datetime(2026, 11, 11, tzinfo=timezone.utc),
    )


async def _definitions(store: SQLiteEvaluationStore, *defs: EvaluatorDefinition) -> None:
    service = EvaluationService(store, enabled=True)
    for definition in defs:
        await service.register_definition(definition)


async def _seed_source_sample(tmp_path):
    """先用 execute 产生带证据的源 sample，供 replay 重评（与既有测试同构）。"""
    store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
    await _definitions(store, _definition("agent.task_success"))
    evidence = FakeEvidence()
    runner = _runner(store, FakeTargetRunner(), evidence=evidence)
    dataset = _manifest(_agent_case("case-1"))
    execute_report = await runner.execute(
        ExecuteExperimentRequest(
            dataset=dataset,
            name="exp-src",
            target_config={"model": "m"},
            evaluator_set=(("agent.task_success", "v1"),),
        )
    )
    sample_rows = [
        await store.load_sample(sample_id)
        for sample_id in execute_report.items[0].sample_ids
    ]
    return store, dataset, execute_report, sample_rows, evidence


def _experiment_payload(experiment_id: str, **overrides) -> dict:
    payload = {
        "experiment_id": experiment_id,
        "dataset_id": "ds-1",
        "dataset_version": "v1",
        "dataset_hash": "c" * 64,
        "target_config_hash": "a" * 64,
        "evaluator_set_hash": "b" * 64,
        "mode": "execute",
        "status": "created",
        "manifest_json": "",
        "manifest_digest": "",
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# (a) execute 冻结 manifest v2：完整结构 + 摘要与内容重算一致
# ---------------------------------------------------------------------------


async def test_execute_freezes_manifest_v2_with_recomputable_digest(tmp_path):
    store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
    await _definitions(store, _definition("agent.task_success"))
    runner = _runner(store, FakeTargetRunner())
    dataset = _manifest(_agent_case("case-1"), _agent_case("case-2"))
    report = await runner.execute(
        ExecuteExperimentRequest(
            dataset=dataset,
            name="exp-a",
            target_config={"model": "m", "temperature": 0},
            evaluator_set=(("agent.task_success", "v1"),),
            replicates=2,
            seed="seed-42",
        )
    )
    assert report.schema_version == "2"
    row = await store.get_experiment(report.experiment_id)
    assert row["manifest_digest"], "manifest_digest 必须随实验行持久化"
    payload = json.loads(row["manifest_json"])
    assert payload["schema_version"] == "2"
    # cases：id/slice/适用指标/重复编号完整展开
    assert {entry["id"] for entry in payload["cases"]} == {"case-1", "case-2"}
    for entry in payload["cases"]:
        assert entry["slice"] == ""
        assert entry["applicable_metrics"] == ["agent.task_success"]
        assert entry["replicate_numbers"] == [0, 1]
    # item 映射：case × replicate 一一对应
    assert payload["item_mapping"] == {
        "case-1#r0": ["case-1", 0],
        "case-1#r1": ["case-1", 1],
        "case-2#r0": ["case-2", 0],
        "case-2#r1": ["case-2", 1],
    }
    # 摘要与内容重算一致（规范 JSON SHA-256）
    assert row["manifest_digest"] == canonical_digest(payload)
    # 策略快照（可解析的不可变内容）嵌入且摘要引用一致
    policy = payload["policy"]
    assert policy["mode"] == "execute"
    assert policy["seed"] == "seed-42"
    assert policy["replicate_count"] == 2
    assert policy["target_config"] == {"model": "m", "temperature": 0}
    assert payload["policy_digest_ref"] == canonical_digest(policy)
    assert payload["known_metrics"] == ["agent.task_success"]
    # 预声明槽位与映射一致（T3 分母口径的前提）
    contract = parse_manifest_v2(row["manifest_json"])
    assert contract is not None
    assert contract.expected_slots() == {
        (case_id, replicate, "agent.task_success")
        for case_id in ("case-1", "case-2")
        for replicate in (0, 1)
    }


# ---------------------------------------------------------------------------
# (b) replay 冻结 manifest v2 且独立 experiment_id
# ---------------------------------------------------------------------------


async def test_replay_freezes_manifest_v2_with_independent_experiment_id(tmp_path):
    store, dataset, execute_report, sample_rows, evidence = await _seed_source_sample(
        tmp_path
    )
    runner = _runner(store, FakeTargetRunner(), evidence=evidence)
    report = await runner.replay(
        ReplayExperimentRequest(
            name="exp-src",
            source_sample_ids=tuple(row["sample_id"] for row in sample_rows),
            evaluator_set=(("agent.task_success", "v1"),),
            dataset_id=dataset.dataset_id,
            dataset_version=dataset.dataset_version,
            dataset_hash=dataset.dataset_hash,
        )
    )
    assert report.mode == "replay"
    # replay 使用独立 experiment_id（不复用源实验身份）
    assert report.experiment_id != execute_report.experiment_id
    row = await store.get_experiment(report.experiment_id)
    assert row["manifest_digest"], "replay manifest_digest 必须随实验行持久化"
    payload = json.loads(row["manifest_json"])
    assert payload["schema_version"] == "2"
    # 每个源 sample 一项：replicate 编号 0，适用指标按源评分路径解析
    assert len(payload["cases"]) == len(sample_rows)
    assert all(entry["replicate_numbers"] == [0] for entry in payload["cases"])
    assert payload["item_mapping"]
    assert all(target[1] == 0 for target in payload["item_mapping"].values())
    # 摘要与内容重算一致；策略快照标 replay
    assert row["manifest_digest"] == canonical_digest(payload)
    assert payload["policy"]["mode"] == "replay"
    assert report.schema_version == "2"


# ---------------------------------------------------------------------------
# (c) item_id 统一前缀：replay 不再用 "replay:"，归属靠持久化映射
# ---------------------------------------------------------------------------


async def test_replay_item_id_uses_unified_prefix_and_mapping_ownership(tmp_path):
    store, dataset, _, sample_rows, evidence = await _seed_source_sample(tmp_path)
    runner = _runner(store, FakeTargetRunner(), evidence=evidence)
    report = await runner.replay(
        ReplayExperimentRequest(
            name="exp-src",
            source_sample_ids=tuple(row["sample_id"] for row in sample_rows),
            evaluator_set=(("agent.task_success", "v1"),),
            dataset_id=dataset.dataset_id,
            dataset_version=dataset.dataset_version,
            dataset_hash=dataset.dataset_hash,
        )
    )
    payload = json.loads(
        (await store.get_experiment(report.experiment_id))["manifest_json"]
    )
    for item in report.items:
        # 统一 item 标识：不再使用 "replay:" 前缀，统一 {case_id}#r{replicate}
        assert not item.item_id.startswith("replay:")
        assert item.item_id == experiment_item_id(item.case_id, 0)
        assert "#r" in item.item_id
        # 归属靠持久化映射：item_id -> (case_id, replicate) 在冻结映射中
        assert payload["item_mapping"][item.item_id] == [item.case_id, 0]
        # 重评样本 producer_event_id 统一 experiment: 前缀（账本路径可识别）
        replayed = await store.load_sample(item.sample_ids[0])
        producer_event_id = replayed["producer_event_id"]
        assert producer_event_id.startswith(f"experiment:{report.experiment_id}:")
        assert _item_id_from_producer_event(producer_event_id) == item.item_id


async def test_execute_item_producer_event_id_uses_unified_prefix(tmp_path):
    """execute 路径 item 标识保持统一前缀（回归锚点）。"""
    store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
    await _definitions(store, _definition("agent.task_success"))
    runner = _runner(store, FakeTargetRunner())
    report = await runner.execute(
        ExecuteExperimentRequest(
            dataset=_manifest(_agent_case("case-1")),
            name="exp-a",
            target_config={"model": "m"},
            evaluator_set=(("agent.task_success", "v1"),),
        )
    )
    item = report.items[0]
    assert item.item_id == "case-1#r0"
    replayed = await store.load_sample(item.sample_ids[0])
    assert replayed["producer_event_id"].startswith(
        f"experiment:{report.experiment_id}:{item.item_id}:"
    )
    assert _item_id_from_producer_event(replayed["producer_event_id"]) == item.item_id


# ---------------------------------------------------------------------------
# (d) 冻结前拒绝重复 case_id / 编号 / 未定义指标 / 漏映射
# ---------------------------------------------------------------------------


def _freeze_kwargs(**overrides) -> dict:
    kwargs = {
        "dataset_id": "ds-1",
        "dataset_version": "v1",
        "dataset_hash": "c" * 64,
        "target_kind": "agent_run",
        "selected_cases": [GateCase(id="c1", applicable_metrics=("m1",))],
        "item_triples": [("c1#r0", "c1", 0)],
        "replicates": (0,),
        "known_metrics": ("m1",),
        "policy": {"mode": "execute"},
    }
    kwargs.update(overrides)
    return kwargs


def test_freeze_manifest_v2_rejects_duplicate_case_ids():
    with pytest.raises(EvaluationValidationError, match="duplicate case_id"):
        freeze_manifest_v2(
            **_freeze_kwargs(
                selected_cases=[
                    GateCase(id="c1", applicable_metrics=("m1",)),
                    GateCase(id="c1", applicable_metrics=("m1",)),
                ],
                item_triples=[("c1#r0", "c1", 0)],
            )
        )


def test_freeze_manifest_v2_rejects_duplicate_replicate_numbers():
    with pytest.raises(EvaluationValidationError, match="replicate"):
        freeze_manifest_v2(**_freeze_kwargs(replicates=(0, 0)))


def test_freeze_manifest_v2_rejects_undefined_metric():
    with pytest.raises(EvaluationValidationError, match="metric"):
        freeze_manifest_v2(
            **_freeze_kwargs(
                selected_cases=[
                    GateCase(id="c1", applicable_metrics=("m1", "unknown-metric"))
                ],
                known_metrics=("m1",),
            )
        )


def test_freeze_manifest_v2_rejects_missing_mapping():
    with pytest.raises(EvaluationValidationError, match="mapping"):
        freeze_manifest_v2(
            **_freeze_kwargs(
                replicates=(0, 1),
                item_triples=[("c1#r0", "c1", 0)],
            )
        )


def test_freeze_manifest_v2_rejects_extra_mapping():
    with pytest.raises(EvaluationValidationError, match="mapping"):
        freeze_manifest_v2(
            **_freeze_kwargs(
                item_triples=[
                    ("c1#r0", "c1", 0),
                    ("c2#r0", "c2", 0),
                ],
            )
        )


# ---------------------------------------------------------------------------
# (e) 旧 manifest_json（仅 case_ids）读出 legacy 标记
# ---------------------------------------------------------------------------


def test_legacy_manifest_json_without_v2_structure_reads_as_v1():
    legacy = canonical_json(
        {
            "schema_version": "1",
            "dataset_id": "ds-1",
            "dataset_version": "v1",
            "dataset_hash": "c" * 64,
            "target_kind": "agent_run",
            "case_ids": ["c1", "c2"],
        }
    )
    assert manifest_contract_version(legacy) == "1"
    assert parse_manifest_v2(legacy) is None


def test_empty_manifest_json_reads_as_v1():
    assert manifest_contract_version("") == "1"
    assert parse_manifest_v2("") is None


def test_v2_manifest_json_roundtrips_to_contract():
    manifest_json, _ = freeze_manifest_v2(
        **_freeze_kwargs(
            selected_cases=[
                GateCase(id="c1", applicable_metrics=("m1",)),
                GateCase(id="c2", applicable_metrics=()),
            ],
            item_triples=[("c1#r0", "c1", 0), ("c2#r0", "c2", 0)],
        )
    )
    assert manifest_contract_version(manifest_json) == "2"
    contract = parse_manifest_v2(manifest_json)
    assert isinstance(contract, GateManifestV2)
    assert contract.schema_version == "2"
    assert contract.expected_slots() == {("c1", 0, "m1")}


# ---------------------------------------------------------------------------
# schema v11 增量迁移：旧库（v10）升 v11 保留历史、manifest_digest 可写读
# ---------------------------------------------------------------------------


async def test_schema_v11_incremental_migration_preserves_history(tmp_path):
    db = tmp_path / "evaluations.db"
    store = SQLiteEvaluationStore(str(db))
    legacy_manifest = canonical_json(
        {
            "schema_version": "1",
            "dataset_id": "ds-1",
            "dataset_version": "v1",
            "dataset_hash": "c" * 64,
            "target_kind": "agent_run",
            "case_ids": ["c1"],
        }
    )
    experiment_id = await store.save_experiment(
        _experiment_payload("exp-legacy", manifest_json=legacy_manifest)
    )

    # 模拟 v10 旧库：去掉 manifest_digest 列、清除当前版本迁移标记、
    # 回退 user_version=10（DROP COLUMN 要求 SQLite >= 3.35，本环境满足）
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "ALTER TABLE evaluation_experiments DROP COLUMN manifest_digest"
        )
        conn.execute(
            "DELETE FROM evaluation_schema_migrations WHERE version = ?",
            (SCHEMA_VERSION,),
        )
        conn.execute("PRAGMA user_version = 10")
        conn.commit()

    # 重新打开触发 v10 -> v11 纯增量迁移（不重置历史）
    reopened = SQLiteEvaluationStore(str(db))
    row = await reopened.get_experiment(experiment_id)
    # 历史数据保留：manifest_json 原样可读
    assert row["manifest_json"] == legacy_manifest
    assert row["mode"] == "execute"
    with sqlite3.connect(str(db)) as conn:
        columns = {
            r[1] for r in conn.execute("PRAGMA table_info(evaluation_experiments)")
        }
        versions = [
            r[0]
            for r in conn.execute(
                "SELECT version FROM evaluation_schema_migrations ORDER BY version"
            )
        ]
    assert "manifest_digest" in columns
    assert versions == [SCHEMA_VERSION]

    # manifest_digest 列可写读
    digest = "d" * 64
    new_id = await reopened.save_experiment(
        _experiment_payload("exp-new", manifest_digest=digest)
    )
    loaded = await reopened.get_experiment(new_id)
    assert loaded["manifest_digest"] == digest


async def test_store_service_persists_manifest_digest_roundtrip(tmp_path):
    """service.start_experiment 将 manifest_digest 与 manifest_json 一并落库。"""
    store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
    service = EvaluationService(store, enabled=True)
    await service.register_definition(_definition("agent.task_success"))
    from app.application.evaluation_service import (
        DefinitionKey,
        StartExperimentRequest,
    )

    manifest_json = canonical_json({"schema_version": "2", "case_ids": ["c1"]})
    digest = "e" * 64
    started = await service.start_experiment(
        StartExperimentRequest(
            dataset_id="ds-1",
            dataset_version="v1",
            dataset_hash="c" * 64,
            target_config={"model": "m"},
            evaluator_set=(
                DefinitionKey(definition_id="agent.task_success", definition_version="v1"),
            ),
            manifest_json=manifest_json,
            manifest_digest=digest,
        )
    )
    row = await store.get_experiment(started.experiment_id)
    assert row["manifest_json"] == manifest_json
    assert row["manifest_digest"] == digest
