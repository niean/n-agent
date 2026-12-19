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
    return {"run_id": run_id, "suite": "otel-langfuse-comparison" if comparison_only else "otel-smoke", "cases": [
        {"category": "OTel", "id": key, "name": name, "result": "SKIP", "trace_id": None,
         "trace_url": None, "reason": "未执行"}
        for key, name in cases
    ]}


def new_checks_report(run_id, keys):
    names = {"artifacts": "Artifact 管理检查"}
    return {"run_id": run_id, "suite": "management-checks", "cases": [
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
    return {"run_id": run_id, "suite": "evaluation-e2e", "cases": [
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


def aggregate_report(run_id, directories, exit_code):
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
    return {"run_id": run_id, "suite": "all", "exit_code": exit_code,
            "sources": sources, "cases": order_by_category(cases)}


def write_report(directory, report):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    for case in report["cases"]:
        if case.get("comparison_path") and Path(case["comparison_path"]).is_absolute():
            case["comparison_path"] = os.path.relpath(case["comparison_path"], directory)
    (directory / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    markdown = (f'E2E：{report["suite"]}；运行：{report["run_id"]}；退出码：{report.get("exit_code", "执行中")}\n\n' +
                render_sections(report["cases"]))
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
    path = Path(directory) / "report.json"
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
        report = aggregate_report(args[0], args[2:], int(args[1]))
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
    write_report(directory, report)
    if action in ("finish", "aggregate"):
        print(render_summary(report["cases"]))
        print(f"RESULT_FILE {Path(directory) / 'result.md'}")
        print(f"REPORT_DIR {directory}")


if __name__ == "__main__":
    main()
