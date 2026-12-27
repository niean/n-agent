# app/infrastructure/evaluation store v10 测试
"""T1 store v10 测试：detail_code 列迁移、evaluation_task_links 表与 CRUD。

- v10 = 纯增量幂等迁移（spec 计划决策 8）：evaluation_results 增
  detail_code TEXT（默认 NULL）+ 新表 evaluation_task_links；v9 旧库
  升级在 _ensure_schema 事务内增量完成，保留账本历史（旧结果行原样
  可读、detail_code 为 NULL），不触发整体重置；
- detail_code 随 save_result / load_result 透传（None 安全）；
- 任务关联 CRUD：upsert_task_link 按 task_id 幂等、get_task_link、
  list_open_task_links（status='pending'）、close_task_link。
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from app.domain.evaluation.errors import EvaluationNotFoundError
from app.infrastructure.evaluation.store import (
    SCHEMA_VERSION,
    SQLiteEvaluationStore,
)


# v10 evaluation_task_links 全部列（计划 T1 S1：列齐全）
TASK_LINK_COLUMNS: frozenset[str] = frozenset(
    {
        "task_id",
        "service",
        "owner",
        "selected",
        "parent_task_id",
        "protected_goal",
        "terminal_version",
        "frozen_submission",
        "revoked_at",
        "source",
        "origin_session_id",
        "parent_run_id",
        "policy_version",
        "constraint_summary_json",
        "status",
        "terminal_deadline_at",
        "created_at",
        "updated_at",
    }
)


def _read_user_version(db_path: str | Path) -> int:
    with sqlite3.connect(str(db_path)) as conn:
        return conn.execute("PRAGMA user_version").fetchone()[0]


def _result_columns(db_path: str | Path) -> dict[str, str]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(
            "PRAGMA table_info(evaluation_results)"
        ).fetchall()
    return {row[1]: row[2] for row in rows}


def _result_column_info(db_path: str | Path) -> dict[str, tuple[str, int, Any]]:
    """results 表列信息 {name: (type, notnull, dflt_value)}；显式关闭连接。"""
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "PRAGMA table_info(evaluation_results)"
        ).fetchall()
    finally:
        conn.close()
    return {row[1]: (row[2], row[3], row[4]) for row in rows}


def _table_names(db_path: str | Path) -> set[str]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    return {row[0] for row in rows}


def _task_link_columns(db_path: str | Path) -> dict[str, tuple[str, int]]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(
            "PRAGMA table_info(evaluation_task_links)"
        ).fetchall()
    return {row[1]: (row[2], row[5]) for row in rows}


def _migration_versions(db_path: str | Path) -> list[int]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(
            "SELECT version FROM evaluation_schema_migrations ORDER BY version"
        ).fetchall()
    return [row[0] for row in rows]


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _make_v9_db(db_path: Path) -> None:
    """构造 v9 旧库：按当前 DDL 建库后降级——去掉 v10 增量（detail_code
    列与 evaluation_task_links 表）、回退 user_version=9 并清除 v10 迁移
    标记，插入 1 行历史 result。

    注：ALTER TABLE ... DROP COLUMN 要求 SQLite >= 3.35（本仓库环境满足）。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    SQLiteEvaluationStore(str(db_path))
    now = _iso_now()
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("ALTER TABLE evaluation_results DROP COLUMN detail_code")
        conn.execute("DROP TABLE evaluation_task_links")
        conn.execute(
            "DELETE FROM evaluation_schema_migrations WHERE version = ?",
            (SCHEMA_VERSION,),
        )
        conn.execute(
            "INSERT INTO evaluation_results (result_id, job_id, provenance, "
            "metric_name, metric_version, status, evidence_hash, "
            "evaluated_at, created_at) "
            "VALUES ('r-legacy', 'job-legacy', 'automatic', 'm', 'v1', "
            "'value', '', ?, ?)",
            (now, now),
        )
        conn.execute("PRAGMA user_version = 9")
        conn.commit()


def _automatic_result_payload(**overrides) -> dict:
    payload = {
        "job_id": f"job-{uuid4().hex[:8]}",
        "provenance": "automatic",
        "metric_name": "agent.answer_relevance",
        "metric_version": "v4",
        "status": "value",
        "typed_value": 0.9,
        "evidence_hash": "e" * 64,
    }
    payload.update(overrides)
    return payload


class TestV10Schema:
    def test_empty_db_gets_detail_code_column_and_task_links_table(
        self, tmp_path
    ):
        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(str(db_path))
        assert SCHEMA_VERSION == 16
        assert _read_user_version(db_path) == SCHEMA_VERSION

        # 默认 NULL：TEXT 类型、无 NOT NULL、无默认值表达式
        info = _result_column_info(db_path)
        assert info["detail_code"] == ("TEXT", 0, None)
        assert info["score_revision"] == ("TEXT", 0, None)

        link_columns = _task_link_columns(db_path)
        assert set(link_columns) == set(TASK_LINK_COLUMNS)
        # task_id TEXT PRIMARY KEY（table_info pk 序号 1）
        assert link_columns["task_id"][1] == 1
        assert link_columns["task_id"][0] == "TEXT"
        assert _migration_versions(db_path).count(SCHEMA_VERSION) == 1
        assert store.path.exists()

    def test_empty_db_reopen_idempotent(self, tmp_path):
        db_path = tmp_path / "evaluations.db"
        SQLiteEvaluationStore(str(db_path))
        SQLiteEvaluationStore(str(db_path))
        assert _read_user_version(db_path) == SCHEMA_VERSION
        assert set(_result_columns(db_path)) >= {"detail_code", "score_revision"}
        assert set(_task_link_columns(db_path)) == set(TASK_LINK_COLUMNS)


class TestV9UpgradePreservesHistory:
    async def test_v9_db_upgrade_keeps_history_row_and_adds_columns(self, tmp_path):
        db_path = tmp_path / "evaluations.db"
        _make_v9_db(db_path)

        store = SQLiteEvaluationStore(str(db_path))
        assert _read_user_version(db_path) == SCHEMA_VERSION
        # 历史行保留且 detail_code 为 NULL（不重置账本）
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM evaluation_results WHERE result_id = 'r-legacy'"
            ).fetchone()
        assert row is not None
        assert row["detail_code"] is None
        assert row["metric_name"] == "m"
        # 增量列与新表就位
        assert _result_columns(db_path)["detail_code"] == "TEXT"
        assert set(_task_link_columns(db_path)) == set(TASK_LINK_COLUMNS)
        assert _migration_versions(db_path).count(SCHEMA_VERSION) == 1
        # 历史行仍可经 store 读取
        loaded = await store.load_result("r-legacy")
        assert loaded["detail_code"] is None

    def test_v9_upgrade_reopen_idempotent(self, tmp_path):
        db_path = tmp_path / "evaluations.db"
        _make_v9_db(db_path)
        SQLiteEvaluationStore(str(db_path))
        SQLiteEvaluationStore(str(db_path))
        assert _read_user_version(db_path) == SCHEMA_VERSION
        with sqlite3.connect(str(db_path)) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM evaluation_results "
                "WHERE result_id = 'r-legacy'"
            ).fetchone()[0]
        assert count == 1
        assert _migration_versions(db_path).count(SCHEMA_VERSION) == 1

    def test_v9_upgrade_failure_rolls_back_whole_transaction(
        self, tmp_path, monkeypatch
    ):
        db_path = tmp_path / "evaluations.db"
        _make_v9_db(db_path)

        def _boom(self, conn):
            raise RuntimeError("boom")

        monkeypatch.setattr(
            SQLiteEvaluationStore, "_upgrade_schema_v9_to_v10", _boom
        )
        with pytest.raises(RuntimeError):
            SQLiteEvaluationStore(str(db_path))
        # 回滚：库保持 v9 原样（版本、历史行、无增量列、无迁移标记）
        assert _read_user_version(db_path) == 9
        assert "detail_code" not in _result_columns(db_path)
        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM evaluation_results "
                "WHERE result_id = 'r-legacy'"
            ).fetchone()[0]
            migrations = conn.execute(
                "SELECT COUNT(*) FROM evaluation_schema_migrations "
                "WHERE version = ?",
                (SCHEMA_VERSION,),
            ).fetchone()[0]
        assert row == 1
        assert migrations == 0


class TestDetailCodePassthrough:
    async def test_save_result_roundtrip_with_and_without_detail_code(
        self, tmp_path
    ):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        result_id = await store.save_result(
            _automatic_result_payload(detail_code="image_missing")
        )
        loaded = await store.load_result(result_id)
        assert loaded["detail_code"] == "image_missing"

        # None 安全：未携带 detail_code 的结果行为 NULL
        plain_id = await store.save_result(_automatic_result_payload())
        plain = await store.load_result(plain_id)
        assert plain["detail_code"] is None


class TestTaskLinkCrud:
    def _link_payload(self, **overrides) -> dict:
        payload = {
            "task_id": "task-1",
            "service": "n-agent",
            "owner": "run-1",
            "selected": True,
            "parent_task_id": None,
            "protected_goal": "交付报告",
            "terminal_version": None,
            "frozen_submission": None,
            "revoked_at": None,
            "source": "chat",
            "origin_session_id": "session-1",
            "parent_run_id": "run-1",
            "policy_version": "visible.v1",
            "constraint_summary_json": {"rules": 2, "unparsed": 0},
            "status": "pending",
            "terminal_deadline_at": "2026-12-17T00:00:00+00:00",
        }
        payload.update(overrides)
        return payload

    async def test_upsert_get_list_open_and_close_lifecycle(self, tmp_path):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        task_id = await store.upsert_task_link(self._link_payload())
        assert task_id == "task-1"

        link = await store.get_task_link("task-1")
        assert link["service"] == "n-agent"
        assert link["owner"] == "run-1"
        assert link["selected"] is True
        assert link["source"] == "chat"
        assert link["status"] == "pending"
        assert link["constraint_summary"] == {"rules": 2, "unparsed": 0}
        assert link["created_at"]
        assert link["updated_at"]

        open_links = await store.list_open_task_links()
        assert [item["task_id"] for item in open_links] == ["task-1"]

        # 幂等：同内容重复 upsert 不改写既有行（created/updated 不动）
        first = await store.get_task_link("task-1")
        await store.upsert_task_link(self._link_payload())
        again = await store.get_task_link("task-1")
        assert again["created_at"] == first["created_at"]
        assert again["updated_at"] == first["updated_at"]
        assert len(await store.list_open_task_links()) == 1

        # close 后离开 pending 集合；重复 close 幂等
        assert await store.close_task_link("task-1") is True
        closed = await store.get_task_link("task-1")
        assert closed["status"] == "closed"
        assert await store.list_open_task_links() == []
        assert await store.close_task_link("task-1") is False

    async def test_upsert_updates_changed_fields_keeps_created_at(
        self, tmp_path
    ):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await store.upsert_task_link(self._link_payload())
        created = (await store.get_task_link("task-1"))["created_at"]
        await store.upsert_task_link(
            self._link_payload(
                terminal_version="3",
                frozen_submission='{"run_id": "run-1"}',
            )
        )
        updated = await store.get_task_link("task-1")
        assert updated["status"] == "pending"
        assert updated["terminal_version"] == "3"
        assert updated["frozen_submission"] == '{"run_id": "run-1"}'
        assert updated["created_at"] == created

    async def test_upsert_and_close_reject_unknown_status(self, tmp_path):
        # status 封闭词表：pending/closed 之外拒绝（写入前校验，不落库）
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        with pytest.raises(ValueError):
            await store.upsert_task_link(
                self._link_payload(status="terminal_snapshot")
            )
        await store.upsert_task_link(self._link_payload())
        with pytest.raises(ValueError):
            await store.close_task_link("task-1", status="archived")
        assert (await store.get_task_link("task-1"))["status"] == "pending"

    async def test_upsert_requires_task_id(self, tmp_path):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        with pytest.raises(ValueError):
            await store.upsert_task_link({"service": "n-agent"})

    async def test_insert_if_absent_noop_on_conflict_and_never_overwrites(
        self, tmp_path
    ):
        """insert-only 语义：冲突时 DO NOTHING（内容差异也不 UPDATE）。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        # 首次插入成功
        created = await store.insert_task_link_if_absent(self._link_payload())
        assert created is True
        first = await store.get_task_link("task-1")
        assert first["source"] == "chat"
        assert first["parent_run_id"] == "run-1"

        # 冲突：即使内容差异也绝不覆盖（对比 upsert 的差异 UPDATE 语义）
        changed = await store.insert_task_link_if_absent(
            self._link_payload(
                source="dashboard",
                origin_session_id=None,
                parent_run_id=None,
                owner="user2",
            )
        )
        assert changed is False
        after = await store.get_task_link("task-1")
        assert after["source"] == "chat"
        assert after["parent_run_id"] == "run-1"
        assert after["origin_session_id"] == "session-1"
        assert after["owner"] == "run-1"
        assert after["created_at"] == first["created_at"]
        assert after["updated_at"] == first["updated_at"]
        assert len(await store.list_open_task_links()) == 1

        # 同内容重复 insert 亦返回 False 且不改写
        assert await store.insert_task_link_if_absent(
            self._link_payload()
        ) is False
        again = await store.get_task_link("task-1")
        assert again["updated_at"] == first["updated_at"]

    async def test_insert_if_absent_requires_task_id(self, tmp_path):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        with pytest.raises(ValueError):
            await store.insert_task_link_if_absent({"service": "n-agent"})

    async def test_insert_if_absent_reject_unknown_status(self, tmp_path):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        with pytest.raises(ValueError):
            await store.insert_task_link_if_absent(
                self._link_payload(status="terminal_snapshot")
            )

    async def test_get_missing_task_link_raises_not_found(self, tmp_path):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        with pytest.raises(EvaluationNotFoundError):
            await store.get_task_link("task-missing")
        assert await store.close_task_link("task-missing") is False

    async def test_list_open_task_links_filters_pending_only(self, tmp_path):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await store.upsert_task_link(self._link_payload(task_id="t-open"))
        await store.upsert_task_link(
            self._link_payload(task_id="t-closed", status="closed")
        )
        open_ids = {
            item["task_id"] for item in await store.list_open_task_links()
        }
        assert open_ids == {"t-open"}


# ---------------------------------------------------------------------------
# v14（plan-261222 T5）：evaluation_results.score_revision 列 + 评分修订绑定
#
# - v14 = 纯增量幂等迁移：evaluation_results 增 score_revision TEXT（默认
#   NULL）+ 新表 evaluation_score_revisions（服务+运行唯一键绑定）；
# - 迁移仅以既存在线采集事实登记 v1，历史结果不改写（score_revision 保持
#   NULL，按 v1 展示）；
# - save_result 透传 score_revision；_save_sample_sync 同一事务按
#   (service, run_id) 绑定修订并插入首次样本（覆盖未产生 job 的采集）。
# ---------------------------------------------------------------------------

REVISION_BINDING_TABLE = "evaluation_score_revisions"


def _binding_columns(db_path: str | Path) -> dict[str, tuple[str, int]]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            f"PRAGMA table_info({REVISION_BINDING_TABLE})"
        ).fetchall()
    finally:
        conn.close()
    return {row[1]: (row[2], row[5]) for row in rows}


def _bindings(db_path: str | Path) -> dict[tuple[str, str], str]:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"SELECT target_service, run_id, score_revision FROM "
            f"{REVISION_BINDING_TABLE}"
        ).fetchall()
    finally:
        conn.close()
    return {(row["target_service"], row["run_id"]): row["score_revision"]
            for row in rows}


def _make_v13_db(db_path: Path) -> None:
    """构造 v13 旧库：按当前 DDL 建库后降级——去掉 v14 增量（score_revision
    列与 evaluation_score_revisions 表）、回退 user_version=13 并清除 v14
    迁移标记，插入 1 行历史 result 与 1 条线上采集事实（含 run_id）。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    SQLiteEvaluationStore(str(db_path))
    now = _iso_now()
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("ALTER TABLE evaluation_results DROP COLUMN score_revision")
        conn.execute(f"DROP TABLE {REVISION_BINDING_TABLE}")
        conn.execute(
            "DELETE FROM evaluation_schema_migrations WHERE version = ?",
            (SCHEMA_VERSION,),
        )
        conn.execute(
            "INSERT INTO evaluation_results (result_id, job_id, provenance, "
            "metric_name, metric_version, status, evidence_hash, "
            "evaluated_at, created_at) "
            "VALUES ('r-legacy', 'job-legacy', 'automatic', 'm', 'v1', "
            "'value', '', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO evaluation_samples (sample_id, producer_event_id, "
            "service, target_json, snapshot_ref, snapshot_hash, "
            "schema_version, captured_at, sample_probability, "
            "sampling_policy_version, cohort, payload_hash, created_at) "
            "VALUES ('s-legacy', 'evt-legacy', 'n-agent', ?, '', '', '', ?, "
            "1.0, '', '', '', ?)",
            (
                json.dumps({
                    "kind": "agent_run", "run_id": "run-legacy",
                    "session_id": "sess-legacy",
                }),
                now, now,
            ),
        )
        conn.execute(
            "INSERT INTO evaluation_samples (sample_id, producer_event_id, "
            "service, target_json, snapshot_ref, snapshot_hash, "
            "schema_version, captured_at, sample_probability, "
            "sampling_policy_version, cohort, payload_hash, created_at) "
            "VALUES ('s-legacy-2', 'evt-legacy-2', 'n-agent', ?, '', '', '', "
            "?, 1.0, '', '', '', ?)",
            (json.dumps({"kind": "retrieval"}), now, now),
        )
        conn.execute("PRAGMA user_version = 13")
        conn.commit()


def _sample_payload(run_id=None, *, producer_event_id=None, **overrides) -> dict:
    payload = {
        "producer_event_id": producer_event_id or f"evt-{uuid4().hex[:8]}",
        "service": "n-agent",
        "target": {
            "kind": "agent_run", "subject_id": run_id or "run-x",
            "subject_revision": "rev-1", "run_id": run_id,
        },
        "evidence_targets": [],
        "snapshot_ref": "ref",
        "snapshot_hash": "h" * 8,
        "schema_version": "v1",
        "captured_at": None,
        "sample_probability": 1.0,
        "sampling_policy_version": "",
        "cohort": "",
    }
    payload.update(overrides)
    return payload


class TestV14Schema:
    def test_empty_db_gets_score_revision_column_and_binding_table(
        self, tmp_path
    ):
        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(str(db_path))
        assert _read_user_version(db_path) == SCHEMA_VERSION
        info = _result_column_info(db_path)
        assert info["score_revision"] == ("TEXT", 0, None)
        columns = _binding_columns(db_path)
        assert set(columns) == {
            "target_service", "run_id", "score_revision", "created_at",
        }
        # (target_service, run_id) 复合主键：服务+运行唯一键绑定
        assert columns["target_service"] == ("TEXT", 1)
        assert columns["run_id"] == ("TEXT", 2)
        assert columns["score_revision"] == ("TEXT", 0)
        assert _migration_versions(db_path).count(SCHEMA_VERSION) == 1
        assert store.path.exists()

    async def test_v13_upgrade_keeps_history_and_registers_v1_bindings(
        self, tmp_path
    ):
        """v13 旧库增量升级：历史行保留且 score_revision 为 NULL（历史结果
        不改写）；迁移仅以既存在线采集事实登记 v1 绑定；非 agent_run 采集
        不登记。"""
        db_path = tmp_path / "evaluations.db"
        _make_v13_db(db_path)

        store = SQLiteEvaluationStore(str(db_path))
        assert _read_user_version(db_path) == SCHEMA_VERSION
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM evaluation_results WHERE result_id = 'r-legacy'"
            ).fetchone()
        assert row is not None
        assert row["score_revision"] is None
        assert row["metric_name"] == "m"
        # 既存 agent_run 采集事实登记 v1；retrieval 采集不登记
        assert _bindings(db_path) == {("n-agent", "run-legacy"): "v1"}
        assert _result_columns(db_path)["score_revision"] == "TEXT"
        assert _migration_versions(db_path).count(SCHEMA_VERSION) == 1
        # 历史行仍可经 store 读取，score_revision 为 NULL（按 v1 展示）
        loaded = await store.load_result("r-legacy")
        assert loaded["score_revision"] is None

    def test_v13_upgrade_reopen_idempotent(self, tmp_path):
        db_path = tmp_path / "evaluations.db"
        _make_v13_db(db_path)
        SQLiteEvaluationStore(str(db_path))
        SQLiteEvaluationStore(str(db_path))
        assert _read_user_version(db_path) == SCHEMA_VERSION
        assert _bindings(db_path) == {("n-agent", "run-legacy"): "v1"}
        assert _migration_versions(db_path).count(SCHEMA_VERSION) == 1

    def test_v13_upgrade_failure_rolls_back_whole_transaction(
        self, tmp_path, monkeypatch
    ):
        db_path = tmp_path / "evaluations.db"
        _make_v13_db(db_path)

        def _boom(self, conn):
            raise RuntimeError("boom")

        monkeypatch.setattr(
            SQLiteEvaluationStore, "_upgrade_schema_v13_to_v14", _boom
        )
        with pytest.raises(RuntimeError):
            SQLiteEvaluationStore(str(db_path))
        assert _read_user_version(db_path) == 13
        assert "score_revision" not in _result_columns(db_path)
        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM evaluation_results "
                "WHERE result_id = 'r-legacy'"
            ).fetchone()[0]
            migrations = conn.execute(
                "SELECT COUNT(*) FROM evaluation_schema_migrations "
                "WHERE version = ?",
                (SCHEMA_VERSION,),
            ).fetchone()[0]
        assert row == 1
        assert migrations == 0


class TestScoreRevisionPassthrough:
    async def test_save_result_roundtrip_with_and_without_score_revision(
        self, tmp_path
    ):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        result_id = await store.save_result(
            _automatic_result_payload(score_revision="online-evidence-v1.1")
        )
        loaded = await store.load_result(result_id)
        assert loaded["score_revision"] == "online-evidence-v1.1"

        plain_id = await store.save_result(_automatic_result_payload())
        plain = await store.load_result(plain_id)
        assert plain["score_revision"] is None


class TestSampleRevisionBinding:
    async def test_first_capture_binds_default_revision(self, tmp_path):
        """首次采集默认绑定 online-evidence-v1.1；未产生 job 的采集同样被
        覆盖（仅落样本、无 job 展开）。"""
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await store.save_sample(_sample_payload("run-a"))
        assert _bindings(tmp_path / "evaluations.db") == {
            ("n-agent", "run-a"): "online-evidence-v1.1",
        }

    async def test_sample_without_run_id_does_not_bind(self, tmp_path):
        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        await store.save_sample(_sample_payload(None))
        assert _bindings(tmp_path / "evaluations.db") == {}

    async def test_late_capture_after_switch_closed_keeps_original_revision(
        self, tmp_path
    ):
        """跨开关迟到：先按默认 v1.1 绑定；随后新库默认改 v1（开关关闭仅
        影响新运行），同运行无显式修订的迟到采集继承已提交绑定 v1.1；
        新运行按新默认绑定 v1。"""
        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(
            str(db_path), default_score_revision="online-evidence-v1.1"
        )
        await store.save_sample(_sample_payload("run-a"))
        closed = SQLiteEvaluationStore(
            str(db_path), default_score_revision="v1"
        )
        await closed.save_sample(
            _sample_payload("run-a", producer_event_id="evt-late")
        )
        await closed.save_sample(_sample_payload("run-new"))
        assert _bindings(db_path) == {
            ("n-agent", "run-a"): "online-evidence-v1.1",
            ("n-agent", "run-new"): "v1",
        }

    async def test_explicit_conflicting_revision_is_rejected(self, tmp_path):
        """显式冲突：同运行已绑定 v1.1 时携带显式 v1 的新采集拒绝，绑定
        不被改写。"""
        from app.domain.evaluation.errors import EvaluationConflictError

        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(str(db_path))
        await store.save_sample(_sample_payload("run-a"))
        with pytest.raises(EvaluationConflictError):
            await store.save_sample(
                _sample_payload(
                    "run-a", producer_event_id="evt-other",
                    score_revision="v1",
                )
            )
        assert _bindings(db_path) == {
            ("n-agent", "run-a"): "online-evidence-v1.1",
        }

    async def test_explicit_matching_revision_is_accepted(self, tmp_path):
        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(str(db_path))
        await store.save_sample(
            _sample_payload("run-a", score_revision="online-evidence-v1.1")
        )
        await store.save_sample(
            _sample_payload(
                "run-a", producer_event_id="evt-2",
                score_revision="online-evidence-v1.1",
            )
        )
        assert _bindings(db_path) == {
            ("n-agent", "run-a"): "online-evidence-v1.1",
        }

    async def test_unknown_revision_is_rejected(self, tmp_path):
        from app.domain.evaluation.models import EvaluationValidationError

        store = SQLiteEvaluationStore(str(tmp_path / "evaluations.db"))
        with pytest.raises(EvaluationValidationError):
            await store.save_sample(
                _sample_payload("run-a", score_revision="online-evidence-v9")
            )
        assert _bindings(tmp_path / "evaluations.db") == {}

    async def test_idempotent_replay_keeps_binding(self, tmp_path):
        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(str(db_path))
        payload = _sample_payload("run-a")
        first = await store.save_sample(payload)
        again = await store.save_sample(dict(payload))
        assert again == first
        assert _bindings(db_path) == {
            ("n-agent", "run-a"): "online-evidence-v1.1",
        }

    async def test_concurrent_first_capture_binds_once(self, tmp_path):
        """并发首次采集只产生一个绑定（AC15）：并发默认采集同一运行，
        以已提交绑定为准，不重复绑定、不改写。"""
        import asyncio

        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(str(db_path))

        async def submit(index):
            return await store.save_sample(
                _sample_payload("run-cc", producer_event_id=f"evt-{index}")
            )

        await asyncio.gather(*(submit(index) for index in range(6)))
        assert _bindings(db_path) == {
            ("n-agent", "run-cc"): "online-evidence-v1.1",
        }

    async def test_revision_not_readable_after_delete(self, tmp_path):
        """删除后不可回读：运行删除登记 tombstone 后，评分投影不再返回
        该运行的修订归属。"""
        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(str(db_path))
        await store.save_sample(_sample_payload("run-del"))
        await store.record_deletion_tombstone({
            "subject_kind": "agent_run", "subject_id": "run-del",
        })
        rows = await store.query_composite_run_inputs([("n-agent", "run-del")])
        assert rows == []


# ---------------------------------------------------------------------------
# v14 → v15（plan-261222 T7 登记，T12 收尾）：真实旧库升级用例——无 dispatch
# 表的 v14 库经 _upgrade_schema_v14_to_v15 幂等补建派发凭据表，保留账本
# 历史，不整体重置。
# ---------------------------------------------------------------------------


def _make_v14_db(db_path: Path) -> None:
    """构造 v14 旧库：按当前 DDL 建库后降级——去掉 v15 增量（evaluation_
    vision_dispatches 派发凭据表；索引随表删除，v15 起不再建 job_id 索引）、
    回退 user_version=14 并清除 v15 迁移标记，插入 1 行历史 result。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    SQLiteEvaluationStore(str(db_path))
    now = _iso_now()
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("DROP TABLE evaluation_vision_dispatches")
        conn.execute(
            "DELETE FROM evaluation_schema_migrations WHERE version = ?",
            (SCHEMA_VERSION,),
        )
        conn.execute(
            "INSERT INTO evaluation_results (result_id, job_id, provenance, "
            "metric_name, metric_version, status, evidence_hash, "
            "evaluated_at, created_at) "
            "VALUES ('r-v14', 'job-v14', 'automatic', 'm', 'v1', "
            "'value', '', ?, ?)",
            (now, now),
        )
        conn.execute("PRAGMA user_version = 14")
        conn.commit()


def _dispatch_table_exists(db_path: str | Path) -> bool:
    with sqlite3.connect(str(db_path)) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND "
            "name = 'evaluation_vision_dispatches'"
        ).fetchone()
    return bool(row[0])


class TestV15Schema:
    def test_empty_db_gets_vision_dispatches_table(self, tmp_path):
        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(str(db_path))
        assert _read_user_version(db_path) == SCHEMA_VERSION
        assert _dispatch_table_exists(db_path)
        assert _migration_versions(db_path).count(SCHEMA_VERSION) == 1
        assert store.path.exists()

    async def test_v14_upgrade_keeps_history_and_creates_dispatch_table(
        self, tmp_path
    ):
        """v14 旧库（无 dispatch 表）增量升级：派发凭据表幂等补建，历史行
        原样保留（不改写、不重置），user_version 推进到当前版本。"""
        db_path = tmp_path / "evaluations.db"
        _make_v14_db(db_path)

        store = SQLiteEvaluationStore(str(db_path))
        assert _read_user_version(db_path) == SCHEMA_VERSION
        assert _dispatch_table_exists(db_path)
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM evaluation_results WHERE result_id = 'r-v14'"
            ).fetchone()
        assert row is not None
        assert row["metric_name"] == "m"
        assert row["job_id"] == "job-v14"
        assert _migration_versions(db_path).count(SCHEMA_VERSION) == 1
        # 历史行仍可经 store 读取
        loaded = await store.load_result("r-v14")
        assert loaded["job_id"] == "job-v14"

    def test_v14_upgrade_reopen_idempotent(self, tmp_path):
        db_path = tmp_path / "evaluations.db"
        _make_v14_db(db_path)
        SQLiteEvaluationStore(str(db_path))
        SQLiteEvaluationStore(str(db_path))
        assert _read_user_version(db_path) == SCHEMA_VERSION
        assert _dispatch_table_exists(db_path)
        assert _migration_versions(db_path).count(SCHEMA_VERSION) == 1

    def test_v14_upgrade_failure_rolls_back_whole_transaction(
        self, tmp_path, monkeypatch
    ):
        db_path = tmp_path / "evaluations.db"
        _make_v14_db(db_path)

        def _boom(conn):
            raise RuntimeError("boom")

        monkeypatch.setattr(
            SQLiteEvaluationStore, "_upgrade_schema_v14_to_v15",
            staticmethod(_boom),
        )
        with pytest.raises(RuntimeError):
            SQLiteEvaluationStore(str(db_path))
        assert _read_user_version(db_path) == 14
        assert not _dispatch_table_exists(db_path)
        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM evaluation_results "
                "WHERE result_id = 'r-v14'"
            ).fetchone()[0]
            migrations = conn.execute(
                "SELECT COUNT(*) FROM evaluation_schema_migrations "
                "WHERE version = ?",
                (SCHEMA_VERSION,),
            ).fetchone()[0]
        assert row == 1
        assert migrations == 0


# ---------------------------------------------------------------------------
# v15 → v16（plan-261222 T15）：执行交付事实记录——真实旧库升级用例对齐
# v14→v15 模式：无事实表的 v15 库经 _upgrade_schema_v15_to_v16 幂等补建
# （执行交付事实表 + 受理关联 parent_run 查询索引），保留账本历史，不整体
# 重置。
# ---------------------------------------------------------------------------

EXECUTION_FACTS_TABLE = "evaluation_execution_facts"


def _make_v15_db(db_path: Path) -> None:
    """构造 v15 旧库：按当前 DDL 建库后降级——去掉 v16 增量（evaluation_
    execution_facts 执行交付事实表与 idx_task_links_parent_run 索引）、
    回退 user_version=15 并清除 v16 迁移标记，插入 1 行历史 result。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    SQLiteEvaluationStore(str(db_path))
    now = _iso_now()
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(f"DROP TABLE {EXECUTION_FACTS_TABLE}")
        conn.execute("DROP INDEX IF EXISTS idx_task_links_parent_run")
        conn.execute(
            "DELETE FROM evaluation_schema_migrations WHERE version = ?",
            (SCHEMA_VERSION,),
        )
        conn.execute(
            "INSERT INTO evaluation_results (result_id, job_id, provenance, "
            "metric_name, metric_version, status, evidence_hash, "
            "evaluated_at, created_at) "
            "VALUES ('r-v15', 'job-v15', 'automatic', 'm', 'v1', "
            "'value', '', ?, ?)",
            (now, now),
        )
        conn.execute("PRAGMA user_version = 15")
        conn.commit()


def _facts_table_exists(db_path: str | Path) -> bool:
    with sqlite3.connect(str(db_path)) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND "
            "name = ?",
            (EXECUTION_FACTS_TABLE,),
        ).fetchone()
    return bool(row[0])


def _fact_columns(db_path: str | Path) -> dict[str, tuple[str, int]]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            f"PRAGMA table_info({EXECUTION_FACTS_TABLE})"
        ).fetchall()
    finally:
        conn.close()
    return {row[1]: (row[2], row[5]) for row in rows}


def _execution_facts(db_path: str | Path) -> list[dict]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"SELECT * FROM {EXECUTION_FACTS_TABLE} ORDER BY task_id"
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


class TestV16Schema:
    def test_empty_db_gets_execution_facts_table(self, tmp_path):
        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(str(db_path))
        assert _read_user_version(db_path) == SCHEMA_VERSION
        columns = _fact_columns(db_path)
        assert set(columns) == {
            "task_id", "service", "parent_run_id", "has_execution_run",
            "terminal_status", "created_at", "updated_at",
        }
        # task_id 单列主键：受理关联任务唯一，事实按任务幂等冻结
        assert columns["task_id"] == ("TEXT", 1)
        assert columns["has_execution_run"] == ("INTEGER", 0)
        assert _migration_versions(db_path).count(SCHEMA_VERSION) == 1
        assert store.path.exists()

    async def test_v15_upgrade_keeps_history_and_creates_facts_table(
        self, tmp_path
    ):
        """v15 旧库（无事实表）增量升级：执行交付事实表与 parent_run 索引
        幂等补建，历史行原样保留（不改写、不重置），user_version 推进到
        当前版本。"""
        db_path = tmp_path / "evaluations.db"
        _make_v15_db(db_path)

        store = SQLiteEvaluationStore(str(db_path))
        assert _read_user_version(db_path) == SCHEMA_VERSION
        assert _facts_table_exists(db_path)
        with sqlite3.connect(str(db_path)) as conn:
            indexes = {
                row[1] for row in conn.execute(
                    "PRAGMA index_list(evaluation_task_links)"
                )
            }
        assert "idx_task_links_parent_run" in indexes
        with sqlite3.connect(str(db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM evaluation_results WHERE result_id = 'r-v15'"
            ).fetchone()
        assert row is not None
        assert row["job_id"] == "job-v15"
        assert _migration_versions(db_path).count(SCHEMA_VERSION) == 1
        # 历史行仍可经 store 读取
        loaded = await store.load_result("r-v15")
        assert loaded["job_id"] == "job-v15"

    def test_v15_upgrade_reopen_idempotent(self, tmp_path):
        db_path = tmp_path / "evaluations.db"
        _make_v15_db(db_path)
        SQLiteEvaluationStore(str(db_path))
        SQLiteEvaluationStore(str(db_path))
        assert _read_user_version(db_path) == SCHEMA_VERSION
        assert _facts_table_exists(db_path)
        assert _migration_versions(db_path).count(SCHEMA_VERSION) == 1

    def test_v15_upgrade_failure_rolls_back_whole_transaction(
        self, tmp_path, monkeypatch
    ):
        db_path = tmp_path / "evaluations.db"
        _make_v15_db(db_path)

        def _boom(conn):
            raise RuntimeError("boom")

        monkeypatch.setattr(
            SQLiteEvaluationStore, "_upgrade_schema_v15_to_v16",
            staticmethod(_boom),
        )
        with pytest.raises(RuntimeError):
            SQLiteEvaluationStore(str(db_path))
        assert _read_user_version(db_path) == 15
        assert not _facts_table_exists(db_path)
        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM evaluation_results "
                "WHERE result_id = 'r-v15'"
            ).fetchone()[0]
            migrations = conn.execute(
                "SELECT COUNT(*) FROM evaluation_schema_migrations "
                "WHERE version = ?",
                (SCHEMA_VERSION,),
            ).fetchone()[0]
        assert row == 1
        assert migrations == 0


class TestExecutionDeliveryFact:
    """执行交付事实：受理关联任务入账时同事务落库（plan-261222 T15），
    评分投影经存储端口 load_receipt_fact 默认读取。"""

    def _link_payload(self, **overrides) -> dict:
        payload = {
            "task_id": "task-1",
            "service": "n-agent",
            "owner": "user-1",
            "selected": True,
            "source": "dashboard",
            "origin_session_id": "session-1",
            "parent_run_id": "run-1",
            "policy_version": "visible.v1",
            "constraint_summary_json": {"rules": 1, "unparsed": 0},
            "status": "pending",
        }
        payload.update(overrides)
        return payload

    async def test_upsert_task_link_records_execution_fact(self, tmp_path):
        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(str(db_path))
        await store.upsert_task_link(self._link_payload())
        rows = _execution_facts(db_path)
        assert len(rows) == 1
        fact = rows[0]
        # 受理时刻事实：本轮尚无独立执行运行、任务终态未决
        assert fact["task_id"] == "task-1"
        assert fact["service"] == "n-agent"
        assert fact["parent_run_id"] == "run-1"
        assert fact["has_execution_run"] == 0
        assert fact["terminal_status"] == "pending"
        assert fact["created_at"] == fact["updated_at"]

    async def test_upsert_replay_does_not_rewrite_fact(self, tmp_path):
        """事实写入幂等：同内容重复入账与内容变化 UPDATE 均不重复写、
        不改写首次冻结事实。"""
        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(str(db_path))
        await store.upsert_task_link(self._link_payload())
        first = _execution_facts(db_path)[0]
        await store.upsert_task_link(self._link_payload())
        await store.upsert_task_link(self._link_payload(terminal_version="2"))
        rows = _execution_facts(db_path)
        assert len(rows) == 1
        assert rows[0] == first

    async def test_insert_if_absent_records_fact_only_when_created(
        self, tmp_path
    ):
        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(str(db_path))
        assert await store.insert_task_link_if_absent(
            self._link_payload()
        ) is True
        assert len(_execution_facts(db_path)) == 1
        # 竞态败者（DO NOTHING）不重复写事实
        assert await store.insert_task_link_if_absent(
            self._link_payload()
        ) is False
        assert len(_execution_facts(db_path)) == 1

    async def test_load_receipt_fact_maps_positive_fact(self, tmp_path):
        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(str(db_path))
        await store.upsert_task_link(self._link_payload())
        fact = await store.load_receipt_fact("n-agent", "run-1")
        assert fact == {"task_created": True, "execution_delivered": False}

    async def test_load_receipt_fact_without_link_is_none(self, tmp_path):
        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(str(db_path))
        assert await store.load_receipt_fact("n-agent", "run-x") is None

    async def test_load_receipt_fact_missing_fact_record_is_none(
        self, tmp_path
    ):
        """账本无事实记录（如 v15 期入账的历史关联）：返回 None——评分侧
        维持保守 insufficient，不推测（spec 第 4 节）。"""
        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(str(db_path))
        await store.upsert_task_link(self._link_payload())
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(f"DELETE FROM {EXECUTION_FACTS_TABLE}")
            conn.commit()
        assert await store.load_receipt_fact("n-agent", "run-1") is None

    async def test_load_receipt_fact_execution_run_is_delivered(self, tmp_path):
        """任一关联任务已有独立执行运行 → 本轮视为有执行交付（不按纯受理）。"""
        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(str(db_path))
        await store.upsert_task_link(self._link_payload())
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                f"UPDATE {EXECUTION_FACTS_TABLE} SET has_execution_run = 1"
            )
            conn.commit()
        fact = await store.load_receipt_fact("n-agent", "run-1")
        assert fact == {"task_created": True, "execution_delivered": True}

    async def test_concurrent_link_writes_write_single_fact(self, tmp_path):
        """并发入账幂等：并发写同一受理关联，事实仅落一行（INSERT OR
        IGNORE + BEGIN IMMEDIATE 串行化，与任务关联写入同一保证）。"""
        db_path = tmp_path / "evaluations.db"
        store = SQLiteEvaluationStore(str(db_path))
        payload = self._link_payload()

        async def submit(index):
            return await store.upsert_task_link(payload)

        await asyncio.gather(*(submit(index) for index in range(6)))
        assert len(_execution_facts(db_path)) == 1
