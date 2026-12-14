"""Append-only JSONL session tree with hypothesis branching, job ledger, and usage totals."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any
import uuid

from fermilink.config import resolve_sessions_root
from fermilink.harness.types import ChatMessage, TokenUsage


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_entry_id() -> str:
    return uuid.uuid4().hex[:12]


def encode_cwd_slug(cwd: Path) -> str:
    resolved = str(cwd.resolve())
    tail = re.sub(r"[^A-Za-z0-9._-]+", "-", cwd.resolve().name).strip("-") or "root"
    digest = hashlib.sha1(resolved.encode("utf-8")).hexdigest()[:10]
    return f"{tail}-{digest}"


_encode_cwd_slug = encode_cwd_slug


def resolve_job_disk_map_dir(
    cwd: Path,
    *,
    sessions_root: Path | None = None,
) -> Path:
    """Return `~/.fermilink/sessions/<cwd-slug>` disk-mapped directory for `cwd`."""
    root = sessions_root or resolve_sessions_root()
    folder = root / encode_cwd_slug(cwd)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def resolve_harness_memory_path(
    cwd: Path,
    *,
    sessions_root: Path | None = None,
    session_id: str | None = None,
    configured_memory: str | None = None,
) -> Path | None:
    """Resolve persistent research memory path inside `~/.fermilink`'s disk map for this job/workspace.

    Modes for `configured_memory` (or `FERMILINK_HARNESS_MEMORY_PATH`):

    - `None` / `""` / `"auto"` / `"workspace"` / `"default"` / `"init"`:
      `<sessions_root>/<cwd_slug>/memory.md`
    - `"session"` / `"job"`:
      `<sessions_root>/<cwd_slug>/memory-<session_id>.md`
    - `"off"` / `"none"` / `"false"`:
      disabled (`None`)
    - Any other file path string:
      custom path (expanded and resolved relative to `cwd` if relative).
    """
    import os

    raw = (
        configured_memory
        if configured_memory is not None and str(configured_memory).strip()
        else os.getenv("FERMILINK_HARNESS_MEMORY_PATH", "").strip()
    )
    mode = raw.strip().lower() if raw else "auto"
    if mode in {"off", "none", "false", "disable", "disabled"}:
        return None
    if mode in {"", "auto", "workspace", "default", "init"}:
        return resolve_job_disk_map_dir(cwd, sessions_root=sessions_root) / "memory.md"
    if mode in {"session", "job"}:
        folder = resolve_job_disk_map_dir(cwd, sessions_root=sessions_root)
        sid = (session_id or "active").strip() or "active"
        return folder / f"memory-{sid}.md"

    custom = Path(raw).expanduser()
    return custom.resolve() if custom.is_absolute() else (cwd / custom).resolve()


@dataclass
class TrackedJob:
    """Tracked background simulation/experiment PID or SLURM job in a session."""

    kind: LiteralJobKind
    job_id: str
    label: str = ""
    state: str = "RUNNING"
    started_at: str = field(default_factory=_utc_now_iso)
    log_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "job_id": self.job_id,
            "label": self.label,
            "state": self.state,
            "started_at": self.started_at,
            "log_path": self.log_path,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TrackedJob:
        raw_kind = str(data.get("kind") or "pid").strip().lower()
        kind: LiteralJobKind = "slurm" if raw_kind == "slurm" else "pid"
        return cls(
            kind=kind,
            job_id=str(data.get("job_id") or "").strip(),
            label=str(data.get("label") or "").strip(),
            state=str(data.get("state") or "UNKNOWN").strip(),
            started_at=str(data.get("started_at") or _utc_now_iso()),
            log_path=(
                str(data["log_path"]) if isinstance(data.get("log_path"), str) else None
            ),
        )


LiteralJobKind = str  # "pid" | "slurm"


@dataclass
class SessionEntry:
    """Single node in the append-only session DAG."""

    id: str
    parent_id: str | None
    entry_type: str  # "meta" | "message" | "compaction" | "peer_usage" | "jobs"
    timestamp: str
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "parent_id": self.parent_id,
            "type": self.entry_type,
            "timestamp": self.timestamp,
            "payload": self.payload,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SessionEntry:
        payload = data.get("payload")
        return cls(
            id=str(data.get("id") or _new_entry_id()),
            parent_id=(
                str(data["parent_id"])
                if isinstance(data.get("parent_id"), str) and data["parent_id"]
                else None
            ),
            entry_type=str(data.get("type") or "message"),
            timestamp=str(data.get("timestamp") or _utc_now_iso()),
            payload=dict(payload) if isinstance(payload, dict) else {},
        )


# Tool outputs that are logs or lookups (safe to shorten once they are old). Outputs of
# reasoning tools such as `peer_agents` are never trimmed.
TRIMMABLE_TOOL_NAMES: frozenset[str] = frozenset({"bash", "job_wait", "read", "web_search"})
_TRIM_HEAD_LINES = 10
_TRIM_TAIL_LINES = 20
_TRIM_HEAD_CHARS = 700
_TRIM_TAIL_CHARS = 1400


def build_trimmed_output_stub(content: str, *, archive_ref: str = "", n_images: int = 0) -> str:
    """Shorten an old tool output to its first and last lines plus a pointer to the full text."""
    lines = content.splitlines()
    head = "\n".join(lines[:_TRIM_HEAD_LINES])[:_TRIM_HEAD_CHARS]
    tail = "\n".join(lines[-_TRIM_TAIL_LINES:])[-_TRIM_TAIL_CHARS:] if len(lines) > _TRIM_HEAD_LINES else ""
    where = f" Full output: `{archive_ref}`." if archive_ref else ""
    image_note = (
        f" {n_images} attached image(s) were dropped; read the image file again to view it."
        if n_images
        else ""
    )
    marker = (
        f"[... older output shortened to keep the context lean: {len(lines)} lines, "
        f"{len(content)} characters in total.{where}{image_note} ...]"
    )
    return "\n".join(part for part in (head, marker, tail) if part)


class HarnessSession:
    """Persistent append-only tree session supporting `/fork`, `/compact`, and `--continue`."""

    def __init__(
        self,
        *,
        cwd: Path,
        session_path: Path,
        session_id: str | None = None,
        name: str | None = None,
    ) -> None:
        self.cwd = cwd.resolve()
        self.session_path = session_path
        self.session_id = session_id or uuid.uuid4().hex[:12]
        self.name = name
        self._entries: list[SessionEntry] = []
        self._by_id: dict[str, SessionEntry] = {}
        self.leaf_id: str | None = None
        self.latest_prompt_tokens: int = 0
        self.tracked_jobs: dict[str, TrackedJob] = {}
        self.cli_sessions: dict[str, dict[str, Any]] = {}

    @classmethod
    def create_new(
        cls,
        cwd: Path,
        *,
        sessions_root: Path | None = None,
        name: str | None = None,
    ) -> HarnessSession:
        root = sessions_root or resolve_sessions_root()
        folder = root / _encode_cwd_slug(cwd)
        folder.mkdir(parents=True, exist_ok=True)
        sid = uuid.uuid4().hex[:12]
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
        session_path = folder / f"{stamp}_{sid}.jsonl"
        session = cls(
            cwd=cwd,
            session_path=session_path,
            session_id=sid,
            name=name,
        )
        session._append_entry(
            "meta",
            {
                "session_id": sid,
                "cwd": str(cwd.resolve()),
                "name": name,
                "version": 1,
            },
            advance_leaf=True,
        )
        return session

    @classmethod
    def load_file(
        cls, session_path: Path, *, fallback_cwd: Path | None = None
    ) -> HarnessSession:
        lines = session_path.read_text(encoding="utf-8").splitlines()
        entries: list[SessionEntry] = []
        meta_cwd = fallback_cwd or Path.cwd()
        sid = session_path.stem.split("_")[-1]
        session_name: str | None = None

        for raw in lines:
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, dict):
                continue
            entry = SessionEntry.from_dict(parsed)
            entries.append(entry)
            if entry.entry_type == "meta":
                raw_cwd = entry.payload.get("cwd")
                if isinstance(raw_cwd, str) and raw_cwd.strip():
                    meta_cwd = Path(raw_cwd)
                raw_sid = entry.payload.get("session_id")
                if isinstance(raw_sid, str) and raw_sid.strip():
                    sid = raw_sid.strip()
                raw_name = entry.payload.get("name")
                if isinstance(raw_name, str) and raw_name.strip():
                    session_name = raw_name.strip()

        session = cls(
            cwd=meta_cwd,
            session_path=session_path,
            session_id=sid,
            name=session_name,
        )
        for entry in entries:
            session._entries.append(entry)
            session._by_id[entry.id] = entry
            if entry.entry_type in {"meta", "message", "compaction", "trim"}:
                session.leaf_id = entry.id
                if entry.entry_type == "message":
                    msg = ChatMessage.from_dict(entry.payload)
                    if msg.role == "assistant" and msg.usage is not None:
                        session.latest_prompt_tokens = (
                            msg.usage.effective_context_tokens
                        )
            elif entry.entry_type == "leaf_pointer":
                target = entry.payload.get("target_id")
                if isinstance(target, str) and target in session._by_id:
                    session.leaf_id = target
            elif entry.entry_type == "jobs":
                raw_jobs = entry.payload.get("jobs")
                if isinstance(raw_jobs, list):
                    session.tracked_jobs = {
                        f"{j.kind}:{j.job_id}": j
                        for item in raw_jobs
                        if isinstance(item, dict)
                        for j in [TrackedJob.from_dict(item)]
                        if j.job_id
                    }
            elif entry.entry_type == "cli_session":
                spec_id = str(entry.payload.get("spec_id") or "").strip()
                native_id = str(entry.payload.get("native_id") or "").strip()
                if spec_id:
                    if native_id:
                        session.cli_sessions[spec_id] = dict(entry.payload)
                    else:
                        session.cli_sessions.pop(spec_id, None)
        return session

    @classmethod
    def list_sessions_for_cwd(
        cls,
        cwd: Path,
        *,
        sessions_root: Path | None = None,
    ) -> list[Path]:
        root = sessions_root or resolve_sessions_root()
        folder = root / _encode_cwd_slug(cwd)
        if not folder.is_dir():
            return []
        files = [p for p in folder.glob("*.jsonl") if p.is_file()]
        files.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
        return files

    @classmethod
    def load_latest_or_create(
        cls,
        cwd: Path,
        *,
        sessions_root: Path | None = None,
    ) -> HarnessSession:
        existing = cls.list_sessions_for_cwd(cwd, sessions_root=sessions_root)
        if existing:
            return cls.load_file(existing[0], fallback_cwd=cwd)
        return cls.create_new(cwd, sessions_root=sessions_root)

    def _append_entry(
        self,
        entry_type: str,
        payload: dict[str, Any],
        *,
        parent_id: str | None = None,
        advance_leaf: bool = True,
    ) -> SessionEntry:
        effective_parent = self.leaf_id if parent_id is None else parent_id
        entry = SessionEntry(
            id=_new_entry_id(),
            parent_id=effective_parent,
            entry_type=entry_type,
            timestamp=_utc_now_iso(),
            payload=payload,
        )
        self._entries.append(entry)
        self._by_id[entry.id] = entry
        if advance_leaf:
            self.leaf_id = entry.id
        self.session_path.parent.mkdir(parents=True, exist_ok=True)
        with self.session_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry.to_dict(), ensure_ascii=False) + "\n")
        return entry

    def append_message(self, message: ChatMessage) -> SessionEntry:
        if message.role == "assistant" and message.usage is not None:
            self.latest_prompt_tokens = message.usage.effective_context_tokens
        return self._append_entry("message", message.to_dict(), advance_leaf=True)

    def reload_external_updates(self) -> None:
        """Merge side-channel `jobs` and `peer_usage` entries written by CLI helper shims."""
        if not self.session_path.is_file():
            return
        try:
            lines = self.session_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        for raw in lines:
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, dict):
                continue
            entry = SessionEntry.from_dict(parsed)
            if entry.id in self._by_id:
                continue
            self._entries.append(entry)
            self._by_id[entry.id] = entry
            if entry.entry_type == "jobs":
                raw_jobs = entry.payload.get("jobs")
                if isinstance(raw_jobs, list):
                    self.tracked_jobs = {
                        f"{j.kind}:{j.job_id}": j
                        for item in raw_jobs
                        if isinstance(item, dict)
                        for j in [TrackedJob.from_dict(item)]
                        if j.job_id
                    }

    def record_peer_usage(
        self,
        *,
        spec_id: str,
        usage: TokenUsage,
        mode: str = "consult",
    ) -> SessionEntry:
        return self._append_entry(
            "peer_usage",
            {
                "spec_id": spec_id,
                "mode": mode,
                "usage": usage.to_dict(),
            },
            advance_leaf=False,
        )

    def upsert_tracked_job(self, job: TrackedJob) -> None:
        key = f"{job.kind}:{job.job_id}"
        self.tracked_jobs[key] = job
        self._persist_jobs()

    def update_job_state(self, kind: str, job_id: str, state: str) -> None:
        key = f"{kind}:{job_id}"
        if key in self.tracked_jobs:
            existing = self.tracked_jobs[key]
            self.tracked_jobs[key] = TrackedJob(
                kind=existing.kind,
                job_id=existing.job_id,
                label=existing.label,
                state=state,
                started_at=existing.started_at,
                log_path=existing.log_path,
            )
            self._persist_jobs()

    def _persist_jobs(self) -> None:
        self._append_entry(
            "jobs",
            {"jobs": [j.to_dict() for j in self.tracked_jobs.values()]},
            advance_leaf=False,
        )

    def get_cli_session_state(self, spec_id: str) -> dict[str, Any] | None:
        """Return native CLI session state if it matches the active branch (`leaf_id` ancestry)."""
        state = self.cli_sessions.get(spec_id)
        if not state or not state.get("native_id"):
            return None
        anchor_leaf = state.get("anchor_leaf_id")
        if anchor_leaf:
            active_ids = {e.id for e in self.get_active_branch_entries()}
            if anchor_leaf not in active_ids:
                return None
        return state

    def set_cli_session_state(
        self,
        *,
        spec_id: str,
        native_id: str,
        synced_msg_count: int,
        anchor_leaf_id: str | None = None,
        raw_cumulative_usage: dict[str, Any] | None = None,
    ) -> None:
        prev = self.cli_sessions.get(spec_id)
        preserved_raw = (
            dict(raw_cumulative_usage)
            if isinstance(raw_cumulative_usage, dict)
            else (
                dict(prev["raw_cumulative_usage"])
                if (
                    isinstance(prev, dict)
                    and prev.get("native_id") == native_id
                    and isinstance(prev.get("raw_cumulative_usage"), dict)
                )
                else None
            )
        )
        payload: dict[str, Any] = {
            "spec_id": spec_id,
            "native_id": native_id,
            "synced_msg_count": int(synced_msg_count),
            "anchor_leaf_id": anchor_leaf_id or self.leaf_id,
        }
        if preserved_raw is not None:
            payload["raw_cumulative_usage"] = preserved_raw
        self.cli_sessions[spec_id] = payload
        self._append_entry("cli_session", payload, advance_leaf=False)

    def clear_cli_session_state(self, spec_id: str | None = None) -> None:
        if spec_id is None:
            keys = list(self.cli_sessions.keys())
            self.cli_sessions.clear()
            for k in keys:
                self._append_entry(
                    "cli_session", {"spec_id": k, "native_id": ""}, advance_leaf=False
                )
        elif spec_id in self.cli_sessions:
            self.cli_sessions.pop(spec_id, None)
            self._append_entry(
                "cli_session", {"spec_id": spec_id, "native_id": ""}, advance_leaf=False
            )

    def append_compaction(
        self,
        summary_markdown: str,
        *,
        usage: TokenUsage | None = None,
        archive_path: Path | str | None = None,
    ) -> SessionEntry:
        self.latest_prompt_tokens = 0
        self.clear_cli_session_state()
        payload: dict[str, Any] = {"summary": summary_markdown}
        if usage is not None:
            payload["usage"] = usage.to_dict()
        if archive_path:
            payload["archive_path"] = str(archive_path)
        return self._append_entry("compaction", payload, advance_leaf=True)

    def count_compactions(self) -> int:
        """Number of compactions along the active branch."""
        return sum(
            1 for e in self.get_active_branch_entries() if e.entry_type == "compaction"
        )

    def render_active_transcript_markdown(self) -> str:
        """Render everything the next compaction would replace, in full, as Markdown.

        Nothing is truncated: user text, assistant text and reasoning, tool calls with their
        arguments, and tool results are all written out so the archive is a complete record.
        Images are referenced by source path, not embedded.
        """
        branch = self.get_active_branch_entries()
        last_compaction_idx = -1
        for idx, entry in enumerate(branch):
            if entry.entry_type == "compaction":
                last_compaction_idx = idx

        lines: list[str] = [
            "# FermiLink session archive",
            "",
            f"- Session: `{self.session_id}`",
            f"- Workspace: `{self.cwd}`",
            f"- Session file: `{self.session_path}`",
            f"- Archived: {_utc_now_iso()}",
        ]
        for spec_id, state in sorted(self.cli_sessions.items()):
            native_id = str(state.get("native_id") or "").strip()
            if native_id:
                lines.append(f"- Native session of `{spec_id}`: `{native_id}`")
        lines.append("")

        if last_compaction_idx >= 0:
            prev = branch[last_compaction_idx].payload
            lines.append("## Earlier compaction summary")
            prev_archive = str(prev.get("archive_path") or "").strip()
            if prev_archive:
                lines.append(f"(Full transcript before that point: `{prev_archive}`)")
            lines.append("")
            lines.append(str(prev.get("summary") or "").strip())
            lines.append("")

        for entry in branch[last_compaction_idx + 1 :]:
            if entry.entry_type != "message":
                continue
            msg = ChatMessage.from_dict(entry.payload)
            if msg.role == "user":
                lines.append(f"## User ({entry.timestamp})")
                lines.append("")
                lines.append(msg.text or "")
                for img in msg.images:
                    lines.append(f"[image: {img.source_path or img.media_type}]")
            elif msg.role == "assistant":
                label = (
                    f"{msg.provider}/{msg.model_id}"
                    if msg.provider and msg.model_id
                    else (msg.model_id or "assistant")
                )
                lines.append(f"## Assistant: {label} ({entry.timestamp})")
                lines.append("")
                if msg.thinking.strip():
                    lines.append("### Reasoning")
                    lines.append("")
                    lines.append(msg.thinking.strip())
                    lines.append("")
                if msg.text:
                    lines.append(msg.text)
                for tc in msg.tool_calls:
                    lines.append("")
                    lines.append(f"### Tool call: {tc.name} (`{tc.id}`)")
                    lines.append("")
                    lines.append("```json")
                    lines.append(
                        json.dumps(tc.arguments, indent=2, ensure_ascii=False, default=str)
                    )
                    lines.append("```")
            elif msg.role == "tool":
                for tr in msg.tool_results:
                    status = " (error)" if tr.is_error else ""
                    lines.append(
                        f"## Tool result: {tr.name}{status} (`{tr.tool_call_id}`, {entry.timestamp})"
                    )
                    lines.append("")
                    lines.append(tr.content or "")
                    for img in tr.images:
                        lines.append(f"[image: {img.source_path or img.media_type}]")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def write_compaction_archive(self) -> Path | None:
        """Save the full pre-compaction transcript next to the session file; return its path."""
        try:
            body = self.render_active_transcript_markdown()
            folder = self.session_path.parent / "archive"
            folder.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            seq = self.count_compactions() + 1
            target = folder / f"{self.session_id}-compact-{seq:03d}-{stamp}.md"
            target.write_text(body, encoding="utf-8")
            return target
        except OSError:
            return None

    def get_active_branch_entries(self) -> list[SessionEntry]:
        """Walk parent pointers from `leaf_id` back to root, returning chronological order."""
        chain: list[SessionEntry] = []
        visited: set[str] = set()
        cursor = self.leaf_id
        while cursor and cursor in self._by_id and cursor not in visited:
            visited.add(cursor)
            node = self._by_id[cursor]
            chain.append(node)
            cursor = node.parent_id
        chain.reverse()
        return chain

    def build_active_messages(self) -> list[ChatMessage]:
        """Construct the active LLM context window along the current branch, honoring compactions."""
        branch = self.get_active_branch_entries()
        last_compaction_idx = -1
        for idx, entry in enumerate(branch):
            if entry.entry_type == "compaction":
                last_compaction_idx = idx

        messages: list[ChatMessage] = []
        if last_compaction_idx >= 0:
            summary = str(
                branch[last_compaction_idx].payload.get("summary") or ""
            ).strip()
            if summary:
                archive = str(
                    branch[last_compaction_idx].payload.get("archive_path") or ""
                ).strip()
                archive_note = (
                    f"\n\n[The full transcript before this summary is archived at `{archive}`. "
                    "Read it when you need an exact earlier detail that the summary omits.]"
                    if archive
                    else ""
                )
                messages.append(
                    ChatMessage(
                        role="user",
                        text=(
                            "[Scientific Session Compaction Summary — Preserved Context]\n"
                            f"{summary}{archive_note}"
                        ),
                    )
                )
                messages.append(
                    ChatMessage(
                        role="assistant",
                        text="Acknowledged. Continuing from the preserved scientific state.",
                    )
                )
            slice_entries = branch[last_compaction_idx + 1 :]
        else:
            slice_entries = branch

        stubs, last_trim_idx = self._collect_trim_stubs(slice_entries)
        for idx, entry in enumerate(slice_entries):
            if entry.entry_type != "message":
                continue
            msg = ChatMessage.from_dict(entry.payload)
            if stubs and msg.role == "tool":
                for pos, tr in enumerate(msg.tool_results):
                    stub = stubs.get(f"{entry.id}:{pos}")
                    if stub is not None:
                        tr.content = stub
                        tr.images = []
            elif last_trim_idx is not None and idx < last_trim_idx and msg.role == "assistant":
                # Shortening earlier outputs changes the history a signed reasoning block was
                # produced against, so providers may reject it; drop those blocks on replay.
                msg.thinking_signature = None
                if msg.provider_content:
                    msg.provider_content = [
                        b
                        for b in msg.provider_content
                        if b.get("type") not in {"thinking", "redacted_thinking"}
                    ] or None
            messages.append(msg)
        return messages

    @staticmethod
    def _collect_trim_stubs(
        slice_entries: list[SessionEntry],
    ) -> tuple[dict[str, str], int | None]:
        """Return `{"<entry_id>:<result_index>": stub}` and the index of the latest trim entry."""
        stubs: dict[str, str] = {}
        last_trim_idx: int | None = None
        for idx, entry in enumerate(slice_entries):
            if entry.entry_type != "trim":
                continue
            last_trim_idx = idx
            raw = entry.payload.get("stubs")
            if isinstance(raw, dict):
                for key, stub in raw.items():
                    if isinstance(key, str) and isinstance(stub, str):
                        stubs[key] = stub
        return stubs, last_trim_idx

    def _slice_entries_since_compaction(self) -> list[SessionEntry]:
        branch = self.get_active_branch_entries()
        last_compaction_idx = -1
        for idx, entry in enumerate(branch):
            if entry.entry_type == "compaction":
                last_compaction_idx = idx
        return branch[last_compaction_idx + 1 :]

    def plan_output_trim(
        self,
        *,
        keep_recent: int = 6,
        min_chars: int = 2_000,
    ) -> tuple[list[tuple[str, str, str, int]], int, int]:
        """Find old, bulky log-like tool outputs that can be shortened.

        Returns `(candidates, reclaimable_chars, active_chars)` where each candidate is
        `(key, tool_name, content, n_images)`. The most recent `keep_recent` tool results are
        always left intact, as are outputs shorter than `min_chars` without images.
        """
        slice_entries = self._slice_entries_since_compaction()
        stubs, _ = self._collect_trim_stubs(slice_entries)
        results: list[tuple[str, str, str, int]] = []
        active_chars = 0
        for entry in slice_entries:
            if entry.entry_type != "message":
                continue
            payload = entry.payload
            active_chars += len(str(payload.get("text") or ""))
            raw_results = payload.get("tool_results")
            if payload.get("role") != "tool" or not isinstance(raw_results, list):
                continue
            for pos, item in enumerate(raw_results):
                if not isinstance(item, dict):
                    continue
                key = f"{entry.id}:{pos}"
                if key in stubs:
                    active_chars += len(stubs[key])
                    results.append((key, "", "", 0))  # already shortened
                    continue
                content = str(item.get("content") or "")
                n_images = len(item.get("images") or [])
                active_chars += len(content)
                results.append((key, str(item.get("name") or ""), content, n_images))

        older = results[: max(0, len(results) - max(0, keep_recent))]
        candidates = [
            c
            for c in older
            if c[1] in TRIMMABLE_TOOL_NAMES and (len(c[2]) >= min_chars or c[3] > 0)
        ]
        reclaimable = 0
        for _key, _name, content, n_images in candidates:
            stub_len = len(build_trimmed_output_stub(content, archive_ref="x" * 120))
            # An attached plot costs roughly as much context as a few thousand characters.
            reclaimable += max(0, len(content) - stub_len) + 6_000 * n_images
        return candidates, reclaimable, active_chars

    def apply_output_trim(
        self, candidates: list[tuple[str, str, str, int]]
    ) -> tuple[int, Path | None]:
        """Shorten the given outputs in the working context; the full text is saved to disk.

        The original session entries are never modified, so nothing is lost: each full
        output is also written to a plain-text file the agent can read back on demand.
        """
        if not candidates:
            return 0, None
        folder: Path | None = self.session_path.parent / "archive" / f"{self.session_id}-outputs"
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            folder = None
        stubs: dict[str, str] = {}
        for key, name, content, n_images in candidates:
            archive_ref = ""
            if folder is not None:
                safe_key = re.sub(r"[^A-Za-z0-9_.-]", "_", key)
                target = folder / f"{safe_key}-{name or 'tool'}.txt"
                try:
                    target.write_text(content, encoding="utf-8")
                    archive_ref = str(target)
                except OSError:
                    archive_ref = ""
            stubs[key] = build_trimmed_output_stub(
                content, archive_ref=archive_ref, n_images=n_images
            )
        self._append_entry("trim", {"stubs": stubs}, advance_leaf=True)
        return len(stubs), folder

    def list_branch_checkpoints(self) -> list[tuple[str, str, str]]:
        """Return `(entry_id, role_or_type, preview)` along current branch for `/tree` & `/fork`."""
        checkpoints: list[tuple[str, str, str]] = []
        for entry in self.get_active_branch_entries():
            if entry.entry_type == "message":
                msg = ChatMessage.from_dict(entry.payload)
                preview = (msg.text or "").replace("\n", " ").strip()
                if not preview and msg.tool_calls:
                    preview = "tools: " + ", ".join(tc.name for tc in msg.tool_calls)
                elif not preview and msg.tool_results:
                    preview = "results: " + ", ".join(
                        tr.name for tr in msg.tool_results
                    )
                checkpoints.append((entry.id, msg.role, preview[:72]))
            elif entry.entry_type == "compaction":
                checkpoints.append(
                    (entry.id, "compaction", "[Compacted scientific state]")
                )
        return checkpoints

    def fork_to_entry(self, entry_id: str) -> bool:
        """Move `leaf_id` to an existing node in the session tree so new turns branch from it."""
        target_id = entry_id.strip()
        # Allow prefix match for convenience in `/fork <short_id>`
        if target_id not in self._by_id:
            matches = [eid for eid in self._by_id if eid.startswith(target_id)]
            if len(matches) == 1:
                target_id = matches[0]
            else:
                return False
        self.leaf_id = target_id
        self._append_entry(
            "leaf_pointer",
            {"target_id": target_id},
            parent_id=target_id,
            advance_leaf=False,
        )
        return True

    def active_branch_compaction_metrics(self) -> tuple[int, int, int]:
        """Return `(assistant_turns_since_compact, cumulative_cache_read_since_compact, latest_uncached_input)`."""
        branch = self.get_active_branch_entries()
        last_compaction_idx = -1
        for idx, entry in enumerate(branch):
            if entry.entry_type == "compaction":
                last_compaction_idx = idx
        slice_entries = (
            branch[last_compaction_idx + 1 :] if last_compaction_idx >= 0 else branch
        )
        asst_turns = 0
        cum_cache_read = 0
        latest_uncached_in = 0
        for entry in slice_entries:
            if entry.entry_type != "message":
                continue
            msg = ChatMessage.from_dict(entry.payload)
            if msg.role == "assistant" and msg.usage is not None:
                asst_turns += 1
                cum_cache_read += msg.usage.cache_read_tokens
                latest_uncached_in = (
                    msg.usage.input_tokens + msg.usage.cache_write_tokens
                )
        return asst_turns, cum_cache_read, latest_uncached_in

    def compute_usage_totals(
        self,
    ) -> tuple[TokenUsage, TokenUsage, dict[str, TokenUsage]]:
        """Return `(master_totals, peer_totals, breakdown_by_model)` across the entire session."""
        master_totals = TokenUsage()
        peer_totals = TokenUsage()
        by_model: dict[str, TokenUsage] = {}

        for entry in self._entries:
            if entry.entry_type == "message":
                msg = ChatMessage.from_dict(entry.payload)
                if msg.role == "assistant" and msg.usage is not None:
                    master_totals.add(msg.usage)
                    key = (
                        f"{msg.provider}/{msg.model_id}"
                        if msg.provider and msg.model_id
                        else (msg.model_id or "master")
                    )
                    by_model.setdefault(key, TokenUsage()).add(msg.usage)
            elif entry.entry_type == "compaction":
                raw_usage = entry.payload.get("usage")
                if isinstance(raw_usage, dict):
                    u = TokenUsage.from_dict(raw_usage)
                    master_totals.add(u)
                    by_model.setdefault("compaction", TokenUsage()).add(u)
            elif entry.entry_type == "peer_usage":
                raw_usage = entry.payload.get("usage")
                if isinstance(raw_usage, dict):
                    u = TokenUsage.from_dict(raw_usage)
                    peer_totals.add(u)
                    spec_id = str(entry.payload.get("spec_id") or "peer")
                    by_model.setdefault(f"peer:{spec_id}", TokenUsage()).add(u)

        return master_totals, peer_totals, by_model

    def compute_api_cost_usd(self) -> tuple[float, float]:
        """Return `(master_cost, peer_cost)` counting only pay-per-token API usage.

        Usage reported by wrapped agent CLIs (subscription tools) is excluded.
        """
        master_cost = 0.0
        peer_cost = 0.0
        for entry in self._entries:
            if entry.entry_type == "message":
                raw_usage = entry.payload.get("usage")
                if entry.payload.get("role") != "assistant" or not isinstance(raw_usage, dict):
                    continue
                if not raw_usage.get("is_harness_or_sub"):
                    master_cost += max(0.0, float(raw_usage.get("cost_usd") or 0.0))
            elif entry.entry_type in {"compaction", "peer_usage"}:
                raw_usage = entry.payload.get("usage")
                if not isinstance(raw_usage, dict) or raw_usage.get("is_harness_or_sub"):
                    continue
                cost = max(0.0, float(raw_usage.get("cost_usd") or 0.0))
                if entry.entry_type == "compaction":
                    master_cost += cost
                else:
                    peer_cost += cost
        return master_cost, peer_cost

    def active_jobs_summary(self) -> list[TrackedJob]:
        active_states = {
            "RUNNING",
            "PENDING",
            "CONFIGURING",
            "COMPLETING",
            "REQUEUED",
            "SUSPENDED",
        }
        return [
            j for j in self.tracked_jobs.values() if j.state.upper() in active_states
        ]
