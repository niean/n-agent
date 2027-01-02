"""SQLite persistence for the Evaluation subdomain (Infrastructure Layer).

T3 of the unified evaluation closed loop: implements the Domain
``EvaluationStore`` async Protocol (``app/domain/evaluation/ports.py``) on
top of a dedicated SQLite database (default wiring target is
``locals/evaluations.db``, kept separate from sessions.db; the path is
constructor-injected and the composition root owns the default).

Schema per spec 6.3 (``.harness/specs/active/spec-261109-design-evaluation.md``):
11 core tables all prefixed ``evaluation_`` (samples / definitions /
experiments / jobs / attempts / results / feedback / deliveries /
sink_configs / producer_state / evidence_targets) plus three store-owned
auxiliary tables:

- ``evaluation_deletion_tombstones``: persistent deletion tombstones required
  by the plan as an T18 prerequisite (tombstones must survive restarts and
  be idempotent under repeated deletion events; deletion-revoked results and
  feedback are excluded from the current-view queries via this table while
  the immutable history rows are retained).
- ``evaluation_deletion_tasks``: persistent external-deletion task store
  (plan T3, consumer T18; minimal insert/list/update scope here, T18
  extends the retry semantics).
- ``evaluation_schema_migrations``: applied-migration log backing
  ``PRAGMA user_version`` (this database file is owned by this store, so it
  legitimately owns the schema version sequence).
- ``evaluation_budget_ledger``: daily budget ledger for the T6 worker
  (spec 13) -- transactional reservation at claim time plus settlement at
  job terminal, one row per UTC date. USD amounts are Decimal strings,
  tokens/calls are integers. Crash-left reservations stay reserved until a
  conservative settlement, so limits can never be under-counted.

T9 delivery-scheduling extensions (documented per plan, all covered by
tests; schema version bumped 1 -> 2 with idempotent ALTER migration):
- ``evaluation_deliveries.payload_json`` + ``retry_count`` columns: the
  delivery worker freezes the sink wire payload (canonical JSON) BEFORE the
  first send and persists it here; the worker-registered payload from
  ``commit_result_with_deliveries`` only leaves ``payload_hash`` as a
  commitment anchor. After freezing, ``payload_json``/``payload_hash`` are
  the authoritative same-ID-same-payload retry anchor across restarts.
  ``retry_count`` is the real network-retry counter (backoff exponent and
  the 24h dead-letter window); ``attempt_count`` counts status transitions
  and is never used for backoff math.
- ``claim_next_delivery`` / ``freeze_delivery_payload`` /
  ``schedule_delivery_retry``: the recoverable delivery queue (claim/lease
  CAS mirrors jobs), frozen-payload registration (idempotent, conflicts
  rejected), and retry scheduling (state-machine-validated retry_wait +
  retry counter).

T10 gauge-snapshot extensions (documented per plan, all covered by tests;
schema version bumped 2 -> 3 with idempotent CREATE INDEX IF NOT EXISTS
migration): read-only window/producer aggregate queries
(``query_window_snapshot`` / ``query_producer_snapshot``) plus three
covering indexes for the periodic gauge refresh
(``idx_results_evaluated_at`` / ``idx_jobs_updated_at`` /
``idx_tombstones_kind_id``) -- the results ledger grows unbounded, so the
refresh path must never full-scan.

T6 worker extensions (documented per plan, all covered by tests):
- ``evaluation_jobs.error_type`` column: terminal ``error`` jobs record the
  worker-level failure class (deadline_exceeded / attempt_cap_exceeded /
  the last call's error_type); per-call detail remains in attempts.
- ``heartbeat_job`` / ``cancel_job`` / ``fail_job``: lease renewal CAS,
  authoritative cancel (clears the lease token so in-flight submissions
  fail closed), and terminal error transition.
- ``append_call_attempt``: one attempt row per actual evaluator call
  (spec 6.4 retries), index taken from ``attempt_count`` inside the same
  ``BEGIN IMMEDIATE`` as the counter bump, so concurrent claimers and
  stale workers can never collide on ``UNIQUE(job_id, attempt_index)``.
  The row created by ``claim_next_job`` is the claim marker (no call
  happened yet); call rows follow it.

Task 4 query extensions (documented per plan, all covered by tests; no
schema change -- read-only layer on the existing ledger):
- ``query_results_page`` gains ``created_from``/``created_to`` (UTC ISO,
  half-open ``[from, to)``), ``definition_version`` (dual-sided via jobs /
  feedback) and ``provenance`` filters, plus a ``snapshot_at`` upper-bound
  parameter; without any new filter it keeps the legacy two-part cursor
  and return shape ``(rows, next_cursor)`` so gate/CLI/service callers are
  untouched (the legacy compat branch claims no snapshot guarantee).
- ``query_results_page_snapshot``: the snapshot-semantics entry returning
  ``(rows, next_cursor, snapshot_at)`` -- the first page takes the query
  UTC instant as an exclusive upper bound encoded into a v2 opaque cursor
  (base64url JSON: filter fingerprint + snapshot + keyset boundary), later
  pages reuse it so interleaved writes never leak into an open pagination;
  filter fingerprints (sha256-16 of canonical filter JSON) reject stale
  cursors after filter changes. Default limit 50, capped at 200.
- ``aggregate_metric_results``: server-side filtered aggregation grouped
  by (definition_id, definition_version, provenance, output_type) with
  numeric min/max/sum/count, boolean pass/count, per-status counts, UTC+8
  daily distribution and categorical observed-value counts; the human
  branch resolves currency by full feedback thread (v8 seven-tuple)
  before time/status filtering -- out-of-window revisions never resurrect
  old values and a forged cross-thread ``supersedes_result_id`` cannot
  hide another thread's latest value (tombstone rules unchanged).
- ``list_annotation_queue``: annotation-worklist rows with state
  (all/pending/annotated) and reason (low_score/disputed/anomalous)
  applied in SQL before keyset paging (created_at DESC, result_id);
  "annotated" means a dashboard-actor full-thread-latest feedback exists
  with ``created_at >= source_result.created_at`` (EXISTS subquery, spec
  4.4 row-level fact; final semantics are assembled by the Application
  layer). Each row carries the target four-tuple, definition identity,
  output_type, typed value, evaluated_at and the latest human feedback
  (revision/created_at/value).

Design decisions (documented per plan):
- Timestamps: UTC ISO-8601 strings everywhere (house convention, see
  ``sqlite_task_registry`` module docstring); converted at the store
  boundary. ISO strings of the same format order lexicographically ==
  chronologically, which the claim ordering relies on.
- IDs: ``uuid4().hex`` generated server-side where the caller does not
  supply one; idempotency is anchored on explicit keys (samples:
  UNIQUE(service, producer_event_id); jobs: idempotency_key; definitions:
  UNIQUE(definition_id, version)), and repeat calls with the same key return
  the original id deterministically.
- Journal mode: routes every connection through
  ``app.infrastructure.sqlite_support.apply_journal_mode`` (DELETE mode).
  WAL is deliberately NOT used: WAL requires mmap of the ``-shm`` index,
  which is unreliable on macOS Docker bind mounts (SIGBUS). This follows the
  same house constraint as all other SQLite adapters.
- Foreign keys: intentionally no cross-table FK constraints. The evaluation
  ledger is append-only and must survive deletion propagation (T18 purges
  evidence bodies while keeping tombstone rows); FK cascades would fight
  that lifecycle.
- Immutability is enforced at the database layer with BEFORE UPDATE triggers
  (definitions, results, attempts), so even raw SQL cannot rewrite history;
  revisions create new rows linked by ``supersedes_result_id`` /
  ``supersedes_id`` / higher ``revision``.
- State transitions never invent store-local rules: job and delivery status
  changes go through ``app.domain.evaluation.state`` transition functions,
  whose ``IllegalEvaluationTransition`` propagates to callers.
- Concurrency: every public method is an ``asyncio.to_thread`` wrapper over
  a sync ``_*_sync`` implementation with an independent ``_connect()``
  (WAL-equivalent pragmas + busy_timeout); claim and commit paths run under
  ``BEGIN IMMEDIATE`` so concurrent workers serialize and the CAS conditions
  decide the winner.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import uuid4

from app.domain.evaluation.errors import (
    EvaluationBudgetExhaustedError,
    EvaluationConflictError,
    EvaluationDeletionConflictError,
    EvaluationLeaseError,
    EvaluationNotFoundError,
    EvaluationStaleSequenceError,
    EvaluationStoreError,
)
from app.domain.evaluation.gate_contract import slot_content_digest
from app.domain.evaluation.models import (
    EvaluationValidationError,
    canonical_json_bytes,
    version_natural_key,
)
from app.domain.evaluation.state import (
    EvaluationDeliveryStatus,
    EvaluationJobStatus,
    transition_delivery_status,
    transition_job_status,
)
from app.domain.evaluation.weighted_score import (
    KNOWN_SCORE_REVISIONS,
    SCORE_REVISION_ONLINE_EVIDENCE,
    SCORE_REVISION_V1,
    SCORE_WEIGHTS,
)
from app.infrastructure.evaluation import traffic
from app.infrastructure.sqlite_support import apply_journal_mode, open_sqlite

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------
# 错误契约的权威定义在 Domain（app/domain/evaluation/errors.py，T5 起上移，
# Application 层禁止 import app.infrastructure）；本模块经上方 import 原样
# re-export，保持 T3 既有的导入路径与测试兼容。

__all__ = [
    "SQLiteEvaluationStore",
    "EvaluationStoreError",
    "EvaluationNotFoundError",
    "EvaluationConflictError",
    "EvaluationLeaseError",
    "EvaluationStaleSequenceError",
    "EvaluationBudgetExhaustedError",
]


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)

SCHEMA_VERSION: int = 16

# v16 schema 版本行名称（迁移日志）。v16 = 纯增量迁移（plan-261222 T15）：
# 新增 evaluation_execution_facts 表（执行交付事实记录：受理关联任务入账
# 时同事务落库本轮执行交付事实——有无独立执行运行、任务终态状态）与
# idx_task_links_parent_run 查询索引（受理事件按 parent_run_id 关联受理
# 运行，评分投影经 load_receipt_fact 默认端口读取）。v15 账本在
# _ensure_schema 事务内经 _upgrade_schema_v15_to_v16 幂等补建（CREATE
# IF NOT EXISTS，与新库全量 DDL 同源），保留账本历史；v14 及更早账本沿
# 各自增量分流（全量 DDL 直接含 v16 表）。
_SCHEMA_VERSION_NAME: str = "v16-execution-facts"

# v15 增量升级的起点版本：仅 user_version == 15 的账本走增量分流
# （在 _reset_ledger_schema 之前拦截）。
_V15_SCHEMA_VERSION: int = 15

# v14 增量升级的起点版本：仅 user_version == 14 的账本走增量分流
# （在 _reset_ledger_schema 之前拦截）。
_V14_SCHEMA_VERSION: int = 14

# v13 增量升级的起点版本：仅 user_version == 13 的账本走增量分流
# （在 _reset_ledger_schema 之前拦截）。
_V13_SCHEMA_VERSION: int = 13

# v12 增量升级的起点版本：仅 user_version == 12 的账本走增量分流
# （在 _reset_ledger_schema 之前拦截）；v11/v10/v9 仍走各自独立分流。
_V12_SCHEMA_VERSION: int = 12

# v11 增量升级历史（已被 v12/v13 取代为当前版本，分流保留）：仅
# user_version == 11 的账本走增量分流；v10/v9 沿各自分流。
_V11_SCHEMA_VERSION: int = 11

# v11 增量升级历史（已被 v12 取代为当前版本，分流保留）：仅
# user_version == 10 的账本走增量分流；v9 沿 v10 分流。
_V10_SCHEMA_VERSION: int = 10

# v10 增量升级历史（已被 v11 取代为当前版本，分流保留）：仅
# user_version == 9 的账本走增量分流（在 _reset_ledger_schema 之前拦截）；
# 其余 legacy 版本仍整体重置。
_V9_SCHEMA_VERSION: int = 9

# v9 迁移历史（已被 v10 取代为当前版本）：v9 = target_kind 多值化：定义专用列
# 改存规范 JSON 数组文本；旧账本（user_version < 9）不做增量迁移，而是
# 在单个写事务内整体原子重置（历史账本清空重建，evaluation_config 与
# 同库非账本数据保留；spec spec-261125-evaluator-multi-target-kind）。
# 预设版本名规则（hash 后缀 -> 顺序整数 v{n}）为纯数据迁移、无 DDL 变化，
# 不占 schema 版本：走独立迁移段 1004（_PRESET_VERSION_RENAME_VERSION）。

# T8 数据回填迁移（spec 4.3 usage 回填时序）：与 schema 版本共用
# evaluation_schema_migrations 账本，但使用独立版本号段（1001 起），
# 避免与后续 schema 版本（v9+）冲突。检查标记、回填与记录标记同事务
# 提交：回填中任一步失败整体回滚，账本无标记，下次启动重试（日志不能
# 充当持久标记）。v9 重置清除本标记以允许回填重跑。
_USAGE_BACKFILL_VERSION: int = 1001
_USAGE_BACKFILL_NAME: str = "data-backfill-definition-usage"

# 预设版本名规则迁移（hash 后缀 -> 顺序整数 v{n}）：纯数据迁移、无 DDL
# 变化，复用迁移账本独立版本段（1004）。单事务（BEGIN IMMEDIATE）内
# 完成检查标记、重命名与记录标记，失败整体回滚下次启动重试。必须在
# 预设注册之前执行：顺序版本分配只认整数后缀，若 hash 行残留，新预设
# 注册的 v{n} 会与重命名目标碰撞。重命名级联覆盖引用 definition_version
# 的四处表：evaluation_definition_usage、evaluation_jobs（含经 job 定位的
# evaluation_results.metric_version）、evaluation_feedback。不改动
# evaluation_experiments（冻结 evaluator_set_hash 为内容哈希历史身份，
# 不含版本引用）与 evaluation_deliveries（冻结 projection payload，
# projection_version 为 sink 规格版本，与定义版本无关）——历史身份与
# 已发出外部记录不可伪造。重命名后 definition_hash 按新映射重算
# （hash 覆盖 version 字段），既有 calibrations 按旧 definition_hash
# 记录保留不重写——其校准摘要按既有语义降级为"未校准或材料已变更"。
_PRESET_VERSION_RENAME_VERSION: int = 1004
_PRESET_VERSION_RENAME_NAME: str = "preset-version-integer-rename"

# feedback 线程唯一索引（完整线程七元组 + revision 八列）。v9 起不再有
# 独立迁移块：本索引随 schema 语句清单统一建立（见 _SCHEMA_STATEMENTS），
# 旧库经 v9 重置重建 feedback 表时一并恢复。
_FEEDBACK_THREAD_UNIQUE_INDEX: str = "uq_feedback_thread_revision_key"
_FEEDBACK_THREAD_NONUNIQUE_INDEX: str = "ix_feedback_thread_revision_key"
_FEEDBACK_THREAD_INDEX_DDL: str = (
    "CREATE {unique} INDEX IF NOT EXISTS {name} "
    "ON evaluation_feedback("
    "actor_ref, target_service, target_kind, target_subject_id, "
    "target_subject_revision, definition_id, definition_version, revision)"
)
_FEEDBACK_THREAD_UNIQUE_INDEX_DDL: str = _FEEDBACK_THREAD_INDEX_DDL.format(
    unique="UNIQUE", name=_FEEDBACK_THREAD_UNIQUE_INDEX
)

# v9 重置的表清单（顺序仅约定，本库 foreign_keys 关闭无强制）：主 store
# 的定义/usage、样本与身份、实验、作业/尝试、结果、反馈、投递、生产/
# 捕获、证据引用、删除记录、预算及其他评估本地历史；末三项为同库子
# 适配器表（execution/scenario store 所有）——主 store 负责清空并清除
# 其迁移标记，表与标记由子适配器自身 DDL 重开时恢复。evaluation_config
# 与同库非账本数据不在清单内，重置保留。
_RESET_LEDGER_TABLES: tuple[str, ...] = (
    "evaluation_definition_usage",
    "evaluation_definitions",
    "evaluation_attempts",
    "evaluation_jobs",
    "evaluation_experiments",
    "evaluation_results",
    "evaluation_feedback",
    "evaluation_deliveries",
    "evaluation_sink_configs",
    "evaluation_producer_state",
    "evaluation_capture_counters",
    "evaluation_evidence_targets",
    "evaluation_e2e_sessions",
    "evaluation_deletion_tombstones",
    "evaluation_deletion_tasks",
    "evaluation_budget_ledger",
    "evaluation_calibrations",
    "evaluation_export_audit",
    "evaluation_samples",
    "evaluation_sample_identities",
    "evaluation_executions",
    "evaluation_scenario_resources",
    "evaluation_scenario_source_refs",
    "evaluation_gate_slot_state",
    "evaluation_business_terminal",
    "evaluation_score_revisions",
    "evaluation_vision_dispatches",
    "evaluation_execution_facts",
)

# 重置时从共享迁移表清除的旧标记（按明确版本枚举删除，不整体清空共享
# 表）：v1..v8 为已重建表的历史 schema 版本行；1001 为 usage 回填标记
# （清除后回填可重跑）；1002/1003 为子适配器标记（重开时由其自身 DDL
# 重新登记）。其他组件的标记与未来新增标记不受影响。
_RESET_MIGRATION_VERSIONS: tuple[int, ...] = (
    1, 2, 3, 4, 5, 6, 7, 8, 1001, 1002, 1003,
)

# v9 升级前置探测 SQL：json_each 是 target_kind 成员筛选（EXISTS 查询）
# 的依赖，实际链接的 SQLite 须支持 JSON1。探测在任何可能写入的初始化
# （含 journal mode 变更与建表脚本）之前执行，失败直接拒绝打开账本。
_JSON_EACH_PROBE_SQL: str = "SELECT value FROM json_each(?) LIMIT 1"

# T8 迁移（schema v3 -> v4，幂等）：evaluation_results 重建 ——
# - provenance CHECK 扩展 ('calibration', 'self_judge')（T8 provenance
#   语义：校准 advisory 与 self_judge 结果行；语义见
#   app/application/evaluation_calibration.py 模块 docstring）；
# - 增列 explanation（Judge 解释正文，worker 提交时按 spec 13 限长
#   2000 UTF-8 字节；Langfuse 投影经 T9 comment 路径自动消费）。
# results 表 DDL 与索引/触发器由 SCHEMA_SQL 装配共用（v9 重置整表重建
# 后由同一清单重立索引与触发器）。v10 增列 detail_code：低基数细分原因
# （词表 DETAIL_CODES，state.py），纯增量迁移对 v9 旧库 ALTER TABLE ADD。
# v14 增列 score_revision：综合分评分修订继承投影（权威归属在
# evaluation_score_revisions 绑定表，plan-261222 T5），纯增量迁移对 v13
# 旧库 ALTER TABLE ADD；历史结果不改写（保持 NULL，按 v1 展示）。
_EVALUATION_RESULTS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS evaluation_results (
    result_id TEXT PRIMARY KEY,
    job_id TEXT,
    feedback_id TEXT,
    provenance TEXT NOT NULL CHECK (provenance IN
        ('automatic', 'human', 'calibration', 'self_judge')),
    metric_name TEXT NOT NULL,
    metric_version TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    skip_reason TEXT,
    detail_code TEXT,
    score_revision TEXT,
    typed_value_json TEXT,
    passed INTEGER,
    explanation TEXT,
    explanation_ref TEXT,
    evidence_hash TEXT NOT NULL DEFAULT '',
    evaluation_trace_id TEXT,
    evaluation_span_id TEXT,
    evaluated_at TEXT NOT NULL,
    supersedes_result_id TEXT,
    created_at TEXT NOT NULL,
    CHECK (
        (provenance IN ('automatic', 'calibration', 'self_judge')
            AND job_id IS NOT NULL AND feedback_id IS NULL)
        OR (provenance = 'human'
            AND job_id IS NULL AND feedback_id IS NOT NULL)
    )
);
"""

# results 表索引与 append-only 触发器：SCHEMA_SQL 与 v3->v4 表重建共用
# （重建 DROP TABLE 会连带删除索引/触发器，重建后必须逐条重立）。
_EVALUATION_RESULTS_INDEX_DDL: tuple[str, ...] = (
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_results_job_metric "
    "ON evaluation_results(job_id, metric_name) WHERE job_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_results_feedback "
    "ON evaluation_results(feedback_id) WHERE feedback_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_results_metric "
    "ON evaluation_results(metric_name)",
    "CREATE INDEX IF NOT EXISTS idx_results_evaluated_at "
    "ON evaluation_results(evaluated_at)",
    "CREATE INDEX IF NOT EXISTS idx_results_supersedes "
    "ON evaluation_results(supersedes_result_id)",
    """CREATE TRIGGER IF NOT EXISTS trg_evaluation_results_no_update
BEFORE UPDATE ON evaluation_results
BEGIN
    SELECT RAISE(ABORT, 'evaluation_results is immutable (revisions create new results)');
END""",
)

# 任务关联记录（v10，spec spec-261216-online-evaluation-evidence 决策 5/9）：
# 已选样本与本轮成功 create_task 的关联。task_id 全局唯一（按 task_id
# 幂等 upsert，重复 capture 不重复写）；status='pending' 是等待终态的
# 唯一开放态（三种 pending 区分之一），终态由轮询 reconciler 按键补查
# （禁遍历重准入）后经 close_task_link 离开 pending。constraint_summary
# 只落规则标识/计数/摘要版本，不落明文预期内容。Additive table：v9 旧库
# 经 _upgrade_schema_v9_to_v10 幂等补建，不重置历史。
_EVALUATION_TASK_LINKS_TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS evaluation_task_links ("
    "task_id TEXT PRIMARY KEY, "
    "service TEXT NOT NULL DEFAULT '', "
    "owner TEXT, "
    "selected INTEGER NOT NULL DEFAULT 1, "
    "parent_task_id TEXT, "
    "protected_goal TEXT, "
    "terminal_version TEXT, "
    "frozen_submission TEXT, "
    "revoked_at TEXT, "
    "source TEXT NOT NULL DEFAULT '', "
    "origin_session_id TEXT, "
    "parent_run_id TEXT, "
    "policy_version TEXT, "
    "constraint_summary_json TEXT, "
    "status TEXT NOT NULL DEFAULT 'pending', "
    "terminal_deadline_at TEXT, "
    "created_at TEXT NOT NULL, "
    "updated_at TEXT NOT NULL)"
)
_EVALUATION_TASK_LINKS_INDEX_DDL: str = (
    "CREATE INDEX IF NOT EXISTS idx_task_links_status "
    "ON evaluation_task_links(status, terminal_deadline_at)"
)

# 任务关联状态封闭词表（决策 9：status='pending' 是等待终态的唯一开放态，
# 终态快照提交后经 close_task_link 离开 pending；禁止消费方自造状态）
TASK_LINK_STATUSES: frozenset[str] = frozenset({"pending", "closed"})

# 门禁槽位状态表（v12，plan T5，spec 1）：按实验 + 槽位坐标
# (experiment_id, case_id, replicate, metric) 保存修订号、重跑次数、
# 授权请求 ID 与权威 current 结果引用；content_digest 为槽位语义字段
# （状态、类型化值、定义版本、来源资格、证据引用）的规范序列化摘要，
# 是落账侧幂等判等（同摘要只生效一次、异摘要冲突）的持久依据。授权重跑
# 经条件 UPDATE（WHERE revision=expected）原子递增修订号与重跑次数并
# 清空 current（新修订未落前槽位按缺失，旧修订迟到不恢复 current）。
# Additive table：v11 旧库经 _upgrade_schema_v11_to_v12 幂等补建，
# 不重置历史。
_EVALUATION_GATE_SLOT_STATE_TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS evaluation_gate_slot_state ("
    "experiment_id TEXT NOT NULL, "
    "case_id TEXT NOT NULL, "
    "replicate INTEGER NOT NULL, "
    "metric TEXT NOT NULL, "
    "revision INTEGER NOT NULL DEFAULT 0, "
    "rerun_count INTEGER NOT NULL DEFAULT 0, "
    "last_auth_request_id TEXT, "
    "current_result_ref TEXT, "
    "content_digest TEXT, "
    "updated_at TEXT NOT NULL, "
    "PRIMARY KEY (experiment_id, case_id, replicate, metric))"
)
_EVALUATION_GATE_SLOT_STATE_INDEX_DDL: str = (
    "CREATE INDEX IF NOT EXISTS idx_gate_slot_state_experiment "
    "ON evaluation_gate_slot_state(experiment_id)"
)

# 业务判负终态表（v13，plan T6，spec 1 有效值条目）：已核实业务失败按
# 实验+item 持久化为独立记录——复用任务终态 reconciler
# （evaluation_task_terminal 三态判定）的判定产物，任务终态（terminal_status）、
# 依据引用（basis_ref，终态判定产物/证据引用）与来源（source）逐项留痕。
# 判负终态是一次性权威记录：同 experiment+item 同内容幂等只生效一次、
# 异内容冲突禁止覆盖（EvaluationConflictError）；业务判负在门禁装配时
# 并入槽位计分（只替代 agent.task_success 缺值，不给其他指标补值）。
# Additive table：v12 旧库经 _upgrade_schema_v12_to_v13 幂等补建，
# 不重置历史。
_EVALUATION_BUSINESS_TERMINAL_TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS evaluation_business_terminal ("
    "experiment_id TEXT NOT NULL, "
    "item_id TEXT NOT NULL, "
    "terminal_status TEXT NOT NULL, "
    "basis_ref TEXT NOT NULL, "
    "source TEXT NOT NULL, "
    "created_at TEXT NOT NULL, "
    "updated_at TEXT NOT NULL, "
    "PRIMARY KEY (experiment_id, item_id))"
)
_EVALUATION_BUSINESS_TERMINAL_INDEX_DDL: str = (
    "CREATE INDEX IF NOT EXISTS idx_business_terminal_experiment "
    "ON evaluation_business_terminal(experiment_id)"
)

# 评分修订绑定表（v14，plan-261222 T5，spec 第 4 节）：同一运行首次采集
# 时冻结一次综合分修订，按服务+运行唯一键绑定，覆盖未产生 job 的采集；
# 所有分项、迟到结果和重试继承。并发首次采集以已提交绑定为准；显式冲突
# 拒绝（EvaluationConflictError）；evaluation_results.score_revision 仅作
# 继承投影，不在此表之外单独判版。Additive table：v13 旧库经
# _upgrade_schema_v13_to_v14 幂等补建并按既存在线采集事实登记 v1。
_EVALUATION_SCORE_REVISIONS_TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS evaluation_score_revisions ("
    "target_service TEXT NOT NULL, "
    "run_id TEXT NOT NULL, "
    "score_revision TEXT NOT NULL, "
    "created_at TEXT NOT NULL, "
    "PRIMARY KEY (target_service, run_id))"
)

# 视觉派发凭据表（v15，plan-261222 T6，spec 第 4 节）：被采纳 vision 结果
# 按 (result_id, call_id) 记录冻结必需图片标识与实际出站图片标识多重集，
# 与结果行同事务落库（逐调用绑定，重试间不可拼接）；评分读取链路按
# 服务+运行装配派发事实（images_required/required_image_ids/dispatches）
# 传入领域计分。Additive table：v14 旧库经 _upgrade_schema_v14_to_v15
# 幂等补建。
_EVALUATION_VISION_DISPATCHES_TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS evaluation_vision_dispatches ("
    "result_id TEXT NOT NULL, "
    "job_id TEXT NOT NULL, "
    "call_id TEXT NOT NULL, "
    "required_image_ids_json TEXT NOT NULL, "
    "sent_image_ids_json TEXT NOT NULL, "
    "created_at TEXT NOT NULL, "
    "PRIMARY KEY (result_id, call_id))"
)
# T12 登记：idx_vision_dispatches_job（job_id 索引）移除——评分读取链路仅按
# (result_id, call_id) 主键装配派发事实（load_vision_dispatch_facts），无任何
# 消费方按 job_id 查询该表，保留冗余索引只会拖慢写入。

# 执行交付事实记录表（v16，plan-261222 T15，spec 第 4 节）：受理关联任务
# 入账时同事务落库本轮执行交付事实——有无独立执行运行（受理时刻任务刚
# 创建，恒 0；执行交付经独立运行计分展示，不改写受理事实）与任务终态状态
# （受理时刻 pending）。按 task_id 唯一、INSERT OR IGNORE 幂等：重复入账
# 不重复写、冻结首次事实。评分投影经存储端口 load_receipt_fact 读取（对齐
# load_vision_dispatch_facts 默认端口模式）：受理事件关联已创建任务
# （evaluation_task_links.parent_run_id）且事实记录本轮无独立执行运行 →
# 纯受理正向事实 {"task_created": True, "execution_delivered": False}；
# 事实记录缺失返回 None（评分侧维持保守 insufficient，不推测）。
# Additive table：v15 旧库经 _upgrade_schema_v15_to_v16 幂等补建。
_EVALUATION_EXECUTION_FACTS_TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS evaluation_execution_facts ("
    "task_id TEXT PRIMARY KEY, "
    "service TEXT NOT NULL DEFAULT '', "
    "parent_run_id TEXT, "
    "has_execution_run INTEGER NOT NULL DEFAULT 0, "
    "terminal_status TEXT, "
    "created_at TEXT NOT NULL, "
    "updated_at TEXT NOT NULL)"
)

# 受理关联 parent_run 查询索引（v16 同批新增）：load_receipt_fact 按
# (service, parent_run_id) 定位受理轮关联的任务（join 事实表按 task_id
# 主键），索引即该读取链路的消费方。
_EVALUATION_TASK_LINKS_PARENT_RUN_INDEX_DDL: str = (
    "CREATE INDEX IF NOT EXISTS idx_task_links_parent_run "
    "ON evaluation_task_links(service, parent_run_id)"
)

# T10 窗口快照的目标 trace 身份 GLOB 模式（32 位 / 16 位小写 hex）；
# 与 EvaluationTarget 的 hex 校验同一判定，用于 unlinked 计数。
_TRACE_ID_GLOB: str = "[0-9a-f]" * 32
_SPAN_ID_GLOB: str = "[0-9a-f]" * 16

SCHEMA_SQL_HEAD = """
CREATE TABLE IF NOT EXISTS evaluation_schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evaluation_samples (
    sample_id TEXT PRIMARY KEY,
    producer_event_id TEXT NOT NULL,
    service TEXT NOT NULL,
    target_json TEXT NOT NULL DEFAULT '{}',
    snapshot_ref TEXT NOT NULL DEFAULT '',
    snapshot_hash TEXT NOT NULL DEFAULT '',
    schema_version TEXT NOT NULL DEFAULT '',
    captured_at TEXT NOT NULL,
    sample_probability REAL NOT NULL DEFAULT 1.0,
    sampling_policy_version TEXT NOT NULL DEFAULT '',
    cohort TEXT NOT NULL DEFAULT '',
    payload_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_samples_service_event
    ON evaluation_samples(service, producer_event_id);

CREATE TABLE IF NOT EXISTS evaluation_sample_identities (
    sample_id TEXT PRIMARY KEY,
    session_id TEXT,
    run_id TEXT,
    source TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evaluation_definitions (
    definition_id TEXT NOT NULL,
    version TEXT NOT NULL,
    definition_json TEXT NOT NULL,
    definition_hash TEXT NOT NULL,
    metric_name TEXT NOT NULL DEFAULT '',
    target_kind TEXT NOT NULL DEFAULT '',
    method TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (definition_id, version)
);
CREATE TRIGGER IF NOT EXISTS trg_evaluation_definitions_no_update
BEFORE UPDATE ON evaluation_definitions
BEGIN
    SELECT RAISE(ABORT, 'evaluation_definitions is immutable');
END;

CREATE TABLE IF NOT EXISTS evaluation_experiments (
    experiment_id TEXT PRIMARY KEY,
    dataset_id TEXT NOT NULL,
    dataset_version TEXT NOT NULL,
    dataset_hash TEXT NOT NULL,
    target_config_hash TEXT NOT NULL,
    baseline_id TEXT,
    evaluator_set_hash TEXT NOT NULL,
    manifest_json TEXT NOT NULL DEFAULT '',
    -- v11（plan T2）：manifest v2 规范 JSON SHA-256 摘要（存量行默认空串）
    manifest_digest TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'execute',
    status TEXT NOT NULL,
    gate_report_ref TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evaluation_jobs (
    job_id TEXT PRIMARY KEY,
    sample_id TEXT NOT NULL,
    definition_id TEXT NOT NULL,
    definition_version TEXT NOT NULL,
    experiment_id TEXT,
    replicate INTEGER NOT NULL DEFAULT 0,
    requested_by TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',
    idempotency_key TEXT,
    lease_owner TEXT,
    lease_token TEXT,
    lease_expiry TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    budget_reserved_usd TEXT,
    error_type TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_jobs_idempotency
    ON evaluation_jobs(idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_jobs_claim
    ON evaluation_jobs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_updated_at ON evaluation_jobs(updated_at);
-- T18/Mi2：删除级联查询（list_result_ids_for_samples /
-- list_deliveries_for_samples / unlink_deliveries_for_samples）与窗口
-- 快照 error 分支经 jobs.sample_id 关联样本
CREATE INDEX IF NOT EXISTS idx_jobs_sample_id
    ON evaluation_jobs(sample_id);

CREATE TABLE IF NOT EXISTS evaluation_attempts (
    attempt_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    attempt_index INTEGER NOT NULL,
    judge_request_json TEXT NOT NULL DEFAULT '{}',
    judge_model TEXT,
    usage_known INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER,
    output_tokens INTEGER,
    total_tokens INTEGER,
    cost_usd TEXT,
    pricing_version TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    error_type TEXT,
    output_ref TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (job_id, attempt_index)
);
CREATE INDEX IF NOT EXISTS idx_attempts_job ON evaluation_attempts(job_id);
CREATE TRIGGER IF NOT EXISTS trg_evaluation_attempts_no_update
BEFORE UPDATE ON evaluation_attempts
BEGIN
    SELECT RAISE(ABORT, 'evaluation_attempts is append-only');
END;

"""

# results 表与其索引/触发器由 _EVALUATION_RESULTS_TABLE_SQL /
# _EVALUATION_RESULTS_INDEX_DDL 常量装配（SCHEMA_SQL 与 v3->v4 表重建
# 共用同一 DDL，避免双处维护漂移）。

SCHEMA_SQL_TAIL = """CREATE TABLE IF NOT EXISTS evaluation_feedback (
    feedback_id TEXT PRIMARY KEY,
    actor_ref TEXT NOT NULL,
    definition_id TEXT NOT NULL,
    definition_version TEXT NOT NULL DEFAULT '',
    target_service TEXT NOT NULL DEFAULT '',
    target_kind TEXT NOT NULL DEFAULT '',
    target_subject_id TEXT NOT NULL DEFAULT '',
    target_subject_revision TEXT NOT NULL DEFAULT '',
    target_json TEXT NOT NULL DEFAULT '{}',
    value_json TEXT NOT NULL DEFAULT '{}',
    comment_ref TEXT,
    revision INTEGER NOT NULL,
    supersedes_id TEXT,
    created_at TEXT NOT NULL
);
-- feedback 线程唯一索引（uq_feedback_thread_revision_key，完整线程
-- 七元组 + revision）不在 SCHEMA_SQL 正文内定义：DDL 单列在
-- _FEEDBACK_THREAD_UNIQUE_INDEX_DDL，随 _SCHEMA_STATEMENTS 统一执行，
-- 与表重建共用同一权威来源。

CREATE TABLE IF NOT EXISTS evaluation_deliveries (
    delivery_id TEXT PRIMARY KEY,
    result_id TEXT NOT NULL,
    sink TEXT NOT NULL,
    projection_version TEXT NOT NULL,
    external_id TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT,
    last_error_type TEXT,
    payload_hash TEXT NOT NULL DEFAULT '',
    payload_json TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    lease_owner TEXT,
    lease_token TEXT,
    lease_expiry TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (result_id, sink, projection_version)
);
CREATE INDEX IF NOT EXISTS idx_deliveries_result
    ON evaluation_deliveries(result_id);
CREATE INDEX IF NOT EXISTS idx_deliveries_status
    ON evaluation_deliveries(status, next_retry_at);

CREATE TABLE IF NOT EXISTS evaluation_sink_configs (
    sink TEXT NOT NULL,
    project TEXT NOT NULL,
    definition_version TEXT NOT NULL,
    external_score_config_id TEXT NOT NULL,
    schema_hash TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (sink, project, definition_version)
);

CREATE TABLE IF NOT EXISTS evaluation_producer_state (
    producer_id TEXT NOT NULL,
    counter_epoch TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    eligible_count INTEGER NOT NULL DEFAULT 0,
    selected_count INTEGER NOT NULL DEFAULT 0,
    captured_count INTEGER NOT NULL DEFAULT 0,
    capture_error_count INTEGER NOT NULL DEFAULT 0,
    queue_full_count INTEGER NOT NULL DEFAULT 0,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (producer_id, counter_epoch)
);

CREATE TABLE IF NOT EXISTS evaluation_evidence_targets (
    sample_id TEXT NOT NULL,
    source_service TEXT NOT NULL,
    subject_kind TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    subject_revision TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (sample_id, source_service, subject_kind, subject_id, subject_revision)
);
CREATE INDEX IF NOT EXISTS idx_evidence_targets_subject
    ON evaluation_evidence_targets(
        source_service, subject_kind, subject_id, subject_revision
    );

CREATE TABLE IF NOT EXISTS evaluation_deletion_tombstones (
    tombstone_id TEXT PRIMARY KEY,
    subject_kind TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    subject_revision TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE (subject_kind, subject_id, subject_revision)
);
CREATE INDEX IF NOT EXISTS idx_tombstones_kind_id
    ON evaluation_deletion_tombstones(subject_kind, subject_id);

-- Persistent external-deletion task store (plan T3, consumer T18).
-- Minimal scope here: insert + list-by-status + status/attempt update on a
-- single mutable row (no retry/backoff history); T18 extends semantics.
CREATE TABLE IF NOT EXISTS evaluation_deletion_tasks (
    task_id TEXT PRIMARY KEY,
    sink TEXT NOT NULL,
    external_id TEXT,
    subject_kind TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    subject_revision TEXT NOT NULL DEFAULT '',
    result_id TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'deletion_pending', 'done')),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT,
    last_error_type TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (sink, subject_kind, subject_id, subject_revision, external_id)
);
CREATE INDEX IF NOT EXISTS idx_deletion_tasks_status
    ON evaluation_deletion_tasks(status, next_retry_at);

-- Daily budget ledger (plan T6 supplement, spec 13): transactional
-- reservation at claim time + settlement at job terminal. One row per UTC
-- date; USD amounts are Decimal strings (house convention), tokens/calls
-- are integers. Reserved-but-unsettled amounts survive crashes (conservative
-- over-count is safe; limits can only be enforced from this ledger, never
-- from post-hoc fee accumulation).
CREATE TABLE IF NOT EXISTS evaluation_budget_ledger (
    date_key TEXT PRIMARY KEY,
    reserved_usd TEXT NOT NULL DEFAULT '0',
    settled_usd TEXT NOT NULL DEFAULT '0',
    reserved_tokens INTEGER NOT NULL DEFAULT 0,
    settled_tokens INTEGER NOT NULL DEFAULT 0,
    reserved_calls INTEGER NOT NULL DEFAULT 0,
    settled_calls INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

-- Judge calibration reports (plan T8, spec 10): one row per calibration
-- cache key (metric + definition behavior hash + both dataset hashes).
-- status is the gate-facing verdict (passed/advisory); report_json holds
-- the full consistency + repeatability report. Recalibration of the same
-- key overwrites (latest wins); a definition/dataset hash change produces
-- a new key, so prior reports stay untouched (audit trail).
CREATE TABLE IF NOT EXISTS evaluation_calibrations (
    cache_key TEXT PRIMARY KEY,
    metric_name TEXT NOT NULL,
    definition_id TEXT NOT NULL,
    definition_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('passed', 'advisory')),
    report_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_calibrations_definition
    ON evaluation_calibrations(definition_id, definition_hash, created_at);

-- Reviewed-dataset export audit (plan T21, spec 15): one row per
-- controlled export. Records the approval source (actor + reviewed
-- result ids) so exported manifests are traceable to human review;
-- source_result_ids live only here, never in the exported manifest
-- (原始身份不外带). Additive table: old DBs gain it via SCHEMA_SQL
-- (CREATE TABLE IF NOT EXISTS), no data migration needed.
CREATE TABLE IF NOT EXISTS evaluation_export_audit (
    audit_id TEXT PRIMARY KEY,
    dataset_id TEXT NOT NULL,
    dataset_version TEXT NOT NULL,
    dataset_hash TEXT NOT NULL,
    manifest_path TEXT NOT NULL,
    approved_by TEXT NOT NULL,
    source_result_ids_json TEXT NOT NULL,
    case_count INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_export_audit_dataset
    ON evaluation_export_audit(dataset_id, dataset_version, created_at);

-- 本地 producer 捕获计数持久化（#28）：单行（id=1）保存 n-agent 本地
-- producer 的累计计数与 counter epoch，重启恢复不归零。Additive table:
-- old DBs gain it via SCHEMA_SQL (CREATE TABLE IF NOT EXISTS).
CREATE TABLE IF NOT EXISTS evaluation_capture_counters (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    counter_epoch TEXT NOT NULL,
    values_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

-- Definition usage（definition 线上启用登记）：每定义版本一行，
-- online_enabled 由 CAS（revision 乐观锁）切换，注册路径初始值由
-- Application 升级判定决定（升级到新版默认启用并同事务停用同 ID 其他
-- 启用版本，首次注册与 human 落 online_enabled=0；幂等重注册不复活
-- 停用状态）。FK 声明与 evaluation_definitions 主键
-- 对齐；本库 foreign_keys 关闭（账本语义），存在性校验由写路径
-- SELECT definitions 先查兜底。schema 版本行记 v10。
CREATE TABLE IF NOT EXISTS evaluation_definition_usage (
    definition_id TEXT NOT NULL,
    definition_version TEXT NOT NULL,
    online_enabled INTEGER NOT NULL CHECK (online_enabled IN (0,1)),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    PRIMARY KEY (definition_id, definition_version),
    FOREIGN KEY (definition_id, definition_version) REFERENCES evaluation_definitions(definition_id, version)
);
"""


# v3->v4 重建后重立的 results 索引/触发器语句（分条执行，不在迁移事务内
# 使用 executescript——后者会隐式提交、破坏迁移原子性）。
_SCHEMA_SQL_RESULTS_SECTION = (
    "\n"
    + _EVALUATION_RESULTS_TABLE_SQL
    + "\n"
    + "".join(ddl + ";\n" for ddl in _EVALUATION_RESULTS_INDEX_DDL)
)

# 任务关联表与其索引由 _EVALUATION_TASK_LINKS_TABLE_SQL /
# _EVALUATION_TASK_LINKS_INDEX_DDL 常量装配（SCHEMA_SQL 与 v9->v10 增量
# 升级共用同一 DDL，避免双处维护漂移）。

SCHEMA_SQL = (
    SCHEMA_SQL_HEAD
    + _SCHEMA_SQL_RESULTS_SECTION
    + SCHEMA_SQL_TAIL
    + "\n"
    + _EVALUATION_TASK_LINKS_TABLE_SQL
    + ";\n"
    + _EVALUATION_TASK_LINKS_INDEX_DDL
    + ";\n"
    + _EVALUATION_GATE_SLOT_STATE_TABLE_SQL
    + ";\n"
    + _EVALUATION_GATE_SLOT_STATE_INDEX_DDL
    + ";\n"
    + _EVALUATION_BUSINESS_TERMINAL_TABLE_SQL
    + ";\n"
    + _EVALUATION_BUSINESS_TERMINAL_INDEX_DDL
    + ";\n"
    + _EVALUATION_SCORE_REVISIONS_TABLE_SQL
    + ";\n"
    + _EVALUATION_VISION_DISPATCHES_TABLE_SQL
    + ";\n"
    + _EVALUATION_EXECUTION_FACTS_TABLE_SQL
    + ";\n"
    + _EVALUATION_TASK_LINKS_PARENT_RUN_INDEX_DDL
    + ";\n"
)


def _split_sql_statements(sql: str) -> tuple[str, ...]:
    """把多语句 SQL 文本拆成逐条 DDL 语句（trigger 体感知）。

    初始化与重置全部在写事务内逐条 execute DDL，禁止 executescript
    （其隐式提交会破坏重置事务原子性）。拆分基于 sqlite3.complete_statement
    （对 CREATE TRIGGER ... BEGIN ... END 有专门判定），语句允许携带前导
    注释；注释行与语句一起执行，SQLite 单语句 execute 接受前导注释。

    约束：完整语句必须按换行边界结束——同一行出现两条完整语句会被合并为
    一次 execute 并被 SQLite 以 "only one statement at a time" 拒绝
    （fail-fast 回滚）。SCHEMA_SQL 维护时每行至多一条语句。"""
    statements: list[str] = []
    buffer = ""
    for line in sql.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            text = buffer.strip()
            if text:
                statements.append(text)
            buffer = ""
    tail = buffer.strip()
    if tail:
        statements.append(tail)
    return tuple(statements)


# 当前版本全量 schema 语句清单：SCHEMA_SQL 正文 + feedback 线程唯一索引。
# 空库初始化、当前库重启的幂等补建、旧账本重置后的重建共用同一清单
# （全部 IF NOT EXISTS，幂等），全部在写事务内逐条执行。
_SCHEMA_STATEMENTS: tuple[str, ...] = _split_sql_statements(SCHEMA_SQL) + (
    traffic.E2E_SESSIONS_DDL,
    _FEEDBACK_THREAD_UNIQUE_INDEX_DDL,
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None = None) -> str:
    """UTC ISO-8601 string; the single timestamp convention of this store."""
    if dt is None:
        dt = _utcnow()
    return dt.astimezone(timezone.utc).isoformat()


def _hash_mapping(payload: Mapping[str, Any]) -> str:
    """SHA-256 over the domain canonical JSON encoding (shared anchor)."""
    return hashlib.sha256(canonical_json_bytes(dict(payload))).hexdigest()


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _json_loads(text: str | None, default: Any) -> Any:
    if text is None or text == "":
        return default
    return json.loads(text)


def _definition_target_kind_members(definition: Mapping[str, Any]) -> list[str]:
    """definition 映射的 target_kind -> 规范字符串数组（v9）。

    v9 起定义专用列与 definition_json 正文都由同一规范数组生成（读取侧
    按列与正文一致性校验）。应用层 definition_to_mapping 输出数组；兼容
    单字符串输入（包一层单元素数组，语义同 Domain 单值定义）。空数组、
    非字符串成员拒绝写入。"""
    value = definition.get("target_kind")
    if isinstance(value, str):
        members = [value]
    elif isinstance(value, (list, tuple)):
        members = list(value)
    else:
        raise ValueError(
            f"definition target_kind 必须是字符串或字符串数组: {value!r}"
        )
    if not members or not all(
        isinstance(member, str) and member for member in members
    ):
        raise ValueError(
            f"definition target_kind 必须是非空字符串数组: {value!r}"
        )
    return members


def _definition_row_payload(
    definition: Mapping[str, Any],
) -> tuple[list[str], str, str]:
    """定义行的规范写入载荷：(规范数组, 列文本, 正文 JSON)。

    列与正文 target_kind 由同一规范数组生成——正文在映射副本上把
    target_kind 归一为数组，保证读取侧列/正文一致性校验恒成立；
    definition_hash 仍按调用方原映射计算（同载荷幂等语义不变）。"""
    members = _definition_target_kind_members(definition)
    canonical_body = dict(definition)
    canonical_body["target_kind"] = list(members)
    return members, _json_dumps(members), _json_dumps(canonical_body)


def _open_json_each_probe_connection(path: Path) -> sqlite3.Connection:
    """json_each 前置探测用的裸连接（不经过 journal mode 变更）。

    独立函数便于测试模拟"SQLite 未启用 JSON1"环境。"""
    return sqlite3.connect(path)


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


# ---------------------------------------------------------------------------
# Task 4: 结果分页游标 v2（过滤指纹 + 快照上界 + keyset 边界）与
# 聚合/标注队列查询共用常量
# ---------------------------------------------------------------------------

# 单页上限（默认 50 不变，超过 200 封顶，防止单页超载）
_RESULTS_PAGE_MAX_LIMIT: int = 200

# 进入 fingerprint 的过滤参数集合（规范化过滤 dict 的 key 集；
# snapshot_at 是快照上界不是过滤条件，单独编码进 token 的 snap 字段）
_RESULTS_FILTER_KEYS: tuple[str, ...] = (
    "target_service",
    "target_kind",
    "target_subject_id",
    "target_subject_revision",
    "definition_id",
    "definition_version",
    "experiment_id",
    "evaluation_scene",
    "status",
    "provenance",
    "created_from",
    "created_to",
    "session_id",
)

# 标注队列封闭集（复用 evaluation_review 的语义词汇）
_ANNOTATION_STATES: tuple[str, ...] = ("all", "pending", "annotated")
_ANNOTATION_REASONS: tuple[str, ...] = ("low_score", "disputed", "anomalous")
_ANNOTATION_DEFAULT_THRESHOLD: float = 0.5

# "已标注"判定的可信标注 actor（spec 4.4：dashboard 标注线程）
_ANNOTATION_DASHBOARD_ACTOR: str = "dashboard"


def _feedback_thread_latest_predicate(alias: str) -> str:
    """feedback 完整线程（v8 七元组）latest 判定谓词。

    同线程存在更高 revision（或同 revision 更晚 created_at/feedback_id）
    的行时，``{alias}`` 行不是 latest；与 Task 1 dedupe_latest 口径一致。
    """
    return (
        f"NOT EXISTS (SELECT 1 FROM evaluation_feedback g "
        f"WHERE g.actor_ref = {alias}.actor_ref "
        f"AND g.target_service = {alias}.target_service "
        f"AND g.target_kind = {alias}.target_kind "
        f"AND g.target_subject_id = {alias}.target_subject_id "
        f"AND g.target_subject_revision = {alias}.target_subject_revision "
        f"AND g.definition_id = {alias}.definition_id "
        f"AND g.definition_version = {alias}.definition_version "
        f"AND (g.revision > {alias}.revision "
        f"OR (g.revision = {alias}.revision "
        f"AND (g.created_at > {alias}.created_at "
        f"OR (g.created_at = {alias}.created_at "
        f"AND g.feedback_id > {alias}.feedback_id)))))"
    )


_FEEDBACK_THREAD_LATEST_PREDICATE = _feedback_thread_latest_predicate("f")

# 标注队列行级事实：source 结果 (target 四元组, definition_id+version) 上
# 最新一条人评（任意 actor，按 created_at/feedback_id 择新；tombstone 排除）
_LATEST_FEEDBACK_JSON_SUBQUERY = (
    "SELECT json_object('feedback_id', lf.feedback_id, "
    "'actor_ref', lf.actor_ref, 'revision', lf.revision, "
    "'created_at', lf.created_at, 'value', json(lf.value_json)) "
    "FROM evaluation_feedback lf "
    "WHERE lf.target_service = c.target_service "
    "AND lf.target_kind = c.target_kind "
    "AND lf.target_subject_id = c.target_subject_id "
    "AND lf.target_subject_revision = c.target_subject_revision "
    "AND lf.definition_id = c.definition_id "
    "AND lf.definition_version = c.definition_version "
    "AND NOT EXISTS (SELECT 1 FROM evaluation_deletion_tombstones lt "
    "  WHERE lt.subject_kind = 'feedback' "
    "  AND lt.subject_id = lf.feedback_id) "
    "ORDER BY lf.created_at DESC, lf.feedback_id DESC LIMIT 1"
)


def _results_filter_fingerprint(**filters: Any) -> str:
    """规范化过滤 dict（key 排序 canonical JSON）的 sha256 前 16 hex。"""
    # 未设置新增场景筛选时，保持既有 v2 游标的指纹兼容。
    if filters.get("evaluation_scene") is None:
        filters.pop("evaluation_scene", None)
    # 未设置会话筛选时，保持既有 v2 游标的指纹兼容。
    if filters.get("session_id") is None:
        filters.pop("session_id", None)
    payload = json.dumps(
        filters, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _encode_result_cursor_v2(
    fingerprint: str, snapshot_at: str | None,
    created_at: str, result_id: str,
) -> str:
    """编码 v2 不透明游标：base64 urlsafe(JSON(v/fp/snap/cur))。"""
    payload = {
        "v": 2,
        "fp": fingerprint,
        "snap": snapshot_at,
        "cur": [created_at, result_id],
    }
    raw = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _parse_result_cursor(cursor: str) -> dict[str, Any]:
    """解析 results 游标，返回 legacy / v2 两类结构化描述。

    旧两段式 ``"{created_at}|{result_id}"`` 保留兼容（仅原结果接口且
    无新增过滤的分支接受）；其余一律按 v2 token 解析，任何结构不合均抛
    EvaluationValidationError。
    """
    if "|" in cursor:
        created_at, result_id = cursor.split("|", 1)
        return {
            "kind": "legacy",
            "created_at": created_at,
            "result_id": result_id,
        }
    try:
        raw = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
        if not isinstance(raw, dict) or raw.get("v") != 2:
            raise ValueError("unsupported cursor version")
        fingerprint = raw["fp"]
        snapshot_at = raw["snap"]
        boundary = raw["cur"]
        if not isinstance(fingerprint, str) or not fingerprint:
            raise ValueError("fingerprint missing")
        if snapshot_at is not None and not isinstance(snapshot_at, str):
            raise ValueError("snapshot_at must be a string or null")
        if (
            not isinstance(boundary, list)
            or len(boundary) != 2
            or not all(isinstance(item, str) for item in boundary)
        ):
            raise ValueError("boundary must be [created_at, result_id]")
        return {
            "kind": "v2",
            "fp": fingerprint,
            "snap": snapshot_at,
            "created_at": boundary[0],
            "result_id": boundary[1],
        }
    except Exception as exc:
        raise EvaluationValidationError(
            f"非法 results 游标: {cursor!r}"
        ) from exc


# ---------------------------------------------------------------------------
# run-scores 分页游标（ns 绑定，与 results 游标互不通用）
# ---------------------------------------------------------------------------

_RUN_SCORES_CURSOR_NS = "run"
_SESSION_SCORES_CURSOR_NS = "session"
_RUN_SCORES_FIXED_SCENE = "online"
_RUN_SCORES_FIXED_TARGET_KIND = "agent_run"
# run-scores 分页默认页大小（封顶复用 _RESULTS_PAGE_MAX_LIMIT）
_RUN_SCORES_DEFAULT_LIMIT: int = 50


def _run_scores_filter_fingerprint(filters: Mapping[str, Any]) -> str:
    """run-scores 游标指纹：绑定命名空间与全部规范化过滤（含固定
    scene/target_kind），与 results 游标互不通用。filters 须为
    _results_filters 形状的完整规范化 dict。"""
    # 仅 session_id 需按是否设置剔除：未设置会话筛选时省略该键，保持既有
    # run-scores v2 游标指纹兼容；evaluation_scene/target_kind 在此固定为
    # online/agent_run，随指纹绑定，不做剔除。
    payload_filters = {
        key: filters.get(key) for key in _RESULTS_FILTER_KEYS
        if not (key == "session_id" and filters.get(key) is None)
    }
    payload = json.dumps(
        {"ns": _RUN_SCORES_CURSOR_NS, **payload_filters},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _encode_run_scores_cursor(
    fingerprint: str, snapshot_at: str,
    created_at: str, service: str, run_id: str,
    *, namespace: str = _RUN_SCORES_CURSOR_NS,
) -> str:
    """run-scores v2 游标：base64url(JSON(v/ns/fp/snap/cur 三元组边界))。

    run-scores 游标始终绑定快照上界（snapshot_at 必为非空时区时间字符串，
    解析端强制校验），与 results 游标允许 snap 为 null 的语义不同。
    """
    payload = {
        "v": 2, "ns": namespace, "fp": fingerprint,
        "snap": snapshot_at,
        "cur": [created_at, service, run_id],
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                     separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _parse_run_scores_cursor(
    cursor: str, *, namespace: str = _RUN_SCORES_CURSOR_NS,
) -> dict[str, Any]:
    """解析 run-scores 游标；结构/命名空间/边界形状不合均抛
    EvaluationValidationError（不区分细节，统一 cursor_invalid 语义）。"""
    try:
        raw = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
        if not isinstance(raw, dict) or raw.get("v") != 2 \
                or raw.get("ns") != namespace:
            raise ValueError("unsupported cursor version or namespace")
        cur = raw.get("cur")
        if (not isinstance(cur, list) or len(cur) != 3
                or not all(isinstance(part, str) for part in cur)):
            raise ValueError("boundary must be [created_at, service, run_id]")
        snap = raw.get("snap")
        fingerprint = raw.get("fp")
        if not isinstance(fingerprint, str) or not fingerprint:
            raise ValueError("fingerprint missing")
        if not isinstance(snap, str) or not snap.strip():
            raise ValueError("snapshot_at must be a non-empty string")
        if not all(part.strip() for part in cur):
            raise ValueError("boundary fields must be non-empty")
        for timestamp in (snap, cur[0]):
            parsed_time = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if parsed_time.utcoffset() is None:
                raise ValueError("timezone required")
    except Exception as exc:
        raise EvaluationValidationError(
            f"非法 run-scores 游标: {cursor!r}"
        ) from exc
    return {"fp": fingerprint, "snap": snap, "cur": cur}


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


class SQLiteEvaluationStore:
    """SQLite implementation of the evaluation ledger (spec 6.3).

    Owns a dedicated database file (independent of sessions.db). All public
    methods are async and delegate to sync implementations via
    ``asyncio.to_thread``; each call opens an independent connection with
    DELETE journal mode, foreign_keys off (append-only ledger survives
    deletion propagation), and a 5000ms busy_timeout.
    """

    BUSY_TIMEOUT_MS = 5000
    SCHEMA_VERSION = SCHEMA_VERSION

    def __init__(
        self, db_path: str, *, read_only: bool = False,
        default_score_revision: str = SCORE_REVISION_ONLINE_EVIDENCE,
    ):
        self.path = Path(db_path)
        self.read_only = read_only
        # 新采集默认评分修订（plan T5：新增采集默认 v1.1，关闭仅影响新
        # 运行——组合根按开关以 "v1" 构造）；已绑定运行的迟到采集继承
        # 已提交绑定。未知默认值启动即拒绝。
        if default_score_revision not in KNOWN_SCORE_REVISIONS:
            raise EvaluationValidationError(
                f"未知评分修订: {default_score_revision!r}"
            )
        self._default_score_revision = default_score_revision
        # 降级索引诊断 once 标记：首次 list_current_feedback 探测后不再
        # 重复执行 sqlite_master 探测与全表 GROUP BY 计数
        self._feedback_degraded_diag_checked = False
        if read_only:
            # 只读诊断入口（CLI evaluate show/compare 等，spec 部署约束
            # "只读诊断入口不得触发重置"）：不建目录、不初始化 schema、
            # 不触发旧账本重置、不创建缺失库；以非写入判版拒绝不兼容
            # schema，无法读取时报告错误。
            self._assert_readable_existing_schema()
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()

    def _assert_readable_existing_schema(self) -> None:
        """只读打开前的非写入判版（spec Data Model 部署约束）。

        只读模式以 ``PRAGMA user_version`` 判定库版本，不做任何探测写
        或 schema 补建：库文件缺失、未来版本（user_version > 当前版本）
        与旧账本（user_version < 当前版本，含未打标库）均拒绝打开并报告
        错误——旧账本须先由写入口（服务启动/CLI 写运行时）完成升级，只读
        入口绝不代劳重置。"""
        if not self.path.exists():
            raise EvaluationStoreError(
                f"评估账本不存在（只读打开不创建库文件）: {self.path}"
            )
        try:
            conn = open_sqlite(self.path, read_only=True)
            try:
                # 与 _connect 同等 busy_timeout：并发写提交期间判版短暂
                # SQLITE_BUSY 应等待重试，而非立即误报"只读打开失败"
                conn.execute("PRAGMA busy_timeout = 5000")
                row = conn.execute("PRAGMA user_version").fetchone()
                version = int(row[0])
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise EvaluationStoreError(
                f"评估账本只读打开失败: {exc}"
            ) from exc
        if version > SCHEMA_VERSION:
            raise EvaluationStoreError(
                "评估账本 schema 版本超前：user_version="
                f"{version} 高于当前支持的 v{SCHEMA_VERSION}，"
                "只读入口拒绝打开（请使用更新版本的应用）"
            )
        if version < SCHEMA_VERSION:
            raise EvaluationStoreError(
                "评估账本 schema 落后：user_version="
                f"{version} 低于当前支持的 v{SCHEMA_VERSION}，"
                "只读入口不触发重置（请先启动服务完成账本升级再执行"
                "只读诊断）"
            )

    # ------------------------------------------------------------------
    # Connection / schema
    # ------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            # 只读连接（mode=ro URI）：缺库不创建、任何写语句被 SQLite
            # 拒绝；不动 journal mode（写路径专属的 DELETE 模式约束）
            conn = open_sqlite(self.path, read_only=True)
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {self.BUSY_TIMEOUT_MS}")
            return conn
        conn = sqlite3.connect(
            self.path, timeout=self.BUSY_TIMEOUT_MS / 1000.0
        )
        conn.row_factory = sqlite3.Row
        apply_journal_mode(conn)
        conn.execute(f"PRAGMA busy_timeout = {self.BUSY_TIMEOUT_MS}")
        return conn

    def _ensure_schema(self) -> None:
        """Schema 初始化与版本判定（v13）。

        库状态以 ``PRAGMA user_version`` + 实际旧账本表存在性区分，不以
        数据行或共享迁移表最大版本号判版（子适配器 1002/1003 等标记不
        参与 schema 版本比较）：
        - 空库（user_version=0 且无账本表）：直接初始化；
        - v12 账本（user_version == 12）：在单个写事务内纯增量升级
          （evaluation_business_terminal 表补建），保留账本历史，不整体
          重置；
        - v11 账本（user_version == 11）：在单个写事务内纯增量升级
          （evaluation_gate_slot_state 表补建），保留账本历史，不整体
          重置；
        - v10 账本（user_version == 10）：在单个写事务内纯增量升级
          （experiments.manifest_digest 列 + 槽位状态表补建），保留账本
          历史，不整体重置；
        - v9 账本（user_version == 9）：在单个写事务内纯增量升级
          （detail_code 列 + evaluation_task_links 表；全量 DDL 已含
          v11 列、v12 表与 v13 表），保留账本历史，不整体重置；
        - 其余旧账本（user_version < 9，含无版本标记但有历史表的未打标
          库）：在单个写事务内整体原子重置（历史清空重建，evaluation_config
          与同库非账本数据保留），全部成功才提交当前 schema 版本；
        - 当前库（user_version == SCHEMA_VERSION）：幂等补建缺失表/索引，
          保留数据；
        - 未来版本（user_version > SCHEMA_VERSION）：拒绝打开，内容原样。

        json_each 探测先于任何可能写入的初始化（含 journal mode 变更与
        建表脚本）；版本判定在 ``BEGIN IMMEDIATE`` 写锁后进行，并发首启
        串行化后重判（旧账本只迁移/重置一次）。迁移全程逐条 execute DDL，
        禁止 executescript（隐式提交会破坏迁移事务原子性）；异常整体
        回滚并向上报告，禁止删库文件切换版本。"""
        self._probe_json_each_support()
        upgraded_incrementally = False
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                state, old_version = self._classify_schema_state(conn)
                if state == "future":
                    raise EvaluationStoreError(
                        "评估账本 schema 版本超前：user_version="
                        f"{old_version} 高于当前支持的 v{SCHEMA_VERSION}，"
                        "拒绝打开（请使用更新版本的应用）"
                    )
                if state == "current":
                    self._apply_schema_statements(conn)
                    self._record_version_row(conn)
                elif state == "legacy" and old_version == _V15_SCHEMA_VERSION:
                    # v15 -> v16 独立增量分流（在 _reset_ledger_schema 之前
                    # 拦截）：纯增量迁移保留账本历史，不整体重置
                    self._apply_schema_statements(conn)
                    self._upgrade_schema_v15_to_v16(conn)
                    self._record_version_row(conn)
                    upgraded_incrementally = True
                elif state == "legacy" and old_version == _V14_SCHEMA_VERSION:
                    # v14 -> v15 独立增量分流（在 _reset_ledger_schema 之前
                    # 拦截）：纯增量迁移保留账本历史，不整体重置
                    self._apply_schema_statements(conn)
                    self._upgrade_schema_v14_to_v15(conn)
                    self._record_version_row(conn)
                    upgraded_incrementally = True
                elif state == "legacy" and old_version == _V13_SCHEMA_VERSION:
                    # v13 -> v14 独立增量分流（在 _reset_ledger_schema 之前
                    # 拦截）：纯增量迁移保留账本历史，不整体重置
                    self._apply_schema_statements(conn)
                    self._upgrade_schema_v13_to_v14(conn)
                    self._record_version_row(conn)
                    upgraded_incrementally = True
                elif state == "legacy" and old_version == _V12_SCHEMA_VERSION:
                    # v12 -> v13 独立增量分流（在 _reset_ledger_schema 之前
                    # 拦截）：纯增量迁移保留账本历史，不整体重置
                    self._apply_schema_statements(conn)
                    self._upgrade_schema_v12_to_v13(conn)
                    self._register_legacy_score_revisions(conn)
                    self._record_version_row(conn)
                    upgraded_incrementally = True
                elif state == "legacy" and old_version == _V11_SCHEMA_VERSION:
                    # v11 -> v12 独立增量分流（在 _reset_ledger_schema 之前
                    # 拦截）：纯增量迁移保留账本历史，不整体重置
                    self._apply_schema_statements(conn)
                    self._upgrade_schema_v11_to_v12(conn)
                    self._register_legacy_score_revisions(conn)
                    self._record_version_row(conn)
                    upgraded_incrementally = True
                elif state == "legacy" and old_version == _V10_SCHEMA_VERSION:
                    # v10 -> v11 独立增量分流（在 _reset_ledger_schema 之前
                    # 拦截）：纯增量迁移保留账本历史，不整体重置
                    self._apply_schema_statements(conn)
                    self._upgrade_schema_v10_to_v11(conn)
                    self._register_legacy_score_revisions(conn)
                    self._record_version_row(conn)
                    upgraded_incrementally = True
                elif state == "legacy" and old_version == _V9_SCHEMA_VERSION:
                    # v9 -> 当前版本独立增量分流（在 _reset_ledger_schema 之前
                    # 拦截）：纯增量迁移保留账本历史，不整体重置
                    self._apply_schema_statements(conn)
                    self._upgrade_schema_v9_to_v10(conn)
                    self._register_legacy_score_revisions(conn)
                    self._record_version_row(conn)
                    upgraded_incrementally = True
                else:
                    self._reset_ledger_schema(conn)
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        if state == "legacy" and not upgraded_incrementally:
            # 提交成功后才记录一次重置（单条，不含任何行内容）
            logger.info(
                "评估账本 schema 重置完成：旧账本（user_version=%s）历史数据 "
                "已清空并重建为 %s；evaluation_config 与同库非账本数据保留",
                old_version,
                _SCHEMA_VERSION_NAME,
            )
        elif upgraded_incrementally:
            logger.info(
                "评估账本 schema 增量升级完成：v%s -> %s（账本历史保留）",
                old_version,
                _SCHEMA_VERSION_NAME,
            )
        elif state == "empty":
            logger.debug(
                "评估账本初始化为 schema %s（空库，无历史数据）",
                _SCHEMA_VERSION_NAME,
            )

    def _probe_json_each_support(self) -> None:
        """json_each 可用性前置探测（先于任何可能写入的初始化）。

        用独立裸连接探测（不经过 _connect 的 journal mode 变更），失败
        说明实际链接的 SQLite 未启用 JSON1：保留数据并报告启动错误，
        禁止在未完成重置的账本上启用评估。"""
        conn = _open_json_each_probe_connection(self.path)
        try:
            conn.execute(_JSON_EACH_PROBE_SQL, ('["probe"]',)).fetchone()
        except sqlite3.Error as exc:
            if "json_each" in str(exc):
                raise EvaluationStoreError(
                    "评估账本 SQLite 不支持 json_each（JSON1 未启用），"
                    "无法初始化 v9 target_kind 数组列：账本保持原样未写入"
                ) from exc
            # 非功能缺失类失败（瞬时锁、库文件损坏等）不能归因为
            # JSON1 未启用，携带底层错误文本以便运维定位。
            raise EvaluationStoreError(
                f"评估账本 json_each 可用性探测失败，拒绝初始化: {exc}"
            ) from exc
        finally:
            conn.close()

    def _classify_schema_state(
        self, conn: sqlite3.Connection
    ) -> tuple[str, int]:
        """在写锁内判定库状态，返回 (state, user_version)。

        state ∈ empty / legacy / current / future：空库与"仅配置库"（有
        evaluation_config 但无账本表）都归 empty；user_version 低于当前
        版本且存在任一账本表（含未打标的 user_version=0 旧库）归 legacy；
        v10（== 10）与 v9（== 9）由 _ensure_schema 独立分流为增量升级，
        其余 legacy 整体重置。"""
        row = conn.execute("PRAGMA user_version").fetchone()
        user_version = int(row[0])
        if user_version > SCHEMA_VERSION:
            return "future", user_version
        if user_version == SCHEMA_VERSION:
            return "current", user_version
        has_ledger_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name IN ("
            + ",".join("?" * len(_RESET_LEDGER_TABLES))
            + ") LIMIT 1",
            _RESET_LEDGER_TABLES,
        ).fetchone()
        if has_ledger_table is not None:
            return "legacy", user_version
        return "empty", user_version

    @staticmethod
    def _apply_schema_statements(conn: sqlite3.Connection) -> None:
        """逐条执行全量 schema 语句（全部 IF NOT EXISTS，幂等）。"""
        for statement in _SCHEMA_STATEMENTS:
            conn.execute(statement)

    @staticmethod
    def _record_version_row(conn: sqlite3.Connection) -> None:
        applied = conn.execute(
            "SELECT version FROM evaluation_schema_migrations "
            "WHERE version = ?",
            (SCHEMA_VERSION,),
        ).fetchone()
        if applied is None:
            try:
                conn.execute(
                    "INSERT INTO evaluation_schema_migrations "
                    "(version, name, applied_at) VALUES (?, ?, ?)",
                    (SCHEMA_VERSION, _SCHEMA_VERSION_NAME, _iso()),
                )
            except sqlite3.IntegrityError:
                # Lost a concurrent-startup race: the other starter
                # recorded the same version row. Idempotent success.
                pass

    @staticmethod
    def _upgrade_schema_v9_to_v10(conn: sqlite3.Connection) -> None:
        """v9 -> v10 纯增量升级（决策 8，不重置账本历史）。

        - evaluation_results 增 detail_code TEXT 列：先 PRAGMA table_info
          探测（幂等），缺列才 ALTER TABLE ADD；存量行保持 NULL；
        - 幂等补建 evaluation_task_links（CREATE TABLE IF NOT EXISTS，
          与新库 DDL 同源）。

        任一步失败由调用方整体回滚，v9 库原样保留。"""
        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(evaluation_results)")
        }
        # columns 为空说明 results 表尚不存在：_apply_schema_statements
        # 已按当前全量 DDL 建表（自带 detail_code），无需 ALTER
        if columns and "detail_code" not in columns:
            conn.execute(
                "ALTER TABLE evaluation_results ADD COLUMN detail_code TEXT"
            )
        conn.execute(_EVALUATION_TASK_LINKS_TABLE_SQL)

    @staticmethod
    def _upgrade_schema_v11_to_v12(conn: sqlite3.Connection) -> None:
        """v11 -> v12 纯增量升级（plan T5，不重置账本历史）。

        幂等补建 evaluation_gate_slot_state 表与实验维度索引（CREATE
        IF NOT EXISTS，与新库全量 DDL 同源）；新表无存量数据，不涉及
        ALTER。任一步失败由调用方整体回滚，v11 库原样保留。"""
        conn.execute(_EVALUATION_GATE_SLOT_STATE_TABLE_SQL)
        conn.execute(_EVALUATION_GATE_SLOT_STATE_INDEX_DDL)

    @staticmethod
    def _upgrade_schema_v12_to_v13(conn: sqlite3.Connection) -> None:
        """v12 -> v13 纯增量升级（plan T6，不重置账本历史）。

        幂等补建 evaluation_business_terminal 表与实验维度索引（CREATE
        IF NOT EXISTS，与新库全量 DDL 同源）；新表无存量数据，不涉及
        ALTER。任一步失败由调用方整体回滚，v12 库原样保留。"""
        conn.execute(_EVALUATION_BUSINESS_TERMINAL_TABLE_SQL)
        conn.execute(_EVALUATION_BUSINESS_TERMINAL_INDEX_DDL)

    @staticmethod
    def _upgrade_schema_v15_to_v16(conn: sqlite3.Connection) -> None:
        """v15 -> v16 纯增量升级（plan-261222 T15，不重置账本历史）。

        幂等补建 evaluation_execution_facts 执行交付事实表与
        idx_task_links_parent_run 受理关联查询索引（CREATE IF NOT EXISTS，
        与新库全量 DDL 同源）；新表无存量数据，不涉及 ALTER。任一步失败
        由调用方整体回滚，v15 库原样保留。"""
        conn.execute(_EVALUATION_EXECUTION_FACTS_TABLE_SQL)
        conn.execute(_EVALUATION_TASK_LINKS_PARENT_RUN_INDEX_DDL)

    @staticmethod
    def _upgrade_schema_v14_to_v15(conn: sqlite3.Connection) -> None:
        """v14 -> v15 纯增量升级（plan-261222 T6，不重置账本历史）。

        幂等补建 evaluation_vision_dispatches 派发凭据表（CREATE
        IF NOT EXISTS，与新库全量 DDL 同源）；新表无存量数据，不涉及
        ALTER。任一步失败由调用方整体回滚，v14 库原样保留。"""
        conn.execute(_EVALUATION_VISION_DISPATCHES_TABLE_SQL)

    @staticmethod
    def _upgrade_schema_v13_to_v14(conn: sqlite3.Connection) -> None:
        """v13 -> v14 纯增量升级（plan-261222 T5，不重置账本历史）。

        - evaluation_results 增 score_revision TEXT 列：先 PRAGMA
          table_info 探测（幂等），缺列才 ALTER TABLE ADD；存量行保持
          NULL（历史结果不改写，读取方按 v1 展示）；
        - 幂等补建 evaluation_score_revisions 绑定表（与新库全量 DDL
          同源）；
        - 仅以既存在线采集事实登记 v1 绑定（_register_legacy_score_
          revisions 共用：v9..v13 各增量分流均须登记，历史样本才不会在
          投影期落入归属不全）。

        任一步失败由调用方整体回滚，v13 库原样保留。"""
        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(evaluation_results)")
        }
        # columns 为空说明 results 表尚不存在：_apply_schema_statements
        # 已按当前全量 DDL 建表（自带 score_revision），无需 ALTER
        if columns and "score_revision" not in columns:
            conn.execute(
                "ALTER TABLE evaluation_results ADD COLUMN score_revision TEXT"
            )
        conn.execute(_EVALUATION_SCORE_REVISIONS_TABLE_SQL)
        SQLiteEvaluationStore._register_legacy_score_revisions(conn)

    @staticmethod
    def _register_legacy_score_revisions(conn: sqlite3.Connection) -> None:
        """仅以既存在线采集事实登记 v1 评分修订绑定（v9..v13 增量升级共用）。

        迁移前的 agent_run 采集样本（target_json run_id，含身份恢复旁表
        补齐）按 (service, run_id) 插入 OR IGNORE 绑定行；历史结果不改写
        （score_revision 保持 NULL，读取方按 v1 展示）；新采集此后按写入
        路径默认绑定当前默认修订。"""
        conn.execute(
            "INSERT OR IGNORE INTO evaluation_score_revisions "
            "(target_service, run_id, score_revision, created_at) "
            "SELECT s.service, COALESCE("
            "  NULLIF(json_extract(s.target_json, '$.run_id'), ''),"
            "  si.run_id), ?, ? "
            "FROM evaluation_samples s "
            "LEFT JOIN evaluation_sample_identities si USING (sample_id) "
            "WHERE json_extract(s.target_json, '$.kind') = 'agent_run' "
            "AND COALESCE(NULLIF(json_extract(s.target_json, '$.run_id'), ''),"
            "  si.run_id) IS NOT NULL",
            (SCORE_REVISION_V1, _iso()),
        )

    @staticmethod
    def _upgrade_schema_v10_to_v11(conn: sqlite3.Connection) -> None:
        """v10 -> v11 纯增量升级（plan T2，不重置账本历史）。

        evaluation_experiments 增 manifest_digest TEXT 列：先 PRAGMA
        table_info 探测（幂等），缺列才 ALTER TABLE ADD；存量行保持
        默认空串（旧实验无 v2 摘要，读取方按 legacy 处理）。

        任一步失败由调用方整体回滚，v10 库原样保留。"""
        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(evaluation_experiments)")
        }
        # columns 为空说明 experiments 表尚不存在：_apply_schema_statements
        # 已按当前全量 DDL 建表（自带 manifest_digest），无需 ALTER
        if columns and "manifest_digest" not in columns:
            conn.execute(
                "ALTER TABLE evaluation_experiments "
                "ADD COLUMN manifest_digest TEXT NOT NULL DEFAULT ''"
            )

    @staticmethod
    def _reset_ledger_schema(conn: sqlite3.Connection) -> None:
        """按明确表清单在当前写事务内原子重置账本。

        DROP 全部重置表（连带索引/触发器）-> 按枚举清除相关旧迁移标记
        （不整体清空共享迁移表）-> 逐条重建全部表/索引/触发器 -> 登记
        schema 9 版本行。任一步失败由调用方整体回滚，旧账本原样保留；
        禁止删库文件、证据目录和外部记录。"""
        for table in _RESET_LEDGER_TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        # 空库/仅配置库还没有共享迁移表：先探测再清标记
        has_migration_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name = 'evaluation_schema_migrations'"
        ).fetchone()
        if has_migration_table is not None:
            conn.execute(
                "DELETE FROM evaluation_schema_migrations WHERE version IN ("
                + ",".join("?" * len(_RESET_MIGRATION_VERSIONS))
                + ")",
                _RESET_MIGRATION_VERSIONS,
            )
        SQLiteEvaluationStore._apply_schema_statements(conn)
        SQLiteEvaluationStore._record_version_row(conn)

    @staticmethod
    def _feedback_thread_duplicate_rows(conn: sqlite3.Connection) -> int:
        """完整线程 + revision 分组下的重复行计数（每组保留 1 行之外的多余
        行数）。诊断用受限计数，不含任何 feedback 行内容。"""
        return conn.execute(
            "SELECT COALESCE(SUM(n - 1), 0) FROM ("
            "  SELECT COUNT(*) AS n FROM evaluation_feedback "
            "  GROUP BY actor_ref, target_service, target_kind, "
            "  target_subject_id, target_subject_revision, definition_id, "
            "  definition_version, revision HAVING COUNT(*) > 1)"
        ).fetchone()[0]

    @staticmethod
    def _feedback_degraded_index_present(conn: sqlite3.Connection) -> bool:
        """降级非唯一线程索引是否存在于当前库（v8 迁移降级分支的遗留状态）。"""
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?",
            (_FEEDBACK_THREAD_NONUNIQUE_INDEX,),
        ).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # Samples + evidence_targets reverse index
    # ------------------------------------------------------------------

    async def save_sample(self, sample: Mapping[str, Any]) -> str:
        return await asyncio.to_thread(self._save_sample_sync, sample)

    def _save_sample_sync(self, sample: Mapping[str, Any]) -> str:
        service = sample.get("service")
        producer_event_id = sample.get("producer_event_id")
        if not service or not producer_event_id:
            raise ValueError("sample 需要 service 与 producer_event_id")
        payload_hash = _hash_mapping(sample)
        now = _iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # T18 删除传播门禁：迟到样本（含新 retrieval_id 携带已删文档
            # 版本）命中 tombstone 时拒绝写入，且先于幂等重放判定——已删
            # 内容不得以"同 producer_event_id 同内容"重放复活
            if self._sample_blocked_by_tombstone(conn, sample):
                conn.rollback()
                raise EvaluationDeletionConflictError(
                    "sample 命中删除 tombstone（subject 已删除，拒绝迟到"
                    f"写入）: service={service!r} "
                    f"producer_event_id={producer_event_id!r}"
                )
            row = conn.execute(
                "SELECT sample_id, payload_hash FROM evaluation_samples "
                "WHERE service = ? AND producer_event_id = ?",
                (service, producer_event_id),
            ).fetchone()
            if row is not None:
                if row["payload_hash"] == payload_hash:
                    conn.commit()
                    return row["sample_id"]
                conn.rollback()
                raise EvaluationConflictError(
                    f"producer_event_id 冲突: service={service!r} "
                    f"producer_event_id={producer_event_id!r} 内容 hash 不一致"
                )
            sample_id = sample.get("sample_id") or uuid4().hex
            conn.execute(
                "INSERT INTO evaluation_samples (sample_id, producer_event_id, "
                "service, target_json, snapshot_ref, snapshot_hash, "
                "schema_version, captured_at, sample_probability, "
                "sampling_policy_version, cohort, payload_hash, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    sample_id,
                    producer_event_id,
                    service,
                    _json_dumps(sample.get("target") or {}),
                    sample.get("snapshot_ref") or "",
                    sample.get("snapshot_hash") or "",
                    sample.get("schema_version") or "",
                    sample.get("captured_at") or now,
                    float(sample.get("sample_probability", 1.0)),
                    sample.get("sampling_policy_version") or "",
                    str(sample.get("cohort") or ""),
                    payload_hash,
                    now,
                ),
            )
            for target in sample.get("evidence_targets") or ():
                try:
                    source_service = target["source_service"]
                    subject_kind = target["subject_kind"]
                    subject_id = target["subject_id"]
                except (KeyError, TypeError) as exc:
                    raise EvaluationValidationError(
                        "evidence_targets 条目缺少必需键 "
                        "(source_service/subject_kind/subject_id): "
                        f"{target!r}"
                    ) from exc
                conn.execute(
                    "INSERT OR IGNORE INTO evaluation_evidence_targets "
                    "(sample_id, source_service, subject_kind, subject_id, "
                    "subject_revision, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        sample_id,
                        source_service,
                        subject_kind,
                        subject_id,
                        target.get("subject_revision") or "",
                        now,
                    ),
                )
            self._bind_score_revision(conn, service, sample, now)
            conn.commit()
            return sample_id

    def _bind_score_revision(
        self, conn: sqlite3.Connection, service: str,
        sample: Mapping[str, Any], now: str,
    ) -> None:
        """同一事务按服务+运行唯一键绑定评分修订（plan-261222 T5）。

        - 首次采集：绑定显式修订；未携带时绑定当前默认修订（新增采集
          默认 v1.1；关闭仅影响新运行——组合根以 default_score_revision
          构造），覆盖未产生 job 的采集；
        - 已绑定运行：以已提交绑定为准（并发首次与跨开关迟到采集继承）；
          显式修订与绑定不一致为冲突，拒绝且不改写；
        - 无 run_id 的采集（如 retrieval 目标）不绑定。
        """
        target = sample.get("target")
        run_id = (
            target.get("run_id")
            if isinstance(target, Mapping) else None
        )
        if not isinstance(run_id, str) or not run_id:
            return
        requested = sample.get("score_revision")
        if requested is not None:
            if requested not in KNOWN_SCORE_REVISIONS:
                raise EvaluationValidationError(
                    f"未知评分修订: {requested!r}"
                )
            requested = str(requested)
        row = conn.execute(
            "SELECT score_revision FROM evaluation_score_revisions "
            "WHERE target_service = ? AND run_id = ?",
            (service, run_id),
        ).fetchone()
        if row is not None:
            bound = row["score_revision"]
            if requested is not None and requested != bound:
                raise EvaluationConflictError(
                    "评分修订绑定冲突: "
                    f"service={service!r} run_id={run_id!r} "
                    f"已绑定 {bound!r}，采集显式请求 {requested!r}"
                )
            return
        conn.execute(
            "INSERT INTO evaluation_score_revisions "
            "(target_service, run_id, score_revision, created_at) "
            "VALUES (?, ?, ?, ?)",
            (
                service,
                run_id,
                requested or self._default_score_revision,
                now,
            ),
        )

    async def load_sample(self, sample_id: str) -> Mapping[str, Any]:
        return await asyncio.to_thread(self._load_sample_sync, sample_id)

    async def save_sample_identity(
        self, sample_id: str, session_id: str | None, run_id: str | None,
        source: str, evidence: Mapping[str, Any],
    ) -> str:
        """保存经证据恢复的身份旁表；不改写样本、快照或幂等 hash。"""
        for key, value in (("sample_id", sample_id), ("source", source),
                           ("session_id", session_id), ("run_id", run_id)):
            if value is None and key in ("session_id", "run_id"):
                continue
            if not isinstance(value, str) or not value.strip():
                raise EvaluationValidationError(f"{key} 必须为非空字符串")
        if session_id is None and run_id is None:
            raise EvaluationValidationError("恢复身份至少需要 session_id 或 run_id")
        if not isinstance(evidence, Mapping):
            raise EvaluationValidationError("evidence 必须为 Mapping")
        try:
            evidence_json = _json_dumps(dict(evidence))
        except (TypeError, ValueError) as exc:
            raise EvaluationValidationError("evidence 必须可序列化为 JSON") from exc
        return await asyncio.to_thread(
            self._save_sample_identity_sync, sample_id, session_id, run_id,
            source, evidence_json,
        )

    def _sample_identity_revoked(
        self, conn: sqlite3.Connection, sample_id: str,
        session_id: str | None, run_id: str | None,
    ) -> bool:
        revoked = conn.execute(
            "SELECT 1 FROM evaluation_deletion_tombstones WHERE "
            "(subject_kind='sample' AND subject_id=?) OR "
            "(subject_kind='session' AND subject_id=?) OR "
            "(subject_kind='agent_run' AND subject_id=?) LIMIT 1",
            (sample_id, session_id, run_id),
        ).fetchone()
        return revoked is not None or self._sample_id_blocked_by_tombstone(conn, sample_id)

    def _save_sample_identity_sync(
        self, sample_id: str, session_id: str | None, run_id: str | None,
        source: str, evidence_json: str,
    ) -> str:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            sample = conn.execute(
                "SELECT target_json, service FROM evaluation_samples WHERE sample_id=?",
                (sample_id,),
            ).fetchone()
            if sample is None:
                raise EvaluationNotFoundError(f"sample not found: {sample_id}")
            target = _json_loads(sample["target_json"], {})
            for key, value in (("session_id", session_id), ("run_id", run_id)):
                if value is not None and target.get(key) and target[key] != value:
                    raise EvaluationConflictError(f"恢复 {key} 与原始样本冲突: {sample_id}")
            if self._sample_identity_revoked(
                conn, sample_id, session_id or target.get("session_id"),
                run_id or target.get("run_id"),
            ):
                raise EvaluationDeletionConflictError("恢复身份命中删除 tombstone")
            existing = conn.execute(
                "SELECT session_id, run_id FROM evaluation_sample_identities WHERE sample_id=?",
                (sample_id,),
            ).fetchone()
            if existing is not None:
                if (existing["session_id"], existing["run_id"]) != (session_id, run_id):
                    raise EvaluationConflictError(f"恢复身份与已有旁表冲突: {sample_id}")
                return sample_id
            now = _iso()
            conn.execute(
                "INSERT INTO evaluation_sample_identities "
                "(sample_id, session_id, run_id, source, evidence_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (sample_id, session_id, run_id, source, evidence_json, now),
            )
            for kind, identity in (("session", session_id), ("agent_run", run_id)):
                if identity:
                    conn.execute(
                        "INSERT OR IGNORE INTO evaluation_evidence_targets "
                        "(sample_id, source_service, subject_kind, subject_id, subject_revision, created_at) "
                        "VALUES (?, ?, ?, ?, '', ?)",
                        (sample_id, sample["service"], kind, identity, now),
                    )
            return sample_id

    def _load_sample_sync(self, sample_id: str) -> Mapping[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM evaluation_samples WHERE sample_id = ?",
                (sample_id,),
            ).fetchone()
            identity = conn.execute(
                "SELECT session_id, run_id FROM evaluation_sample_identities WHERE sample_id=?",
                (sample_id,),
            ).fetchone()
            original_target = _json_loads(row["target_json"], {}) if row is not None else {}
            if identity is not None and self._sample_identity_revoked(
                conn, sample_id,
                original_target.get("session_id") or identity["session_id"],
                original_target.get("run_id") or identity["run_id"],
            ):
                identity = None
        if row is None:
            raise EvaluationNotFoundError(f"sample not found: {sample_id}")
        sample = _row_to_dict(row)
        sample["target"] = _json_loads(sample.pop("target_json"), {})
        if identity is not None:
            for key in ("session_id", "run_id"):
                if not sample["target"].get(key) and identity[key]:
                    sample["target"][key] = identity[key]
        sample.pop("payload_hash", None)
        return sample

    async def list_sample_ids_by_subject(
        self,
        source_service: str,
        subject_kind: str,
        subject_id: str,
        subject_revision: str | None = None,
    ) -> list[str]:
        return await asyncio.to_thread(
            self._list_sample_ids_by_subject_sync,
            source_service,
            subject_kind,
            subject_id,
            subject_revision,
        )

    def _list_sample_ids_by_subject_sync(
        self,
        source_service: str,
        subject_kind: str,
        subject_id: str,
        subject_revision: str | None,
    ) -> list[str]:
        sql = (
            "SELECT sample_id FROM evaluation_evidence_targets "
            "WHERE source_service = ? AND subject_kind = ? AND subject_id = ?"
        )
        params: list[Any] = [source_service, subject_kind, subject_id]
        if subject_revision is not None:
            sql += " AND subject_revision = ?"
            params.append(subject_revision)
        sql += " ORDER BY created_at, sample_id"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [r["sample_id"] for r in rows]

    # ------------------------------------------------------------------
    # Definitions (immutable)
    # ------------------------------------------------------------------

    async def save_definition(self, definition: Mapping[str, Any]) -> str:
        return await asyncio.to_thread(self._save_definition_sync, definition)

    def _save_definition_sync(self, definition: Mapping[str, Any]) -> str:
        definition_id = definition.get("definition_id")
        version = definition.get("version")
        if not definition_id or not version:
            raise ValueError("definition 需要 definition_id 与 version")
        definition_hash = _hash_mapping(definition)
        _, target_kind_column, definition_json = _definition_row_payload(
            definition
        )
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT definition_hash FROM evaluation_definitions "
                "WHERE definition_id = ? AND version = ?",
                (definition_id, version),
            ).fetchone()
            if row is not None:
                if row["definition_hash"] == definition_hash:
                    conn.commit()
                    return definition_id
                conn.rollback()
                raise EvaluationConflictError(
                    f"definition 版本冲突: {definition_id}@{version} "
                    "同版本内容不一致（定义不可变，需新版本）"
                )
            conn.execute(
                "INSERT INTO evaluation_definitions (definition_id, version, "
                "definition_json, definition_hash, metric_name, target_kind, "
                "method, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    definition_id,
                    version,
                    definition_json,
                    definition_hash,
                    definition.get("metric_name") or "",
                    target_kind_column,
                    definition.get("method") or "",
                    _iso(),
                ),
            )
            conn.commit()
            return definition_id

    async def get_definition(
        self, definition_id: str, version: str
    ) -> Mapping[str, Any]:
        return await asyncio.to_thread(
            self._get_definition_sync, definition_id, version
        )

    async def list_definitions(
        self, target_kind: str | None = None
    ) -> list[Mapping[str, Any]]:
        """按目标种类成员列出已注册定义（v9 数组列，成员精确匹配）。

        返回 definition_id/version/metric_name/target_kind（数组）/
        method 最小投影（调用方按 DefinitionKey 引用定义本体，无需
        definition_json 全文）；``target_kind`` 为 None 时返回全部定义。
        损坏行（非法 JSON / 合法标量 / 非法数组 / 列与正文不一致）统一
        转 EvaluationStoreError，筛选排除该行时同样报错，避免把损坏行
        伪装成无匹配结果。"""
        return await asyncio.to_thread(self._list_definitions_sync, target_kind)

    # target_kind 成员筛选（v9）：关联当前定义行 d 的 JSON 数组列做
    # 精确成员匹配；json_each 可用性由初始化探测保证
    _TARGET_KIND_MEMBER_FILTER_SQL = (
        "EXISTS (SELECT 1 FROM json_each(d.target_kind) WHERE value = ?)"
    )

    @staticmethod
    def _decode_target_kind_column(column_text: Any, ref: str) -> list[str]:
        """target_kind 列文本 -> 字符串数组；损坏（非法 JSON、合法标量、
        非法数组）转 EvaluationStoreError。日志只含定义身份，不含正文。"""
        try:
            value = json.loads(column_text)
        except (TypeError, ValueError) as exc:
            raise EvaluationStoreError(
                f"definition target_kind 列损坏（非法 JSON）: {ref}"
            ) from exc
        if (
            not isinstance(value, list)
            or not value
            or not all(isinstance(member, str) for member in value)
        ):
            raise EvaluationStoreError(
                f"definition target_kind 列损坏（须为非空字符串数组）: {ref}"
            )
        return value

    @staticmethod
    def _validated_definition_body(
        definition_json_text: Any, ref: str
    ) -> dict[str, Any]:
        """definition_json 正文校验：必须是 JSON 对象且 target_kind 为
        非空字符串数组；损坏转 EvaluationStoreError（不含正文内容）。"""
        try:
            body = json.loads(definition_json_text)
        except (TypeError, ValueError) as exc:
            raise EvaluationStoreError(
                f"definition 正文损坏（非法 JSON）: {ref}"
            ) from exc
        if not isinstance(body, dict):
            raise EvaluationStoreError(
                f"definition 正文损坏（非 JSON 对象）: {ref}"
            )
        kinds = body.get("target_kind")
        if (
            not isinstance(kinds, list)
            or not kinds
            or not all(isinstance(member, str) for member in kinds)
        ):
            raise EvaluationStoreError(
                f"definition 正文 target_kind 损坏（须为非空字符串数组）: {ref}"
            )
        return body

    def _validate_all_definition_rows(
        self, conn: sqlite3.Connection
    ) -> None:
        """同一读快照内全量校验定义行的列/正文一致性（列表入口共用）。

        全表扫描校验保证损坏行即使被筛选条件排除也会报存储错误；异常
        消息只含 definition_id@version，不含定义内容。"""
        rows = conn.execute(
            "SELECT definition_id, version, definition_json, target_kind "
            "FROM evaluation_definitions"
        ).fetchall()
        for row in rows:
            ref = f"{row['definition_id']}@{row['version']}"
            body = self._validated_definition_body(row["definition_json"], ref)
            column = self._decode_target_kind_column(row["target_kind"], ref)
            if column != body["target_kind"]:
                raise EvaluationStoreError(
                    f"definition target_kind 列与正文不一致: {ref}"
                )

    def _list_definitions_sync(
        self, target_kind: str | None
    ) -> list[Mapping[str, Any]]:
        with self._connect() as conn:
            # 单一读快照：先全量校验损坏，再按成员筛选取行
            conn.execute("BEGIN")
            try:
                self._validate_all_definition_rows(conn)
                if target_kind is None:
                    rows = conn.execute(
                        "SELECT definition_id, version, metric_name, "
                        "target_kind, method FROM evaluation_definitions d "
                        "ORDER BY d.definition_id, d.version"
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT definition_id, version, metric_name, "
                        "target_kind, method FROM evaluation_definitions d "
                        "WHERE "
                        + self._TARGET_KIND_MEMBER_FILTER_SQL
                        + " ORDER BY d.definition_id, d.version",
                        (target_kind,),
                    ).fetchall()
            finally:
                conn.rollback()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["target_kind"] = self._decode_target_kind_column(
                item["target_kind"],
                f"{item['definition_id']}@{item['version']}",
            )
            out.append(item)
        return out

    def _get_definition_sync(
        self, definition_id: str, version: str
    ) -> Mapping[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM evaluation_definitions "
                "WHERE definition_id = ? AND version = ?",
                (definition_id, version),
            ).fetchone()
        if row is None:
            raise EvaluationNotFoundError(
                f"definition not found: {definition_id}@{version}"
            )
        ref = f"{definition_id}@{version}"
        body = self._validated_definition_body(row["definition_json"], ref)
        target_kinds = self._decode_target_kind_column(row["target_kind"], ref)
        if target_kinds != body["target_kind"]:
            raise EvaluationStoreError(
                f"definition target_kind 列与正文不一致: {ref}"
            )
        definition = _row_to_dict(row)
        definition["definition"] = body
        definition["target_kind"] = target_kinds
        return definition

    # ------------------------------------------------------------------
    # Definition usage（online on/off 登记）
    # ------------------------------------------------------------------

    async def get_definition_usage(
        self, definition_id: str, definition_version: str
    ) -> Mapping[str, Any] | None:
        return await asyncio.to_thread(
            self._get_definition_usage_sync, definition_id, definition_version
        )

    def _get_definition_usage_sync(
        self, definition_id: str, definition_version: str
    ) -> Mapping[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT definition_id, definition_version, online_enabled, "
                "revision, updated_at, updated_by "
                "FROM evaluation_definition_usage "
                "WHERE definition_id = ? AND definition_version = ?",
                (definition_id, definition_version),
            ).fetchone()
        if row is None:
            return None
        usage = _row_to_dict(row)
        usage["online_enabled"] = bool(usage["online_enabled"])
        return usage

    async def upsert_definition_usage(
        self,
        definition_id: str,
        definition_version: str,
        *,
        online_enabled: bool,
        expected_revision: int,
        updated_by: str,
    ) -> Mapping[str, Any]:
        """CAS 切换定义的 online_enabled（无行时 expected_revision=0 创建
        revision=1；revision 乐观锁防并发互踩）。启用时同事务停用同 ID 的其他版本。"""
        return await asyncio.to_thread(
            self._upsert_definition_usage_sync,
            definition_id,
            definition_version,
            online_enabled,
            expected_revision,
            updated_by,
        )

    def _upsert_definition_usage_sync(
        self,
        definition_id: str,
        definition_version: str,
        online_enabled: bool,
        expected_revision: int,
        updated_by: str,
    ) -> dict[str, Any]:
        now = _iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            definition = conn.execute(
                "SELECT 1 FROM evaluation_definitions "
                "WHERE definition_id = ? AND version = ?",
                (definition_id, definition_version),
            ).fetchone()
            if definition is None:
                conn.rollback()
                raise EvaluationNotFoundError(
                    f"definition not found: {definition_id}@{definition_version}"
                )
            row = conn.execute(
                "SELECT revision FROM evaluation_definition_usage "
                "WHERE definition_id = ? AND definition_version = ?",
                (definition_id, definition_version),
            ).fetchone()
            current_revision = row["revision"] if row is not None else 0
            if current_revision != expected_revision:
                conn.rollback()
                raise EvaluationConflictError(
                    f"usage revision mismatch: {definition_id}@"
                    f"{definition_version} expected {expected_revision}, "
                    f"got {current_revision}"
                )
            next_revision = current_revision + 1
            if row is None:
                conn.execute(
                    "INSERT INTO evaluation_definition_usage (definition_id, "
                    "definition_version, online_enabled, revision, "
                    "updated_at, updated_by) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        definition_id,
                        definition_version,
                        1 if online_enabled else 0,
                        next_revision,
                        now,
                        updated_by,
                    ),
                )
            else:
                updated = conn.execute(
                    "UPDATE evaluation_definition_usage SET "
                    "online_enabled = ?, revision = ?, updated_at = ?, "
                    "updated_by = ? WHERE definition_id = ? "
                    "AND definition_version = ? AND revision = ?",
                    (
                        1 if online_enabled else 0,
                        next_revision,
                        now,
                        updated_by,
                        definition_id,
                        definition_version,
                        current_revision,
                    ),
                )
                if updated.rowcount != 1:  # pragma: no cover - BEGIN IMMEDIATE 下不可达
                    conn.rollback()
                    raise EvaluationConflictError(
                        f"usage CAS 更新失败: {definition_id}@"
                        f"{definition_version}"
                    )
            if online_enabled:
                self._disable_other_online_versions(
                    conn, definition_id, definition_version, now, updated_by
                )
            conn.commit()
        return {
            "definition_id": definition_id,
            "definition_version": definition_version,
            "online_enabled": online_enabled,
            "revision": next_revision,
            "updated_at": now,
            "updated_by": updated_by,
        }

    @staticmethod
    def _disable_other_online_versions(
        conn: sqlite3.Connection,
        definition_id: str,
        active_version: str,
        now: str,
        updated_by: str,
    ) -> None:
        conn.execute(
            "UPDATE evaluation_definition_usage SET online_enabled = 0, "
            "revision = revision + 1, updated_at = ?, updated_by = ? "
            "WHERE definition_id = ? AND definition_version != ? "
            "AND online_enabled = 1",
            (now, updated_by, definition_id, active_version),
        )

    def _sync_latest_definition_usage(
        self, conn: sqlite3.Connection, now: str, updated_by: str
    ) -> int:
        """收敛所有非 human 定义的使用状态：每个 definition_id 只启用自然序
        最新版本，旧版本保持注册但不参与线上评估。每次启动与注册均可执行，
        不复用一次性迁移标记，避免升级库停留在旧评估器版本。返回新增或变更
        的 usage 行数。"""
        definitions = conn.execute(
            "SELECT definition_id, version, method FROM evaluation_definitions"
        ).fetchall()
        versions_by_id: dict[str, list[str]] = {}
        for definition_id, version, method in definitions:
            if method == "human":
                continue
            versions_by_id.setdefault(definition_id, []).append(version)
        if not versions_by_id:
            return 0
        usage_rows = {
            (row["definition_id"], row["definition_version"]): row
            for row in conn.execute(
                "SELECT definition_id, definition_version, online_enabled, "
                "revision FROM evaluation_definition_usage"
            ).fetchall()
        }
        changed = 0
        for definition_id, versions in sorted(versions_by_id.items()):
            latest = max(versions, key=version_natural_key)
            for version in versions:
                desired = version == latest
                row = usage_rows.get((definition_id, version))
                if row is None:
                    conn.execute(
                        "INSERT INTO evaluation_definition_usage ("
                        "definition_id, definition_version, online_enabled, "
                        "revision, updated_at, updated_by) "
                        "VALUES (?, ?, ?, 1, ?, ?)",
                        (
                            definition_id,
                            version,
                            1 if desired else 0,
                            now,
                            updated_by,
                        ),
                    )
                    changed += 1
                elif bool(row["online_enabled"]) != desired:
                    conn.execute(
                        "UPDATE evaluation_definition_usage SET "
                        "online_enabled = ?, revision = revision + 1, "
                        "updated_at = ?, updated_by = ? "
                        "WHERE definition_id = ? AND definition_version = ?",
                        (
                            1 if desired else 0,
                            now,
                            updated_by,
                            definition_id,
                            version,
                        ),
                    )
                    changed += 1
        return changed

    async def save_definition_with_usage(
        self, definition: Mapping[str, Any], usage: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        """单事务写 definition + usage（注册路径；online_enabled 由
        Application 按自然序最新版本判定，True 时同事务停用同 ID 的其他
        启用版本）。

        幂等语义与 save_definition 一致：同键同版本同内容返回既有定义行；
        最新版本显式注册时确保在线启用并停用同 ID 旧版本，重复注册收敛到
        最新版；同键同版本异内容抛 EvaluationConflictError。"""
        return await asyncio.to_thread(
            self._save_definition_with_usage_sync, definition, usage
        )

    def _save_definition_with_usage_sync(
        self, definition: Mapping[str, Any], usage: Mapping[str, Any]
    ) -> dict[str, Any]:
        definition_id = definition.get("definition_id")
        version = definition.get("version")
        if not definition_id or not version:
            raise ValueError("definition 需要 definition_id 与 version")
        definition_hash = _hash_mapping(definition)
        _, target_kind_column, definition_json = _definition_row_payload(
            definition
        )
        updated_by = str(usage.get("updated_by") or "")
        # 注册路径的 online_enabled 由 Application 判定（仅最新版为 True）；
        # True 时同事务停用同 ID 的其他启用版本，保持"同 ID 至多一个启用
        # 版本"不变量。
        online_enabled = bool(usage.get("online_enabled") or False)
        now = _iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT definition_hash FROM evaluation_definitions "
                "WHERE definition_id = ? AND version = ?",
                (definition_id, version),
            ).fetchone()
            if row is not None:
                if row["definition_hash"] != definition_hash:
                    conn.rollback()
                    raise EvaluationConflictError(
                        f"definition 版本冲突: {definition_id}@{version} "
                        "同版本内容不一致（定义不可变，需新版本）"
                    )
                # 幂等命中：默认不动 usage；最新版本显式注册时确保在线启用
                # 并停用同 ID 其他版本（老库升级/重放也收敛到最新版）。
                if online_enabled:
                    usage_row = conn.execute(
                        "SELECT revision, online_enabled "
                        "FROM evaluation_definition_usage "
                        "WHERE definition_id = ? AND definition_version = ?",
                        (definition_id, version),
                    ).fetchone()
                    if usage_row is None:
                        conn.execute(
                            "INSERT INTO evaluation_definition_usage ("
                            "definition_id, definition_version, "
                            "online_enabled, revision, updated_at, "
                            "updated_by) VALUES (?, ?, 1, 1, ?, ?)",
                            (definition_id, version, now, updated_by),
                        )
                    elif not usage_row["online_enabled"]:
                        conn.execute(
                            "UPDATE evaluation_definition_usage SET "
                            "online_enabled = 1, revision = revision + 1, "
                            "updated_at = ?, updated_by = ? "
                            "WHERE definition_id = ? AND definition_version = ?",
                            (now, updated_by, definition_id, version),
                        )
                    self._disable_other_online_versions(
                        conn, definition_id, version, now, updated_by
                    )
                conn.commit()
            else:
                conn.execute(
                    "INSERT INTO evaluation_definitions (definition_id, "
                    "version, definition_json, definition_hash, "
                    "metric_name, target_kind, method, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        definition_id,
                        version,
                        definition_json,
                        definition_hash,
                        definition.get("metric_name") or "",
                        target_kind_column,
                        definition.get("method") or "",
                        now,
                    ),
                )
                conn.execute(
                    "INSERT INTO evaluation_definition_usage (definition_id, "
                    "definition_version, online_enabled, revision, "
                    "updated_at, updated_by) VALUES (?, ?, ?, 1, ?, ?)",
                    (
                        definition_id,
                        version,
                        1 if online_enabled else 0,
                        now,
                        updated_by,
                    ),
                )
                if online_enabled:
                    self._disable_other_online_versions(
                        conn, definition_id, version, now, updated_by
                    )
                conn.commit()
        return self._get_definition_sync(definition_id, version)

    async def backfill_definition_usage(self, *, updated_by: str) -> int:
        """收敛所有 method != 'human' 定义的在线状态：每个 definition_id
        只启用自然序最新版本，补齐缺失 usage 行并校正旧版本；幂等，返回
        新增或变更的 usage 行数。

        生产启动路径使用 backfill_definition_usage_once；本方法保留用于
        显式回填/单测契约（Protocol 契约见 evaluation_service
        EvaluationLedgerStore.backfill_definition_usage）。"""
        return await asyncio.to_thread(
            self._backfill_definition_usage_sync, updated_by
        )

    def _backfill_definition_usage_sync(self, updated_by: str) -> int:
        now = _iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            changed = self._sync_latest_definition_usage(conn, now, updated_by)
            conn.commit()
        return changed

    async def backfill_definition_usage_once(self, *, updated_by: str) -> int:
        """启动期 usage 同步（保留历史方法名以兼容调用方）。

        每次启动都无条件收敛：每个非 human 定义只启用自然序最新版本，
        忽略一次性迁移标记与历史停用/启用状态。旧版本保留注册供冻结实验
        与历史结果重放，不再默认参与线上评估。事务失败整体回滚；账本
        标记仍写入（仅供历史迁移账本兼容），不再用作跳过条件。
        返回本次新增或变更的 usage 行数。"""
        return await asyncio.to_thread(
            self._backfill_definition_usage_once_sync, updated_by
        )

    def _backfill_definition_usage_once_sync(self, updated_by: str) -> int:
        now = _iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                changed = self._sync_latest_definition_usage(
                    conn, now, updated_by
                )
                applied = conn.execute(
                    "SELECT 1 FROM evaluation_schema_migrations "
                    "WHERE version = ?",
                    (_USAGE_BACKFILL_VERSION,),
                ).fetchone()
                if applied is None:
                    conn.execute(
                        "INSERT INTO evaluation_schema_migrations "
                        "(version, name, applied_at) VALUES (?, ?, ?)",
                        (_USAGE_BACKFILL_VERSION, _USAGE_BACKFILL_NAME, now),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return changed

    async def rename_hash_preset_versions_once(self) -> int:
        """一次性预设版本名迁移（hash 后缀 -> 顺序整数 v{n}；段 1004 幂等）。

        单事务（BEGIN IMMEDIATE）内完成检查标记、重命名与记录标记：
        - 账本已有迁移标记时直接跳过（重启不重复迁移）；
        - 版本名匹配 ``v{整数}-{16位hex}`` 的定义行就地重命名为
          ``v{整数}``（同 id 既有最大整数后缀 + 1，无整数前驱时从 v2
          起；同 id 多个 hash 行按遍历顺序依次分配，已分配新名计入
          既有集合防碰撞）；
        - 级联更新引用旧版本名的 evaluation_definition_usage /
          evaluation_jobs / evaluation_feedback.definition_version 与
          经 job 定位的 evaluation_results.metric_version；
        - definition_json 正文的 version 字段与 definition_hash 按新
          映射重算（hash 覆盖 version 字段）；experiments / deliveries
          不含定义版本引用，不改动（历史身份不可伪造）；
        - 定义与结果表的不可变触发器（trg_*_no_update）在事务内临时
          摘除并按原 DDL 恢复；calibrations 按旧 definition_hash 键
          保留，校准摘要按既有语义降级。
        任一步失败整体回滚，账本无标记，下次启动重试。调用方必须在
        register_preset_definitions 之前调用：顺序版本分配只认整数
        后缀，hash 行残留会使新注册版本与重命名目标碰撞。返回本次
        重命名定义行数（标记已存在时为 0）。"""
        return await asyncio.to_thread(self._rename_hash_preset_versions_once_sync)

    def _rename_hash_preset_versions_once_sync(self) -> int:
        now = _iso()
        renamed = 0
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                applied = conn.execute(
                    "SELECT 1 FROM evaluation_schema_migrations "
                    "WHERE version = ?",
                    (_PRESET_VERSION_RENAME_VERSION,),
                ).fetchone()
                if applied is not None:
                    conn.commit()
                    return 0
                # 定义与结果表带不可变触发器（trg_*_no_update 禁止
                # UPDATE）：本迁移是受控的一次性版本名重命名，事务内
                # 临时摘除两个触发器、更新后按原 DDL 原样恢复——DDL
                # 变更与数据同事务提交，失败回滚一并还原
                immutable_trigger_ddl: dict[str, str] = {
                    row[0]: row[1]
                    for row in conn.execute(
                        "SELECT name, sql FROM sqlite_master "
                        "WHERE type = 'trigger' AND name IN "
                        "('trg_evaluation_definitions_no_update', "
                        "'trg_evaluation_results_no_update')"
                    ).fetchall()
                    if row[1]
                }
                for trigger_name in immutable_trigger_ddl:
                    conn.execute(f"DROP TRIGGER {trigger_name}")
                rows = conn.execute(
                    "SELECT definition_id, version, definition_json "
                    "FROM evaluation_definitions"
                ).fetchall()
                versions_by_id: dict[str, list[str]] = {}
                for row in rows:
                    versions_by_id.setdefault(
                        row["definition_id"], []
                    ).append(row["version"])
                renames: list[tuple[str, str, str, dict[str, Any]]] = []
                for row in rows:
                    old_version = row["version"]
                    # hash 后缀版本名（v{n}-{16位hex}）；整数版本名与其他
                    # 自定义版本名一律不动
                    if re.fullmatch(r"v\d+-[0-9a-f]{16}", old_version) is None:
                        continue
                    definition_id = row["definition_id"]
                    body = dict(json.loads(row["definition_json"]))
                    body.pop("version", None)
                    # 新版本名 = 同 id 既有最大整数后缀 + 1（不含本行旧
                    # 名；本次已分配的新名计入集合，防同 id 多 hash 行
                    # 依次重命名时碰撞）
                    max_suffix = 1
                    for existing in versions_by_id[definition_id]:
                        if existing == old_version:
                            continue
                        matched = re.fullmatch(r"v(\d+)", existing)
                        if matched is not None:
                            max_suffix = max(
                                max_suffix, int(matched.group(1))
                            )
                    new_version = f"v{max_suffix + 1}"
                    versions_by_id[definition_id].append(new_version)
                    body["version"] = new_version
                    renames.append(
                        (definition_id, old_version, new_version, body)
                    )
                for (
                    definition_id,
                    old_version,
                    new_version,
                    body,
                ) in renames:
                    (
                        _members,
                        kind_text,
                        body_json,
                    ) = _definition_row_payload(body)
                    new_hash = _hash_mapping(body)
                    # 级联顺序：先改引用方（按旧版本名定位），最后改定义
                    # 行；全程同一事务，中间态对外不可见
                    conn.execute(
                        "UPDATE evaluation_results SET metric_version = ? "
                        "WHERE metric_version = ? AND job_id IN ("
                        "SELECT job_id FROM evaluation_jobs "
                        "WHERE definition_id = ? AND definition_version = ?)",
                        (new_version, old_version, definition_id, old_version),
                    )
                    for table in ("evaluation_jobs", "evaluation_feedback"):
                        conn.execute(
                            f"UPDATE {table} SET definition_version = ? "
                            "WHERE definition_id = ? AND definition_version "
                            "= ?",
                            (new_version, definition_id, old_version),
                        )
                    conn.execute(
                        "UPDATE evaluation_definition_usage SET "
                        "definition_version = ? WHERE definition_id = ? "
                        "AND definition_version = ?",
                        (new_version, definition_id, old_version),
                    )
                    conn.execute(
                        "UPDATE evaluation_definitions SET version = ?, "
                        "target_kind = ?, definition_json = ?, "
                        "definition_hash = ? "
                        "WHERE definition_id = ? AND version = ?",
                        (
                            new_version,
                            kind_text,
                            body_json,
                            new_hash,
                            definition_id,
                            old_version,
                        ),
                    )
                    renamed += 1
                for trigger_name, trigger_sql in immutable_trigger_ddl.items():
                    conn.execute(trigger_sql)
                conn.execute(
                    "INSERT INTO evaluation_schema_migrations "
                    "(version, name, applied_at) VALUES (?, ?, ?)",
                    # 复用同一 now：账本 applied_at 与本次重命名时间一致
                    # （同一事务同一时间戳）
                    (
                        _PRESET_VERSION_RENAME_VERSION,
                        _PRESET_VERSION_RENAME_NAME,
                        now,
                    ),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return renamed

    async def list_definitions_with_usage(
        self, *, target_kind: str | None = None
    ) -> list[Mapping[str, Any]]:
        """列出定义（最小投影）并附加 usage 状态（v9 数组列成员筛选）。

        契约：每行为定义投影 + 嵌套 ``usage`` 键——定义无 usage 行时
        ``usage`` 为 None；有行时为
        ``{online_enabled, revision, updated_at, updated_by}``
        （online_enabled 为 bool）。``target_kind`` 投影为解码后的数组，
        筛选按成员精确匹配；损坏行统一转 EvaluationStoreError（筛选
        排除该行时同样报错）。"""
        return await asyncio.to_thread(
            self._list_definitions_with_usage_sync, target_kind
        )

    def _list_definitions_with_usage_sync(
        self, target_kind: str | None
    ) -> list[Mapping[str, Any]]:
        sql = (
            "SELECT d.definition_id, d.version, d.metric_name, "
            "d.target_kind, d.method, "
            "u.online_enabled, u.revision, u.updated_at, u.updated_by "
            "FROM evaluation_definitions d "
            "LEFT JOIN evaluation_definition_usage u "
            "ON u.definition_id = d.definition_id "
            "AND u.definition_version = d.version"
        )
        with self._connect() as conn:
            # 单一读快照：先全量校验损坏，再按成员筛选取行
            conn.execute("BEGIN")
            try:
                self._validate_all_definition_rows(conn)
                if target_kind is None:
                    rows = conn.execute(
                        sql + " ORDER BY d.definition_id, d.version"
                    ).fetchall()
                else:
                    rows = conn.execute(
                        sql
                        + " WHERE "
                        + self._TARGET_KIND_MEMBER_FILTER_SQL
                        + " ORDER BY d.definition_id, d.version",
                        (target_kind,),
                    ).fetchall()
            finally:
                conn.rollback()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = _row_to_dict(row)
            item["target_kind"] = self._decode_target_kind_column(
                item["target_kind"],
                f"{item['definition_id']}@{item['version']}",
            )
            online_enabled = item.pop("online_enabled")
            revision = item.pop("revision")
            usage = None
            if revision is not None:
                usage = {
                    "online_enabled": bool(online_enabled),
                    "revision": revision,
                    "updated_at": item.pop("updated_at"),
                    "updated_by": item.pop("updated_by"),
                }
            else:
                item.pop("updated_at")
                item.pop("updated_by")
            item["usage"] = usage
            out.append(item)
        return out

    def list_definitions_with_usage_sync(
        self, *, target_kind: str | None = None
    ) -> list[Mapping[str, Any]]:
        """``list_definitions_with_usage`` 的同步直读版本（T3）。

        采集端适用性判定在捕获入口（同步路径）查询有效启用定义策略——
        与 worker 线上选择（definitions_for_target）同一查询语义；单表
        读取开销可忽略，不经线程池。行形状与异步版本完全一致。"""
        return self._list_definitions_with_usage_sync(target_kind)

    # ------------------------------------------------------------------
    # Experiments
    # ------------------------------------------------------------------

    async def save_experiment(self, experiment: Mapping[str, Any]) -> str:
        return await asyncio.to_thread(self._save_experiment_sync, experiment)

    def _save_experiment_sync(self, experiment: Mapping[str, Any]) -> str:
        experiment_id = experiment.get("experiment_id")
        if not experiment_id:
            raise ValueError("experiment 需要 experiment_id")
        now = _iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT experiment_id FROM evaluation_experiments WHERE experiment_id = ?",
                (experiment_id,),
            ).fetchone()
            if row is not None:
                conn.commit()
                return experiment_id
            conn.execute(
                "INSERT INTO evaluation_experiments (experiment_id, dataset_id, "
                "dataset_version, dataset_hash, target_config_hash, baseline_id, "
                "evaluator_set_hash, manifest_json, manifest_digest, mode, status, "
                "gate_report_ref, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    experiment_id,
                    experiment["dataset_id"],
                    experiment["dataset_version"],
                    experiment["dataset_hash"],
                    experiment["target_config_hash"],
                    experiment.get("baseline_id"),
                    experiment["evaluator_set_hash"],
                    experiment.get("manifest_json") or "",
                    experiment.get("manifest_digest") or "",
                    experiment.get("mode") or "execute",
                    experiment["status"],
                    experiment.get("gate_report_ref"),
                    now,
                    now,
                ),
            )
            conn.commit()
            return experiment_id

    async def get_experiment(self, experiment_id: str) -> Mapping[str, Any]:
        return await asyncio.to_thread(self._get_experiment_sync, experiment_id)

    def _get_experiment_sync(self, experiment_id: str) -> Mapping[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM evaluation_experiments WHERE experiment_id = ?",
                (experiment_id,),
            ).fetchone()
        if row is None:
            raise EvaluationNotFoundError(f"experiment not found: {experiment_id}")
        return _row_to_dict(row)

    async def list_experiments(
        self, *, limit: int = 100
    ) -> list[Mapping[str, Any]]:
        return await asyncio.to_thread(self._list_experiments_sync, limit)

    def _list_experiments_sync(self, limit: int) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM evaluation_experiments "
                "ORDER BY created_at DESC, experiment_id LIMIT ?",
                (limit,),
            ).fetchall()
        items = [_row_to_dict(row) for row in rows]
        # experiment.status 创建后不回写（T20 诚实语义）；列表行附
        # current 视图结果数，供实验汇总状态列派生展示状态（有结果的
        # 实验不再恒显 created）
        counts = self._count_results_by_experiment_sync()
        for item in items:
            item["result_count"] = int(
                counts.get(str(item.get("experiment_id") or ""), 0)
            )
        return items

    async def job_status_counts_for_experiments(
        self, experiment_ids: list[str]
    ) -> dict[str, dict[str, int]]:
        """批量实验作业状态计数（实验列表 display_status 派生数据源）。

        单次 IN 查询按 (experiment_id, status) 分组；无作业的 id 不出现
        在返回映射中，由调用方按无作业处理。只读。"""
        return await asyncio.to_thread(
            self._job_status_counts_for_experiments_sync, tuple(experiment_ids)
        )

    def _job_status_counts_for_experiments_sync(
        self, experiment_ids: tuple[str, ...]
    ) -> dict[str, dict[str, int]]:
        if not experiment_ids:
            return {}
        placeholders = ",".join("?" * len(experiment_ids))
        sql = (
            "SELECT experiment_id, status, COUNT(*) AS count "
            "FROM evaluation_jobs "
            f"WHERE experiment_id IN ({placeholders}) "
            "GROUP BY experiment_id, status"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, experiment_ids).fetchall()
        out: dict[str, dict[str, int]] = {}
        for row in rows:
            out.setdefault(str(row["experiment_id"]), {})[
                str(row["status"])
            ] = int(row["count"])
        return out

    # ------------------------------------------------------------------
    # Export audit（T21 审核后导出审计）
    # ------------------------------------------------------------------

    async def save_export_audit(self, audit: Mapping[str, Any]) -> str:
        return await asyncio.to_thread(self._save_export_audit_sync, audit)

    def _save_export_audit_sync(self, audit: Mapping[str, Any]) -> str:
        for key in (
            "audit_id",
            "dataset_id",
            "dataset_version",
            "dataset_hash",
            "manifest_path",
            "approved_by",
            "case_count",
        ):
            if not audit.get(key):
                raise ValueError(f"export audit 需要 {key}")
        if "source_result_ids_json" not in audit:
            raise ValueError("export audit 需要 source_result_ids_json")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO evaluation_export_audit (audit_id, dataset_id, "
                "dataset_version, dataset_hash, manifest_path, approved_by, "
                "source_result_ids_json, case_count, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    audit["audit_id"],
                    audit["dataset_id"],
                    audit["dataset_version"],
                    audit["dataset_hash"],
                    audit["manifest_path"],
                    audit["approved_by"],
                    audit["source_result_ids_json"],
                    audit["case_count"],
                    audit.get("created_at") or _iso(),
                ),
            )
            conn.commit()
        return audit["audit_id"]

    async def list_export_audits(
        self, *, dataset_id: str | None = None, limit: int = 100
    ) -> list[Mapping[str, Any]]:
        return await asyncio.to_thread(
            self._list_export_audits_sync, dataset_id, limit
        )

    def _list_export_audits_sync(
        self, dataset_id: str | None, limit: int
    ) -> list[Mapping[str, Any]]:
        sql = "SELECT * FROM evaluation_export_audit"
        params: list[Any] = []
        if dataset_id is not None:
            sql += " WHERE dataset_id = ?"
            params.append(dataset_id)
        sql += " ORDER BY created_at DESC, audit_id LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        audits = []
        for row in rows:
            audit = _row_to_dict(row)
            audit["source_result_ids"] = _json_loads(
                audit.pop("source_result_ids_json"), []
            )
            audits.append(audit)
        return audits

    # ------------------------------------------------------------------
    # Jobs: idempotency + lease claim (CAS)
    # ------------------------------------------------------------------

    async def save_job(self, job: Mapping[str, Any]) -> str:
        return await asyncio.to_thread(self._save_job_sync, job)

    def _save_job_sync(self, job: Mapping[str, Any]) -> str:
        for key in ("sample_id", "definition_id", "definition_version"):
            if not job.get(key):
                raise ValueError(f"job 需要 {key}")
        now = _iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            idempotency_key = job.get("idempotency_key")
            if idempotency_key:
                row = conn.execute(
                    "SELECT job_id FROM evaluation_jobs WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if row is not None:
                    # 同一请求幂等键唯一：重试不新增 job。注意：命中幂等键
                    # 时有意不做 payload 一致性比对（与 samples/definitions
                    # 的 hash 比对不同）——幂等键本身就是 job 重试的去重契约。
                    conn.commit()
                    return row["job_id"]
            job_id = job.get("job_id") or uuid4().hex
            try:
                conn.execute(
                    "INSERT INTO evaluation_jobs (job_id, sample_id, definition_id, "
                    "definition_version, experiment_id, replicate, requested_by, "
                    "status, idempotency_key, attempt_count, budget_reserved_usd, "
                    "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        job_id,
                        job["sample_id"],
                        job["definition_id"],
                        job["definition_version"],
                        job.get("experiment_id"),
                        int(job.get("replicate") or 0),
                        job.get("requested_by") or "",
                        job.get("status") or "queued",
                        idempotency_key,
                        int(job.get("attempt_count") or 0),
                        job.get("budget_reserved_usd"),
                        now,
                        now,
                    ),
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                raise EvaluationConflictError(
                    f"job 唯一约束冲突（job_id/idempotency_key）: {exc}"
                ) from exc
            return job_id

    async def get_job(self, job_id: str) -> Mapping[str, Any]:
        return await asyncio.to_thread(self._get_job_sync, job_id)

    def _get_job_sync(self, job_id: str) -> Mapping[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM evaluation_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        if row is None:
            raise EvaluationNotFoundError(f"job not found: {job_id}")
        return _row_to_dict(row)

    async def claim_next_job(
        self,
        claimant: str,
        lease_seconds: int = 180,
        *,
        now: datetime | None = None,
    ) -> Mapping[str, Any] | None:
        """CAS 领取下一个可执行 job（BEGIN IMMEDIATE 串行化）。

        可领取：queued，或 running 且 lease 已过期（重新领取，追加
        attempt，不新建 job）。返回 dict 含最新 lease_token；无可领取
        job 返回 None。状态迁移经 domain state.py 校验。
        """
        return await asyncio.to_thread(
            self._claim_next_job_sync, claimant, lease_seconds, now
        )

    def _claim_next_job_sync(
        self,
        claimant: str,
        lease_seconds: int,
        now: datetime | None,
    ) -> Mapping[str, Any] | None:
        now_dt = now or _utcnow()
        now_str = _iso(now_dt)
        expiry_str = _iso(now_dt + timedelta(seconds=lease_seconds))
        lease_token = uuid4().hex
        attempt_id = uuid4().hex
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # T18/Mi3 claim 前置门禁：已删主体的 job 不可领取（避免对已
            # purge 快照消耗 Judge 预算；已删样本结果提交亦会被提交门禁
            # 拒绝，领取层先行阻断）
            for row in conn.execute(
                "SELECT * FROM evaluation_jobs "
                "WHERE status = 'queued' "
                "   OR (status = 'running' AND lease_expiry IS NOT NULL "
                "       AND lease_expiry <= ?) "
                "ORDER BY created_at, job_id LIMIT 100",
                (now_str,),
            ).fetchall():
                if row["sample_id"] and self._sample_id_blocked_by_tombstone(
                    conn, row["sample_id"]
                ):
                    continue
                break
            else:
                conn.commit()
                return None
            # 领取即状态迁移，经领域状态机校验（queued->running、
            # running->running 合法）。
            new_status = transition_job_status(row["status"], "running").value
            attempt_index = row["attempt_count"]
            updated = conn.execute(
                "UPDATE evaluation_jobs SET status = ?, lease_owner = ?, "
                "lease_token = ?, lease_expiry = ?, "
                "attempt_count = attempt_count + 1, updated_at = ? "
                "WHERE job_id = ? AND status = ? "
                "AND (lease_expiry IS NULL OR lease_expiry <= ?)",
                (
                    new_status,
                    claimant,
                    lease_token,
                    expiry_str,
                    now_str,
                    row["job_id"],
                    row["status"],
                    now_str,
                ),
            ).rowcount
            if updated != 1:  # pragma: no cover - BEGIN IMMEDIATE 下不可达
                conn.rollback()
                raise EvaluationConflictError(
                    f"job 领取 CAS 失败: {row['job_id']}"
                )
            conn.execute(
                "INSERT INTO evaluation_attempts (attempt_id, job_id, "
                "attempt_index, started_at, created_at) VALUES (?, ?, ?, ?, ?)",
                (attempt_id, row["job_id"], attempt_index, now_str, now_str),
            )
            conn.commit()
        job = _row_to_dict(row)
        job.update(
            status=new_status,
            lease_owner=claimant,
            lease_token=lease_token,
            lease_expiry=expiry_str,
            attempt_count=attempt_index + 1,
            attempt_id=attempt_id,
        )
        return job

    # ------------------------------------------------------------------
    # Attempts (append-only)
    # ------------------------------------------------------------------

    async def append_attempt(self, attempt: Mapping[str, Any]) -> str:
        return await asyncio.to_thread(self._append_attempt_sync, attempt)

    def _append_attempt_sync(self, attempt: Mapping[str, Any]) -> str:
        job_id = attempt.get("job_id")
        if not job_id:
            raise ValueError("attempt 需要 job_id")
        attempt_id = attempt.get("attempt_id") or uuid4().hex
        now = _iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT INTO evaluation_attempts (attempt_id, job_id, "
                    "attempt_index, judge_request_json, judge_model, "
                    "usage_known, input_tokens, output_tokens, total_tokens, "
                    "cost_usd, pricing_version, started_at, ended_at, "
                    "error_type, output_ref, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        attempt_id,
                        job_id,
                        int(attempt["attempt_index"]),
                        _json_dumps(attempt.get("judge_request") or {}),
                        attempt.get("judge_model"),
                        1 if attempt.get("usage_known") else 0,
                        attempt.get("input_tokens"),
                        attempt.get("output_tokens"),
                        attempt.get("total_tokens"),
                        attempt.get("cost_usd"),
                        attempt.get("pricing_version"),
                        attempt.get("started_at") or now,
                        attempt.get("ended_at"),
                        attempt.get("error_type"),
                        attempt.get("output_ref"),
                        now,
                    ),
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                raise EvaluationConflictError(
                    f"attempt 追加冲突（append-only）: job={job_id} "
                    f"attempt_index={attempt.get('attempt_index')}: {exc}"
                ) from exc
            return attempt_id

    async def list_attempts(self, job_id: str) -> list[Mapping[str, Any]]:
        return await asyncio.to_thread(self._list_attempts_sync, job_id)

    def _list_attempts_sync(self, job_id: str) -> list[Mapping[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM evaluation_attempts WHERE job_id = ? "
                "ORDER BY attempt_index",
                (job_id,),
            ).fetchall()
        attempts = []
        for row in rows:
            attempt = _row_to_dict(row)
            attempt["judge_request"] = _json_loads(
                attempt.pop("judge_request_json"), {}
            )
            attempts.append(attempt)
        return attempts

    # ------------------------------------------------------------------
    # Results (immutable; lease-verified commit below)
    # ------------------------------------------------------------------

    async def save_result(self, result: Mapping[str, Any]) -> str:
        """持久化评估结果（终态不可变）；唯一约束冲突抛
        EvaluationConflictError，CHECK 违反抛 sqlite3.IntegrityError。

        注意：携带 job_id 的自动结果提交应优先使用
        ``commit_result_with_deliveries``（结果 + 终态 job + deliveries
        单事务，且校验最新 lease token）。
        """
        return await asyncio.to_thread(self._save_result_sync, result)

    def _save_result_sync(self, result: Mapping[str, Any]) -> str:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                result_id = self._insert_result(conn, result, _iso())
                conn.commit()
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                if "UNIQUE constraint" in str(exc):
                    raise EvaluationConflictError(
                        f"result 唯一约束冲突: {exc}"
                    ) from exc
                raise
            return result_id

    def _insert_result(
        self, conn: sqlite3.Connection, result: Mapping[str, Any], now: str
    ) -> str:
        result_id = result.get("result_id") or uuid4().hex
        typed_value = result.get("typed_value")
        passed = result.get("passed")
        conn.execute(
            "INSERT INTO evaluation_results (result_id, job_id, feedback_id, "
            "provenance, metric_name, metric_version, status, skip_reason, "
            "detail_code, score_revision, typed_value_json, passed, "
            "explanation, explanation_ref, evidence_hash, "
            "evaluation_trace_id, evaluation_span_id, evaluated_at, "
            "supersedes_result_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                result_id,
                result.get("job_id"),
                result.get("feedback_id"),
                result["provenance"],
                result["metric_name"],
                result.get("metric_version") or "",
                result["status"],
                result.get("skip_reason"),
                # v10 detail_code 透传（未携带时为 NULL，None 安全）
                result.get("detail_code"),
                # v14 score_revision 透传（结果列仅作继承投影，None 安全）
                result.get("score_revision"),
                (
                    _json_dumps(typed_value)
                    if typed_value is not None
                    else None
                ),
                None if passed is None else (1 if passed else 0),
                result.get("explanation"),
                result.get("explanation_ref"),
                result.get("evidence_hash") or "",
                result.get("evaluation_trace_id"),
                result.get("evaluation_span_id"),
                result.get("evaluated_at") or now,
                result.get("supersedes_result_id"),
                now,
            ),
        )
        return result_id

    @staticmethod
    def _row_to_result(row: sqlite3.Row) -> dict[str, Any]:
        result = _row_to_dict(row)
        result["typed_value"] = _json_loads(
            result.pop("typed_value_json"), None
        )
        passed = result.get("passed")
        result["passed"] = None if passed is None else bool(passed)
        return result

    @staticmethod
    def _insert_vision_dispatch(
        conn: sqlite3.Connection,
        result_id: str,
        job_id: Any,
        dispatch: Mapping[str, Any],
        now: str,
    ) -> None:
        """派发凭据行落库（与结果行同事务，plan-261222 T6）：按调用 ID
        记录冻结必需图片标识与实际出站图片标识多重集。形状非法（call_id
        非字符串、标识列表含非字符串项等）抛 EvaluationValidationError
        整体回滚——凭据绝不以畸形形状落库。"""
        call_id = dispatch.get("call_id")
        if not isinstance(call_id, str) or not call_id:
            raise EvaluationValidationError(
                "vision_dispatch.call_id 必须是非空字符串"
            )
        if not isinstance(job_id, str) or not job_id:
            raise EvaluationValidationError(
                "vision_dispatch 落库需要非空字符串 job_id（与结果行同源）"
            )
        required = dispatch.get("required_image_ids")
        sent = dispatch.get("sent_image_ids")
        for name, value in (("required_image_ids", required), ("sent_image_ids", sent)):
            if (
                not isinstance(value, (list, tuple))
                or not all(isinstance(item, str) and item for item in value)
            ):
                raise EvaluationValidationError(
                    f"vision_dispatch.{name} 必须是非空字符串列表"
                )
        conn.execute(
            "INSERT INTO evaluation_vision_dispatches (result_id, job_id, "
            "call_id, required_image_ids_json, sent_image_ids_json, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                result_id,
                job_id,
                call_id,
                _json_dumps([str(item) for item in required]),
                _json_dumps([str(item) for item in sent]),
                now,
            ),
        )

    async def load_vision_dispatch_facts(
        self, service: str, run_id: str
    ) -> Mapping[str, Any] | None:
        """按服务+运行装配视觉派发事实（plan-261222 T6，spec 第 4 节）。

        读取该运行全部被采纳 vision 结果的派发凭据行（逐调用绑定，含
        重试），返回评分读取链路的派发事实形状：
        {"images_required": True, "required_image_ids": [...],
         "dispatches": [{"call_id": ..., "sent_image_ids": [...]}]}；
        required_image_ids 取最近一次凭据行冻结的必需标识（同一运行的
        冻结快照一致）。无凭据行返回 None（图像必需性无法证实，评分侧
        按既有保守口径处理）。删除传播在查询本地成立：与
        _COMPOSITE_ONLINE_SAMPLES_SQL 同口径的 NOT EXISTS tombstone 过滤
        （sample / agent_run / session 三层），已删运行的凭据不可读
        （凭据行本身仅含标识列表，不含内容）。"""
        return await asyncio.to_thread(
            self._load_vision_dispatch_facts_sync, service, run_id
        )

    def _load_vision_dispatch_facts_sync(
        self, service: str, run_id: str
    ) -> Mapping[str, Any] | None:
        rows = self._run_vision_dispatch_rows(service, run_id)
        if not rows:
            return None
        dispatches = [
            {
                "call_id": row["call_id"],
                "sent_image_ids": _json_loads(
                    row["sent_image_ids_json"], []
                ),
            }
            for row in rows
        ]
        return {
            "images_required": True,
            "required_image_ids": _json_loads(
                rows[-1]["required_image_ids_json"], []
            ),
            "dispatches": dispatches,
        }

    def _run_vision_dispatch_rows(
        self, service: str, run_id: str
    ) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "WITH dispatch_samples AS ("
                " SELECT s.sample_id, s.service,"
                " COALESCE(NULLIF(json_extract(s.target_json, '$.run_id'), ''),"
                "  si.run_id) AS run_id,"
                " COALESCE(NULLIF(json_extract(s.target_json, '$.session_id'), ''),"
                "  si.session_id) AS session_id"
                " FROM evaluation_samples s"
                " LEFT JOIN evaluation_sample_identities si USING (sample_id)"
                ") "
                "SELECT d.call_id, d.required_image_ids_json, "
                "d.sent_image_ids_json FROM evaluation_vision_dispatches d "
                "JOIN evaluation_results r ON r.result_id = d.result_id "
                "JOIN evaluation_jobs j ON j.job_id = r.job_id "
                "JOIN dispatch_samples s ON s.sample_id = j.sample_id "
                "WHERE s.service = ? AND s.run_id = ? "
                "AND NOT EXISTS (SELECT 1 FROM evaluation_deletion_tombstones t"
                " WHERE (t.subject_kind = 'sample'"
                "   AND t.subject_id = s.sample_id)"
                " OR (t.subject_kind = 'agent_run'"
                "   AND t.subject_id = s.run_id)"
                " OR (t.subject_kind = 'session'"
                "   AND t.subject_id = s.session_id)) "
                "ORDER BY d.created_at, d.rowid",
                (service, run_id),
            ).fetchall()

    async def load_receipt_fact(
        self, service: str, run_id: str
    ) -> Mapping[str, Any] | None:
        """按服务+受理运行装配纯受理正向事实（v16，plan-261222 T15，spec
        第 4 节）。

        受理事件关联已创建任务（evaluation_task_links 以 parent_run_id
        关联受理运行）且执行交付事实记录存在时，返回评分读取链路的受理
        事实形状：本轮尚无任何关联任务的独立执行运行 →
        {"task_created": True, "execution_delivered": False}；任一关联任务
        已有独立执行运行 → execution_delivered=True。无关联任务或事实记录
        缺失（如 v15 期入账的历史关联）返回 None——评分侧维持保守
        insufficient，不推测、不降级为满分。

        事实语义（既定保守口径，plan-261222 T15/T21）：has_execution_run
        在受理关联入账时刻冻结（INSERT OR IGNORE，新建关联恒写 0，v15 期
        UPDATE 分支不补写），因此 store 读取路径 execution_delivered 恒为
        False；True 分支当前仅注入式事实（测试注入 load_receipt_fact）可
        达。如需 True 经 store 可达，须补执行运行发生时的事实更新路径
        （当前未实现）；事实缺失维持保守 insufficient，不推测。"""
        return await asyncio.to_thread(
            self._load_receipt_fact_sync, service, run_id
        )

    def _load_receipt_fact_sync(
        self, service: str, run_id: str
    ) -> Mapping[str, Any] | None:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT f.has_execution_run "
                "FROM evaluation_task_links l "
                "JOIN evaluation_execution_facts f "
                "ON f.task_id = l.task_id "
                "WHERE l.service = ? AND l.parent_run_id = ? "
                "ORDER BY f.created_at, l.task_id",
                (service, run_id),
            ).fetchall()
        if not rows:
            return None
        return {
            "task_created": True,
            "execution_delivered": any(
                bool(row["has_execution_run"]) for row in rows
            ),
        }

    async def load_score_revision_binding(
        self, service: str, run_id: str
    ) -> str | None:
        """读取运行的评分修订绑定（plan-261222 T5/T6）：结果写入侧投影
        列权威来源；无绑定（无 run_id 的采集）返回 None。"""
        return await asyncio.to_thread(
            self._load_score_revision_binding_sync, service, run_id
        )

    def _load_score_revision_binding_sync(
        self, service: str, run_id: str
    ) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT score_revision FROM evaluation_score_revisions "
                "WHERE target_service = ? AND run_id = ?",
                (service, run_id),
            ).fetchone()
        return row["score_revision"] if row is not None else None

    async def load_result(self, result_id: str) -> Mapping[str, Any]:
        return await asyncio.to_thread(self._load_result_sync, result_id)

    def _load_result_sync(self, result_id: str) -> Mapping[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM evaluation_results WHERE result_id = ?",
                (result_id,),
            ).fetchone()
        if row is None:
            raise EvaluationNotFoundError(f"result not found: {result_id}")
        return self._row_to_result(row)

    async def commit_result_with_deliveries(
        self,
        result: Mapping[str, Any],
        deliveries: Sequence[Mapping[str, Any]] = (),
        *,
        lease_token: str | None = None,
        job_terminal_status: str | None = None,
        job_error_type: str | None = None,
        now: datetime | None = None,
    ) -> str:
        """结果 + 终态 job + deliveries 在同一事务提交，任一失败整体回滚。

        携带 job_id（自动结果）时必须提供最新 ``lease_token``，且
        ``job_terminal_status`` 迁移经 domain state.py 校验；stale token
        抛 EvaluationLeaseError 且不落任何行。人工结果（feedback_id）
        无 lease，直接单行插入。
        """
        return await asyncio.to_thread(
            self._commit_result_with_deliveries_sync,
            result,
            list(deliveries),
            lease_token,
            job_terminal_status,
            job_error_type,
            now,
        )

    def _commit_result_with_deliveries_sync(
        self,
        result: Mapping[str, Any],
        deliveries: list[Mapping[str, Any]],
        lease_token: str | None,
        job_terminal_status: str | None,
        job_error_type: str | None,
        now: datetime | None,
    ) -> str:
        now_str = _iso(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                job_id = result.get("job_id")
                if job_id is not None:
                    job = conn.execute(
                        "SELECT status, lease_token, sample_id, experiment_id, replicate, idempotency_key, requested_by, definition_id, definition_version FROM "
                        "evaluation_jobs WHERE job_id = ?",
                        (job_id,),
                    ).fetchone()
                    if job is None:
                        raise EvaluationNotFoundError(
                            f"job not found: {job_id}"
                        )
                    if not lease_token or job["lease_token"] != lease_token:
                        raise EvaluationLeaseError(
                            f"结果提交 lease token 不匹配最新持有者: "
                            f"job={job_id}"
                        )
                    # T18 删除传播门禁：删除期间运行中 Judge 返回不得提交
                    # 或复活内容（样本 subject 命中 tombstone 时整体拒绝）
                    if job["sample_id"] and self._sample_id_blocked_by_tombstone(
                        conn, job["sample_id"]
                    ):
                        raise EvaluationDeletionConflictError(
                            "job 样本 subject 已删除，拒绝结果提交: "
                            f"job={job_id} sample={job['sample_id']}"
                        )
                    # 终态迁移经领域状态机校验；非法迁移抛
                    # IllegalEvaluationTransition 并整体回滚。
                    new_status = transition_job_status(
                        job["status"], job_terminal_status
                    ).value
                    if job_error_type is not None:
                        conn.execute(
                            "UPDATE evaluation_jobs SET status = ?, "
                            "error_type = ?, lease_expiry = NULL, "
                            "updated_at = ? "
                            "WHERE job_id = ? AND lease_token = ?",
                            (new_status, job_error_type, now_str, job_id,
                             lease_token),
                        )
                    else:
                        conn.execute(
                            "UPDATE evaluation_jobs SET status = ?, "
                            "lease_expiry = NULL, updated_at = ? "
                            "WHERE job_id = ? AND lease_token = ?",
                            (new_status, now_str, job_id, lease_token),
                        )
                if (job_id and job["experiment_id"]
                        and (job["idempotency_key"] or "").startswith("slot-rerun:")
                        and job["requested_by"].startswith("slot_rerun:")):
                    previous = job["requested_by"].removeprefix("slot_rerun:")
                    self._validate_rerun_source(conn, job, result, previous)
                    result = {**result, "supersedes_result_id": previous}
                result_id = self._insert_result(conn, result, now_str)
                if job_id and job["experiment_id"]:
                    self._commit_experiment_slot(conn, job, result, result_id, now_str)
                dispatch = result.get("vision_dispatch")
                if isinstance(dispatch, Mapping):
                    self._insert_vision_dispatch(
                        conn, result_id, result.get("job_id"), dispatch, now_str
                    )
                for delivery in deliveries:
                    self._insert_delivery(conn, delivery, result_id, now_str)
                conn.commit()
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                if "UNIQUE constraint" in str(exc):
                    raise EvaluationConflictError(
                        f"result/delivery 唯一约束冲突: {exc}"
                    ) from exc
                raise
            except Exception:
                conn.rollback()
                raise
            return result_id

    # ------------------------------------------------------------------
    # Task links (v10, spec 决策 5/9: 任务关联记录)
    # ------------------------------------------------------------------

    _TASK_LINK_UPDATABLE_COLUMNS: tuple[str, ...] = (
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
    )

    async def upsert_task_link(self, link: Mapping[str, Any]) -> str:
        """按 task_id 幂等写入任务关联（重复 capture 不重复写）。

        内容与既有行完全一致时不改写（created_at/updated_at 保持）；
        内容有变化时更新可变字段并刷新 updated_at。task_id 缺失抛
        ValueError。"""
        return await asyncio.to_thread(self._upsert_task_link_sync, link)

    def _task_link_column_values(
        self, link: Mapping[str, Any]
    ) -> dict[str, Any]:
        """任务关联入参按列归一化（selected bool -> int，constraint_summary
        Mapping -> JSON 文本，status 缺省 pending 且按封闭词表校验）。"""
        values: dict[str, Any] = {}
        for column in self._TASK_LINK_UPDATABLE_COLUMNS:
            value = link.get(column)
            if column == "selected":
                values[column] = 1 if (value is None or value) else 0
            elif column == "status":
                status = value or "pending"
                if status not in TASK_LINK_STATUSES:
                    raise ValueError(
                        f"非法 task_link status: {status!r}，"
                        f"仅允许 {sorted(TASK_LINK_STATUSES)}"
                    )
                values[column] = status
            elif column == "constraint_summary_json":
                values[column] = (
                    _json_dumps(value)
                    if isinstance(value, Mapping)
                    else value
                )
            else:
                values[column] = value
        return values

    def _upsert_task_link_sync(self, link: Mapping[str, Any]) -> str:
        task_id = link.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("task_link 需要 task_id")
        now = _iso()
        values = self._task_link_column_values(link)
        columns = self._TASK_LINK_UPDATABLE_COLUMNS
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT * FROM evaluation_task_links WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                if row is not None and all(
                    row[column] == values[column] for column in columns
                ):
                    # 内容一致：幂等不改写（不刷新 updated_at）
                    conn.commit()
                    return task_id
                if row is None:
                    conn.execute(
                        "INSERT INTO evaluation_task_links (task_id, "
                        + ", ".join(columns)
                        + ", created_at, updated_at) "
                        "VALUES (?, "
                        + ", ".join("?" * len(columns))
                        + ", ?, ?)",
                        (task_id, *(values[c] for c in columns), now, now),
                    )
                    # 受理关联任务入账时同事务落库执行交付事实（v16，
                    # plan-261222 T15）；UPDATE 分支为既有关联（其入账
                    # 发生在事实源建立前），不补写——事实缺失时评分侧
                    # 维持保守 insufficient
                    self._record_execution_fact(conn, task_id, values, now)
                else:
                    conn.execute(
                        "UPDATE evaluation_task_links SET "
                        + ", ".join(f"{c} = ?" for c in columns)
                        + ", updated_at = ? WHERE task_id = ?",
                        (*(values[c] for c in columns), now, task_id),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return task_id

    async def insert_task_link_if_absent(self, link: Mapping[str, Any]) -> bool:
        """仅插入式写入任务关联（task_id 冲突时 DO NOTHING，绝不覆盖）。

        返回是否新建成功。与 upsert_task_link 的区别：已存在行时无论内
        容是否差异都不改写（不加 UPDATE 分支）——供监听器在
        get-then-upsert 竞态窗口下保证聊天路径关联不被 task_api 路径
        覆盖（原子性由单条 INSERT ON CONFLICT 提供）。task_id 缺失抛
        ValueError。"""
        return await asyncio.to_thread(
            self._insert_task_link_if_absent_sync, link
        )

    def _insert_task_link_if_absent_sync(self, link: Mapping[str, Any]) -> bool:
        task_id = link.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("task_link 需要 task_id")
        now = _iso()
        values = self._task_link_column_values(link)
        columns = self._TASK_LINK_UPDATABLE_COLUMNS
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(
                    "INSERT INTO evaluation_task_links (task_id, "
                    + ", ".join(columns)
                    + ", created_at, updated_at) "
                    "VALUES (?, "
                    + ", ".join("?" * len(columns))
                    + ", ?, ?) "
                    "ON CONFLICT(task_id) DO NOTHING",
                    (task_id, *(values[c] for c in columns), now, now),
                )
                if cursor.rowcount > 0:
                    # 受理关联任务入账时同事务落库执行交付事实（v16，
                    # plan-261222 T15）：仅新建关联时写，竞态败者不重复写
                    self._record_execution_fact(conn, task_id, values, now)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return cursor.rowcount > 0

    @staticmethod
    def _record_execution_fact(
        conn: sqlite3.Connection,
        task_id: str,
        values: Mapping[str, Any],
        now: str,
    ) -> None:
        """受理关联任务入账时同事务落库本轮执行交付事实（v16，plan-261222
        T15，spec 第 4 节）。

        受理时刻任务刚创建：本轮尚无独立执行运行（has_execution_run=0）、
        任务终态未决（terminal_status='pending'）。INSERT OR IGNORE 按
        task_id 幂等：重复入账/重放不重复写、不覆盖首次冻结事实（受理
        事实冻结语义——后续执行交付经独立运行计分展示，不改写受理事实）。"""
        conn.execute(
            "INSERT OR IGNORE INTO evaluation_execution_facts (task_id, "
            "service, parent_run_id, has_execution_run, terminal_status, "
            "created_at, updated_at) VALUES (?, ?, ?, 0, 'pending', ?, ?)",
            (
                task_id,
                str(values.get("service") or ""),
                values.get("parent_run_id") or None,
                now,
                now,
            ),
        )

    async def get_task_link(self, task_id: str) -> Mapping[str, Any]:
        """按 task_id 读取任务关联；缺失抛 EvaluationNotFoundError。"""
        return await asyncio.to_thread(self._get_task_link_sync, task_id)

    @staticmethod
    def _task_link_from_row(row: sqlite3.Row) -> dict[str, Any]:
        """任务关联行投影（_row_to_result 同款模式）：selected 转 bool，
        constraint_summary_json 解析为 constraint_summary。"""
        link = _row_to_dict(row)
        link["selected"] = bool(link["selected"])
        link["constraint_summary"] = _json_loads(
            link.pop("constraint_summary_json"), {}
        )
        return link

    def _get_task_link_sync(self, task_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM evaluation_task_links WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        if row is None:
            raise EvaluationNotFoundError(f"task link not found: {task_id}")
        return self._task_link_from_row(row)

    async def list_open_task_links(self) -> list[Mapping[str, Any]]:
        """列出等待终态的任务关联（status='pending'）。"""
        return await asyncio.to_thread(self._list_open_task_links_sync)

    def _list_open_task_links_sync(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM evaluation_task_links WHERE status = 'pending' "
                "ORDER BY created_at, task_id"
            ).fetchall()
        return [self._task_link_from_row(row) for row in rows]

    async def close_task_link(
        self, task_id: str, *, status: str = "closed"
    ) -> bool:
        """关闭任务关联（终态快照提交后离开 pending 集合）。

        幂等：行缺失或已处于目标状态时不改写（updated_at 不变），返回
        是否发生变更。"""
        return await asyncio.to_thread(
            self._close_task_link_sync, task_id, status
        )

    def _close_task_link_sync(self, task_id: str, status: str) -> bool:
        if status not in TASK_LINK_STATUSES:
            raise ValueError(
                f"非法 task_link status: {status!r}，"
                f"仅允许 {sorted(TASK_LINK_STATUSES)}"
            )
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(
                    "UPDATE evaluation_task_links SET status = ?, "
                    "updated_at = ? WHERE task_id = ? AND status != ?",
                    (status, _iso(), task_id, status),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return cursor.rowcount > 0

    async def freeze_task_link(
        self,
        task_id: str,
        *,
        terminal_version: str,
        terminal_deadline_at: str | None = None,
    ) -> bool:
        """条件冻结任务关联（终态版本/绝对截止，列级 UPDATE，绝不整行
        覆盖）。

        仅当行存在且 status='pending' 且 terminal_version IS NULL（提供
        terminal_deadline_at 时还要求其 IS NULL）才写入；已关闭链接不可
        复活，已冻结版本/截止不可换键或延长。返回是否实际冻结。并发竞
        争下恰好一个写入者生效（WHERE 条件原子判定）。

        与 upsert_task_link（全列幂等写，供采集端建链）不同：冻结必须
        条件化，否则过期快照的整行覆盖会把 closed 行重写回 pending 并
        重置绝对截止（评审缺陷 2）。
        """
        return await asyncio.to_thread(
            self._freeze_task_link_sync,
            task_id,
            terminal_version,
            terminal_deadline_at,
        )

    def _freeze_task_link_sync(
        self,
        task_id: str,
        terminal_version: str,
        terminal_deadline_at: str | None,
    ) -> bool:
        if terminal_deadline_at is not None:
            sql = (
                "UPDATE evaluation_task_links SET terminal_version = ?, "
                "terminal_deadline_at = ?, updated_at = ? "
                "WHERE task_id = ? AND status = 'pending' "
                "AND terminal_version IS NULL "
                "AND terminal_deadline_at IS NULL"
            )
            params = (
                terminal_version, terminal_deadline_at, _iso(), task_id,
            )
        else:
            sql = (
                "UPDATE evaluation_task_links SET terminal_version = ?, "
                "updated_at = ? "
                "WHERE task_id = ? AND status = 'pending' "
                "AND terminal_version IS NULL"
            )
            params = (terminal_version, _iso(), task_id)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(sql, params)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Gate slot state (v12, plan T5, spec 1: 幂等判等与授权重跑)
    # ------------------------------------------------------------------

    @staticmethod
    def _gate_slot_key_params(
        experiment_id: str, case_id: str, replicate: int, metric: str,
    ) -> tuple[str, str, int, str]:
        """槽位坐标入参校验与归一（experiment + case + replicate + metric）。

        replicate 允许 0 与正整数（实验重复编号从 0 起），bool 拒绝。"""
        for key, value in (
            ("experiment_id", experiment_id),
            ("case_id", case_id),
            ("metric", metric),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"槽位坐标 {key} 必须为非空字符串")
        if isinstance(replicate, bool) or not isinstance(replicate, int) or (
            replicate < 0
        ):
            raise ValueError(f"槽位坐标 replicate 必须为非负整数: {replicate!r}")
        return experiment_id, case_id, int(replicate), metric

    @staticmethod
    def _rerun_key(slot, revision, auth_id):
        return "slot-rerun:" + _json_dumps([*slot, revision, auth_id])

    def _validate_rerun_source(self, conn, job, result, previous):
        """仅允许当前授权的同样本同定义作业替换原结果。"""
        row = conn.execute(
            "SELECT g.case_id,g.revision,g.last_auth_request_id "
            "FROM evaluation_results r JOIN evaluation_jobs j ON j.job_id=r.job_id "
            "JOIN evaluation_samples s ON s.sample_id=j.sample_id "
            "JOIN evaluation_gate_slot_state g ON g.experiment_id=j.experiment_id "
            "AND g.replicate=j.replicate AND g.metric=r.metric_name "
            "WHERE r.result_id=? AND j.experiment_id=? AND j.replicate=? "
            "AND j.sample_id=? AND j.definition_id=? AND j.definition_version=? "
            "AND r.metric_name=? AND g.current_result_ref IS NULL "
            "AND instr(s.producer_event_id, 'experiment:' || g.experiment_id || ':' || "
            "g.case_id || '#r' || g.replicate || ':')=1",
            (previous, job["experiment_id"], job["replicate"], job["sample_id"],
             job["definition_id"], job["definition_version"], result["metric_name"]),
        ).fetchone()
        if row is None or job["idempotency_key"] != self._rerun_key(
            (job["experiment_id"], row["case_id"], job["replicate"], result["metric_name"]),
            row["revision"], row["last_auth_request_id"],
        ):
            raise EvaluationConflictError("重跑作业与授权槽位不匹配")

    def _commit_experiment_slot(self, conn, job, result, result_id, now):
        """与评分同事务发布执行槽位，旧作业迟到只留历史。"""
        sample = conn.execute(
            "SELECT producer_event_id FROM evaluation_samples WHERE sample_id=?",
            (job["sample_id"],),
        ).fetchone()
        prefix = f"experiment:{job['experiment_id']}:"
        if not sample or not sample[0].startswith(prefix):
            return
        case, separator, suffix = sample[0][len(prefix):].rpartition(f"#r{job['replicate']}:")
        if not case or not separator or not (suffix == "root" or suffix.startswith("retrieval:")):
            return
        slot = (job["experiment_id"], case, job["replicate"], result["metric_name"])
        state = conn.execute(
            "SELECT revision,last_auth_request_id,current_result_ref FROM evaluation_gate_slot_state "
            "WHERE experiment_id=? AND case_id=? AND replicate=? AND metric=?", slot,
        ).fetchone()
        if state is None:
            conn.execute(
                "INSERT INTO evaluation_gate_slot_state "
                "(experiment_id,case_id,replicate,metric,current_result_ref,content_digest,updated_at) "
                "VALUES (?,?,?,?,?,?,?)", (*slot, result_id, slot_content_digest(result), now),
            )
        elif state["current_result_ref"] is None and job["idempotency_key"] == self._rerun_key(
            slot, state["revision"], state["last_auth_request_id"]
        ):
            conn.execute(
                "UPDATE evaluation_gate_slot_state SET current_result_ref=?,content_digest=?,updated_at=? "
                "WHERE experiment_id=? AND case_id=? AND replicate=? AND metric=?",
                (result_id, slot_content_digest(result), now, *slot),
            )

    def _enqueue_authorized_rerun(self, conn, slot, revision, auth_id, result_ref):
        """复用原样本与定义。授权、清空旧引用、入队原子提交。"""
        source = conn.execute(
            "SELECT j.*,s.snapshot_ref,s.producer_event_id FROM evaluation_results r "
            "JOIN evaluation_jobs j ON r.job_id=j.job_id "
            "JOIN evaluation_samples s ON j.sample_id=s.sample_id "
            "WHERE r.result_id=? AND j.experiment_id=? AND j.replicate=? AND r.metric_name=?",
            (result_ref, slot[0], slot[2], slot[3]),
        ).fetchone()
        if source is None:
            raise EvaluationConflictError("槽位无可重评的当前结果")
        prefix = f"experiment:{slot[0]}:{slot[1]}#r{slot[2]}:"
        if not source["producer_event_id"].startswith(prefix) or not source["snapshot_ref"]:
            raise EvaluationConflictError("槽位样本归属不符或快照已失效")
        if self._sample_id_blocked_by_tombstone(conn, source["sample_id"]):
            raise EvaluationDeletionConflictError("槽位样本已删除")
        job_id = uuid4().hex
        now = _iso()
        conn.execute(
            "INSERT INTO evaluation_jobs(job_id,sample_id,definition_id,definition_version,"
            "experiment_id,replicate,requested_by,idempotency_key,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (job_id, source["sample_id"], source["definition_id"], source["definition_version"],
             slot[0], slot[2], f"slot_rerun:{result_ref}", self._rerun_key(slot, revision, auth_id), now, now),
        )
        return job_id

    async def record_slot_result(
        self,
        experiment_id: str,
        case_id: str,
        replicate: int,
        metric: str,
        content_digest: str,
        result_ref: str,
        *,
        auth_request_id: str | None = None,
    ) -> Mapping[str, Any]:
        """落账侧槽位幂等判等（plan T5，spec 1）。

        - 无状态行：落账为该槽位首个 current（revision=0）；
        - 同槽位同摘要：幂等只生效一次（保留首个 current_result_ref，
          不改写既有行）；
        - 授权重跑待落（current 为空）：仅授权请求 ID 匹配的新修订投递
          成为新 current；旧修订/未授权投递一律忽略（不恢复 current）；
        - 同槽位异摘要（无待落授权）：EvaluationConflictError（冲突槽位，
          授权重跑前禁止覆盖）。

        content_digest 由调用方经 ``slot_content_digest`` 计算（语义字段
        规范序列化摘要，忽略传输标识与投递时间）。"""
        return await asyncio.to_thread(
            self._record_slot_result_sync,
            experiment_id,
            case_id,
            replicate,
            metric,
            content_digest,
            result_ref,
            auth_request_id,
        )

    def _record_slot_result_sync(
        self,
        experiment_id: str,
        case_id: str,
        replicate: int,
        metric: str,
        content_digest: str,
        result_ref: str,
        auth_request_id: str | None,
    ) -> Mapping[str, Any]:
        self._gate_slot_key_params(experiment_id, case_id, replicate, metric)
        if not isinstance(content_digest, str) or not content_digest.strip():
            raise ValueError("content_digest 必须为非空摘要字符串")
        if not isinstance(result_ref, str) or not result_ref.strip():
            raise ValueError("result_ref 必须为非空结果引用")
        key = (experiment_id, case_id, int(replicate), metric)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT revision, rerun_count, last_auth_request_id, "
                    "current_result_ref, content_digest "
                    "FROM evaluation_gate_slot_state "
                    "WHERE experiment_id = ? AND case_id = ? "
                    "AND replicate = ? AND metric = ?",
                    key,
                ).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO evaluation_gate_slot_state ("
                        "experiment_id, case_id, replicate, metric, "
                        "revision, rerun_count, last_auth_request_id, "
                        "current_result_ref, content_digest, updated_at) "
                        "VALUES (?, ?, ?, ?, 0, 0, NULL, ?, ?, ?)",
                        (
                            experiment_id, case_id, int(replicate), metric,
                            result_ref, content_digest, _iso(),
                        ),
                    )
                    conn.commit()
                    return {
                        "state": "recorded",
                        "revision": 0,
                        "rerun_count": 0,
                        "idempotent": False,
                    }
                if (
                    row["content_digest"] is not None
                    and row["content_digest"] == content_digest
                ):
                    # 同摘要：幂等，只生效一次，保留首个 current
                    conn.commit()
                    return {
                        "state": "idempotent",
                        "revision": int(row["revision"]),
                        "rerun_count": int(row["rerun_count"]),
                        "idempotent": True,
                        "current_result_ref": row["current_result_ref"],
                    }
                if row["current_result_ref"] is None:
                    # 授权重跑待落：仅授权请求匹配的新修订投递成为新 current；
                    # 旧修订/未授权投递不得恢复 current
                    if (
                        auth_request_id is not None
                        and auth_request_id == row["last_auth_request_id"]
                    ):
                        conn.execute(
                            "UPDATE evaluation_gate_slot_state SET "
                            "current_result_ref = ?, content_digest = ?, "
                            "updated_at = ? WHERE experiment_id = ? "
                            "AND case_id = ? AND replicate = ? AND metric = ?",
                            (
                                result_ref, content_digest, _iso(),
                                *key,
                            ),
                        )
                        conn.commit()
                        return {
                            "state": "recorded",
                            "revision": int(row["revision"]),
                            "rerun_count": int(row["rerun_count"]),
                            "idempotent": False,
                        }
                    conn.commit()
                    return {
                        "state": "superseded_ignored",
                        "revision": int(row["revision"]),
                        "rerun_count": int(row["rerun_count"]),
                        "idempotent": True,
                    }
                conn.rollback()
                raise EvaluationConflictError(
                    "槽位内容冲突（同槽位异内容投递，授权重跑前禁止覆盖）: "
                    f"experiment={experiment_id!r} case={case_id!r} "
                    f"replicate={int(replicate)} metric={metric!r} "
                    f"current_ref={row['current_result_ref']!r} "
                    f"current_digest={row['content_digest']!r} "
                    f"incoming_digest={content_digest!r}"
                )
            except Exception:
                conn.rollback()
                raise

    async def authorize_slot_rerun(
        self,
        experiment_id: str,
        case_id: str,
        replicate: int,
        metric: str,
        expected_revision: int,
        auth_request_id: str,
        *,
        rerun_limit: int,
        enqueue: bool = False,
    ) -> Mapping[str, Any]:
        """授权冲突槽位重跑（plan T5，spec 1）。

        条件 UPDATE（``WHERE revision = expected_revision AND
        rerun_count < rerun_limit``）在单写事务内原子递增修订号与重跑
        次数、写授权请求 ID 并清空 current（新修订未落前槽位按缺失）：

        - 同一 auth_request_id 重放：幂等返回首次授权结果，不再扣额度；
        - 重跑超限：EvaluationConflictError，原因码 slot_rerun_exhausted
          单列，额度不变；
        - 过期授权（预期旧修订已非 current）或并发落败：拒绝且不扣额度。
        """
        return await asyncio.to_thread(
            self._authorize_slot_rerun_sync,
            experiment_id,
            case_id,
            replicate,
            metric,
            expected_revision,
            auth_request_id,
            rerun_limit,
            enqueue,
        )

    def _authorize_slot_rerun_sync(
        self,
        experiment_id: str,
        case_id: str,
        replicate: int,
        metric: str,
        expected_revision: int,
        auth_request_id: str,
        rerun_limit: int,
        enqueue: bool = False,
    ) -> Mapping[str, Any]:
        self._gate_slot_key_params(experiment_id, case_id, replicate, metric)
        if isinstance(expected_revision, bool) or not isinstance(
            expected_revision, int
        ) or expected_revision < 0:
            raise ValueError(
                f"expected_revision 必须为非负整数: {expected_revision!r}"
            )
        if not isinstance(auth_request_id, str) or not auth_request_id.strip():
            raise ValueError("auth_request_id 必须为非空字符串")
        if isinstance(rerun_limit, bool) or not isinstance(rerun_limit, int) or (
            rerun_limit < 0
        ):
            raise ValueError(f"rerun_limit 必须为非负整数: {rerun_limit!r}")
        key = (experiment_id, case_id, int(replicate), metric)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT revision, rerun_count, last_auth_request_id, "
                    "current_result_ref FROM evaluation_gate_slot_state "
                    "WHERE experiment_id = ? AND case_id = ? "
                    "AND replicate = ? AND metric = ?",
                    key,
                ).fetchone()
                if row is None:
                    conn.rollback()
                    raise EvaluationNotFoundError(
                        "槽位状态不存在（无可授权重跑的冲突槽位）: "
                        f"experiment={experiment_id!r} case={case_id!r} "
                        f"replicate={int(replicate)} metric={metric!r}"
                    )
                if (
                    row["last_auth_request_id"] is not None
                    and row["last_auth_request_id"] == auth_request_id
                ):
                    existing = conn.execute(
                        "SELECT job_id FROM evaluation_jobs WHERE idempotency_key=?",
                        (self._rerun_key(key, row["revision"], auth_request_id),),
                    ).fetchone()
                    # 同一授权请求重放：幂等返回首次结果，不再扣额度
                    conn.commit()
                    return {
                        "authorized": True,
                        "idempotent": True,
                        "job_id": existing[0] if existing else None,
                        "auth_request_id": auth_request_id,
                        "revision": int(row["revision"]),
                        "rerun_count": int(row["rerun_count"]),
                        "current_result_ref": row["current_result_ref"],
                    }
                if int(row["rerun_count"]) >= rerun_limit:
                    conn.rollback()
                    raise EvaluationConflictError(
                        "slot_rerun_exhausted: 槽位重跑已达策略上限，"
                        "拒绝再次授权且不可放行 "
                        f"experiment={experiment_id!r} case={case_id!r} "
                        f"replicate={int(replicate)} metric={metric!r} "
                        f"rerun_count={int(row['rerun_count'])} "
                        f"limit={rerun_limit}"
                    )
                if int(row["revision"]) != int(expected_revision):
                    conn.rollback()
                    raise EvaluationConflictError(
                        "槽位授权过期（预期旧修订已非 current），拒绝且"
                        f"不扣额度: experiment={experiment_id!r} "
                        f"case={case_id!r} replicate={int(replicate)} "
                        f"metric={metric!r} expected={int(expected_revision)} "
                        f"current={int(row['revision'])}"
                    )
                job_id = self._enqueue_authorized_rerun(
                    conn, key, expected_revision + 1, auth_request_id, row["current_result_ref"]
                ) if enqueue else None
                cursor = conn.execute(
                    "UPDATE evaluation_gate_slot_state SET "
                    "revision = revision + 1, rerun_count = rerun_count + 1, "
                    "last_auth_request_id = ?, current_result_ref = NULL, "
                    "content_digest = NULL, updated_at = ? "
                    "WHERE experiment_id = ? AND case_id = ? "
                    "AND replicate = ? AND metric = ? "
                    "AND revision = ? AND rerun_count < ?",
                    (
                        auth_request_id, _iso(), *key,
                        int(expected_revision), rerun_limit,
                    ),
                )
                if cursor.rowcount != 1:
                    conn.rollback()
                    raise EvaluationConflictError(
                        "槽位授权条件更新落败（并发竞争）: "
                        f"experiment={experiment_id!r} case={case_id!r} "
                        f"replicate={int(replicate)} metric={metric!r} "
                        f"expected={int(expected_revision)}"
                    )
                conn.commit()
                return {
                    "authorized": True,
                    "idempotent": False,
                    "job_id": job_id,
                    "auth_request_id": auth_request_id,
                    "revision": int(row["revision"]) + 1,
                    "rerun_count": int(row["rerun_count"]) + 1,
                    "current_result_ref": None,
                }
            except Exception:
                conn.rollback()
                raise

    async def get_gate_slot_state(
        self, experiment_id: str, case_id: str, replicate: int, metric: str,
    ) -> Mapping[str, Any] | None:
        """按槽位坐标读取状态行；不存在返回 None。"""
        return await asyncio.to_thread(
            self._get_gate_slot_state_sync,
            experiment_id,
            case_id,
            replicate,
            metric,
        )

    def _get_gate_slot_state_sync(
        self, experiment_id: str, case_id: str, replicate: int, metric: str,
    ) -> Mapping[str, Any] | None:
        self._gate_slot_key_params(experiment_id, case_id, replicate, metric)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT experiment_id, case_id, replicate, metric, revision, "
                "rerun_count, last_auth_request_id, current_result_ref, "
                "content_digest, updated_at "
                "FROM evaluation_gate_slot_state "
                "WHERE experiment_id = ? AND case_id = ? "
                "AND replicate = ? AND metric = ?",
                (experiment_id, case_id, int(replicate), metric),
            ).fetchone()
        return _row_to_dict(row) if row is not None else None

    async def list_gate_slot_states(
        self, experiment_id: str
    ) -> list[Mapping[str, Any]]:
        """读取实验全部槽位状态行（门禁装配的槽位裁决依据）。"""
        if not isinstance(experiment_id, str) or not experiment_id.strip():
            raise ValueError("experiment_id 必须为非空字符串")
        return await asyncio.to_thread(
            self._list_gate_slot_states_sync, experiment_id
        )

    def _list_gate_slot_states_sync(
        self, experiment_id: str
    ) -> list[Mapping[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT experiment_id, case_id, replicate, metric, revision, "
                "rerun_count, last_auth_request_id, current_result_ref, "
                "content_digest, updated_at "
                "FROM evaluation_gate_slot_state "
                "WHERE experiment_id = ? "
                "ORDER BY case_id, replicate, metric",
                (experiment_id,),
            ).fetchall()
        return [_row_to_dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Business failure terminal records (plan T6, spec 1)
    # ------------------------------------------------------------------

    async def record_business_terminal(
        self,
        experiment_id: str,
        item_id: str,
        terminal_status: str,
        basis_ref: str,
        source: str,
    ) -> Mapping[str, Any]:
        """落账已核实业务判负终态（plan T6，spec 1）。

        复用任务终态 reconciler（evaluation_task_terminal 三态判定）的
        判定产物：terminal_status 为判定所依据的任务终态，basis_ref 为
        终态判定产物/证据引用，source 为判定来源（如 task_terminal）。

        - 无记录：落账为该实验+item 的首个判负终态；
        - 同 experiment+item 同内容（终态/依据引用/来源全等）：幂等，
          保留既有记录，不改写；
        - 任一字段不同：EvaluationConflictError（判负终态是一次性权威
          记录，冲突禁止覆盖）。
        """
        return await asyncio.to_thread(
            self._record_business_terminal_sync,
            experiment_id,
            item_id,
            terminal_status,
            basis_ref,
            source,
        )

    def _record_business_terminal_sync(
        self,
        experiment_id: str,
        item_id: str,
        terminal_status: str,
        basis_ref: str,
        source: str,
    ) -> Mapping[str, Any]:
        for key, value in (
            ("experiment_id", experiment_id),
            ("item_id", item_id),
            ("terminal_status", terminal_status),
            ("basis_ref", basis_ref),
            ("source", source),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"业务判负终态 {key} 必须为非空字符串")
        key = (experiment_id, item_id)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT terminal_status, basis_ref, source "
                    "FROM evaluation_business_terminal "
                    "WHERE experiment_id = ? AND item_id = ?",
                    key,
                ).fetchone()
                if row is not None:
                    same = (
                        row["terminal_status"] == terminal_status
                        and row["basis_ref"] == basis_ref
                        and row["source"] == source
                    )
                    if same:
                        conn.commit()
                        return {
                            "state": "idempotent",
                            "idempotent": True,
                        }
                    conn.rollback()
                    raise EvaluationConflictError(
                        "业务判负终态冲突（同实验+item 异内容，判负终态是"
                        "一次性权威记录，禁止覆盖）: "
                        f"experiment={experiment_id!r} item={item_id!r} "
                        f"current=(terminal_status={row['terminal_status']!r}, "
                        f"basis_ref={row['basis_ref']!r}, "
                        f"source={row['source']!r}) "
                        f"incoming=(terminal_status={terminal_status!r}, "
                        f"basis_ref={basis_ref!r}, source={source!r})"
                    )
                now = _iso()
                conn.execute(
                    "INSERT INTO evaluation_business_terminal ("
                    "experiment_id, item_id, terminal_status, basis_ref, "
                    "source, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        experiment_id, item_id, terminal_status, basis_ref,
                        source, now, now,
                    ),
                )
                conn.commit()
                return {"state": "recorded", "idempotent": False}
            except Exception:
                conn.rollback()
                raise

    async def list_business_terminals(
        self, experiment_id: str
    ) -> list[Mapping[str, Any]]:
        """读取实验全部业务判负终态记录（门禁装配并入槽位计分的依据）。"""
        if not isinstance(experiment_id, str) or not experiment_id.strip():
            raise ValueError("experiment_id 必须为非空字符串")
        return await asyncio.to_thread(
            self._list_business_terminals_sync, experiment_id
        )

    def _list_business_terminals_sync(
        self, experiment_id: str
    ) -> list[Mapping[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT experiment_id, item_id, terminal_status, basis_ref, "
                "source, created_at, updated_at "
                "FROM evaluation_business_terminal "
                "WHERE experiment_id = ? "
                "ORDER BY item_id",
                (experiment_id,),
            ).fetchall()
        return [_row_to_dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Calibration reports (plan T8, spec 10)
    # ------------------------------------------------------------------

    async def save_calibration_report(self, report: Mapping[str, Any]) -> str:
        """持久化校准报告（同 cache_key 重算覆盖，最新结果权威；缓存键
        含 definition hash 与两个数据集 hash，任一变化即新行，历史报告
        保留作审计轨迹）。"""
        return await asyncio.to_thread(self._save_calibration_report_sync, report)

    def _save_calibration_report_sync(
        self, report: Mapping[str, Any]
    ) -> str:
        cache_key = report["cache_key"]
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO evaluation_calibrations "
                    "(cache_key, metric_name, definition_id, definition_hash, "
                    "status, report_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        cache_key,
                        report["metric_name"],
                        report["definition_id"],
                        report["definition_hash"],
                        report["status"],
                        _json_dumps(dict(report)),
                        report.get("created_at") or _iso(),
                    ),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return cache_key

    async def get_calibration_report(self, cache_key: str) -> Mapping[str, Any]:
        """按缓存键读取校准报告（返回完整报告映射）；无记录或账本内
        report_json 损坏不可解析均抛 EvaluationNotFoundError（调用方
        视为缓存未命中 = 校准失效/未执行，重算覆盖）。"""
        return await asyncio.to_thread(self._get_calibration_report_sync, cache_key)

    def _get_calibration_report_sync(self, cache_key: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT report_json FROM evaluation_calibrations "
                "WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
        if row is None:
            raise EvaluationNotFoundError(
                f"calibration report not found: cache_key={cache_key}"
            )
        try:
            return json.loads(row["report_json"])
        except (json.JSONDecodeError, TypeError) as exc:
            # 损坏缓存视为未命中（log + 抛未找到）——绝不永久阻断重校准
            logger.warning(
                "corrupt calibration report_json treated as cache miss: "
                "cache_key=%s: %s",
                cache_key,
                exc,
            )
            raise EvaluationNotFoundError(
                f"corrupt calibration report (treated as cache miss): "
                f"cache_key={cache_key}"
            ) from exc

    async def get_latest_calibration_report(
        self, definition_id: str, definition_hash: str
    ) -> Mapping[str, Any] | None:
        """按 (definition_id, definition_hash) 取最新校准报告；无记录或
        账本内 report_json 损坏不可解析均返回 None（损坏 = 未校准）。"""
        return await asyncio.to_thread(
            self._get_latest_calibration_report_sync,
            definition_id,
            definition_hash,
        )

    def _get_latest_calibration_report_sync(
        self, definition_id: str, definition_hash: str
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT report_json FROM evaluation_calibrations "
                "WHERE definition_id = ? AND definition_hash = ? "
                "ORDER BY created_at DESC, cache_key DESC LIMIT 1",
                (definition_id, definition_hash),
            ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["report_json"])
        except (json.JSONDecodeError, TypeError) as exc:
            logger.warning(
                "corrupt calibration report_json treated as no report: "
                "definition_id=%s: %s",
                definition_id,
                exc,
            )
            return None

    async def calibration_status(
        self, definition_id: str, definition_hash: str
    ) -> str:
        """definition 的校准状态："passed" / "advisory"。

        无报告（未校准）、definition hash 变化（缓存键失效）、记录损坏
        或状态字段缺失/非法一律 "advisory"——未校准指标仅 advisory，
        必需门禁不得 pass（spec 10）；fail-safe，绝不因坏行放行。"""
        latest = await self.get_latest_calibration_report(
            definition_id, definition_hash
        )
        if isinstance(latest, Mapping) and latest.get("status") == "passed":
            return "passed"
        return "advisory"

    # ------------------------------------------------------------------
    # Deliveries
    # ------------------------------------------------------------------

    def _insert_delivery(
        self,
        conn: sqlite3.Connection,
        delivery: Mapping[str, Any],
        result_id: str,
        now: str,
    ) -> str:
        delivery_id = delivery.get("delivery_id") or uuid4().hex
        payload = delivery.get("payload")
        payload_hash = delivery.get("payload_hash") or (
            _hash_mapping({"payload": payload}) if payload is not None else ""
        )
        conn.execute(
            "INSERT INTO evaluation_deliveries (delivery_id, result_id, sink, "
            "projection_version, external_id, status, attempt_count, "
            "next_retry_at, last_error_type, payload_hash, lease_owner, "
            "lease_token, lease_expiry, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                delivery_id,
                result_id,
                delivery["sink"],
                delivery["projection_version"],
                delivery.get("external_id"),
                delivery.get("status") or "pending",
                int(delivery.get("attempt_count") or 0),
                delivery.get("next_retry_at"),
                delivery.get("last_error_type"),
                payload_hash,
                delivery.get("lease_owner"),
                delivery.get("lease_token"),
                delivery.get("lease_expiry"),
                now,
                now,
            ),
        )
        return delivery_id

    async def get_delivery(self, delivery_id: str) -> Mapping[str, Any]:
        return await asyncio.to_thread(self._get_delivery_sync, delivery_id)

    def _get_delivery_sync(self, delivery_id: str) -> Mapping[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM evaluation_deliveries WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
        if row is None:
            raise EvaluationNotFoundError(f"delivery not found: {delivery_id}")
        return _row_to_dict(row)

    async def list_deliveries(
        self, result_id: str | None = None
    ) -> list[Mapping[str, Any]]:
        return await asyncio.to_thread(self._list_deliveries_sync, result_id)

    def _list_deliveries_sync(
        self, result_id: str | None
    ) -> list[Mapping[str, Any]]:
        sql = "SELECT * FROM evaluation_deliveries"
        params: list[Any] = []
        if result_id is not None:
            sql += " WHERE result_id = ?"
            params.append(result_id)
        sql += " ORDER BY created_at, delivery_id"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_dict(row) for row in rows]

    async def record_delivery_transition(
        self,
        delivery_id: str,
        target_status: str,
        *,
        external_id: str | None = None,
        error_type: str | None = None,
        next_retry_at: str | None = None,
        lease_token: str | None = None,
        now: datetime | None = None,
    ) -> Mapping[str, Any]:
        """投递状态迁移：经 domain ``transition_delivery_status`` 校验，
        非法迁移抛 IllegalEvaluationTransition 且不落任何变更。

        ``lease_token`` 提供时执行 CAS（WHERE lease_token = ?）：投递已被
        其他 worker 重领（token 漂移）时抛 EvaluationConflictError，陈旧
        worker 不得迁移重领后的投递；传 None 表示不带 CAS（管理员操作
        disable/enable/replay 等无租约路径）。

        字段语义（T16/T18 消费注意）：
        - external_id / lease_token 用 COALESCE：传 None 表示保留原值；
        - last_error_type / next_retry_at 无条件覆盖：传 None 即清空；
        - attempt_count 记录的是状态迁移次数，不是投递网络重试次数；
          如需真实重试计数，消费方（T16/T18）需另行拆分计数或在 delivery
          行为上扩展（已在 plan T3 证据行备案）。
        """
        return await asyncio.to_thread(
            self._record_delivery_transition_sync,
            delivery_id,
            target_status,
            external_id,
            error_type,
            next_retry_at,
            lease_token,
            now,
        )

    def _record_delivery_transition_sync(
        self,
        delivery_id: str,
        target_status: str,
        external_id: str | None,
        error_type: str | None,
        next_retry_at: str | None,
        lease_token: str | None,
        now: datetime | None,
    ) -> Mapping[str, Any]:
        now_str = _iso(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT status FROM evaluation_deliveries "
                    "WHERE delivery_id = ?",
                    (delivery_id,),
                ).fetchone()
                if row is None:
                    raise EvaluationNotFoundError(
                        f"delivery not found: {delivery_id}"
                    )
                new_status = transition_delivery_status(
                    row["status"], target_status
                ).value
                # T18 删除传播门禁（ACK 后复核 tombstone）：发送中删除的
                # 投递不得转 verified——改判 unlinked 隔离上报（结果不再
                # 作为正式投影；已发送内容按预登记 external_id 走外部删除
                # 任务），并标注删除原因供审计
                if new_status == "verified" and self._delivery_blocked_by_tombstone(
                    conn, delivery_id
                ):
                    new_status = "unlinked"
                    error_type = "subject_deleted"
                # lease_token CAS：提供 token 时限定仍持有租约的 worker
                # 才能迁移（陈旧 worker 对已重领投递的写入被拒绝）
                lease_clause = ""
                if lease_token is not None:
                    lease_clause = " AND lease_token = ?"
                cursor = conn.execute(
                    "UPDATE evaluation_deliveries SET status = ?, "
                    "external_id = COALESCE(?, external_id), "
                    "last_error_type = ?, next_retry_at = ?, "
                    "attempt_count = attempt_count + 1, "
                    "lease_token = COALESCE(?, lease_token), updated_at = ? "
                    "WHERE delivery_id = ?" + lease_clause,
                    (
                        new_status,
                        external_id,
                        error_type,
                        next_retry_at,
                        lease_token,
                        now_str,
                        delivery_id,
                        *([lease_token] if lease_token is not None else []),
                    ),
                )
                if cursor.rowcount != 1:
                    conn.rollback()
                    raise EvaluationConflictError(
                        "delivery lease_token CAS 失败（已被重领或状态"
                        f"漂移）: {delivery_id}"
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return self._get_delivery_sync(delivery_id)

    # ------------------------------------------------------------------
    # T9 delivery scheduling: claim/lease + frozen payload + retry
    # ------------------------------------------------------------------

    async def claim_next_delivery(
        self,
        claimant: str,
        lease_seconds: int = 300,
        *,
        sinks: Sequence[str] | None = None,
        reclaim_accepted_sinks: Sequence[str] | None = None,
        now: datetime | None = None,
    ) -> Mapping[str, Any] | None:
        """CAS 领取一条到期可投递的 delivery（BEGIN IMMEDIATE 串行化）。

        可领取：pending 且（无租约或租约已过期）且无未到期的 next_retry_at，
        或 retry_wait 且 next_retry_at 已到期（领取时经状态机迁移回
        pending，清空 next_retry_at），或 accepted 且租约已过期（回读
        窗口内崩溃/租约丢失：经状态机 accepted -> retry_wait(即期) ->
        pending，复用冻结 payload 重投——仅 ``reclaim_accepted_sinks`` 内的
        sink；24 项三方审阅 #11：无回读能力 sink（OTel）的 accepted 是
        投递成功终态，重领会让成功投递周期性重发、队列永不收敛）。
        ``sinks`` 限定可领取的 sink 名
        （未注册适配器的 sink 保持 pending：OTel 投递语义独立，SDK
        enqueue 不由本 store 记 delivered/verified）。返回 dict 含最新
        lease_token；无可领取 delivery 返回 None。
        """
        return await asyncio.to_thread(
            self._claim_next_delivery_sync, claimant, lease_seconds, sinks,
            reclaim_accepted_sinks, now,
        )

    def _claim_next_delivery_sync(
        self,
        claimant: str,
        lease_seconds: int,
        sinks: Sequence[str] | None,
        reclaim_accepted_sinks: Sequence[str] | None,
        now: datetime | None,
    ) -> Mapping[str, Any] | None:
        now_dt = now or _utcnow()
        now_str = _iso(now_dt)
        expiry_str = _iso(now_dt + timedelta(seconds=lease_seconds))
        lease_token = uuid4().hex
        sink_filter = ""
        if sinks:
            sink_filter = (
                f" AND sink IN ({', '.join('?' for _ in sinks)})"
            )
        # accepted 重领仅限可回读 sink（24 项三方审阅 #11）：无回读
        # sink（OTel）的 accepted 是成功终态，租约过期不得重发
        accepted_branch = ""
        reclaim_accepted: tuple[str, ...] = tuple(reclaim_accepted_sinks or ())
        if reclaim_accepted:
            accepted_branch = (
                "  OR (status = 'accepted' "
                "      AND lease_expiry IS NOT NULL AND lease_expiry <= ?"
                "      AND sink IN ("
                + ", ".join("?" for _ in reclaim_accepted)
                + "))"
            )
        sql = (
            "SELECT * FROM evaluation_deliveries WHERE ("
            "  (status = 'pending' "
            "   AND (next_retry_at IS NULL OR next_retry_at <= ?) "
            "   AND (lease_expiry IS NULL OR lease_expiry <= ?))"
            "  OR (status = 'retry_wait' "
            "      AND next_retry_at IS NOT NULL AND next_retry_at <= ?)"
            + accepted_branch +
            ")" + sink_filter + " ORDER BY created_at, delivery_id LIMIT 100"
        )
        # 占位符顺序：pending 分支两个 now 比较 + retry_wait 一个 +
        # accepted 分支（now + 可重领 sink 名单），再接 sink 过滤参数
        params = [now_str, now_str, now_str]
        if reclaim_accepted:
            params.append(now_str)
            params.extend(reclaim_accepted)
        if sinks:
            params.extend(sinks)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for row in conn.execute(sql, params).fetchall():
                # T18 删除传播门禁（发布前复核 tombstone）：已删主体的
                # 投递不可领取（pending/retry_wait/accepted 过期恢复路径
                # 一律跳过，不得重发）
                if self._delivery_blocked_by_tombstone(conn, row["delivery_id"]):
                    continue
                if self._claim_delivery_row(
                    conn,
                    row,
                    claimant=claimant,
                    lease_token=lease_token,
                    expiry_str=expiry_str,
                    now_str=now_str,
                ):
                    conn.commit()
                    claimed = _row_to_dict(row)
                    if row["status"] in ("retry_wait", "accepted"):
                        # 领取即迁移：retry_wait/accepted -> pending
                        claimed["status"] = EvaluationDeliveryStatus.pending.value
                        claimed["next_retry_at"] = None
                    claimed.update(
                        lease_owner=claimant,
                        lease_token=lease_token,
                        lease_expiry=expiry_str,
                    )
                    return claimed
            conn.commit()
        return None

    @staticmethod
    def _claim_delivery_row(
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        claimant: str,
        lease_token: str,
        expiry_str: str,
        now_str: str,
    ) -> bool:
        """单行 CAS 收租（SELECT 候选与 UPDATE 同在 BEGIN IMMEDIATE 内）。
        retry_wait/accepted 先经状态机迁移回 pending（即期），pending 直
        接收租；返回是否抢占成功（并发 claimer 只有一个赢家）。"""
        delivery_id = row["delivery_id"]
        status = row["status"]
        if status == "retry_wait":
            # retry_wait -> pending（经状态机校验），清空退避时间
            updated = conn.execute(
                "UPDATE evaluation_deliveries SET status = ?, "
                "next_retry_at = NULL, lease_owner = ?, "
                "lease_token = ?, lease_expiry = ?, updated_at = ? "
                "WHERE delivery_id = ? AND status = 'retry_wait' "
                "AND next_retry_at <= ?",
                (
                    EvaluationDeliveryStatus.pending.value,
                    claimant,
                    lease_token,
                    expiry_str,
                    now_str,
                    delivery_id,
                    now_str,
                ),
            ).rowcount
        elif status == "accepted":
            # accepted 且租约过期（回读窗口内崩溃/租约丢失）：
            # 经状态机 accepted -> retry_wait（即期）-> pending，
            # 复用冻结 payload 重投（spec 13 恢复路径；不加计
            # retry_count——这不是一次网络失败）
            transition_delivery_status(
                status, EvaluationDeliveryStatus.retry_wait
            )
            updated = conn.execute(
                "UPDATE evaluation_deliveries SET status = ?, "
                "last_error_type = 'verify_pending', "
                "next_retry_at = ?, lease_owner = ?, "
                "lease_token = ?, lease_expiry = ?, updated_at = ? "
                "WHERE delivery_id = ? AND status = 'accepted' "
                "AND lease_expiry <= ?",
                (
                    EvaluationDeliveryStatus.pending.value,
                    now_str,
                    claimant,
                    lease_token,
                    expiry_str,
                    now_str,
                    delivery_id,
                    now_str,
                ),
            ).rowcount
        else:
            # pending 直接收租（无状态迁移）；CAS 限定租约空闲，
            # 并发 claimer 只有一个赢家
            updated = conn.execute(
                "UPDATE evaluation_deliveries SET "
                "lease_owner = ?, lease_token = ?, lease_expiry = ?, "
                "updated_at = ? WHERE delivery_id = ? "
                "AND status = 'pending' "
                "AND (lease_expiry IS NULL OR lease_expiry <= ?)",
                (
                    claimant,
                    lease_token,
                    expiry_str,
                    now_str,
                    delivery_id,
                    now_str,
                ),
            ).rowcount
        return updated == 1

    async def freeze_delivery_payload(
        self,
        delivery_id: str,
        *,
        external_id: str,
        payload: Mapping[str, Any],
        now: datetime | None = None,
    ) -> Mapping[str, Any]:
        """发送前冻结 payload（先登记再发送，spec 13）：持久化
        payload_json（canonical JSON 文本）与 payload_hash 并登记
        external_id。

        幂等：已冻结且 external_id/payload_hash 一致时返回原行；已冻结但
        内容不一致抛 EvaluationConflictError（冻结不可变——同 ID 同
        payload 重试是合同，冻结后禁止改写）。"""
        return await asyncio.to_thread(
            self._freeze_delivery_payload_sync,
            delivery_id,
            external_id,
            dict(payload),
            now,
        )

    def _freeze_delivery_payload_sync(
        self,
        delivery_id: str,
        external_id: str,
        payload: dict[str, Any],
        now: datetime | None,
    ) -> Mapping[str, Any]:
        payload_json = canonical_json_bytes(payload).decode("utf-8")
        payload_hash = hashlib.sha256(
            canonical_json_bytes(payload)
        ).hexdigest()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT external_id, payload_hash, payload_json "
                    "FROM evaluation_deliveries WHERE delivery_id = ?",
                    (delivery_id,),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    raise EvaluationNotFoundError(
                        f"delivery not found: {delivery_id}"
                    )
                # T18 删除传播门禁（发布前复核 tombstone）：已删主体禁止
                # 新发送（先登记再发送的冻结窗口被 tombstone 截断）
                if self._delivery_blocked_by_tombstone(conn, delivery_id):
                    conn.rollback()
                    raise EvaluationDeletionConflictError(
                        "delivery 主体已删除，禁止新发送: "
                        f"delivery_id={delivery_id}"
                    )
                if row["payload_json"] is not None:
                    if (
                        row["external_id"] == external_id
                        and row["payload_hash"] == payload_hash
                    ):
                        conn.commit()
                        return self._get_delivery_sync(delivery_id)
                    conn.rollback()
                    raise EvaluationConflictError(
                        "delivery frozen payload 冲突（冻结不可变）: "
                        f"{delivery_id}"
                    )
                conn.execute(
                    "UPDATE evaluation_deliveries SET payload_json = ?, "
                    "payload_hash = ?, external_id = ?, updated_at = ? "
                    "WHERE delivery_id = ?",
                    (
                        payload_json,
                        payload_hash,
                        external_id,
                        _iso(now),
                        delivery_id,
                    ),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return self._get_delivery_sync(delivery_id)

    async def schedule_delivery_retry(
        self,
        delivery_id: str,
        *,
        error_type: str,
        next_retry_at: datetime,
        lease_token: str | None = None,
        now: datetime | None = None,
    ) -> Mapping[str, Any]:
        """记录一次退避重试：状态 -> retry_wait（经状态机校验）、登记
        last_error_type 与 next_retry_at、retry_count += 1（真实网络重试
        计数，退避指数与 24h dead-letter 窗口的依据；attempt_count 是状态
        迁移次数，不用于退避计算）。``lease_token`` 提供时执行 CAS：投递
        已被其他 worker 重领时抛 EvaluationConflictError（陈旧 worker 的
        重试调度被拒绝）。"""
        return await asyncio.to_thread(
            self._schedule_delivery_retry_sync,
            delivery_id,
            error_type,
            next_retry_at,
            lease_token,
            now,
        )

    def _schedule_delivery_retry_sync(
        self,
        delivery_id: str,
        error_type: str,
        next_retry_at: datetime,
        lease_token: str | None,
        now: datetime | None,
    ) -> Mapping[str, Any]:
        now_str = _iso(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT status FROM evaluation_deliveries "
                    "WHERE delivery_id = ?",
                    (delivery_id,),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    raise EvaluationNotFoundError(
                        f"delivery not found: {delivery_id}"
                    )
                new_status = transition_delivery_status(
                    row["status"], EvaluationDeliveryStatus.retry_wait
                ).value
                lease_clause = ""
                if lease_token is not None:
                    lease_clause = " AND lease_token = ?"
                cursor = conn.execute(
                    "UPDATE evaluation_deliveries SET status = ?, "
                    "last_error_type = ?, next_retry_at = ?, "
                    "retry_count = retry_count + 1, updated_at = ? "
                    "WHERE delivery_id = ?" + lease_clause,
                    (
                        new_status,
                        error_type,
                        _iso(next_retry_at),
                        now_str,
                        delivery_id,
                        *([lease_token] if lease_token is not None else []),
                    ),
                )
                if cursor.rowcount != 1:
                    conn.rollback()
                    raise EvaluationConflictError(
                        "delivery lease_token CAS 失败（已被重领或状态"
                        f"漂移）: {delivery_id}"
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return self._get_delivery_sync(delivery_id)

    # ------------------------------------------------------------------
    # Feedback
    # ------------------------------------------------------------------

    async def save_feedback(self, feedback: Mapping[str, Any]) -> str:
        """持久化单条 feedback 行。

        ``revision`` 缺省时的 MAX+1 回退仅供直接调用方（测试/运维脚本）
        使用；服务层正常路径必须携带显式 ``revision`` 并使用
        ``save_feedback_with_result`` 单事务提交，本方法仅作为幂等重放
        崩溃恢复路径的组成部分。
        """
        return await asyncio.to_thread(self._save_feedback_sync, feedback)

    def _save_feedback_sync(self, feedback: Mapping[str, Any]) -> str:
        now = _iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                feedback_id, _revision = self._insert_feedback(conn, feedback, now)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return feedback_id

    async def save_feedback_with_result(
        self,
        feedback: Mapping[str, Any],
        result: Mapping[str, Any],
        deliveries: Sequence[Mapping[str, Any]] = (),
        *,
        expected_revision: int | None = None,
    ) -> tuple[str, str]:
        """feedback 行 + human result 行 + sink deliveries 单事务提交
        （spec 6.3/145 同事务语义：结果与各 sink delivery 同事务）。

        服务层正常路径使用本方法，关闭"feedback 已落库、result 未落库"的
        双写窗口；任一行失败整体回滚。``feedback`` 必须携带显式
        ``revision``（本方法无 MAX+1 回退）；``result`` 无需携带
        feedback_id（由本方法注入刚插入的 feedback_id）。``deliveries``
        为人评 result 的投递登记（T22：每个 result 都有 sink 投递，无
        真实身份的 unlinked 判定延迟到投递 worker 投影时落）。

        ``expected_revision`` 提供时在 BEGIN IMMEDIATE 写事务内对完整
        线程（七元组线程身份）执行 ``expected == MAX(revision)`` CAS 复查
        （spec 4.4 / plan Task 6 S4：同事务 CAS，唯一索引与降级非唯一索引
        统一生效——降级库上唯一索引不在，仅靠本复查禁止同线程重复
        revision）；不一致抛 EvaluationConflictError。None 时保持现状
        （显式 revision 直插，不做事务内 CAS）。
        """
        return await asyncio.to_thread(
            self._save_feedback_with_result_sync,
            dict(feedback),
            dict(result),
            list(deliveries),
            expected_revision,
        )

    def _save_feedback_with_result_sync(
        self,
        feedback: dict[str, Any],
        result: dict[str, Any],
        deliveries: list[Mapping[str, Any]],
        expected_revision: int | None = None,
    ) -> tuple[str, str]:
        if feedback.get("revision") is None:
            raise ValueError("save_feedback_with_result 需要显式 revision")
        now = _iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                feedback_id, _revision = self._insert_feedback(
                    conn, feedback, now, expected_revision=expected_revision
                )
                result_payload = dict(result)
                result_payload["feedback_id"] = feedback_id
                result_id = self._insert_result(conn, result_payload, now)
                for delivery in deliveries:
                    self._insert_delivery(conn, delivery, result_id, now)
                conn.commit()
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                if "UNIQUE constraint" in str(exc):
                    raise EvaluationConflictError(
                        f"feedback/result 唯一约束冲突（单事务整体回滚）: {exc}"
                    ) from exc
                raise
            except Exception:
                conn.rollback()
                raise
        return feedback_id, result_id

    @staticmethod
    def _thread_revision_max(
        conn: sqlite3.Connection,
        actor_ref: str,
        target: Mapping[str, Any],
        definition_id: str,
        definition_version: str,
    ) -> int:
        """完整线程（七元组线程身份）的当前 MAX(revision)，无线程行为 0。

        revision 自增与事务内 CAS 复查共用同一实现（spec 4.4：唯一索引与
        降级非唯一索引统一生效，禁止两份手工拷贝导致口径分叉）。"""
        row = conn.execute(
            "SELECT MAX(revision) FROM evaluation_feedback "
            "WHERE actor_ref = ? AND target_service = ? "
            "AND target_kind = ? AND target_subject_id = ? "
            "AND target_subject_revision = ? AND definition_id = ? "
            "AND definition_version = ?",
            (
                actor_ref,
                target.get("service") or "",
                target.get("kind") or "",
                target.get("subject_id") or "",
                target.get("subject_revision") or "",
                definition_id,
                definition_version,
            ),
        ).fetchone()
        return int(row[0] or 0)

    def _insert_feedback(
        self,
        conn: sqlite3.Connection,
        feedback: Mapping[str, Any],
        now: str,
        expected_revision: int | None = None,
    ) -> tuple[str, int]:
        """在给定连接上插入 feedback 行，返回 (feedback_id, revision)。

        revision 缺省时按线程 MAX+1 回退（仅直接调用方）；UNIQUE 冲突映射
        EvaluationConflictError 并区分两类语义：feedback_id PK 冲突 =
        request-key 幂等键已绑定不同 payload（服务层映射 409），revision
        唯一冲突 = 同线程并发修订竞态。

        ``expected_revision`` 提供时在当前写事务（调用方 BEGIN IMMEDIATE）
        内对完整线程执行 ``expected == MAX(revision)`` CAS 复查，不一致抛
        EvaluationConflictError（降级非唯一索引库上唯一索引不在，该复查
        是禁止同线程重复 revision 的权威防线）。
        """
        actor_ref = feedback.get("actor_ref")
        definition_id = feedback.get("definition_id")
        if not actor_ref or not definition_id:
            raise ValueError("feedback 需要 actor_ref 与 definition_id")
        target = feedback.get("target") or {}
        # T18/Mi3 迟到人评门禁：目标主体已被删除 tombstone 封禁时拒绝
        # 新反馈（与会话删除级联的收敛语义一致：已删主体不得再累积新内容）
        if self._subject_blocked_by_tombstone(
            conn,
            target.get("kind") or "",
            target.get("subject_id") or "",
            target.get("subject_revision") or "",
        ):
            raise EvaluationDeletionConflictError(
                "feedback 目标主体已删除，拒绝迟到人评: "
                f"kind={target.get('kind')!r} "
                f"subject_id={target.get('subject_id')!r}"
            )
        # value 允许 False/0/"" 等假值（如 feedback.helpful 的否定反馈），
        # 仅 None 视为缺省，禁止 `value or {}` 把假值吞成空对象（T5 修正）
        value_payload = feedback.get("value")
        definition_version = feedback.get("definition_version") or ""
        if expected_revision is not None:
            # 事务内 CAS 复查（spec 4.4 / plan Task 6 S4）：expected ==
            # MAX(revision) 对唯一索引与降级非唯一索引统一生效；调用方
            # BEGIN IMMEDIATE 已串行化写者，本读在写事务内不受并发干扰
            current = self._thread_revision_max(
                conn, actor_ref, target, definition_id, definition_version
            )
            if int(expected_revision) != current:
                raise EvaluationConflictError(
                    "feedback revision 事务内 CAS 复查失败（同线程并发修订"
                    f"竞态，请重载后重试）: {actor_ref}@{definition_id} "
                    f"expected={expected_revision} current={current}"
                )
        revision = feedback.get("revision")
        if revision is None:
            # 同完整线程（七元组，v8 起含 target_subject_revision 与
            # definition_version）递增 revision（人评修订新建行）。
            revision = (
                self._thread_revision_max(
                    conn, actor_ref, target, definition_id, definition_version
                )
                + 1
            )
        supersedes_id = feedback.get("supersedes_id")
        if supersedes_id:
            # v8 写入门禁：supersedes 只允许同线程（七元组线程身份一致），
            # 跨线程取代拒绝（账本线程历史不得交叉串联）
            self._ensure_supersedes_same_thread(
                conn, feedback, target, actor_ref, definition_id, supersedes_id
            )
        feedback_id = feedback.get("feedback_id") or uuid4().hex
        try:
            conn.execute(
                "INSERT INTO evaluation_feedback (feedback_id, actor_ref, "
                "definition_id, definition_version, target_service, "
                "target_kind, target_subject_id, target_subject_revision, "
                "target_json, value_json, comment_ref, revision, "
                "supersedes_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    feedback_id,
                    actor_ref,
                    definition_id,
                    feedback.get("definition_version") or "",
                    target.get("service") or "",
                    target.get("kind") or "",
                    target.get("subject_id") or "",
                    target.get("subject_revision") or "",
                    _json_dumps(target),
                    _json_dumps(
                        value_payload if value_payload is not None else {}
                    ),
                    feedback.get("comment_ref"),
                    int(revision),
                    feedback.get("supersedes_id"),
                    now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            if "UNIQUE constraint" in str(exc):
                if "feedback_id" in str(exc):
                    detail = (
                        "feedback_id 冲突（request-key 幂等键已绑定不同 "
                        "payload，或并发同 key 提交竞态）"
                    )
                else:
                    detail = (
                        "feedback revision 冲突（同 actor/target/definition/"
                        "revision 唯一）"
                    )
                raise EvaluationConflictError(
                    f"{detail}: {actor_ref}@{definition_id} "
                    f"revision={revision}: {exc}"
                ) from exc
            raise
        return feedback_id, int(revision)

    @staticmethod
    def _ensure_supersedes_same_thread(
        conn: sqlite3.Connection,
        feedback: Mapping[str, Any],
        target: Mapping[str, Any],
        actor_ref: Any,
        definition_id: Any,
        supersedes_id: str,
    ) -> None:
        """v8 写入门禁：supersedes 只允许同线程（七元组线程身份一致）。

        被取代行与新行必须同属 (actor_ref, target_service, target_kind,
        target_subject_id, target_subject_revision, definition_id,
        definition_version) 线程；跨线程取代抛 EvaluationConflictError。
        被取代行不存在时沿用账本容错语义（不强制外键，放行）。"""
        row = conn.execute(
            "SELECT actor_ref, target_service, target_kind, "
            "target_subject_id, target_subject_revision, definition_id, "
            "definition_version FROM evaluation_feedback "
            "WHERE feedback_id = ?",
            (supersedes_id,),
        ).fetchone()
        if row is None:
            return
        expected = (
            actor_ref,
            target.get("service") or "",
            target.get("kind") or "",
            target.get("subject_id") or "",
            target.get("subject_revision") or "",
            definition_id,
            feedback.get("definition_version") or "",
        )
        actual = (
            row["actor_ref"],
            row["target_service"],
            row["target_kind"],
            row["target_subject_id"],
            row["target_subject_revision"],
            row["definition_id"],
            row["definition_version"],
        )
        if actual != expected:
            raise EvaluationConflictError(
                "supersedes 跨线程拒绝（被取代行与新行线程身份不一致）: "
                f"supersedes_id={supersedes_id} "
                f"actor_ref={expected[0]!r} definition_id={expected[5]!r} "
                f"definition_version={expected[6]!r}"
            )

    @staticmethod
    def _row_to_feedback(row: sqlite3.Row) -> dict[str, Any]:
        feedback = _row_to_dict(row)
        feedback["target"] = _json_loads(feedback.pop("target_json"), {})
        feedback["value"] = _json_loads(feedback.pop("value_json"), {})
        return feedback

    async def get_feedback(self, feedback_id: str) -> Mapping[str, Any]:
        return await asyncio.to_thread(self._get_feedback_sync, feedback_id)

    def _get_feedback_sync(self, feedback_id: str) -> Mapping[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM evaluation_feedback WHERE feedback_id = ?",
                (feedback_id,),
            ).fetchone()
        if row is None:
            raise EvaluationNotFoundError(f"feedback not found: {feedback_id}")
        return self._row_to_feedback(row)

    async def list_current_feedback(
        self,
        *,
        definition_id: str | None = None,
        limit: int = 1000,
    ) -> list[Mapping[str, Any]]:
        """人评 current 视图：每完整线程（v8 七元组：actor + target +
        subject_revision + definition_id + definition_version）只保留最新
        revision；删除撤销（tombstone）的行排除；不可变历史保留。"""
        return await asyncio.to_thread(
            self._list_current_feedback_sync, definition_id, limit
        )

    def _list_current_feedback_sync(
        self, definition_id: str | None, limit: int
    ) -> list[Mapping[str, Any]]:
        params: list[Any] = []
        # v8 完整线程（七元组）分组取最新 revision；降级索引下同线程同
        # revision 并存时按 created_at DESC, feedback_id DESC 决定性择一
        # （与 Task 1 dedupe_latest 口径一致，NOT EXISTS 实现；谓词与
        # 聚合/标注队列共用同一模板）。
        newer_row = _FEEDBACK_THREAD_LATEST_PREDICATE
        sql = (
            "SELECT f.* FROM evaluation_feedback f "
            f"WHERE {newer_row} "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM evaluation_deletion_tombstones t "
            "  WHERE t.subject_kind = 'feedback' "
            "    AND t.subject_id = f.feedback_id)"
        )
        if definition_id is not None:
            sql += " AND f.definition_id = ?"
            params.append(definition_id)
        sql += " ORDER BY f.created_at, f.feedback_id LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            # 降级非唯一索引存在时输出一次诊断计数日志（受限计数，
            # 不含 feedback 行内容）；进程内 once 标记：仅首次调用探测，
            # 之后跳过 sqlite_master 探测与全表 GROUP BY
            if not self._feedback_degraded_diag_checked:
                self._feedback_degraded_diag_checked = True
                if self._feedback_degraded_index_present(conn):
                    duplicate_rows = (
                        self._feedback_thread_duplicate_rows(conn)
                    )
                    logger.warning(
                        "feedback current 视图运行在降级非唯一索引 %s 上："
                        "检测到同线程同 revision 并存行 duplicate_rows=%d"
                        "（已按 created_at/feedback_id 决定性择一）",
                        _FEEDBACK_THREAD_NONUNIQUE_INDEX,
                        duplicate_rows,
                    )
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_feedback(row) for row in rows]

    async def get_latest_feedback(
        self,
        actor_ref: str,
        target_service: str,
        target_kind: str,
        target_subject_id: str,
        definition_id: str,
        *,
        target_subject_revision: str,
        definition_version: str,
    ) -> Mapping[str, Any] | None:
        """返回该完整线程（v8 七元组：actor + target + subject_revision +
        definition_id + definition_version）的最新 revision 行（无行返回
        None）。T5 服务层扩展：submit_feedback 的 expected_revision CAS
        读取与 supersedes 链构造都以本查询为唯一事实源；v8 起线程身份必
        须完整，keyword-only 参数缺一即 TypeError（禁止静默回退宽线程）。"""
        return await asyncio.to_thread(
            self._get_latest_feedback_sync,
            actor_ref,
            target_service,
            target_kind,
            target_subject_id,
            definition_id,
            target_subject_revision,
            definition_version,
        )

    def _get_latest_feedback_sync(
        self,
        actor_ref: str,
        target_service: str,
        target_kind: str,
        target_subject_id: str,
        definition_id: str,
        target_subject_revision: str,
        definition_version: str,
    ) -> Mapping[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM evaluation_feedback WHERE actor_ref = ? "
                "AND target_service = ? AND target_kind = ? "
                "AND target_subject_id = ? AND definition_id = ? "
                "AND target_subject_revision = ? AND definition_version = ? "
                "ORDER BY revision DESC, created_at DESC, feedback_id DESC "
                "LIMIT 1",
                (
                    actor_ref,
                    target_service,
                    target_kind,
                    target_subject_id,
                    definition_id,
                    target_subject_revision,
                    definition_version,
                ),
            ).fetchone()
        return self._row_to_feedback(row) if row is not None else None

    async def get_result_id_by_feedback_id(self, feedback_id: str) -> str | None:
        """按 feedback_id 查询关联的 human result（UNIQUE(feedback_id) 保证
        至多一行）。T5 服务层扩展：新 revision 的 result 需要以
        ``supersedes_result_id`` 指向旧 feedback 的 result。"""
        return await asyncio.to_thread(
            self._get_result_id_by_feedback_id_sync, feedback_id
        )

    async def get_feedback_by_result_id(
        self, result_id: str
    ) -> Mapping[str, Any] | None:
        """按 human result 反查 feedback 行（T22 人评投递投影输入：target
        与 definition 身份挂在 feedback 上，result 行只有 metric 元数据）。

        返回含 ``tombstoned`` 标志（目标主体命中删除 tombstone 时 True，
        投递 worker 据此把投递改判 unlinked(subject_deleted)，与 T18
        "已删主体内容不新发送"门禁对等）。result 无关联 feedback（非
        human result）返回 None。"""
        return await asyncio.to_thread(
            self._get_feedback_by_result_id_sync, result_id
        )

    def _get_feedback_by_result_id_sync(
        self, result_id: str
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT f.* FROM evaluation_feedback f "
                "JOIN evaluation_results r ON r.feedback_id = f.feedback_id "
                "WHERE r.result_id = ?",
                (result_id,),
            ).fetchone()
        if row is None:
            return None
        feedback = _row_to_dict(row)
        target = feedback.pop("target_json", None)
        if isinstance(target, str):
            feedback["target"] = _json_loads(target, {})
        elif isinstance(target, Mapping):
            feedback["target"] = dict(target)
        else:
            feedback["target"] = {}
        feedback["tombstoned"] = self._feedback_tombstoned_sync(feedback)
        return feedback

    def _feedback_tombstoned_sync(self, feedback: Mapping[str, Any]) -> bool:
        target = feedback.get("target") or {}
        with self._connect() as conn:
            return self._subject_blocked_by_tombstone(
                conn,
                str(target.get("kind") or ""),
                str(target.get("subject_id") or ""),
                str(target.get("subject_revision") or ""),
            )

    def _get_result_id_by_feedback_id_sync(
        self, feedback_id: str
    ) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT result_id FROM evaluation_results WHERE feedback_id = ?",
                (feedback_id,),
            ).fetchone()
        return row["result_id"] if row is not None else None

    # ------------------------------------------------------------------
    # Current view: automatic results
    # ------------------------------------------------------------------

    async def list_current_results(
        self,
        *,
        metric_name: str | None = None,
        limit: int = 1000,
    ) -> list[Mapping[str, Any]]:
        """自动结果 current 视图：排除被 ``supersedes_result_id`` 取代的
        旧值与删除撤销（tombstone）的结果；不可变历史保留，供投影/
        看板/分析共用（plan T10/T14/T21）。"""
        return await asyncio.to_thread(
            self._list_current_results_sync, metric_name, limit
        )

    def _list_current_results_sync(
        self, metric_name: str | None, limit: int
    ) -> list[Mapping[str, Any]]:
        sql = (
            "SELECT r.* FROM evaluation_results r "
            "WHERE r.job_id IS NOT NULL "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM evaluation_results s "
            "  WHERE s.supersedes_result_id = r.result_id) "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM evaluation_deletion_tombstones t "
            "  WHERE t.subject_kind = 'result' "
            "    AND t.subject_id = r.result_id)"
        )
        params: list[Any] = []
        if metric_name is not None:
            sql += " AND r.metric_name = ?"
            params.append(metric_name)
        sql += " ORDER BY r.created_at, r.result_id LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_result(row) for row in rows]

    # ------------------------------------------------------------------
    # T10 gauge snapshot read-only queries（评估遥测 Gauge 数据源）
    # ------------------------------------------------------------------

    async def query_window_snapshot(
        self, *, window_start: str | datetime
    ) -> list[Mapping[str, Any]]:
        """最近窗口（spec 12.3：24h evaluated_at）的质量聚合快照。

        只读；current 视图（排除被 ``supersedes_result_id`` 取代的旧值与
        删除 tombstone 撤销的结果）。返回按
        (target_service, definition_id, definition_version, mode) 分组的
        行，字段：succeeded_count / skipped_count / error_count /
        unlinked_count / numeric_sum / numeric_count / boolean_pass /
        boolean_count。

        口径（文档化判定，plan T10）：
        - succeeded/skipped 来自 automatic result 行（status=value /
          skipped，即 EvaluationValue.status 词汇）；
        - error 不落 result 行（worker 直接终结 job），计入窗口内
          ``j.status='error'`` 的 job（按 updated_at，即终态迁移时间）；
        - unlinked 只统计 succeeded 结果中样本目标缺真实 trace 身份
          （32 位 hex trace_id + 16 位 hex span_id）的计数，与 T9 投递
          unlinked 投影同判；
        - mode：无 experiment_id 为 'online'，否则取实验行的 mode；
        - human（feedback）结果不进入本聚合（无 metric_profile 作业
          形态，质量口径走结果查询 API），文档化留待 T14 按需扩展。
        """
        return await asyncio.to_thread(
            self._query_window_snapshot_sync, window_start
        )

    def _query_window_snapshot_sync(
        self, window_start: str | datetime
    ) -> list[Mapping[str, Any]]:
        if isinstance(window_start, datetime):
            window_start = _iso(window_start)
        mode_expr = (
            "CASE WHEN j.experiment_id IS NULL THEN 'online' "
            "ELSE COALESCE(e.mode, 'online') END"
        )
        unlinked_expr = (
            "(COALESCE(json_extract(s.target_json, '$.trace_id'), '') "
            f"NOT GLOB '{_TRACE_ID_GLOB}' "
            "OR COALESCE(json_extract(s.target_json, '$.span_id'), '') "
            f"NOT GLOB '{_SPAN_ID_GLOB}')"
        )
        current_view = (
            "NOT EXISTS (SELECT 1 FROM evaluation_results sup "
            "WHERE sup.supersedes_result_id = r.result_id) "
            "AND NOT EXISTS (SELECT 1 FROM evaluation_deletion_tombstones t "
            "WHERE t.subject_kind = 'result' "
            "AND t.subject_id = r.result_id)"
        )
        # T18/Mi4：error 分支与 result 分支同口径——已删主体样本的 error
        # job 不计入窗口聚合（经 evidence_targets 反向索引复核 tombstone）
        error_view = (
            "NOT EXISTS (SELECT 1 FROM evaluation_evidence_targets et "
            "LEFT JOIN evaluation_deletion_tombstones t ON "
            + self._TOMBSTONE_MATCH_ON +
            " WHERE et.sample_id = j.sample_id "
            " AND t.tombstone_id IS NOT NULL)"
        )
        sql = (
            "SELECT target_service, definition_id, definition_version, mode, "
            "sampling_cohort, "
            "SUM(is_succeeded) AS succeeded_count, "
            "SUM(is_skipped) AS skipped_count, "
            "SUM(is_error) AS error_count, "
            "SUM(is_unlinked) AS unlinked_count, "
            "SUM(num_value) AS numeric_sum, "
            "SUM(is_numeric) AS numeric_count, "
            "SUM(is_boolean_pass) AS boolean_pass, "
            "SUM(is_boolean) AS boolean_count "
            "FROM ("
            # result 行（succeeded/skipped/unlinked/typed value 统计）
            "SELECT s.service AS target_service, "
            "j.definition_id AS definition_id, "
            "j.definition_version AS definition_version, "
            f"{mode_expr} AS mode, "
            "s.cohort AS sampling_cohort, "
            "CASE WHEN r.status = 'value' THEN 1 ELSE 0 END AS is_succeeded, "
            "CASE WHEN r.status = 'skipped' THEN 1 ELSE 0 END AS is_skipped, "
            "0 AS is_error, "
            f"CASE WHEN r.status = 'value' AND {unlinked_expr} "
            "THEN 1 ELSE 0 END AS is_unlinked, "
            "CASE WHEN json_type(r.typed_value_json) IN ('integer','real') "
            "THEN json_extract(r.typed_value_json, '$') ELSE 0 END AS num_value, "
            "CASE WHEN json_type(r.typed_value_json) IN ('integer','real') "
            "THEN 1 ELSE 0 END AS is_numeric, "
            "CASE WHEN json_type(r.typed_value_json) = 'true' "
            "THEN 1 ELSE 0 END AS is_boolean_pass, "
            "CASE WHEN json_type(r.typed_value_json) IN ('true','false') "
            "THEN 1 ELSE 0 END AS is_boolean "
            "FROM evaluation_results r "
            "JOIN evaluation_jobs j ON r.job_id = j.job_id "
            "JOIN evaluation_samples s ON j.sample_id = s.sample_id "
            "LEFT JOIN evaluation_experiments e "
            "ON j.experiment_id = e.experiment_id "
            f"WHERE r.evaluated_at >= ? AND {current_view} "
            "UNION ALL "
            # error job 行（无 result 行；按 updated_at 终态时间入窗）
            "SELECT s.service, j.definition_id, j.definition_version, "
            f"{mode_expr}, s.cohort, 0, 0, 1, 0, 0, 0, 0, 0 "
            "FROM evaluation_jobs j "
            "JOIN evaluation_samples s ON j.sample_id = s.sample_id "
            "LEFT JOIN evaluation_experiments e "
            "ON j.experiment_id = e.experiment_id "
            f"WHERE j.status = 'error' AND j.updated_at >= ? AND {error_view}"
            ") "
            "GROUP BY target_service, definition_id, definition_version, "
            "mode, sampling_cohort "
            "ORDER BY target_service, definition_id, definition_version, "
            "mode, sampling_cohort"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, (window_start, window_start)).fetchall()
        return [
            {
                "target_service": row["target_service"],
                "definition_id": row["definition_id"],
                "definition_version": row["definition_version"],
                "mode": row["mode"],
                # 抽样 cohort（#24 分离维度；旧行/非捕获路径为空串）
                "sampling_cohort": str(row["sampling_cohort"] or ""),
                "succeeded_count": int(row["succeeded_count"] or 0),
                "skipped_count": int(row["skipped_count"] or 0),
                "error_count": int(row["error_count"] or 0),
                "unlinked_count": int(row["unlinked_count"] or 0),
                "numeric_sum": float(row["numeric_sum"] or 0.0),
                "numeric_count": int(row["numeric_count"] or 0),
                "boolean_pass": int(row["boolean_pass"] or 0),
                "boolean_count": int(row["boolean_count"] or 0),
            }
            for row in rows
        ]

    async def query_producer_snapshot(self) -> Mapping[str, Any]:
        """producer 高水位累计计数快照（跨 producer/counter epoch 汇总，
        覆盖率口径为"自当前 counter epoch 起"，spec 12.3）。只读。"""
        return await asyncio.to_thread(self._query_producer_snapshot_sync)

    def _query_producer_snapshot_sync(self) -> Mapping[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(eligible_count), 0) AS eligible, "
                "COALESCE(SUM(selected_count), 0) AS selected, "
                "COALESCE(SUM(captured_count), 0) AS captured, "
                "COALESCE(SUM(capture_error_count), 0) AS capture_error, "
                "COALESCE(SUM(queue_full_count), 0) AS queue_full "
                "FROM evaluation_producer_state"
            ).fetchone()
        return {
            "eligible": int(row["eligible"] or 0),
            "selected": int(row["selected"] or 0),
            "captured": int(row["captured"] or 0),
            "capture_error": int(row["capture_error"] or 0),
            "queue_full": int(row["queue_full"] or 0),
        }

    async def experiment_job_status_counts(
        self, experiment_id: str
    ) -> dict[str, int]:
        """实验作业状态计数（CLI 门禁等待 #4：评分作业全部终态后才计算
        门禁，避免排队中作业被静默当作缺失分母）。只读。"""
        return await asyncio.to_thread(
            self._experiment_job_status_counts_sync, experiment_id
        )

    def _experiment_job_status_counts_sync(
        self, experiment_id: str
    ) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS count FROM evaluation_jobs "
                "WHERE experiment_id = ? GROUP BY status",
                (experiment_id,),
            ).fetchall()
        return {str(row["status"]): int(row["count"]) for row in rows}

    # ------------------------------------------------------------------
    # 本地 producer 捕获计数持久化（#28：重启不归零 + counter epoch）
    # ------------------------------------------------------------------

    async def load_capture_counters(self) -> Mapping[str, Any] | None:
        """读取本地 producer 捕获计数（单行）；未持久化过返回 None。"""
        return await asyncio.to_thread(self._load_capture_counters_sync)

    def _load_capture_counters_sync(self) -> Mapping[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT counter_epoch, values_json FROM "
                "evaluation_capture_counters WHERE id = 1"
            ).fetchone()
        if row is None:
            return None
        return {
            "counter_epoch": str(row["counter_epoch"]),
            "values": json.loads(row["values_json"] or "{}"),
        }

    async def save_capture_counters(
        self, values: Mapping[str, int], counter_epoch: str
    ) -> None:
        """幂等保存本地 producer 捕获计数（单行 upsert，整行覆盖）。"""
        await asyncio.to_thread(
            self._save_capture_counters_sync, dict(values), counter_epoch
        )

    async def increment_capture_counters(
        self, increments: Mapping[str, int], counter_epoch: str,
    ) -> Mapping[str, Any]:
        """Merge local increments without overwriting concurrent producers."""
        return await asyncio.to_thread(
            self._increment_capture_counters_sync, dict(increments), counter_epoch,
        )

    def _increment_capture_counters_sync(
        self, increments: Mapping[str, int], counter_epoch: str,
    ) -> Mapping[str, Any]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT counter_epoch, values_json FROM evaluation_capture_counters WHERE id=1"
            ).fetchone()
            values = json.loads(row["values_json"]) if row else {}
            epoch = str(row["counter_epoch"]) if row else counter_epoch
            for name, count in increments.items():
                values[name] = values.get(name, 0) + count
            conn.execute(
                "INSERT INTO evaluation_capture_counters "
                "(id, counter_epoch, values_json, updated_at) VALUES (1, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET values_json = excluded.values_json, "
                "updated_at = excluded.updated_at",
                (epoch, json.dumps(values, sort_keys=True), _iso(_utcnow())),
            )
        return {"counter_epoch": epoch, "values": values}

    def _save_capture_counters_sync(
        self, values: Mapping[str, int], counter_epoch: str
    ) -> None:
        now_str = _iso(_utcnow())
        values_json = json.dumps(
            {k: int(v) for k, v in values.items()}, sort_keys=True
        )
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO evaluation_capture_counters "
                "(id, counter_epoch, values_json, updated_at) "
                "VALUES (1, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET counter_epoch = excluded.counter_epoch, "
                "values_json = excluded.values_json, updated_at = excluded.updated_at",
                (counter_epoch, values_json, now_str),
            )

    # ------------------------------------------------------------------
    # Paginated result query (T5 service extension)
    # ------------------------------------------------------------------

    async def aggregate_experiment_deliveries(
        self, experiment_id: str
    ) -> list[Mapping[str, Any]]:
        """实验维度投递聚合（T21 概览 M4：单次 JOIN + GROUP BY 代替逐行
        ``list_deliveries``，消除最坏 5000 次串行查询的 N+1）。

        返回 ``[{sink, status, count}]`` 行；结果行与 query_results_page
        一致地应用 current 语义（排除被 supersedes 取代与 tombstone），
        只统计 automatic 结果（experiment 过滤经 jobs）。"""
        return await asyncio.to_thread(
            self._aggregate_experiment_deliveries_sync, experiment_id
        )

    def _aggregate_experiment_deliveries_sync(
        self, experiment_id: str
    ) -> list[Mapping[str, Any]]:
        sql = (
            "SELECT d.sink AS sink, d.status AS status, COUNT(*) AS count "
            "FROM evaluation_deliveries d "
            "JOIN evaluation_results r ON d.result_id = r.result_id "
            "JOIN evaluation_jobs j ON r.job_id = j.job_id "
            "WHERE j.experiment_id = ? "
            "AND NOT EXISTS (SELECT 1 FROM evaluation_results sup "
            "  WHERE sup.supersedes_result_id = r.result_id) "
            "AND NOT EXISTS (SELECT 1 FROM evaluation_deletion_tombstones t "
            "  WHERE t.subject_kind = 'result' "
            "  AND t.subject_id = r.result_id) "
            "GROUP BY d.sink, d.status "
            "ORDER BY d.sink, d.status"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, (experiment_id,)).fetchall()
        return [_row_to_dict(row) for row in rows]

    async def list_disputed_results(
        self, *, limit: int = 200
    ) -> list[Mapping[str, Any]]:
        """争议结果查询（T21 待复核队列）：同一 (metric, target subject)
        上自动结果与人评结果值冲突的自动结果行。

        值冲突判定：typed_value_json 字符串不等（boolean "true"/"false"
        与数值经同一 canonical JSON 序列化，字符串比较即值比较）。两侧
        均排除被取代与已 tombstone 行；同人多 actor 反馈产生的重复配对
        经 SQL GROUP BY result_id 在查询层去重，LIMIT 作用于去重后行数。"""
        return await asyncio.to_thread(self._list_disputed_results_sync, limit)

    def _list_disputed_results_sync(self, limit: int) -> list[Mapping[str, Any]]:
        # Mi3：去重在 SQL 层完成（GROUP BY a.result_id），LIMIT 作用于
        # 去重后行数，避免"先 LIMIT 再 Python 去重"导致的少返回
        sql = (
            "SELECT a.*, MIN(h.result_id) AS human_result_id "
            "FROM evaluation_results a "
            "JOIN evaluation_jobs j ON a.job_id = j.job_id "
            "JOIN evaluation_samples s ON j.sample_id = s.sample_id "
            "JOIN evaluation_feedback f "
            "  ON f.target_service = s.service "
            " AND f.target_kind = json_extract(s.target_json, '$.kind') "
            " AND f.target_subject_id = json_extract(s.target_json, "
            "      '$.subject_id') "
            "JOIN evaluation_results h ON h.feedback_id = f.feedback_id "
            "WHERE a.provenance = 'automatic' AND h.provenance = 'human' "
            "AND a.metric_name = h.metric_name "
            "AND a.status = 'value' AND h.status = 'value' "
            "AND a.typed_value_json IS NOT NULL "
            "AND h.typed_value_json IS NOT NULL "
            "AND a.typed_value_json != h.typed_value_json "
            "AND NOT EXISTS (SELECT 1 FROM evaluation_results sup "
            "  WHERE sup.supersedes_result_id = a.result_id) "
            "AND NOT EXISTS (SELECT 1 FROM evaluation_results sup "
            "  WHERE sup.supersedes_result_id = h.result_id) "
            "AND NOT EXISTS (SELECT 1 FROM evaluation_deletion_tombstones t "
            "  WHERE t.subject_kind = 'result' "
            "  AND t.subject_id = a.result_id) "
            "AND NOT EXISTS (SELECT 1 FROM evaluation_deletion_tombstones t "
            "  WHERE t.subject_kind = 'result' "
            "  AND t.subject_id = h.result_id) "
            "GROUP BY a.result_id "
            "ORDER BY a.created_at, a.result_id LIMIT ?"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, (limit,)).fetchall()
        return [_row_to_dict(row) for row in rows]

    async def list_producer_states(
        self, *, limit: int = 50
    ) -> list[Mapping[str, Any]]:
        """producer 状态高水位列表（T21 管理面概览：心跳新鲜度与累计
        计数展示）。按 observed_at 倒序。"""
        return await asyncio.to_thread(self._list_producer_states_sync, limit)

    def _list_producer_states_sync(self, limit: int) -> list[Mapping[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM evaluation_producer_state "
                "ORDER BY observed_at DESC, producer_id LIMIT ?",
                (limit,),
            ).fetchall()
        return [_row_to_dict(row) for row in rows]

    async def count_results_by_experiment(self) -> dict[str, int]:
        """按实验聚合 current 视图结果数（T21 管理面低覆盖提示）。

        排除被取代与 tombstone 行；experiment_id 为 NULL 的 online 结果
        不参与聚合。"""
        return await asyncio.to_thread(self._count_results_by_experiment_sync)

    def _count_results_by_experiment_sync(self) -> dict[str, int]:
        sql = (
            "SELECT j.experiment_id AS experiment_id, COUNT(*) AS total "
            "FROM evaluation_results r "
            "JOIN evaluation_jobs j ON r.job_id = j.job_id "
            "WHERE j.experiment_id IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM evaluation_results sup "
            "  WHERE sup.supersedes_result_id = r.result_id) "
            "AND NOT EXISTS (SELECT 1 FROM evaluation_deletion_tombstones t "
            "  WHERE t.subject_kind = 'result' "
            "  AND t.subject_id = r.result_id) "
            "GROUP BY j.experiment_id"
        )
        with self._connect() as conn:
            rows = conn.execute(sql).fetchall()
        return {row["experiment_id"]: int(row["total"]) for row in rows}

    async def query_results_page(
        self,
        *,
        target_service: str | None = None,
        target_kind: str | None = None,
        target_subject_id: str | None = None,
        target_subject_revision: str | None = None,
        definition_id: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        definition_version: str | None = None,
        experiment_id: str | None = None,
        status: str | None = None,
        provenance: str | None = None,
        session_id: str | None = None,
        snapshot_at: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> tuple[list[Mapping[str, Any]], str | None]:
        """结果 keyset 分页查询（T5 服务层扩展；Task 4 扩展过滤 + 游标 v2）。

        - 覆盖全部 provenance 结果（current 语义：排除被
          ``supersedes_result_id`` 取代的旧值与删除 tombstone 行）；
        - target 过滤按 provenance 匹配：automatic 结果经 job→sample 的
          target 列，human 结果经 feedback 的 target 列；
        - definition_id / definition_version 过滤双侧匹配（automatic 经
          jobs，human 经 feedback）；experiment 过滤仅命中 automatic；
        - 新增过滤：``created_from``/``created_to``（UTC ISO，半开区间
          ``[from, to)``）、``definition_version``、``provenance``
          （automatic/human/calibration/self_judge）、``session_id``
          （会话精确匹配），与既有过滤正交组合；
        - 游标：携带任一新增过滤或 v2 游标时启用游标 v2（不透明 token，
          内含过滤 fingerprint、快照上界与 keyset 边界；过滤变更后复用旧
          游标抛 EvaluationValidationError）。无新增过滤时保持旧行为：
          接受旧两段式 ``"{created_at}|{result_id}"`` 游标并输出同格式
          token（兼容分支不宣称完整快照保证）；旧游标 + 新增过滤拒绝；
        - ``snapshot_at`` 可显式固定快照上界（缺省取查询开始 UTC 时刻，
          编码进 v2 token，后续页复用）；
        - ``limit`` 封顶（200）仅作用于游标 v2 分支；兼容分支（无新增
          过滤、旧两段式游标）保持无封顶的旧行为；
        - 返回 ``(rows, next_cursor)``：还有下一页时 next_cursor 非空；
          ``limit`` 必须为正整数（EvaluationValidationError）。
        """
        filters = self._results_filters(
            target_service=target_service,
            target_kind=target_kind,
            target_subject_id=target_subject_id,
            target_subject_revision=target_subject_revision,
            definition_id=definition_id,
            created_from=created_from,
            created_to=created_to,
            definition_version=definition_version,
            experiment_id=experiment_id,
            status=status,
            provenance=provenance,
            session_id=session_id,
        )
        rows, next_cursor, _ = await asyncio.to_thread(
            self._query_results_page_sync,
            filters,
            snapshot_at,
            cursor,
            limit,
            True,
        )
        return rows, next_cursor

    async def query_results_page_snapshot(
        self,
        *,
        target_service: str | None = None,
        target_kind: str | None = None,
        target_subject_id: str | None = None,
        target_subject_revision: str | None = None,
        definition_id: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        definition_version: str | None = None,
        experiment_id: str | None = None,
        status: str | None = None,
        provenance: str | None = None,
        session_id: str | None = None,
        snapshot_at: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> tuple[list[Mapping[str, Any]], str | None, str | None]:
        """带快照上界的结果分页查询（Task 4 新用例入口，游标 v2）。

        与 ``query_results_page`` 同一过滤语义；区别：
        - 返回 ``(rows, next_cursor, snapshot_at)`` 三元组——首次查询
          ``snapshot_at`` 取查询开始 UTC 时刻（``snapshot_at`` 参数可显式
          固定），作为该次分页的 UTC 上界（半开）编码进 v2 游标，后续页
          固定复用（不重取 now），翻页间新写入不漏进当前分页；
        - 仅接受 v2 游标（旧两段式游标拒绝）；fingerprint 绑定全部规范化
          过滤，过滤变更后携带旧游标抛 EvaluationValidationError；
        - ``limit`` 默认 50、最大 200（封顶）。
        """
        filters = self._results_filters(
            target_service=target_service,
            target_kind=target_kind,
            target_subject_id=target_subject_id,
            target_subject_revision=target_subject_revision,
            definition_id=definition_id,
            created_from=created_from,
            created_to=created_to,
            definition_version=definition_version,
            experiment_id=experiment_id,
            status=status,
            provenance=provenance,
            session_id=session_id,
        )
        return await asyncio.to_thread(
            self._query_results_page_sync,
            filters,
            snapshot_at,
            cursor,
            limit,
            False,
        )

    async def query_results_page_counted(
        self, *, cursor: str | None = None, limit: int = 50,
        snapshot_at: str | None = None, legacy_compat: bool = False,
        **filters: Any,
    ) -> dict[str, Any]:
        """按完整过滤计数；计数与当前页共享读事务及快照上界。"""
        unknown = set(filters) - set(_RESULTS_FILTER_KEYS)
        if unknown:
            raise EvaluationValidationError(f"unknown results filters: {sorted(unknown)}")
        normalized = self._results_filters(
            **{key: filters.get(key) for key in _RESULTS_FILTER_KEYS}
        )
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise EvaluationValidationError("limit 必须为正整数")
        limit = min(limit, _RESULTS_PAGE_MAX_LIMIT)
        totals: dict[str, int] = {}
        rows, next_cursor, snap = await asyncio.to_thread(
            self._query_results_page_sync, normalized, snapshot_at, cursor,
            limit, legacy_compat, totals,
        )
        total = totals["total_count"]
        return {"items": rows, "next_cursor": next_cursor, "snapshot_at": snap,
                "total_count": total, "total_pages": max(1, (total + limit - 1) // limit)}

    async def query_run_scores_page_counted(
        self, *, cursor: str | None = None,
        limit: int = _RUN_SCORES_DEFAULT_LIMIT,
        definition_id: str | None = None,
        definition_version: str | None = None,
        provenance: str | None = None,
        status: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """run 粒度聚合分页（线上评估固定 scene/target_kind，不可覆盖）。

        - 过滤复用结果列表完整过滤语义（current + 白名单过滤 + snap）；
          ``session_id`` 谓词在分组前作用于成员行，组序/last_created_at/
          计数/members 均按筛选后成员计算；
        - 按 (target_service, run_id) 分组，运行身份空（NULL/''）不进组；
        - 计数与当前页同一连接同一读事务；LIMIT limit+1 探测后续组，
          末组恰好页满且有后续组时才发 cursor（对齐既有 v2 语义）；
        - 游标为 run-scores 专用 v2 token，fingerprint 绑定命名空间与
          固定 scene/kind，过滤变更/跨端点 token 一律拒绝。
        """
        filters, limit = self._normalize_run_scores_page_inputs(
            definition_id=definition_id,
            definition_version=definition_version,
            provenance=provenance,
            status=status,
            created_from=created_from,
            created_to=created_to,
            session_id=session_id,
            limit=limit,
        )
        totals: dict[str, int] = {}
        items, next_cursor, snap = await asyncio.to_thread(
            self._query_run_scores_page_sync, filters, cursor, limit, totals,
        )
        total = totals["total_count"]
        return {"items": items, "next_cursor": next_cursor, "snapshot_at": snap,
                "total_count": total,
                "total_pages": max(1, (total + limit - 1) // limit)}

    async def query_run_scores_page(
        self, *, cursor: str | None = None,
        limit: int = _RUN_SCORES_DEFAULT_LIMIT,
        definition_id: str | None = None,
        definition_version: str | None = None,
        provenance: str | None = None,
        status: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        session_id: str | None = None,
    ) -> tuple[list[Mapping[str, Any]], str | None, str | None]:
        """run 粒度聚合分页三元组入口（与 counted 同过滤/limit 规范化）。

        返回 ``(items, next_cursor, snapshot_at)``；组与成员共享同一读
        事务，其余语义与 ``query_run_scores_page_counted`` 一致。
        """
        filters, limit = self._normalize_run_scores_page_inputs(
            definition_id=definition_id,
            definition_version=definition_version,
            provenance=provenance,
            status=status,
            created_from=created_from,
            created_to=created_to,
            session_id=session_id,
            limit=limit,
        )
        return await asyncio.to_thread(
            self._query_run_scores_page_sync, filters, cursor, limit, None,
        )

    def _normalize_run_scores_page_inputs(
        self, *, definition_id: str | None, definition_version: str | None,
        provenance: str | None, status: str | None,
        created_from: str | None, created_to: str | None,
        session_id: str | None, limit: int,
    ) -> tuple[dict[str, Any], int]:
        """run-scores 分页共用的 limit 校验/封顶与过滤规范化入口。"""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise EvaluationValidationError("limit 必须为正整数")
        limit = min(limit, _RESULTS_PAGE_MAX_LIMIT)
        # 完整规范化过滤 dict（形状对齐 _results_filters）：固定 scene/kind
        # 写入 dict，其余 target_*/experiment_id 置 None —— 缺键会使
        # _results_page_filter_conditions 直接 KeyError，且 scene 必须为
        # "online" 才会生成 experiment 隔离条件
        filters = self._results_filters(
            target_service=None,
            target_kind=_RUN_SCORES_FIXED_TARGET_KIND,
            target_subject_id=None,
            target_subject_revision=None,
            definition_id=definition_id,
            created_from=created_from,
            created_to=created_to,
            definition_version=definition_version,
            experiment_id=None,
            status=status,
            provenance=provenance,
            evaluation_scene=_RUN_SCORES_FIXED_SCENE,
            session_id=session_id,
        )
        return filters, limit

    @staticmethod
    def _results_filters(
        *,
        target_service: str | None,
        target_kind: str | None,
        target_subject_id: str | None,
        target_subject_revision: str | None,
        definition_id: str | None,
        created_from: str | None,
        created_to: str | None,
        definition_version: str | None,
        experiment_id: str | None,
        status: str | None,
        provenance: str | None,
        evaluation_scene: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """结果分页过滤 dict（与 _RESULTS_FILTER_KEYS 对齐，
        query_results_page / query_results_page_snapshot 共用）。"""
        if evaluation_scene is not None and evaluation_scene not in ("online", "experiment"):
            raise EvaluationValidationError("evaluation_scene must be online or experiment")
        return {
            "target_service": target_service,
            "target_kind": target_kind,
            "target_subject_id": target_subject_id,
            "target_subject_revision": target_subject_revision,
            "definition_id": definition_id,
            "created_from": created_from,
            "created_to": created_to,
            "session_id": session_id or None,
            "definition_version": definition_version,
            "experiment_id": experiment_id,
            "evaluation_scene": evaluation_scene,
            "status": status,
            "provenance": provenance,
        }

    def _query_results_page_sync(
        self,
        filters: Mapping[str, Any],
        snapshot_at: str | None,
        cursor: str | None,
        limit: int,
        legacy_compat: bool,
        totals: dict[str, int] | None = None,
    ) -> tuple[list[Mapping[str, Any]], str | None, str | None]:
        """结果分页调度：兼容分支（旧行为）与游标 v2 分支择一执行。"""
        if limit <= 0:
            raise EvaluationValidationError("limit 必须为正整数")
        new_filtering = (
            filters["created_from"] is not None
            or filters["created_to"] is not None
            or filters["definition_version"] is not None
            or filters["provenance"] is not None
            or filters["session_id"] is not None
            or snapshot_at is not None
        )
        parsed = (
            _parse_result_cursor(cursor) if cursor is not None else None
        )
        if parsed is not None and parsed["kind"] == "legacy":
            # 旧两段式游标仅允许原结果接口且无新增过滤的兼容分支接受
            if not legacy_compat or new_filtering:
                raise EvaluationValidationError(
                    "旧格式 results 游标仅允许原结果接口且不得携带新增"
                    f"过滤: {cursor!r}"
                )
            return self._query_results_page_legacy_sync(filters, parsed, limit, totals)
        if legacy_compat and not new_filtering and parsed is None:
            # 无新增过滤且未携带 v2 游标：保持旧行为（旧两段式 token，
            # 无快照上界，不宣称完整快照保证）
            return self._query_results_page_legacy_sync(filters, None, limit, totals)
        fingerprint = _results_filter_fingerprint(
            **{key: filters[key] for key in _RESULTS_FILTER_KEYS}
        )
        if parsed is not None:
            if parsed["fp"] != fingerprint:
                raise EvaluationValidationError(
                    "results 游标与当前过滤条件不匹配（fingerprint 不一致），"
                    "请从首页重新分页"
                )
            snap = parsed["snap"]
            if snapshot_at is not None:
                if snap is not None and snap != snapshot_at:
                    raise EvaluationValidationError(
                        "snapshot_at 与游标内快照上界不一致"
                    )
                snap = snapshot_at
        else:
            snap = snapshot_at if snapshot_at is not None else _iso()
        return self._query_results_page_v2_sync(
            filters, fingerprint, snap, parsed, limit, totals
        )

    @staticmethod
    def _results_current_view_conditions() -> list[str]:
        """结果 current 语义（排除被 supersedes 取代与删除 tombstone）。"""
        return [
            "NOT EXISTS (SELECT 1 FROM evaluation_results sup "
            "  WHERE sup.supersedes_result_id = r.result_id)",
            "NOT EXISTS (SELECT 1 FROM evaluation_deletion_tombstones t "
            "  WHERE t.subject_kind = 'result' "
            "  AND t.subject_id = r.result_id)",
        ]

    @staticmethod
    def _results_page_filter_conditions(
        filters: Mapping[str, Any],
    ) -> tuple[list[str], list[Any]]:
        """既有过滤条件（status/experiment/definition_id/target 四维）。"""
        where = SQLiteEvaluationStore._results_current_view_conditions()
        params: list[Any] = []
        if filters["status"] is not None:
            where.append("r.status = ?")
            params.append(filters["status"])
        if filters["experiment_id"] is not None:
            where.append("j.experiment_id = ?")
            params.append(filters["experiment_id"])
        if filters["evaluation_scene"] == "online":
            where.append("j.experiment_id IS NULL")
        elif filters["evaluation_scene"] == "experiment":
            where.append("j.experiment_id IS NOT NULL")
        if filters["definition_id"] is not None:
            where.append(
                "((r.job_id IS NOT NULL AND j.definition_id = ?) "
                "OR (r.feedback_id IS NOT NULL AND f.definition_id = ?))"
            )
            params.extend([filters["definition_id"]] * 2)
        # sample 侧的 target 维度存于 target_json（无独立列），用 JSON1
        # 提取；feedback 侧为独立列
        target_filters = (
            ("s.service", "target_service"),
            ("json_extract(s.target_json, '$.kind')", "target_kind"),
            (
                "json_extract(s.target_json, '$.subject_id')",
                "target_subject_id",
            ),
            (
                "json_extract(s.target_json, '$.subject_revision')",
                "target_subject_revision",
            ),
        )
        active = [
            (sample_expr, feedback_col)
            for sample_expr, feedback_col in target_filters
            if filters[feedback_col] is not None
        ]
        if active:
            auto_conds = " AND ".join(f"{expr} = ?" for expr, _ in active)
            human_conds = " AND ".join(
                f"f.{col} = ?" for _, col in active
            )
            where.append(
                f"((r.job_id IS NOT NULL AND {auto_conds}) "
                f"OR (r.feedback_id IS NOT NULL AND {human_conds}))"
            )
            # OR 两侧各有一份占位符：先 auto 侧、后 feedback 侧
            active_values = [filters[col] for _, col in active]
            params.extend(active_values)
            params.extend(active_values)
        return where, params

    @staticmethod
    def _results_page_v2_conditions(
        filters: Mapping[str, Any],
    ) -> tuple[list[str], list[Any]]:
        """游标 v2 完整过滤条件：基础过滤（status/experiment/definition_id/
        target 四维/current）+ definition_version/provenance/created 区间。
        结果列表与运行评分列表共用（单一权威）；不含快照上界与 keyset 边界。

        definition_version 双侧匹配：automatic 经 jobs.definition_version，
        human 经 feedback.definition_version。
        """
        where, params = SQLiteEvaluationStore._results_page_filter_conditions(
            filters
        )
        if filters["definition_version"] is not None:
            where.append(
                "((r.job_id IS NOT NULL AND j.definition_version = ?) "
                "OR (r.feedback_id IS NOT NULL "
                "AND f.definition_version = ?))"
            )
            params.extend([filters["definition_version"]] * 2)
        if filters["provenance"] is not None:
            where.append("r.provenance = ?")
            params.append(filters["provenance"])
        if filters["created_from"] is not None:
            where.append("r.created_at >= ?")
            params.append(filters["created_from"])
        if filters["created_to"] is not None:
            where.append("r.created_at < ?")
            params.append(filters["created_to"])
        # 会话过滤双侧匹配：automatic 经 sample target_json（空串回退身份
        # 旁表 si.session_id，与 _RESULTS_PAGE_FROM_SQL 投影一致），human 经
        # feedback target_json。
        if filters["session_id"] is not None:
            where.append(
                "((r.job_id IS NOT NULL AND COALESCE(NULLIF("
                "json_extract(s.target_json, '$.session_id'), ''), si.session_id) = ?) "
                "OR (r.feedback_id IS NOT NULL AND "
                "json_extract(f.target_json, '$.session_id') = ?))"
            )
            params.extend([filters["session_id"]] * 2)
        return where, params

    # Shared by sample identity visibility and all deletion propagation gates.
    _TOMBSTONE_MATCH_ON = (
        "t.subject_id = et.subject_id "
        "AND (t.subject_kind = et.subject_kind "
        "     OR (t.subject_kind IN ('document', 'document_revision') "
        "         AND et.subject_kind IN ('document', 'document_revision'))) "
        "AND (t.subject_revision = '' "
        "     OR (et.subject_revision = '' AND et.subject_kind IN ('document', 'document_revision')) "
        "     OR t.subject_revision = et.subject_revision)"
    )

    _RESULTS_PAGE_JOIN_SQL = (
        "FROM evaluation_results r "
        "LEFT JOIN evaluation_jobs j ON r.job_id = j.job_id "
        "LEFT JOIN evaluation_samples s ON j.sample_id = s.sample_id "
        "LEFT JOIN evaluation_sample_identities si ON si.sample_id = s.sample_id "
        "AND NOT EXISTS (SELECT 1 FROM evaluation_deletion_tombstones it WHERE "
        "(it.subject_kind = 'sample' AND it.subject_id = si.sample_id) OR "
        "(it.subject_kind = 'session' AND it.subject_id = COALESCE(NULLIF(json_extract(s.target_json, '$.session_id'), ''), si.session_id)) OR "
        "(it.subject_kind = 'agent_run' AND it.subject_id = COALESCE(NULLIF(json_extract(s.target_json, '$.run_id'), ''), si.run_id))) "
        "AND NOT EXISTS (SELECT 1 FROM evaluation_evidence_targets et "
        "JOIN evaluation_deletion_tombstones t ON " + _TOMBSTONE_MATCH_ON +
        " WHERE et.sample_id = s.sample_id) "
        "LEFT JOIN evaluation_feedback f ON r.feedback_id = f.feedback_id "
        "WHERE "
    )
    _RESULTS_PAGE_FROM_SQL = (
        "SELECT r.*, j.experiment_id AS experiment_id, "
        "CASE WHEN r.job_id IS NOT NULL THEN s.service ELSE f.target_service END AS target_service, "
        "CASE WHEN r.job_id IS NOT NULL THEN COALESCE(NULLIF(json_extract(s.target_json, '$.session_id'), ''), si.session_id) "
        "ELSE json_extract(f.target_json, '$.session_id') END AS session_id, "
        "CASE WHEN r.job_id IS NOT NULL THEN COALESCE(NULLIF(json_extract(s.target_json, '$.run_id'), ''), si.run_id) "
        "ELSE json_extract(f.target_json, '$.run_id') END AS run_id " + _RESULTS_PAGE_JOIN_SQL
    )

    _ONLINE_SAMPLE_IDENTITIES_SQL = (
        " SELECT s.sample_id, s.service AS target_service, s.created_at,"
        " s.snapshot_ref,"
        " COALESCE(NULLIF(json_extract(s.target_json, '$.run_id'), ''),"
        " si.run_id) AS run_id,"
        " COALESCE(NULLIF(json_extract(s.target_json, '$.session_id'), ''),"
        " si.session_id) AS session_id"
        " FROM evaluation_samples s"
        " LEFT JOIN evaluation_sample_identities si USING (sample_id)"
        " WHERE json_extract(s.target_json, '$.kind') = 'agent_run'"
        " AND (NOT EXISTS (SELECT 1 FROM evaluation_jobs j"
        " WHERE j.sample_id = s.sample_id AND j.experiment_id IS NOT NULL)"
        " OR EXISTS (SELECT 1 FROM evaluation_jobs j"
        " WHERE j.sample_id = s.sample_id AND j.experiment_id IS NULL))"
    )

    _COMPOSITE_ONLINE_SAMPLES_SQL = (
        "raw_online_samples AS (" + _ONLINE_SAMPLE_IDENTITIES_SQL +
        " AND s.created_at < (SELECT snap FROM score_cutoff)"
        " AND NOT EXISTS (SELECT 1 FROM evaluation_evidence_targets et"
        " JOIN evaluation_deletion_tombstones t ON " + _TOMBSTONE_MATCH_ON +
        " WHERE et.sample_id = s.sample_id)),"
        " online_samples AS (SELECT s.* FROM raw_online_samples s"
        " WHERE s.run_id IS NOT NULL AND s.run_id != ''"
        " AND NOT EXISTS (SELECT 1 FROM evaluation_deletion_tombstones t WHERE"
        " (t.subject_kind = 'sample' AND t.subject_id = s.sample_id) OR"
        " (t.subject_kind = 'agent_run' AND t.subject_id = s.run_id) OR"
        " (t.subject_kind = 'session' AND t.subject_id = s.session_id)))"
    )

    async def query_composite_run_inputs(
        self, keys: Sequence[tuple[str, str]], *,
        by_session: bool = False, snapshot_at: str | None = None,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Read all online inputs for the selected run or session identities.

        ``session_id`` 仅在按 run 读取（by_run）时生效：把输入样本限定在
        该会话内，再按既有 run 粒度聚合；按会话读取（by_session）时忽略
        该参数，保持完整 run_groups 与 session 守卫语义。
        """
        if not keys:
            return []
        return await asyncio.to_thread(
            self._query_composite_run_inputs_sync, keys, by_session,
            session_id or None, snapshot_at or _iso(),
        )

    def _query_composite_run_inputs_sync(
        self, keys: Sequence[tuple[str, str]], by_session: bool,
        session_id: str | None, snap: str,
    ) -> list[dict[str, Any]]:
        key_column = "session_id" if by_session else "run_id"
        key_values = ", ".join("(?, ?)" for _ in keys)
        metric_placeholders = ", ".join("?" for _ in SCORE_WEIGHTS)
        current_result = " AND ".join(self._results_current_view_conditions())
        session_guard = " AND g.session_count = 1" if by_session else ""
        # by_session 路径不过滤会话样本（session_guard 仍生效）；
        # by_run + 会话过滤时在样本 JOIN 后先收窄成员行，再进入聚合。
        scope = None if by_session else session_id
        sql = (
            "WITH score_cutoff(snap) AS (VALUES (?)), "
            + self._COMPOSITE_ONLINE_SAMPLES_SQL +
            ", wanted_runs AS (SELECT DISTINCT target_service, run_id"
            " FROM online_samples"
            f" WHERE (target_service, {key_column}) IN (VALUES {key_values})),"
            " run_samples AS (SELECT s.* FROM online_samples s"
            " JOIN wanted_runs USING (target_service, run_id)"
            " WHERE (? IS NULL OR s.session_id = ?)),"
            " sample_ranks AS (SELECT s.*, ROW_NUMBER() OVER ("
            " PARTITION BY target_service, run_id"
            " ORDER BY created_at DESC, sample_id DESC) AS rank"
            " FROM run_samples s),"
            " run_groups AS (SELECT s.target_service, s.run_id,"
            " COUNT(DISTINCT NULLIF(s.session_id, '')) AS session_count,"
            " MAX(NULLIF(s.session_id, '')) AS session_id,"
            " MAX(b.score_revision) AS score_revision FROM run_samples s"
            " LEFT JOIN evaluation_score_revisions b ON"
            " b.target_service = s.target_service AND b.run_id = s.run_id"
            " GROUP BY s.target_service, s.run_id),"
            " ranked_metrics AS (SELECT s.target_service, s.run_id,"
            " COALESCE(r.metric_name, d.metric_name) AS metric_name,"
            " COALESCE(r.status, CASE"
            " WHEN r.result_id IS NULL AND j.updated_at >= (SELECT snap FROM score_cutoff)"
            " THEN 'queued'"
            " WHEN j.status IN ('queued', 'running', 'error', 'cancelled')"
            " THEN j.status ELSE 'unavailable' END) AS status,"
            " r.typed_value_json, r.skip_reason, r.detail_code, r.provenance,"
            " r.score_revision AS result_revision,"
            " s.snapshot_ref AS snapshot_ref,"
            " j.definition_id AS definition_id,"
            " j.definition_version AS definition_version,"
            " ROW_NUMBER() OVER (PARTITION BY s.target_service, s.run_id,"
            " COALESCE(r.metric_name, d.metric_name) ORDER BY"
            " (r.result_id IS NULL), r.created_at DESC, r.result_id DESC,"
            " j.created_at DESC, j.job_id DESC) AS rank"
            " FROM run_samples s JOIN evaluation_jobs j USING (sample_id)"
            " JOIN evaluation_definitions d ON d.definition_id = j.definition_id"
            " AND d.version = j.definition_version"
            " LEFT JOIN evaluation_results r ON r.job_id = j.job_id"
            " AND r.created_at < (SELECT snap FROM score_cutoff)"
            " AND " + current_result +
            " WHERE j.experiment_id IS NULL"
            f" AND d.metric_name IN ({metric_placeholders})"
            " AND j.created_at < (SELECT snap FROM score_cutoff))"
            " SELECT g.target_service, g.run_id,"
            " CASE WHEN g.session_count = 1 THEN g.session_id END AS session_id,"
            " g.score_revision,"
            " s.snapshot_ref, m.metric_name, m.status, m.typed_value_json,"
            " m.skip_reason, m.detail_code, m.provenance,"
            " m.result_revision AS result_revision,"
            " m.snapshot_ref AS metric_snapshot_ref,"
            " m.definition_id, m.definition_version"
            " FROM run_groups g JOIN sample_ranks s USING (target_service, run_id)"
            " LEFT JOIN ranked_metrics m ON m.target_service = g.target_service"
            " AND m.run_id = g.run_id AND m.rank = 1"
            " WHERE s.rank = 1" + session_guard
        )
        with self._connect() as conn:
            rows = conn.execute(
                sql, (snap, *(value for key in keys for value in key),
                      scope, scope, *SCORE_WEIGHTS)
            ).fetchall()
        runs: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            key = (row["target_service"], row["run_id"])
            group = runs.setdefault(key, {
                "target_service": key[0],
                "run_id": key[1],
                "session_id": row["session_id"],
                "snapshot_ref": row["snapshot_ref"],
                # 评分修订绑定（v14）：权威归属随运行行返回；结果行修订仅
                # 作继承投影（metric.score_revision）
                "score_revision": row["score_revision"],
                "metrics": [],
            })
            if row["metric_name"]:
                group["metrics"].append({
                    "metric_name": row["metric_name"],
                    "status": row["status"],
                    "typed_value": _json_loads(row["typed_value_json"], None),
                    "skip_reason": row["skip_reason"],
                    "detail_code": row["detail_code"],
                    "provenance": row["provenance"],
                    "snapshot_ref": row["metric_snapshot_ref"],
                    "definition_id": row["definition_id"],
                    "definition_version": row["definition_version"],
                    "score_revision": row["result_revision"],
                })
        return list(runs.values())

    @staticmethod
    def _is_e2e_sql(service: str, session: str) -> str:
        """仅接受内部 SQL 表达式。GLOB 区分大小写，缺失会话保留原统计。"""
        return (
            f"(COALESCE({session} GLOB 'e2e-*' OR {session} GLOB 'eval-e2e-*', 0)"
            " OR EXISTS (SELECT 1 FROM evaluation_e2e_sessions e"
            f" WHERE e.service = {service} AND e.session_id = {session}))"
        )

    async def query_composite_session_page(
        self, *, cursor: str | None = None,
        limit: int = _RUN_SCORES_DEFAULT_LIMIT,
        created_from: str | None = None, created_to: str | None = None,
        session_id: str | None = None,
        traffic: str = "all", score_filter: str | None = None,
    ) -> dict[str, Any]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise EvaluationValidationError("limit 必须为正整数")
        return await asyncio.to_thread(
            self._query_composite_session_page_sync,
            cursor, min(limit, _RESULTS_PAGE_MAX_LIMIT), created_from, created_to,
            # 空串归 None：与未筛选同语义（指纹旧 token 兼容）
            session_id or None, traffic, score_filter,
        )

    def _query_composite_session_page_sync(
        self, cursor: str | None, limit: int,
        created_from: str | None, created_to: str | None,
        session_id: str | None = None,
        traffic: str = "all", score_filter: str | None = None,
    ) -> dict[str, Any]:
        date_bounds: dict[str, str] = {}
        for name, bound in (("created_from", created_from), ("created_to", created_to)):
            if bound is None:
                continue
            try:
                parsed_bound = datetime.fromisoformat(bound.replace("Z", "+00:00"))
                if parsed_bound.utcoffset() is None:
                    raise ValueError("timezone required")
            except (AttributeError, ValueError) as exc:
                raise EvaluationValidationError(f"{name} 必须是包含时区的 ISO 时间") from exc
            date_bounds[name] = _iso(parsed_bound.astimezone(timezone.utc))
        # 会话筛选并入指纹载荷（非空才加键，None 时省略保持旧 token 兼容）
        if session_id:
            date_bounds["session_id"] = session_id
        start, end = date_bounds.get("created_from"), date_bounds.get("created_to")
        if start and end and start >= end:
            raise EvaluationValidationError("created_from 必须早于 created_to")

        if traffic not in ("all", "production", "e2e"):
            raise EvaluationValidationError("traffic 必须是 all、production 或 e2e")
        if traffic != "all":
            date_bounds["traffic"] = traffic
        if score_filter:
            date_bounds["score_filter"] = score_filter
        fingerprint = _hash_mapping(date_bounds)[:16]
        parsed = (
            _parse_run_scores_cursor(cursor, namespace=_SESSION_SCORES_CURSOR_NS)
            if cursor is not None else None
        )
        if parsed is not None and parsed["fp"] != fingerprint:
            raise EvaluationValidationError("session-scores 游标与当前筛选条件不匹配")
        snap = parsed["snap"] if parsed is not None else _iso()
        current_result = " AND ".join(self._results_current_view_conditions())
        cte = (
            "WITH score_cutoff(snap) AS (VALUES (?)), "
            + self._COMPOSITE_ONLINE_SAMPLES_SQL +
            ", human_scores AS (SELECT f.target_service,"
            " COALESCE(NULLIF(json_extract(f.target_json, '$.session_id'), ''),"
            " f.target_subject_id) AS session_id,"
            " r.result_id, r.typed_value_json, r.status, r.created_at"
            " FROM evaluation_results r JOIN evaluation_feedback f USING (feedback_id)"
            " WHERE f.target_kind = 'session_feedback' AND r.provenance = 'human'"
            " AND r.created_at < (SELECT snap FROM score_cutoff)"
            " AND " + current_result +
            " AND NOT EXISTS (SELECT 1 FROM evaluation_deletion_tombstones t"
            " WHERE t.subject_kind = 'session' AND t.subject_id ="
            " COALESCE(NULLIF(json_extract(f.target_json, '$.session_id'), ''),"
            " f.target_subject_id))),"
            " unambiguous_runs AS (SELECT target_service, run_id FROM online_samples"
            " GROUP BY target_service, run_id"
            " HAVING COUNT(DISTINCT NULLIF(session_id, '')) = 1),"
            " run_activity AS (SELECT s.target_service, s.session_id,"
            " MAX(COALESCE(r.created_at, s.created_at), s.created_at) AS created_at"
            " FROM online_samples s JOIN unambiguous_runs USING (target_service, run_id)"
            " LEFT JOIN evaluation_jobs j ON"
            " j.sample_id = s.sample_id AND j.experiment_id IS NULL"
            " LEFT JOIN evaluation_results r ON r.job_id = j.job_id"
            " AND r.created_at < (SELECT snap FROM score_cutoff)"
            " AND " + current_result +
            " WHERE s.session_id IS NOT NULL AND s.session_id != ''),"
            " activity AS (SELECT target_service, session_id, created_at"
            " FROM run_activity UNION ALL SELECT target_service, session_id,"
            " created_at FROM human_scores),"
            " grouped_sessions AS (SELECT target_service, session_id,"
            " MAX(created_at) AS last_created_at FROM activity"
            " GROUP BY target_service, session_id),"
            " sessions AS (SELECT g.*, "
            + self._is_e2e_sql("g.target_service", "g.session_id") +
            " AS is_e2e FROM grouped_sessions g)"
        )
        clauses = ["1"]
        params: list[Any] = [snap]
        if traffic != "all":
            clauses.append("is_e2e = ?")
            params.append(traffic == "e2e")
        # 会话筛选作用在外层 sessions 查询：计数与当前页共用条件，
        # 游标边界仅作用当前页（既有结构不动）
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if start is not None:
            clauses.append("last_created_at >= ?")
            params.append(start)
        if end is not None:
            clauses.append("last_created_at < ?")
            params.append(end)
        count_sql = cte + " SELECT COUNT(*) FROM sessions WHERE " + " AND ".join(clauses)
        page_params = list(params)
        if parsed is not None:
            boundary, service, session = parsed["cur"]
            clauses.append(
                "(last_created_at < ? OR (last_created_at = ?"
                " AND (target_service, session_id) > (?, ?)))"
            )
            page_params.extend((boundary, boundary, service, session))
        page_sql = (
            cte + " SELECT * FROM sessions WHERE " + " AND ".join(clauses) +
            " ORDER BY last_created_at DESC, target_service, session_id LIMIT ?"
        )
        with self._connect() as conn:
            conn.execute("BEGIN")
            total = conn.execute(count_sql, params).fetchone()[0]
            page = conn.execute(page_sql, [*page_params, limit + 1]).fetchall()
            items = [dict(row, is_e2e=bool(row["is_e2e"]), human_feedback=[]) for row in page[:limit]]
            if items:
                feedback_by_key = {
                    (row["target_service"], row["session_id"]): row["human_feedback"]
                    for row in items
                }
                key_values = ", ".join("(?, ?)" for _ in items)
                human_sql = (
                    cte + " SELECT * FROM human_scores"
                    f" WHERE (target_service, session_id) IN (VALUES {key_values})"
                    " ORDER BY created_at DESC, result_id DESC"
                )
                for row in conn.execute(
                    human_sql, (snap, *(value for key in feedback_by_key for value in key))
                ):
                    feedback_by_key[row["target_service"], row["session_id"]].append({
                        "result_id": row["result_id"],
                        "typed_value": _json_loads(row["typed_value_json"], None),
                        "status": row["status"],
                        "created_at": row["created_at"],
                    })
        next_cursor = None
        if len(page) > limit:
            last = page[limit - 1]
            next_cursor = _encode_run_scores_cursor(
                fingerprint, snap, last["last_created_at"], last["target_service"],
                last["session_id"], namespace=_SESSION_SCORES_CURSOR_NS,
            )
        return {
            "items": items,
            "next_cursor": next_cursor,
            "snapshot_at": snap,
            "total_count": total,
            "total_pages": max(1, (total + limit - 1) // limit),
        }

    def _query_results_page_legacy_sync(
        self,
        filters: Mapping[str, Any],
        parsed: Mapping[str, Any] | None,
        limit: int,
        totals: dict[str, int] | None = None,
    ) -> tuple[list[Mapping[str, Any]], str | None, str | None]:
        """兼容分支：T5 旧行为（旧两段式游标，无快照上界）。

        时间倒序（最新在前）：游标记录本页最旧一行，下一页用 < 边界继续
        向更旧方向翻页；同时间戳以 result_id 倒序兜底保证稳定排序。
        """
        where, params = self._results_page_filter_conditions(filters)
        count_where, count_params = list(where), list(params)
        if parsed is not None:
            where.append("(r.created_at, r.result_id) < (?, ?)")
            params.extend([parsed["created_at"], parsed["result_id"]])
        sql = (
            self._RESULTS_PAGE_FROM_SQL + " AND ".join(where) +
            " ORDER BY r.created_at DESC, r.result_id DESC LIMIT ?"
        )
        params.append(limit + 1)
        next_cursor: str | None = None
        with self._connect() as conn:
            # BEGIN 必须在 totals 判定之外：无论是否请求计数，页查询与
            # 投递聚合共用同一读事务（快照一致，与 run-scores 助手同规）
            conn.execute("BEGIN")
            if totals is not None:
                totals["total_count"] = conn.execute(
                    "SELECT COUNT(*) " + self._RESULTS_PAGE_JOIN_SQL
                    + " AND ".join(count_where), count_params,
                ).fetchone()[0]
            rows = conn.execute(sql, params).fetchall()
            if len(rows) > limit:
                rows = rows[:limit]
                last = rows[-1]
                next_cursor = f"{last['created_at']}|{last['result_id']}"
            # T8 投递投影：先分页结果后同事务聚合各 sink 与投影版本
            delivery_map = self._load_deliveries_for_results(
                conn, [row["result_id"] for row in rows]
            )
        result_rows = []
        for row in rows:
            item = self._row_to_result(row)
            item["deliveries"] = delivery_map.get(item["result_id"], [])
            result_rows.append(item)
        return result_rows, next_cursor, None

    def _query_results_page_v2_sync(
        self,
        filters: Mapping[str, Any],
        fingerprint: str,
        snap: str,
        parsed: Mapping[str, Any] | None,
        limit: int,
        totals: dict[str, int] | None = None,
    ) -> tuple[list[Mapping[str, Any]], str | None, str | None]:
        """游标 v2 分支：完整过滤 + 快照上界 + fingerprint 绑定。

        时间倒序（最新在前）：快照上界仍由 snap 限定新增数据不进入本次
        分页；游标记录本页最旧一行，下一页用 < 边界向更旧方向翻页。
        """
        limit = min(limit, _RESULTS_PAGE_MAX_LIMIT)
        where, params = self._results_page_v2_conditions(filters)
        # 快照上界（半开）：绑定该次分页的 UTC 上界，后续页复用 token 内值
        where.append("r.created_at < ?")
        params.append(snap)
        count_where, count_params = list(where), list(params)
        if parsed is not None:
            where.append("(r.created_at, r.result_id) < (?, ?)")
            params.extend([parsed["created_at"], parsed["result_id"]])
        sql = (
            self._RESULTS_PAGE_FROM_SQL + " AND ".join(where) +
            " ORDER BY r.created_at DESC, r.result_id DESC LIMIT ?"
        )
        params.append(limit + 1)
        next_cursor: str | None = None
        with self._connect() as conn:
            # BEGIN 必须在 totals 判定之外：无论是否请求计数，页查询与
            # 投递聚合共用同一读事务（快照一致，与 run-scores 助手同规）
            conn.execute("BEGIN")
            if totals is not None:
                totals["total_count"] = conn.execute(
                    "SELECT COUNT(*) " + self._RESULTS_PAGE_JOIN_SQL
                    + " AND ".join(count_where), count_params,
                ).fetchone()[0]
            rows = conn.execute(sql, params).fetchall()
            if len(rows) > limit:
                rows = rows[:limit]
                last = rows[-1]
                next_cursor = _encode_result_cursor_v2(
                    fingerprint, snap, last["created_at"], last["result_id"]
                )
            # T8 投递投影：先分页结果后同事务聚合各 sink 与投影版本
            delivery_map = self._load_deliveries_for_results(
                conn, [row["result_id"] for row in rows]
            )
        result_rows = []
        for row in rows:
            item = self._row_to_result(row)
            item["deliveries"] = delivery_map.get(item["result_id"], [])
            result_rows.append(item)
        return result_rows, next_cursor, snap

    @staticmethod
    def _load_deliveries_for_results(
        conn: sqlite3.Connection, result_ids: Sequence[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """页内结果 -> 投递投影（T8）：按 (result_id, sink,
        projection_version) 聚合（表唯一键粒度），行含 sink/status/
        projection_version；调用方在结果分页同一读事务内调用，避免
        N+1 与跨事务不一致。"""
        if not result_ids:
            return {}
        placeholders = ", ".join("?" for _ in result_ids)
        rows = conn.execute(
            "SELECT result_id, sink, status, projection_version "
            f"FROM evaluation_deliveries WHERE result_id IN ({placeholders}) "
            "ORDER BY result_id, sink, projection_version",
            list(result_ids),
        ).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            grouped.setdefault(row["result_id"], []).append(
                {
                    "sink": row["sink"],
                    "status": row["status"],
                    "projection_version": row["projection_version"],
                }
            )
        return grouped

    def _query_run_scores_page_sync(
        self,
        filters: Mapping[str, Any],
        cursor: str | None,
        limit: int,
        totals: dict[str, int] | None = None,
    ) -> tuple[list[Mapping[str, Any]], str | None, str | None]:
        """run 粒度聚合分页（游标 v2）：过滤 + 快照上界 + (service, run)
        分组 + keyset 边界；组、成员与计数（可选）同连接同读事务。"""
        fingerprint = _run_scores_filter_fingerprint(filters)
        # 空字符串 cursor 是显式非法游标：is not None 判断，不用 truthiness
        parsed = _parse_run_scores_cursor(cursor) if cursor is not None else None
        if parsed is not None and parsed["fp"] != fingerprint:
            raise EvaluationValidationError(
                "run-scores 游标与当前过滤条件不匹配（fingerprint 不一致），"
                "请从首页重新分页"
            )
        # 首次 snap 仅在未携带游标时生成；翻页固定复用 token 内快照上界
        snap = parsed["snap"] if parsed is not None else _iso()
        where, params = self._results_page_v2_conditions(filters)
        # 历史线上结果可能含有如今仅用于实验的参考答案指标。
        where.append("r.metric_name NOT IN (?, ?)")
        params.extend(("agent.answer_correctness", "agent.answer_completeness"))
        # 快照上界（半开）：晚于 snap 的结果（含翻页间追加）不进入本次分页
        where.append("r.created_at < ?")
        params.append(snap)
        base_sql = (
            "SELECT * FROM (" + self._RESULTS_PAGE_FROM_SQL
            + " AND ".join(where) + ") "
            "WHERE run_id IS NOT NULL AND run_id != '' "
            "AND target_service IS NOT NULL AND target_service != ''"
        )
        grp_sql = (
            "SELECT target_service, run_id, MAX(created_at) AS last_created_at, "
            "COUNT(*) AS result_count FROM (" + base_sql + ") "
            "GROUP BY target_service, run_id"
        )
        keyset_sql = (
            "SELECT target_service, run_id, last_created_at, result_count "
            "FROM (" + grp_sql + ") g "
        )
        # keyset 边界（row-value 元组，与 results v2 的
        # "(r.created_at, r.result_id) < (?, ?)" 同一约定）：仅翻页时追加
        keyset_params: list[Any] = [*params]
        if parsed is not None:
            created_at, service, run_id = parsed["cur"]
            keyset_sql += (
                "WHERE (g.last_created_at, g.target_service, g.run_id) "
                "< (?, ?, ?) "
            )
            keyset_params.extend([created_at, service, run_id])
        keyset_sql += (
            "ORDER BY g.last_created_at DESC, g.target_service DESC, "
            "g.run_id DESC LIMIT ?"
        )
        with self._connect() as conn:
            # BEGIN 必须在 totals 判定之外：无论是否请求计数，分组、
            # 成员查询共用同一读事务
            conn.execute("BEGIN")
            if totals is not None:
                totals["total_count"] = conn.execute(
                    "SELECT COUNT(*) FROM (" + grp_sql + ")", params,
                ).fetchone()[0]
            page_rows = conn.execute(
                keyset_sql, [*keyset_params, limit + 1]
            ).fetchall()
            has_next = len(page_rows) > limit
            if has_next:
                page_rows = page_rows[:limit]
            member_rows: list[sqlite3.Row] = []
            if page_rows:
                members_sql = (
                    "SELECT target_service, run_id, session_id, result_id, "
                    "metric_name, typed_value_json, passed, status, "
                    "provenance, skip_reason, detail_code, created_at "
                    "FROM (" + base_sql + ") WHERE "
                    + " OR ".join(
                        "(target_service = ? AND run_id = ?)" for _ in page_rows
                    )
                    + " ORDER BY created_at DESC, result_id DESC"
                )
                member_params: list[Any] = []
                for row in page_rows:
                    member_params.extend([row["target_service"], row["run_id"]])
                member_rows = conn.execute(
                    members_sql, [*params, *member_params]
                ).fetchall()
        # Python 组装：保持 page_rows 组序；成员按 created_at/result_id 倒序
        by_group: dict[tuple[str, str], dict[str, Any]] = {}
        session_sets: dict[tuple[str, str], set[str]] = {}
        for row in page_rows:
            key = (row["target_service"], row["run_id"])
            by_group[key] = {
                "target_service": row["target_service"],
                "run_id": row["run_id"],
                "session_id": None,
                "last_created_at": row["last_created_at"],
                "result_count": row["result_count"],
                "metrics": [],
            }
            session_sets[key] = set()
        for row in member_rows:
            key = (row["target_service"], row["run_id"])
            by_group[key]["metrics"].append({
                "result_id": row["result_id"],
                "metric_name": row["metric_name"],
                # 与 _row_to_result 同口径：typed_value JSON 反序列化、
                # passed 归一为 bool/None
                "typed_value": _json_loads(row["typed_value_json"], None),
                "passed": None if row["passed"] is None else bool(row["passed"]),
                "status": row["status"],
                "provenance": row["provenance"],
                # T8 投影：成员行带跳过原因与细分码（跳过行无数值）
                "skip_reason": row["skip_reason"],
                "detail_code": row["detail_code"],
                "created_at": row["created_at"],
            })
            if row["session_id"]:
                session_sets[key].add(row["session_id"])
        # 会话归组：唯一非空 session_id 保留，冲突或全空为 None
        for key, group in by_group.items():
            sessions = session_sets[key]
            if len(sessions) == 1:
                group["session_id"] = next(iter(sessions))
        next_cursor: str | None = None
        if has_next:
            last = page_rows[-1]
            next_cursor = _encode_run_scores_cursor(
                fingerprint, snap,
                last["last_created_at"], last["target_service"], last["run_id"],
            )
        return list(by_group.values()), next_cursor, snap

    async def aggregate_metric_results(
        self,
        *,
        created_from: str | None = None,
        created_to: str | None = None,
        target_kind: str | None = None,
        definition_id: str | None = None,
        definition_version: str | None = None,
        provenance: str | None = None,
        status: str | None = None,
    ) -> list[Mapping[str, Any]]:
        """结果指标聚合（Task 4 统计口径）：服务端完成过滤后聚合，禁止
        依赖前端最近 50 条。

        - 过滤（均为 None 时不过滤）：``created_from``/``created_to``
          （UTC ISO，半开区间 ``[from, to)``，作用于 ``created_at``）、
          ``target_kind``（automatic 经 sample target_json、human 经
          feedback）、``definition_id``/``definition_version``、
          ``provenance``、``status``；
        - current 语义：automatic 分支沿用 supersedes NOT EXISTS +
          result tombstone；human 分支先按完整线程（v8 七元组）取最高
          revision/created_at/feedback_id 的 feedback 再过滤时间与状态
          （窗外新修订不使旧值复活），旧跨线程 supersedes 不能隐藏另一
          线程（不依赖 result supersedes 链），tombstone 规则沿用；
        - 输出按 ``(definition_id, definition_version, provenance,
          output_type)`` 分组（不同 version/provenance 不混键），度量：
          numeric_sum/numeric_count/numeric_min/numeric_max、
          boolean_pass/boolean_count、各 status 计数、UTC+8 逐日分布
          （与 domain ``utc8_day_bucket`` 同口径）、categorical 观测值
          计数与 total_count；
        - SQL 模板与 ``query_window_snapshot`` 同风格（UNION ALL 分支 +
          current 视图谓词）；output_type 经 definitions JOIN 提取。
        """
        filters = {
            "created_from": created_from,
            "created_to": created_to,
            "target_kind": target_kind,
            "definition_id": definition_id,
            "definition_version": definition_version,
            "provenance": provenance,
            "status": status,
        }
        return await asyncio.to_thread(
            self._aggregate_metric_results_sync, filters
        )

    def _aggregate_metric_results_sync(
        self, filters: Mapping[str, Any]
    ) -> list[Mapping[str, Any]]:
        auto_sql, auto_params = self._aggregate_grain_branch_sql(
            "automatic", filters
        )
        human_sql, human_params = self._aggregate_grain_branch_sql(
            "human", filters
        )
        # 聚合在各分支内完成（GROUP BY 用显式表达式，避免 SQLite 对
        # 复合子查询 + 别名 GROUP BY 的展平歧义）；外层只做 definition
        # 过滤与排序，不再二次聚合
        outer_where: list[str] = []
        outer_params: list[Any] = []
        if filters["definition_id"] is not None:
            outer_where.append("definition_id = ?")
            outer_params.append(filters["definition_id"])
        if filters["definition_version"] is not None:
            outer_where.append("definition_version = ?")
            outer_params.append(filters["definition_version"])
        sql = (
            # 先解析唯一归属再排除已删除会话，避免登记清除后无会话的 Run 结果回流。
            "WITH online_samples AS (" + self._ONLINE_SAMPLE_IDENTITIES_SQL + ")"
            ", run_owners AS (SELECT target_service, run_id,"
            " MAX(NULLIF(session_id, '')) AS session_id FROM online_samples"
            " WHERE run_id IS NOT NULL AND run_id != ''"
            " GROUP BY target_service, run_id"
            " HAVING COUNT(DISTINCT NULLIF(session_id, '')) = 1) "
            "SELECT * FROM ( " + auto_sql + " UNION ALL " + human_sql + " ) "
        )
        if outer_where:
            sql += "WHERE " + " AND ".join(outer_where) + " "
        sql += (
            "ORDER BY definition_id, definition_version, provenance, "
            "output_type, status, day8"
        )
        with self._connect() as conn:
            rows = conn.execute(
                sql, auto_params + human_params + outer_params
            ).fetchall()

        # 分组聚合：粒度 (definition, version, provenance, output_type,
        # status, UTC+8 日, typed_value_json) -> count，Python 侧合并为
        # 分组度量（值语义判断与 domain summarize 同规则：bool 优先于
        # number 判定）
        groups: dict[tuple[Any, ...], dict[str, Any]] = {}
        for row in rows:
            key = (
                row["definition_id"],
                row["definition_version"],
                row["provenance"],
                row["output_type"],
            )
            group = groups.get(key)
            if group is None:
                group = {
                    "definition_id": key[0],
                    "definition_version": key[1],
                    "provenance": key[2],
                    "output_type": key[3],
                    "numeric_sum": 0.0,
                    "numeric_count": 0,
                    "numeric_min": None,
                    "numeric_max": None,
                    "boolean_pass": 0,
                    "boolean_count": 0,
                    "status_counts": {"value": 0, "skipped": 0, "error": 0},
                    "daily_counts": {},
                    "categorical_counts": {},
                    "total_count": 0,
                }
                groups[key] = group
            count = int(row["cnt"])
            group["total_count"] += count
            row_status = row["status"]
            if row_status in group["status_counts"]:
                group["status_counts"][row_status] += count
            day = row["day8"]
            if day:
                group["daily_counts"][day] = (
                    group["daily_counts"].get(day, 0) + count
                )
            raw = row["typed_value_json"]
            if raw:
                value = json.loads(raw)
                if isinstance(value, bool):
                    group["boolean_count"] += count
                    if value:
                        group["boolean_pass"] += count
                elif isinstance(value, (int, float)):
                    group["numeric_count"] += count
                    group["numeric_sum"] += float(value) * count
                    if (
                        group["numeric_min"] is None
                        or value < group["numeric_min"]
                    ):
                        group["numeric_min"] = float(value)
                    if (
                        group["numeric_max"] is None
                        or value > group["numeric_max"]
                    ):
                        group["numeric_max"] = float(value)
                elif (
                    row_status == "value"
                    and key[3] == "categorical"
                    and isinstance(value, str)
                ):
                    group["categorical_counts"][value] = (
                        group["categorical_counts"].get(value, 0) + count
                    )
        return [groups[key] for key in sorted(groups)]

    @staticmethod
    def _human_current_view_conditions() -> list[str]:
        """human 分支 current 视图（聚合与标注队列共用）：完整线程先取
        最高 revision（窗外新修订不使旧值复活）；不依赖 result supersedes
        链（旧跨线程 supersedes 不能隐藏另一线程），tombstone 规则沿用
        （feedback + result 双向排除）。"""
        return [
            "r.feedback_id IS NOT NULL",
            _FEEDBACK_THREAD_LATEST_PREDICATE,
            "NOT EXISTS (SELECT 1 FROM evaluation_deletion_tombstones tf"
            "  WHERE tf.subject_kind = 'feedback' "
            "  AND tf.subject_id = f.feedback_id)",
            "NOT EXISTS (SELECT 1 FROM evaluation_deletion_tombstones t "
            "  WHERE t.subject_kind = 'result' "
            "  AND t.subject_id = r.result_id)",
        ]

    @classmethod
    def _production_session_sql(cls, service: str, session: str) -> str:
        return (
            "NOT " + cls._is_e2e_sql(service, session) +
            " AND NOT EXISTS (SELECT 1 FROM evaluation_deletion_tombstones t"
            f" WHERE t.subject_kind = 'session' AND t.subject_id = {session})"
        )

    def _aggregate_grain_branch_sql(
        self, branch: str, filters: Mapping[str, Any]
    ) -> tuple[str, list[Any]]:
        """聚合粒度查询分支（automatic/human），返回 (SQL, params)。

        聚合在分支内完成：粒度 (definition_id, definition_version,
        provenance, output_type, status, UTC+8 日, typed_value_json) ->
        COUNT(*)；GROUP BY 使用显式表达式（不用别名），避免 SQLite 对
        复合子查询展平后别名解析的歧义。"""
        params: list[Any] = []
        if branch == "automatic":
            from_sql = (
                "FROM evaluation_results r "
                "JOIN evaluation_jobs j ON r.job_id = j.job_id "
                "JOIN evaluation_samples s ON j.sample_id = s.sample_id "
                "LEFT JOIN evaluation_sample_identities si ON si.sample_id = s.sample_id "
                "LEFT JOIN run_owners o ON o.target_service = s.service "
                "AND json_extract(s.target_json, '$.kind') = 'agent_run' "
                "AND j.experiment_id IS NULL "
                "AND o.run_id = COALESCE(NULLIF(json_extract(s.target_json, '$.run_id'), ''), si.run_id) "
                "LEFT JOIN evaluation_definitions d "
                "  ON d.definition_id = j.definition_id "
                " AND d.version = j.definition_version "
            )
            where = [
                "r.job_id IS NOT NULL",
                *self._results_current_view_conditions(),
            ]
            where.append(self._production_session_sql(
                "s.service",
                "COALESCE(NULLIF(json_extract(s.target_json, '$.session_id'), ''), "
                "NULLIF(si.session_id, ''), o.session_id)",
            ))
            target_kind_cond = "json_extract(s.target_json, '$.kind') = ?"
            definition_id_expr = "j.definition_id"
            definition_version_expr = "j.definition_version"
        else:
            from_sql = (
                "FROM evaluation_results r "
                "JOIN evaluation_feedback f ON r.feedback_id = f.feedback_id "
                "LEFT JOIN run_owners o ON o.target_service = f.target_service "
                "AND f.target_kind = 'agent_run' "
                "AND o.run_id = json_extract(f.target_json, '$.run_id') "
                "LEFT JOIN evaluation_definitions d "
                "  ON d.definition_id = f.definition_id "
                " AND d.version = f.definition_version "
            )
            # human current 视图（与标注队列分支共用同一谓词模板）
            where = [*self._human_current_view_conditions()]
            where.append(self._production_session_sql(
                "f.target_service",
                "COALESCE(NULLIF(json_extract(f.target_json, '$.session_id'), ''), "
                "CASE WHEN f.target_kind = 'session_feedback' THEN f.target_subject_id END, o.session_id)",
            ))
            target_kind_cond = "f.target_kind = ?"
            definition_id_expr = "f.definition_id"
            definition_version_expr = "f.definition_version"
        if filters["status"] is not None:
            where.append("r.status = ?")
            params.append(filters["status"])
        if filters["provenance"] is not None:
            where.append("r.provenance = ?")
            params.append(filters["provenance"])
        if filters["created_from"] is not None:
            where.append("r.created_at >= ?")
            params.append(filters["created_from"])
        if filters["created_to"] is not None:
            where.append("r.created_at < ?")
            params.append(filters["created_to"])
        if filters["target_kind"] is not None:
            where.append(target_kind_cond)
            params.append(filters["target_kind"])
        output_type_expr = (
            "COALESCE(json_extract(d.definition_json, '$.output_type'), '')"
        )
        day8_expr = "substr(datetime(r.created_at, '+8 hours'), 1, 10)"
        select_sql = (
            f"SELECT {definition_id_expr} AS definition_id, "
            f"{definition_version_expr} AS definition_version, "
            "r.provenance AS provenance, "
            f"{output_type_expr} AS output_type, "
            "r.status AS status, "
            # UTC+8 自然日分桶（运营时区），与 domain utc8_day_bucket 同口径
            f"{day8_expr} AS day8, "
            "r.typed_value_json AS typed_value_json, "
            "COUNT(*) AS cnt "
        )
        return (
            select_sql + from_sql + "WHERE " + " AND ".join(where) + " "
            "GROUP BY " + ", ".join((
                definition_id_expr,
                definition_version_expr,
                "r.provenance",
                output_type_expr,
                "r.status",
                day8_expr,
                "r.typed_value_json",
            )),
            params,
        )

    async def list_annotation_queue(
        self,
        *,
        state: str,
        reason: str,
        threshold: float = _ANNOTATION_DEFAULT_THRESHOLD,
        limit: int = 50,
        cursor: str | None = None,
    ) -> tuple[list[Mapping[str, Any]], str | None]:
        page = await self.list_annotation_queue_page(
            state=state, reason=reason, threshold=threshold,
            limit=limit, cursor=cursor,
        )
        return page["items"], page["next_cursor"]

    async def list_annotation_queue_page(
        self,
        *,
        state: str,
        reason: str,
        threshold: float = _ANNOTATION_DEFAULT_THRESHOLD,
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """标注队列表查询（Task 4）：state（all/pending/annotated）与
        reason（low_score/disputed/anomalous）必须在分页前应用（SQL 阶段
        完成，不以旧队列最近 50 条作候选集），按原结果 ``created_at DESC,
        result_id`` 稳定排序 keyset 分页。

        - ``low_score``：status=value 且（boolean False 或 numeric <
          ``threshold``，threshold 参数化，参考 evaluation_review 判定）；
        - ``anomalous``：status 为 error/skipped；
        - ``disputed``：同 (metric_name, target) 上自动与人工值冲突
          （复用 ``list_disputed_results`` 查询思路，EXISTS 化）；
        - "已标注"判定：actor_ref='dashboard' 的完整线程 latest 人评存在
          且 ``feedback.created_at >= source_result.created_at``（EXISTS
          子查询；口径与 spec 4.4 一致，Application 层组装最终语义，本
          store 只提供行级事实）；
        - 每行附 source_result_id/target 四元组/definition_id+version/
          output_type/typed_value/status/evaluated_at/
          latest_human_feedback（含 revision, created_at, value）；
        - 候选集为 current 视图（排除被取代与 tombstone；human 侧按完整
          线程取 latest）；游标为 v2 不透明 token（fingerprint 绑定
          state/reason/threshold），过滤变更后复用旧游标抛
          EvaluationValidationError；``limit`` 默认 50、最大 200。
        """
        # threshold 校验在 async 入口完成（bool 拒绝、非数值/非有限浮点
        # 抛 EvaluationValidationError；合法数字字符串如 "0.8" 与 0.8
        # 行为一致），禁止裸 ValueError 泄漏或 bool 静默转 1.0
        if isinstance(threshold, bool):
            raise EvaluationValidationError(
                f"threshold 必须是有限数值: {threshold!r}"
            )
        try:
            threshold_value = float(threshold)
        except (TypeError, ValueError):
            raise EvaluationValidationError(
                f"threshold 必须是有限数值: {threshold!r}"
            ) from None
        if not math.isfinite(threshold_value):
            raise EvaluationValidationError(
                f"threshold 必须是有限数值: {threshold!r}"
            )
        return await asyncio.to_thread(
            self._list_annotation_queue_sync,
            state,
            reason,
            threshold_value,
            limit,
            cursor,
        )

    def _list_annotation_queue_sync(
        self,
        state: str,
        reason: str,
        threshold: float,
        limit: int,
        cursor: str | None,
    ) -> dict[str, Any]:
        if state not in _ANNOTATION_STATES:
            raise EvaluationValidationError(
                f"非法标注队列 state: {state!r}，仅允许 {_ANNOTATION_STATES}"
            )
        if reason not in _ANNOTATION_REASONS:
            raise EvaluationValidationError(
                f"非法标注队列 reason: {reason!r}，仅允许 "
                f"{_ANNOTATION_REASONS}"
            )
        if isinstance(threshold, bool) or not math.isfinite(threshold):
            raise EvaluationValidationError("threshold 必须是有限数值")
        if limit <= 0:
            raise EvaluationValidationError("limit 必须为正整数")
        limit = min(limit, _RESULTS_PAGE_MAX_LIMIT)
        fingerprint = _results_filter_fingerprint(
            state=state, reason=reason, threshold=threshold
        )
        boundary: tuple[str, str] | None = None
        if cursor is not None:
            parsed = _parse_result_cursor(cursor)
            if parsed["kind"] != "v2":
                raise EvaluationValidationError(
                    f"标注队列游标格式非法: {cursor!r}"
                )
            if parsed["fp"] != fingerprint:
                raise EvaluationValidationError(
                    "标注队列游标与当前 state/reason/threshold 不匹配"
                    "（fingerprint 不一致），请从首页重新分页"
                )
            boundary = (parsed["created_at"], parsed["result_id"])

        auto_sql = self._annotation_candidates_branch_sql("automatic")
        human_sql = self._annotation_candidates_branch_sql("human")
        conditions: list[str] = []
        params: list[Any] = []
        if reason == "low_score":
            conditions.append(
                "c.status = 'value' AND c.typed_value_json IS NOT NULL "
                "AND (json_type(c.typed_value_json) = 'false' "
                "OR (json_type(c.typed_value_json) IN ('integer','real') "
                "AND json_extract(c.typed_value_json, '$') < ?))"
            )
            params.append(threshold)
        elif reason == "anomalous":
            conditions.append("c.status IN ('error', 'skipped')")
        else:  # disputed
            conditions.append(
                "c.provenance = 'automatic' AND EXISTS ("
                "SELECT 1 FROM evaluation_results h "
                "JOIN evaluation_feedback hf ON h.feedback_id = hf.feedback_id "
                "WHERE h.provenance = 'human' "
                "AND h.metric_name = c.metric_name "
                "AND h.status = 'value' AND c.status = 'value' "
                "AND h.typed_value_json IS NOT NULL "
                "AND c.typed_value_json IS NOT NULL "
                "AND h.typed_value_json != c.typed_value_json "
                "AND hf.target_service = c.target_service "
                "AND hf.target_kind = c.target_kind "
                "AND hf.target_subject_id = c.target_subject_id "
                "AND NOT EXISTS (SELECT 1 FROM evaluation_results sup "
                "  WHERE sup.supersedes_result_id = h.result_id) "
                "AND NOT EXISTS (SELECT 1 FROM evaluation_deletion_tombstones"
                "  ht WHERE ht.subject_kind = 'result' "
                "  AND ht.subject_id = h.result_id))"
            )
        annotated_exists = (
            "EXISTS (SELECT 1 FROM evaluation_feedback df "
            "WHERE df.actor_ref = ? "
            "AND df.target_service = c.target_service "
            "AND df.target_kind = c.target_kind "
            "AND df.target_subject_id = c.target_subject_id "
            "AND df.target_subject_revision = c.target_subject_revision "
            "AND df.definition_id = c.definition_id "
            "AND df.definition_version = c.definition_version "
            "AND df.created_at >= c.created_at "
            "AND NOT EXISTS (SELECT 1 FROM evaluation_deletion_tombstones dt "
            "  WHERE dt.subject_kind = 'feedback' "
            "  AND dt.subject_id = df.feedback_id) "
            "AND " + _feedback_thread_latest_predicate("df") + ")"
        )
        if state == "annotated":
            conditions.append(annotated_exists)
            params.append(_ANNOTATION_DASHBOARD_ACTOR)
        elif state == "pending":
            conditions.append("NOT " + annotated_exists)
            params.append(_ANNOTATION_DASHBOARD_ACTOR)
        count_sql = (
            "SELECT COUNT(*) FROM ( " + auto_sql + " UNION ALL " + human_sql
            + " ) AS c WHERE " + " AND ".join(conditions)
        )
        count_params = tuple(params)
        if boundary is not None:
            conditions.append("(c.created_at, c.result_id) < (?, ?)")
            params.extend(boundary)
        sql = (
            "SELECT c.*, ("
            + _LATEST_FEEDBACK_JSON_SUBQUERY
            + ") AS latest_feedback_json "
            "FROM ( " + auto_sql + " UNION ALL " + human_sql + " ) AS c "
            "WHERE " + " AND ".join(conditions) +
            " ORDER BY c.created_at DESC, c.result_id DESC LIMIT ?"
        )
        params.append(limit + 1)
        with self._connect() as conn:
            # Count the full filtered set, not the rows after the cursor.
            # One read transaction keeps the count and rows consistent.
            conn.execute("BEGIN")
            total_count = conn.execute(count_sql, count_params).fetchone()[0]
            rows = conn.execute(sql, params).fetchall()
        next_cursor: str | None = None
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            next_cursor = _encode_result_cursor_v2(
                fingerprint, None, last["created_at"], last["result_id"]
            )
        items = [
            {
                "source_result_id": row["result_id"],
                "created_at": row["created_at"],
                "provenance": row["provenance"],
                "metric_name": row["metric_name"],
                "status": row["status"],
                "typed_value": _json_loads(row["typed_value_json"], None),
                "evaluated_at": row["evaluated_at"],
                "target_service": row["target_service"],
                "target_kind": row["target_kind"],
                "target_subject_id": row["target_subject_id"],
                "target_subject_revision": row["target_subject_revision"],
                "definition_id": row["definition_id"],
                "definition_version": row["definition_version"],
                "output_type": row["output_type"],
                "latest_human_feedback": (
                    json.loads(row["latest_feedback_json"])
                    if row["latest_feedback_json"]
                    else None
                ),
            }
            for row in rows
        ]
        return {
            "items": items, "next_cursor": next_cursor,
            "total_count": total_count,
            "total_pages": max(1, (total_count + limit - 1) // limit),
        }

    def _annotation_candidates_branch_sql(self, branch: str) -> str:
        """标注队列候选集分支（automatic/human），current 视图。"""
        if branch == "automatic":
            from_sql = (
                "FROM evaluation_results r "
                "JOIN evaluation_jobs j ON r.job_id = j.job_id "
                "JOIN evaluation_samples s ON j.sample_id = s.sample_id "
                "LEFT JOIN evaluation_definitions d "
                "  ON d.definition_id = j.definition_id "
                " AND d.version = j.definition_version "
            )
            where = [
                "r.job_id IS NOT NULL",
                *self._results_current_view_conditions(),
            ]
            target_columns = (
                "s.service AS target_service, "
                "json_extract(s.target_json, '$.kind') AS target_kind, "
                "json_extract(s.target_json, '$.subject_id') "
                "  AS target_subject_id, "
                "json_extract(s.target_json, '$.subject_revision') "
                "  AS target_subject_revision, "
            )
            definition_columns = (
                "j.definition_id AS definition_id, "
                "j.definition_version AS definition_version, "
            )
        else:
            from_sql = (
                "FROM evaluation_results r "
                "JOIN evaluation_feedback f ON r.feedback_id = f.feedback_id "
                "LEFT JOIN evaluation_definitions d "
                "  ON d.definition_id = f.definition_id "
                " AND d.version = f.definition_version "
            )
            where = [*self._human_current_view_conditions()]
            target_columns = (
                "f.target_service AS target_service, "
                "f.target_kind AS target_kind, "
                "f.target_subject_id AS target_subject_id, "
                "f.target_subject_revision AS target_subject_revision, "
            )
            definition_columns = (
                "f.definition_id AS definition_id, "
                "f.definition_version AS definition_version, "
            )
        return (
            "SELECT r.result_id AS result_id, "
            "r.created_at AS created_at, "
            "r.provenance AS provenance, "
            "r.metric_name AS metric_name, "
            "r.status AS status, "
            "r.typed_value_json AS typed_value_json, "
            "r.evaluated_at AS evaluated_at, "
            + target_columns
            + definition_columns
            + "COALESCE(json_extract(d.definition_json, '$.output_type'), "
            "'') AS output_type "
            + from_sql
            + "WHERE " + " AND ".join(where)
        )

    # ------------------------------------------------------------------
    # Sink configs
    # ------------------------------------------------------------------

    async def save_sink_config(self, config: Mapping[str, Any]) -> None:
        return await asyncio.to_thread(self._save_sink_config_sync, config)

    def _save_sink_config_sync(self, config: Mapping[str, Any]) -> None:
        for key in ("sink", "project", "definition_version",
                    "external_score_config_id"):
            if not config.get(key):
                raise ValueError(f"sink_config 需要 {key}")
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO evaluation_sink_configs (sink, project, "
                "definition_version, external_score_config_id, schema_hash, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(sink, project, definition_version) DO UPDATE SET "
                "external_score_config_id = excluded.external_score_config_id, "
                "schema_hash = excluded.schema_hash, "
                "updated_at = excluded.updated_at",
                (
                    config["sink"],
                    config["project"],
                    config["definition_version"],
                    config["external_score_config_id"],
                    config.get("schema_hash") or "",
                    _iso(),
                ),
            )
            conn.commit()

    async def get_sink_config(
        self, sink: str, project: str, definition_version: str
    ) -> Mapping[str, Any]:
        return await asyncio.to_thread(
            self._get_sink_config_sync, sink, project, definition_version
        )

    def _get_sink_config_sync(
        self, sink: str, project: str, definition_version: str
    ) -> Mapping[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM evaluation_sink_configs WHERE sink = ? "
                "AND project = ? AND definition_version = ?",
                (sink, project, definition_version),
            ).fetchone()
        if row is None:
            raise EvaluationNotFoundError(
                f"sink_config not found: {sink}/{project}/{definition_version}"
            )
        return _row_to_dict(row)

    # ------------------------------------------------------------------
    # Producer state (high-watermark)
    # ------------------------------------------------------------------

    async def save_producer_state(self, record: Mapping[str, Any]) -> None:
        return await asyncio.to_thread(self._save_producer_state_sync, record)

    def _save_producer_state_sync(self, record: Mapping[str, Any]) -> None:
        producer_id = record.get("producer_id")
        counter_epoch = record.get("counter_epoch")
        sequence = record.get("sequence")
        if not producer_id or counter_epoch is None or sequence is None:
            raise ValueError(
                "producer_state 需要 producer_id/counter_epoch/sequence"
            )
        sequence = int(sequence)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT sequence FROM evaluation_producer_state "
                    "WHERE producer_id = ? AND counter_epoch = ?",
                    (producer_id, counter_epoch),
                ).fetchone()
                if row is not None and sequence <= row["sequence"]:
                    conn.rollback()
                    raise EvaluationStaleSequenceError(
                        f"producer_state 只接受更高 sequence: "
                        f"producer={producer_id} epoch={counter_epoch} "
                        f"当前={row['sequence']} 收到={sequence}"
                    )
                conn.execute(
                    "INSERT INTO evaluation_producer_state (producer_id, "
                    "counter_epoch, sequence, eligible_count, selected_count, "
                    "captured_count, capture_error_count, queue_full_count, "
                    "observed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(producer_id, counter_epoch) DO UPDATE SET "
                    "sequence = excluded.sequence, "
                    "eligible_count = excluded.eligible_count, "
                    "selected_count = excluded.selected_count, "
                    "captured_count = excluded.captured_count, "
                    "capture_error_count = excluded.capture_error_count, "
                    "queue_full_count = excluded.queue_full_count, "
                    "observed_at = excluded.observed_at",
                    (
                        producer_id,
                        counter_epoch,
                        sequence,
                        int(record.get("eligible_count") or 0),
                        int(record.get("selected_count") or 0),
                        int(record.get("captured_count") or 0),
                        int(record.get("capture_error_count") or 0),
                        int(record.get("queue_full_count") or 0),
                        _iso(record.get("observed_at"))
                        if isinstance(record.get("observed_at"), datetime)
                        else (record.get("observed_at") or _iso()),
                    ),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    async def get_producer_state(
        self, producer_id: str, counter_epoch: str
    ) -> Mapping[str, Any]:
        return await asyncio.to_thread(
            self._get_producer_state_sync, producer_id, counter_epoch
        )

    def _get_producer_state_sync(
        self, producer_id: str, counter_epoch: str
    ) -> Mapping[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM evaluation_producer_state "
                "WHERE producer_id = ? AND counter_epoch = ?",
                (producer_id, counter_epoch),
            ).fetchone()
        if row is None:
            raise EvaluationNotFoundError(
                f"producer_state not found: {producer_id}/{counter_epoch}"
            )
        return _row_to_dict(row)

    # ------------------------------------------------------------------
    # Snapshot reference registry (T4 EvidenceStore support)
    # ------------------------------------------------------------------

    async def list_samples_by_snapshot_ref(
        self, snapshot_ref: str
    ) -> list[Mapping[str, Any]]:
        """按 snapshot_ref 查询登记的引用行（T4 回收/到期撤销与读取所需
        的最小查询；行形态与 load_sample 一致，按 created_at, sample_id
        稳定排序）。"""
        return await asyncio.to_thread(
            self._list_samples_by_snapshot_ref_sync, snapshot_ref
        )

    def _list_samples_by_snapshot_ref_sync(
        self, snapshot_ref: str
    ) -> list[Mapping[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM evaluation_samples WHERE snapshot_ref = ? "
                "ORDER BY created_at, sample_id",
                (snapshot_ref,),
            ).fetchall()
        samples = []
        for row in rows:
            sample = _row_to_dict(row)
            sample["target"] = _json_loads(sample.pop("target_json"), {})
            sample.pop("payload_hash", None)
            samples.append(sample)
        return samples

    async def clear_sample_snapshot_ref(
        self, sample_id: str, snapshot_ref: str
    ) -> bool:
        """CAS 清除 sample 行的快照内容引用（T4 到期撤销流程：仅当当前
        snapshot_ref 与传入值一致时清空 ref/hash，返回是否清除）。"""
        return await asyncio.to_thread(
            self._clear_sample_snapshot_ref_sync, sample_id, snapshot_ref
        )

    def _clear_sample_snapshot_ref_sync(
        self, sample_id: str, snapshot_ref: str
    ) -> bool:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            updated = conn.execute(
                "UPDATE evaluation_samples SET snapshot_ref = '', "
                "snapshot_hash = '' WHERE sample_id = ? AND snapshot_ref = ?",
                (sample_id, snapshot_ref),
            ).rowcount
            conn.commit()
        return updated == 1

    async def revoke_queued_jobs_for_samples(
        self,
        sample_ids: Sequence[str],
        *,
        now: datetime | None = None,
    ) -> list[str]:
        """撤销无法继续执行的排队 job（queued -> cancelled，经 domain
        state.py 校验，CAS 限定 status='queued'），返回被撤销的 job_id。
        running/终态 job 不受影响：running 由 lease 约束可自然收敛，
        终态不可迁移。"""
        return await asyncio.to_thread(
            self._revoke_queued_jobs_for_samples_sync, list(sample_ids), now
        )

    def _revoke_queued_jobs_for_samples_sync(
        self, sample_ids: list[str], now: datetime | None
    ) -> list[str]:
        now_str = _iso(now)
        cancelled = transition_job_status(
            EvaluationJobStatus.queued, EvaluationJobStatus.cancelled
        ).value
        revoked: list[str] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for sample_id in sample_ids:
                rows = conn.execute(
                    "SELECT job_id FROM evaluation_jobs "
                    "WHERE sample_id = ? AND status = 'queued'",
                    (sample_id,),
                ).fetchall()
                for row in rows:
                    updated = conn.execute(
                        "UPDATE evaluation_jobs SET status = ?, "
                        "lease_expiry = NULL, updated_at = ? "
                        "WHERE job_id = ? AND status = 'queued'",
                        (cancelled, now_str, row["job_id"]),
                    ).rowcount
                    if updated == 1:
                        revoked.append(row["job_id"])
            conn.commit()
        return revoked

    # ------------------------------------------------------------------
    # Deletion tombstones (T18 prerequisite)
    # ------------------------------------------------------------------

    async def e2e_session_source(self, service: str, session_id: str) -> str | None:
        def lookup() -> str | None:
            with self._connect() as conn:
                return traffic.session_source(conn, service, session_id)

        return await asyncio.to_thread(lookup)

    async def record_deletion_tombstone(
        self, tombstone: Mapping[str, Any]
    ) -> str:
        """幂等写入删除 tombstone：同 (kind, id, revision) 重复删除事件
        返回原 tombstone_id，不产生重复行。"""
        return await asyncio.to_thread(
            self._record_deletion_tombstone_sync, tombstone
        )

    def _record_deletion_tombstone_sync(
        self, tombstone: Mapping[str, Any]
    ) -> str:
        subject_kind = tombstone.get("subject_kind")
        subject_id = tombstone.get("subject_id")
        if not subject_kind or not subject_id:
            raise ValueError("tombstone 需要 subject_kind 与 subject_id")
        subject_revision = tombstone.get("subject_revision") or ""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT tombstone_id FROM evaluation_deletion_tombstones "
                "WHERE subject_kind = ? AND subject_id = ? "
                "AND subject_revision = ?",
                (subject_kind, subject_id, subject_revision),
            ).fetchone()
            if row is not None:
                conn.commit()
                return row["tombstone_id"]
            tombstone_id = tombstone.get("tombstone_id") or uuid4().hex
            conn.execute(
                "INSERT INTO evaluation_deletion_tombstones (tombstone_id, "
                "subject_kind, subject_id, subject_revision, reason, "
                "payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    tombstone_id,
                    subject_kind,
                    subject_id,
                    subject_revision,
                    tombstone.get("reason") or "",
                    _json_dumps(tombstone.get("payload") or {}),
                    _iso(),
                ),
            )
            traffic.clear_session(conn, subject_kind, subject_id)
            conn.commit()
            return tombstone_id

    async def record_deletion_tombstones_batch(
        self, tombstones: Sequence[Mapping[str, Any]]
    ) -> list[bool]:
        """批量幂等写入删除 tombstone（T18/N1：级联合并为单事务，消除
        N+1 逐条事务）。同 (kind, id, revision) 已存在的行跳过不重复
        写入；返回与输入对齐的 inserted 标记列表（重复删除事件全 False，
        调用方据此做幂等去重计数）。"""
        return await asyncio.to_thread(
            self._record_deletion_tombstones_batch_sync, list(tombstones)
        )

    def _record_deletion_tombstones_batch_sync(
        self, tombstones: list[Mapping[str, Any]]
    ) -> list[bool]:
        now = _iso()
        inserted: list[bool] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for tombstone in tombstones:
                    subject_kind = tombstone.get("subject_kind")
                    subject_id = tombstone.get("subject_id")
                    if not subject_kind or not subject_id:
                        raise ValueError(
                            "tombstone 需要 subject_kind 与 subject_id"
                        )
                    subject_revision = tombstone.get("subject_revision") or ""
                    row = conn.execute(
                        "SELECT 1 FROM evaluation_deletion_tombstones "
                        "WHERE subject_kind = ? AND subject_id = ? "
                        "AND subject_revision = ?",
                        (subject_kind, subject_id, subject_revision),
                    ).fetchone()
                    if row is not None:
                        inserted.append(False)
                        continue
                    conn.execute(
                        "INSERT INTO evaluation_deletion_tombstones "
                        "(tombstone_id, subject_kind, subject_id, "
                        "subject_revision, reason, payload_json, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            tombstone.get("tombstone_id") or uuid4().hex,
                            subject_kind,
                            subject_id,
                            subject_revision,
                            tombstone.get("reason") or "",
                            _json_dumps(tombstone.get("payload") or {}),
                            now,
                        ),
                    )
                    traffic.clear_session(conn, subject_kind, subject_id)
                    inserted.append(True)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return inserted

    async def is_subject_deleted(
        self, subject_kind: str, subject_id: str, subject_revision: str = ""
    ) -> bool:
        return await asyncio.to_thread(
            self._is_subject_deleted_sync,
            subject_kind,
            subject_id,
            subject_revision,
        )

    def _is_subject_deleted_sync(
        self, subject_kind: str, subject_id: str, subject_revision: str
    ) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM evaluation_deletion_tombstones "
                "WHERE subject_kind = ? AND subject_id = ? "
                "AND subject_revision = ?",
                (subject_kind, subject_id, subject_revision),
            ).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # T18 deletion propagation gates (tombstone 复核)
    # ------------------------------------------------------------------

    # 文档类 subject_kind 词表变体：T16 线上捕获写 'document'，T3 早期
    # 适配器/夹具可能写 'document_revision'——tombstone 匹配按变体集合
    # 等价（同 subject_id + revision 语义一致）
    _DOCUMENT_KIND_VARIANTS: tuple[str, str] = (
        "document",
        "document_revision",
    )

    async def has_deletion_tombstone(
        self,
        subject_kind: str,
        subject_id: str,
        subject_revision: str,
    ) -> bool:
        """tombstone 命中查询（T8 组合根装配：AnnotationService
        tombstone_reader 读侧门禁适配，spec 4.4）。

        匹配语义与写侧门禁共用 _subject_blocked_by_tombstone：document
        类按词表变体等价；空串 revision tombstone 覆盖整个主体。"""
        return await asyncio.to_thread(
            self._has_deletion_tombstone_sync,
            subject_kind,
            subject_id,
            subject_revision,
        )

    def _has_deletion_tombstone_sync(
        self,
        subject_kind: str,
        subject_id: str,
        subject_revision: str,
    ) -> bool:
        with self._connect() as conn:
            return self._subject_blocked_by_tombstone(
                conn, subject_kind, subject_id, subject_revision
            )

    def _subject_blocked_by_tombstone(
        self,
        conn: sqlite3.Connection,
        subject_kind: str,
        subject_id: str,
        subject_revision: str,
    ) -> bool:
        """单主体 (kind, id, revision) 的 tombstone 命中判断（写侧门禁
        共用：样本 evidence_targets 条目、feedback 目标、job 领取前置）。

        document 类按词表变体等价；revision 空串 tombstone 表示整个主体
        被删，匹配任意 revision。"""
        if not subject_kind or not subject_id:
            return False
        variants: tuple[str, ...]
        if subject_kind in self._DOCUMENT_KIND_VARIANTS:
            variants = self._DOCUMENT_KIND_VARIANTS
        else:
            variants = (subject_kind,)
        placeholders = ", ".join("?" for _ in variants)
        row = conn.execute(
            "SELECT 1 FROM evaluation_deletion_tombstones "
            f"WHERE subject_kind IN ({placeholders}) "
            "AND subject_id = ? "
            "AND (subject_revision = '' OR subject_revision = ? OR ?) "
            "LIMIT 1",
            (*variants, subject_id, subject_revision or "",
             subject_kind in self._DOCUMENT_KIND_VARIANTS and not subject_revision),
        ).fetchone()
        return row is not None

    def _sample_blocked_by_tombstone(
        self, conn: sqlite3.Connection, sample: Mapping[str, Any]
    ) -> bool:
        """样本 evidence_targets 任一条目命中 tombstone 即拒绝（写侧门禁）。"""
        for target in sample.get("evidence_targets") or ():
            if not isinstance(target, Mapping):
                continue
            if self._subject_blocked_by_tombstone(
                conn,
                target.get("subject_kind") or "",
                target.get("subject_id") or "",
                target.get("subject_revision") or "",
            ):
                return True
        return False

    async def is_sample_evidence_deleted(self, sample_id: str) -> bool:
        """Read-side evidence guard uses the same tombstone join as commit."""
        return await asyncio.to_thread(self._is_sample_evidence_deleted_sync, sample_id)

    def _is_sample_evidence_deleted_sync(self, sample_id: str) -> bool:
        with self._connect() as conn:
            return self._sample_id_blocked_by_tombstone(conn, sample_id)

    def _sample_id_blocked_by_tombstone(
        self, conn: sqlite3.Connection, sample_id: str
    ) -> bool:
        """按 sample_id 经 evidence_targets 反向索引复核 tombstone（提交
        门禁：删除期间运行中 Judge 返回不得提交）。"""
        row = conn.execute(
            "SELECT 1 WHERE EXISTS ("
            "  SELECT 1 FROM evaluation_evidence_targets et "
            "  LEFT JOIN evaluation_deletion_tombstones t ON "
            + self._TOMBSTONE_MATCH_ON +
            "  WHERE et.sample_id = ? AND t.tombstone_id IS NOT NULL"
            ")",
            (sample_id,),
        ).fetchone()
        return row is not None

    def _delivery_blocked_by_tombstone(
        self, conn: sqlite3.Connection, delivery_id: str
    ) -> bool:
        """投递维度 tombstone 复核（claim / freeze / verified 门禁共用）。

        命中条件：投递所属 result 被 result 级 tombstone 删除，或 result
        对应样本的任一 evidence_targets 条目命中 subject 级 tombstone。
        """
        row = conn.execute(
            "SELECT 1 WHERE EXISTS ("
            "  SELECT 1 FROM evaluation_deliveries dd "
            "  JOIN evaluation_results r ON dd.result_id = r.result_id "
            "  LEFT JOIN evaluation_jobs j ON r.job_id = j.job_id "
            "  LEFT JOIN evaluation_evidence_targets et "
            "    ON et.sample_id = j.sample_id "
            "  LEFT JOIN evaluation_deletion_tombstones t ON "
            + self._TOMBSTONE_MATCH_ON +
            "  WHERE dd.delivery_id = ? "
            "    AND (t.tombstone_id IS NOT NULL "
            "         OR EXISTS (SELECT 1 FROM evaluation_deletion_tombstones t2 "
            "                    WHERE t2.subject_kind = 'result' "
            "                    AND t2.subject_id = dd.result_id))"
            ")",
            (delivery_id,),
        ).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # Deletion tasks (persistent; consumer T18 — minimal T3 scope)
    # ------------------------------------------------------------------

    async def save_deletion_task(self, task: Mapping[str, Any]) -> str:
        """幂等登记外部删除任务：同 (sink, subject, external_id) 重复
        登记返回原 task_id。external_id 允许为 NULL（预登记，external_id
        未知）；DB 层 UNIQUE 对 NULL 视为互异，因此 NULL 情形的幂等由本
        方法的显式 SELECT（``external_id IS ?``）保证。"""
        return await asyncio.to_thread(self._save_deletion_task_sync, task)

    def _save_deletion_task_sync(self, task: Mapping[str, Any]) -> str:
        sink = task.get("sink")
        subject_kind = task.get("subject_kind")
        subject_id = task.get("subject_id")
        if not sink or not subject_kind or not subject_id:
            raise ValueError("deletion_task 需要 sink/subject_kind/subject_id")
        subject_revision = task.get("subject_revision") or ""
        external_id = task.get("external_id")
        now = _iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT task_id FROM evaluation_deletion_tasks "
                "WHERE sink = ? AND subject_kind = ? AND subject_id = ? "
                "AND subject_revision = ? AND external_id IS ?",
                (sink, subject_kind, subject_id, subject_revision, external_id),
            ).fetchone()
            if row is not None:
                conn.commit()
                return row["task_id"]
            task_id = task.get("task_id") or uuid4().hex
            conn.execute(
                "INSERT INTO evaluation_deletion_tasks (task_id, sink, "
                "external_id, subject_kind, subject_id, subject_revision, "
                "result_id, status, attempt_count, next_retry_at, "
                "last_error_type, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    sink,
                    external_id,
                    subject_kind,
                    subject_id,
                    subject_revision,
                    task.get("result_id"),
                    task.get("status") or "pending",
                    int(task.get("attempt_count") or 0),
                    task.get("next_retry_at"),
                    task.get("last_error_type"),
                    now,
                    now,
                ),
            )
            conn.commit()
            return task_id

    async def list_deletion_tasks(
        self,
        *,
        status: str | None = None,
        statuses: Sequence[str] | None = None,
        limit: int = 1000,
    ) -> list[Mapping[str, Any]]:
        """按状态查询删除任务。

        ``statuses``（24 项三方审阅 #10）：状态集合 SQL 下推——runner
        扫描窗口（LIMIT 截断）不得被历史 done 行挤占，否则累计 1000 条
        完成记录后新 pending 任务永久饥饿。与单值 ``status`` 互斥。"""
        if statuses is not None and status is not None:
            raise EvaluationValidationError(
                "list_deletion_tasks 的 status 与 statuses 不可同时指定"
            )
        return await asyncio.to_thread(
            self._list_deletion_tasks_sync, status, statuses, limit
        )

    async def find_deletion_task(
        self,
        *,
        sink: str,
        subject_kind: str,
        subject_id: str,
        external_id: str,
    ) -> Mapping[str, Any] | None:
        """按 (sink, subject, external_id) 精确存在性查询（T18/Mi5：级联
        去重不受 list_deletion_tasks limit 截断影响）。"""
        return await asyncio.to_thread(
            self._find_deletion_task_sync,
            sink,
            subject_kind,
            subject_id,
            external_id,
        )

    def _find_deletion_task_sync(
        self,
        sink: str,
        subject_kind: str,
        subject_id: str,
        external_id: str,
    ) -> Mapping[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM evaluation_deletion_tasks "
                "WHERE sink = ? AND subject_kind = ? AND subject_id = ? "
                "AND external_id IS ? LIMIT 1",
                (sink, subject_kind, subject_id, external_id),
            ).fetchone()
        return _row_to_dict(row) if row is not None else None

    def _list_deletion_tasks_sync(
        self,
        status: str | None,
        statuses: Sequence[str] | None,
        limit: int,
    ) -> list[Mapping[str, Any]]:
        sql = "SELECT * FROM evaluation_deletion_tasks"
        params: list[Any] = []
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            sql += f" WHERE status IN ({placeholders})"
            params.extend(statuses)
        elif status is not None:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY created_at, task_id LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_dict(row) for row in rows]

    async def get_deletion_task(self, task_id: str) -> Mapping[str, Any]:
        return await asyncio.to_thread(self._get_deletion_task_sync, task_id)

    def _get_deletion_task_sync(self, task_id: str) -> Mapping[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM evaluation_deletion_tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        if row is None:
            raise EvaluationNotFoundError(
                f"deletion_task not found: {task_id}"
            )
        return _row_to_dict(row)

    async def update_deletion_task(
        self,
        task_id: str,
        *,
        status: str | None = None,
        external_id: str | None = None,
        error_type: str | None = None,
        next_retry_at: str | None = None,
        bump_attempt: bool = False,
    ) -> Mapping[str, Any]:
        """单行原地更新（无历史表，T18 扩展重试语义）：None 参数保持
        原值；status 走表级 CHECK 封闭集校验，非法值抛
        sqlite3.IntegrityError。"""
        return await asyncio.to_thread(
            self._update_deletion_task_sync,
            task_id,
            status,
            external_id,
            error_type,
            next_retry_at,
            bump_attempt,
        )

    def _update_deletion_task_sync(
        self,
        task_id: str,
        status: str | None,
        external_id: str | None,
        error_type: str | None,
        next_retry_at: str | None,
        bump_attempt: bool,
    ) -> Mapping[str, Any]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT task_id FROM evaluation_deletion_tasks "
                    "WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    raise EvaluationNotFoundError(
                        f"deletion_task not found: {task_id}"
                    )
                conn.execute(
                    "UPDATE evaluation_deletion_tasks SET "
                    "status = COALESCE(?, status), "
                    "external_id = COALESCE(?, external_id), "
                    "last_error_type = COALESCE(?, last_error_type), "
                    "next_retry_at = COALESCE(?, next_retry_at), "
                    "attempt_count = attempt_count + ?, updated_at = ? "
                    "WHERE task_id = ?",
                    (
                        status,
                        external_id,
                        error_type,
                        next_retry_at,
                        1 if bump_attempt else 0,
                        _iso(),
                        task_id,
                    ),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return self._get_deletion_task_sync(task_id)

    # ------------------------------------------------------------------
    # T18 deletion propagation cascade queries
    # ------------------------------------------------------------------

    async def list_result_ids_for_samples(
        self, sample_ids: Sequence[str]
    ) -> list[str]:
        """按样本集合查询全部关联 result id（删除级联：结果 tombstone）。"""
        return await asyncio.to_thread(
            self._list_result_ids_for_samples_sync, list(sample_ids)
        )

    def _list_result_ids_for_samples_sync(
        self, sample_ids: list[str]
    ) -> list[str]:
        ids = [s for s in sample_ids if s]
        if not ids:
            return []
        placeholders = ", ".join("?" for _ in ids)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT r.result_id FROM evaluation_results r "
                "JOIN evaluation_jobs j ON r.job_id = j.job_id "
                f"WHERE j.sample_id IN ({placeholders}) "
                "ORDER BY r.result_id",
                ids,
            ).fetchall()
        return [r["result_id"] for r in rows]

    async def list_feedback_ids_by_subject(
        self,
        target_subject_id: str,
        *,
        target_kind: str | None = None,
    ) -> list[str]:
        """按反馈目标主体查询 feedback id（删除级联：反馈 tombstone）。

        ``target_kind`` 可选限定（如 'agent_run'）：同 id 跨主体类别不串
        扰（session 与 agent_run 的 id 空间独立，删除级联按类别过滤）。"""
        return await asyncio.to_thread(
            self._list_feedback_ids_by_subject_sync, target_subject_id, target_kind
        )

    def _list_feedback_ids_by_subject_sync(
        self, target_subject_id: str, target_kind: str | None
    ) -> list[str]:
        sql = (
            "SELECT feedback_id FROM evaluation_feedback "
            "WHERE target_subject_id = ?"
        )
        params: list[Any] = [target_subject_id]
        if target_kind is not None:
            sql += " AND target_kind = ?"
            params.append(target_kind)
        sql += " ORDER BY created_at, feedback_id"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [r["feedback_id"] for r in rows]

    async def list_evidence_subject_ids(
        self, sample_ids: Sequence[str], subject_kind: str
    ) -> list[str]:
        """按样本集合提取指定类别的反向索引主体 id（去重）。

        T18 删除级联消费：会话删除时从待级联样本的 evidence_targets 提取
        该会话名下的 agent_run 主体 id，进而定位 target 为这些 agent_run
        的 feedback 一并纳入级联。"""
        return await asyncio.to_thread(
            self._list_evidence_subject_ids_sync, list(sample_ids), subject_kind
        )

    def _list_evidence_subject_ids_sync(
        self, sample_ids: list[str], subject_kind: str
    ) -> list[str]:
        ids = [s for s in sample_ids if s]
        if not ids:
            return []
        placeholders = ", ".join("?" for _ in ids)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT subject_id FROM evaluation_evidence_targets "
                f"WHERE sample_id IN ({placeholders}) "
                "AND subject_kind = ? ORDER BY subject_id",
                (*ids, subject_kind),
            ).fetchall()
        return [r["subject_id"] for r in rows]

    async def list_deliveries_for_samples(
        self, sample_ids: Sequence[str]
    ) -> list[Mapping[str, Any]]:
        """按样本集合查询投递行（删除级联：external_id 删除任务登记）。

        返回最小投影：delivery_id / result_id / sink / external_id /
        status（按 created_at, delivery_id 稳定排序）。"""
        return await asyncio.to_thread(
            self._list_deliveries_for_samples_sync, list(sample_ids)
        )

    def _list_deliveries_for_samples_sync(
        self, sample_ids: list[str]
    ) -> list[Mapping[str, Any]]:
        ids = [s for s in sample_ids if s]
        if not ids:
            return []
        placeholders = ", ".join("?" for _ in ids)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT d.delivery_id, d.result_id, d.sink, d.external_id, "
                "d.status FROM evaluation_deliveries d "
                "JOIN evaluation_results r ON d.result_id = r.result_id "
                "JOIN evaluation_jobs j ON r.job_id = j.job_id "
                f"WHERE j.sample_id IN ({placeholders}) "
                "ORDER BY d.created_at, d.delivery_id",
                ids,
            ).fetchall()
        return [_row_to_dict(row) for row in rows]

    async def unlink_deliveries_for_samples(
        self,
        sample_ids: Sequence[str],
        *,
        error_type: str,
        now: datetime | None = None,
    ) -> int:
        """撤销已删主体样本的无租约在途投递（pending/retry_wait ->
        unlinked，经 domain 状态机校验；T18 删除传播）。

        持有活跃租约（lease_expiry 未过期）的投递不动：其发送状态由
        claim/freeze/verified 三处 tombstone 门禁与外部删除任务收敛。
        返回改判条数。"""
        return await asyncio.to_thread(
            self._unlink_deliveries_for_samples_sync,
            list(sample_ids),
            error_type,
            now,
        )

    def _unlink_deliveries_for_samples_sync(
        self, sample_ids: list[str], error_type: str, now: datetime | None
    ) -> int:
        now_str = _iso(now)
        ids = [s for s in sample_ids if s]
        if not ids:
            return 0
        placeholders = ", ".join("?" for _ in ids)
        unlinked = EvaluationDeliveryStatus.unlinked.value
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                rows = conn.execute(
                    "SELECT d.delivery_id, d.status FROM evaluation_deliveries d "
                    "JOIN evaluation_results r ON d.result_id = r.result_id "
                    "JOIN evaluation_jobs j ON r.job_id = j.job_id "
                    f"WHERE j.sample_id IN ({placeholders}) "
                    "AND d.status IN ('pending', 'retry_wait') "
                    "AND (d.lease_expiry IS NULL OR d.lease_expiry <= ?)",
                    (*ids, now_str),
                ).fetchall()
                count = 0
                for row in rows:
                    # 经状态机校验（pending/retry_wait -> unlinked 合法）
                    new_status = transition_delivery_status(
                        row["status"], EvaluationDeliveryStatus.unlinked
                    ).value
                    updated = conn.execute(
                        "UPDATE evaluation_deliveries SET status = ?, "
                        "last_error_type = ?, next_retry_at = NULL, "
                        "updated_at = ? WHERE delivery_id = ? "
                        "AND status = ?",
                        (
                            new_status,
                            error_type,
                            now_str,
                            row["delivery_id"],
                            row["status"],
                        ),
                    ).rowcount
                    count += updated
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return count

    # ------------------------------------------------------------------
    # T6 worker extensions: heartbeat / cancel / fail / call attempts
    # ------------------------------------------------------------------

    async def heartbeat_job(
        self,
        job_id: str,
        lease_token: str,
        *,
        lease_seconds: int,
        now: datetime | None = None,
    ) -> bool:
        """续租：CAS 限定 job 仍为 running 且 lease_token 匹配最新持有者。

        续租成功返回 True；token 过期（被重新领取）或 job 已终结返回
        False，调用方应停止续租并放弃该 job 的后续提交。"""
        return await asyncio.to_thread(
            self._heartbeat_job_sync, job_id, lease_token, lease_seconds, now
        )

    def _heartbeat_job_sync(
        self, job_id: str, lease_token: str, lease_seconds: int, now: datetime | None
    ) -> bool:
        now_dt = now or _utcnow()
        expiry_str = _iso(now_dt + timedelta(seconds=lease_seconds))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            updated = conn.execute(
                "UPDATE evaluation_jobs SET lease_expiry = ?, updated_at = ? "
                "WHERE job_id = ? AND lease_token = ? AND status = 'running'",
                (expiry_str, _iso(now_dt), job_id, lease_token),
            ).rowcount
            conn.commit()
        return updated == 1

    async def cancel_job(self, job_id: str, *, now: datetime | None = None) -> bool:
        """取消 queued 或 running 的 job（经 domain 状态机校验）。

        running 取消会同时清空 lease token：任何携带旧 token 的在途结果
        提交因此 fail closed（EvaluationLeaseError），已发生的费用与
        attempts 保留。终态 job 返回 False。"""
        return await asyncio.to_thread(self._cancel_job_sync, job_id, now)

    def _cancel_job_sync(self, job_id: str, now: datetime | None) -> bool:
        now_str = _iso(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT status FROM evaluation_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                conn.rollback()
                raise EvaluationNotFoundError(f"job not found: {job_id}")
            status = row["status"]
            if status not in ("queued", "running"):
                conn.rollback()
                return False
            cancelled = transition_job_status(status, "cancelled").value
            updated = conn.execute(
                "UPDATE evaluation_jobs SET status = ?, lease_owner = NULL, "
                "lease_token = NULL, lease_expiry = NULL, updated_at = ? "
                "WHERE job_id = ? AND status = ?",
                (cancelled, now_str, job_id, status),
            ).rowcount
            conn.commit()
        return updated == 1

    async def fail_job(
        self,
        job_id: str,
        *,
        lease_token: str,
        error_type: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """running -> error 终态迁移（worker 重试耗尽/期限越过/超能力）。

        CAS 限定 lease_token 为最新持有者；token 过期（被重新领取）返回
        False，由新持有者决定终态。error_type 记入 jobs.error_type。"""
        return await asyncio.to_thread(
            self._fail_job_sync, job_id, lease_token, error_type, now
        )

    def _fail_job_sync(
        self, job_id: str, lease_token: str, error_type: str | None, now: datetime | None
    ) -> bool:
        now_str = _iso(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            updated = conn.execute(
                "UPDATE evaluation_jobs SET status = ?, error_type = ?, "
                "lease_expiry = NULL, updated_at = ? "
                "WHERE job_id = ? AND lease_token = ? AND status = 'running'",
                (
                    transition_job_status("running", "error").value,
                    error_type,
                    now_str,
                    job_id,
                    lease_token,
                ),
            ).rowcount
            conn.commit()
        return updated == 1

    async def append_call_attempt(
        self, job_id: str, **fields: Any
    ) -> Mapping[str, Any]:
        """为一次真实 evaluator 调用追加 attempt 行（spec 6.4 重试留痕）。

        attempt_index 取自 BEGIN IMMEDIATE 事务内读取的
        ``jobs.attempt_count`` 并与计数器 +1 同事务提交：并发 claimer /
        迟到 worker 串行化后各得唯一 index，不会撞
        ``UNIQUE(job_id, attempt_index)``。字段与 attempts 列一一对应
        （judge_request/judge_model/usage_known/input_tokens/output_tokens/
        total_tokens/cost_usd/pricing_version/started_at/ended_at/
        error_type/output_ref）。"""
        return await asyncio.to_thread(self._append_call_attempt_sync, job_id, fields)

    def _append_call_attempt_sync(
        self, job_id: str, fields: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        now = _iso()
        attempt_id = fields.get("attempt_id") or uuid4().hex
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT attempt_count FROM evaluation_jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    raise EvaluationNotFoundError(f"job not found: {job_id}")
                attempt_index = int(row["attempt_count"])
                conn.execute(
                    "INSERT INTO evaluation_attempts (attempt_id, job_id, "
                    "attempt_index, judge_request_json, judge_model, "
                    "usage_known, input_tokens, output_tokens, total_tokens, "
                    "cost_usd, pricing_version, started_at, ended_at, "
                    "error_type, output_ref, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        attempt_id,
                        job_id,
                        attempt_index,
                        _json_dumps(fields.get("judge_request") or {}),
                        fields.get("judge_model"),
                        1 if fields.get("usage_known") else 0,
                        fields.get("input_tokens"),
                        fields.get("output_tokens"),
                        fields.get("total_tokens"),
                        fields.get("cost_usd"),
                        fields.get("pricing_version"),
                        fields.get("started_at") or now,
                        fields.get("ended_at"),
                        fields.get("error_type"),
                        fields.get("output_ref"),
                        now,
                    ),
                )
                conn.execute(
                    "UPDATE evaluation_jobs SET attempt_count = attempt_count + 1, "
                    "updated_at = ? WHERE job_id = ?",
                    (now, job_id),
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                raise EvaluationConflictError(
                    f"call attempt 追加冲突: job={job_id}: {exc}"
                ) from exc
            except Exception:
                conn.rollback()
                raise
        return {
            "attempt_id": attempt_id,
            "job_id": job_id,
            "attempt_index": attempt_index,
        }

    # ------------------------------------------------------------------
    # T6 daily budget ledger (spec 13)
    # ------------------------------------------------------------------

    async def reserve_daily_budget(
        self,
        date_key: str,
        *,
        usd: Decimal | str = Decimal("0"),
        tokens: int = 0,
        calls: int = 0,
        max_usd: Decimal | str | None = None,
        max_tokens: int | None = None,
        max_calls: int | None = None,
    ) -> Mapping[str, Any]:
        """事务预留当日预算（claim 时调用，覆盖该 job 全部重试）。

        任一已配置上限维度上 已预留+已结算+本次预留 超限即抛
        EvaluationBudgetExhaustedError 且不落任何变更；上限为 None 的
        维度不判定。返回预留后的账本累计快照。"""
        return await asyncio.to_thread(
            self._reserve_daily_budget_sync,
            date_key,
            usd,
            tokens,
            calls,
            max_usd,
            max_tokens,
            max_calls,
        )

    def _reserve_daily_budget_sync(
        self,
        date_key: str,
        usd: Decimal | str,
        tokens: int,
        calls: int,
        max_usd: Decimal | str | None,
        max_tokens: int | None,
        max_calls: int | None,
    ) -> Mapping[str, Any]:
        usd_amount = Decimal(str(usd))
        token_amount = int(tokens)
        call_amount = int(calls)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM evaluation_budget_ledger WHERE date_key = ?",
                (date_key,),
            ).fetchone()
            reserved_usd = Decimal(row["reserved_usd"]) if row else Decimal("0")
            settled_usd = Decimal(row["settled_usd"]) if row else Decimal("0")
            reserved_tokens = int(row["reserved_tokens"]) if row else 0
            settled_tokens = int(row["settled_tokens"]) if row else 0
            reserved_calls = int(row["reserved_calls"]) if row else 0
            settled_calls = int(row["settled_calls"]) if row else 0
            if max_usd is not None and (
                reserved_usd + settled_usd + usd_amount > Decimal(str(max_usd))
            ):
                conn.rollback()
                raise EvaluationBudgetExhaustedError(
                    f"daily USD budget exhausted: date={date_key} "
                    f"used={reserved_usd + settled_usd} request={usd_amount} "
                    f"ceiling={max_usd}"
                )
            if max_tokens is not None and (
                reserved_tokens + settled_tokens + token_amount > max_tokens
            ):
                conn.rollback()
                raise EvaluationBudgetExhaustedError(
                    f"daily token budget exhausted: date={date_key} "
                    f"used={reserved_tokens + settled_tokens} "
                    f"request={token_amount} ceiling={max_tokens}"
                )
            if max_calls is not None and (
                reserved_calls + settled_calls + call_amount > max_calls
            ):
                conn.rollback()
                raise EvaluationBudgetExhaustedError(
                    f"daily call budget exhausted: date={date_key} "
                    f"used={reserved_calls + settled_calls} "
                    f"request={call_amount} ceiling={max_calls}"
                )
            conn.execute(
                "INSERT INTO evaluation_budget_ledger (date_key, reserved_usd, "
                "settled_usd, reserved_tokens, settled_tokens, reserved_calls, "
                "settled_calls, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(date_key) DO UPDATE SET "
                "reserved_usd = excluded.reserved_usd, "
                "reserved_tokens = excluded.reserved_tokens, "
                "reserved_calls = excluded.reserved_calls, "
                "updated_at = excluded.updated_at",
                (
                    date_key,
                    str(reserved_usd + usd_amount),
                    str(settled_usd),
                    reserved_tokens + token_amount,
                    settled_tokens,
                    reserved_calls + call_amount,
                    settled_calls,
                    _iso(),
                ),
            )
            conn.commit()
        return {
            "date_key": date_key,
            "reserved_usd": str(reserved_usd + usd_amount),
            "settled_usd": str(settled_usd),
            "reserved_tokens": reserved_tokens + token_amount,
            "settled_tokens": settled_tokens,
            "reserved_calls": reserved_calls + call_amount,
            "settled_calls": settled_calls,
        }

    async def settle_daily_budget(
        self,
        date_key: str,
        *,
        usd: Decimal | str = Decimal("0"),
        tokens: int = 0,
        calls: int = 0,
        release_usd: Decimal | str = Decimal("0"),
        release_tokens: int = 0,
        release_calls: int = 0,
    ) -> Mapping[str, Any]:
        """结算当日预算：实际消耗计入 settled，预留释放（reserved 扣减）。

        release 超过当前预留时按 0 封底（防御性，不得出现负预留）。未知
        费用的保守结算由调用方（worker）以 settled=预留全额表达。"""
        return await asyncio.to_thread(
            self._settle_daily_budget_sync,
            date_key,
            usd,
            tokens,
            calls,
            release_usd,
            release_tokens,
            release_calls,
        )

    def _settle_daily_budget_sync(
        self,
        date_key: str,
        usd: Decimal | str,
        tokens: int,
        calls: int,
        release_usd: Decimal | str,
        release_tokens: int,
        release_calls: int,
    ) -> Mapping[str, Any]:
        usd_amount = Decimal(str(usd))
        release_usd_amount = Decimal(str(release_usd))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM evaluation_budget_ledger WHERE date_key = ?",
                (date_key,),
            ).fetchone()
            reserved_usd = Decimal(row["reserved_usd"]) if row else Decimal("0")
            settled_usd = Decimal(row["settled_usd"]) if row else Decimal("0")
            reserved_tokens = int(row["reserved_tokens"]) if row else 0
            settled_tokens = int(row["settled_tokens"]) if row else 0
            reserved_calls = int(row["reserved_calls"]) if row else 0
            settled_calls = int(row["settled_calls"]) if row else 0
            new_reserved_usd = max(Decimal("0"), reserved_usd - release_usd_amount)
            new_reserved_tokens = max(0, reserved_tokens - int(release_tokens))
            new_reserved_calls = max(0, reserved_calls - int(release_calls))
            conn.execute(
                "INSERT INTO evaluation_budget_ledger (date_key, reserved_usd, "
                "settled_usd, reserved_tokens, settled_tokens, reserved_calls, "
                "settled_calls, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(date_key) DO UPDATE SET "
                "reserved_usd = excluded.reserved_usd, "
                "settled_usd = excluded.settled_usd, "
                "reserved_tokens = excluded.reserved_tokens, "
                "settled_tokens = excluded.settled_tokens, "
                "reserved_calls = excluded.reserved_calls, "
                "settled_calls = excluded.settled_calls, "
                "updated_at = excluded.updated_at",
                (
                    date_key,
                    str(new_reserved_usd),
                    str(settled_usd + usd_amount),
                    new_reserved_tokens,
                    settled_tokens + int(tokens),
                    new_reserved_calls,
                    settled_calls + int(calls),
                    _iso(),
                ),
            )
            conn.commit()
        return {
            "date_key": date_key,
            "reserved_usd": str(new_reserved_usd),
            "settled_usd": str(settled_usd + usd_amount),
            "reserved_tokens": new_reserved_tokens,
            "settled_tokens": settled_tokens + int(tokens),
            "reserved_calls": new_reserved_calls,
            "settled_calls": settled_calls + int(calls),
        }

    async def get_daily_budget(self, date_key: str) -> Mapping[str, Any]:
        """读取当日账本快照；无行时返回全零（默认禁用预算即无行）。"""
        return await asyncio.to_thread(self._get_daily_budget_sync, date_key)

    def _get_daily_budget_sync(self, date_key: str) -> Mapping[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM evaluation_budget_ledger WHERE date_key = ?",
                (date_key,),
            ).fetchone()
        if row is None:
            return {
                "date_key": date_key,
                "reserved_usd": "0",
                "settled_usd": "0",
                "reserved_tokens": 0,
                "settled_tokens": 0,
                "reserved_calls": 0,
                "settled_calls": 0,
            }
        return {
            "date_key": row["date_key"],
            "reserved_usd": row["reserved_usd"],
            "settled_usd": row["settled_usd"],
            "reserved_tokens": int(row["reserved_tokens"]),
            "settled_tokens": int(row["settled_tokens"]),
            "reserved_calls": int(row["reserved_calls"]),
            "settled_calls": int(row["settled_calls"]),
        }
