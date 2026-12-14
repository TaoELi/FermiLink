"""Direct Google Gemini `streamGenerateContent` SSE backend."""

from __future__ import annotations

import asyncio
import json
from typing import Any
import uuid

import httpx

from fermilink.harness.backends.base import (
    AgentBackend,
    BackendError,
    EventCallback,
    ToolSchema,
    emit_event,
    iter_sse_payloads,
    backend_error_from_transport,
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

_GEMINI_THINKING_BUDGETS = {
    "low": 1024,
    "medium": 4096,
    "high": 8192,
    "xhigh": 16384,
    "max": 24576,
}

_GEMINI_THINKING_LEVELS = {
    "low": "LOW",
    "medium": "MEDIUM",
    "high": "HIGH",
    "xhigh": "HIGH",
    "max": "HIGH",
}


def _strip_unsupported_gemini_schema_keys(schema: Any) -> Any:
    """Recursively strip JSON Schema keywords rejected by Gemini functionDeclarations."""
    if isinstance(schema, dict):
        disallowed = {"additionalProperties", "$schema", "default"}
        return {
            k: _strip_unsupported_gemini_schema_keys(v)
            for k, v in schema.items()
            if k not in disallowed
        }
    if isinstance(schema, list):
        return [_strip_unsupported_gemini_schema_keys(item) for item in schema]
    return schema


def _convert_contents_for_gemini(messages: list[ChatMessage]) -> list[dict[str, Any]]:
    contents: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "user":
            parts: list[dict[str, Any]] = []
            for img in msg.images:
                parts.append(
                    {
                        "inlineData": {
                            "mimeType": img.media_type,
                            "data": img.data_base64,
                        }
                    }
                )
            if msg.text or not parts:
                parts.append({"text": msg.text or " "})
            contents.append({"role": "user", "parts": parts})

        elif msg.role == "assistant":
            parts = []
            if msg.text:
                part_entry: dict[str, Any] = {"text": msg.text}
                if msg.thinking_signature and not msg.tool_calls:
                    part_entry["thoughtSignature"] = msg.thinking_signature
                parts.append(part_entry)
            for tc in msg.tool_calls:
                fc_part: dict[str, Any] = {
                    "functionCall": {
                        "name": tc.name,
                        "args": tc.arguments,
                    }
                }
                if tc.thought_signature:
                    fc_part["thoughtSignature"] = tc.thought_signature
                parts.append(fc_part)
            if not parts:
                parts.append({"text": " "})
            contents.append({"role": "model", "parts": parts})

        elif msg.role == "tool":
            parts = []
            for tr in msg.tool_results:
                parts.append(
                    {
                        "functionResponse": {
                            "name": tr.name,
                            "response": {
                                "result": tr.content or "(empty)",
                                "is_error": tr.is_error,
                            },
                        }
                    }
                )
                for img in tr.images:
                    parts.append(
                        {
                            "inlineData": {
                                "mimeType": img.media_type,
                                "data": img.data_base64,
                            }
                        }
                    )
            if parts:
                contents.append({"role": "user", "parts": parts})
    return contents


class GeminiApiBackend(AgentBackend):
    """Direct Google Gemini SSE backend (`streamGenerateContent?alt=sse`)."""

    def __init__(
        self,
        spec: ModelSpec,
        *,
        api_key: str,
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(spec)
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self._client = http_client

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
                "Missing Gemini API key. Set GEMINI_API_KEY / GOOGLE_API_KEY "
                "or run `/login gemini <key>`."
            )

        endpoint = (
            f"{self.base_url}/models/{self.spec.model_id}:streamGenerateContent?alt=sse"
        )

        gen_config: dict[str, Any] = {}
        effort = (reasoning_effort or "off").strip().lower()
        if self.spec.supports_thinking and effort in _GEMINI_THINKING_BUDGETS:
            lower_model = self.spec.model_id.lower()
            if lower_model.startswith("gemini-3"):
                gen_config["thinkingConfig"] = {
                    "includeThoughts": True,
                    "thinkingLevel": _GEMINI_THINKING_LEVELS[effort],
                }
            elif lower_model.startswith("gemini-2.5"):
                gen_config["thinkingConfig"] = {
                    "includeThoughts": True,
                    "thinkingBudget": _GEMINI_THINKING_BUDGETS[effort],
                }

        payload: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": _convert_contents_for_gemini(messages),
        }
        if gen_config:
            payload["generationConfig"] = gen_config
        if tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t.name,
                            "description": t.description,
                            "parameters": _strip_unsupported_gemini_schema_keys(
                                t.parameters
                            ),
                        }
                        for t in tools
                    ]
                }
            ]

        headers = {
            "x-goog-api-key": self.api_key,
            "Content-Type": "application/json",
        }

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        last_thought_sig: str | None = None
        tool_calls: list[ToolCallBlock] = []
        input_tokens = 0
        output_tokens = 0
        cache_read_tokens = 0
        reasoning_tokens = 0
        stop_reason = "STOP"

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=httpx.Timeout(300.0, connect=30.0)
        )
        try:
            async with client.stream(
                "POST", endpoint, headers=headers, json=payload
            ) as response:
                await raise_for_http_error(response, "Gemini")
                async for _event_name, data_str in iter_sse_payloads(
                    response, abort_event=abort_event
                ):
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(chunk, dict):
                        continue

                    candidates = chunk.get("candidates")
                    if isinstance(candidates, list) and candidates:
                        cand = candidates[0] if isinstance(candidates[0], dict) else {}
                        if cand.get("finishReason"):
                            stop_reason = str(cand["finishReason"])
                        content = cand.get("content") or {}
                        parts = content.get("parts") or []
                        if isinstance(parts, list):
                            for part in parts:
                                if not isinstance(part, dict):
                                    continue
                                sig = part.get("thoughtSignature")
                                if isinstance(sig, str) and sig:
                                    last_thought_sig = sig
                                if part.get("thought") is True:
                                    t_chunk = str(part.get("text") or "")
                                    if t_chunk:
                                        thinking_parts.append(t_chunk)
                                        emit_event(
                                            on_event,
                                            StreamEvent(
                                                kind="thinking_delta", text=t_chunk
                                            ),
                                        )
                                elif "functionCall" in part and isinstance(
                                    part["functionCall"], dict
                                ):
                                    fc = part["functionCall"]
                                    raw_args = fc.get("args")
                                    tc = ToolCallBlock(
                                        id=f"call_{uuid.uuid4().hex[:10]}",
                                        name=str(fc.get("name") or ""),
                                        arguments=(
                                            dict(raw_args)
                                            if isinstance(raw_args, dict)
                                            else {}
                                        ),
                                        thought_signature=(
                                            str(sig)
                                            if isinstance(sig, str) and sig
                                            else last_thought_sig
                                        ),
                                    )
                                    tool_calls.append(tc)
                                    emit_event(
                                        on_event,
                                        StreamEvent(kind="tool_call", tool_call=tc),
                                    )
                                elif "text" in part:
                                    c_chunk = str(part.get("text") or "")
                                    if c_chunk:
                                        text_parts.append(c_chunk)
                                        emit_event(
                                            on_event,
                                            StreamEvent(
                                                kind="text_delta", text=c_chunk
                                            ),
                                        )

                    meta = chunk.get("usageMetadata")
                    if isinstance(meta, dict):
                        prompt_tot = int(meta.get("promptTokenCount") or 0)
                        cache_read_tokens = int(
                            meta.get("cachedContentTokenCount") or cache_read_tokens
                        )
                        input_tokens = max(0, prompt_tot - cache_read_tokens)
                        cand_tot = int(meta.get("candidatesTokenCount") or 0)
                        reasoning_tokens = int(
                            meta.get("thoughtsTokenCount") or reasoning_tokens
                        )
                        output_tokens = cand_tot + reasoning_tokens
        except httpx.HTTPError as exc:
            raise backend_error_from_transport("Gemini", exc) from exc
        finally:
            if owns_client:
                await client.aclose()

        cost = estimate_cost_usd(
            model_id=self.spec.model_id,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
        )
        usage = TokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            reasoning_tokens=reasoning_tokens,
            cost_usd=cost,
        )
        emit_event(on_event, StreamEvent(kind="usage", usage=usage))
        msg = ChatMessage(
            role="assistant",
            text="".join(text_parts),
            thinking="".join(thinking_parts),
            thinking_signature=last_thought_sig,
            tool_calls=tool_calls,
            provider=self.spec.provider,
            model_id=self.spec.model_id,
            usage=usage,
        )
        return AssistantTurnResult(
            message=msg,
            usage=usage,
            stop_reason=(
                "aborted" if (abort_event and abort_event.is_set()) else stop_reason
            ),
        )
