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
from typing import Any, NamedTuple

from fermilink.harness.session import HarnessSession, TrackedJob
from fermilink.harness.tools.base import EXIT_FILE_LAUNCH_RECIPE, HarnessTool, ToolContext
from fermilink.harness.types import ToolResultBlock

PID_STALL_PROGRESS_EPSILON_SECONDS = 0.25
# How long an exit-status file may take to appear after its PID is gone.
PID_EXIT_FILE_GRACE_SECONDS = 2.0
SLURM_QUERY_TIMEOUT_SECONDS = 8.0
SLURM_UNKNOWN_CONSECUTIVE_LIMIT = 3
# Poll ceiling when accounting is unavailable and `MinJobAge` cannot be read
# (assumes the controller keeps finished jobs for at least 60 s).
SLURM_NO_ACCOUNTING_FALLBACK_POLL_SECONDS = 30.0
LOG_TAIL_READ_BYTES = 65536

# Launch recipe that makes a detached job's exit status verifiable via `exit_files`.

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

SLURM_FINAL_STATES = set(SLURM_FAILURE_STATES) | {"COMPLETED"}

# One-line meaning of every `wake_reason` (also used as the report `summary`).
WAKE_REASON_SUMMARIES = {
    "all_completed": "Every watched job finished and is verified successful.",
    "all_finished_unverified": (
        "Every watched job has ended, but at least one is NOT verified successful "
        "(exit status or final state unknown); check its log/output files."
    ),
    "any_completed": (
        "wake_on=any: at least one watched job finished and every finished job "
        "is verified successful."
    ),
    "any_finished_unverified": (
        "wake_on=any: at least one watched job has ended but is NOT verified "
        "successful (exit status or final state unknown); check its log/output files."
    ),
    "pid_failed": "A watched PID exited with a non-zero exit status.",
    "slurm_failed": "A watched SLURM job ended in a failure state.",
    "slurm_unqueryable": (
        "SLURM scheduler commands kept failing (controller unreachable or erroring); "
        "the job may still be queued or running."
    ),
    "slurm_not_found": (
        "A SLURM job ID is unknown to both the scheduler and accounting; "
        "the job ID is probably wrong."
    ),
    "pid_stalled": "A watched PID's process tree made no CPU progress for `stall_sec`.",
    "pid_reused": "A watched PID now belongs to a different process.",
    "log_error_detected": "A `watch_files` error_regex matched.",
    "log_done_detected": "A `watch_files` done_regex matched.",
    "max_wait_reached": "max_wait_sec elapsed while jobs were still active.",
    "interrupted_by_user": "The wait was interrupted; watched jobs were left untouched.",
}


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
    # Per-wait record of what the scheduler said while the job was visible.
    use_sacct: bool = True
    last_seen_state: str = ""
    exit_code: str = ""
    stdout_path: str = ""
    stderr_path: str = ""
    details_checked: bool = False
    error: str = ""


class _SlurmCmd(NamedTuple):
    """Outcome of one read-only scheduler command."""

    status: str  # "ok" (exit 0) | "failed" (non-zero exit) | "missing" | "timeout"
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class _SlurmJobInfo:
    state: str = "UNKNOWN"
    exit_code: str = ""
    stdout_path: str = ""
    stderr_path: str = ""
    # The scheduler answered and does not know this job ID.
    absent: bool = False
    # `sacct` ran successfully (even if it had no row for the job).
    accounting_answered: bool = False
    # Why scheduler commands could not answer (stderr, timeout).
    error: str = ""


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


def _reap_child(pid: int) -> tuple[bool, int | None]:
    """Reap `pid` if it is our own exited child: `(reaped, shell-style exit code)`."""
    if not hasattr(os, "waitpid"):
        return False, None
    try:
        waited_pid, status = os.waitpid(pid, os.WNOHANG)
    except (ChildProcessError, OSError):
        return False, None
    if waited_pid != pid:
        return False, None
    try:
        code = os.waitstatus_to_exitcode(status)
    except ValueError:
        return True, None
    # Killed by a signal: report it the way a shell's `$?` does.
    return True, code if code >= 0 else 128 - code


def _probe_pid(pid: int) -> tuple[bool, int | None]:
    """Return `(alive, exit_code)`.

    `exit_code` is known only when the PID was this process's own child and has
    just been reaped here; for any other process it is `None`.
    """
    if pid <= 0:
        return False, None
    reaped, exit_code = _reap_child(pid)
    if reaped:
        return False, exit_code
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False, None
    except PermissionError:
        pass
    except OSError:
        return False, None
    if not _is_zombie_process(pid):
        return True, None
    # It exited since the reap attempt above; collect its status if it is ours.
    return False, _reap_child(pid)[1]


def pid_is_alive(pid: int) -> bool:
    return _probe_pid(pid)[0]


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


def _read_process_table() -> dict[int, tuple[int, float | None]]:
    """Return `{pid: (ppid, cpu_seconds)}` for all processes (empty if `ps` is unusable)."""
    ps_bin = shutil.which("ps")
    if ps_bin is None:
        return {}
    try:
        res = subprocess.run(
            [ps_bin, "-A", "-o", "pid=,ppid=,time="],
            check=False,
            capture_output=True,
            text=True,
        )
    except (OSError, ValueError):
        return {}
    if res.returncode != 0:
        return {}
    table: dict[int, tuple[int, float | None]] = {}
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        try:
            table[int(parts[0])] = (
                int(parts[1]),
                _parse_ps_duration_seconds(parts[2]),
            )
        except ValueError:
            continue
    return table


def _tree_cpu_seconds(
    pid: int, table: dict[int, tuple[int, float | None]]
) -> float | None:
    """CPU seconds of `pid` plus all of its live descendants, or `None` if not in `table`."""
    if pid not in table:
        return None
    children: dict[int, list[int]] = {}
    for child, (parent, _cpu) in table.items():
        children.setdefault(parent, []).append(child)
    total: float | None = None
    seen: set[int] = set()
    stack = [pid]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        cpu = table[current][1]
        if cpu is not None:
            total = cpu if total is None else total + cpu
        stack.extend(children.get(current, []))
    return total


def _query_pid_snapshot(
    pid: int, table: dict[int, tuple[int, float | None]] | None = None
) -> tuple[_PidSnapshot | None, int | None]:
    """Return `(snapshot, exit_code)`; `snapshot` is `None` once the PID is gone."""
    alive, exit_code = _probe_pid(pid)
    if not alive:
        return None, exit_code
    start_token = _read_ps_field(pid, "lstart") or _read_ps_field(pid, "etime")
    # A detached job is often a thin shell wrapper, so progress is measured over
    # the whole process tree rather than the watched PID alone.
    cpu_seconds = _tree_cpu_seconds(pid, table or {})
    if cpu_seconds is None:
        cpu_seconds = _parse_ps_duration_seconds(_read_ps_field(pid, "time"))
    return (
        _PidSnapshot(pid=pid, start_token=start_token, cpu_seconds=cpu_seconds),
        None,
    )


def _initialize_pid_monitors(
    pid_numbers: list[int], *, now_monotonic: float
) -> tuple[list[int], dict[int, _PidMonitor], list[int], dict[int, int]]:
    alive: list[int] = []
    monitors: dict[int, _PidMonitor] = {}
    dead: list[int] = []
    exit_codes: dict[int, int] = {}
    table = _read_process_table() if pid_numbers else {}
    for pid in pid_numbers:
        snap, exit_code = _query_pid_snapshot(pid, table)
        if snap is None:
            dead.append(pid)
            if exit_code is not None:
                exit_codes[pid] = exit_code
            continue
        monitors[pid] = _PidMonitor(
            start_token=snap.start_token,
            last_cpu_seconds=snap.cpu_seconds,
            last_progress_monotonic=now_monotonic,
            progress_observable=(snap.cpu_seconds is not None),
        )
        alive.append(pid)
    return alive, monitors, dead, exit_codes


def _refresh_pid_monitors(
    pid_numbers: list[int],
    monitors: dict[int, _PidMonitor],
    *,
    now_monotonic: float,
    stall_seconds: float,
) -> tuple[list[int], dict[int, _PidMonitor], list[tuple[str, int]], dict[int, int]]:
    alive: list[int] = []
    next_monitors: dict[int, _PidMonitor] = {}
    issues: list[tuple[str, int]] = []
    exit_codes: dict[int, int] = {}
    table = _read_process_table() if pid_numbers else {}
    for pid in pid_numbers:
        mon = monitors.get(pid)
        snap, exit_code = _query_pid_snapshot(pid, table)
        if snap is None:
            issues.append(("dead", pid))
            if exit_code is not None:
                exit_codes[pid] = exit_code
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
        elif last_cpu is None or (
            # A drop means a CPU-consuming descendant exited, which is activity too.
            abs(snap.cpu_seconds - last_cpu)
            > PID_STALL_PROGRESS_EPSILON_SECONDS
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
    return alive, next_monitors, issues, exit_codes


def _resolve_under_cwd(raw_path: str, cwd: Path) -> Path:
    path = Path(raw_path).expanduser()
    return path if path.is_absolute() else (cwd / path).resolve()


def _file_signature(path: Path) -> tuple[int, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def _read_exit_file(
    path: Path, stale_signature: tuple[int, int, int] | None = None
) -> int | None:
    """Parse an exit-status file (`...; echo $? > run.exit`).

    Returns `None` if the file is absent, not an integer, or still identical to
    `stale_signature` (a file left over from an earlier run).
    """
    if stale_signature is not None and _file_signature(path) == stale_signature:
        return None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            text = handle.read(64).strip()
    except OSError:
        return None
    return int(text) if re.fullmatch(r"[+-]?\d+", text) else None


async def _resolve_pid_outcome(
    pid: int,
    exit_file: Path | None,
    reaped_exit_code: int | None,
    *,
    seen_running: bool,
    stale_signature: tuple[int, int, int] | None = None,
) -> dict[str, Any]:
    """Classify a PID that is gone as COMPLETED, FAILED, EXITED, or NOT_FOUND."""
    exit_code: int | None = None
    source: str | None = None
    if exit_file is not None:
        deadline = time.monotonic() + max(0.0, PID_EXIT_FILE_GRACE_SECONDS)
        while True:
            exit_code = _read_exit_file(exit_file, stale_signature)
            if exit_code is not None or time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.1)
        if exit_code is not None:
            source = "exit_file"
    if exit_code is None and reaped_exit_code is not None:
        exit_code, source = reaped_exit_code, "waitpid"

    result: dict[str, Any] = {"kind": "pid", "pid": pid}
    if exit_code is not None:
        if source != "exit_file":
            origin = "reaped from the child process"
        elif seen_running:
            origin = f"read from exit file {exit_file}"
        else:
            origin = (
                f"read from exit file {exit_file}; the PID was already gone when "
                "the wait began, so this assumes the file belongs to this run"
            )
        result.update(exit_code=exit_code, exit_status_source=source)
        if exit_code == 0:
            result["state"] = "COMPLETED"
            result["message"] = (
                f"PID {pid} finished successfully (exit status 0, {origin})."
            )
        else:
            signal_note = (
                f"; 128+{exit_code - 128} usually means killed by signal {exit_code - 128}"
                if 128 < exit_code < 193
                else ""
            )
            result["state"] = "FAILED"
            result["message"] = (
                f"PID {pid} FAILED with exit code {exit_code} ({origin}{signal_note}). "
                "Inspect its log before continuing."
            )
    else:
        if exit_file is None:
            why = "no `exit_files` entry was given for it"
        elif stale_signature is not None and exit_file.exists():
            why = (
                f"exit file {exit_file} already existed while the PID was running "
                "and was not rewritten, so it is left over from an earlier run"
            )
        else:
            why = f"exit file {exit_file} is missing or does not contain an integer"
        if seen_running:
            result["state"] = "EXITED"
            result["message"] = (
                f"PID {pid} has exited but its exit status is unknown ({why}), so "
                "success is NOT verified. Check its log/output for errors or a "
                "completion marker."
            )
        else:
            result["state"] = "NOT_FOUND"
            result["message"] = (
                f"PID {pid} was not running when the wait began: it may have "
                f"finished earlier or the PID may be wrong. Its exit status is "
                f"unknown ({why}); check its log/output."
            )
    if exit_file is not None:
        result["exit_file"] = str(exit_file)
    return result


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


def _run_slurm_command(name: str, args: list[str]) -> _SlurmCmd:
    """Run one read-only scheduler query (`sacct`, `squeue`, or `scontrol`)."""
    binary = shutil.which(name)
    if not binary:
        return _SlurmCmd("missing")
    try:
        res = subprocess.run(
            [binary, *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=SLURM_QUERY_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return _SlurmCmd(
            "timeout", "", f"timed out after {SLURM_QUERY_TIMEOUT_SECONDS:g}s"
        )
    except (OSError, ValueError) as exc:
        return _SlurmCmd("failed", "", str(exc))
    return _SlurmCmd(
        "ok" if res.returncode == 0 else "failed",
        str(getattr(res, "stdout", "") or ""),
        str(getattr(res, "stderr", "") or ""),
    )


def _sacct_args(job_id: str) -> list[str]:
    return ["-n", "-P", "-o", "JobID,State,ExitCode", "-j", job_id]


def _slurm_accounting_unavailable(job_id: str) -> bool:
    """True when `sacct` is missing or says accounting storage is disabled."""
    res = _run_slurm_command("sacct", _sacct_args(str(job_id).strip()))
    if res.status == "missing":
        return True
    return res.status == "failed" and bool(
        re.search(
            r"accounting storage is disabled", res.stderr + res.stdout, re.IGNORECASE
        )
    )


def _query_slurm_min_job_age() -> float | None:
    """Seconds the controller keeps a finished job visible (`MinJobAge`), if readable."""
    res = _run_slurm_command("scontrol", ["show", "config"])
    if res.status != "ok":
        return None
    match = re.search(r"^\s*MinJobAge\s*=\s*(\d+)", res.stdout, flags=re.MULTILINE)
    return float(match.group(1)) if match else None


def _scontrol_field(record: str, key: str) -> str:
    match = re.search(
        rf"(?:^|\s){key}=(.*?)(?=\s+[A-Za-z]\w*=|\s*$)", record, flags=re.MULTILINE
    )
    return match.group(1).strip() if match else ""


def _parse_scontrol_job(output: str) -> tuple[str | None, str, str, str]:
    """Return `(state, exit_code, stdout_path, stderr_path)` from `scontrol show job -o`."""
    state_re = r"\bJobState=([A-Za-z0-9_+]+)"
    states = [
        st
        for match in re.finditer(state_re, output)
        for st in [_normalize_slurm_state_token(match.group(1))]
        if st is not None
    ]
    state = _classify_slurm_states(states)
    record = output
    if len(states) > 1:
        # Several records (array tasks): use the one that decided the state.
        for line in output.splitlines():
            match = re.search(state_re, line)
            if match and _normalize_slurm_state_token(match.group(1)) == state:
                record = line
                break
    return (
        state,
        _scontrol_field(record, "ExitCode"),
        _scontrol_field(record, "StdOut"),
        _scontrol_field(record, "StdErr"),
    )


def _classify_slurm_failure(name: str, res: _SlurmCmd) -> tuple[bool, str]:
    """For a command that gave no state, return `(job_unknown_to_scheduler, error)`."""
    if res.status not in {"failed", "timeout"}:
        return False, ""
    text = (res.stderr or res.stdout).strip()
    if res.status == "failed" and re.search(
        r"invalid job id", res.stderr + res.stdout, re.IGNORECASE
    ):
        return True, ""
    return False, f"{name}: {text.splitlines()[0].strip()[:200] if text else 'failed'}"


def _query_slurm_job(
    job_id: str, *, use_sacct: bool = True, want_details: bool = False
) -> _SlurmJobInfo:
    """Query `sacct` -> `squeue` -> `scontrol` for one job's state and details."""
    req_id = str(job_id).strip()
    state: str | None = None
    exit_code = stdout_path = stderr_path = ""
    accounting_answered = False
    absent = False
    errors: list[str] = []

    if use_sacct:
        res = _run_slurm_command("sacct", _sacct_args(req_id))
        if res.status == "ok":
            accounting_answered = True
            rows: list[tuple[str, str]] = []
            for line in res.stdout.splitlines():
                parts = line.split("|")
                if len(parts) >= 2 and parts[0].strip() == req_id:
                    stok = _normalize_slurm_state_token(parts[1])
                    if stok:
                        rows.append((stok, parts[2].strip() if len(parts) > 2 else ""))
            state = _classify_slurm_states([st for st, _code in rows])
            if state is not None:
                exit_code = next(code for st, code in rows if st == state)

    if state is None:
        res = _run_slurm_command("squeue", ["-h", "-j", req_id, "-o", "%T"])
        if res.status == "ok":
            state = _classify_slurm_states(
                [
                    st
                    for line in res.stdout.splitlines()
                    for st in [_normalize_slurm_state_token(line)]
                    if st is not None
                ]
            )
        else:
            unknown, error = _classify_slurm_failure("squeue", res)
            absent = absent or unknown
            errors.append(error)

    # `scontrol` is the state fallback and the only source of output paths.
    if state is None or want_details or (state in SLURM_FINAL_STATES and not exit_code):
        res = _run_slurm_command("scontrol", ["show", "job", "-o", req_id])
        if res.status == "ok" and res.stdout:
            sc_state, sc_exit, stdout_path, stderr_path = _parse_scontrol_job(
                res.stdout
            )
            if state is None:
                state = sc_state
            if sc_state == state and not exit_code:
                exit_code = sc_exit
        elif state is None:
            unknown, error = _classify_slurm_failure("scontrol", res)
            absent = absent or unknown
            errors.append(error)

    return _SlurmJobInfo(
        state=state or "UNKNOWN",
        # A running job already shows `ExitCode=0:0`; only a final one is meaningful.
        exit_code=exit_code if state in SLURM_FINAL_STATES else "",
        stdout_path=stdout_path,
        stderr_path=stderr_path,
        absent=absent and state is None,
        accounting_answered=accounting_answered,
        error="; ".join(e for e in errors if e) if state is None else "",
    )


def query_slurm_job_state(job_id: str) -> str:
    return _query_slurm_job(job_id).state


def _refresh_slurm_monitors(
    slurm_job_numbers: list[str],
    monitors: dict[str, _SlurmMonitor],
    *,
    now_monotonic: float,
    unknown_poll_limit: int,
) -> tuple[
    list[str], list[tuple[str, str]], list[tuple[str, str]], dict[str, _SlurmMonitor]
]:
    """Poll each job once.

    Returns `(pending, failed, issues, monitors)`. Jobs in none of the first
    three lists are COMPLETED. `issues` statuses: `left_queue` (unknown to the
    scheduler, no accounting answer), `not_found` (unknown to the scheduler and
    to accounting), `unqueryable` (scheduler commands kept failing). `monitors`
    holds the latest record of every job polled, finished ones included.
    """
    pending: list[str] = []
    failed: list[tuple[str, str]] = []
    issues: list[tuple[str, str]] = []
    next_monitors: dict[str, _SlurmMonitor] = {}

    for job_id in slurm_job_numbers:
        prev = monitors.get(job_id)
        info = _query_slurm_job(
            job_id,
            use_sacct=prev.use_sacct if prev is not None else True,
            want_details=prev is None or not prev.details_checked,
        )
        st = info.state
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

        seen = st != "UNKNOWN"
        next_monitors[job_id] = _SlurmMonitor(
            last_state=st,
            last_state_change_monotonic=last_change,
            unknown_polls=unk,
            use_sacct=prev.use_sacct if prev is not None else True,
            last_seen_state=st if seen else (prev.last_seen_state if prev else ""),
            exit_code=info.exit_code,
            stdout_path=info.stdout_path or (prev.stdout_path if prev else ""),
            stderr_path=info.stderr_path or (prev.stderr_path if prev else ""),
            details_checked=seen or bool(prev and prev.details_checked),
            error=info.error,
        )
        if st == "COMPLETED":
            continue
        if st in SLURM_FAILURE_STATES:
            failed.append((job_id, st))
            continue
        if st == "UNKNOWN":
            limit_hit = unk >= unknown_poll_limit
            # "Invalid job id" is a definite answer; anything else gets retried.
            if info.absent or (limit_hit and not info.error):
                issues.append(
                    ("not_found" if info.accounting_answered else "left_queue", job_id)
                )
                continue
            if limit_hit:
                issues.append(("unqueryable", job_id))
                continue
        pending.append(job_id)

    return pending, failed, issues, next_monitors


def _describe_slurm_outcome(
    job_id: str,
    state: str,
    mon: _SlurmMonitor | None,
    *,
    prior: TrackedJob | None = None,
    from_ledger: bool = False,
    accounting_unavailable: bool = False,
    min_job_age: float | None = None,
) -> dict[str, Any]:
    """Build the report entry for a SLURM job that left the pending set.

    `prior` is what an earlier wait left in the session ledger for this job.
    """
    mon = mon or _SlurmMonitor("", 0.0, 0)
    prior_state = prior.state.upper() if prior is not None else ""
    last_seen = mon.last_seen_state or (
        prior_state if prior_state in SLURM_ACTIVE_STATES else ""
    )
    paths = {
        "stdout": mon.stdout_path,
        "stderr": mon.stderr_path,
        "log_path": (prior.log_path or "") if prior and not mon.stdout_path else "",
    }
    paths = {key: path for key, path in paths.items() if path}
    files = ", ".join(f"{key}={path}" for key, path in paths.items())
    inspect = "inspect its output files " + (
        f"({files})" if files else "(e.g. slurm-<jobid>.out in the submit directory)"
    )
    exit_note = f" (exit code {mon.exit_code})" if mon.exit_code else ""

    result: dict[str, Any] = {"kind": "slurm", "job_id": job_id, "state": state}
    if mon.exit_code and not from_ledger:
        result["exit_code"] = mon.exit_code
    result.update(paths)
    if from_ledger:
        result["source"] = "session_ledger"
        message = (
            f"SLURM job {job_id} is no longer known to the scheduler; its final "
            f"state {state} was recorded in the session ledger by an earlier wait."
        )
        if state != "COMPLETED":
            message += f" To see why, {inspect}."
    elif state == "COMPLETED":
        message = f"SLURM job {job_id} COMPLETED{exit_note}."
    elif state == "LEFT_QUEUE":
        if last_seen:
            result["last_seen_state"] = last_seen
        reason = (
            "SLURM accounting is disabled on this cluster"
            if accounting_unavailable
            else "SLURM accounting (sacct) did not answer"
        )
        if mon.last_seen_state:
            seen_note = f"Last seen state: {last_seen}."
        else:
            seen_note = (
                "It was never visible during this wait"
                + (
                    f" (the session ledger last recorded {last_seen})"
                    if last_seen
                    else ""
                )
                + ": it may have ended "
                + (
                    f"more than MinJobAge={min_job_age:g}s ago"
                    if min_job_age
                    else "before the scheduler dropped its record"
                )
                + ", or the job ID may be wrong."
            )
        message = (
            f"SLURM job {job_id} is no longer known to the scheduler and its final "
            f"state is unavailable because {reason}. {seen_note} Success is NOT "
            f"verified: {inspect} to determine the outcome."
        )
    elif state == "NOT_FOUND":
        message = (
            f"SLURM job {job_id} is unknown to both the scheduler and SLURM "
            "accounting; the job ID is probably wrong."
        )
    elif state == "UNQUERYABLE":
        if mon.error:
            result["detail"] = mon.error
        message = (
            f"SLURM scheduler commands failed for job {job_id} on "
            f"{mon.unknown_polls} consecutive polls "
            f"({mon.error or 'no state returned'}); the controller may be "
            "unreachable. The job's state is unknown and it may still be queued or "
            "running: retry later."
        )
    else:
        message = (
            f"SLURM job {job_id} ended in state {state}{exit_note}. "
            f"To see why, {inspect}."
        )
    result["message"] = message
    return result


def _read_tail_lines(path: Path, max_lines: int = 40) -> str:
    if not path.is_file():
        return ""
    try:
        # Read only the tail so a multi-GB log is not loaded on every poll.
        with path.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - LOG_TAIL_READ_BYTES))
            raw = handle.read(LOG_TAIL_READ_BYTES)
    except OSError:
        return ""
    chunk = raw.decode("utf-8", errors="replace")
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
            "or trigger an optional `watch_files` error/convergence regex. "
            "A detached PID's exit status can only be verified from an exit-status "
            f"file: launch with `{EXIT_FILE_LAUNCH_RECIPE}` and pass "
            "`exit_files=['run.exit']` (parallel to `pids`). "
            "Per-job `state`: COMPLETED (verified success), FAILED (non-zero exit "
            "code; SLURM also TIMEOUT, CANCELLED, OUT_OF_MEMORY, NODE_FAIL, "
            "PREEMPTED, ...), EXITED (PID gone, exit status unknown: check its log), "
            "NOT_FOUND (PID not running when the wait began, or unknown SLURM job "
            "ID), LEFT_QUEUE (SLURM job no longer known to the scheduler and "
            "accounting is disabled: inspect its output files). "
            "`wake_reason`: `all_completed` only when every job is verified "
            "successful; `all_finished_unverified` when every job ended but some "
            "are EXITED/NOT_FOUND/LEFT_QUEUE; `any_completed` / "
            "`any_finished_unverified` for `wake_on=any`; errors are `pid_failed`, "
            "`slurm_failed`, `slurm_unqueryable` (scheduler commands failing), "
            "`slurm_not_found`, `pid_stalled`, `pid_reused`, `log_error_detected`; "
            "others are `log_done_detected`, `max_wait_reached`, `interrupted_by_user`."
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
                "exit_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Exit-status files parallel to `pids` by index (a missing or "
                        "empty entry means exit status unknown for that PID). Each "
                        "file holds the job's integer exit code, e.g. written by "
                        "`<command>; echo $? > run.exit`."
                    ),
                },
                "slurm_jobs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "SLURM job IDs (e.g. '482910' or '482910_1') to monitor.",
                },
                "poll_interval_sec": {
                    "type": "number",
                    "description": (
                        "Seconds between Python status checks (default 60). For SLURM "
                        "jobs on clusters without accounting it is capped at half of "
                        "`MinJobAge` so a finished job is seen before the scheduler "
                        "forgets it."
                    ),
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
                    "description": "CPU-time stall threshold in seconds for local PIDs, counting each PID's whole process tree (default 1800; 0 disables).",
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
        raw_exit_files = arguments.get("exit_files") or []
        if isinstance(raw_exit_files, str):
            raw_exit_files = [raw_exit_files]
        pids: list[int] = []
        exit_files: dict[int, Path] = {}
        for idx, raw_pid in enumerate(raw_pids):
            if int(raw_pid) <= 0:
                continue
            pids.append(int(raw_pid))
            raw_exit = raw_exit_files[idx] if idx < len(raw_exit_files) else None
            if str(raw_exit or "").strip():
                exit_files[int(raw_pid)] = _resolve_under_cwd(
                    str(raw_exit).strip(), ctx.cwd
                )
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
        raw_stall = arguments.get("stall_sec")
        # An explicit 0 disables stall detection; only an absent value defaults.
        stall_sec = 1800.0 if raw_stall in (None, "") else max(0.0, float(raw_stall))

        def set_ledger_state(kind: str, job_id: str, state: str) -> None:
            if ctx.session is None:
                return
            current = ctx.session.tracked_jobs.get(f"{kind}:{job_id}")
            if current is not None and current.state != state:
                ctx.session.update_job_state(kind, job_id, state)

        default_log = str(watchers[0].get("path")) if watchers else None
        # What earlier waits recorded for these SLURM jobs, read before overwriting.
        prior_slurm: dict[str, TrackedJob] = {}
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
                prior = ctx.session.tracked_jobs.get(f"slurm:{jid}")
                if prior is not None:
                    prior_slurm[jid] = prior
                    if prior.state.upper() in SLURM_FINAL_STATES:
                        # Keep a recorded final state until the scheduler says otherwise.
                        continue
                ctx.session.upsert_tracked_job(
                    TrackedJob(
                        kind="slurm",
                        job_id=jid,
                        state="PENDING",
                        log_path=default_log or (prior.log_path if prior else None),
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

        notes: list[str] = []
        # Without accounting, a finished job is only visible for `MinJobAge`
        # seconds, so `sacct` is skipped and polling must not outlast that window.
        accounting_unavailable = False
        min_job_age: float | None = None
        if slurm_jobs:
            accounting_unavailable = _slurm_accounting_unavailable(slurm_jobs[0])
        if accounting_unavailable:
            min_job_age = _query_slurm_min_job_age()
            if min_job_age is None:
                poll_cap = SLURM_NO_ACCOUNTING_FALLBACK_POLL_SECONDS
                cap_reason = "MinJobAge could not be read from `scontrol show config`"
            else:
                # MinJobAge=0 means finished jobs are never purged: no cap needed.
                poll_cap = min_job_age / 2.0
                cap_reason = f"half of MinJobAge={min_job_age:g}s"
            if 0 < poll_cap < poll_interval:
                notes.append(
                    "SLURM accounting is unavailable (sacct missing or accounting "
                    "storage disabled), so a finished job's state is only visible "
                    f"briefly: poll interval shortened from {poll_interval:g}s to "
                    f"{max(0.2, poll_cap):g}s ({cap_reason})."
                )
                poll_interval = max(0.2, poll_cap)

        started = time.monotonic()
        (
            alive_pids,
            pid_monitors,
            initially_dead_pids,
            reaped_exit_codes,
        ) = _initialize_pid_monitors(pids, now_monotonic=started)
        # An exit file that already exists while its PID is still running is left
        # over from an earlier run; it only counts once it has been rewritten.
        stale_exit_files = {
            pid: _file_signature(exit_files[pid])
            for pid in alive_pids
            if pid in exit_files
        }
        # Final outcome of every PID that is gone, keyed by PID.
        pid_results: dict[int, dict[str, Any]] = {}
        for dpid in initially_dead_pids:
            pid_results[dpid] = await _resolve_pid_outcome(
                dpid,
                exit_files.get(dpid),
                reaped_exit_codes.get(dpid),
                seen_running=False,
            )
            set_ledger_state("pid", str(dpid), pid_results[dpid]["state"])
        pid_issues: list[tuple[str, int]] = []

        pending_slurm = list(slurm_jobs)
        slurm_monitors: dict[str, _SlurmMonitor] = {
            jid: _SlurmMonitor(
                last_state="",
                last_state_change_monotonic=started,
                unknown_polls=0,
                use_sacct=not accounting_unavailable,
            )
            for jid in slurm_jobs
        }
        # Final outcome of every SLURM job that left the pending set, keyed by job ID.
        slurm_results: dict[str, dict[str, Any]] = {}
        completed_slurm: list[str] = []
        failed_slurm: list[tuple[str, str]] = []
        left_queue_slurm: list[str] = []
        slurm_issues: list[tuple[str, str]] = []

        def settle_slurm(jid: str, state: str, *, from_ledger: bool = False) -> None:
            slurm_results[jid] = _describe_slurm_outcome(
                jid,
                state,
                slurm_monitors.get(jid),
                prior=prior_slurm.get(jid),
                from_ledger=from_ledger,
                accounting_unavailable=accounting_unavailable,
                min_job_age=min_job_age,
            )
            if state == "COMPLETED":
                completed_slurm.append(jid)
            elif state in SLURM_FAILURE_STATES:
                failed_slurm.append((jid, state))
            elif state == "LEFT_QUEUE":
                left_queue_slurm.append(jid)
            set_ledger_state("slurm", jid, state)

        wake_reason = "completed"
        log_alert: dict[str, Any] | None = None

        while True:
            now = time.monotonic()
            elapsed = now - started

            if pending_slurm:
                prev_pending = list(pending_slurm)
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
                for finished_id in dict.fromkeys(prev_pending):
                    if finished_id not in {*pending_slurm, *failed_ids, *issue_ids}:
                        settle_slurm(finished_id, "COMPLETED")
                for jid, st in newly_failed:
                    settle_slurm(jid, st)
                for st, jid in newly_issues:
                    prior = prior_slurm.get(jid)
                    recorded = prior.state.upper() if prior is not None else ""
                    if st != "unqueryable" and recorded in SLURM_FINAL_STATES:
                        # Gone from the scheduler, but an earlier wait saw it end.
                        settle_slurm(jid, recorded, from_ledger=True)
                    elif st == "left_queue":
                        settle_slurm(jid, "LEFT_QUEUE")
                    else:
                        slurm_issues.append((st, jid))
                        settle_slurm(jid, st.upper())
                if ctx.session is not None:
                    for jid in pending_slurm:
                        mon = slurm_monitors.get(jid)
                        if mon is None:
                            continue
                        set_ledger_state("slurm", jid, mon.last_state)
                        tracked = ctx.session.tracked_jobs.get(f"slurm:{jid}")
                        if (
                            tracked is not None
                            and not tracked.log_path
                            and mon.stdout_path
                        ):
                            # Remember where the output goes for later waits.
                            ctx.session.upsert_tracked_job(
                                TrackedJob(
                                    kind=tracked.kind,
                                    job_id=tracked.job_id,
                                    label=tracked.label,
                                    state=tracked.state,
                                    started_at=tracked.started_at,
                                    log_path=mon.stdout_path,
                                )
                            )

            if watchers:
                alert_reason, alert_payload = _check_log_watchers(watchers, cwd=ctx.cwd)
                if alert_reason is not None:
                    wake_reason = alert_reason
                    log_alert = alert_payload
                    break

            if failed_slurm:
                wake_reason = "slurm_failed"
                break
            if any(res["state"] == "FAILED" for res in pid_results.values()):
                wake_reason = "pid_failed"
                break
            if slurm_issues:
                wake_reason = f"slurm_{slurm_issues[0][0]}"
                break
            if pid_issues:
                non_exit = [(kind, p) for kind, p in pid_issues if kind != "dead"]
                if non_exit:
                    wake_reason = f"pid_{non_exit[0][0]}"
                    break

            # Ended, but neither a verified success nor a verified failure.
            unverified = bool(left_queue_slurm) or any(
                res["state"] != "COMPLETED" for res in pid_results.values()
            )
            if not alive_pids and not pending_slurm:
                wake_reason = (
                    "all_finished_unverified" if unverified else "all_completed"
                )
                break
            if wake_on == "any" and (pid_results or slurm_results):
                wake_reason = (
                    "any_finished_unverified" if unverified else "any_completed"
                )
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
                        f"{jid}({(slurm_monitors[jid].last_state if jid in slurm_monitors else '') or '...'})"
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
                (
                    alive_pids,
                    pid_monitors,
                    new_pid_issues,
                    reaped_exit_codes,
                ) = _refresh_pid_monitors(
                    alive_pids,
                    pid_monitors,
                    now_monotonic=now2,
                    stall_seconds=stall_sec,
                )
                for status, pid_val in new_pid_issues:
                    if status == "dead":
                        pid_results[pid_val] = await _resolve_pid_outcome(
                            pid_val,
                            exit_files.get(pid_val),
                            reaped_exit_codes.get(pid_val),
                            seen_running=True,
                            stale_signature=stale_exit_files.get(pid_val),
                        )
                        set_ledger_state(
                            "pid", str(pid_val), pid_results[pid_val]["state"]
                        )
                    else:
                        pid_issues.append((status, pid_val))
                        set_ledger_state("pid", str(pid_val), status.upper())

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

        # One entry per watched job: its state and a plain-language message.
        jobs: list[dict[str, Any]] = []
        pid_issue_status = {p: st for st, p in pid_issues if st != "dead"}
        for pid in dict.fromkeys(pids):
            if pid in pid_results:
                jobs.append(pid_results[pid])
                continue
            state, message = {
                "stalled": (
                    "STALLED",
                    f"PID {pid} is still running but its process tree made no CPU "
                    f"progress for {stall_sec:g}s.",
                ),
                "reused": (
                    "REUSED",
                    f"PID {pid} now belongs to a different process; the watched "
                    "process has exited with unknown exit status.",
                ),
            }.get(
                pid_issue_status.get(pid, ""),
                ("RUNNING", f"PID {pid} is still running."),
            )
            jobs.append({"kind": "pid", "pid": pid, "state": state, "message": message})
        for jid in dict.fromkeys(slurm_jobs):
            if jid in slurm_results:
                jobs.append(slurm_results[jid])
                continue
            mon = slurm_monitors.get(jid)
            state = (mon.last_state if mon is not None else "") or "UNKNOWN"
            jobs.append(
                {
                    "kind": "slurm",
                    "job_id": jid,
                    "state": state,
                    "message": f"SLURM job {jid} has not finished (last state {state}).",
                }
            )

        def pids_in(*states: str) -> list[int]:
            return [p for p, res in pid_results.items() if res["state"] in states]

        report: dict[str, Any] = {
            "wake_reason": wake_reason,
            "summary": WAKE_REASON_SUMMARIES.get(wake_reason, wake_reason),
            "elapsed_sec": total_elapsed,
            "poll_interval_sec": poll_interval,
            "alive_pids": alive_pids,
            # Verified successes only (exit status 0 known).
            "completed_pids": pids_in("COMPLETED"),
            "failed_pids": [
                {"pid": p, "exit_code": pid_results[p]["exit_code"]}
                for p in pids_in("FAILED")
            ],
            "unverified_pids": [
                {"pid": p, "state": pid_results[p]["state"]}
                for p in pids_in("EXITED", "NOT_FOUND")
            ],
            "pid_issues": [
                {"status": st, "pid": p} for st, p in pid_issues if st != "dead"
            ],
            "pending_slurm_jobs": pending_slurm,
            "completed_slurm_jobs": completed_slurm,
            "failed_slurm_jobs": [
                {"job_id": jid, "state": st} for jid, st in failed_slurm
            ],
            "unverified_slurm_jobs": [
                {"job_id": jid, "state": "LEFT_QUEUE"} for jid in left_queue_slurm
            ],
            "slurm_issues": [{"status": st, "job_id": jid} for st, jid in slurm_issues],
            "jobs": jobs,
        }
        if notes:
            report["notes"] = notes
        if log_alert is not None:
            report["log_alert"] = log_alert
        if log_tails:
            report["log_tails"] = log_tails

        # A verified failure is an error whichever condition ended the wait.
        is_err = (
            wake_reason
            in {
                "slurm_failed",
                "slurm_unqueryable",
                "slurm_not_found",
                "pid_failed",
                "pid_stalled",
                "pid_reused",
                "log_error_detected",
            }
            or bool(failed_slurm)
            or bool(pids_in("FAILED"))
        )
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
        "--exit-file",
        type=str,
        action="append",
        default=[],
        help=(
            "Exit-status file for the --pid at the same position (repeatable); "
            f"written by: {EXIT_FILE_LAUNCH_RECIPE.replace('%', '%%')}"
        ),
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
                "exit_files": args.exit_file,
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
