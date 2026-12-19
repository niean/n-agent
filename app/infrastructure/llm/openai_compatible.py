from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

from openai import APIStatusError, AsyncOpenAI

from app.domain.provider import LLMEvent, LLMEventType, LLMResult, ModelInfo, ModelUnavailableError, resolve_model

_INTERNAL_OPTION_KEYS = {
    "tool_execution_context",
    "tool_exposure_policy",
    "execution_context_mode",
    "external_memory_enabled",
    "stream_event_sink",
    "_policy_snapshot",
    "force_compress",
    "max_iterations",
    "persist_messages",
    "activated_skills",
    # T2: 评估采集的本轮请求媒体受控句柄（预处理前冻结），仅在模型实际
    # 提交边界核验，绝不进入 SDK 出站参数
    "evaluation_request_media",
}


from app.infrastructure.llm.telemetry_hook import (
    report_model_parameters,
    NOOP_CHAT_ATTEMPT as _NOOP_CHAT_ATTEMPT,
)
from app.infrastructure.llm.telemetry_hook import (
    ProviderTelemetryCallback, optional_hook, validated_count,
)


class OpenAICompatibleProvider:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        default_model: str,
        client: Any | None = None,
        telemetry_callback: ProviderTelemetryCallback | None = None,
        *,
        extra_headers: dict[str, str] | None = None,
    ):
        self.default_model = default_model
        self._telemetry_callback = telemetry_callback
        headers = {"User-Agent": "N-Agent"}
        for name, value in (extra_headers or {}).items():
            headers["User-Agent" if name.lower() == "user-agent" else name] = value
        # SDK transparent retry is disabled DELIBERATELY and unconditionally
        # (telemetry on or off): a retry is a new LLM round-trip that spends
        # real tokens, so it must surface as its own chat attempt / its own
        # observable request rather than being silently absorbed inside the
        # SDK (spec lifecycle rules). Retrying, when wanted, belongs to the
        # caller (the agent loop), not the transport client.
        self.client = client or AsyncOpenAI(
            base_url=base_url,
            api_key=api_key or "not-needed",
            max_retries=0,
            default_headers=headers,
        )

    async def list_models(self) -> list[ModelInfo]:
        try:
            return await self._list_models(all_pages=False)
        except Exception:
            return [
                ModelInfo(
                    id=self.default_model,
                    display_name=self.default_model,
                    provider="openai-compatible",
                    supports_tools=True,
                    supports_streaming=True,
                )
            ]

    async def list_models_strict(self) -> list[ModelInfo]:
        return await self._list_models(all_pages=True)

    async def _list_models(self, *, all_pages: bool) -> list[ModelInfo]:
        response = await self.client.models.list()
        models = [model async for model in response] if all_pages and hasattr(response, "__aiter__") else getattr(response, "data", response)
        return [
            ModelInfo(
                id=getattr(model, "id", str(model)),
                display_name=getattr(model, "id", str(model)),
                provider="openai-compatible",
                supports_tools=True,
                supports_streaming=True,
            )
            for model in models
        ]

    async def supports_tools(self, model: str) -> bool:
        models = await self.list_models()
        for info in models:
            if info.id == model:
                return info.supports_tools
        return True

    def _begin_attempt(self, model: str, stream: bool):
        """Start one chat attempt under the telemetry callback (no-op when
        the callback is not injected)."""
        if self._telemetry_callback is None:
            return _NOOP_CHAT_ATTEMPT
        try:
            return self._telemetry_callback(model=model, stream=stream, provider="openai")
        except Exception:
            return _NOOP_CHAT_ATTEMPT

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        stream: bool,
        model: str,
        options: dict[str, Any],
    ) -> LLMResult | AsyncIterator[LLMEvent]:
        # T2: 模型实际提交边界核验本轮请求媒体（duck-typed 受控句柄，见
        # evaluation_capture.RequestMediaHandover.verify_boundary；仅核验
        # 不恢复，best-effort，绝不影响业务提交路径）。禁止从消息历史恢复
        # 图片——数据唯一来源是预处理前冻结的清单。
        media_handover = (
            options.get("evaluation_request_media")
            if isinstance(options, dict) else None
        )
        if media_handover is not None:
            verify = getattr(media_handover, "verify_boundary", None)
            if callable(verify):
                try:
                    verify(messages)
                except Exception:
                    pass
        kwargs = {
            "model": resolve_model(model, self.default_model),
            "messages": messages,
            "stream": stream,
            **_provider_options(options),
        }
        if tools:
            kwargs["tools"] = tools
        if stream:
            # Ask the SDK to emit a final usage-only chunk so streaming
            # usage is observable (no per-chunk token counts needed).
            kwargs.setdefault("stream_options", {"include_usage": True})
            return self._stream(kwargs)
        attempt = self._begin_attempt(kwargs["model"], False)
        with attempt:
            optional_hook(attempt, "set_input", kwargs["messages"],
                          tools=kwargs.get("tools"), system=kwargs.get("system"))
            report_model_parameters(attempt, kwargs)
            try:
                response = await self.client.chat.completions.create(**kwargs)
            except APIStatusError as exc:
                if exc.code in ("model_not_found", "model_not_available"):
                    raise ModelUnavailableError(str(exc)) from exc
                raise
            if _get(response, "model"):
                optional_hook(attempt, "set_response_model", _get(response, "model"))
            choice = response.choices[0]
            message = choice.message
            usage = getattr(response, "usage", None)
            usage_dict = (
                usage.model_dump() if hasattr(usage, "model_dump") and usage else {}
            )
            attempt.set_finish_reasons(choice.finish_reason or "stop")
            if usage is not None:
                _report_openai_usage(attempt, usage)
            normalized_message = _message_to_dict(message)
            optional_hook(attempt, "set_output", normalized_message)
            return LLMResult(
                message=normalized_message,
                finish_reason=choice.finish_reason or "stop",
                usage=usage_dict,
                raw=None,
            )

    async def _stream(self, kwargs: dict[str, Any]) -> AsyncIterator[LLMEvent]:
        yield LLMEvent(LLMEventType.MESSAGE_START)
        attempt = self._begin_attempt(kwargs["model"], True)
        with attempt:
            optional_hook(attempt, "set_input", kwargs["messages"],
                          tools=kwargs.get("tools"), system=kwargs.get("system"))
            try:
                report_model_parameters(attempt, kwargs)
                stream = await self.client.chat.completions.create(**kwargs)
                async for chunk in stream:
                    if _get(chunk, "model"):
                        optional_hook(attempt, "set_response_model", _get(chunk, "model"))
                    # usage may arrive on the usage-only final chunk (empty
                    # choices) or ride along a normal chunk; extract it first,
                    # then keep processing this chunk's choices as usual.
                    usage = getattr(chunk, "usage", None)
                    if usage is not None:
                        _report_openai_usage(attempt, usage)
                    if not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    delta = choice.delta
                    content = getattr(delta, "content", None)
                    if content:
                        optional_hook(attempt, "append_output_text", content)
                        yield LLMEvent(LLMEventType.CONTENT_DELTA, content=content)
                    tool_calls = getattr(delta, "tool_calls", None)
                    if tool_calls:
                        for tool_call in tool_calls:
                            function = _get(tool_call, "function")
                            optional_hook(attempt, "append_output_tool_delta",
                                          _get(tool_call, "index"), id=_get(tool_call, "id"),
                                          name=_get(function, "name"),
                                          arguments=_get(function, "arguments"))
                            yield LLMEvent(LLMEventType.TOOL_CALL_DELTA, tool_call=_tool_call_to_dict(tool_call))
                    if choice.finish_reason:
                        attempt.set_finish_reasons(choice.finish_reason)
                        yield LLMEvent(LLMEventType.MESSAGE_DONE, finish_reason=choice.finish_reason)
            except Exception as exc:
                error_text = str(exc)
                optional_hook(attempt, "set_error_detail", error_text)
                attempt.set_error(type(exc).__name__)
                yield LLMEvent(LLMEventType.ERROR, error=error_text)


def _provider_options(options: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in options.items() if key not in _INTERNAL_OPTION_KEYS}


def _extract_openai_usage(usage: Any) -> tuple[Any, Any, Any]:
    """Split OpenAI-compatible usage into (ti, to, tic); cache-write is not
    applicable in this protocol (reported as known zero).

    Ti (non-cached input) is only computed when both prompt_tokens and
    cached_tokens are valid known ints with cached <= prompt; a missing
    cached_tokens leaves the input unknown (never prompt-as-Ti, never
    0-subtraction), and cached > prompt invalidates both (no truncation
    cover-up). An independently valid cached_tokens with an unusable prompt
    still reports the cache read. Output validity is judged on its own.
    """
    prompt = _get(usage, "prompt_tokens")
    completion = _get(usage, "completion_tokens")
    details = _get(usage, "prompt_tokens_details")
    cached = _get(details, "cached_tokens") if details is not None else None
    ti: Any = None
    tic: Any = None
    prompt_valid = validated_count(prompt)
    cached_valid = validated_count(cached)
    if prompt_valid and cached_valid:
        if cached <= prompt:
            ti, tic = prompt - cached, cached
    elif cached_valid:
        tic = cached
    return ti, (completion if validated_count(completion) else None), tic


def _report_openai_usage(attempt: Any, usage: Any) -> None:
    """Observability-only reporting: extraction or hook failures must never
    change the business result (isolated here, not via __exit__ alone).

    The raw usage channel preserves field presence faithfully: a key is only
    submitted when the field exists in the response, and an existing but
    invalid value is passed through as-is (the attempt judges validity --
    presence-with-invalid is never conflated with absence).
    """
    try:
        raw: dict[str, Any] = {}
        for key in ("prompt_tokens", "completion_tokens"):
            value = _get(usage, key)
            if value is not None:
                raw[key] = value
        details = _get(usage, "prompt_tokens_details")
        if details is not None:
            raw["prompt_tokens_details"] = {
                "cached_tokens": _get(details, "cached_tokens")
            }
        optional_hook(attempt, "set_raw_usage", raw)
        ti, to, tic = _extract_openai_usage(usage)
        optional_hook(attempt, "set_usage", ti, to)
        if tic is not None:
            # cache_write is known zero: in this protocol it is
            # inapplicable (not merely unknown), which keeps the derived
            # cache-hit-rate denominator decidable from Ti + Tic. The cost
            # fact path declares cache_write not_applicable separately.
            optional_hook(attempt, "set_cache_usage",
                          cache_read_tokens=tic, cache_write_tokens=0)
    except Exception:
        pass


def _message_to_dict(message: Any) -> dict[str, Any]:
    if isinstance(message, dict):
        return message
    result = {"role": getattr(message, "role", "assistant"), "content": getattr(message, "content", "") or ""}
    tool_calls = getattr(message, "tool_calls", None)
    if tool_calls:
        result["tool_calls"] = [_tool_call_to_dict(tool_call) for tool_call in tool_calls]
    return result


def _normalize_arguments(args: Any) -> Any:
    """Normalize tool_call arguments JSON string to readable UTF-8 (no \\uXXXX escapes).

    部分 LLM provider 返回的 arguments 含 \\uXXXX 转义；parse + ensure_ascii=False 重序列化
    为可读中文。best-effort：非字符串/不可解析原样返回。
    """
    if not isinstance(args, str):
        return args
    try:
        return json.dumps(json.loads(args), ensure_ascii=False)
    except (ValueError, TypeError):
        return args


def _tool_call_to_dict(tool_call: Any) -> dict[str, Any]:
    if isinstance(tool_call, dict):
        function = tool_call.get("function")
        if isinstance(function, dict) and "arguments" in function:
            normalized = dict(tool_call)
            normalized_function = dict(function)
            normalized_function["arguments"] = _normalize_arguments(function.get("arguments"))
            normalized["function"] = normalized_function
            return normalized
        return tool_call
    function = getattr(tool_call, "function", None)
    return {
        "id": getattr(tool_call, "id", ""),
        "type": getattr(tool_call, "type", "function"),
        "function": {
            "name": getattr(function, "name", "") if function else "",
            "arguments": _normalize_arguments(getattr(function, "arguments", "") if function else ""),
        },
    }


def _get(value: Any, key: str) -> Any:
    return value.get(key) if isinstance(value, dict) else getattr(value, key, None)
