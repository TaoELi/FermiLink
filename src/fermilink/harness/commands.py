"""Interactive Pi-style `/` slash commands for the FermiLink scientific agent harness."""

from __future__ import annotations

import builtins
from dataclasses import dataclass
import getpass
from pathlib import Path
import shlex
from typing import Callable

from fermilink.harness.config import (
    CLI_HARNESS_DISPLAY_NAMES,
    PROVIDER_DISPLAY_NAMES,
    SUPPORTED_CLI_HARNESSES,
    discover_available_models,
    fetch_live_api_models,
    is_cli_harness_installed,
    list_cli_harness_models,
    parse_model_spec,
    resolve_api_credentials,
    save_stored_auth,
)
from fermilink.harness.formatting import render_grayscale_compact_card
from fermilink.harness.local_llm import (
    deploy_and_bind_local_llm,
    format_local_llm_plan_summary,
    get_managed_local_llm_status,
    plan_local_llm_setup,
    probe_local_llm_environment,
    stop_managed_local_llm,
)
from fermilink.harness.loop import HarnessRuntime
from fermilink.harness.packages_catalog import (
    auto_discover_scientific_package,
    build_active_packages_prompt_section,
    normalize_pkg_slug,
    probe_local_package_runtime,
    save_custom_package,
)
from fermilink.harness.session import HarnessSession
from fermilink.harness.tools import format_peer_outcomes_markdown, run_peer_council
from fermilink.harness.tools.job_wait import (
    pid_is_alive,
    query_slurm_job_state,
    slurm_wait_tools_available,
)
from fermilink.harness.types import (
    SUPPORTED_COLLAB_MODES,
    SUPPORTED_REASONING_LEVELS,
    ChatMessage,
    ModelSpec,
    format_compact_tokens,
)
from fermilink.harness.ui_widgets import (
    ChoiceItem,
    FermiCartoonAnimator,
    interactive_multi_select,
    interactive_select,
    is_real_tty,
    terminal_width,
    use_ansi_colors,
)

SLASH_COMMANDS: tuple[tuple[str, str], ...] = (
    ("/model", "Select model or local harness"),
    ("/reasoning", "Set reasoning level (off..max)"),
    ("/local", "Auto-setup & serve local LLM"),
    ("/peers", "Select concurrent peer agents"),
    ("/collab", "Set peer collaboration mode"),
    ("/coexplore", "Co-derive, implement & verify"),
    ("/council", "Query peer agents concurrently"),
    ("/pkg", "Ground domain scientific packages"),
    ("/hpc", "Configure SLURM cluster profile"),
    ("/jobs", "Show tracked PIDs & SLURM jobs"),
    ("/memory", "Inspect projects/memory.md"),
    ("/usage", "Show token & cost breakdown"),
    ("/compact", "Compact conversation context"),
    ("/fold", "Collapse or expand procedure boxes"),
    ("/tree", "Navigate session checkpoints"),
    ("/fork", "Branch from an earlier turn"),
    ("/new", "Start a new session"),
    ("/resume", "Resume another session"),
    ("/login", "Configure API credentials"),
    ("/anim", "Toggle terminal animations"),
    ("/help", "Show commands & shortcuts"),
    ("/quit", "Quit FermiLink"),
)

_BACK_SENTINEL = "__BACK_TO_STAGE_1__"
_CUSTOM_MODEL_SENTINEL = "__CUSTOM_MODEL_ID__"
_AUTO_LOCAL_SENTINEL = "__AUTO_SETUP_LOCAL_LLM__"

_COLLAB_DESCRIPTIONS: dict[str, str] = {
    "off": "Single master model",
    "coexplore": "Complementary co-derivation",
    "consult": "Parallel peer consultation",
    "audit": "Invariance & spec audit",
    "compete": "Isolated trial workdirs",
}

_REASONING_DESCRIPTIONS: dict[str, str] = {
    "off": "No extended reasoning",
    "low": "Fast light reasoning",
    "medium": "Balanced reasoning",
    "high": "Deep derivations",
    "xhigh": "Extra-high reasoning depth",
    "max": "Maximum frontier reasoning",
}


@dataclass
class SlashCommandResult:
    """Outcome returned by `dispatch_slash_command`."""

    handled: bool = True
    should_exit: bool = False
    followup_master_prompt: str | None = None
    ui_action: str | None = None


async def pick_model_spec_interactively(
    runtime: HarnessRuntime,
    *,
    current_spec: ModelSpec | None = None,
    stage1_title: str = "Select Model Provider or Local Harness",
    initial_source: tuple[str, str] | None = None,
) -> ModelSpec | None:
    """Two-stage Pi-style interactive selector (Provider/Harness -> Specific Model)."""
    cur = current_spec or runtime.config.master
    source: tuple[str, str] | None = initial_source

    while True:
        if source is None:
            stage1_items: list[ChoiceItem[tuple[str, str]]] = []
            for prov, label in PROVIDER_DISPLAY_NAMES.items():
                dummy = ModelSpec(backend="api", provider=prov, model_id="probe")
                key, base_url = resolve_api_credentials(
                    dummy, auth_path=runtime.auth_path
                )
                badge = (
                    "READY" if key else ("LOCAL" if prov == "local" else "needs /login")
                )
                detail = base_url if prov == "local" else ""
                is_cur = cur.backend == "api" and cur.provider == prov
                stage1_items.append(
                    ChoiceItem(
                        value=("api", prov),
                        label=label,
                        detail=detail,
                        badge=badge,
                        current=is_cur,
                    )
                )

            for h_prov in SUPPORTED_CLI_HARNESSES:
                installed, bin_path = is_cli_harness_installed(h_prov)
                badge = "INSTALLED" if installed else "not on PATH"
                detail = bin_path or ""
                is_cur = cur.backend == "harness" and cur.provider == h_prov
                stage1_items.append(
                    ChoiceItem(
                        value=("harness", h_prov),
                        label=CLI_HARNESS_DISPLAY_NAMES[h_prov],
                        detail=detail,
                        badge=badge,
                        current=is_cur,
                    )
                )

            picked_source = interactive_select(
                stage1_title,
                stage1_items,
                subtitle=f"Active Master: {runtime.config.master.display_label}",
                allow_back=False,
            )
            if picked_source is None:
                return None
            source = picked_source

        backend_kind, prov_name = source
        stage2_items: list[ChoiceItem[ModelSpec | str]] = []

        if backend_kind == "harness":
            entries = list_cli_harness_models(prov_name)
            for spec, desc in entries:
                is_cur = (
                    cur.backend == "harness"
                    and cur.provider == prov_name
                    and cur.model_id == spec.model_id
                )
                stage2_items.append(
                    ChoiceItem(
                        value=spec,
                        label=spec.display_label,
                        detail=desc,
                        current=is_cur,
                    )
                )
            stage2_items.append(
                ChoiceItem(
                    value=_CUSTOM_MODEL_SENTINEL,
                    label="✎ Custom model ID...",
                    detail=f"harness::{prov_name}",
                )
            )
            subtitle = f"harness::{prov_name}"
        else:
            if prov_name == "local":
                stage2_items.append(
                    ChoiceItem(
                        value=_AUTO_LOCAL_SENTINEL,
                        label="⚡ Auto-setup best local LLM...",
                        detail="Detect GPU/RAM & deploy checkpoint",
                        badge="AUTO",
                    )
                )
            entries = await fetch_live_api_models(
                prov_name,
                auth_path=runtime.auth_path,
                http_client=runtime.http_client,
            )
            for spec, desc in entries:
                is_cur = (
                    cur.backend == "api"
                    and cur.provider == prov_name
                    and cur.model_id == spec.model_id
                )
                ctx_badge = format_compact_tokens(spec.context_window)
                stage2_items.append(
                    ChoiceItem(
                        value=spec,
                        label=spec.display_label,
                        detail=desc,
                        badge=ctx_badge,
                        current=is_cur,
                    )
                )
            stage2_items.append(
                ChoiceItem(
                    value=_CUSTOM_MODEL_SENTINEL,
                    label="✎ Custom model ID...",
                    detail=prov_name,
                )
            )
            subtitle = f"API: {prov_name}"

        picked_model = interactive_select(
            f"Model ({'harness::' + prov_name if backend_kind == 'harness' else prov_name})",
            stage2_items,
            subtitle=subtitle,
            allow_back=(initial_source is None),
            back_sentinel=_BACK_SENTINEL,
        )

        if picked_model == _BACK_SENTINEL:
            source = None
            continue
        if picked_model is None:
            return None

        if picked_model == _AUTO_LOCAL_SENTINEL:
            try:
                hint_in = builtins.input(
                    "Optional model preference (press Enter for automatic best choice): "
                ).strip()
            except (EOFError, KeyboardInterrupt):
                return None
            env = probe_local_llm_environment(runtime.cwd)
            plan = await plan_local_llm_setup(
                env,
                cwd=runtime.cwd,
                user_model_hint=hint_in or None,
                auth_path=runtime.auth_path,
                http_client=runtime.http_client,
            )
            ok, deployed_spec, msg = await deploy_and_bind_local_llm(
                plan, env, auth_path=runtime.auth_path
            )
            print(format_local_llm_plan_summary(env, plan))
            print(msg)
            if ok and deployed_spec is not None:
                return deployed_spec
            return None

        if picked_model == _CUSTOM_MODEL_SENTINEL:
            try:
                custom_id = builtins.input(
                    f"Enter model ID for {'harness::' + prov_name if backend_kind == 'harness' else prov_name}: "
                ).strip()
            except (EOFError, KeyboardInterrupt):
                return None
            if not custom_id:
                continue
            prefix = (
                f"harness::{prov_name}/"
                if backend_kind == "harness"
                else f"{prov_name}/"
            )
            return parse_model_spec(f"{prefix}{custom_id}")

        assert isinstance(picked_model, ModelSpec)
        return picked_model


async def run_interactive_model_picker(
    runtime: HarnessRuntime,
    *,
    emit: Callable[[str], None],
    initial_source: tuple[str, str] | None = None,
) -> bool:
    """Interactive `/model` command setting Master model."""
    final_spec = await pick_model_spec_interactively(
        runtime,
        current_spec=runtime.config.master,
        stage1_title="Select Master Model Provider or Local Harness",
        initial_source=initial_source,
    )
    if final_spec is None:
        return False

    runtime.config.master = final_spec
    runtime.persist_config()

    if final_spec.backend == "api":
        key, _url = resolve_api_credentials(final_spec, auth_path=runtime.auth_path)
        if not key:
            emit(
                f"Selected `{final_spec.display_label}` (API key not set yet — run `/login` to enter key)."
            )
            return True

    emit(f"Active model -> `{final_spec.display_label}`")
    return True


def _run_quick_peer_multi_toggle(
    runtime: HarnessRuntime,
    *,
    emit: Callable[[str], None],
    title: str = "Select Concurrent Scientific Peer Agents",
) -> bool:
    """Multi-select toggle menu over all ready APIs, installed CLI harnesses, and existing peers."""
    candidates: dict[str, tuple[ModelSpec, str]] = {}
    for p in runtime.config.peers:
        candidates[p.spec_id] = (p, f"active peer (role={p.role_hint})")
    for spec, reason in discover_available_models(auth_path=runtime.auth_path):
        if (
            spec.backend == runtime.config.master.backend
            and spec.provider == runtime.config.master.provider
            and spec.model_id == runtime.config.master.model_id
        ):
            continue
        candidates.setdefault(spec.spec_id, (spec, reason))

    current_ids = {p.spec_id for p in runtime.config.peers}
    items = [
        ChoiceItem(
            value=sid,
            label=spec.display_label,
            detail=detail,
            current=(sid in current_ids),
        )
        for sid, (spec, detail) in candidates.items()
    ]
    if not items:
        emit(
            "No secondary ready providers/harnesses detected. "
            "Use `/peers` -> `+ Add peer with specific model...` or `/login`."
        )
        return False

    picked_ids = interactive_multi_select(
        title,
        items,
        subtitle=(
            f"Master: {runtime.config.master.display_label} • "
            "Press SPACE/TAB to check multiple peers, then ENTER"
        ),
    )
    if picked_ids is None:
        return False

    runtime.config.peers = [
        candidates[sid][0] for sid in picked_ids if sid in candidates
    ]
    runtime.persist_config()
    if runtime.config.peers:
        emit(
            "Active peers -> "
            + ", ".join(p.display_label for p in runtime.config.peers)
        )
        return True
    emit("Cleared active peers.")
    return False


def _match_bare_source_token(token: str) -> tuple[str, str] | None:
    """Check if user passed a bare provider/harness like `harness::codex` or `anthropic`."""
    low = token.strip().lower()
    if low.startswith("harness::") or low.startswith("harness:"):
        rest = (
            low[len("harness::") :].strip()
            if low.startswith("harness::")
            else low[len("harness:") :].strip()
        )
        if rest in {"gemini", "antigravity"}:
            rest = "agy"
        if rest in SUPPORTED_CLI_HARNESSES:
            return ("harness", rest)
    if low in PROVIDER_DISPLAY_NAMES:
        return ("api", low)
    return None


async def dispatch_slash_command(
    raw_line: str,
    *,
    runtime: HarnessRuntime,
    emit: Callable[[str], None],
) -> SlashCommandResult:
    """Execute a `/` slash command against `runtime`."""
    stripped = raw_line.strip()
    if not stripped.startswith("/"):
        return SlashCommandResult(handled=False)

    try:
        tokens = shlex.split(stripped)
    except ValueError:
        tokens = stripped.split()
    if not tokens:
        return SlashCommandResult(handled=False)

    cmd = tokens[0].lower()
    args = tokens[1:]
    arg_rest = stripped[len(tokens[0]) :].strip()

    if cmd in {"/quit", "/exit", "/q"}:
        return SlashCommandResult(handled=True, should_exit=True)

    if cmd == "/help":
        lines = ["Slash Commands:"]
        for name, desc in SLASH_COMMANDS:
            lines.append(f"  {name:<12} {desc}")
        lines.append("\nShortcuts:")
        lines.append("  Ctrl+L       Select model (`/model`)")
        lines.append("  Shift+Tab    Cycle reasoning level")
        lines.append("  Ctrl+O       Fold/unfold gray procedure boxes (or click box)")
        lines.append("  @file        Attach file or plot (.png/.jpg)")
        lines.append("  !cmd / !!cmd Run shell (in context / local only)")
        lines.append("  Ctrl+C       Abort active turn")
        lines.append("  Ctrl+Z       Suspend to shell (`fg` to resume)")
        lines.append("  Ctrl+D       Quit FermiLink")
        emit("\n".join(lines))
        return SlashCommandResult()

    if cmd == "/fold":
        sub = args[0].strip().lower() if args else "toggle"
        if sub in {"all", "collapse", "hide", "close"}:
            return SlashCommandResult(handled=True, ui_action="fold_all")
        if sub in {"open", "expand", "show", "unfold"}:
            return SlashCommandResult(handled=True, ui_action="fold_open")
        return SlashCommandResult(handled=True, ui_action="fold_toggle")

    if cmd == "/local":
        sub = args[0].strip().lower() if args else ""
        helper_override: ModelSpec | None = None
        rem_args = list(args)
        if "--helper" in rem_args:
            h_idx = rem_args.index("--helper")
            if h_idx + 1 < len(rem_args):
                try:
                    helper_override = parse_model_spec(rem_args[h_idx + 1])
                except ValueError as exc:
                    emit(f"Error: {exc}")
                    return SlashCommandResult()
                del rem_args[h_idx : h_idx + 2]
        sub = rem_args[0].strip().lower() if rem_args else ""

        if not sub and is_real_tty():
            st = get_managed_local_llm_status()
            st_badge = "RUNNING" if (st and st.get("alive")) else ""
            local_items = [
                ChoiceItem(
                    value="auto",
                    label="⚡ Auto-setup best local LLM",
                    detail="Detect GPU/RAM, pick model & serve",
                ),
                ChoiceItem(
                    value="hint",
                    label="✎ Auto-setup specific model...",
                    detail="Enter HF repo, Ollama tag, or path",
                ),
                ChoiceItem(
                    value="plan",
                    label="🔍 Hardware & agent plan",
                    detail="Preview recommendation without launching",
                ),
                ChoiceItem(
                    value="stop",
                    label="⏹ Stop managed local server",
                    detail=st.get("base_url", "") if st else "none active",
                    badge=st_badge,
                ),
            ]
            picked_act = interactive_select("Local LLM Setup (/local)", local_items)
            if not picked_act:
                return SlashCommandResult()
            if picked_act == "hint":
                try:
                    typed = builtins.input("Model name, tag, or checkpoint path: ").strip()
                except (EOFError, KeyboardInterrupt):
                    return SlashCommandResult()
                rem_args = ["auto", typed] if typed else ["auto"]
                sub = "auto"
            else:
                rem_args = [picked_act]
                sub = picked_act

        if sub == "status":
            st = get_managed_local_llm_status()
            env = probe_local_llm_environment(runtime.cwd)
            if st:
                emit(
                    f"Managed local server: `{st.get('served_model_name')}` via `{st.get('engine')}` "
                    f"at `{st.get('base_url')}` (PID {st.get('pid')}, alive={st.get('alive')})."
                )
            elif env.running_servers:
                srvs = ", ".join(
                    f"{s.base_url} ({','.join(s.models[:3]) or 'online'})"
                    for s in env.running_servers
                )
                emit(f"Detected running local server(s): {srvs}")
            else:
                emit("No running local LLM server detected. Run `/local auto` or `/local plan`.")
            return SlashCommandResult()

        if sub == "stop":
            emit(stop_managed_local_llm())
            return SlashCommandResult()

        plan_only = sub == "plan"
        if sub in {"auto", "plan"}:
            hint_str = " ".join(rem_args[1:]).strip() or None
        else:
            hint_str = " ".join(rem_args).strip() or None

        animator = FermiCartoonAnimator(enabled=runtime.config.animations)
        animator.start("thinking", "Probing local hardware & planning optimal local LLM...")
        try:
            env = probe_local_llm_environment(runtime.cwd)
            plan = await plan_local_llm_setup(
                env,
                cwd=runtime.cwd,
                user_model_hint=hint_str,
                helper_spec=helper_override,
                auth_path=runtime.auth_path,
                http_client=runtime.http_client,
                on_status=lambda s: animator.set_state("thinking", s),
            )
            summary_txt = format_local_llm_plan_summary(env, plan)
            if plan_only:
                await animator.stop()
                emit(summary_txt)
                return SlashCommandResult()

            ok, deployed_spec, deploy_msg = await deploy_and_bind_local_llm(
                plan,
                env,
                auth_path=runtime.auth_path,
                on_status=lambda s: animator.set_state("tool", s),
            )
        finally:
            await animator.stop()

        emit(f"{summary_txt}\n{deploy_msg}")
        if ok and deployed_spec is not None:
            runtime.config.master = deployed_spec
            runtime.persist_config()
            emit(f"Active model -> `{deployed_spec.display_label}`")
        return SlashCommandResult()

    # `/model` (with `/backend` kept as a convenient alias to the exact same model/harness picker)
    if cmd in {"/model", "/backend"}:
        if not args:
            await run_interactive_model_picker(runtime, emit=emit)
            return SlashCommandResult()

        bare_src = _match_bare_source_token(args[0])
        if bare_src is not None and is_real_tty():
            await run_interactive_model_picker(
                runtime, emit=emit, initial_source=bare_src
            )
            return SlashCommandResult()

        try:
            new_spec = parse_model_spec(args[0])
        except ValueError as exc:
            emit(f"Error: {exc}")
            return SlashCommandResult()
        runtime.config.master = new_spec
        runtime.persist_config()
        emit(f"Active model -> `{new_spec.display_label}`")
        return SlashCommandResult()

    if cmd in {"/reasoning", "/thinking"}:
        if not args:
            items = [
                ChoiceItem(
                    value=lvl,
                    label=lvl,
                    detail=_REASONING_DESCRIPTIONS.get(lvl, ""),
                    current=(lvl == runtime.config.reasoning_effort),
                )
                for lvl in SUPPORTED_REASONING_LEVELS
            ]
            picked = interactive_select(
                "Reasoning Level (/reasoning)",
                items,
                subtitle=runtime.config.master.display_label,
            )
            if picked in SUPPORTED_REASONING_LEVELS:
                runtime.config.reasoning_effort = picked
                runtime.persist_config()
                emit(f"Reasoning effort -> `{picked}`")
            return SlashCommandResult()

        choice = args[0].strip().lower()
        if choice not in SUPPORTED_REASONING_LEVELS:
            emit(
                f"Invalid level '{choice}'. Valid: {', '.join(SUPPORTED_REASONING_LEVELS)}"
            )
            return SlashCommandResult()
        runtime.config.reasoning_effort = choice
        runtime.persist_config()
        emit(f"Reasoning effort -> `{choice}`")
        return SlashCommandResult()

    if cmd == "/anim":
        if not args:
            runtime.config.animations = not runtime.config.animations
        else:
            val = args[0].strip().lower()
            runtime.config.animations = val in {"on", "true", "1", "yes"}
        runtime.persist_config()
        state_str = "enabled" if runtime.config.animations else "disabled"
        emit(f"Cartoon & status animations {state_str}.")
        return SlashCommandResult()

    if cmd == "/login":
        if not args:
            prov_items: list[ChoiceItem[str]] = []
            for prov in PROVIDER_DISPLAY_NAMES:
                dummy = ModelSpec(backend="api", provider=prov, model_id="check")
                key, base_url = resolve_api_credentials(
                    dummy, auth_path=runtime.auth_path
                )
                badge = "READY" if key else "unconfigured"
                prov_items.append(
                    ChoiceItem(
                        value=prov,
                        label=PROVIDER_DISPLAY_NAMES[prov],
                        detail=base_url,
                        badge=badge,
                    )
                )
            chosen_prov = interactive_select(
                "Configure Direct API Provider",
                prov_items,
                subtitle="Local CLI harnesses (`harness::codex`, `harness::claude`) use their own CLI logins.",
            )
            if not chosen_prov:
                return SlashCommandResult()
            try:
                if chosen_prov == "local":
                    url_in = (
                        builtins.input(
                            "Local/HPC OpenAI-compatible base URL [http://127.0.0.1:11434/v1]: "
                        ).strip()
                        or "http://127.0.0.1:11434/v1"
                    )
                    key_in = (
                        builtins.input("API key (press Enter for 'EMPTY'): ").strip()
                        or "EMPTY"
                    )
                    mod_in = builtins.input(
                        "Default local model ID (e.g. qwen2.5-coder:32b): "
                    ).strip()
                    saved_path = save_stored_auth(
                        "local",
                        api_key=key_in,
                        base_url=url_in,
                        default_model=mod_in or None,
                        auth_path=runtime.auth_path,
                    )
                else:
                    prompt_fn = getpass.getpass if is_real_tty() else builtins.input
                    key_in = prompt_fn(
                        f"Paste API key for {chosen_prov} (or 'clear' to remove): "
                    ).strip()
                    if not key_in:
                        emit("Cancelled.")
                        return SlashCommandResult()
                    saved_path = save_stored_auth(
                        chosen_prov,
                        api_key="" if key_in.lower() == "clear" else key_in,
                        auth_path=runtime.auth_path,
                    )
                emit(f"Updated `{chosen_prov}` credentials in {saved_path}.")
            except (EOFError, KeyboardInterrupt):
                emit("Cancelled.")
            return SlashCommandResult()

        if len(args) < 2:
            emit(
                "Usage: `/login` (interactive) or `/login <provider> <api_key|clear> [base_url]`"
            )
            return SlashCommandResult()

        prov = args[0].strip().lower()
        key_arg = "" if args[1].strip().lower() == "clear" else args[1].strip()
        url_arg = args[2].strip() if len(args) >= 3 else None
        mod_arg = args[3].strip() if len(args) >= 4 else None
        saved_path = save_stored_auth(
            prov,
            api_key=key_arg,
            base_url=url_arg,
            default_model=mod_arg,
            auth_path=runtime.auth_path,
        )
        action = "Cleared" if not key_arg else "Saved"
        emit(f"{action} credentials for `{prov}` in {saved_path}.")
        return SlashCommandResult()

    if cmd in {"/peers", "/agents"}:
        if not args:
            cur_peers_str = (
                ", ".join(p.display_label for p in runtime.config.peers) or "none"
            )
            peer_actions = [
                ChoiceItem(
                    value="toggle",
                    label="Toggle active peers",
                    detail=cur_peers_str,
                ),
                ChoiceItem(
                    value="add_exact",
                    label="+ Add specific peer model...",
                    detail="Pick provider/harness -> model",
                ),
                ChoiceItem(
                    value="auto",
                    label="Auto-pick 1 complementary peer",
                    detail="From installed harnesses & APIs",
                ),
                ChoiceItem(
                    value="clear",
                    label="Clear peers",
                    detail="Disable peer calls",
                ),
            ]
            action = interactive_select(
                "Peers (/peers)",
                peer_actions,
                subtitle=f"Master: {runtime.config.master.display_label} • Mode: {runtime.config.collab_mode}",
            )
            if action == "toggle":
                _run_quick_peer_multi_toggle(runtime, emit=emit)
            elif action == "add_exact":
                chosen_peer = await pick_model_spec_interactively(
                    runtime,
                    stage1_title="Select Provider or Harness for Peer Agent",
                )
                if chosen_peer is not None:
                    runtime.config.peers = [
                        p
                        for p in runtime.config.peers
                        if p.spec_id != chosen_peer.spec_id
                    ] + [chosen_peer]
                    runtime.persist_config()
                    emit(
                        f"Added peer `{chosen_peer.display_label}` "
                        f"(active peers: {', '.join(p.display_label for p in runtime.config.peers)})."
                    )
            elif action == "auto":
                avail = [
                    s
                    for s, _r in discover_available_models(auth_path=runtime.auth_path)
                ]
                peers = [
                    s for s in avail if s.provider != runtime.config.master.provider
                ][:1]
                runtime.config.peers = peers
                runtime.persist_config()
                if peers:
                    emit("Active peer -> " + ", ".join(p.display_label for p in peers))
                else:
                    emit("No additional ready providers or CLI harnesses detected.")
            elif action == "clear":
                runtime.config.peers = []
                runtime.persist_config()
                emit("Cleared all peer models.")
            return SlashCommandResult()

        sub = args[0].lower()
        if sub == "list":
            lines = [
                f"Collaboration Policy: `{runtime.config.collab_mode}`",
                f"Master Model: `{runtime.config.master.display_label}`",
                "Configured Concurrent Peers:",
            ]
            if not runtime.config.peers:
                lines.append("  (none — run `/peers` to select interactively)")
            else:
                for idx, p in enumerate(runtime.config.peers, start=1):
                    lines.append(f"  [{idx}] {p.display_label:<36} role={p.role_hint}")
            emit("\n".join(lines))
            return SlashCommandResult()

        if sub == "add" and len(args) >= 2:
            try:
                spec = parse_model_spec(args[1])
            except ValueError as exc:
                emit(f"Error: {exc}")
                return SlashCommandResult()
            if len(args) >= 3:
                spec = ModelSpec(
                    backend=spec.backend,
                    provider=spec.provider,
                    model_id=spec.model_id,
                    context_window=spec.context_window,
                    base_url=spec.base_url,
                    api_key_env=spec.api_key_env,
                    supports_thinking=spec.supports_thinking,
                    supports_images=spec.supports_images,
                    role_hint=args[2].strip(),
                )
            runtime.config.peers = [
                p for p in runtime.config.peers if p.spec_id != spec.spec_id
            ] + [spec]
            runtime.persist_config()
            emit(f"Added peer `{spec.display_label}` (role={spec.role_hint}).")
            return SlashCommandResult()

        if sub in {"remove", "rm", "del"} and len(args) >= 2:
            target = args[1].strip()
            before = len(runtime.config.peers)
            if target.isdigit():
                idx = int(target) - 1
                if 0 <= idx < before:
                    removed = runtime.config.peers.pop(idx)
                    runtime.persist_config()
                    emit(f"Removed peer `{removed.display_label}`.")
                    return SlashCommandResult()
            norm_target = target
            try:
                norm_target = parse_model_spec(target).spec_id
            except ValueError:
                pass
            runtime.config.peers = [
                p
                for p in runtime.config.peers
                if p.spec_id not in {target, norm_target}
            ]
            runtime.persist_config()
            emit(
                f"Removed {before - len(runtime.config.peers)} peer(s) matching '{target}'."
            )
            return SlashCommandResult()

        if sub == "clear":
            runtime.config.peers = []
            runtime.persist_config()
            emit("Cleared all peer models.")
            return SlashCommandResult()

        if sub == "auto":
            avail = [
                s for s, _r in discover_available_models(auth_path=runtime.auth_path)
            ]
            candidates = [
                s for s in avail if s.provider != runtime.config.master.provider
            ]
            want_all = len(args) >= 2 and args[1].strip().lower() == "all"
            peers = candidates if want_all else candidates[:1]
            runtime.config.peers = peers
            runtime.persist_config()
            if peers:
                emit(
                    "Auto-configured peer(s): "
                    + ", ".join(p.display_label for p in peers)
                )
            else:
                emit("No additional ready providers or CLI harnesses detected.")
            return SlashCommandResult()

        emit(
            "Usage: `/peers` (interactive) or `/peers [list | add <spec> [role] | remove <spec|idx> | auto | clear]`"
        )
        return SlashCommandResult()

    if cmd == "/collab":
        if not args:
            items = [
                ChoiceItem(
                    value=m,
                    label=m,
                    detail=_COLLAB_DESCRIPTIONS.get(m, ""),
                    current=(m == runtime.config.collab_mode),
                )
                for m in SUPPORTED_COLLAB_MODES
            ]
            picked = interactive_select(
                "Select Multi-Agent Collaboration Policy", items
            )
            if picked in SUPPORTED_COLLAB_MODES:
                runtime.config.collab_mode = picked
                runtime.persist_config()
                emit(f"Collaboration mode -> `{picked}`")
            return SlashCommandResult()

        mode = args[0].strip().lower()
        if mode not in SUPPORTED_COLLAB_MODES:
            emit(f"Invalid mode '{mode}'. Valid: {', '.join(SUPPORTED_COLLAB_MODES)}")
            return SlashCommandResult()
        runtime.config.collab_mode = mode
        runtime.persist_config()
        emit(f"Collaboration mode -> `{mode}`")
        return SlashCommandResult()

    if cmd in {"/council", "/coexplore"}:
        is_coexplore_cmd = cmd == "/coexplore"
        if not arg_rest:
            if is_coexplore_cmd:
                emit(
                    "Usage: `/coexplore [--debate] <scientific research goal or problem>`"
                )
            else:
                emit(
                    "Usage: `/council [--coexplore | --audit | --debate] [--no-synth] <scientific question>`"
                )
            return SlashCommandResult()

        debate = False
        no_synth = False
        council_mode = "coexplore" if is_coexplore_cmd else "consult"
        q_tokens = list(args)
        while q_tokens and q_tokens[0].startswith("--"):
            flag = q_tokens.pop(0)
            if flag == "--debate":
                debate = True
            elif flag == "--audit":
                council_mode = "audit"
            elif flag == "--coexplore":
                council_mode = "coexplore"
            elif flag in {"--no-synth", "--raw"}:
                no_synth = True
        question = " ".join(q_tokens).strip()
        if not question:
            emit("Error: Question cannot be empty.")
            return SlashCommandResult()

        peers = list(runtime.config.peers)
        if not peers:
            if is_real_tty():
                _run_quick_peer_multi_toggle(
                    runtime,
                    emit=emit,
                    title=f"No Peers Active Yet — Select Peer Agents for {cmd}",
                )
                peers = list(runtime.config.peers)
            if not peers:
                emit(
                    "No peers configured. Run `/peers` or `/peers auto` to select peer models."
                )
                return SlashCommandResult()

        animator = FermiCartoonAnimator(enabled=runtime.config.animations)
        peer_names = ", ".join(p.display_label for p in peers)
        animator.start("council", f"Council [{council_mode}]: {peer_names}")
        try:
            ctx = runtime.make_tool_context(
                on_status=lambda s: animator.set_state("council", s)
            )
            outcomes = await run_peer_council(
                prompt=question,
                peers=peers,
                ctx=ctx,
                mode=council_mode,
                debate_round=debate,
                reasoning_effort=runtime.config.reasoning_effort,
            )
        finally:
            await animator.stop()

        report = format_peer_outcomes_markdown(outcomes, mode=council_mode)
        emit(report)

        if no_synth and not is_coexplore_cmd:
            runtime.session.append_message(
                ChatMessage(
                    role="user",
                    text=(
                        f"[Multi-Provider Peer Council Report (`mode={council_mode}`) for: {question}]\n\n"
                        f"{report}"
                    ),
                )
            )
            return SlashCommandResult(handled=True, followup_master_prompt=None)

        if is_coexplore_cmd:
            synthesis_prompt = (
                f"Execute our 3-stage Collaborative Scientific Co-Exploration workflow for:\n{question}\n\n"
                f"{report}\n\n"
                "NOTE: Stage 1 peer co-exploration is ALREADY complete in the Multi-Provider Peer Report above. "
                "Do NOT invoke `fermilink-peer` or `peer_agents` in `coexplore`/`consult` mode again before "
                "implementing; proceed directly through:\n"
                "1) **Co-Derive & Synthesize:** Combine the strongest complementary mathematical derivations, "
                "conservation laws, and numerical/algorithmic structures from the peer insights above with your own "
                "first-principles analysis (resolving any tensions via dimensional analysis & exact invariants).\n"
                "2) **Implement & Execute:** Write clean, reproducible code/derivations and execute the calculation or "
                "simulation immediately (recording key parameters/results in `projects/memory.md` if present).\n"
                "3) **Verify Invariants:** Run quantitative conservation, boundary/limiting-regime, resource-budget, "
                "and schema checks on your generated deliverables before concluding."
            )
        else:
            synthesis_prompt = (
                f"The user asked the multi-provider scientific council:\n{question}\n\n"
                f"{report}\n\n"
                "Synthesize these independent provider findings concisely (<= 250 words; do NOT modify files or run "
                "parameter sweeps during this synthesis): highlight high-confidence consensus, resolve disagreements "
                "using physical conservation laws / falsifiability (not majority vote), and propose concrete next steps."
            )
        return SlashCommandResult(
            handled=True,
            followup_master_prompt=synthesis_prompt,
        )

    if cmd == "/pkg":
        catalog = runtime.package_catalog

        async def _discover_and_save_pkg(
            name_in: str, url_in: str | None = None
        ) -> str | None:
            animator = FermiCartoonAnimator(enabled=runtime.config.animations)
            animator.start(
                "tool", f"Searching official repository & docs for '{name_in}'..."
            )
            try:
                entry = await auto_discover_scientific_package(
                    name_in,
                    explicit_url=url_in,
                    http_client=runtime.http_client,
                )
            except ValueError as exc:
                await animator.stop()
                emit(f"Error: {exc}")
                return None
            await animator.stop()
            save_custom_package(entry, custom_path=runtime.custom_packages_path)
            runtime.refresh_resources()
            repo_line = entry.official_repo_url or "(none found)"
            docs_line = entry.official_docs_url or "(none found)"
            emit(
                f"Registered `{entry.package_id}` ({entry.title}):\n"
                f"  official repo : {repo_line}\n"
                f"  official docs : {docs_line}\n"
                f"  local runtime : {probe_local_package_runtime(entry.package_id)}"
            )
            return entry.package_id

        def _render_pkg_reasoning_info(target_ids: list[str]) -> str:
            if not target_ids:
                return (
                    "pkg: off — zero `<active_packages>` or `<skills>` XML is injected into the agent prompt.\n"
                    "Select packages with `/pkg` or `/pkg add <name>` when needed."
                )
            skills_by_pkg: dict[str, list[Path]] = {}
            for s in runtime.skills:
                if s.package_id:
                    skills_by_pkg.setdefault(
                        normalize_pkg_slug(s.package_id), []
                    ).append(s.location)
            xml_block = build_active_packages_prompt_section(
                target_ids,
                catalog=runtime.package_catalog,
                skills_by_pkg=skills_by_pkg,
            )
            return (
                "How FermiLink injects `/pkg` into the agent's reasoning environment:\n"
                "  1. Injects official GitHub/GitLab repo + official docs URLs (`<active_packages>`)\n"
                "  2. Probes your local Python/PATH environment (`<local_runtime>`) for exact installed version & module path\n"
                "  3. Indexes local `SKILL.md` recipes if installed (`<local_skills>`)\n"
                "  4. Instructs the agent to check local SKILL.md -> local installed source -> official docs via `web_search`\n\n"
                f"{xml_block}"
            )

        if not args:
            active_set = set(runtime.active_package_ids)
            active_label = ", ".join(sorted(active_set)) or "off (no XML injected)"
            top_actions = [
                ChoiceItem(
                    value="select",
                    label=f"Select packages ({len(catalog)})",
                    detail=active_label,
                ),
                ChoiceItem(
                    value="off",
                    label="Turn off (pkg: off)",
                    detail="Minimal prompt",
                    current=(not active_set),
                ),
                ChoiceItem(
                    value="add",
                    label="+ Add package...",
                    detail="Auto-discover repo & docs",
                ),
                ChoiceItem(
                    value="info",
                    label="Inspect active XML",
                    detail="View injected runtime context",
                ),
            ]
            action = interactive_select(
                "Packages (/pkg)",
                top_actions,
            )
            if action is None:
                return SlashCommandResult()

            if action == "off":
                runtime.config.pinned_packages = []
                runtime.persist_config()
                runtime.refresh_resources()
                emit(
                    "Package selection turned OFF (pkg: off — zero `<active_packages>` or `<skills>` XML in prompt)."
                )
                return SlashCommandResult()

            if action == "select":
                ordered_pids = sorted(
                    catalog.keys(),
                    key=lambda p: (0 if p in active_set else 1, p),
                )
                pkg_items: list[ChoiceItem[str]] = []
                for pid in ordered_pids:
                    e = catalog[pid]
                    link = e.official_repo_url or e.official_docs_url or e.title
                    pkg_items.append(
                        ChoiceItem(
                            value=pid,
                            label=pid,
                            detail=f"{e.title} ({link})",
                            current=(pid in active_set),
                        )
                    )
                picked_pkgs = interactive_multi_select(
                    f"Scientific Packages ({len(catalog)} available — type to search)",
                    pkg_items,
                    subtitle="SPACE/TAB to check • Uncheck all for pkg: off • ENTER confirm",
                )
                if picked_pkgs is not None:
                    runtime.config.pinned_packages = picked_pkgs
                    runtime.persist_config()
                    runtime.refresh_resources()
                    if picked_pkgs:
                        emit(f"Active scientific packages -> {', '.join(picked_pkgs)}")
                    else:
                        emit(
                            "Package selection turned OFF (pkg: off — zero XML injected into prompt)."
                        )
                return SlashCommandResult()

            if action == "add":
                try:
                    raw_name = builtins.input(
                        "Package name to search & add (e.g. fenicsx, cp2k, quspin): "
                    ).strip()
                    if not raw_name:
                        return SlashCommandResult()
                    raw_url = builtins.input(
                        "Optional official GitHub/GitLab/docs URL (press Enter to auto-search): "
                    ).strip()
                except (EOFError, KeyboardInterrupt):
                    return SlashCommandResult()
                added_id = await _discover_and_save_pkg(raw_name, raw_url or None)
                if added_id:
                    cur = list(runtime.config.pinned_packages)
                    if added_id not in cur:
                        cur.append(added_id)
                    runtime.config.pinned_packages = cur
                    runtime.persist_config()
                    runtime.refresh_resources()
                    emit(f"Activated `{added_id}` in agent reasoning environment.")
                return SlashCommandResult()

            if action == "info":
                emit(_render_pkg_reasoning_info(runtime.active_package_ids))
                return SlashCommandResult()

        sub = args[0].lower()
        if sub == "list":
            lines = [
                f"Active packages (pkg): {', '.join(runtime.active_package_ids) or 'off (no XML injected)'}",
                f"Catalog size         : {len(catalog)} packages",
            ]
            for pid in runtime.active_package_ids:
                e = catalog.get(pid)
                if e:
                    link = e.official_repo_url or e.official_docs_url or "(local)"
                    lines.append(f"  • {pid:<18} {e.title} -> {link}")
            lines.append(
                "Commands: `/pkg` (interactive) • `/pkg off` • `/pkg add <name> [url]` • `/pkg info [id]`"
            )
            emit("\n".join(lines))
            return SlashCommandResult()

        if sub in {"info", "context"}:
            targets = (
                [normalize_pkg_slug(a) for a in args[1:] if normalize_pkg_slug(a)]
                if len(args) >= 2
                else runtime.active_package_ids
            )
            emit(_render_pkg_reasoning_info(targets))
            return SlashCommandResult()

        if sub == "add":
            if len(args) < 2:
                emit("Usage: `/pkg add <package_name> [optional_official_url]`")
                return SlashCommandResult()
            url_override = args[2].strip() if len(args) >= 3 else None
            added_id = await _discover_and_save_pkg(args[1], url_override)
            if added_id:
                cur = list(runtime.config.pinned_packages)
                if added_id not in cur:
                    cur.append(added_id)
                runtime.config.pinned_packages = cur
                runtime.persist_config()
                runtime.refresh_resources()
                emit(f"Activated `{added_id}` in agent reasoning environment.")
            return SlashCommandResult()

        if sub in {"off", "none", "clear", "auto"}:
            runtime.config.pinned_packages = []
            runtime.persist_config()
            runtime.refresh_resources()
            emit(
                "Package selection turned OFF (pkg: off — zero `<active_packages>` or `<skills>` XML in prompt)."
            )
            return SlashCommandResult()

        # `/pkg <id1> [id2...]`: activate from catalog, auto-discovering any unknown package!
        activated: list[str] = []
        for raw_tok in args:
            slug = normalize_pkg_slug(raw_tok)
            if not slug:
                continue
            if slug not in runtime.package_catalog:
                discovered_id = await _discover_and_save_pkg(raw_tok)
                if discovered_id:
                    activated.append(discovered_id)
            else:
                activated.append(slug)

        if activated:
            runtime.config.pinned_packages = activated
            runtime.persist_config()
            runtime.refresh_resources()
            details = []
            for pid in activated:
                e = runtime.package_catalog.get(pid)
                link = (e.official_repo_url or e.official_docs_url) if e else ""
                details.append(f"{pid} ({link})" if link else pid)
            emit("Active scientific packages -> " + ", ".join(details))
        return SlashCommandResult()

    if cmd == "/hpc":
        if not args:
            if runtime.hpc_profile_path is None:
                emit(
                    "HPC SLURM profile: inactive. Set with `/hpc <path/to/HPC_PROFILE.json>`."
                )
            else:
                emit(
                    f"Active HPC profile: {runtime.hpc_profile_path}\n"
                    f"  partition: {runtime.hpc_profile_data.get('slurm_default_partition') if runtime.hpc_profile_data else ''}\n"
                    f"  defaults:  {runtime.hpc_profile_data.get('slurm_defaults') if runtime.hpc_profile_data else ''}"
                )
            return SlashCommandResult()

        if args[0].lower() == "off":
            runtime.config.hpc_profile_path = "off"
            runtime.persist_config()
            runtime.refresh_resources()
            emit("Disabled HPC SLURM profile.")
            return SlashCommandResult()

        cand = Path(args[0]).expanduser()
        resolved = (
            cand.resolve() if cand.is_absolute() else (runtime.cwd / cand).resolve()
        )
        if not resolved.is_file():
            emit(f"Error: HPC profile file not found: {resolved}")
            return SlashCommandResult()
        runtime.config.hpc_profile_path = str(resolved)
        runtime.persist_config()
        runtime.refresh_resources()
        if runtime.hpc_profile_path is None:
            emit(
                f"Error: {resolved} is missing required `slurm_default_partition` JSON field."
            )
        else:
            emit(f"Activated HPC profile: {runtime.hpc_profile_path}")
        return SlashCommandResult()

    if cmd == "/jobs":
        if args and args[0].lower() == "clear":
            runtime.session.tracked_jobs.clear()
            emit("Cleared tracked jobs from current session.")
            return SlashCommandResult()

        jobs = list(runtime.session.tracked_jobs.values())
        if not jobs:
            emit("No tracked background PIDs or SLURM jobs in this session.")
            return SlashCommandResult()

        slurm_ok = slurm_wait_tools_available()
        lines = ["Tracked Scientific Jobs:"]
        for j in jobs:
            if j.kind == "pid" and j.job_id.isdigit():
                alive = pid_is_alive(int(j.job_id))
                new_state = "RUNNING" if alive else "COMPLETED/EXITED"
                runtime.session.update_job_state("pid", j.job_id, new_state)
            elif j.kind == "slurm" and slurm_ok:
                st = query_slurm_job_state(j.job_id)
                if st != "UNKNOWN":
                    runtime.session.update_job_state("slurm", j.job_id, st)
            refreshed = runtime.session.tracked_jobs[f"{j.kind}:{j.job_id}"]
            log_note = f"  log={refreshed.log_path}" if refreshed.log_path else ""
            lines.append(
                f"  [{refreshed.kind.upper():<5}] {refreshed.job_id:<14} "
                f"state={refreshed.state:<16} started={refreshed.started_at[:19]}{log_note}"
            )
        emit("\n".join(lines))
        return SlashCommandResult()

    if cmd == "/memory":
        mem_path = runtime.cwd / "projects" / "memory.md"
        if not mem_path.is_file():
            if args and args[0].lower() == "init":
                mem_path.parent.mkdir(parents=True, exist_ok=True)
                mem_path.write_text(
                    "# FermiLink Scientific Memory\n\n"
                    "## Short-Term Memory (Operational)\n"
                    "### Plan\n- [ ] Define baseline hypothesis and simulation parameters\n\n"
                    "### Progress log\n\n"
                    "## Long-Term Memory (Persistent)\n"
                    "### File map\n\n### Simulation history\n\n### Key results\n\n"
                    "### Parameter source mapping\n\n### Simulation uncertainty\n",
                    encoding="utf-8",
                )
                emit(f"Initialized {mem_path}.")
            else:
                emit(
                    f"No `{mem_path}` found. Run `/memory init` to scaffold unified research memory."
                )
            return SlashCommandResult()

        preview = "\n".join(
            mem_path.read_text(encoding="utf-8", errors="replace").splitlines()[:40]
        )
        emit(f"Memory ({mem_path}):\n{preview}")
        return SlashCommandResult()

    if cmd == "/usage":
        m_tot, p_tot, by_model = runtime.session.compute_usage_totals()
        lines = [
            f"Session Telemetry ({runtime.session.session_id}):",
            f"  Master Total : in={m_tot.input_tokens:,}  out={m_tot.output_tokens:,}  "
            f"cache_read={m_tot.cache_read_tokens:,}  cache_write={m_tot.cache_write_tokens:,}  "
            f"cost=${m_tot.cost_usd:.4f}",
            f"  Peers Total  : in={p_tot.input_tokens:,}  out={p_tot.output_tokens:,}  "
            f"cache_read={p_tot.cache_read_tokens:,}  cost=${p_tot.cost_usd:.4f}",
            f"  Combined Cost: ${(m_tot.cost_usd + p_tot.cost_usd):.4f}",
        ]
        if by_model:
            lines.append("\nBreakdown by Provider/Model:")
            for key, u in sorted(
                by_model.items(), key=lambda kv: kv[1].cost_usd, reverse=True
            ):
                est = " (est/harness)" if (u.estimated or u.is_harness_or_sub) else ""
                lines.append(
                    f"  {key:<38} tok={u.total_tokens:>9,}  cost=${u.cost_usd:.4f}{est}"
                )
        emit("\n".join(lines))
        return SlashCommandResult()

    if cmd == "/compact":
        animator = FermiCartoonAnimator(enabled=runtime.config.animations)
        animator.start("thinking", "Compacting scientific state ledger...")
        try:
            summary = await runtime.compact_session(focus_hint=arg_rest)
        finally:
            await animator.stop()
        emit(
            render_grayscale_compact_card(
                summary,
                use_color=use_ansi_colors(),
                width=terminal_width(),
            )
        )
        return SlashCommandResult()

    if cmd == "/tree":
        checkpoints = runtime.session.list_branch_checkpoints()
        if not checkpoints:
            emit("Session has no conversation checkpoints yet.")
            return SlashCommandResult()
        lines = [f"Session Branch Tree (leaf={runtime.session.leaf_id}):"]
        for eid, role, preview in checkpoints[-25:]:
            leaf_mark = "<- current" if eid == runtime.session.leaf_id else ""
            lines.append(f"  {eid}  [{role:<10}] {preview} {leaf_mark}".rstrip())
        lines.append("\nBranch an alternative hypothesis with `/fork <checkpoint_id>`.")
        emit("\n".join(lines))
        return SlashCommandResult()

    if cmd == "/fork":
        if not args:
            checkpoints = runtime.session.list_branch_checkpoints()
            if not checkpoints:
                emit("No checkpoints available to fork yet.")
                return SlashCommandResult()
            items = [
                ChoiceItem(
                    value=eid,
                    label=f"{eid} [{role}]",
                    detail=preview,
                    current=(eid == runtime.session.leaf_id),
                )
                for eid, role, preview in reversed(checkpoints[-20:])
            ]
            picked_id = interactive_select(
                "Fork Hypothesis from Checkpoint",
                items,
                subtitle="Creates a clean branch from the chosen message without losing other branches",
            )
            if picked_id and runtime.session.fork_to_entry(picked_id):
                emit(f"Branched session to checkpoint `{runtime.session.leaf_id}`.")
            return SlashCommandResult()

        if runtime.session.fork_to_entry(args[0]):
            emit(
                f"Branched session to checkpoint `{runtime.session.leaf_id}`. "
                "Subsequent turns explore this new branch while preserving prior branches."
            )
        else:
            emit(f"Checkpoint '{args[0]}' not found (run `/tree` for valid IDs).")
        return SlashCommandResult()

    if cmd == "/new":
        name = arg_rest or None
        runtime.session = HarnessSession.create_new(
            runtime.cwd, sessions_root=runtime.sessions_root, name=name
        )
        emit(f"Started new session `{runtime.session.session_id}`.")
        return SlashCommandResult()

    if cmd == "/resume":
        files = HarnessSession.list_sessions_for_cwd(
            runtime.cwd, sessions_root=runtime.sessions_root
        )
        if not files:
            emit("No saved sessions found for this folder.")
            return SlashCommandResult()
        if not args:
            sess_items: list[ChoiceItem[Path]] = []
            for idx, fpath in enumerate(files[:20], start=1):
                is_cur = fpath.resolve() == runtime.session.session_path.resolve()
                loaded_preview = ""
                try:
                    s_tmp = HarnessSession.load_file(fpath, fallback_cwd=runtime.cwd)
                    msgs = [
                        m
                        for m in s_tmp.build_active_messages()
                        if m.role == "user" and m.text
                    ]
                    if msgs:
                        loaded_preview = msgs[0].text.splitlines()[0][:48]
                except Exception:
                    pass
                sess_items.append(
                    ChoiceItem(
                        value=fpath,
                        label=f"[{idx}] {fpath.stem[:26]}",
                        detail=loaded_preview or fpath.name,
                        current=is_cur,
                    )
                )
            chosen_file = interactive_select("Resume Saved Session", sess_items)
            if chosen_file is not None:
                runtime.session = HarnessSession.load_file(
                    chosen_file, fallback_cwd=runtime.cwd
                )
                emit(
                    f"Resumed session `{runtime.session.session_id}` "
                    f"({len(runtime.session.build_active_messages())} active messages)."
                )
            return SlashCommandResult()

        if not args[0].isdigit():
            emit("Usage: `/resume` (interactive) or `/resume <session_number>`")
            return SlashCommandResult()
        choice = int(args[0]) - 1
        if not (0 <= choice < len(files)):
            emit(f"Invalid session index {args[0]}.")
            return SlashCommandResult()
        runtime.session = HarnessSession.load_file(
            files[choice], fallback_cwd=runtime.cwd
        )
        emit(
            f"Resumed session `{runtime.session.session_id}` "
            f"({len(runtime.session.build_active_messages())} active messages)."
        )
        return SlashCommandResult()

    emit(f"Unknown command `{cmd}`. Type `/help` to list available commands.")
    return SlashCommandResult()
