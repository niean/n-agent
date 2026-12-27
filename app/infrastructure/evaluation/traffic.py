"""会话测试流量登记，与评估账本同事务管理。"""
import sqlite3

E2E_SESSIONS_DDL = """
CREATE TABLE IF NOT EXISTS evaluation_e2e_sessions (
    service TEXT NOT NULL,
    session_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (service, session_id)
)
"""


def session_source(conn: sqlite3.Connection, service: str, session_id: str) -> str | None:
    row = conn.execute(
        "SELECT source FROM evaluation_e2e_sessions WHERE service=? AND session_id=?",
        (service, session_id),
    ).fetchone()
    return row[0] if row else None


def clear_session(conn: sqlite3.Connection, kind: str, subject_id: str) -> None:
    # 账本 session tombstone 本身跨 service 生效。
    if kind == "session":
        conn.execute("DELETE FROM evaluation_e2e_sessions WHERE session_id=?", (subject_id,))
