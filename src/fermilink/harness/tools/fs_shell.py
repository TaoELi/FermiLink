"""Core file and shell tools (`read`, `write`, `edit`, `bash`) with scientific safeguards."""

from __future__ import annotations

import asyncio
import base64
import os
from pathlib import Path
import re
import shutil
import signal
import tempfile
from typing import Any

from fermilink.harness.tools.base import (
    EXIT_FILE_LAUNCH_RECIPE,
    HarnessTool,
    ToolContext,
)
from fermilink.harness.types import ImageAttachment, ToolResultBlock

MAX_READ_LINES = 2000
MAX_OUTPUT_BYTES = 50 * 1024
MAX_IMAGE_BYTES = 15 * 1024 * 1024

_IMAGE_MEDIA_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}

_HEAVY_LOGIN_MPI_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:mpirun|mpiexec)\s+.*?(?:-np|-n|--np)\s+([0-9]+)",
    re.IGNORECASE,
)


def _resolve_user_path(raw_path: str, cwd: Path) -> Path:
    expanded = Path(raw_path).expanduser()
    if expanded.is_absolute():
        return expanded.resolve()
    return (cwd / expanded).resolve()


class ReadTool(HarnessTool):
    """Read text/log files (with line slicing) and scientific plots/images."""

    @property
    def name(self) -> str:
        return "read"

    @property
    def summary(self) -> str:
        return "Read text/code/log slices or inspect scientific plot images (.png/.jpg)"

    @property
    def description(self) -> str:
        return (
            "Read a file's contents. Supports text files (truncated to 2000 lines or 50KB; "
            "use offset/limit for large solver logs) and plot images (.png, .jpg, .webp, .gif)."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Relative or absolute path to read.",
                },
                "offset": {
                    "type": "integer",
                    "description": "1-indexed starting line number for text files.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of lines to read (default 2000).",
                },
            },
            "required": ["path"],
        }

    async def execute(
        self,
        arguments: dict[str, Any],
        ctx: ToolContext,
        *,
        tool_call_id: str = "",
    ) -> ToolResultBlock:
        raw_path = str(arguments.get("path") or "").strip()
        if not raw_path:
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content="Error: `path` is required.",
                is_error=True,
            )
        target = _resolve_user_path(raw_path, ctx.cwd)
        if not target.exists():
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content=f"Error: File not found: {target}",
                is_error=True,
            )
        if target.is_dir():
            entries = sorted(
                p.name + ("/" if p.is_dir() else "") for p in target.iterdir()
            )
            listing = "\n".join(entries[:500])
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content=f"Directory listing for {target}:\n{listing}",
            )

        suffix = target.suffix.lower()
        if suffix in _IMAGE_MEDIA_TYPES:
            size = target.stat().st_size
            if size > MAX_IMAGE_BYTES:
                return ToolResultBlock(
                    tool_call_id=tool_call_id,
                    name=self.name,
                    content=(
                        f"Error: Image {target} is {size} bytes "
                        f"(exceeds {MAX_IMAGE_BYTES} byte limit)."
                    ),
                    is_error=True,
                )
            b64 = base64.b64encode(target.read_bytes()).decode("ascii")
            img = ImageAttachment(
                media_type=_IMAGE_MEDIA_TYPES[suffix],
                data_base64=b64,
                source_path=str(target),
            )
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content=f"Loaded image {target} ({size} bytes, {_IMAGE_MEDIA_TYPES[suffix]}).",
                images=[img],
            )

        offset = max(1, int(arguments.get("offset") or 1))
        limit = min(
            MAX_READ_LINES, max(1, int(arguments.get("limit") or MAX_READ_LINES))
        )

        raw_text = target.read_text(encoding="utf-8", errors="replace")
        all_lines = raw_text.splitlines()
        total_lines = len(all_lines)
        start_idx = offset - 1
        if start_idx >= total_lines and total_lines > 0:
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content=f"File {target} has {total_lines} lines (requested offset={offset}).",
            )

        selected: list[str] = []
        used_bytes = 0
        end_idx = min(total_lines, start_idx + limit)
        hit_byte_cap = False
        for line_no in range(start_idx, end_idx):
            formatted = f"{line_no + 1}: {all_lines[line_no]}"
            encoded_len = len(formatted.encode("utf-8")) + 1
            if used_bytes + encoded_len > MAX_OUTPUT_BYTES and selected:
                end_idx = line_no
                hit_byte_cap = True
                break
            selected.append(formatted)
            used_bytes += encoded_len

        body = "\n".join(selected)
        if end_idx < total_lines or hit_byte_cap:
            body += (
                f"\n\n[Showing lines {offset}-{end_idx} of {total_lines} from {target}. "
                f"Use offset={end_idx + 1} to read more.]"
            )
        return ToolResultBlock(
            tool_call_id=tool_call_id,
            name=self.name,
            content=body,
            details={"path": str(target), "total_lines": total_lines},
        )


class WriteTool(HarnessTool):
    """Create or overwrite a file cleanly."""

    @property
    def name(self) -> str:
        return "write"

    @property
    def summary(self) -> str:
        return "Create or overwrite files (simulation inputs, scripts, reports)"

    @property
    def description(self) -> str:
        return "Write content to a file, creating parent directories if needed."

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Target file path."},
                "content": {"type": "string", "description": "Full file content."},
            },
            "required": ["path", "content"],
        }

    async def execute(
        self,
        arguments: dict[str, Any],
        ctx: ToolContext,
        *,
        tool_call_id: str = "",
    ) -> ToolResultBlock:
        raw_path = str(arguments.get("path") or "").strip()
        if not raw_path:
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content="Error: `path` is required.",
                is_error=True,
            )
        content = str(
            arguments.get("content") if arguments.get("content") is not None else ""
        )
        target = _resolve_user_path(raw_path, ctx.cwd)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        lines = content.count("\n") + (
            1 if content and not content.endswith("\n") else 0
        )
        return ToolResultBlock(
            tool_call_id=tool_call_id,
            name=self.name,
            content=f"Wrote {len(content.encode('utf-8'))} bytes ({lines} lines) to {target}.",
            details={"path": str(target), "lines": lines},
        )


class EditTool(HarnessTool):
    """Exact non-overlapping text replacement tool (Pi style)."""

    @property
    def name(self) -> str:
        return "edit"

    @property
    def summary(self) -> str:
        return "Make exact surgical edits to code, parameters, or input decks"

    @property
    def description(self) -> str:
        return (
            "Edit an existing file via exact text replacement. Every edits[].oldText "
            "must match a unique, non-overlapping region of the file."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to file to edit."},
                "edits": {
                    "type": "array",
                    "description": "One or more exact replacements.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "oldText": {
                                "type": "string",
                                "description": "Exact existing text (must be unique).",
                            },
                            "newText": {
                                "type": "string",
                                "description": "Replacement text.",
                            },
                        },
                        "required": ["oldText", "newText"],
                    },
                },
            },
            "required": ["path", "edits"],
        }

    async def execute(
        self,
        arguments: dict[str, Any],
        ctx: ToolContext,
        *,
        tool_call_id: str = "",
    ) -> ToolResultBlock:
        raw_path = str(arguments.get("path") or "").strip()
        edits = arguments.get("edits")
        if not raw_path or not isinstance(edits, list) or not edits:
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content="Error: Both `path` and non-empty `edits` array are required.",
                is_error=True,
            )
        target = _resolve_user_path(raw_path, ctx.cwd)
        if not target.is_file():
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content=f"Error: File does not exist: {target}",
                is_error=True,
            )

        original = target.read_text(encoding="utf-8")
        spans: list[tuple[int, int, str]] = []
        for idx, item in enumerate(edits):
            if not isinstance(item, dict):
                return ToolResultBlock(
                    tool_call_id=tool_call_id,
                    name=self.name,
                    content=f"Error: edits[{idx}] must be an object.",
                    is_error=True,
                )
            old_text = str(item.get("oldText") or "")
            new_text = str(
                item.get("newText") if item.get("newText") is not None else ""
            )
            if not old_text:
                return ToolResultBlock(
                    tool_call_id=tool_call_id,
                    name=self.name,
                    content=f"Error: edits[{idx}].oldText cannot be empty.",
                    is_error=True,
                )
            count = original.count(old_text)
            if count == 0:
                return ToolResultBlock(
                    tool_call_id=tool_call_id,
                    name=self.name,
                    content=(
                        f"Error: edits[{idx}].oldText not found in {target}. "
                        "Use `read` to inspect exact current lines."
                    ),
                    is_error=True,
                )
            if count > 1:
                return ToolResultBlock(
                    tool_call_id=tool_call_id,
                    name=self.name,
                    content=(
                        f"Error: edits[{idx}].oldText matched {count} locations in {target}; "
                        "include more surrounding context lines to make it unique."
                    ),
                    is_error=True,
                )
            start = original.index(old_text)
            spans.append((start, start + len(old_text), new_text))

        spans.sort(key=lambda s: s[0])
        for i in range(1, len(spans)):
            if spans[i][0] < spans[i - 1][1]:
                return ToolResultBlock(
                    tool_call_id=tool_call_id,
                    name=self.name,
                    content="Error: Overlapping edits detected; merge nearby changes into one edit.",
                    is_error=True,
                )

        updated = original
        for start, end, replacement in reversed(spans):
            updated = updated[:start] + replacement + updated[end:]
        target.write_text(updated, encoding="utf-8")
        return ToolResultBlock(
            tool_call_id=tool_call_id,
            name=self.name,
            content=f"Applied {len(spans)} edit(s) to {target}.",
            details={"path": str(target), "edits_applied": len(spans)},
        )


def _check_hpc_login_node_guardrail(command: str, *, hpc_active: bool) -> str | None:
    """Prevent accidental heavy multi-core MPI runs on a SLURM login node."""
    if os.getenv("FERMILINK_ALLOW_LOGIN_MPI", "").strip() in {"1", "true", "yes"}:
        return None
    if os.getenv("SLURM_JOB_ID"):
        # Already inside an allocated compute node job.
        return None
    if not (hpc_active or shutil.which("sbatch") is not None):
        return None
    if "sbatch" in command or "salloc" in command or "srun" in command:
        return None
    match = _HEAVY_LOGIN_MPI_RE.search(command)
    if match:
        ranks = int(match.group(1))
        if ranks >= 8:
            return (
                f"HPC Login-Node Guardrail: Blocked direct `{match.group(0).strip()}` "
                f"({ranks} MPI ranks) on a SLURM login node. Write an `sbatch` script, "
                "submit via `sbatch`, and wait with `job_wait(slurm_jobs=[...])` "
                "(or set FERMILINK_ALLOW_LOGIN_MPI=1 if this machine is a dedicated workstation)."
            )
    return None


def _truncate_shell_output(text: str) -> str:
    encoded = text.encode("utf-8", errors="replace")
    lines = text.splitlines()
    if len(lines) <= MAX_READ_LINES and len(encoded) <= MAX_OUTPUT_BYTES:
        return text

    fd, tmp_path = tempfile.mkstemp(prefix="fermilink-bash-", suffix=".log")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)

    tail_lines = lines[-MAX_READ_LINES:]
    tail_text = "\n".join(tail_lines)
    if len(tail_text.encode("utf-8", errors="replace")) > MAX_OUTPUT_BYTES:
        tail_text = tail_text.encode("utf-8", errors="replace")[
            -MAX_OUTPUT_BYTES:
        ].decode("utf-8", errors="ignore")
    return (
        f"[Output truncated ({len(lines)} lines, {len(encoded)} bytes). "
        f"Full log saved to {tmp_path} — inspect with `read`.]\n\n"
        f"{tail_text}"
    )


class BashTool(HarnessTool):
    """Execute shell commands with truncation, process-group cleanup, and HPC login guardrails."""

    @property
    def name(self) -> str:
        return "bash"

    @property
    def summary(self) -> str:
        return "Execute shell commands (compile, detached job launch, sbatch, post-processing)"

    @property
    def description(self) -> str:
        return (
            "Execute a bash command in the workspace. Output is truncated to the last "
            "2000 lines or 50KB. For jobs running >30s, launch detached so the exit status is "
            f"recorded (`{EXIT_FILE_LAUNCH_RECIPE}`) or via `sbatch`, then call `job_wait` "
            "(pass `exit_files=['run.exit']` for a detached PID)."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command to run."},
                "timeout": {
                    "type": "number",
                    "description": "Timeout in seconds (default 120).",
                },
            },
            "required": ["command"],
        }

    async def execute(
        self,
        arguments: dict[str, Any],
        ctx: ToolContext,
        *,
        tool_call_id: str = "",
    ) -> ToolResultBlock:
        command = str(arguments.get("command") or "").strip()
        if not command:
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content="Error: `command` is required.",
                is_error=True,
            )

        guard_msg = _check_hpc_login_node_guardrail(command, hpc_active=ctx.hpc_active)
        if guard_msg is not None:
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content=guard_msg,
                is_error=True,
            )

        timeout_sec = max(1.0, float(arguments.get("timeout") or 120.0))
        ctx.emit_status(f"$ {command[:72]}")

        if os.name == "nt":
            proc = await asyncio.create_subprocess_shell(
                command,
                cwd=str(ctx.cwd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        else:
            bash_bin = shutil.which("bash") or "/bin/sh"
            proc = await asyncio.create_subprocess_exec(
                bash_bin,
                "-lc",
                command,
                cwd=str(ctx.cwd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )

        def _kill_proc_group() -> None:
            if proc.returncode is not None:
                return
            if os.name != "nt":
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    return
                except OSError:
                    pass
            try:
                proc.kill()
            except OSError:
                pass

        communicate_task = asyncio.create_task(proc.communicate())
        timed_out = False
        aborted = False
        started = asyncio.get_running_loop().time()

        while not communicate_task.done():
            if ctx.abort_event is not None and ctx.abort_event.is_set():
                aborted = True
                _kill_proc_group()
                break
            elapsed = asyncio.get_running_loop().time() - started
            if elapsed >= timeout_sec:
                timed_out = True
                _kill_proc_group()
                break
            try:
                await asyncio.wait_for(
                    asyncio.shield(communicate_task),
                    timeout=min(0.25, max(0.05, timeout_sec - elapsed)),
                )
            except asyncio.TimeoutError:
                continue

        try:
            stdout_bytes, _ = await asyncio.wait_for(communicate_task, timeout=3.0)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except OSError:
                pass
            stdout_bytes, _ = await communicate_task

        raw_out = (stdout_bytes or b"").decode("utf-8", errors="replace").strip()
        body = _truncate_shell_output(raw_out) if raw_out else "(no output)"

        if aborted:
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content=f"[Command interrupted by user]\n{body}",
                is_error=True,
            )
        if timed_out:
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content=(
                    f"[Command timed out after {timeout_sec:.1f}s. "
                    "For long simulations, launch detached or via sbatch and call `job_wait`.]\n"
                    f"{body}"
                ),
                is_error=True,
            )

        rc = int(proc.returncode or 0)
        if rc != 0:
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content=f"{body}\n\n[Command exited with code {rc}]",
                is_error=True,
                details={"exit_code": rc},
            )
        return ToolResultBlock(
            tool_call_id=tool_call_id,
            name=self.name,
            content=body,
            details={"exit_code": 0},
        )
