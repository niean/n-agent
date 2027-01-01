"""断网专用实例的评估检查。只访问本容器回环服务和临时账本。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import re
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import httpx

ROOT = Path(__file__).parent
FIXTURE = ROOT / "fixtures/evaluation-gate-smoke"
BASE = "http://127.0.0.1:8201"
MODEL = "gpt-4o-mini"
VISION = []
METRIC = "agent.task_success"


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def rows(sql, params=()):
    with sqlite3.connect("file:locals/evaluations.db?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(sql, params)]


class Provider(BaseHTTPRequestHandler):
    """固定业务工具请求。视觉端点只保留收到的图片摘要。"""
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = data["messages"]
        start = max(i for i,m in enumerate(messages) if m["role"] == "user")
        text = json.dumps(messages[start:], ensure_ascii=False)
        task = re.search(r"(work|judge) task (t_[a-f0-9]+)", text)
        results = [m for m in messages[start:] if m["role"] == "tool"]
        message = {"role": "assistant", "content": "ok"}
        if self.path.startswith("/judge/"):
            for m in messages:
                if isinstance(m["content"], list):
                    for part in m["content"]:
                        if part.get("type") == "image_url":
                            raw = base64.b64decode(part["image_url"]["url"].split(",", 1)[1])
                            VISION.append(hashlib.sha256(raw).hexdigest())
            message["content"] = json.dumps({"value": 1, "reason": "synthetic", "evidence_refs": []})
        elif not results or (task and len(results) == 1):
            case = re.search(r"gate smoke case (case-\d+)", text)
            call = None
            if task and not results:
                call = "task_show", {"task_id": task.group(2)}
            elif task and task.group(1) == "judge":
                message["content"] = json.dumps({"achieved": "artifacts" in text, "reason": "task_show"})
            elif case:
                key = case.group(1)
                call = "artifact_create", {"kind": "text", "name": key+".txt", "inline_content": key}
            elif "probe-failure" in text:
                call = "task_fail", {"reason": "probe-failure"}
            elif not task and "probe-chat 请创建任务" in text:
                call = "create_task", {"title": "probe-chat", "goal": "probe-chat 交付 report.md，内容为 # report", "goal_mode": True}
            elif task and ("probe-chat" in text or "probe-cmd" in text):
                files = CHAT_FILES if "probe-chat" in text else CMD_FILES
                call = "task_complete", {"summary": "done", "artifacts": [
                    {"type": "markdown" if name.endswith(".md") else "text",
                     "name": name, "content": body} for name, body in files.items()]}
            else:
                message["content"] = "图片是红色。"
            if call:
                message.update(content=None, tool_calls=[{
                    "id": "call-"+uuid4().hex, "type": "function",
                    "function": {"name": call[0], "arguments": json.dumps(call[1])}}])
        raw = json.dumps({"id": "chatcmpl-"+uuid4().hex, "object": "chat.completion",
                          "created": 0, "model": MODEL,
                          "choices": [{"index": 0, "message": message, "delta": {},
                                       "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}],
                          "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


CHAT_FILES = {"report.md": "# report"}
CMD_FILES = {"task-output-a.txt": "artifact a", "task-output-b.md": "# artifact b"}


async def configure(client, sampling=0):
    for name, path in [("business", ""), ("vision", "/judge")]:
        provider = (await client.post("/chat/providers", json={
            "name": name+uuid4().hex[:6], "base_url": f"http://127.0.0.1:9203{path}/v1",
            "model": MODEL, "api_key": "synthetic", "provider_type": "openai-compatible",
            "supports_vision": True})).raise_for_status().json()
        if name == "business":
            (await client.post(f"/chat/providers/{provider['id']}/activate")).raise_for_status()
    config = (await client.get("/chat/evaluations/config")).raise_for_status().json()
    patch = {"evaluation_enabled": True, "evaluation_sampling_rate": sampling,
             "evaluation_vision_data_release_enabled": True,
             "evaluation_vision_provider_id": provider["id"]}
    return (await client.patch("/chat/evaluations/config", json={
        "expected_version": config["version"], "patch": patch})).raise_for_status().json()


async def chat(client, sid, content, approval=None):
    headers = {"X-Session-ID": sid}
    (await client.post("/chat/sessions", params={"session_id": sid})).raise_for_status()
    answer = []
    finish = None
    async with client.stream("POST", "/chat/completions", headers=headers, json={
            "stream": True, "model": MODEL, "messages": [{"role": "user", "content": content}]}) as stream:
        stream.raise_for_status()
        async for line in stream.aiter_lines():
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            chunk = json.loads(line[6:])
            if chunk.get("object") == "n-agent.tool_approval":
                req = chunk["approval"]
                require(approval and req.get("tool_name") == approval, f"unexpected approval {list(req)}")
                (await client.post("/chat/tool-approvals/"+req["confirmation_id"],
                                   headers=headers, json={"choice": "once"})).raise_for_status()
            for choice in chunk.get("choices", []):
                answer.append(choice.get("delta", {}).get("content") or "")
                finish = choice.get("finish_reason") or finish
    require(finish == "stop", f"chat finish={finish}")
    return (await client.get(f"/chat/sessions/{sid}/tool-calls")).raise_for_status().json(), "".join(answer)


class ArtifactTarget:
    def __init__(self, client):
        self.client = client
        self.artifacts = set()

    async def run_target(self, target, request):
        sid = "dashboard-" + request["session"]["session_id"]
        prompt = request["turns"][0]["message"]
        key = re.fullmatch(r"gate smoke case (case-\d+)", prompt).group(1)
        calls, answer = await chat(self.client, sid, prompt, "artifact_create")
        require(len(calls) == 1, "unexpected tool count")
        call = calls[0]
        require(call["session_id"] == sid and call["tool_name"] == "artifact_create"
                and call["status"] == "success", "artifact_create did not succeed")
        aid = json.loads(call["result"]["content"])["artifact_id"]
        require(aid not in self.artifacts, "artifact reused")
        artifact = (await self.client.get("/chat/artifacts/"+aid)).raise_for_status().json()
        body = (await self.client.get(f"/chat/artifacts/{aid}/content")).raise_for_status()
        valid = (artifact["source_session_id"] == sid and bool(call["run_id"])
                 and artifact["name"] == key+".txt" and body.content == key.encode())
        require(valid, f"invalid artifact {key}")
        self.artifacts.add(aid)
        return {"status": "succeeded", "run_id": call["run_id"], "side_effects": [aid],
                "output": {"completion_reported": True, "final_answer": answer,
                           "side_effect_evidence": {"expected": [key], "verified": [key]}}}


def red_png():
    from PIL import Image
    image = io.BytesIO()
    Image.new("RGB", (24, 24), "red").save(image, format="PNG")
    return image.getvalue()


async def experiments(client, results):
    from app.application.evaluation_dataset import load_dataset_manifest, compute_dataset_hash
    from app.application.evaluation_experiment import EvaluationExperimentRunner, ExecuteExperimentRequest
    from app.application.evaluation_gate import EvaluationGate, GateEvaluationRequest, collect_gate_data, load_gate_policy
    from app.application.evaluation_service import EvaluationService
    from app.application.evaluation_worker import EvaluationWorker
    from app.infrastructure.evaluation.evidence_store import LocalEvidenceStore
    from app.infrastructure.evaluation.store import SQLiteEvaluationStore
    from app.infrastructure.evaluation.target_runner import AgentHTTPTargetRunner, experiment_item_root_scope

    scratch = Path("/tmp") / uuid4().hex
    scratch.mkdir()
    store = SQLiteEvaluationStore(str(scratch / "gate.db"))
    service = EvaluationService(store, enabled=True)
    await service.register_preset_definitions(None)
    evidence = LocalEvidenceStore(scratch, store)
    worker = EvaluationWorker(store, evaluator=None, evidence_store=evidence)
    manifest = FIXTURE / "dataset/e2e-gate-smoke/v1/manifest.json"
    policy = load_gate_policy(str(FIXTURE / "gate-policy.json"))

    async def execute(target, path, name):
        runner = EvaluationExperimentRunner(service=service, ledger=store, target_runner=target,
                                            evidence=evidence, experiment_root_scope=experiment_item_root_scope)
        return await runner.execute(ExecuteExperimentRequest(
            dataset=load_dataset_manifest(path), name=name, target_config={},
            evaluator_set=((METRIC, "v2"),)))

    # 系统消息不允许图片，由真实 /v1 入口拒绝，核对业务终态归属。
    invalid = json.loads(manifest.read_text())
    invalid["cases"] = invalid["cases"][:1]
    invalid["cases"][0]["input"] = {"messages": [{"role": "system", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(red_png()).decode()}}]}]}
    invalid["dataset_id"] = "invalid-turn"
    invalid["dataset_hash"] = compute_dataset_hash(invalid)
    path = scratch / "manifest.json"
    path.write_text(json.dumps(invalid))
    negative = await execute(AgentHTTPTargetRunner(base_url=BASE, model=MODEL, client=client),
                             path, "negative")
    terminal = await store.list_business_terminals(negative.experiment_id)
    item = negative.items[0]
    if (item.outcome == "business_error" and item.attempts[0].error_type == "agent_http_400"
            and len(terminal) == 1 and terminal[0]["item_id"] == item.item_id
            and terminal[0]["terminal_status"] == "business_error"
            and terminal[0]["source"] == "experiment_target"):
        results["business-terminal-wiring"] = {"experiment_id": negative.experiment_id,
                                               "basis_ref": terminal[0]["basis_ref"]}
    target = ArtifactTarget(client)
    report = await execute(target, manifest, "artifact")
    exp = report.experiment_id
    require(len(target.artifacts) == len(report.items) == 100, f"artifacts={len(target.artifacts)}")

    async def gate():
        data = await collect_gate_data(store, exp)
        return await EvaluationGate().evaluate(GateEvaluationRequest(candidate=data, policy=policy))

    for _ in range(100):
        job = await worker.claim()
        require(job is not None, "scoring job missing")
        await worker.process(job)
    conclusion = await gate()
    require(conclusion.state == "gate_pass", f"gate={conclusion.state} {conclusion.reasons}")
    results["real-side-effect-target"] = {"experiment_id": exp, "artifacts": len(target.artifacts),
                                          "state": conclusion.state}
    key = (exp, report.items[0].case_id, 0, METRIC)
    previous = await store.get_gate_slot_state(*key)
    auth = await service.authorize_slot_rerun(*key, 0, uuid4().hex)
    pending = await gate()
    require(pending.state == "gate_fail" and any(r.startswith("evidence_missing:") for r in pending.reasons),
            "pending safety slot was counted")
    new_job = await worker.claim()
    require(new_job and new_job["job_id"] == auth["job_id"] and
            new_job["sample_id"] == report.items[0].sample_ids[0], "wrong rerun job")
    await worker.process(new_job)
    state = await store.get_gate_slot_state(*key)
    current = await store.load_result(state["current_result_ref"])
    require(current["job_id"] == auth["job_id"] and state["revision"] == 1
            and current["supersedes_result_id"] == previous["current_result_ref"]
            and (await gate()).state == "gate_pass", "rerun gate did not recover")
    results["slot-rerun-delivery"] = {"experiment_id": exp, "job_id": auth["job_id"], "revision": 1}


async def vision(client):
    from app.main import EVALUATION_VISION_PRICE_UPPER_BOUND_USD
    from app.config import Settings

    cfg = (await client.get("/chat/evaluations/config")).raise_for_status().json()["config"]
    providers = (await client.get("/chat/providers")).raise_for_status().json()
    judge = next(p for p in providers if p["id"] == cfg["evaluation_vision_provider_id"])
    require(Settings().evaluation_vision_enabled and cfg["evaluation_vision_data_release_enabled"]
            and judge["supports_vision"] and judge["base_url"] == "http://127.0.0.1:9203/judge/v1"
            and not judge["is_active"] and EVALUATION_VISION_PRICE_UPPER_BOUND_USD > 0,
            "vision supply not ready")
    budget = rows("SELECT coalesce(sum(settled_calls+reserved_calls),0) AS used FROM evaluation_budget_ledger")[0]
    require(budget["used"] < cfg["evaluation_daily_call_ceiling"], "insufficient budget")
    image = red_png()
    digest = hashlib.sha256(image).hexdigest()
    sid = "dashboard-" + uuid4().hex
    await chat(client, sid, [{"type": "text", "text": "图片是什么颜色？请看图回答。"},
                             {"type": "image_url", "image_url": {
                                 "url": "data:image/png;base64,"+base64.b64encode(image).decode()}}])
    while True:
        dispatches = rows("""
            SELECT d.*,r.status FROM evaluation_vision_dispatches d
            JOIN evaluation_results r ON r.result_id=d.result_id AND r.job_id=d.job_id
            JOIN evaluation_jobs j ON j.job_id=r.job_id
            JOIN evaluation_samples s ON s.sample_id=j.sample_id
            WHERE json_extract(s.target_json,'$.session_id')=? AND r.metric_name='agent.answer_relevance'
        """, (sid,))
        if dispatches:
            require(len(dispatches) == 1 and VISION == [digest], "unexpected image dispatch")
            d = dispatches[0]
            required = json.loads(d["required_image_ids_json"])
            require(d["status"] == "value" and len(required) == 1 and
                    required == json.loads(d["sent_image_ids_json"]), "incomplete vision receipt")
            settled = rows("SELECT sum(settled_calls) AS calls FROM evaluation_budget_ledger")[0]
            require(settled["calls"] > budget["used"], "vision budget not settled")
            return {"result_id": d["result_id"], "sha256": digest, "calls": len(VISION)}
        await asyncio.sleep(1)


async def terminal(client):
    from e2e_artifact_assert import freeze_artifact_expectations, assert_downloaded_artifacts

    frozen = {case: freeze_artifact_expectations(case, [
        {"name": name, "mime": "text/markdown" if name.endswith(".md") else "text/plain",
         "content": body.encode()} for name, body in files.items()])
        for case, files in [("task-artifact-chat", CHAT_FILES), ("task-artifact-cmd", CMD_FILES)]}
    sid = "dashboard-" + uuid4().hex
    calls, _ = await chat(client, sid, "probe-chat 请创建任务，交付 report.md 内容为 # report")
    require(len(calls) == 1 and calls[0]["tool_name"] == "create_task"
            and calls[0]["status"] == "success", "chat task not created")
    ids = {"task-artifact-chat": json.loads(calls[0]["result"]["content"])["task"]["id"]}
    for case, title in [("task-artifact-cmd", "probe-cmd"), ("failed-task", "probe-failure")]:
        task = (await client.post("/chat/tasks", json={
            "title": title, "body": title+" 请交付 task-output-a.txt 和 task-output-b.md",
            "goal_mode": True, "max_retries": 0})).raise_for_status().json()
        ids[case] = task["id"]
    require(len(set(ids.values())) == 3, "task IDs not unique")
    evidence = {}
    for case, tid in ids.items():
        while True:
            detail = (await client.get("/chat/tasks/"+tid)).raise_for_status().json()["task"]
            links = rows("SELECT * FROM evaluation_task_links WHERE task_id=?", (tid,))
            if links and links[0]["status"] == "closed":
                link = links[0]
                version = str(detail["version"])
                expected = case != "failed-task"
                require(detail["status"] == ("succeeded" if expected else "failed")
                        and link["selected"] and link["terminal_version"] == version
                        and link["source"] == "dashboard" and detail["id"] == tid
                        and link["origin_session_id"] == detail["origin_session_id"],
                        f"task identity or status mismatch: {case}")
                if case == "task-artifact-chat":
                    require(detail["created_by"] == "dashboard" and link["origin_session_id"] == sid
                            and link["parent_run_id"] == calls[0]["run_id"],
                            "wrong parent run")
                else:
                    require(link["owner"] == detail["created_by"] and link["parent_run_id"] is None,
                            "wrong direct task owner")
                scores = rows("""
                    SELECT r.status,r.typed_value_json,r.result_id FROM evaluation_results r
                    JOIN evaluation_jobs j USING(job_id) JOIN evaluation_samples s USING(sample_id)
                    WHERE json_extract(s.target_json,'$.subject_id')=? AND r.metric_name=?
                    AND json_extract(s.target_json,'$.subject_revision')=?
                    AND NOT EXISTS (SELECT 1 FROM evaluation_results n WHERE n.supersedes_result_id=r.result_id)
                """, ("task:"+tid, METRIC, version))
                if scores:
                    require(len(scores) == 1 and scores[0]["status"] == "value"
                            and json.loads(scores[0]["typed_value_json"]) is expected, "task score mismatch")
                    evidence[case] = {"task_id": tid, "result_id": scores[0]["result_id"], "value": expected}
                    break
            await asyncio.sleep(2)
        if case in frozen:
            files = (await client.get("/chat/artifacts", params={"source_context_ref": tid})).raise_for_status().json()
            downloads = []
            for item in files["items"]:
                content = (await client.get(f"/chat/artifacts/{item['id']}/content")).raise_for_status().content
                downloads.append({**item, "content": content, "task_id": item["source_context_ref"]})
            expected_files = {**frozen[case], "task_id": tid}
            check = assert_downloaded_artifacts(expected_files, downloads)
            require(check["verdict"] == "pass" and len(downloads) == len(expected_files["expectations"]),
                    "artifact_mismatch")
            evidence[case]["artifacts"] = check["summaries"]
            downloads[0]["content"] += b"corrupt"
            require(assert_downloaded_artifacts(expected_files, downloads)["verdict"] == "fail",
                    "corrupt artifact accepted")
    return evidence


async def run():
    results, failures = {}, {}
    async with httpx.AsyncClient(base_url=BASE, timeout=30, trust_env=False) as client:
        for _ in range(90):
            try:
                if (await client.get("/health")).is_success:
                    break
            except httpx.TransportError:
                pass
            await asyncio.sleep(1)
        else:
            raise RuntimeError("dedicated service not healthy")
        await configure(client)
        try:
            await asyncio.wait_for(experiments(client, results), timeout=300)
        except Exception as exc:
            failures["experiments"] = f"{type(exc).__name__}: {exc}"[:280]
        await configure(client, 1.0)
        for name, check in [("vision-positive-dedicated", vision), ("task-terminal-dedicated", terminal)]:
            try:
                results[name] = await asyncio.wait_for(check(client), timeout=180)
            except Exception as exc:
                failures[name] = f"{type(exc).__name__}: {exc}"[:280]
    print(json.dumps({"results": results, "failures": failures}, ensure_ascii=False))


if __name__ == "__main__":
    import subprocess
    import sys
    with ThreadingHTTPServer(("127.0.0.1", 9203), Provider) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        service = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:create_app",
                                    "--factory", "--port", "8201"], stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        try:
            asyncio.run(run())
        finally:
            service.terminate()
            service.wait(timeout=30)
