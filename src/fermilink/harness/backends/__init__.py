"""Backend factory connecting `ModelSpec` to direct APIs or local CLI harnesses."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from fermilink.harness.backends.anthropic_api import AnthropicApiBackend
from fermilink.harness.backends.base import (
    AgentBackend,
    BackendError,
    ToolSchema,
    TransientBackendError,
)
from fermilink.harness.backends.cli_harness import CliHarnessBackend
from fermilink.harness.backends.gemini_api import GeminiApiBackend
from fermilink.harness.backends.openai_api import OpenAICompatApiBackend
from fermilink.harness.config import resolve_api_credentials
from fermilink.harness.types import ModelSpec


def create_backend(
    spec: ModelSpec,
    *,
    cwd: Path,
    auth_path: Path | None = None,
    http_client: httpx.AsyncClient | None = None,
    readonly: bool = False,
    session_path: Path | None = None,
    session: Any = None,
    runtime_config: Any = None,
) -> AgentBackend:
    """Instantiate the appropriate streaming backend for `spec`."""
    if spec.backend == "harness":
        return CliHarnessBackend(
            spec,
            cwd=cwd,
            readonly=readonly,
            session_path=session_path,
            session=session,
            auth_path=auth_path,
            runtime_config=runtime_config,
        )

    api_key, base_url = resolve_api_credentials(spec, auth_path=auth_path)
    provider = spec.provider.strip().lower()

    if provider == "anthropic":
        return AnthropicApiBackend(
            spec,
            api_key=api_key or "",
            base_url=base_url or "https://api.anthropic.com",
            http_client=http_client,
        )
    if provider in {"gemini", "google"}:
        return GeminiApiBackend(
            spec,
            api_key=api_key or "",
            base_url=base_url or "https://generativelanguage.googleapis.com/v1beta",
            http_client=http_client,
        )
    if (
        provider
        in {
            "openai",
            "deepseek",
            "openrouter",
            "together",
            "groq",
            "local",
            "openai-compat",
        }
        or base_url
    ):
        return OpenAICompatApiBackend(
            spec,
            api_key=api_key or "",
            base_url=base_url or "https://api.openai.com/v1",
            http_client=http_client,
        )

    raise BackendError(
        f"Unsupported API provider '{spec.provider}'. "
        "Use anthropic, openai, gemini, deepseek, openrouter, local, or harness:<cli>."
    )


__all__ = [
    "AgentBackend",
    "AnthropicApiBackend",
    "BackendError",
    "CliHarnessBackend",
    "GeminiApiBackend",
    "OpenAICompatApiBackend",
    "ToolSchema",
    "TransientBackendError",
    "create_backend",
]
