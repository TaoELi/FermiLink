"""Core data types, model catalog, and token/cost telemetry for FermiLink harness."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

BackendKind = Literal["api", "harness"]
ReasoningLevel = Literal["off", "low", "medium", "high", "xhigh", "max"]
CollabMode = Literal["off", "coexplore", "consult", "audit", "compete", "sandwich"]

SUPPORTED_REASONING_LEVELS: tuple[str, ...] = (
    "off",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
SUPPORTED_COLLAB_MODES: tuple[str, ...] = (
    "off",
    "coexplore",
    "consult",
    "audit",
    "compete",
    "sandwich",
)


# USD per 1M tokens: (input, output, cache_read, cache_write)
MODEL_PRICING_PER_MILLION: dict[str, tuple[float, float, float, float]] = {
    # Anthropic
    "claude-opus-4-6": (15.0, 75.0, 1.5, 18.75),
    "claude-opus-4-5": (15.0, 75.0, 1.5, 18.75),
    "claude-opus-4": (15.0, 75.0, 1.5, 18.75),
    "claude-sonnet-4-6": (3.0, 15.0, 0.30, 3.75),
    "claude-sonnet-4-5": (3.0, 15.0, 0.30, 3.75),
    "claude-sonnet-4": (3.0, 15.0, 0.30, 3.75),
    "claude-3-7-sonnet": (3.0, 15.0, 0.30, 3.75),
    "claude-3-5-sonnet": (3.0, 15.0, 0.30, 3.75),
    "claude-haiku-4-5": (0.80, 4.0, 0.08, 1.0),
    "claude-3-5-haiku": (0.80, 4.0, 0.08, 1.0),
    # OpenAI / Codex
    "gpt-6": (2.50, 10.0, 0.625, 0.0),
    "gpt-5.4": (2.50, 10.0, 0.625, 0.0),
    "gpt-5": (2.00, 8.0, 0.50, 0.0),
    "gpt-5-mini": (0.40, 1.60, 0.10, 0.0),
    "gpt-4.1": (2.00, 8.0, 0.50, 0.0),
    "gpt-4.1-mini": (0.40, 1.60, 0.10, 0.0),
    "gpt-4o": (2.50, 10.0, 1.25, 0.0),
    "gpt-4o-mini": (0.15, 0.60, 0.075, 0.0),
    "codex-mini": (1.50, 6.0, 0.375, 0.0),
    "o3": (2.00, 8.0, 0.50, 0.0),
    "o4-mini": (1.10, 4.40, 0.275, 0.0),
    # Google Gemini
    "gemini-3-pro": (1.25, 10.0, 0.31, 0.0),
    "gemini-3-flash": (0.15, 0.60, 0.0375, 0.0),
    "gemini-2.5-pro": (1.25, 10.0, 0.31, 0.0),
    "gemini-2.5-flash": (0.15, 0.60, 0.0375, 0.0),
    # DeepSeek
    "deepseek-reasoner": (0.55, 2.19, 0.14, 0.0),
    "deepseek-chat": (0.27, 1.10, 0.07, 0.0),
}


def lookup_model_pricing(model_id: str) -> tuple[float, float, float, float] | None:
    """Lookup (input, output, cache_read, cache_write) USD per 1M tokens."""
    normalized = (model_id or "").strip().lower()
    if "/" in normalized:
        normalized = normalized.rsplit("/", 1)[-1]
    if normalized in MODEL_PRICING_PER_MILLION:
        return MODEL_PRICING_PER_MILLION[normalized]
    for prefix, rates in MODEL_PRICING_PER_MILLION.items():
        if normalized.startswith(prefix):
            return rates
    return None


def estimate_cost_usd(
    *,
    model_id: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float:
    """Estimate USD cost for a single turn from known model pricing tables."""
    rates = lookup_model_pricing(model_id)
    if rates is None:
        return 0.0
    in_rate, out_rate, cr_rate, cw_rate = rates
    return (
        (max(0, input_tokens) * in_rate)
        + (max(0, output_tokens) * out_rate)
        + (max(0, cache_read_tokens) * cr_rate)
        + (max(0, cache_write_tokens) * cw_rate)
    ) / 1_000_000.0


def format_compact_tokens(count: int) -> str:
    """Format token count into compact footer representation (Pi style)."""
    n = max(0, int(count))
    if n < 1000:
        return str(n)
    if n < 10_000:
        return f"{n / 1000:.1f}k"
    if n < 1_000_000:
        return f"{round(n / 1000)}k"
    if n < 10_000_000:
        return f"{n / 1_000_000:.1f}M"
    return f"{round(n / 1_000_000)}M"


@dataclass
class TokenUsage:
    """Accumulated or single-turn token and cost telemetry."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: float = 0.0
    is_harness_or_sub: bool = False
    estimated: bool = False
    context_tokens: int = 0

    @property
    def prompt_total_tokens(self) -> int:
        return (
            max(0, self.input_tokens)
            + max(0, self.cache_read_tokens)
            + max(0, self.cache_write_tokens)
        )

    @property
    def effective_context_tokens(self) -> int:
        if self.context_tokens > 0:
            return max(0, int(self.context_tokens))
        return self.prompt_total_tokens

    @property
    def total_tokens(self) -> int:
        return self.prompt_total_tokens + max(0, self.output_tokens)

    @property
    def cache_hit_percent(self) -> float | None:
        prompt_total = self.prompt_total_tokens
        if prompt_total <= 0 or (
            self.cache_read_tokens <= 0 and self.cache_write_tokens <= 0
        ):
            return None
        return (self.cache_read_tokens / prompt_total) * 100.0

    def add(self, other: TokenUsage) -> None:
        self.input_tokens += max(0, int(other.input_tokens))
        self.output_tokens += max(0, int(other.output_tokens))
        self.cache_read_tokens += max(0, int(other.cache_read_tokens))
        self.cache_write_tokens += max(0, int(other.cache_write_tokens))
        self.reasoning_tokens += max(0, int(other.reasoning_tokens))
        self.cost_usd += max(0.0, float(other.cost_usd))
        if other.is_harness_or_sub:
            self.is_harness_or_sub = True
        if other.estimated:
            self.estimated = True

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "cost_usd": round(self.cost_usd, 6),
            "is_harness_or_sub": self.is_harness_or_sub,
            "estimated": self.estimated,
        }
        if self.context_tokens > 0:
            out["context_tokens"] = self.context_tokens
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> TokenUsage:
        if not isinstance(data, dict):
            return cls()
        return cls(
            input_tokens=int(data.get("input_tokens") or 0),
            output_tokens=int(data.get("output_tokens") or 0),
            cache_read_tokens=int(data.get("cache_read_tokens") or 0),
            cache_write_tokens=int(data.get("cache_write_tokens") or 0),
            reasoning_tokens=int(data.get("reasoning_tokens") or 0),
            cost_usd=float(data.get("cost_usd") or 0.0),
            is_harness_or_sub=bool(data.get("is_harness_or_sub", False)),
            estimated=bool(data.get("estimated", False)),
            context_tokens=int(data.get("context_tokens") or 0),
        )


@dataclass(frozen=True)
class ModelSpec:
    """Normalized specification for either a direct API model or local CLI harness."""

    backend: BackendKind
    provider: str
    model_id: str
    context_window: int = 200_000
    base_url: str | None = None
    api_key_env: str | None = None
    supports_thinking: bool = True
    supports_images: bool = True
    role_hint: str = "general"

    @property
    def spec_id(self) -> str:
        if self.backend == "harness":
            if self.model_id and self.model_id != "default":
                return f"harness::{self.provider}/{self.model_id}"
            return f"harness::{self.provider}"
        return f"{self.provider}/{self.model_id}"

    @property
    def display_label(self) -> str:
        if self.backend == "harness":
            if self.model_id and self.model_id != "default":
                return f"harness::{self.provider}/{self.model_id}"
            return f"harness::{self.provider}"
        return f"{self.provider}/{self.model_id}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "provider": self.provider,
            "model_id": self.model_id,
            "context_window": self.context_window,
            "base_url": self.base_url,
            "api_key_env": self.api_key_env,
            "supports_thinking": self.supports_thinking,
            "supports_images": self.supports_images,
            "role_hint": self.role_hint,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ModelSpec:
        backend_raw = str(payload.get("backend") or "api").strip().lower()
        backend: BackendKind = "harness" if backend_raw == "harness" else "api"
        return cls(
            backend=backend,
            provider=str(payload.get("provider") or "openai").strip().lower(),
            model_id=str(payload.get("model_id") or "default").strip(),
            context_window=int(payload.get("context_window") or 200_000),
            base_url=(
                str(payload["base_url"]).strip()
                if isinstance(payload.get("base_url"), str)
                and str(payload["base_url"]).strip()
                else None
            ),
            api_key_env=(
                str(payload["api_key_env"]).strip()
                if isinstance(payload.get("api_key_env"), str)
                and str(payload["api_key_env"]).strip()
                else None
            ),
            supports_thinking=bool(payload.get("supports_thinking", True)),
            supports_images=bool(payload.get("supports_images", True)),
            role_hint=str(payload.get("role_hint") or "general").strip(),
        )


@dataclass
class ImageAttachment:
    """Base64-encoded image block for multimodal scientific plot/diagram inspection."""

    media_type: str
    data_base64: str
    source_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "media_type": self.media_type,
            "data_base64": self.data_base64,
            "source_path": self.source_path,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ImageAttachment:
        return cls(
            media_type=str(data.get("media_type") or "image/png"),
            data_base64=str(data.get("data_base64") or ""),
            source_path=(
                str(data["source_path"])
                if isinstance(data.get("source_path"), str)
                else None
            ),
        )


@dataclass
class ToolCallBlock:
    """Single LLM tool invocation request."""

    id: str
    name: str
    arguments: dict[str, Any]
    thought_signature: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "arguments": self.arguments,
        }
        if self.thought_signature:
            out["thought_signature"] = self.thought_signature
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ToolCallBlock:
        args = data.get("arguments")
        return cls(
            id=str(data.get("id") or ""),
            name=str(data.get("name") or ""),
            arguments=dict(args) if isinstance(args, dict) else {},
            thought_signature=(
                str(data["thought_signature"])
                if isinstance(data.get("thought_signature"), str)
                else None
            ),
        )


@dataclass
class ToolResultBlock:
    """Tool execution output returned to the LLM."""

    tool_call_id: str
    name: str
    content: str
    is_error: bool = False
    images: list[ImageAttachment] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_call_id": self.tool_call_id,
            "name": self.name,
            "content": self.content,
            "is_error": self.is_error,
            "images": [img.to_dict() for img in self.images],
            "details": self.details,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ToolResultBlock:
        raw_images = data.get("images")
        images = (
            [ImageAttachment.from_dict(x) for x in raw_images if isinstance(x, dict)]
            if isinstance(raw_images, list)
            else []
        )
        raw_details = data.get("details")
        return cls(
            tool_call_id=str(data.get("tool_call_id") or ""),
            name=str(data.get("name") or ""),
            content=str(data.get("content") or ""),
            is_error=bool(data.get("is_error", False)),
            images=images,
            details=dict(raw_details) if isinstance(raw_details, dict) else {},
        )


@dataclass
class ChatMessage:
    """Canonical conversation message across direct APIs and CLI harnesses."""

    role: Literal["user", "assistant", "tool"]
    text: str = ""
    thinking: str = ""
    thinking_signature: str | None = None
    images: list[ImageAttachment] = field(default_factory=list)
    tool_calls: list[ToolCallBlock] = field(default_factory=list)
    tool_results: list[ToolResultBlock] = field(default_factory=list)
    provider: str | None = None
    model_id: str | None = None
    usage: TokenUsage | None = None
    # Assistant content blocks exactly as the provider returned them (for verbatim replay).
    provider_content: list[dict[str, Any]] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "role": self.role,
            "text": self.text,
        }
        if self.provider_content:
            payload["provider_content"] = self.provider_content
        if self.thinking:
            payload["thinking"] = self.thinking
        if self.thinking_signature:
            payload["thinking_signature"] = self.thinking_signature
        if self.images:
            payload["images"] = [img.to_dict() for img in self.images]
        if self.tool_calls:
            payload["tool_calls"] = [tc.to_dict() for tc in self.tool_calls]
        if self.tool_results:
            payload["tool_results"] = [tr.to_dict() for tr in self.tool_results]
        if self.provider:
            payload["provider"] = self.provider
        if self.model_id:
            payload["model_id"] = self.model_id
        if self.usage is not None:
            payload["usage"] = self.usage.to_dict()
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ChatMessage:
        role_raw = str(data.get("role") or "user")
        role: Literal["user", "assistant", "tool"] = (
            role_raw if role_raw in {"user", "assistant", "tool"} else "user"  # type: ignore[assignment]
        )
        return cls(
            role=role,
            text=str(data.get("text") or ""),
            thinking=str(data.get("thinking") or ""),
            thinking_signature=(
                str(data["thinking_signature"])
                if isinstance(data.get("thinking_signature"), str)
                else None
            ),
            images=[
                ImageAttachment.from_dict(x)
                for x in (data.get("images") or [])
                if isinstance(x, dict)
            ],
            tool_calls=[
                ToolCallBlock.from_dict(x)
                for x in (data.get("tool_calls") or [])
                if isinstance(x, dict)
            ],
            tool_results=[
                ToolResultBlock.from_dict(x)
                for x in (data.get("tool_results") or [])
                if isinstance(x, dict)
            ],
            provider=(
                str(data["provider"]) if isinstance(data.get("provider"), str) else None
            ),
            model_id=(
                str(data["model_id"]) if isinstance(data.get("model_id"), str) else None
            ),
            usage=(
                TokenUsage.from_dict(data["usage"])
                if isinstance(data.get("usage"), dict)
                else None
            ),
            provider_content=(
                [dict(b) for b in data["provider_content"] if isinstance(b, dict)]
                if isinstance(data.get("provider_content"), list)
                else None
            ),
        )


@dataclass
class StreamEvent:
    """Incremental event emitted during an assistant turn or tool execution."""

    kind: Literal[
        "text_delta",
        "thinking_delta",
        "tool_call",
        "tool_output",
        "usage",
        "status",
        "notice",
        "error",
    ]
    text: str = ""
    tool_call: ToolCallBlock | None = None
    usage: TokenUsage | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class AssistantTurnResult:
    """Completed assistant generation turn returned by an AgentBackend."""

    message: ChatMessage
    usage: TokenUsage
    stop_reason: str = "stop"
