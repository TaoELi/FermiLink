"""Minimal, multi-provider interactive scientific agent harness for FermiLink."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fermilink.harness.types import (
    ChatMessage,
    ModelSpec,
    StreamEvent,
    TokenUsage,
    ToolCallBlock,
    ToolResultBlock,
)

if TYPE_CHECKING:
    from fermilink.harness.loop import HarnessRuntime
    from fermilink.harness.tui import run_harness_cli


def __getattr__(name: str) -> Any:
    if name == "HarnessRuntime":
        from fermilink.harness.loop import HarnessRuntime

        return HarnessRuntime
    if name == "run_harness_cli":
        from fermilink.harness.tui import run_harness_cli

        return run_harness_cli
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ChatMessage",
    "HarnessRuntime",
    "ModelSpec",
    "StreamEvent",
    "TokenUsage",
    "ToolCallBlock",
    "ToolResultBlock",
    "run_harness_cli",
]
