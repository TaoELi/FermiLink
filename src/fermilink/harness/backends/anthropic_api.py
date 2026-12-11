"""Direct Anthropic Messages API SSE backend with prompt caching and extended thinking."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from fermilink.harness.backends.base import (
    AgentBackend,
    BackendError,
    EventCallback,
    ToolSchema,
    emit_event,
    iter_sse_payloads,
    raise_for_http_error,
)
from fermilink.harness.types import (
    AssistantTurnResult,
    ChatMessage,
    ModelSpec,
    StreamEvent,
    TokenUsage,
    ToolCallBlock,
    estimate_cost_usd,
)

_THINKING_BUDGETS: dict[str, int] = {
    "low": 2048,
    "medium": 4096,
    "high": 10240,
    "xhigh": 20480,
}


def _supports_extended_thinking(model_id: str) -> bool:
    lower = model_id.lower()
    return any(
        tag in lower
        for tag in (
            "claude-3-7",
            "claude-4",
            "claude-sonnet-4",
            "claude-opus-4",
            "claude-haiku-4-5",
        )
    )


def _convert_messages_for_anthropic(
    messages: list[ChatMessage],
) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "user":
            blocks: list[dict[str, Any]] = []
            for img in msg.images:
                blocks.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": img.media_type,
                            "data": img.data_base64,
                        },
                    }
                )
            if msg.text or not blocks:
                blocks.append({"type": "text", "text": msg.text or " "})
            converted.append({"role": "user", "content": blocks})

        elif msg.role == "assistant":
            blocks = []
            if msg.thinking and msg.thinking_signature:
                blocks.append(
                    {
                        "type": "thinking",
                        "thinking": msg.thinking,
                        "signature": msg.thinking_signature,
                    }
                )
            if msg.text:
                blocks.append({"type": "text", "text": msg.text})
            for tc in msg.tool_calls:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": tc.id,
                        "name": tc.name,
                        "input": tc.arguments,
                    }
                )
            if not blocks:
                blocks.append({"type": "text", "text": " "})
            converted.append({"role": "assistant", "content": blocks})

        elif msg.role == "tool":
            blocks = []
            for tr in msg.tool_results:
                if tr.images:
                    inner: list[dict[str, Any]] = [
                        {"type": "text", "text": tr.content or "(image attached)"}
                    ]
                    for img in tr.images:
                        inner.append(
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": img.media_type,
                                    "data": img.data_base64,
                                },
                            }
                        )
                    content_val: Any = inner
                else:
                    content_val = tr.content or "(empty)"
                blocks.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": tr.tool_call_id,
                        "content": content_val,
                        "is_error": tr.is_error,
                    }
                )
            if blocks:
                # Merge consecutive user tool_result turns if Anthropic expects alternating roles
                if (
                    converted
                    and converted[-1]["role"] == "user"
                    and isinstance(converted[-1]["content"], list)
                ):
                    converted[-1]["content"].extend(blocks)
                else:
                    converted.append({"role": "user", "content": blocks})

    # Add ephemeral cache_control breakpoint on last block of the penultimate or final message
    if converted and isinstance(converted[-1].get("content"), list):
        last_blocks = converted[-1]["content"]
        if last_blocks and isinstance(last_blocks[-1], dict):
            last_blocks[-1] = {
                **last_blocks[-1],
                "cache_control": {"type": "ephemeral"},
            }
    return converted


class AnthropicApiBackend(AgentBackend):
    """Direct Anthropic `/v1/messages` streaming backend."""

    def __init__(
        self,
        spec: ModelSpec,
        *,
        api_key: str,
        base_url: str = "https://api.anthropic.com",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(spec)
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self._client = http_client

    def _endpoint(self) -> str:
        if self.base_url.endswith("/v1"):
            return f"{self.base_url}/messages"
        return f"{self.base_url}/v1/messages"

    async def stream_turn(
        self,
        *,
        system_prompt: str,
        messages: list[ChatMessage],
        tools: list[ToolSchema],
        reasoning_effort: str = "high",
        on_event: EventCallback | None = None,
        abort_event: asyncio.Event | None = None,
    ) -> AssistantTurnResult:
        if not self.api_key:
            raise BackendError(
                "Missing Anthropic API key. Set ANTHROPIC_API_KEY or run `/login anthropic <key>`."
            )

        anthropic_tools: list[dict[str, Any]] = []
        for idx, tool in enumerate(tools):
            entry: dict[str, Any] = {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.parameters,
            }
            if idx == len(tools) - 1:
                entry["cache_control"] = {"type": "ephemeral"}
            anthropic_tools.append(entry)

        effort = (reasoning_effort or "off").strip().lower()
        thinking_budget = (
            _THINKING_BUDGETS.get(effort, 0)
            if self.spec.supports_thinking
            and _supports_extended_thinking(self.spec.model_id)
            else 0
        )
        max_tokens = max(8192, thinking_budget + 8192)

        payload: dict[str, Any] = {
            "model": self.spec.model_id,
            "max_tokens": max_tokens,
            "stream": True,
            "system": [
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": _convert_messages_for_anthropic(messages),
        }
        if anthropic_tools:
            payload["tools"] = anthropic_tools
        if thinking_budget > 0:
            payload["thinking"] = {
                "type": "enabled",
                "budget_tokens": thinking_budget,
            }

        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        thinking_signature: str | None = None
        tool_calls_by_index: dict[int, dict[str, Any]] = {}
        input_tokens = 0
        output_tokens = 0
        cache_read_tokens = 0
        cache_write_tokens = 0
        stop_reason = "end_turn"

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=httpx.Timeout(300.0, connect=30.0)
        )
        try:
            async with client.stream(
                "POST",
                self._endpoint(),
                headers=headers,
                json=payload,
            ) as response:
                await raise_for_http_error(response, "Anthropic")
                async for _event_name, data_str in iter_sse_payloads(
                    response, abort_event=abort_event
                ):
                    if data_str == "[DONE]":
                        break
                    try:
                        event = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict):
                        continue

                    etype = event.get("type")
                    if etype == "message_start":
                        msg_obj = event.get("message") or {}
                        u = msg_obj.get("usage") or {}
                        input_tokens = int(u.get("input_tokens") or input_tokens)
                        output_tokens = int(u.get("output_tokens") or output_tokens)
                        cache_read_tokens = int(
                            u.get("cache_read_input_tokens") or cache_read_tokens
                        )
                        cache_write_tokens = int(
                            u.get("cache_creation_input_tokens") or cache_write_tokens
                        )

                    elif etype == "content_block_start":
                        idx = int(event.get("index") or 0)
                        cb = event.get("content_block") or {}
                        if cb.get("type") == "tool_use":
                            tool_calls_by_index[idx] = {
                                "id": str(cb.get("id") or f"toolu_{idx}"),
                                "name": str(cb.get("name") or ""),
                                "json_parts": [],
                                "initial_input": cb.get("input"),
                            }

                    elif etype == "content_block_delta":
                        idx = int(event.get("index") or 0)
                        delta = event.get("delta") or {}
                        dtype = delta.get("type")
                        if dtype == "text_delta":
                            chunk = str(delta.get("text") or "")
                            if chunk:
                                text_parts.append(chunk)
                                emit_event(
                                    on_event, StreamEvent(kind="text_delta", text=chunk)
                                )
                        elif dtype == "thinking_delta":
                            chunk = str(delta.get("thinking") or "")
                            if chunk:
                                thinking_parts.append(chunk)
                                emit_event(
                                    on_event,
                                    StreamEvent(kind="thinking_delta", text=chunk),
                                )
                        elif dtype == "signature_delta":
                            sig = delta.get("signature")
                            if isinstance(sig, str) and sig:
                                thinking_signature = (thinking_signature or "") + sig
                        elif dtype == "input_json_delta":
                            partial = str(delta.get("partial_json") or "")
                            if idx in tool_calls_by_index and partial:
                                tool_calls_by_index[idx]["json_parts"].append(partial)

                    elif etype == "message_delta":
                        delta = event.get("delta") or {}
                        if delta.get("stop_reason"):
                            stop_reason = str(delta["stop_reason"])
                        u = event.get("usage") or {}
                        if "output_tokens" in u:
                            output_tokens = int(u.get("output_tokens") or output_tokens)

                    elif etype == "error":
                        err = event.get("error") or {}
                        raise BackendError(
                            f"Anthropic stream error: {err.get('message') or err}"
                        )
        finally:
            if owns_client:
                await client.aclose()

        tool_calls: list[ToolCallBlock] = []
        for idx in sorted(tool_calls_by_index):
            raw_tc = tool_calls_by_index[idx]
            joined = "".join(raw_tc["json_parts"]).strip()
            args: dict[str, Any] = {}
            if joined:
                try:
                    parsed_args = json.loads(joined)
                    if isinstance(parsed_args, dict):
                        args = parsed_args
                except json.JSONDecodeError:
                    args = {"_raw": joined}
            elif isinstance(raw_tc.get("initial_input"), dict):
                args = dict(raw_tc["initial_input"])
            tc = ToolCallBlock(id=raw_tc["id"], name=raw_tc["name"], arguments=args)
            tool_calls.append(tc)
            emit_event(on_event, StreamEvent(kind="tool_call", tool_call=tc))

        cost = estimate_cost_usd(
            model_id=self.spec.model_id,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
        )
        usage = TokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            cost_usd=cost,
        )
        emit_event(on_event, StreamEvent(kind="usage", usage=usage))

        assistant_msg = ChatMessage(
            role="assistant",
            text="".join(text_parts),
            thinking="".join(thinking_parts),
            thinking_signature=thinking_signature,
            tool_calls=tool_calls,
            provider=self.spec.provider,
            model_id=self.spec.model_id,
            usage=usage,
        )
        return AssistantTurnResult(
            message=assistant_msg,
            usage=usage,
            stop_reason=(
                "aborted" if (abort_event and abort_event.is_set()) else stop_reason
            ),
        )
