"""隔离预检纯函数核心：目标归属解析、资源清单与写前阻断判定。

本模块只做宿主只读解析与判定，不执行任何写操作；仅允许 docker compose
ps/config（可带 -p/-f/--project-directory 只读定位参数）、docker inspect
与 HTTP GET 自检。isolation_failure 与 dependency_missing 是相互独立的
结论类型：共享实例误配、归属未知或只读预检命令失败一律 isolation_failure，
不得降级为 dependency_missing；run_id 或端口差异本身不构成隔离证明。

身份复核为两段式（spec 第 2 节修订条款）：容器实例 ID（container_ids）
绑定本轮重建事实——重建前比对允许 ID 变化并记为 rebuild_evidence（复核
基线随重建重 derive），写入前/清理复核要求 ID 与基线锁定一致，不一致即
漂移（疑似易手）；解析失败（命令错误证据非空）不得返回匹配，一律
REVERIFY_REQUIRED。
"""
import argparse
import ipaddress
import json
import subprocess
import sys
import urllib.request
from urllib.parse import urlsplit

ISOLATED = "isolated"
ISOLATION_FAILURE = "isolation_failure"
DEPENDENCY_MISSING = "dependency_missing"
REVERIFY_REQUIRED = "reverify_required"
USAGE_EXIT = 4

ENV_EXCLUSIVE = "exclusive"
ENV_SHARED = "shared"
ENV_UNKNOWN = "unknown"
ENV_ABSENT = "absent"

# 环境判定的严重度：同一清单命中多项时取最严重者
_ENV_PRIORITY = {ENV_EXCLUSIVE: 0, ENV_ABSENT: 1, ENV_UNKNOWN: 2, ENV_SHARED: 3}

# 共享配置写：只能落在已证明本轮独占的专用实例
SHARED_CONFIG_WRITE_KINDS = frozenset(
    {"provider_activation", "compose_override", "evaluation_config_restore"}
)

# compose 只读子命令白名单：按位置判定，跳过旗标后的首个位置 token 必须是子命令本身
COMPOSE_READ_ONLY_SUBCOMMANDS = ("ps", "config")

# compose 全局旗标中需要取值的集合：位置判定时连同取值一起跳过
_COMPOSE_VALUE_FLAGS = frozenset(
    {"-p", "--project-name", "-f", "--file", "--project-directory", "--format"}
)


def _is_read_only_command(cmd):
    if len(cmd) < 2 or cmd[0] != "docker":
        return False
    if cmd[1] == "inspect":
        return True
    if cmd[1] == "compose":
        rest = cmd[2:]
        idx = 0
        while idx < len(rest):
            token = rest[idx]
            if token in _COMPOSE_VALUE_FLAGS:
                idx += 2  # 取值旗标连同取值一起跳过
            elif token.startswith("-"):
                idx += 1  # 不取值的旗标直接跳过
            else:
                # 第一个位置 token 即子命令：docker compose -p X rm -f ps 在此被判为 rm
                return token in COMPOSE_READ_ONLY_SUBCOMMANDS
        return False
    return False


class _GuardParser(argparse.ArgumentParser):
    """用法错误使用独立退出码 4，与 isolation_failure 的退出码 2 区分。"""

    def error(self, message):
        self.print_usage(sys.stderr)
        sys.stderr.write("e2e_isolation: %s\n" % message)
        raise SystemExit(USAGE_EXIT)


def default_runner(cmd):
    """宿主只读命令执行器：白名单之外一律拒绝。"""
    if not _is_read_only_command(cmd):
        raise RuntimeError("预检仅允许宿主只读命令，拒绝执行: %s" % " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError("只读预检命令失败(退出码 %d): %s" % (proc.returncode, " ".join(cmd)))
    return proc.stdout


def _default_http_get(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            # body 供 provider 注册表回读解析（T22 端点事实来源升级）；限长
            # 读取防异常响应撑爆内存。
            body = resp.read(65536).decode("utf-8", "replace")
            return {"status": resp.status, "body": body}
    except Exception:
        return None


def _json_entries(text):
    text = (text or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = [json.loads(line) for line in text.splitlines() if line.strip()]
    if isinstance(data, dict):
        data = [data]
    return [entry for entry in data if isinstance(entry, dict)]


def _compose_command(sub, config):
    """生成钉定目标项目的只读 compose 命令。

    -p/-f/--project-directory 是 compose 根命令旗标，必须置于子命令之前
    （docker compose v2+ 不接受子命令后的 -p 简写）；子命令与 --format 置于旗标后。
    """
    cmd = ["docker", "compose", "-p", config.get("compose_project") or ""]
    if config.get("compose_file"):
        cmd += ["-f", config["compose_file"]]
    if config.get("project_dir"):
        cmd += ["--project-directory", config["project_dir"]]
    cmd += [sub, "--format", "json"]
    return cmd


def _base_url_port(url):
    """base_url 无显式端口时按 scheme 映射默认端口；无法推断返回 None 保持 fail-closed。"""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.port:
        return parts.port
    scheme = (parts.scheme or "").lower()
    if scheme == "https":
        return 443
    if scheme == "http":
        return 80
    return None


def _url_host(url):
    """URL host 归一化：小写、去除 IPv6 方括号；无法解析返回 None。"""
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return None
    host = (parts.hostname or "").strip().lower()
    return host or None


def _is_loopback_host(host):
    """本机回环判定：localhost 与 127.0.0.0/8、::1 等回环地址。"""
    host = (host or "").strip("[]").lower()
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _endpoint_state(endpoint, confirmed=False):
    """Provider/投递端点归属核对口径：本轮显式声明且为本机回环地址方可进入
    核对；为空（missing）或指向非回环地址（foreign）均视为未核对——回环之
    外的端点无法证明本轮所有权。回环+声明还需实际运行配置核对（T22）：
    confirmed=True（注册表回读命中 / 与已证明归属的 base_url 同源）→ ok，
    否则 self_attested（自证，写轮次须显式 ACK 才放行）。"""
    text = str(endpoint or "").strip()
    if not text:
        return "missing"
    host = _url_host(text)
    if not host or not _is_loopback_host(host):
        return "foreign"
    return "ok" if confirmed else "self_attested"


def _same_origin(url_a, url_b):
    """同源判定：scheme/host/port 一致（忽略路径与尾斜杠差异）。"""
    if not url_a or not url_b:
        return False
    try:
        parts_a = urlsplit(str(url_a))
        parts_b = urlsplit(str(url_b))
    except ValueError:
        return False
    host_a = (parts_a.hostname or "").lower()
    host_b = (parts_b.hostname or "").lower()
    if not host_a or not host_b or host_a != host_b:
        return False
    if (parts_a.scheme or "").lower() != (parts_b.scheme or "").lower():
        return False
    return _base_url_port(str(url_a)) == _base_url_port(str(url_b))


def resolve_targets(config):
    """只读解析本轮目标：HTTP 目标、compose 项目、容器、卷、provider/投递端点。

    config 需含 base_url 与 compose_project；可选 compose_file/project_dir
    钉定 compose 上下文（映射为 -f/--project-directory 只读参数）；
    runner/http_get 可注入以便单测。每条只读命令失败记入 errors 证据，
    不静默吞掉；单测注入的 runner 异常同样留痕。
    """
    runner = config.get("runner") or default_runner
    declared = config.get("compose_project") or ""
    base_url = config.get("base_url") or ""
    errors = []

    def run_checked(cmd):
        try:
            return runner(cmd)
        except Exception as exc:
            errors.append(
                {"command": list(cmd), "error": str(exc) or exc.__class__.__name__}
            )
            return None

    actual = None
    containers = []
    container_ids = set()
    published_ports = set()
    volumes = []

    cfg_cmd = _compose_command("config", config)
    cfg_out = run_checked(cfg_cmd)
    if cfg_out:
        try:
            actual = json.loads(cfg_out).get("name") or None
        except (json.JSONDecodeError, AttributeError):
            errors.append({"command": cfg_cmd, "error": "compose config 输出不是合法 JSON"})

    ps_cmd = _compose_command("ps", config)
    ps_out = run_checked(ps_cmd)
    if ps_out:
        try:
            for entry in _json_entries(ps_out):
                name = entry.get("Name") or entry.get("name") or entry.get("Service")
                if not name:
                    continue
                containers.append(name)
                # 真实 docker compose ps --format json 的 Labels 是逗号分隔
                # 的 k=v 字符串（单测注入的 dict 形状仅存在于桩环境）
                labels = entry.get("Labels")
                label_project = None
                if isinstance(labels, dict):
                    label_project = labels.get("com.docker.compose.project")
                elif isinstance(labels, str) and labels:
                    label_project = next(
                        (kv.split("=", 1)[1]
                         for kv in labels.split(",")
                         if kv.strip().startswith("com.docker.compose.project=")),
                        None)
                if label_project:
                    # 容器标签反映真实归属，优先于 config 报告值
                    actual = label_project
                for pub in entry.get("Publishers") or []:
                    port = pub.get("PublishedPort")
                    if isinstance(port, int) and port > 0:
                        published_ports.add(port)
        except Exception as exc:
            # ps 解析异常时清空已收集结果，保持 fail-closed
            containers = []
            published_ports = set()
            errors.append(
                {"command": ps_cmd, "error": str(exc) or exc.__class__.__name__}
            )

    if containers:
        inspect_cmd = ["docker", "inspect"] + containers
        inspect_out = run_checked(inspect_cmd)
        if inspect_out:
            try:
                for entry in _json_entries(inspect_out):
                    # 容器实例 Id（T22 两段式身份）：绑定本轮重建事实
                    instance_id = str(entry.get("Id") or "").strip()
                    if instance_id:
                        container_ids.add(instance_id)
                    for mount in entry.get("Mounts") or []:
                        mtype = str(mount.get("Type") or "").strip().lower()
                        writable = bool(
                            mount.get("RW", not mount.get("RO", False)))
                        if mtype == "bind" or (
                                not mount.get("Name") and mount.get("Source")):
                            # bind mount 盲区修复（T18）：宿主源路径进共享
                            # 卷比对，与命名卷共享判定同构（前缀匹配）。
                            source = mount.get("Source")
                            if not source:
                                continue
                            entry_out = {
                                "name": source, "type": "bind",
                                "writable": writable}
                            # T22：docker.sock 可写挂载仅告警不阻断（本轮
                            # 不做硬校验，缺口登记 spec-261219，归 T30）
                            if writable and \
                                    source.rstrip("/").endswith("docker.sock"):
                                entry_out["warning"] = (
                                    "docker.sock 可写挂载暴露宿主 Docker 控"
                                    "制面；本轮未做硬校验（spec-261219 完整"
                                    "沙箱缺口，登记 T30）")
                            volumes.append(entry_out)
                            continue
                        vol = mount.get("Name")
                        if not vol:
                            continue
                        volumes.append(
                            {"name": vol, "type": mtype or "volume",
                             "writable": writable})
            except Exception as exc:
                volumes = []
                container_ids = set()
                errors.append(
                    {"command": inspect_cmd, "error": str(exc) or exc.__class__.__name__}
                )

    http_get = config.get("http_get") or _default_http_get
    reachable = False
    if base_url:
        try:
            probe = http_get(base_url)
            status = (probe or {}).get("status") or 0
            reachable = 200 <= status < 400
        except Exception:
            reachable = False

    # Provider 注册表回读（T22 端点实际运行配置核对）：经 base_url 自检
    # 接口 GET /chat/providers 回读运行实例的 provider 配置。失败不记入
    # errors（不毒化身份复核），仅落 provider_registry 证据供端点状态判定。
    provider_registry = {"ok": False, "endpoints": []}
    if base_url:
        registry_url = base_url.rstrip("/") + "/chat/providers"
        try:
            probe = http_get(registry_url) or {}
            body = probe.get("body")
            data = (json.loads(body)
                    if isinstance(body, str) and body.strip() else None)
            if isinstance(data, list):
                provider_registry = {
                    "ok": True,
                    "endpoints": sorted({
                        str(item.get("base_url") or "").strip()
                        for item in data
                        if isinstance(item, dict) and item.get("base_url")
                    }),
                }
        except Exception:
            provider_registry = {"ok": False, "endpoints": []}

    return {
        "http_target": {
            "url": base_url,
            "reachable": reachable,
            "published_ports": sorted(published_ports),
        },
        "compose_project": {"declared": declared, "actual": actual},
        "containers": containers,
        "container_ids": sorted(container_ids),
        "provider_registry": provider_registry,
        "volumes": volumes,
        "provider_endpoint": config.get("provider_endpoint"),
        "delivery_endpoint": config.get("delivery_endpoint"),
        "owned_projects": list(config.get("owned_projects") or []),
        "write_kinds": list(config.get("write_kinds") or []),
        "owned_conflict_ack": config.get("owned_conflict_ack") is True,
        "endpoint_self_attested_ack":
            config.get("endpoint_self_attested_ack") is True,
        "shared": {
            "projects": list(config.get("shared_projects") or []),
            "volumes": list(config.get("shared_volumes") or []),
        },
        "errors": errors,
    }


def _volume_matches_shared(vol, shared_volumes):
    """共享卷命中判定：命名卷/精确名称匹配；bind mount 宿主路径额外支持
    目录前缀匹配（与命名卷共享判定同构）。"""
    name = vol.get("name") or ""
    if not name:
        return False
    if name in shared_volumes:
        return True
    if (vol.get("type") or "") == "bind":
        for shared_path in shared_volumes or []:
            prefix = str(shared_path or "").rstrip("/")
            if prefix and name.startswith(prefix + "/"):
                return True
    return False


def build_manifest(run_id, targets):
    """构建资源清单并给出隔离结论：isolated / isolation_failure / dependency_missing。

    正向所有权语义（spec 第 2 节，2026-12-23 用户裁决）：isolated 结论须
    正向证据齐全——本轮 Compose 项目容器逐一绑定（含容器实例 Id，T22 两段
    式身份）、端口归属、挂载卷（命名卷与 bind mount 宿主路径）核对、HTTP
    目标 host 本机回环、声明写轮次的 Provider/投递端点归属核对。排除式声
    明（shared_projects 等）仅作额外失败信号，不参与 isolated 授权；项目归
    属三态：owned_projects 显式声明且与实际一致 → owned 放行（owned∩shared
    交集冲突记 ownership_conflict 告警，写轮次须显式 ACK，T22）；命中共享
    清单且未声明 owned → isolation_failure；两者皆非 → 归属未知拒绝（"声
    明为 none 即可授权"路径废弃）。
    """
    targets = targets or {}
    shared = targets.get("shared") or {}
    shared_projects = shared.get("projects") or []
    shared_volumes = shared.get("volumes") or []
    owned_projects = list(targets.get("owned_projects") or [])
    write_kinds = [kind for kind in (targets.get("write_kinds") or []) if kind]
    owned_conflict_ack = targets.get("owned_conflict_ack") is True
    endpoint_ack = targets.get("endpoint_self_attested_ack") is True
    project = targets.get("compose_project") or {}
    declared = project.get("declared") or ""
    actual = project.get("actual")
    http = targets.get("http_target") or {}
    containers = list(targets.get("containers") or [])
    container_ids = sorted(str(x) for x in (targets.get("container_ids") or []))
    volumes = list(targets.get("volumes") or [])
    provider_endpoint = targets.get("provider_endpoint")
    delivery_endpoint = targets.get("delivery_endpoint")
    registry = targets.get("provider_registry") or {}

    reasons = []
    environment = ENV_EXCLUSIVE

    def fail(env, reason):
        nonlocal environment
        reasons.append(reason)
        if _ENV_PRIORITY[env] > _ENV_PRIORITY[environment]:
            environment = env

    for error in targets.get("errors") or []:
        fail(
            ENV_UNKNOWN,
            "只读预检命令失败，归属无法核实: %s (%s)"
            % (" ".join(error.get("command") or []), error.get("error")),
        )

    # 项目归属三态（正向所有权）：仅在实例实际运行（容器可核实）时判定；
    # compose config 报告的项目名不代表实例存在，无容器时归属无从谈起，
    # 走 dependency_missing（不存在）或可达性（可达但无归属）登记路径。
    # owned∩shared 交集冲突（T22）：owned 命中即短路会让同名声明无告警
    # 直接授权——交集显式化为 ownership_conflict 告警；本地实跑路径保持
    # 放行，写轮次须 N_AGENT_E2E_OWNED_CONFLICT_ACK=1 显式确认。
    ownership = None
    ownership_conflict = False
    if declared and containers:
        in_owned = declared in owned_projects
        in_shared = declared in shared_projects
        if in_owned:
            ownership = "owned"
            if in_shared:
                ownership_conflict = True
                reasons.append(
                    "owned∩shared 交集冲突: %s 同时声明为本轮 owned 与共享清"
                    "单成员；保持本地实跑路径放行，写轮次须以 "
                    "N_AGENT_E2E_OWNED_CONFLICT_ACK=1 显式确认" % declared)
        elif in_shared:
            ownership = "shared"
            fail(ENV_SHARED, "显式指向共享 compose 项目且未声明本轮 owned: %s" % declared)
        else:
            ownership = "unknown"
            fail(
                ENV_UNKNOWN,
                "compose 项目归属未知: 未声明为本轮 owned 项目且不在共享清单"
                "核对范围: %s（如为本轮自有重建目标，请以 owned_projects/"
                "N_AGENT_E2E_OWNED_PROJECT 显式声明所有权）" % declared,
            )

    if not declared:
        fail(ENV_UNKNOWN, "未声明本轮目标 compose 项目，归属未知")
    elif actual is not None and declared and actual != declared:
        fail(ENV_UNKNOWN, "compose 项目不匹配: 声明 %s 实际 %s" % (declared, actual))

    # HTTP 目标 host 归一化：仅允许本机回环地址（与预检单一来源绑定）。
    host = _url_host(http.get("url") or "")
    if not host or not _is_loopback_host(host):
        fail(
            ENV_UNKNOWN,
            "HTTP 目标 host 非本机回环地址，归属无法核实: %s"
            % (http.get("url") or "<empty>"),
        )

    port = _base_url_port(http.get("url") or "")
    published = http.get("published_ports") or []
    if containers:
        if port is None or port not in published:
            fail(ENV_UNKNOWN, "base_url 未由声明项目容器发布端口提供服务，指向非本轮登记目标")
    elif http.get("reachable"):
        fail(ENV_UNKNOWN, "base_url 可达但不属于本轮声明项目，指向非本轮登记目标")
    else:
        fail(ENV_ABSENT, "专用实例不存在: 声明项目无运行容器且 HTTP 目标不可达")

    for vol in volumes:
        if vol.get("writable") and _volume_matches_shared(vol, shared_volumes):
            fail(ENV_SHARED, "共享卷出现写挂载: %s" % vol.get("name"))

    # Provider/投递端点归属核对（T22 事实来源升级）：声明写轮次（写种类非
    # 空）而端点未核对或为空 → 写入前阻断（实例不存在时不阻断，保持
    # dependency_missing 登记）；无写轮次记 endpoint_unverified，不阻断只读
    # 检查。ok 口径 = 声明 + 回环 + 实际运行配置核对：provider 经注册表回读
    # （GET /chat/providers）命中声明端点，delivery 与已证明归属的 base_url
    # 同源；缺事实记 self_attested，写轮次经显式 ACK 覆盖（与冲突 ACK 同模
    # 式，missing/foreign 不可覆盖）。
    registry_ok = bool(registry.get("ok"))
    registry_endpoints = list(registry.get("endpoints") or [])
    provider_text = str(provider_endpoint or "").strip()
    provider_confirmed = bool(
        registry_ok and provider_text and provider_text in registry_endpoints)
    base_url_text = http.get("url") or ""
    delivery_confirmed = bool(
        delivery_endpoint and _same_origin(delivery_endpoint, base_url_text))
    endpoint_states = {
        "provider": _endpoint_state(provider_endpoint, provider_confirmed),
        "delivery": _endpoint_state(delivery_endpoint, delivery_confirmed),
    }
    states = list(endpoint_states.values())
    if all(state == "ok" for state in states):
        endpoints_verified = True
    elif endpoint_ack and all(state in ("ok", "self_attested") for state in states):
        endpoints_verified = True
    else:
        endpoints_verified = False
    endpoint_verification = "verified" if endpoints_verified else "endpoint_unverified"
    if write_kinds and containers and not endpoints_verified:
        fail(
            ENV_UNKNOWN,
            "本轮声明将执行写操作(%s)但 Provider/投递端点未核对或为空"
            "(provider=%s delivery=%s)，写入前阻断"
            % (",".join(sorted(set(write_kinds))),
               endpoint_states["provider"], endpoint_states["delivery"]),
        )

    # owned∩shared 交集冲突的写前确认门（T22）：与端点门同模式，未显式
    # ACK 不放行写轮次；无写轮次仅告警不阻断。
    if write_kinds and containers and ownership_conflict and not owned_conflict_ack:
        fail(
            ENV_UNKNOWN,
            "本轮声明将执行写操作(%s)且 owned∩shared 交集冲突未显式确认"
            "(N_AGENT_E2E_OWNED_CONFLICT_ACK=1)，写入前阻断"
            % ",".join(sorted(set(write_kinds))),
        )

    if environment == ENV_ABSENT:
        conclusion = DEPENDENCY_MISSING
    elif environment in (ENV_SHARED, ENV_UNKNOWN):
        conclusion = ISOLATION_FAILURE
    else:
        conclusion = ISOLATED

    return {
        "run_id": run_id,
        "http_target": {
            "url": http.get("url"),
            "reachable": bool(http.get("reachable")),
            "published_ports": sorted(published),
        },
        "compose_project": {"declared": declared, "actual": actual},
        "containers": containers,
        "container_ids": container_ids,
        "volumes": volumes,
        "provider_endpoint": provider_endpoint,
        "delivery_endpoint": delivery_endpoint,
        "owned_projects": sorted(set(owned_projects)),
        "write_kinds": sorted(set(write_kinds)),
        "ownership": ownership,
        "ownership_conflict": ownership_conflict,
        "owned_conflict_ack": owned_conflict_ack,
        "endpoint_verification": endpoint_verification,
        "endpoint_states": endpoint_states,
        "endpoint_self_attested_ack": endpoint_ack,
        "endpoint_evidence": {
            "provider_registry_ok": registry_ok,
            "provider_declared_in_registry": provider_confirmed,
            "delivery_matches_base_url": delivery_confirmed,
        },
        "shared": {"projects": list(shared_projects), "volumes": list(shared_volumes)},
        "errors": list(targets.get("errors") or []),
        "environment": environment,
        "conclusion": conclusion,
        "reasons": reasons,
    }


def classify_write(target, manifest):
    """写前阻断判定。返回 {verdict, conclusion, reason}；conclusion 为 None 表示无需归类。"""
    target = target or {}
    kind = target.get("kind") or ""
    name = target.get("name") or ""
    environment = (manifest or {}).get("environment")

    def result(verdict, conclusion, reason):
        return {"verdict": verdict, "conclusion": conclusion, "reason": reason}

    if kind == "read_only":
        return result("allow", None, "只读检查不需要隔离授权")
    if kind == "report":
        return result("allow", None, "本地独占脱敏失败报告允许写入: %s" % (name or kind))
    manifest = manifest or {}
    # 容器实例 ID 锁定（T22 两段式身份第二段）：调用方提供当前实例 ID 时
    # 必须与预检基线锁定一致，不一致按疑似易手处理，写入前阻断。
    if kind in SHARED_CONFIG_WRITE_KINDS or kind == "run_scoped":
        provided_ids = target.get("container_ids")
        if provided_ids is not None:
            baseline_ids = sorted(
                str(x) for x in (manifest.get("container_ids") or []))
            current_ids = sorted(str(x) for x in (provided_ids or []))
            if baseline_ids != current_ids:
                return result(
                    "reject",
                    ISOLATION_FAILURE,
                    "容器实例 ID 与预检基线不一致，疑似实例易手，写入前阻断: %s" % kind,
                )
        # owned∩shared 交集冲突显式确认门（T22，与端点门同模式）
        if manifest.get("ownership_conflict") and \
                not manifest.get("owned_conflict_ack"):
            return result(
                "reject",
                ISOLATION_FAILURE,
                "owned∩shared 交集冲突未显式确认(N_AGENT_E2E_OWNED_CONFLICT_"
                "ACK=1)，写入前阻断: %s" % kind,
            )
    if kind in SHARED_CONFIG_WRITE_KINDS:
        if environment == ENV_ABSENT:
            return result("reject", DEPENDENCY_MISSING, "无专用实例，禁止进入共享环境初始化或恢复路径: %s" % kind)
        if (manifest or {}).get("endpoint_verification") != "verified":
            return result(
                "reject",
                ISOLATION_FAILURE,
                "共享配置写要求 Provider/投递端点归属核对通过（本轮声明且本机"
                "回环），当前端点未核对或为空: %s" % kind,
            )
        if environment == ENV_EXCLUSIVE:
            return result("allow", None, "已证明本轮独占的专用实例允许共享配置写: %s" % kind)
        return result("reject", ISOLATION_FAILURE, "共享或归属未知环境禁止共享配置写: %s" % kind)
    if kind == "run_scoped":
        if environment == ENV_ABSENT:
            return result("reject", DEPENDENCY_MISSING, "无专用实例可承载 run 作用域写: %s" % (name or kind))
        if environment != ENV_EXCLUSIVE:
            return result(
                "reject",
                ISOLATION_FAILURE,
                "目标归属共享或未知，e2e- 前缀不构成授权: %s" % (name or kind),
            )
        # 三项前提均须显式布尔 True，truthy 但非 True 的值不构成证明
        if not (
            target.get("exclusive") is True
            and target.get("scheduler_scoped") is True
            and target.get("no_real_delivery") is True
        ):
            return result(
                "reject",
                ISOLATION_FAILURE,
                "run 作用域写需同时证明本轮独占、调度消费范围受限且无真实投递: %s" % (name or kind),
            )
        return result("allow", None, "run 作用域写三项前提均已证明: %s" % (name or kind))
    return result("reject", ISOLATION_FAILURE, "未知写类型默认拒绝: %s" % (kind or "<empty>"))


def _volume_identity(volumes):
    return sorted(
        {(v.get("name") or "", v.get("type") or "", bool(v.get("writable")))
         for v in volumes or []}
    )


def _http_identity(http):
    http = http or {}
    return {"url": http.get("url"), "published_ports": sorted(http.get("published_ports") or [])}


def _identity_snapshot(manifest):
    """manifest 侧身份快照（run_id 与 reachable 不参与身份比较）；container_ids
    为容器实例身份，参与 write-lock 锁定比较与 rebuild 事实记录（T22）。"""
    return {
        "compose_project": manifest.get("compose_project"),
        "containers": sorted(manifest.get("containers") or []),
        "container_ids": sorted(
            str(x) for x in (manifest.get("container_ids") or [])),
        "volumes": _volume_identity(manifest.get("volumes")),
        "http_target": _http_identity(manifest.get("http_target")),
        "provider_endpoint": manifest.get("provider_endpoint"),
        "delivery_endpoint": manifest.get("delivery_endpoint"),
    }


def _current_snapshot(targets):
    """当前 targets 侧身份快照，字段口径与 manifest 侧一致。"""
    return {
        "compose_project": targets.get("compose_project"),
        "containers": sorted(targets.get("containers") or []),
        "container_ids": sorted(
            str(x) for x in (targets.get("container_ids") or [])),
        "volumes": _volume_identity(targets.get("volumes")),
        "http_target": _http_identity(targets.get("http_target")),
        "provider_endpoint": targets.get("provider_endpoint"),
        "delivery_endpoint": targets.get("delivery_endpoint"),
    }


def verify_identity(manifest, current, write_lock=False):
    """重建/重定向/清理前的资源身份快照比对（两段式实例 ID 语义）。

    - fail-closed：当前解析携带命令错误证据时一律 REVERIFY_REQUIRED，不得
      返回匹配（spec 第 2 节修订条款：解析失败不得返回匹配），错误证据保留。
    - 容器实例 ID（container_ids）两段式（T22）：write_lock=False（重建前
      比对）允许 ID 变化并记入 rebuild_evidence（本轮重建事实），不算漂移；
      write_lock=True（写入前/清理复核）要求 ID 与基线锁定一致，不一致即
      漂移（疑似易手）。重启后的新基线由调用方重 derive（见 environment.sh
      e2e_isolation_verify 的 rebuild-allowed 基线刷新）。
    """
    before = _identity_snapshot(manifest or {})
    after = _current_snapshot(current or {})
    compare_fields = list(before) if write_lock else \
        [field for field in before if field != "container_ids"]
    drift = [
        {"field": field, "before": before[field], "after": after[field]}
        for field in compare_fields
        if before[field] != after[field]
    ]
    rebuild_evidence = []
    if not write_lock and before["container_ids"] != after["container_ids"]:
        rebuild_evidence = [{
            "field": "container_ids",
            "before": before["container_ids"],
            "after": after["container_ids"],
        }]
    current_errors = list((current or {}).get("errors") or [])
    if current_errors:
        return {
            "matched": False,
            "conclusion": REVERIFY_REQUIRED,
            "drift": drift,
            "rebuild_evidence": rebuild_evidence,
            "errors": current_errors,
            "reason": "当前解析携带命令错误证据，身份复核 fail-closed"
                      "（解析失败不得返回匹配），须重新验证"
                      "；身份比对基于部分失败的解析结果",
        }
    if drift:
        return {
            "matched": False,
            "conclusion": REVERIFY_REQUIRED,
            "drift": drift,
            "rebuild_evidence": rebuild_evidence,
            "errors": current_errors,
            "reason": "资源身份快照不一致，放行写入前须重新验证",
        }
    return {
        "matched": True,
        "conclusion": ISOLATED,
        "drift": [],
        "rebuild_evidence": rebuild_evidence,
        "errors": current_errors,
        "reason": "资源身份一致" + (
            "；容器实例 ID 随本轮重建重 derive" if rebuild_evidence else ""),
    }


def _split_csv(value):
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def _load_manifest(path):
    """读取预检清单；不可读/非法时返回 (None, 原因)，调用方按失权处理。"""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        return None, str(exc) or exc.__class__.__name__
    if not isinstance(data, dict):
        return None, "manifest 不是 JSON 对象"
    return data, None


def _add_target_args(parser):
    """guard/verify 共用的目标钉定参数（全部映射为宿主只读命令参数）。"""
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--compose-project", required=True)
    parser.add_argument("--compose-file", default=None, help="钉定 compose 文件（-f，只读定位）")
    parser.add_argument("--project-dir", default=None, help="钉定项目目录（--project-directory，只读定位）")
    parser.add_argument("--shared-projects", default="", help="逗号分隔的共享 compose 项目名")
    parser.add_argument("--shared-volumes", default="", help="逗号分隔的共享卷名（bind mount 宿主路径支持前缀匹配）")
    parser.add_argument("--provider-endpoint", default=None)
    parser.add_argument("--delivery-endpoint", default=None)


def _add_guard_extra_args(parser):
    """guard 专属的正向所有权判定输入（verify 身份比对不使用）。"""
    parser.add_argument(
        "--owned-projects", default="",
        help="逗号分隔的本轮自有重建目标 compose 项目名（正向所有权声明）")
    parser.add_argument(
        "--write-kinds", default="",
        help="本轮声明将执行的写操作种类（非空时要求 Provider/投递端点核对通过）")
    parser.add_argument(
        "--owned-conflict-ack", action="store_true",
        help="owned∩shared 交集冲突显式确认（N_AGENT_E2E_OWNED_CONFLICT_ACK=1）")
    parser.add_argument(
        "--endpoint-self-attested-ack", action="store_true",
        help="端点自证显式确认（N_AGENT_E2E_ENDPOINT_SELF_ATTESTED_ACK=1）")


def main(argv=None, runner=None, http_get=None):
    """CLI 入口（宿主只读）。

    - guard:  python3 tests/e2e/e2e_isolation.py guard --run-id ...
      解析目标归属并输出资源清单 JSON。
    - verify: python3 tests/e2e/e2e_isolation.py verify --manifest ...
      重建/重定向/恢复前的资源身份复核；--write-lock 时容器实例 ID 与基线
      锁定一致（写入前/清理复核，T22 两段式身份）。

    退出码契约：0=isolated/身份一致，2=isolation_failure/漂移须重验，
    3=dependency_missing，4=用法错误。runner/http_get 仅用于单测注入。
    """
    parser = _GuardParser(prog="e2e_isolation", description="E2E 隔离预检（宿主只读）")
    sub = parser.add_subparsers(dest="command", required=True)
    guard = sub.add_parser("guard", help="解析目标归属并输出资源清单 JSON")
    guard.add_argument("--run-id", required=True)
    _add_target_args(guard)
    _add_guard_extra_args(guard)
    verify = sub.add_parser("verify", help="重启/恢复前后资源身份复核（宿主只读）")
    verify.add_argument("--manifest", required=True, help="guard 产出的资源清单路径")
    verify.add_argument(
        "--write-lock", action="store_true",
        help="写入前/清理复核：容器实例 ID 与基线锁定一致（T22 两段式身份）")
    _add_target_args(verify)
    args = parser.parse_args(argv)

    config = {
        "base_url": args.base_url,
        "compose_project": args.compose_project,
        "compose_file": args.compose_file,
        "project_dir": args.project_dir,
        "shared_projects": _split_csv(args.shared_projects),
        "shared_volumes": _split_csv(args.shared_volumes),
        "provider_endpoint": args.provider_endpoint,
        "delivery_endpoint": args.delivery_endpoint,
        "owned_projects": _split_csv(getattr(args, "owned_projects", "") or ""),
        "write_kinds": _split_csv(getattr(args, "write_kinds", "") or ""),
        "owned_conflict_ack": bool(getattr(args, "owned_conflict_ack", False)),
        "endpoint_self_attested_ack": bool(
            getattr(args, "endpoint_self_attested_ack", False)),
    }
    if runner is not None:
        config["runner"] = runner
    if http_get is not None:
        config["http_get"] = http_get

    if args.command == "guard":
        manifest = build_manifest(args.run_id, resolve_targets(config))
        print(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True))
        if manifest["conclusion"] == ISOLATED:
            return 0
        if manifest["conclusion"] == DEPENDENCY_MISSING:
            return 3
        return 2

    # verify：清单不可读/非法时按失去所有权处理（fail-closed）
    manifest, load_error = _load_manifest(args.manifest)
    current = resolve_targets(config)
    if manifest is None:
        result = {
            "matched": False,
            "conclusion": REVERIFY_REQUIRED,
            "drift": [],
            "errors": [{"error": load_error}],
            "reason": "预检清单不可读，按失去所有权处理",
        }
    else:
        result = verify_identity(
            manifest, current,
            write_lock=bool(getattr(args, "write_lock", False)))
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result["matched"] else 2


if __name__ == "__main__":
    sys.exit(main())
