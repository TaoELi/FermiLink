"""Base streaming backend protocol and SSE helpers for FermiLink harness."""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from dataclasses import dataclass
import json
from typing import Any, AsyncIterator, Callable

import httpx

from fermilink.harness.types import (
    AssistantTurnResult,
    ChatMessage,
    ModelSpec,
    StreamEvent,
)


class BackendError(RuntimeError):
    """Explicit failure raised by an API or local CLI harness backend."""


class TransientBackendError(BackendError):
    """Failure that is likely to succeed on retry (rate limit, overload, dropped connection)."""


# HTTP statuses worth retrying with backoff (request timeout, conflict, rate limit, server/overload).
RETRYABLE_HTTP_STATUS_CODES: frozenset[int] = frozenset(
    {408, 409, 425, 429, 500, 502, 503, 504, 529}
)


def backend_error_from_transport(provider: str, exc: Exception) -> BackendError:
    """Translate an `httpx` transport failure into a `BackendError` the harness can report or retry."""
    detail = str(exc).strip() or type(exc).__name__
    if isinstance(exc, httpx.TimeoutException):
        return TransientBackendError(
            f"{provider} request timed out ({type(exc).__name__}): {detail}"
        )
    if isinstance(exc, httpx.TransportError):
        return TransientBackendError(
            f"{provider} connection failed ({type(exc).__name__}): {detail}"
        )
    return BackendError(f"{provider} request failed ({type(exc).__name__}): {detail}")


@dataclass(frozen=True)
class ToolSchema:
    """Provider-neutral JSON Schema tool declaration."""

    name: str
    description: str
    parameters: dict[str, Any]


EventCallback = Callable[[StreamEvent], None]


class AgentBackend(ABC):
    """Unified async streaming interface for direct LLM APIs and local CLI harnesses."""

    def __init__(self, spec: ModelSpec) -> None:
        self.spec = spec

    @abstractmethod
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
        """Stream one assistant turn (text, thinking, tool calls, and token usage)."""


def emit_event(callback: EventCallback | None, event: StreamEvent) -> None:
    if callback is not None:
        callback(event)


async def iter_sse_payloads(
    response: httpx.Response,
    *,
    abort_event: asyncio.Event | None = None,
) -> AsyncIterator[tuple[str | None, str]]:
    """Yield `(event_name, data_payload)` from an HTTP Server-Sent Events stream."""
    event_name: str | None = None
    data_lines: list[str] = []

    async for raw_line in response.aiter_lines():
        if abort_event is not None and abort_event.is_set():
            break
        line = raw_line.rstrip("\r")
        if not line:
            if data_lines:
                payload = "\n".join(data_lines)
                yield event_name, payload
                event_name = None
                data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_name = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:") :].lstrip(" "))

    if data_lines:
        yield event_name, "\n".join(data_lines)


async def raise_for_http_error(response: httpx.Response, provider: str) -> None:
    if response.status_code < 400:
        return
    body_bytes = await response.aread()
    body_text = body_bytes.decode("utf-8", errors="replace").strip()
    detail = body_text[:600]
    try:
        parsed = json.loads(body_text)
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict) and err.get("message"):
                detail = str(err["message"])
            elif isinstance(err, str):
                detail = err
    except json.JSONDecodeError:
        pass
    message = f"{provider} API error (HTTP {response.status_code}): {detail}"
    if response.status_code in RETRYABLE_HTTP_STATUS_CODES:
        raise TransientBackendError(message)
    raise BackendError(message)
