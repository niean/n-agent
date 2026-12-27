# tests/e2e/e2e_artifact_assert.py
"""制品断言 helper 与任务终态关闭负例（plan-261222 T9，spec-261222 第 5 节）。

纯函数 + 薄 IO 适配，遵循 e2e_isolation.py / evaluation_kb_checker.py 的
既有模式：纯函数可宿主单测，CLI 入口薄封装，退出码语义明确
（0=通过，2=失败，4=用法错误）。不 import 任何 app.* 模块于模块顶层；
容器内真实关闭路径经 terminal_disabled_probe 惰性导入真实
SQLiteEvaluationStore 与 EvaluationTaskTerminalService（enabled=False）
驱动，scratch 库为本轮独占临时文件，禁止向共享实例提交任务。

职责（spec-261222 第 5 节）：

- 制品断言：提交前冻结预期文件名/类型/内容摘要；按 task_id/artifact_id
  关联下载字节；同名异任务制品拒绝；内容仅内存校验，报告只记摘要
  （SHA-256 + size），不落原文。
- 终态轮询判定：从任务提交起每 2 秒轮询，单任务上限 180 秒与全套总截止
  取较早者；每次请求携带剩余预算、休眠不越过截止；区分 task_not_terminal、
  link_pending、result_missing、artifact_mismatch；截止点后迟到结果只追加
  诊断，不改写当轮结论；重复通知/扫描恢复/重放对同一终态只认可一个
  current 结果（同身份同值收敛、异值冲突）；已知失败任务须 agent.task_
  success=false，cancelled/expired/未知状态不可判负；成功但制品错漏只判
  检查失败（不伪造账本失败分）。
- 终态关闭负例（AC07 关闭分支）：evaluation_task_terminal_enabled=false
  时关联保持 pending、报告能力未启用原因、不产生终态评分行。

CLI::

    python3 tests/e2e/e2e_artifact_assert.py terminal-disabled-probe \
        --scratch-db PATH --task-id ID

退出码：0=负例通过；2=负例失败/执行异常；4=用法错误。
"""
from __future__ import annotations

import argparse
import asyncio
import datetime
import hashlib
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

# ---------------------------------------------------------------------------
# 常量与异常
# ---------------------------------------------------------------------------

POLL_INTERVAL_SECONDS = 2.0
TASK_TERMINAL_TIMEOUT_SECONDS = 180.0
METRIC_TASK_SUCCESS = "agent.task_success"

# 任务终态状态词表（与 app.application.evaluation_task_terminal 词表一致；
# 本模块独立固化，不 import app.*）
TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled", "expired"})
NON_TERMINAL_STATUSES = frozenset({"queued", "running", "waiting_approval"})
# 撤销/过期终态不可判负（spec 第 5 节：不把未知、撤销或超时当业务判负）
UNDETERMINED_TERMINAL_STATUSES = frozenset({"cancelled", "expired"})

USAGE_EXIT = 4
FAIL_EXIT = 2

# 终态关闭负例的能力未启用原因（B 类开关默认 false，Dashboard 无写入口）
CAPABILITY_DISABLED_REASON = "evaluation_task_terminal_enabled=false"

# 关闭扫描摘要的统一零值键集（与 scan_once 返回键集一致）
_DISABLED_SCAN_ZERO_SUMMARY = {
    "processed": 0, "submitted": 0, "closed": 0, "pending": 0,
}


class UsageError(ValueError):
    """用法/输入契约错误（CLI 层捕获后以退出码 4 报告）。"""


def _iso_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# (a) 制品断言：冻结预期 + 下载字节关联断言（spec 第 5 节）
# ---------------------------------------------------------------------------


def content_sha256(data: bytes) -> str:
    if not isinstance(data, (bytes, bytearray)):
        raise UsageError("制品内容必须是字节序列")
    return hashlib.sha256(bytes(data)).hexdigest()


def freeze_artifact_expectations(
    task_id: str, entries: Sequence[Mapping[str, Any]], *,
    frozen_at: str | None = None,
) -> dict[str, Any]:
    """提交前冻结制品预期（文件名/类型/内容摘要），产出可复核摘要。

    entries: [{"name", "mime", "content"(bytes)}]；冻结结果只携带摘要，
    不携带原文；digest 为预期集的规范 JSON 内容寻址摘要，预期内容任何
    变更必改摘要。
    """
    task_id = str(task_id or "").strip()
    if not task_id:
        raise UsageError("冻结制品预期需要 task_id")
    seen: set[str] = set()
    expectations: list[dict[str, str]] = []
    for entry in entries or ():
        name = str((entry or {}).get("name") or "").strip()
        if not name:
            raise UsageError("冻结制品预期拒绝空文件名")
        if name in seen:
            raise UsageError(f"冻结制品预期拒绝重复文件名: {name}")
        seen.add(name)
        expectations.append({
            "name": name,
            "mime": str((entry or {}).get("mime") or ""),
            "sha256": content_sha256((entry or {}).get("content") or b""),
        })
    canonical = json.dumps(
        sorted(expectations, key=lambda e: e["name"]),
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return {
        "task_id": task_id,
        "frozen_at": frozen_at or _iso_now(),
        "expectations": sorted(expectations, key=lambda e: e["name"]),
        "digest": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
    }


def assert_downloaded_artifacts(
    frozen: Mapping[str, Any], downloads: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """按 task_id/artifact_id 关联下载字节并核对冻结预期。

    - 同名异任务制品拒绝（task_id 不符即拒绝，不可抵充本任务预期）；
    - 预期文件名集合精确相等（缺件/多件均失败）、mime 与内容摘要逐一
      核对；
    - 报告只记摘要（name/mime/sha256/size），绝不携带原文。
    """
    expected_task_id = str((frozen or {}).get("task_id") or "")
    expected = {
        str(e.get("name")): e for e in (frozen or {}).get("expectations") or ()
    }
    reasons: list[str] = []
    foreign: list[str] = []
    mine: dict[str, dict[str, Any]] = {}
    for download in downloads or ():
        download = download or {}
        download_task = str(download.get("task_id") or "")
        name = str(download.get("name") or "")
        if download_task != expected_task_id:
            foreign.append(f"{name or '<empty>'} (task_id={download_task})")
            continue
        if name in mine:
            prior = mine[name]
            if prior["sha256"] != content_sha256(download.get("content") or b""):
                reasons.append(f"同名制品内容冲突: {name}")
                continue
            continue
        mine[name] = {
            "mime": str(download.get("mime") or ""),
            "sha256": content_sha256(download.get("content") or b""),
            "size": len(bytes(download.get("content") or b"")),
        }
    if foreign:
        reasons.append("同名异任务制品拒绝: " + ", ".join(sorted(foreign)))
    for name in sorted(expected):
        if name not in mine:
            reasons.append(f"预期制品未下载: {name}")
    for name in sorted(set(mine) - set(expected)):
        reasons.append(f"非预期制品: {name}")
    for name in sorted(set(mine) & set(expected)):
        exp = expected[name]
        got = mine[name]
        if got["mime"] != str(exp.get("mime") or ""):
            reasons.append(
                f"mime 不符: {name} 预期 {exp.get('mime')} 实际 {got['mime']}")
        if got["sha256"] != str(exp.get("sha256") or ""):
            reasons.append(f"内容不符: {name}")
    summaries = [
        {"name": name, "mime": mine[name]["mime"],
         "sha256": mine[name]["sha256"], "size": mine[name]["size"]}
        for name in sorted(set(mine) & set(expected))
    ]
    return {
        "verdict": "fail" if reasons else "pass",
        "reasons": reasons,
        "summaries": summaries,
    }


# ---------------------------------------------------------------------------
# 终态评分行：current 唯一性与业务判值（spec 第 5 节）
# ---------------------------------------------------------------------------


def _value_key(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return repr(value)


def select_current_task_success(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """从评分行中选出唯一 current 的 agent.task_success 结果。

    重复通知、扫描恢复和重放只认可同一终态的一个 current 结果：同身份
    （subject_revision）同值多行收敛为一行（幂等重放），异值或多身份
    并存为 conflict。非 current 行与其它指标行不参与。
    """
    current_rows = [
        dict(row or {}) for row in rows or ()
        if str((row or {}).get("metric") or "") == METRIC_TASK_SUCCESS
        and (row or {}).get("current")
    ]
    groups: dict[str, list[Any]] = {}
    first_row: dict[str, Any] | None = None
    for row in current_rows:
        identity = str(row.get("subject_revision") or "")
        groups.setdefault(identity, []).append(row.get("value"))
        if first_row is None:
            first_row = row
    if not groups:
        return {"verdict": "missing", "row": None, "value": None,
                "reasons": []}
    conflicting = [
        identity for identity, values in groups.items()
        if len({_value_key(v) for v in values}) > 1
    ]
    if conflicting or len(groups) > 1:
        if conflicting:
            reason = (
                "评分行冲突: 同一终态存在多个 current 值 "
                f"(subject_revision={','.join(sorted(conflicting))})")
        else:
            reason = (
                "评分行冲突: 同一任务存在多个 current 终态身份 "
                f"(subject_revision={','.join(sorted(groups))})")
        return {"verdict": "conflict", "row": None, "value": None,
                "reasons": [reason]}
    identity = next(iter(groups))
    return {
        "verdict": "ok",
        "row": first_row,
        "value": groups[identity][0],
        "reasons": [],
    }


def judge_task_success(
    row: Mapping[str, Any] | None, terminal_status: str,
) -> dict[str, Any]:
    """终态 -> agent.task_success 业务判值。

    succeeded/failed 为可判终态：value 必须是布尔，非布尔值（含真值
    强转，如 1/"true"）一律拒绝，非法值按 None 处理，由调用方判
    value_mismatch；cancelled/expired/未知状态不可判负
    （judged=False、value=None）。
    """
    value = (row or {}).get("value")
    if not isinstance(value, bool):
        value = None
    if terminal_status in ("succeeded", "failed"):
        return {"judged": True, "value": value}
    return {"judged": False, "value": None}


# ---------------------------------------------------------------------------
# 轮询预算（spec 第 5 节：每 2 秒、180 秒与总截止取早、请求/休眠均限剩余）
# ---------------------------------------------------------------------------


def remaining_seconds(deadline: float, now: float) -> float:
    return max(0.0, float(deadline) - float(now))


def bounded_interval(interval: float, deadline: float, now: float) -> float:
    """休眠上界 = min(轮询间隔, 剩余预算)；预算耗尽返回 0（不再休眠）。"""
    return min(max(0.0, float(interval)), remaining_seconds(deadline, now))


def poll_task_terminal(
    task_id: str, *,
    expected_status: str,
    frozen: Mapping[str, Any],
    fetch_task: Callable[[str, float], Mapping[str, Any] | None],
    fetch_link: Callable[[str, float], Mapping[str, Any] | None],
    fetch_results: Callable[[str, float], Sequence[Mapping[str, Any]]],
    fetch_downloads: Callable[[str, float], Sequence[Mapping[str, Any]]]
    | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    deadline: float | None = None,
    task_timeout: float = TASK_TERMINAL_TIMEOUT_SECONDS,
    interval: float = POLL_INTERVAL_SECONDS,
) -> dict[str, Any]:
    """限时轮询单任务的终态链路并给出观察结论。

    输入 fetch_* 均以 (task_id, remaining) 调用：remaining 为当前剩余
    预算，适配层可用其约束单次请求超时；helper 保证仅在预算内发起请求、
    休眠不越过截止。单任务预算 = min(start + task_timeout, deadline)。

    观察结论 verdict：
    - pass: 终态与预期一致且评分/制品断言全部满足
      （succeeded -> current agent.task_success=true + 制品内容核对；
       failed -> current agent.task_success=false，已核实业务判负）；
    - fail: artifact_mismatch / value_mismatch / status_mismatch /
      task_not_found（契约或证据错误；成功但制品错漏只判检查失败，
      task_success_value 保持 true，不伪造业务判负）；
    - undetermined: task_not_terminal / link_pending / result_missing /
      unknown_status / 撤销与过期终态——不可判负，不产生业务 false。
    截止后迟到结果只追加 diagnostics.late_results，不改写结论。
    """
    if expected_status not in ("succeeded", "failed"):
        raise UsageError(
            f"expected_status 仅允许 succeeded/failed: {expected_status!r}")
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    started_at = clock()
    task_deadline = started_at + float(task_timeout)
    if deadline is not None:
        task_deadline = min(task_deadline, float(deadline))
    diagnostics: dict[str, Any] = {}
    last_state = "task_not_terminal"
    polls = 0
    terminal_version: str | None = None
    terminal_status: str | None = None
    task_success_value: bool | None = None

    def _observe(**fields: Any) -> dict[str, Any]:
        return {
            "task_id": task_id,
            "verdict": fields.get("verdict", "undetermined"),
            "class": fields.get("class", last_state),
            "task_success_value": task_success_value,
            "terminal_status": terminal_status,
            "terminal_version": terminal_version,
            "reasons": fields.get("reasons", []),
            "diagnostics": diagnostics,
            "polls": polls,
        }

    while True:
        remaining = remaining_seconds(task_deadline, clock())
        if remaining <= 0:
            break
        polls += 1
        task = fetch_task(task_id, remaining)
        if task is None:
            return _observe(verdict="fail", **{"class": "task_not_found"},
                            reasons=[f"任务不存在: {task_id}"])
        status = str(task.get("status") or "")
        if status in NON_TERMINAL_STATUSES:
            last_state = "task_not_terminal"
        elif status not in TERMINAL_STATUSES:
            return _observe(
                reasons=[f"任务状态未知，保守不判负: {status or '<empty>'}"])
        else:
            terminal_status = status
            link = fetch_link(task_id, remaining)
            if link is None or str(link.get("status") or "") == "pending":
                last_state = "link_pending"
            else:
                terminal_version = (
                    str(link.get("terminal_version")) if link.get(
                        "terminal_version") is not None else None)
                current = select_current_task_success(
                    fetch_results(task_id, remaining))
                if current["verdict"] != "ok":
                    last_state = "result_missing"
                else:
                    judged = judge_task_success(current["row"], status)
                    task_success_value = judged["value"]
                    outcome = _judge_outcome(
                        expected_status=expected_status, status=status,
                        judged=judged, frozen=frozen, task_id=task_id,
                        remaining=remaining,
                        fetch_downloads=fetch_downloads)
                    if outcome is not None:
                        verdict, class_, reasons = outcome
                        return _observe(verdict=verdict, **{"class": class_},
                                        reasons=reasons)
                    return _observe(verdict="pass", **{"class": "terminal_pass"})
        pause = bounded_interval(interval, task_deadline, clock())
        if pause <= 0:
            break
        sleep(pause)

    # 截止点后迟到结果只追加诊断：一次明确的诊断读取（remaining=0），
    # 无论是否发现结果都不改写当轮结论
    try:
        late_rows = [
            dict(row or {}) for row in (fetch_results(task_id, 0) or ())
            if str((row or {}).get("metric") or "") == METRIC_TASK_SUCCESS
            and (row or {}).get("current")
        ]
    except Exception as exc:  # 诊断读取失败仅记录，不影响结论
        diagnostics["late_results_error"] = (
            f"{type(exc).__name__}: {exc}"[:200])
    else:
        if late_rows:
            diagnostics["late_results"] = [
                {"value": row.get("value"),
                 "subject_revision": row.get("subject_revision")}
                for row in late_rows
            ]
    return _observe(
        reasons=[f"预算耗尽（{last_state}），不可判负不产生业务 false"])


def _judge_outcome(
    *, expected_status: str, status: str, judged: Mapping[str, Any],
    frozen: Mapping[str, Any], task_id: str, remaining: float,
    fetch_downloads: Callable[[str, float], Sequence[Mapping[str, Any]]]
    | None,
) -> tuple[str, str, list[str]] | None:
    """终态与预期一致时的判值/制品断言；None 表示全部通过。"""
    if status in UNDETERMINED_TERMINAL_STATUSES:
        # 撤销/过期不可判负（无论预期为何）
        return ("undetermined", "undetermined_terminal",
                [f"终态 {status} 不可判负"])
    if status != expected_status:
        return ("fail", "status_mismatch",
                [f"终态 {status} 与预期 {expected_status} 不符"])
    value = judged["value"]
    if status == "succeeded":
        if value is not True:
            return ("fail", "value_mismatch",
                    [f"成功终态的 current agent.task_success 非布尔 true: "
                     f"{value!r}"])
        downloads = (fetch_downloads(task_id, remaining) or []) \
            if fetch_downloads else []
        artifacts = assert_downloaded_artifacts(frozen, downloads)
        if artifacts["verdict"] != "pass":
            return ("fail", "artifact_mismatch", list(artifacts["reasons"]))
        return None
    # expected_status == "failed"（已知失败任务须核实 false）
    if value is not False:
        return ("fail", "value_mismatch",
                [f"已核实失败终态的 current agent.task_success 非布尔 "
                 f"false: {value!r}"])
    return ("pass", "business_false", [])


# ---------------------------------------------------------------------------
# (b) 终态关闭负例（AC07 关闭分支）：enabled=false 的真实关闭路径
# ---------------------------------------------------------------------------


def evaluate_terminal_disabled_outcome(
    *, link_before: Mapping[str, Any] | None,
    link_after: Mapping[str, Any] | None,
    scan_summary: Mapping[str, Any], results_before: int,
    results_after: int, counters: Mapping[str, Any],
) -> dict[str, Any]:
    """评估"能力关闭"负例结果：关联保持 pending、扫描全零、无终态评分行。

    scan_summary 为真实服务 scan_once() 的返回（enabled=false 时统一键
    集全零）；counters 须包含 task_terminal_disabled_scan 计数（能力未
    启用的观测证据）。失败原因逐项列出，报告能力未启用原因。
    """
    reasons: list[str] = []
    before_status = str((link_before or {}).get("status") or "")
    if before_status != "pending":
        reasons.append(f"前置关联缺失或非 pending: {before_status or '<missing>'}")
    if link_after is None:
        reasons.append("关闭路径后关联缺失")
    else:
        after_status = str(link_after.get("status") or "")
        if after_status != "pending":
            reasons.append(
                f"关闭路径后关联离开 pending: status={after_status}")
        if (link_after.get("terminal_version")
                != (link_before or {}).get("terminal_version")):
            reasons.append("关闭路径冻结了终态版本")
    if dict(scan_summary or {}) != _DISABLED_SCAN_ZERO_SUMMARY:
        reasons.append(f"关闭扫描摘要非零: {dict(scan_summary or {})}")
    if int(results_after) != int(results_before):
        reasons.append(
            f"关闭路径产生终态评分行: results {results_before} -> {results_after}")
    if int((counters or {}).get("task_terminal_disabled_scan") or 0) < 1:
        reasons.append(
            "能力未启用计数缺失（task_terminal_disabled_scan 未观测到关闭扫描）")
    return {
        "verdict": "fail" if reasons else "pass",
        "capability_reason": CAPABILITY_DISABLED_REASON,
        "reasons": reasons,
        "evidence": [] if reasons else [
            "关联保持 pending",
            "关闭扫描摘要全零（processed/submitted/closed/pending=0）",
            "无终态评分行（evaluation_results 计数不变）",
            "task_terminal_disabled_scan 计数>=1",
        ],
    }


class _NoopPort:
    """disabled 服务不可达的端口占位（enabled=false 短路，永不调用）。"""

    def __getattr__(self, name: str):  # noqa: D105
        def _unreachable(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError(
                f"enabled=false 的终态服务不应调用端口方法: {name}")
        return _unreachable


def _count_results(db_path: str) -> int:
    """scratch 账本 evaluation_results 行数（只读；表缺失按 0）。"""
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return 0
    try:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "evaluation_results" not in tables:
            return 0
        return int(conn.execute(
            "SELECT COUNT(*) FROM evaluation_results").fetchone()[0])
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


def terminal_disabled_probe(scratch_db: str, task_id: str) -> dict[str, Any]:
    """本地隔离集成驱动真实关闭路径（宿主/容器均可执行）。

    真实 SQLiteEvaluationStore 建 scratch 账本并写入 pending 关联，真实
    EvaluationTaskTerminalService（enabled=False）执行 scan_once()，随后
    核对：关联保持 pending、扫描摘要全零、无终态评分行、能力未启用计数
    可观测。scratch 库为调用方独占临时文件，不触共享实例。
    """
    scratch_db = str(scratch_db or "").strip()
    task_id = str(task_id or "").strip()
    if not scratch_db or not task_id:
        raise UsageError("terminal-disabled-probe 需要 scratch_db 与 task_id")
    # 容器内执行路径惰性导入（宿主单测同样经真实 app 模块驱动）
    from app.application.evaluation_task_terminal import (
        EvaluationTaskTerminalService,
    )
    from app.infrastructure.evaluation.store import SQLiteEvaluationStore

    store = SQLiteEvaluationStore(scratch_db)
    asyncio.run(store.upsert_task_link({
        "task_id": task_id,
        "service": "n-agent",
        "selected": True,
        "source": "e2e-terminal-disabled",
        "status": "pending",
    }))
    link_before = dict(asyncio.run(store.get_task_link(task_id)))
    results_before = _count_results(scratch_db)

    service = EvaluationTaskTerminalService(
        task_reader=_NoopPort(),
        manifest_reader=_NoopPort(),
        artifact_port=_NoopPort(),
        store=store,
        constraints=_NoopPort(),
        evidence_store=_NoopPort(),
        evaluation_service=_NoopPort(),
        enabled=False,
        scan_seconds=1.0,
    )
    scan_summary = asyncio.run(service.scan_once())
    counters = service.counters.snapshot()
    link_after = dict(asyncio.run(store.get_task_link(task_id)))
    results_after = _count_results(scratch_db)

    verdict = evaluate_terminal_disabled_outcome(
        link_before=link_before, link_after=link_after,
        scan_summary=scan_summary, results_before=results_before,
        results_after=results_after, counters=counters)
    verdict["task_id"] = task_id
    verdict["scratch_db"] = scratch_db
    verdict["scan_summary"] = dict(scan_summary)
    verdict["counters"] = {
        key: counters.get(key, 0) for key in ("task_terminal_disabled_scan",)}
    return verdict


# ---------------------------------------------------------------------------
# CLI 入口（薄封装）
# ---------------------------------------------------------------------------


class _GuardParser(argparse.ArgumentParser):
    """用法错误使用独立退出码 4，与负例失败的退出码 2 区分。"""

    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        sys.stderr.write("e2e_artifact_assert: %s\n" % message)
        raise SystemExit(USAGE_EXIT)


def main(argv: list[str] | None = None) -> int:
    """CLI 入口。退出码：0=负例通过，2=负例失败/执行异常，4=用法错误。"""
    parser = _GuardParser(
        prog="e2e_artifact_assert",
        description="E2E 制品断言与任务终态关闭负例")
    sub = parser.add_subparsers(dest="command", required=True)
    probe = sub.add_parser(
        "terminal-disabled-probe",
        help="enabled=false 真实关闭路径负例（scratch 账本）")
    probe.add_argument("--scratch-db", required=True,
                       help="本轮独占 scratch 账本路径")
    probe.add_argument("--task-id", required=True,
                       help="负例任务关联 ID（建议携带本轮 run 标识）")
    args = parser.parse_args(argv)

    if args.command == "terminal-disabled-probe":
        try:
            verdict = terminal_disabled_probe(args.scratch_db, args.task_id)
        except Exception as exc:
            verdict = {
                "verdict": "fail",
                "capability_reason": CAPABILITY_DISABLED_REASON,
                "reasons": [f"探针执行异常 {type(exc).__name__}: "
                            f"{str(exc)[:200]}"],
            }
        print(json.dumps(verdict, ensure_ascii=False, sort_keys=True))
        return 0 if verdict.get("verdict") == "pass" else FAIL_EXIT
    parser.error(f"未知子命令: {args.command}")
    return USAGE_EXIT


if __name__ == "__main__":
    sys.exit(main())
