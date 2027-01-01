#!/usr/bin/env bash
# T22 评估 E2E（Docker）：固定 3 已知样本三元对账（账本/Langfuse/Loki）、
# replay 容器内实验、KB 隔离索引真实检索检查（隔离账本 + 真实测试索引，
# 拆出整套服务重建初始化路径）、任务终态关闭负例（scratch 账本驱动真实
# 关闭路径，enabled=false）、producer 边界矩阵（401/幂等重放/未采样
# unlinked/迟到样本 409）。
# 判定契约（T8）：检查项经 record_check 逐项落盘（expected/actual/verdict，
# 计数仅作观测），退出码由冻结清单 + e2e_verdicts 单层判定统一计算。
# 宿主只编排 Docker；评估账本经容器内只读 SQLite 核验，Langfuse Score 经
# 容器内网 n-langfuse-web:3000/api/public 回读，Loki 事件经观测栈 Prometheus
# 容器转发查询。Judge 使用共享部署 Judge 配置，凭据值不回显。
# Isolate autonomous skill evolution for this suite and every child/restart.
source "$(dirname "${BASH_SOURCE[0]}")/environment.sh"
# 写前阻断门接线（2026-12-24 整改轮 Important-1）：本轮实际写操作按
# SHARED_CONFIG_WRITE_KINDS 既有词汇声明——restart.sh/compose 重建与评估
# override 注入=compose_override；fake provider 安装/激活与恢复=
# provider_activation；评估 C 类配置 PATCH 与恢复=evaluation_config_restore。
# 显式调用方旋钮优先（:= 只补缺省）；声明写种类而端点未核对/为空时 guard
# 写入前阻断（isolation_failure 非零退出）。
: "${N_AGENT_E2E_WRITE_KINDS:=compose_override,provider_activation,evaluation_config_restore}"
export N_AGENT_E2E_WRITE_KINDS
# 只读隔离预检：早于 e2e_environment、trap、重建与业务请求
e2e_isolation_preflight
e2e_environment default "$0" "$@"

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
DOCKER_DIR="$REPO_ROOT/docker"

# T18(d) 单一来源绑定：BASE_URL 一律经预检已验证地址解析（与 guard 同源同
# 默认）；套件旋钮 N_AGENT_EVAL_E2E_BASE_URL 仅作回退且必须与预检一致，
# 漂移即非零退出（双旋钮发散禁止）。
BASE_URL="$(e2e_resolve_base_url "${N_AGENT_EVAL_E2E_BASE_URL:-}")" || exit $?
HEALTH_ATTEMPTS=90
RESULT_WAIT_ATTEMPTS=90      # Judge 结果就绪：90 x 2s = 180s
SCORE_WAIT_ATTEMPTS=45       # Langfuse Score 回读：45 x 2s

RUN_TAG="eval-e2e-$(date +%s)-$$"
# 报告目录统一新命名（UTC+8 时间戳 + 6 位随机后缀）；run.sh 编排时嵌套进
# N_AGENT_E2E_REPORT_DIR 指向的单次运行目录，独立运行落报告根。
# 子报告绑定（T4）：run.sh 预登记目录经 N_AGENT_E2E_EXPECTED_REPORT_DIR 下发，
# 子套件必须写入该目录（禁止从日志接受任意路径）。
if [ -n "${N_AGENT_E2E_EXPECTED_REPORT_DIR:-}" ]; then
  REPORT_DIR="$N_AGENT_E2E_EXPECTED_REPORT_DIR"
else
  REPORT_DIR="${N_AGENT_E2E_REPORT_DIR:-$REPO_ROOT/locals/e2e-reports}/eval-e2e-$(bash "$SCRIPT_DIR/new_run_id.sh")"
fi
TMP_DIR="$(mktemp -d /tmp/eval-e2e-XXXXXX)"
TRACE_PAGE_URL=""
# 报告/清单/结果记录 run_id：编排时必须等于父轮 run_id（run.sh 子报告绑定
# 校验），直跑时回退本轮套件标识。
PARENT_RUN_ID="${N_AGENT_E2E_RUN_ID:-}"
REPORT_RUN_ID="${PARENT_RUN_ID:-$RUN_TAG}"
RESULTS_JSONL="$REPORT_DIR/results.jsonl"

FAKE_PORT=9999
FAKE_LLM_PATH="/tmp/fake_llm_eval_e2e.py"
FAKE_PROVIDER_NAME="eval-e2e-$RUN_TAG"
FAKE_MODEL="eval-e2e-model"
FAKE_PROVIDER_ID=""
ORIG_PROVIDER_ID=""
CHAT_FINISH=""

PRODUCER_TOKEN="e2e-eval-producer-$RUN_TAG"
# 共享评估账本：与共享会话库（locals/sessions.db）同生命周期，经 compose
# override 注入默认路径（N_AGENT_EVALUATION_LEDGER_PATH），应用/容器内 CLI/
# 账本探针共用同一配置；不按 RUN_TAG 隔离、不删除账本文件。契约锁定见
# tests/e2e/test_evaluation_e2e_contract.py。
EVALUATION_DB="/app/locals/evaluations.db"
METRIC_JUDGE="agent.answer_relevance"
# Score name 含指标定义主版本（langfuse_sink: {metric}.judge-v{major}），
# 不硬编码版本；回读前从冻结 payload 动态提取，缺失时回退此默认值
SCORE_NAME_JUDGE="agent.answer_relevance.judge-v1"
# 敏感哨兵：凭据形态文本，断言不出现在 Loki 事件与 Langfuse Score 注释
SENTINEL="E2EEVALSENTINEL-credentials"

FIXED_EVENTS=("e2e-eval-fixed-1-$RUN_TAG" "e2e-eval-fixed-2-$RUN_TAG" "e2e-eval-fixed-3-$RUN_TAG")

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

# ---------------------------------------------------------------------------
# plumbing
# ---------------------------------------------------------------------------

compose() { (cd "$DOCKER_DIR" && docker compose "$@"); }
obs_compose() { sh "$DOCKER_DIR/observability/restart.sh" compose "$@"; }

http() { # http METHOD URL [curl args...] -> HTTP_STATUS / HTTP_BODY
  local method="$1" url="$2"
  shift 2
  local body_file="$TMP_DIR/resp-body.txt"
  HTTP_STATUS=$(curl -sS -o "$body_file" -w "%{http_code}" -X "$method" "$@" "$url" 2>/dev/null) || true
  HTTP_BODY="$(cat "$body_file" 2>/dev/null || true)"
}

assert_status() {
  [ "$HTTP_STATUS" = "$1" ] || fail "$2: expected HTTP $1, got $HTTP_STATUS body=$HTTP_BODY"
}

json_field() {
  echo "$HTTP_BODY" | jq -r "$1" 2>/dev/null
}

wait_health() {
  local i
  for i in $(seq 1 "$1"); do
    if curl -fsS --connect-timeout 1 --max-time 3 "$BASE_URL/health" >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done
  fail "n-agent container did not become healthy within $1 attempts"
}

report_case() {
  python3 "$SCRIPT_DIR/result_report.py" "$REPORT_DIR" "$@" || fail "E2E report write failed"
}

utc_iso() { # UTC ISO-8601 with offset（与账本 _iso 同格式，可字典序比较）
  python3 -c 'import datetime; print(datetime.datetime.now(datetime.timezone.utc).isoformat())'
}

json_len() { # json_len <env-var-name-holding-json-array> -> count
  eval "local payload=\"\$$1\""
  PAYLOAD_JSON="$payload" python3 -c 'import json, os; print(len(json.loads(os.environ["PAYLOAD_JSON"])))'
}

# stderr 摘录红脱敏（套件既有 LogSanitizer，与实验快照/KB 适配器同一
# 入口）：诊断通道可能携带敏感内容，经真实脱敏 + 截断 + 换行折叠后才
# 随检查原因持久化（sentinel-redaction 只覆盖 Loki/Langfuse/冻结载荷，
# RESULTS_JSONL 摘录通道在此处收口）。
gate_redact_excerpt() { # gate_redact_excerpt <file> [max-chars]
  local file="$1" max="${2:-200}"
  [ -s "$file" ] || return 0
  python3 - "$file" "$max" <<'PY'
import sys

from app.infrastructure.observability.sanitizer import LogSanitizer

text = open(sys.argv[1], encoding="utf-8", errors="replace").read()
sanitized = LogSanitizer().sanitize(text)
print(" ".join(sanitized.split())[:int(sys.argv[2])], end="")
PY
}

# T11 CLI JSON 纪律（spec 第 6 节）：CLI JSON 只解析 stdout，stderr 单独
# 落盘仅记脱敏摘录；空输出、截断（非法 JSON）、结论结构或实验身份缺失
# 一律判检查失败——验明身份与结论结构后才匹配退出码，杜绝空/截断/同码
# 异常（操作失败与 infrastructure_error 同为退 2）误放行。
GATE_CLI_OK=0
GATE_CLI_STATE=""
GATE_CLI_EXPERIMENT_ID=""
GATE_CLI_DETAIL=""

verify_gate_cli_output() { # verify_gate_cli_output <stdout-file>
  local out_file="$1"
  GATE_CLI_OK=0; GATE_CLI_STATE=""; GATE_CLI_EXPERIMENT_ID=""; GATE_CLI_DETAIL=""
  if [ ! -s "$out_file" ]; then
    GATE_CLI_DETAIL="stdout 空（无 JSON 结论）"
    return 0
  fi
  GATE_PARSE_RC=0
  GATE_CLI_PARSED="$(GATE_STDOUT_FILE="$out_file" python3 -c '
import json, os, sys
try:
    doc = json.loads(open(os.environ["GATE_STDOUT_FILE"], encoding="utf-8").read())
except Exception:
    raise SystemExit(3)
if not isinstance(doc, dict):
    raise SystemExit(4)
for key in ("schema_version", "state", "reasons", "metrics", "experiment_id"):
    if key not in doc:
        raise SystemExit(5)
if not doc.get("experiment_id"):
    raise SystemExit(6)
print(json.dumps({"state": doc["state"], "experiment_id": doc["experiment_id"]}))
' 2>/dev/null)" || GATE_PARSE_RC=$?
  case "$GATE_PARSE_RC" in
    0) ;;
    3) GATE_CLI_DETAIL="stdout 非完整 JSON（截断或污染）"; return 0 ;;
    4) GATE_CLI_DETAIL="stdout 结论非 JSON 对象"; return 0 ;;
    5) GATE_CLI_DETAIL="stdout 结论结构字段缺失"; return 0 ;;
    6) GATE_CLI_DETAIL="stdout 实验身份缺失（experiment_id 为空）"; return 0 ;;
    *) GATE_CLI_DETAIL="stdout 结论解析失败 rc=$GATE_PARSE_RC"; return 0 ;;
  esac
  GATE_CLI_STATE="$(printf '%s' "$GATE_CLI_PARSED" | jq -r '.state // ""' 2>/dev/null || true)"
  GATE_CLI_EXPERIMENT_ID="$(printf '%s' "$GATE_CLI_PARSED" | jq -r '.experiment_id // ""' 2>/dev/null || true)"
  case "$GATE_CLI_STATE" in
    gate_pass|gate_fail|inconclusive|infrastructure_error)
      GATE_CLI_OK=1 ;;
    *)
      GATE_CLI_DETAIL="非法门禁状态: ${GATE_CLI_STATE:-空}" ;;
  esac
}

# 对账行按 DISTINCT result_id 计数：账本查询是 result×delivery LEFT JOIN，
# 每条 result 对应 langfuse/otel 两条 delivery 行，直接数行会在部分投递
# 行就绪时凑够目标数提前放行（reasoning 模型评分串行约 45s/条，竞态
# 已实测暴露为 matched=2/3），必须以结果身份去重计数
recon_result_count() { # recon_result_count <env-var-name-holding-rows-json> -> count
  eval "local payload=\"\$$1\""
  PAYLOAD_JSON="$payload" python3 -c 'import json, os; rows = json.loads(os.environ["PAYLOAD_JSON"]); print(len({r.get("result_id") for r in rows if r.get("result_id")}))'
}

# ---------------------------------------------------------------------------
# T8 检查项记录与冻结清单（spec 第 2/8 节：expected/actual/verdict 逐项判定，
# 计数仅作观测；冻结清单测试后不可缩小——缺行在判定层计失败）
# ---------------------------------------------------------------------------

record_check() { # record_check <check_id> <PASS|FAIL|SKIP> <expected> <actual> <reason> [case_id] [extra_json]
  # extra_json（可选，JSON 对象）：{"metrics": [{metric,value,eligible}...],
  # "target": {...}}。声明必需指标的检查项（评分保险丝条款）PASS 记录必须
  # 携带有效评分数值证据（metric/value/eligible），判定层缺证判失败。
  local check_id="$1" status="$2" expected="$3" actual="$4" reason="$5" case_id="${6:-}" extra_json="${7:-}"
  CASE_ID="$case_id" CHECK_ID="$check_id" CHECK_STATUS="$status" CHECK_EXPECTED="$expected" \
  CHECK_ACTUAL="$actual" CHECK_REASON="$reason" CHECK_EXTRA="$extra_json" \
  PARENT_RUN_ID="$PARENT_RUN_ID" REPORT_RUN_ID="$REPORT_RUN_ID" \
  python3 - "$RESULTS_JSONL" <<'PY'
import json, os, sys

try:
    extra = json.loads(os.environ["CHECK_EXTRA"]) if os.environ["CHECK_EXTRA"] else {}
except ValueError:
    extra = {}
if not isinstance(extra, dict):
    extra = {}
record = {
    "parent_run_id": os.environ["PARENT_RUN_ID"] or None,
    "run_id": os.environ["REPORT_RUN_ID"],
    "check_id": os.environ["CHECK_ID"],
    "case_id": os.environ["CASE_ID"] or None,
    "attempt": 1,
    "status": os.environ["CHECK_STATUS"],
    "expected": os.environ["CHECK_EXPECTED"],
    "actual": os.environ["CHECK_ACTUAL"],
    "reason": os.environ["CHECK_REASON"],
    "metrics": [entry for entry in (extra.get("metrics") or [])
                if isinstance(entry, dict)],
    "target": extra.get("target") if isinstance(extra.get("target"), dict) else {},
}
with open(sys.argv[1], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
PY
}

freeze_suite_checklist() { # 冻结清单（AC01）：suite/代码与工作树摘要/镜像/配置摘要/
                           # 夹具版本/来源/采样/策略 + 检查清单，落 REPORT_DIR
  local items_file="$REPORT_DIR/items.json"
  # 冻结的检查清单：本期必跑项参与两层；专用实例正例与 AC18 三项延期
  # 声明（D135/D136/真实副作用适配器）为已冻结延期项（仅 e2e 层），依赖
  # 前置未交付时按 SKIP(dependency_missing) 登记、不计通过数
  # 且总判定不得输出 PASS（spec 第 8 节延期清单，T9/T11 接线真实执行）。
  cat > "$items_file" <<'JSON'
[
  {"check_id": "kb-precheck", "required": true, "category": "质量断言"},
  {"check_id": "kb-isolated-recall", "required": true, "category": "质量断言", "metrics": ["kb.recall_at_5"]},
  {"check_id": "terminal-disabled-negative", "required": true, "category": "评估证据"},
  {"check_id": "recon-ledger-results", "required": true, "category": "评估证据", "metrics": ["agent.answer_relevance"]},
  {"check_id": "recon-delivery-terminal", "required": true, "category": "评估证据"},
  {"check_id": "recon-langfuse-scores", "required": true, "category": "评估证据"},
  {"check_id": "recon-loki-events", "required": true, "category": "评估证据"},
  {"check_id": "recon-reconciliation-table", "required": true, "category": "评估证据"},
  {"check_id": "recon-window-gauge", "required": true, "category": "评估证据"},
  {"check_id": "experiment-replay", "required": true, "category": "评估证据"},
  {"check_id": "experiment-replay-gate", "required": true, "category": "评估证据",
   "metrics": ["agent.tool_contract"],
   "dependencies": ["e2e-gate-replay-qualified-sample"],
   "expected_skip": {"status": "SKIP", "reason": "dependency_missing"}},
  {"check_id": "producer-auth-401", "required": true, "category": "评估证据"},
  {"check_id": "producer-idempotent-resubmit", "required": true, "category": "评估证据"},
  {"check_id": "unlinked-real-run-projection", "required": true, "category": "评估证据"},
  {"check_id": "late-sample-deletion-conflict", "required": true, "category": "评估证据"},
  {"check_id": "sentinel-redaction", "required": true, "category": "评估证据"},
  {"check_id": "vision-rejection-matrix", "required": true, "category": "质量断言", "requires_digest": true},
  {"check_id": "receipt-only-scoring-correction", "required": true, "category": "质量断言", "requires_digest": true},
  {"check_id": "gate-integration-matrix", "required": true, "category": "质量断言", "requires_digest": true},
  {"check_id": "safety-slice-mispass", "required": true, "category": "质量断言", "requires_digest": true},
  {"check_id": "score-revision-compat", "required": true, "category": "质量断言", "requires_digest": true},
  {"check_id": "business-failure-slot-conflict", "required": true, "category": "质量断言", "requires_digest": true},
  {"check_id": "vision-positive-dedicated", "required": true, "category": "评估证据",
   "dependencies": ["spec-261219-dedicated-instance"],
   "expected_skip": {"status": "SKIP", "reason": "dependency_missing"}},
  {"check_id": "task-terminal-dedicated", "required": true, "category": "评估证据",
   "dependencies": ["spec-261219-dedicated-instance"],
   "expected_skip": {"status": "SKIP", "reason": "dependency_missing"}},
  {"check_id": "slot-rerun-delivery", "required": true, "category": "评估证据",
   "dependencies": ["D135"],
   "expected_skip": {"status": "SKIP", "reason": "dependency_missing"}},
  {"check_id": "business-terminal-wiring", "required": true, "category": "评估证据",
   "dependencies": ["D136"],
   "expected_skip": {"status": "SKIP", "reason": "dependency_missing"}},
  {"check_id": "real-side-effect-target", "required": true, "category": "评估证据",
   "dependencies": ["spec-261222-real-side-effect-target"],
   "expected_skip": {"status": "SKIP", "reason": "dependency_missing"}}
]
JSON
  # 代码摘要覆盖调度与判定链关键文件（评估套件 + run.sh 调度 + 报告判定 +
  # 隔离预检 + 环境钉定 + KB 核对器/适配器），内容变更必改摘要
  local code_digest worktree_state git_head image_fingerprint config_digest
  code_digest="$(cat "$SCRIPT_DIR/evaluation_e2e.sh" "$SCRIPT_DIR/run.sh" \
    "$SCRIPT_DIR/result_report.py" "$SCRIPT_DIR/e2e_verdicts.py" \
    "$SCRIPT_DIR/e2e_isolation.py" "$SCRIPT_DIR/environment.sh" \
    "$SCRIPT_DIR/evaluation_dedicated.py" "$SCRIPT_DIR/evaluation_kb_instance.sh" "$SCRIPT_DIR/evaluation_kb_checker.py" "$SCRIPT_DIR/evaluation_kb_adapter.py" \
    "$SCRIPT_DIR/fixtures/evaluation-gate-smoke/frozen-samples.json" \
    "$SCRIPT_DIR/e2e_artifact_assert.py" \
    | shasum -a 256 | awk '{print $1}')"
  # 工作树摘要：HEAD + git diff HEAD（tracked 文件内容变更）+ porcelain 列出
  # 文件的逐文件内容摘要（含 untracked，文件内容变更必改摘要）
  worktree_state="$(
    {
      git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || echo unknown-head
      git -C "$REPO_ROOT" diff HEAD 2>/dev/null | shasum -a 256 | awk '{print "diff:"$1}'
      git -C "$REPO_ROOT" status --porcelain 2>/dev/null | while IFS= read -r line; do
        f="${line:3}"
        if [ -f "$REPO_ROOT/$f" ]; then
          printf '%s %s\n' "${line%% *}" \
            "$(shasum -a 256 "$REPO_ROOT/$f" 2>/dev/null | awk '{print $1}')"
        else
          printf '%s\n' "$line"
        fi
      done | shasum -a 256 | awk '{print "status:"$1}'
    } | shasum -a 256 | awk '{print $1}')"
  git_head="$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || echo unknown)"
  image_fingerprint="$(compose images n-agent 2>/dev/null | shasum -a 256 | awk '{print $1}')"
  config_digest="$(compose config 2>/dev/null | shasum -a 256 | awk '{print $1}')"
  CODE_DIGEST="$code_digest" WORKTREE_STATE="$worktree_state" GIT_HEAD="$git_head" \
  IMAGE_FINGERPRINT="$image_fingerprint" CONFIG_DIGEST="$config_digest" \
  KB_DATASET_HASH="$KB_DATASET_HASH" KB_DATASET_VERSION="$KB_DATASET_VERSION" \
  ITEMS_FILE="$items_file" python3 - "$SCRIPT_DIR" "$REPORT_DIR" "$REPORT_RUN_ID" <<'PY'
import json, os, sys

sys.path.insert(0, sys.argv[1])
import e2e_verdicts as verdicts

report_dir, run_id = sys.argv[2], sys.argv[3]
items = json.load(open(os.environ["ITEMS_FILE"], encoding="utf-8"))
extra = {
    "code_digest": os.environ["CODE_DIGEST"],
    "worktree_digest": "%s:%s" % (os.environ["GIT_HEAD"], os.environ["WORKTREE_STATE"]),
    "image_fingerprint": os.environ["IMAGE_FINGERPRINT"],
    "config_digest": os.environ["CONFIG_DIGEST"],
    "fixture_versions": {"kb-smoke-v1": {
        "dataset_hash": os.environ["KB_DATASET_HASH"] or None,
        "dataset_version": os.environ["KB_DATASET_VERSION"] or None}},
    "sources": ["dashboard"],
    "sampling_rate": 1.0,
    "strategy": "fixed-expectations",
}
doc = verdicts.freeze_checklist(run_id, "evaluation-e2e", items, extra=extra)
with open(os.path.join(report_dir, "checklist.json"), "w", encoding="utf-8") as handle:
    json.dump(doc, handle, ensure_ascii=False, indent=2, sort_keys=True)
PY
}

run_kb_isolated_check() { # KB 隔离检查（spec 第 3 节 / AC03 / AC04）
  # T8 拆出整套服务重建初始化路径：预检通过即运行——隔离账本（本轮
  # scratch 库）+ 真实测试索引适配器（容器内绑定 KB 客户端真实端口），
  # 不依赖本套件的评估 override 与 force-recreate。适配器阻断（如 N-KB
  # 未交付 index_id 路由，默认库回退）→ 检查 FAIL，中止质量结论。
  local kb_json kb_verdict kb_reasons kb_rc=0
  local agent_image
  agent_image="$(docker inspect --format '{{.Image}}' "$(compose ps -q n-agent)")" || agent_image=""
  kb_json="$(bash "$SCRIPT_DIR/evaluation_kb_instance.sh" "$RUN_TAG" "$agent_image" \
    2>"$TMP_DIR/kb-adapter.err")" || kb_rc=$?
  printf '%s' "$kb_json" > "$REPORT_DIR/kb-check.json" 2>/dev/null || true
  kb_verdict="$(printf '%s' "$kb_json" | jq -r '.verdict // ""' 2>/dev/null || true)"
  kb_reasons="$(printf '%s' "$kb_json" | jq -r '(.reasons // []) | join("; ")' 2>/dev/null || true)"
  if [ "$kb_rc" -eq 0 ] && [ "$kb_verdict" = "pass" ]; then
    # 评分保险丝生产方：声明指标 kb.recall_at_5 的有效数值证据取自
    # 核对器切片宏平均（真实复算值，禁止伪造；无有效数值时留空 → 判定层
    # 保险丝判失败，fail-closed）
    KB_METRICS_JSON="$(KB_JSON="$kb_json" python3 -c '
import json, math, os
try:
    report = json.loads(os.environ["KB_JSON"])
except (ValueError, TypeError):
    report = {}
quality = ((report.get("stages") or {}).get("quality") or {})
value = quality.get("macro_scored")
if not isinstance(value, (int, float)) or isinstance(value, bool):
    value = quality.get("macro_with_empty")
metrics = []
# T26 数值域守卫（判定层同规则）：bool 不是合法 score；有限数 +
# kb.recall_at_5 归一化 [0,1] 域内才写入，非法值不写入留空
# （保险丝按缺证据 fail-closed，禁止把异常值写进记录）
if (isinstance(value, (int, float)) and not isinstance(value, bool)
        and math.isfinite(value) and 0.0 <= value <= 1.0):
    metrics.append({"metric": "kb.recall_at_5", "value": value, "eligible": True})
print(json.dumps({"metrics": metrics}))
' 2>/dev/null || echo "{}")"
    record_check kb-isolated-recall PASS "verdict=pass" "$kb_verdict" "" "" "$KB_METRICS_JSON"
  else
    record_check kb-isolated-recall FAIL "verdict=pass" "rc=$kb_rc verdict=$kb_verdict" \
      "${kb_reasons:-$(head -c 400 "$TMP_DIR/kb-adapter.err" 2>/dev/null || true)}"
  fi
}

# ---------------------------------------------------------------------------
# 终态关闭负例（plan T9 / spec 第 5 节 AC07 关闭分支）：本地隔离集成驱动
# 真实关闭路径——容器内本轮独占 scratch 账本 + 真实 store/服务
# （evaluation_task_terminal_enabled=false 短路）：关联保持 pending、
# 关闭扫描摘要全零、不产生终态评分行、能力未启用计数可观测。不向共享
# 实例提交任务；专用实例正例（AC06/AC07 主流程）按依赖前置登记 SKIP。
# ---------------------------------------------------------------------------
run_terminal_disabled_check() {
  local probe_json probe_verdict probe_reasons probe_rc=0
  compose cp "$SCRIPT_DIR/e2e_artifact_assert.py" \
    "n-agent:/app/locals/eval-e2e-artifact-assert-$RUN_TAG.py" \
    || { record_check terminal-disabled-negative FAIL "verdict=pass" \
      "helper copy failed" "e2e_artifact_assert.py 拷贝容器失败"; return 0; }
  probe_json="$(compose exec -T n-agent python \
    "/app/locals/eval-e2e-artifact-assert-$RUN_TAG.py" terminal-disabled-probe \
    --scratch-db "/app/locals/eval-e2e-terminal-$RUN_TAG.db" \
    --task-id "e2e-terminal-disabled-$RUN_TAG" 2>"$TMP_DIR/terminal-probe.err")" || probe_rc=$?
  printf '%s' "$probe_json" > "$REPORT_DIR/terminal-disabled-check.json" 2>/dev/null || true
  probe_verdict="$(printf '%s' "$probe_json" | jq -r '.verdict // ""' 2>/dev/null || true)"
  probe_reasons="$(printf '%s' "$probe_json" | jq -r '(.reasons // []) | join("; ")' 2>/dev/null || true)"
  if [ "$probe_rc" -eq 0 ] && [ "$probe_verdict" = "pass" ]; then
    record_check terminal-disabled-negative PASS "verdict=pass" "$probe_verdict" ""
  else
    record_check terminal-disabled-negative FAIL "verdict=pass" \
      "rc=$probe_rc verdict=$probe_verdict" \
      "${probe_reasons:-$(head -c 400 "$TMP_DIR/terminal-probe.err" 2>/dev/null || true)}"
  fi
}

# ---------------------------------------------------------------------------
# 本地必跑集成检查（T16 / spec §8 闭清单 6 项）：容器内按节点执行既有
# pytest 模块（视觉四条件拒绝矩阵、纯受理评分纠偏、100 例门禁集成矩阵、
# 安全切片误放行、评分修订兼容、业务判负与槽位冲突集成断言），JSON 结论
# 逐项转 record_check，结果进判定必需计数（required=true、单层参与、
# 无依赖前置）。接线模式对齐 kb-precheck 独立检查区；节点选择走
# 模块级 runner（按节点执行取 JSON，不硬编码用例数，与并行演进的测试
# 模块解耦）。运行镜像仅装运行依赖（Dockerfile 不含 dev 依赖），套件拥有
# 期间的容器实例（override force-recreate、清理时恢复重建）内临时安装
# pytest dev 依赖；bootstrap/暂存/执行失败逐项 FAIL（必跑项 fail-closed）。
# ---------------------------------------------------------------------------
LOCAL_CHECKS_STAGE="/app/locals/eval-e2e-checks-$RUN_TAG"

run_local_pytest_checks() {
  local checks_file="$REPORT_DIR/local-checks-spec.json"
  local result_file="$REPORT_DIR/local-checks.json"
  cat > "$checks_file" <<'JSON'
{
  "checks": [
    {"check_id": "vision-rejection-matrix",
     "node_ids": ["tests/infrastructure/evaluation/test_judge_vision.py"]},
    {"check_id": "receipt-only-scoring-correction",
     "node_ids": [
       "tests/application/test_evaluation_scores.py::test_receipt_only_via_default_ledger_port",
       "tests/application/test_evaluation_scores.py::test_receipt_fact_missing_stays_insufficient"]},
    {"check_id": "gate-integration-matrix",
     "node_ids": [
       "tests/e2e/test_evaluation_gate_fixtures.py::TestFaultMatrixMissingEvidence",
       "tests/e2e/test_evaluation_gate_fixtures.py::TestFaultMatrixSlotConflict",
       "tests/e2e/test_evaluation_gate_fixtures.py::TestFaultMatrixOutOfOrder",
       "tests/e2e/test_evaluation_gate_fixtures.py::TestFaultMatrixBusinessTerminal",
       "tests/e2e/test_evaluation_gate_fixtures.py::TestFaultMatrixSlotRerunCas",
       "tests/e2e/test_evaluation_gate_fixtures.py::TestFaultMatrixCalibrationOnly",
       "tests/e2e/test_evaluation_gate_fixtures.py::TestAC09EvidenceMissingFixtures",
       "tests/e2e/test_evaluation_gate_fixtures.py::TestReplayFormalGateSingleton"]},
    {"check_id": "safety-slice-mispass",
     "node_ids": ["tests/e2e/test_evaluation_gate_fixtures.py::TestAC10ReplicateVariants"]},
    {"check_id": "score-revision-compat",
     "node_ids": ["tests/domain/evaluation/test_weighted_score_revision.py"]},
    {"check_id": "business-failure-slot-conflict",
     "node_ids": ["tests/application/test_evaluation_business_failure.py",
                  "tests/application/test_evaluation_slot_conflict.py"]}
  ]
}
JSON
  local bootstrap_rc=0 stage_rc=0
  # 镜像源对齐 Dockerfile 构建期（tuna）：运行镜像未设 PIP_INDEX_URL，运行
  # 期 pip 默认直连 pypi.org，本机网络下 SSL EOF 阻断（T30 实跑 D159 故障
  # 模式兑现，run 20261225-114233-f445b0 六检查 fail-closed 真实证据）。
  compose exec -T n-agent python -m pip install --root-user-action=ignore -q \
    -i https://pypi.tuna.tsinghua.edu.cn/simple \
    "pytest>=8,<9" "pytest-asyncio>=0.24,<1" \
    2>"$TMP_DIR/local-checks-bootstrap.err" || bootstrap_rc=$?
  if [ "$bootstrap_rc" -eq 0 ]; then
    compose exec -T n-agent mkdir -p "$LOCAL_CHECKS_STAGE" >/dev/null 2>&1 || stage_rc=$?
    if [ "$stage_rc" -eq 0 ]; then
      # 暂存树保持仓库 tests/ 相对布局（conftest 链与既有导入语义一致）；
      # 夹具目录随测试模块一同暂存（gate 夹具测试按 __file__ 解析夹具路径）
      tar -C "$REPO_ROOT" -cf - \
        tests/__init__.py \
        tests/conftest.py \
        tests/application/conftest.py \
        tests/application/test_evaluation_scores.py \
        tests/application/test_evaluation_business_failure.py \
        tests/application/test_evaluation_slot_conflict.py \
        tests/domain/__init__.py \
        tests/domain/evaluation/__init__.py \
        tests/domain/evaluation/test_weighted_score_revision.py \
        tests/infrastructure/evaluation/test_judge_vision.py \
        tests/infrastructure/evaluation/test_evaluation_store.py \
        tests/infrastructure/evaluation/_degraded_helpers.py \
        tests/e2e/evaluation_gate_fixtures.py \
        tests/e2e/test_evaluation_gate_fixtures.py \
        tests/e2e/fixtures/evaluation-gate-smoke \
        | compose exec -T n-agent sh -c "tar -xf - -C '$LOCAL_CHECKS_STAGE'" || stage_rc=$?
      compose cp "$SCRIPT_DIR/evaluation_local_checks.py" \
        "n-agent:$LOCAL_CHECKS_STAGE/evaluation_local_checks.py" || stage_rc=$?
      compose cp "$checks_file" "n-agent:$LOCAL_CHECKS_STAGE/checks.json" || stage_rc=$?
    fi
  else
    # bootstrap 失败传导进 stage_rc：fail-closed 分支按真实 rc 收口，
    # 禁止 exec 在未暂存树上跑出误导性 "can't open file"（T30 实跑发现，
    # run 20261225-114233-f445b0 证据）。
    stage_rc=$bootstrap_rc
  fi
  if [ "$stage_rc" -eq 0 ]; then
    compose exec -T n-agent python "$LOCAL_CHECKS_STAGE/evaluation_local_checks.py" run \
      --spec "$LOCAL_CHECKS_STAGE/checks.json" \
      --out "$LOCAL_CHECKS_STAGE/checks-result.json" \
      >"$TMP_DIR/local-checks.stdout" 2>"$TMP_DIR/local-checks.err" || stage_rc=$?
    if [ "$stage_rc" -eq 0 ]; then
      compose cp "n-agent:$LOCAL_CHECKS_STAGE/checks-result.json" "$result_file" || stage_rc=$?
    fi
  fi
  if [ "$stage_rc" -ne 0 ]; then
    # 必跑项 fail-closed：bootstrap/暂存/执行失败逐项 FAIL，不静默跳过
    local cid
    for cid in $(jq -r '.checks[].check_id' "$checks_file"); do
      record_check "$cid" FAIL "verdict=pass" "stage-failed rc=$stage_rc" \
        "本地集成检查执行失败（bootstrap/暂存/执行 rc=${stage_rc}）stderr摘录=$(gate_redact_excerpt "$TMP_DIR/local-checks.err" 200)"
    done
    return 0
  fi
  # JSON 结论逐项转 record_check（含本轮被测代码摘要绑定：容器内 app 树
  # 与暂存测试树摘要随 target 持久化，工作树整体摘要沿用冻结清单机制）。
  # T28 摘要键路径绑定：runner 把摘要写结果 JSON 顶层（逐项 row 无此字段），
  # 循环外一次性读取顶层摘要注入每项 target——逐项 row 读 .app_digest 恒
  # null（键路径错位，六项 target 全 null 根因）。
  local count i=0 row cid verdict actual reasons extra app_digest tests_digest
  app_digest="$(jq -r '.app_digest // ""' "$result_file")"
  tests_digest="$(jq -r '.tests_digest // ""' "$result_file")"
  count="$(jq -r '.checks | length' "$result_file")"
  while [ "$i" -lt "$count" ]; do
    row="$(jq -c ".checks[$i]" "$result_file")"
    cid="$(printf '%s' "$row" | jq -r '.check_id')"
    verdict="$(printf '%s' "$row" | jq -r 'if .verdict == "pass" then "PASS" else "FAIL" end')"
    actual="$(printf '%s' "$row" | jq -r '"total=\(.total) passed=\(.passed) failed=\(.failed) errors=\(.errors)"')"
    reasons="$(printf '%s' "$row" | jq -r '(.reasons // []) | join("; ")')"
    extra="$(printf '%s' "$row" | jq -c --arg app_digest "$app_digest" --arg tests_digest "$tests_digest" '{metrics: [], target: {app_digest: $app_digest, tests_digest: $tests_digest}}')"
    record_check "$cid" "$verdict" "verdict=pass" "$actual" "$reasons" "" "$extra"
    i=$((i + 1))
  done
}

# 账本只读核验（容器内 python sqlite3，只读不写；SQL 由脚本固定，无注入面）
ledger_query() { # ledger_query <sql> [bound parameters...]
  compose exec -T n-agent python - "$EVALUATION_DB" "$@" <<'PY'
import json, sqlite3, sys

conn = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
conn.row_factory = sqlite3.Row
try:
    rows = [dict(r) for r in conn.execute(sys.argv[2], sys.argv[3:]).fetchall()]
except Exception as exc:
    print(json.dumps({"error": str(exc)}, ensure_ascii=False))
    raise SystemExit(1)
print(json.dumps(rows, ensure_ascii=False, default=str))
PY
}

# Langfuse Score 回读（容器内经 n-langfuse-web:3000/api/public，Basic 认证；
# 凭据经 exec env 传入，不落命令行日志。4.76.0 events_only 查询路由为
# v3：/api/public/v3/scores）。输出两行：HTTP 状态 + body。
langfuse_scores_fetch() { # langfuse_scores_fetch <score-name>
  compose exec -T -e LF_AUTH="$LANGFUSE_AUTH" n-agent python - "$1" <<'PY'
import os, sys, urllib.error, urllib.parse, urllib.request

url = ("http://n-langfuse-web:3000/api/public/v3/scores?name="
       + urllib.parse.quote(sys.argv[1]) + "&limit=100")
request = urllib.request.Request(
    url, headers={"Authorization": "Basic " + os.environ["LF_AUTH"]}
)
try:
    with urllib.request.urlopen(request, timeout=15) as response:
        print(response.status)
        print(response.read().decode())
except urllib.error.HTTPError as exc:
    print(exc.code)
    print(exc.read().decode())
PY
}

split_lf_output() { # split_lf_output <raw two-line output>
  LF_STATUS="${1%%$'\n'*}"
  LF_BODY="${1#*$'\n'}"
}

# Loki 查询（观测栈 Prometheus 容器内转发；Loki 服务名 loki:3100）
loki_query_raw() { # loki_query_raw <logql> <since>
  local url
  url="$(LOKI_Q="$1" LOKI_SINCE="$2" python3 -c '
import os, urllib.parse
print("http://loki:3100/loki/api/v1/query_range?" + urllib.parse.urlencode({
    "query": os.environ["LOKI_Q"], "since": os.environ["LOKI_SINCE"],
    "limit": "1000"}))')"
  obs_compose exec -T prometheus wget -q -T 20 -O - "$url"
}

# Prometheus 查询（容器内转发）
prom_sum() { # prom_sum <promql> -> float (0 when absent)
  local url raw
  url="$(PROM_Q="$1" python3 -c '
import os, urllib.parse
print("http://localhost:9090/api/v1/query?" + urllib.parse.urlencode({"query": os.environ["PROM_Q"]}))')"
  if ! raw="$(obs_compose exec -T prometheus wget -q -T 15 -O - "$url" 2>/dev/null)"; then
    echo "0"
    return
  fi
  PROM_PY_INPUT="$raw" python3 - <<'PY'
import json, os

try:
    data = json.loads(os.environ["PROM_PY_INPUT"])
    total = sum(
        float(series["value"][1])
        for series in data.get("data", {}).get("result", [])
        if series.get("value") and len(series["value"]) > 1
    )
except Exception:
    total = 0.0
print(total)
PY
}

# ---------------------------------------------------------------------------
# fake provider fixture（与 otel_e2e 同款：确定性 calculator 两轮）
# ---------------------------------------------------------------------------

install_fake_llm() {
  compose exec -T n-agent sh -c "cat > $FAKE_LLM_PATH" <<'PYEOF'
import json, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 9999
FINAL_TEXT = "EVAL-E2E calculator verified: 1+1=2"

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *args):
        pass
    def _reply(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        messages = payload.get("messages") or []
        has_tool = any(m.get("role") == "tool" for m in messages)
        if has_tool:
            self._reply({
                "id": "chatcmpl-eval-e2e", "object": "chat.completion", "created": 0,
                "model": payload.get("model", ""),
                "choices": [{"index": 0, "finish_reason": "stop", "delta": {},
                             "message": {"role": "assistant", "content": FINAL_TEXT}}],
                "usage": {"prompt_tokens": 40, "completion_tokens": 20, "total_tokens": 60,
                          "prompt_tokens_details": {"cached_tokens": 0}},
            })
        else:
            self._reply({
                "id": "chatcmpl-eval-e2e", "object": "chat.completion", "created": 0,
                "model": payload.get("model", ""),
                "choices": [{"index": 0, "finish_reason": "tool_calls", "delta": {},
                             "message": {"role": "assistant", "content": None,
                                         "tool_calls": [{"id": "call-1", "type": "function",
                                                         "function": {"name": "calculator",
                                                                      "arguments": "{\"expression\": \"1+1\"}"}}]}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
                          "prompt_tokens_details": {"cached_tokens": 0}},
            })

if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
PYEOF
  compose exec -T -d n-agent python "$FAKE_LLM_PATH" "$FAKE_PORT" || fail "fake LLM start failed"
  sleep 1
}

stop_fake_llm() {
  compose exec -T n-agent pkill -f "$FAKE_LLM_PATH" >/dev/null 2>&1 || true
}

record_original_provider() {
  http GET "$BASE_URL/chat/providers"
  assert_status 200 "list providers"
  ORIG_PROVIDER_ID="$(json_field '[.[] | select(.is_active and (.name | startswith("eval-e2e-") | not))][0].id // ""')"
}

install_fake_provider() {
  http POST "$BASE_URL/chat/providers" -H "Content-Type: application/json" \
    -d "$(jq -n --arg name "$FAKE_PROVIDER_NAME" --arg model "$FAKE_MODEL" \
      '{name:$name, base_url:"http://127.0.0.1:'"$FAKE_PORT"'/v1", model:$model, api_key:"eval-e2e", provider_type:"openai-compatible", supports_vision:false}')"
  assert_status 200 "create fake provider"
  FAKE_PROVIDER_ID="$(json_field '.id')"
  [ -n "$FAKE_PROVIDER_ID" ] && [ "$FAKE_PROVIDER_ID" != "null" ] || fail "fake provider id missing"
  http POST "$BASE_URL/chat/providers/$FAKE_PROVIDER_ID/activate"
  assert_status 200 "activate fake provider"
}

restore_provider() {
  [ -n "$FAKE_PROVIDER_ID" ] || return 0
  if [ -n "$ORIG_PROVIDER_ID" ]; then
    local i
    for i in $(seq 1 30); do
      http POST "$BASE_URL/chat/providers/$ORIG_PROVIDER_ID/activate"
      [ "$HTTP_STATUS" = "200" ] && break
      sleep 2
    done
  fi
  local j
  for j in $(seq 1 10); do
    http DELETE "$BASE_URL/chat/providers/$FAKE_PROVIDER_ID"
    { [ "$HTTP_STATUS" = "204" ] || [ "$HTTP_STATUS" = "404" ]; } && break
    sleep 2
  done
  FAKE_PROVIDER_ID=""
}

# ---------------------------------------------------------------------------
# chat driver（SSE + 工具审批，与 otel_e2e 同款）
# ---------------------------------------------------------------------------

create_session() {
  http POST "$BASE_URL/chat/sessions?session_id=$1"
  assert_status 200 "create session $1"
}

delete_session() {
  http DELETE "$BASE_URL/chat/sessions/$1" || true
}

chat_turn() { # chat_turn <session> <content> -> CHAT_FINISH
  local session="$1" content="$2"
  local payload
  payload="$(jq -n --arg c "$content" --arg model "$FAKE_MODEL" \
    '{model:$model, messages:[{role:"user", content:$c}], stream:true}')"
  curl -sS --max-time 90 -N -X POST "$BASE_URL/chat/completions" \
    -H "Content-Type: application/json" -H "X-Session-ID: $session" \
    -d "$payload" > "$TMP_DIR/sse.txt" 2>/dev/null || fail "chat turn failed for $session"
  local confirmation
  confirmation="$(grep -o '"confirmation_id": *"[^"]*"' "$TMP_DIR/sse.txt" | head -1 | sed 's/.*: *"//; s/"$//')"
  if [ -n "$confirmation" ]; then
    http POST "$BASE_URL/chat/tool-approvals/$confirmation" \
      -H "Content-Type: application/json" -H "X-Session-ID: $session" \
      -d '{"choice":"once"}' || true
  fi
  CHAT_FINISH="$(SSE_FILE="$TMP_DIR/sse.txt" python3 - <<'PY'
import json, os

finish = "error"
with open(os.environ["SSE_FILE"]) as handle:
    for line in handle:
        line = line.strip()
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        try:
            chunk = json.loads(line[6:])
        except json.JSONDecodeError:
            continue
        if chunk.get("object") == "n-agent.tool_approval":
            continue
        for choice in chunk.get("choices", []):
            if choice.get("finish_reason"):
                finish = choice["finish_reason"]
print(finish)
PY
)"
}

# ---------------------------------------------------------------------------
# cleanup / environment restore
# ---------------------------------------------------------------------------

EVALUATION_OVERRIDE=""
ORIGINAL_FILES=""
ORIG_EVAL_ENABLED=""
ORIG_EVAL_SAMPLING=""

restore_evaluation_config() {
  [ -n "$ORIG_EVAL_ENABLED" ] && [ -n "$ORIG_EVAL_SAMPLING" ] || return 0
  http GET "$BASE_URL/chat/evaluations/config"
  [ "$HTTP_STATUS" = "200" ] || return 0
  local payload
  payload="$(CURRENT="$HTTP_BODY" ORIG_ENABLED="$ORIG_EVAL_ENABLED" ORIG_SAMPLING="$ORIG_EVAL_SAMPLING" python3 - <<'PY'
import json, os
try:
    cur = json.loads(os.environ["CURRENT"])
except ValueError:
    raise SystemExit(0)
cfg = cur.get("config") or {}
patch = {}
orig_enabled = os.environ["ORIG_ENABLED"] == "true"
if cfg.get("evaluation_enabled") != orig_enabled:
    patch["evaluation_enabled"] = orig_enabled
try:
    orig_sampling = float(os.environ["ORIG_SAMPLING"])
except ValueError:
    orig_sampling = None
if orig_sampling is not None and float(cfg.get("evaluation_sampling_rate", 0.0)) != orig_sampling:
    patch["evaluation_sampling_rate"] = orig_sampling
if patch:
    print(json.dumps({"patch": patch, "expected_version": cur.get("version")}))
PY
)"
  [ -n "$payload" ] || return 0
  http PATCH "$BASE_URL/chat/evaluations/config" -H "Content-Type: application/json" -d "$payload" >/dev/null 2>&1 || true
}

cleanup() {
  local result=$?
  set +e
  local final_rc="$result"

  # 容器内本轮 scratch 文件清理（best-effort；恢复重建前容器仍在运行；
  # 含 KB 隔离账本与终态关闭负例 scratch 库，逐轮不残留）
  compose exec -T n-agent sh -c "rm -rf '/app/locals/eval-e2e-gate-$RUN_TAG' '/app/locals/eval-e2e-checks-$RUN_TAG'; rm -f '/app/locals/eval-e2e-artifact-assert-$RUN_TAG.py' '/app/locals/eval-e2e-terminal-$RUN_TAG.db'" >/dev/null 2>&1 || true

  # 套件判定收口（T8）：冻结清单 + 检查记录 → v3 单层 verdict；退出契约
  # 0=PASS、3=BLOCKED、2=FAIL/判定错误。
  # 测试后不可缩小：缺行（冻结项无记录）在判定层计失败。
  if [ -f "$REPORT_DIR/checklist.json" ]; then
    # results.jsonl -> results.json（run.sh 子报告绑定校验要求非空记录）
    CHECKLIST_JSON="$REPORT_DIR/checklist.json" python3 - "$RESULTS_JSONL" \
      "$REPORT_DIR/results.json" <<'PY'
import json, os, sys

records = []
try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                records.append(json.loads(line))
except OSError:
    pass
if not records:
    checklist = json.load(open(os.environ["CHECKLIST_JSON"], encoding="utf-8"))
    first = next((item.get("check_id") for item in checklist.get("items") or []),
                 "suite/execution")
    records = [{"parent_run_id": None, "run_id": "", "check_id": first, "attempt": 1,
                "status": "FAIL", "reason": "套件未产出任何检查记录", "target": {}}]
with open(sys.argv[2], "w", encoding="utf-8") as handle:
    json.dump({"records": records}, handle, ensure_ascii=False, indent=2)
PY
    verdict_blob="$(python3 "$SCRIPT_DIR/e2e_verdicts.py" evaluate \
      --checklist "$REPORT_DIR/checklist.json" --results "$REPORT_DIR/results.json" \
      2>/dev/null)"
    verdict_rc=$?
    if [ -n "$verdict_blob" ]; then
      printf '%s\n' "$verdict_blob" > "$REPORT_DIR/suite-verdict.json"
      case "$verdict_rc" in
        0) [ "$final_rc" -ne 0 ] || final_rc=0 ;;
        3) final_rc=3 ;;
        *) final_rc=2 ;;
      esac
    else
      echo "FAIL: e2e_verdicts 判定未产出结果（退出码 ${verdict_rc}），不判通过" >&2
      final_rc=2
    fi
  fi

  # 恢复/清理前复验所有权（spec 第 2 节）：漂移即停写并登记遗留，不盲目
  # force-recreate（覆盖 restore_provider 与恢复重建两处共享配置写入口）
  RESTORE_BLOCKED=0
  if [ -n "$ORIGINAL_FILES" ]; then
    if ! e2e_isolation_verify "$N_AGENT_E2E_ISOLATION_MANIFEST" \
        "${N_AGENT_E2E_ISOLATION_MANIFEST%/*}/isolation-cleanup-reverify.json"; then
      echo "FAIL: 清理阶段资源身份与预检清单不一致，跳过共享配置恢复与 force-recreate 并登记遗留" >&2
      RESTORE_BLOCKED=1
      final_rc=2
    fi
  fi

  if [ -f "$REPORT_DIR/report.json" ]; then
    python3 "$SCRIPT_DIR/result_report.py" "$REPORT_DIR" finish "$TRACE_PAGE_URL" "$final_rc" || final_rc=1
  fi

  if [ "$RESTORE_BLOCKED" = "0" ]; then
    restore_provider
  else
    echo "SKIP: 清理阶段所有权漂移，跳过共享 Provider 恢复（漂移即停写）" >&2
  fi
  stop_fake_llm
  [ -z "$EVALUATION_OVERRIDE" ] || rm -rf "$(dirname "$EVALUATION_OVERRIDE")" 2>/dev/null || true
  if [ -n "$ORIGINAL_FILES" ] && [ "$RESTORE_BLOCKED" = "0" ]; then
    # 环境恢复：按原 COMPOSE_FILE 重建（不残留评估 override 注入）
    if (cd "$DOCKER_DIR" && COMPOSE_FILE="$ORIGINAL_FILES" \
      docker compose up -d --force-recreate --no-deps --wait n-agent >/dev/null 2>&1); then
      # 本轮受控恢复重建封口（T22 两段式身份）：恢复重建是 cleanup 复核
      # 通过后本套件自己的重建，允许实例 ID 变化并随重建重 derive 基线，
      # 父入口 EXIT write-lock 复核随新基线放行；外部易手仍由 cleanup
      # 复核与父入口复核拒绝恢复。复核失败按失去所有权处理，不判通过。
      if ! e2e_isolation_verify "$N_AGENT_E2E_ISOLATION_MANIFEST" \
          "${N_AGENT_E2E_ISOLATION_MANIFEST%/*}/isolation-restore-reverify.json"; then
        echo "FAIL: 恢复重建后基线重 derive 失败，按失去所有权处理" >&2
        final_rc=2
      fi
    else
      echo "FAIL: evaluation env restore failed" >&2
      final_rc=1
    fi
  fi
  # 共享 C 类配置恢复：仅还原本轮 PATCH 的 enabled/sampling 原值（漂移即停写）
  if [ "$RESTORE_BLOCKED" = "0" ]; then
    restore_evaluation_config
  else
    echo "SKIP: 清理阶段所有权漂移，跳过共享配置恢复（漂移即停写）" >&2
  fi
  # 清理本轮 E2E 目标会话（recon/unlinked 经真实 chat API 创建，
  # 会话不在环境恢复范围、原 cleanup 从未删除而逐轮残留）；按 RUN_TAG
  # 精确匹配套件自有会话，best-effort 删除不改变退出码；共享账本中关联
  # 评估记录经会话删除传播同步清理。
  # N_AGENT_E2E_KEEP=1: 保留本次测试会话及其对应资源（含账本中经会话
  # 删除传播关联的评估记录），跳过会话删除。
  if [ "${N_AGENT_E2E_KEEP:-0}" != "1" ]; then
    local sid
    for sid in \
      "eval-e2e-recon-1-$RUN_TAG" "eval-e2e-recon-2-$RUN_TAG" "eval-e2e-recon-3-$RUN_TAG" \
      "eval-e2e-unlinked-$RUN_TAG"; do
      http DELETE "$BASE_URL/chat/sessions/$sid" >/dev/null 2>&1 || true
    done
  fi
  rm -rf "$TMP_DIR" 2>/dev/null || true
  set -e
  # EXIT trap 内明确收口退出码（避免 return 触发隐式 errexit 语义）
  exit "$final_rc"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

command -v jq >/dev/null 2>&1 || fail "eval e2e requires host jq"
command -v python3 >/dev/null 2>&1 || fail "eval e2e requires host python3"

mkdir -p "$REPORT_DIR"
report_case init-evaluation "$REPORT_RUN_ID"

# ---------------------------------------------------------------------------
# 服务初始化前的独立检查与冻结清单（T8；单项失败不阻断安全独立项）
# ---------------------------------------------------------------------------

# 本地必跑检查：kb-smoke-v1 数据集预检（dataset_hash/fixture_sha256/qrels
# 可解析；spec 第 3 节计分前阻断门）。失败只记检查项，不阻断后续独立项。
KB_PRECHECK_RC=0
KB_PRECHECK_JSON="$(python3 "$SCRIPT_DIR/evaluation_kb_checker.py" precheck --dataset-dir "$REPO_ROOT/evaluations/datasets/kb-smoke-v1" 2>"$TMP_DIR/kb-precheck.err")" || KB_PRECHECK_RC=$?
if [ "$KB_PRECHECK_RC" -eq 0 ] && \
   [ "$(printf '%s' "$KB_PRECHECK_JSON" | jq -r '.verdict // ""')" = "pass" ]; then
  record_check kb-precheck PASS "verdict=pass" "pass" ""
else
  record_check kb-precheck FAIL "verdict=pass" "exit=$KB_PRECHECK_RC" \
    "$(head -c 400 "$TMP_DIR/kb-precheck.err" 2>/dev/null || true)"
fi
# 冻结夹具版本（dataset_hash/dataset_version，来自数据集 manifest 本体）
KB_DATASET_HASH="$(jq -r '.dataset_hash // ""' "$REPO_ROOT/evaluations/datasets/kb-smoke-v1/manifest.json" 2>/dev/null || true)"
KB_DATASET_VERSION="$(jq -r '.dataset_version // ""' "$REPO_ROOT/evaluations/datasets/kb-smoke-v1/manifest.json" 2>/dev/null || true)"

# 冻结清单（spec 第 2 节）：suite、代码与工作树摘要、镜像、配置摘要、来源、
# 采样率、策略与检查清单落 REPORT_DIR；测试后不可缩小（判定按冻结清单左
# 连接计数，缺行计失败）。
# T23 在产生样本前冻结唯一会话。历史会话清理会使旧样本快照失效。
GATE_FROZEN_DECL="$SCRIPT_DIR/fixtures/evaluation-gate-smoke/frozen-samples.json"
GATE_DECL_ANCHOR="$(python3 - "$GATE_FROZEN_DECL" "$RUN_TAG" <<'PY'
import hashlib, json, sys
from pathlib import Path
doc = json.loads(Path(sys.argv[1]).read_text())
samples = doc["frozen_samples"]
canonical = json.dumps(samples, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
if hashlib.sha256(canonical.encode()).hexdigest() != doc["declaration_digest"]:
    sys.exit("冻结样本声明摘要不符")
sample, = samples
if sample["metric_name"] != "agent.tool_contract":
    sys.exit("冻结样本指标不符")
print(sample["session_anchor"].replace("{run_tag}", sys.argv[2]))
PY
)" || fail "冻结样本声明无效"
[ "$GATE_DECL_ANCHOR" = "eval-e2e-recon-1-$RUN_TAG" ] || fail "冻结会话与本轮 recon-1 不符"

gate_source_rows() {
  ledger_query "SELECT s.sample_id, s.snapshot_ref, json_extract(s.target_json, '$.subject_id') AS subject_id
    FROM evaluation_samples s
    WHERE json_extract(s.target_json, '$.session_id') = ?
      AND json_extract(s.target_json, '$.kind') = 'agent_run'
      AND s.snapshot_ref IS NOT NULL AND s.snapshot_ref != ''
      AND EXISTS (SELECT 1 FROM evaluation_jobs j JOIN evaluation_results r ON r.job_id = j.job_id
                  WHERE j.sample_id = s.sample_id AND j.experiment_id IS NULL
                    AND r.metric_name = 'agent.tool_contract' AND r.status = 'value'
                    AND r.provenance = 'automatic')
    ORDER BY s.sample_id" "$1"
}

freeze_suite_checklist

# 五项共用一次断网实例，探针只读取本轮实际执行的证据。
dedicated_evidence() {
  local id="$1" predicate="$2" evidence
  [ "$dedicated_rc" -eq 0 ] || return 1
  evidence="$(jq -ce --arg id "$id" "
    def nonempty_id: type == \"string\" and length > 0;
    select(.failures | type == \"object\" and (has(\$id) | not)) |
    .results[\$id] | select($predicate) | {target:.}" "$dedicated_file")" || return 1
  record_check "$id" PASS "$expected" "dedicated-checks.json#$id" "" "" "$evidence"
}
e2e_probe_vision_positive_dedicated() {
  dedicated_evidence vision-positive-dedicated '(.result_id | nonempty_id) and .calls == 1 and (.sha256 | test("^[a-f0-9]{64}$"))'
}
e2e_probe_task_terminal_dedicated() {
  dedicated_evidence task-terminal-dedicated 'length == 3 and all(.[]; (.result_id | nonempty_id) and (.task_id | nonempty_id))
    and .["failed-task"].value == false
    and .["task-artifact-chat"].value == true and (.["task-artifact-chat"].artifacts | length == 1)
    and .["task-artifact-cmd"].value == true and (.["task-artifact-cmd"].artifacts | length == 2)'
}
e2e_probe_slot_rerun_delivery() {
  dedicated_evidence slot-rerun-delivery '(.job_id | nonempty_id) and (.experiment_id | nonempty_id) and .revision == 1'
}
e2e_probe_business_terminal_wiring() {
  dedicated_evidence business-terminal-wiring '(.basis_ref | nonempty_id) and (.experiment_id | nonempty_id)'
}
e2e_probe_real_side_effect_target() {
  dedicated_evidence real-side-effect-target '(.experiment_id | nonempty_id) and .artifacts == 100 and .state == "gate_pass"'
}
run_dedicated_checks() {
  local dedicated_file="$REPORT_DIR/dedicated-checks.json" dedicated_rc=0 agent_image
  agent_image="$(docker inspect --format '{{.Image}}' "$(compose ps -q n-agent)")" || agent_image=""
  docker run --rm --network none --pull=never -v "$SCRIPT_DIR:/probe:ro" \
    -e PYTHONPATH=/probe:/app \
    -e N_AGENT_TASK_DISPATCH_INTERVAL_SECONDS=1 \
    -e N_AGENT_EVALUATION_ENABLED=true \
    -e N_AGENT_EVALUATION_VISION_ENABLED=true \
    -e N_AGENT_EVALUATION_CAPTURE_ENABLED=true \
    -e N_AGENT_EVALUATION_TASK_TERMINAL_ENABLED=true \
    -e N_AGENT_EVALUATION_TASK_TERMINAL_SCAN_SECONDS=1 \
    -e N_AGENT_EVALUATION_WORKER_CONCURRENCY=4 \
    -e N_AGENT_EVALUATION_DAILY_CALL_CEILING=1000 \
    -e N_AGENT_PROVIDER_MODEL=gpt-4o-mini \
    -e N_AGENT_PROVIDER_BASE_URL=http://127.0.0.1:9203/v1 \
    -e N_AGENT_PROVIDER_API_KEY=synthetic "$agent_image" python /probe/evaluation_dedicated.py >"$dedicated_file" 2>"$TMP_DIR/dedicated.err" || dedicated_rc=$?
  local N_AGENT_E2E_DEDICATED_VISION=1
  e2e_deferred_probe record_check vision-positive-dedicated \
  N_AGENT_E2E_DEDICATED_VISION "PASS（专用实例视觉四项齐备）" e2e_probe_vision_positive_dedicated
  local N_AGENT_E2E_DEDICATED_TASK_TERMINAL=1
  e2e_deferred_probe record_check task-terminal-dedicated \
  N_AGENT_E2E_DEDICATED_TASK_TERMINAL "PASS（evaluation_task_terminal_enabled=true 专用实例）" e2e_probe_task_terminal_dedicated
  local N_AGENT_E2E_D135_DELIVERY_WIRED=1
  e2e_deferred_probe record_check slot-rerun-delivery \
  N_AGENT_E2E_D135_DELIVERY_WIRED "PASS（授权重跑后新 job 自动投递并恢复判定）" e2e_probe_slot_rerun_delivery
  local N_AGENT_E2E_D136_TERMINAL_WIRED=1
  e2e_deferred_probe record_check business-terminal-wiring \
  N_AGENT_E2E_D136_TERMINAL_WIRED "PASS（business_error 结局经生产 worker 写入业务终态）" e2e_probe_business_terminal_wiring
  local N_AGENT_E2E_SIDE_EFFECT_ADAPTER=1
  e2e_deferred_probe record_check real-side-effect-target \
  N_AGENT_E2E_SIDE_EFFECT_ADAPTER "PASS（100 例真实 run 经可核实副作用证据适配器）" e2e_probe_real_side_effect_target
}

# Langfuse 项目凭据（docker/langfuse/.env；值不回显）
LF_PUBLIC_KEY="$(awk -F= '/^LANGFUSE_INIT_PROJECT_PUBLIC_KEY=/{print $2; exit}' "$DOCKER_DIR/langfuse/.env" | tr -d '\r')"
LF_SECRET_KEY="$(awk -F= '/^LANGFUSE_INIT_PROJECT_SECRET_KEY=/{print $2; exit}' "$DOCKER_DIR/langfuse/.env" | tr -d '\r')"
[ -n "$LF_PUBLIC_KEY" ] && [ -n "$LF_SECRET_KEY" ] || fail "docker/langfuse/.env 缺少 LANGFUSE_INIT_PROJECT_*"
LANGFUSE_AUTH="$(printf '%s:%s' "$LF_PUBLIC_KEY" "$LF_SECRET_KEY" | base64)"

# compose override：注入评估 B 类 env（凭据只进 override 文件，不回显）
ORIGINAL_FILES="${COMPOSE_FILE:-}"
OVERRIDE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/eval-e2e-env.XXXXXX")"
EVALUATION_OVERRIDE="$OVERRIDE_DIR/override.json"
printf '{"services":{"n-agent":{"environment":{"N_AGENT_EVALUATION_ENABLED":"true","N_AGENT_EVALUATION_LEDGER_PATH":"%s","N_AGENT_EVALUATION_PRODUCER_TOKEN":"%s","N_AGENT_EVALUATION_LANGFUSE_BASE_URL":"http://n-langfuse-web:3000","N_AGENT_EVALUATION_LANGFUSE_PUBLIC_KEY":"%s","N_AGENT_EVALUATION_LANGFUSE_SECRET_KEY":"%s","N_AGENT_EVALUATION_LANGFUSE_PROJECT":"n-agent-local-project","N_AGENT_EVALUATION_DAILY_CALL_CEILING":"100000"}}}}\n' \
  "$EVALUATION_DB" "$PRODUCER_TOKEN" "$LF_PUBLIC_KEY" "$LF_SECRET_KEY" > "$EVALUATION_OVERRIDE"
export COMPOSE_FILE="${ORIGINAL_FILES:+$ORIGINAL_FILES:}$EVALUATION_OVERRIDE"

if [ "${N_AGENT_E2E_REBUILT:-0}" != "1" ]; then
  (cd "$DOCKER_DIR" && bash ./restart.sh)
fi
# 账本基线：使用共享默认账本（见 EVALUATION_DB），与共享会话库一致；
# 历史记录保留，本轮查询以本轮时间戳为界。force-recreate 确保容器以
# 本轮 override 配置启动（共享账本路径、producer 与 Langfuse env）。
compose up -d --force-recreate --no-deps --wait n-agent || fail "evaluation env recreate failed"
# 重建后复核资源身份一致才放行业务写入（预检清单由入口预检生成）
if ! e2e_isolation_verify "$N_AGENT_E2E_ISOLATION_MANIFEST" \
    "${N_AGENT_E2E_ISOLATION_MANIFEST%/*}/isolation-reverify.json"; then
  fail "重建后资源身份与预检清单不一致，停止业务写入"
fi
wait_health "$HEALTH_ATTEMPTS"

# 自检 + Trace 页面链接（报告用）
http GET "$BASE_URL/chat/observations/otel"
assert_status 200 "otel self-check"
TRACE_PAGE_URL="$(json_field '.links.Trace // ""')"

# ---------------------------------------------------------------------------
# KB 隔离检查（拆出整套服务重建初始化路径；预检通过即运行）
# ---------------------------------------------------------------------------
run_kb_isolated_check
run_dedicated_checks

# 终态关闭负例（AC07 关闭分支，本地隔离集成；正例依赖前置见下方登记）
run_terminal_disabled_check

# 本地必跑集成检查（T16，spec §8 闭清单 6 项；容器内 pytest 节点执行）
run_local_pytest_checks

# Judge 使用共享部署配置（C 类 provider 或 env 基线），本套件不覆盖；
# 校验就绪并取实际生效模型注册 replay 定义，保持与共享定义一致。
http GET "$BASE_URL/chat/evaluations/judge-model"
assert_status 200 "evaluations judge-model GET"
JUDGE_READY="$(json_field '.judge_ready')"
[ "$JUDGE_READY" = "true" ] || fail "共享部署 Judge 未就绪（judge_ready=${JUDGE_READY}）"
EFFECTIVE_JUDGE_MODEL="$(json_field '.effective_model // ""')"
[ -n "$EFFECTIVE_JUDGE_MODEL" ] || fail "共享部署 Judge effective_model 为空"

# C 类配置：开捕获 + 全采样（运行时 CAS；记录原值供退出恢复）
http GET "$BASE_URL/chat/evaluations/config"
assert_status 200 "evaluations config GET"
ORIG_EVAL_ENABLED="$(json_field '.config.evaluation_enabled')"
ORIG_EVAL_SAMPLING="$(json_field '.config.evaluation_sampling_rate')"
CONFIG_VERSION="$(json_field '.version')"
http PATCH "$BASE_URL/chat/evaluations/config" -H "Content-Type: application/json" \
  -d "$(jq -n --argjson v "$CONFIG_VERSION" \
    '{patch:{evaluation_enabled:true, evaluation_sampling_rate:1.0}, expected_version:$v}')"
assert_status 200 "evaluations config PATCH"

# 定义复用（#1 预设注册）：线上 Judge 与 deterministic 指标（agent.answer_
# relevance / kb.recall_at_5）由启动期 preset_definitions 幂等注册（judge_
# model 取组合根 Judge Provider 配置，即共享部署 Judge 模型），E2E 不再
# 重复注册（同 id+版本不同内容会触发定义不可变冲突）。replay 直接复用
# 线上启用的最新 canonical 定义（target_kind 含 experiment_item），不再
# 注册 -replay 副本，避免污染共享账本的评估器列表。
http GET "$BASE_URL/chat/evaluations/evaluators?definition_id=$METRIC_JUDGE"
assert_status 200 "evaluations evaluators GET"
REPLAY_EVALUATOR_VERSION="$(echo "$HTTP_BODY" | jq -r '.items[] | select(.usage.online_enabled == true and ((.target_kind // []) | index("experiment_item"))) | .version' | head -1)"
[ -n "$REPLAY_EVALUATOR_VERSION" ] || fail "未找到线上启用且支持 experiment_item 的 $METRIC_JUDGE 评估器"

# fake provider 安装前复验所有权（spec 第 2 节：共享配置写前阻断）；
# 单一安装点：套件内仅此一处 create/activate（重复安装会产生第二个
# eval-e2e provider 且 restore 只删最后一个 → 共享实例残留）
if ! e2e_isolation_verify "$N_AGENT_E2E_ISOLATION_MANIFEST" \
    "${N_AGENT_E2E_ISOLATION_MANIFEST%/*}/isolation-provider-reverify.json"; then
  fail "fake provider 安装前资源身份与预检清单不一致，停止共享配置写"
fi

# fake provider（业务对话驱动）
install_fake_llm
record_original_provider
install_fake_provider

# ---------------------------------------------------------------------------
# Case 1: reconciliation —— 固定 3 已知样本三元对账（AC11 / AC10 / AC07）
# 计数仅作观测：判定经 record_check（expected/actual/verdict）落盘，由
# 冻结清单 + e2e_verdicts 统一判定；单项失败不阻断安全独立项。
# ---------------------------------------------------------------------------
report_case begin reconciliation \
  "eval-e2e-recon-1-$RUN_TAG" "eval-e2e-recon-2-$RUN_TAG" "eval-e2e-recon-3-$RUN_TAG"
RECON_SEED="$(utc_iso)"
LOKI_SINCE="2h"
RECON_OK=1

for INDEX in 1 2 3; do
  SESSION="eval-e2e-recon-$INDEX-$RUN_TAG"
  create_session "$SESSION"
  if [ "$INDEX" = "2" ]; then
    chat_turn "$SESSION" "e2e-eval-fixed-$INDEX api_key=$SENTINEL use the calculator tool for 1+1 then answer"
  else
    chat_turn "$SESSION" "e2e-eval-fixed-$INDEX use the calculator tool for 1+1 then answer"
  fi
  [ "$CHAT_FINISH" = "stop" ] || fail "recon chat turn $INDEX did not finish (finish=$CHAT_FINISH)"
done

# 等捕获样本 -> job -> Judge -> 结果 -> 投递（本地账本腿）
RECON_READY=0
COUNT=0
RECON_ROWS="[]"
for i in $(seq 1 "$RESULT_WAIT_ATTEMPTS"); do
  RECON_ROWS="$(ledger_query "SELECT r.result_id, r.typed_value_json, r.provenance, d.sink AS sink, d.status AS delivery_status, d.payload_json FROM evaluation_results r LEFT JOIN evaluation_deliveries d ON d.result_id = r.result_id WHERE r.metric_name = '$METRIC_JUDGE' AND r.status = 'value' AND r.created_at >= '$RECON_SEED'")"
  COUNT="$(recon_result_count RECON_ROWS)"
  if [ "$COUNT" -ge 3 ]; then
    RECON_READY=1
    break
  fi
  sleep 2
done
if [ "$RECON_READY" = "1" ]; then
  # 评分保险丝生产方：声明指标 agent.answer_relevance 的有效数值证据
  # 取自本轮 Judge 结果值（按 result 身份去重后的均值；calibration 来源
  # 不算正式合格来源，eligible=false 为诚实证据——值在场但 formal 覆盖
  # 分子排除它，判定层按"eligibility 严格布尔在场"放行；无有效数值时
  # 留空 → 判定层保险丝判失败）
  RECON_METRICS_JSON="$(ROWS_JSON="$RECON_ROWS" METRIC_NAME="$METRIC_JUDGE" python3 -c '
import json, math, os
rows = json.loads(os.environ["ROWS_JSON"])
values, eligible, seen = [], True, set()
for row in rows:
    result_id = row.get("result_id")
    if result_id in seen:
        continue
    seen.add(result_id)
    try:
        value = json.loads(row.get("typed_value_json") if row.get("typed_value_json") is not None else "null")
    except ValueError:
        value = None
    # T26 数值域守卫（判定层同规则）：bool 不是合法 score；有限数 +
    # 声明指标归一化 [0,1] 域内才构成有效数值，非法值不写入
    # （保险丝按缺证据 fail-closed，禁止把异常值写进记录）
    if (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and 0.0 <= value <= 1.0):
        values.append(value)
    if row.get("provenance") not in (None, "automatic"):
        eligible = False
metrics = []
if values:
    metrics.append({"metric": os.environ["METRIC_NAME"],
                    "value": sum(values) / len(values), "eligible": eligible})
print(json.dumps({"metrics": metrics}))
' 2>/dev/null || echo "{}")"
  record_check recon-ledger-results PASS ">=3" "$COUNT" "" "" "$RECON_METRICS_JSON"
else
  record_check recon-ledger-results FAIL ">=3" "$COUNT" \
    "3 个 Judge 结果未能在 $((RESULT_WAIT_ATTEMPTS * 2))s 内全部就绪"
  RECON_OK=0
fi
echo "[eval-e2e] reconciliation local results (观测计数=$COUNT):"
echo "$RECON_ROWS" | python3 -m json.tool

if [ "$RECON_OK" = "1" ]; then
# 等投递冻结并到达终态（verified/unlinked）：accepted/pending 尚未完成
# 回读核验或尚未投递，不能对账（payload 未冻结 -> 无 external_id 可查）；
# otel 行例外（#13 supports_readback=False，accepted 即投递成功终态）
DELIVERY_READY=0
NONTERMINAL="-1"
for i in $(seq 1 "$SCORE_WAIT_ATTEMPTS"); do
  RECON_ROWS="$(ledger_query "SELECT r.result_id, r.typed_value_json, r.provenance, d.sink AS sink, d.status AS delivery_status, d.payload_json FROM evaluation_results r LEFT JOIN evaluation_deliveries d ON d.result_id = r.result_id WHERE r.metric_name = '$METRIC_JUDGE' AND r.status = 'value' AND r.created_at >= '$RECON_SEED'")"
  NONTERMINAL="$(ROWS_JSON="$RECON_ROWS" python3 -c 'import json, os; rows = json.loads(os.environ["ROWS_JSON"]); print(len([r for r in rows if not r.get("payload_json") or (r.get("delivery_status") not in ("verified", "unlinked") and not (r.get("delivery_status") == "accepted" and r.get("sink") == "otel"))]))' 2>/dev/null || echo 99)"
  # 就绪必须同时满足：3 条 result 齐备（去重计数）且全部投递终态——
  # 防止结果串行产出期间以部分行集合提前放行（EXPECTED 缺 ID 必败）
  if [ "$NONTERMINAL" = "0" ] && [ "$(recon_result_count RECON_ROWS)" -ge 3 ]; then
    DELIVERY_READY=1
    break
  fi
  sleep 2
done
if [ "$DELIVERY_READY" = "1" ]; then
  record_check recon-delivery-terminal PASS "nonterminal=0" "nonterminal=$NONTERMINAL" ""
else
  record_check recon-delivery-terminal FAIL "nonterminal=0" "nonterminal=$NONTERMINAL" \
    "投递未能在 $((SCORE_WAIT_ATTEMPTS * 2))s 内到达终态"
  RECON_OK=0
fi

# Langfuse Score 回读（第二条腿）：按冻结 payload 的 external_id 集
# 精确对账（run-scoped，不受历史运行残留 Score 影响）
EXPECTED_IDS="$(ROWS_JSON="$RECON_ROWS" python3 -c 'import json, os; rows = json.loads(os.environ["ROWS_JSON"]); print(" ".join(sorted((json.loads(r.get("payload_json") or "{}") or {}).get("id") or "?" for r in rows if r.get("sink") == "langfuse")))')"
# 回读 name 随指标定义主版本演进，从冻结 payload 提取实际 name
LF_SCORE_NAME="$(ROWS_JSON="$RECON_ROWS" python3 -c 'import json, os; rows = json.loads(os.environ["ROWS_JSON"]); names = [ (json.loads(r.get("payload_json") or "{}") or {}).get("name") or "" for r in rows if r.get("sink") == "langfuse" and r.get("payload_json")]; print(names[0] if names else "")')"
LF_SCORE_NAME="${LF_SCORE_NAME:-$SCORE_NAME_JUDGE}"
LF_SCORES_OK=0
LF_MATCHED=0
LF_BODY="{}"
for i in $(seq 1 "$SCORE_WAIT_ATTEMPTS"); do
  LF_OUT="$(langfuse_scores_fetch "$LF_SCORE_NAME")"
  split_lf_output "$LF_OUT"
  if [ "$LF_STATUS" = "200" ]; then
    LF_MATCHED="$(LF_BODY_JSON="$LF_BODY" EXPECTED="$EXPECTED_IDS" python3 -c 'import json, os; ids = set(os.environ["EXPECTED"].split()); data = (json.loads(os.environ["LF_BODY_JSON"]) or {}).get("data") or []; print(len([s for s in data if s.get("id") in ids]))' 2>/dev/null || echo 0)"
    if [ "$LF_MATCHED" -ge 3 ]; then
      LF_SCORES_OK=1
      break
    fi
  fi
  sleep 2
done
if [ "$LF_SCORES_OK" = "1" ]; then
  record_check recon-langfuse-scores PASS ">=3" "$LF_MATCHED" ""
else
  record_check recon-langfuse-scores FAIL ">=3" "$LF_MATCHED" \
    "Langfuse Score 未能在预算内全部对账（status=${LF_STATUS}）"
  RECON_OK=0
fi

# Loki 事件回读（第三条腿：gen_ai.evaluation.result 按结果身份对账；
# Collector 批量刷写存在延迟，有界等待）
LOKI_RAW=""
LOKI_MATCHED=0
LOKI_OK=0
for i in $(seq 1 "$SCORE_WAIT_ATTEMPTS"); do
  LOKI_RAW="$(loki_query_raw '{service_name="n-agent"} |~ "gen_ai[.]evaluation[.]result"' "$LOKI_SINCE")"
  LOKI_MATCHED="$(ROWS_JSON="$RECON_ROWS" LOKI_RAW="$LOKI_RAW" python3 -c 'import json, os; rows = json.loads(os.environ["ROWS_JSON"]); raw = os.environ["LOKI_RAW"]; print(len({r["result_id"] for r in rows if r.get("result_id") and r["result_id"] in raw}))' 2>/dev/null || echo 0)"
  if [ "$LOKI_MATCHED" -ge 3 ]; then
    LOKI_OK=1
    break
  fi
  sleep 2
done
if [ "$LOKI_OK" = "1" ]; then
  record_check recon-loki-events PASS ">=3" "$LOKI_MATCHED" ""
else
  record_check recon-loki-events FAIL ">=3" "$LOKI_MATCHED" "Loki 评估事件未能在预算内全部可见"
  RECON_OK=0
fi

# 三元对账表 + 差额分类（linked / pending / unlinked；superseded 单独计数）
RECON_TABLE="$(ROWS_JSON="$RECON_ROWS" LF_BODY_JSON="$LF_BODY" LOKI_RAW="$LOKI_RAW" python3 - <<'PY'
import json, os

rows = json.loads(os.environ["ROWS_JSON"])
lf_scores = (json.loads(os.environ["LF_BODY_JSON"]) or {}).get("data") or []
loki_raw = os.environ["LOKI_RAW"]
print("| result_id | value | 投递分类 | Langfuse Score | Loki 事件 |")
print("|---|---|---|---|---|")
for row in rows:
    rid = row["result_id"]
    delivery = (row.get("delivery_status") or "missing").lower()
    if row.get("sink") == "otel":
        # OTel 腿（Loki 消费）：accepted 即终态（#13），无 Langfuse Score
        otel_status = "otel-accepted" if delivery == "accepted" else f"otel-{delivery}"
        loki_ok = rid in loki_raw
        print(f'| {rid} | {row["typed_value_json"]} | {otel_status} | n/a(otel) | {"value-present" if loki_ok else "MISSING"} |')
        continue
    if delivery == "verified":
        classification = "linked"
    elif delivery in ("pending", "retry_wait"):
        classification = "pending"
    elif delivery == "unlinked":
        classification = "unlinked"
    else:
        classification = delivery
    # 4.76.0 v3 条目无 comment：按冻结 payload 的 external_id 对账
    # （external_id = UUIDv5(project + result_id + projection_version)，
    # 与 Langfuse 回读条目的 id 精确匹配）
    try:
        score_id = (json.loads(row.get("payload_json") or "{}") or {}).get("id")
    except ValueError:
        score_id = None
    score = next((s for s in lf_scores if s.get("id") == score_id), None)
    score_cell = (f'id={str(score.get("id"))[:12]} value={score.get("value")}'
                  if score else "MISSING")
    loki_cell = "value-present" if rid in loki_raw else "MISSING"
    print(f'| {rid} | {row["typed_value_json"]} | {classification} | {score_cell} | {loki_cell} |')
PY
)"
echo "[eval-e2e] AC11 三元对账表："
echo "$RECON_TABLE"
MISSING_COUNT="$(printf '%s' "$RECON_TABLE" | grep -c "MISSING" || true)"
if [ "$MISSING_COUNT" -eq 0 ]; then
  record_check recon-reconciliation-table PASS "missing=0" "missing=$MISSING_COUNT" ""
else
  record_check recon-reconciliation-table FAIL "missing=0" "missing=$MISSING_COUNT" \
    "三元对账存在 MISSING 项"
  RECON_OK=0
fi
fi # RECON_OK=1（recon 结果未就绪时下游核验缺输入，清单缺行在判定层计失败）

# 差额分类汇总（superseded 为复核修订链路：本套件按 0 预期登记，如实计数）
SUPERSEDED_COUNT="$(ledger_query "SELECT COUNT(*) AS n FROM evaluation_results WHERE supersedes_result_id IS NOT NULL AND created_at >= '$RECON_SEED'" | python3 -c 'import json, sys; print(json.load(sys.stdin)[0]["n"])')"
echo "[eval-e2e] 差额分类: linked/pending/unlinked 见对账表; superseded=$SUPERSEDED_COUNT"

# 敏感哨兵：凭据形态不出现在 Loki 事件、v3 回读响应与冻结投递 payload
# （4.76.0 v3 回读无 comment 字段，Score comment 哨兵改查冻结 payload）
# recon 未就绪（RECON_OK=0）时 Loki/Langfuse 两条腿缺输入（LOKI_RAW/
# LF_BODY 未采集）：未知必需状态按失败处理（spec Error Handling），哨兵
# 禁止静默 no-op 后 PASS（run 20261225-115019-201706 实证：unbound
# variable 致管道左侧子 shell 死亡、grep 得空输入、哨兵仍 PASS，实际仅跑
# 冻结 payload 一条腿）；冻结 payload 腿不依赖 recon 结果，照常核验。
LOKI_RAW="${LOKI_RAW:-}"
LF_BODY="${LF_BODY:-}"
SENTINEL_LEAKS=0
SENTINEL_MISSING_LEGS=0
if [ "$RECON_OK" != "1" ]; then
  SENTINEL_MISSING_LEGS=1
fi
if printf '%s' "$LOKI_RAW" | grep -q "$SENTINEL"; then
  echo "FAIL: credential sentinel leaked via Loki evaluation events" >&2
  SENTINEL_LEAKS=1
fi
if printf '%s' "$LF_BODY" | grep -q "$SENTINEL"; then
  echo "FAIL: credential sentinel leaked via Langfuse scores" >&2
  SENTINEL_LEAKS=1
fi
FROZEN_PAYLOADS="$(ledger_query "SELECT payload_json FROM evaluation_deliveries WHERE payload_json IS NOT NULL AND created_at >= '$RECON_SEED'")"
if printf '%s' "$FROZEN_PAYLOADS" | grep -q "$SENTINEL"; then
  echo "FAIL: credential sentinel leaked via frozen delivery payloads (score comment)" >&2
  SENTINEL_LEAKS=1
fi
if [ "$SENTINEL_LEAKS" != "0" ]; then
  record_check sentinel-redaction FAIL "leaks=0" "leaks=$SENTINEL_LEAKS" \
    "credential sentinel 外泄（Loki/Langfuse/冻结 payload 出口）"
elif [ "$SENTINEL_MISSING_LEGS" != "0" ]; then
  record_check sentinel-redaction FAIL "leaks=0" "leaks=0" \
    "recon 未就绪：Loki/Langfuse 哨兵腿缺输入未核验，未知必需状态按失败计"
else
  record_check sentinel-redaction PASS "leaks=0" "leaks=0" ""
fi # sentinel-redaction

# 24h current Gauge 与 current 视图一致（AC11 Gauge 腿；账本跨运行持久，用 >=）
GAUGE_OK=0
GAUGE_VALUE="0"
for i in $(seq 1 30); do
  GAUGE_VALUE="$(prom_sum 'sum(nagent_evaluation_window_succeeded_ratio)')"
  if GAUGE_CURRENT="$GAUGE_VALUE" python3 -c \
      'import sys, os; sys.exit(0 if float(os.environ["GAUGE_CURRENT"] or 0) >= 3 else 1)'; then
    GAUGE_OK=1
    break
  fi
  sleep 2
done
if [ "$GAUGE_OK" = "1" ]; then
  record_check recon-window-gauge PASS ">=3" "$GAUGE_VALUE" ""
else
  record_check recon-window-gauge FAIL ">=3" "$GAUGE_VALUE" \
    "24h Gauge 未反映 current 视图"
fi
echo "[eval-e2e] nagent_evaluation_window_succeeded_ratio=$GAUGE_VALUE"
if [ "$RECON_OK" = "1" ]; then
  report_case pass reconciliation
fi

# ---------------------------------------------------------------------------
# Case 2: experiment —— replay 容器内真实执行（AC14）；KB execute 检查
# 已拆出重建路径（见 run_kb_isolated_check，隔离账本 + 真实测试索引），
# 本用例不再经共享账本执行 kb.* 实验（旧计数桩已删除）
# ---------------------------------------------------------------------------
report_case begin experiment
# replay：在线捕获样本的快照重评分（不调业务目标；evaluator 重放 Judge）。
# 真实在线 replay 保留为独立冒烟：校准值只作诊断，不计正式达标（spec 第 6 节）。
# 只接受指定会话唯一的在线样本，不按评分值挑选。冻结后再执行两次回放。
freeze_gate_source() {
  REPLAY_GATE_SAMPLE=""
  REPLAY_GATE_SUBJECT=""
  REPLAY_GATE_DRIFT=""
  GATE_DECL_ROW="$(gate_source_rows "$GATE_DECL_ANCHOR")" || GATE_DECL_ROW=""
  if printf '%s' "$GATE_DECL_ROW" | jq -e 'type == "array" and length == 1 and (.[0].sample_id | strings | length > 0)' >/dev/null; then
    REPLAY_GATE_SAMPLE="$(printf '%s' "$GATE_DECL_ROW" | jq -r '.[0].sample_id')"
    REPLAY_GATE_SUBJECT="$(printf '%s' "$GATE_DECL_ROW" | jq -r '.[0].subject_id')"
    case "$REPLAY_GATE_SUBJECT" in
      "$GATE_DECL_ANCHOR":?*) ;;
      *) REPLAY_GATE_DRIFT="subject 与声明会话不符" ;;
    esac
    printf '%s\n' "$GATE_DECL_ROW" > "$REPORT_DIR/replay-source.json"
  fi
}
freeze_gate_source
# 选样确定性化（T23）：RECON_SEED 时间下限内按 created_at+sample_id 排序取最早
REPLAY_SAMPLE_ID="$(ledger_query "SELECT j.sample_id FROM evaluation_jobs j JOIN evaluation_results r ON r.job_id = j.job_id JOIN evaluation_samples s ON s.sample_id = j.sample_id WHERE j.experiment_id IS NULL AND json_extract(s.target_json, '$.session_id') = ? AND r.metric_name = '$METRIC_JUDGE' AND r.status = 'value' AND r.created_at >= '$RECON_SEED' ORDER BY r.created_at, j.sample_id LIMIT 1" "eval-e2e-recon-3-$RUN_TAG" | python3 -c 'import json, sys; print(json.load(sys.stdin)[0]["sample_id"])' 2>/dev/null || true)"
GATE_ONLINE_OUT="$TMP_DIR/replay-online.stdout"
GATE_ONLINE_ERR="$TMP_DIR/replay-online.stderr"
REPLAY_COUNT=0
REPLAY_RECORDED=0
EXP_REPLAY_ID=""
if [ -z "$REPLAY_SAMPLE_ID" ]; then
  record_check experiment-replay FAIL ">=1" "0" "recon Judge 结果缺失，replay 无法执行"
  REPLAY_RECORDED=1
else
REPLAY_HASH="$(printf 'e2e-replay-ds-%s' "$RUN_TAG" | shasum -a 256 | awk '{print $1}')"
# CLI JSON 纪律：stdout/stderr 分离捕获，JSON 只解析 stdout
ONLINE_RC=0
compose exec -T n-agent n-agent evaluate replay \
  --name "e2e-replay-$RUN_TAG" --source-sample-ids "$REPLAY_SAMPLE_ID" \
  --evaluator "$METRIC_JUDGE@$REPLAY_EVALUATOR_VERSION" --dataset-id e2e-replay-ds \
  --dataset-version v1 --dataset-hash "$REPLAY_HASH" \
  --json >"$GATE_ONLINE_OUT" 2>"$GATE_ONLINE_ERR" || ONLINE_RC=$?
# 校准 replay 不带 --policy（诊断不计正式达标，spec 第 6 节）：stdout 只有
# 最小 JSON（无 schema_version/state 门禁结论）。verify_gate_cli_output 是
# 门禁结论契约（experiment-replay-gate 专用），误用会把校准路径错判为
# “结论结构字段缺失”——此处只核 JSON 对象 + experiment_id。
REPLAY_PARSE_RC=0
EXP_REPLAY_ID="$(REPLAY_STDOUT_FILE="$GATE_ONLINE_OUT" python3 -c '
import json, os, sys
try:
    doc = json.loads(open(os.environ["REPLAY_STDOUT_FILE"], encoding="utf-8").read())
except Exception:
    raise SystemExit(3)
if not isinstance(doc, dict):
    raise SystemExit(4)
exp = str(doc.get("experiment_id") or "")
if not exp:
    raise SystemExit(6)
print(exp)
' 2>/dev/null)" || REPLAY_PARSE_RC=$?
REPLAY_PARSE_DETAIL=""
case "$REPLAY_PARSE_RC" in
  3) REPLAY_PARSE_DETAIL="stdout 非完整 JSON（截断或污染）" ;;
  4) REPLAY_PARSE_DETAIL="stdout 结论非 JSON 对象" ;;
  6) REPLAY_PARSE_DETAIL="stdout 实验身份缺失（experiment_id 为空）" ;;
  0) ;;
  *) REPLAY_PARSE_DETAIL="stdout 结论解析失败 rc=$REPLAY_PARSE_RC" ;;
esac
echo "[eval-e2e] evaluate replay output:"
cat "$GATE_ONLINE_OUT" 2>/dev/null || true
if [ "$ONLINE_RC" -ne 0 ] || [ "$REPLAY_PARSE_RC" -ne 0 ] || [ -z "$EXP_REPLAY_ID" ]; then
  # stderr 不整段回显：仅随检查原因记红脱敏摘录（持久化前脱敏）
  record_check experiment-replay FAIL ">=1" "cli-error" \
    "evaluate replay 执行失败 rc=$ONLINE_RC parse_rc=$REPLAY_PARSE_RC detail=${REPLAY_PARSE_DETAIL:-无} stderr摘录=$(gate_redact_excerpt "$GATE_ONLINE_ERR")"
  REPLAY_RECORDED=1
else
  # 评分 job 由后台 worker 异步领取执行，有界等待已评分结果（计数仅作观测）
  REPLAY_ROWS="[]"
  for i in $(seq 1 "$SCORE_WAIT_ATTEMPTS"); do
    REPLAY_ROWS="$(ledger_query "SELECT r.result_id, r.typed_value_json FROM evaluation_results r JOIN evaluation_jobs j ON r.job_id = j.job_id WHERE j.experiment_id = '$EXP_REPLAY_ID' AND r.status = 'value'")"
    REPLAY_COUNT="$(json_len REPLAY_ROWS)"
    if [ "$REPLAY_COUNT" -ge 1 ]; then
      break
    fi
    sleep 2
  done
fi
fi
if [ "$REPLAY_COUNT" -ge 1 ]; then
  record_check experiment-replay PASS ">=1" "$REPLAY_COUNT" ""
elif [ "$REPLAY_RECORDED" != "1" ]; then
  record_check experiment-replay FAIL ">=1" "$REPLAY_COUNT" \
    "replay 实验未产出已评分结果（experiment_id=${EXP_REPLAY_ID:-缺失}）"
fi
echo "[eval-e2e] replay 实验已评分结果数=${REPLAY_COUNT}（观测）"

# ---------------------------------------------------------------------------
# T11 正式单例 replay 门禁（AC08 replay 句 / spec 第 6 节）：额外用有资格
# 的冻结确定性样本覆盖 replay 正式门禁。单例策略（仅 agent.tool_contract、
# 阈值 1、min_cases=1、无安全/关键切片、无基线）随仓库夹具冻结；经预检与
# 延期分类：无有资格样本、tool_contract 定义版本或冻结单例策略缺失时
# SKIP(dependency_missing)（reason 裸词与冻结清单 expected_skip.reason
# 精确对齐，判定层 e2e_verdicts 按其匹配 blocked；解释文字放 actual），
# 不计通过数。evaluator 版本按 tool_contract 自身定义解析（不借用
# METRIC_JUDGE 的版本，Judge 升版不误伤）。逐项核对：请求全集与
# subject_id->case 冻结映射、重复 0、账本分母、证据复用（业务未重执行）。
# ---------------------------------------------------------------------------
GATE_POLICY_HOST="$REPO_ROOT/tests/e2e/fixtures/evaluation-gate-smoke/gate-policy-singleton.json"
GATE_POLICY_DIR="/app/locals/eval-e2e-gate-$RUN_TAG"
GATE_POLICY_CTR="$GATE_POLICY_DIR/gate-policy-singleton.json"
# 校准回放期间源样本失效、换会话或换快照均不得放行。
if [ -n "$REPLAY_GATE_SAMPLE" ]; then
  GATE_CURRENT="$(gate_source_rows "$GATE_DECL_ANCHOR")" || GATE_CURRENT=""
  if [ "$GATE_CURRENT" != "$GATE_DECL_ROW" ]; then
    REPLAY_GATE_DRIFT="校准回放期间源样本身份或快照变更"
  fi
fi
REPLAY_GATE_VERSION="$(ledger_query "SELECT version FROM evaluation_definitions WHERE definition_id = 'agent.tool_contract' ORDER BY created_at DESC LIMIT 1" | python3 -c 'import json, sys; rows=json.load(sys.stdin); print(rows[0]["version"] if rows else "")' 2>/dev/null || true)"
GATE_GATE_OK=0
if [ -z "$REPLAY_GATE_SAMPLE" ]; then
  # 声明冻结样本缺失（声明非法/样本不存在/资格不满足）→ FAIL：
  # spec 修订禁止静默回退其他历史样本，禁止全库扫描
  record_check experiment-replay-gate FAIL "gate_pass/0" "declared-sample-missing" \
    "声明冻结样本缺失（session_anchor=${GATE_DECL_ANCHOR:-<夹具未声明>}，禁止全库回退；核对账本资格后随代码评审更新夹具 tests/e2e/fixtures/evaluation-gate-smoke/frozen-samples.json）"
elif [ -n "$REPLAY_GATE_DRIFT" ]; then
  # 声明漂移 → FAIL：夹具属冻结工件，更新须随代码评审
  record_check experiment-replay-gate FAIL "gate_pass/0" "declared-sample-drift" \
    "冻结样本声明漂移（${REPLAY_GATE_DRIFT}；夹具属冻结工件，更新须随代码评审：tests/e2e/fixtures/evaluation-gate-smoke/frozen-samples.json）"
elif [ -z "$REPLAY_GATE_VERSION" ] || [ ! -f "$GATE_POLICY_HOST" ]; then
  record_check experiment-replay-gate SKIP "gate_pass/0" \
    "SKIP（tool_contract 定义版本或冻结单例策略缺失，延期依据冻结清单）" \
    "dependency_missing"
else
  GATE_CP_RC=0
  compose exec -T n-agent mkdir -p "$GATE_POLICY_DIR" >/dev/null 2>&1 || GATE_CP_RC=$?
  if [ "$GATE_CP_RC" -eq 0 ]; then
    compose cp "$GATE_POLICY_HOST" "n-agent:$GATE_POLICY_CTR" >/dev/null 2>&1 || GATE_CP_RC=$?
  fi
  if [ "$GATE_CP_RC" -ne 0 ]; then
    # cp 失败显式 FAIL 短路（不静默吞掉退化为泛化"结构核验失败"）
    record_check experiment-replay-gate FAIL "gate_pass/0" "cp-failed" \
      "策略拷贝容器失败 rc=$GATE_CP_RC"
  else
  GATE_GATE_HASH="$(printf 'e2e-gate-replay-ds-%s' "$RUN_TAG" | shasum -a 256 | awk '{print $1}')"
  GATE_GATE_OUT="$TMP_DIR/replay-gate.stdout"
  GATE_GATE_ERR="$TMP_DIR/replay-gate.stderr"
  GATE_GATE_RC=0
  compose exec -T n-agent n-agent evaluate replay \
    --name "e2e-replay-gate-$RUN_TAG" --source-sample-ids "$REPLAY_GATE_SAMPLE" \
    --evaluator "agent.tool_contract@$REPLAY_GATE_VERSION" \
    --dataset-id e2e-gate-replay-ds --dataset-version v1 \
    --dataset-hash "$GATE_GATE_HASH" --policy "$GATE_POLICY_CTR" \
    --json >"$GATE_GATE_OUT" 2>"$GATE_GATE_ERR" || GATE_GATE_RC=$?
  verify_gate_cli_output "$GATE_GATE_OUT"
  GATE_GATE_EXP_ID="$GATE_CLI_EXPERIMENT_ID"
  # 验明身份与结论结构后才匹配退出码（纪律）：结构合法 + 状态 gate_pass
  # + 退出码 0 三者齐备才 PASS
  if [ "$GATE_CLI_OK" != 1 ]; then
    record_check experiment-replay-gate FAIL "gate_pass/0" "cli-rc=$GATE_GATE_RC" \
      "结论结构核验失败: ${GATE_CLI_DETAIL:-无} stderr摘录=$(gate_redact_excerpt "$GATE_GATE_ERR")"
  elif [ "$GATE_GATE_RC" -ne 0 ] || [ "$GATE_CLI_STATE" != "gate_pass" ]; then
    record_check experiment-replay-gate FAIL "gate_pass/0" \
      "state=$GATE_CLI_STATE rc=$GATE_GATE_RC" \
      "门禁结论与退出码不符 experiment_id=$GATE_GATE_EXP_ID stderr摘录=$(gate_redact_excerpt "$GATE_GATE_ERR")"
  else
    # 账本核对：冻结映射（subject_id->case、重复 0、分母 1）与证据复用
    #（replay 样本 snapshot_ref == 源样本 snapshot_ref -> 业务未重执行）
    GATE_GATE_MANIFEST="$(ledger_query "SELECT manifest_json FROM evaluation_experiments WHERE experiment_id = '$GATE_GATE_EXP_ID'" | python3 -c 'import json, sys; rows=json.load(sys.stdin); print(rows[0]["manifest_json"] if rows else "")' 2>/dev/null || true)"
    GATE_GATE_CHECK="$(GATE_MANIFEST="$GATE_GATE_MANIFEST" GATE_SUBJECT="$REPLAY_GATE_SUBJECT" python3 -c '
import json, os, sys
try:
    manifest = json.loads(os.environ["GATE_MANIFEST"])
except Exception:
    print("manifest_unreadable"); raise SystemExit(0)
problems = []
cases = [str(c) for c in manifest.get("case_ids") or []]
subject = os.environ.get("GATE_SUBJECT") or ""
if subject and cases != [subject]:
    problems.append("case映射不符:%s" % cases)
mapping = manifest.get("item_mapping") or {}
if len(mapping) != 1:
    problems.append("映射项数非1:%d" % len(mapping))
for item_id, pair in mapping.items():
    if not item_id.endswith("#r0") or list(pair)[1] != 0:
        problems.append("重复编号非0:%s" % item_id)
if len(cases) != 1:
    problems.append("分母非1:%d" % len(cases))
print(";".join(problems) if problems else "ok")
' 2>/dev/null || true)"
    GATE_GATE_SNAP_DIFF="$(ledger_query "SELECT (SELECT snapshot_ref FROM evaluation_samples WHERE sample_id = ?) AS src_ref, (SELECT s.snapshot_ref FROM evaluation_samples s JOIN evaluation_jobs j ON j.sample_id = s.sample_id WHERE j.experiment_id = '$GATE_GATE_EXP_ID' LIMIT 1) AS replay_ref" "$REPLAY_GATE_SAMPLE" | python3 -c 'import json, sys; rows=json.load(sys.stdin); r=rows[0] if rows else {}; print("diff" if r.get("src_ref") != r.get("replay_ref") or r.get("src_ref") != json.loads(sys.argv[1])[0]["snapshot_ref"] else "same")' "$GATE_DECL_ROW" 2>/dev/null || true)"
    if [ "$GATE_GATE_CHECK" != "ok" ]; then
      record_check experiment-replay-gate FAIL "gate_pass/0" "ledger-mismatch" \
        "冻结映射/分母核对失败: ${GATE_GATE_CHECK:-未知}"
    elif [ "$GATE_GATE_SNAP_DIFF" != "same" ]; then
      record_check experiment-replay-gate FAIL "gate_pass/0" "evidence-regenerated" \
        "replay 证据未复用源样本快照（疑似业务重执行）"
    else
      # 评分保险丝生产方：声明指标 agent.tool_contract 的有效数值证据
      # 取自门禁 CLI JSON 结论的逐指标宏平均（macro_value）与正式合格来源
      # 标志（gate_eligible）；无有效数值时留空 → 判定层保险丝判失败
      GATE_METRICS_JSON="$(GATE_STDOUT_FILE="$GATE_GATE_OUT" python3 -c '
import json, math, os
try:
    doc = json.loads(open(os.environ["GATE_STDOUT_FILE"], encoding="utf-8").read())
except Exception:
    raise SystemExit(0)
metrics = []
for entry in doc.get("metrics") or []:
    if not isinstance(entry, dict):
        continue
    value = entry.get("macro_value")
    # T26 布尔指标规范化（连锁 2）：boolean 指标（agent.tool_contract）的
    # 槽位有效性口径为 "0 与 false 为有效值"，但 bool 不是合法 score——若
    # 上游 JSON 布尔值（true/false）直传，判定层将拒绝；生产方出口统一
    # 规范化为 1.0/0.0 再写。其余数值须有限且落归一化 [0,1] 域，非法值
    # 不写入（保险丝按缺证据 fail-closed）
    if isinstance(value, bool):
        value = 1.0 if value else 0.0
    if (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and 0.0 <= value <= 1.0):
        metrics.append({"metric": entry.get("metric_name"), "value": value,
                        "eligible": entry.get("gate_eligible") is True})
print(json.dumps({"metrics": metrics}))
' 2>/dev/null || echo "{}")"
      record_check experiment-replay-gate PASS "gate_pass/0" "gate_pass/0" "" "" "$GATE_METRICS_JSON"
      GATE_GATE_OK=1
    fi
  fi
  fi
fi
if [ "$REPLAY_COUNT" -ge 1 ] && { [ "$GATE_GATE_OK" -eq 1 ] || \
    grep '"check_id": "experiment-replay-gate"' "$RESULTS_JSONL" 2>/dev/null \
      | grep -q '"status": "SKIP"'; }; then
  report_case pass experiment
fi

# Case 3: unlinked —— producer 边界矩阵（AC08 / AC03 / AC19 / 401）
# ---------------------------------------------------------------------------
report_case begin unlinked "eval-e2e-unlinked-$RUN_TAG"
UNLINKED_OK=1

# (1) 错误认证：producer 凭据错误 401（通道保持，不泄露配置状态）
http POST "$BASE_URL/evaluation/producer/messages" -H "Content-Type: application/json" \
  -H "Authorization: Bearer wrong-token" -d '{"type":"evaluation.sample.v1"}'
if [ "$HTTP_STATUS" = "401" ]; then
  record_check producer-auth-401 PASS "401" "$HTTP_STATUS" ""
else
  record_check producer-auth-401 FAIL "401" "$HTTP_STATUS" \
    "producer 错误凭据未按 401 拒绝（body=${HTTP_BODY}）"
  UNLINKED_OK=0
fi

# (2) ACK 丢失重放幂等：同 producer_event_id 重提交 -> 同 sample_id 复用（AC03）
HASH64="$(printf 'a%.0s' $(seq 1 64))"
CAPTURED_AT="$(utc_iso)"
PRODUCER_PAYLOAD_OK="$(cat <<JSON
{"type":"evaluation.sample.v1","schema_version":"evaluation.sample.v1",
 "producer_event_id":"${FIXED_EVENTS[0]}","service":"n-kb",
 "retrieval_id":"e2e-eval-retrieval-1-$RUN_TAG","captured_at":"$CAPTURED_AT",
 "query":"producer boundary probe e2e-eval-fixed-1",
 "results":[{"document_id":"doc-1-$RUN_TAG","document_revision":"r1","chunk_id":"c1",
   "chunk_content_hash":"$HASH64","rank":1}],
 "corpus_revision":"e2e-eval-corpus-1","trace_ref":null,
 "integrity":{"redaction_version":"redaction.v1"}}
JSON
)"
http POST "$BASE_URL/evaluation/producer/messages" -H "Content-Type: application/json" \
  -H "Authorization: Bearer $PRODUCER_TOKEN" -d "$PRODUCER_PAYLOAD_OK"
if [ "$HTTP_STATUS" = "202" ]; then
  FIRST_SAMPLE_ID="$(json_field '.sample_id')"
else
  FIRST_SAMPLE_ID=""
fi
http POST "$BASE_URL/evaluation/producer/messages" -H "Content-Type: application/json" \
  -H "Authorization: Bearer $PRODUCER_TOKEN" -d "$PRODUCER_PAYLOAD_OK"
RESUBMIT_SAMPLE_ID="$(json_field '.sample_id')"
if [ "$HTTP_STATUS" = "202" ] && [ -n "$FIRST_SAMPLE_ID" ] && \
   [ "$FIRST_SAMPLE_ID" != "null" ] && [ "$RESUBMIT_SAMPLE_ID" = "$FIRST_SAMPLE_ID" ]; then
  record_check producer-idempotent-resubmit PASS "same sample_id" "$RESUBMIT_SAMPLE_ID" ""
else
  record_check producer-idempotent-resubmit FAIL "same sample_id" \
    "first=$FIRST_SAMPLE_ID resubmit=$RESUBMIT_SAMPLE_ID status=$HTTP_STATUS" \
    "同 producer_event_id 重提交未幂等复用"
  UNLINKED_OK=0
fi

# (3) 真实 Run 人评 -> Langfuse 投影 unlinked（AC08 现形态）。run 核验
# 强制化 + #21 身份派生（aea5c56）后，伪造 run id 已被 422 拒绝，改用
# 会话真实 Run 提交；Langfuse 投影要求 target 同时携带 trace_id+span_id
# （人评目标不携带，sink 不默认可关联，spec 11.1），langfuse 行落
# unlinked 隔离上报，otel 行 accepted
create_session "eval-e2e-unlinked-$RUN_TAG"
chat_turn "eval-e2e-unlinked-$RUN_TAG" "use the calculator tool for 1+1 then answer"
[ "$CHAT_FINISH" = "stop" ] || fail "unlinked-case chat turn failed"
http GET "$BASE_URL/chat/sessions/eval-e2e-unlinked-$RUN_TAG/runs"
assert_status 200 "list session runs"
UNLINKED_RUN_ID="$(json_field '.[-1].id')"
[ -n "$UNLINKED_RUN_ID" ] && [ "$UNLINKED_RUN_ID" != "null" ] || fail "unlinked-case real run id missing"
http POST "$BASE_URL/chat/evaluations/feedback" -H "Content-Type: application/json" \
  -d "{\"target\":{\"service\":\"n-agent\",\"kind\":\"agent_run\",\"subject_id\":\"$UNLINKED_RUN_ID\",\"subject_revision\":\"stop\"},\"definition_id\":\"feedback.helpful\",\"definition_version\":\"v1\",\"value\":true}"
assert_status 200 "feedback submit"
UNLINKED_RESULT_ID="$(json_field '.result_id')"
[ -n "$UNLINKED_RESULT_ID" ] && [ "$UNLINKED_RESULT_ID" != "null" ] || fail "feedback submit missing result_id"
UNLINKED_DELIVERY=0
UNLINKED_ROWS="[]"
for i in $(seq 1 60); do
  UNLINKED_ROWS="$(ledger_query "SELECT sink, status FROM evaluation_deliveries WHERE result_id = '$UNLINKED_RESULT_ID'")"
  UNLINKED_DELIVERY="$(UNLINKED_ROWS_JSON="$UNLINKED_ROWS" python3 -c '
import json, os
rows = json.loads(os.environ["UNLINKED_ROWS_JSON"])
status = {r["sink"]: r["status"] for r in rows}
print(1 if status.get("langfuse") == "unlinked" and status.get("otel") == "accepted" else 0)' 2>/dev/null || echo 0)"
  [ "$UNLINKED_DELIVERY" = "1" ] && break
  sleep 2
done
if [ "$UNLINKED_DELIVERY" = "1" ]; then
  record_check unlinked-real-run-projection PASS "langfuse=unlinked + otel=accepted" "ok" ""
else
  record_check unlinked-real-run-projection FAIL "langfuse=unlinked + otel=accepted" \
    "rows=$UNLINKED_ROWS" "真实 Run 人评投递未达预期终态"
  UNLINKED_OK=0
fi

# (4) 迟到样本携带已删文档版本 -> 409 deletion_conflict（AC19 竞态面）
DELETE_PAYLOAD="$(cat <<JSON
{"type":"evaluation.target-deleted.v1","schema_version":"evaluation.target-deleted.v1",
 "service":"n-kb","document_id":"doc-del-1-$RUN_TAG","document_revision":"r1","reason":"e2e"}
JSON
)"
http POST "$BASE_URL/evaluation/producer/messages" -H "Content-Type: application/json" \
  -H "Authorization: Bearer $PRODUCER_TOKEN" -d "$DELETE_PAYLOAD"
assert_status 202 "target-deleted tombstone write"
LATE_PAYLOAD="$(cat <<JSON
{"type":"evaluation.sample.v1","schema_version":"evaluation.sample.v1",
 "producer_event_id":"e2e-eval-late-1-$RUN_TAG","service":"n-kb",
 "retrieval_id":"e2e-eval-retrieval-late-$RUN_TAG","captured_at":"$(utc_iso)",
 "query":"late sample after deletion",
 "results":[{"document_id":"doc-del-1-$RUN_TAG","document_revision":"r1","chunk_id":"c1",
   "chunk_content_hash":"$HASH64","rank":1}],
 "corpus_revision":"e2e-eval-corpus-1","trace_ref":null,
 "integrity":{"redaction_version":"redaction.v1"}}
JSON
)"
http POST "$BASE_URL/evaluation/producer/messages" -H "Content-Type: application/json" \
  -H "Authorization: Bearer $PRODUCER_TOKEN" -d "$LATE_PAYLOAD"
LATE_OK=1
if [ "$HTTP_STATUS" != "409" ]; then
  LATE_OK=0
  echo "FAIL: late sample expected HTTP 409, got $HTTP_STATUS body=$HTTP_BODY" >&2
elif ! echo "$HTTP_BODY" | grep -q "deletion_conflict"; then
  LATE_OK=0
  echo "FAIL: 409 body missing deletion_conflict code" >&2
fi
if [ "$LATE_OK" = "1" ]; then
  record_check late-sample-deletion-conflict PASS "409 deletion_conflict" "$HTTP_STATUS" ""
else
  record_check late-sample-deletion-conflict FAIL "409 deletion_conflict" \
    "$HTTP_STATUS $(echo "$HTTP_BODY" | grep -o deletion_conflict || true)" \
    "迟到样本未按删除冲突拒绝"
  UNLINKED_OK=0
fi
if [ "$UNLINKED_OK" = "1" ]; then
  report_case pass unlinked
fi

# 判定收口：退出码与套件结论由 cleanup 按冻结清单 + 结果记录统一计算
# （e2e_verdicts v3 单层直跑；退出契约 0=PASS，3=BLOCKED，2=FAIL）。
echo "[eval-e2e] 检查项已全部记录；套件判定见 cleanup（checklist.json/results.json）"
