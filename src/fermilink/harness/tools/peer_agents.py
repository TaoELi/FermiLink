"""Multi-provider concurrent scientific peer council & isolated subagent delegation."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any

from fermilink.harness.backends import BackendError, create_backend
from fermilink.harness.config import parse_model_spec
from fermilink.harness.tools.base import HarnessTool, ToolContext, ToolRegistry
from fermilink.harness.tools.fs_shell import (
    BashTool,
    EditTool,
    ReadTool,
    WriteTool,
)
from fermilink.harness.tools.web_search import WebSearchTool
from fermilink.harness.types import (
    ChatMessage,
    ImageAttachment,
    ModelSpec,
    TokenUsage,
    ToolResultBlock,
)

MAX_CONCURRENT_PEERS = 4
MAX_ATTACHED_FILE_CHARS = 16_000
MAX_DELEGATE_TURNS = 6

_IMAGE_EXTS: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

_CONSULT_SYSTEM_PROMPT = (
    "You are an independent scientific peer advisor in a multi-provider research council. "
    "Analyze the problem from first principles (governing equations, physical scales, "
    "numerical stability, experimental/computational feasibility). "
    "READ-ONLY RULE: You may read/inspect files if helpful, but DO NOT modify, create, or delete "
    "any files and DO NOT launch background jobs. "
    "Be direct, rigorous, and concise: highlight non-obvious physical regimes, failure modes, "
    "and concrete testable proposals."
)

_AUDIT_SYSTEM_PROMPT = (
    "You are an adversarial scientific & numerical auditor from an independent AI provider. "
    "READ-ONLY RULE: Do NOT modify, create, or delete any files. "
    "Audit the proposed equations, simulation inputs, code, or figures for:\n"
    "1) Dimensional/unit mismatches or wrong physical constants/signs;\n"
    "2) Boundary condition, discretization, CFL, aliasing, or basis/mesh convergence flaws;\n"
    "3) Unphysical artifacts in results/plots or missing control benchmarks.\n"
    "Start with `VERDICT: PASS | WARN | BLOCK`, then list specific falsifiable findings."
)

_CRITIQUE_PROMPT_TEMPLATE = (
    "Below are blind independent analyses from peer models on the same scientific question:\n\n"
    "{peer_drafts}\n\n"
    "Critique any mathematical, physical, or numerical flaws in the peer proposals, "
    "identify where a minority insight is actually right, and state your refined recommendation "
    "in <= 250 words."
)


@dataclass
class PeerRunOutcome:
    """Result from one peer model/harness invocation."""

    spec: ModelSpec
    text: str
    usage: TokenUsage
    turns: int = 1
    trial_dir: Path | None = None
    error: str | None = None


def _load_context_attachments(
    raw_files: list[str],
    *,
    cwd: Path,
) -> tuple[str, list[ImageAttachment]]:
    text_blocks: list[str] = []
    images: list[ImageAttachment] = []

    for raw in raw_files:
        cleaned = str(raw or "").strip()
        if not cleaned:
            continue
        p = Path(cleaned).expanduser()
        target = p.resolve() if p.is_absolute() else (cwd / p).resolve()
        if not target.is_file():
            text_blocks.append(f"[Attachment missing: {target}]")
            continue
        ext = target.suffix.lower()
        if ext in _IMAGE_EXTS:
            try:
                b64 = base64.b64encode(target.read_bytes()).decode("ascii")
                images.append(
                    ImageAttachment(
                        media_type=_IMAGE_EXTS[ext],
                        data_base64=b64,
                        source_path=str(target),
                    )
                )
                text_blocks.append(f"[Attached image: {target}]")
            except OSError as exc:
                text_blocks.append(f"[Failed reading image {target}: {exc}]")
        else:
            try:
                body = target.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                text_blocks.append(f"[Failed reading {target}: {exc}]")
                continue
            if len(body) > MAX_ATTACHED_FILE_CHARS:
                body = (
                    body[:MAX_ATTACHED_FILE_CHARS]
                    + f"\n... [truncated at {MAX_ATTACHED_FILE_CHARS} chars]"
                )
            text_blocks.append(f'<file path="{target}">\n{body}\n</file>')

    return "\n\n".join(text_blocks), images


async def _run_single_peer_consult_or_audit(
    spec: ModelSpec,
    *,
    mode: str,
    user_text: str,
    images: list[ImageAttachment],
    ctx: ToolContext,
    reasoning_effort: str,
) -> PeerRunOutcome:
    sys_prompt = _AUDIT_SYSTEM_PROMPT if mode == "audit" else _CONSULT_SYSTEM_PROMPT
    try:
        backend = create_backend(
            spec,
            cwd=ctx.cwd,
            auth_path=ctx.auth_path,
            http_client=ctx.http_client,
        )
        msg_images = images if spec.supports_images else []
        res = await backend.stream_turn(
            system_prompt=sys_prompt,
            messages=[ChatMessage(role="user", text=user_text, images=msg_images)],
            tools=[],
            reasoning_effort=reasoning_effort,
            abort_event=ctx.abort_event,
        )
        if ctx.session is not None:
            ctx.session.record_peer_usage(
                spec_id=spec.spec_id, usage=res.usage, mode=mode
            )
        return PeerRunOutcome(
            spec=spec,
            text=res.message.text.strip(),
            usage=res.usage,
            turns=1,
        )
    except (BackendError, Exception) as exc:
        return PeerRunOutcome(
            spec=spec,
            text="",
            usage=TokenUsage(),
            turns=1,
            error=str(exc),
        )


async def _run_single_peer_delegate(
    spec: ModelSpec,
    *,
    task_text: str,
    images: list[ImageAttachment],
    workspace_mode: str,
    ctx: ToolContext,
    reasoning_effort: str,
) -> PeerRunOutcome:
    trial_dir: Path | None = None
    effective_cwd = ctx.cwd
    if workspace_mode == "isolated":
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", spec.spec_id).strip("-")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        trial_dir = (ctx.cwd / "projects" / "trials" / f"{stamp}_{slug}").resolve()
        trial_dir.mkdir(parents=True, exist_ok=True)
        effective_cwd = trial_dir
        registry = ToolRegistry(
            [ReadTool(), WriteTool(), EditTool(), BashTool(), WebSearchTool()]
        )
        ws_note = (
            f"You are working in an isolated trial directory `{trial_dir}` "
            f"(main project root is `{ctx.cwd}`; do NOT modify files outside `{trial_dir}`)."
        )
    else:
        registry = ToolRegistry([ReadTool(), WebSearchTool()])
        ws_note = f"You have read-only access (`read`, `web_search`) on `{ctx.cwd}`."

    sys_prompt = (
        "You are a focused scientific subagent delegated by the FermiLink Master Agent.\n"
        f"{ws_note}\n"
        "Complete your assigned task and return a concise, quantitative summary (<800 words) "
        "citing exact file paths, equations, or benchmark numbers."
    )

    total_usage = TokenUsage()
    sub_ctx = ToolContext(
        cwd=effective_cwd,
        session=None,
        config=ctx.config,
        abort_event=ctx.abort_event,
        on_status=None,
        hpc_active=ctx.hpc_active,
        auth_path=ctx.auth_path,
        http_client=ctx.http_client,
    )

    try:
        backend = create_backend(
            spec,
            cwd=effective_cwd,
            auth_path=ctx.auth_path,
            http_client=ctx.http_client,
        )
        # External CLI harnesses run their own tool loop in a single invocation
        max_loops = 1 if spec.backend == "harness" else MAX_DELEGATE_TURNS
        history: list[ChatMessage] = [
            ChatMessage(
                role="user",
                text=task_text,
                images=images if spec.supports_images else [],
            )
        ]
        final_text = ""
        turns_used = 0

        for _ in range(max_loops):
            if ctx.abort_event is not None and ctx.abort_event.is_set():
                break
            turns_used += 1
            turn_res = await backend.stream_turn(
                system_prompt=sys_prompt,
                messages=history,
                tools=registry.schemas(),
                reasoning_effort=reasoning_effort,
                abort_event=ctx.abort_event,
            )
            total_usage.add(turn_res.usage)
            history.append(turn_res.message)
            if turn_res.message.text.strip():
                final_text = turn_res.message.text.strip()
            if not turn_res.message.tool_calls:
                break

            tool_results = []
            for tc in turn_res.message.tool_calls:
                tr = await registry.execute_call(tc, sub_ctx)
                tool_results.append(tr)
            history.append(ChatMessage(role="tool", tool_results=tool_results))

        if ctx.session is not None and total_usage.total_tokens > 0:
            ctx.session.record_peer_usage(
                spec_id=spec.spec_id,
                usage=total_usage,
                mode="delegate",
            )
        return PeerRunOutcome(
            spec=spec,
            text=final_text or "(subagent finished without final text summary)",
            usage=total_usage,
            turns=turns_used,
            trial_dir=trial_dir,
        )
    except (BackendError, Exception) as exc:
        if ctx.session is not None and total_usage.total_tokens > 0:
            ctx.session.record_peer_usage(
                spec_id=spec.spec_id,
                usage=total_usage,
                mode="delegate",
            )
        return PeerRunOutcome(
            spec=spec,
            text="",
            usage=total_usage,
            turns=1,
            trial_dir=trial_dir,
            error=str(exc),
        )


async def run_peer_council(
    *,
    prompt: str,
    peers: list[ModelSpec],
    ctx: ToolContext,
    mode: str = "consult",
    files: list[str] | None = None,
    workspace_mode: str = "readonly",
    debate_round: bool = False,
    reasoning_effort: str = "high",
) -> list[PeerRunOutcome]:
    """Execute concurrent multi-provider peer consultation, audit, or subagent delegation."""
    attachment_text, images = _load_context_attachments(files or [], cwd=ctx.cwd)
    composed_prompt = (
        f"{prompt.strip()}\n\n{attachment_text}".strip()
        if attachment_text
        else prompt.strip()
    )

    sem = asyncio.Semaphore(MAX_CONCURRENT_PEERS)

    async def _guarded(spec: ModelSpec) -> PeerRunOutcome:
        async with sem:
            ctx.emit_status(f"peer_agents [{mode}] -> {spec.spec_id}")
            if mode == "delegate":
                return await _run_single_peer_delegate(
                    spec,
                    task_text=composed_prompt,
                    images=images,
                    workspace_mode=workspace_mode,
                    ctx=ctx,
                    reasoning_effort=reasoning_effort,
                )
            return await _run_single_peer_consult_or_audit(
                spec,
                mode=mode,
                user_text=composed_prompt,
                images=images,
                ctx=ctx,
                reasoning_effort=reasoning_effort,
            )

    outcomes = list(await asyncio.gather(*(_guarded(p) for p in peers)))

    # Optional adversarial cross-critique round (after blind independent first pass)
    valid_first_pass = [o for o in outcomes if not o.error and o.text]
    if debate_round and mode == "consult" and len(valid_first_pass) >= 2:
        draft_blocks = [
            f"### Peer {chr(65 + idx)} ({o.spec.provider})\n{o.text[:2500]}"
            for idx, o in enumerate(valid_first_pass)
        ]
        critique_input = (
            f"Original question:\n{prompt.strip()}\n\n"
            + _CRITIQUE_PROMPT_TEMPLATE.format(peer_drafts="\n\n".join(draft_blocks))
        )

        async def _critique_one(prev: PeerRunOutcome) -> PeerRunOutcome:
            if prev.error:
                return prev
            async with sem:
                ctx.emit_status(f"peer_agents [debate] -> {prev.spec.spec_id}")
                round2 = await _run_single_peer_consult_or_audit(
                    prev.spec,
                    mode="consult",
                    user_text=critique_input,
                    images=[],
                    ctx=ctx,
                    reasoning_effort=reasoning_effort,
                )
                if round2.error:
                    return prev
                combined_usage = TokenUsage()
                combined_usage.add(prev.usage)
                combined_usage.add(round2.usage)
                return PeerRunOutcome(
                    spec=prev.spec,
                    text=(
                        f"**Initial Independent Analysis:**\n{prev.text}\n\n"
                        f"**Cross-Critique & Synthesis:**\n{round2.text}"
                    ),
                    usage=combined_usage,
                    turns=2,
                )

        outcomes = list(await asyncio.gather(*(_critique_one(o) for o in outcomes)))

    return outcomes


def format_peer_outcomes_markdown(
    outcomes: list[PeerRunOutcome],
    *,
    mode: str,
) -> str:
    sections: list[str] = [
        f"## Multi-Provider Peer Report (`mode={mode}`, {len(outcomes)} model(s))",
        (
            "*Synthesis rule: Evaluate disagreements via physical conservation laws, "
            "dimensional analysis, and falsifiable evidence—never simple majority vote.*"
        ),
    ]
    for outcome in outcomes:
        header = f"### [{outcome.spec.display_label}]"
        if outcome.trial_dir is not None:
            header += f" (trial_dir: `{outcome.trial_dir}`)"
        if outcome.error:
            sections.append(f"{header} — ERROR\n{outcome.error}")
            continue
        tok_note = (
            f"({outcome.turns} turn(s), "
            f"in={outcome.usage.prompt_total_tokens}, out={outcome.usage.output_tokens}, "
            f"${outcome.usage.cost_usd:.4f})"
        )
        sections.append(f"{header} {tok_note}\n{outcome.text}")
    return "\n\n".join(sections)


class PeerAgentsTool(HarnessTool):
    """Master-orchestrated concurrent multi-provider consultation, audit, and subagent delegation."""

    @property
    def name(self) -> str:
        return "peer_agents"

    @property
    def summary(self) -> str:
        return (
            "Concurrently consult, audit, or delegate isolated subagent tasks "
            "across multiple LLM providers/harnesses"
        )

    @property
    def description(self) -> str:
        return (
            "Query multiple independent LLM providers or local CLI harnesses concurrently. "
            "Modes: `consult` (blind parallel scientific peer panel), `audit` (adversarial "
            "verification of equations/inputs/plots), or `delegate` (isolated context subagents)."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["consult", "audit", "delegate"],
                    "description": "Collaboration topology (`consult`, `audit`, or `delegate`).",
                },
                "prompt": {
                    "type": "string",
                    "description": "Self-contained scientific question, audit target, or subagent task.",
                },
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional file or plot (.png/.jpg) paths to attach as context.",
                },
                "models": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional explicit model specs (e.g. ['openai/gpt-5.4', "
                        "'gemini/gemini-2.5-pro', 'deepseek/deepseek-reasoner', 'harness:codex']). "
                        "Defaults to configured session peers."
                    ),
                },
                "workspace": {
                    "type": "string",
                    "enum": ["readonly", "isolated"],
                    "description": (
                        "For `delegate` mode: `readonly` (`read`+`web_search`) or "
                        "`isolated` (each peer runs in its own `projects/trials/<id>/` directory)."
                    ),
                },
                "debate_round": {
                    "type": "boolean",
                    "description": "If true in `consult` mode, runs an adversarial cross-critique round after blind pass.",
                },
            },
            "required": ["prompt"],
        }

    async def execute(
        self,
        arguments: dict[str, Any],
        ctx: ToolContext,
        *,
        tool_call_id: str = "",
    ) -> ToolResultBlock:
        prompt = str(arguments.get("prompt") or "").strip()
        if not prompt:
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content="Error: `prompt` is required.",
                is_error=True,
            )

        mode = str(arguments.get("mode") or "consult").strip().lower()
        if mode not in {"consult", "audit", "delegate"}:
            mode = "consult"

        raw_models = arguments.get("models")
        peers: list[ModelSpec] = []
        if isinstance(raw_models, list) and raw_models:
            for item in raw_models:
                if isinstance(item, str) and item.strip():
                    peers.append(parse_model_spec(item.strip()))
        elif ctx.config is not None and ctx.config.peers:
            peers = list(ctx.config.peers)

        if not peers:
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content=(
                    "No peer models configured or specified. Configure peers with `/peers add <provider/model>` "
                    "or pass explicit `models=[...]`."
                ),
                is_error=True,
            )

        files = [
            str(f).strip()
            for f in (arguments.get("files") or [])
            if isinstance(f, str) and str(f).strip()
        ]
        workspace_mode = str(arguments.get("workspace") or "readonly").strip().lower()
        if workspace_mode not in {"readonly", "isolated"}:
            workspace_mode = "readonly"
        debate_round = bool(arguments.get("debate_round", False))
        effort = ctx.config.reasoning_effort if ctx.config is not None else "high"

        outcomes = await run_peer_council(
            prompt=prompt,
            peers=peers,
            ctx=ctx,
            mode=mode,
            files=files,
            workspace_mode=workspace_mode,
            debate_round=debate_round,
            reasoning_effort=effort,
        )
        report_md = format_peer_outcomes_markdown(outcomes, mode=mode)
        all_failed = all(o.error is not None for o in outcomes)
        return ToolResultBlock(
            tool_call_id=tool_call_id,
            name=self.name,
            content=report_md,
            is_error=all_failed,
            details={
                "mode": mode,
                "peers": [o.spec.spec_id for o in outcomes],
                "errors": [o.error for o in outcomes if o.error],
            },
        )
