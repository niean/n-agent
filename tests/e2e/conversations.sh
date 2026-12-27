#!/usr/bin/env bash
# 核心会话数据集 E2E 宿主编排：重建服务 -> 解析容器挂载 -> 容器内执行 Runner。
# 容器内仓库路径不固定，必须用 docker inspect 实际 Mounts 解析，不硬编码。
# 仅验证核心对话功能；评估注入与线上评估对账由 evaluation_reconciliation.sh
# 独立入口触发，不默认注入评估 env、不改评估配置、不读评估账本。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd -P)"
# 套件身份（T12 子报告绑定）：run.sh 编排下由调用入口下发（如
# evaluation_reconciliation），独立运行按本脚本名。
SUITE_NAME="${N_AGENT_E2E_SUITE_NAME:-conversations}"
# 容器名由 docker/ 下 compose 项目名（n-agent）与服务名（n-agent）派生
CONTAINER_NAME="n-agent-n-agent-1"
DEFAULT_BASE_URL="http://127.0.0.1:8201"
SECRET_NAMES=(
  N_AGENT_E2E_BROWSER_PASSWORD
  N_AGENT_E2E_JUDGE_BASE_URL
  N_AGENT_E2E_JUDGE_API_KEY
  N_AGENT_E2E_JUDGE_MODEL
  N_AGENT_E2E_TEMPO_URL
)

usage() {
  cat >&2 <<'EOF'
usage: tests/e2e/conversations.sh [--base-url URL] [--only id1,id2] [--keep] [--max-retries N] [--parallel N]
       tests/e2e/conversations.sh --cleanup-only <宿主 manifest 路径>
EOF
}

fail() {
  echo "conversations.sh: $*" >&2
  exit 1
}

# 目录 realpath（解析符号链接；macOS 无 GNU realpath -e 语义差异，统一用 pwd -P）
resolve_dir() {
  [ -d "$1" ] || fail "目录不存在: $1"
  (cd "$1" && pwd -P)
}

# 文件 realpath：父目录 pwd -P + basename
resolve_file() {
  [ -e "$1" ] || fail "文件不存在: $1"
  local dir base
  dir="$(dirname "$1")"
  base="$(basename "$1")"
  printf '%s/%s\n' "$(cd "$dir" && pwd -P)" "$base"
}

# ---- 参数解析（互斥按参数是否出现判断，不看值是否为空）----
ORIGINAL_ARGS=("$@")
MODE="replay"
BASE_URL="$DEFAULT_BASE_URL"
ONLY_VALUE=""
SEEN_BASE_URL=0
SEEN_ONLY=0
SEEN_KEEP=0
SEEN_CLEANUP=0
SEEN_MAX_RETRIES=0
MAX_RETRIES_VALUE=""
SEEN_PARALLEL=0
PARALLEL_VALUE=""
MANIFEST_HOST=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --base-url)
      [ "$#" -ge 2 ] || { usage; exit 2; }
      BASE_URL="$2"; SEEN_BASE_URL=1; shift 2 ;;
    --only)
      [ "$#" -ge 2 ] || { usage; exit 2; }
      ONLY_VALUE="$2"; SEEN_ONLY=1; shift 2 ;;
    --keep)
      SEEN_KEEP=1; shift ;;
    --max-retries)
      [ "$#" -ge 2 ] || { usage; exit 2; }
      case "$2" in
        ''|*[!0-9]*) echo "conversations.sh: --max-retries 必须为非负整数" >&2; exit 2 ;;
      esac
      MAX_RETRIES_VALUE="$2"; SEEN_MAX_RETRIES=1; shift 2 ;;
    --parallel)
      [ "$#" -ge 2 ] || { usage; exit 2; }
      case "$2" in
        ''|*[!0-9]*) echo "conversations.sh: --parallel 必须为正整数" >&2; exit 2 ;;
      esac
      [ "$2" -ge 1 ] || { echo "conversations.sh: --parallel 必须为正整数" >&2; exit 2; }
      PARALLEL_VALUE="$2"; SEEN_PARALLEL=1; shift 2 ;;
    --cleanup-only)
      [ "$#" -ge 2 ] || { usage; exit 2; }
      MODE="cleanup"; MANIFEST_HOST="$2"; SEEN_CLEANUP=1; shift 2 ;;
    *)
      usage; exit 2 ;;
  esac
done

# N_AGENT_E2E_KEEP=1 等价于 --keep：由 run.sh 统一编排时无法向套件传参，
# 通过环境变量透传"本次执行保留测试会话及其对应的所有资源"的要求。
if [ "$MODE" = "replay" ] && [ "$SEEN_KEEP" -eq 0 ] && [ "${N_AGENT_E2E_KEEP:-0}" = "1" ]; then
  SEEN_KEEP=1
fi

if [ "$SEEN_CLEANUP" -eq 1 ] && { [ "$SEEN_ONLY" -eq 1 ] || [ "$SEEN_KEEP" -eq 1 ] || [ "$SEEN_BASE_URL" -eq 1 ] || [ "$SEEN_MAX_RETRIES" -eq 1 ] || [ "$SEEN_PARALLEL" -eq 1 ]; }; then
  echo "conversations.sh: --cleanup-only 与 --base-url/--only/--keep/--max-retries/--parallel 互斥" >&2
  exit 2
fi

# Cleanup-only never sends turns and must not restart the deployment.
if [ "$MODE" = replay ]; then
  source "$SCRIPT_DIR/environment.sh"
  # 写前阻断门接线（2026-12-24 整改轮 Important-1）：本轮实际写操作按
  # SHARED_CONFIG_WRITE_KINDS 既有词汇声明——restart.sh/compose 重建=
  # compose_override；Runner 评估对账共用本入口且结束时段执行 C 类评估
  # 配置注入与恢复（apply/restore_evaluation_config）=
  # evaluation_config_restore。显式调用方旋钮优先（:= 只补缺省）；声明写
  # 种类而端点未核对/为空时 guard 写入前阻断（isolation_failure 非零退出）。
  : "${N_AGENT_E2E_WRITE_KINDS:=compose_override,evaluation_config_restore}"
  export N_AGENT_E2E_WRITE_KINDS
  # 只读隔离预检：早于 e2e_environment、trap、重建与业务请求
  e2e_isolation_preflight
  e2e_environment default "$0" ${ORIGINAL_ARGS[@]+"${ORIGINAL_ARGS[@]}"}
fi

# ---- 回放模式：先重建服务（run.sh 已重建则跳过），成功后再 inspect ----
if [ "$MODE" = "replay" ] && [ "${N_AGENT_E2E_REBUILT:-0}" != "1" ]; then
  (cd "$REPO_ROOT/docker" && bash ./restart.sh)
  # 启动后复核资源身份一致才放行业务写入（预检清单由入口预检生成）
  if ! e2e_isolation_verify "$N_AGENT_E2E_ISOLATION_MANIFEST" \
      "${N_AGENT_E2E_ISOLATION_MANIFEST%/*}/isolation-reverify.json"; then
    echo "conversations.sh: 重启后资源身份与预检清单不一致，停止业务写入" >&2
    exit 2
  fi
fi

MOUNTS_JSON="$(docker inspect "$CONTAINER_NAME" --format '{{json .Mounts}}')" \
  || fail "docker inspect 失败：容器 $CONTAINER_NAME 不可用"

# ---- 宿主路径 realpath ----
REPO_REAL="$(resolve_dir "$REPO_ROOT")"
REPORTS_REAL=""
RUN_REPORTS_REAL=""
if [ "$MODE" = "replay" ]; then
  # 缺失报告目录先在合法宿主父路径（realpath 后的仓库 locals）下创建
  mkdir -p "$REPO_REAL/locals/e2e-reports"
  REPORTS_REAL="$(resolve_dir "$REPO_REAL/locals/e2e-reports")"
  # run.sh 编排时导出 N_AGENT_E2E_REPORT_DIR：Runner 报告嵌套进单次运行目录，
  # 不再落报告根顶层（单次运行内容全部收敛在一个目录）。T12 子报告绑定：
  # 预登记目录（N_AGENT_E2E_EXPECTED_REPORT_DIR）优先——Runner 报告与冻结
  # 清单/结果记录必须写入该目录，供 run.sh 绑定校验。
  if [ -n "${N_AGENT_E2E_EXPECTED_REPORT_DIR:-}" ]; then
    mkdir -p "$N_AGENT_E2E_EXPECTED_REPORT_DIR"
    RUN_REPORTS_REAL="$(resolve_dir "$N_AGENT_E2E_EXPECTED_REPORT_DIR")"
  elif [ -n "${N_AGENT_E2E_REPORT_DIR:-}" ]; then
    mkdir -p "${N_AGENT_E2E_REPORT_DIR}"
    RUN_REPORTS_REAL="$(resolve_dir "$N_AGENT_E2E_REPORT_DIR")"
  fi
else
  MANIFEST_HOST="$(resolve_file "$MANIFEST_HOST")"
  [ -f "$MANIFEST_HOST" ] || fail "清单不是普通文件: $MANIFEST_HOST"
  # 清单必须位于报告根（宿主仓库 locals/e2e-reports）内且不逃逸
  REPORT_ROOT_HOST="$(resolve_dir "$REPO_REAL/locals/e2e-reports")"
  case "$MANIFEST_HOST/" in
    "$REPORT_ROOT_HOST"/*) ;;
    *) fail "清单不在报告根内: $MANIFEST_HOST" ;;
  esac
fi

# ---- Mount 选择（路径组件包含，重叠最长匹配）+ Source->Destination 转换 ----
map_path() { # $1=宿主 realpath, $2=需要可写(1/0) -> stdout 容器路径
  MOUNTS_JSON="$MOUNTS_JSON" HOST_PATH="$1" NEED_RW="$2" python3 - <<'PY'
import json
import os
import sys

mounts = json.loads(os.environ["MOUNTS_JSON"])
host_path = os.environ["HOST_PATH"]
need_rw = os.environ["NEED_RW"] == "1"

best = None
for mount in mounts:
    if mount.get("Type") != "bind":
        continue
    source = mount.get("Source") or ""
    if not source:
        continue
    source = source.rstrip("/") or "/"
    # 路径组件包含：等于挂载源，或以其加分隔符为前缀
    if host_path != source and not host_path.startswith(source + "/"):
        continue
    if best is None or len(source) > len(best["Source"].rstrip("/") or "/"):
        best = mount

if best is None:
    print(f"conversations.sh: 无挂载覆盖宿主路径: {host_path}", file=sys.stderr)
    sys.exit(1)
if need_rw and not best.get("RW", False):
    print(f"conversations.sh: 覆盖 {host_path} 的挂载为只读", file=sys.stderr)
    sys.exit(1)

source = best["Source"].rstrip("/") or "/"
dest = best["Destination"].rstrip("/") or "/"
suffix = host_path[len(source):].lstrip("/")
print(f"{dest}/{suffix}" if suffix else dest)
PY
}

CONTAINER_REPO="$(map_path "$REPO_REAL" 0)"
CONTAINER_MANIFEST=""
CONTAINER_RUN_REPORTS=""
if [ "$MODE" = "replay" ]; then
  # 报告目录单独选 Mount：不能默认 <container_repo>/locals 与宿主 locals 同挂载
  CONTAINER_REPORTS="$(map_path "$REPORTS_REAL" 1)"
  if [ -n "$RUN_REPORTS_REAL" ]; then
    CONTAINER_RUN_REPORTS="$(map_path "$RUN_REPORTS_REAL" 1)"
  fi
else
  CONTAINER_MANIFEST="$(map_path "$MANIFEST_HOST" 0)"
fi

# ---- 容器内可读/可写核验 ----
container_test() { # $1=test 标志(-d/-r/-w), $2=容器路径, $3=描述
  docker exec "$CONTAINER_NAME" test "$1" "$2" \
    || fail "容器内$3检查失败: test $1 $2"
}

container_test -d "$CONTAINER_REPO" "仓库目录"
container_test -r "$CONTAINER_REPO" "仓库目录"
if [ "$MODE" = "replay" ]; then
  container_test -d "$CONTAINER_REPORTS" "报告目录"
  container_test -w "$CONTAINER_REPORTS" "报告目录"
  if [ -n "$CONTAINER_RUN_REPORTS" ]; then
    container_test -d "$CONTAINER_RUN_REPORTS" "运行报告目录"
    container_test -w "$CONTAINER_RUN_REPORTS" "运行报告目录"
  fi
else
  container_test -r "$CONTAINER_MANIFEST" "清单文件"
fi

# ---- cleanup-only 在密钥加载之前分流；回放模式加载可选密钥 ----
EXEC_ENV=()
if [ "$MODE" = "replay" ]; then
  SECRETS_FILE="$REPO_REAL/locals/e2e-secrets.env"
  if [ -f "$SECRETS_FILE" ]; then
    for name in "${SECRET_NAMES[@]}"; do
      # 只提取明确白名单变量，不点加载整个文件，值不回显
      # awk 首个匹配即退出（避免 head+pipefail 的 SIGPIPE 理论失败；BSD sed 不支持 {p;q} 内联）
      value="$(awk -v n="$name" 'index($0, n "=") == 1 { sub(/\r$/, ""); print substr($0, length(n) + 2); exit }' "$SECRETS_FILE")"
      if [ -n "$value" ]; then
        export "$name=$value"
      fi
    done
  fi
  for name in "${SECRET_NAMES[@]}"; do
    if [ -n "${!name:-}" ]; then
      EXEC_ENV+=(-e "$name")
    fi
  done
  # 可选额外 env 透传（仅白名单变量名，值不回显）；独立入口按需设置。
  for name in ${N_AGENT_E2E_EXTRA_EXEC_ENV:-}; do
    case "$name" in
      ''|*[!A-Za-z0-9_]*) continue ;;
    esac
    if [ -n "${!name:-}" ]; then
      EXEC_ENV+=(-e "$name")
    fi
  done
  # T12 子报告绑定（仅编排模式）：预登记目录存在时透传该目录与父轮 run_id，
  # Runner 采用父轮 run_id 并把报告直接写入预登记目录；独立运行不透传任何
  # 评估外 env（保持既有白名单行为）。
  if [ -n "${N_AGENT_E2E_EXPECTED_REPORT_DIR:-}" ]; then
    for name in N_AGENT_E2E_RUN_ID N_AGENT_E2E_EXPECTED_REPORT_DIR; do
      if [ -n "${!name:-}" ]; then
        EXEC_ENV+=(-e "$name")
      fi
    done
    # T24 套件维度（D155 首要根因）：编排模式所有子套件共用父轮 run_id，
    # Runner 必须把套件名编入业务会话 ID（e2e-{run_id}-{suite}-{case_id}），
    # 禁止跨套件共享业务会话身份（spec 第 2 节）。套件名取宿主侧 SUITE_NAME
    # （N_AGENT_E2E_SUITE_NAME 缺省 conversations），显式传值不依赖宿主导出；
    # 直跑不透传，Runner 回退既有格式。
    EXEC_ENV+=(-e "N_AGENT_E2E_SUITE_NAME=$SUITE_NAME")
  fi
fi

# ---- T12 编排模式契约收口：冻结清单 -> 执行 -> 结果记录与双层 verdict ----
EXPECTED_REPORT_DIR=""
if [ "$MODE" = "replay" ] && [ -n "${N_AGENT_E2E_EXPECTED_REPORT_DIR:-}" ]; then
  EXPECTED_REPORT_DIR="$N_AGENT_E2E_EXPECTED_REPORT_DIR"
  # 冻结清单（测试后不可缩小）：数据集用例逐项（--only 过滤）+ 清理检查；
  # 对账入口追加线上会话对账项。清单摘要由 e2e_verdicts freeze 统一计算。
  DATASET_DIR="$REPO_ROOT/tests/e2e/conversations" \
  ONLY_VALUE="$ONLY_VALUE" SEEN_ONLY="$SEEN_ONLY" \
  SUITE_NAME="$SUITE_NAME" EXPECTED_REPORT_DIR="$EXPECTED_REPORT_DIR" \
  python3 - <<'PY'
import json, os
from pathlib import Path

dataset = Path(os.environ["DATASET_DIR"])
only = ({x.strip() for x in os.environ["ONLY_VALUE"].split(",") if x.strip()}
        if os.environ["SEEN_ONLY"] == "1" else None)
items = []
for f in sorted(dataset.glob("*.json")):
    cid = json.loads(f.read_text(encoding="utf-8")).get("id")
    if not cid or (only and cid not in only):
        continue
    items.append({"check_id": cid, "required": True, "category": "对话",
                  "ac_ref": "AC14"})
items.append({"check_id": "suite-cleanup", "required": True, "category": "质量断言"})
if os.environ["SUITE_NAME"] == "evaluation_reconciliation":
    items.append({"check_id": "online-session-reconciliation",
                  "required": True, "category": "评估对账", "ac_ref": "AC14"})
with open(os.path.join(os.environ["EXPECTED_REPORT_DIR"], "items.json"),
          "w", encoding="utf-8") as fh:
    json.dump(items, fh, ensure_ascii=False)
PY
  python3 "$SCRIPT_DIR/e2e_verdicts.py" freeze --suite "$SUITE_NAME" \
    --run-id "${N_AGENT_E2E_RUN_ID:?N_AGENT_E2E_RUN_ID missing}" \
    --items "$EXPECTED_REPORT_DIR/items.json" \
    > "$EXPECTED_REPORT_DIR/checklist.json" \
    || fail "conversations checklist freeze failed"
fi

finalize_child_contract() { # $1=runner_rc -> 双层判定收口后的最终退出码
  # 收口函数自管错误处理（set +e）：判定未产出结果按 2 收口，不让 set -e
  # 把失败掩盖成 runner 退出码透传。
  set +e
  local runner_rc="$1" result="$1" verdict_blob verdict_rc final_rc
  # 第一步：结果记录落盘（不写 exit_code——与 otel/artifacts 对齐，report.json
  # 的 exit_code 必须在 verdict 计算并折算出最终退出码之后注入，否则
  # runner_rc=0 而 verdict FAIL 时（如对账 degraded）绑定校验会因退出码
  # 不符丢弃真实子报告换 missing 兜底，污染证据链）
  CHECKLIST_JSON="$EXPECTED_REPORT_DIR/checklist.json" \
  SUITE_NAME="$SUITE_NAME" \
  python3 - "$EXPECTED_REPORT_DIR/report.json" \
    "$EXPECTED_REPORT_DIR/results.json" <<'PY'
import json, os, sys

report_path, results_path = sys.argv[1], sys.argv[2]
with open(report_path, encoding="utf-8") as fh:
    report = json.load(fh)

def parent_id():
    return os.environ.get("N_AGENT_E2E_RUN_ID")

records = []
for case in report.get("cases") or []:
    verdict = (case.get("verdict") or "FAIL").upper()
    if verdict == "RUNNING":
        verdict = "FAIL"
    records.append({
        "parent_run_id": parent_id(),
        "run_id": report.get("run_id"),
        "check_id": case.get("id"),
        "case_id": case.get("id"),
        "attempt": max(1, int(case.get("attempt_count") or 1)),
        "status": "PASS" if verdict == "PASS" else "FAIL",
        "reason": case.get("reason") or "",
        "target": {},
    })
cleanup = report.get("cleanup") or {}
cleanup_failed = bool(cleanup.get("failed"))
records.append({
    "parent_run_id": parent_id(),
    "run_id": report.get("run_id"),
    "check_id": "suite-cleanup",
    "case_id": "suite-cleanup",
    "attempt": 1,
    "status": "FAIL" if cleanup_failed else "PASS",
    "reason": "; ".join(str(f.get("reason") or f)
                        for f in cleanup.get("failed") or []),
    "target": {},
})
if os.environ["SUITE_NAME"] == "evaluation_reconciliation":
    recon = report.get("reconciliation") or {}
    if recon.get("passed"):
        recon_status, recon_reason = "PASS", ""
    elif recon.get("skipped"):
        recon_status, recon_reason = "SKIP", recon.get("reason") or ""
    else:
        orphans = len((recon.get("classification") or {}).get("orphans") or [])
        recon_status = "FAIL"
        recon_reason = recon.get("reason") or (
            "%d 个孤行" % orphans if orphans else "对账未收敛")
    records.append({
        "parent_run_id": parent_id(),
        "run_id": report.get("run_id"),
        "check_id": "online-session-reconciliation",
        "case_id": "online-session-reconciliation",
        "attempt": 1,
        "status": recon_status,
        "reason": recon_reason,
        "target": {},
    })
with open(results_path, "w", encoding="utf-8") as fh:
    json.dump({"records": records}, fh, ensure_ascii=False, indent=2)
PY
  verdict_blob="$(python3 "$SCRIPT_DIR/e2e_verdicts.py" evaluate \
    --checklist "$EXPECTED_REPORT_DIR/checklist.json" \
    --results "$EXPECTED_REPORT_DIR/results.json" \
    --scope partial 2>/dev/null)"
  verdict_rc=$?
  if [ -n "$verdict_blob" ]; then
    printf '%s\n' "$verdict_blob" > "$EXPECTED_REPORT_DIR/suite-verdict.json"
    final_rc="$result"
    case "$verdict_rc" in
      # 清单未声明 expected_skip，BLOCKED（契约码 3）不可达；出现即视为
      # 判定器行为异常，按 2 收口（fail-closed）
      0) [ "$final_rc" -ne 0 ] || final_rc=0 ;;
      *) final_rc=2 ;;
    esac
  else
    echo "FAIL: e2e_verdicts 判定未产出结果（退出码 ${verdict_rc}），不判通过" >&2
    final_rc=2
  fi
  # 第二步：exit_code 注入（绑定校验要求 report.json 的 exit_code 与契约
  # 收口后的最终退出码一致；报告由 Runner 统一脱敏后原子写入，此处仅注入
  # 退出码字段）。注入失败按 2 收口，不判通过。
  python3 - "$EXPECTED_REPORT_DIR/report.json" "$final_rc" <<'PY'
import json, sys

report_path, exit_code = sys.argv[1], int(sys.argv[2])
with open(report_path, encoding="utf-8") as fh:
    report = json.load(fh)
report["exit_code"] = exit_code
with open(report_path, "w", encoding="utf-8") as fh:
    json.dump(report, fh, ensure_ascii=False, indent=2)
PY
  [ $? -eq 0 ] || { echo "FAIL: report.json exit_code 注入失败，不判通过" >&2; final_rc=2; }
  printf '%s\n' "$final_rc"
}

# ---- 独立 argv 数组执行 Runner，透传退出码 ----
if [ "$MODE" = "replay" ]; then
  RUNNER_ARGS=(
    --dataset-dir "$CONTAINER_REPO/tests/e2e/conversations"
    # 编排模式下 Runner 直接写入预登记目录；独立运行落报告根
    # （Runner 自建新命名目录）
    --report-dir "${CONTAINER_RUN_REPORTS:-$CONTAINER_REPORTS}"
    --base-url "$BASE_URL"
  )
  [ "$SEEN_ONLY" -eq 1 ] && RUNNER_ARGS+=(--only "$ONLY_VALUE")
  [ "$SEEN_KEEP" -eq 1 ] && RUNNER_ARGS+=(--keep)
  [ "$SEEN_MAX_RETRIES" -eq 1 ] && RUNNER_ARGS+=(--max-retries "$MAX_RETRIES_VALUE")
  [ "$SEEN_PARALLEL" -eq 1 ] && RUNNER_ARGS+=(--parallel "$PARALLEL_VALUE")
else
  RUNNER_ARGS=(--cleanup-only "$CONTAINER_MANIFEST")
fi

runner_rc=0
docker exec ${EXEC_ENV[@]+"${EXEC_ENV[@]}"} "$CONTAINER_NAME" \
  python "$CONTAINER_REPO/tests/e2e/conversations_runner.py" \
  ${RUNNER_ARGS[@]+"${RUNNER_ARGS[@]}"} || runner_rc=$?

if [ -n "$EXPECTED_REPORT_DIR" ]; then
  if ! final_rc="$(finalize_child_contract "$runner_rc")"; then
    echo "FAIL: conversations 契约收口失败，不判通过" >&2
    exit 2
  fi
  exit "$final_rc"
fi
exit "$runner_rc"
