"""Tool abstraction and execution registry for FermiLink scientific harness."""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

import httpx

from fermilink.harness.backends.base import ToolSchema
from fermilink.harness.types import ToolCallBlock, ToolResultBlock

if TYPE_CHECKING:
    from fermilink.harness.config import HarnessConfig
    from fermilink.harness.session import HarnessSession


# How to launch a detached job so `job_wait` can verify its exit status. The command runs in a
# subshell so that an `exit` inside it cannot skip writing the status, and any exit file left by
# an earlier run is removed first.
EXIT_FILE_LAUNCH_RECIPE = (
    "rm -f run.exit; nohup bash -c '( <command> ); echo $? > run.exit' > run.log 2>&1 & echo $!"
)


@dataclass
class ToolContext:
    """Runtime context supplied to every tool execution."""

    cwd: Path
    session: HarnessSession | None = None
    config: HarnessConfig | None = None
    abort_event: asyncio.Event | None = None
    on_status: Callable[[str], None] | None = None
    hpc_active: bool = False
    auth_path: Path | None = None
    http_client: httpx.AsyncClient | None = None

    def emit_status(self, text: str) -> None:
        if self.on_status is not None:
            self.on_status(text)


class HarnessTool(ABC):
    """Base contract for a minimal scientific harness tool."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Unique tool identifier."""

    @property
    @abstractmethod
    def summary(self) -> str:
        """One-line summary injected into `<tools>` system prompt section."""

    @property
    @abstractmethod
    def description(self) -> str:
        """Concise description passed in API tool schema."""

    @property
    @abstractmethod
    def parameters(self) -> dict[str, Any]:
        """JSON Schema object for tool parameters."""

    def to_schema(self) -> ToolSchema:
        return ToolSchema(
            name=self.name,
            description=self.description,
            parameters=self.parameters,
        )

    @abstractmethod
    async def execute(
        self,
        arguments: dict[str, Any],
        ctx: ToolContext,
        *,
        tool_call_id: str = "",
    ) -> ToolResultBlock:
        """Execute tool deterministically and return a `ToolResultBlock`."""


class ToolRegistry:
    """Ordered collection of active harness tools."""

    def __init__(self, tools: list[HarnessTool] | None = None) -> None:
        self._tools: dict[str, HarnessTool] = {}
        for tool in tools or []:
            self.register(tool)

    def register(self, tool: HarnessTool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> HarnessTool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return list(self._tools.keys())

    def schemas(self) -> list[ToolSchema]:
        return [tool.to_schema() for tool in self._tools.values()]

    def summaries(self) -> list[tuple[str, str]]:
        return [(tool.name, tool.summary) for tool in self._tools.values()]

    async def execute_call(
        self,
        call: ToolCallBlock,
        ctx: ToolContext,
    ) -> ToolResultBlock:
        tool = self._tools.get(call.name)
        if tool is None:
            valid = ", ".join(self.names())
            return ToolResultBlock(
                tool_call_id=call.id,
                name=call.name,
                content=f"Error: Unknown tool '{call.name}'. Available tools: {valid}",
                is_error=True,
            )
        try:
            return await tool.execute(
                call.arguments,
                ctx,
                tool_call_id=call.id,
            )
        except Exception as exc:
            return ToolResultBlock(
                tool_call_id=call.id,
                name=call.name,
                content=f"Tool '{call.name}' failed: {type(exc).__name__}: {exc}",
                is_error=True,
            )
