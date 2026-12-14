"""Interactive Pi-like terminal UI: dedicated separated input box, live steering, clickable gray procedure boxes, and status footer."""

from __future__ import annotations

import argparse
import asyncio
import builtins
from dataclasses import dataclass, field
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
from typing import Any, Awaitable, Callable

from fermilink import __version__
from fermilink.harness.backends import BackendError
from fermilink.harness.commands import SLASH_COMMANDS, dispatch_slash_command
from fermilink.harness.config import (
    is_cli_harness_installed,
    load_harness_config,
    parse_model_spec,
    probe_local_cli_configured_model,
    resolve_api_credentials,
)
from fermilink.harness.formatting import StreamingMarkdownStyler
from fermilink.harness.loop import HarnessRuntime
from fermilink.harness.session import HarnessSession
from fermilink.harness.types import (
    SUPPORTED_COLLAB_MODES,
    SUPPORTED_REASONING_LEVELS,
    ChatMessage,
    ModelSpec,
    StreamEvent,
    ToolCallBlock,
)
from fermilink.harness.ui_widgets import (
    FermiCartoonAnimator,
    HarnessQuitRequested,
    format_welcome_banner_text,
    is_real_tty,
    render_welcome_banner,
    terminal_width,
    use_ansi_colors,
)


def _format_tool_call_one_line(tc: ToolCallBlock) -> str:
    args = tc.arguments
    if tc.name == "bash":
        preview = f"$ {args.get('command', '')}"
    elif tc.name in {"read", "write", "edit"}:
        preview = str(args.get("path") or "")
    elif tc.name == "job_wait":
        parts = []
        if args.get("pids"):
            parts.append(f"pids={args['pids']}")
        if args.get("slurm_jobs"):
            parts.append(f"slurm={args['slurm_jobs']}")
        preview = " ".join(parts)
    elif tc.name == "web_search":
        preview = str(args.get("fetch_url") or args.get("query") or "")
    elif tc.name == "peer_agents":
        mode = args.get("mode", "consult")
        preview = f"[{mode}] {str(args.get('prompt') or '')[:64]}"
    else:
        preview = str(args)[:72]
    preview_clean = " ".join(preview.split())[:88]
    return f"▸ {tc.name} {preview_clean}".rstrip()


class TerminalStreamRenderer:
    """Inline ANSI renderer combining `StreamingMarkdownStyler` (gray procedure gutter + syntax code) and cartoons."""

    def __init__(
        self,
        *,
        show_thinking: bool = True,
        use_color: bool | None = None,
        animator: FermiCartoonAnimator | None = None,
        master_label: str = "model",
        out=None,
    ) -> None:
        self.show_thinking = show_thinking
        self.use_color = use_ansi_colors() if use_color is None else use_color
        self.animator = animator
        self.master_label = master_label
        self.out = out or sys.stdout
        self._styler = StreamingMarkdownStyler(self.out, use_color=self.use_color)
        self._streaming_content = False

    def _c(self, code: str) -> str:
        return f"\033[{code}m" if self.use_color else ""

    def _pause_cartoon(self) -> None:
        if self.animator is not None:
            self.animator.pause_and_clear()

    def _format_tool_header(self, tc: ToolCallBlock) -> str:
        one_line = _format_tool_call_one_line(tc)
        _, _, rest = one_line.partition(tc.name)
        return (
            f"{self._c('1;38;5;78')}▸ {tc.name}{self._c('0')}"
            f"{self._c('38;5;117')}{rest}{self._c('0')}"
        )

    def handle_event(self, event: StreamEvent) -> None:
        if event.kind == "thinking_delta":
            if not self.show_thinking or not event.text:
                return
            self._pause_cartoon()
            self._streaming_content = True
            self._styler.write_thinking_delta(event.text)

        elif event.kind == "text_delta":
            if not event.text:
                return
            self._pause_cartoon()
            self._streaming_content = True
            self._styler.write_text_delta(event.text)

        elif event.kind == "tool_call" and event.tool_call is not None:
            tc = event.tool_call
            self._pause_cartoon()
            self._styler.finish()
            self._streaming_content = False
            self.out.write(self._format_tool_header(tc) + "\n")
            self.out.flush()
            if self.animator is not None:
                if tc.name == "job_wait":
                    self.animator.resume(
                        "job_wait", "0 tok/s • Python monitoring PID/SLURM jobs"
                    )
                elif tc.name == "peer_agents":
                    self.animator.resume(
                        "council", "Scientific Council deliberating across peers"
                    )
                else:
                    self.animator.resume("tool", f"Running {tc.name}")

        elif event.kind == "tool_output":
            self._pause_cartoon()
            self._styler.finish()
            self._streaming_content = False
            lines = (event.text or "").strip().splitlines()
            if lines:
                max_preview = 6
                shown = lines[:max_preview]
                is_err = bool(event.metadata.get("is_error"))
                col = self._c("38;5;203") if is_err else self._c("38;5;243")
                for ln in shown:
                    self.out.write(f"  {col}{ln[:120]}{self._c('0')}\n")
                if len(lines) > max_preview:
                    self.out.write(
                        f"  {self._c('38;5;241')}… (+{len(lines) - max_preview} more lines){self._c('0')}\n"
                    )
                self.out.flush()
            if self.animator is not None:
                self.animator.resume("thinking", f"Reasoning [{self.master_label}]")

        elif event.kind == "status":
            if not event.text:
                return
            if self.animator is not None and not self._streaming_content:
                mode = (
                    "job_wait"
                    if "job_wait" in event.text
                    else ("council" if "peer_agents" in event.text else "tool")
                )
                self.animator.set_state(mode, event.text)

        elif event.kind == "notice":
            if not event.text:
                return
            self._pause_cartoon()
            self._styler.finish()
            self._streaming_content = False
            self.out.write(f"{self._c('33')}  ! {event.text}{self._c('0')}\n")
            self.out.flush()

        elif event.kind == "error":
            self._pause_cartoon()
            self._styler.finish()
            self._streaming_content = False
            self.out.write(
                f"{self._c('1;38;5;203')}Error: {event.text}{self._c('0')}\n"
            )
            self.out.flush()

    def finish(self) -> None:
        self._pause_cartoon()
        self._styler.finish()
        self._streaming_content = False
        self.out.flush()


def _check_master_readiness(runtime: HarnessRuntime) -> str | None:
    master = runtime.config.master
    if master.backend == "harness":
        ok, _path = is_cli_harness_installed(master.provider)
        if not ok:
            return (
                f"Local CLI `{master.provider}` not found on PATH. "
                "Type `/model` to pick another model or harness."
            )
        return None
    key, _url = resolve_api_credentials(master, auth_path=runtime.auth_path)
    if not key:
        return (
            f"No API key configured for `{master.provider}`. "
            "Run `/login` or `/local`, or `/model` to select an installed CLI harness."
        )
    return None


def _format_master_banner_label(runtime: HarnessRuntime) -> str:
    master = runtime.config.master
    base = master.display_label
    if master.backend == "harness" and master.model_id == "default":
        detected = probe_local_cli_configured_model(master.provider)
        if detected:
            return f"{base} ({detected})"
    return base


def _format_peers_and_pkg_summary(runtime: HarnessRuntime) -> tuple[str, str]:
    if runtime.config.peers and runtime.config.collab_mode != "off":
        peer_labels = ", ".join(p.display_label for p in runtime.config.peers[:2])
        if len(runtime.config.peers) > 2:
            peer_labels += f", +{len(runtime.config.peers) - 2}"
        peer_note = (
            f"{len(runtime.config.peers)} active "
            f"({runtime.config.collab_mode}: {peer_labels})"
        )
    else:
        peer_note = "off"
    pkg_note = (
        ",".join(runtime.active_package_ids[:3])
        if runtime.active_package_ids
        else "off"
    )
    return peer_note, pkg_note


def _print_compact_turn_footer(runtime: HarnessRuntime, *, use_color: bool) -> None:
    """Compact single-line telemetry summary when `prompt_toolkit` pinned toolbar is inactive."""
    dim = "\033[38;5;242m" if use_color else ""
    rst = "\033[0m" if use_color else ""
    _l1, l2 = runtime.format_footer_lines(width=min(100, terminal_width()))
    compact = " ".join(l2.split())
    print(f"{dim}  ↳ {compact}{rst}")


def _execute_user_shell_escape(
    raw_input: str,
    *,
    runtime: HarnessRuntime,
) -> str:
    silent_context = raw_input.startswith("!!")
    shell_cmd = raw_input[2:].strip() if silent_context else raw_input[1:].strip()
    if not shell_cmd:
        return ""
    completed = subprocess.run(
        shell_cmd,
        shell=True,
        cwd=str(runtime.cwd),
        text=True,
        capture_output=True,
        check=False,
    )
    combined = ((completed.stdout or "") + (completed.stderr or "")).strip()
    lines: list[str] = []
    if combined:
        lines.append(combined)
    if completed.returncode != 0:
        lines.append(f"[Exit code {completed.returncode}]")
    if not silent_context:
        snippet = combined[:8000] if combined else "(no output)"
        runtime.session.append_message(
            ChatMessage(
                role="user",
                text=(
                    f"[User ran `!{shell_cmd}` (exit {completed.returncode})]\n"
                    f"{snippet}"
                ),
            )
        )
    return "\n".join(lines)


def _run_user_shell_escape(raw_input: str, *, runtime: HarnessRuntime) -> None:
    out = _execute_user_shell_escape(raw_input, runtime=runtime)
    if out:
        print(out)


def _build_harness_completer(runtime: HarnessRuntime):
    from prompt_toolkit.completion import Completer, Completion

    class _HarnessCompleter(Completer):
        def get_completions(self, document, complete_event):
            del complete_event
            text = document.text_before_cursor
            if text.startswith("/") and " " not in text:
                for cmd_name, desc in SLASH_COMMANDS:
                    if cmd_name.startswith(text.lower()):
                        yield Completion(
                            cmd_name,
                            start_position=-len(text),
                            display_meta=desc[:42],
                        )
                return

            word = document.get_word_before_cursor(WORD=True)
            if word.startswith("@"):
                partial = word[1:]
                base_dir = runtime.cwd
                prefix_dir = ""
                if "/" in partial:
                    dir_part, file_prefix = partial.rsplit("/", 1)
                    cand_dir = (runtime.cwd / dir_part).resolve()
                    if cand_dir.is_dir():
                        base_dir = cand_dir
                        prefix_dir = dir_part + "/"
                else:
                    file_prefix = partial
                try:
                    entries = sorted(base_dir.iterdir(), key=lambda p: p.name)
                except OSError:
                    return
                for entry in entries[:60]:
                    if entry.name.startswith(".") and not file_prefix.startswith("."):
                        continue
                    if entry.name.lower().startswith(file_prefix.lower()):
                        suffix = "/" if entry.is_dir() else ""
                        yield Completion(
                            f"@{prefix_dir}{entry.name}{suffix}",
                            start_position=-len(word),
                        )

    return _HarnessCompleter()


def _build_async_prompt_toolkit_reader(
    runtime: HarnessRuntime,
) -> Callable[[], Awaitable[str]] | None:
    """Build inline async `prompt_toolkit` prompt with separated rule, pinned status bar & hotkeys."""
    if not is_real_tty():
        return None

    try:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.formatted_text import ANSI
        from prompt_toolkit.key_binding import KeyBindings
    except Exception:
        return None

    kb = KeyBindings()

    @kb.add("s-tab")
    def _cycle_reasoning(event) -> None:
        idx = SUPPORTED_REASONING_LEVELS.index(runtime.config.reasoning_effort)
        runtime.config.reasoning_effort = SUPPORTED_REASONING_LEVELS[
            (idx + 1) % len(SUPPORTED_REASONING_LEVELS)
        ]
        runtime.persist_config()
        event.app.invalidate()

    @kb.add("c-l")
    def _open_model_selector(event) -> None:
        event.current_buffer.text = "/model"
        event.current_buffer.validate_and_handle()

    ctrl_z_quits = os.getenv("FERMILINK_CTRL_Z_QUIT", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    if ctrl_z_quits:

        @kb.add("c-z")
        def _quit_on_ctrl_z(event) -> None:
            event.app.exit(exception=HarnessQuitRequested())

    def _bottom_toolbar():
        width = max(60, terminal_width() - 2)
        l1, l2 = runtime.format_footer_lines(width=width)
        return ANSI(f"\033[2m{l1}\n{l2}\033[0m")

    try:
        pt_session: PromptSession[str] = PromptSession(
            completer=_build_harness_completer(runtime),
            complete_while_typing=True,
            bottom_toolbar=_bottom_toolbar,
            key_bindings=kb,
            enable_suspend=(not ctrl_z_quits),
        )
    except Exception:
        return None

    async def _read_prompt_async() -> str:
        rule_w = max(40, min(88, terminal_width() - 2))
        sep = "\033[38;5;239m" + ("─" * rule_w) + "\033[0m\n"
        return await pt_session.prompt_async(
            ANSI(f"{sep}\033[1;36mfermilink❯\033[0m ")
        )

    return _read_prompt_async


def _normalize_accidental_cli_flags(line: str) -> str:
    """Translate CLI flags accidentally pasted at the interactive prompt."""
    if line.startswith(("-m ", "--model ")):
        _, _, rest = line.partition(" ")
        return f"/model {rest.strip()}"
    if line.startswith(("--thinking ", "--reasoning ")):
        _, _, rest = line.partition(" ")
        return f"/reasoning {rest.strip()}"
    if line in ("--help", "-h"):
        return "/help"
    return line


def _slash_command_uses_raw_tty_picker(stripped_cmd: str) -> bool:
    """Return True if `stripped_cmd` may open an interactive raw-TTY selector or prompt."""
    parts = stripped_cmd.split()
    if not parts:
        return False
    head = parts[0].lower()
    if head in {"/resume"}:
        return True
    if head in {"/model", "/backend"}:
        return len(parts) == 1 or parts[1].lower() in {
            "local",
            "anthropic",
            "openai",
            "gemini",
            "deepseek",
            "openrouter",
            "codex",
            "claude",
            "agy",
            "pi",
            "opencode",
            "harness::codex",
            "harness::claude",
            "harness::agy",
            "harness::pi",
            "harness::opencode",
        }
    if head in {"/peers", "/agents", "/collab", "/reasoning", "/thinking", "/pkg", "/login", "/local", "/worker", "/hpc"}:
        return len(parts) == 1
    return False


# ---------------------------------------------------------------------------
# Pi-Style Split-Pane Interactive TUI:
#   - Dedicated bordered bottom input box (always live during reasoning!)
#   - Anytime mid-reasoning steering (`Enter` while agent is working)
#   - Clickable gray procedure boxes (click or `Ctrl+O` to collapse/expand)
# ---------------------------------------------------------------------------


@dataclass
class _TranscriptBlock:
    kind: str  # "banner" | "user" | "procedure" | "assistant" | "system"
    block_id: int = 0
    raw_text: str = ""
    rendered_ansi: str = ""
    thinking_text: str = ""
    tool_steps: list[str] = field(default_factory=list)
    collapsed: bool = False
    is_steered: bool = False
    dirty: bool = True

    def summary_label(self) -> str:
        parts: list[str] = []
        t_len = len(self.thinking_text.strip())
        if t_len > 0:
            t_lines = len(self.thinking_text.strip().splitlines())
            parts.append(f"reasoning ({t_lines} ln)")
        if self.tool_steps:
            parts.append(f"{len(self.tool_steps)} step(s)")
        return " + ".join(parts) if parts else "procedure"


def _render_markdown_to_ansi(markdown_text: str) -> str:
    buf = io.StringIO()
    styler = StreamingMarkdownStyler(buf, use_color=True)
    styler.write_text_delta(markdown_text)
    styler.finish()
    return buf.getvalue().rstrip("\n")


async def _run_split_pane_scientific_tui(
    runtime: HarnessRuntime,
    *,
    initial_prompt: str | None = None,
) -> int:
    """Run FermiLink's Pi-style split-pane TUI with dedicated input box, live steering & clickable procedure boxes."""
    from prompt_toolkit.application import Application, in_terminal
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.formatted_text import ANSI, to_formatted_text
    from prompt_toolkit.history import InMemoryHistory
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import (
        BufferControl,
        CompletionsMenu,
        Float,
        FloatContainer,
        FormattedTextControl,
        HSplit,
        Layout,
        VSplit,
        Window,
    )
    from prompt_toolkit.mouse_events import MouseEventType
    from prompt_toolkit.styles import Style

    ctrl_z_quits = os.getenv("FERMILINK_CTRL_Z_QUIT", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }

    blocks: list[_TranscriptBlock] = []
    proc_seq = 0
    scroll_state = {"auto_follow": True, "cursor_line": 0, "total_lines": 1}
    app_ref: list[Application[Any] | None] = [None]
    active_turn_task: asyncio.Task[None] | None = None
    command_queue: asyncio.Queue[str] = asyncio.Queue()
    status_state = {"busy": False, "label": ""}

    def _refresh_banner_block() -> _TranscriptBlock:
        peer_note, pkg_note = _format_peers_and_pkg_summary(runtime)
        banner_ansi = format_welcome_banner_text(
            version=__version__,
            master_label=_format_master_banner_label(runtime),
            effort=runtime.config.reasoning_effort,
            peers_summary=peer_note,
            pkg_summary=pkg_note,
            warning=_check_master_readiness(runtime),
            show_tuning_guide=True,
            use_color=True,
        )
        return _TranscriptBlock(
            kind="banner",
            raw_text=banner_ansi,
            rendered_ansi=banner_ansi,
            dirty=False,
        )

    blocks.append(_refresh_banner_block())

    def _invalidate() -> None:
        if app_ref[0] is not None:
            app_ref[0].invalidate()

    def _visible_line_range() -> tuple[int, int] | None:
        """First and last transcript lines currently on screen, if the pane has been drawn."""
        info = transcript_window.render_info
        if info is None:
            return None
        try:
            return info.first_visible_line(), info.last_visible_line()
        except (IndexError, KeyError, ValueError):
            return None

    def _scroll_by(delta: int) -> None:
        total = max(1, scroll_state["total_lines"])
        cur = (
            total - 1
            if scroll_state["auto_follow"]
            else scroll_state["cursor_line"]
        )
        # The pane follows an invisible cursor line. Start from the edge of what is visible in
        # the scroll direction, so the view moves on the first key press or wheel tick instead
        # of only after the cursor has crossed the whole pane.
        visible = _visible_line_range()
        if visible is not None:
            first, last = visible
            cur = min(cur, first) if delta < 0 else max(cur, last)
        nxt = max(0, min(total - 1, cur + delta))
        scroll_state["cursor_line"] = nxt
        scroll_state["auto_follow"] = nxt >= total - 2
        _invalidate()

    def _scroll_page(direction: int) -> None:
        """Scroll by most of a screenful (`direction` is -1 for up, +1 for down)."""
        info = transcript_window.render_info
        height = info.window_height if info is not None else 14
        _scroll_by(direction * max(4, height - 2))

    def _scroll_handler(mouse_event) -> object:
        if mouse_event.event_type == MouseEventType.SCROLL_UP:
            _scroll_by(-4)
            return None
        if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
            _scroll_by(4)
            return None
        return NotImplemented

    def _make_proc_mouse_handler(blk: _TranscriptBlock):
        def _handler(mouse_event) -> object:
            if mouse_event.event_type == MouseEventType.MOUSE_UP:
                blk.collapsed = not blk.collapsed
                _invalidate()
                return None
            return _scroll_handler(mouse_event)

        return _handler

    def _append_fragments_with_handler(
        target: list[Any], ansi_str: str, handler: Callable[[Any], object]
    ) -> None:
        for frag in to_formatted_text(ANSI(ansi_str)):
            style_str, txt = frag[0], frag[1]
            target.append((style_str, txt, handler))

    def _build_transcript_fragments() -> list[Any]:
        frags: list[Any] = []
        width = max(56, min(104, terminal_width() - 4))

        for blk in blocks:
            if blk.kind == "banner":
                _append_fragments_with_handler(frags, blk.rendered_ansi + "\n\n", _scroll_handler)

            elif blk.kind == "user":
                badge = "⚡ Steer ❯" if blk.is_steered else "fermilink❯"
                style = "class:steer-prompt" if blk.is_steered else "class:user-prompt"
                frags.append(("class:user-rule", "  " + ("┄" * min(72, width)) + "\n", _scroll_handler))
                frags.append((style, f"  {badge} ", _scroll_handler))
                frags.append(("class:user-text", blk.raw_text.strip() + "\n\n", _scroll_handler))

            elif blk.kind == "procedure":
                if not runtime.config.show_thinking and not blk.tool_steps:
                    continue
                p_handler = _make_proc_mouse_handler(blk)
                arrow = "▸" if blk.collapsed else "▾"
                action_hint = "click or Ctrl+O to expand" if blk.collapsed else "click or Ctrl+O to hide"
                summary = blk.summary_label()
                head_core = f"─ {arrow} 💭 Procedure #{blk.block_id}: {summary}  [{action_hint}] "
                pad_len = max(2, width - len(head_core) - 4)
                top_bar = f"  ╭{head_core}{'─' * pad_len}╮\n"
                frags.append(("class:proc-header", top_bar, p_handler))

                if not blk.collapsed:
                    if runtime.config.show_thinking and blk.thinking_text.strip():
                        for tline in blk.thinking_text.strip().splitlines():
                            frags.append(("class:proc-border", "  │ ", p_handler))
                            frags.append(("class:proc-thinking", tline + "\n", p_handler))
                    for sline in blk.tool_steps:
                        frags.append(("class:proc-border", "  │ ", p_handler))
                        frags.append(("class:proc-tool", sline + "\n", p_handler))
                    bot_bar = f"  ╰{'─' * (len(head_core) + pad_len)}╯\n"
                    frags.append(("class:proc-border", bot_bar, p_handler))
                frags.append(("", "\n", _scroll_handler))

            elif blk.kind == "assistant":
                if not blk.raw_text.strip():
                    continue
                if blk.dirty:
                    blk.rendered_ansi = _render_markdown_to_ansi(blk.raw_text)
                    blk.dirty = False
                _append_fragments_with_handler(
                    frags, blk.rendered_ansi + "\n\n", _scroll_handler
                )

            elif blk.kind == "system":
                if blk.raw_text.strip():
                    _append_fragments_with_handler(
                        frags, blk.raw_text.rstrip() + "\n\n", _scroll_handler
                    )

        total_newlines = sum(t[1].count("\n") for t in frags)
        scroll_state["total_lines"] = max(1, total_newlines + 1)
        if scroll_state["auto_follow"]:
            scroll_state["cursor_line"] = max(0, scroll_state["total_lines"] - 1)
        else:
            scroll_state["cursor_line"] = min(
                scroll_state["cursor_line"],
                max(0, scroll_state["total_lines"] - 1),
            )
        return frags

    def _get_transcript_cursor() -> Point:
        return Point(x=0, y=max(0, scroll_state["cursor_line"]))

    def _apply_fold_action(mode: str) -> None:
        proc_blocks = [b for b in blocks if b.kind == "procedure"]
        if not proc_blocks:
            return
        if mode == "fold_all":
            target = True
        elif mode == "fold_open":
            target = False
        else:
            target = any(not b.collapsed for b in proc_blocks)
        for b in proc_blocks:
            b.collapsed = target
        _invalidate()

    input_history = InMemoryHistory()
    input_buffer = Buffer(
        completer=_build_harness_completer(runtime),
        complete_while_typing=True,
        history=input_history,
        multiline=False,
    )

    def _status_strip_fragments() -> list[Any]:
        w = max(56, terminal_width() - 2)
        if status_state["busy"]:
            lbl = status_state["label"] or f"Reasoning [{runtime.config.master.display_label}]..."
            hint = "  (type below & press Enter anytime to steer • Ctrl+C abort • click gray box to fold)"
            text = f"  (=◕‿◕=) ⚛ {lbl}{hint}"
            return [("class:status-busy", text[:w])]
        scroll_hint = (
            ""
            if scroll_state["auto_follow"]
            else " • [Scrolled up — PgDn to follow]"
        )
        return [
            (
                "class:status-idle",
                f"  Ready • click any gray Procedure box (or Ctrl+O) to hide/show{scroll_hint}"[:w],
            )
        ]

    def _input_top_border() -> list[Any]:
        # Corners add 2 columns; the input row below spans the full terminal width.
        w = max(56, terminal_width() - 2)
        title = (
            "─ ⚡ Steer Input (agent active — Enter to steer reasoning now) "
            if status_state["busy"]
            else "─ Input (Enter: send • / commands • @file • Shift+Tab: reasoning) "
        )
        fill = "─" * max(2, w - len(title))
        style = "class:box-steer" if status_state["busy"] else "class:box-border"
        return [(style, f"╭{title}{fill}╮")]

    def _input_bottom_border() -> list[Any]:
        w = max(56, terminal_width() - 2)
        style = "class:box-steer" if status_state["busy"] else "class:box-border"
        return [(style, f"╰{'─' * w}╯")]

    def _footer_fragments() -> list[Any]:
        w = max(60, terminal_width() - 2)
        l1, l2 = runtime.format_footer_lines(width=w)
        return [("class:footer", f" {l1}\n {l2}")]

    transcript_window = Window(
        content=FormattedTextControl(
            _build_transcript_fragments,
            get_cursor_position=_get_transcript_cursor,
            show_cursor=False,
            focusable=False,
        ),
        wrap_lines=True,
    )

    input_window = Window(
        content=BufferControl(buffer=input_buffer),
        height=1,
        wrap_lines=True,
    )

    prompt_prefix_col = VSplit(
        [
            Window(
                content=FormattedTextControl(
                    lambda: [
                        (
                            "class:box-steer" if status_state["busy"] else "class:box-border",
                            "│ ",
                        ),
                        (
                            "class:steer-prompt" if status_state["busy"] else "class:input-prompt",
                            "steer❯ " if status_state["busy"] else "fermilink❯ ",
                        ),
                    ]
                ),
                width=13,
                height=1,
            ),
            input_window,
            Window(
                content=FormattedTextControl(
                    lambda: [
                        (
                            "class:box-steer" if status_state["busy"] else "class:box-border",
                            " │",
                        )
                    ]
                ),
                width=2,
                height=1,
            ),
        ]
    )

    root_container = FloatContainer(
        content=HSplit(
            [
                transcript_window,
                Window(
                    content=FormattedTextControl(_status_strip_fragments),
                    height=1,
                ),
                Window(
                    content=FormattedTextControl(_input_top_border),
                    height=1,
                ),
                prompt_prefix_col,
                Window(
                    content=FormattedTextControl(_input_bottom_border),
                    height=1,
                ),
                Window(
                    content=FormattedTextControl(_footer_fragments),
                    height=2,
                ),
            ]
        ),
        floats=[
            Float(
                xcursor=True,
                ycursor=True,
                content=CompletionsMenu(max_height=10, scroll_offset=1),
            )
        ],
    )

    kb = KeyBindings()

    @kb.add("enter")
    def _on_enter(event) -> None:
        raw = input_buffer.text
        stripped = _normalize_accidental_cli_flags(raw.strip())
        input_buffer.reset(append_to_history=bool(stripped))
        if not stripped:
            return

        # Anytime controls while an agent turn is actively reasoning/running!
        if active_turn_task is not None and not active_turn_task.done():
            low = stripped.lower()
            if low.startswith("/fold"):
                parts = low.split()
                sub = parts[1] if len(parts) > 1 else "toggle"
                _apply_fold_action(
                    "fold_all"
                    if sub in {"all", "hide", "collapse"}
                    else ("fold_open" if sub in {"open", "show", "expand"} else "fold_toggle")
                )
                return
            if low in {"/abort", "/stop", "/cancel"}:
                runtime.request_abort()
                blocks.append(
                    _TranscriptBlock(kind="system", raw_text="  [Aborting active turn...]")
                )
                scroll_state["auto_follow"] = True
                _invalidate()
                return
            if low in {"/quit", "/exit"}:
                runtime.request_abort()
                event.app.exit(result=0)
                return

            # Live mid-reasoning user steering!
            blocks.append(
                _TranscriptBlock(kind="user", raw_text=stripped, is_steered=True)
            )
            scroll_state["auto_follow"] = True
            interrupted = runtime.steer_active_turn(stripped)
            status_state["label"] = (
                f"Incorporating live steering [{runtime.config.master.display_label}]..."
                if interrupted
                else f"Steering queued for next step [{runtime.config.master.display_label}]..."
            )
            _invalidate()
            return

        scroll_state["auto_follow"] = True
        command_queue.put_nowait(stripped)

    @kb.add("c-o")
    @kb.add("c-t")
    def _toggle_procedure_boxes(_event) -> None:
        _apply_fold_action("fold_toggle")

    @kb.add("s-tab")
    def _cycle_reasoning_level(_event) -> None:
        idx = SUPPORTED_REASONING_LEVELS.index(runtime.config.reasoning_effort)
        runtime.config.reasoning_effort = SUPPORTED_REASONING_LEVELS[
            (idx + 1) % len(SUPPORTED_REASONING_LEVELS)
        ]
        runtime.persist_config()
        blocks[0] = _refresh_banner_block()
        _invalidate()

    @kb.add("c-l")
    def _shortcut_model_picker(_event) -> None:
        if active_turn_task is None or active_turn_task.done():
            command_queue.put_nowait("/model")

    @kb.add("pageup")
    def _page_up(_event) -> None:
        _scroll_page(-1)

    @kb.add("pagedown")
    def _page_down(_event) -> None:
        _scroll_page(1)

    @kb.add("c-c")
    def _ctrl_c(event) -> None:
        if active_turn_task is not None and not active_turn_task.done():
            runtime.request_abort()
            blocks.append(_TranscriptBlock(kind="system", raw_text="  [Interrupted]"))
            _invalidate()
        elif input_buffer.text:
            input_buffer.reset()
        else:
            event.app.exit(result=0)

    @kb.add("c-d")
    def _ctrl_d(event) -> None:
        if not input_buffer.text:
            runtime.request_abort()
            event.app.exit(result=0)

    @kb.add("c-z")
    def _ctrl_z(event) -> None:
        if ctrl_z_quits or os.name == "nt":
            runtime.request_abort()
            event.app.exit(result=0)
        else:
            event.app.suspend_to_background()

    style = Style.from_dict(
        {
            "user-rule": "#444c56",
            "user-prompt": "bold #39c5cf",
            "steer-prompt": "bold #f0b72f",
            "user-text": "bold #e6edf3",
            "proc-header": "#8b949e bg:#1c2128",
            "proc-border": "#6e7681",
            "proc-thinking": "italic #8b949e",
            "proc-tool": "#7d8590",
            "status-busy": "bold #58a6ff",
            "status-idle": "#6e7681",
            "box-border": "#3fb950",
            "box-steer": "#d29922",
            "input-prompt": "bold #39c5cf",
            "footer": "#8b949e",
        }
    )

    app: Application[int] = Application(
        layout=Layout(root_container, focused_element=input_window),
        key_bindings=kb,
        style=style,
        mouse_support=True,
        full_screen=True,
    )
    app_ref[0] = app

    async def _run_turn_into_transcript(
        prompt_text: str,
        *,
        show_user_bubble: bool = True,
        model_override: ModelSpec | None = None,
        reasoning_effort_override: str | None = None,
    ) -> None:
        active_label = (model_override or runtime.config.master).display_label
        if show_user_bubble:
            blocks.append(_TranscriptBlock(kind="user", raw_text=prompt_text))
        scroll_state["auto_follow"] = True
        status_state["busy"] = True
        status_state["label"] = f"Reasoning [{active_label}]..."

        cur_proc: _TranscriptBlock | None = None
        cur_asst: _TranscriptBlock | None = None

        def _ensure_proc() -> _TranscriptBlock:
            nonlocal cur_proc, cur_asst, proc_seq
            if cur_proc is None:
                proc_seq += 1
                cur_proc = _TranscriptBlock(kind="procedure", block_id=proc_seq)
                blocks.append(cur_proc)
                cur_asst = None
            return cur_proc

        def _on_stream_event(ev: StreamEvent) -> None:
            nonlocal cur_proc, cur_asst
            if ev.kind == "thinking_delta" and ev.text:
                p = _ensure_proc()
                p.thinking_text += ev.text
                status_state["label"] = f"Reasoning [{active_label}]..."
                _invalidate()
            elif ev.kind == "tool_call" and ev.tool_call is not None:
                p = _ensure_proc()
                line = _format_tool_call_one_line(ev.tool_call)
                p.tool_steps.append(line)
                status_state["label"] = f"Running {ev.tool_call.name}..."
                _invalidate()
            elif ev.kind == "tool_output" and ev.text:
                p = _ensure_proc()
                lines = ev.text.strip().splitlines()
                for ln in lines[:4]:
                    p.tool_steps.append(f"  {ln[:116]}")
                if len(lines) > 4:
                    p.tool_steps.append(f"  … (+{len(lines) - 4} lines)")
                _invalidate()
            elif ev.kind == "text_delta" and ev.text:
                if cur_asst is None:
                    cur_asst = _TranscriptBlock(kind="assistant", raw_text="")
                    blocks.append(cur_asst)
                    cur_proc = None
                cur_asst.raw_text += ev.text
                cur_asst.dirty = True
                status_state["label"] = f"Responding [{active_label}]..."
                _invalidate()
            elif ev.kind == "status" and ev.text:
                status_state["label"] = ev.text
                _invalidate()
            elif ev.kind == "notice" and ev.text:
                blocks.append(
                    _TranscriptBlock(
                        kind="system", raw_text=f"\033[33m  ! {ev.text}\033[0m"
                    )
                )
                # Later output starts new blocks below the notice.
                cur_proc = None
                cur_asst = None
                _invalidate()
            elif ev.kind == "error" and ev.text:
                blocks.append(
                    _TranscriptBlock(
                        kind="system",
                        raw_text=f"\033[1;38;5;203mError: {ev.text}\033[0m",
                    )
                )
                _invalidate()

        try:
            await runtime.run_user_turn(
                prompt_text,
                on_event=_on_stream_event,
                model_override=model_override,
                reasoning_effort_override=reasoning_effort_override,
            )
        except BackendError as exc:
            blocks.append(
                _TranscriptBlock(
                    kind="system",
                    raw_text=f"\033[1;38;5;203mError: {exc}\033[0m",
                )
            )
        except Exception as exc:  # noqa: BLE001 - report and keep the session usable
            blocks.append(
                _TranscriptBlock(
                    kind="system",
                    raw_text=(
                        f"\033[1;38;5;203mError: the turn failed unexpectedly "
                        f"({type(exc).__name__}: {exc}). The session is still usable.\033[0m"
                    ),
                )
            )
        finally:
            status_state["busy"] = False
            status_state["label"] = ""
            _invalidate()

    async def _dispatcher_loop() -> None:
        nonlocal active_turn_task
        if initial_prompt:
            command_queue.put_nowait(_normalize_accidental_cli_flags(initial_prompt.strip()))

        async def _dispatch_one(cmd_line: str) -> bool:
            """Handle one queued input line; return True when the app should stop."""
            nonlocal active_turn_task
            if cmd_line.startswith("!"):
                blocks.append(_TranscriptBlock(kind="user", raw_text=cmd_line))
                out = await asyncio.to_thread(
                    _execute_user_shell_escape, cmd_line, runtime=runtime
                )
                if out:
                    blocks.append(_TranscriptBlock(kind="system", raw_text=out))
                _invalidate()
                return False

            if cmd_line.startswith("/"):
                emitted: list[str] = []
                try:
                    if _slash_command_uses_raw_tty_picker(cmd_line):
                        async with in_terminal():
                            res = await dispatch_slash_command(
                                cmd_line, runtime=runtime, emit=emitted.append
                            )
                    else:
                        res = await dispatch_slash_command(
                            cmd_line, runtime=runtime, emit=emitted.append
                        )
                except HarnessQuitRequested:
                    app.exit(result=0)
                    return True

                blocks[0] = _refresh_banner_block()
                if res.ui_action and res.ui_action.startswith("fold_"):
                    _apply_fold_action(res.ui_action)
                if emitted:
                    blocks.append(
                        _TranscriptBlock(kind="system", raw_text="\n".join(emitted))
                    )
                _invalidate()

                if res.should_exit:
                    app.exit(result=0)
                    return True
                if res.followup_master_prompt:
                    active_turn_task = asyncio.create_task(
                        _run_turn_into_transcript(
                            res.followup_master_prompt,
                            show_user_bubble=False,
                            model_override=res.followup_model_override,
                            reasoning_effort_override=res.followup_effort_override,
                        )
                    )
                    await active_turn_task
                    active_turn_task = None
                    if res.post_turn_hook is not None:
                        audit_emitted: list[str] = []
                        remediation_prompt = await res.post_turn_hook(
                            audit_emitted.append
                        )
                        if audit_emitted:
                            blocks.append(
                                _TranscriptBlock(
                                    kind="system", raw_text="\n".join(audit_emitted)
                                )
                            )
                            _invalidate()
                        if remediation_prompt:
                            active_turn_task = asyncio.create_task(
                                _run_turn_into_transcript(
                                    remediation_prompt, show_user_bubble=False
                                )
                            )
                            await active_turn_task
                            active_turn_task = None
                return False

            active_turn_task = asyncio.create_task(
                _run_turn_into_transcript(cmd_line, show_user_bubble=True)
            )
            await active_turn_task
            active_turn_task = None
            return False

        while True:
            cmd_line = await command_queue.get()
            if not cmd_line:
                continue
            try:
                if await _dispatch_one(cmd_line):
                    return
            except asyncio.CancelledError:
                raise
            except HarnessQuitRequested:
                app.exit(result=0)
                return
            except Exception as exc:  # noqa: BLE001 - never let one failure freeze the session
                active_turn_task = None
                status_state["busy"] = False
                status_state["label"] = ""
                blocks.append(
                    _TranscriptBlock(
                        kind="system",
                        raw_text=(
                            f"\033[1;38;5;203mError: `{cmd_line.split()[0][:40]}` failed "
                            f"({type(exc).__name__}: {exc}). The session is still usable.\033[0m"
                        ),
                    )
                )
                _invalidate()

    dispatch_task = asyncio.create_task(_dispatcher_loop())
    try:
        rc = await app.run_async()
        return int(rc or 0)
    except (EOFError, HarnessQuitRequested):
        return 0
    finally:
        dispatch_task.cancel()
        if active_turn_task is not None and not active_turn_task.done():
            runtime.request_abort()
            active_turn_task.cancel()


async def _execute_agent_turn_with_sigint(
    runtime: HarnessRuntime,
    prompt_text: str,
    *,
    use_color: bool,
    ctrl_z_state: dict[str, bool] | None = None,
    model_override: ModelSpec | None = None,
    reasoning_effort_override: str | None = None,
) -> int:
    active_label = (model_override or runtime.config.master).display_label
    animator = FermiCartoonAnimator(
        enabled=runtime.config.animations,
        use_color=use_color,
    )
    renderer = TerminalStreamRenderer(
        show_thinking=runtime.config.show_thinking,
        use_color=use_color,
        animator=animator,
        master_label=active_label,
    )
    loop = asyncio.get_running_loop()
    prev_handler = None
    installed_sig = False

    def _on_sigint() -> None:
        runtime.request_abort()

    if os.name != "nt":
        try:
            loop.add_signal_handler(signal.SIGINT, _on_sigint)
            installed_sig = True
        except (NotImplementedError, RuntimeError):
            installed_sig = False
    if not installed_sig:
        prev_handler = signal.getsignal(signal.SIGINT)

        def _sync_sigint(_signum, _frame) -> None:
            runtime.request_abort()

        try:
            signal.signal(signal.SIGINT, _sync_sigint)
        except ValueError:
            prev_handler = None

    animator.start("thinking", f"Reasoning [{active_label}]")
    try:
        await runtime.run_user_turn(
            prompt_text,
            on_event=renderer.handle_event,
            model_override=model_override,
            reasoning_effort_override=reasoning_effort_override,
        )
        await animator.stop()
        renderer.finish()
        if ctrl_z_state and ctrl_z_state.get("quit"):
            raise HarnessQuitRequested()
        return 0
    except BackendError as exc:
        await animator.stop()
        if ctrl_z_state and ctrl_z_state.get("quit"):
            raise HarnessQuitRequested()
        renderer.handle_event(StreamEvent(kind="error", text=str(exc)))
        renderer.finish()
        return 1
    except KeyboardInterrupt:
        runtime.request_abort()
        await animator.stop()
        renderer.finish()
        print("\n[Interrupted]")
        return 130
    except HarnessQuitRequested:
        raise
    except Exception as exc:  # noqa: BLE001 - a clear message and exit code, not a traceback
        await animator.stop()
        renderer.handle_event(
            StreamEvent(
                kind="error",
                text=f"the turn failed unexpectedly ({type(exc).__name__}: {exc})",
            )
        )
        renderer.finish()
        return 1
    finally:
        await animator.stop()
        if installed_sig:
            try:
                loop.remove_signal_handler(signal.SIGINT)
            except (NotImplementedError, RuntimeError):
                pass
        elif prev_handler is not None:
            try:
                signal.signal(signal.SIGINT, prev_handler)
            except ValueError:
                pass


async def run_interactive_harness_async(
    runtime: HarnessRuntime,
    *,
    initial_prompt: str | None = None,
    one_shot: bool = False,
    tui_mode: str | None = None,
) -> int:
    """Main interactive scientific TUI loop (or single-shot `-p` execution)."""
    use_color = use_ansi_colors()

    if one_shot and initial_prompt is not None:
        stripped_once = initial_prompt.strip()
        if stripped_once.startswith("/"):
            res = await dispatch_slash_command(
                stripped_once,
                runtime=runtime,
                emit=lambda msg: print(msg),
            )
            if res.should_exit or not res.followup_master_prompt:
                _print_compact_turn_footer(runtime, use_color=use_color)
                return 0
            rc = await _execute_agent_turn_with_sigint(
                runtime,
                res.followup_master_prompt,
                use_color=use_color,
                model_override=res.followup_model_override,
                reasoning_effort_override=res.followup_effort_override,
            )
            if rc == 0 and res.post_turn_hook is not None:
                remediation_prompt = await res.post_turn_hook(lambda msg: print(msg))
                if remediation_prompt:
                    rc = await _execute_agent_turn_with_sigint(
                        runtime,
                        remediation_prompt,
                        use_color=use_color,
                    )
            _print_compact_turn_footer(runtime, use_color=use_color)
            return rc
        if stripped_once.startswith("!"):
            _run_user_shell_escape(stripped_once, runtime=runtime)
            _print_compact_turn_footer(runtime, use_color=use_color)
            return 0
        rc = await _execute_agent_turn_with_sigint(
            runtime,
            initial_prompt,
            use_color=use_color,
        )
        _print_compact_turn_footer(runtime, use_color=use_color)
        return rc

    resolved_mode = (
        tui_mode
        or os.getenv("FERMILINK_TUI_MODE", "").strip().lower()
        or ("fullscreen" if is_real_tty() else "inline")
    )
    if resolved_mode == "fullscreen" and is_real_tty():
        try:
            return await _run_split_pane_scientific_tui(
                runtime, initial_prompt=initial_prompt
            )
        except Exception:
            # Fall back gracefully to inline mode on minimal/dumb terminals
            pass

    # Inline / piped stream mode
    ctrl_z_quits = os.getenv("FERMILINK_CTRL_Z_QUIT", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    ctrl_z_state = {"quit": False}
    loop = asyncio.get_running_loop()
    has_sigtstp = os.name != "nt" and hasattr(signal, "SIGTSTP")
    installed_tstp = False
    prev_tstp = None

    if has_sigtstp and ctrl_z_quits:
        sigtstp = getattr(signal, "SIGTSTP")

        def _on_sigtstp() -> None:
            ctrl_z_state["quit"] = True
            runtime.request_abort()

        try:
            loop.add_signal_handler(sigtstp, _on_sigtstp)
            installed_tstp = True
        except (NotImplementedError, RuntimeError):
            installed_tstp = False

        if not installed_tstp:
            prev_tstp = signal.getsignal(sigtstp)

            def _sync_sigtstp(_signum, _frame) -> None:
                ctrl_z_state["quit"] = True
                runtime.request_abort()
                raise HarnessQuitRequested()

            try:
                signal.signal(sigtstp, _sync_sigtstp)
            except ValueError:
                prev_tstp = None

    try:
        peer_note, pkg_note = _format_peers_and_pkg_summary(runtime)
        render_welcome_banner(
            version=__version__,
            master_label=_format_master_banner_label(runtime),
            effort=runtime.config.reasoning_effort,
            peers_summary=peer_note,
            pkg_summary=pkg_note,
            warning=_check_master_readiness(runtime),
            animate=runtime.config.animations,
            use_color=use_color,
        )

        if initial_prompt:
            await _execute_agent_turn_with_sigint(
                runtime,
                initial_prompt,
                use_color=use_color,
                ctrl_z_state=ctrl_z_state,
            )

        pt_reader_async = _build_async_prompt_toolkit_reader(runtime)
        using_pt_toolbar = pt_reader_async is not None

        while True:
            if ctrl_z_state["quit"]:
                print()
                return 0
            try:
                if pt_reader_async is not None:
                    raw_line = await pt_reader_async()
                else:
                    prompt_str = (
                        "\033[1;36mfermilink❯\033[0m " if use_color else "fermilink> "
                    )
                    raw_line = builtins.input(prompt_str)
            except (EOFError, HarnessQuitRequested):
                print()
                return 0
            except KeyboardInterrupt:
                print()
                continue

            if ctrl_z_state["quit"] or raw_line == "\x1a":
                print()
                return 0

            stripped = _normalize_accidental_cli_flags(raw_line.strip())
            if not stripped:
                continue

            if stripped.startswith("!"):
                _run_user_shell_escape(stripped, runtime=runtime)
                if not using_pt_toolbar:
                    _print_compact_turn_footer(runtime, use_color=use_color)
                continue

            if stripped.startswith("/"):
                try:
                    res = await dispatch_slash_command(
                        stripped,
                        runtime=runtime,
                        emit=lambda msg: print(msg),
                    )
                except HarnessQuitRequested:
                    print()
                    return 0
                if res.should_exit or ctrl_z_state["quit"]:
                    return 0
                if res.followup_master_prompt:
                    print()
                    try:
                        rc_follow = await _execute_agent_turn_with_sigint(
                            runtime,
                            res.followup_master_prompt,
                            use_color=use_color,
                            ctrl_z_state=ctrl_z_state,
                            model_override=res.followup_model_override,
                            reasoning_effort_override=res.followup_effort_override,
                        )
                        if (
                            rc_follow == 0
                            and not ctrl_z_state["quit"]
                            and res.post_turn_hook is not None
                        ):
                            remediation_prompt = await res.post_turn_hook(
                                lambda msg: print(msg)
                            )
                            if remediation_prompt and not ctrl_z_state["quit"]:
                                print()
                                await _execute_agent_turn_with_sigint(
                                    runtime,
                                    remediation_prompt,
                                    use_color=use_color,
                                    ctrl_z_state=ctrl_z_state,
                                )
                    except HarnessQuitRequested:
                        print()
                        return 0
                    if not using_pt_toolbar:
                        _print_compact_turn_footer(runtime, use_color=use_color)
                continue

            try:
                await _execute_agent_turn_with_sigint(
                    runtime,
                    stripped,
                    use_color=use_color,
                    ctrl_z_state=ctrl_z_state,
                )
            except HarnessQuitRequested:
                print()
                return 0
            if not using_pt_toolbar:
                _print_compact_turn_footer(runtime, use_color=use_color)
    finally:
        if has_sigtstp:
            sigtstp = getattr(signal, "SIGTSTP")
            if installed_tstp:
                try:
                    loop.remove_signal_handler(sigtstp)
                except (NotImplementedError, RuntimeError):
                    pass
            elif prev_tstp is not None:
                try:
                    signal.signal(sigtstp, prev_tstp)
                except ValueError:
                    pass


HARNESS_ROOT_FLAGS = {
    "-c",
    "--continue",
    "-m",
    "--model",
    "--worker",
    "-p",
    "--prompt",
    "--peers",
    "--pkg",
    "--hpc",
    "--memory",
    "--collab",
    "--reasoning",
    "--thinking",
    "--turn-budget",
    "--tui-mode",
    "--no-anim",
    "--harness-help",
    "--setup",
    "--status",
}


def build_harness_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fermilink",
        description="FermiLink minimal interactive scientific agent harness.",
    )
    parser.add_argument(
        "-c",
        "--continue",
        dest="continue_session",
        action="store_true",
        help="Resume the most recent session in the current directory.",
    )
    parser.add_argument(
        "-m",
        "--model",
        type=str,
        default=None,
        help="Master model spec (e.g. `harness::codex`, `harness::claude`, `harness::agy`, `local/qwen2.5-coder:32b`).",
    )
    parser.add_argument(
        "--peers",
        type=str,
        default=None,
        help="Comma-separated concurrent peer model specs for multi-provider collaboration.",
    )
    parser.add_argument(
        "--worker",
        type=str,
        default=None,
        help="Optional worker model spec for Stage-2 implementation in `sandwich` collaboration mode (`auto`, `<spec>`, or `off`).",
    )
    parser.add_argument(
        "--pkg",
        type=str,
        default=None,
        help="Comma-separated scientific packages to ground reasoning (e.g. `pyscf,maxwelllink`), or `off`.",
    )
    parser.add_argument(
        "--hpc",
        type=str,
        default=None,
        help="SLURM/HPC profile (`auto`, `<partition> [sbatch_flags...]`, saved profile name, file path, or `off`).",
    )
    parser.add_argument(
        "--memory",
        type=str,
        default=None,
        help="Job research memory in `~/.fermilink` (`init`, `session`, `workspace`, custom `.md` path, or `off`).",
    )
    parser.add_argument(
        "--collab",
        type=str,
        choices=list(SUPPORTED_COLLAB_MODES),
        default=None,
        help="Multi-agent collaboration policy (`off`, `coexplore`, `consult`, `audit`, `compete`, `sandwich`).",
    )
    parser.add_argument(
        "--turn-budget",
        dest="turn_budget",
        type=int,
        default=None,
        help="Per-turn wall-clock budget in seconds (triggers 75%% wrap-up checkpoint before hard timeout; 0=off).",
    )
    parser.add_argument(
        "--reasoning",
        "--thinking",
        dest="reasoning",
        type=str,
        choices=list(SUPPORTED_REASONING_LEVELS),
        default=None,
        help="Reasoning effort level (`off`, `low`, `medium`, `high`, `xhigh`).",
    )
    parser.add_argument(
        "--tui-mode",
        dest="tui_mode",
        choices=["fullscreen", "inline"],
        default=None,
        help="Terminal UI mode (`fullscreen` split-pane with clickable boxes, or `inline`).",
    )
    parser.add_argument(
        "-p",
        "--prompt",
        type=str,
        default=None,
        help="Run a single non-interactive prompt (or `/` slash command) through the scientific harness and exit.",
    )
    parser.add_argument(
        "--no-anim",
        action="store_true",
        help="Disable cartoon and spinner animations for this session.",
    )
    parser.add_argument(
        "--harness-help",
        action="store_true",
        help="Print interactive scientific agent harness options and exit.",
    )
    parser.add_argument(
        "--setup",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    return parser


def run_harness_cli(argv: list[str] | None = None) -> int:
    """Entrypoint for default bare `fermilink` and harness-specific flags."""
    parser = build_harness_arg_parser()
    args = parser.parse_args(argv or [])

    if args.harness_help:
        print(parser.format_help(), end="")
        return 0

    if args.setup:
        from fermilink.cli.zero_arg import _run_zero_arg_entrypoint

        return _run_zero_arg_entrypoint()

    if args.status:
        from fermilink.cli import zero_arg

        state = zero_arg._probe_zero_arg_state()
        zero_arg._print_zero_arg_status_summary(state, include_help_hint=True)
        return 0

    cwd = Path.cwd().resolve()
    config = load_harness_config()
    if args.model:
        config.master = parse_model_spec(args.model)
    if args.peers is not None:
        raw_peers = [p.strip() for p in args.peers.split(",") if p.strip()]
        config.peers = [parse_model_spec(p) for p in raw_peers]
    if args.worker is not None:
        w_clean = args.worker.strip()
        if w_clean.lower() in {"", "off", "none", "clear"}:
            config.worker = None
        elif w_clean.lower() != "auto":
            config.worker = parse_model_spec(w_clean)
            if not args.collab:
                config.collab_mode = "sandwich"
        elif not args.collab:
            config.collab_mode = "sandwich"
    if args.turn_budget is not None:
        config.turn_budget_sec = max(0, int(args.turn_budget))
    if args.pkg is not None:
        pkg_clean = args.pkg.strip()
        if pkg_clean.lower() in {"", "off", "none", "clear"}:
            config.pinned_packages = []
        else:
            config.pinned_packages = [
                p.strip() for p in pkg_clean.split(",") if p.strip()
            ]
    if args.collab:
        config.collab_mode = args.collab
    if args.reasoning:
        config.reasoning_effort = args.reasoning
    if args.no_anim:
        config.animations = False

    init_memory_on_boot = False
    if args.hpc is not None:
        from fermilink.harness.prompt import parse_inline_hpc_spec

        hpc_raw = args.hpc.strip()
        if hpc_raw.lower() in {"", "off", "none", "clear"}:
            config.hpc_profile = None
            config.hpc_profile_path = "off"
        else:
            cand_hpc = Path(hpc_raw).expanduser()
            res_hpc = cand_hpc if cand_hpc.is_absolute() else (cwd / cand_hpc).resolve()
            if res_hpc.is_file():
                config.hpc_profile = None
                config.hpc_profile_path = str(res_hpc)
            else:
                inline_hpc = parse_inline_hpc_spec(hpc_raw)
                config.hpc_profile = inline_hpc
                config.hpc_profile_path = hpc_raw

    if args.memory is not None:
        mem_raw = args.memory.strip()
        low_mem = mem_raw.lower()
        if low_mem in {"off", "none", "disable"}:
            config.memory_path = "off"
        elif low_mem == "init":
            config.memory_path = None
            init_memory_on_boot = True
        elif low_mem in {"session", "job"}:
            config.memory_path = "session"
            init_memory_on_boot = True
        elif low_mem in {"", "auto", "workspace", "default"}:
            config.memory_path = None
        else:
            config.memory_path = mem_raw
            init_memory_on_boot = True

    session = (
        HarnessSession.load_latest_or_create(cwd)
        if args.continue_session
        else HarnessSession.create_new(cwd)
    )
    runtime = HarnessRuntime(cwd=cwd, config=config, session=session)
    if init_memory_on_boot:
        runtime.initialize_memory_file()

    return asyncio.run(
        run_interactive_harness_async(
            runtime,
            initial_prompt=args.prompt,
            one_shot=(args.prompt is not None),
            tui_mode=args.tui_mode,
        )
    )
