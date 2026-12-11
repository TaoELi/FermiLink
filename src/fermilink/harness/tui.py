"""Interactive Pi-like terminal UI, scientific cartoon animations, Markdown styling, and status footer."""

from __future__ import annotations

import argparse
import asyncio
import builtins
import os
from pathlib import Path
import signal
import subprocess
import sys
from typing import Awaitable, Callable

from fermilink import __version__
from fermilink.harness.backends import BackendError
from fermilink.harness.commands import SLASH_COMMANDS, dispatch_slash_command
from fermilink.harness.config import (
    is_cli_harness_installed,
    load_harness_config,
    parse_model_spec,
    resolve_api_credentials,
)
from fermilink.harness.formatting import StreamingMarkdownStyler
from fermilink.harness.loop import HarnessRuntime
from fermilink.harness.session import HarnessSession
from fermilink.harness.types import (
    SUPPORTED_REASONING_LEVELS,
    ChatMessage,
    StreamEvent,
    ToolCallBlock,
)
from fermilink.harness.ui_widgets import (
    FermiCartoonAnimator,
    HarnessQuitRequested,
    is_real_tty,
    render_welcome_banner,
    terminal_width,
    use_ansi_colors,
)


class TerminalStreamRenderer:
    """ANSI renderer combining `StreamingMarkdownStyler` (gray thinking + syntax code) and cartoons."""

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
        preview_one_line = " ".join(preview.split())[:88]
        return (
            f"{self._c('1;38;5;78')}▸ {tc.name}{self._c('0')} "
            f"{self._c('38;5;117')}{preview_one_line}{self._c('0')}"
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
                self.animator.resume("thinking", f"Thinking [{self.master_label}]")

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
            "Run `/login` to enter an API key, or `/model` to select `harness::codex` / `harness::claude` / `harness::agy`."
        )
    return None


def _print_compact_turn_footer(runtime: HarnessRuntime, *, use_color: bool) -> None:
    """Compact single-line telemetry summary when `prompt_toolkit` pinned toolbar is inactive."""
    dim = "\033[38;5;242m" if use_color else ""
    rst = "\033[0m" if use_color else ""
    _l1, l2 = runtime.format_footer_lines(width=min(100, terminal_width()))
    compact = " ".join(l2.split())
    print(f"{dim}  ↳ {compact}{rst}")


def _run_user_shell_escape(
    raw_input: str,
    *,
    runtime: HarnessRuntime,
) -> None:
    silent_context = raw_input.startswith("!!")
    shell_cmd = raw_input[2:].strip() if silent_context else raw_input[1:].strip()
    if not shell_cmd:
        return
    completed = subprocess.run(
        shell_cmd,
        shell=True,
        cwd=str(runtime.cwd),
        text=True,
        capture_output=True,
        check=False,
    )
    combined = ((completed.stdout or "") + (completed.stderr or "")).strip()
    if combined:
        print(combined)
    if completed.returncode != 0:
        print(f"[Exit code {completed.returncode}]")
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


def _build_async_prompt_toolkit_reader(
    runtime: HarnessRuntime,
) -> Callable[[], Awaitable[str]] | None:
    """Build native async `prompt_toolkit` prompt with pinned bottom status bar & hotkeys."""
    if not is_real_tty():
        return None

    try:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.completion import Completer, Completion
        from prompt_toolkit.formatted_text import ANSI
        from prompt_toolkit.key_binding import KeyBindings
    except Exception:
        return None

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
                            display_meta=desc[:58],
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

    kb = KeyBindings()

    @kb.add("s-tab")
    def _cycle_thinking(event) -> None:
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

    @kb.add("c-z")
    def _quit_on_ctrl_z(event) -> None:
        event.app.exit(exception=HarnessQuitRequested())

    def _bottom_toolbar():
        width = max(60, terminal_width() - 2)
        l1, l2 = runtime.format_footer_lines(width=width)
        return ANSI(f"\033[2m{l1}\n{l2}\033[0m")

    try:
        pt_session: PromptSession[str] = PromptSession(
            completer=_HarnessCompleter(),
            bottom_toolbar=_bottom_toolbar,
            key_bindings=kb,
        )
    except Exception:
        return None

    async def _read_prompt_async() -> str:
        return await pt_session.prompt_async(ANSI("\033[1;36mfermilink❯\033[0m "))

    return _read_prompt_async


async def _execute_agent_turn_with_sigint(
    runtime: HarnessRuntime,
    prompt_text: str,
    *,
    use_color: bool,
    ctrl_z_state: dict[str, bool] | None = None,
) -> int:
    animator = FermiCartoonAnimator(
        enabled=runtime.config.animations,
        use_color=use_color,
    )
    renderer = TerminalStreamRenderer(
        show_thinking=runtime.config.show_thinking,
        use_color=use_color,
        animator=animator,
        master_label=runtime.config.master.display_label,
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

    animator.start("thinking", f"Thinking [{runtime.config.master.display_label}]")
    try:
        await runtime.run_user_turn(
            prompt_text,
            on_event=renderer.handle_event,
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


def _normalize_accidental_cli_flags(stripped: str) -> str:
    """Convert accidental `--model ...` typed at the interactive prompt into `/model ...`."""
    if stripped == "--model" or stripped.startswith("--model "):
        rest = stripped[len("--model") :].strip()
        return f"/model {rest}".strip()
    if stripped.startswith("--model="):
        rest = stripped[len("--model=") :].strip()
        return f"/model {rest}".strip()
    return stripped


async def run_interactive_harness_async(
    runtime: HarnessRuntime,
    *,
    initial_prompt: str | None = None,
    one_shot: bool = False,
) -> int:
    """Run the main FermiLink interactive terminal loop (or single `-p` prompt turn)."""
    use_color = use_ansi_colors()

    if one_shot and initial_prompt is not None:
        rc = await _execute_agent_turn_with_sigint(
            runtime, initial_prompt, use_color=use_color
        )
        _print_compact_turn_footer(runtime, use_color=use_color)
        return rc

    # Install SIGTSTP (Ctrl+Z) handler so Ctrl+Z cleanly quits FermiLink instead of suspending
    ctrl_z_state = {"quit": False}
    loop = asyncio.get_running_loop()
    installed_tstp = False
    prev_tstp = None
    has_sigtstp = hasattr(signal, "SIGTSTP")

    if has_sigtstp:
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
        peer_note = (
            f"{len(runtime.config.peers)} active ({runtime.config.collab_mode})"
            if runtime.config.peers and runtime.config.collab_mode != "off"
            else "off"
        )
        pkg_note = (
            ",".join(runtime.active_package_ids[:3])
            if runtime.active_package_ids
            else "off"
        )
        render_welcome_banner(
            version=__version__,
            master_label=runtime.config.master.display_label,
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
                        await _execute_agent_turn_with_sigint(
                            runtime,
                            res.followup_master_prompt,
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
    "-p",
    "--prompt",
    "--peers",
    "--thinking",
    "--no-anim",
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
        help="Master model spec (e.g. `anthropic/claude-sonnet-4-6`, `openai/gpt-5.4`, `harness::agy`).",
    )
    parser.add_argument(
        "--peers",
        type=str,
        default=None,
        help="Comma-separated concurrent peer model specs for multi-provider collaboration.",
    )
    parser.add_argument(
        "--thinking",
        type=str,
        choices=list(SUPPORTED_REASONING_LEVELS),
        default=None,
        help="Reasoning effort level.",
    )
    parser.add_argument(
        "-p",
        "--prompt",
        type=str,
        default=None,
        help="Run a single non-interactive prompt through the scientific harness and exit.",
    )
    parser.add_argument(
        "--no-anim",
        action="store_true",
        help="Disable cartoon and spinner animations for this session.",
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
    if args.thinking:
        config.reasoning_effort = args.thinking
    if args.no_anim:
        config.animations = False

    session = (
        HarnessSession.load_latest_or_create(cwd)
        if args.continue_session
        else HarnessSession.create_new(cwd)
    )
    runtime = HarnessRuntime(cwd=cwd, config=config, session=session)

    return asyncio.run(
        run_interactive_harness_async(
            runtime,
            initial_prompt=args.prompt,
            one_shot=(args.prompt is not None),
        )
    )
