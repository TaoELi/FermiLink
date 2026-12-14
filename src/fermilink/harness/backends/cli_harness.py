"""Tier-2 Local Preset CLI Harness Backend (`codex`, `claude`, `agy`, `pi`, `opencode`, `goose`, `aider`)."""

from __future__ import annotations

import asyncio
import errno
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
import uuid

from fermilink.agents import get_default_agent_registry
from fermilink.harness.backends.base import (
    AgentBackend,
    BackendError,
    EventCallback,
    ToolSchema,
    emit_event,
)
from fermilink.harness.config import (
    probe_codex_local_state,
    resolve_cli_harness_binary,
    resolve_codex_model_and_effort,
    resolve_effective_turn_budget_sec,
)
from fermilink.harness.types import (
    AssistantTurnResult,
    ChatMessage,
    ModelSpec,
    StreamEvent,
    TokenUsage,
)


def _format_transcript_prompt(
    system_prompt: str,
    messages: list[ChatMessage],
    *,
    include_system_prompt: bool = True,
) -> str:
    """Compile compact system instructions + recent conversation history for an initial CLI turn."""
    history_lines: list[str] = []
    recent = messages[-16:]
    for msg in recent[:-1]:
        if msg.role == "user" and msg.text:
            history_lines.append(f"User:\n{msg.text.strip()}")
        elif msg.role == "assistant" and msg.text:
            history_lines.append(f"Assistant:\n{msg.text.strip()}")
        elif msg.role == "tool":
            for tr in msg.tool_results:
                snippet = (tr.content or "")[:1200]
                history_lines.append(f"Tool ({tr.name}):\n{snippet}")

    latest_user = ""
    if recent and recent[-1].role == "user":
        latest_user = recent[-1].text.strip()
    elif messages:
        latest_user = messages[-1].text.strip()

    if not include_system_prompt and not history_lines:
        return latest_user

    parts: list[str] = []
    if include_system_prompt and system_prompt.strip():
        parts.append(system_prompt.strip())
    if history_lines:
        parts.append(
            "<conversation_history>\n"
            + "\n\n".join(history_lines)
            + "\n</conversation_history>"
        )
    parts.append(latest_user if not parts else f"<user_request>\n{latest_user}\n</user_request>")
    return "\n\n".join(parts)


def _format_resumed_delta_prompt(
    messages: list[ChatMessage],
    *,
    synced_msg_count: int,
) -> str:
    """Compile ONLY newly appended messages since the last synced turn for native `--resume`."""
    start = max(0, min(synced_msg_count, max(0, len(messages) - 1)))
    delta_msgs = messages[start:]
    if len(delta_msgs) == 1 and delta_msgs[0].role == "user":
        return delta_msgs[0].text.strip()

    chunks: list[str] = []
    for msg in delta_msgs[:-1]:
        if msg.role == "user" and msg.text.strip():
            chunks.append(f"[Context update]\n{msg.text.strip()}")
        elif msg.role == "assistant" and msg.text.strip():
            chunks.append(f"[Prior assistant note]\n{msg.text.strip()}")
    last = delta_msgs[-1].text.strip() if delta_msgs else ""
    if chunks:
        return "\n\n".join([*chunks, last])
    return last


def _extract_native_session_id(prov: str, event: dict[str, Any]) -> str | None:
    """Extract provider-native conversation/thread/session ID from a JSONL stream event."""
    if prov == "agy":
        cid = event.get("conversation_id")
        if isinstance(cid, str) and cid.strip():
            return cid.strip()
        for sub_key in ("step_update", "result", "init"):
            sub = event.get(sub_key)
            if isinstance(sub, dict):
                scid = sub.get("conversation_id")
                if isinstance(scid, str) and scid.strip():
                    return scid.strip()
    elif prov == "codex":
        if event.get("type") == "thread.started":
            tid = event.get("thread_id")
            if isinstance(tid, str) and tid.strip():
                return tid.strip()
    elif prov == "claude":
        sid = event.get("session_id")
        if isinstance(sid, str) and sid.strip():
            return sid.strip()
    elif prov == "pi":
        if event.get("type") == "session":
            pid = event.get("id")
            if isinstance(pid, str) and pid.strip():
                return pid.strip()
    elif prov == "opencode":
        oid = event.get("sessionID") or event.get("session_id")
        if isinstance(oid, str) and oid.strip():
            return oid.strip()
    return None


@lru_cache(maxsize=16)
def _probe_codex_cli_version(codex_bin: str) -> tuple[int, int, int] | None:
    """Probe `codex --version` (`0.171.0`+ reports cumulative thread usage on `exec resume`)."""
    try:
        res = subprocess.run(
            [codex_bin, "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=1.5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", f"{res.stdout or ''} {res.stderr or ''}")
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def _normalize_resumed_cli_usage(
    *,
    prov: str,
    usage: TokenUsage,
    prev_raw: dict[str, Any] | None,
    codex_bin: str | None = None,
    agy_used_result_fallback: bool = False,
    final_text_len: int = 0,
) -> dict[str, Any]:
    """Normalize cumulative CLI `--resume` counters (`codex 0.171+`, `claude` cost, `agy` result fallback) to per-turn deltas.

    Returns the raw cumulative snapshot prior to delta subtraction so subsequent resumed turns compare against it.
    """
    raw_snapshot: dict[str, Any] = {
        "input_tokens": int(usage.input_tokens),
        "cache_read_tokens": int(usage.cache_read_tokens),
        "cache_write_tokens": int(usage.cache_write_tokens),
        "output_tokens": int(usage.output_tokens),
        "reasoning_tokens": int(usage.reasoning_tokens),
        "cost_usd": float(usage.cost_usd),
    }
    if not isinstance(prev_raw, dict):
        return raw_snapshot

    prev_in = int(prev_raw.get("input_tokens") or 0)
    prev_cr = int(prev_raw.get("cache_read_tokens") or 0)
    prev_cw = int(prev_raw.get("cache_write_tokens") or 0)
    prev_out = int(prev_raw.get("output_tokens") or 0)
    prev_reason = int(prev_raw.get("reasoning_tokens") or 0)
    prev_cost = float(prev_raw.get("cost_usd") or 0.0)

    if prov == "claude":
        # Claude `stream-json` token fields are per-turn, while `total_cost_usd` is cumulative session cost
        if prev_cost > 0.0 and usage.cost_usd >= prev_cost:
            usage.cost_usd = round(max(0.0, usage.cost_usd - prev_cost), 6)
        return raw_snapshot

    if prov == "codex":
        ver = _probe_codex_cli_version(codex_bin) if codex_bin else None
        monotonic_non_decreasing = (
            usage.input_tokens >= prev_in
            and usage.cache_read_tokens >= prev_cr
            and usage.cache_write_tokens >= prev_cw
            and usage.output_tokens >= prev_out
            and usage.reasoning_tokens >= prev_reason
            and (usage.cache_read_tokens > prev_cr or usage.output_tokens > prev_out)
        )
        if ver is not None:
            is_cum = (ver >= (0, 165, 0)) and monotonic_non_decreasing
        else:
            # Heuristic fallback for mock binaries without `--version`: output_tokens stayed >= prev_out
            # even though current turn output is smaller than prior cumulative output
            is_cum = (
                monotonic_non_decreasing
                and prev_out > 0
                and (usage.output_tokens - prev_out) <= max(64, final_text_len // 2)
                and prev_out > max(64, final_text_len // 2)
            )
        if is_cum:
            usage.input_tokens = max(0, usage.input_tokens - prev_in)
            usage.cache_read_tokens = max(0, usage.cache_read_tokens - prev_cr)
            usage.cache_write_tokens = max(0, usage.cache_write_tokens - prev_cw)
            usage.output_tokens = max(0, usage.output_tokens - prev_out)
            usage.reasoning_tokens = max(0, usage.reasoning_tokens - prev_reason)
        return raw_snapshot

    if prov == "agy" and agy_used_result_fallback:
        if (
            usage.input_tokens >= prev_in
            and usage.cache_read_tokens >= prev_cr
            and usage.output_tokens >= prev_out
        ):
            usage.input_tokens = max(0, usage.input_tokens - prev_in)
            usage.cache_read_tokens = max(0, usage.cache_read_tokens - prev_cr)
            usage.cache_write_tokens = max(0, usage.cache_write_tokens - prev_cw)
            usage.output_tokens = max(0, usage.output_tokens - prev_out)
            usage.reasoning_tokens = max(0, usage.reasoning_tokens - prev_reason)
        return raw_snapshot

    return raw_snapshot


def _extract_usage_from_cli_event(
    event: dict[str, Any],
    accum: TokenUsage,
    *,
    prov: str = "",
) -> bool:
    """Extract token/cost fields emitted by `codex`, `claude`, `agy`, `pi`, or `opencode` JSON streams."""
    found = False
    if isinstance(event.get("total_cost_usd"), (int, float)):
        accum.cost_usd = max(accum.cost_usd, float(event["total_cost_usd"]))
        found = True

    # Antigravity (`agy`): `step_update` (state=DONE) reports per-step delta tokens, while
    # `result.usage` reports lifetime conversation totals across `--resume` turns!
    if prov == "agy":
        su = event.get("step_update")
        if isinstance(su, dict) and isinstance(su.get("usage"), dict):
            u = su["usage"]
            accum.input_tokens += int(u.get("input_tokens") or 0)
            accum.cache_read_tokens += int(u.get("cache_read_tokens") or 0)
            accum.cache_write_tokens += int(u.get("cache_creation_input_tokens") or 0)
            accum.output_tokens += int(u.get("output_tokens") or 0)
            accum.reasoning_tokens += int(u.get("thinking_tokens") or 0)
            return True
        res_obj = event.get("result")
        if (
            isinstance(res_obj, dict)
            and isinstance(res_obj.get("usage"), dict)
            and accum.input_tokens == 0
            and accum.output_tokens == 0
        ):
            u = res_obj["usage"]
            accum.input_tokens = int(u.get("input_tokens") or 0)
            accum.cache_read_tokens = int(u.get("cache_read_tokens") or 0)
            accum.cache_write_tokens = int(u.get("cache_creation_input_tokens") or 0)
            accum.output_tokens = int(u.get("output_tokens") or 0)
            accum.reasoning_tokens = int(u.get("thinking_tokens") or 0)
            return True
        return False

    # Pi (`--mode json`): `message_update` / `turn_end` usage uses camelCase keys
    if prov == "pi":
        u_pi: dict[str, Any] | None = None
        if event.get("type") == "turn_end" and isinstance(event.get("message"), dict):
            raw_u = event["message"].get("usage")
            if isinstance(raw_u, dict):
                u_pi = raw_u
        if u_pi is not None:
            accum.input_tokens += int(u_pi.get("input") or 0)
            accum.output_tokens += int(u_pi.get("output") or 0)
            accum.cache_read_tokens += int(u_pi.get("cacheRead") or 0)
            accum.cache_write_tokens += int(u_pi.get("cacheWrite") or 0)
            cost_obj = u_pi.get("cost")
            if isinstance(cost_obj, dict) and isinstance(
                cost_obj.get("total"), (int, float)
            ):
                accum.cost_usd += float(cost_obj["total"])
            return True
        return False

    usage_candidates: list[dict[str, Any]] = []
    if isinstance(event.get("usage"), dict):
        usage_candidates.append(event["usage"])
    msg = event.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
        usage_candidates.append(msg["usage"])
    stats = event.get("stats")
    if isinstance(stats, dict) and isinstance(stats.get("tokens"), dict):
        usage_candidates.append(stats["tokens"])

    for u in usage_candidates:
        found = True
        in_tok = int(u.get("input_tokens") or u.get("prompt") or 0)
        cached_in = int(
            u.get("cached_input_tokens")
            or u.get("cache_read_input_tokens")
            or u.get("cache_read_tokens")
            or 0
        )
        cache_w = int(u.get("cache_creation_input_tokens") or 0)
        out_tok = int(u.get("output_tokens") or u.get("candidates") or 0)
        think_tok = int(u.get("thinking_tokens") or u.get("reasoning_tokens") or 0)
        if "cached_input_tokens" in u and in_tok >= cached_in:
            in_tok = in_tok - cached_in
        accum.input_tokens = max(accum.input_tokens, in_tok)
        accum.cache_read_tokens = max(accum.cache_read_tokens, cached_in)
        accum.cache_write_tokens = max(accum.cache_write_tokens, cache_w)
        accum.output_tokens = max(accum.output_tokens, out_tok)
        accum.reasoning_tokens = max(accum.reasoning_tokens, think_tok)

    return found


def _extract_cli_thinking_chunk(event: dict[str, Any]) -> tuple[str, bool]:
    """Extract thinking/reasoning text separately from assistant reply text."""
    # 1. Antigravity (`agy`) thinking steps
    if event.get("event") == "step_update" and isinstance(
        event.get("step_update"), dict
    ):
        su = event["step_update"]
        if isinstance(su.get("thinking_delta"), str) and su["thinking_delta"]:
            return su["thinking_delta"], True
        if str(su.get("step_type") or "").lower() in {
            "thinking",
            "thought",
            "reasoning",
        }:
            td = su.get("text_delta") or su.get("thinking") or ""
            if isinstance(td, str) and td:
                return td, True

    # 2. Pi (`--mode json`) thinking_delta
    if event.get("type") == "message_update" and isinstance(
        event.get("assistantMessageEvent"), dict
    ):
        ame = event["assistantMessageEvent"]
        if ame.get("type") == "thinking_delta":
            d = str(ame.get("delta") or "")
            if d:
                return d, True

    # 3. Claude stream-json thinking blocks / deltas
    etype = str(event.get("type") or "").strip().lower()
    if etype == "content_block_delta":
        delta = event.get("delta")
        if isinstance(delta, dict) and delta.get("type") == "thinking_delta":
            t = str(delta.get("thinking") or "")
            if t:
                return t, True
    if etype == "assistant" and isinstance(event.get("message"), dict):
        content = event["message"].get("content")
        if isinstance(content, list):
            t_parts = [
                str(b.get("thinking") or "").strip()
                for b in content
                if isinstance(b, dict) and b.get("type") == "thinking"
            ]
            joined = "\n".join(p for p in t_parts if p)
            if joined:
                return joined, False

    # 4. Codex `--json` reasoning items
    item = event.get("item")
    if isinstance(item, dict):
        itype = str(item.get("type") or "").strip().lower()
        if itype in {
            "reasoning",
            "reasoning_delta",
            "agent_reasoning",
            "agent_reasoning_delta",
            "thinking",
            "thought",
        }:
            delta_txt = event.get("delta")
            if isinstance(delta_txt, str) and delta_txt:
                return delta_txt, True
            if etype.endswith(".completed") or not etype.endswith(".started"):
                txt = str(item.get("text") or "").strip()
                if not txt and isinstance(item.get("summary"), list):
                    txt = "\n".join(
                        str(s.get("text") or "").strip()
                        for s in item["summary"]
                        if isinstance(s, dict) and s.get("text")
                    )
                if txt:
                    return txt, False

    return "", False


_CLI_STREAM_LINE_LIMIT = 16 * 1024 * 1024


async def _safe_readline(
    stream: asyncio.StreamReader, *, timeout: float | None = 0.5
) -> bytes:
    """Read a newline-delimited JSONL frame without crashing on >64KB tool payloads."""
    try:
        if timeout is None:
            return await stream.readline()
        return await asyncio.wait_for(stream.readline(), timeout=timeout)
    except (asyncio.LimitOverrunError, ValueError):
        chunks: list[bytes] = []
        captured = 0
        while True:
            piece = await stream.read(65536)
            if not piece:
                break
            nl_idx = piece.find(b"\n")
            if nl_idx >= 0:
                if captured < _CLI_STREAM_LINE_LIMIT:
                    chunks.append(piece[: nl_idx + 1])
                break
            if captured < _CLI_STREAM_LINE_LIMIT:
                chunks.append(piece)
                captured += len(piece)
        return b"".join(chunks) or b"\n"


def _format_agy_step_telemetry(su: dict[str, Any]) -> str:
    """Format concise `[agy:<tool_name>] <target>` line from Antigravity `step_update`."""
    t_info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
    tname = str(
        su.get("tool_name") or t_info.get("name") or su.get("step_type") or "tool"
    ).strip()
    params = (
        t_info.get("parameters")
        if isinstance(t_info.get("parameters"), dict)
        else (su.get("parameters") if isinstance(su.get("parameters"), dict) else {})
    )
    preview = ""
    for cmd_key in ("CommandLine", "command", "cmd"):
        val = params.get(cmd_key)
        if isinstance(val, str) and val.strip():
            preview = f"$ {' '.join(val.strip().split())[:84]}"
            break
    if not preview:
        for path_key in (
            "Path",
            "TargetFile",
            "AbsolutePath",
            "SearchPath",
            "DirectoryPath",
            "path",
            "file_path",
        ):
            val = params.get(path_key)
            if isinstance(val, str) and val.strip():
                preview = val.strip()[:84]
                break
    if not preview:
        for q_key in ("Query", "query", "Url", "url"):
            val = params.get(q_key)
            if isinstance(val, str) and val.strip():
                preview = " ".join(val.strip().split())[:84]
                break
    return f"[agy:{tname}] {preview}" if preview else f"[agy:{tname}] running..."


def _build_agy_command(
    *,
    agy_bin: str,
    cwd: Path,
    prompt: str,
    model: str | None,
    effort: str | None,
    readonly: bool = False,
    resume_id: str | None = None,
    extra_dirs: list[Path] | None = None,
) -> list[str]:
    """Construct exact command vector for Google Antigravity (`agy`) CLI."""
    cmd = [
        agy_bin,
        "--add-dir",
        str(cwd),
    ]
    for extra_d in extra_dirs or []:
        if extra_d != cwd:
            cmd.extend(["--add-dir", str(extra_d)])
    cmd.extend(
        [
            "--output-format",
            "stream-json",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
        ]
    )
    if resume_id:
        cmd.extend(["--resume", resume_id])
    if readonly:
        cmd.append("--sandbox")
    if model:
        cmd.extend(["--model", model])
    if effort:
        mapped = "none" if effort == "off" else effort
        if mapped in {"none", "low", "medium", "high", "xhigh", "max"}:
            cmd.extend(["--effort", mapped])
    cmd.extend(["--print", prompt])
    return cmd


def _build_pi_command(
    *,
    pi_bin: str,
    system_prompt: str,
    prompt: str,
    model: str | None,
    effort: str | None,
    readonly: bool = False,
    pi_session_file: Path | None = None,
) -> list[str]:
    """Construct minimal, cache-preserving command vector for open-source `pi` CLI."""
    cmd = [
        pi_bin,
        "--mode",
        "json",
        "-p",
        "--no-extensions",
        "--no-skills",
        "--no-prompt-templates",
        "--no-themes",
        "--no-mcp",
        "--no-context-files",
        "--system-prompt",
        system_prompt,
    ]
    if readonly:
        cmd.extend(["--no-session", "--tools", "read,grep,find,ls"])
    elif pi_session_file is not None:
        cmd.extend(["--session", str(pi_session_file)])
    if model:
        cmd.extend(["--model", model])
    if effort and effort in {"off", "low", "medium", "high", "xhigh", "max"}:
        cmd.extend(["--thinking", effort])
    cmd.extend(["--", prompt])
    return cmd


def _build_codex_resume_command(
    *,
    codex_bin: str,
    resume_id: str,
    prompt: str,
    model: str | None,
    effort: str | None,
    reset_agent_profile: bool = False,
    model_instructions_file: Path | None = None,
    disable_mcp_servers: bool = True,
) -> list[str]:
    """Construct `codex exec resume <thread_id>` vector preserving prompt cache across turns."""
    cmd = [
        codex_bin,
        "exec",
        "resume",
        "--dangerously-bypass-approvals-and-sandbox",
        "--skip-git-repo-check",
        "--json",
    ]
    if model:
        cmd.extend(["-m", model])
    if effort in {"low", "medium", "high", "xhigh", "max", "ultra", "persistent"}:
        cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
    if reset_agent_profile:
        cmd.extend(["-c", 'agent_profile="default"'])
    if model_instructions_file is not None:
        cmd.extend(
            ["-c", f"model_instructions_file={json.dumps(str(model_instructions_file))}"]
        )
    if disable_mcp_servers:
        cmd.extend(["-c", "mcp_servers={}"])
    cmd.extend([resume_id, prompt])
    return cmd


def _write_cli_helper_shims(shim_dir: Path) -> None:
    """Create `fermilink-job-wait` and `fermilink-peer` shims on PATH for external CLI harnesses."""
    py_exe = shlex.quote(sys.executable)
    src_root = shlex.quote(str(Path(__file__).resolve().parents[3]))
    shims = {
        "fermilink-job-wait": "fermilink.harness.tools.job_wait",
        "fermilink-peer": "fermilink.harness.tools.peer_agents",
    }
    for bin_name, mod_name in shims.items():
        script = shim_dir / bin_name
        content = (
            "#!/usr/bin/env sh\n"
            f'PYTHONPATH={src_root}:"$PYTHONPATH" exec {py_exe} '
            f'-m {mod_name} "$@"\n'
        )
        script.write_text(content, encoding="utf-8")
        try:
            os.chmod(script, 0o755)
        except OSError:
            pass


_write_job_wait_shim = _write_cli_helper_shims


class CliHarnessBackend(AgentBackend):
    """Wraps installed 3rd-party CLI agent harnesses (`codex`, `claude`, `agy`, `pi`, `opencode`, `goose`, `aider`)."""

    def __init__(
        self,
        spec: ModelSpec,
        *,
        cwd: Path,
        readonly: bool = False,
        session_path: Path | None = None,
        session: Any = None,
        auth_path: Path | None = None,
        runtime_config: Any = None,
    ) -> None:
        super().__init__(spec)
        self.cwd = cwd.resolve()
        self.readonly = readonly
        self.session_path = session_path
        self.session = session
        self.auth_path = auth_path
        self.runtime_config = runtime_config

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
        return await self._stream_turn_impl(
            system_prompt=system_prompt,
            messages=messages,
            tools=tools,
            reasoning_effort=reasoning_effort,
            on_event=on_event,
            abort_event=abort_event,
            allow_resume=not self.readonly,
        )

    async def _stream_turn_impl(
        self,
        *,
        system_prompt: str,
        messages: list[ChatMessage],
        tools: list[ToolSchema],
        reasoning_effort: str,
        on_event: EventCallback | None,
        abort_event: asyncio.Event | None,
        allow_resume: bool,
        max_wall_sec: float | None = None,
        allow_wrapup_retry: bool = True,
    ) -> AssistantTurnResult:
        del tools
        prov = (
            "agy"
            if self.spec.provider in {"gemini", "antigravity"}
            else self.spec.provider
        )
        resolved_exe = resolve_cli_harness_binary(prov)
        if resolved_exe is None:
            raise BackendError(
                f"Local CLI harness '{prov}' not found on PATH. "
                f"Install `{prov}` or switch models via `/model`."
            )

        model_override = (
            self.spec.model_id
            if self.spec.model_id and self.spec.model_id != "default"
            else None
        )
        effort = (
            reasoning_effort
            if reasoning_effort in {"off", "low", "medium", "high", "xhigh", "max"}
            else None
        )

        # Check native CLI session state for cross-turn KV-cache continuity
        resume_state: dict[str, Any] | None = None
        if (
            allow_resume
            and self.session is not None
            and hasattr(self.session, "get_cli_session_state")
        ):
            resume_state = self.session.get_cli_session_state(self.spec.spec_id)

        resume_id: str | None = (
            str(resume_state.get("native_id") or "").strip() or None
            if resume_state
            else None
        )
        synced_count = int(resume_state.get("synced_msg_count") or 0) if resume_state else 0

        codex_custom_instructions = os.getenv(
            "FERMILINK_CODEX_CUSTOM_INSTRUCTIONS", ""
        ).strip().lower() in {"1", "true", "yes"}
        uses_flag_sys_prompt = prov in {"claude", "pi"} or (
            prov == "codex" and codex_custom_instructions
        )
        if resume_id:
            compiled_prompt = _format_resumed_delta_prompt(
                messages, synced_msg_count=synced_count
            )
        else:
            compiled_prompt = _format_transcript_prompt(
                system_prompt,
                messages,
                include_system_prompt=not uses_flag_sys_prompt,
            )

        cfg_budget = (
            int(getattr(self.runtime_config, "turn_budget_sec", 0) or 0)
            if self.runtime_config is not None
            else 0
        )
        effective_budget = (
            0 if self.readonly else resolve_effective_turn_budget_sec(cfg_budget)
        )
        phase_wall_limit: float | None = max_wall_sec
        wrapup_wall_limit: float | None = None
        if phase_wall_limit is None and effective_budget > 0:
            if allow_wrapup_retry and effective_budget >= 2:
                phase_wall_limit = float(effective_budget) * 0.75
                wrapup_wall_limit = max(1.0, float(effective_budget) * 0.25)
            else:
                phase_wall_limit = float(effective_budget)

        shim_tmpdir = tempfile.TemporaryDirectory(prefix="fermilink-shim-")
        shim_path = Path(shim_tmpdir.name)
        env = dict(os.environ)
        cleanup_paths: list[Path] = []
        adapter = None
        preassigned_session_id: str | None = None

        if prov == "agy":
            agy_extra_dirs = (
                [self.session_path.parent]
                if (not self.readonly and self.session_path is not None)
                else []
            )
            cmd = _build_agy_command(
                agy_bin=resolved_exe,
                cwd=self.cwd,
                prompt=compiled_prompt,
                model=model_override,
                effort=effort,
                readonly=self.readonly,
                resume_id=resume_id,
                extra_dirs=agy_extra_dirs,
            )
        elif prov == "pi":
            pi_sess_file: Path | None = None
            if not self.readonly and self.session_path is not None:
                pi_sess_file = self.session_path.with_suffix(".pi.jsonl")
                preassigned_session_id = str(pi_sess_file)
            cmd = _build_pi_command(
                pi_bin=resolved_exe,
                system_prompt=system_prompt,
                prompt=compiled_prompt,
                model=model_override,
                effort=effort,
                readonly=self.readonly,
                pi_session_file=pi_sess_file,
            )
        elif prov == "goose":
            cmd = [resolved_exe, "run", "--no-session", "--text", compiled_prompt]
        elif prov == "aider":
            cmd = [
                resolved_exe,
                "--yes-always",
                "--no-auto-commits",
                "--no-git",
                "--message",
                compiled_prompt,
            ]
            if model_override:
                cmd[1:1] = ["--model", model_override]
        else:
            registry = get_default_agent_registry()
            try:
                adapter = registry.get(prov)
            except KeyError as exc:
                shim_tmpdir.cleanup()
                raise BackendError(f"Unknown CLI harness provider '{prov}'.") from exc

            raw_bin = adapter.resolve_binary(
                provider_bin_override=os.getenv(adapter.bin_env_key)
            )
            bin_parts = shlex.split(raw_bin)
            exe = bin_parts[0] if bin_parts else raw_bin
            resolved_bin = shutil.which(exe) or resolved_exe
            legacy_effort = (
                effort if effort in {"low", "medium", "high", "xhigh", "max"} else None
            )
            reset_codex_profile = False
            codex_sys_file: Path | None = None
            if prov == "codex":
                codex_state = probe_codex_local_state()
                reset_codex_profile = codex_state.has_custom_agent_profile
                model_override, legacy_effort, _ = resolve_codex_model_and_effort(
                    model_override, effort
                )
                if codex_custom_instructions:
                    if not self.readonly and self.session_path is not None:
                        codex_sys_file = self.session_path.with_suffix(".codex_sys.md")
                    else:
                        codex_sys_file = shim_path / "codex_sys.md"
                    try:
                        codex_sys_file.parent.mkdir(parents=True, exist_ok=True)
                        codex_sys_file.write_text(system_prompt, encoding="utf-8")
                    except OSError:
                        codex_sys_file = None

            if prov == "codex" and resume_id and not self.readonly:
                cmd = _build_codex_resume_command(
                    codex_bin=resolved_bin,
                    resume_id=resume_id,
                    prompt=compiled_prompt,
                    model=model_override,
                    effort=legacy_effort,
                    reset_agent_profile=reset_codex_profile,
                    model_instructions_file=codex_sys_file,
                    disable_mcp_servers=True,
                )
            else:
                cmd = adapter.build_exec_command(
                    provider_bin=resolved_bin,
                    repo_dir=self.cwd,
                    prompt=compiled_prompt,
                    sandbox_policy="enforce" if self.readonly else "bypass",
                    sandbox_mode="read-only" if self.readonly else "workspace-write",
                    model=model_override,
                    reasoning_effort=legacy_effort,
                    json_output=adapter.uses_json_stream(),
                )
                if prov == "codex" and len(cmd) >= 2:
                    extra_codex: list[str] = []
                    if self.readonly and "--skip-git-repo-check" not in cmd:
                        extra_codex.append("--skip-git-repo-check")
                    if reset_codex_profile:
                        extra_codex.extend(["-c", 'agent_profile="default"'])
                    if codex_sys_file is not None:
                        extra_codex.extend(
                            [
                                "-c",
                                f"model_instructions_file={json.dumps(str(codex_sys_file))}",
                            ]
                        )
                    extra_codex.extend(["-c", "mcp_servers={}"])
                    if extra_codex:
                        cmd = [*cmd[:-1], *extra_codex, cmd[-1]]
                elif prov == "claude" and len(cmd) >= 2:
                    # Slim Claude Code's default coding prompt & unused tool/MCP schemas for scientific runs
                    claude_tools = (
                        "Read,Glob,Grep"
                        if self.readonly
                        else "Bash,Read,Write,Edit,Glob,Grep,WebSearch,WebFetch"
                    )
                    extra_claude = [
                        "--disable-slash-commands",
                        "--strict-mcp-config",
                        "--tools",
                        claude_tools,
                        "--system-prompt",
                        system_prompt,
                    ]
                    if not self.readonly:
                        if resume_id:
                            extra_claude.extend(["--resume", resume_id])
                        else:
                            preassigned_session_id = str(uuid.uuid4())
                            extra_claude.extend(["--session-id", preassigned_session_id])
                    cmd = [*cmd[:-1], *extra_claude, cmd[-1]]
                elif prov == "opencode" and resume_id and not self.readonly and len(cmd) >= 2:
                    cmd = [*cmd[:-1], "--session", resume_id, cmd[-1]]

            if len(bin_parts) > 1:
                cmd = [resolved_bin, *bin_parts[1:], *cmd[1:]]

            env = adapter.sanitize_process_env(env)
            env = adapter.normalize_process_home(env)
            env, cleanup_paths = adapter.prepare_runtime_env(
                env,
                model=model_override,
                reasoning_effort=legacy_effort,
            )

        _write_cli_helper_shims(shim_path)
        env["PATH"] = f"{shim_path}{os.pathsep}{env.get('PATH', '')}"
        if self.session_path is not None:
            env["FERMILINK_SESSION_FILE"] = str(self.session_path)
        if self.auth_path is not None:
            env["FERMILINK_AUTH_FILE"] = str(self.auth_path)
        if self.runtime_config is not None and hasattr(self.runtime_config, "to_dict"):
            cfg_shim = shim_path / "runtime_config.json"
            try:
                cfg_shim.write_text(
                    json.dumps(self.runtime_config.to_dict(), ensure_ascii=False),
                    encoding="utf-8",
                )
                env["FERMILINK_HARNESS_RUNTIME_CONFIG"] = str(cfg_shim)
            except OSError:
                pass

        delta_chunks: list[str] = []
        snapshot_text = ""
        thinking_chunks: list[str] = []
        last_thinking_snapshot = ""
        raw_stdout_lines: list[str] = []
        stderr_lines: list[str] = []
        captured_native_id: str | None = resume_id or preassigned_session_id
        persisted_stream_sid: str | None = None
        saw_agy_step_usage = False
        full_est_chars = sum(len(m.text or "") for m in messages) + len(system_prompt)
        usage = TokenUsage(
            is_harness_or_sub=True,
            context_tokens=max(1, full_est_chars // 4),
        )
        saw_provider_usage = False

        proc: asyncio.subprocess.Process | None = None
        start_mono = time.monotonic()
        budget_checkpoint_triggered = False
        hard_budget_exceeded = False
        try:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=str(self.cwd),
                    env=env,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=_CLI_STREAM_LINE_LIMIT,
                )
            except OSError as exc:
                hint = (
                    " The prompt is passed on the command line, which the operating system"
                    " limits to about 128 KB; attach fewer or smaller files."
                    if exc.errno == errno.E2BIG
                    else ""
                )
                raise BackendError(
                    f"Could not start CLI harness '{prov}': {exc.strerror or exc}.{hint}"
                ) from exc

            async def _read_stderr() -> None:
                assert proc is not None and proc.stderr is not None
                while True:
                    line_b = await _safe_readline(proc.stderr, timeout=None)
                    if not line_b:
                        break
                    stderr_lines.append(line_b.decode("utf-8", errors="replace"))

            stderr_task = asyncio.create_task(_read_stderr())

            assert proc.stdout is not None
            while True:
                if abort_event is not None and abort_event.is_set():
                    proc.terminate()
                    break
                read_timeout = 0.5
                if phase_wall_limit is not None:
                    remaining_wall = phase_wall_limit - (time.monotonic() - start_mono)
                    if remaining_wall <= 0:
                        if wrapup_wall_limit is not None and allow_wrapup_retry:
                            budget_checkpoint_triggered = True
                        else:
                            hard_budget_exceeded = True
                        proc.terminate()
                        break
                    read_timeout = min(0.5, max(0.05, remaining_wall))
                try:
                    line_b = await _safe_readline(proc.stdout, timeout=read_timeout)
                except asyncio.TimeoutError:
                    continue
                if not line_b:
                    break
                line = line_b.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                raw_stdout_lines.append(line)

                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    snapshot_text += ("\n" if snapshot_text else "") + line
                    emit_event(
                        on_event, StreamEvent(kind="text_delta", text=line + "\n")
                    )
                    continue

                if not isinstance(ev, dict):
                    continue

                found_sid = _extract_native_session_id(prov, ev)
                if found_sid and prov != "pi":
                    captured_native_id = found_sid
                if (
                    not self.readonly
                    and captured_native_id
                    and captured_native_id != persisted_stream_sid
                    and self.session is not None
                    and hasattr(self.session, "set_cli_session_state")
                ):
                    # P0.1: Persist native CLI session ID immediately on stream start so timeouts/interrupts
                    # never drop `--resume` prompt-cache continuity on the next turn!
                    persisted_stream_sid = captured_native_id
                    self.session.set_cli_session_state(
                        spec_id=self.spec.spec_id,
                        native_id=captured_native_id,
                        synced_msg_count=len(messages),
                    )

                if prov == "agy" and isinstance(ev.get("step_update"), dict) and isinstance(ev["step_update"].get("usage"), dict):
                    saw_agy_step_usage = True
                if _extract_usage_from_cli_event(ev, usage, prov=prov):
                    saw_provider_usage = True

                # 1. Separate thinking / reasoning events first -> gray italic gutter!
                t_chunk, t_is_delta = _extract_cli_thinking_chunk(ev)
                if t_chunk:
                    if t_is_delta:
                        thinking_chunks.append(t_chunk)
                        emit_event(
                            on_event, StreamEvent(kind="thinking_delta", text=t_chunk)
                        )
                    elif t_chunk != last_thinking_snapshot:
                        last_thinking_snapshot = t_chunk
                        thinking_chunks.append(t_chunk)
                        emit_event(
                            on_event,
                            StreamEvent(kind="thinking_delta", text=t_chunk + "\n"),
                        )

                # 2. Native Antigravity (`agy`) event handling
                if prov == "agy":
                    ev_kind = ev.get("event")
                    if ev_kind == "step_update" and isinstance(
                        ev.get("step_update"), dict
                    ):
                        su = ev["step_update"]
                        stype = str(su.get("step_type") or "")
                        if stype == "agent_response":
                            td = su.get("text_delta")
                            if isinstance(td, str) and td:
                                delta_chunks.append(td)
                                emit_event(
                                    on_event, StreamEvent(kind="text_delta", text=td)
                                )
                        elif stype not in {
                            "user_input",
                            "thinking",
                            "thought",
                            "reasoning",
                            "",
                        }:
                            state = str(su.get("state") or "")
                            if state == "ACTIVE":
                                emit_event(
                                    on_event,
                                    StreamEvent(
                                        kind="tool_output",
                                        text=_format_agy_step_telemetry(su),
                                    ),
                                )
                    elif ev_kind == "result" and isinstance(ev.get("result"), dict):
                        res_obj = ev["result"]
                        resp_txt = str(res_obj.get("response") or "").strip()
                        if resp_txt and not delta_chunks and not snapshot_text:
                            snapshot_text = resp_txt
                            emit_event(
                                on_event,
                                StreamEvent(kind="text_delta", text=resp_txt + "\n"),
                            )
                    continue

                # 3. Open-source Pi (`pi --mode json`) event handling
                if prov == "pi":
                    etype = str(ev.get("type") or "")
                    if etype == "message_update" and isinstance(
                        ev.get("assistantMessageEvent"), dict
                    ):
                        ame = ev["assistantMessageEvent"]
                        ame_type = str(ame.get("type") or "")
                        if ame_type == "text_delta":
                            td = str(ame.get("delta") or "")
                            if td:
                                delta_chunks.append(td)
                                emit_event(
                                    on_event, StreamEvent(kind="text_delta", text=td)
                                )
                        elif ame_type == "toolcall_start":
                            tname = str(ame.get("toolName") or "tool")
                            emit_event(
                                on_event,
                                StreamEvent(
                                    kind="tool_output",
                                    text=f"[pi:{tname}] running...",
                                ),
                            )
                    elif etype == "message_end" and isinstance(ev.get("message"), dict):
                        m_obj = ev["message"]
                        if (
                            m_obj.get("role") == "assistant"
                            and not delta_chunks
                            and not snapshot_text
                        ):
                            blocks = m_obj.get("content")
                            if isinstance(blocks, list):
                                txt = "\n".join(
                                    str(b.get("text") or "").strip()
                                    for b in blocks
                                    if isinstance(b, dict) and b.get("type") == "text"
                                ).strip()
                                if txt:
                                    snapshot_text = txt
                                    emit_event(
                                        on_event,
                                        StreamEvent(kind="text_delta", text=txt + "\n"),
                                    )
                    continue

                if adapter is None:
                    continue

                # 4. Codex / Claude / OpenCode handling via adapter
                chunk, is_delta = adapter.extract_assistant_text_chunk(ev)
                if chunk:
                    if is_delta:
                        delta_chunks.append(chunk)
                        emit_event(on_event, StreamEvent(kind="text_delta", text=chunk))
                    else:
                        if chunk != snapshot_text:
                            snapshot_text = chunk
                            emit_event(
                                on_event,
                                StreamEvent(kind="text_delta", text=chunk + "\n"),
                            )
                elif not t_chunk:
                    rendered = adapter.render_stream_event(ev, use_color=False)
                    if rendered:
                        emit_event(
                            on_event,
                            StreamEvent(kind="tool_output", text=rendered),
                        )
                    elif ev.get("type") == "result" and isinstance(
                        ev.get("result"), str
                    ):
                        res_txt = ev["result"].strip()
                        if res_txt and not delta_chunks and not snapshot_text:
                            snapshot_text = res_txt
                            emit_event(
                                on_event,
                                StreamEvent(kind="text_delta", text=res_txt + "\n"),
                            )

            terminated_early = (
                budget_checkpoint_triggered
                or hard_budget_exceeded
                or bool(abort_event and abort_event.is_set())
            )
            if terminated_early:
                try:
                    rc = await asyncio.wait_for(proc.wait(), timeout=1.5)
                except asyncio.TimeoutError:
                    proc.kill()
                    rc = await proc.wait()
                try:
                    await asyncio.wait_for(stderr_task, timeout=0.5)
                except asyncio.TimeoutError:
                    stderr_task.cancel()
            else:
                await stderr_task
                rc = await proc.wait()
        finally:
            shim_tmpdir.cleanup()
            for cp in cleanup_paths:
                try:
                    cp.unlink(missing_ok=True)
                except OSError:
                    pass

        final_text = "".join(delta_chunks).strip() or snapshot_text.strip()
        aborted = bool(abort_event and abort_event.is_set())
        terminated_by_budget = budget_checkpoint_triggered or hard_budget_exceeded

        # If a resumed native CLI session failed cleanly before producing output, fall back once
        if rc != 0 and not aborted and not terminated_by_budget and not final_text and resume_id:
            if self.session is not None and hasattr(
                self.session, "clear_cli_session_state"
            ):
                self.session.clear_cli_session_state(self.spec.spec_id)
            return await self._stream_turn_impl(
                system_prompt=system_prompt,
                messages=messages,
                tools=[],
                reasoning_effort=reasoning_effort,
                on_event=on_event,
                abort_event=abort_event,
                allow_resume=False,
                max_wall_sec=max_wall_sec,
                allow_wrapup_retry=allow_wrapup_retry,
            )

        if rc != 0 and not aborted and not terminated_by_budget and not final_text:
            err_msg = "".join(stderr_lines).strip() or "\n".join(raw_stdout_lines[-10:])
            raise BackendError(
                f"CLI harness '{prov}' exited with code {rc}: {err_msg[:500]}"
            )

        raw_cum_snapshot: dict[str, Any] | None = None
        if saw_provider_usage:
            prev_raw_cum = (
                resume_state.get("raw_cumulative_usage")
                if (
                    isinstance(resume_state, dict)
                    and resume_id
                    and captured_native_id == resume_id
                )
                else None
            )
            raw_cum_snapshot = _normalize_resumed_cli_usage(
                prov=prov,
                usage=usage,
                prev_raw=prev_raw_cum if isinstance(prev_raw_cum, dict) else None,
                codex_bin=resolved_exe if prov == "codex" else None,
                agy_used_result_fallback=(prov == "agy" and not saw_agy_step_usage),
                final_text_len=len(final_text) + sum(len(x) for x in thinking_chunks),
            )

        # Persist native CLI session ID & raw cumulative baseline for high-cache-hit follow-up turns
        if (
            not self.readonly
            and captured_native_id
            and self.session is not None
            and hasattr(self.session, "set_cli_session_state")
        ):
            next_synced = len(messages) + (
                0 if (aborted or terminated_by_budget) and not final_text else 1
            )
            self.session.set_cli_session_state(
                spec_id=self.spec.spec_id,
                native_id=captured_native_id,
                synced_msg_count=next_synced,
                raw_cumulative_usage=raw_cum_snapshot,
            )

        if not saw_provider_usage:
            usage.input_tokens = max(1, len(compiled_prompt) // 4)
            usage.output_tokens = max(1, len(final_text) // 4)
            usage.estimated = True

        # P1.3: At 75% of wall-clock turn budget, trigger a resumed deliverable wrap-up sprint!
        if budget_checkpoint_triggered and not aborted:
            emit_event(
                on_event,
                StreamEvent(
                    kind="status",
                    text=(
                        f"75% turn budget reached ({(phase_wall_limit or 0.0):.0f}s/{effective_budget}s) — "
                        "steering agent to finalize & verify deliverables..."
                    ),
                ),
            )
            wrapup_msgs = list(messages)
            if final_text or thinking_chunks:
                wrapup_msgs.append(
                    ChatMessage(
                        role="assistant",
                        text=final_text,
                        thinking="".join(thinking_chunks).strip(),
                    )
                )
            wrapup_msgs.append(
                ChatMessage(
                    role="user",
                    text=(
                        "[Time-budget checkpoint (75% of turn wall-clock budget elapsed)]: "
                        "Stop further exploration or derivation immediately. Write, execute, "
                        "and verify all required output deliverable files now before concluding."
                    ),
                )
            )
            if (
                not self.readonly
                and captured_native_id
                and self.session is not None
                and hasattr(self.session, "set_cli_session_state")
            ):
                self.session.set_cli_session_state(
                    spec_id=self.spec.spec_id,
                    native_id=captured_native_id,
                    synced_msg_count=len(wrapup_msgs) - 1,
                    raw_cumulative_usage=raw_cum_snapshot,
                )
            wrap_res = await self._stream_turn_impl(
                system_prompt=system_prompt,
                messages=wrapup_msgs,
                tools=[],
                reasoning_effort=reasoning_effort,
                on_event=on_event,
                abort_event=abort_event,
                allow_resume=bool(captured_native_id),
                max_wall_sec=wrapup_wall_limit,
                allow_wrapup_retry=False,
            )
            combined_usage = TokenUsage(
                is_harness_or_sub=True,
                context_tokens=max(usage.context_tokens, wrap_res.usage.context_tokens),
            )
            combined_usage.add(usage)
            combined_usage.add(wrap_res.usage)
            merged_text = "\n\n".join(
                part for part in (final_text, wrap_res.message.text.strip()) if part
            ).strip()
            merged_thinking = "\n".join(
                part
                for part in (
                    "".join(thinking_chunks).strip(),
                    wrap_res.message.thinking.strip(),
                )
                if part
            ).strip()
            if (
                not self.readonly
                and self.session is not None
                and hasattr(self.session, "get_cli_session_state")
                and hasattr(self.session, "set_cli_session_state")
            ):
                latest_st = self.session.get_cli_session_state(self.spec.spec_id)
                if latest_st and latest_st.get("native_id"):
                    self.session.set_cli_session_state(
                        spec_id=self.spec.spec_id,
                        native_id=str(latest_st["native_id"]),
                        synced_msg_count=len(messages) + 1,
                        raw_cumulative_usage=latest_st.get("raw_cumulative_usage"),
                    )
            merged_msg = ChatMessage(
                role="assistant",
                text=merged_text,
                thinking=merged_thinking,
                provider=f"harness::{prov}",
                model_id=model_override or "default",
                usage=combined_usage,
            )
            return AssistantTurnResult(
                message=merged_msg,
                usage=combined_usage,
                stop_reason=wrap_res.stop_reason,
            )

        if hard_budget_exceeded and not final_text:
            final_text = "[Turn wall-clock budget reached]"

        emit_event(on_event, StreamEvent(kind="usage", usage=usage))
        msg = ChatMessage(
            role="assistant",
            text=final_text,
            thinking="".join(thinking_chunks).strip(),
            provider=f"harness::{prov}",
            model_id=model_override or "default",
            usage=usage,
        )
        return AssistantTurnResult(
            message=msg,
            usage=usage,
            stop_reason=(
                "aborted"
                if aborted
                else ("time_budget" if hard_budget_exceeded else "stop")
            ),
        )
