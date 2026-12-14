"""Minimal scientific system prompt, active package grounding, and lazy `<available_skills>` builder."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import tomllib
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import yaml

from fermilink.config import resolve_fermilink_home, resolve_scipkg_root
from fermilink.harness.config import load_saved_hpc_profiles, resolve_hpc_profiles_path
from fermilink.harness.packages_catalog import (
    ScientificPackageEntry,
    build_active_packages_prompt_section,
    load_unified_package_catalog,
    normalize_pkg_slug,
)
from fermilink.harness.session import resolve_harness_memory_path
from fermilink.harness.types import ModelSpec
from fermilink.packages import PACKAGE_DEPENDENCY_IDS_KEY
from fermilink.packages.package_registry import load_registry

MAX_AGENTS_MD_CHARS = 4_000

_EXPERIMENT_ENV_EXACT_KEYS: tuple[str, ...] = (
    "PB_INSTRUMENT_URL",
    "FERMILINK_INSTRUMENT_URL",
    "INSTRUMENT_SERVER_URL",
    "LAB_INSTRUMENT_URL",
)
_EXPERIMENT_WORKSPACE_MARKERS: tuple[str, ...] = (
    "INSTRUMENT.md",
    "LAB_PROTOCOL.md",
    "sample_budget.json",
    "shot_budget.json",
    "virtual_instrument.py",
    "instrument_client.py",
    "counterfactual_queries.json",
    "instrument_log.jsonl",
)


def detect_stateful_experiment_signals(cwd: Path) -> list[str]:
    """Detect stateful instrument / limited-shot laboratory markers in env or `cwd`."""
    signals: list[str] = []
    seen: set[str] = set()
    for k, val in os.environ.items():
        if not val or not val.strip():
            continue
        ku = k.upper()
        if ku in _EXPERIMENT_ENV_EXACT_KEYS or ku.endswith(("_INSTRUMENT_URL", "_LAB_URL")):
            tag = f"env:{k}"
            if tag not in seen:
                seen.add(tag)
                signals.append(tag)

    try:
        root = cwd.resolve()
    except OSError:
        return signals
    if not root.is_dir():
        return signals

    for marker in _EXPERIMENT_WORKSPACE_MARKERS:
        cand = root / marker
        try:
            if cand.is_file():
                if marker not in seen:
                    seen.add(marker)
                    signals.append(marker)
        except OSError:
            continue
    return signals


@dataclass(frozen=True)
class SkillEntry:
    """Metadata for one lazy-loadable scientific `SKILL.md`."""

    name: str
    description: str
    location: Path
    package_id: str | None = None


def _parse_skill_file(
    skill_md: Path, *, package_id: str | None = None
) -> SkillEntry | None:
    try:
        raw = skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    name = skill_md.parent.name
    description = ""

    if raw.startswith("---"):
        parts = raw.split("---", 2)
        if len(parts) >= 3:
            try:
                fm = yaml.safe_load(parts[1])
            except yaml.YAMLError:
                fm = None
            if isinstance(fm, dict):
                if fm.get("disable-model-invocation") is True:
                    return None
                raw_name = fm.get("name")
                if isinstance(raw_name, str) and raw_name.strip():
                    name = raw_name.strip()
                raw_desc = fm.get("description")
                if isinstance(raw_desc, str) and raw_desc.strip():
                    description = " ".join(raw_desc.split())
            body = parts[2]
        else:
            body = raw
    else:
        body = raw

    if not description:
        for line in body.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            description = stripped[:240]
            break

    if not description:
        description = f"Scientific workflow skill ({name})."

    return SkillEntry(
        name=name[:64],
        description=description[:512],
        location=skill_md.resolve(),
        package_id=package_id,
    )


def _scan_skills_in_dir(
    root: Path,
    *,
    package_id: str | None = None,
) -> list[SkillEntry]:
    if not root.is_dir():
        return []
    found: list[SkillEntry] = []
    direct = root / "SKILL.md"
    if direct.is_file():
        parsed = _parse_skill_file(direct, package_id=package_id)
        if parsed is not None:
            return [parsed]

    for child in sorted(root.rglob("SKILL.md")):
        if any(part.startswith(".") for part in child.relative_to(root).parts):
            continue
        parsed = _parse_skill_file(child, package_id=package_id)
        if parsed is not None:
            found.append(parsed)
    return found


def discover_scientific_skills(
    *,
    cwd: Path,
    pinned_packages: list[str] | None = None,
    scipkg_root: Path | None = None,
    custom_packages_path: Path | None = None,
) -> tuple[list[SkillEntry], list[str], list[str]]:
    """Load scientific package skills ONLY when explicitly selected via `/pkg`.

    When `pinned_packages` is empty (`pkg: off`), returns `([], [], [])` so zero
    `<active_packages>` or `<skills>` XML is injected into the system prompt.
    """
    del cwd
    pinned = [
        normalize_pkg_slug(p) for p in (pinned_packages or []) if normalize_pkg_slug(p)
    ]
    if not pinned:
        return [], [], []

    skills: list[SkillEntry] = []
    seen_paths: set[Path] = set()

    def _extend(entries: list[SkillEntry]) -> None:
        for item in entries:
            if item.location not in seen_paths:
                seen_paths.add(item.location)
                skills.append(item)

    pkg_root = scipkg_root or resolve_scipkg_root()
    registry = load_registry(pkg_root)
    packages_map = (
        registry.get("packages") if isinstance(registry.get("packages"), dict) else {}
    )
    catalog = load_unified_package_catalog(
        scipkg_root=pkg_root, custom_path=custom_packages_path
    )

    queue = [pid for pid in pinned if pid in catalog or pid in packages_map]
    selected_ids: list[str] = []
    visited_pkgs: set[str] = set()
    idx = 0
    while idx < len(queue):
        pid = queue[idx]
        idx += 1
        if pid in visited_pkgs:
            continue
        visited_pkgs.add(pid)
        selected_ids.append(pid)

        meta = packages_map.get(pid)
        if not isinstance(meta, dict):
            continue
        deps = meta.get(PACKAGE_DEPENDENCY_IDS_KEY)
        if isinstance(deps, list):
            for dep in deps:
                if (
                    isinstance(dep, str)
                    and dep in packages_map
                    and dep not in visited_pkgs
                ):
                    queue.append(dep)

        raw_path = meta.get("installed_path")
        if isinstance(raw_path, str) and raw_path.strip():
            pkg_dir = Path(raw_path).expanduser()
            if pkg_dir.is_dir():
                _extend(_scan_skills_in_dir(pkg_dir / "skills", package_id=pid))

    return skills, selected_ids, []


@dataclass(frozen=True)
class SlurmPartitionInfo:
    """Live SLURM partition summary probed via `sinfo`."""

    name: str
    is_default: bool = False
    avail: str = "up"
    timelimit: str = ""
    nodes: str = ""
    gres: str = ""
    cpus: str = ""
    mem_mb: str = ""

    @property
    def summary_detail(self) -> str:
        parts = [self.avail or "up"]
        if self.timelimit:
            parts.append(f"limit {self.timelimit}")
        if self.nodes:
            parts.append(f"{self.nodes} node(s)")
        if self.gres and self.gres != "(null)":
            parts.append(f"gres={self.gres}")
        elif self.cpus:
            parts.append(f"{self.cpus} CPUs")
        return " · ".join(parts)


def probe_slurm_partitions(*, timeout_sec: float = 2.0) -> list[SlurmPartitionInfo]:
    """Probe local SLURM partitions via `sinfo` for zero-JSON `/hpc` setup."""
    sinfo_bin = shutil.which("sinfo")
    if not sinfo_bin:
        return []
    for fmt in ("%P|%a|%l|%D|%G|%c|%m", "%P|%a|%l|%D"):
        try:
            res = subprocess.run(
                [sinfo_bin, "-h", "-o", fmt],
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        if res.returncode != 0 or not res.stdout.strip():
            continue
        by_name: dict[str, SlurmPartitionInfo] = {}
        for line in res.stdout.splitlines():
            cols = [c.strip() for c in line.strip().split("|")]
            if len(cols) < 4 or not cols[0]:
                continue
            raw_p = cols[0]
            is_def = raw_p.endswith("*")
            pname = raw_p.rstrip("*").strip()
            if not pname or pname in by_name:
                continue
            by_name[pname] = SlurmPartitionInfo(
                name=pname,
                is_default=is_def,
                avail=cols[1],
                timelimit=cols[2],
                nodes=cols[3],
                gres=cols[4] if len(cols) > 4 else "",
                cpus=cols[5] if len(cols) > 5 else "",
                mem_mb=cols[6] if len(cols) > 6 else "",
            )
        if by_name:
            return sorted(
                by_name.values(),
                key=lambda item: (
                    0 if item.is_default else 1,
                    0 if item.avail.lower() == "up" else 1,
                    item.name,
                ),
            )
    return []


def normalize_hpc_profile_dict(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize friendly TOML/YAML/JSON/inline HPC keys into canonical SLURM profile fields."""
    if not isinstance(raw, dict):
        return None
    src = dict(raw.get("slurm")) if isinstance(raw.get("slurm"), dict) else {}
    merged = {**src, **raw}

    part = str(
        merged.get("slurm_default_partition")
        or merged.get("partition")
        or merged.get("default_partition")
        or merged.get("queue")
        or ""
    ).strip()
    if not part:
        return None

    defaults_parts: list[str] = []
    base_defaults = str(
        merged.get("slurm_defaults")
        or merged.get("sbatch_defaults")
        or merged.get("defaults")
        or merged.get("sbatch")
        or merged.get("flags")
        or ""
    ).strip()
    if base_defaults:
        defaults_parts.append(base_defaults)

    structured_flags = (
        ("account", "--account"),
        ("qos", "--qos"),
        ("nodes", "--nodes"),
        ("ntasks", "--ntasks"),
        ("cpus", "--cpus-per-task"),
        ("cpus_per_task", "--cpus-per-task"),
        ("mem", "--mem"),
        ("time", "--time"),
    )
    existing_blob = " ".join(defaults_parts)
    for key, sbatch_flag in structured_flags:
        val = merged.get(key)
        if val is not None and str(val).strip() and sbatch_flag not in existing_blob:
            defaults_parts.append(f"{sbatch_flag}={str(val).strip()}")

    gpus_val = merged.get("gpus") or merged.get("gres")
    if gpus_val is not None and str(gpus_val).strip():
        g_str = str(gpus_val).strip()
        if "--gpus" not in existing_blob and "--gres" not in existing_blob:
            if g_str.startswith("gpu:"):
                defaults_parts.append(f"--gres={g_str}")
            elif g_str.isdigit():
                defaults_parts.append(f"--gres=gpu:{g_str}")
            else:
                defaults_parts.append(f"--gres={g_str}")

    if merged.get("exclusive") is True and "--exclusive" not in existing_blob:
        defaults_parts.append("--exclusive")

    policy = str(
        merged.get("slurm_resource_policy")
        or merged.get("resource_policy")
        or merged.get("policy")
        or merged.get("notes")
        or ""
    ).strip()

    out: dict[str, Any] = {
        "slurm_default_partition": part,
        "slurm_defaults": " ".join(defaults_parts).strip(),
        "slurm_resource_policy": policy,
    }
    pname = str(merged.get("profile_name") or merged.get("name") or "").strip()
    if pname:
        out["profile_name"] = pname
    cluster = str(merged.get("cluster") or merged.get("host") or "").strip()
    if cluster:
        out["cluster"] = cluster
    return out


def parse_hpc_profile_file(path: Path) -> dict[str, Any] | None:
    """Parse an HPC profile from `.toml`, `.yaml`/`.yml`, `KEY=VALUE` `.conf`, or `.json`."""
    if not path.is_file():
        return None
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    suffix = path.suffix.lower()
    parsed: Any = None
    if suffix == ".toml":
        try:
            parsed = tomllib.loads(raw_text)
        except tomllib.TOMLDecodeError:
            parsed = None
    elif suffix in {".yaml", ".yml"}:
        try:
            parsed = yaml.safe_load(raw_text)
        except yaml.YAMLError:
            parsed = None
    elif suffix == ".json":
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            parsed = None
    else:
        for loader in (
            json.loads,
            tomllib.loads,
            yaml.safe_load,
        ):
            try:
                cand = loader(raw_text)
                if isinstance(cand, dict):
                    parsed = cand
                    break
            except Exception:
                continue
        if not isinstance(parsed, dict):
            kv: dict[str, Any] = {}
            for ln in raw_text.splitlines():
                s = ln.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, _, v = s.partition("=")
                kv[k.strip().lower()] = v.strip().strip("\"'")
            parsed = kv if kv else None

    if isinstance(parsed, dict):
        return normalize_hpc_profile_dict(parsed)
    return None


def parse_inline_hpc_spec(spec_str: str) -> dict[str, Any] | None:
    """Build an HPC profile directly from `auto [flags...]` or `<partition> [sbatch_flags...]`."""
    cleaned = spec_str.strip()
    if not cleaned or cleaned.lower() in {"off", "none", "clear", "disable"}:
        return None
    try:
        tokens = shlex.split(cleaned)
    except ValueError:
        tokens = cleaned.split()
    if not tokens:
        return None

    if tokens[0].lower() == "set" and len(tokens) >= 2:
        tokens = tokens[1:]

    kv_dict: dict[str, Any] = {}
    sbatch_tokens: list[str] = []
    positional: list[str] = []
    policy_override = ""
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--policy" and idx + 1 < len(tokens):
            policy_override = tokens[idx + 1].strip()
            idx += 2
            continue
        if tok.startswith("--policy="):
            policy_override = tok.split("=", 1)[1].strip()
            idx += 1
            continue
        if not tok.startswith("-") and "=" in tok:
            k, _, v = tok.partition("=")
            kv_dict[k.strip().lower()] = v.strip()
            idx += 1
            continue
        if tok.startswith("-"):
            # Pair standalone short/long sbatch flag value when next token isn't a flag
            if (
                "=" not in tok
                and tok not in {"--exclusive", "--overcommit", "--contiguous"}
                and idx + 1 < len(tokens)
                and not tokens[idx + 1].startswith("-")
            ):
                sbatch_tokens.append(f"{tok}={tokens[idx + 1]}")
                idx += 2
                continue
            sbatch_tokens.append(tok)
            idx += 1
            continue
        positional.append(tok)
        idx += 1

    first = (
        str(kv_dict.get("partition") or "")
        or (positional[0] if positional else "")
    ).strip()
    host = socket.gethostname().split(".")[0] or "local-cluster"

    if first.lower() == "auto":
        partitions = probe_slurm_partitions()
        if not partitions:
            return None
        chosen = partitions[0]
        auto_policy = (
            policy_override
            or f"Auto-detected on `{host}` ({chosen.summary_detail}); submit batch runs via `sbatch` and monitor with `job_wait`."
        )
        raw_dict: dict[str, Any] = {
            **kv_dict,
            "partition": chosen.name,
            "defaults": " ".join(sbatch_tokens).strip(),
            "policy": auto_policy,
            "cluster": host,
            "profile_name": f"{host}-{chosen.name}",
        }
        return normalize_hpc_profile_dict(raw_dict)

    if not first:
        return None
    raw_dict = {
        **kv_dict,
        "partition": first,
        "defaults": " ".join(
            [str(kv_dict.get("defaults") or "").strip(), *sbatch_tokens]
        ).strip(),
        "policy": policy_override or str(kv_dict.get("policy") or "").strip(),
        "cluster": str(kv_dict.get("cluster") or host),
    }
    return normalize_hpc_profile_dict(raw_dict)


def resolve_active_hpc_profile(
    *,
    cwd: Path,
    configured_path: str | None = None,
    configured_profile: dict[str, Any] | None = None,
    profiles_path: Path | None = None,
) -> tuple[Path | None, dict[str, Any] | None]:
    """Locate and parse active SLURM profile from inline config, named store, or file."""
    raw_cfg = (configured_path or "").strip()
    if raw_cfg.lower() in {"off", "none", "disabled"}:
        return None, None

    store_file = profiles_path or resolve_hpc_profiles_path()

    # 1. Explicit inline profile dictionary stored in HarnessConfig
    if isinstance(configured_profile, dict):
        norm = normalize_hpc_profile_dict(configured_profile)
        if norm is not None:
            ref_path = (
                Path(raw_cfg).expanduser()
                if raw_cfg and Path(raw_cfg).expanduser().is_file()
                else store_file
            )
            return ref_path, norm

    # 2. Named profile saved in `~/.fermilink/hpc_profiles.json` or inline spec string
    if raw_cfg:
        saved_map = load_saved_hpc_profiles(profiles_path=store_file)
        if raw_cfg in saved_map:
            norm = normalize_hpc_profile_dict(saved_map[raw_cfg])
            if norm is not None:
                return store_file, norm

        p = Path(raw_cfg).expanduser()
        cand_file = p if p.is_absolute() else (cwd / p).resolve()
        if cand_file.is_file():
            parsed = parse_hpc_profile_file(cand_file)
            if parsed is not None:
                return cand_file.resolve(), parsed

        inline = parse_inline_hpc_spec(raw_cfg)
        if inline is not None:
            return store_file, inline

    # 3. Environment variable or workspace/home profile files (TOML, YAML, JSON)
    candidates: list[Path] = []
    env_path = os.getenv("FERMILINK_DEFAULT_HPC_PROFILE", "").strip()
    if env_path:
        if env_path.lower() in {"off", "none"}:
            return None, None
        ep = Path(env_path).expanduser()
        ecand = ep if ep.is_absolute() else (cwd / ep).resolve()
        if ecand.is_file():
            candidates.append(ecand)
        else:
            inline_env = parse_inline_hpc_spec(env_path)
            if inline_env is not None:
                return store_file, inline_env

    home = resolve_fermilink_home()
    for base_dir in (cwd, home):
        for fname in (
            "hpc_profile.toml",
            "HPC_PROFILE.toml",
            "hpc_profile.yaml",
            "HPC_PROFILE.yaml",
            "HPC_PROFILE.json",
            "hpc_profile.json",
        ):
            candidates.append((base_dir / fname).resolve())

    seen: set[Path] = set()
    for cand in candidates:
        if cand in seen or not cand.is_file():
            continue
        seen.add(cand)
        parsed = parse_hpc_profile_file(cand)
        if parsed is not None:
            return cand, parsed
    return None, None


def format_skills_xml(skills: list[SkillEntry], extra_packages: list[str]) -> str:
    if not skills and not extra_packages:
        return ""
    lines: list[str] = []
    if skills:
        lines.append(
            "Load a skill's SKILL.md via `read` ONLY when the task matches its domain."
        )
        lines.append("<available_skills>")
        for s in skills:
            pkg_attr = f' pkg="{xml_escape(s.package_id)}"' if s.package_id else ""
            lines.append(f"  <skill{pkg_attr}>")
            lines.append(f"    <name>{xml_escape(s.name)}</name>")
            lines.append(f"    <description>{xml_escape(s.description)}</description>")
            lines.append(f"    <location>{xml_escape(str(s.location))}</location>")
            lines.append("  </skill>")
        lines.append("</available_skills>")
    if extra_packages:
        lines.append(
            "Other locally installed skill packages (activate with `/pkg`): "
            + ", ".join(extra_packages[:30])
        )
    return "\n".join(lines)


def build_minimal_system_prompt(
    *,
    cwd: Path,
    tool_summaries: list[tuple[str, str]],
    skills: list[SkillEntry],
    active_package_ids: list[str] | None = None,
    package_catalog: dict[str, ScientificPackageEntry] | None = None,
    extra_packages: list[str] | None = None,
    hpc_profile: tuple[Path | None, dict[str, Any] | None] = (None, None),
    peers: list[ModelSpec] | None = None,
    collab_mode: str = "off",
    is_cli_harness: bool = False,
    memory_path: Path | None = None,
    memory_disabled: bool = False,
) -> str:
    """Build FermiLink's minimal (~350-500 token), cache-stable scientific system prompt."""
    sections: list[str] = [
        (
            "You are FermiLink, a minimal agent harness for scientific computing, "
            "numerical simulations, analytical derivations, and experiments."
        )
    ]

    active_peers = [p for p in (peers or [])]

    if is_cli_harness:
        cli_helpers = [
            "- `fermilink-job-wait --pid <PID> [--slurm <JOBID>] [--interval 60] [--log run.log]`: zero-token Python PID/SLURM waiter (syncs `/jobs`).",
            "- `fermilink-peer [--mode coexplore|consult|audit|delegate] [--file <path>] \"<question>\"`: concurrent peer consultation.",
        ]
        sections.append(
            "<fermilink_cli_helpers>\n"
            + "\n".join(cli_helpers)
            + "\n</fermilink_cli_helpers>"
        )
        rules = [
            "Wait on long detached PIDs or SLURM jobs with `fermilink-job-wait` (never `sleep`-poll); state units and verify conservation/convergence.",
        ]
        if active_peers and collab_mode != "off":
            default_flag = (
                collab_mode
                if collab_mode in {"coexplore", "consult", "audit"}
                else "coexplore"
            )
            rules.append(
                f"For subtle derivations, solver divergences, or pre-run audits, use `fermilink-peer --mode {default_flag} \"...\"`."
            )
    else:
        if tool_summaries:
            tools_text = "\n".join(f"- {name}: {desc}" for name, desc in tool_summaries)
            sections.append(f"<tools>\n{tools_text}\n</tools>")

        rules = [
            "Use `read`/`edit`/`write` for files and `bash` for shell commands (`ls`, `rg`, compilation, job launch, post-processing).",
            "Launch long local jobs (>30s) detached (`nohup`/`setsid` with stdout/stderr redirected to log files and echo `$!`) or submit SLURM jobs via `sbatch`.",
            "NEVER busy-poll running jobs with `sleep` in `bash`; call `job_wait` so Python monitors PIDs/SLURM jobs and log errors at zero token cost.",
            "Inspect generated plots/figures (`.png`/`.jpg`) with `read` to verify physical trends, units, and absence of numerical artifacts.",
            "Keep scientific scripts clear, linear, and reproducible; state physical units, parameter provenance, and convergence checks explicitly.",
            "Be concise and show clear file paths.",
        ]
        if active_peers and collab_mode != "off":
            default_mode = (
                collab_mode
                if collab_mode in {"coexplore", "consult", "audit"}
                else "coexplore"
            )
            rules.append(
                f"When facing non-trivial scientific hypotheses, subtle derivations, solver divergences, "
                f"or pre-flight verification before expensive runs, call `peer_agents` (e.g. `mode='{default_mode}'`) "
                "to collaborate across independent model providers; evaluate peer insights by physical conservation laws "
                "and falsifiability, never simple majority vote."
            )

    sections.append("<rules>\n" + "\n".join(f"- {r}" for r in rules) + "\n</rules>")

    exp_signals = detect_stateful_experiment_signals(cwd)
    if exp_signals:
        triggers_attr = xml_escape(", ".join(exp_signals[:6]))
        sections.append(
            f'<experimental_protocol triggers="{triggers_attr}">\n'
            "- Stateful/budgeted instrument workspace detected: inspect protocol docs, reference/calibration files, and exact shot & sample-integrity budgets BEFORE firing any live shot.\n"
            "- Allocate your full safe shot budget deliberately across all required calibration, spectroscopic/anharmonicity, and phase-transition regimes (never waste shots on uncalibrated guesses) while keeping live sample/cell integrity strictly undamaged (`integrity = 1.0`).\n"
            "- NEVER fire live shots into solvent-boiling, bleaching, or thermal-damage regimes; evaluate OOD/boiling/saturation counterfactual queries analytically from your safe sub-damage physical model fits.\n"
            "</experimental_protocol>"
        )

    # Active `/pkg` reasoning block (official GitHub/GitLab repo, official docs, local runtime & skills)
    if active_package_ids and package_catalog:
        skills_by_pkg: dict[str, list[Path]] = {}
        for s in skills:
            if s.package_id:
                skills_by_pkg.setdefault(normalize_pkg_slug(s.package_id), []).append(
                    s.location
                )
        pkgs_section = build_active_packages_prompt_section(
            active_package_ids,
            catalog=package_catalog,
            skills_by_pkg=skills_by_pkg,
        )
        if pkgs_section:
            sections.append(pkgs_section)

    hpc_path, hpc_data = hpc_profile
    if hpc_path is not None and isinstance(hpc_data, dict):
        part = hpc_data.get("slurm_default_partition", "")
        defaults = hpc_data.get("slurm_defaults", "")
        policy = hpc_data.get("slurm_resource_policy", "")
        prof_name = str(hpc_data.get("profile_name") or "").strip()
        name_attr = f' name="{xml_escape(prof_name)}"' if prof_name else ""
        sections.append(
            f'<hpc_profile path="{xml_escape(str(hpc_path))}"{name_attr}>\n'
            f"partition: {part}\n"
            f"defaults: {defaults}\n"
            f"policy: {policy}\n"
            "</hpc_profile>"
        )

    if active_peers and collab_mode != "off":
        peer_lines = [
            f"- {p.display_label} (role: {p.role_hint})" for p in active_peers
        ]
        sections.append(
            f'<peers collab_mode="{xml_escape(collab_mode)}">\n'
            + "\n".join(peer_lines)
            + "\n</peers>"
        )

    context_parts: list[str] = []
    agents_md = cwd / "AGENTS.md"
    if not is_cli_harness and agents_md.is_file():
        try:
            raw_agents = agents_md.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            raw_agents = ""
        if raw_agents:
            if len(raw_agents) > MAX_AGENTS_MD_CHARS:
                raw_agents = (
                    raw_agents[:MAX_AGENTS_MD_CHARS]
                    + f"\n... [truncated; use `read` on {agents_md} for full file]"
                )
            context_parts.append(
                f'<project_instructions path="{xml_escape(str(agents_md))}">\n'
                f"{raw_agents}\n</project_instructions>"
            )
    memory_md = (
        None
        if memory_disabled
        else (
            memory_path
            if memory_path is not None
            else resolve_harness_memory_path(cwd)
        )
    )
    if memory_md is not None and memory_md.is_file():
        context_parts.append(
            f"Persistent job research memory exists at `{memory_md}` (hosted in `~/.fermilink` disk map so `{cwd}` stays clean); "
            "`read` and update it for multi-step derivations and simulations."
        )
    if context_parts:
        sections.append(
            "<project_context>\n" + "\n\n".join(context_parts) + "\n</project_context>"
        )

    skills_xml = format_skills_xml(skills, extra_packages or [])
    if skills_xml:
        sections.append(f"<skills>\n{skills_xml}\n</skills>")

    sections.append(f"<cwd>\n{cwd.resolve()}\n</cwd>")
    return "\n\n".join(sections)
