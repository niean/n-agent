#!/usr/bin/env bash
# E2E 测试数据一键清理（对应处理过程固化为脚本，20270101）：
#   ① 删除 Title 前缀不是"标准:"的会话及对应资源：
#      走 DELETE /chat/sessions/{id} 应用接口，级联清理 runs/messages 等，
#      并触发评估账本 tombstone 级联传播
#   ② tombstone 删除来源会话为"未关联会话"的运行评分/评分明细线上记录：
#      按两视图共用 current 视图语义定位 session_id 为空的线上场景结果，
#      经 record_deletion_tombstones_batch 登记 result 级 tombstone（幂等）
#   ③ 回查历次未关联评分，级联清理独占样本证据、图片、反馈及投递，保留审计账本
# 可重复执行（第二次运行为 no-op）；日志写入 locals/harness_tmp/cleanup-<时间戳>.log
# 用法：
#   sh tests/e2e/cleanup_test_data.sh
[ -n "${BASH_VERSION:-}" ] || exec bash "$0" "$@"
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# 编排运行沿用隔离预检确认的地址，手动执行保留原本地默认值。
KEEPER_TITLE_PREFIX='标准:'
source "$REPO_ROOT/tests/e2e/environment.sh"
BASE_URL="$(e2e_resolve_base_url)"
LOG="$REPO_ROOT/locals/harness_tmp/cleanup-$(date +%Y%m%d-%H%M%S).log"

mkdir -p "$REPO_ROOT/locals/harness_tmp"
: > "$LOG"
log() { echo "$@" | tee -a "$LOG"; }

app_container="$(cd "$REPO_ROOT/docker" && docker compose ps -q n-agent)"
if [ -z "$app_container" ]; then
  echo "ERROR: n-agent 容器未运行，请先执行 sh docker/restart.sh" >&2
  exit 1
fi
cd "$REPO_ROOT/docker"

log "cleanup started $(date '+%F %T') keeper_prefix=$KEEPER_TITLE_PREFIX base=$BASE_URL container=$app_container"

# ---------- ① 会话清理 ----------
log "---- ① 会话清理（Title 前缀非 [$KEEPER_TITLE_PREFIX]）----"
IDS="$(docker compose exec -T n-agent python3 - "$KEEPER_TITLE_PREFIX" <<'PY'
import sqlite3, sys
con = sqlite3.connect('file:/app/locals/sessions.db?mode=ro', uri=True)
for (sid,) in con.execute(
    "SELECT id FROM sessions WHERE title IS NULL OR title NOT LIKE ? || '%' ORDER BY created_at",
    (sys.argv[1],)):
    print(sid)
PY
)"

OK=0; FAIL=0
while IFS= read -r sid; do
  [ -z "$sid" ] && continue
  [[ "$sid" =~ ^[a-zA-Z0-9_-]+$ ]] || { log "Invalid session ID: $sid"; exit 1; }
  code="$(curl --max-time 60 -sS -o /dev/null -w '%{http_code}' -X DELETE "$BASE_URL/chat/sessions/$sid" || echo ERR)"
  log "DELETE session $sid -> $code"
  case "$code" in 200|201|204) OK=$((OK+1));; *) FAIL=$((FAIL+1));; esac
done <<< "$IDS"
log "sessions: deleted_ok=$OK deleted_fail=$FAIL"

# ---------- ①b 附带资源直清（应用级联未覆盖的孤儿行，D171 缺口） ----------
# DELETE /chat/sessions 级联只覆盖 sessions.db 主链（agent_runs/messages/
# tool_calls/task_states/summaries/tasks 及其附件制品、delegations、评估账本
# tombstone）；以下 session-keyed 表不随删，需按会话是否仍存在清理历次遗留资源。
# screenshots（浏览器截图 meta.db）按 TTL 自动过期，不在此清。
log "---- ①b 附带资源孤儿行直清 ----"
docker compose exec -T n-agent python3 - <<'PY' | tee -a "$LOG"
import sqlite3
con = sqlite3.connect('file:/app/locals/sessions.db?mode=rw', uri=True)
cur = con.cursor()
cur.execute("BEGIN IMMEDIATE")
SESSION_TABLES = (
    'messages', 'tool_calls', 'summaries', 'task_states',
    'usage_records', 'compression_stats', 'sandbox_execution_history',
    'sandbox_released_history', 'scheduled_task_executions', 'scheduled_tasks',
)
total = 0
for t in SESSION_TABLES:
    exists = cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (t,)
    ).fetchone()
    if not exists:
        print('SKIP %s (no table)' % t)
        continue
    cols = {r[1] for r in cur.execute('pragma table_info(%s)' % t)}
    if 'session_id' not in cols:
        print('SKIP %s (no session_id col)' % t)
        continue
    c = cur.execute(
        "DELETE FROM %s WHERE session_id != '' "
        "AND session_id NOT IN (SELECT id FROM sessions)" % t
    ).rowcount
    total += c
    print('DELETED %s %d' % (t, c))
# 浏览器登记簿：仅直清已关闭的孤儿会话；非关闭状态保留并告警（可能仍有
# 后端浏览器上下文在跑，行删除会制造僵尸）
if cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='browser_sessions'").fetchone():
    match = "n_agent_session_id != '' AND n_agent_session_id NOT IN (SELECT id FROM sessions)"
    pending = cur.execute(f"SELECT count(*) FROM browser_sessions WHERE {match} AND status != 'closed'").fetchone()[0]
    if pending:
        print("WARN open browser_sessions kept:", pending)
    cur.execute(f"CREATE TEMP TABLE closed AS SELECT id FROM browser_sessions WHERE {match} AND status = 'closed'")
    for table in ('browser_actions', 'browser_host_grants', 'browser_profile_leases', 'browser_sessions'):
        key = 'id' if table == 'browser_sessions' else 'browser_session_id'
        if not cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            continue
        predicate = f"{key} IN (SELECT id FROM closed)"
        if table != 'browser_sessions':
            predicate += f" OR ({key} != '' AND {key} NOT IN (SELECT id FROM browser_sessions))"
        count = cur.execute(f"DELETE FROM {table} WHERE {predicate}").rowcount
        print("DELETED", table, count)
        total += count
tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")}
parents = []
if 'delegations' in tables:
    parents = cur.execute("""
        SELECT parent_session_id FROM delegations
        WHERE parent_session_id != '' AND parent_session_id NOT IN (SELECT id FROM sessions)
        GROUP BY parent_session_id
        HAVING count(*) = sum(CASE WHEN parent_source='realtime'
            AND status IN ('succeeded','failed','cancelled') THEN 1 ELSE 0 END)
    """).fetchall()
con.commit()
con.close()
print('SWEEP_TOTAL_ROWS %d' % total)
if parents:
    import asyncio
    from app.infrastructure.registry.sqlite_delegation_registry import SQLiteDelegationRegistry
    registry = SQLiteDelegationRegistry('/app/locals/sessions.db')
    for (parent,) in parents:
        print('DELETED delegations', asyncio.run(registry.delete_by_parent_session(parent)))
PY

# 制品通过服务删除，避免只删元数据留下修订和文件。保留已发布、仍有任务或附件的制品。
ARTIFACTS="$(docker compose exec -T n-agent python3 - <<'PY'
import sqlite3
db = sqlite3.connect('file:/app/locals/sessions.db?mode=ro', uri=True)
tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
if {'artifacts', 'published_artifacts', 'tasks', 'task_attachments'} <= tables:
    for (aid,) in db.execute("""
        SELECT a.id FROM artifacts a
        WHERE a.status='draft' AND a.source_kind IN ('task_artifact','task_attachment')
          AND a.source_session_id != '' AND a.source_session_id NOT IN (SELECT id FROM sessions)
          AND NOT EXISTS (SELECT 1 FROM published_artifacts p WHERE p.artifact_id=a.id)
          AND NOT EXISTS (SELECT 1 FROM task_attachments t WHERE t.id=a.source_ref)
          AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id = a.source_context_ref)
    """):
        print(aid)
PY
)"
ARTIFACT_OK=0; ARTIFACT_FAIL=0
while IFS= read -r aid; do
  [ -z "$aid" ] && continue
  [[ "$aid" =~ ^[a-zA-Z0-9_-]+$ ]] || { log "Invalid artifact ID"; exit 1; }
  code="$(curl --max-time 60 -sS -o /dev/null -w '%{http_code}' -X DELETE "$BASE_URL/chat/artifacts/$aid" || echo ERR)"
  log "DELETE artifact $aid -> $code"
  case "$code" in 200|201|204) ARTIFACT_OK=$((ARTIFACT_OK+1));; *) ARTIFACT_FAIL=$((ARTIFACT_FAIL+1));; esac
done <<< "$ARTIFACTS"
log "artifacts: deleted_ok=$ARTIFACT_OK deleted_fail=$ARTIFACT_FAIL"

# ---------- ② 未关联会话记录清理 ----------
log "---- ② 未关联会话的运行评分/评分明细记录（result tombstone）----"
if ! OUT="$(docker compose exec -T n-agent python3 - <<'PY'
import asyncio, sqlite3, sys
sys.path.insert(0, '/app')
from app.infrastructure.evaluation.store import SQLiteEvaluationStore

# 外层过滤投影值，避免 SQLite 将同名列解析为 si.session_id。
base = SQLiteEvaluationStore._RESULTS_PAGE_FROM_SQL + " AND ".join(
    SQLiteEvaluationStore._results_current_view_conditions()
)
conn = sqlite3.connect('file:/app/locals/evaluations.db?mode=ro', uri=True)
conn.row_factory = sqlite3.Row
rows = [dict(r) for r in conn.execute(f"""
    SELECT p.result_id, p.provenance AS prov, j.definition_id AS def_id, p.target_service
    FROM ({base}) p LEFT JOIN evaluation_jobs j ON j.job_id = p.job_id
    WHERE p.experiment_id IS NULL AND NULLIF(p.session_id, '') IS NULL
""")]
conn.close()
print("CANDIDATES %d" % len(rows))


# 重扫旧脚本的删除标记。不得通过单条评分删除共享样本上的其他评分或实验。
def cleanup_targets():
    projected = SQLiteEvaluationStore._RESULTS_PAGE_FROM_SQL + "1"
    with sqlite3.connect('file:/app/locals/evaluations.db?mode=ro', uri=True) as db:
        db.execute(f"""
            CREATE TEMP TABLE targets AS
            SELECT DISTINCT p.result_id, p.feedback_id, j.sample_id
            FROM ({projected}) p
            JOIN evaluation_deletion_tombstones t
              ON t.subject_kind='result' AND t.subject_id=p.result_id
            LEFT JOIN evaluation_jobs j ON j.job_id=p.job_id
            WHERE t.reason LIKE 'manual-cleanup: 来源会话为未关联会话%'
              AND p.experiment_id IS NULL AND NULLIF(p.session_id, '') IS NULL
        """)
        db.execute("CREATE UNIQUE INDEX target_id ON targets(result_id)")
        samples = [r[0] for r in db.execute("""
            SELECT DISTINCT x.sample_id FROM targets x
            JOIN evaluation_samples s ON s.sample_id=x.sample_id
            WHERE NOT EXISTS (
                SELECT 1 FROM evaluation_jobs j
                LEFT JOIN evaluation_results r ON r.job_id=j.job_id
                WHERE j.sample_id=x.sample_id AND (
                    j.experiment_id IS NOT NULL OR j.status='running'
                    OR (r.result_id IS NOT NULL AND r.result_id NOT IN (SELECT result_id FROM targets))
                )
            )
        """)]
        feedback = [r[0] for r in db.execute("""
            SELECT DISTINCT feedback_id FROM targets x WHERE feedback_id IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM evaluation_deletion_tombstones ft
                WHERE ft.subject_kind='feedback' AND ft.subject_id=x.feedback_id)
            AND NOT EXISTS (SELECT 1 FROM evaluation_results r
                WHERE r.feedback_id=x.feedback_id AND r.result_id NOT IN (SELECT result_id FROM targets))
        """)]
        deliveries = db.execute("""
            SELECT DISTINCT d.sink, d.external_id, d.result_id FROM evaluation_deliveries d
            JOIN targets USING(result_id) WHERE d.external_id != ''
        """).fetchall()
    return samples, feedback, deliveries


async def cleanup_resources(store):
    from pathlib import Path
    from app.config import Settings
    from app.application.evaluation_deletion import EvaluationDeletionService
    from app.application.evaluation_image_store import build_evaluation_image_store
    from app.infrastructure.evaluation.evidence_store import LocalEvidenceStore

    samples, feedback, deliveries = cleanup_targets()
    print("RESOURCE_TARGETS samples=%d feedback=%d deliveries=%d" %
          (len(samples), len(feedback), len(deliveries)))
    await store.record_deletion_tombstones_batch([
        dict(subject_kind=kind, subject_id=i, reason="manual-cleanup: 未关联评分附带资源")
        for kind, ids in [('feedback', feedback), ('sample', samples)] for i in ids
    ])
    if samples:
        settings = Settings()
        if Path(settings.evaluation_ledger_path).resolve() != Path('/app/locals/evaluations.db').resolve():
            raise RuntimeError("evaluation ledger path mismatch")
        images = build_evaluation_image_store(
            configured_key=settings.evaluation_image_copy_key,
            ledger_path=settings.evaluation_ledger_path,
            snapshots_root=settings.evaluation_snapshots_root,
        )
        evidence = LocalEvidenceStore(Path(settings.evaluation_snapshots_root), store, image_store=images)
        service = EvaluationDeletionService(store=store, evidence_store=evidence, image_store=images)
        report = await service._cascade_samples(samples)
        print("CASCADE", report)
        if report['errors']:
            raise RuntimeError("评分证据清理失败")
    # 人评和共享样本按 result 单独补登记外部删除任务。
    for sink, external_id, result_id in deliveries:
        key = dict(sink=sink, external_id=external_id, subject_kind='result', subject_id=result_id)
        if await store.find_deletion_task(**key) is None:
            await store.save_deletion_task(dict(key, result_id=result_id))


async def main():
    store = SQLiteEvaluationStore('/app/locals/evaluations.db')
    tombstones = [{
        'subject_kind': 'result',
        'subject_id': row['result_id'],
        'reason': 'manual-cleanup: 来源会话为未关联会话（E2E 测试清理脚本）',
        'payload': {
            'provenance': row['prov'],
            'definition_id': row['def_id'],
            'target_service': row['target_service'],
        },
    } for row in rows]
    inserted = await store.record_deletion_tombstones_batch(tombstones)
    print("TOMBSTONED %d/%d" % (sum(inserted), len(inserted)))
    for row, ok in zip(rows, inserted):
        print("%s %s %s" % ('DELETED' if ok else 'SKIP    ', row['result_id'], row['def_id']))


    await cleanup_resources(store)


asyncio.run(main())
PY
)"; then
  echo "$OUT" | tee -a "$LOG"
  log "ERROR: ② 未关联记录清理失败（tombstone 可能已部分写入，资源级联中断）"
  exit 1
fi
echo "$OUT" | tee -a "$LOG"
log "records: $(echo "$OUT" | grep -E '^(CANDIDATES|TOMBSTONED)' | tr '\n' ' ')"

# ---------- 剩余会话清单 ----------
log "---- 剩余会话 ----"
docker compose exec -T n-agent python3 - <<'PY' | tee -a "$LOG"
import sqlite3
con = sqlite3.connect('file:/app/locals/sessions.db?mode=ro', uri=True)
rows = list(con.execute("SELECT id, title FROM sessions ORDER BY created_at"))
for sid, title in rows:
    print('KEEP [%s] %s' % (title, sid))
print('remaining=%d' % len(rows))
PY

if (( FAIL > 0 || ARTIFACT_FAIL > 0 )); then
  log "cleanup finished with failures $(date '+%F %T') session_fail=$FAIL artifact_fail=$ARTIFACT_FAIL, log: $LOG"
  exit 1
fi
log "cleanup finished $(date '+%F %T'), log: $LOG"
