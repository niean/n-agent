#!/usr/bin/env bash
# 独立评估对账入口：仅本入口注入评估 B 类 env（共享账本、Langfuse、视觉与
# 任务终态开关），复用 conversations.sh 的会话回放与 Runner 的线上评估对账。
# 评估账本使用共享默认账本（与会话库一致，不按轮次隔离）；Judge 使用共享
# 部署配置，不覆盖；C 类配置由 Runner 结束时恢复。不纳入 run.sh all 核心
# 套件，按需触发。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd -P)"
DOCKER_DIR="$REPO_ROOT/docker"

# cleanup-only 仅清理历史 manifest，不注入评估 env，也不重建服务。
if [ "${1:-}" = "--cleanup-only" ]; then
  exec bash "$SCRIPT_DIR/conversations.sh" "$@"
fi

source "$SCRIPT_DIR/environment.sh"
# 写前阻断门接线（2026-12-24 整改轮 Important-1）：本轮实际写操作按
# SHARED_CONFIG_WRITE_KINDS 既有词汇声明——compose override 注入与重建=
# compose_override；Runner 评估对账 C 类配置注入与恢复（apply/restore_
# evaluation_config）=evaluation_config_restore。显式调用方旋钮优先
# （:= 只补缺省）；声明写种类而端点未核对/为空时 guard 写入前阻断
# （isolation_failure 非零退出）。
: "${N_AGENT_E2E_WRITE_KINDS:=compose_override,evaluation_config_restore}"
export N_AGENT_E2E_WRITE_KINDS
# 只读隔离预检：早于评估 env 注入、重建与首个外部写请求
e2e_isolation_preflight
e2e_environment default "$0" "$@"

# Langfuse 项目凭据（docker/langfuse/.env；值不回显）
LF_ENV_FILE="$DOCKER_DIR/langfuse/.env"
LF_PUBLIC_KEY=""
LF_SECRET_KEY=""
# pipefail 下 awk 读不存在的文件会带非零退出码杀死脚本，先判存在。
if [ -f "$LF_ENV_FILE" ]; then
  LF_PUBLIC_KEY="$(awk -F= '/^LANGFUSE_INIT_PROJECT_PUBLIC_KEY=/{print $2; exit}' "$LF_ENV_FILE" 2>/dev/null | tr -d '\r')"
  LF_SECRET_KEY="$(awk -F= '/^LANGFUSE_INIT_PROJECT_SECRET_KEY=/{print $2; exit}' "$LF_ENV_FILE" 2>/dev/null | tr -d '\r')"
fi
[ -n "$LF_PUBLIC_KEY" ] && [ -n "$LF_SECRET_KEY" ] || {
  echo "evaluation_reconciliation.sh: docker/langfuse/.env 缺少 LANGFUSE_INIT_PROJECT_*" >&2
  exit 1
}

# 共享账本：与共享会话库同生命周期（locals 可写），不按轮次隔离。
EVAL_LEDGER_PATH="locals/evaluations.db"
export N_AGENT_EVALUATION_LEDGER_PATH="$EVAL_LEDGER_PATH"
# 通过 conversations.sh 的通用白名单透传机制把账本路径传给容器内 Runner。
export N_AGENT_E2E_EXTRA_EXEC_ENV="${N_AGENT_E2E_EXTRA_EXEC_ENV:+$N_AGENT_E2E_EXTRA_EXEC_ENV }N_AGENT_EVALUATION_LEDGER_PATH"
# T12 子报告绑定：本入口经 conversations.sh 执行 Runner，子清单/报告的套件
# 身份必须是 evaluation_reconciliation（run.sh 绑定校验按登记套件名核对）。
export N_AGENT_E2E_SUITE_NAME="evaluation_reconciliation"

EVAL_OVERRIDE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/n-agent-eval-recon.XXXXXX")"
EVAL_OVERRIDE="$EVAL_OVERRIDE_DIR/override.json"
EVAL_LF_PK="$LF_PUBLIC_KEY" \
EVAL_LF_SK="$LF_SECRET_KEY" \
EVAL_LEDGER="$EVAL_LEDGER_PATH" \
python3 - > "$EVAL_OVERRIDE" <<'PY'
import json
import os

environment = {
    "N_AGENT_EVALUATION_ENABLED": "true",
    "N_AGENT_EVALUATION_CAPTURE_ENABLED": "true",
    "N_AGENT_EVALUATION_LEDGER_PATH": os.environ["EVAL_LEDGER"],
    "N_AGENT_EVALUATION_LANGFUSE_BASE_URL": "http://n-langfuse-web:3000",
    "N_AGENT_EVALUATION_LANGFUSE_PUBLIC_KEY": os.environ["EVAL_LF_PK"],
    "N_AGENT_EVALUATION_LANGFUSE_SECRET_KEY": os.environ["EVAL_LF_SK"],
    "N_AGENT_EVALUATION_LANGFUSE_PROJECT": "n-agent-local-project",
    "N_AGENT_EVALUATION_VISION_ENABLED": "true",
    "N_AGENT_EVALUATION_TASK_TERMINAL_ENABLED": "true",
}
print(json.dumps({"services": {"n-agent": {"environment": environment}}}))
PY
export COMPOSE_FILE="${COMPOSE_FILE:+$COMPOSE_FILE:}$EVAL_OVERRIDE"

# 退出恢复：移除本 override 后重建 n-agent，不残留评估 B 类 env
# （environment.sh 的外层恢复再用其 original_files 兜底）。
restore_evaluation_env() {
  local result=$?
  trap - EXIT
  # 从 COMPOSE_FILE 剥离本 override（兼容首/中/尾三种位置）。
  local restored="${COMPOSE_FILE%:"$EVAL_OVERRIDE"}"
  restored="${restored#"$EVAL_OVERRIDE":}"
  restored="${restored//:"$EVAL_OVERRIDE"/}"
  if [ "$restored" = "$EVAL_OVERRIDE" ]; then restored=""; fi
  # 清理恢复前再验资源身份；漂移时不盲目 force-recreate，登记遗留资源
  if e2e_isolation_manifest_ready && \
     ! e2e_isolation_verify "$N_AGENT_E2E_ISOLATION_MANIFEST" \
         "${N_AGENT_E2E_ISOLATION_MANIFEST%/*}/isolation-leftover.json"; then
    echo "evaluation_reconciliation.sh: 资源身份与预检清单不一致，跳过评估 env 恢复重建（遗留见 isolation-leftover.json）" >&2
    [ "$result" -ne 0 ] || result=1
  elif ! (cd "$DOCKER_DIR" && COMPOSE_FILE="$restored" \
      docker compose up -d --force-recreate --no-deps --wait n-agent >/dev/null 2>&1); then
    echo "evaluation_reconciliation.sh: 评估 env 恢复失败（部署残留评估 override）" >&2
    [ "$result" -ne 0 ] || result=1
  elif ! e2e_isolation_verify "$N_AGENT_E2E_ISOLATION_MANIFEST" \
      "${N_AGENT_E2E_ISOLATION_MANIFEST%/*}/isolation-restore-reverify.json"; then
    # 本轮受控恢复重建封口（T22 两段式身份）：随重建重 derive 基线，父入口
    # EXIT write-lock 复核随新基线放行；复核失败按失去所有权处理。
    echo "evaluation_reconciliation.sh: 恢复重建后基线重 derive 失败，按失去所有权处理" >&2
    [ "$result" -ne 0 ] || result=1
  fi
  rm -rf "$EVAL_OVERRIDE_DIR" 2>/dev/null || true
  exit "$result"
}
trap restore_evaluation_env EXIT

# run.sh 已重建服务时强制重建 n-agent 使评估 override 生效；否则交由
# conversations.sh 在参数校验后执行 restart（携带 override）。
if [ "${N_AGENT_E2E_REBUILT:-0}" = "1" ]; then
  (cd "$DOCKER_DIR" && docker compose up -d --force-recreate --no-deps --wait n-agent) \
    || { echo "evaluation_reconciliation.sh: 评估 env 注入 recreate 失败" >&2; exit 1; }
  # 重建后复核资源身份一致才放行业务写入（预检清单由入口预检生成）
  if ! e2e_isolation_verify "$N_AGENT_E2E_ISOLATION_MANIFEST" \
      "${N_AGENT_E2E_ISOLATION_MANIFEST%/*}/isolation-reverify.json"; then
    echo "evaluation_reconciliation.sh: 重建后资源身份与预检清单不一致，停止业务写入" >&2
    exit 2
  fi
fi

bash "$SCRIPT_DIR/conversations.sh" "$@"
