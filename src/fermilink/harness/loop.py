"""Core Pi-style iterative scientific agent loop, steering queue, compaction, and footer stats."""

from __future__ import annotations

import asyncio
import base64
from collections import deque
from pathlib import Path
import re
import subprocess
from typing import Callable

import httpx

from fermilink.harness.backends import BackendError, create_backend
from fermilink.harness.backends.base import EventCallback, emit_event
from fermilink.harness.config import (
    HarnessConfig,
    load_harness_config,
    save_harness_config,
)
from fermilink.harness.packages_catalog import (
    ScientificPackageEntry,
    load_unified_package_catalog,
)
from fermilink.harness.prompt import (
    SkillEntry,
    build_minimal_system_prompt,
    discover_scientific_skills,
    resolve_active_hpc_profile,
)
from fermilink.harness.session import HarnessSession, resolve_harness_memory_path
from fermilink.harness.tools import (
    ToolContext,
    ToolRegistry,
    build_default_tool_registry,
)
from fermilink.harness.types import (
    ChatMessage,
    ImageAttachment,
    ModelSpec,
    StreamEvent,
    format_compact_tokens,
)

MAX_TOOL_ITERATIONS = 50
_TOOL_STEP_BUDGET_WARN_REMAINING = 6
AUTO_COMPACT_THRESHOLD_RATIO = 0.85

_AT_FILE_TOKEN_RE = re.compile(r"(?:^|(?<=\s))@([A-Za-z0-9._~/\\-]+)")
_IMAGE_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

_SCIENTIFIC_COMPACTION_PROMPT = (
    "Summarize the conversation so far into a concise Scientific State Ledger "
    "so research can continue seamlessly without losing numerical provenance.\n"
    "Be terse (bullet points only; write `- None.` for any empty section; omit git/repo boilerplate).\n"
    "Include ONLY these 5 markdown sections:\n"
    "### 1. Scientific Objective & Governing Equations\n"
    "### 2. Validated Physical Parameters, Units & Provenance\n"
    "### 3. Failed / Diverged Regimes (Do-Not-Repeat Ledger)\n"
    "### 4. Key Files, Scripts, Data & Figures (Exact Paths & Metrics)\n"
    "### 5. Active / Completed PID & SLURM Job IDs and Immediate Next Steps\n"
)


def _detect_git_branch(cwd: Path) -> str | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--abbrev-ref", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
            timeout=1.5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    branch = res.stdout.strip()
    return branch if branch else None


def _format_cwd_for_footer(cwd: Path) -> str:
    home = Path.home().resolve()
    resolved = cwd.resolve()
    try:
        rel = resolved.relative_to(home)
        return "~" if str(rel) == "." else f"~/{rel.as_posix()}"
    except ValueError:
        return str(resolved)


def extract_at_file_attachments(
    prompt_text: str, *, cwd: Path
) -> tuple[str, list[ImageAttachment]]:
    """Resolve `@path` references in user input, inline-attaching plot images and small files."""
    images: list[ImageAttachment] = []
    appended_notes: list[str] = []
    seen: set[Path] = set()

    for match in _AT_FILE_TOKEN_RE.finditer(prompt_text):
        raw_token = match.group(1).rstrip(".,;:)")
        if not raw_token:
            continue
        candidate = Path(raw_token).expanduser()
        target = (
            candidate.resolve()
            if candidate.is_absolute()
            else (cwd / candidate).resolve()
        )
        if target in seen or not target.is_file():
            continue
        seen.add(target)
        ext = target.suffix.lower()
        if ext in _IMAGE_MEDIA_TYPES:
            try:
                b64 = base64.b64encode(target.read_bytes()).decode("ascii")
                images.append(
                    ImageAttachment(
                        media_type=_IMAGE_MEDIA_TYPES[ext],
                        data_base64=b64,
                        source_path=str(target),
                    )
                )
                appended_notes.append(f"[Attached image @{raw_token} -> {target}]")
            except OSError:
                continue
        else:
            try:
                content = target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if len(content) <= 12_000:
                appended_notes.append(
                    f'<attached_file path="{target}">\n{content}\n</attached_file>'
                )
            else:
                appended_notes.append(
                    f"[Referenced large file {target} ({len(content)} chars); inspect slices with `read`.]"
                )

    if appended_notes:
        return f"{prompt_text}\n\n" + "\n\n".join(appended_notes), images
    return prompt_text, images


class HarnessRuntime:
    """Stateful orchestrator for an interactive FermiLink scientific session."""

    def __init__(
        self,
        *,
        cwd: Path,
        config: HarnessConfig | None = None,
        session: HarnessSession | None = None,
        config_path: Path | None = None,
        auth_path: Path | None = None,
        scipkg_root: Path | None = None,
        sessions_root: Path | None = None,
        custom_packages_path: Path | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.cwd = cwd.resolve()
        self.config_path = config_path
        self.auth_path = auth_path
        self.scipkg_root = scipkg_root
        self.sessions_root = sessions_root
        self.custom_packages_path = custom_packages_path
        self.http_client = http_client

        self.config = config or load_harness_config(
            config_path=config_path, auth_path=auth_path
        )
        self.session = session or HarnessSession.create_new(
            self.cwd, sessions_root=sessions_root
        )
        self.git_branch = _detect_git_branch(self.cwd)
        self.steering_queue: deque[str] = deque()
        self.live_status: str = ""
        self.abort_event: asyncio.Event | None = None
        self._in_stream_turn: bool = False
        self._steer_interrupt_requested: bool = False

        self.package_catalog: dict[str, ScientificPackageEntry] = {}
        self.skills: list[SkillEntry] = []
        self.active_package_ids: list[str] = []
        self.extra_package_ids: list[str] = []
        self.hpc_profile_path: Path | None = None
        self.hpc_profile_data: dict | None = None
        self.hpc_profiles_store_path: Path | None = (
            (config_path.parent / "hpc_profiles.json") if config_path is not None else None
        )
        self.refresh_resources()

    @property
    def memory_path(self) -> Path | None:
        """Return active disk-mapped research memory path in `~/.fermilink` (or custom/off)."""
        return resolve_harness_memory_path(
            self.cwd,
            sessions_root=self.sessions_root,
            session_id=self.session.session_id,
            configured_memory=self.config.memory_path,
        )

    def initialize_memory_file(self, *, overwrite: bool = False) -> Path | None:
        """Ensure the disk-mapped scientific memory file exists for this job."""
        mem_path = self.memory_path
        if mem_path is None:
            return None
        if mem_path.is_file() and not overwrite:
            return mem_path
        mem_path.parent.mkdir(parents=True, exist_ok=True)
        mem_path.write_text(
            "# FermiLink Job Scientific Memory\n\n"
            f"- Workspace: `{self.cwd}`\n"
            f"- Session: `{self.session.session_id}`\n\n"
            "## Short-Term Memory (Operational)\n"
            "### Plan\n- [ ] Define baseline hypothesis, governing equations, and simulation parameters\n\n"
            "### Progress log\n\n"
            "## Long-Term Memory (Persistent)\n"
            "### File map\n\n### Simulation history\n\n### Key results\n\n"
            "### Parameter source mapping\n\n### Simulation uncertainty\n",
            encoding="utf-8",
        )
        return mem_path

    def refresh_resources(self) -> None:
        """Reload scientific package catalog, `<available_skills>`, and active SLURM/HPC profile."""
        self.package_catalog = load_unified_package_catalog(
            scipkg_root=self.scipkg_root,
            custom_path=self.custom_packages_path,
        )
        (
            self.skills,
            self.active_package_ids,
            self.extra_package_ids,
        ) = discover_scientific_skills(
            cwd=self.cwd,
            pinned_packages=self.config.pinned_packages,
            scipkg_root=self.scipkg_root,
            custom_packages_path=self.custom_packages_path,
        )
        self.hpc_profile_path, self.hpc_profile_data = resolve_active_hpc_profile(
            cwd=self.cwd,
            configured_path=self.config.hpc_profile_path,
            configured_profile=self.config.hpc_profile,
            profiles_path=self.hpc_profiles_store_path,
        )
        self.git_branch = _detect_git_branch(self.cwd)

    def persist_config(self) -> Path:
        return save_harness_config(self.config, config_path=self.config_path)

    def queue_steering_message(self, text: str) -> None:
        cleaned = text.strip()
        if cleaned:
            self.steering_queue.append(cleaned)

    def steer_active_turn(self, text: str) -> bool:
        """Queue a user steering prompt anytime during reasoning; interrupts active stream cleanly."""
        cleaned = text.strip()
        if not cleaned:
            return False
        self.steering_queue.append(cleaned)
        if self._in_stream_turn and self.abort_event is not None:
            self._steer_interrupt_requested = True
            self.abort_event.set()
            return True
        return False

    def request_abort(self) -> None:
        self._steer_interrupt_requested = False
        if self.abort_event is not None:
            self.abort_event.set()

    def build_tool_registry(self) -> ToolRegistry:
        has_peers = bool(self.config.peers) and self.config.collab_mode != "off"
        # Always include peer_agents so explicit `models=[...]` works on demand as well
        return build_default_tool_registry(include_peers=True if has_peers else True)

    def build_system_prompt(self, registry: ToolRegistry) -> str:
        mem = self.memory_path
        return build_minimal_system_prompt(
            cwd=self.cwd,
            tool_summaries=registry.summaries(),
            skills=self.skills,
            active_package_ids=self.active_package_ids,
            package_catalog=self.package_catalog,
            extra_packages=self.extra_package_ids,
            hpc_profile=(self.hpc_profile_path, self.hpc_profile_data),
            peers=self.config.peers,
            collab_mode=self.config.collab_mode,
            is_cli_harness=(self.config.master.backend == "harness"),
            memory_path=mem,
            memory_disabled=(mem is None),
        )

    def make_tool_context(
        self,
        *,
        abort_event: asyncio.Event | None = None,
        on_status: Callable[[str], None] | None = None,
    ) -> ToolContext:
        def _status_hook(msg: str) -> None:
            self.live_status = msg
            if on_status is not None:
                on_status(msg)

        return ToolContext(
            cwd=self.cwd,
            session=self.session,
            config=self.config,
            abort_event=abort_event,
            on_status=_status_hook,
            hpc_active=(self.hpc_profile_path is not None),
            auth_path=self.auth_path,
            http_client=self.http_client,
        )

    async def compact_session(
        self,
        *,
        focus_hint: str = "",
        on_event: EventCallback | None = None,
    ) -> str:
        """Compact active session history while preserving physical parameters & job provenance."""
        messages = self.session.build_active_messages()
        if len(messages) < 2:
            return "Session is already minimal; nothing to compact."

        transcript_chunks: list[str] = []
        for m in messages:
            if m.role == "user" and m.text:
                transcript_chunks.append(f"USER:\n{m.text[:4000]}")
            elif m.role == "assistant":
                t_names = ", ".join(tc.name for tc in m.tool_calls)
                head = f"ASSISTANT ({t_names}):" if t_names else "ASSISTANT:"
                transcript_chunks.append(f"{head}\n{(m.text or '')[:4000]}")
            elif m.role == "tool":
                for tr in m.tool_results:
                    transcript_chunks.append(
                        f"TOOL [{tr.name}]:\n{(tr.content or '')[:2000]}"
                    )

        prompt = _SCIENTIFIC_COMPACTION_PROMPT
        if focus_hint.strip():
            prompt += f"\nAdditional preservation focus: {focus_hint.strip()}\n"
        prompt += (
            "\n\n<transcript>\n"
            + "\n\n".join(transcript_chunks[-40:])
            + "\n</transcript>"
        )

        backend = create_backend(
            self.config.master,
            cwd=self.cwd,
            auth_path=self.auth_path,
            http_client=self.http_client,
            readonly=True,
        )
        emit_event(
            on_event,
            StreamEvent(kind="status", text="Compacting scientific context..."),
        )
        res = await backend.stream_turn(
            system_prompt="You are a scientific session state compactor. Preserve exact numbers, units, paths, and job IDs.",
            messages=[ChatMessage(role="user", text=prompt)],
            tools=[],
            reasoning_effort="low",
        )
        summary = res.message.text.strip()
        if summary:
            self.session.append_compaction(summary, usage=res.usage)
            self._sync_compaction_to_memory(summary)
        return summary or "Compaction produced empty summary."

    def _sync_compaction_to_memory(self, summary: str) -> None:
        """Persist compacted scientific ledger into `~/.fermilink` disk-mapped job memory when active."""
        mem_path = self.memory_path
        if mem_path is None:
            return
        mem_cfg = (self.config.memory_path or "").strip().lower()
        if not mem_path.is_file() and mem_cfg not in {"session", "job", "init"}:
            return
        if not mem_path.is_file():
            self.initialize_memory_file()
        if not mem_path.is_file():
            return
        try:
            raw = mem_path.read_text(encoding="utf-8", errors="replace")
            header = "## Latest Compacted State Ledger\n"
            block = f"{header}\n{summary.strip()}\n"
            if header in raw:
                prefix = raw.split(header, 1)[0].rstrip()
                updated = f"{prefix}\n\n{block}"
            else:
                updated = f"{raw.rstrip()}\n\n{block}"
            mem_path.write_text(updated, encoding="utf-8")
        except OSError:
            pass

    def should_auto_compact_pre_turn(self) -> bool:
        """Check both the 85% context-window limit AND the multi-turn / cache-read economy triggers."""
        if not self.config.auto_compact:
            return False
        ctx_limit = max(16_000, self.config.master.context_window)
        if self.session.latest_prompt_tokens > int(
            ctx_limit * AUTO_COMPACT_THRESHOLD_RATIO
        ):
            return True

        asst_turns, cum_cache_read, latest_uncached_in = (
            self.session.active_branch_compaction_metrics()
        )
        cache_thresh = self.config.auto_compact_cache_read_threshold
        if (
            cache_thresh > 0
            and asst_turns >= 2
            and cum_cache_read >= cache_thresh
        ):
            return True

        turn_thresh = self.config.auto_compact_turn_threshold
        if (
            turn_thresh > 0
            and asst_turns >= turn_thresh
            and (
                cum_cache_read >= max(100_000, cache_thresh // 4)
                or latest_uncached_in >= 24_000
                or self.session.latest_prompt_tokens >= 24_000
            )
        ):
            return True
        return False

    async def run_user_turn(
        self,
        user_input: str,
        *,
        on_event: EventCallback | None = None,
        model_override: ModelSpec | None = None,
        reasoning_effort_override: str | None = None,
    ) -> ChatMessage | None:
        """Execute a complete multi-step agent turn (LLM <-> scientific tools) until settled."""
        active_master = model_override or self.config.master
        active_effort = reasoning_effort_override or self.config.reasoning_effort
        # Auto-compact prior history BEFORE appending `user_msg` (via 85% window limit OR turn/cache-read economy trigger)
        if self.should_auto_compact_pre_turn():
            try:
                await self.compact_session(on_event=on_event)
            except BackendError:
                pass

        expanded_text, images = extract_at_file_attachments(user_input, cwd=self.cwd)
        user_msg = ChatMessage(role="user", text=expanded_text, images=images)
        self.session.append_message(user_msg)

        abort_ev = asyncio.Event()
        self.abort_event = abort_ev
        registry = self.build_tool_registry()
        last_assistant: ChatMessage | None = None

        def _on_tool_status(status_text: str) -> None:
            emit_event(on_event, StreamEvent(kind="status", text=status_text))

        tool_ctx = self.make_tool_context(
            abort_event=abort_ev, on_status=_on_tool_status
        )

        try:
            for _step in range(MAX_TOOL_ITERATIONS):
                if abort_ev.is_set():
                    break

                # Mid-loop auto-compact only after tool iterations (`_step > 0`)
                ctx_limit = max(16_000, active_master.context_window)
                if (
                    _step > 0
                    and self.config.auto_compact
                    and self.session.latest_prompt_tokens
                    > int(ctx_limit * AUTO_COMPACT_THRESHOLD_RATIO)
                ):
                    try:
                        await self.compact_session(on_event=on_event)
                        self.session.append_message(
                            ChatMessage(
                                role="user",
                                text="Continue executing the active objective from the Immediate Next Steps above.",
                            )
                        )
                    except BackendError:
                        pass

                system_prompt = build_minimal_system_prompt(
                    cwd=self.cwd,
                    tool_summaries=registry.summaries(),
                    skills=self.skills,
                    active_package_ids=self.active_package_ids,
                    package_catalog=self.package_catalog,
                    extra_packages=self.extra_package_ids,
                    hpc_profile=(self.hpc_profile_path, self.hpc_profile_data),
                    peers=self.config.peers,
                    collab_mode=self.config.collab_mode,
                    is_cli_harness=(active_master.backend == "harness"),
                    memory_path=self.memory_path,
                    memory_disabled=(self.memory_path is None),
                )
                history = self.session.build_active_messages()
                backend = create_backend(
                    active_master,
                    cwd=self.cwd,
                    auth_path=self.auth_path,
                    http_client=self.http_client,
                    session_path=self.session.session_path,
                    session=self.session,
                    runtime_config=self.config,
                )

                self.live_status = f"reasoning ({active_master.display_label})..."
                self._in_stream_turn = True
                try:
                    turn_res = await backend.stream_turn(
                        system_prompt=system_prompt,
                        messages=history,
                        tools=registry.schemas(),
                        reasoning_effort=active_effort,
                        on_event=on_event,
                        abort_event=abort_ev,
                    )
                finally:
                    self._in_stream_turn = False
                self.live_status = ""
                if active_master.backend == "harness":
                    self.session.reload_external_updates()
                last_assistant = turn_res.message

                # Handle live mid-reasoning user steering interrupt cleanly!
                if self._steer_interrupt_requested and self.steering_queue:
                    self._steer_interrupt_requested = False
                    abort_ev.clear()
                    # Persist partial assistant thoughts/text without dangling tool_calls
                    if (
                        last_assistant.text.strip() or last_assistant.thinking.strip()
                    ) and not last_assistant.tool_calls:
                        self.session.append_message(last_assistant)
                    prev_cli_state = self.session.cli_sessions.get(
                        active_master.spec_id
                    )
                    synced_before_steer = len(self.session.build_active_messages())
                    while self.steering_queue:
                        steered = self.steering_queue.popleft()
                        s_txt, s_imgs = extract_at_file_attachments(
                            steered, cwd=self.cwd
                        )
                        self.session.append_message(
                            ChatMessage(
                                role="user",
                                text=(
                                    "[Live user steering — incorporate immediately and adjust your plan]:\n"
                                    f"{s_txt}"
                                ),
                                images=s_imgs,
                            )
                        )
                    if prev_cli_state and prev_cli_state.get("native_id"):
                        self.session.set_cli_session_state(
                            spec_id=active_master.spec_id,
                            native_id=str(prev_cli_state["native_id"]),
                            synced_msg_count=synced_before_steer,
                        )
                    continue

                self.session.append_message(last_assistant)

                if abort_ev.is_set():
                    break

                if last_assistant.tool_calls:
                    results = []
                    for tc in last_assistant.tool_calls:
                        if abort_ev.is_set():
                            break
                        self.live_status = f"running {tc.name}..."
                        tr = await registry.execute_call(tc, tool_ctx)
                        results.append(tr)
                        emit_event(
                            on_event,
                            StreamEvent(
                                kind="tool_output",
                                text=tr.content,
                                tool_call=tc,
                                metadata={"is_error": tr.is_error},
                            ),
                        )
                    self.live_status = ""
                    remaining_steps = MAX_TOOL_ITERATIONS - (_step + 1)
                    if results and remaining_steps == _TOOL_STEP_BUDGET_WARN_REMAINING:
                        results[-1].content = (
                            f"{results[-1].content}\n\n"
                            f"[Step budget notice: {remaining_steps} tool steps remaining in this turn — "
                            "finish reading/exploration and write, execute, and verify all required deliverables now.]"
                        )
                    if results:
                        self.session.append_message(
                            ChatMessage(role="tool", tool_results=results)
                        )
                    # Inject any mid-run user steering messages right after tool execution
                    while self.steering_queue:
                        steered = self.steering_queue.popleft()
                        s_txt, s_imgs = extract_at_file_attachments(
                            steered, cwd=self.cwd
                        )
                        self.session.append_message(
                            ChatMessage(role="user", text=s_txt, images=s_imgs)
                        )
                    continue

                # No tool calls: check if user queued a follow-up steering message
                if self.steering_queue:
                    steered = self.steering_queue.popleft()
                    s_txt, s_imgs = extract_at_file_attachments(steered, cwd=self.cwd)
                    self.session.append_message(
                        ChatMessage(role="user", text=s_txt, images=s_imgs)
                    )
                    continue

                break
        finally:
            self.live_status = ""
            self.abort_event = None

        return last_assistant

    def format_footer_lines(self, *, width: int = 100) -> tuple[str, str]:
        """Render Pi-style 2-line bottom terminal bar with scientific context + token telemetry."""
        # Line 1: cwd (branch) • pkg:... • hpc:... • jobs:... [• live_status]
        cwd_str = _format_cwd_for_footer(self.cwd)
        if self.git_branch:
            cwd_str = f"{cwd_str} ({self.git_branch})"
        ctx_parts = [cwd_str]

        if self.active_package_ids:
            shown = ",".join(self.active_package_ids[:3])
            if len(self.active_package_ids) > 3:
                shown += f"+{len(self.active_package_ids) - 3}"
            ctx_parts.append(f"pkg:{shown}")

        if self.hpc_profile_path is not None and isinstance(
            self.hpc_profile_data, dict
        ):
            part = str(self.hpc_profile_data.get("slurm_default_partition") or "slurm")
            ctx_parts.append(f"hpc:{part}")

        active_jobs = self.session.active_jobs_summary()
        if active_jobs:
            ctx_parts.append(f"jobs:{len(active_jobs)} active")

        if self.live_status:
            ctx_parts.append(self.live_status)

        line1 = " • ".join(ctx_parts)
        if len(line1) > width:
            line1 = line1[: max(10, width - 1)] + "…"

        # Line 2: ↑in ↓out Rcache Wcache CH% $cost (+peers) ctx%/window   model [thinking] +N peers
        master_u, peer_u, _breakdown = self.session.compute_usage_totals()
        stats: list[str] = [
            f"↑{format_compact_tokens(master_u.input_tokens)}",
            f"↓{format_compact_tokens(master_u.output_tokens)}",
        ]
        if master_u.cache_read_tokens > 0:
            stats.append(f"R{format_compact_tokens(master_u.cache_read_tokens)}")
        if master_u.cache_write_tokens > 0:
            stats.append(f"W{format_compact_tokens(master_u.cache_write_tokens)}")
        ch = master_u.cache_hit_percent
        if ch is not None:
            stats.append(f"CH{ch:.0f}%")

        if self.config.master.backend == "harness" or master_u.is_harness_or_sub:
            cost_str = f"${master_u.cost_usd:.3f} (harness)"
        else:
            cost_str = f"${master_u.cost_usd:.3f}"
        if peer_u.total_tokens > 0 or peer_u.cost_usd > 0:
            cost_str += f" (+peers ${peer_u.cost_usd:.3f})"
        stats.append(cost_str)

        ctx_win = max(1, self.config.master.context_window)
        if self.session.latest_prompt_tokens > 0:
            pct = (self.session.latest_prompt_tokens / ctx_win) * 100.0
            stats.append(f"{pct:.1f}%/{format_compact_tokens(ctx_win)}")
        else:
            stats.append(f"0.0%/{format_compact_tokens(ctx_win)}")

        left = " ".join(stats)

        peer_badge = (
            f" +{len(self.config.peers)} peers({self.config.collab_mode})"
            if self.config.peers and self.config.collab_mode != "off"
            else ""
        )
        right = (
            f"{self.config.master.display_label} "
            f"[{self.config.reasoning_effort}]{peer_badge}"
        )

        gap = width - len(left) - len(right)
        if gap >= 2:
            line2 = left + (" " * gap) + right
        else:
            line2 = f"{left}  {right}"
            if len(line2) > width:
                line2 = line2[: max(10, width - 1)] + "…"

        return line1, line2
