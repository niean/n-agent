# app/infrastructure/memory/external/mem0.py
from __future__ import annotations
import hashlib
import json
import logging
import threading
from contextvars import copy_context
from typing import Any

from app.application.external_memory_manager import MemorySegment
from app.domain.memory_provider import ExternalMemoryProvider
from app.application.telemetry_semantics import memory_operation, record_memory_failure
from app.application.telemetry_details import project_details

logger = logging.getLogger(__name__)

_PREFETCH_WAIT_SECS = 3.0
_PREFETCH_TOP_K = 10

_PROFILE_SCHEMA = {
    "name": "mem0_profile",
    "description": (
        "Retrieve the user's full memory profile when explicitly requested or "
        "when auto-recalled context is insufficient. Do not call merely because "
        "a conversation starts."
    ),
    "parameters": {"type": "object", "properties": {}, "required": []},
}
_SEARCH_SCHEMA = {
    "name": "mem0_search",
    "description": "Search memories by meaning. Returns ranked facts.",
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "rerank": {"type": "boolean"},
            "top_k": {"type": "integer"},
        },
        "required": ["query"],
    },
}
_CONCLUDE_SCHEMA = {
    "name": "mem0_conclude",
    "description": "Store a durable fact about the user.",
    "parameters": {
        "type": "object",
        "properties": {"conclusion": {"type": "string"}},
        "required": ["conclusion"],
    },
}


class Mem0Adapter(ExternalMemoryProvider):
    def __init__(self, *, http_client, config: dict[str, Any]) -> None:
        self._http = http_client
        self._config = config
        self._api_key = str(config.get("api_key", ""))
        self._base_url = str(config.get("base_url") or "https://api.mem0.ai/v3").rstrip("/")
        self._user_id = str(config.get("user_id", "n-agent-user"))
        self._agent_id = str(config.get("agent_id", "n-agent"))
        self._rerank = bool(config.get("rerank", True))
        # Prefetch state: 后台线程搜索 + 缓存结果，prefetch 短暂等待热结果
        self._prefetch_lock = threading.Lock()
        self._prefetch_thread: threading.Thread | None = None
        self._prefetch_query = ""
        self._prefetch_result = ""
        # 分段旁路：文本与边界在锁内成对发布、成对消费，禁止共享跨 query
        self._prefetch_segments: tuple[MemorySegment, ...] = ()
        self._prefetch_collect = False
        self._prefetch_done = False
        self._prefetch_failed = False

    @classmethod
    def factory(cls, *, http_client, config: dict[str, Any], secret: str | None) -> "Mem0Adapter":
        merged = dict(config)
        if secret:
            merged["api_key"] = secret
        return cls(http_client=http_client, config=merged)

    @property
    def name(self) -> str:
        return "mem0"

    def is_available(self) -> bool:
        return bool(self._api_key)

    def initialize(self, session_id: str, **kwargs: Any) -> None:
        # 配置已在 __init__ 缓存，无网络调用
        return None

    def system_prompt_block(self) -> str:
        if not self.is_available():
            return ""
        return (
            "## Mem0 Memory\n"
            f"Active. User: {self._user_id}.\n"
            "Persistent memory of this user from past conversations is available. "
            "Relevant facts are auto-recalled and injected into your context per turn; "
            "use the memory tools only when the recalled context is insufficient."
        )

    def prefetch(
        self,
        query: str,
        *,
        session_id: str,
        segments_out: list[MemorySegment] | None = None,
    ) -> str:
        """自动预取：启动后台线程搜索 mem0，LLM 调用前等待最多 _PREFETCH_WAIT_SECS。

        双轨制：自动预取注入 context + 工具调用（mem0_search）兜底。
        预取失败或超时返回空，LLM 可主动调 mem0_search 补救。

        segments_out: 可选分段旁路接收器。非 None 时清空后填入本次返回
        文本中的事实行边界（provider 本地偏移，码点计）；无可靠分段时
        保持为空。None 时沿用原调用形态，不产出分段。
        """
        if not self.is_available() or not query:
            if segments_out is not None:
                segments_out.clear()
            return ""
        cached = self._consume_cached(query)
        if cached is not None:
            text, segs = cached
            self._fill_segments(segments_out, text, segs)
            return text
        self._start_prefetch(query, collect_segments=segments_out is not None)
        with self._prefetch_lock:
            thread = self._prefetch_thread if self._prefetch_query == query else None
        if thread is not None:
            thread.join(timeout=_PREFETCH_WAIT_SECS)
        cached = self._consume_cached(query)
        if cached is None:
            record_memory_failure(
                "mem0 prefetch wait deadline exceeded", outcome="timed_out",
            )
            if segments_out is not None:
                segments_out.clear()
            return ""
        text, segs = cached
        self._fill_segments(segments_out, text, segs)
        return text

    @staticmethod
    def _fill_segments(
        segments_out: list[MemorySegment] | None,
        _text: str,
        segs: tuple[MemorySegment, ...],
    ) -> None:
        """把成对消费到的分段发布到调用方容器；无可靠分段时保持空。"""
        if segments_out is None:
            return
        segments_out.clear()
        segments_out.extend(segs)

    def _start_prefetch(self, query: str, *, collect_segments: bool) -> None:
        """启动后台搜索线程；同 query 已有缓存或线程在跑则复用。

        collect_segments 传递是否采段；复用既有线程/缓存时可能无分段
        （此时调用方拿到空分段，按无可靠分段处理）。
        """
        with self._prefetch_lock:
            if self._prefetch_query == query:
                if self._prefetch_done:
                    return
                if self._prefetch_thread is not None and self._prefetch_thread.is_alive():
                    return
            self._prefetch_query = query
            self._prefetch_result = ""
            self._prefetch_segments = ()
            self._prefetch_collect = collect_segments
            self._prefetch_done = False
            self._prefetch_failed = False
            context = copy_context()
            thread = threading.Thread(
                target=context.run, args=(self._run_prefetch, query),
                daemon=True, name="mem0-prefetch",
            )
            self._prefetch_thread = thread
        thread.start()

    def _run_prefetch(self, query: str) -> None:
        body = ""
        segs: tuple[MemorySegment, ...] = ()
        failed = False
        try:
            with memory_operation("search", "mem0", input_messages=query) as facts:
                if self._prefetch_collect:
                    collected: list[MemorySegment] = []
                    body = self._search_backend(query, segments_out=collected)
                    segs = tuple(collected)
                else:
                    body = self._search_backend(query)
                facts["details"].update(project_details(output_messages=body))
        except Exception as exc:
            failed = True
            logger.debug("Mem0 prefetch failed: %s", exc)
        with self._prefetch_lock:
            if self._prefetch_query == query:
                # 锁内成对发布文本与边界，保证消费方拿到同一份预取结果
                self._prefetch_result = body
                self._prefetch_segments = segs
                self._prefetch_done = True
                self._prefetch_failed = failed

    def _search_backend(
        self,
        query: str,
        *,
        segments_out: list[MemorySegment] | None = None,
    ) -> str:
        """同步搜索 mem0 API，返回格式化的记忆文本。无结果返回空。

        segments_out 非空时同步产出事实正文边界（码点偏移/长度/SHA-256
        前 16 位摘要），排除标题行、列表符与说明；偏移相对本次返回文本。
        """
        body = {
            "query": query,
            "filters": {"user_id": self._user_id},
            "rerank": self._rerank,
            "top_k": _PREFETCH_TOP_K,
        }
        resp = self._http.post(
            f"{self._base_url}/memories/search/",
            json=body, headers=self._auth_headers(),
        )
        results = resp.get("results", []) if isinstance(resp, dict) else []
        lines = [r.get("memory", "") for r in results if r.get("memory")]
        if not lines:
            return ""
        header = "## Mem0 Memory\n"
        if segments_out is not None:
            segments_out.clear()
            offset = len(header)
            for line in lines:
                segments_out.append(MemorySegment(
                    offset=offset + 2,  # 跳过列表符 "- "
                    length=len(line),
                    digest=hashlib.sha256(
                        line.encode("utf-8"),
                    ).hexdigest()[:16],
                ))
                offset += len(line) + 3  # "- " 前缀 + 行间换行
        return header + "\n".join(f"- {l}" for l in lines)

    def _consume_cached(
        self, query: str,
    ) -> tuple[str, tuple[MemorySegment, ...]] | None:
        """消费缓存：query 匹配且已完成时原子取走成对的 (文本, 分段)
        并清空二者；否则返回 None。保证文本与分段来自同一份预取结果。"""
        with self._prefetch_lock:
            if self._prefetch_query == query and self._prefetch_done:
                result = self._prefetch_result
                segs = self._prefetch_segments
                if self._prefetch_failed:
                    record_memory_failure("mem0 prefetch backend failed")
                self._prefetch_result = ""
                self._prefetch_segments = ()
                self._prefetch_done = False
                return result, segs
            return None

    def sync_turn(self, user_content: str, assistant_content: str, *, session_id: str) -> None:
        if not self.is_available():
            return
        body = {
            "messages": [
                {"role": "user", "content": user_content},
                {"role": "assistant", "content": assistant_content},
            ],
            "user_id": self._user_id,
            "agent_id": self._agent_id,
            "metadata": {"session_id": session_id},
        }
        try:
            self._http.post(
                f"{self._base_url}/memories/add/",
                json=body,
                headers=self._auth_headers(),
            )
        except Exception as exc:
            record_memory_failure(exc)
            logger.warning("Mem0 sync_turn failed: %s", exc)

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        if not self.is_available():
            return []
        return [_PROFILE_SCHEMA, _SEARCH_SCHEMA, _CONCLUDE_SCHEMA]

    def handle_tool_call(self, tool_name: str, args: dict[str, Any], **kwargs: Any) -> str:
        if not self.is_available():
            return json.dumps({"success": False, "error": "mem0 not configured"})
        try:
            if tool_name == "mem0_profile":
                resp = self._http.post(
                    f"{self._base_url}/memories/?page=1&page_size=50",
                    json={"filters": {"user_id": self._user_id}},
                    headers=self._auth_headers(),
                )
                results = resp.get("results", []) if isinstance(resp, dict) else []
                return json.dumps({"success": True, "results": results, "count": len(results)})
            if tool_name == "mem0_search":
                query = args.get("query", "")
                if not query:
                    return json.dumps({"success": False, "error": "query required"})
                body = {
                    "query": query,
                    "filters": {"user_id": self._user_id},
                    "rerank": bool(args.get("rerank", self._rerank)),
                    "top_k": int(args.get("top_k", 10)),
                }
                resp = self._http.post(
                    f"{self._base_url}/memories/search/",
                    json=body, headers=self._auth_headers(),
                )
                results = resp.get("results", []) if isinstance(resp, dict) else []
                return json.dumps({"success": True, "results": results, "count": len(results)})
            if tool_name == "mem0_conclude":
                conclusion = args.get("conclusion", "")
                if not conclusion:
                    return json.dumps({"success": False, "error": "conclusion required"})
                body = {
                    "messages": [{"role": "user", "content": conclusion}],
                    "user_id": self._user_id, "agent_id": self._agent_id,
                }
                resp = self._http.post(
                    f"{self._base_url}/memories/add/", json=body, headers=self._auth_headers(),
                )
                status = resp.get("status", "PENDING") if isinstance(resp, dict) else "PENDING"
                event_id = resp.get("event_id") if isinstance(resp, dict) else None
                return json.dumps({"success": True, "status": status, "event_id": event_id})
            return json.dumps({"success": False, "error": f"unknown tool {tool_name}"})
        except Exception as exc:
            logger.warning("Mem0 tool %s failed: %s", tool_name, exc)
            return json.dumps({"success": False, "error": type(exc).__name__})

    def shutdown(self) -> None:
        return None

    def provision(self, fact: str) -> None:
        """隔离专用空间预置（评估场景 fixture，plan T7）：向本实例绑定的
        专用 user/agent namespace 写入合成事实。失败向上抛（binder
        回收并 blocked），不静默。"""
        if not self.is_available():
            raise RuntimeError("mem0 backend unavailable")
        self._http.post(
            f"{self._base_url}/memories/add/",
            json={
                "messages": [{"role": "user", "content": fact}],
                "user_id": self._user_id,
                "agent_id": self._agent_id,
                # Approved synthetic fixture: preserve bytes, skip asynchronous
                # extraction/rephrasing. Normal conversation writes are unchanged.
                "infer": False,
            },
            headers=self._auth_headers(),
        )

    def delete_all(self) -> None:
        """删除本专用命名空间全部记忆（评估场景精确清理）。"""
        if not self.is_available():
            raise RuntimeError("mem0 backend unavailable")
        self._http.post(
            f"{self._base_url}/memories/delete/",
            json={"filters": {"user_id": self._user_id}},
            headers=self._auth_headers(),
        )

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Token {self._api_key}"}
