"""双层判定与清单计数纯函数核心。

输入冻结检查清单与逐检查结果记录，输出 delivery（本期交付）与 e2e（所选范围
端到端）两层 verdict、两层计数、依赖清单与覆盖字段。判定规则（spec-261222
第 8 节 / Data Model）：

- 任一实际失败（含检查失败、预期外跳过、同键异载荷冲突、安全/清理/报告故障）
  优先 FAIL；无失败但必需项 SKIP(dependency_missing) 向上汇总为 BLOCKED；
  直跑未覆盖整期 delivery_verdict=NOT_EVALUATED；PASS 要求清单非空、必需项
  全部通过且无故障。每层必需总数 = 通过 + 失败 + 阻断 恒等。
- 层参与：本期必跑项参与两层（layer=both）；已冻结延期项仅 e2e 层
  （layer=e2e）；可选 profile 未选时不参与任一层；out_of_scope 完全排除。
- 覆盖口径：应评指标覆盖 = 有效数值槽位 / 预声明必需数值槽位，0 为有效
  值，布尔/NaN/Infinity/数值域外无效，缺值/字符串无效，零分母返回 null；
  正式资格覆盖分子只含门禁合格来源（eligible）的有效值；负例与预期跳过
  不计入正例覆盖分母；部分完整时正式 macro_value 为 null，原始值列入
  diagnostic_macro_value。
- 评分数值保险丝（spec §8 保险丝条款）：声明必需指标的必需检查，其通过
  记录必须携带有效评分数值证据（metric、value、eligibility），value 须
  为有限数且落声明指标数值域（T26），eligibility 须字段在场且严格布尔
  （缺失/非布尔为资格声明缺失；false 为诚实证据——值在场但非门禁合格
  来源，正式资格覆盖分子排除它，T26 生产方收口裁定），任一声明指标缺
  有效数值证据的 PASS 记录判该检查失败；声明指标在本轮无任何有效数值
  记录（覆盖死字段）时本层不得 PASS。
- 按冻结逻辑项左连接计数：缺行计失败；尝试不扩充分母，最终缺失计失败，
  最新尝试为最终状态；同键（父轮次、子轮次、检查、用例、尝试、目标）同载荷
  幂等只计一次，异载荷报冲突并判失败。
- 父入口按冻结子清单重算（recompute_parent），禁止空清单通过。

CLI（薄封装，宿主执行）::

  python3 tests/e2e/e2e_verdicts.py evaluate --checklist ck.json --results res.json \
      [--scope full|partial] [--faults faults.json]
  python3 tests/e2e/e2e_verdicts.py freeze --suite S --run-id R --items items.json

退出码契约：0=两层 PASS（或直跑 e2e PASS 且 delivery=NOT_EVALUATED），
3=存在 BLOCKED 且无 FAIL，2=其他未通过或用法/清单错误。
"""
import argparse
import hashlib
import json
import math
import os
import sys

# 与 result_report.SCHEMA_VERSION 双处维护（报告契约同版），变更时须同步。
SCHEMA_VERSION = 2

LAYER_DELIVERY = "delivery"
LAYER_E2E = "e2e"
LAYER_BOTH = "both"
LAYER_NONE = "none"
_LAYERS = (LAYER_DELIVERY, LAYER_E2E)

VERDICT_PASS = "PASS"
VERDICT_FAIL = "FAIL"
VERDICT_BLOCKED = "BLOCKED"
VERDICT_NOT_EVALUATED = "NOT_EVALUATED"

STATUS_PASS = "PASS"
STATUS_FAIL = "FAIL"
STATUS_SKIP = "SKIP"

DEPENDENCY_MISSING = "dependency_missing"

# 判定统计的分类维度（对应 spec UI Design 首屏三类）；与报告渲染文案各自
# 维护，如调整需同步 result_report 渲染层。
CATEGORY_ORDER = ("功能", "评估证据", "质量断言")

# 唯一键字段（父轮次、子轮次、检查、用例、尝试）；目标身份单列
_RECORD_KEY_FIELDS = ("parent_run_id", "run_id", "check_id", "case_id", "attempt")


def _canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def record_identity(record):
    """记录唯一身份（不含尝试）：父轮次、子轮次、检查、用例与目标身份。"""
    return (record.get("parent_run_id"), record.get("run_id"), record.get("check_id"),
            record.get("case_id"), _canonical(record.get("target") or {}))


def dedupe_records(records):
    """同键同载荷幂等只计一次；同键异载荷报冲突。

    返回 (deduped, conflicts)；冲突保留首条记录参与计数，冲突本身使
    所属层判定为 FAIL（由调用方消费）。
    """
    seen = {}
    deduped, conflicts = [], []
    for record in records or []:
        if not isinstance(record, dict):
            continue
        identity = record_identity(record)
        attempt = record.get("attempt") or 1
        payload = {k: v for k, v in record.items()
                   if k not in _RECORD_KEY_FIELDS and k != "target"}
        payload_key = _canonical(payload)
        key = (identity, attempt)
        if key not in seen:
            seen[key] = (payload_key, record)
            deduped.append(record)
        elif seen[key][0] != payload_key:
            conflicts.append({
                "identity": [str(part) for part in identity],
                "attempt": attempt,
                "payloads": [seen[key][1], record],
            })
    return deduped, conflicts


def participating_layers(item, selected_profiles=None):
    """清单项参与的层集合；可选 profile 未选或 out_of_scope 返回空集。"""
    if item.get("out_of_scope"):
        return set()
    profile = item.get("profile")
    if profile and selected_profiles is not None and profile not in selected_profiles:
        return set()
    # 层级由冻结清单逐项标明；缺层按 fail-closed 处理为两层参与
    layer = item.get("layer") or LAYER_BOTH
    if layer == LAYER_NONE:
        return set()
    if layer in _LAYERS:
        return {layer}
    return set(_LAYERS)


def _is_legal_score(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# 声明指标数值域（T26）：三个生产方声明指标均为归一化 [0,1] 有限数；
# 未声明域的指标保守要求有限数即可。生产方证据值为该域内的数值，域外
# 值（如 1.5）不构成有效评分数值证据。
_METRIC_VALUE_DOMAINS = {
    "kb.recall_at_5": (0.0, 1.0),
    "agent.answer_relevance": (0.0, 1.0),
    "agent.tool_contract": (0.0, 1.0),
}


def _valid_metric_value(value, metric=None):
    """数值证据有效性：0 为有效值；缺值（None）/字符串无效；bool 是 int
    子类，显式排除（True/False 不是合法 score）；NaN/Infinity 拒绝
    （python json 默认接受其字面量）；声明指标按数值域校验（归一化
    [0,1]），未知指标保守要求有限数即可。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if not math.isfinite(value):
        return False
    bounds = _METRIC_VALUE_DOMAINS.get(metric) if metric else None
    if bounds is not None and not bounds[0] <= value <= bounds[1]:
        return False
    return True


def _declared_metric_missing(item, passes):
    """评分数值保险丝（spec §8 保险丝条款 + T26 数值域/资格校验）：返回
    声明必需指标中缺有效数值证据的指标名列表。有效证据 = value 合法
    （数值类型/有限/落声明指标数值域）且 eligibility 字段在场且严格布尔
    ——缺失、非布尔（如 "yes"）均为资格声明缺失，不得作为有效证据；
    eligible=false 是诚实证据（值在但非门禁合格来源，正式资格覆盖分子
    排除它），不判缺证（T26 生产方收口裁定）。0 与合法域内数值有效。
    负例与可选检查不适用（负例不进正例覆盖分母，可选检查未通过已按
    失败处理）。"""
    if item.get("negative") or not item.get("required"):
        return []
    missing = []
    for metric in item.get("metrics") or []:
        entries = [entry for record in passes
                   for entry in (record.get("metrics") or [])
                   if isinstance(entry, dict) and entry.get("metric") == metric]
        if not any(_valid_metric_value(entry.get("value"), metric)
                   and isinstance(entry.get("eligible"), bool) for entry in entries):
            missing.append(metric)
    return missing


# 本地必跑检查摘要绑定字段（T28 生产方 run_local_pytest_checks 注入）
_DIGEST_BINDING_FIELDS = ("app_digest", "tests_digest")


def _digest_binding_missing(item, passes):
    """本地必跑检查摘要绑定守卫（按 T19 保险丝同模式 fail-closed）：经
    run_local_pytest_checks 执行的检查（清单项以 requires_digest=true 显式
    声明），PASS 记录 target 须携带非空 app_digest/tests_digest（绑定本轮
    容器内 app 树与暂存测试树版本），缺失判 failed——摘要接线回归时 PASS
    记录脱离本轮代码版本仍显示绿色，违反 spec"未知必需状态不得显示全绿"。

    识别方式取清单项显式声明字段：与既有 required/metrics 声明结构同型，
    判定层不硬编码 check_id 集合；也不按 target.app_digest 字段存在性自证
    （与守卫目标循环依赖）。未声明该字段的检查（直跑 shell 检查等 target
    无摘要）不受影响，不误伤。"""
    if not item.get("requires_digest"):
        return []
    missing = []
    for record in passes:
        target = record.get("target") or {}
        for name in _DIGEST_BINDING_FIELDS:
            value = target.get(name)
            if not (isinstance(value, str) and value.strip()):
                missing.append(name)
    return missing


def _check_state(item, records):
    """单个清单项的检查状态：返回 (state, reason, is_missing) 三元组。

    state ∈ passed/failed/blocked；is_missing 表示失败源于左连接缺行
    （冻结清单项无任何结果记录），供 missing_required 结构化判定，
    不依赖失败文案前缀。

    - 无记录 → failed（左连接缺失计失败，is_missing=True）
    - 任一记录 FAIL / 预期外跳过 / 未知状态 → failed
    - 全部记录为匹配预期跳过（预定状态与原因）→ blocked（必需依赖缺失）
    - 其余（存在 PASS 记录）→ passed；must_score 检查要求合法分值；
      声明必需指标的必需检查（评分保险丝）要求通过记录携带有效数值证据；
      requires_digest 检查（本地必跑）要求通过记录携带代码摘要绑定
    """
    if not records:
        return "failed", "缺失：冻结清单项 %s 无对应结果记录" % item.get("check_id"), True
    expected = item.get("expected_skip") or None
    passes, matched_skips = [], 0
    for record in records:
        status = record.get("status")
        reason = record.get("reason") or ""
        if status == STATUS_FAIL:
            return "failed", reason or "检查失败", False
        if status == STATUS_SKIP:
            if (expected and expected.get("status", STATUS_SKIP) == STATUS_SKIP
                    and reason == expected.get("reason")):
                matched_skips += 1
                continue
            return "failed", "预期外跳过: %s" % (reason or "<无原因>"), False
        if status != STATUS_PASS:
            return "failed", "未知状态: %s" % (status,), False
        passes.append(record)
    if passes:
        if item.get("must_score"):
            for record in passes:
                if not _is_legal_score(record.get("score")):
                    return "failed", "must_score 检查缺少合法分值", False
        missing = _declared_metric_missing(item, passes)
        if missing:
            return "failed", (
                "声明的必需指标缺少有效评分数值证据（metric/value/eligibility）: %s"
                % ", ".join(str(metric) for metric in missing)), False
        missing_digests = _digest_binding_missing(item, passes)
        if missing_digests:
            return "failed", (
                "本地必跑检查 PASS 记录缺少代码摘要绑定 target.%s"
                % "/".join(sorted(set(missing_digests)))), False
        return "passed", "", False
    if matched_skips:
        dependencies = ", ".join(item.get("dependencies") or []) or DEPENDENCY_MISSING
        return "blocked", "必需依赖缺失: %s" % dependencies, False
    return "failed", "无有效结果记录", False


def _layer_verdict(total, failed, blocked, has_faults, has_conflicts):
    if failed or has_faults or has_conflicts or total == 0:
        return VERDICT_FAIL
    if blocked:
        return VERDICT_BLOCKED
    return VERDICT_PASS


def evaluate(checklist, records, *, scope="full", faults=None, selected_profiles=None):
    """双层判定的核心入口。

    checklist: {"run_id", "suite", "items": [清单项]}；records: 结果记录列表；
    faults: 运行级故障（安全/清理/报告/执行），任一存在即两层 FAIL；输入
    fail-closed——非列表 JSON、列表中的非对象项均按存在故障处理；
    scope: full=覆盖全部本期必需项的整轮；partial=直跑未覆盖整期
    （delivery_verdict=NOT_EVALUATED）。

    运行级统计（counts 与 coverage.macro_value）按 delivery 层参与项口径
    采集，已冻结延期项（仅 e2e 层）不计入。
    """
    checklist = checklist or {}
    items = [item for item in (checklist.get("items") or []) if isinstance(item, dict)]
    deduped, conflicts = dedupe_records(records)
    latest = {}
    for record in deduped:
        identity = record_identity(record)
        prev = latest.get(identity)
        if prev is None or int(record.get("attempt") or 1) >= int(prev.get("attempt") or 1):
            latest[identity] = record
    by_check = {}
    for record in latest.values():
        by_check.setdefault(record.get("check_id"), []).append(record)

    # 运行级故障 fail-closed：None/空列表以外的一切输入（含非列表 JSON、
    # 列表中的非对象项）都视为存在故障，不得静默丢弃后判通过。
    if not faults:
        fault_list = []
    elif isinstance(faults, list):
        fault_list = [fault if isinstance(fault, dict)
                      else {"class": "unknown", "detail": str(fault)} for fault in faults]
    elif isinstance(faults, dict):
        fault_list = [faults]
    else:
        fault_list = [{"class": "unknown", "detail": str(faults)}]
    has_faults = bool(fault_list)
    has_conflicts = bool(conflicts)
    acc = {layer: {"required_total": 0, "passed": 0, "failed": 0, "blocked": 0,
                   "failures": [], "blockers": []} for layer in _LAYERS}
    cat_totals = {category: [0, 0] for category in CATEGORY_ORDER}
    case_ids, run_ids, task_ids = set(), set(), set()
    declared_slots = filled_slots = formal_filled_slots = 0
    macro_values = []
    retries = 0
    optional_not_run = 0
    missing_required = 0
    dependencies = []

    def note_failure(layer, check_id, reason):
        acc[layer]["failures"].append({"check_id": check_id, "reason": reason})

    def note_blocker(layer, item, reason):
        acc[layer]["blockers"].append({"check_id": item.get("check_id"), "reason": reason,
                                       "dependencies": list(item.get("dependencies") or [])})

    for item in items:
        layers = participating_layers(item, selected_profiles)
        if not layers:
            continue
        for dep in item.get("dependencies") or []:
            if dep not in dependencies:
                dependencies.append(dep)
        check_id = item.get("check_id")
        records_for = by_check.get(check_id, [])
        state, reason, is_missing = _check_state(item, records_for)

        if not item.get("required"):
            # 可选检查：选中（参与）即必验，未通过按失败处理；未执行的计入可选未执行
            if state != "passed":
                optional_not_run += 1
                detail = "可选检查已选择但未执行" if not records_for else "可选检查未通过: %s" % reason
                for layer in layers:
                    note_failure(layer, check_id, detail)
            continue

        for layer in layers:
            acc[layer]["required_total"] += 1
            if state == "passed":
                acc[layer]["passed"] += 1
            elif state == "blocked":
                acc[layer]["blocked"] += 1
                note_blocker(layer, item, reason)
            else:
                acc[layer]["failed"] += 1
                note_failure(layer, check_id, reason)

        # 运行级统计口径：分类计数、用例/运行/任务/槽位/重试数与 macro_value
        # 只对 delivery 层参与的必需项采集；已冻结延期项（仅 e2e 层）不计入，
        # 其证据由所属子轮次报告承载。
        if LAYER_DELIVERY in layers:
            category = item.get("category") or "其他"
            cat_totals.setdefault(category, [0, 0])
            cat_totals[category][0] += 1
            if state == "passed":
                cat_totals[category][1] += 1
            if state == "blocked" or (state == "failed" and is_missing):
                missing_required += 1
            if records_for:
                retries += max(int(record.get("attempt") or 1) for record in records_for) - 1
            for record in records_for:
                if record.get("case_id"):
                    case_ids.add(record["case_id"])
                if record.get("run_id"):
                    run_ids.add(record["run_id"])
                if record.get("task_id"):
                    task_ids.add(record["task_id"])
                macro = record.get("macro_value")
                if _is_legal_score(macro):
                    macro_values.append((macro, record.get("macro_complete") is True))

            # 覆盖口径：负例与预期跳过不计入正例覆盖分母
            if not item.get("negative") and state != "blocked":
                for metric in item.get("metrics") or []:
                    declared_slots += 1
                    entries = [entry for record in records_for
                               for entry in (record.get("metrics") or [])
                               if isinstance(entry, dict) and entry.get("metric") == metric]
                    valid = [entry for entry in entries
                             if _valid_metric_value(entry.get("value"), metric)]
                    if valid:
                        filled_slots += 1
                        if any(entry.get("eligible") is True for entry in valid):
                            formal_filled_slots += 1

    # 覆盖死字段防护（spec §8 保险丝条款）：声明了必需指标但本轮无任何记录
    # 携带有效数值时，本层不得 PASS。逐检查缺证已由 _check_state 保险丝判
    # 失败，此处为聚合级不变式兜底（防未来接线绕过逐检查规则）。
    if declared_slots > 0 and filled_slots == 0:
        for layer in _LAYERS:
            acc[layer]["failures"].append({
                "check_id": "<coverage>",
                "reason": "声明的必需指标在本轮无任何有效数值记录（覆盖死字段）",
            })

    layers_out = {}
    for layer in _LAYERS:
        # total == 0（清单为空或全部被排除）判 FAIL 属 fail-closed 设计：
        # 例如全 e2e 层套件按整期口径（scope=full）计算 delivery 层时无参与项，
        # 不得判通过；直跑应用 scope=partial 显式声明，delivery 判 NOT_EVALUATED。
        # 判定看失败清单（含可选检查未通过），计数恒等式仍只统计必需项
        verdict = _layer_verdict(acc[layer]["required_total"], len(acc[layer]["failures"]),
                                 acc[layer]["blocked"], has_faults, has_conflicts)
        if layer == LAYER_DELIVERY and scope != "full":
            # 直跑未覆盖整期：交付层不判定（计数保留）
            verdict = VERDICT_NOT_EVALUATED
        layers_out[layer] = {"verdict": verdict, **acc[layer]}

    if macro_values:
        mean_all = sum(value for value, _ in macro_values) / len(macro_values)
        complete = [value for value, is_complete in macro_values if is_complete]
        if len(complete) == len(macro_values):
            macro_value, diagnostic = mean_all, None
        else:
            macro_value, diagnostic = None, mean_all
    else:
        macro_value = diagnostic = None

    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": checklist.get("run_id"),
        "suite": checklist.get("suite"),
        "scope": scope,
        "delivery_verdict": layers_out[LAYER_DELIVERY]["verdict"],
        "e2e_verdict": layers_out[LAYER_E2E]["verdict"],
        "layers": layers_out,
        "dependencies": dependencies,
        "missing_required": missing_required,
        "optional_not_run": optional_not_run,
        "counts": {
            "categories": {category: {"total": totals[0], "passed": totals[1]}
                           for category, totals in cat_totals.items()},
            "cases": len(case_ids),
            "runs": len(run_ids),
            "tasks": len(task_ids),
            "slots": declared_slots,
            "retries": retries,
        },
        "coverage": {
            "metric_coverage": {"value": (filled_slots / declared_slots) if declared_slots else None,
                                "filled": filled_slots, "declared": declared_slots},
            "formal_eligibility_coverage": {
                "value": (formal_filled_slots / declared_slots) if declared_slots else None,
                "filled": formal_filled_slots, "declared": declared_slots},
            "macro_value": macro_value,
            "diagnostic_macro_value": diagnostic,
        },
        "conflicts": conflicts,
        "faults": fault_list,
    }


def freeze_checklist(run_id, suite, items, extra=None):
    """冻结检查清单：fail-fast 校验关键字段，计算覆盖全部内容的摘要。

    摘要覆盖 run_id、suite、全部清单项（含资源、版本等字段）与 extra
    （如延期声明、父子绑定信息），内容任何变化都会改变摘要。校验拒绝：
    空清单、缺 check_id、重复 check_id、缺 required 布尔字段或 category
    分类字段、层级非法。
    """
    items = [item for item in (items or []) if isinstance(item, dict)]
    if not items:
        raise ValueError("禁止冻结空清单：清单缺失时检查不能通过")
    seen_ids = set()
    for item in items:
        if not item.get("check_id"):
            raise ValueError("清单项缺少 check_id，无法冻结")
        if item["check_id"] in seen_ids:
            raise ValueError("清单项 check_id 重复: %s" % item["check_id"])
        seen_ids.add(item["check_id"])
        if not isinstance(item.get("required"), bool):
            raise ValueError("清单项 %s 缺少合法 required 布尔字段" % item["check_id"])
        if not item.get("category"):
            raise ValueError("清单项 %s 缺少 category 分类字段" % item["check_id"])
        if (item.get("layer") or LAYER_BOTH) not in (LAYER_DELIVERY, LAYER_E2E, LAYER_BOTH, LAYER_NONE):
            raise ValueError("清单项 %s 缺少合法层级: %s" % (item["check_id"], item.get("layer")))
    doc = {"schema_version": SCHEMA_VERSION, "run_id": run_id, "suite": suite, "items": items}
    if extra:
        doc.update(extra)
    # 摘要覆盖除 digest 本身外的全部内容（含 extra 声明）
    doc["digest"] = hashlib.sha256(
        _canonical({key: value for key, value in doc.items() if key != "digest"}).encode("utf-8")).hexdigest()
    return doc


def recompute_parent(parent_run_id, children, faults=None, selected_profiles=None,
                     parent_suite=None):
    """父入口按冻结子清单重算两层判定。

    children: [{"suite", "checklist": freeze_checklist 产出, "results": [记录]}]；
    子清单项与记录按 suite 前缀重命名后合并，整体以 scope=full 重算，避免
    跨套件 check_id 冲突。子清单缺失、损坏或 items 为空时注入合成失败项
    （原因"子清单缺失"），父层判定为 FAIL，不静默丢弃；子清单全部缺失时
    同样失败，禁止空父判定通过。

    合成父清单 suite：parent_suite 显式入参优先，其次 PARENT_SUITE 环境变量
    （run.sh 调用处传真实套件名，直跑单套件入口 verdict.json suite 字段
    真实），缺省回退 "all"（历史编排入口语义不变）；仅影响输出 suite
    字段，判定语义不动。
    """
    items, records = [], []
    for child in children or []:
        child = child or {}
        checklist = child.get("checklist") or {}
        suite = checklist.get("suite") or child.get("suite") or "suite"
        child_items = list(checklist.get("items") or [])
        if not child_items:
            # 子清单缺失/损坏/为空：注入合成失败项，父层不得因静默丢弃而判
            # 通过（spec 第 8 节：报告缺失、损坏或未完成不能判本期通过）。
            missing_id = "%s/missing-checklist" % suite
            items.append({"check_id": missing_id, "layer": LAYER_BOTH, "required": True})
            records.append({"parent_run_id": parent_run_id, "run_id": parent_run_id,
                            "check_id": missing_id, "attempt": 1, "status": STATUS_FAIL,
                            "reason": "子清单缺失: %s" % suite, "target": {}})
            continue
        for item in child_items:
            renamed = dict(item)
            renamed["check_id"] = "%s/%s" % (suite, item.get("check_id"))
            items.append(renamed)
        for record in child.get("results") or []:
            renamed = dict(record)
            renamed["parent_run_id"] = parent_run_id
            renamed["check_id"] = "%s/%s" % (suite, record.get("check_id"))
            records.append(renamed)
    suite_name = (parent_suite or os.environ.get("PARENT_SUITE") or "all").strip() or "all"
    return evaluate({"run_id": parent_run_id, "suite": suite_name, "items": items}, records,
                    scope="full", faults=faults, selected_profiles=selected_profiles)


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError) as exc:
        raise ValueError("无法读取 JSON 文件 %s: %s" % (path, exc)) from exc


def main(argv=None):
    """CLI 入口（宿主执行）。

    - evaluate: 清单 + 结果 → 两层判定 JSON（stdout）。
    - freeze:   清单项 → 冻结清单（含摘要）JSON。

    退出码：0=两层 PASS（或直跑 e2e PASS），3=存在 BLOCKED 且无 FAIL，
    2=其他未通过或清单/用法错误。
    """
    parser = argparse.ArgumentParser(prog="e2e_verdicts", description="E2E 双层判定（宿主纯函数）")
    sub = parser.add_subparsers(dest="command", required=True)
    p_eval = sub.add_parser("evaluate", help="清单+结果 → 两层判定 JSON")
    p_eval.add_argument("--checklist", required=True, help="冻结检查清单 JSON 路径")
    p_eval.add_argument("--results", required=True, help="结果记录 JSON 路径（列表或 {records: [...]}）")
    p_eval.add_argument("--scope", default="full", choices=("full", "partial"),
                        help="full=覆盖整期；partial=直跑未覆盖整期")
    p_eval.add_argument("--faults", default=None, help="运行级故障 JSON 路径（安全/清理/报告）")
    p_freeze = sub.add_parser("freeze", help="冻结检查清单（计算摘要）")
    p_freeze.add_argument("--suite", required=True)
    p_freeze.add_argument("--run-id", required=True)
    p_freeze.add_argument("--items", required=True, help="清单项 JSON 路径")
    args = parser.parse_args(argv)

    try:
        if args.command == "freeze":
            doc = freeze_checklist(args.run_id, args.suite, _load_json(args.items))
            print(json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        checklist = _load_json(args.checklist)
        data = _load_json(args.results)
        records = data.get("records") if isinstance(data, dict) else data
        faults = _load_json(args.faults) if args.faults else []
        blob = evaluate(checklist, records, scope=args.scope, faults=faults)
    except ValueError as exc:
        sys.stderr.write("e2e_verdicts: %s\n" % exc)
        return 2
    print(json.dumps(blob, ensure_ascii=False, indent=2, sort_keys=True))
    if VERDICT_FAIL in (blob["delivery_verdict"], blob["e2e_verdict"]):
        return 2
    if blob["e2e_verdict"] == VERDICT_PASS and blob["delivery_verdict"] in (VERDICT_PASS, VERDICT_NOT_EVALUATED):
        return 0
    return 3


if __name__ == "__main__":
    sys.exit(main())
