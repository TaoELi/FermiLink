"""Tier-2 Local Preset CLI Harness Backend (`codex`, `claude`, `agy`, `opencode`)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shlex
import shutil
import sys
import tempfile
from typing import Any

from fermilink.agents import get_default_agent_registry
from fermilink.harness.backends.base import (
    AgentBackend,
    BackendError,
    EventCallback,
    ToolSchema,
    emit_event,
)
from fermilink.harness.config import resolve_cli_harness_binary
from fermilink.harness.types import (
    AssistantTurnResult,
    ChatMessage,
    ModelSpec,
    StreamEvent,
    TokenUsage,
)


def _format_transcript_prompt(system_prompt: str, messages: list[ChatMessage]) -> str:
    """Compile system instructions + recent conversation history for a stateless CLI turn."""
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

    parts = [system_prompt.strip()]
    parts.append(
        "Tip: `fermilink-job-wait --pid <PID> --slurm <JOBID> --interval 60` is available "
        "in PATH to block on long PID/SLURM jobs in Python without wasting turns repolling."
    )
    if history_lines:
        parts.append(
            "<conversation_history>\n"
            + "\n\n".join(history_lines)
            + "\n</conversation_history>"
        )
    parts.append(f"<user_request>\n{latest_user}\n</user_request>")
    return "\n\n".join(parts)


def _extract_usage_from_cli_event(event: dict[str, Any], accum: TokenUsage) -> bool:
    """Extract token/cost fields emitted by `codex`, `claude`, or `agy` JSON streams."""
    found = False
    if isinstance(event.get("total_cost_usd"), (int, float)):
        accum.cost_usd = max(accum.cost_usd, float(event["total_cost_usd"]))
        found = True

    usage_candidates: list[dict[str, Any]] = []
    if isinstance(event.get("usage"), dict):
        usage_candidates.append(event["usage"])
    msg = event.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
        usage_candidates.append(msg["usage"])
    stats = event.get("stats")
    if isinstance(stats, dict) and isinstance(stats.get("tokens"), dict):
        usage_candidates.append(stats["tokens"])
    # Antigravity (`agy`) usage blocks inside `step_update` and `result`
    su = event.get("step_update")
    if isinstance(su, dict) and isinstance(su.get("usage"), dict):
        usage_candidates.append(su["usage"])
    res_obj = event.get("result")
    if isinstance(res_obj, dict) and isinstance(res_obj.get("usage"), dict):
        usage_candidates.append(res_obj["usage"])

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

    # 2. Claude stream-json thinking blocks / deltas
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

    # 3. Codex `--json` reasoning items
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


def _build_agy_command(
    *,
    agy_bin: str,
    cwd: Path,
    prompt: str,
    model: str | None,
    effort: str | None,
) -> list[str]:
    """Construct exact command vector for Google Antigravity (`agy`) CLI."""
    cmd = [
        agy_bin,
        "--add-dir",
        str(cwd),
        "--output-format",
        "stream-json",
        "--dangerously-skip-permissions",
    ]
    if model:
        cmd.extend(["--model", model])
    if effort:
        mapped = "none" if effort == "off" else effort
        if mapped in {"none", "low", "medium", "high", "xhigh"}:
            cmd.extend(["--effort", mapped])
    # `--print` on `agy` takes the prompt string directly as its value!
    cmd.extend(["--print", prompt])
    return cmd


def _write_job_wait_shim(shim_dir: Path) -> None:
    """Create a `fermilink-job-wait` CLI helper so external harnesses can sleep in Python."""
    script = shim_dir / "fermilink-job-wait"
    py_exe = shlex.quote(sys.executable)
    src_root = shlex.quote(str(Path(__file__).resolve().parents[3]))
    content = (
        "#!/usr/bin/env sh\n"
        f'PYTHONPATH={src_root}:"$PYTHONPATH" exec {py_exe} '
        '-m fermilink.harness.tools.job_wait "$@"\n'
    )
    script.write_text(content, encoding="utf-8")
    try:
        os.chmod(script, 0o755)
    except OSError:
        pass


class CliHarnessBackend(AgentBackend):
    """Wraps installed 3rd-party CLI agent harnesses (`codex`, `claude`, `agy`, `opencode`)."""

    def __init__(self, spec: ModelSpec, *, cwd: Path) -> None:
        super().__init__(spec)
        self.cwd = cwd.resolve()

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
            if reasoning_effort in {"off", "low", "medium", "high", "xhigh"}
            else None
        )
        compiled_prompt = _format_transcript_prompt(system_prompt, messages)

        env = dict(os.environ)
        cleanup_paths: list[Path] = []
        adapter = None

        if prov == "agy":
            cmd = _build_agy_command(
                agy_bin=resolved_exe,
                cwd=self.cwd,
                prompt=compiled_prompt,
                model=model_override,
                effort=effort,
            )
        else:
            registry = get_default_agent_registry()
            try:
                adapter = registry.get(prov)
            except KeyError as exc:
                raise BackendError(f"Unknown CLI harness provider '{prov}'.") from exc

            raw_bin = adapter.resolve_binary(
                provider_bin_override=os.getenv(adapter.bin_env_key)
            )
            bin_parts = shlex.split(raw_bin)
            exe = bin_parts[0] if bin_parts else raw_bin
            resolved_bin = shutil.which(exe) or resolved_exe
            legacy_effort = (
                effort if effort in {"low", "medium", "high", "xhigh"} else None
            )

            cmd = adapter.build_exec_command(
                provider_bin=resolved_bin,
                repo_dir=self.cwd,
                prompt=compiled_prompt,
                sandbox_policy="bypass",
                sandbox_mode="workspace-write",
                model=model_override,
                reasoning_effort=legacy_effort,
                json_output=adapter.uses_json_stream(),
            )
            if len(bin_parts) > 1:
                cmd = [resolved_bin, *bin_parts[1:], *cmd[1:]]

            env = adapter.sanitize_process_env(env)
            env = adapter.normalize_process_home(env)
            env, cleanup_paths = adapter.prepare_runtime_env(
                env,
                model=model_override,
                reasoning_effort=legacy_effort,
            )

        shim_tmpdir = tempfile.TemporaryDirectory(prefix="fermilink-shim-")
        shim_path = Path(shim_tmpdir.name)
        _write_job_wait_shim(shim_path)
        env["PATH"] = f"{shim_path}{os.pathsep}{env.get('PATH', '')}"

        delta_chunks: list[str] = []
        snapshot_text = ""
        thinking_chunks: list[str] = []
        last_thinking_snapshot = ""
        raw_stdout_lines: list[str] = []
        stderr_lines: list[str] = []
        usage = TokenUsage(is_harness_or_sub=True)
        saw_provider_usage = False

        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(self.cwd),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            async def _read_stderr() -> None:
                assert proc is not None and proc.stderr is not None
                while True:
                    line_b = await proc.stderr.readline()
                    if not line_b:
                        break
                    stderr_lines.append(line_b.decode("utf-8", errors="replace"))

            stderr_task = asyncio.create_task(_read_stderr())

            assert proc.stdout is not None
            while True:
                if abort_event is not None and abort_event.is_set():
                    proc.terminate()
                    break
                try:
                    line_b = await asyncio.wait_for(proc.stdout.readline(), timeout=0.5)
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

                if _extract_usage_from_cli_event(ev, usage):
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
                                        text=f"[agy:{stype}] running...",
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

                # 3. Codex / Claude / OpenCode handling via adapter
                assert adapter is not None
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
        if rc != 0 and not (abort_event and abort_event.is_set()) and not final_text:
            err_msg = "".join(stderr_lines).strip() or "\n".join(raw_stdout_lines[-10:])
            raise BackendError(
                f"CLI harness '{prov}' exited with code {rc}: {err_msg[:500]}"
            )

        if not saw_provider_usage:
            usage.input_tokens = max(1, len(compiled_prompt) // 4)
            usage.output_tokens = max(1, len(final_text) // 4)
            usage.estimated = True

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
            stop_reason="aborted" if (abort_event and abort_event.is_set()) else "stop",
        )
