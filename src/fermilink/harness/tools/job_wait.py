"""Zero-token Python-native PID & SLURM job polling tool (`job_wait`) with early-wake log watchers."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any

from fermilink.harness.session import HarnessSession, TrackedJob
from fermilink.harness.tools.base import HarnessTool, ToolContext
from fermilink.harness.types import ToolResultBlock

PID_STALL_PROGRESS_EPSILON_SECONDS = 0.25
SLURM_QUERY_TIMEOUT_SECONDS = 8.0
SLURM_UNKNOWN_CONSECUTIVE_LIMIT = 3

SLURM_FAILURE_STATES = {
    "FAILED",
    "CANCELLED",
    "TIMEOUT",
    "NODE_FAIL",
    "OUT_OF_MEMORY",
    "PREEMPTED",
    "BOOT_FAIL",
    "DEADLINE",
    "REVOKED",
    "SPECIAL_EXIT",
    "STOPPED",
}

SLURM_ACTIVE_STATES = {
    "PENDING",
    "CONFIGURING",
    "RUNNING",
    "COMPLETING",
    "RESIZING",
    "SUSPENDED",
    "SIGNALING",
    "STAGE_OUT",
    "REQUEUED",
    "REQUEUE_FED",
    "REQUEUE_HOLD",
    "RESV_DEL_HOLD",
    "POWER_UP_NODE",
}

SLURM_STATE_ALIASES = {
    "BF": "BOOT_FAIL",
    "CA": "CANCELLED",
    "CANCELED": "CANCELLED",
    "CD": "COMPLETED",
    "CF": "CONFIGURING",
    "CG": "COMPLETING",
    "DL": "DEADLINE",
    "F": "FAILED",
    "NF": "NODE_FAIL",
    "OOM": "OUT_OF_MEMORY",
    "PD": "PENDING",
    "PR": "PREEMPTED",
    "R": "RUNNING",
    "RD": "RESV_DEL_HOLD",
    "RF": "REQUEUE_FED",
    "RH": "REQUEUE_HOLD",
    "RQ": "REQUEUED",
    "RS": "RESIZING",
    "RV": "REVOKED",
    "SE": "SPECIAL_EXIT",
    "SI": "SIGNALING",
    "SO": "STAGE_OUT",
    "ST": "STOPPED",
    "S": "SUSPENDED",
    "TO": "TIMEOUT",
}

SLURM_KNOWN_STATES = (
    set(SLURM_FAILURE_STATES) | set(SLURM_ACTIVE_STATES) | {"COMPLETED"}
)


@dataclass(frozen=True)
class _PidSnapshot:
    pid: int
    start_token: str
    cpu_seconds: float | None


@dataclass(frozen=True)
class _PidMonitor:
    start_token: str
    last_cpu_seconds: float | None
    last_progress_monotonic: float
    progress_observable: bool


@dataclass(frozen=True)
class _SlurmMonitor:
    last_state: str
    last_state_change_monotonic: float
    unknown_polls: int


def _is_zombie_process(pid: int) -> bool:
    """Detect exited zombie (`Z`/`X`) processes whose parent has not called `waitpid` yet."""
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        try:
            raw = proc_stat.read_text(encoding="utf-8", errors="replace")
            rparen = raw.rfind(")")
            if rparen >= 0:
                after = raw[rparen + 1 :].strip().split()
                if after and after[0][:1].upper() in {"Z", "X"}:
                    return True
        except OSError:
            pass
    if os.name != "nt":
        stat_str = _read_ps_field(pid, "stat")
        if stat_str and stat_str[:1].upper() in {"Z", "X"}:
            return True
    return False


def pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if hasattr(os, "waitpid"):
        try:
            waited_pid, _ = os.waitpid(pid, os.WNOHANG)
        except (ChildProcessError, OSError):
            waited_pid = 0
        if waited_pid == pid:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return not _is_zombie_process(pid)
    except OSError:
        return False
    return not _is_zombie_process(pid)


def _read_ps_field(pid: int, field: str) -> str:
    ps_bin = shutil.which("ps")
    if ps_bin is None:
        return ""
    try:
        res = subprocess.run(
            [ps_bin, "-p", str(pid), "-o", f"{field}="],
            check=False,
            capture_output=True,
            text=True,
        )
    except (OSError, ValueError):
        return ""
    if res.returncode != 0:
        return ""
    for line in res.stdout.splitlines():
        tok = line.strip()
        if tok:
            return tok
    return ""


def _parse_ps_duration_seconds(raw: str) -> float | None:
    token = str(raw or "").strip()
    if not token:
        return None
    days = 0.0
    if "-" in token:
        day_text, _, rest = token.partition("-")
        try:
            days = float(day_text.strip())
        except ValueError:
            return None
        token = rest.strip()
    parts = token.split(":")
    try:
        if len(parts) == 3:
            hours, minutes, seconds = float(parts[0]), float(parts[1]), float(parts[2])
        elif len(parts) == 2:
            hours, minutes, seconds = 0.0, float(parts[0]), float(parts[1])
        elif len(parts) == 1:
            hours, minutes, seconds = 0.0, 0.0, float(parts[0])
        else:
            return None
    except ValueError:
        return None
    return days * 86400.0 + hours * 3600.0 + minutes * 60.0 + seconds


def _query_pid_snapshot(pid: int) -> _PidSnapshot | None:
    if not pid_is_alive(pid):
        return None
    start_token = _read_ps_field(pid, "lstart") or _read_ps_field(pid, "etime")
    cpu_seconds = _parse_ps_duration_seconds(_read_ps_field(pid, "time"))
    return _PidSnapshot(pid=pid, start_token=start_token, cpu_seconds=cpu_seconds)


def _initialize_pid_monitors(
    pid_numbers: list[int], *, now_monotonic: float
) -> tuple[list[int], dict[int, _PidMonitor], list[int]]:
    alive: list[int] = []
    monitors: dict[int, _PidMonitor] = {}
    dead: list[int] = []
    for pid in pid_numbers:
        snap = _query_pid_snapshot(pid)
        if snap is None:
            dead.append(pid)
            continue
        monitors[pid] = _PidMonitor(
            start_token=snap.start_token,
            last_cpu_seconds=snap.cpu_seconds,
            last_progress_monotonic=now_monotonic,
            progress_observable=(snap.cpu_seconds is not None),
        )
        alive.append(pid)
    return alive, monitors, dead


def _refresh_pid_monitors(
    pid_numbers: list[int],
    monitors: dict[int, _PidMonitor],
    *,
    now_monotonic: float,
    stall_seconds: float,
) -> tuple[list[int], dict[int, _PidMonitor], list[tuple[str, int]]]:
    alive: list[int] = []
    next_monitors: dict[int, _PidMonitor] = {}
    issues: list[tuple[str, int]] = []
    for pid in pid_numbers:
        mon = monitors.get(pid)
        snap = _query_pid_snapshot(pid)
        if snap is None:
            issues.append(("dead", pid))
            continue
        if mon is None or (
            mon.start_token and snap.start_token and mon.start_token != snap.start_token
        ):
            issues.append(("reused", pid))
            continue
        observable = bool(mon.progress_observable)
        last_cpu = mon.last_cpu_seconds
        last_prog = mon.last_progress_monotonic
        if snap.cpu_seconds is None:
            observable = False
        elif last_cpu is None or snap.cpu_seconds > (
            last_cpu + PID_STALL_PROGRESS_EPSILON_SECONDS
        ):
            last_prog = now_monotonic
            last_cpu = snap.cpu_seconds
        if (
            stall_seconds > 0
            and observable
            and (now_monotonic - last_prog) >= stall_seconds
        ):
            issues.append(("stalled", pid))
            continue
        next_monitors[pid] = _PidMonitor(
            start_token=mon.start_token or snap.start_token,
            last_cpu_seconds=last_cpu,
            last_progress_monotonic=last_prog,
            progress_observable=observable,
        )
        alive.append(pid)
    return alive, next_monitors, issues


def slurm_wait_tools_available() -> bool:
    return (
        shutil.which("sacct") is not None
        or shutil.which("squeue") is not None
        or shutil.which("scontrol") is not None
    )


def _normalize_slurm_state_token(raw: str) -> str | None:
    token = str(raw or "").strip()
    if not token:
        return None
    token = token.split("|", 1)[0].split("+", 1)[0].strip()
    if token:
        token = token.split()[0]
    token = SLURM_STATE_ALIASES.get(token.upper(), token.upper())
    return token if token in SLURM_KNOWN_STATES else None


def _classify_slurm_states(states: list[str]) -> str | None:
    for st in states:
        if st in SLURM_FAILURE_STATES:
            return st
    for st in states:
        if st in SLURM_ACTIVE_STATES:
            return st
    for st in states:
        if st == "COMPLETED":
            return st
    return None


def query_slurm_job_state(job_id: str) -> str:
    req_id = str(job_id).strip()
    sacct_bin = shutil.which("sacct")
    if sacct_bin:
        try:
            res = subprocess.run(
                [sacct_bin, "-n", "-P", "-o", "JobID,State", "-j", req_id],
                check=False,
                capture_output=True,
                text=True,
                timeout=SLURM_QUERY_TIMEOUT_SECONDS,
            )
        except (subprocess.TimeoutExpired, OSError, ValueError):
            res = None
        if res is not None and res.returncode == 0:
            job_states: dict[str, list[str]] = {}
            for line in res.stdout.splitlines():
                parts = line.split("|")
                if len(parts) >= 2:
                    jtok = parts[0].strip()
                    stok = _normalize_slurm_state_token(parts[1])
                    if jtok and stok:
                        job_states.setdefault(jtok, []).append(stok)
            if req_id in job_states:
                st = _classify_slurm_states(job_states[req_id])
                if st is not None:
                    return st

    squeue_bin = shutil.which("squeue")
    if squeue_bin:
        try:
            res = subprocess.run(
                [squeue_bin, "-h", "-j", req_id, "-o", "%T"],
                check=False,
                capture_output=True,
                text=True,
                timeout=SLURM_QUERY_TIMEOUT_SECONDS,
            )
        except (subprocess.TimeoutExpired, OSError, ValueError):
            res = None
        if res is not None and res.returncode == 0:
            states = [
                st
                for line in res.stdout.splitlines()
                for st in [_normalize_slurm_state_token(line)]
                if st is not None
            ]
            st = _classify_slurm_states(states)
            if st is not None:
                return st

    scontrol_bin = shutil.which("scontrol")
    if scontrol_bin:
        try:
            res = subprocess.run(
                [scontrol_bin, "show", "job", "-o", req_id],
                check=False,
                capture_output=True,
                text=True,
                timeout=SLURM_QUERY_TIMEOUT_SECONDS,
            )
        except (subprocess.TimeoutExpired, OSError, ValueError):
            res = None
        if res is not None and res.returncode == 0 and res.stdout:
            states = [
                st
                for match in re.finditer(r"\bJobState=([A-Za-z0-9_+]+)", res.stdout)
                for st in [_normalize_slurm_state_token(match.group(1))]
                if st is not None
            ]
            st = _classify_slurm_states(states)
            if st is not None:
                return st
    return "UNKNOWN"


def _refresh_slurm_monitors(
    slurm_job_numbers: list[str],
    monitors: dict[str, _SlurmMonitor],
    *,
    now_monotonic: float,
    unknown_poll_limit: int,
) -> tuple[
    list[str], list[tuple[str, str]], list[tuple[str, str]], dict[str, _SlurmMonitor]
]:
    pending: list[str] = []
    failed: list[tuple[str, str]] = []
    issues: list[tuple[str, str]] = []
    next_monitors: dict[str, _SlurmMonitor] = {}

    for job_id in slurm_job_numbers:
        prev = monitors.get(job_id)
        st = query_slurm_job_state(job_id)
        if prev is None:
            last_change = now_monotonic
            unk = 1 if st == "UNKNOWN" else 0
        else:
            last_change = (
                now_monotonic
                if st != prev.last_state
                else prev.last_state_change_monotonic
            )
            unk = prev.unknown_polls + 1 if st == "UNKNOWN" else 0

        mon = _SlurmMonitor(
            last_state=st,
            last_state_change_monotonic=last_change,
            unknown_polls=unk,
        )
        if st == "COMPLETED":
            continue
        if st in SLURM_FAILURE_STATES:
            failed.append((job_id, st))
            continue
        if st == "UNKNOWN" and unk >= unknown_poll_limit:
            issues.append(("unqueryable", job_id))
            continue
        pending.append(job_id)
        next_monitors[job_id] = mon

    return pending, failed, issues, next_monitors


def _read_tail_lines(path: Path, max_lines: int = 40) -> str:
    if not path.is_file():
        return ""
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    chunk = raw[-65536:].decode("utf-8", errors="replace")
    lines = chunk.splitlines()
    return "\n".join(lines[-max(1, max_lines) :])


def _check_log_watchers(
    watchers: list[dict[str, Any]],
    *,
    cwd: Path,
) -> tuple[str | None, dict[str, Any] | None]:
    for item in watchers:
        raw_path = str(item.get("path") or "").strip()
        if not raw_path:
            continue
        path = Path(raw_path).expanduser()
        if not path.is_absolute():
            path = (cwd / path).resolve()
        tail_count = int(item.get("tail_lines") or 40)
        tail_text = _read_tail_lines(path, max_lines=max(40, tail_count))
        if not tail_text:
            continue

        err_pat = str(item.get("error_regex") or "").strip()
        if err_pat:
            match = re.search(err_pat, tail_text, flags=re.MULTILINE)
            if match:
                return "log_error_detected", {
                    "path": str(path),
                    "matched": match.group(0)[:200],
                    "pattern": err_pat,
                    "log_tail": "\n".join(tail_text.splitlines()[-tail_count:]),
                }

        done_pat = str(item.get("done_regex") or "").strip()
        if done_pat:
            match = re.search(done_pat, tail_text, flags=re.MULTILINE)
            if match:
                return "log_done_detected", {
                    "path": str(path),
                    "matched": match.group(0)[:200],
                    "pattern": done_pat,
                    "log_tail": "\n".join(tail_text.splitlines()[-tail_count:]),
                }
    return None, None


class JobWaitTool(HarnessTool):
    """Python-native asynchronous PID and SLURM job monitor (zero LLM tokens burned while waiting)."""

    @property
    def name(self) -> str:
        return "job_wait"

    @property
    def summary(self) -> str:
        return (
            "Sleep in Python (0 LLM tokens) monitoring local PIDs, SLURM jobs, "
            "and simulation log divergence until wake condition"
        )

    @property
    def description(self) -> str:
        return (
            "Monitor detached local PIDs and/or SLURM job IDs in pure Python without "
            "spending LLM tokens. Wakes automatically when jobs finish, fail, stall, "
            "or trigger an optional `watch_files` error/convergence regex."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "pids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Local detached process IDs to monitor.",
                },
                "slurm_jobs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "SLURM job IDs (e.g. '482910' or '482910_1') to monitor.",
                },
                "poll_interval_sec": {
                    "type": "number",
                    "description": "Seconds between Python status checks (default 60).",
                },
                "max_wait_sec": {
                    "type": "number",
                    "description": "Maximum total wait seconds before waking with status report (default 14400 = 4h).",
                },
                "wake_on": {
                    "type": "string",
                    "enum": ["all", "any"],
                    "description": "`all` waits for all jobs (waking early on failure); `any` wakes when the first job finishes.",
                },
                "stall_sec": {
                    "type": "number",
                    "description": "CPU-time stall threshold in seconds for local PIDs (default 1800; 0 disables).",
                },
                "watch_files": {
                    "type": "array",
                    "description": "Optional log files to tail in Python for early divergence/completion wakeup.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "error_regex": {
                                "type": "string",
                                "description": "Regex waking immediately on divergence (e.g. 'NaN|MPI_ABORT|ERROR').",
                            },
                            "done_regex": {
                                "type": "string",
                                "description": "Regex waking when target milestone is reached.",
                            },
                            "tail_lines": {"type": "integer"},
                        },
                        "required": ["path"],
                    },
                },
            },
        }

    async def execute(
        self,
        arguments: dict[str, Any],
        ctx: ToolContext,
        *,
        tool_call_id: str = "",
    ) -> ToolResultBlock:
        raw_pids = arguments.get("pids") or []
        raw_slurm = arguments.get("slurm_jobs") or []
        pids = [int(p) for p in raw_pids if int(p) > 0]
        slurm_jobs = [str(j).strip() for j in raw_slurm if str(j).strip()]
        watchers = [
            w for w in (arguments.get("watch_files") or []) if isinstance(w, dict)
        ]

        if not pids and not slurm_jobs:
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content="Error: Provide at least one PID in `pids` or job ID in `slurm_jobs`.",
                is_error=True,
            )

        poll_interval = max(0.2, float(arguments.get("poll_interval_sec") or 60.0))
        max_wait = max(0.5, float(arguments.get("max_wait_sec") or 14400.0))
        wake_on = str(arguments.get("wake_on") or "all").strip().lower()
        stall_sec = max(0.0, float(arguments.get("stall_sec") or 1800.0))

        default_log = str(watchers[0].get("path")) if watchers else None
        if ctx.session is not None:
            for pid in pids:
                ctx.session.upsert_tracked_job(
                    TrackedJob(
                        kind="pid",
                        job_id=str(pid),
                        state="RUNNING",
                        log_path=default_log,
                    )
                )
            for jid in slurm_jobs:
                ctx.session.upsert_tracked_job(
                    TrackedJob(
                        kind="slurm",
                        job_id=jid,
                        state="PENDING",
                        log_path=default_log,
                    )
                )

        if slurm_jobs and not slurm_wait_tools_available():
            return ToolResultBlock(
                tool_call_id=tool_call_id,
                name=self.name,
                content=(
                    "Error: Cannot monitor SLURM jobs because neither `sacct` nor `squeue` "
                    "is available on PATH."
                ),
                is_error=True,
            )

        started = time.monotonic()
        alive_pids, pid_monitors, initially_dead_pids = _initialize_pid_monitors(
            pids, now_monotonic=started
        )
        completed_pids: list[int] = list(initially_dead_pids)
        pid_issues: list[tuple[str, int]] = []

        pending_slurm = list(slurm_jobs)
        slurm_monitors: dict[str, _SlurmMonitor] = {}
        completed_slurm: list[str] = []
        failed_slurm: list[tuple[str, str]] = []
        slurm_issues: list[tuple[str, str]] = []

        wake_reason = "completed"
        log_alert: dict[str, Any] | None = None

        while True:
            now = time.monotonic()
            elapsed = now - started

            if pending_slurm:
                prev_pending = set(pending_slurm)
                (
                    pending_slurm,
                    newly_failed,
                    newly_issues,
                    slurm_monitors,
                ) = _refresh_slurm_monitors(
                    pending_slurm,
                    slurm_monitors,
                    now_monotonic=now,
                    unknown_poll_limit=SLURM_UNKNOWN_CONSECUTIVE_LIMIT,
                )
                failed_ids = {jid for jid, _st in newly_failed}
                issue_ids = {jid for _st, jid in newly_issues}
                for finished_id in (
                    prev_pending - set(pending_slurm) - failed_ids - issue_ids
                ):
                    completed_slurm.append(finished_id)
                    if ctx.session is not None:
                        ctx.session.update_job_state("slurm", finished_id, "COMPLETED")
                for jid, st in newly_failed:
                    failed_slurm.append((jid, st))
                    if ctx.session is not None:
                        ctx.session.update_job_state("slurm", jid, st)
                for st, jid in newly_issues:
                    slurm_issues.append((st, jid))
                    if ctx.session is not None:
                        ctx.session.update_job_state("slurm", jid, st.upper())
                if ctx.session is not None:
                    for jid in pending_slurm:
                        mon = slurm_monitors.get(jid)
                        if mon is not None:
                            ctx.session.update_job_state("slurm", jid, mon.last_state)

            if ctx.session is not None:
                for dpid in completed_pids:
                    ctx.session.update_job_state("pid", str(dpid), "COMPLETED")

            if watchers:
                alert_reason, alert_payload = _check_log_watchers(watchers, cwd=ctx.cwd)
                if alert_reason is not None:
                    wake_reason = alert_reason
                    log_alert = alert_payload
                    break

            if failed_slurm:
                wake_reason = "slurm_failed"
                break
            if slurm_issues:
                wake_reason = "slurm_unqueryable"
                break
            if pid_issues:
                non_exit = [(kind, p) for kind, p in pid_issues if kind != "dead"]
                if non_exit:
                    wake_reason = f"pid_{non_exit[0][0]}"
                    break

            if not alive_pids and not pending_slurm:
                wake_reason = "all_completed"
                break
            if wake_on == "any" and (completed_pids or completed_slurm):
                wake_reason = "any_completed"
                break
            if elapsed >= max_wait:
                wake_reason = "max_wait_reached"
                break
            if ctx.abort_event is not None and ctx.abort_event.is_set():
                wake_reason = "interrupted_by_user"
                break

            sleep_until = min(now + poll_interval, started + max_wait)
            while time.monotonic() < sleep_until:
                if ctx.abort_event is not None and ctx.abort_event.is_set():
                    wake_reason = "interrupted_by_user"
                    break
                wait_elapsed = int(time.monotonic() - started)
                rem_poll = max(0, int(sleep_until - time.monotonic()))
                targets: list[str] = []
                if alive_pids:
                    targets.append("PID " + ",".join(str(p) for p in alive_pids))
                if pending_slurm:
                    slurm_tags = [
                        f"{jid}({slurm_monitors[jid].last_state if jid in slurm_monitors else '...'})"
                        for jid in pending_slurm
                    ]
                    targets.append("SLURM " + ",".join(slurm_tags))
                ctx.emit_status(
                    f"job_wait [{wait_elapsed}s, 0 tokens]: "
                    f"{' | '.join(targets)} (next check {rem_poll}s)"
                )
                await asyncio.sleep(min(0.5, max(0.05, sleep_until - time.monotonic())))

            if wake_reason == "interrupted_by_user":
                break

            if alive_pids:
                now2 = time.monotonic()
                alive_pids, pid_monitors, new_pid_issues = _refresh_pid_monitors(
                    alive_pids,
                    pid_monitors,
                    now_monotonic=now2,
                    stall_seconds=stall_sec,
                )
                for status, pid_val in new_pid_issues:
                    if status == "dead":
                        completed_pids.append(pid_val)
                        if ctx.session is not None:
                            ctx.session.update_job_state(
                                "pid", str(pid_val), "COMPLETED"
                            )
                    else:
                        pid_issues.append((status, pid_val))
                        if ctx.session is not None:
                            ctx.session.update_job_state(
                                "pid", str(pid_val), status.upper()
                            )

        total_elapsed = round(time.monotonic() - started, 2)
        log_tails: dict[str, str] = {}
        for w in watchers:
            raw_p = str(w.get("path") or "").strip()
            if raw_p:
                p = Path(raw_p).expanduser()
                if not p.is_absolute():
                    p = (ctx.cwd / p).resolve()
                tail = _read_tail_lines(p, max_lines=int(w.get("tail_lines") or 30))
                if tail:
                    log_tails[str(p)] = tail

        report: dict[str, Any] = {
            "wake_reason": wake_reason,
            "elapsed_sec": total_elapsed,
            "alive_pids": alive_pids,
            "completed_pids": completed_pids,
            "pid_issues": [
                {"status": st, "pid": p} for st, p in pid_issues if st != "dead"
            ],
            "pending_slurm_jobs": pending_slurm,
            "completed_slurm_jobs": completed_slurm,
            "failed_slurm_jobs": [
                {"job_id": jid, "state": st} for jid, st in failed_slurm
            ],
            "slurm_issues": [{"status": st, "job_id": jid} for st, jid in slurm_issues],
        }
        if log_alert is not None:
            report["log_alert"] = log_alert
        if log_tails:
            report["log_tails"] = log_tails

        is_err = wake_reason in {
            "slurm_failed",
            "slurm_unqueryable",
            "pid_stalled",
            "pid_reused",
            "log_error_detected",
        }
        return ToolResultBlock(
            tool_call_id=tool_call_id,
            name=self.name,
            content=json.dumps(report, indent=2, ensure_ascii=False),
            is_error=is_err,
            details=report,
        )


# Backward-compat alias for internal test hooks
_slurm_wait_tools_available = slurm_wait_tools_available


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fermilink-job-wait",
        description="Block on local PIDs and/or SLURM jobs in Python at zero token cost.",
    )
    parser.add_argument(
        "--pid", type=int, action="append", default=[], help="PID to watch."
    )
    parser.add_argument(
        "--slurm", type=str, action="append", default=[], help="SLURM job ID."
    )
    parser.add_argument(
        "--interval", type=float, default=60.0, help="Poll interval seconds."
    )
    parser.add_argument(
        "--max-wait", type=float, default=14400.0, help="Max wait seconds."
    )
    parser.add_argument(
        "--log", type=str, default="", help="Optional log file to tail."
    )
    parser.add_argument(
        "--error-regex",
        type=str,
        default="",
        help="Optional early-wake error regex on --log.",
    )
    args = parser.parse_args(argv)

    tool = JobWaitTool()
    watchers: list[dict[str, Any]] = []
    if args.log:
        w: dict[str, Any] = {"path": args.log}
        if args.error_regex:
            w["error_regex"] = args.error_regex
        watchers.append(w)

    cwd = Path.cwd().resolve()
    session: HarnessSession | None = None
    raw_sess = (os.getenv("FERMILINK_SESSION_FILE") or "").strip()
    if raw_sess:
        sess_path = Path(raw_sess).expanduser()
        if sess_path.is_file():
            try:
                session = HarnessSession.load_file(sess_path, fallback_cwd=cwd)
            except Exception:
                session = None

    ctx = ToolContext(cwd=cwd, session=session)
    res = asyncio.run(
        tool.execute(
            {
                "pids": args.pid,
                "slurm_jobs": args.slurm,
                "poll_interval_sec": args.interval,
                "max_wait_sec": args.max_wait,
                "watch_files": watchers,
            },
            ctx,
        )
    )
    print(res.content)
    return 1 if res.is_error else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_cli_main(sys.argv[1:]))
