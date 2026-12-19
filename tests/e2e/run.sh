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
  all) CASE_SCRIPTS=("$SCRIPT_DIR/conversations.sh" "$SCRIPT_DIR/artifacts.sh" "$SCRIPT_DIR/otel_smoke.sh" "$SCRIPT_DIR/evaluation_e2e.sh") ;;
  all-with-evaluation) CASE_SCRIPTS=("$SCRIPT_DIR/conversations.sh" "$SCRIPT_DIR/artifacts.sh" "$SCRIPT_DIR/otel_smoke.sh" "$SCRIPT_DIR/evaluation_e2e.sh" "$SCRIPT_DIR/evaluation_reconciliation.sh") ;;
  artifacts) CASE_SCRIPTS=("$SCRIPT_DIR/artifacts.sh") ;;
  conversations) CASE_SCRIPTS=("$SCRIPT_DIR/conversations.sh") ;;
  otel-smoke) CASE_SCRIPTS=("$SCRIPT_DIR/otel_smoke.sh") ;;
  evaluation-e2e) CASE_SCRIPTS=("$SCRIPT_DIR/evaluation_e2e.sh") ;;
  evaluation-reconciliation) CASE_SCRIPTS=("$SCRIPT_DIR/evaluation_reconciliation.sh") ;;
  *)
    echo "usage: tests/e2e/run.sh [all|all-with-evaluation|conversations|artifacts|otel-smoke|evaluation-e2e|evaluation-reconciliation]" >&2
    exit 2
    ;;
esac

# Isolate autonomous skill evolution for this suite and every child/restart.
source "$(dirname "${BASH_SOURCE[0]}")/environment.sh"
e2e_environment default "$0" "$@"

(cd "$REPO_ROOT/docker" && ./restart.sh)
# 通知 conversations.sh 跳过重复重建（inspect 使用重建后的最新 Mounts）
export N_AGENT_E2E_REBUILT=1
# 单次运行收敛为单一目录（命名形如 20261218-235617-d4aceb：UTC+8 时间戳
# 精确到秒 + 6 位随机后缀）；套件日志与子报告全部嵌套其下，子套件经
# N_AGENT_E2E_REPORT_DIR 获知运行目录。
RUN_ID="$(bash "$SCRIPT_DIR/new_run_id.sh")"
REPORT_DIR="$REPO_ROOT/locals/e2e-reports/$RUN_ID"
mkdir -p "$REPORT_DIR"
export N_AGENT_E2E_REPORT_DIR="$REPORT_DIR"
REPORT_DIRS=()
result=0
for case_script in "${CASE_SCRIPTS[@]}"; do
  if [ "$(basename "$case_script")" = artifacts.sh ]; then
    CHECK_RUN_ID="management-checks-$(bash "$SCRIPT_DIR/new_run_id.sh")"
    CHECK_REPORT_DIR="$REPORT_DIR/$CHECK_RUN_ID"
    python3 "$SCRIPT_DIR/result_report.py" "$CHECK_REPORT_DIR" init-checks "$CHECK_RUN_ID" artifacts
    REPORT_DIRS+=("$CHECK_REPORT_DIR")
  fi
  case_result=0
  "$case_script" 2>&1 | tee "$REPORT_DIR/$(basename "$case_script").log" || case_result=$?
  if [ "$(basename "$case_script")" = artifacts.sh ]; then
    verdict=PASS
    [ "$case_result" -eq 0 ] || verdict=FAIL
    python3 "$SCRIPT_DIR/result_report.py" "$CHECK_REPORT_DIR" check artifacts "$verdict"
    python3 "$SCRIPT_DIR/result_report.py" "$CHECK_REPORT_DIR" finish "" "$case_result"
  else
    found_report=0
    while IFS= read -r child_dir; do
      # 子报告（Runner 在 Docker 内生成）的 basename 即运行目录内的子目录名；
      # 子套件把报告写进 N_AGENT_E2E_REPORT_DIR，映射时不再落报告根。
      child_report="$REPORT_DIR/$(basename "$child_dir")"
      if [ -f "$child_report/report.json" ]; then
        REPORT_DIRS+=("$child_report")
        found_report=1
      fi
    done < <(LC_ALL=C sed -n 's/^REPORT_DIR //p' "$REPORT_DIR/$(basename "$case_script").log")
    category=对话
    case "$(basename "$case_script")" in
      otel_smoke.sh) category=OTel ;;
      evaluation_e2e.sh|evaluation_reconciliation.sh) category=评估 ;;
    esac
    # 套件退出非零但已有子报告时不生成"套件执行或清理"行：该行不是测试
    # 用例，用例失败已由明细行承载（用户裁定 2026-12-20）；仅有子报告
    # 缺失时仍生成 missing 行，防止套件崩溃被静默吞掉。
    if [ "$found_report" -eq 0 ]; then
      [ "$case_result" -ne 0 ] || case_result=1
      missing_dir="$REPORT_DIR/$(basename "$case_script" .sh)-missing"
      python3 "$SCRIPT_DIR/result_report.py" "$missing_dir" missing "$RUN_ID" "$category" "$(basename "$case_script")" "$case_result"
      REPORT_DIRS+=("$missing_dir")
    fi
  fi
  if [ "$case_result" -ne 0 ]; then
    result="$case_result"
    break
  fi
done
python3 "$SCRIPT_DIR/result_report.py" "$REPORT_DIR" aggregate "$RUN_ID" "$result" "${REPORT_DIRS[@]}"
exit "$result"
