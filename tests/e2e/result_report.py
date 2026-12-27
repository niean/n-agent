"""宿主 stdlib 报告工具：记录用例结果，生成 Grafana Tempo 直达链接。"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


LANGFUSE_TRACES_URL = "http://langfuse.localhost/project/n-agent-local-project/traces"
LANGFUSE_SESSIONS_URL = "http://langfuse.localhost/project/n-agent-local-project/sessions"

# 报告 schema 版本：v2 起支持双层判定（delivery/e2e verdict）、scope、依赖清单
# 与覆盖字段；老报告无新字段时按既有行为渲染（缺字段显示未知，不虚构判定）。
# 与 e2e_verdicts.SCHEMA_VERSION 双处维护，变更时须同步。
SCHEMA_VERSION = 2


# ---------------------------------------------------------------------------
# 脱敏（T12，spec Error Handling：在 tee 或其他持久化之前脱敏，禁止先写
# 原始响应再事后覆盖）。模式只覆盖凭证格式（Authorization 头、键值对的
# api_key/token/password/secret/credential），不覆盖业务文本；套件内部
# 结构化报告由各套件自身脱敏（如 Runner _scrub_secrets、评估 sentinel）。
# ---------------------------------------------------------------------------
_REDACT_AUTH_RE = re.compile(
    r"(?i)(authorization\s*:\s*)(?:bearer\s+)?[^\s&;\"']+")
_REDACT_JSON_RE = re.compile(
    r"(?i)(\"(?:api_?key|token|password|secret|credential)\"\s*:\s*)"
    r"\"[^\"\n]*\"")
_REDACT_KV_RE = re.compile(
    r"(?i)\b((?:api_?key|token|password|secret|credential|sig|signature)"
    r"[a-z_]*=)[^&\s\"']+")


def redact_secrets(text):
    """凭证格式敏感内容统一替换为 [REDACTED]；非敏感内容原样保留。"""
    text = _REDACT_JSON_RE.sub(lambda m: m.group(1) + '"[REDACTED]"', text)
    text = _REDACT_AUTH_RE.sub(lambda m: m.group(1) + "[REDACTED]", text)
    text = _REDACT_KV_RE.sub(lambda m: m.group(1) + "[REDACTED]", text)
    return text


def langfuse_url(trace_id):
    if not re.fullmatch(r"[0-9a-f]{32}", trace_id or "") or trace_id == "0" * 32:
        return None
    return f"{LANGFUSE_TRACES_URL}/{trace_id}"


def langfuse_session_url(session_id):
    """Langfuse Sessions 直达链接；无效 id 返回 None（调用方回退）。"""
    if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9._:@-]{1,128}", session_id):
        return None
    return f"{LANGFUSE_SESSIONS_URL}/{session_id}"


def langfuse_links(case):
    """Langfuse 列链接（用户裁定 2026-12-20：优先 Sessions 直达）。
    session_id 支持单值或列表（多会话用例逐个列出）；行无会话时回退
    trace 链接，均无返回空列表（渲染为"无"）。"""
    raw = case.get("session_id")
    ids = [raw] if isinstance(raw, str) else list(raw or [])
    links = [u for u in (langfuse_session_url(s) for s in ids) if u]
    if not links:
        fallback = langfuse_url(case.get("trace_id"))
        if fallback:
            links.append(fallback)
    return links


def trace_url(base_url, trace_id):
    if not re.fullmatch(r"[0-9a-f]{32}", trace_id or "") or trace_id == "0" * 32:
        return None
    base = urlsplit(base_url)
    if base.scheme not in ("http", "https") or not base.netloc or base.username or base.password:
        return None
    datasource = {"type": "tempo", "uid": "nagent-tempo"}
    panes = {"trace": {
        "datasource": datasource["uid"],
        "queries": [{"refId": "A", "queryType": "traceql", "query": trace_id,
                     "datasource": datasource}],
        "range": {"from": "now-1h", "to": "now"},
    }}
    params = [(k, v) for k, v in parse_qsl(base.query)
              if k not in ("panes", "left", "right", "schemaVersion")]
    params.extend([("schemaVersion", "1"), ("panes", json.dumps(panes, separators=(",", ":")))])
    return urlunsplit((base.scheme, base.netloc, base.path, urlencode(params), ""))


def disconnect_probe_target(trace, batch):
    """Bind the smoke probe to one exact run, never to a session prefix."""
    session = f"otel-smoke-cancel-{batch}"
    trace_id = trace.get("traceId")
    if not isinstance(trace_id, str) or not re.fullmatch(r"[0-9a-f]{32}", trace_id) or trace_id == "0" * 32:
        return None
    if not isinstance(trace.get("spans"), list):
        return None
    roots = [s for s in trace.get("spans", []) if isinstance(s, dict) and s.get("traceId") == trace_id
             and s.get("name") == "invoke_agent n-agent"
             and isinstance(s.get("attrs"), dict) and s["attrs"].get("gen_ai.conversation.id") == session]
    if len(roots) != 1:
        return None
    run = roots[0]["attrs"].get("nagent.agent.run_id")
    if not isinstance(run, str) or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", run):
        return None
    return {"target_service": "n-agent", "session_id": session, "run_id": run}


def new_report(run_id, *, comparison_only=False):
    cases = (("langfuse-comparison", "OTel 与 Langfuse 数值一致性"),) if comparison_only else (
        ("good", "成功调用与三信号关联"),
        ("fail", "Provider 500 错误记录"),
        ("cancel", "客户端断连后 Span 收尾"),
    )
    return {"run_id": run_id, "schema_version": SCHEMA_VERSION,
            "suite": "otel-langfuse-comparison" if comparison_only else "otel-smoke", "cases": [
        {"category": "OTel", "id": key, "name": name, "result": "SKIP", "trace_id": None,
         "trace_url": None, "reason": "未执行"}
        for key, name in cases
    ]}


def new_checks_report(run_id, keys):
    names = {"artifacts": "Artifact 管理检查"}
    return {"run_id": run_id, "schema_version": SCHEMA_VERSION, "suite": "management-checks", "cases": [
        {"category": "制品", "id": key, "name": names[key], "result": "SKIP", "trace_id": None,
         "trace_url": None, "reason": "未执行；管理接口与文件/配置检查不产生对话 Trace"}
        for key in keys]}


# T22 评估套件（evaluation_e2e.sh）：用例身份与脚本内 report_case begin
# 一一对应；reconciliation 覆盖 AC11 三元对账，experiment 覆盖 AC09
# execute/replay，unlinked 覆盖 AC08。
EVALUATION_CASES = (
    ("reconciliation", "固定 3 样本三元对账（账本/Langfuse/Loki）"),
    ("experiment", "execute/replay 实验真实可见"),
    ("unlinked", "未采样与迟到样本边界"),
)


def new_evaluation_report(run_id):
    return {"run_id": run_id, "schema_version": SCHEMA_VERSION, "suite": "evaluation-e2e", "cases": [
        {"category": "评估", "id": key, "name": name, "result": "SKIP", "trace_id": None,
         "trace_url": None, "reason": "未执行"}
        for key, name in EVALUATION_CASES]}


def finish(report, base_url, exit_code):
    report["exit_code"] = exit_code
    for case in report["cases"]:
        if case["result"] == "RUNNING":
            case.update(result="FAIL", reason="用例执行中断或断言失败，详见终端诊断")
        case["trace_url"] = trace_url(base_url, case["trace_id"])


CATEGORY_ORDER = ("对话", "制品", "OTel", "评估", "评估对账")
OVERVIEW_CATEGORY_ORDER = CATEGORY_ORDER
_CATEGORY_RANK = {name: index for index, name in enumerate(CATEGORY_ORDER)}


def order_by_category(cases):
    """按固定分类顺序稳定排序；未知分类按首次出现顺序排在已知分类之后。"""
    return sorted(cases, key=lambda case: _CATEGORY_RANK.get(case.get("category"), len(CATEGORY_ORDER)))


def render_table(cases):
    def cell(value):
        return str(value or "").replace("|", "\\|").replace("\n", " ")
    lines = ["| 分类 | 用例 | 结果 | OTel Trace | Langfuse Session |", "|---|---|---|---|---|"]
    for case in order_by_category(cases):
        trace_link = (f'[查看对比结果]({case["comparison_path"]})' if case.get("comparison_path") else
                      f'[Trace]({case["trace_url"]})' if case.get("trace_url") else "无")
        links = langfuse_links(case)
        langfuse_link = " ".join(f"[Langfuse]({u})" for u in links) if links else "无"
        # 结果列 FAIL 用红色字体（用户要求 2026-12-20）；IDE/Markdown 预览
        # 渲染 inline HTML，纯文本查看退化为 FAIL 原文。
        result = case.get("result")
        result_cell = '<span style="color:red">FAIL</span>' if result == "FAIL" else result
        lines.append("| " + " | ".join(cell(value) for value in (
            case.get("category"), case.get("name", case.get("id")), result_cell,
            trace_link, langfuse_link)) + " |")
    return "\n".join(lines) + "\n"


def case_identity(case):
    return case.get("case_id") if case.get("case_id") is not None else case.get("id")


def group_cases(cases):
    """Group explicit case identities; message/Trace rows are evidence, not cases."""
    groups = {}
    for case in cases:
        key = (case["category"], case_identity(case))
        groups.setdefault(key, []).append(case)
    return groups


def split_attempts(cases):
    groups = group_cases(cases)
    latest = {key: max(row.get("attempt", 1) for row in rows) for key, rows in groups.items()}
    final, retries = [], []
    for row in cases:
        key = (row["category"], row.get("case_id", row["id"]))
        target = final if row.get("attempt", 1) == latest[key] else retries
        target.append(row)
    return final, retries


def render_overview(cases):
    """汇总表：只计最后一次尝试，按用例身份去重；评估对账排在评估之后。"""
    groups = group_cases(cases)
    latest = {key: max(row.get("attempt", 1) for row in rows)
              for key, rows in groups.items()}
    final_rows = [row for row in cases
                  if row.get("attempt", 1) == latest[(row["category"], case_identity(row))]]
    seen, stats = [], {}
    for key, rows in group_cases(final_rows).items():
        category = key[0]
        if category not in stats:
            seen.append(category)
            stats[category] = [0, 0, 0]
        results = {row.get("attempt_result", row["result"]) for row in rows}
        results.update(row["result"] for row in rows)
        stats[category][0] += 1
        if not (results - {"PASS", "SKIP"}) and "SKIP" not in results:
            stats[category][1] += 1
    for key, attempt in latest.items():
        if attempt > 1 and key[0] in stats:
            stats[key[0]][2] += attempt - 1
    known = [c for c in OVERVIEW_CATEGORY_ORDER if c in stats]
    order = known + [c for c in seen if c not in known]
    total = [sum(stats[category][i] for category in order) for i in range(3)]
    columns = ["总计"] + order
    lines = ["| - | " + " | ".join(columns) + " |",
             "|" + "---|" * (len(columns) + 1),
             "| 用例个数 | " + " | ".join(str(v) for v in [total[0]] + [stats[c][0] for c in order]) + " |",
             "| 通过个数 | " + " | ".join(str(v) for v in [total[1]] + [stats[c][1] for c in order]) + " |",
             "| 重试次数 | " + " | ".join(str(v) for v in [total[2]] + [stats[c][2] for c in order]) + " |"]
    return "\n".join(lines) + "\n"


def render_sections(cases):
    final, retries = split_attempts(cases)
    return ("## 结果汇总\n\n" + render_overview(cases) +
            "\n## 结果详情\n\n" + render_table(final) +
            "\n## 重试记录\n\n" + render_table(retries) +
            ("\n无重试记录。\n" if not retries else ""))


def render_summary(cases):
    final, _ = split_attempts(cases)
    counts = {result: 0 for result in ("PASS", "FAIL", "SKIP")}
    for rows in group_cases(final).values():
        results = {row.get("attempt_result", row["result"]) for row in rows}
        results.update(row["result"] for row in rows)
        result = ("FAIL" if results - {"PASS", "SKIP"} else
                  "SKIP" if "SKIP" in results else "PASS")
        counts[result] += 1
    total = sum(counts.values())
    retried = sum(max(row.get("attempt", 1) for row in rows) > 1
                  for rows in group_cases(cases).values())
    if not total:
        outcome = "无测试结果"
    elif counts["PASS"] == total:
        outcome = f"全部通过（{total}/{total}）"
    else:
        outcome = f'通过{counts["PASS"]}/{total}（失败{counts["FAIL"]}，跳过{counts["SKIP"]}）'
    return f"最终结果：{outcome}；其中{retried}/{total}个用例进行了重试。"


def aggregate_report(run_id, directories, exit_code, suite="all", leftover=None):
    spec = importlib.util.spec_from_file_location("e2e_trace_report", Path(__file__).with_name("trace_report.py"))
    support = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(support)
    cases = []
    sources = []
    for directory in directories:
        path = Path(directory) / "report.json"
        source = json.loads(path.read_text())
        sources.append(str(path))
        rows = source["cases"] if source.get("suite") else support.report_cases(source)
        for case in rows:
            if case.get("comparison_path"):
                case["comparison_path"] = str((Path(directory) / case["comparison_path"]).resolve())
        cases.extend(rows)
    # suite 由调用方透传真实入口名（D156）；缺省 all 保持既有行为。
    # leftover（T29）：运行目录 isolation-leftover.json 的登记内容（调用方与
    # verdict.json 同级暂存后经 CLI 读入）；None = 本轮无登记文件，聚合报告
    # 恒带 isolation_leftover 键（渲染显式空态），子套件报告无该键不渲染本节。
    return {"run_id": run_id, "suite": suite, "exit_code": exit_code,
            "sources": sources, "isolation_leftover": leftover,
            "cases": order_by_category(cases)}


# ---------------------------------------------------------------------------
# 父子报告绑定校验（T12，AC01 追加句）：子报告必须来自本轮预登记目录（含
# 路径越界防护），校验父子 run_id、套件名、清单摘要与退出码，并以绑定
# 登记簿拒绝重复绑定（同一目录绑多个套件 / 同一套件绑多个目录）与跨轮
# 借用报告。run.sh 经 CLI 动作 validate-binding 调用；失败原因写入 stderr。
# ---------------------------------------------------------------------------

def validate_child_binding(expected_dir, suite, *, run_id, expected_exit,
                           report_root, bindings_path=None):
    """校验子报告绑定；返回 None（合法）或失败原因字符串。

    - 路径防护：expected_dir 经 realpath 后必须位于 report_root 内；
    - report.json / checklist.json / results.json 必须存在且结构合法，
      report 与 checklist 的 run_id、suite 必须与本轮登记一致，清单摘要
      必须经重算校验（内容与摘要不符拒绝）；
    - report.json 的 exit_code 必须等于子套件实际退出码（expected_exit）；
    - bindings_path（绑定登记簿 JSONL）非 None 时登记绑定并拒绝重复绑定：
      同一目录绑定第二个套件、同一套件绑定第二个目录均拒绝。登记簿写入
      失败按绑定失败处理（不得静默放行）。
    """
    verdicts_spec = importlib.util.spec_from_file_location(
        "e2e_verdicts_for_binding", Path(__file__).with_name("e2e_verdicts.py"))
    e2e_verdicts = importlib.util.module_from_spec(verdicts_spec)
    verdicts_spec.loader.exec_module(e2e_verdicts)

    def fail(reason):
        return reason

    base = os.path.realpath(str(report_root))
    target = os.path.realpath(str(expected_dir))
    if target != base and not target.startswith(base + os.sep):
        return fail("预登记目录越界: %s" % expected_dir)
    if not os.path.isdir(target):
        return fail("预登记目录不存在: %s" % expected_dir)
    report_path = os.path.join(target, "report.json")
    if not os.path.isfile(report_path):
        return fail("子报告缺失: %s" % report_path)
    try:
        with open(report_path, encoding="utf-8") as fh:
            report = json.load(fh)
    except (OSError, ValueError) as exc:
        return fail("子报告不可解析: %s" % exc)
    if not isinstance(report, dict):
        return fail("子报告结构非法")
    if report.get("run_id") != run_id:
        return fail("子报告 run_id 与本轮不符: %r" % (report.get("run_id"),))
    # 套件名校验：报告带 suite 字段时必须与本轮登记套件一致（stem 或其
    # 连字符规范名）；conversations 旧格式报告无 suite 字段，套件身份由
    # 冻结清单（suite + 摘要）承载。
    expected_suites = (suite, suite.replace("_", "-"))
    if report.get("suite") is not None and report.get("suite") not in expected_suites:
        return fail("子报告套件名不符: %r" % (report.get("suite"),))
    if "exit_code" not in report:
        return fail("子报告缺 exit_code，无法核对退出码")
    try:
        report_exit = int(report.get("exit_code"))
    except (TypeError, ValueError):
        return fail("子报告 exit_code 非法: %r" % (report.get("exit_code"),))
    if report_exit != int(expected_exit):
        return fail("子报告退出码 %s 与子套件实际退出码 %s 不符"
                    % (report_exit, expected_exit))
    checklist_path = os.path.join(target, "checklist.json")
    if not os.path.isfile(checklist_path):
        return fail("子清单缺失: %s" % checklist_path)
    try:
        with open(checklist_path, encoding="utf-8") as fh:
            checklist = json.load(fh)
    except (OSError, ValueError) as exc:
        return fail("子清单不可解析: %s" % exc)
    if not isinstance(checklist, dict):
        return fail("子清单结构非法")
    if checklist.get("run_id") != run_id:
        return fail("子清单 run_id 与本轮不符: %r" % (checklist.get("run_id"),))
    if checklist.get("suite") not in expected_suites:
        return fail("子清单套件名不符: %r" % (checklist.get("suite"),))
    digest = checklist.get("digest")
    if not digest:
        return fail("子清单缺摘要")
    extra = {key: value for key, value in checklist.items()
             if key not in ("digest", "run_id", "suite", "items")}
    try:
        refrozen = e2e_verdicts.freeze_checklist(
            checklist.get("run_id"), checklist.get("suite"),
            checklist.get("items"), extra=extra or None)
    except ValueError as exc:
        return fail("子清单校验失败: %s" % exc)
    if refrozen.get("digest") != digest:
        return fail("子清单摘要与内容不符")
    results_path = os.path.join(target, "results.json")
    if not os.path.isfile(results_path):
        return fail("子结果缺失: %s" % results_path)
    try:
        with open(results_path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        return fail("子结果不可解析: %s" % exc)
    records = raw.get("records") if isinstance(raw, dict) else raw
    if not isinstance(records, list) or not records:
        return fail("子结果结构非法或为空")
    if bindings_path is None:
        return None
    # 绑定登记簿：拒绝重复绑定（同一目录绑多个套件 / 同一套件绑多个目录）
    bindings_path = Path(bindings_path)
    entries = []
    if bindings_path.is_file():
        try:
            for line in bindings_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    entries.append(json.loads(line))
        except (OSError, ValueError) as exc:
            return fail("绑定登记簿不可解析: %s" % exc)
    for entry in entries:
        if entry.get("dir") == str(target) and entry.get("suite") != suite:
            return fail("重复绑定：目录已绑定其他套件 %s" % entry.get("suite"))
        if entry.get("suite") == suite and entry.get("dir") != str(target):
            return fail("重复绑定：套件已绑定其他目录 %s" % entry.get("dir"))
    try:
        with open(bindings_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"suite": suite, "dir": str(target),
                                 "run_id": run_id}, ensure_ascii=False) + "\n")
    except OSError as exc:
        return fail("绑定登记写入失败: %s" % exc)
    return None


def apply_verdict(report, blob):
    """挂接双层判定引擎输出到报告顶层。

    写入 schema_version、delivery_verdict、e2e_verdict、scope、依赖清单与
    完整判定 blob（verdict 键），供 write_report 渲染双层判定首屏。
    """
    report["schema_version"] = SCHEMA_VERSION
    report["delivery_verdict"] = blob.get("delivery_verdict")
    report["e2e_verdict"] = blob.get("e2e_verdict")
    report["scope"] = blob.get("scope")
    report["dependencies"] = list(blob.get("dependencies") or [])
    report["verdict"] = blob
    return report


def _verdict_cell(value):
    return "未知" if value is None else str(value)


def _verdict_ratio(entry):
    """覆盖比例：零分母显示未知（不虚构通过）。"""
    entry = entry or {}
    if not entry.get("declared"):
        return "未知"
    return "%s/%s" % (_verdict_cell(entry.get("filled")), entry.get("declared"))


def _verdict_reasons(blob):
    lines = []
    layers = blob.get("layers") or {}
    for name, layer in (("本期交付", layers.get("delivery") or {}),
                        ("完整 E2E", layers.get("e2e") or {})):
        for blocker in layer.get("blockers") or []:
            dependencies = "；依赖缺失：" + "、".join(blocker.get("dependencies") or []) \
                if blocker.get("dependencies") else ""
            lines.append("- 阻断原因（%s）：%s%s" % (name, blocker.get("check_id"), dependencies))
        for failure in layer.get("failures") or []:
            lines.append("- 失败（%s）：%s：%s" % (name, failure.get("check_id"), failure.get("reason")))
    for fault in blob.get("faults") or []:
        lines.append("- 执行故障（%s）：%s" % (fault.get("class"), fault.get("detail") or ""))
    for conflict in blob.get("conflicts") or []:
        identity = conflict.get("identity") or []
        lines.append("- 记录冲突：%s" % "、".join(str(part) for part in identity))
    return lines


def render_verdict_section(report):
    """双层判定首屏：两层结论/计数、阻断原因与覆盖字段。

    禁止单独展示一个绿色 PASS：本期交付与完整 E2E 两列始终同时输出；
    引擎输出或历史报告缺字段时显示未知，不虚构判定。
    """
    blob = report.get("verdict")
    if not blob:
        return ""
    layers = blob.get("layers") or {}
    delivery = layers.get("delivery") or {}
    e2e = layers.get("e2e") or {}

    def row(label, key):
        return "| %s | %s | %s |" % (label, _verdict_cell(delivery.get(key)),
                                     _verdict_cell(e2e.get(key)))

    lines = ["## 双层判定", "",
             "| 双层判定 | 本期交付 | 完整 E2E |", "|---|---|---|",
             # 结论以顶层 delivery_verdict/e2e_verdict 为权威，缺省回退分层值
             "| 结论 | %s | %s |" % (_verdict_cell(blob.get("delivery_verdict", delivery.get("verdict"))),
                                    _verdict_cell(blob.get("e2e_verdict", e2e.get("verdict")))),
             row("必需总数", "required_total"),
             row("通过", "passed"),
             row("失败", "failed"),
             row("阻断", "blocked"), ""]
    lines.extend(_verdict_reasons(blob))
    if blob.get("dependencies"):
        lines.append("- 依赖清单：" + "、".join(blob["dependencies"]))
    lines.append("- 判定范围：%s" % _verdict_cell(blob.get("scope")))
    lines.append("- 必需缺失：%s；可选未执行：%s" % (
        _verdict_cell(blob.get("missing_required")), _verdict_cell(blob.get("optional_not_run"))))
    counts = blob.get("counts") or {}
    categories = counts.get("categories") or {}

    def category_passed(name):
        entry = categories.get(name) or {}
        return "%s/%s" % (_verdict_cell(entry.get("passed")), _verdict_cell(entry.get("total")))

    lines.append("- 功能通过：%s；评估证据通过：%s；质量断言通过：%s" % (
        category_passed("功能"), category_passed("评估证据"), category_passed("质量断言")))
    lines.append("- 用例 %s；运行 %s；任务 %s；槽位 %s" % (
        _verdict_cell(counts.get("cases")), _verdict_cell(counts.get("runs")),
        _verdict_cell(counts.get("tasks")), _verdict_cell(counts.get("slots"))))
    coverage = blob.get("coverage") or {}
    lines.append("- 应评指标覆盖：%s；正式资格覆盖：%s" % (
        _verdict_ratio(coverage.get("metric_coverage")),
        _verdict_ratio(coverage.get("formal_eligibility_coverage"))))
    lines.append("- 正式宏平均：%s；诊断宏平均：%s" % (
        _verdict_cell(coverage.get("macro_value")), _verdict_cell(coverage.get("diagnostic_macro_value"))))
    return "\n".join(lines) + "\n"


def render_isolation_section(report):
    """环境恢复与遗留资源节（T29）：消费运行目录 isolation-leftover.json。

    aggregate 把运行目录的遗留登记（与 verdict.json 同级暂存读取）经
    isolation_leftover 键挂到报告顶层；键缺失（子套件报告）不渲染本节，
    键存在且为 None（本轮无登记文件）渲染显式空态，不渲染空链接。
    恢复失败无运行目录内结构化标记（restore 只落 stderr 与 harness_tmp
    状态文件），"恢复被跳过"的语义由本节文案覆盖：结论非 isolated 即
    恢复被跳过、遗留资源在册，明细看登记文件与套件日志。文件链接为
    运行目录内同级相对链接（发布报告与登记文件同目录，--link-base 即
    运行目录，无需重定位）。
    """
    if "isolation_leftover" not in report:
        return ""
    lines = ["## 环境恢复与遗留资源", ""]
    blob = report.get("isolation_leftover")
    if not isinstance(blob, dict):
        lines.append("本轮无遗留资源记录。")
        return "\n".join(lines) + "\n"
    conclusion = _verdict_cell(blob.get("conclusion"))
    if blob.get("matched"):
        lines.append("- 复核结论：%s（资源身份一致，无遗留资源）" % conclusion)
    else:
        lines.append("- 复核结论：%s（资源身份与预检清单不一致，恢复被跳过，遗留资源在册）" % conclusion)
    if blob.get("reason"):
        lines.append("- 复核说明：%s" % blob["reason"])
    for drift in blob.get("drift") or []:
        lines.append("- 资源漂移：%s：%s -> %s" % (
            _verdict_cell(drift.get("field")),
            json.dumps(drift.get("before"), ensure_ascii=False, default=str),
            json.dumps(drift.get("after"), ensure_ascii=False, default=str)))
    for error in blob.get("errors") or []:
        detail = error.get("error") if isinstance(error, dict) else error
        lines.append("- 解析异常：%s" % _verdict_cell(detail))
    lines.append("- 明细文件：[isolation-leftover.json](isolation-leftover.json)")
    return "\n".join(lines) + "\n"


def verdict_terminal_line(report):
    """终端汇总行：双层判定结论与阻断原因；无判定数据时返回 None。"""
    blob = report.get("verdict")
    if not blob:
        return None
    reasons = _verdict_reasons(blob)
    line = "双层判定：本期交付 %s；完整 E2E %s" % (
        _verdict_cell(blob.get("delivery_verdict")), _verdict_cell(blob.get("e2e_verdict")))
    if reasons:
        line += "；" + "；".join(reason.lstrip("- ") for reason in reasons)
    return line


def write_report(directory, report, link_base=None):
    """写入 report.json/result.md/report.md。

    link_base：报告内相对链接（comparison_path 等）的解析基准。aggregate 经
    staging 暂存目录再 mv 到终位时传入终位目录，保证链接在最终位置可解析
    （缺省 None = 以写入目录为基准，行为与既有调用方一致）。
    """
    directory = Path(directory)
    base = Path(link_base) if link_base else directory
    directory.mkdir(parents=True, exist_ok=True)
    for case in report["cases"]:
        if case.get("comparison_path") and Path(case["comparison_path"]).is_absolute():
            case["comparison_path"] = os.path.relpath(case["comparison_path"], base)
    (directory / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    markdown = f'E2E：{report["suite"]}；运行：{report["run_id"]}；退出码：{report.get("exit_code", "执行中")}\n\n'
    verdict_markdown = render_verdict_section(report)
    if verdict_markdown:
        markdown += verdict_markdown + "\n"
    isolation_markdown = render_isolation_section(report)
    if isolation_markdown:
        markdown += isolation_markdown + "\n"
    markdown += render_sections(report["cases"])
    if report["suite"] == "otel-smoke":
        markdown += "\n说明：Provider 500 用例的 PASS 表示预期错误已正确记录。\n"
    for case in report["cases"]:
        if "disconnect_probe" in case:
            target = case["disconnect_probe"]
            identity = (" / ".join(target[k] for k in ("target_service", "session_id", "run_id"))
                        if target else "归属待核，不排除任何会话")
            markdown += f"\n断连探针（仅验收 Span 收尾，问答分保留）：{identity}\n"
    (directory / "result.md").write_text(markdown)
    (directory / "report.md").write_text(markdown)


def main():
    directory, action, *args = sys.argv[1:]
    # aggregate 支持可选链接基准与套件名透传：经 staging 暂存发布时相对链接
    # 按终位目录重定位（mv 后可解析）；suite 透传真实入口名（D156）。
    # verdict 输入：run.sh 先把判定 blob 写 staging/verdict.json 再调
    # aggregate（两者随后一并原子 mv 发布），聚合入口消费该 blob 并经
    # apply_verdict 挂到报告顶层（T17）；verdict.json 缺失时保持既有行为。
    link_base = None
    suite = None
    if action == "aggregate":
        rest = list(args)
        while len(rest) >= 2 and rest[0] in ("--link-base", "--suite"):
            if rest[0] == "--link-base":
                link_base = rest[1]
            else:
                suite = rest[1]
            rest = rest[2:]
        args = rest
    path = Path(directory) / "report.json"
    if action == "validate-binding":
        # 父子报告绑定校验（T12）：result_report.py <expected_dir>
        # validate-binding <suite> <child_exit_code>；run_id 与报告根经环境
        # 变量下发，失败原因写 stderr 并以非零退出。
        run_id = os.environ.get("N_AGENT_E2E_RUN_ID")
        report_root = os.environ.get("N_AGENT_E2E_REPORT_DIR")
        if not run_id or not report_root:
            sys.stderr.write("validate-binding: 缺少 N_AGENT_E2E_RUN_ID 或 "
                             "N_AGENT_E2E_REPORT_DIR\n")
            return 2
        if len(args) < 2:
            sys.stderr.write("validate-binding: 用法 <expected_dir> <suite> <exit_code>\n")
            return 2
        suite, exit_code = args[0], args[1]
        bindings = Path(report_root) / "bindings.jsonl"
        reason = validate_child_binding(
            directory, suite, run_id=run_id, expected_exit=int(exit_code),
            report_root=report_root, bindings_path=bindings)
        if reason is not None:
            sys.stderr.write("绑定校验失败: %s\n" % reason)
            return 1
        return 0
    if action in ("init", "init-comparison"):
        report = new_report(args[0], comparison_only=action == "init-comparison")
    elif action == "init-evaluation":
        report = new_evaluation_report(args[0])
    elif action in ("missing", "suite-failure"):
        report = {"run_id": args[0], "suite": "missing-report", "exit_code": int(args[3]),
                  "cases": [{"category": args[1], "id": args[2], "name": args[2],
                             "result": "FAIL", "trace_id": None, "trace_url": None,
                             "reason": ("子测试未生成结果报告，详见运行日志" if action == "missing" else
                                        "套件执行或清理失败，详见运行日志；退出码 " + args[3])}]}
    elif action == "aggregate":
        report = aggregate_report(args[0], args[2:], int(args[1]), suite=suite or "all")
        verdict_path = Path(directory) / "verdict.json"
        if verdict_path.is_file():
            apply_verdict(report, json.loads(verdict_path.read_text(encoding="utf-8")))
        # T29 遗留资源：调用方把运行目录 isolation-leftover.json 与 verdict.json
        # 同级暂存进本目录；缺失 = 本轮无登记（渲染显式空态）。不可解析时
        # fail-closed 记为遗留资源在册并保留解析异常，不静默当无遗留。
        leftover_path = Path(directory) / "isolation-leftover.json"
        if leftover_path.is_file():
            try:
                report["isolation_leftover"] = json.loads(
                    leftover_path.read_text(encoding="utf-8"))
            except ValueError as exc:
                report["isolation_leftover"] = {
                    "matched": False, "conclusion": "reverify_required", "drift": [],
                    "errors": [{"error": "isolation-leftover.json 不可解析: %s" % exc}],
                    "reason": "遗留资源登记不可解析，按遗留资源在册处理"}
    elif action == "init-checks":
        report = new_checks_report(args[0], args[1:])
    else:
        report = json.loads(path.read_text())
        if action == "check":
            case = next(c for c in report["cases"] if c["id"] == args[0])
            case.update(result=args[1], reason="管理接口与文件/配置检查不产生对话 Trace")
        elif action == "disabled":
            for case in report["cases"]:
                case["reason"] = "OTel 未启用"
        elif action == "finish":
            finish(report, args[0], int(args[1]))
        elif action == "comparison":
            data = json.loads((Path(directory) / args[0]).read_text())
            if data["result"] not in ("PASS", "FAIL", "SKIP"):
                raise ValueError("comparison has no final result")
            case = next(c for c in report["cases"] if c["id"] == "langfuse-comparison")
            case.update(result=data["result"], reason=data.get("reason", ""),
                        comparison_path=str(Path(args[0]).with_suffix(".md")),
                        trace_ids=[c["trace_id"] for c in data["calls"] if c.get("trace_url")],
                        evidence=data)
        elif action in ("comparison-error", "comparison-skip"):
            module_spec = importlib.util.spec_from_file_location("otel_langfuse_comparison", Path(__file__).with_name("otel_langfuse_comparison.py"))
            module = importlib.util.module_from_spec(module_spec)
            module_spec.loader.exec_module(module)
            artifact = Path(directory) / "comparison" / "comparison.json"
            data = json.loads(artifact.read_text()) if artifact.exists() else {"checks": [], "calls": []}
            result = "FAIL" if action == "comparison-error" else "SKIP"
            data.update(result=result, reason=args[0])
            module.write_comparison(artifact.parent, data)
            case = next(c for c in report["cases"] if c["id"] == "langfuse-comparison")
            case.update(result=result, reason=args[0], comparison_path="comparison/comparison.md",
                        trace_ids=[c["trace_id"] for c in data["calls"] if c.get("trace_url")], evidence=data)
        elif action == "skip":
            case = next(c for c in report["cases"] if c["id"] == args[0])
            case.update(result="SKIP", reason=args[1])
        else:
            case = next(c for c in report["cases"] if c["id"] == args[0])
            if action == "begin":
                case.update(result="RUNNING", reason="")
                if len(args) > 1:
                    # 套件在 begin 时已知会话 id（多会话用例传多个实参），
                    # 供 Langfuse 列直达 Sessions（用户裁定 2026-12-20）。
                    case["session_id"] = list(args[1:])
            elif action == "trace":
                trace = json.loads(Path(args[1]).read_text())
                case["trace_id"] = trace["traceId"]
                if trace.get("session_id") and not case.get("session_id"):
                    case["session_id"] = [trace["session_id"]]
                if report["suite"] == "otel-smoke" and case["id"] == "cancel":
                    case["disconnect_probe"] = disconnect_probe_target(trace, report["run_id"])
            elif action == "pass":
                case.update(result="PASS", reason="")
            else:
                raise ValueError(f"unknown action: {action}")
    write_report(directory, report, link_base)
    if action in ("finish", "aggregate"):
        print(render_summary(report["cases"]))
        verdict_line = verdict_terminal_line(report)
        if verdict_line:
            print(verdict_line)
        print(f"RESULT_FILE {Path(directory) / 'result.md'}")
        print(f"REPORT_DIR {directory}")


if __name__ == "__main__":
    sys.exit(main())
