"""评估对账支持模块（conversations E2E，宿主可单测，不触 Docker）。

分层组织（按注释分节）：
  第一节 常量与词表
  第二节 事件提取（runner 报告 -> 应评事件清单，纯函数）
  第三节 状态分类（尝试清单左连接准入/预期目标/作业/结果/出口）
  第四节 分母与均值（最终尝试按已选用例去重）
  第五节 收敛等待（窗口起点/重置/15 分钟上限）
  第六节 A2 准入计数归因
  第七节 报告行（result.md 评估对账区）
  第八节 C 类隔离配置补丁（runner 注入用纯函数）
  第九节 账本只读读取门面（sqlite3 URI mode=ro 自包含，不 import app.*）

行契约（分类器消费 dict 行，不消费活库）：
- events: [{case_id, attempt, message_id, session_id, task_id, kind,
            replay_via, source, start_ns, end_ns}]
- ledger: {"capture": {"counter_epoch", "values"} | None,
           # evaluation_enabled 由调用方供给（runner 合入 effective config），
           # 读取门面不虚构该字段；
           "samples": [{sample_id, session_id, run_id, source, kind,
                        subject_id, captured_at, sampling_policy_version,
                        sample_probability, cohort}],
           # kind/subject_id 读 target_json（target_to_mapping 单一权威
           # 投影键 kind/subject_id/subject_revision；defect 1）；终态快照
           # 样本 kind=agent_run + subject_id=task:{task_id}（defect 2）。
           "jobs": [{job_id, sample_id, definition_id, definition_version,
                     experiment_id, status}],
           "results": [{result_id, job_id, metric_name, metric_version,
                        status, skip_reason, detail_code, typed_value_json,
                        evaluation_trace_id, evaluated_at}],
           "deliveries": [{delivery_id, result_id, sink, projection_version,
                           external_id, status, last_error_type}],
           "task_links": [{task_id, status, selected, policy_version,
                           origin_session_id}],
           "definitions": [{definition_id, version, metric_name,
                            # target_kind 列为 JSON 数组文本，读取门面解析
                            # 为成员元组（classify 按成员关系归类，defect 3a）
                            "target_kind": [str, ...]}],
           "definition_usage": [{definition_id, version, online_enabled}]}

语义钉死（spec-261216 现场基线 / 决策 9）：
- 尝试清单左连接准入/预期目标/作业/结果/出口；先按 result_id 去重再分
  sink、投影版本；同 result 多 sink 行不重复计数（聚合取最差）。
- 状态映射：verified->verified；missing->missing；readback_failed/
  unverifiable->mismatch（绑定正确性无法证明即严格验收失败，spec §5/A7；
  逐字回读原因保留在指标 export_verify_reason，不因映射丢失）；
  mismatch->mismatch；duplicate->duplicate。accepted 对无回读 sink 是
  投递成功终态（对账层按通过收敛处理），对有回读 sink（langfuse）是
  等待回读（按 pending 收敛）；unknown 仅保留给准入未上报
  归属/无法唯一归因（A2），不作出口不可核验的兜底。
- 出口 sink 完整性：按部署装配判定预期 sink 集（expected_sinks，runner
  经容器 env 推导），有值结果的每个预期 sink 必须有投递行——缺失即
  missing（FAIL，如 OTel accepted + Langfuse 无记录）；部署禁用的 sink
  不预期；逐 sink 状态随指标透出报告，聚合不掩码缺失 sink。
- config_anomaly（配置异常）：已选样本/终态快照无在线适用定义预期
  （在线定义 target_kind 归类为空）= 验收失败，绝不静默 verified。
- 回执免评回合（trace_context.receipt_exempt，浏览器接管等）：不预期
  准入样本与任何定义，单独列示（decision=receipt_exempt，状态 None），
  排除分母，非验收失败；不驱动收敛等待窗口。
- 分母规则：适用性未知计入、终态占位（pending）计入、排除不适用、
  分母零 -> N/A；均值仅同定义版本有效值；模型分组（不同定义）不混算。
- 收敛等待：以最后一条应评业务事件为起点，期间出现更晚应评证据重置
  起点；隔离 E2E 最多等 15 分钟（常量）。超时未收敛：仅已到评分阶段
  却无结果记 missing_result，未终态或出口未收敛仍 pending 且对账验收
  失败。无应评事件不等待。
- agent.task_success 对携带任务的回合由终态快照产出（T3：普通聊天样本
  不适用），消息部分不再预期该定义。
"""
from __future__ import annotations

import datetime
import json
import os
import sqlite3
import time
from typing import NamedTuple

# =============================================================================
# 第一节: 常量与词表
# =============================================================================

# 对账状态封闭词表：pending 是唯一非终态；missing_result 仅报告期产生
# （到期后"已到评分却无结果"），从不作为投递状态；unknown = 无法归因/
# 出口不可核验，独立于 missing，仅列示不判验收失败；config_anomaly =
# 配置异常（在线定义归类后预期指标集为空：对账配置与账本不一致，
# 绝不静默按 verified 通过——原缺陷 `or "verified"` 兜底已移除）。
RECON_STATUSES: frozenset[str] = frozenset(
    {"disabled", "missing", "unknown", "unlinked", "accepted", "verified",
     "mismatch", "duplicate", "pending", "missing_result",
     "config_anomaly"})

# 验收失败状态：pending 在等待超时后仍未收敛同样验收失败（spec 决策 9）。
ACCEPTANCE_FAIL_STATUSES: frozenset[str] = frozenset(
    {"missing", "unlinked", "mismatch", "duplicate", "pending",
     "missing_result", "config_anomaly"})

# 聚合最差顺序（下标越小越差）；同 result 多 sink 行取最差且只计一次。
# config_anomaly 是对账自身配置错误，优先级最高（任何指标都无法弥补
# 预期集缺失——空预期集静默通过正是本功能要防的原始缺陷）。
STATUS_WORST_ORDER: tuple[str, ...] = (
    "config_anomaly", "mismatch", "duplicate", "missing", "unlinked",
    "missing_result", "pending", "unknown", "accepted", "disabled",
    "verified")
_STATUS_RANK = {status: rank for rank, status in enumerate(STATUS_WORST_ORDER)}

# 投递状态 -> 对账状态（retry_wait 按 last_error_type 细分；dead_letter
# 永不达 sink -> missing）。
DELIVERY_STATUS_TO_RECON: dict[str, str] = {
    "verified": "verified",
    "accepted": "accepted",
    "pending": "pending",
    "retry_wait": "pending",
    "disabled": "disabled",
    "dead_letter": "missing",
    "unlinked": "unlinked",
}

# T8 投递回读原因 -> 对账状态（等待期统一按 pending 收敛，到期才落地）。
# readback_failed/unverifiable 严格验收失败（spec §5 "记 unverifiable 并使
# 严格验收失败"、A7 同）：选 mismatch 而非 missing——投递已产生（delivery
# 行存在、sink 受理过）但绑定正确性无法证明，"无法证明正确即不通过"，
# 比 missing（sink 无记录、根本没到）更贴合已投递未证实的语义；且
# unknown 仅保留给准入未上报归属/无法唯一归因（A2），不作出口兜底。
# 逐字回读原因经 _export_status 的 export_verify_reason 保留在指标与
# 报告行 reason 中，映射不吞原因。
DELIVERY_VERIFY_TO_RECON: dict[str, str] = {
    "verified": "verified",
    "missing": "missing",
    "readback_failed": "mismatch",
    "unverifiable": "mismatch",
    "mismatch": "mismatch",
    "duplicate": "duplicate",
}

# 隔离 E2E 收敛等待上限（常量，15 分钟）与轮询间隔。
WAIT_TIMEOUT_SECONDS: float = 15 * 60
POLL_INTERVAL_SECONDS: float = 5.0

# 任务终态快照产出的定义（T3/T6）：普通聊天样本不适用，由任务终态
# 快照单独产出；携带任务的回合在消息部分不再预期该定义。
TASK_TERMINAL_DEFINITION_IDS: frozenset[str] = frozenset(
    {"agent.task_success"})

# 任务终态快照样本 subject_id 前缀（与生产写入契约同源：
# app.application.evaluation_task_terminal.TASK_SUBJECT_PREFIX，
# subject_id=task:{task_id}、kind=agent_run；黑盒镜像键名）。
TASK_SUBJECT_PREFIX = "task:"

# 有回读核验的投递 sink（生产契约：langfuse sink supports_readback，
# app.infrastructure.evaluation.delivery_worker 按此区分终态语义）。
# OTel 无回读：accepted 即投递成功终态；langfuse accepted 是"已受理
# 等待回读"，对账层按 pending 收敛（等待回读核实后才 verified）。
SINKS_WITH_READBACK: frozenset[str] = frozenset({"langfuse"})


def worst_status(statuses):
    """按 STATUS_WORST_ORDER 取最差非空状态；空集返回 None。"""
    picked = None
    for status in statuses:
        if status is None or status not in _STATUS_RANK:
            continue
        if picked is None or _STATUS_RANK[status] < _STATUS_RANK[picked]:
            picked = status
    return picked


def definition_target_kinds(value):
    """definition target_kind -> 适用目标种类元组（镜像生产归一语义）。

    生产持久化（store._definition_row_payload v9）：定义专用列与
    definition_json 正文的 target_kind 都是 JSON 数组文本；应用层
    definition_to_mapping 输出数组，兼容单字符串（单成员数组）。对账
    按成员关系归类（"agent_run" in kinds），字符串相等永不匹配数组列
    ——原缺陷（空预期集静默 verified）根因。解析失败按原始字符串单
    成员处理（对账层绝不静默丢定义）。"""
    if isinstance(value, (list, tuple)):
        return tuple(str(v) for v in value)
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError:
                return (value,)
            if isinstance(parsed, list):
                return tuple(str(v) for v in parsed)
        return (value,) if value else ()
    return ()


def _env_flag(value):
    """部署 env 布尔开关：镜像 pydantic v2 bool 解析接受的真值集合。

    精确对齐 pydantic v2 bool_validator 的字符串真值（大小写不敏感，
    不 strip——pydantic 对 ' true' 等带空白变体启动即 ValidationError，
    部署 fail-fast，E2E 不会运行，镜像不猜测）。集合外取值（旧实现只
    认 1/true/yes/on，如 y/t）曾造成"生产启用/镜像不预期"漏检方向。"""
    return str(value).lower() in ("1", "true", "t", "yes", "y", "on")


def expected_sinks_from_env(env=None):
    """部署装配的预期投递 sink 集（对账 sink 完整性判定的配置来源）。

    与组合根装配单源同语义镜像（app.main：_langfuse_sink_settings_ready
    四字段原始字符串 truthiness 须同时非空、_otel_sink_ready=
    settings.otel_enabled（pydantic v2 bool），均为 B 类启动期 env-only）：
    - otel：N_AGENT_OTEL_ENABLED 开启（_env_flag 精确镜像 pydantic
      bool 真值集合，见上）；
    - langfuse：四个 N_AGENT_EVALUATION_LANGFUSE_* 连接字段全部非空
      （原始字符串判空，不 strip——与 _langfuse_sink_settings_ready 的
      all(fields)/any(fields) 逐字段对齐，仅空白值生产视为就绪，镜像
      同判；任一字段缺失 = sink 部署禁用，不预期、不误报）。
    runner 经 docker exec 运行于服务容器内，继承 compose 注入的容器
    环境；宿主单测无这些变量 -> 空集（不预期任何 sink，行为不变）。
    """
    env = os.environ if env is None else env
    sinks = set()
    if _env_flag(env.get("N_AGENT_OTEL_ENABLED")):
        sinks.add("otel")
    langfuse_fields = (
        "N_AGENT_EVALUATION_LANGFUSE_BASE_URL",
        "N_AGENT_EVALUATION_LANGFUSE_PUBLIC_KEY",
        "N_AGENT_EVALUATION_LANGFUSE_SECRET_KEY",
        "N_AGENT_EVALUATION_LANGFUSE_PROJECT",
    )
    if all(str(env.get(name) or "") for name in langfuse_fields):
        sinks.add("langfuse")
    return sinks


# =============================================================================
# 第二节: 事件提取
# =============================================================================


def extract_evaluable_events(report):
    """从 runner 报告提取应评业务事件（有 trace_context 的消息）。

    每次尝试逐条展开（attempts 保留逐次）；replay_via=task_api 或解析出
    task_id 的消息记 kind=task 语义（携带 task_id 附加任务终态预期）。
    """
    events = []
    for case in report.get("cases", []):
        attempts = case.get("attempts") or [
            {"attempt": 1, "messages": case.get("messages", [])}]
        for attempt in attempts:
            for message in attempt.get("messages", []):
                context = message.get("trace_context")
                if not context:
                    continue
                events.append({
                    "case_id": case.get("id", ""),
                    "attempt": attempt.get("attempt", 1),
                    "message_id": message.get("id", ""),
                    "session_id": context.get("session_id"),
                    "task_id": context.get("task_id"),
                    "kind": ("task" if context.get("replay_via") == "task_api"
                             else "message"),
                    "replay_via": context.get("replay_via", "channel"),
                    "source": context.get("source", ""),
                    "receipt_exempt": bool(context.get("receipt_exempt",
                                                       False)),
                    "start_ns": context.get("start_ns", 0),
                    "end_ns": context.get("end_ns",
                                          context.get("start_ns", 0)),
                })
    return events


# =============================================================================
# 第三节: 状态分类
# =============================================================================


def _enabled_definitions(ledger):
    """在线启用的定义（definition_usage online_enabled=1，版本对齐）。"""
    usage = {
        (u.get("definition_id"), u.get("version"))
        for u in ledger.get("definition_usage", [])
        if u.get("online_enabled")}
    enabled = []
    for d in ledger.get("definitions", []):
        if (d.get("definition_id"), d.get("version")) in usage:
            enabled.append(d)
    return enabled


def _index_jobs(ledger):
    """online 作业索引：experiment_id IS NULL 限定；按 (sample_id) 分组。"""
    index = {}
    for j in ledger.get("jobs", []):
        if j.get("experiment_id") is not None:
            continue
        index.setdefault(j.get("sample_id"), []).append(j)
    return index


def _index_results(ledger):
    """结果索引：先按 result_id 去重（重复行取首个），再按 job_id 分组。

    同作业多结果行（正常账本不会出现）按 (evaluated_at, result_id) 升序
    排列，取最早一条，消除对账本插入顺序的依赖。
    """
    dedup = {}
    for r in ledger.get("results", []):
        rid = r.get("result_id")
        if rid is not None and rid not in dedup:
            dedup[rid] = r
    by_job = {}
    for r in sorted(dedup.values(),
                    key=lambda r: (r.get("evaluated_at") or "",
                                   r.get("result_id") or "")):
        by_job.setdefault(r.get("job_id"), []).append(r)
    return by_job


class _ExportStatus(NamedTuple):
    """_export_status 返回契约（出口聚合结果）。

    sink_statuses：逐 sink 对账状态（{sink: status}）——聚合最差状态
    会掩码缺失 sink（原缺陷：Langfuse 沉默无投递行时无失败行），逐
    sink 明细随指标行透出报告。"""
    status: str
    sinks: set
    external_id: str | None
    verify_reason: str | None
    sink_statuses: dict


def _export_status(result_id, deliveries_by_result, deadline_crossed,
                   expected_sinks=None):
    """出口状态：先按 result_id 去重，再分 sink/投影版本聚合取最差。

    逐 sink 独立聚合（同 sink 多行取最差）后并成 sink_statuses；预期
    sink（部署装配判定，见 expected_sinks_from_env）无任何投递行 ->
    missing（FAIL：OTel accepted + Langfuse 无记录 = 验收失败）。
    有回读 sink（SINKS_WITH_READBACK）的 accepted 是"等待回读"，按
    pending 收敛；无回读 sink（OTel）accepted 即投递成功终态。

    返回 _ExportStatus；verify_reason 为到期落地时的逐字回读原因
    （readback_failed/unverifiable 等，"/"连接），等待期或无原因为 None。

    等待期 retry_wait 统一 pending（仍在收敛）；到期按回读原因落地。
    """
    rows = deliveries_by_result.get(result_id, [])
    seen = set()
    by_sink = {}
    external_ids = set()
    verify_reasons = set()
    for d in rows:
        key = (d.get("delivery_id"), d.get("sink"),
               d.get("projection_version"), d.get("status"),
               d.get("external_id"), d.get("last_error_type"))
        if key in seen:
            continue
        seen.add(key)
        by_sink.setdefault(d.get("sink"), []).append(d)
        if d.get("external_id"):
            external_ids.add(d["external_id"])
    sink_statuses = {}
    for sink, sink_rows in sorted(by_sink.items(),
                                  key=lambda item: str(item[0])):
        statuses = []
        for d in sink_rows:
            status = d.get("status", "")
            if status in ("retry_wait", "pending"):
                reason = (d.get("last_error_type") or "").strip()
                if deadline_crossed and reason in DELIVERY_VERIFY_TO_RECON:
                    verify_reasons.add(reason)
                    statuses.append(DELIVERY_VERIFY_TO_RECON[reason])
                else:
                    statuses.append("pending")
                continue
            mapped = DELIVERY_STATUS_TO_RECON.get(
                status,
                status if status in RECON_STATUSES else "unknown")
            if mapped == "accepted" and sink in SINKS_WITH_READBACK:
                # 有回读 sink：accepted 非终态（等待回读核实）。
                mapped = "pending"
            statuses.append(mapped)
        sink_statuses[sink] = worst_status(statuses) or "unknown"
    # 预期 sink 完整性：部署应投递的 sink 无任何投递行 -> missing。
    for sink in sorted(expected_sinks or ()):
        if sink not in sink_statuses:
            sink_statuses[sink] = "missing"
    if not sink_statuses:
        return _ExportStatus("missing", set(), None, None, {})
    return _ExportStatus(
        worst_status(sink_statuses.values()) or "unknown",
        set(by_sink),
        sorted(external_ids)[0] if external_ids else None,
        "/".join(sorted(verify_reasons)) or None,
        sink_statuses)


def _typed_value(result_row):
    """typed_value_json -> (value, kind)；非法/缺失返回 (None, None)。"""
    raw = result_row.get("typed_value_json")
    if not raw:
        return None, None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None, None
    if isinstance(payload, dict):
        payload = payload.get("value", payload)
    if isinstance(payload, bool):
        return payload, "boolean"
    if isinstance(payload, (int, float)):
        return payload, "number"
    return None, None


def _is_task_subject(sample):
    """终态快照样本身份（kind=agent_run + subject_id=task:{task_id}）。

    终态快照与聊天回合同会话（session_id=origin_session_id），但
    subject_id 带 task: 前缀——chat 序数匹配必须排除，否则终态样本
    被消息回合误消费、聊天样本错位（subject_id 缺失的旧账本行不误伤）。"""
    subject_id = sample.get("subject_id") or ""
    return (sample.get("kind") == "agent_run"
            and subject_id.startswith(TASK_SUBJECT_PREFIX))


def _match_sample(samples, session_id, kind, ordinal):
    """按 (session_id, kind) 会话内序数匹配准入样本（排除终态快照样本）。"""
    if not session_id:
        return None
    same = [s for s in samples
            if s.get("session_id") == session_id and s.get("kind") == kind
            and not _is_task_subject(s)]
    same.sort(key=lambda s: (s.get("captured_at") or "", s.get("sample_id")))
    if ordinal < len(same):
        return same[ordinal]
    return None


def _match_task_sample(samples, task_id):
    """任务终态快照样本精确匹配：subject_id=task:{task_id}（kind=agent_run）。

    生产写入契约（evaluation_task_terminal）：每个任务终态提交
    subject_id=task:{task_id} 的 agent_run 样本——按任务身份逐 task 对
    号入座，多任务同会话不串位；不按 session+序数取首个（原缺陷）。
    sample 的 subject_id 来自 target_json（target_to_mapping 投影键）。"""
    subject = f"{TASK_SUBJECT_PREFIX}{task_id}"
    for s in samples:
        if s.get("kind") == "agent_run" \
                and s.get("subject_id") == subject:
            return s
    return None


# 同名旧样本排除容差（秒）：本轮样本在回合执行期间捕获，必然晚于该会话
# 首个应评事件的 start_ns（同机时钟因果顺序，非按时间猜配）。容差只吸收
# 调度/计时抖动，不改变因果方向：捕获早于（会话地板 - 容差）的样本证明
# 属于其他轮次，按本轮身份核对排除出匹配池与漂移扫描（AC14）。
ROUND_FLOOR_TOLERANCE_SECONDS = 2.0


def _provably_other_round_sample_ids(events, samples):
    """按本轮身份找出同名旧样本（AC14）：样本捕获时间早于其会话首个应评
    事件开始时间（减容差）的，证明属于其他轮次，返回需排除的 sample_id。

    因果依据：本轮回合的样本在回合执行期间由服务端捕获，晚于回合开始的
    start_ns；旧轮样本即使复用本轮会话身份（同名旧样本），其 captured_at
    也早于本轮会话地板。缺 captured_at、事件缺 start_ns 或会话无事件的
    样本无法证明旧轮，保守保留（不扩大排除面）。
    """
    floors: dict[str, float] = {}
    for e in events:
        session = e.get("session_id")
        start_ns = e.get("start_ns") or 0
        if not session or not start_ns:
            continue
        floor = start_ns / 1e9 - ROUND_FLOOR_TOLERANCE_SECONDS
        if session not in floors or floor < floors[session]:
            floors[session] = floor
    if not floors:
        return frozenset()
    stale = set()
    for s in samples:
        session = s.get("session_id")
        if session not in floors:
            continue
        captured = _parse_epoch(s.get("captured_at"))
        if captured is None:
            continue
        if captured < floors[session]:
            stale.add(s.get("sample_id"))
    return frozenset(stale)


def _classify_metric(job_row, result_row, definition, deadline_crossed,
                     deliveries_by_result, expected_sinks=None):
    """单个定义 x 事件的预期评估 -> 指标对账行。"""
    version = definition.get("version", "")
    row = {"definition_id": definition.get("definition_id"),
           "version": version,
           "metric_name": definition.get("metric_name"),
           "metric_version": (result_row or {}).get("metric_version",
                                                    version),
           "result_id": None, "value": None, "value_kind": None,
           "skip_reason": None, "detail_code": None,
           "export_status": None, "export_verify_reason": None,
           "sinks": set(), "sink_statuses": {}, "external_id": None,
           "trace_id": None, "evaluated_at": None,
           "applicability": "applicable", "state": "pending",
           "status": "pending" if not deadline_crossed else "missing_result"}
    if job_row is None:
        return row  # 无作业：等待中 pending，到期 missing_result
    status = job_row.get("status", "")
    if status in ("queued", "running", "cancelled"):
        return row  # 已选无结果：等待中 pending，到期 missing_result
    if status == "error":
        row.update(state="error", status="missing_result",
                   reason_hint=f"job error: {job_row.get('error_type')}")
        return row
    # skipped / succeeded
    if result_row is None:
        return row  # 作业终态但无结果行：同"已选无结果"
    row.update(result_id=result_row.get("result_id"),
               metric_version=result_row.get("metric_version", version),
               trace_id=result_row.get("evaluation_trace_id"),
               evaluated_at=result_row.get("evaluated_at"))
    # 原子性不变量：worker 仅在作业终态 error 时提交 status='error' 的
    # 结果（作业 error 分支先行命中）；但账本可能存在无终态 error 作业
    # 的 error 结果行（历史/手工数据）——此处显式拦截，绝不把未知结果
    # 状态当作 valid 计入（状态词表封闭，未知一律按失败处理）。
    if result_row.get("status") == "error":
        error_hint = (result_row.get("detail_code")
                      or result_row.get("skip_reason") or "-")
        row.update(state="error", status="missing_result",
                   reason_hint=f"result error: {error_hint}")
        return row
    skip_reason = result_row.get("skip_reason") or job_row.get("skip_reason")
    if result_row.get("status") == "skipped" or job_row.get("status") == \
            "skipped":
        row.update(state="skipped", skip_reason=skip_reason,
                   detail_code=result_row.get("detail_code"))
        if skip_reason == "not_applicable":
            row.update(applicability="not_applicable", status=None)
        else:
            # 缺证/能力不可用等：计入分母（缺证），不判验收失败。
            row.update(applicability="unknown", status=None,
                       reason_hint=(f"skipped: {skip_reason}"
                                    + (f"/{result_row.get('detail_code')}"
                                       if result_row.get("detail_code")
                                       else "")))
        return row
    value, kind = _typed_value(result_row)
    export = _export_status(result_row.get("result_id"),
                            deliveries_by_result, deadline_crossed,
                            expected_sinks=expected_sinks)
    row.update(state="valid", value=value, value_kind=kind,
               export_status=export.status,
               export_verify_reason=export.verify_reason,
               sinks=export.sinks, sink_statuses=export.sink_statuses,
               external_id=export.external_id,
               status=export.status)
    return row


def classify_events(events, ledger, *, deadline_crossed=False,
                    expected_sinks=None):
    """尝试清单左连接准入/预期目标/作业/结果/出口，逐事件给出对账状态。

    返回 {"rows": [事件对账行], "orphans": [无法关联事件的对账行]}。
    运行会话内未被任何事件关联的样本记 unlinked（归属漂移）；
    非本运行会话的样本（探针/同期套件）被读取门面限定排除。

    同名旧样本（旧轮写入本轮会话身份、捕获早于会话首轮事件开始的样本）
    按本轮身份核对排除出匹配池/unknown 池/漂移扫描（AC14，因果地板 +
    ROUND_FLOOR_TOLERANCE_SECONDS 容差，见 _provably_other_round_sample_ids）。

    expected_sinks：部署装配的预期投递 sink 集（如 {"otel","langfuse"}，
    由 expected_sinks_from_env 按容器环境判定；None = 不做 sink 完整性
    预期）。有值结果的每个预期 sink 必须有投递行，缺失 -> missing
    （FAIL）；部署关闭的 sink 不在集内，不误报。
    """
    if ledger is None:
        ledger = {}
    capture = ledger.get("capture")
    evaluation_on = bool(capture) and bool(ledger.get("evaluation_enabled",
                                                          True))
    samples = ledger.get("samples", [])
    # 同名旧样本按本轮身份核对（AC14）：旧轮写入本轮会话身份的样本早于
    # 会话首轮事件开始，证明属于其他轮次——排除出匹配池、unknown 池与
    # 漂移扫描（"排除已证明属于其他轮次的记录"）。
    stale_ids = _provably_other_round_sample_ids(events, samples)
    if stale_ids:
        samples = [s for s in samples
                   if s.get("sample_id") not in stale_ids]
    jobs_by_sample = _index_jobs(ledger)
    results_by_job = _index_results(ledger)
    deliveries_by_result = {}
    for d in ledger.get("deliveries", []):
        deliveries_by_result.setdefault(d.get("result_id"), []).append(d)
    links_by_task = {l.get("task_id"): l for l in ledger.get("task_links", [])}
    enabled = _enabled_definitions(ledger)

    def _kinds(definition):
        return definition_target_kinds(definition.get("target_kind"))

    chat_definitions = [d for d in enabled if "agent_run" in _kinds(d)]
    task_definitions = [d for d in enabled
                        if "agent_run" in _kinds(d)
                        and d.get("definition_id")
                        in TASK_TERMINAL_DEFINITION_IDS]

    rows = []
    matched_samples = set()
    # 会话内序数：同 (case, attempt, session) 内同 kind 事件次序。
    ordinal_counts = {}
    # 归属未知样本池：准入成功但入口未上报归属（session_id 缺失）的样本，
    # 按消费次序与无匹配事件配对（无法唯一归因 -> unknown）；终态快照
    # 样本（task: 前缀 subject）不入池（终态身份归任务行精确匹配）。
    unknown_pool = [s for s in samples
                    if not s.get("session_id")
                    and s.get("kind") == "agent_run"
                    and not _is_task_subject(s)]
    for e in events:
        row = {
            "case_id": e.get("case_id"), "attempt": e.get("attempt", 1),
            "message_id": e.get("message_id"), "kind": e.get("kind"),
            "session_id": e.get("session_id"), "task_id": e.get("task_id"),
            "source": e.get("source", ""),
            "status": None, "wait_status": "converged",
            "sample_id": None, "policy_version": None, "decision": None,
            "trace_id": None, "reason": "", "metrics": [],
        }
        if not evaluation_on:
            row.update(status="disabled", decision="disabled",
                       reason="评估未开启或无采集计数")
            rows.append(row)
            continue
        if e.get("receipt_exempt"):
            # 回执免评回合（浏览器接管等）：不预期准入样本与任何定义，
            # 单独列示不混为 missing/未抽样（A2）；排除分母，非验收失败，
            # 不消费会话内序数（免评回合不产生样本）。
            row.update(decision="receipt_exempt", status=None,
                       reason="回执免评（不产生评估回执，单独列示）")
            rows.append(row)
            continue
        if e.get("replay_via") != "task_api" or not e.get("task_id"):
            # 会话内序数：同 (case, attempt, session) 内同 kind 事件次序。
            key = (e.get("session_id"), e.get("kind"))
            ordinal = ordinal_counts.get(key, 0)
            ordinal_counts[key] = ordinal + 1
            # 消息部分：chat 回合样本（agent_run）。
            chat_sample = _match_sample(samples, e.get("session_id"),
                                        "agent_run", ordinal)
            contributions = []
            from_unknown_pool = False
            config_anomaly = False
            if chat_sample is None and unknown_pool:
                # 准入成功但入口未上报归属 -> 无法唯一归因记 unknown（A2）。
                chat_sample = unknown_pool.pop(0)
                from_unknown_pool = True
                row["reason"] = "准入未上报归属（unknown）"
            if chat_sample is None:
                row.update(decision="missing",
                           reason="未采集样本（未准入/未抽样/关闭见 A2 归因）")
                contributions.append("missing")
            else:
                matched_samples.add(chat_sample.get("sample_id"))
                row.update(sample_id=chat_sample.get("sample_id"),
                           decision="unknown" if from_unknown_pool else "selected",
                           policy_version=chat_sample.get(
                               "sampling_policy_version"))
                jobs = jobs_by_sample.get(chat_sample.get("sample_id"), [])
                expected = [
                    d for d in chat_definitions
                    if not (e.get("task_id")
                            and d.get("definition_id")
                            in TASK_TERMINAL_DEFINITION_IDS)]
                config_anomaly = False
                if not expected:
                    # 配置异常：已选样本无在线适用定义预期（在线定义 target_kind
                    # 归类为空 / 全被终态定义排除）。绝不静默 verified——空预期
                    # 集静默通过正是本对账要防的原始缺陷（config_anomaly，验收
                    # 失败）。仍推进到任务部分（携带任务的回合其终态预期独立），
                    # 状态在行尾落 config_anomaly。
                    config_anomaly = True
                    row["reason"] = ("配置异常：已选样本无在线适用定义预期"
                                     "（target_kind 归类为空）")
                else:
                    for definition in expected:
                        job_row = next(
                            (j for j in jobs
                             if j.get("definition_id") == definition.get(
                                 "definition_id")
                             and j.get("definition_version")
                             == definition.get("version")), None)
                        result_row = results_by_job.get(
                            job_row.get("job_id"),
                            [None])[0] if job_row else None
                        metric = _classify_metric(
                            job_row, result_row, definition, deadline_crossed,
                            deliveries_by_result, expected_sinks)
                        row["metrics"].append(metric)
                        if metric["status"]:
                            contributions.append(metric["status"])
                        if metric["trace_id"] and not row["trace_id"]:
                            row["trace_id"] = metric["trace_id"]
            if chat_sample is not None and row["decision"] is None:
                row["decision"] = "selected"
            if config_anomaly:
                row["status"] = "config_anomaly"
            elif from_unknown_pool:
                # 归因未知覆盖指标出口状态（unknown 仅列示，不判验收失败）。
                row["status"] = "unknown"
            else:
                row["status"] = worst_status(contributions) or "verified"
            row["wait_status"] = ("waiting" if row["status"] == "pending"
                                  else "timed_out" if deadline_crossed
                                  and row["status"] in ACCEPTANCE_FAIL_STATUSES
                                  else "converged")
            rows.append(row)
        # 任务部分：任务终态预期单列一行（同 trace 受理与终态分列展示）。
        if e.get("task_id"):
            task_row = {
                "case_id": e.get("case_id"), "attempt": e.get("attempt", 1),
                "message_id": e.get("message_id"), "kind": "task",
                "session_id": e.get("session_id"), "task_id": e["task_id"],
                "source": e.get("source", ""),
                "status": None, "wait_status": "converged",
                "sample_id": None, "policy_version": None,
                "decision": None, "trace_id": None, "reason": "",
                "metrics": [],
            }
            task_contributions = []
            link = links_by_task.get(e["task_id"])
            if link is None or link.get("status") != "closed":
                task_row["reason"] = "任务未终态（link pending）"
                task_contributions.append("pending")
                # 终态占位计入分母（待完成），终态后由实际结果替换。
                for definition in task_definitions:
                    task_row["metrics"].append(_classify_metric(
                        None, None, definition, deadline_crossed,
                        deliveries_by_result))
            else:
                task_sample = _match_task_sample(samples, e["task_id"])
                if task_sample is None:
                    task_row["reason"] = "终态快照样本缺失"
                    task_contributions.append("pending")
                    for definition in task_definitions:
                        task_row["metrics"].append(_classify_metric(
                            None, None, definition, deadline_crossed,
                            deliveries_by_result))
                elif not task_definitions:
                    # 配置异常：终态快照已产出但无在线 task 定义预期
                    # （config_anomaly，验收失败，不静默 verified）。
                    matched_samples.add(task_sample.get("sample_id"))
                    task_row.update(
                        sample_id=task_sample.get("sample_id"),
                        decision="selected",
                        policy_version=task_sample.get(
                            "sampling_policy_version"),
                        status="config_anomaly",
                        wait_status="converged",
                        reason="配置异常：任务终态无在线 task 定义预期"
                               "（target_kind 归类为空）")
                    rows.append(task_row)
                    continue
                else:
                    matched_samples.add(task_sample.get("sample_id"))
                    task_row.update(
                        sample_id=task_sample.get("sample_id"),
                        decision="selected",
                        policy_version=task_sample.get(
                            "sampling_policy_version"))
                    jobs = jobs_by_sample.get(task_sample.get("sample_id"),
                                              [])
                    for definition in task_definitions:
                        job_row = next(
                            (j for j in jobs
                             if j.get("definition_id") == definition.get(
                                 "definition_id")
                             and j.get("definition_version")
                             == definition.get("version")), None)
                        result_row = results_by_job.get(
                            job_row.get("job_id"),
                            [None])[0] if job_row else None
                        metric = _classify_metric(
                            job_row, result_row, definition, deadline_crossed,
                            deliveries_by_result, expected_sinks)
                        task_row["metrics"].append(metric)
                        if metric["status"]:
                            task_contributions.append(metric["status"])
                        if metric["trace_id"] and not task_row["trace_id"]:
                            task_row["trace_id"] = metric["trace_id"]
            task_row["status"] = worst_status(task_contributions) or \
                "verified"
            task_row["wait_status"] = (
                "waiting" if task_row["status"] == "pending"
                else "timed_out" if deadline_crossed
                and task_row["status"] in ACCEPTANCE_FAIL_STATUSES
                else "converged")
            rows.append(task_row)

    # 归属漂移：运行会话内未被任何事件关联的样本 -> unlinked。
    # 评估关闭时不扫描（样本未被消费属预期，不产生归属漂移行）。
    session_keys = {e.get("session_id") for e in events
                    if e.get("session_id")}
    orphans = []
    if evaluation_on:
        for s in samples:
            if s.get("sample_id") in matched_samples:
                continue
            if not s.get("session_id") \
                    or s.get("session_id") not in session_keys:
                continue  # 无归属/外部 session（探针/同期套件）不判漂移
            orphans.append({
                "case_id": None, "attempt": 1, "message_id": None,
                "kind": "orphan", "session_id": s.get("session_id"),
                "task_id": None, "source": s.get("source", ""),
                "status": "unlinked",
                "wait_status": "converged",
                "sample_id": s.get("sample_id"),
                "policy_version": s.get("sampling_policy_version"),
                "decision": "selected", "trace_id": None,
                "reason": "账本样本无法关联到应评事件（unlinked）",
                "metrics": [],
            })
    return {"rows": rows, "orphans": orphans}


def reconciliation_verdict(rows):
    """对账验收：任何 ACCEPTANCE_FAIL_STATUSES 行即失败。"""
    failed = [r for r in rows
              if r.get("status") in ACCEPTANCE_FAIL_STATUSES]
    return {"passed": not failed, "failed": failed}


def is_converged(rows):
    """全部事件离开 pending（accepted 对无回读 sink 是投递成功终态）。"""
    return all(r.get("status") != "pending" for r in rows)


# =============================================================================
# 第四节: 分母与均值
# =============================================================================


def _case_metrics_dedup(metrics):
    """用例内同定义 (definition_id, version) 只保留一条指标（每例计一次）。

    优先有效数值，其次任意有效，再次按出现次序取首条；保证消息行与
    任务行、同用例多消息不把同一定义计进分母两次。
    """
    grouped = {}
    for m in metrics:
        grouped.setdefault((m.get("definition_id"), m.get("version")),
                           []).append(m)
    picked = []
    for key in sorted(grouped):
        candidates = grouped[key]
        chosen = next(
            (m for m in candidates
             if m.get("state") == "valid"
             and m.get("value_kind") == "number"), None)
        if chosen is None:
            chosen = next((m for m in candidates
                           if m.get("state") == "valid"), None)
        picked.append(chosen if chosen is not None else candidates[0])
    return picked


def _cases_deduped(rows):
    """最终尝试按用例身份去重（spec Data Flow 4：每例只计一次）。

    - 同 case 取最大 attempt，合并该尝试的全部行（消息行 + 任务行）；
    - 用例状态取各行最差（None 不参与）；
    - 回执免评用例（全部行均 receipt_exempt）不进已选用例，单独列示；
    - 用例内同定义只保留一条指标。
    """
    latest = {}
    for row in rows:
        case_id = row.get("case_id")
        if case_id is None:
            continue
        attempt = row.get("attempt", 1)
        if case_id not in latest or attempt > latest[case_id]:
            latest[case_id] = attempt
    grouped = {}
    order = []
    for row in rows:
        case_id = row.get("case_id")
        if case_id is None \
                or row.get("attempt", 1) != latest.get(case_id):
            continue
        if case_id not in grouped:
            grouped[case_id] = []
            order.append(case_id)
        grouped[case_id].append(row)
    cases = []
    for case_id in order:
        members = grouped[case_id]
        if all(m.get("decision") == "receipt_exempt" for m in members):
            cases.append({"case_id": case_id, "receipt_exempt": True,
                          "has_valid": False, "metrics": []})
            continue
        merged = _case_metrics_dedup(
            [m for r in members for m in r.get("metrics", [])])
        statuses = [r.get("status") for r in members if r.get("status")]
        cases.append({
            "case_id": case_id, "receipt_exempt": False,
            "status": worst_status(statuses),
            "has_valid": any(m.get("state") == "valid" for m in merged),
            "metrics": merged})
    return cases


def compute_score_summary(rows):
    """最终尝试按用例身份去重的汇总与逐定义版本分母/均值。

    - selected_cases：去重后已选用例数（回执免评用例排除）；
      at_least_one_valid_ratio：至少一条有效分的已选用例占比，每例只计
      一次（spec Data Flow 4）；
    - results_counted：同 result 去重后的结果计数（total/valued/skipped）
      与 Langfuse 出口行数；
    - by_definition：各定义版本 有效目标数/已选适用目标数（含未知、缺证、
      错误、待完成，排除不适用），分母按用例计一次，分母零 ->
      ratio=None（渲染 N/A）；均值仅同定义版本有效值；
    """
    cases = [c for c in _cases_deduped(rows) if not c["receipt_exempt"]]
    selected_cases = len(cases)
    with_valid = sum(1 for c in cases if c["has_valid"])
    grouped = {}
    total = valued = skipped = 0
    langfuse = set()
    seen_results = set()
    for case in cases:
        for m in case["metrics"]:
            if m.get("result_id") and m["result_id"] not in seen_results:
                seen_results.add(m["result_id"])
                if m.get("state") == "valid":
                    valued += 1
                elif m.get("state") == "skipped":
                    skipped += 1
                if m.get("state") in ("valid", "skipped"):
                    total += 1
            for sink in m.get("sinks") or ():
                if sink == "langfuse":
                    langfuse.add(m["result_id"])
            key = (m.get("definition_id"), m.get("version"))
            if key not in grouped:
                grouped[key] = {
                    "definition_id": m.get("definition_id"),
                    "version": m.get("version"),
                    "metric_name": m.get("metric_name"),
                    "denominator": 0, "valid": 0, "not_applicable": 0,
                    "missing_evidence": 0, "errors": 0, "pending": 0,
                    "values": []}
            bucket = grouped[key]
            state = m.get("state")
            if m.get("applicability") == "not_applicable":
                bucket["not_applicable"] += 1
                continue
            bucket["denominator"] += 1
            if state == "valid" and m.get("value_kind") == "number":
                bucket["valid"] += 1
                bucket["values"].append(m.get("value"))
            elif state == "valid":
                bucket["valid"] += 1  # boolean 有效值计入有效目标数
            elif state == "skipped":
                bucket["missing_evidence"] += 1
            elif state == "error":
                bucket["errors"] += 1
            else:
                bucket["pending"] += 1
    by_definition = []
    for key in sorted(grouped):
        bucket = grouped[key]
        values = bucket.pop("values")
        denominator = bucket["denominator"]
        bucket["ratio"] = (bucket["valid"] / denominator
                           if denominator else None)
        bucket["mean"] = (sum(values) / len(values) if values else None)
        by_definition.append(bucket)
    return {
        "selected_cases": selected_cases,
        "at_least_one_valid_ratio": (with_valid / selected_cases
                                     if selected_cases else None),
        "by_definition": by_definition,
        "results_counted": {
            "total": total, "valued": valued, "skipped": skipped,
            "langfuse_deliveries": len(langfuse)},
    }


# =============================================================================
# 第五节: 收敛等待
# =============================================================================


def convergence_window(events, *, wall=time.time):
    """等待窗口起点：以最后一条应评业务事件（最大 end_ns）为起点。

    返回 {"already_elapsed", "initial_marker"}；marker 为最后事件墙钟秒。
    """
    last_ns = max((e.get("end_ns") or e.get("start_ns") or 0)
                  for e in events) if events else 0
    marker = last_ns / 1e9 if last_ns else None
    already = max(0.0, wall() - marker) if marker else 0.0
    return {"already_elapsed": already, "initial_marker": marker}


def _parse_epoch(text):
    try:
        return datetime.datetime.fromisoformat(str(text)).timestamp()
    except (TypeError, ValueError):
        return None


def latest_evidence_marker(events, ledger, *, initial_marker=None):
    """更晚应评证据的墙钟标记：事件结束与账本样本 captured_at 取最大。

    期间出现更晚应评事件（新样本 captured_at 更大）时等待窗口重置。
    initial_marker 传入预计算的收敛窗口起点（events 不变的轮询方应
    计算一次后复用，避免每次轮询重算窗口）。
    """
    candidates = []
    if initial_marker is not None:
        candidates.append(initial_marker)
    elif events:
        window = convergence_window(events)
        if window.get("initial_marker"):
            candidates.append(window["initial_marker"])
    for s in (ledger or {}).get("samples", []):
        epoch = _parse_epoch(s.get("captured_at"))
        if epoch:
            candidates.append(epoch)
    return max(candidates) if candidates else None


def wait_for_convergence(poll, *, timeout=WAIT_TIMEOUT_SECONDS,
                         interval=POLL_INTERVAL_SECONDS,
                         monotonic=time.monotonic, sleep=time.sleep,
                         already_elapsed=0.0, initial_marker=None):
    """轮询收敛；期间出现更晚应评证据（marker 变大）重置窗口起点。

    poll() -> (converged, marker, payload)。返回 (payload, timed_out)。
    窗口起点为最后一条应评业务事件（already_elapsed 承认已流逝时间），
    15 分钟（WAIT_TIMEOUT_SECONDS）为隔离 E2E 的等待上限常量。
    """
    base = monotonic() - max(0.0, already_elapsed)
    last_marker = initial_marker
    while True:
        converged, marker, payload = poll()
        if marker is not None and (last_marker is None
                                   or marker > last_marker):
            last_marker = marker
            base = monotonic()  # 更晚应评事件重置起点
        if converged:
            return payload, False
        if monotonic() - base >= timeout:
            return payload, True
        remaining = timeout - (monotonic() - base)
        sleep(min(interval, max(0.0, remaining)))


# =============================================================================
# 第六节: A2 准入计数归因
# =============================================================================


def attribute_capture(before, after, attributed_by_case, *,
                      policy_version="", evaluation_enabled=True,
                      counter_epoch_changed=False):
    """逐例采集入口计数差归因：无法唯一归因记 unknown。

    - captured 差与逐例归因合计的差 -> unknown（入口未上报归属）；
    - eligible 差 - selected 差 -> 未抽样；capture_error+queue_full 差 ->
      未准入；评估关闭且 eligible 有增量 -> 关闭单独列示；
    - counter_epoch 变化（重启放开策略）：不补采，仅归因重启后样本。
    """
    before = before or {}
    after = after or {}
    keys = set(before) | set(after)
    diff = {k: int(after.get(k, 0) or 0) - int(before.get(k, 0) or 0)
            for k in keys}
    cases = {case: {"attributed": int(count)}
             for case, count in (attributed_by_case or {}).items()}
    attributed = sum(int(c) for c in (attributed_by_case or {}).values())
    captured_diff = max(0, diff.get("captured", 0))
    unknown = max(0, captured_diff - attributed)
    # 计数跨 epoch 累计（重启不归零）：before 快照取自重启时刻时，diff
    # 天然只含重启后事件；放开策略不补采由 backfill=False 标注。
    eligible_diff = diff.get("eligible", 0)
    unsampled = max(0, eligible_diff - diff.get("selected", 0))
    not_admitted = max(0, diff.get("capture_error", 0)
                       + diff.get("queue_full", 0))
    disabled = bool(evaluation_enabled is False
                    and diff.get("eligible", 0) > 0
                    and diff.get("selected", 0) == 0)
    return {
        "policy_version": policy_version,
        "backfill": not counter_epoch_changed,
        "counter_epoch_changed": bool(counter_epoch_changed),
        "cases": cases,
        "totals": {
            "eligible_diff": diff.get("eligible", 0),
            "captured_diff": captured_diff,
            "attributed": attributed,
            "unknown": unknown,
            "unsampled": unsampled,
            "not_admitted": not_admitted,
            "disabled": disabled,
        },
    }


# =============================================================================
# 第七节: 报告行
# =============================================================================

# 对账行结果映射：PASS=verified/accepted；SKIP=disabled/unknown/未验证；
# FAIL=missing/mismatch/duplicate/unlinked/pending/missing_result/
# config_anomaly。
_RESULT_BY_STATUS = {
    "verified": "PASS", "accepted": "PASS",
    "disabled": "SKIP", "unknown": "SKIP",
    "missing": "FAIL", "mismatch": "FAIL", "duplicate": "FAIL",
    "unlinked": "FAIL", "pending": "FAIL", "missing_result": "FAIL",
    "config_anomaly": "FAIL",
}


def report_rows(rows, summary, *, verdict=None):
    """构建"评估对账"区报告行（category=评估对账，两节表复用报告约定）。

    attempts 保留逐次（行带 attempt），汇总由渲染层按最终尝试归组；
    附"评估对账汇总"行承载占比与逐定义版本均值摘要。
    """
    report = []
    for row in rows:
        status = row.get("status")
        if status is None:
            # 回执免评等无状态行：不渲染 status= 前缀，原因单独列示。
            reason = row.get("reason") or ""
        else:
            reason = f"status={status}; {row.get('reason') or ''}".rstrip(
                "; ")
        details = []
        for m in row.get("metrics", []):
            version_tag = f"{m['definition_id']}@{m.get('version')}"
            if m.get("metric_version") \
                    and m["metric_version"] != m.get("version"):
                version_tag += f"(指标版本 {m['metric_version']})"
            if m.get("value") is not None:
                value_tag = f"{version_tag}={m['value']}"
                if m.get("export_status") and (
                        m.get("export_verify_reason")
                        or m["export_status"] not in ("verified",
                                                      "accepted")):
                    export_tag = m["export_status"]
                    if m.get("export_verify_reason"):
                        export_tag += f"({m['export_verify_reason']})"
                    # 逐 sink 明细列（聚合最差会掩码缺失 sink——Langfuse
                    # 无投递行必须逐 sink 显式可见）。
                    sink_statuses = m.get("sink_statuses") or {}
                    if sink_statuses:
                        export_tag += "[" + ",".join(
                            f"{sink}={status}"
                            for sink, status in sorted(sink_statuses.items())
                        ) + "]"
                    value_tag += f" -> {export_tag}"
                details.append(value_tag)
            elif m.get("state") == "skipped":
                details.append(f"{version_tag}"
                               f"={m.get('skip_reason')}"
                               + (f"/{m['detail_code']}"
                                  if m.get("detail_code") else ""))
            elif m.get("state") == "pending":
                details.append(f"{version_tag}=pending")
            elif m.get("state") == "error":
                # 作业/结果错误行：渲染 reason_hint（错误类型不落空）。
                details.append(f"{version_tag}=error"
                               + (f"({m['reason_hint']})"
                                  if m.get("reason_hint") else ""))
            elif m.get("export_status"):
                export_tag = m["export_status"]
                if m.get("export_verify_reason"):
                    export_tag += f"({m['export_verify_reason']})"
                details.append(f"{version_tag}-> {export_tag}")
        if details:
            reason = "; ".join([reason] + details)
        report.append({
            "category": "评估对账",
            "name": f'{row.get("case_id") or "未归属"} / '
                    f'尝试{row.get("attempt", 1)} / '
                    f'{row.get("message_id") or "-"} / 对账',
            "result": _RESULT_BY_STATUS.get(status, "SKIP"),
            "trace_id": row.get("trace_id"),
            "trace_url": None,
            "reason": reason,
            "case_id": row.get("case_id") or "__reconciliation__",
            "attempt": row.get("attempt", 1),
            # Data Flow 4 逐行字段：来源、决策、策略版、等待状态与行类别。
            "kind": row.get("kind"),
            "source": row.get("source", ""),
            "decision": row.get("decision"),
            "policy_version": row.get("policy_version"),
            "wait_status": row.get("wait_status"),
        })
    summary_reason = _summary_reason(summary, verdict)
    report.append({
        "category": "评估对账",
        "name": "评估对账汇总",
        "result": ("PASS" if verdict is None or verdict.get("passed")
                   else "FAIL"),
        "trace_id": None, "trace_url": None, "reason": summary_reason,
        "case_id": "__reconciliation_summary__", "attempt": 1,
    })
    return report


def _format_ratio(ratio):
    return "N/A" if ratio is None else f"{ratio:.2f}"


def _summary_reason(summary, verdict):
    parts = []
    ratio = summary.get("at_least_one_valid_ratio")
    counted = summary.get("results_counted", {})
    parts.append(
        f"至少一有效分占比 {_format_ratio(ratio)}"
        f"（去重已选用例 {summary.get('selected_cases', 0)}）；"
        f"结果 {counted.get('total', 0)}"
        f"（有值 {counted.get('valued', 0)}"
        f"/跳过 {counted.get('skipped', 0)}"
        f"/Langfuse 行 {counted.get('langfuse_deliveries', 0)}）")
    for d in summary.get("by_definition", []):
        mean = ("N/A" if d.get("mean") is None
                else f"{d['mean']:.4f}".rstrip("0").rstrip("."))
        parts.append(
            f"{d['definition_id']}@{d.get('version')}"
            f" 有效 {d['valid']}/{d['denominator']}"
            f"（均值 {mean}，不适用 {d['not_applicable']}"
            f"，缺证 {d['missing_evidence']}"
            f"，错误 {d['errors']}，待完成 {d['pending']}）")
    if verdict is not None and not verdict.get("passed"):
        parts.append(f"对账验收失败 {len(verdict.get('failed', []))} 行")
    return "；".join(parts)


def combine_exit_codes(functional_rc, reconciliation_failed):
    """功能 verdict 独立：对账失败且功能退出码为 0 时返回 4（非零）。

    功能已非零时保留功能退出码（两者独立，不互相掩码为 0）。
    """
    if reconciliation_failed and int(functional_rc) == 0:
        return 4
    return int(functional_rc)


# =============================================================================
# 第八节: C 类隔离配置补丁（runner 注入用纯函数）
# =============================================================================

EVALUATION_SOURCE_ALLOWLIST = ("dashboard", "cli", "acp")


def build_evaluation_config_patch(current_config, providers):
    """C 类隔离配置补丁（字段带 evaluation_ 前缀）。

    sampling_rate=1、session_source_allowlist 数组（dashboard/cli/acp）；
    存在 active 且 supports_vision 的 Provider 时绑定视觉 Provider 并
    开启授权释放（无视觉 Provider 不启用视觉字段，不虚设释放）。
    """
    patch = {
        "evaluation_sampling_rate": 1.0,
        "evaluation_session_source_allowlist": list(EVALUATION_SOURCE_ALLOWLIST),
    }
    for provider in providers or []:
        if not isinstance(provider, dict):
            continue
        if provider.get("is_active") and provider.get("supports_vision") \
                and provider.get("id"):
            patch["evaluation_vision_provider_id"] = provider["id"]
            patch["evaluation_vision_data_release_enabled"] = True
            break
    return patch


def config_effective(config, patch):
    """回读有效配置核对：patch 的每个键在回读配置中已生效。"""
    config = config or {}
    for key, expected in (patch or {}).items():
        actual = config.get(key)
        if isinstance(expected, list):
            if list(actual or []) != list(expected):
                return False
        elif actual != expected:
            return False
    return True


# =============================================================================
# 第九节: 账本只读读取门面
# =============================================================================

_EMPTY_LEDGER = {
    "capture": None,
    # evaluation_enabled 不由读取门面虚构：调用方按 effective config 供给。
    "samples": [], "jobs": [], "results": [], "deliveries": [],
    "task_links": [], "definitions": [], "definition_usage": [],
}


def _is_online_current_result(r, jobs_online):
    """online + current 结果行：作业 online、未被 supersedes、未 tombstone。"""
    if r.get("job_id") not in jobs_online:
        return False
    if r.get("supersedes_result_id"):
        return False
    return True


def _open_read_only(path):
    """自包含只读打开：sqlite3 URI mode=ro（黑盒语义，不 import app.*）。

    path 经 percent-encoding 嵌入 file URI，防特殊字符破坏 URI 结构。
    """
    from urllib.parse import quote
    uri = f"file:{quote(str(path))}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def read_ledger(db_path, *, session_ids=None):
    """只读读取评估账本，返回分类器 ledger 契约。

    文件缺失返回 None（分类为 disabled）；库不可读/表缺失按空账本处理；
    打开为 sqlite3 URI mode=ro 只读连接。evaluation_enabled 由调用方
    （runner 合入 effective config）供给，读取门面不虚构。
    session_ids 给定时按真实 session 键限定（探针/同期套件排除；
    无归属身份的样本保留供 A2 unknown 归因）。
    """
    from pathlib import Path as _Path

    path = _Path(db_path)
    if not path.exists():
        return None
    try:
        conn = _open_read_only(path)
    except sqlite3.Error:
        return None
    try:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "evaluation_samples" not in tables:
            return dict(_EMPTY_LEDGER)
        ledger = dict(_EMPTY_LEDGER)
        counters = None
        if "evaluation_capture_counters" in tables:
            row = conn.execute(
                "SELECT counter_epoch, values_json FROM "
                "evaluation_capture_counters WHERE id = 1").fetchone()
            if row is not None:
                counters = {"counter_epoch": str(row[0]),
                            "values": json.loads(row[1] or "{}")}
        ledger["capture"] = counters
        has_tombstones = "evaluation_deletion_tombstones" in tables
        # 一次性载入 tombstoned result ids（避免逐行 N+1 查询）。
        tombstoned = set()
        if has_tombstones:
            tombstoned = {row[0] for row in conn.execute(
                "SELECT subject_id FROM evaluation_deletion_tombstones"
                " WHERE subject_kind='result'")}
        # 样本（含归属身份左连接；target_json 为 target_to_mapping 单一
        # 权威投影：kind/subject_id/subject_revision 键名——defect 1 修复：
        # 旧代码读 subject_kind（不存在）导致普通样本无法分类）。
        samples = []
        for row in conn.execute(
                "SELECT s.sample_id, s.target_json, s.captured_at,"
                " s.sample_probability, s.sampling_policy_version, s.cohort,"
                " i.session_id, i.run_id, i.source"
                " FROM evaluation_samples s"
                " LEFT JOIN evaluation_sample_identities i"
                " ON i.sample_id = s.sample_id"
                " WHERE s.producer_event_id NOT LIKE 'evidence:%'"):
            target = {}
            try:
                target = json.loads(row[1] or "{}")
            except (TypeError, ValueError):
                target = {}
            samples.append({
                "sample_id": row[0], "kind": target.get("kind"),
                "subject_id": target.get("subject_id"),
                "captured_at": row[2],
                "sample_probability": row[3],
                "sampling_policy_version": row[4], "cohort": row[5],
                "session_id": target.get("session_id") or row[6],
                "run_id": target.get("run_id") or row[7], "source": row[8],
            })
        if session_ids is not None:
            samples = [s for s in samples
                       if s.get("session_id") is None
                       or s.get("session_id") in set(session_ids)]
        ledger["samples"] = samples
        # 作业（online 限定）。
        jobs = [{"job_id": row[0], "sample_id": row[1],
                 "definition_id": row[2], "definition_version": row[3],
                 "experiment_id": row[4], "status": row[5]}
                for row in conn.execute(
                    "SELECT job_id, sample_id, definition_id,"
                    " definition_version, experiment_id, status"
                    " FROM evaluation_jobs WHERE experiment_id IS NULL")]
        ledger["jobs"] = jobs
        jobs_online = {j["job_id"] for j in jobs}
        # 结果（online 作业 + current：排除被取代与已 tombstone）。
        results = []
        for row in conn.execute(
                "SELECT result_id, job_id, metric_name, metric_version,"
                " status, skip_reason, detail_code, typed_value_json,"
                " evaluation_trace_id, evaluated_at, supersedes_result_id"
                " FROM evaluation_results"):
            record = {
                "result_id": row[0], "job_id": row[1],
                "metric_name": row[2], "metric_version": row[3],
                "status": row[4], "skip_reason": row[5],
                "detail_code": row[6], "typed_value_json": row[7],
                "evaluation_trace_id": row[8], "evaluated_at": row[9],
                "supersedes_result_id": row[10],
            }
            if not _is_online_current_result(record, jobs_online):
                continue
            if record["result_id"] in tombstoned:
                continue
            results.append(record)
        ledger["results"] = results
        ledger["deliveries"] = [
            {"delivery_id": row[0], "result_id": row[1], "sink": row[2],
             "projection_version": row[3], "external_id": row[4],
             "status": row[5], "last_error_type": row[6]}
            for row in conn.execute(
                "SELECT delivery_id, result_id, sink, projection_version,"
                " external_id, status, last_error_type"
                " FROM evaluation_deliveries")]
        if "evaluation_task_links" in tables:
            ledger["task_links"] = [
                {"task_id": row[0], "status": row[1], "selected": row[2],
                 "policy_version": row[3], "origin_session_id": row[4]}
                for row in conn.execute(
                    "SELECT task_id, status, selected, policy_version,"
                    " origin_session_id FROM evaluation_task_links")]
        if "evaluation_definitions" in tables:
            ledger["definitions"] = [
                {"definition_id": row[0], "version": row[1],
                 "metric_name": row[2],
                 # target_kind 列为 JSON 数组文本（v9 多值列），解析为
                 # 成员集合供 classify 按成员关系归类（defect 3a）。
                 "target_kind": definition_target_kinds(row[3])}
                for row in conn.execute(
                    "SELECT definition_id, version, metric_name, target_kind"
                    " FROM evaluation_definitions")]
        if "evaluation_definition_usage" in tables:
            ledger["definition_usage"] = [
                {"definition_id": row[0], "version": row[1],
                 "online_enabled": row[2]}
                for row in conn.execute(
                    "SELECT definition_id, definition_version, online_enabled"
                    " FROM evaluation_definition_usage")]
        return ledger
    except sqlite3.Error:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass
