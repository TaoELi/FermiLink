"""Minimal scientific system prompt, active package grounding, and lazy `<available_skills>` builder."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import yaml

from fermilink.config import resolve_fermilink_home, resolve_scipkg_root
from fermilink.harness.packages_catalog import (
    ScientificPackageEntry,
    build_active_packages_prompt_section,
    load_unified_package_catalog,
    normalize_pkg_slug,
)
from fermilink.harness.types import ModelSpec
from fermilink.packages import PACKAGE_DEPENDENCY_IDS_KEY
from fermilink.packages.package_registry import load_registry

MAX_AGENTS_MD_CHARS = 4_000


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


def resolve_active_hpc_profile(
    *,
    cwd: Path,
    configured_path: str | None = None,
) -> tuple[Path | None, dict[str, Any] | None]:
    """Locate and parse active SLURM `HPC_PROFILE.json` if present."""
    candidates: list[Path] = []
    if configured_path and configured_path.strip().lower() != "off":
        p = Path(configured_path).expanduser()
        candidates.append(p if p.is_absolute() else (cwd / p).resolve())
    elif configured_path and configured_path.strip().lower() == "off":
        return None, None

    env_path = os.getenv("FERMILINK_DEFAULT_HPC_PROFILE", "").strip()
    if env_path:
        p = Path(env_path).expanduser()
        candidates.append(p if p.is_absolute() else (cwd / p).resolve())

    home = resolve_fermilink_home()
    candidates.extend(
        [
            (cwd / "HPC_PROFILE.json").resolve(),
            (home / "HPC_PROFILE.json").resolve(),
            (cwd / "hpc_profile.json").resolve(),
            (home / "hpc_profile.json").resolve(),
        ]
    )

    seen: set[Path] = set()
    for cand in candidates:
        if cand in seen or not cand.is_file():
            continue
        seen.add(cand)
        try:
            parsed = json.loads(cand.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(parsed, dict) and parsed.get("slurm_default_partition"):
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
        sections.append(
            f'<hpc_profile path="{xml_escape(str(hpc_path))}">\n'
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
    memory_md = cwd / "projects" / "memory.md"
    if memory_md.is_file():
        context_parts.append(
            f"Persistent research memory exists at `{memory_md}`; `read` and update it for multi-step campaigns."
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
