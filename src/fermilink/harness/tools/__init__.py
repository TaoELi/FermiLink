"""Minimal scientific toolset factory for FermiLink interactive harness."""

from __future__ import annotations

from fermilink.harness.tools.base import HarnessTool, ToolContext, ToolRegistry
from fermilink.harness.tools.fs_shell import BashTool, EditTool, ReadTool, WriteTool
from fermilink.harness.tools.job_wait import JobWaitTool
from fermilink.harness.tools.peer_agents import (
    PeerAgentsTool,
    PeerRunOutcome,
    format_peer_outcomes_markdown,
    run_peer_council,
)
from fermilink.harness.tools.web_search import WebSearchTool


def build_default_tool_registry(*, include_peers: bool = True) -> ToolRegistry:
    """Create FermiLink's minimal scientific tool registry (6 core tools + optional peer_agents)."""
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
