"""Direct Anthropic Messages API SSE backend with prompt caching and extended thinking."""

from __future__ import annotations

import asyncio
import copy
import json
import re
from typing import Any

import httpx

from fermilink.harness.backends.base import (
    AgentBackend,
    BackendError,
    EventCallback,
    ToolSchema,
    TransientBackendError,
    backend_error_from_transport,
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

# Manual thinking budgets for models that still take `budget_tokens` (Claude 4.5 and earlier).
_THINKING_BUDGETS: dict[str, int] = {
    "low": 2048,
    "medium": 4096,
    "high": 10240,
    "xhigh": 20480,
    "max": 32000,
}

# Output-token ceilings requested per generation. Streaming is always used, so a large
# ceiling does not risk HTTP timeouts; it only stops long scripts being cut off mid-file.
_MAX_TOKENS_CURRENT = 64_000  # Claude 4.6+ models accept up to 128K
_MAX_TOKENS_LEGACY = 32_000  # safe for every Claude 3.7-4.5 model (Opus 4/4.1 cap at 32K)
_MAX_TOKENS_FALLBACK = 8_192  # Claude 3.5 and unrecognized model ids
_MIN_VISIBLE_OUTPUT_TOKENS = 8_192

_CLAUDE_NEW_ID_RE = re.compile(
    r"claude-(opus|sonnet|haiku|fable|mythos)-(\d{1,2})(?:-(\d{1,2}))?(?!\d)"
)
_CLAUDE_OLD_ID_RE = re.compile(r"claude-(\d)(?:-(\d))?-(opus|sonnet|haiku)")
_TRANSIENT_STREAM_ERROR_TYPES = {"overloaded_error", "api_error", "rate_limit_error"}


def _parse_claude_model(model_id: str) -> tuple[str, tuple[int, int]] | None:
    """Return `(family, (major, minor))` for ids such as `claude-opus-4-8` or `claude-3-7-sonnet-...`."""
    lower = (model_id or "").lower()
    m = _CLAUDE_NEW_ID_RE.search(lower)
    if m:
        return m.group(1), (int(m.group(2)), int(m.group(3) or 0))
    m = _CLAUDE_OLD_ID_RE.search(lower)
    if m:
        return m.group(3), (int(m.group(1)), int(m.group(2) or 0))
    return None


def _thinking_mode(model_id: str) -> str:
    """Classify how a model takes reasoning controls: `adaptive`, `budget`, or `none`.

    Claude 4.6 and later use adaptive thinking with `output_config.effort` (a fixed
    `budget_tokens` is rejected on 4.7+). Claude 3.7-4.5 use `budget_tokens`.
    """
    parsed = _parse_claude_model(model_id)
    if parsed is None:
        # Unrecognized `claude-*` ids are assumed to be newer than this table.
        return "adaptive" if "claude" in (model_id or "").lower() else "none"
    family, version = parsed
    if family in {"fable", "mythos"}:
        return "adaptive"
    if family == "opus":
        return "adaptive" if version >= (4, 6) else ("budget" if version >= (4, 0) else "none")
    if family == "sonnet":
        return "adaptive" if version >= (4, 6) else ("budget" if version >= (3, 7) else "none")
    if family == "haiku":
        return "adaptive" if version >= (5, 0) else ("budget" if version >= (4, 5) else "none")
    return "none"


def _supports_extended_thinking(model_id: str) -> bool:
    return _thinking_mode(model_id) != "none"


def _can_disable_adaptive_thinking(model_id: str) -> bool:
    """Whether `thinking: {type: "disabled"}` is accepted without side conditions."""
    parsed = _parse_claude_model(model_id)
    if parsed is None:
        return False
    family, version = parsed
    if family == "opus":
        return (4, 6) <= version <= (4, 8)
    if family == "sonnet":
        return version in {(4, 6), (5, 0)}
    if family == "haiku":
        return version == (5, 5)
    return False


def resolve_anthropic_generation_params(
    model_id: str,
    reasoning_effort: str,
    *,
    supports_thinking: bool = True,
) -> dict[str, Any]:
    """Return the `max_tokens`, `thinking`, and `output_config` request fields for a model and effort.

    Every FermiLink level (`off`, `low`, `medium`, `high`, `xhigh`, `max`) maps to a request the
    model accepts, so no level silently turns reasoning off.
    """
    effort = (reasoning_effort or "off").strip().lower()
    mode = _thinking_mode(model_id) if supports_thinking else "none"
    params: dict[str, Any] = {}

    if mode == "adaptive":
        params["max_tokens"] = _MAX_TOKENS_CURRENT
        parsed = _parse_claude_model(model_id)
        is_4_6 = parsed is not None and parsed[1] == (4, 6)
        if effort == "off":
            if _can_disable_adaptive_thinking(model_id):
                params["thinking"] = {"type": "disabled"}
            else:
                # Thinking cannot be switched off on this model; use the lowest effort instead.
                params["output_config"] = {"effort": "low"}
            return params
        if effort not in {"low", "medium", "high", "xhigh", "max"}:
            effort = "high"
        if is_4_6 and effort == "xhigh":
            effort = "high"  # `xhigh` was introduced with Claude Opus 4.7
        thinking: dict[str, Any] = {"type": "adaptive"}
        if not is_4_6:
            # Newer models return empty thinking text unless a summary is requested.
            thinking["display"] = "summarized"
        params["thinking"] = thinking
        params["output_config"] = {"effort": effort}
        return params

    if mode == "budget":
        max_tokens = _MAX_TOKENS_LEGACY
        params["max_tokens"] = max_tokens
        budget = _THINKING_BUDGETS.get(effort, 0)
        if budget > 0:
            budget = max(1024, min(budget, max_tokens - _MIN_VISIBLE_OUTPUT_TOKENS))
            params["thinking"] = {"type": "enabled", "budget_tokens": budget}
        return params

    params["max_tokens"] = _MAX_TOKENS_FALLBACK
    return params


def _strip_thinking_blocks(converted: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove replayed thinking blocks (used once when the API rejects their signatures)."""
    cleaned: list[dict[str, Any]] = []
    for msg in converted:
        content = msg.get("content")
        if msg.get("role") == "assistant" and isinstance(content, list):
            kept = [
                b
                for b in content
                if not (
                    isinstance(b, dict)
                    and b.get("type") in {"thinking", "redacted_thinking"}
                )
            ]
            cleaned.append({**msg, "content": kept or [{"type": "text", "text": " "}]})
        else:
            cleaned.append(msg)
    return cleaned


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
            if msg.provider == "anthropic" and msg.provider_content:
                # Replay the assistant turn exactly as the API returned it (thinking blocks
                # with their signatures, in order); reconstructing it can invalidate them.
                converted.append(
                    {"role": "assistant", "content": copy.deepcopy(msg.provider_content)}
                )
                continue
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
        # Thinking blocks cannot carry a cache marker; use the last block that can.
        for pos in range(len(last_blocks) - 1, -1, -1):
            block = last_blocks[pos]
            if isinstance(block, dict) and block.get("type") not in {
                "thinking",
                "redacted_thinking",
            }:
                last_blocks[pos] = {**block, "cache_control": {"type": "ephemeral"}}
                break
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

        gen_params = resolve_anthropic_generation_params(
            self.spec.model_id,
            reasoning_effort,
            supports_thinking=self.spec.supports_thinking,
        )

        payload: dict[str, Any] = {
            "model": self.spec.model_id,
            "max_tokens": gen_params["max_tokens"],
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
        if "thinking" in gen_params:
            payload["thinking"] = gen_params["thinking"]
        if "output_config" in gen_params:
            payload["output_config"] = gen_params["output_config"]

        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        # Content blocks exactly as returned, keyed by stream index, for verbatim replay.
        blocks_by_index: dict[int, dict[str, Any]] = {}
        tool_json_parts: dict[int, list[str]] = {}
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
            for attempt in range(2):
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
                                output_tokens = int(
                                    u.get("output_tokens") or output_tokens
                                )
                                cache_read_tokens = int(
                                    u.get("cache_read_input_tokens") or cache_read_tokens
                                )
                                cache_write_tokens = int(
                                    u.get("cache_creation_input_tokens")
                                    or cache_write_tokens
                                )

                            elif etype == "content_block_start":
                                idx = int(event.get("index") or 0)
                                cb = event.get("content_block") or {}
                                if isinstance(cb, dict):
                                    blocks_by_index[idx] = dict(cb)
                                    if cb.get("type") == "tool_use":
                                        tool_json_parts[idx] = []

                            elif etype == "content_block_delta":
                                idx = int(event.get("index") or 0)
                                delta = event.get("delta") or {}
                                dtype = delta.get("type")
                                block = blocks_by_index.setdefault(idx, {})
                                if dtype == "text_delta":
                                    chunk = str(delta.get("text") or "")
                                    if chunk:
                                        text_parts.append(chunk)
                                        block.setdefault("type", "text")
                                        block["text"] = str(block.get("text") or "") + chunk
                                        emit_event(
                                            on_event,
                                            StreamEvent(kind="text_delta", text=chunk),
                                        )
                                elif dtype == "thinking_delta":
                                    chunk = str(delta.get("thinking") or "")
                                    if chunk:
                                        thinking_parts.append(chunk)
                                        block.setdefault("type", "thinking")
                                        block["thinking"] = (
                                            str(block.get("thinking") or "") + chunk
                                        )
                                        emit_event(
                                            on_event,
                                            StreamEvent(kind="thinking_delta", text=chunk),
                                        )
                                elif dtype == "signature_delta":
                                    sig = delta.get("signature")
                                    if isinstance(sig, str) and sig:
                                        block.setdefault("type", "thinking")
                                        block["signature"] = (
                                            str(block.get("signature") or "") + sig
                                        )
                                elif dtype == "input_json_delta":
                                    partial = str(delta.get("partial_json") or "")
                                    if idx in tool_json_parts and partial:
                                        tool_json_parts[idx].append(partial)

                            elif etype == "message_delta":
                                delta = event.get("delta") or {}
                                if delta.get("stop_reason"):
                                    stop_reason = str(delta["stop_reason"])
                                u = event.get("usage") or {}
                                if "output_tokens" in u:
                                    output_tokens = int(
                                        u.get("output_tokens") or output_tokens
                                    )

                            elif etype == "error":
                                err = event.get("error") or {}
                                message = (
                                    f"Anthropic stream error: {err.get('message') or err}"
                                )
                                if err.get("type") in _TRANSIENT_STREAM_ERROR_TYPES:
                                    raise TransientBackendError(message)
                                raise BackendError(message)
                    break
                except BackendError as exc:
                    # A replayed thinking block can be rejected after the history changed
                    # (compaction, fork, edited system prompt). Drop those blocks and retry once.
                    low = str(exc).lower()
                    if attempt == 0 and "signature" in low and "thinking" in low:
                        payload["messages"] = _strip_thinking_blocks(payload["messages"])
                        continue
                    raise
        except httpx.HTTPError as exc:
            raise backend_error_from_transport("Anthropic", exc) from exc
        finally:
            if owns_client:
                await client.aclose()

        aborted = bool(abort_event and abort_event.is_set())
        tool_calls: list[ToolCallBlock] = []
        tool_args_complete = True
        for idx in sorted(blocks_by_index):
            block = blocks_by_index[idx]
            if block.get("type") != "tool_use":
                continue
            joined = "".join(tool_json_parts.get(idx, [])).strip()
            args: dict[str, Any] = {}
            if joined:
                try:
                    parsed_args = json.loads(joined)
                    if isinstance(parsed_args, dict):
                        args = parsed_args
                except json.JSONDecodeError:
                    args = {"_raw": joined}
                    tool_args_complete = False
            elif isinstance(block.get("input"), dict):
                args = dict(block["input"])
            block["input"] = args
            block["id"] = str(block.get("id") or f"toolu_{idx}")
            block["name"] = str(block.get("name") or "")
            tc = ToolCallBlock(id=block["id"], name=block["name"], arguments=args)
            tool_calls.append(tc)
            emit_event(on_event, StreamEvent(kind="tool_call", tool_call=tc))

        ordered_blocks = [blocks_by_index[idx] for idx in sorted(blocks_by_index)]
        thinking_blocks = [b for b in ordered_blocks if b.get("type") == "thinking"]
        # Legacy single-block fields, kept for sessions and backends that read them.
        thinking_signature = (
            str(thinking_blocks[0].get("signature") or "") or None
            if len(thinking_blocks) == 1
            else None
        )
        # Only a complete, uninterrupted reply is safe to replay block-for-block.
        provider_content: list[dict[str, Any]] | None = None
        if ordered_blocks and not aborted and tool_args_complete and stop_reason != "max_tokens":
            provider_content = [
                b for b in ordered_blocks if not (b.get("type") == "text" and not b.get("text"))
            ] or None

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
            provider_content=provider_content,
        )
        return AssistantTurnResult(
            message=assistant_msg,
            usage=usage,
            stop_reason="aborted" if aborted else stop_reason,
        )
