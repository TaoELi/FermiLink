"""Direct OpenAI / Codex Responses & OpenAI-Compatible (DeepSeek, OpenRouter, vLLM) backend."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import json
import re
from typing import Any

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


_INLINE_THINK_RE = re.compile(
    r"^\s*<think>(.*?)</think>\s*",
    re.DOTALL | re.IGNORECASE,
)


def _split_inline_think_tags(raw_text: str) -> tuple[str, str]:
    """Extract leading `<think>...</think>` when a local server streams raw think tags in `content`."""
    match = _INLINE_THINK_RE.match(raw_text)
    if not match:
        return "", raw_text
    return match.group(1).strip(), raw_text[match.end() :]


def _supports_openai_reasoning_effort(provider: str, model_id: str) -> bool:
    if provider != "openai":
        return False
    lower = model_id.lower()
    return lower.startswith(("gpt-5", "gpt-6", "gpt-7", "o1", "o3", "o4", "codex"))


def _uses_openai_responses_api(provider: str, model_id: str) -> bool:
    if provider != "openai":
        return False
    lower = model_id.lower()
    return "codex" in lower


def _convert_messages_for_chat_completions(
    system_prompt: str,
    messages: list[ChatMessage],
    *,
    provider: str,
    supports_images: bool,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]

    for msg in messages:
        if msg.role == "user":
            if msg.images and supports_images:
                parts: list[dict[str, Any]] = []
                if msg.text:
                    parts.append({"type": "text", "text": msg.text})
                for img in msg.images:
                    parts.append(
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{img.media_type};base64,{img.data_base64}"
                            },
                        }
                    )
                out.append({"role": "user", "content": parts})
            else:
                out.append({"role": "user", "content": msg.text or " "})

        elif msg.role == "assistant":
            entry: dict[str, Any] = {
                "role": "assistant",
                "content": msg.text if msg.text else (None if msg.tool_calls else ""),
            }
            if provider == "deepseek" and "reasoner" in (msg.model_id or ""):
                entry["reasoning_content"] = msg.thinking or ""
            elif msg.thinking and provider in {
                "local",
                "deepseek",
                "openrouter",
                "together",
                "groq",
                "openai-compat",
            }:
                entry["reasoning_content"] = msg.thinking
            if msg.tool_calls:
                entry["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                        },
                    }
                    for tc in msg.tool_calls
                ]
            out.append(entry)

        elif msg.role == "tool":
            pending_images: list[dict[str, Any]] = []
            for tr in msg.tool_results:
                out.append(
                    {
                        "role": "tool",
                        "tool_call_id": tr.tool_call_id,
                        "content": tr.content or "(empty)",
                    }
                )
                if tr.images and supports_images:
                    for img in tr.images:
                        pending_images.append(
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": (
                                        f"data:{img.media_type};base64,{img.data_base64}"
                                    )
                                },
                            }
                        )
            # Chat Completions tool messages only accept text; attach read images cleanly
            if pending_images:
                out.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": "[Attached figure/image from tool result]",
                            },
                            *pending_images,
                        ],
                    }
                )

    return out


def _convert_input_for_responses_api(
    messages: list[ChatMessage],
    *,
    supports_images: bool,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "user":
            content: list[dict[str, Any]] = []
            if msg.text:
                content.append({"type": "input_text", "text": msg.text})
            if msg.images and supports_images:
                for img in msg.images:
                    content.append(
                        {
                            "type": "input_image",
                            "image_url": f"data:{img.media_type};base64,{img.data_base64}",
                        }
                    )
            if not content:
                content.append({"type": "input_text", "text": " "})
            items.append({"role": "user", "content": content})

        elif msg.role == "assistant":
            if msg.text:
                items.append(
                    {
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": msg.text}],
                    }
                )
            for tc in msg.tool_calls:
                items.append(
                    {
                        "type": "function_call",
                        "call_id": tc.id,
                        "name": tc.name,
                        "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                    }
                )

        elif msg.role == "tool":
            for tr in msg.tool_results:
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": tr.tool_call_id,
                        "output": tr.content or "(empty)",
                    }
                )
                if tr.images and supports_images:
                    img_parts = [
                        {
                            "type": "input_image",
                            "image_url": f"data:{img.media_type};base64,{img.data_base64}",
                        }
                        for img in tr.images
                    ]
                    items.append(
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_text",
                                    "text": f"[Image read from {tr.name}]",
                                },
                                *img_parts,
                            ],
                        }
                    )
    return items


class OpenAICompatApiBackend(AgentBackend):
    """Streaming backend for OpenAI, Codex (`/responses`), DeepSeek, OpenRouter, and vLLM."""

    def __init__(
        self,
        spec: ModelSpec,
        *,
        api_key: str,
        base_url: str = "https://api.openai.com/v1",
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
                f"Missing API key for provider '{self.spec.provider}'. "
                f"Set environment key or run `/login {self.spec.provider} <key>`."
            )

        if _uses_openai_responses_api(self.spec.provider, self.spec.model_id):
            return await self._stream_responses_api(
                system_prompt=system_prompt,
                messages=messages,
                tools=tools,
                reasoning_effort=reasoning_effort,
                on_event=on_event,
                abort_event=abort_event,
            )
        return await self._stream_chat_completions(
            system_prompt=system_prompt,
            messages=messages,
            tools=tools,
            reasoning_effort=reasoning_effort,
            on_event=on_event,
            abort_event=abort_event,
        )

    async def _stream_chat_completions(
        self,
        *,
        system_prompt: str,
        messages: list[ChatMessage],
        tools: list[ToolSchema],
        reasoning_effort: str,
        on_event: EventCallback | None,
        abort_event: asyncio.Event | None,
    ) -> AssistantTurnResult:
        endpoint = f"{self.base_url}/chat/completions"
        payload: dict[str, Any] = {
            "model": self.spec.model_id,
            "stream": True,
            "messages": _convert_messages_for_chat_completions(
                system_prompt,
                messages,
                provider=self.spec.provider,
                supports_images=self.spec.supports_images,
            ),
        }
        if self.spec.provider in {
            "openai",
            "deepseek",
            "openrouter",
            "together",
            "groq",
            "local",
            "openai-compat",
        }:
            payload["stream_options"] = {"include_usage": True}

        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in tools
            ]

        effort = (reasoning_effort or "").strip().lower()
        if effort in {"low", "medium", "high"} and _supports_openai_reasoning_effort(
            self.spec.provider, self.spec.model_id
        ):
            payload["reasoning_effort"] = effort
        elif effort in {"xhigh", "max"} and _supports_openai_reasoning_effort(
            self.spec.provider, self.spec.model_id
        ):
            # `xhigh`/`max` are FermiLink levels; send the highest effort this API path uses.
            payload["reasoning_effort"] = "high"
        elif self.spec.provider in {"local", "openai-compat"} and self.spec.supports_thinking:
            if effort == "off":
                payload["chat_template_kwargs"] = {"enable_thinking": False}
            elif effort in {"low", "medium", "high", "xhigh", "max"}:
                payload["chat_template_kwargs"] = {
                    "enable_thinking": True,
                    "preserve_thinking": True,
                    "reasoning_effort": "xhigh" if effort == "max" else effort,
                }

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        if self.spec.provider == "openrouter":
            headers["HTTP-Referer"] = "https://fermilink.org"
            headers["X-Title"] = "FermiLink"

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        tool_accum: dict[int, dict[str, Any]] = {}
        input_tokens = 0
        output_tokens = 0
        cache_read_tokens = 0
        reasoning_tokens = 0
        reported_cost: float | None = None
        stop_reason = "stop"

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=httpx.Timeout(300.0, connect=30.0)
        )
        try:
            async with AsyncExitStack() as stack:
                response = await stack.enter_async_context(
                    client.stream("POST", endpoint, headers=headers, json=payload)
                )
                if (
                    response.status_code == 400
                    and self.spec.provider in {"local", "openai-compat"}
                    and (
                        "chat_template_kwargs" in payload
                        or "stream_options" in payload
                    )
                ):
                    await response.aclose()
                    retry_payload = dict(payload)
                    retry_payload.pop("chat_template_kwargs", None)
                    response = await stack.enter_async_context(
                        client.stream(
                            "POST", endpoint, headers=headers, json=retry_payload
                        )
                    )
                    if response.status_code == 400 and "stream_options" in retry_payload:
                        await response.aclose()
                        retry_payload.pop("stream_options", None)
                        response = await stack.enter_async_context(
                            client.stream(
                                "POST", endpoint, headers=headers, json=retry_payload
                            )
                        )
                await raise_for_http_error(response, self.spec.provider)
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

                    choices = chunk.get("choices")
                    if isinstance(choices, list) and choices:
                        choice = choices[0] if isinstance(choices[0], dict) else {}
                        finish = choice.get("finish_reason")
                        if isinstance(finish, str) and finish:
                            stop_reason = finish
                        delta = choice.get("delta") or {}
                        if isinstance(delta, dict):
                            r_chunk = (
                                delta.get("reasoning_content")
                                or delta.get("reasoning")
                                or ""
                            )
                            if isinstance(r_chunk, str) and r_chunk:
                                thinking_parts.append(r_chunk)
                                emit_event(
                                    on_event,
                                    StreamEvent(kind="thinking_delta", text=r_chunk),
                                )
                            c_chunk = delta.get("content")
                            if isinstance(c_chunk, str) and c_chunk:
                                text_parts.append(c_chunk)
                                emit_event(
                                    on_event,
                                    StreamEvent(kind="text_delta", text=c_chunk),
                                )
                            tcs = delta.get("tool_calls")
                            if isinstance(tcs, list):
                                for tc_delta in tcs:
                                    if not isinstance(tc_delta, dict):
                                        continue
                                    idx = int(tc_delta.get("index") or 0)
                                    slot = tool_accum.setdefault(
                                        idx,
                                        {"id": "", "name": "", "args": []},
                                    )
                                    if tc_delta.get("id"):
                                        slot["id"] = str(tc_delta["id"])
                                    fn = tc_delta.get("function")
                                    if isinstance(fn, dict):
                                        if fn.get("name"):
                                            slot["name"] += str(fn["name"])
                                        if fn.get("arguments"):
                                            slot["args"].append(str(fn["arguments"]))

                    u = chunk.get("usage")
                    if isinstance(u, dict):
                        prompt_tot = int(u.get("prompt_tokens") or 0)
                        output_tokens = int(u.get("completion_tokens") or output_tokens)
                        # OpenAI cached tokens vs DeepSeek cache hit tokens
                        p_details = u.get("prompt_tokens_details")
                        cached = 0
                        if isinstance(p_details, dict):
                            cached = int(p_details.get("cached_tokens") or 0)
                        if "prompt_cache_hit_tokens" in u:
                            cached = int(u.get("prompt_cache_hit_tokens") or cached)
                        cache_read_tokens = cached
                        input_tokens = max(0, prompt_tot - cache_read_tokens)
                        c_details = u.get("completion_tokens_details")
                        if isinstance(c_details, dict):
                            reasoning_tokens = int(
                                c_details.get("reasoning_tokens") or reasoning_tokens
                            )
                        if isinstance(u.get("cost"), (int, float)):
                            reported_cost = float(u["cost"])
        except httpx.HTTPError as exc:
            raise backend_error_from_transport(self.spec.provider, exc) from exc
        finally:
            if owns_client:
                await client.aclose()

        tool_calls: list[ToolCallBlock] = []
        for idx in sorted(tool_accum):
            slot = tool_accum[idx]
            raw_args = "".join(slot["args"]).strip()
            parsed_args: dict[str, Any] = {}
            if raw_args:
                try:
                    loaded = json.loads(raw_args)
                    if isinstance(loaded, dict):
                        parsed_args = loaded
                except json.JSONDecodeError:
                    parsed_args = {"_raw": raw_args}
            tc = ToolCallBlock(
                id=slot["id"] or f"call_{idx}",
                name=slot["name"],
                arguments=parsed_args,
            )
            tool_calls.append(tc)
            emit_event(on_event, StreamEvent(kind="tool_call", tool_call=tc))

        cost = (
            reported_cost
            if reported_cost is not None
            else estimate_cost_usd(
                model_id=self.spec.model_id,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read_tokens,
            )
        )
        usage = TokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            reasoning_tokens=reasoning_tokens,
            cost_usd=cost,
        )
        emit_event(on_event, StreamEvent(kind="usage", usage=usage))

        final_text = "".join(text_parts)
        final_thinking = "".join(thinking_parts)
        if not final_thinking and final_text:
            inline_think, stripped_text = _split_inline_think_tags(final_text)
            if inline_think:
                final_thinking = inline_think
                final_text = stripped_text

        msg = ChatMessage(
            role="assistant",
            text=final_text,
            thinking=final_thinking,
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

    async def _stream_responses_api(
        self,
        *,
        system_prompt: str,
        messages: list[ChatMessage],
        tools: list[ToolSchema],
        reasoning_effort: str,
        on_event: EventCallback | None,
        abort_event: asyncio.Event | None,
    ) -> AssistantTurnResult:
        endpoint = f"{self.base_url}/responses"
        effort = (reasoning_effort or "high").strip().lower()
        mapped_effort = "high" if effort in {"xhigh", "max"} else effort

        payload: dict[str, Any] = {
            "model": self.spec.model_id,
            "instructions": system_prompt,
            "input": _convert_input_for_responses_api(
                messages, supports_images=self.spec.supports_images
            ),
            "stream": True,
        }
        if mapped_effort in {"low", "medium", "high"}:
            payload["reasoning"] = {"effort": mapped_effort, "summary": "auto"}
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                }
                for t in tools
            ]

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        fc_by_item_id: dict[str, dict[str, Any]] = {}
        fc_order: list[str] = []
        input_tokens = 0
        output_tokens = 0
        cache_read_tokens = 0
        reasoning_tokens = 0

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=httpx.Timeout(300.0, connect=30.0)
        )
        try:
            async with client.stream(
                "POST", endpoint, headers=headers, json=payload
            ) as response:
                await raise_for_http_error(response, "OpenAI Responses")
                async for _event_name, data_str in iter_sse_payloads(
                    response, abort_event=abort_event
                ):
                    if data_str == "[DONE]":
                        break
                    try:
                        ev = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(ev, dict):
                        continue

                    etype = ev.get("type")
                    if etype == "response.output_text.delta":
                        delta = str(ev.get("delta") or "")
                        if delta:
                            text_parts.append(delta)
                            emit_event(
                                on_event, StreamEvent(kind="text_delta", text=delta)
                            )
                    elif etype == "response.reasoning_summary_text.delta":
                        delta = str(ev.get("delta") or "")
                        if delta:
                            thinking_parts.append(delta)
                            emit_event(
                                on_event,
                                StreamEvent(kind="thinking_delta", text=delta),
                            )
                    elif etype == "response.output_item.added":
                        item = ev.get("item") or {}
                        if (
                            isinstance(item, dict)
                            and item.get("type") == "function_call"
                        ):
                            iid = str(item.get("id") or item.get("call_id") or "")
                            if iid:
                                fc_by_item_id[iid] = {
                                    "call_id": str(item.get("call_id") or iid),
                                    "name": str(item.get("name") or ""),
                                    "args": [],
                                }
                                fc_order.append(iid)
                    elif etype == "response.function_call_arguments.delta":
                        iid = str(ev.get("item_id") or "")
                        delta = str(ev.get("delta") or "")
                        if iid in fc_by_item_id and delta:
                            fc_by_item_id[iid]["args"].append(delta)
                    elif etype == "response.completed":
                        resp_obj = ev.get("response") or {}
                        u = resp_obj.get("usage") or {}
                        if isinstance(u, dict):
                            in_tot = int(u.get("input_tokens") or 0)
                            output_tokens = int(u.get("output_tokens") or 0)
                            in_det = u.get("input_tokens_details") or {}
                            if isinstance(in_det, dict):
                                cache_read_tokens = int(
                                    in_det.get("cached_tokens") or 0
                                )
                            input_tokens = max(0, in_tot - cache_read_tokens)
                            out_det = u.get("output_tokens_details") or {}
                            if isinstance(out_det, dict):
                                reasoning_tokens = int(
                                    out_det.get("reasoning_tokens") or 0
                                )
        except httpx.HTTPError as exc:
            raise backend_error_from_transport("OpenAI Responses", exc) from exc
        finally:
            if owns_client:
                await client.aclose()

        tool_calls: list[ToolCallBlock] = []
        for idx, iid in enumerate(fc_order):
            slot = fc_by_item_id[iid]
            raw_args = "".join(slot["args"]).strip()
            parsed: dict[str, Any] = {}
            if raw_args:
                try:
                    loaded = json.loads(raw_args)
                    if isinstance(loaded, dict):
                        parsed = loaded
                except json.JSONDecodeError:
                    parsed = {"_raw": raw_args}
            tc = ToolCallBlock(
                id=slot["call_id"] or f"call_{idx}",
                name=slot["name"],
                arguments=parsed,
            )
            tool_calls.append(tc)
            emit_event(on_event, StreamEvent(kind="tool_call", tool_call=tc))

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
            tool_calls=tool_calls,
            provider=self.spec.provider,
            model_id=self.spec.model_id,
            usage=usage,
        )
        return AssistantTurnResult(
            message=msg,
            usage=usage,
            stop_reason="aborted" if (abort_event and abort_event.is_set()) else "stop",
        )
