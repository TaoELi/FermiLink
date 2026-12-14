"""Interactive Pi-style `/` slash commands for the FermiLink scientific agent harness."""

from __future__ import annotations

import ast
import builtins
from dataclasses import dataclass
import difflib
from datetime import datetime, timezone
import getpass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
from typing import Any, Awaitable, Callable

from fermilink.harness.config import (
    CLI_HARNESS_DISPLAY_NAMES,
    PROVIDER_DISPLAY_NAMES,
    SUPPORTED_CLI_HARNESSES,
    delete_named_hpc_profile,
    discover_available_models,
    fetch_live_api_models,
    is_cli_harness_installed,
    list_cli_harness_models,
    load_saved_hpc_profiles,
    parse_model_spec,
    resolve_api_credentials,
    save_named_hpc_profile,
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
from fermilink.harness.backends import BackendError
from fermilink.harness.loop import HarnessRuntime
from fermilink.harness.packages_catalog import (
    auto_discover_scientific_package,
    build_active_packages_prompt_section,
    normalize_pkg_slug,
    probe_local_package_runtime,
    save_custom_package,
)
from fermilink.harness.prompt import (
    normalize_hpc_profile_dict,
    parse_hpc_profile_file,
    parse_inline_hpc_spec,
    probe_slurm_partitions,
)
from fermilink.harness.session import HarnessSession
from fermilink.harness.tools import (
    PeerRunOutcome,
    format_peer_outcomes_markdown,
    run_peer_council,
)
from fermilink.harness.tools.job_wait import (
    SLURM_FINAL_STATES,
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
    ("/worker", "Set Stage-2 worker for sandwich mode"),
    ("/reasoning", "Set reasoning level (off..max)"),
    ("/local", "Auto-setup & serve local LLM"),
    ("/peers", "Select concurrent peer agents"),
    ("/collab", "Set peer collaboration mode"),
    ("/coexplore", "Co-derive, implement & verify"),
    ("/council", "Query peer agents concurrently"),
    ("/pkg", "Ground domain scientific packages"),
    ("/hpc", "Auto-detect or set SLURM profile"),
    ("/jobs", "Show tracked PIDs & SLURM jobs"),
    ("/memory", "Manage job memory (~/.fermilink)"),
    ("/budget", "Set per-turn wall-clock budget (sec)"),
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
    "coexplore": "Complementary co-derivation + audit",
    "consult": "Parallel peer consultation",
    "audit": "Invariance & spec audit",
    "compete": "Isolated trial workdirs",
    "sandwich": "Frontier Stage 1+3, fast Stage-2 worker",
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
    followup_model_override: ModelSpec | None = None
    followup_effort_override: str | None = None
    ui_action: str | None = None
    post_turn_hook: Callable[[Callable[[str], None] | None], Awaitable[str | None]] | None = None


_AUDIT_CODE_PRIORITY_EXTS: dict[str, int] = {
    ".py": 0,
    ".json": 1,
    ".lean": 1,
    ".cpp": 1,
    ".cc": 1,
    ".c": 1,
    ".h": 2,
    ".hpp": 2,
    ".f90": 1,
    ".sh": 2,
    ".toml": 3,
    ".yaml": 3,
    ".yml": 3,
    ".csv": 3,
    ".txt": 4,
    ".md": 4,
}
_AUDIT_SKIP_DIRS = {
    ".git",
    "__pycache__",
    ".fermilink",
    ".pytest_cache",
    "node_modules",
    ".venv",
    ".lake",
}
_VERDICT_TOKEN_RE = re.compile(
    r"\bVERDICT\b\s*[:\-–—=]?\s*(PASS|WARN|BLOCK)\b", re.IGNORECASE
)
_VERDICT_NEGATION_RE = re.compile(
    r"\b(?:cannot|can't|can not|not|unable|withhold|refuse|no)\b[^.\n]{0,30}$", re.IGNORECASE
)
_VERDICT_SEVERITY = {"PASS": 0, "WARN": 1, "BLOCK": 2}
_SNAPSHOT_MAX_DEPTH = 6
_SNAPSHOT_MAX_FILES = 20_000
_SNAPSHOT_HASH_MAX_BYTES = 262_144
_READ_ONLY_STAMP_PREFIX = "ro|"

WorkspaceStampValue = int | tuple[int, str]


def _extract_stamp_mtime_and_sha(val: WorkspaceStampValue) -> tuple[int, str]:
    """Return `(mtime_ns, content_tag)`; the tag is a sha256 or `size:<bytes>` for large files."""
    if isinstance(val, tuple) and len(val) == 2:
        tag = str(val[1])
        if tag.startswith(_READ_ONLY_STAMP_PREFIX):
            tag = tag[len(_READ_ONLY_STAMP_PREFIX) :]
        return int(val[0]), tag
    return int(val), ""


def _stamp_was_read_only(val: WorkspaceStampValue) -> bool:
    return (
        isinstance(val, tuple)
        and len(val) == 2
        and str(val[1]).startswith(_READ_ONLY_STAMP_PREFIX)
    )


def _stamp_file(path: Path, st: os.stat_result) -> tuple[int, str]:
    """Fingerprint a file: sha256 for small text-like files, size otherwise (no large reads)."""
    tag = f"size:{st.st_size}"
    if (
        st.st_size <= _SNAPSHOT_HASH_MAX_BYTES
        and path.suffix.lower() in _AUDIT_CODE_PRIORITY_EXTS
    ):
        try:
            tag = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            pass
    if not os.access(path, os.W_OK):
        tag = _READ_ONLY_STAMP_PREFIX + tag
    return st.st_mtime_ns, tag


def snapshot_workspace_deliverables(cwd: Path) -> dict[Path, tuple[int, str]]:
    """Fingerprint the files under `cwd` before a turn so changes can be detected afterwards.

    Every regular file is covered regardless of type or size (large and binary files by size and
    modification time, small text files by content hash). Files that are read-only for the user
    are remembered as protected. Hidden tool directories are skipped.
    """
    snap: dict[Path, tuple[int, str]] = {}
    root = cwd.resolve()
    if not root.is_dir():
        return snap

    def _walk(cur: Path, depth: int) -> None:
        if depth > _SNAPSHOT_MAX_DEPTH or len(snap) >= _SNAPSHOT_MAX_FILES:
            return
        try:
            entries = list(os.scandir(cur))
        except OSError:
            return
        for entry in entries:
            if entry.name in _AUDIT_SKIP_DIRS or entry.name.startswith(".fermilink"):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    _walk(Path(entry.path), depth + 1)
                elif entry.is_file(follow_symlinks=False):
                    if len(snap) >= _SNAPSHOT_MAX_FILES:
                        return
                    p = Path(entry.path)
                    snap[p.resolve()] = _stamp_file(p, entry.stat(follow_symlinks=False))
            except OSError:
                continue

    _walk(root, 0)
    return snap


def _stamp_changed(before: WorkspaceStampValue, after: tuple[int, str]) -> bool:
    prev_ns, prev_tag = _extract_stamp_mtime_and_sha(before)
    cur_ns, cur_tag = _extract_stamp_mtime_and_sha(after)
    if prev_tag and cur_tag and not prev_tag.startswith("size:") and not cur_tag.startswith("size:"):
        return prev_tag != cur_tag
    if prev_tag.startswith("size:") or cur_tag.startswith("size:"):
        return prev_tag != cur_tag or cur_ns != prev_ns
    return cur_ns > prev_ns


def collect_workspace_changes(
    cwd: Path,
    before: dict[Path, WorkspaceStampValue],
) -> tuple[list[str], list[str], list[str]]:
    """Return `(created, modified, deleted)` relative paths since the `before` snapshot."""
    after = snapshot_workspace_deliverables(cwd)
    root = cwd.resolve()

    def _rel(path: Path) -> str:
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            return str(path)

    created = sorted(_rel(p) for p in after if p not in before)
    modified = sorted(
        _rel(p) for p, stamp in after.items() if p in before and _stamp_changed(before[p], stamp)
    )
    deleted = sorted(_rel(p) for p in before if p not in after and not p.exists())
    return created, modified, deleted


def collect_modified_deliverables(
    cwd: Path,
    before: dict[Path, WorkspaceStampValue],
    *,
    max_files: int = 4,
) -> list[str]:
    """Return up to `max_files` new or modified text/code files, most relevant first, for peer review."""
    after = snapshot_workspace_deliverables(cwd)
    root = cwd.resolve()
    changed: list[tuple[int, int, str]] = []
    for path, stamp in after.items():
        if path.suffix.lower() not in _AUDIT_CODE_PRIORITY_EXTS:
            continue
        prev_entry = before.get(path)
        if prev_entry is not None and not _stamp_changed(prev_entry, stamp):
            continue
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            rel = str(path)
        prio = _AUDIT_CODE_PRIORITY_EXTS.get(path.suffix.lower(), 5)
        changed.append((prio, -stamp[0], rel))
    changed.sort()
    return [rel for _prio, _neg_mt, rel in changed[:max_files]]


def _find_non_finite_json_paths(obj: Any, path: str = "$") -> list[str]:
    """Locate NaN/Infinity numbers in parsed JSON (strings are left alone)."""
    bad: list[str] = []
    if isinstance(obj, float) and not math.isfinite(obj):
        return [f"{path}={obj}"]
    if isinstance(obj, dict):
        for k, v in obj.items():
            bad.extend(_find_non_finite_json_paths(v, f"{path}.{k}"))
            if len(bad) >= 6:
                break
    elif isinstance(obj, list):
        for idx, v in enumerate(obj):
            bad.extend(_find_non_finite_json_paths(v, f"{path}[{idx}]"))
            if len(bad) >= 6:
                break
    return bad[:6]


def _summarize_paths(paths: list[str], *, limit: int = 8) -> str:
    shown = ", ".join(f"`{p}`" for p in paths[:limit])
    extra = len(paths) - limit
    return f"{shown} (+{extra} more)" if extra > 0 else shown


def run_deterministic_deliverable_preflight(
    cwd: Path,
    pre_snapshot: dict[Path, WorkspaceStampValue],
    changed_files: list[str] | None = None,
) -> tuple[list[str], bool]:
    """Check the files a turn touched, without a model call.

    Critical findings (these trigger a fix-up turn):
      - a file that was read-only before the turn was modified or deleted;
      - a new or modified Python file does not parse.
    Warnings and notes (reported to the reviewer and the user, never critical on their own):
      - other pre-existing files that were deleted or modified;
      - a new or modified `.json` file that is not valid JSON or contains NaN/Infinity.

    Returns `(findings, has_critical_defect)`.
    """
    root = cwd.resolve()
    findings: list[str] = []
    has_critical = False

    created, modified, deleted = collect_workspace_changes(root, pre_snapshot)

    def _was_protected(rel: str) -> bool:
        stamp = pre_snapshot.get((root / rel).resolve())
        return stamp is not None and _stamp_was_read_only(stamp)

    protected_hit = [rel for rel in [*modified, *deleted] if _was_protected(rel)]
    for rel in protected_hit:
        has_critical = True
        action = "deleted" if rel in deleted else "modified"
        findings.append(
            f"[CRITICAL:PROTECTED_FILE_CHANGED] Read-only file `{rel}` was {action} "
            "(restore it; write results to new files instead)."
        )
    other_deleted = [rel for rel in deleted if rel not in protected_hit]
    if other_deleted:
        findings.append(
            f"[WARN:DELETED_FILES] Pre-existing file(s) deleted this turn: {_summarize_paths(other_deleted)}."
        )
    other_modified = [rel for rel in modified if rel not in protected_hit]
    if other_modified:
        findings.append(
            f"[NOTE:MODIFIED_FILES] Pre-existing file(s) modified this turn: {_summarize_paths(other_modified)}."
        )

    target_rels = (
        list(changed_files) if changed_files is not None else sorted({*created, *modified})
    )
    for rel in target_rels[:400]:
        fpath = (root / rel).resolve()
        if not fpath.is_file():
            continue
        suffix = fpath.suffix.lower()
        if suffix not in {".py", ".json"}:
            continue
        try:
            raw_txt = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        if suffix == ".py":
            try:
                ast.parse(raw_txt, filename=rel)
            except SyntaxError as exc:
                has_critical = True
                findings.append(
                    f"[CRITICAL:PYTHON_SYNTAX_ERROR] `{rel}` line {exc.lineno or '?'}: {exc.msg}"
                )
        else:
            try:
                parsed_json = json.loads(raw_txt)
            except json.JSONDecodeError as exc:
                findings.append(f"[WARN:INVALID_JSON] `{rel}` does not parse as JSON: {exc}")
                continue
            non_finite = _find_non_finite_json_paths(parsed_json)
            if non_finite:
                findings.append(
                    f"[WARN:NON_FINITE_JSON] `{rel}` contains NaN/Infinity values: {', '.join(non_finite)}"
                )

    return findings, has_critical


def resolve_sandwich_stage2_target(
    runtime: HarnessRuntime,
) -> tuple[ModelSpec | None, str | None]:
    """Return `(model_override, effort_override)` for Stage-2 implementation when `sandwich` routing is active.

    """
    is_sandwich = (
        runtime.config.collab_mode == "sandwich" or runtime.config.worker is not None
    )
    if not is_sandwich:
        return None, None

    cur_eff = runtime.config.reasoning_effort
    step_down_map = {
        "max": "high",
        "xhigh": "high",
        "high": "medium",
    }
    if runtime.config.worker is not None:
        worker_eff = "medium" if cur_eff in {"high", "xhigh", "max"} else cur_eff
        return runtime.config.worker, worker_eff

    return None, step_down_map.get(cur_eff, cur_eff)


def extract_peer_verdict(text: str) -> str | None:
    """Return `PASS`, `WARN`, or `BLOCK` from a reviewer's reply, or None when it gives no verdict.

    Markdown emphasis is ignored. When a reply states more than one verdict, the most severe
    one wins, so a per-file PASS cannot hide an overall BLOCK. A verdict that is only mentioned
    in a negation ("cannot give VERDICT: PASS") does not count.
    """
    cleaned = re.sub(r"[*_`#>]", "", text or "")
    found: list[str] = []
    for m in _VERDICT_TOKEN_RE.finditer(cleaned):
        if _VERDICT_NEGATION_RE.search(cleaned[max(0, m.start() - 40) : m.start()]):
            continue
        found.append(m.group(1).upper())
    if not found:
        return None
    return max(found, key=lambda v: _VERDICT_SEVERITY[v])


def classify_peer_audit(outcomes: list[PeerRunOutcome]) -> tuple[str, int, int]:
    """Summarize a peer audit as `(overall, n_reviews, n_peers)`.

    `overall` is one of:
      - `"remediate"`: a reviewer said WARN or BLOCK, or the only reviews gave no clear verdict;
      - `"pass"`: at least one reviewer said PASS and none said WARN or BLOCK;
      - `"inconclusive"`: no reviewer produced a review (errors, timeouts, empty replies).
    """
    n_peers = len(outcomes)
    reviews = [
        o.text.strip()
        for o in outcomes
        if not o.error and isinstance(o.text, str) and o.text.strip()
    ]
    if not reviews:
        return "inconclusive", 0, n_peers
    verdicts = [extract_peer_verdict(txt) for txt in reviews]
    if any(v in {"WARN", "BLOCK"} for v in verdicts):
        return "remediate", len(reviews), n_peers
    if any(v == "PASS" for v in verdicts):
        return "pass", len(reviews), n_peers
    return "remediate", len(reviews), n_peers


def peer_audit_requires_remediation(outcomes: list[PeerRunOutcome]) -> bool:
    """Return True when the peer audit calls for a fix-up turn (see `classify_peer_audit`)."""
    return classify_peer_audit(outcomes)[0] == "remediate"


async def run_coexplore_post_audit(
    *,
    runtime: HarnessRuntime,
    question: str,
    peers: list[ModelSpec],
    pre_snapshot: dict[Path, WorkspaceStampValue],
    emit: Callable[[str], None],
) -> str | None:
    """Execute Stage-3 Zero-Token Deterministic Preflight + Cross-Family Peer Audit after `/coexplore` Stage 2.

    Returns a targeted Stage-3b Master remediation prompt if `WARN`/`BLOCK` or critical preflight defect is raised,
    or `None` on `PASS`.
    """
    all_changed = collect_modified_deliverables(
        runtime.cwd, pre_snapshot, max_files=8
    )
    changed_files = all_changed[:4]
    preflight_findings, has_critical_preflight = run_deterministic_deliverable_preflight(
        runtime.cwd, pre_snapshot, changed_files=all_changed
    )
    preflight_block = (
        "Deterministic Stage-3 Preflight Checks:\n"
        + "\n".join(f"- {item}" for item in preflight_findings)
        if preflight_findings
        else ""
    )

    if not peers:
        if preflight_block:
            emit(f"\n[Stage 3 — Deterministic Deliverable Preflight]\n{preflight_block}")
        if not has_critical_preflight:
            return None
        return (
            "[Stage 3b — Deterministic Preflight Remediation]\n"
            f"Zero-token deterministic deliverable checks flagged critical defects for:\n{question}\n\n"
            f"{preflight_block}\n\n"
            "Fix all critical defects immediately, re-execute to regenerate valid deliverables, and report the verified final state."
        )

    files_clause = (
        f"Attached created/modified workspace deliverables: {', '.join(changed_files)}"
        if changed_files
        else "Inspect the generated workspace deliverables directly."
    )
    preflight_prompt_section = f"\n{preflight_block}\n\n" if preflight_block else "\n"
    audit_prompt = (
        f"Stage-3 Post-Execution Scientific & Invariant Audit for goal:\n{question}\n\n"
        f"{files_clause}{preflight_prompt_section}"
        "Audit the actual code and generated output files for:\n"
        "1) Errors in governing equations, units, signs, symmetries, or conservation laws;\n"
        "2) Numerical soundness: convergence, resolution, time-step and tolerance choices, boundary and initial conditions, and off-by-one loop or indexing errors;\n"
        "3) Whether the results support the stated conclusions, including limiting cases and sanity checks;\n"
        "4) Whether the work matches what was asked and leaves input or reference data unaltered."
    )

    animator = FermiCartoonAnimator(enabled=runtime.config.animations)
    peer_names = ", ".join(p.display_label for p in peers)
    animator.start("council", f"Stage-3 Audit: {peer_names}")
    try:
        ctx = runtime.make_tool_context(
            on_status=lambda s: animator.set_state("council", s)
        )
        outcomes = await run_peer_council(
            prompt=audit_prompt,
            peers=peers,
            ctx=ctx,
            mode="audit",
            files=changed_files,
            debate_round=False,
            reasoning_effort=runtime.config.reasoning_effort,
        )
    finally:
        await animator.stop()

    peer_report = format_peer_outcomes_markdown(outcomes, mode="audit")
    report = f"{preflight_block}\n\n{peer_report}".strip() if preflight_block else peer_report
    emit(f"\n[Stage 3 — Post-Execution Cross-Family Audit]\n{report}")

    overall, n_reviews, n_peers = classify_peer_audit(outcomes)

    def _note_in_memory(line: str) -> None:
        mem_p = runtime.memory_path
        if mem_p is None or not mem_p.is_file():
            return
        try:
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            with mem_p.open("a", encoding="utf-8") as fh:
                fh.write(f"\n- {stamp}: {line}\n")
        except OSError:
            pass

    scope = ", ".join(changed_files) or "workspace"
    if not has_critical_preflight and overall == "pass":
        _note_in_memory(
            f"Stage-3 peer audit VERDICT: PASS ({n_reviews} of {n_peers} reviewer(s) responded; {scope})."
        )
        return None

    if not has_critical_preflight and overall == "inconclusive":
        # No reviewer answered: this is not a pass, and there is nothing to act on.
        emit(
            f"\n[Stage 3 — Audit incomplete] None of the {n_peers} reviewer(s) returned a review "
            "(errors, timeouts, or empty replies). The result has NOT been independently checked; "
            "run `/council --audit <question>` to retry."
        )
        _note_in_memory(
            f"Stage-3 peer audit INCOMPLETE: 0 of {n_peers} reviewer(s) responded ({scope}); result not independently checked."
        )
        return None

    return (
        "[Stage 3b — Post-Execution Peer Audit Remediation]\n"
        f"The independent review raised points about our results for:\n{question}\n\n"
        f"{report}\n\n"
        "Judge each point on its merits against the governing equations, conservation laws, and the "
        "stated task, and set aside any that is a false positive. Apply minimal fixes, re-run to "
        "regenerate and verify the affected results, and concisely report the verified final state."
    )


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

        if sub in {"help", "-h", "--help", "?"}:
            emit(
                "Usage: `/local` (menu), `/local auto [model]`, `/local plan [model]`, "
                "`/local status`, `/local stop`."
            )
            return SlashCommandResult()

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
            if val not in {"on", "true", "1", "yes", "off", "false", "0", "no"}:
                emit("Usage: `/anim` (toggle), `/anim on`, or `/anim off`")
                return SlashCommandResult()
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
        if prov not in PROVIDER_DISPLAY_NAMES:
            emit(
                f"Error: unknown provider `{prov}`. Nothing was saved. "
                f"Providers: {', '.join(PROVIDER_DISPLAY_NAMES)}."
            )
            return SlashCommandResult()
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

    if cmd == "/worker":
        sub = args[0].strip() if args else ""
        low_sub = sub.lower()
        if not sub or low_sub == "status":
            if not sub and is_real_tty():
                picked_w = await pick_model_spec_interactively(
                    runtime,
                    current_spec=runtime.config.worker or runtime.config.master,
                    stage1_title="Select Stage-2 Implementation Worker (/worker)",
                )
                if picked_w is not None:
                    runtime.config.worker = picked_w
                    runtime.config.collab_mode = "sandwich"
                    runtime.persist_config()
                    emit(
                        f"Stage-2 worker -> `{picked_w.display_label}` (collab_mode -> `sandwich`)."
                    )
                return SlashCommandResult()
            cur_w = (
                runtime.config.worker.display_label
                if runtime.config.worker is not None
                else f"stepped-down master (`{runtime.config.master.display_label}`)"
            )
            emit(
                f"Sandwich Stage-2 worker: {cur_w} • Collaboration mode: `{runtime.config.collab_mode}`\n"
                "Usage: `/worker <model_spec>` | `/worker auto` | `/worker off`"
            )
            return SlashCommandResult()

        if low_sub in {"off", "none", "clear", "disable"}:
            runtime.config.worker = None
            runtime.persist_config()
            emit("Cleared explicit Stage-2 worker.")
            return SlashCommandResult()

        if low_sub == "auto":
            env = probe_local_llm_environment(runtime.cwd)
            bound_local: ModelSpec | None = None
            for srv in env.running_servers:
                for mid in srv.models:
                    if not any(skip in mid.lower() for skip in ("embed", "rerank", "bge-")):
                        bound_local = ModelSpec(
                            backend="api",
                            provider="local",
                            model_id=mid,
                            context_window=128_000,
                            base_url=srv.base_url,
                            role_hint="local-worker",
                        )
                        break
                if bound_local is not None:
                    break
            runtime.config.worker = bound_local
            runtime.config.collab_mode = "sandwich"
            runtime.persist_config()
            if bound_local is not None:
                emit(
                    f"Auto-bound live local Stage-2 worker `{bound_local.display_label}` at `{bound_local.base_url}` (collab_mode -> `sandwich`)."
                )
            else:
                emit(
                    f"Enabled `sandwich` routing (Stage 2 runs `{runtime.config.master.display_label}` at stepped-down reasoning effort; start a local vLLM/Ollama server to offload Stage 2 locally)."
                )
            return SlashCommandResult()

        try:
            w_spec = parse_model_spec(sub)
        except ValueError as exc:
            emit(f"Error: {exc}")
            return SlashCommandResult()
        runtime.config.worker = w_spec
        runtime.config.collab_mode = "sandwich"
        runtime.persist_config()
        emit(
            f"Stage-2 worker -> `{w_spec.display_label}` (collab_mode -> `sandwich`)."
        )
        return SlashCommandResult()

    if cmd == "/budget":
        budget_scope_note = (
            "With an agent CLI, the run is asked to wrap up at 75% and stopped at the limit. "
            "With API and local models, the limit is checked between steps, so a command that "
            "is already running is not cut off."
        )
        if not args:
            cur_b = runtime.config.turn_budget_sec
            if cur_b > 0:
                emit(
                    f"Active per-turn wall-clock budget: `{cur_b}s` "
                    f"(wrap-up notice at `{int(cur_b * 0.75)}s`). {budget_scope_note}"
                )
            else:
                emit(
                    "Per-turn wall-clock budget: `off` (unbounded).\n"
                    "Usage: `/budget <seconds>` (e.g. `/budget 900`) or `/budget off`"
                )
            return SlashCommandResult()
        raw_b = args[0].strip().lower()
        if raw_b in {"off", "none", "0", "clear", "disable"}:
            runtime.config.turn_budget_sec = 0
            runtime.persist_config()
            emit("Per-turn wall-clock budget turned OFF.")
            return SlashCommandResult()
        try:
            sec_val = max(0, int(float(raw_b)))
        except (ValueError, OverflowError):
            emit("Usage: `/budget <seconds>` or `/budget off`")
            return SlashCommandResult()
        runtime.config.turn_budget_sec = sec_val
        runtime.persist_config()
        if sec_val > 0:
            emit(
                f"Per-turn wall-clock budget -> `{sec_val}s` "
                f"(wrap-up notice at `{int(sec_val * 0.75)}s`). {budget_scope_note}"
            )
        else:
            emit("Per-turn wall-clock budget turned OFF.")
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
                    "Usage: `/coexplore [--debate] [--no-audit] <scientific research goal or problem>`"
                )
            else:
                emit(
                    "Usage: `/council [--coexplore | --audit | --debate] [--no-synth] <scientific question>`"
                )
            return SlashCommandResult()

        debate = False
        no_synth = False
        no_audit = False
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
            elif flag == "--no-audit":
                no_audit = True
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

        pre_coexplore_snapshot = (
            snapshot_workspace_deliverables(runtime.cwd)
            if (is_coexplore_cmd and not no_audit)
            else {}
        )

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

        stage2_model_override: ModelSpec | None = None
        stage2_effort_override: str | None = None
        if is_coexplore_cmd:
            stage2_model_override, stage2_effort_override = resolve_sandwich_stage2_target(
                runtime
            )
            is_sandwich_exec = (
                stage2_model_override is not None or stage2_effort_override is not None
            )
            sandwich_clause = (
                "\nSANDWICH STAGE-2 EXECUTION MODE: Stage 1 frontier equations and invariants are already derived above — "
                "do NOT re-derive them from scratch; implement, execute, and verify all deliverables directly and concisely.\n"
                if is_sandwich_exec
                else ""
            )
            mem_ref = runtime.memory_path
            mem_clause = (
                f" (recording key parameters/results in `{mem_ref}` if present)"
                if mem_ref is not None
                else ""
            )
            synthesis_prompt = (
                f"Execute our 3-stage Collaborative Scientific Co-Exploration workflow for:\n{question}\n\n"
                f"{report}\n\n"
                "NOTE: Stage 1 peer co-exploration is ALREADY complete in the Multi-Provider Peer Report above. "
                "Do NOT invoke `fermilink-peer` or `peer_agents` in `coexplore`/`consult` mode again before "
                f"implementing; proceed directly through:{sandwich_clause}\n"
                "1) **Co-Derive & Synthesize:** Combine the strongest complementary mathematical derivations, "
                "conservation laws, and numerical/algorithmic structures from the peer insights above with your own "
                "first-principles analysis (resolving any tensions via dimensional analysis & exact invariants).\n"
                "2) **Implement & Execute:** Write clean, reproducible code/derivations and execute the calculation or "
                f"simulation immediately{mem_clause}.\n"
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
        post_hook: (
            Callable[[Callable[[str], None] | None], Awaitable[str | None]] | None
        ) = None
        if is_coexplore_cmd and not no_audit:
            active_peers_for_audit = list(peers)

            async def _coexplore_stage3_hook(
                emit_override: Callable[[str], None] | None = None,
            ) -> str | None:
                return await run_coexplore_post_audit(
                    runtime=runtime,
                    question=question,
                    peers=active_peers_for_audit,
                    pre_snapshot=pre_coexplore_snapshot,
                    emit=emit_override or emit,
                )

            post_hook = _coexplore_stage3_hook

        return SlashCommandResult(
            handled=True,
            followup_master_prompt=synthesis_prompt,
            followup_model_override=stage2_model_override,
            followup_effort_override=stage2_effort_override,
            post_turn_hook=post_hook,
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

        if sub in {"off", "none", "clear"}:
            runtime.config.pinned_packages = []
            runtime.persist_config()
            runtime.refresh_resources()
            emit("Package selection turned off; the agent gets no package-specific context.")
            return SlashCommandResult()

        pkg_usage = (
            "Usage: `/pkg` (interactive), `/pkg <id> [id ...]`, `/pkg add <name> [url]`, "
            "`/pkg remove <id>`, `/pkg list`, `/pkg info [id]`, or `/pkg off`."
        )
        if sub in {"help", "-h", "--help", "?", "auto", "on"}:
            emit(pkg_usage)
            return SlashCommandResult()

        if sub in {"remove", "rm", "unpin"}:
            targets = [normalize_pkg_slug(a) for a in args[1:] if normalize_pkg_slug(a)]
            if not targets:
                emit("Usage: `/pkg remove <id> [id ...]`")
                return SlashCommandResult()
            current = list(runtime.config.pinned_packages)
            missing = [t for t in targets if t not in current]
            runtime.config.pinned_packages = [c for c in current if c not in targets]
            runtime.persist_config()
            runtime.refresh_resources()
            kept = ", ".join(runtime.config.pinned_packages) or "off"
            note = f" (not active: {', '.join(missing)})" if missing else ""
            emit(f"Active scientific packages -> {kept}{note}")
            return SlashCommandResult()

        # `/pkg <id1> [id2...]`: activate packages from the catalog. Unknown names are not
        # registered automatically (a typo would be saved as a new package); use `/pkg add`.
        activated: list[str] = []
        unknown: list[str] = []
        for raw_tok in args:
            slug = normalize_pkg_slug(raw_tok)
            if not slug:
                continue
            if slug not in runtime.package_catalog:
                unknown.append(raw_tok)
            else:
                activated.append(slug)
        if unknown:
            hints = []
            for name in unknown:
                close = difflib.get_close_matches(
                    normalize_pkg_slug(name), list(runtime.package_catalog), n=3, cutoff=0.6
                )
                suggestion = f" Did you mean: {', '.join(close)}?" if close else ""
                hints.append(f"`{name}` is not in the package catalog.{suggestion}")
            emit(
                "\n".join(hints)
                + "\nNothing was changed. To register a new package, run `/pkg add <name> [url]`."
            )
            return SlashCommandResult()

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
        store_path = runtime.hpc_profiles_store_path

        def _format_active_hpc() -> str:
            if runtime.hpc_profile_path is None or not isinstance(
                runtime.hpc_profile_data, dict
            ):
                parts = probe_slurm_partitions()
                det = (
                    "Detected SLURM partitions: "
                    + ", ".join(
                        f"{p.name}{'*' if p.is_default else ''} ({p.summary_detail})"
                        for p in parts
                    )
                    if parts
                    else "No local `sinfo` partitions detected."
                )
                return (
                    "HPC SLURM profile: inactive.\n"
                    f"  {det}\n"
                    "  Quick setup (no JSON file needed):\n"
                    "    `/hpc auto`                                  (auto-detect via sinfo)\n"
                    "    `/hpc <partition> [--cpus-per-task=4 ...]`   (direct partition + sbatch flags)\n"
                    "    `/hpc save <name> <partition> [flags...]`    (save reusable cluster profile)\n"
                    "    `/hpc <profile.toml|yaml|json>`              (load from config file)"
                )
            d = runtime.hpc_profile_data
            pname = d.get("profile_name")
            title = (
                f"{pname} ({runtime.hpc_profile_path})"
                if pname
                else str(runtime.hpc_profile_path)
            )
            lines = [
                f"Active HPC profile: {title}",
                f"  partition: {d.get('slurm_default_partition') or ''}",
                f"  defaults:  {d.get('slurm_defaults') or '(none)'}",
            ]
            if d.get("slurm_resource_policy"):
                lines.append(f"  policy:    {d.get('slurm_resource_policy')}")
            return "\n".join(lines)

        if not args and is_real_tty():
            live_parts = probe_slurm_partitions()
            saved_profiles = load_saved_hpc_profiles(profiles_path=store_path)
            cur_data = runtime.hpc_profile_data or {}
            cur_part = str(cur_data.get("slurm_default_partition") or "")
            cur_name = str(cur_data.get("profile_name") or "")
            hpc_items: list[ChoiceItem[str]] = []
            for p in live_parts:
                def_tag = " (default)" if p.is_default else ""
                hpc_items.append(
                    ChoiceItem(
                        value=f"part:{p.name}",
                        label=f"⚡ SLURM partition: {p.name}{def_tag}",
                        detail=p.summary_detail,
                        badge="AUTO",
                        current=(cur_part == p.name and not cur_name),
                    )
                )
            for sname, sdata in sorted(saved_profiles.items()):
                norm_s = normalize_hpc_profile_dict(sdata) or sdata
                spart = norm_s.get("slurm_default_partition", "")
                sdef = norm_s.get("slurm_defaults", "")
                hpc_items.append(
                    ChoiceItem(
                        value=f"saved:{sname}",
                        label=f"★ Saved profile: {sname}",
                        detail=f"partition={spart} {sdef}".strip(),
                        badge="SAVED",
                        current=(cur_name == sname),
                    )
                )
            hpc_items.extend(
                [
                    ChoiceItem(
                        value="custom",
                        label="✎ Configure partition & sbatch flags...",
                        detail="Inline setup without writing JSON",
                    ),
                    ChoiceItem(
                        value="file",
                        label="📂 Load profile file (.toml / .yaml / .json)...",
                        detail="Import existing cluster profile",
                    ),
                    ChoiceItem(
                        value="off",
                        label="⏻ Disable HPC profile (hpc: off)",
                        detail="Run commands locally",
                        current=(runtime.hpc_profile_path is None),
                    ),
                ]
            )
            sub_txt = (
                f"Active: {cur_part} ({cur_data.get('slurm_defaults') or 'no extra flags'})"
                if cur_part
                else "Active: off"
            )
            picked = interactive_select(
                "SLURM / HPC Profile (/hpc)", hpc_items, subtitle=sub_txt
            )
            if picked is None:
                return SlashCommandResult()
            if picked == "off":
                args = ["off"]
                arg_rest = "off"
            elif picked.startswith("saved:"):
                sname = picked.split(":", 1)[1]
                args = ["use", sname]
                arg_rest = f"use {sname}"
            elif picked.startswith("part:"):
                pname = picked.split(":", 1)[1]
                try:
                    extra_flags = builtins.input(
                        f"Optional sbatch defaults for `{pname}` (e.g. --cpus-per-task=4 --time=02:00:00, Enter for none): "
                    ).strip()
                except (EOFError, KeyboardInterrupt):
                    return SlashCommandResult()
                spec_line = f"{pname} {extra_flags}".strip()
                parsed_p = parse_inline_hpc_spec(spec_line)
                if parsed_p is not None:
                    save_named_hpc_profile(pname, parsed_p, profiles_path=store_path)
                    runtime.config.hpc_profile = parsed_p
                    runtime.config.hpc_profile_path = pname
                    runtime.persist_config()
                    runtime.refresh_resources()
                    emit(_format_active_hpc())
                return SlashCommandResult()
            elif picked == "custom":
                try:
                    part_in = builtins.input(
                        "SLURM partition name (e.g. regular, gpu): "
                    ).strip()
                    if not part_in:
                        return SlashCommandResult()
                    flags_in = builtins.input(
                        "Default sbatch flags (e.g. --account=lab --gres=gpu:1 --time=04:00:00, Enter for none): "
                    ).strip()
                    policy_in = builtins.input(
                        "Optional cluster resource policy note (Enter to skip): "
                    ).strip()
                    save_as = builtins.input(
                        f"Save as named profile [{part_in}]: "
                    ).strip() or part_in
                except (EOFError, KeyboardInterrupt):
                    return SlashCommandResult()
                built = normalize_hpc_profile_dict(
                    {
                        "partition": part_in,
                        "defaults": flags_in,
                        "policy": policy_in,
                        "profile_name": save_as,
                    }
                )
                if built is not None:
                    save_named_hpc_profile(save_as, built, profiles_path=store_path)
                    runtime.config.hpc_profile = built
                    runtime.config.hpc_profile_path = save_as
                    runtime.persist_config()
                    runtime.refresh_resources()
                    emit(_format_active_hpc())
                return SlashCommandResult()
            elif picked == "file":
                try:
                    fpath_in = builtins.input(
                        "Path to HPC profile (.toml / .yaml / .json): "
                    ).strip()
                except (EOFError, KeyboardInterrupt):
                    return SlashCommandResult()
                if not fpath_in:
                    return SlashCommandResult()
                args = [fpath_in]
                arg_rest = fpath_in

        if not args or args[0].lower() in {"show", "status"}:
            emit(_format_active_hpc())
            return SlashCommandResult()

        sub_hpc = args[0].lower()
        if sub_hpc in {"off", "clear", "none", "disable"}:
            runtime.config.hpc_profile = None
            runtime.config.hpc_profile_path = "off"
            runtime.persist_config()
            runtime.refresh_resources()
            emit("Disabled HPC SLURM profile.")
            return SlashCommandResult()

        if sub_hpc == "list":
            saved_profiles = load_saved_hpc_profiles(profiles_path=store_path)
            live_parts = probe_slurm_partitions()
            lines = ["Saved HPC Profiles (`~/.fermilink/hpc_profiles.json`):"]
            if saved_profiles:
                for sname, sdata in sorted(saved_profiles.items()):
                    norm_s = normalize_hpc_profile_dict(sdata) or sdata
                    lines.append(
                        f"  • {sname:<18} partition={norm_s.get('slurm_default_partition', '')}  "
                        f"defaults={norm_s.get('slurm_defaults') or '(none)'}"
                    )
            else:
                lines.append("  (none saved yet — run `/hpc save <name> <partition> [sbatch_flags...]`)")
            lines.append("\nLive Detected SLURM Partitions (`sinfo`):")
            if live_parts:
                for p in live_parts:
                    star = "*" if p.is_default else " "
                    lines.append(f"  • {p.name}{star:<17} {p.summary_detail}")
            else:
                lines.append("  (no local `sinfo` daemon detected)")
            emit("\n".join(lines))
            return SlashCommandResult()

        if sub_hpc in {"rm", "remove", "del", "delete"}:
            if len(args) < 2:
                emit("Usage: `/hpc rm <profile_name>`")
                return SlashCommandResult()
            removed = delete_named_hpc_profile(args[1], profiles_path=store_path)
            if removed:
                if runtime.config.hpc_profile_path == args[1].strip():
                    runtime.config.hpc_profile = None
                    runtime.config.hpc_profile_path = "off"
                    runtime.persist_config()
                    runtime.refresh_resources()
                emit(f"Removed saved HPC profile `{args[1].strip()}`.")
            else:
                emit(f"Saved HPC profile `{args[1].strip()}` not found.")
            return SlashCommandResult()

        if sub_hpc == "save":
            if len(args) < 3:
                emit(
                    "Usage: `/hpc save <name> <partition|auto> [sbatch_flags...] [--policy \"...\"]`"
                )
                return SlashCommandResult()
            prof_name = args[1].strip()
            spec_tail = " ".join(shlex.quote(a) for a in args[2:])
            parsed_inline = parse_inline_hpc_spec(spec_tail)
            if parsed_inline is None:
                emit(
                    f"Error: Could not resolve SLURM partition from `{args[2]}` (if using `auto`, ensure `sinfo` is available)."
                )
                return SlashCommandResult()
            parsed_inline["profile_name"] = prof_name
            saved_to = save_named_hpc_profile(
                prof_name, parsed_inline, profiles_path=store_path
            )
            runtime.config.hpc_profile = parsed_inline
            runtime.config.hpc_profile_path = prof_name
            runtime.persist_config()
            runtime.refresh_resources()
            emit(f"Saved `{prof_name}` to {saved_to}.\n{_format_active_hpc()}")
            return SlashCommandResult()

        hpc_usage = (
            "Usage: `/hpc` (interactive), `/hpc auto`, `/hpc <partition> [sbatch_flags...]`, "
            "`/hpc save <name> <partition> [flags...]`, `/hpc use <name>`, `/hpc list`, "
            "`/hpc rm <name>`, or `/hpc off`."
        )
        if sub_hpc in {"help", "-h", "--help", "?"}:
            emit(hpc_usage)
            return SlashCommandResult()

        saved_profiles = load_saved_hpc_profiles(profiles_path=store_path)
        if sub_hpc == "use" and len(args) < 2:
            emit("Usage: `/hpc use <profile_name>` (see `/hpc list`).")
            return SlashCommandResult()
        if sub_hpc == "use" and len(args) >= 2:
            target_name = args[1].strip()
            if target_name not in saved_profiles:
                emit(
                    f"Error: Saved HPC profile `{target_name}` not found. Run `/hpc list`."
                )
                return SlashCommandResult()
            norm_s = normalize_hpc_profile_dict(saved_profiles[target_name])
            runtime.config.hpc_profile = norm_s
            runtime.config.hpc_profile_path = target_name
            runtime.persist_config()
            runtime.refresh_resources()
            emit(_format_active_hpc())
            return SlashCommandResult()

        if len(args) == 1 and args[0].strip() in saved_profiles:
            target_name = args[0].strip()
            norm_s = normalize_hpc_profile_dict(saved_profiles[target_name])
            runtime.config.hpc_profile = norm_s
            runtime.config.hpc_profile_path = target_name
            runtime.persist_config()
            runtime.refresh_resources()
            emit(_format_active_hpc())
            return SlashCommandResult()

        # Check if user passed a file path (`.toml`, `.yaml`, `.yml`, `.json`, `.conf`, or path separator)
        if len(args) == 1:
            cand = Path(args[0]).expanduser()
            resolved = (
                cand.resolve()
                if cand.is_absolute()
                else (runtime.cwd / cand).resolve()
            )
            looks_like_file = (
                resolved.is_file()
                or cand.suffix.lower()
                in {".json", ".toml", ".yaml", ".yml", ".conf", ".cfg"}
                or "/" in args[0]
                or "\\" in args[0]
            )
            if looks_like_file:
                if not resolved.is_file():
                    emit(f"Error: HPC profile file not found: {resolved}")
                    return SlashCommandResult()
                parsed_file = parse_hpc_profile_file(resolved)
                if parsed_file is None:
                    emit(
                        f"Error: {resolved} is missing a SLURM `partition` (or `slurm_default_partition`) field."
                    )
                    return SlashCommandResult()
                runtime.config.hpc_profile = None
                runtime.config.hpc_profile_path = str(resolved)
                runtime.persist_config()
                runtime.refresh_resources()
                emit(f"Activated HPC profile: {runtime.hpc_profile_path}")
                return SlashCommandResult()

        # Inline zero-file configuration: `/hpc auto [--flags]` or `/hpc [set] <partition> [--sbatch-flags...]`
        force_partition = "--force" in args
        inline_spec = " ".join(tok for tok in arg_rest.split() if tok != "--force")
        parsed_inline = parse_inline_hpc_spec(inline_spec)
        if parsed_inline is None:
            if sub_hpc == "auto":
                emit(
                    "Error: No local SLURM partitions detected via `sinfo`. "
                    "Set explicitly with `/hpc <partition> [--cpus-per-task=4 --time=01:00:00]`."
                )
            else:
                emit(hpc_usage)
            return SlashCommandResult()

        if sub_hpc != "auto" and not force_partition:
            # A mistyped word must not silently become the partition the agent submits to.
            wanted = str(parsed_inline.get("slurm_default_partition") or "").strip()
            live_names = [p.name for p in probe_slurm_partitions()]
            if live_names and wanted not in live_names:
                emit(
                    f"Error: `{wanted}` is not a partition on this cluster "
                    f"(available: {', '.join(live_names)}). Nothing was changed. "
                    f"Add `--force` to set it anyway.\n{hpc_usage}"
                )
                return SlashCommandResult()
            if not live_names and wanted.lower() in {
                "use", "save", "list", "rm", "remove", "show", "status", "on", "enable", "add", "new", "edit",
            }:
                emit(hpc_usage)
                return SlashCommandResult()

        auto_name = str(
            parsed_inline.get("profile_name")
            or parsed_inline.get("slurm_default_partition")
            or "default"
        )
        parsed_inline["profile_name"] = auto_name
        save_named_hpc_profile(auto_name, parsed_inline, profiles_path=store_path)
        runtime.config.hpc_profile = parsed_inline
        runtime.config.hpc_profile_path = auto_name
        runtime.persist_config()
        runtime.refresh_resources()
        emit(_format_active_hpc())
        return SlashCommandResult()

    if cmd == "/jobs":
        if args and args[0].lower() == "clear":
            runtime.session.tracked_jobs.clear()
            runtime.session._persist_jobs()
            emit("Cleared tracked jobs from current session.")
            return SlashCommandResult()

        jobs = list(runtime.session.tracked_jobs.values())
        if not jobs:
            emit("No tracked background PIDs or SLURM jobs in this session.")
            return SlashCommandResult()

        slurm_ok = slurm_wait_tools_available()
        lines = ["Tracked Scientific Jobs:"]
        # A final state recorded by `job_wait` (which may know the exit status) is never
        # overwritten here; only jobs still marked as active are re-checked.
        final_pid_states = {"COMPLETED", "FAILED", "EXITED", "NOT_FOUND", "REUSED"}
        final_slurm_states = set(SLURM_FINAL_STATES) | {"LEFT_QUEUE", "NOT_FOUND"}
        saw_unverified = False
        for j in jobs:
            recorded = j.state.strip().upper()
            if j.kind == "pid" and j.job_id.isdigit():
                if recorded not in final_pid_states:
                    new_state = "RUNNING" if pid_is_alive(int(j.job_id)) else "EXITED"
                    if new_state != recorded:
                        runtime.session.update_job_state("pid", j.job_id, new_state)
            elif j.kind == "slurm" and slurm_ok and recorded not in final_slurm_states:
                st = query_slurm_job_state(j.job_id)
                if st != "UNKNOWN" and st != recorded:
                    runtime.session.update_job_state("slurm", j.job_id, st)
            refreshed = runtime.session.tracked_jobs[f"{j.kind}:{j.job_id}"]
            if refreshed.state.upper() in {"EXITED", "LEFT_QUEUE"}:
                saw_unverified = True
            log_note = f"  log={refreshed.log_path}" if refreshed.log_path else ""
            lines.append(
                f"  [{refreshed.kind.upper():<5}] {refreshed.job_id:<14} "
                f"state={refreshed.state:<16} started={refreshed.started_at[:19]}{log_note}"
            )
        if saw_unverified:
            lines.append(
                "  EXITED / LEFT_QUEUE: the job has ended but its final status is not known; check its log."
            )
        emit("\n".join(lines))
        return SlashCommandResult()

    if cmd == "/memory":
        def _append_memory_note(note_text: str) -> None:
            if runtime.memory_path is None:
                runtime.config.memory_path = None
                runtime.persist_config()
            target = runtime.initialize_memory_file()
            assert target is not None
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            existing_txt = target.read_text(encoding="utf-8", errors="replace")
            bullet = f"- {stamp}: {note_text.strip()}\n"
            marker = "### Progress log\n"
            if marker in existing_txt:
                idx = existing_txt.index(marker) + len(marker)
                updated = existing_txt[:idx] + bullet + existing_txt[idx:]
            else:
                updated = existing_txt.rstrip() + f"\n\n### Notes\n{bullet}"
            target.write_text(updated, encoding="utf-8")
            emit(f"Recorded note in `{target}`.")

        def _show_memory_status() -> None:
            mem_path = runtime.memory_path
            if mem_path is None:
                emit(
                    "Job research memory: disabled (`memory: off`).\n"
                    "  Re-enable `~/.fermilink` disk-mapped memory with `/memory workspace`, `/memory session`, or `/memory init`."
                )
                return
            scope_label = (
                "session-isolated (`~/.fermilink` disk map)"
                if (runtime.config.memory_path or "").strip().lower()
                in {"session", "job"}
                else (
                    "workspace disk-map (`~/.fermilink`)"
                    if not runtime.config.memory_path
                    or runtime.config.memory_path.strip().lower()
                    in {"auto", "workspace", "default", "init"}
                    else "custom path"
                )
            )
            if not mem_path.is_file():
                emit(
                    f"Job memory path ({scope_label}): `{mem_path}` (not initialized yet; workspace `{runtime.cwd}` stays untouched).\n"
                    "  Run `/memory init` (or `/memory session` for per-job isolation, `/memory note <text>` to log findings)."
                )
                return
            preview = "\n".join(
                mem_path.read_text(encoding="utf-8", errors="replace").splitlines()[:50]
            )
            emit(f"Memory [{scope_label}] ({mem_path}):\n{preview}")

        if not args and is_real_tty():
            cur_mem = runtime.memory_path
            cur_mode = (runtime.config.memory_path or "workspace").strip().lower()
            exists_tag = (
                "initialized"
                if (cur_mem is not None and cur_mem.is_file())
                else ("off" if cur_mem is None else "uninitialized")
            )
            mem_items = [
                ChoiceItem(
                    value="view_init",
                    label="View / initialize job memory",
                    detail=str(cur_mem) if cur_mem else "Re-enable & initialize in ~/.fermilink",
                    badge=exists_tag.upper(),
                ),
                ChoiceItem(
                    value="note",
                    label="Append research note...",
                    detail="Log equation, parameter, or run outcome",
                ),
                ChoiceItem(
                    value="workspace",
                    label="Workspace scope (default)",
                    detail="~/.fermilink/sessions/<cwd-slug>/memory.md",
                    current=(cur_mem is not None and cur_mode in {"", "auto", "workspace", "default", "init"}),
                ),
                ChoiceItem(
                    value="session",
                    label="Session-only scope",
                    detail=f"~/.fermilink/sessions/<cwd-slug>/memory-{runtime.session.session_id}.md",
                    current=(cur_mode in {"session", "job"}),
                ),
                ChoiceItem(
                    value="path",
                    label="Custom memory file path...",
                    detail="Bind an explicit .md path",
                ),
                ChoiceItem(
                    value="clear",
                    label="Archive notes and start fresh",
                    detail="Moves the current notes file to a dated backup",
                ),
                ChoiceItem(
                    value="off",
                    label="Turn research notes off",
                    detail="memory: off",
                    current=(cur_mem is None),
                ),
            ]
            picked_m = interactive_select(
                "Job Research Memory (/memory)",
                mem_items,
                subtitle=f"Workspace `{runtime.cwd.name}` stays clean (hosted in ~/.fermilink)",
            )
            if picked_m is None:
                return SlashCommandResult()
            if picked_m == "view_init":
                if runtime.memory_path is None:
                    runtime.config.memory_path = None
                    runtime.persist_config()
                runtime.initialize_memory_file()
                _show_memory_status()
                return SlashCommandResult()
            if picked_m == "note":
                try:
                    note_in = builtins.input("Research note to append: ").strip()
                except (EOFError, KeyboardInterrupt):
                    return SlashCommandResult()
                if note_in:
                    _append_memory_note(note_in)
                return SlashCommandResult()
            if picked_m == "path":
                try:
                    p_in = builtins.input("Custom memory file path: ").strip()
                except (EOFError, KeyboardInterrupt):
                    return SlashCommandResult()
                if p_in:
                    args = ["path", p_in]
                    arg_rest = f"path {p_in}"
                else:
                    return SlashCommandResult()
            elif picked_m == "clear":
                confirmed = interactive_select(
                    "Archive the current notes file and start fresh?",
                    [
                        ChoiceItem(value="no", label="Cancel", current=True),
                        ChoiceItem(
                            value="yes",
                            label="Archive and start fresh",
                            detail="The old notes are kept as a dated backup file",
                        ),
                    ],
                )
                if confirmed != "yes":
                    emit("Cancelled; research notes unchanged.")
                    return SlashCommandResult()
                args = ["clear", "--yes"]
                arg_rest = "clear --yes"
            else:
                args = [picked_m]
                arg_rest = picked_m

        if not args or args[0].lower() in {"show", "status"}:
            _show_memory_status()
            return SlashCommandResult()

        sub_mem = args[0].lower()
        if sub_mem == "init":
            if "--session" in [a.lower() for a in args[1:]]:
                runtime.config.memory_path = "session"
                runtime.persist_config()
            elif runtime.memory_path is None:
                runtime.config.memory_path = None
                runtime.persist_config()
            created = runtime.initialize_memory_file()
            emit(f"Initialized job research memory at `{created}`.")
            return SlashCommandResult()

        if sub_mem in {"session", "job"}:
            runtime.config.memory_path = "session"
            runtime.persist_config()
            if len(args) >= 2 and args[1].lower() == "init":
                created = runtime.initialize_memory_file()
                emit(f"Initialized session-isolated job memory at `{created}`.")
            else:
                emit(
                    f"Memory scope -> session-isolated (`{runtime.memory_path}`). "
                    "Run `/memory init` to scaffold immediately."
                )
            return SlashCommandResult()

        if sub_mem in {"workspace", "default", "auto"}:
            runtime.config.memory_path = None
            runtime.persist_config()
            emit(f"Memory scope -> `~/.fermilink` workspace disk map (`{runtime.memory_path}`).")
            return SlashCommandResult()

        if sub_mem == "path":
            if len(args) < 2:
                emit("Usage: `/memory path <file.md>`")
                return SlashCommandResult()
            cand_m = Path(args[1]).expanduser()
            res_m = (
                cand_m.resolve()
                if cand_m.is_absolute()
                else (runtime.cwd / cand_m).resolve()
            )
            runtime.config.memory_path = str(res_m)
            runtime.persist_config()
            emit(f"Memory path -> `{runtime.memory_path}`")
            return SlashCommandResult()

        if sub_mem in {"note", "add"}:
            note_body = arg_rest[len(args[0]) :].strip()
            if not note_body:
                emit("Usage: `/memory note <scientific finding or parameter note>`")
                return SlashCommandResult()
            _append_memory_note(note_body)
            return SlashCommandResult()

        if sub_mem in {"clear", "reset"}:
            target = runtime.memory_path
            if target is None or not target.is_file():
                emit("No research notes file to clear.")
                return SlashCommandResult()
            if "--yes" not in [a.lower() for a in args[1:]]:
                emit(
                    f"`/memory {sub_mem}` would archive `{target}` and start with empty notes. "
                    f"Nothing was changed. Run `/memory {sub_mem} --yes` to confirm, "
                    "or `/memory off` to only stop using the notes."
                )
                return SlashCommandResult()
            # Never delete research notes outright: keep the old file as a dated backup.
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup = target.with_name(f"{target.name}.cleared-{stamp}")
            try:
                target.rename(backup)
            except OSError as exc:
                emit(f"Error: could not archive `{target}`: {exc}")
                return SlashCommandResult()
            emit(f"Archived the previous notes to `{backup}`. Research notes are now empty.")
            return SlashCommandResult()

        if sub_mem in {"off", "none", "disable"}:
            runtime.config.memory_path = "off"
            runtime.persist_config()
            emit("Disabled job research memory injection (`memory: off`).")
            return SlashCommandResult()

        if sub_mem in {"on", "enable"}:
            runtime.config.memory_path = None
            runtime.persist_config()
            emit(f"Research notes enabled (`{runtime.memory_path}`). Run `/memory init` to create the file.")
            return SlashCommandResult()

        # Shorthand: `/memory <a sentence>` appends a note. One or two unrecognized words are
        # far more likely a mistyped subcommand than a note, so those only print the usage.
        if len(args) < 3:
            emit(
                f"Unknown `/memory` option `{arg_rest.strip()}`. Usage: `/memory` (menu), "
                "`/memory init`, `/memory session`, `/memory note <text>`, `/memory path <file.md>`, "
                "`/memory clear --yes`, `/memory on`, `/memory off`."
            )
            return SlashCommandResult()
        _append_memory_note(arg_rest)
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
        runtime.last_compaction_archive = None
        try:
            summary = await runtime.compact_session(focus_hint=arg_rest)
        except BackendError as exc:
            emit(f"Error: compaction failed ({exc}). The conversation is unchanged.")
            return SlashCommandResult()
        finally:
            await animator.stop()
        emit(
            render_grayscale_compact_card(
                summary,
                use_color=use_ansi_colors(),
                width=terminal_width(),
            )
        )
        if runtime.last_compaction_archive is not None:
            emit(f"Full transcript before compaction: `{runtime.last_compaction_archive}`")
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
