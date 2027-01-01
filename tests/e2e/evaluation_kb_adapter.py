# tests/e2e/evaluation_kb_adapter.py
"""KB 隔离索引 E2E 适配器（plan-261222 T8 容器侧接线）。

T7 适配器契约（evaluation_kb_checker.py docstring）的 Docker 内绑定：本模块
以只读方式挂载到独立 n-agent 容器执行，绑定 KB 客户端真实端口
（N_AGENT_KB_BASE_URL，N-KB 独立服务），实现 import_index/wait_ready 契约并
绑定本轮真实测试索引；routed_index_id != 本轮 index_id 即判默认库回退阻断；
捕获点按 item_id 在适配器补版本前捕获同次实际请求和原始响应（禁止二次查询
替代）；账本使用本轮 scratch 库并复用生产 query_results_page 签名分页读取。

隔离纪律（spec-261222 第 2/3 节）：

- 首次外部写入前必须完成只读路由探测（共享资源仅允许只读检查）；探测
  无法证明 N-KB 支持本轮 index_id 的显式路由时阻断，零外部写入（禁止把
  语料导入默认知识库）；
- KB 隔离无法建立不豁免、不延期：检查项记 FAIL（环境/契约错误中止质量
  结论），整轮判定不得输出 PASS；
- 实验执行经真实编排（EvaluationExperimentRunner + KBDirectTargetRunner
  注入本轮索引检索闭包），不调用被测计分函数生成期望值。

宿主可单测：app.* 仅在容器执行路径内惰性导入；纯函数（路由证据判定、
query-用例映射、检索请求构造）在宿主 pytest 锁定。真实链路核验归 Phase 5
结果验收（专用 Docker 环境实机运行）。

CLI（容器内执行）::

    python3 evaluation_kb_adapter.py
    退出码：0=verdict pass；2=blocked/fail；4=用法/环境读取错误
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import shutil
from pathlib import Path
import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Mapping, Sequence

# KB 隔离检查的固定契约（与 evaluation_e2e.sh 冻结清单对齐）
METRIC_KB_RECALL_AT_5 = "kb.recall_at_5"
METRIC_VERSION = "v1"
KB_LEDGER_PREFIX = "/app/locals/eval-e2e-kb-ledger"
KB_INDEX_PREFIX = "e2e-kb-index"
ROUTING_PROBE_QUERY = "e2e-isolation-routing-probe"


# ---------------------------------------------------------------------------
# 纯函数（宿主 pytest 锁定）
# ---------------------------------------------------------------------------


def evaluate_routing_probe(response: Any, *, index_id: str) -> dict[str, Any]:
    """只读路由探测证据判定（routed_index_id 契约）。

    响应必须携带 evaluation_context.routed_index_id（或等价 index_id 证据）
    且等于本轮 index_id；缺失或不符即判默认库回退阻断——本轮索引路由无法
    证明，禁止导入/查询默认知识库，阻断时零外部写入。
    """
    reasons: list[str] = []
    routed = None
    if isinstance(response, Mapping):
        context = response.get("evaluation_context")
        if isinstance(context, Mapping):
            routed = context.get("routed_index_id") or context.get("index_id")
    if routed is None:
        reasons.append(
            "路由证据缺失：N-KB 响应未回带 routed_index_id（无法证明隔离索引路由）")
    elif routed != index_id:
        reasons.append(
            f"路由证据不符：routed_index_id={routed!r} != 本轮 index_id={index_id!r}")
    if reasons:
        reasons.append(
            "默认库回退阻断：未证明本轮测试索引路由，禁止导入/查询默认知识库"
            "（阻断时零外部写入）")
        return {"verdict": "blocked", "routed_index_id": routed, "reasons": reasons}
    return {"verdict": "pass", "routed_index_id": routed, "reasons": []}


def map_queries_to_cases(cases: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """冻结清单 query -> case_id 映射（捕获归属的唯一凭据）。

    query 必须在清单内唯一（同名 query 无法唯一归属即契约错误，禁止按
    时间猜配或借用其他用例）；多轮 case 取首轮 query（与清单核对口径
    一致，见 evaluation_kb_checker.verify_captured_requests）。
    """
    mapping: dict[str, str] = {}
    for case in cases or []:
        if not isinstance(case, Mapping):
            continue
        case_id = case.get("case_id")
        turns = (case.get("input") or {}).get("turns") or []
        if not case_id or not turns or not isinstance(turns[0], Mapping):
            continue
        query = turns[0].get("query")
        if not isinstance(query, str) or not query:
            continue
        if query in mapping and mapping[query] != case_id:
            raise ValueError(
                f"清单 query 不唯一，无法唯一归属（禁止按时间猜配）: {query!r} -> "
                f"{mapping[query]!r}/{case_id!r}")
        mapping[query] = str(case_id)
    return mapping


def build_retrieval_request(
    query: str, top_k: int, filters: Mapping[str, Any], *, index_id: str
) -> dict[str, Any]:
    """构造显式路由检索请求：filters 携带本轮 index_id（禁止默认库回退）。"""
    return {"query": query, "top_k": int(top_k),
            "filters": {**dict(filters or {}), "index_id": index_id}}


# ---------------------------------------------------------------------------
# 容器侧适配器（app.* / 网络 IO 仅在容器执行路径使用）
# ---------------------------------------------------------------------------


class RealKBAdapter:
    """T7 适配器契约的 N-KB 真实端口绑定。

    - import_index(corpus_payload, index_id) -> {index_version, routed_index_id,
      inventory}：语料文档经 N-KB /documents（multipart，run-scoped tags）上传
      并触发索引作业，清单经 /documents/{id}/chunks 读取（与语料逐片段核对
      由 checker 完成）；
    - wait_ready(index_id, timeout_seconds) -> bool：按实际上传文档 ID
      轮询 /documents/{id} 至索引终态，并逐文档核对隔离标签归属本轮
      索引（空上传清单/缺失/错索引/失败终态一律 fail-closed 返回 False）；
    - retrieve_with_capture：检索经 /retrieval/search 显式路由（filters 携带
      index_id），在补版本前按 item_id 捕获同次实际请求和原始响应（禁止
      二次查询替代）。

    import_index 前置条件：只读路由探测已通过（probe_routing verdict=pass）；
    未通过时调用 import/retrieve 属调用方契约错误。
    """

    def __init__(self, base_url: str, *, index_id: str, run_tag: str,
                 timeout_seconds: float = 150.0):
        self.base_url = base_url.rstrip("/")
        self.index_id = index_id
        self.run_tag = run_tag
        self.timeout_seconds = timeout_seconds
        self.captures: list[dict[str, Any]] = []
        # 冻结清单 query -> case_id 映射（容器内编排时由 run_isolated_kb_check
        # 注入；捕获 item_id 归属的唯一凭据，未映射 query 不产生捕获）
        self._case_by_query: dict[str, str] = {}
        # 实际上传到 N-KB 的文档 ID（wait_ready 就绪校验的唯一证据源，
        # 空清单 fail-closed：没有上传证据不得判就绪）
        self._document_ids: list[str] = []
        # 幂等缓存：容器内编排先导入后实验，checker 内部再次调用 import_index
        # 返回同一导入结果（不重复写入，物理身份同轮稳定）
        self._import_result: dict[str, Any] | None = None

    # -- HTTP 薄封装（stdlib urllib；KB 客户端真实端口） -------------------

    def _request_json(self, method: str, path: str, payload: Mapping[str, Any] | None = None,
                      *, raw_body: bytes | None = None,
                      content_type: str | None = None) -> Any:
        url = f"{self.base_url}{path}"
        data = raw_body if raw_body is not None else (
            json.dumps(payload or {}).encode("utf-8") if payload is not None else None)
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Content-Type", content_type or "application/json")
        request.add_header("X-Index-ID", self.index_id)
        with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
            body = response.read().decode("utf-8")
        return json.loads(body) if body else None

    # -- 契约方法 ---------------------------------------------------------

    def set_case_mapping(self, mapping: Mapping[str, str]) -> None:
        """注入冻结清单 query -> case_id 唯一映射（捕获 item_id 归属凭据）。

        由容器内编排（run_isolated_kb_check）在导入后、实验执行前调用；
        未映射 query 的检索不产生捕获（checker 按缺捕获判失败，不伪造归属）。
        """
        self._case_by_query = dict(mapping or {})

    async def probe_routing(self) -> dict[str, Any]:
        """只读路由探测（首次外部写入前）：filters 携带本轮 index_id，
        响应必须回带 routed_index_id 证据。共享资源仅允许只读检查。"""
        request = build_retrieval_request(ROUTING_PROBE_QUERY, 1, {}, index_id=self.index_id)
        response = await asyncio.to_thread(
            self._request_json, "POST", "/retrieval/search", request)
        return evaluate_routing_probe(response, index_id=self.index_id)

    async def import_index(self, corpus_payload: Mapping[str, Any],
                           index_id: str) -> dict[str, Any]:
        """导入本轮隔离测试索引（前置：probe_routing 已证明显式路由）。

        同轮幂等：首次导入后缓存结果，重复调用返回同一结果（不重复写入）。
        """
        if index_id != self.index_id:
            raise RuntimeError("导入前索引不匹配")
        if self._import_result is not None:
            return self._import_result
        if (await self.probe_routing())["verdict"] != "pass":
            raise RuntimeError("导入前索引不匹配")
        inventory = []
        # N-KB 上传即同步索引。每个冻结片段独立上传，禁止重切分后猜配身份。
        for doc in corpus_payload["documents"]:
            for chunk in doc["chunks"]:
                inventory.append(await self._upload_chunk(doc, chunk))
        response = await asyncio.to_thread(
            self._request_json, "POST", "/retrieval/search",
            build_retrieval_request(ROUTING_PROBE_QUERY, 1, {}, index_id=index_id))
        context = response["evaluation_context"]
        revision = context["corpus_revision"]
        for row in inventory:
            row["corpus_revision"] = revision
        self._import_result = {"index_version": revision,
                               "routed_index_id": context["routed_index_id"],
                               "inventory": inventory}
        return self._import_result

    async def _upload_chunk(self, doc, chunk):
        boundary = f"e2e-kb-{self.run_tag}"
        tags = f"e2e_run_tag={self.run_tag},e2e_index_id={self.index_id},source_revision={doc['document_revision']}"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{chunk["chunk_id"]}.txt"\r\n'
            f"Content-Type: text/plain\r\n\r\n{chunk['text']}\r\n"
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="tags"\r\n\r\n{tags}\r\n'
            f"--{boundary}--\r\n").encode()
        document = await asyncio.to_thread(
            self._request_json, "POST", "/documents", None, raw_body=body,
            content_type=f"multipart/form-data; boundary={boundary}")
        if document["status"] != "indexed" or document["tags"]["e2e_index_id"] != self.index_id:
            raise RuntimeError("文档未索引或索引标签不匹配")
        self._document_ids.append(document["id"])
        chunks = await asyncio.to_thread(
            self._request_json, "GET", f"/documents/{document['id']}/chunks", None)
        if len(chunks) != 1 or chunks[0]["text"] != chunk["text"]:
            raise RuntimeError("物理片段与冻结正文不一致")
        return {"source_revision": document["tags"]["source_revision"],
                "document_revision": hashlib.sha256(chunk["text"].encode()).hexdigest(),
                "chunk_id": chunks[0]["id"], "text": chunks[0]["text"]}

    async def wait_ready(self, index_id: str, timeout_seconds: float) -> bool:
        """就绪校验：按实际上传文档 ID 轮询 /documents/{id} 至索引终态，
        并逐文档核对隔离标签（tags.e2e_index_id）归属本轮索引。

        fail-closed：索引不匹配、未上传任何文档（无证据可校验）、文档
        缺失（预算内不可读）、标签不属于本轮索引（错索引）或进入失败
        终态，一律返回 False——"没拿到文档"不得被当作"已就绪"（与模块
        隔离纪律一致）。
        """
        if index_id != self.index_id:
            return False
        pending = list(dict.fromkeys(self._document_ids))
        if not pending:
            return False  # 空上传清单：没有任何实际上传文档可供校验
        deadline = time.monotonic() + max(timeout_seconds, 0.0)
        while True:
            for document_id in list(pending):
                try:
                    document = await asyncio.to_thread(
                        self._request_json, "GET",
                        f"/documents/{document_id}", None)
                except Exception:
                    if time.monotonic() >= deadline:
                        return False
                    continue  # 读取失败按未就绪处理，预算内重试
                if not isinstance(document, Mapping) or document.get("id") != document_id:
                    return False
                status = str(document.get("status") or "")
                tags = document.get("tags")
                if not isinstance(tags, Mapping) \
                        or tags.get("e2e_index_id") != self.index_id:
                    return False  # 错索引：文档不属于本轮隔离索引
                if status in ("indexed", "ready", "succeeded"):
                    pending.remove(document_id)
                elif status in ("failed", "error", "cancelled"):
                    return False
            if not pending:
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(min(0.2, max(deadline - time.monotonic(), 0.05)))

    async def retrieve_with_capture(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """显式路由检索 + 同次捕获（在补版本前，禁止二次查询替代）。

        item_id 归属：query 必须在冻结清单映射内唯一（map_queries_to_cases）；
        未映射的 query 属清单外请求，原样返回但不产生捕获（checker 按
        缺捕获判失败，不伪造归属）。
        """
        query = str(request.get("query") or "")
        item_id = self._case_by_query.get(query) or ""
        sent = build_retrieval_request(
            query, int(request.get("top_k") or 5),
            dict(request.get("filters") or {}), index_id=self.index_id)
        # N-KB 的业务过滤使用 tags 字典。捕获保留实际请求和响应。
        filters = dict(sent["filters"])
        index_id = filters.pop("index_id")
        sent["filters"] = {"index_id": index_id, "tags": filters}
        response = await asyncio.to_thread(
            self._request_json, "POST", "/retrieval/search", sent)
        context = response["evaluation_context"]
        if context.get("routed_index_id") != self.index_id:
            raise RuntimeError("检索路由证据缺失或漂移")
        if item_id:
            self.captures.append({"item_id": item_id, "request": sent,
                                  "response": copy.deepcopy(response)})
        trace_ref = (context.get("trace_ref") or {}) if isinstance(context, Mapping) else {}
        return {
            "retrieval_id": str((context or {}).get("retrieval_id") or ""),
            "trace_id": trace_ref.get("trace_id"),
            "span_id": trace_ref.get("span_id"),
            "corpus_revision": (context or {}).get("corpus_revision"),
            "results": list((response or {}).get("results") or []),
            "chunks": [],
        }

class ContainerWiring:
    """容器侧真实装配（app.* 惰性导入，仅 Docker 内执行；Phase 5 实机核验）。

    装配注入点：run_isolated_kb_check 的阶段顺序与 fail-closed 行为经
    wiring 可在宿主单测锁定（fake wiring），真实装配只做 import 与组装。
    """

    def __init__(self, run_tag: str):
        self.run_tag = run_tag
        self.base_url = os.environ.get("N_AGENT_KB_BASE_URL", "").rstrip("/")
        self.kb_enabled = os.environ.get("N_AGENT_KB_ENABLED", "") == "true"
        self.index_id = f"{KB_INDEX_PREFIX}-{run_tag}"
        self.checker_path = f"/app/locals/eval-e2e-kb-checker-{run_tag}.py"
        self.dataset_dir = f"/app/locals/eval-e2e-datasets-{run_tag}/kb-smoke-v1"
        self.ledger_path = f"{KB_LEDGER_PREFIX}-{run_tag}.db"
        self.snapshots_root = f"/app/locals/eval-e2e-kb-snapshots-{run_tag}"
        self.readiness_budget_seconds = 30.0

    def ready(self) -> str | None:
        """环境就绪核验；不满足返回原因（调用方阻断，零执行）。"""
        if not self.kb_enabled or not self.base_url:
            return ("KB 客户端未启用或 base_url 缺失"
                    "（N_AGENT_KB_ENABLED/N_AGENT_KB_BASE_URL）")
        if not os.path.isfile(self.checker_path) or not os.path.isdir(self.dataset_dir):
            return f"checker/数据集未拷入容器: {self.checker_path}/{self.dataset_dir}"
        return None

    def checker(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("kb_checker", self.checker_path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"checker 模块加载失败: {self.checker_path}")
        module = importlib.util.module_from_spec(spec)
        # dataclass 注解解析（dataclasses._is_type）依赖 sys.modules 注册；
        # 未注册时 sys.modules.get(cls.__module__) 为 None → AttributeError
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module

    def make_adapter(self) -> RealKBAdapter:
        return RealKBAdapter(self.base_url, index_id=self.index_id, run_tag=self.run_tag)

    def load_dataset(self, kb, manifest, corpus, isolation):
        """经生产 CLI 同源加载器读取数据集（app.* 惰性导入）。"""
        from app.interfaces.cli.commands.evaluate import _load_dataset_manifest

        mapping = kb.map_imported_chunks(manifest, corpus, isolation)
        derived = kb.derive_versioned_manifest(manifest, mapping)
        directory = Path(self.snapshots_root) / "dataset"
        shutil.copytree(self.dataset_dir, directory)
        path = directory / "manifest.json"
        path.write_text(json.dumps(derived, ensure_ascii=False))
        return _load_dataset_manifest(str(path))

    def build_runner(self, retrieve: Any) -> tuple[Any, Any]:
        """真实编排装配：KBDirectTargetRunner 注入本轮索引检索闭包（T7 契约），
        隔离账本（本轮 scratch 库）。返回 (runner, store)。"""
        from app.application.evaluation_service import EvaluationService
        from app.infrastructure.evaluation.evidence_store import LocalEvidenceStore
        from app.infrastructure.evaluation.store import SQLiteEvaluationStore
        from app.infrastructure.evaluation.target_runner import (
            KBDirectTargetRunner,
            build_frozen_environment,
            experiment_item_root_scope,
        )
        from app.application.evaluation_experiment import EvaluationExperimentRunner
        from app.application.evaluation_worker import EvaluationWorker
        from app.infrastructure.observability.logging import LogSanitizer

        store = SQLiteEvaluationStore(self.ledger_path)
        service = EvaluationService(store, enabled=True)
        os.makedirs(self.snapshots_root, exist_ok=True)
        self.service = service
        evidence = LocalEvidenceStore(self.snapshots_root, store)
        self.worker = EvaluationWorker(store, evaluator=None, evidence_store=evidence)
        runner = EvaluationExperimentRunner(
            service=service,
            ledger=store,
            target_runner=KBDirectTargetRunner(retrieve=retrieve),
            evidence=evidence,
            experiment_root_scope=experiment_item_root_scope,
            environment_fingerprint=build_frozen_environment,
            redactor=LogSanitizer().sanitize,
        )
        return runner, store

    async def execute_experiment(self, runner: Any, dataset: Any) -> Any:
        from app.application.evaluation_experiment import (
            DefinitionKey,
            ExecuteExperimentRequest,
        )

        await self.service.register_preset_definitions(None)
        report = await runner.execute(ExecuteExperimentRequest(
            dataset=dataset,
            name=f"e2e-kb-isolated-{self.run_tag}",
            target_config={},
            evaluator_set=(DefinitionKey(
                definition_id=METRIC_KB_RECALL_AT_5, definition_version=METRIC_VERSION),),
            replicates=1,
        ))
        while (job := await self.worker.claim()) is not None:
            await self.worker.process(job)
        return report


async def run_isolated_kb_check(run_tag: str, *,
                                wiring: Any | None = None) -> dict[str, Any]:
    """KB 隔离检查全流程（容器内执行；宿主单测经 wiring 注入锁定顺序）。

    阶段顺序 fail-closed（任一前置失败即返回，不执行后续阶段）：

      1. 环境就绪（容器内 KB 客户端/checker/数据集）；
      2. 只读路由探测（首次外部写入前，阻断时零写入）；
      3. 隔离索引导入 + 就绪 + 清单核对——先于实验执行：实验检索必须打到
         本轮已导入的真实测试索引，禁止对空索引/默认库执行；
      4. 真实编排执行实验（逐 item 捕获，隔离账本）；
      5. 复算/账本比对/切片质量（checker run_kb_check；其内部 import_index
         命中适配器幂等缓存，不重复写入）。

    返回 checker 兼容报告：{verdict, stage, reasons, stages}。
    """
    wiring = wiring or ContainerWiring(run_tag)
    not_ready = wiring.ready()
    if not_ready:
        return {"verdict": "blocked", "stage": "environment",
                "reasons": [not_ready], "stages": {}}
    kb = wiring.checker()

    adapter = wiring.make_adapter()
    # 阶段 2：只读路由探测（共享资源仅允许只读检查）
    probe = await adapter.probe_routing()
    if probe["verdict"] != "pass":
        return {"verdict": "blocked", "stage": "routing",
                "reasons": probe["reasons"], "stages": {"routing": probe}}

    manifest, corpus_bytes = kb.load_dataset(wiring.dataset_dir)
    corpus = json.loads(corpus_bytes)
    # 捕获归属凭据经公开 setter 注入（导入后、实验执行前）
    adapter.set_case_mapping(map_queries_to_cases(manifest.get("cases") or []))

    # 阶段 3：隔离索引导入（先于实验执行；导入失败不执行实验）
    isolation = await kb.import_isolated_index(
        adapter, corpus, index_id=wiring.index_id,
        readiness_budget_seconds=wiring.readiness_budget_seconds)
    if isolation["verdict"] != "pass":
        return {"verdict": "blocked", "stage": "isolation",
                "reasons": isolation["reasons"],
                "stages": {"routing": probe,
                           "isolation": {k: v for k, v in isolation.items()
                                         if k != "inventory"}}}

    # 阶段 4：真实编排执行实验（不调用被测计分函数生成期望值）
    runner, store = wiring.build_runner(adapter.retrieve_with_capture)
    dataset = wiring.load_dataset(kb, manifest, corpus, isolation)
    report = await wiring.execute_experiment(runner, dataset)
    experiment_id = str(getattr(report, "experiment_id", "") or "")
    if not experiment_id:
        return {"verdict": "fail", "stage": "experiment",
                "reasons": ["实验未返回 experiment_id"],
                "stages": {"routing": probe,
                           "isolation": {k: v for k, v in isolation.items()
                                         if k != "inventory"}}}

    # 阶段 5：复算/账本比对/切片质量
    async def query_page(*, experiment_id: str, cursor: str | None = None,
                         limit: int = 200):
        rows, next_cursor = await store.query_results_page(
            experiment_id=experiment_id, cursor=cursor, limit=limit)
        slots = {sample_id: (item.case_id, item.replicate)
                 for item in report.items for sample_id in item.sample_ids}
        linked = []
        for row in rows:
            job = await store.get_job(row["job_id"])
            case_id, replicate = slots[job["sample_id"]]
            linked.append({**row, "case_id": case_id, "replicate": replicate,
                           "typed_value_json": json.dumps(row["typed_value"])})
        return linked, next_cursor

    return await kb.run_kb_check(
        wiring.dataset_dir,
        index_adapter=adapter,
        query_page=query_page,
        experiment_id=experiment_id,
        index_id=wiring.index_id,
        captures=adapter.captures,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI 入口（容器内执行）：输出 JSON 报告，退出码 0/2/4。"""
    run_tag = os.environ.get("N_AGENT_E2E_KB_RUN_TAG", "")
    if not run_tag:
        sys.stderr.write("evaluation_kb_adapter: N_AGENT_E2E_KB_RUN_TAG 缺失\n")
        return 4
    try:
        report = asyncio.run(run_isolated_kb_check(run_tag))
    except Exception as exc:  # noqa: BLE001 - 操作失败结构化上报（不 traceback 泄敏）
        report = {"verdict": "fail", "stage": "execution",
                  "reasons": [f"KB 隔离检查执行失败: {type(exc).__name__}: {exc}"],
                  "stages": {}}
    print(json.dumps(report, ensure_ascii=False, default=str))
    return 0 if report.get("verdict") == "pass" else 2


if __name__ == "__main__":
    sys.exit(main())
