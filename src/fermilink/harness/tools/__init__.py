"""Minimal scientific toolset factory for FermiLink interactive harness."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fermilink.harness.tools.base import HarnessTool, ToolContext, ToolRegistry
from fermilink.harness.tools.fs_shell import BashTool, EditTool, ReadTool, WriteTool
from fermilink.harness.tools.web_search import WebSearchTool

if TYPE_CHECKING:
    from fermilink.harness.tools.job_wait import JobWaitTool
    from fermilink.harness.tools.peer_agents import (
        PeerAgentsTool,
        PeerRunOutcome,
        format_peer_outcomes_markdown,
        run_peer_council,
    )


def build_default_tool_registry(*, include_peers: bool = True) -> ToolRegistry:
    """Create FermiLink's minimal scientific tool registry (6 core tools + optional peer_agents)."""
    from fermilink.harness.tools.job_wait import JobWaitTool
    from fermilink.harness.tools.peer_agents import PeerAgentsTool

    tools: list[HarnessTool] = [
        ReadTool(),
        WriteTool(),
        EditTool(),
        BashTool(),
        WebSearchTool(),
        JobWaitTool(),
    ]
    if include_peers:
        tools.append(PeerAgentsTool())
    return ToolRegistry(tools)


def __getattr__(name: str) -> Any:
    if name == "JobWaitTool":
        from fermilink.harness.tools.job_wait import JobWaitTool

        return JobWaitTool
    if name in {
        "PeerAgentsTool",
        "PeerRunOutcome",
        "format_peer_outcomes_markdown",
        "run_peer_council",
    }:
        from fermilink.harness.tools import peer_agents as _pa

        return getattr(_pa, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "BashTool",
    "EditTool",
    "HarnessTool",
    "JobWaitTool",
    "PeerAgentsTool",
    "PeerRunOutcome",
    "ReadTool",
    "ToolContext",
    "ToolRegistry",
    "WebSearchTool",
    "WriteTool",
    "build_default_tool_registry",
    "format_peer_outcomes_markdown",
    "run_peer_council",
]
