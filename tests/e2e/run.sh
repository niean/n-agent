#!/usr/bin/env bash
# This script needs bash (arrays, ${BASH_SOURCE}); it is also invoked as
# `sh tests/e2e/run.sh`, so re-exec under bash before any bash-only syntax
# is parsed (same guard pattern as docker/restart.sh).
if [ -z "${BASH_VERSION:-}" ]; then
  exec bash "$0" "$@"
fi

# Environment note (observability smoke, plan item 23): COMPOSE_FILE /
# COMPOSE_PROFILES / N_AGENT_COMPOSE_STOP_TIMEOUT are inherited untouched,
# because the restart below re-evaluates them. Observability acceptance
# runs with COMPOSE_PROFILES=observability (and, for the Profile branch,
# COMPOSE_FILE merging docker/docker-compose.observability.yml) plus the
# N_AGENT_OTEL_* / N_AGENT_PROFILING_* values in docker/.env.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
SUITE="${1:-all}"

if ! command -v node >/dev/null 2>&1; then
  echo "E2E requires host Node.js to validate CLI JSON output" >&2
  exit 2
fi

case "$SUITE" in
  all) CASE_SCRIPTS=("$SCRIPT_DIR/conversations.sh" "$SCRIPT_DIR/artifacts.sh" "$SCRIPT_DIR/otel_e2e.sh") ;;
  all-with-evaluation) CASE_SCRIPTS=("$SCRIPT_DIR/conversations.sh" "$SCRIPT_DIR/artifacts.sh" "$SCRIPT_DIR/otel_e2e.sh" "$SCRIPT_DIR/evaluation_e2e.sh" "$SCRIPT_DIR/evaluation_reconciliation.sh") ;;
  artifacts) CASE_SCRIPTS=("$SCRIPT_DIR/artifacts.sh") ;;
  conversations) CASE_SCRIPTS=("$SCRIPT_DIR/conversations.sh") ;;
  otel-e2e) CASE_SCRIPTS=("$SCRIPT_DIR/otel_e2e.sh") ;;
  evaluation-e2e) CASE_SCRIPTS=("$SCRIPT_DIR/evaluation_e2e.sh") ;;
  evaluation-reconciliation) CASE_SCRIPTS=("$SCRIPT_DIR/evaluation_reconciliation.sh") ;;
  *)
    echo "usage: tests/e2e/run.sh [all|all-with-evaluation|conversations|artifacts|otel-e2e|evaluation-e2e|evaluation-reconciliation]" >&2
    exit 2
    ;;
esac

# Isolate autonomous skill evolution for this suite and every child/restart.
source "$(dirname "${BASH_SOURCE[0]}")/environment.sh"
# 写前阻断门接线（2026-12-24 整改轮 Important-1）：本入口编排全部子套件，
# 声明子套件写操作种类的并集（SHARED_CONFIG_WRITE_KINDS 既有词汇）——
# restart.sh/compose 重建=compose_override；fake provider 安装/激活与恢复
# （otel_e2e/evaluation_e2e）=provider_activation；评估 C 类配置 PATCH 与
# 恢复（evaluation_e2e/evaluation_reconciliation）=evaluation_config_restore。
# 按入口实际参与的子套件声明（显式调用方旋钮优先，:= 只补缺省）；声明写
# 种类而端点未核对/为空时 guard 写入前阻断（isolation_failure 非零退出）。
case "$SUITE" in
  all-with-evaluation|evaluation-e2e|evaluation-reconciliation)
    : "${N_AGENT_E2E_WRITE_KINDS:=compose_override,provider_activation,evaluation_config_restore}" ;;
  *)
    : "${N_AGENT_E2E_WRITE_KINDS:=compose_override,provider_activation}" ;;
esac
export N_AGENT_E2E_WRITE_KINDS
# 只读隔离预检：先生成 run_id 并独占创建脱敏报告目录，再运行 guard 并把
# 资源清单 JSON 落 REPORT_DIR；早于 e2e_environment、trap、重建与首个业务
# 写请求。失败以 2(isolation_failure)/3(dependency_missing) 结束，不进入
# 环境初始化与重建（允许本地独占写脱敏失败报告）。
e2e_isolation_preflight
RUN_ID="$N_AGENT_E2E_RUN_ID"
REPORT_DIR="$N_AGENT_E2E_REPORT_DIR"
# 先落 incomplete 标记：本轮未显式完成前最终报告不发布，异常中断时保留现场
# （T4：统一判定与原子发布成功后才移除该标记）。
printf 'incomplete run_id=%s\n' "$RUN_ID" > "$REPORT_DIR/incomplete"
# 单次运行收敛为单一目录（命名形如 20261218-235617-d4aceb：UTC+8 时间戳
# 精确到秒 + 6 位随机后缀）；套件日志与子报告全部嵌套其下，子套件经
# N_AGENT_E2E_REPORT_DIR 获知运行目录。
e2e_environment default "$0" "$@"
# 重启封口：只有预检证明专用目标才会执行到这里；重启后复核资源身份一致
# 才放行业务写入，漂移即停写（复核结果保留在报告目录供遗留登记）。
(cd "$REPO_ROOT/docker" && ./restart.sh)
if ! e2e_isolation_verify "$N_AGENT_E2E_ISOLATION_MANIFEST" \
    "$REPORT_DIR/isolation-reverify.json"; then
  echo "E2E isolation: 重启后资源身份与预检清单不一致，停止业务写入" >&2
  exit 2
fi
# 通知 conversations.sh 跳过重复重建（inspect 使用重建后的最新 Mounts）
export N_AGENT_E2E_REBUILT=1

# ---- T12 入口清单冻结（AC16）：四入口 + 三个直跑单套件入口分别冻结清单
# （JSON，含 check_id→AC 映射）。all 含对话/制品/OTel（默认不测评估）；
# all-with-evaluation/evaluation-e2e 含原三项（三元对账/实验/未采样迟到
# 边界）；仅 all-with-evaluation 与 evaluation-reconciliation 含线上会话
# 对账。单套件入口（conversations/artifacts/otel-e2e，历史正式入口，usage
# 行保留）走同一冻结契约，清单为套件级必需项。判定阶段校验执行套件与
# 必需检查项与冻结清单一致，缺失即记执行故障（清单缺失应有检查不能通过）。
ENTRY_ITEMS_FILE="$REPORT_DIR/entry-items.json"
case "$SUITE" in
  conversations)
    cat > "$ENTRY_ITEMS_FILE" <<'JSON'
[
 {"check_id": "conversations", "required": true, "category": "对话", "ac_ref": "AC14"}
]
JSON
    ENTRY_RECONCILIATION=0
    ;;
  artifacts)
    cat > "$ENTRY_ITEMS_FILE" <<'JSON'
[
 {"check_id": "artifacts", "required": true, "category": "制品", "ac_ref": "AC06"}
]
JSON
    ENTRY_RECONCILIATION=0
    ;;
  otel-e2e)
    cat > "$ENTRY_ITEMS_FILE" <<'JSON'
[
 {"check_id": "otel_e2e", "required": true, "category": "OTel", "ac_ref": "AC01"}
]
JSON
    ENTRY_RECONCILIATION=0
    ;;
  all)
    cat > "$ENTRY_ITEMS_FILE" <<'JSON'
[
 {"check_id": "conversations", "required": true, "category": "对话", "ac_ref": "AC14"},
 {"check_id": "artifacts", "required": true, "category": "制品", "ac_ref": "AC06"},
 {"check_id": "otel_e2e", "required": true, "category": "OTel", "ac_ref": "AC01"}
]
JSON
    ENTRY_RECONCILIATION=0
    ;;
  all-with-evaluation)
    cat > "$ENTRY_ITEMS_FILE" <<'JSON'
[
 {"check_id": "conversations", "required": true, "category": "对话", "ac_ref": "AC14"},
 {"check_id": "artifacts", "required": true, "category": "制品", "ac_ref": "AC06"},
 {"check_id": "otel_e2e", "required": true, "category": "OTel", "ac_ref": "AC01"},
 {"check_id": "evaluation_e2e", "required": true, "category": "评估", "ac_ref": "AC16"},
 {"check_id": "evaluation-e2e/recon-ledger-results", "required": true, "category": "评估证据", "ac_ref": "AC11"},
 {"check_id": "evaluation-e2e/experiment-replay", "required": true, "category": "评估证据", "ac_ref": "AC09"},
 {"check_id": "evaluation-e2e/unlinked-real-run-projection", "required": true, "category": "评估证据", "ac_ref": "AC08"},
 {"check_id": "evaluation_reconciliation", "required": true, "category": "评估对账", "ac_ref": "AC14"},
 {"check_id": "evaluation_reconciliation/online-session-reconciliation", "required": true, "category": "评估对账", "ac_ref": "AC14"}
]
JSON
    ENTRY_RECONCILIATION=1
    ;;
  evaluation-e2e)
    cat > "$ENTRY_ITEMS_FILE" <<'JSON'
[
 {"check_id": "evaluation_e2e", "required": true, "category": "评估", "ac_ref": "AC16"},
 {"check_id": "evaluation-e2e/recon-ledger-results", "required": true, "category": "评估证据", "ac_ref": "AC11"},
 {"check_id": "evaluation-e2e/experiment-replay", "required": true, "category": "评估证据", "ac_ref": "AC09"},
 {"check_id": "evaluation-e2e/unlinked-real-run-projection", "required": true, "category": "评估证据", "ac_ref": "AC08"}
]
JSON
    ENTRY_RECONCILIATION=0
    ;;
  evaluation-reconciliation)
    cat > "$ENTRY_ITEMS_FILE" <<'JSON'
[
 {"check_id": "evaluation_reconciliation", "required": true, "category": "评估对账", "ac_ref": "AC14"},
 {"check_id": "evaluation_reconciliation/online-session-reconciliation", "required": true, "category": "评估对账", "ac_ref": "AC14"}
]
JSON
    ENTRY_RECONCILIATION=1
    ;;
esac
ENTRY_RECONCILIATION="$ENTRY_RECONCILIATION" python3 - "$SCRIPT_DIR" "$REPORT_DIR" "$SUITE" \
  "$ENTRY_ITEMS_FILE" <<'PY' || exit 2
import json, os, sys

sys.path.insert(0, sys.argv[1])
import e2e_verdicts as verdicts

report_dir, entry, items_file = sys.argv[2], sys.argv[3], sys.argv[4]
items = json.load(open(items_file, encoding="utf-8"))
doc = verdicts.freeze_checklist(
    os.environ["N_AGENT_E2E_RUN_ID"], entry, items,
    extra={"entry": entry,
           "online_reconciliation": os.environ["ENTRY_RECONCILIATION"] == "1"})
with open(os.path.join(report_dir, "entry-checklist.json"), "w", encoding="utf-8") as fh:
    json.dump(doc, fh, ensure_ascii=False, indent=2, sort_keys=True)
PY

# ---- T4 调度器：预算/截止冻结、子报告预登记、收集后统一判定 ----
# 父进程契约（spec 第 2 节）：初始化时冻结总预算与绝对单调截止；派发前把
# 剩余时间经环境变量传给子套件，子套件不得重置（每次派发前以冻结值重导出）。
# 创建与消费水位查证在 T8（评估请求端）/T9（对话请求端）的实际写路径接入：
# 创建请求超时且提交结果未知时按本轮请求标识只读查证，未能唯一绑定则失败
# 禁止盲目重提；预期不产行的检查等消费水位越过本轮事件后再核对无行，不能
# 证明处理进度时检查不通过。调度层此处仅提供预算/截止/剩余时间契约环境。
E2E_TOTAL_BUDGET_SECONDS="${N_AGENT_E2E_BUDGET_SECONDS:-14400}"
case "$E2E_TOTAL_BUDGET_SECONDS" in
  ''|0|*[!0-9]*)
    echo "E2E budget must be a positive integer: $E2E_TOTAL_BUDGET_SECONDS" >&2
    exit 2
    ;;
esac
# 绝对单调截止取 CLOCK_MONOTONIC（引导期起算、跨进程单调）：部分解释器的
# time.monotonic() 为进程相对实现，跨进程不可用作共享截止。
E2E_DEADLINE_MONOTONIC="$(python3 -c "import time; print('%.6f' % (time.clock_gettime(time.CLOCK_MONOTONIC) + $E2E_TOTAL_BUDGET_SECONDS))")"
export N_AGENT_E2E_BUDGET_TOTAL_SECONDS="$E2E_TOTAL_BUDGET_SECONDS"
export N_AGENT_E2E_DEADLINE_MONOTONIC="$E2E_DEADLINE_MONOTONIC"

REPORT_DIRS=()
REGISTERED_DIRS=()
CHILDREN_JSONL="$REPORT_DIR/children.jsonl"
FAULTS_JSONL="$REPORT_DIR/execution-faults.jsonl"
: > "$CHILDREN_JSONL"
: > "$FAULTS_JSONL"

# 剩余时间（单调时钟）：供子套件请求端限定等待与重试预算（T8/T9 消费）
e2e_remaining_seconds() {
  python3 -c "import time; print('%.6f' % max(0.0, $E2E_DEADLINE_MONOTONIC - time.clock_gettime(time.CLOCK_MONOTONIC)))"
}

# 脱敏先于 tee 持久化（Error Handling）：凭证格式敏感内容（Authorization
# 头、api_key/token/password/secret/credential 键值对）统一替换为
# [REDACTED] 后才落盘；管道段失败仍按执行故障单独检查。
e2e_sanitize_log() {
  # 注意不得用 `python3 - <<PY`：`-` 从 stdin 读程序源，会把管道输入
  # 顶掉（程序源即 heredoc，stdin 读到的是空），子套件输出全部丢失并因
  # 断管退出非零。用 -c 内联程序，stdin 保持为管道输入。
  python3 -c 'import sys
sys.path.insert(0, sys.argv[1])
from result_report import redact_secrets
# stdin 按字节读入并容错解码：子套件日志可能混入非 UTF-8 字节，strict 解码
# 会丢掉整段日志，replace 保证脱敏管道不因编码异常中断
sys.stdout.write(redact_secrets(sys.stdin.buffer.read().decode("utf-8", "replace")))
sys.stdout.flush()' "$SCRIPT_DIR"
}

e2e_record_fault() { # <class> <suite> <detail>
  python3 - "$1" "$2" "$3" <<'PY' >> "$FAULTS_JSONL"
import json, sys
print(json.dumps({"class": sys.argv[1], "suite": sys.argv[2] or None,
                  "detail": sys.argv[3]}, ensure_ascii=False))
PY
}

e2e_index_child() { # <suite> <exit> <dir|''> <kind> <valid 0|1>
  python3 - "$1" "$2" "$3" "$4" "$5" <<'PY' >> "$CHILDREN_JSONL"
import json, sys
print(json.dumps({"suite": sys.argv[1], "exit": int(sys.argv[2]),
                  "dir": sys.argv[3] or None, "kind": sys.argv[4],
                  "valid": sys.argv[5] == "1"}))
PY
}

# 子报告绑定校验（d）：经 result_report.py validate-binding 收敛——必须来自
# 本轮预登记目录（含路径越界防护），校验父子 run_id、套件名、清单摘要与
# 退出码，绑定登记簿拒绝重复绑定；禁止从子套件日志接受任意 REPORT_DIR。
# 失败原因写 stderr，非零退出。
e2e_validate_child_report() { # <suite> <expected_dir> <child_exit>
  python3 "$SCRIPT_DIR/result_report.py" "$2" validate-binding "$1" "$3"
}

# 收集完成后的统一判定输入：合并各子套件冻结清单与结果（suite 前缀重命名，
# 与 e2e_verdicts.recompute_parent 同构）；对已绑定子套件按重算 verdict 校验
# 退出码一致性（PASS=0、BLOCKED=3、其余=2），不符记执行故障；未绑定子套件
# 注入合成失败项，父层不得凭空通过。父清单按 v3 冻结（freeze_checklist，
# 含摘要），携带 layer 字段的子清单项会被拒绝（v3 fail-closed）。
e2e_build_parent_judgment_inputs() {
  python3 - "$SCRIPT_DIR" "$REPORT_DIR" "$SUITE" <<'PY'
import json, os, sys

script_dir, report_dir, parent_suite = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, script_dir)
import e2e_verdicts as verdicts

try:
    run_id = os.environ["N_AGENT_E2E_RUN_ID"]
    children_path = os.path.join(report_dir, "children.jsonl")
    faults_path = os.path.join(report_dir, "execution-faults.jsonl")
    faults = []
    if os.path.exists(faults_path):
        with open(faults_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    faults.append(json.loads(line))
                except ValueError:
                    faults.append({"class": "unknown", "detail": line})

    items, records = [], []
    with open(children_path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            child = json.loads(line)
            suite = child["suite"]
            bound = child.get("dir")
            if child.get("valid") and bound:
                with open(os.path.join(bound, "checklist.json"), encoding="utf-8") as fh:
                    checklist = json.load(fh)
                with open(os.path.join(bound, "results.json"), encoding="utf-8") as fh:
                    raw = json.load(fh)
                child_records = raw.get("records") if isinstance(raw, dict) else raw
                # 退出码与重算 verdict 一致性（spec 第 8 节）：报告通过必须零
                # 退出，未通过必须非零，退出码 3 为 BLOCKED 契约码；伪造
                # BLOCKED（结果全部通过却退出 3）在此暴露为执行故障。真实
                # 失败允许任意非零退出码，不误记执行故障。（T12 起 artifacts
                # 子套件按同一契约产出清单与结果，无豁免分支。）
                blob = verdicts.evaluate(checklist, child_records)
                verdict = blob["verdict"]
                exit_code = int(child.get("exit") or 0)
                detail = None
                if verdict == "PASS" and exit_code != 0:
                    detail = ("退出码 %s 与重算 verdict PASS 不符（期望退出码 0）"
                              % exit_code)
                elif verdict != "PASS" and exit_code == 0:
                    detail = ("退出码 0 与重算 verdict %s 不符（未通过必须非零退出）"
                              % verdict)
                elif exit_code == 3 and verdict != "BLOCKED":
                    detail = ("退出码 3（BLOCKED 契约码）与重算 verdict %s 不符"
                              % verdict)
                if detail:
                    faults.append({"class": "execution", "suite": suite, "detail": detail})
                for item in checklist.get("items") or []:
                    renamed = dict(item)
                    renamed["check_id"] = "%s/%s" % (suite, item.get("check_id"))
                    items.append(renamed)
                for record in child_records or []:
                    renamed = dict(record)
                    renamed["parent_run_id"] = run_id
                    renamed["check_id"] = "%s/%s" % (suite, record.get("check_id"))
                    records.append(renamed)
            else:
                missing_id = "%s/missing-checklist" % suite
                items.append({"check_id": missing_id, "required": True,
                              "category": "其他"})
                records.append({"parent_run_id": run_id, "run_id": run_id,
                                "check_id": missing_id, "attempt": 1, "status": "FAIL",
                                "reason": "子清单缺失: %s" % suite, "target": {}})

    # 父清单按 v3 冻结（schema_version=3 + 摘要）：套件名取真实入口
    # （PARENT_SUITE 仅命名用途）；空清单、重复 check_id 或携带 layer 字段
    # 的子清单项会被 freeze_checklist 拒绝，构建失败由调用方按 2 收口。
    doc = verdicts.freeze_checklist(run_id, parent_suite, items)
    with open(os.path.join(report_dir, "parent-checklist.json"), "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False)
    with open(os.path.join(report_dir, "parent-records.json"), "w", encoding="utf-8") as fh:
        json.dump(records, fh, ensure_ascii=False)
    with open(os.path.join(report_dir, "parent-faults.json"), "w", encoding="utf-8") as fh:
        json.dump(faults, fh, ensure_ascii=False)
except SystemExit:
    raise
except Exception as exc:
    print("父层判定输入构建失败: %s: %s" % (type(exc).__name__, exc))
    raise SystemExit(1)
PY
}

# 仅父调度器在首个套件前清理一次，避免后续套件删除本轮数据。
# 详细日志由清理脚本保存，避免在终端输出保留会话的标题。
if ! bash "$SCRIPT_DIR/cleanup_test_data.sh" >/dev/null; then
  detail="E2E 启动前清理失败：cleanup_test_data.sh，详见 locals/harness_tmp/cleanup-*.log"
  echo "$detail" >&2
  e2e_record_fault "execution" "" "$detail"
  exit 2
fi

for case_script in "${CASE_SCRIPTS[@]}"; do
  suite_name="$(basename "$case_script")"
  suite_stem="$(basename "$case_script" .sh)"
  expected_dir="$REPORT_DIR/$suite_stem-report"
  # 预登记子目录并防重复绑定（同一目录不得绑定多个套件）：静态套件列表下
  # 当前不可达（各套件登记目录名唯一），防未来编辑误绑（debt-tracker D140）
  registered=1
  case " ${REGISTERED_DIRS[*]:-} " in
    *" $expected_dir "*)
      registered=0
      e2e_record_fault "execution" "$suite_stem" "子报告目录重复绑定: $expected_dir"
      ;;
  esac
  if [ "$registered" -eq 1 ]; then
    REGISTERED_DIRS+=("$expected_dir")
    mkdir -p "$expected_dir"
    export N_AGENT_E2E_EXPECTED_REPORT_DIR="$expected_dir"
  else
    unset N_AGENT_E2E_EXPECTED_REPORT_DIR || true
    expected_dir=""
  fi
  # 派发前以父进程冻结值重导出契约并传递剩余时间；子套件不得重置
  export N_AGENT_E2E_BUDGET_TOTAL_SECONDS="$E2E_TOTAL_BUDGET_SECONDS"
  export N_AGENT_E2E_DEADLINE_MONOTONIC="$E2E_DEADLINE_MONOTONIC"
  N_AGENT_E2E_REMAINING_SECONDS="$(e2e_remaining_seconds)"
  export N_AGENT_E2E_REMAINING_SECONDS

  log_path="$REPORT_DIR/$suite_stem.log"
  # set -e 安全的条件管道：条件上下文中立即保存各段 PIPESTATUS，分别检查
  # 子进程、脱敏与 tee（任一段失败不中断调度，改记执行故障）。
  if "$case_script" 2>&1 | e2e_sanitize_log | tee "$log_path"; then
    pipe_status=("${PIPESTATUS[@]}")
  else
    pipe_status=("${PIPESTATUS[@]}")
  fi
  child_rc="${pipe_status[0]}"
  sanitize_rc="${pipe_status[1]}"
  tee_rc="${pipe_status[2]}"
  [ "$sanitize_rc" -eq 0 ] || e2e_record_fault "execution" "$suite_stem" "日志脱敏失败(退出码 $sanitize_rc)"
  [ "$tee_rc" -eq 0 ] || e2e_record_fault "execution" "$suite_stem" "日志写入失败(退出码 $tee_rc): $log_path"

  # T12 起全部子套件（含 artifacts）按同一契约产出 report/checklist/results
  # 并经绑定校验接入父层判定，无豁免分支。
  category=对话
  case "$suite_name" in
    artifacts.sh) category=制品 ;;
    otel_e2e.sh) category=OTel ;;
    evaluation_e2e.sh) category=评估 ;;
    evaluation_reconciliation.sh) category=评估对账 ;;
  esac
  valid=1
  if [ "$registered" -eq 1 ]; then
    bind_errors="$(e2e_validate_child_report "$suite_stem" "$expected_dir" "$child_rc" 2>&1)" || valid=0
  else
    bind_errors="子报告目录重复绑定，未预登记"
  fi
  if [ "$valid" -eq 0 ]; then
    e2e_record_fault "execution" "$suite_stem" "子报告绑定校验失败: ${bind_errors:-未知原因}"
    if [ "$child_rc" -ne 0 ]; then
      e2e_record_fault "execution" "$suite_stem" "子套件异常退出(退出码 $child_rc)，未产出可用子报告"
    fi
    # missing-report 兜底保留（该行不是测试用例），并归入执行故障。
    # 退出码证据保真：children.jsonl 索引登记实际退出码；missing 兜底
    # 报告单独携带改写值（有效报告退出码至少非零，避免汇总误判通过），
    # 不再改写 child_rc 污染索引。
    missing_rc="$child_rc"
    [ "$missing_rc" -ne 0 ] || missing_rc=1
    missing_dir="$REPORT_DIR/$suite_stem-missing"
    python3 "$SCRIPT_DIR/result_report.py" "$missing_dir" missing "$RUN_ID" "$category" "$suite_stem" "$missing_rc" \
      || e2e_record_fault "report" "$suite_stem" "missing 报告写入失败"
    REPORT_DIRS+=("$missing_dir")
    e2e_index_child "$suite_stem" "$child_rc" "" child 0
  else
    REPORT_DIRS+=("$expected_dir")
    e2e_index_child "$suite_stem" "$child_rc" "$expected_dir" child 1
  fi
done

# ---- T12 入口清单校验：执行套件与必需检查项必须与冻结入口清单一致；违规
# 记执行故障（fail-closed），随后父层判定按故障判 FAIL。
e2e_verify_entry_checklist() {
  python3 - "$SCRIPT_DIR" "$REPORT_DIR" <<'PY'
import json, os, sys

# 顶层 catch：任何解析/IO 异常转结构化消息退出 1，避免 traceback 直接
# 泄入故障流；所有校验错误统一进 errors 列表，最终一次性输出。
try:
    sys.path.insert(0, sys.argv[1])
    import e2e_verdicts as verdicts

    report_dir = sys.argv[2]
    errors = []
    doc = json.load(open(os.path.join(report_dir, "entry-checklist.json"), encoding="utf-8"))
    extra = {k: v for k, v in doc.items() if k not in ("digest", "run_id", "suite", "items")}
    try:
        refrozen = verdicts.freeze_checklist(
            doc.get("run_id"), doc.get("suite"), doc.get("items"), extra=extra or None)
    except ValueError as exc:
        print("入口清单校验失败: %s" % exc)
        raise SystemExit(1)
    if refrozen.get("digest") != doc.get("digest"):
        errors.append("入口清单摘要与内容不符")

    children = {}
    dupes = set()
    for line in open(os.path.join(report_dir, "children.jsonl"), encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        child = json.loads(line)
        suite = child.get("suite")
        if suite in children:
            dupes.add(suite)
        children[suite] = child

    def aliases(name):
        return (name, (name or "").replace("-", "_"))

    occupied = {}
    for suite, child in children.items():
        for alias in aliases(suite):
            if alias in occupied and occupied[alias] != suite:
                dupes.add(suite)
            occupied[alias] = suite
    # dupes 不在此处独立输出，统一并入 errors 一次性输出（避免重复打印）
    errors.extend("入口清单套件重复绑定: %s" % alias for alias in sorted(dupes))

    def child_by_suite(name):
        for alias in aliases(name):
            child = children.get(alias)
            if child is not None:
                return child
        return None

    for item in doc.get("items") or []:
        check_id = item.get("check_id") or ""
        if "/" not in check_id:
            child = child_by_suite(check_id)
            if child is None or not (child.get("valid") and child.get("dir")):
                errors.append("入口清单套件缺失: %s" % check_id)
            continue
        suite, check = check_id.split("/", 1)
        child = child_by_suite(suite)
        if child is None or not (child.get("valid") and child.get("dir")):
            errors.append("入口清单套件缺失: %s" % suite)
            continue
        checklist = json.load(open(os.path.join(child["dir"], "checklist.json"),
                                   encoding="utf-8"))
        ids = {i.get("check_id") for i in checklist.get("items") or []}
        if check not in ids:
            errors.append("入口清单必需检查缺失: %s（套件 %s 冻结清单无该检查项）"
                          % (check_id, child["suite"]))
    if errors:
        for err in errors:
            print(err)
        raise SystemExit(1)
except SystemExit:
    raise
except Exception as exc:
    print("入口清单校验异常: %s: %s" % (type(exc).__name__, exc))
    raise SystemExit(1)
PY
}
if ! entry_errors="$(e2e_verify_entry_checklist 2>&1)"; then
  while IFS= read -r entry_err; do
    [ -n "$entry_err" ] && e2e_record_fault "execution" "" "$entry_err"
  done <<< "$entry_errors"
fi

# v3 判定核验（fail-closed）：解析 verdict JSON——必须是 v3 对象、结论合法
# 且与判定退出码对应（PASS=0/BLOCKED=3/FAIL=2）；合法时输出对应退出码，
# 异常时输出原因并以非零退出（调用方记 report 类故障并保留 incomplete）。
e2e_validate_parent_verdict() { # <verdict_rc> <verdict_json_path>
  python3 - "$1" "$2" <<'PY'
import json, sys

# 非数字退出码输入转结构化错误（fail-closed，退出 1），不抛裸 traceback
try:
    rc = int(sys.argv[1])
except ValueError:
    raise SystemExit("判定退出码不是整数: %r" % (sys.argv[1],))
try:
    with open(sys.argv[2], encoding="utf-8") as fh:
        blob = json.load(fh)
except ValueError as exc:
    raise SystemExit("verdict.json 不可解析: %s" % exc)
if not isinstance(blob, dict):
    raise SystemExit("verdict.json 不是 JSON 对象")
if blob.get("schema_version") != 3:
    raise SystemExit("判定 schema 版本不符: %r" % (blob.get("schema_version"),))
verdict = blob.get("verdict")
expected = {"PASS": 0, "BLOCKED": 3, "FAIL": 2}.get(verdict)
if expected is None:
    raise SystemExit("非法结论: %r" % (verdict,))
if expected != rc:
    raise SystemExit("判定 %s 对应退出码 %d，与判定退出码 %d 不符"
                     % (verdict, expected, rc))
print(expected)
PY
}

# 收集完成：统一单层判定（e2e_verdicts CLI；退出码契约 0=PASS，3=BLOCKED
# 且无 FAIL，2=其他未通过或用法/输入错误，由单一 verdict 推导）。直跑单套
# 件入口与编排入口走同一契约：父层结论 = 子清单合并后的单一 verdict。
# Minor 3 套件名透传：父层判定输入与 PARENT_SUITE 消费者（如
# e2e_verdicts.recompute_parent）共用真实套件名，直跑单套件入口
# verdict.json suite 字段真实（不再硬编码 all）。
export PARENT_SUITE="$SUITE"
# 异常详情并入持久化故障记录（同 entry_errors 模式）：freeze_checklist 拒绝
# 原因等构建失败输出进入 execution-faults.jsonl/result.md；输出已自带
# "父层判定输入构建失败" 前缀，不再重复拼接，同时回显控制台保可观测。
if ! build_errors="$(e2e_build_parent_judgment_inputs 2>&1)"; then
  echo "${build_errors:-父层判定输入构建失败（无输出）}" >&2
  e2e_record_fault "execution" "" "${build_errors:-父层判定输入构建失败（无输出）}"
  exit 2
fi
set +e
verdict_blob="$(python3 "$SCRIPT_DIR/e2e_verdicts.py" evaluate \
  --checklist "$REPORT_DIR/parent-checklist.json" \
  --results "$REPORT_DIR/parent-records.json" \
  --faults "$REPORT_DIR/parent-faults.json")"
verdict_rc=$?
set -e
if [ -z "$verdict_blob" ]; then
  e2e_record_fault "execution" "" "判定未产出结果(退出码 $verdict_rc)，保留 incomplete 现场"
  exit 2
fi

# 最终发布：显式完成后才原子 mv 到运行目录并移除 incomplete 标记；发布失败
# 保留 incomplete、首错与清理异常，退出码改判非零（报告故障不得判通过）。
staging_dir="$REPORT_DIR/.finalizing"
rm -rf "$staging_dir"
mkdir -p "$staging_dir"
printf '%s\n' "$verdict_blob" > "$staging_dir/verdict.json"
# v3 判定核验（fail-closed）：aggregate 前解析 staging/verdict.json——必须是
# v3 JSON 对象、结论合法且与判定 CLI 退出码对应（PASS=0/BLOCKED=3/FAIL=2）。
# 退出码 0/3/2 由单一 verdict 推导；坏 JSON、错误版本、非法结论或码值不符
# 一律保留 incomplete 并退出 2，禁止按用例通过兜底。
# stderr 不并入捕获值：成功路径上的 Python 警告若混入 stdout 会使
# final_rc 变多行非数字导致 exit "numeric argument required"；核验原因经
# 临时文件并入故障 detail，捕获值另做纯数字校验兜底（非纯数字 fail-closed）。
verdict_validate_err="$(mktemp)"
if ! validated_rc="$(e2e_validate_parent_verdict "$verdict_rc" "$staging_dir/verdict.json" 2>"$verdict_validate_err")"; then
  e2e_record_fault "report" "" "父层判定核验失败: $(tr '\n' ';' < "$verdict_validate_err" | sed 's/;$//')"
  rm -f "$verdict_validate_err"
  rm -rf "$staging_dir"
  exit 2
fi
rm -f "$verdict_validate_err"
case "$validated_rc" in
  ''|*[!0-9]*)
    e2e_record_fault "report" "" "父层判定核验输出非退出码: ${validated_rc:-空}"
    rm -rf "$staging_dir"
    exit 2
    ;;
esac
final_rc="$validated_rc"
# T29 遗留资源进报告：运行目录的 isolation-leftover.json（环境/子入口恢复
# 被跳过时的遗留登记）与 verdict.json 同级暂存进 staging，聚合层消费后渲染
# "环境恢复与遗留资源"节；文件缺失（预检未就绪或复核一致前的分支未走）时
# 节内注明无遗留记录。原登记文件保留在运行目录，发布报告内的明细链接为
# 同级相对路径（--link-base 即运行目录，无需重定位）。
if [ -f "$REPORT_DIR/isolation-leftover.json" ]; then
  cp "$REPORT_DIR/isolation-leftover.json" "$staging_dir/isolation-leftover.json"
fi
publish_ok=1
python3 "$SCRIPT_DIR/result_report.py" "$staging_dir" aggregate --link-base "$REPORT_DIR" \
  --suite "$SUITE" \
  "$RUN_ID" "$final_rc" "${REPORT_DIRS[@]}" \
  || publish_ok=0
if [ "$publish_ok" -eq 1 ]; then
  mv "$staging_dir/verdict.json" "$staging_dir/report.json" "$staging_dir/result.md" \
    "$staging_dir/report.md" "$REPORT_DIR/" || publish_ok=0
fi
if [ "$publish_ok" -eq 1 ]; then
  rm -rf "$staging_dir"
  rm -f "$REPORT_DIR/incomplete"
else
  e2e_record_fault "report" "" "最终报告发布失败，保留 incomplete 标记与现场"
  rm -rf "$staging_dir"
  final_rc=2
fi
exit "$final_rc"
