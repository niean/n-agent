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
        assert SCHEMA_VERSION == 10
        assert _read_user_version(db_path) == 10

        # 默认 NULL：TEXT 类型、无 NOT NULL、无默认值表达式
        info = _result_column_info(db_path)
        assert info["detail_code"] == ("TEXT", 0, None)

        link_columns = _task_link_columns(db_path)
        assert set(link_columns) == set(TASK_LINK_COLUMNS)
        # task_id TEXT PRIMARY KEY（table_info pk 序号 1）
        assert link_columns["task_id"][1] == 1
        assert link_columns["task_id"][0] == "TEXT"
        assert _migration_versions(db_path).count(10) == 1
        assert store.path.exists()

    def test_empty_db_reopen_idempotent(self, tmp_path):
        db_path = tmp_path / "evaluations.db"
        SQLiteEvaluationStore(str(db_path))
        SQLiteEvaluationStore(str(db_path))
        assert _read_user_version(db_path) == 10
        assert set(_result_columns(db_path)) >= {"detail_code"}
        assert set(_task_link_columns(db_path)) == set(TASK_LINK_COLUMNS)


class TestV9UpgradePreservesHistory:
    async def test_v9_db_upgrade_keeps_history_row_and_adds_columns(self, tmp_path):
        db_path = tmp_path / "evaluations.db"
        _make_v9_db(db_path)

        store = SQLiteEvaluationStore(str(db_path))
        assert _read_user_version(db_path) == 10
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
        assert _migration_versions(db_path).count(10) == 1
        # 历史行仍可经 store 读取
        loaded = await store.load_result("r-legacy")
        assert loaded["detail_code"] is None

    def test_v9_upgrade_reopen_idempotent(self, tmp_path):
        db_path = tmp_path / "evaluations.db"
        _make_v9_db(db_path)
        SQLiteEvaluationStore(str(db_path))
        SQLiteEvaluationStore(str(db_path))
        assert _read_user_version(db_path) == 10
        with sqlite3.connect(str(db_path)) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM evaluation_results "
                "WHERE result_id = 'r-legacy'"
            ).fetchone()[0]
        assert count == 1
        assert _migration_versions(db_path).count(10) == 1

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
                "WHERE version = 10"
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
