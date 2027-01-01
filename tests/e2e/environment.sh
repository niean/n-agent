#!/usr/bin/env bash
# E2E-only Compose environment. Source, then call e2e_environment MODE SCRIPT ARGS...
# MODE=default disables autonomous skill writes; only dedicated evolution cases
# may request MODE=skill-evolution. No global opt-in is accepted for normal cases.

# ---- e2e_isolation 预检接线（宿主只读；run.sh 与子套件直跑共用） ----

# T18 正向所有权：本轮 owned 项目默认取声明的 compose 项目（restart.sh 将
# 重建它，即本轮重建目标）。仅当调用方未显式覆盖共享清单（排除式声明不得
# 参与授权）且声明项目不在共享清单内时生效；指向共享项目（默认 n-agent，
# 本地开发环境）时必须以 N_AGENT_E2E_OWNED_PROJECT 显式声明"本轮拥有该项
# 目"——哨兵语义（N_AGENT_E2E_SHARED_PROJECTS=none 授权）已废弃（D151）。
e2e_owned_projects_default() {
  local declared="${N_AGENT_E2E_COMPOSE_PROJECT:-}"
  local owned="${N_AGENT_E2E_OWNED_PROJECT:-}"
  if [ -n "$owned" ] || [ -z "$declared" ]; then
    printf '%s\n' "$owned"
    return 0
  fi
  if [ "${N_AGENT_E2E_SHARED_PROJECTS+set}" = "set" ]; then
    # 排除式清单被显式覆盖：授权不得依赖排除式声明，owned 须显式给出
    printf '%s\n' ""
    return 0
  fi
  local shared_norm
  shared_norm="$(printf '%s' "${N_AGENT_E2E_SHARED_PROJECTS:-n-agent}" | tr -d ' ')"
  case ",$shared_norm," in
    *",$declared,"*) printf '%s\n' "" ;;
    *) printf '%s\n' "$declared" ;;
  esac
}

# 运行 e2e_isolation.py 子命令，目标钉定参数来自 N_AGENT_E2E_* 旋钮。
# 用法: e2e_isolation_run <guard|verify> <run-id|manifest 路径> [额外参数...]
e2e_isolation_run() {
  local sub="$1" value="$2"
  shift 2
  local self_dir repo_root
  self_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  repo_root="$(cd "$self_dir/../.." && pwd)"
  local -a args=(python3 "$self_dir/e2e_isolation.py" "$sub")
  if [ "$sub" = guard ]; then
    args+=(--run-id "$value")
  else
    args+=(--manifest "$value")
  fi
  args+=(
    --base-url "${N_AGENT_E2E_BASE_URL:-http://127.0.0.1:8201}"
    --compose-project "${N_AGENT_E2E_COMPOSE_PROJECT:-}"
    --compose-file "${N_AGENT_E2E_COMPOSE_FILE:-$repo_root/docker/docker-compose.yml}"
    --project-dir "${N_AGENT_E2E_PROJECT_DIR:-$repo_root/docker}"
    --shared-projects "${N_AGENT_E2E_SHARED_PROJECTS:-n-agent}"
    --shared-volumes "${N_AGENT_E2E_SHARED_VOLUMES:-}"
  )
  # 端点默认接线（2026-12-24 整改轮 Important-1，写前阻断门）：provider 取
  # 套件 fake provider 激活后的实际回环 URL（otel_e2e/evaluation_e2e 同款
  # 9999 端口），delivery 取预检 base_url 回环（与 --base-url 同源同默认）。
  # 旋钮显式声明优先（T18 显式传参通道保持）；未声明时补默认回环值——声明
  # 写种类而端点缺失时 guard 写入前阻断（build_manifest），默认接线保证实跑
  # 路径 manifest 端点核对口径为 verified。非回环旋钮值仍按 _endpoint_state
  # fail-closed（foreign → 未核对 → 写入前阻断）。
  args+=(
    --provider-endpoint "${N_AGENT_E2E_PROVIDER_ENDPOINT:-http://127.0.0.1:9999/v1}"
    --delivery-endpoint "${N_AGENT_E2E_DELIVERY_ENDPOINT:-${N_AGENT_E2E_BASE_URL:-http://127.0.0.1:8201}}"
  )
  if [ "$sub" = guard ]; then
    args+=(
      --owned-projects "$(e2e_owned_projects_default)"
      --write-kinds "${N_AGENT_E2E_WRITE_KINDS:-}"
    )
    # T22 owned∩shared 交集冲突显式确认：调用方以 N_AGENT_E2E_OWNED_CONFLICT_
    # ACK=1 确认本地实跑路径（owned 项目同时位于共享清单）后放行写轮次；
    # 未确认时 guard 写入前阻断。
    if [ "${N_AGENT_E2E_OWNED_CONFLICT_ACK:-0}" = "1" ]; then
      args+=(--owned-conflict-ack)
    fi
    # T22 端点自证显式确认（降级方案）：guard 时点先于套件内 fake provider
    # 激活，注册表回读无法命中声明端点；默认接线按自证+回环放行并在清单
    # 留痕（endpoint_self_attested_ack），置 0 时要求实际运行配置核对命中。
    if [ "${N_AGENT_E2E_ENDPOINT_SELF_ATTESTED_ACK:-1}" = "1" ]; then
      args+=(--endpoint-self-attested-ack)
    fi
  fi
  args+=("${@+"$@"}")
  "${args[@]}"
}

# 只读隔离预检：先生成 run_id 并独占创建脱敏报告目录，再运行 guard 并把
# 资源清单 JSON 落 REPORT_DIR。isolation_failure(2) 立即退出（误配下继续
# 运行有写错目标风险，仅保留清单）；dependency_missing(3) 先落最小产物
# （冻结清单 + 独立检查执行 + BLOCKED verdict + result.md 骨架，见
# e2e_dependency_blocked_artifacts）再非零退出；阻断产物落盘或判定收口
# 失败时不得伪报阻断，按 isolation_failure(2) 收口。
e2e_isolation_preflight() {
  local self_dir repo_root run_id report_dir manifest rc=0
  self_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  repo_root="$(cd "$self_dir/../.." && pwd)"
  # 工作区显式授权只适用于默认目标。读取纯文本，禁止执行本地文件。
  local permission="$repo_root/locals/e2e-project"
  if [[ -z "${N_AGENT_E2E_COMPOSE_PROJECT+x}${N_AGENT_E2E_BASE_URL+x}${N_AGENT_E2E_PROJECT_DIR+x}${N_AGENT_E2E_COMPOSE_FILE+x}" &&
        -z "${N_AGENT_E2E_SHARED_PROJECTS+x}${N_AGENT_E2E_OWNED_PROJECT+x}" &&
        -f "$permission" && ! -L "$permission" &&
        "$(<"$permission")" == "owned-shared n-agent" ]]; then
    export N_AGENT_E2E_COMPOSE_PROJECT=n-agent
    export N_AGENT_E2E_OWNED_PROJECT=n-agent
    export N_AGENT_E2E_OWNED_CONFLICT_ACK="${N_AGENT_E2E_OWNED_CONFLICT_ACK-1}"
  fi
  run_id="${N_AGENT_E2E_RUN_ID:-$(bash "$self_dir/new_run_id.sh")}"
  report_dir="${N_AGENT_E2E_REPORT_DIR:-$repo_root/locals/e2e-reports/$run_id}"
  mkdir -p "$report_dir"
  manifest="$report_dir/isolation-manifest.json"
  export N_AGENT_E2E_RUN_ID="$run_id"
  export N_AGENT_E2E_REPORT_DIR="$report_dir"
  e2e_isolation_run guard "$run_id" > "$manifest" || rc=$?
  if [ "$rc" -ne 0 ]; then
    if [ "$rc" -eq 3 ]; then
      # T20 guard 失败分级：dependency_missing 阻断轮留盘可判定证据；
      # 阻断产物落盘或判定收口失败时不得伪报阻断，按 isolation_failure(2) 收口
      e2e_dependency_blocked_artifacts "$report_dir" "$run_id" || rc=2
    fi
    echo "E2E isolation preflight: 预检未通过(退出码 $rc)，资源清单: $manifest" >&2
    exit "$rc"
  fi
  # 预检通过：本轮全部 docker compose 调用（重建、override 注入与恢复）
  # 钉定到已证明专用的目标；guard 的 -p 优先级高于该变量，互不影响。
  export COMPOSE_PROJECT_NAME="${N_AGENT_E2E_COMPOSE_PROJECT:-}"
  export N_AGENT_E2E_ISOLATION_MANIFEST="$manifest"
  # T18(d) 单一来源绑定：导出预检已验证 base_url（与 guard --base-url 同源
  # 同默认），执行端一律经 e2e_resolve_base_url 消费，漂移即非零退出。
  export N_AGENT_E2E_VERIFIED_BASE_URL="${N_AGENT_E2E_BASE_URL:-http://127.0.0.1:8201}"
}

# T18(d) base_url 单一来源解析：优先预检已验证地址（环境变量，缺失时回读
# 预检清单），套件旋钮仅作回退且必须与预检一致；漂移返回 2。用法:
# BASE_URL="$(e2e_resolve_base_url "${N_AGENT_EVAL_E2E_BASE_URL:-}")" || exit $?
e2e_resolve_base_url() {
  local fallback="${1:-}" verified="${N_AGENT_E2E_VERIFIED_BASE_URL:-}"
  if [ -z "$verified" ] && [ -n "${N_AGENT_E2E_ISOLATION_MANIFEST:-}" ] \
      && [ -f "$N_AGENT_E2E_ISOLATION_MANIFEST" ]; then
    verified="$(python3 -c '
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        print((json.load(fh).get("http_target") or {}).get("url") or "")
except Exception:
    print("")
' "$N_AGENT_E2E_ISOLATION_MANIFEST" 2>/dev/null)"
  fi
  local base_url
  if [ -n "$verified" ]; then
    # 已验证地址为唯一事实源；套件回退旋钮仅作一致性核对，漂移即非零
    base_url="$verified"
    if [ -n "$fallback" ] && [ "$fallback" != "$verified" ]; then
      echo "e2e base_url 与预检单一来源不一致: 请求 $fallback 预检 $verified" >&2
      return 2
    fi
  else
    base_url="${fallback:-http://127.0.0.1:8201}"
  fi
  printf '%s\n' "$base_url"
}

# T20(a) dependency_missing 阻断兜底：先落最小产物再退出（调用方保持退出
# 码 3），保证阻断轮留有冻结清单、独立检查结果与 BLOCKED verdict 证据；
# 判定收口失败（非阻断结论、空/坏 JSON、错误版本或码不符）返回失败，由
# 调用方按 isolation_failure(2) 收口。isolation_failure(2) 不走此路径。
e2e_dependency_blocked_artifacts() { # <report_dir> <run_id>
  local report_dir="$1" run_id="$2"
  local self_dir repo_root
  self_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  repo_root="$(cd "$self_dir/../.." && pwd)"
  local items_file="$report_dir/blocked-items.json"
  {
    printf '%s\n' '['
    printf '%s\n' '  {"check_id": "isolation-dependency", "required": true, "category": "质量断言",'
    printf '%s\n' '   "dependencies": ["spec-261219-dedicated-instance"],'
    printf '%s\n' '   "expected_skip": {"status": "SKIP", "reason": "dependency_missing"}}'
    # 独立检查：kb 数据集预检（宿主可执行、不依赖实例；数据集存在时纳入）
    if [ -f "$repo_root/evaluations/datasets/kb-smoke-v1/manifest.json" ]; then
      printf '%s\n' ' ,{"check_id": "kb-precheck", "required": true, "category": "质量断言"}'
    fi
    printf '%s\n' ']'
  } > "$items_file" || return 1
  [ -f "$self_dir/e2e_verdicts.py" ] || {
    echo "e2e_dependency_blocked_artifacts: e2e_verdicts.py 缺失" >&2
    return 1
  }
  python3 "$self_dir/e2e_verdicts.py" freeze --suite "blocked-dependency" \
    --run-id "$run_id" --items "$items_file" > "$report_dir/checklist.json" || return 1
  python3 - "$report_dir" "$run_id" "$repo_root" "$self_dir" <<'PYBLOCK' || return 1
import json, os, subprocess, sys

report_dir, run_id, repo_root, self_dir = sys.argv[1:5]
records = [{
    "parent_run_id": run_id, "run_id": run_id,
    "check_id": "isolation-dependency", "case_id": None, "attempt": 1,
    "status": "SKIP", "reason": "dependency_missing",
    "expected": "专用实例存在且归属本轮", "actual": "dependency_missing",
    "target": {},
}]
dataset = os.path.join(repo_root, "evaluations", "datasets", "kb-smoke-v1")
if os.path.isfile(os.path.join(dataset, "manifest.json")):
    try:
        proc = subprocess.run(
            [sys.executable, os.path.join(self_dir, "evaluation_kb_checker.py"),
             "precheck", "--dataset-dir", dataset],
            capture_output=True, text=True, timeout=120)
        verdict = ""
        if proc.returncode == 0:
            try:
                verdict = json.loads(proc.stdout).get("verdict") or ""
            except ValueError:
                verdict = ""
        ok = proc.returncode == 0 and verdict == "pass"
        records.append({
            "parent_run_id": run_id, "run_id": run_id,
            "check_id": "kb-precheck", "case_id": None, "attempt": 1,
            "status": "PASS" if ok else "FAIL",
            "reason": "" if ok else (proc.stderr.strip()[:400] or "exit=%d" % proc.returncode),
            "expected": "verdict=pass", "actual": verdict or ("exit=%d" % proc.returncode),
            "target": {},
        })
    except Exception as exc:  # 独立检查失败不阻断落盘，按 FAIL 记录
        records.append({
            "parent_run_id": run_id, "run_id": run_id,
            "check_id": "kb-precheck", "case_id": None, "attempt": 1,
            "status": "FAIL", "reason": str(exc)[:400],
            "expected": "verdict=pass", "actual": "probe-error", "target": {},
        })
with open(os.path.join(report_dir, "results.json"), "w", encoding="utf-8") as fh:
    json.dump(records, fh, ensure_ascii=False, indent=2)
PYBLOCK
  # BLOCKED verdict（v3 单层）：写文件前先验证退出码 3 且 JSON 为 v3
  # BLOCKED；独立检查失败（FAIL）、空/坏 JSON、错误版本或结论与码不符
  # 均不发布阻断报告（fail-closed，调用方按 2 收口）
  local blob rc=0
  blob="$(python3 "$self_dir/e2e_verdicts.py" evaluate \
    --checklist "$report_dir/checklist.json" --results "$report_dir/results.json")" || rc=$?
  if [ "$rc" -ne 3 ] || [ -z "$blob" ]; then
    echo "E2E isolation preflight: BLOCKED 判定未产出或非阻断(退出码 $rc)" >&2
    return 1
  fi
  if ! printf '%s' "$blob" | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(2)
if data.get("schema_version") != 3 or data.get("verdict") != "BLOCKED":
    sys.exit(2)
sys.exit(0)
'; then
    echo "E2E isolation preflight: 判定 JSON 非法或非 v3 BLOCKED，不发布阻断报告" >&2
    return 1
  fi
  # 发布顺序 fail-closed：先写 result.md，最后写 verdict.json/report.json。
  # 判定 JSON 是"已发布 v3 BLOCKED verdict"的唯一标志，放在最后保证
  # result.md 写失败时盘上不留已发布判定与 rc=2 矛盾；回删半写 result.md
  # （rm -f 失败不掩盖 return 1）。
  local md_rc=0
  VERDICT_BLOB="$blob" python3 - "$report_dir" "$run_id" <<'PYSKEL' || md_rc=$?
import json, os, sys

report_dir, run_id = sys.argv[1], sys.argv[2]
blob = json.loads(os.environ["VERDICT_BLOB"])
lines = [
    "# E2E 运行报告（dependency_missing 阻断）",
    "",
    "- run_id: %s" % run_id,
    "- 状态: BLOCKED（专用实例依赖缺失，本轮未进入环境初始化与业务执行）",
    "- 判定: %s" % blob.get("verdict"),
    "- 资源清单: isolation-manifest.json",
    "- 独立检查结果: results.json",
    "- 冻结清单: checklist.json",
    "",
    "阻断原因见 isolation-manifest.json 的 reasons 字段。",
]
with open(os.path.join(report_dir, "result.md"), "w", encoding="utf-8") as fh:
    fh.write("\n".join(lines) + "\n")
PYSKEL
  if [ "$md_rc" -ne 0 ]; then
    rm -f "$report_dir/result.md"
    return 1
  fi
  printf '%s\n' "$blob" > "$report_dir/verdict.json"
  printf '%s\n' "$blob" > "$report_dir/report.json"
  return 0
}

# T20(b) 延期项转正探针：只升不降（SKIP→执行单向，禁止执行→SKIP 回退）。
# 依赖标识旋钮缺失 → 按预期声明 SKIP(dependency_missing)；存在 → 调用真实
# 检查探针（探针成功时自行落盘真实检查记录），探针未接线或未通过 → FAIL
# 落盘，禁止回退 SKIP 掩盖 stale-freeze。用法:
#   e2e_deferred_probe <record_fn> <check_id> <依赖旋钮名> <expected> <probe_fn名>
e2e_deferred_probe() {
  local record_fn="$1" check_id="$2" dep_var="$3" expected="$4" probe_fn="$5"
  local dep_value="${!dep_var:-}"
  if [ -z "$dep_value" ]; then
    "$record_fn" "$check_id" SKIP "$expected" "SKIP" "dependency_missing"
    return 0
  fi
  if ! declare -F "$probe_fn" >/dev/null 2>&1; then
    "$record_fn" "$check_id" FAIL "$expected" "probe-missing" \
      "依赖标识 ${dep_var} 已声明(${dep_value})但真实检查探针未接线，禁止回退 SKIP"
    return 0
  fi
  if ! "$probe_fn"; then
    "$record_fn" "$check_id" FAIL "$expected" "probe-failed" \
      "依赖标识 ${dep_var} 已声明(${dep_value})但转正探针未通过，禁止回退 SKIP"
    return 0
  fi
  # 探针成功：由探针自行调用 record_fn 落盘真实检查结果（缺行由判定层计失败）
}

# 预检清单是否就绪（用于 EXIT 恢复与重启分支的门控）
e2e_isolation_manifest_ready() {
  local manifest="${N_AGENT_E2E_ISOLATION_MANIFEST:-}"
  [ -n "$manifest" ] && [ -f "$manifest" ]
}

# 资源身份复核：与预检清单比对；漂移或清单不可读返回非零（调用方停写）。
# 用法: e2e_isolation_verify <manifest 路径> [结果 JSON 输出路径] [模式]
# 模式（T22 两段式身份）：rebuild-allowed = 重建后封口（允许容器实例 ID
# 变化并随重建重 derive 基线）；write-lock = 写入前/清理复核（实例 ID 须与
# 基线锁定一致，不一致即漂移）。缺省按输出文件名判定：isolation-reverify /
# isolation-restart-reverify 为各入口重启分支的既定封口输出名（rebuild-
# allowed），其余一律 write-lock；显式传参优先。
# rebuild-allowed 复核通过且实例 ID 变化时，重 derive 基线快照落
# isolation-restart-baseline.json 并接管 N_AGENT_E2E_ISOLATION_MANIFEST
# （复核基线随重建重 derive，spec 第 2 节修订条款），原清单保留为重建前证据。
e2e_isolation_verify() {
  local manifest="$1" out="${2:-}" mode="${3:-}" rc=0
  # 基线文件解析：重建后重 derive 的基线快照存在时以其为比较基准（env 变量
  # 接管仅在单进程链内可见；子入口 preflight 会重导 N_AGENT_E2E_ISOLATION_
  # MANIFEST 指回原清单，跨进程以基线文件为准）。
  local baseline_file="${manifest%/*}/isolation-restart-baseline.json"
  if [ -f "$baseline_file" ]; then
    manifest="$baseline_file"
  fi
  if [ -z "$mode" ]; then
    case "$(basename "${out:-}")" in
      isolation-reverify.json|isolation-restart-reverify.json|isolation-restore-reverify.json)
        mode="rebuild-allowed" ;;
      *) mode="write-lock" ;;
    esac
  fi
  local -a verify_args=()
  if [ "$mode" != "rebuild-allowed" ]; then
    verify_args+=(--write-lock)
  fi
  if [ -n "$out" ]; then
    e2e_isolation_run verify "$manifest" \
      "${verify_args[@]+"${verify_args[@]}"}" > "$out" || rc=$?
  else
    e2e_isolation_run verify "$manifest" \
      "${verify_args[@]+"${verify_args[@]}"}" >/dev/null || rc=$?
  fi
  if [ "$rc" -ne 0 ]; then
    return "$rc"
  fi
  if [ "$mode" = "rebuild-allowed" ] && [ -n "$out" ] && [ -f "$out" ]; then
    local check_rc=0
    python3 -c '
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        data = json.load(fh)
except Exception:
    sys.exit(2)
sys.exit(0 if data.get("rebuild_evidence") else 1)
' "$out" || check_rc=$?
    if [ "$check_rc" -eq 0 ]; then
      local report_dir baseline guard_rc=0
      report_dir="${N_AGENT_E2E_REPORT_DIR:-${manifest%/*}}"
      baseline="$report_dir/isolation-restart-baseline.json"
      # guard 是第二次读取，禁止在两次采集之间接管外部替换的实例。
      # 候选清单通过身份比对后再原子替换，失败时保留原基线。
      local candidate self_dir
      self_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)" || return 2
      candidate="$(mktemp "$baseline.XXXXXX")" || return 2
      e2e_isolation_run guard "${N_AGENT_E2E_RUN_ID:-$(basename "$report_dir")}" \
        > "$candidate" || guard_rc=$?
      if [ "$guard_rc" -ne 0 ] || ! python3 - "$self_dir" "$manifest" "$out" "$candidate" "$baseline" <<'PYBASE'
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from e2e_isolation import verify_identity

previous, verified, candidate = (json.loads(Path(p).read_text()) for p in sys.argv[2:5])
check = verify_identity(previous, candidate)
if not check["matched"] or check["rebuild_evidence"] != verified["rebuild_evidence"]:
    sys.exit(2)
os.replace(sys.argv[4], sys.argv[5])
PYBASE
      then
        rm -f "$candidate"
        echo "e2e_isolation_verify: 重建后基线重 derive 失败(退出码 $guard_rc)，按失去所有权处理" >&2
        return 2
      fi
      export N_AGENT_E2E_ISOLATION_MANIFEST="$baseline"
    elif [ "$check_rc" -eq 2 ]; then
      echo "e2e_isolation_verify: 身份复核结果不可读，按失去所有权处理" >&2
      return 2
    fi
  fi
  return 0
}

e2e_environment() {
  local mode="$1" script="$2"
  shift 2
  case "$mode" in
    default|skill-evolution) ;;
    *) echo "Invalid E2E environment mode: $mode" >&2; return 2 ;;
  esac
  if [ -n "${N_AGENT_E2E_ENVIRONMENT:-}" ]; then
    [ "$N_AGENT_E2E_ENVIRONMENT" = "$mode" ] || {
      echo "Run skill-evolution cases in a separate E2E environment" >&2
      return 2
    }
    return 0
  fi
  bash "$(dirname "${BASH_SOURCE[0]}")/environment.sh" "$mode" "$script" "$@"
  exit $?
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  set -euo pipefail
  mode="$1"; script="$2"; shift 2
  root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
  # Resolve the deployment's existing Compose selection before adding ours;
  # compose config honors COMPOSE_FILE from the shell and docker/.env.
  original_files="$(cd "$root/docker" && docker compose config --environment | python3 -c '
import os, sys
from pathlib import Path
values = dict(line.rstrip("\n").split("=", 1) for line in sys.stdin if "=" in line)
selection = values.get("COMPOSE_FILE")
separator = values.get("COMPOSE_PATH_SEPARATOR", os.pathsep)
if selection:
    paths = selection.split(separator)
else:
    base = next(p for p in ("compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml") if Path(p).exists())
    paths = [base]
    stem = base.rsplit(".", 1)[0]
    override = next((p for p in (stem + ".override.yml", stem + ".override.yaml") if Path(p).exists()), None)
    if override:
        paths.append(override)
print(":".join(str(Path(p).resolve()) for p in paths))
')"
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/n-agent-e2e-env.XXXXXX")"
  enabled=false
  [ "$mode" != skill-evolution ] || enabled=true
  # An override (rather than a frozen compose config) lets OTel .env overlays
  # keep taking effect during its container recreations.
  printf '{"services":{"n-agent":{"environment":{"N_AGENT_SKILLS_BACKGROUND_REVIEW_ENABLED":"%s","N_AGENT_SKILLS_CURATOR_ENABLED":"false"}}}}\n' \
    "$enabled" > "$tmp/override.json"
  restore() {
    local result=$? restore_status=PASS
    trap - EXIT
    # 目标一致性校验：预检清单就绪时先复核当前资源身份；漂移说明目标可能
    # 已易手（含共享目标），不盲目 --force-recreate，登记遗留资源并判失败。
    if e2e_isolation_manifest_ready && \
       ! e2e_isolation_verify "$N_AGENT_E2E_ISOLATION_MANIFEST" \
           "${N_AGENT_E2E_ISOLATION_MANIFEST%/*}/isolation-leftover.json"; then
      echo "E2E environment: 资源身份与预检清单不一致，跳过 force-recreate 恢复并登记遗留资源" >&2
      restore_status=FAIL
      [ "$result" -ne 0 ] || result=1
    elif ! (cd "$root/docker" && COMPOSE_FILE="$original_files" \
      docker compose up -d --force-recreate --no-deps --wait n-agent); then
      echo "E2E environment: failed to restore original n-agent deployment" >&2
      restore_status=FAIL
      [ "$result" -ne 0 ] || result=1
    fi
    if [ -n "${N_AGENT_E2E_RESTORE_STATUS_FILE:-}" ]; then
      local status_tmp="${N_AGENT_E2E_RESTORE_STATUS_FILE}.tmp.$$"
      if ! (umask 077; printf '%s\n' "$restore_status" > "$status_tmp" &&
          mv "$status_tmp" "$N_AGENT_E2E_RESTORE_STATUS_FILE"); then
        result=1
      fi
    fi
    rm -rf "$tmp"
    exit "$result"
  }
  trap restore EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM HUP
  export COMPOSE_PATH_SEPARATOR=:
  export COMPOSE_FILE="$original_files:$tmp/override.json"
  export N_AGENT_E2E_ENVIRONMENT="$mode"
  # Never trust a rebuild marker inherited from outside this environment.
  export N_AGENT_E2E_REBUILT=0
  case "$(basename "$script")" in
    run.sh|conversations.sh|evaluation_reconciliation.sh) ;; # These entry points rebuild after validating args.
    *) (cd "$root/docker" && bash ./restart.sh)
       export N_AGENT_E2E_REBUILT=1
       # 启动后复核资源身份一致才放行业务写入；漂移即停写（预检清单就绪时）。
       # rebuild-allowed：本轮 own 重建允许实例 ID 变化，基线随重建重 derive
       # （T22 两段式身份，见 e2e_isolation_verify）。
       if e2e_isolation_manifest_ready && \
          ! e2e_isolation_verify "$N_AGENT_E2E_ISOLATION_MANIFEST" \
              "${N_AGENT_E2E_ISOLATION_MANIFEST%/*}/isolation-restart-reverify.json" \
              rebuild-allowed; then
         echo "E2E environment: 重启后资源身份与预检清单不一致，停止业务写入" >&2
         exit 2
       fi ;;
  esac
  bash "$script" "$@"
fi
