"""Automatic hardware probing, agent-assisted model selection, and managed local LLM setup."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
import glob
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import time
from typing import Any, Callable

import httpx

from fermilink.config import resolve_fermilink_home
from fermilink.harness.backends import create_backend
from fermilink.harness.config import (
    discover_available_models,
    is_cli_harness_authenticated,
    is_cli_harness_installed,
    parse_model_spec,
    save_stored_auth,
)
from fermilink.harness.types import ChatMessage, ModelSpec


@dataclass
class GpuDeviceInfo:
    index: int
    name: str
    total_vram_gb: float
    free_vram_gb: float
    vendor: str = "nvidia"


@dataclass
class LocalCheckpointInfo:
    name: str
    path_or_tag: str
    source: str  # "disk" | "hf_cache" | "ollama"
    size_gb: float = 0.0
    architecture: str = ""


@dataclass
class RunningLocalServer:
    base_url: str
    port: int
    models: list[str] = field(default_factory=list)


@dataclass
class LocalLlmEnvironment:
    os_name: str
    arch: str
    cpu_cores: int
    total_ram_gb: float
    available_ram_gb: float
    free_disk_gb: float
    apple_unified_memory: bool
    slurm_available: bool
    inside_slurm_job: bool
    gpus: list[GpuDeviceInfo] = field(default_factory=list)
    engines: dict[str, str] = field(default_factory=dict)
    running_servers: list[RunningLocalServer] = field(default_factory=list)
    local_checkpoints: list[LocalCheckpointInfo] = field(default_factory=list)

    @property
    def max_total_vram_gb(self) -> float:
        if self.gpus:
            return round(sum(g.total_vram_gb for g in self.gpus), 2)
        if self.apple_unified_memory:
            return round(self.total_ram_gb * 0.72, 2)
        return 0.0

    @property
    def max_free_vram_gb(self) -> float:
        if self.gpus:
            return round(sum(g.free_vram_gb for g in self.gpus), 2)
        if self.apple_unified_memory:
            return round(self.available_ram_gb * 0.72, 2)
        return 0.0

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["max_total_vram_gb"] = self.max_total_vram_gb
        d["max_free_vram_gb"] = self.max_free_vram_gb
        return d


@dataclass
class LocalLlmPlan:
    can_deploy: bool
    engine: str  # "existing" | "ollama" | "vllm" | "llama_cpp" | "none"
    model_source: str
    served_model_name: str
    base_url: str
    context_window: int = 65_536
    estimated_vram_gb: float = 0.0
    extra_args: list[str] = field(default_factory=list)
    rationale: str = ""
    planner_source: str = "deterministic"
    install_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_ALLOWED_VLLM_FLAGS: set[str] = {
    "--trust-remote-code",
    "--enable-prefix-caching",
    "--enable-auto-tool-choice",
    "--disable-flashinfer-autotune",
    "--enforce-eager",
    "--max-model-len",
    "--max-num-seqs",
    "--tensor-parallel-size",
    "--gpu-memory-utilization",
    "--quantization",
    "--dtype",
    "--kv-cache-dtype",
    "--tool-call-parser",
    "--reasoning-parser",
}


def _resolve_local_llm_state_dir() -> Path:
    d = resolve_fermilink_home() / "local_llm"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _managed_server_state_path() -> Path:
    return _resolve_local_llm_state_dir() / "managed_server.json"


def _probe_system_memory_gb() -> tuple[float, float]:
    if Path("/proc/meminfo").is_file():
        total_kb = 0
        avail_kb = 0
        try:
            for ln in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if ln.startswith("MemTotal:"):
                    total_kb = int(ln.split()[1])
                elif ln.startswith("MemAvailable:"):
                    avail_kb = int(ln.split()[1])
            if total_kb > 0:
                tot = round(total_kb / (1024 * 1024), 2)
                av = round((avail_kb or total_kb // 2) / (1024 * 1024), 2)
                return tot, av
        except (OSError, ValueError, IndexError):
            pass
    if platform.system() == "Darwin":
        try:
            res = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                check=False,
                capture_output=True,
                text=True,
                timeout=1.5,
            )
            if res.returncode == 0 and res.stdout.strip().isdigit():
                tot = round(int(res.stdout.strip()) / (1024**3), 2)
                return tot, round(tot * 0.65, 2)
        except (OSError, subprocess.TimeoutExpired):
            pass
    return 16.0, 8.0


def _probe_gpus() -> list[GpuDeviceInfo]:
    gpus: list[GpuDeviceInfo] = []
    nvidia_smi = shutil.which("nvidia-smi")
    if nvidia_smi:
        try:
            res = subprocess.run(
                [
                    nvidia_smi,
                    "--query-gpu=index,name,memory.total,memory.free",
                    "--format=csv,noheader,nounits",
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            if res.returncode == 0:
                for ln in res.stdout.splitlines():
                    parts = [p.strip() for p in ln.split(",")]
                    if len(parts) >= 4:
                        try:
                            gpus.append(
                                GpuDeviceInfo(
                                    index=int(parts[0]),
                                    name=parts[1],
                                    total_vram_gb=round(float(parts[2]) / 1024.0, 2),
                                    free_vram_gb=round(float(parts[3]) / 1024.0, 2),
                                    vendor="nvidia",
                                )
                            )
                        except ValueError:
                            continue
        except (OSError, subprocess.TimeoutExpired):
            pass
    return gpus


def _discover_serving_engines(cwd: Path) -> dict[str, str]:
    engines: dict[str, str] = {}
    home = Path.home()
    extra_bins: list[Path] = [
        cwd / ".venv" / "bin",
        cwd / ".serve-venv" / "bin",
        home / ".local" / "bin",
    ]
    for pattern in (
        str(home / "projects" / "*" / ".serve-venv" / "bin"),
        str(home / ".conda" / "envs" / "*" / "bin"),
        "/opt/miniconda*/envs/*/bin",
    ):
        for matched in sorted(glob.glob(pattern))[:16]:
            extra_bins.append(Path(matched))

    def _find_exe(binary_name: str) -> str | None:
        direct = shutil.which(binary_name)
        if direct:
            return direct
        for bdir in extra_bins:
            cand = bdir / binary_name
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        return None

    for key, bin_name in (
        ("ollama", "ollama"),
        ("vllm", "vllm"),
        ("llama_cpp", "llama-server"),
        ("sglang", "sglang"),
    ):
        found = _find_exe(bin_name)
        if found:
            engines[key] = found
    return engines


def _dir_weight_size_gb(model_dir: Path) -> float:
    total = 0
    try:
        for entry in os.scandir(model_dir):
            if entry.is_file(follow_symlinks=True) and entry.name.endswith(
                (".safetensors", ".bin", ".gguf", ".pt")
            ):
                total += entry.stat(follow_symlinks=True).st_size
    except OSError:
        return 0.0
    return round(total / (1024**3), 2)


def _discover_local_checkpoints(
    cwd: Path, engines: dict[str, str]
) -> list[LocalCheckpointInfo]:
    found: list[LocalCheckpointInfo] = []
    seen: set[str] = set()
    home = Path.home()

    # 1. Ollama local models
    ollama_bin = engines.get("ollama")
    if ollama_bin:
        try:
            res = subprocess.run(
                [ollama_bin, "list"],
                check=False,
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            if res.returncode == 0:
                for ln in res.stdout.splitlines()[1:20]:
                    cols = ln.split()
                    if cols and cols[0].lower() != "name":
                        tag = cols[0].strip()
                        if tag not in seen:
                            seen.add(tag)
                            found.append(
                                LocalCheckpointInfo(
                                    name=tag,
                                    path_or_tag=tag,
                                    source="ollama",
                                )
                            )
        except (OSError, subprocess.TimeoutExpired):
            pass

    # 2. Local model directories (`./models`, `~/models`, `~/projects/*/models`)
    search_roots: list[Path] = [cwd / "models", home / "models"]
    for p in sorted(glob.glob(str(home / "projects" / "*" / "models")))[:12]:
        search_roots.append(Path(p))

    for root in search_roots:
        if not root.is_dir():
            continue
        try:
            subdirs = sorted(Path(e.path) for e in os.scandir(root) if e.is_dir())
        except OSError:
            continue
        for mdir in subdirs[:20]:
            cfg_file = mdir / "config.json"
            if not cfg_file.is_file():
                continue
            real_str = str(mdir.resolve())
            if real_str in seen:
                continue
            size_gb = _dir_weight_size_gb(mdir)
            if size_gb <= 0.05:
                continue
            arch = ""
            try:
                cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
                archs = cfg.get("architectures") or []
                if isinstance(archs, list) and archs:
                    arch = str(archs[0])
            except (OSError, json.JSONDecodeError):
                pass
            seen.add(real_str)
            found.append(
                LocalCheckpointInfo(
                    name=mdir.name,
                    path_or_tag=real_str,
                    source="disk",
                    size_gb=size_gb,
                    architecture=arch,
                )
            )

    # 3. HuggingFace hub cache (`~/.cache/huggingface/hub/models--*`)
    hf_hub = Path(
        os.getenv("HF_HUB_CACHE")
        or (Path(os.getenv("HF_HOME", str(home / ".cache" / "huggingface"))) / "hub")
    )
    if hf_hub.is_dir():
        try:
            entries = sorted(
                e.path
                for e in os.scandir(hf_hub)
                if e.is_dir() and e.name.startswith("models--")
            )
        except OSError:
            entries = []
        for entry_str in entries[:25]:
            ep = Path(entry_str)
            snaps = ep / "snapshots"
            if not snaps.is_dir():
                continue
            repo_id = ep.name.removeprefix("models--").replace("--", "/", 1)
            if any(
                skip in repo_id.lower()
                for skip in ("embed", "whisper", "clip", "rerank", "bge-")
            ):
                continue
            try:
                snap_dirs = sorted(
                    Path(s.path) for s in os.scandir(snaps) if s.is_dir()
                )
            except OSError:
                continue
            if not snap_dirs:
                continue
            latest = snap_dirs[-1]
            if not (latest / "config.json").is_file():
                continue
            size_gb = _dir_weight_size_gb(latest)
            if size_gb <= 0.1 or repo_id in seen:
                continue
            seen.add(repo_id)
            found.append(
                LocalCheckpointInfo(
                    name=repo_id,
                    path_or_tag=str(latest),
                    source="hf_cache",
                    size_gb=size_gb,
                )
            )

    return found


def _probe_running_local_servers() -> list[RunningLocalServer]:
    live: list[RunningLocalServer] = []
    for port in (8000, 11434, 30000, 1234, 8080):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.08):
                pass
        except OSError:
            continue
        base = f"http://127.0.0.1:{port}/v1"
        models: list[str] = []
        try:
            resp = httpx.get(f"{base}/models", timeout=0.8)
            if resp.status_code == 200:
                for item in resp.json().get("data") or []:
                    if isinstance(item, dict) and isinstance(item.get("id"), str):
                        models.append(item["id"])
        except Exception:
            pass
        if models or port == 11434:
            live.append(RunningLocalServer(base_url=base, port=port, models=models))
    return live


def probe_local_llm_environment(cwd: Path | None = None) -> LocalLlmEnvironment:
    """Inspect local GPUs, VRAM/RAM, disk, SLURM, serving runtimes, and cached checkpoints."""
    work_cwd = (cwd or Path.cwd()).resolve()
    tot_ram, avail_ram = _probe_system_memory_gb()
    try:
        free_disk = round(shutil.disk_usage(work_cwd).free / (1024**3), 2)
    except OSError:
        free_disk = 20.0
    sys_name = platform.system()
    arch = platform.machine()
    is_apple_silicon = sys_name == "Darwin" and arch in {"arm64", "aarch64"}
    gpus = _probe_gpus()
    engines = _discover_serving_engines(work_cwd)
    running = _probe_running_local_servers()
    checkpoints = _discover_local_checkpoints(work_cwd, engines)
    return LocalLlmEnvironment(
        os_name=sys_name,
        arch=arch,
        cpu_cores=os.cpu_count() or 4,
        total_ram_gb=tot_ram,
        available_ram_gb=avail_ram,
        free_disk_gb=free_disk,
        apple_unified_memory=is_apple_silicon,
        slurm_available=(shutil.which("sbatch") is not None),
        inside_slurm_job=bool(os.getenv("SLURM_JOB_ID", "").strip()),
        gpus=gpus,
        engines=engines,
        running_servers=running,
        local_checkpoints=checkpoints,
    )


def _pick_free_local_port(preferred: int = 8000) -> int:
    for p in (preferred, 8001, 18000, 18100):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _default_vllm_extra_args(model_source: str, arch: str, total_vram_gb: float) -> list[str]:
    args = ["--trust-remote-code", "--enable-prefix-caching", "--enable-auto-tool-choice"]
    low = f"{model_source} {arch}".lower()
    if "qwen4" in low:
        args.extend(
            [
                "--tool-call-parser",
                "qwen4",
                "--reasoning-parser",
                "qwen4",
                "--max-model-len",
                "65536" if total_vram_gb >= 60 else "32768",
            ]
        )
    elif "qwen3" in low:
        args.extend(
            [
                "--tool-call-parser",
                "hermes",
                "--reasoning-parser",
                "qwen3",
                "--max-model-len",
                "32768",
            ]
        )
    else:
        args.extend(["--tool-call-parser", "hermes", "--max-model-len", "32768"])
    return args


def _slug_served_name(raw: str) -> str:
    base = Path(raw).name if "/" in raw else raw
    slug = re.sub(r"[^A-Za-z0-9._:-]+", "-", base).strip("-").lower()
    return slug or "local-llm"


def build_deterministic_local_llm_plan(
    env: LocalLlmEnvironment,
    *,
    user_model_hint: str | None = None,
) -> LocalLlmPlan:
    """Select the strongest deployable local LLM & serving engine for `env`."""
    hint = (user_model_hint or "").strip()
    total_vram = env.max_total_vram_gb
    effective_mem = total_vram if total_vram > 0 else env.available_ram_gb

    # 1. If a live local server is already serving models (and matches hint or no hint given)
    for srv in env.running_servers:
        if srv.models:
            if not hint:
                return LocalLlmPlan(
                    can_deploy=True,
                    engine="existing",
                    model_source=srv.models[0],
                    served_model_name=srv.models[0],
                    base_url=srv.base_url,
                    context_window=65_536,
                    rationale=f"Detected live local OpenAI endpoint at `{srv.base_url}` serving `{srv.models[0]}`.",
                )
            for m in srv.models:
                if hint.lower() in m.lower():
                    return LocalLlmPlan(
                        can_deploy=True,
                        engine="existing",
                        model_source=m,
                        served_model_name=m,
                        base_url=srv.base_url,
                        context_window=65_536,
                        rationale=f"Matched `{m}` on already-running local endpoint `{srv.base_url}`.",
                    )

    if effective_mem < 3.5:
        return LocalLlmPlan(
            can_deploy=False,
            engine="none",
            model_source="",
            served_model_name="",
            base_url="",
            rationale=(
                f"Insufficient memory ({effective_mem:.1f} GB available) to run a capable scientific local LLM."
            ),
        )

    # 2. Match explicit user model hint if provided
    if hint:
        hint_path = Path(hint).expanduser()
        if hint_path.is_dir() and (hint_path / "config.json").is_file():
            sz = _dir_weight_size_gb(hint_path)
            if "vllm" in env.engines and total_vram > 0:
                port = _pick_free_local_port(8000)
                sname = _slug_served_name(hint_path.name)
                return LocalLlmPlan(
                    can_deploy=True,
                    engine="vllm",
                    model_source=str(hint_path.resolve()),
                    served_model_name=sname,
                    base_url=f"http://127.0.0.1:{port}/v1",
                    estimated_vram_gb=round(sz * 1.18, 1),
                    extra_args=_default_vllm_extra_args(hint_path.name, "", total_vram),
                    rationale=f"Serving user checkpoint `{hint_path}` ({sz:.1f} GB) via local vLLM.",
                )

        for ckpt in env.local_checkpoints:
            if hint.lower() in ckpt.name.lower() or hint.lower() in ckpt.path_or_tag.lower():
                if ckpt.source == "ollama" and "ollama" in env.engines:
                    return LocalLlmPlan(
                        can_deploy=True,
                        engine="ollama",
                        model_source=ckpt.path_or_tag,
                        served_model_name=ckpt.path_or_tag,
                        base_url="http://127.0.0.1:11434/v1",
                        context_window=32_768,
                        rationale=f"Selected local Ollama checkpoint `{ckpt.path_or_tag}` matching `{hint}`.",
                    )
                if "vllm" in env.engines and total_vram >= max(6.0, ckpt.size_gb * 1.08):
                    port = _pick_free_local_port(8000)
                    sname = _slug_served_name(ckpt.name)
                    return LocalLlmPlan(
                        can_deploy=True,
                        engine="vllm",
                        model_source=ckpt.path_or_tag,
                        served_model_name=sname,
                        base_url=f"http://127.0.0.1:{port}/v1",
                        estimated_vram_gb=round(ckpt.size_gb * 1.15, 1),
                        extra_args=_default_vllm_extra_args(
                            ckpt.name, ckpt.architecture, total_vram
                        ),
                        rationale=(
                            f"Selected cached checkpoint `{ckpt.name}` ({ckpt.size_gb:.1f} GB) on "
                            f"{total_vram:.0f} GB GPU via vLLM."
                        ),
                    )

        # User typed an explicit HF repo (`org/model`) or Ollama tag (`name:tag`)
        if "/" in hint and "vllm" in env.engines and total_vram >= 8.0:
            port = _pick_free_local_port(8000)
            sname = _slug_served_name(hint)
            return LocalLlmPlan(
                can_deploy=True,
                engine="vllm",
                model_source=hint,
                served_model_name=sname,
                base_url=f"http://127.0.0.1:{port}/v1",
                estimated_vram_gb=min(total_vram * 0.85, 24.0),
                extra_args=_default_vllm_extra_args(hint, "", total_vram),
                rationale=f"Deploying requested HuggingFace model `{hint}` via vLLM.",
            )
        if "ollama" in env.engines:
            return LocalLlmPlan(
                can_deploy=True,
                engine="ollama",
                model_source=hint,
                served_model_name=hint,
                base_url="http://127.0.0.1:11434/v1",
                context_window=32_768,
                rationale=f"Pulling and serving requested model `{hint}` via Ollama.",
            )

    # 3. Auto-select strongest cached disk/HF checkpoint when vLLM + GPU are available
    if "vllm" in env.engines and total_vram >= 12.0:
        fitting_disk = [
            c
            for c in env.local_checkpoints
            if c.source in {"disk", "hf_cache"}
            and 0.5 <= c.size_gb <= total_vram * 0.86
        ]
        if fitting_disk:
            # Prefer scientific/ChemFlow/Qwen/DeepSeek largest checkpoint that fits VRAM
            def _score_ckpt(c: LocalCheckpointInfo) -> tuple[int, float]:
                low = c.name.lower()
                sci_bonus = (
                    3
                    if "chemflow" in low
                    else (2 if any(k in low for k in ("qwen4", "qwen3", "deepseek", "coder")) else 1)
                )
                return (sci_bonus, c.size_gb)

            best = max(fitting_disk, key=_score_ckpt)
            port = _pick_free_local_port(8000)
            sname = _slug_served_name(best.name)
            return LocalLlmPlan(
                can_deploy=True,
                engine="vllm",
                model_source=best.path_or_tag,
                served_model_name=sname,
                base_url=f"http://127.0.0.1:{port}/v1",
                context_window=65_536 if total_vram >= 48 else 32_768,
                estimated_vram_gb=round(best.size_gb * 1.15, 1),
                extra_args=_default_vllm_extra_args(
                    best.name, best.architecture, total_vram
                ),
                rationale=(
                    f"Auto-selected strongest local checkpoint `{best.name}` ({best.size_gb:.1f} GB weights) "
                    f"for {total_vram:.0f} GB GPU VRAM via vLLM."
                ),
            )

    # 4. Auto-select best downloadable tier for Ollama
    if "ollama" in env.engines:
        if effective_mem >= 40:
            tag = "qwen2.5-coder:32b"
        elif effective_mem >= 18:
            tag = "qwen2.5-coder:14b"
        elif effective_mem >= 9:
            tag = "qwen2.5-coder:7b"
        else:
            tag = "qwen2.5-coder:3b"
        return LocalLlmPlan(
            can_deploy=True,
            engine="ollama",
            model_source=tag,
            served_model_name=tag,
            base_url="http://127.0.0.1:11434/v1",
            context_window=32_768,
            rationale=f"Auto-selected `{tag}` via Ollama for {effective_mem:.1f} GB available memory.",
        )

    # 5. Auto-select best downloadable HF model for vLLM (when no local checkpoint cached yet)
    if "vllm" in env.engines and total_vram >= 10.0:
        if total_vram >= 36:
            hf_id, est = "Qwen/Qwen2.5-Coder-32B-Instruct-AWQ", 22.0
        elif total_vram >= 18:
            hf_id, est = "Qwen/Qwen2.5-Coder-14B-Instruct-AWQ", 11.5
        else:
            hf_id, est = "Qwen/Qwen2.5-Coder-7B-Instruct-AWQ", 6.5
        port = _pick_free_local_port(8000)
        sname = _slug_served_name(hf_id)
        return LocalLlmPlan(
            can_deploy=True,
            engine="vllm",
            model_source=hf_id,
            served_model_name=sname,
            base_url=f"http://127.0.0.1:{port}/v1",
            context_window=32_768,
            estimated_vram_gb=est,
            extra_args=_default_vllm_extra_args(hf_id, "", total_vram),
            rationale=f"Auto-selected `{hf_id}` via vLLM for {total_vram:.0f} GB GPU VRAM.",
        )

    install_cmd = (
        "curl -fsSL https://ollama.com/install.sh | sh"
        if env.os_name == "Linux"
        else "brew install ollama"
    )
    return LocalLlmPlan(
        can_deploy=False,
        engine="none",
        model_source="",
        served_model_name="",
        base_url="",
        rationale=(
            f"Hardware can host a local LLM ({effective_mem:.1f} GB memory), "
            "but no local serving engine (`ollama` or `vllm`) was found."
        ),
        install_hint=f"Install Ollama (`{install_cmd}`) or vLLM (`pip install vllm`), then re-run `/local`.",
    )


def select_local_setup_helper_agent(
    *,
    preferred_spec: str | None = None,
    auth_path: Path | None = None,
) -> ModelSpec | None:
    """Choose a preinstalled CLI agent (preferring `agy`/`pi`/`claude`) or ready API agent."""
    if preferred_spec:
        return parse_model_spec(preferred_spec)

    for cli_prov in ("agy", "pi", "claude", "opencode", "codex"):
        ok, _bin = is_cli_harness_installed(cli_prov)
        if ok and is_cli_harness_authenticated(cli_prov):
            return ModelSpec(
                backend="harness",
                provider=cli_prov,
                model_id="default",
                context_window=200_000,
                role_hint="local-llm-planner",
            )

    for spec, _reason in discover_available_models(auth_path=auth_path):
        if spec.backend == "api" and spec.provider != "local":
            return spec
    return None


def _sanitize_vllm_args(raw_args: Any, fallback: list[str]) -> list[str]:
    if not isinstance(raw_args, list):
        return fallback
    cleaned: list[str] = []
    i = 0
    strs = [str(x).strip() for x in raw_args if str(x).strip()]
    while i < len(strs):
        tok = strs[i]
        if tok in _ALLOWED_VLLM_FLAGS:
            cleaned.append(tok)
            if (
                tok
                in {
                    "--max-model-len",
                    "--max-num-seqs",
                    "--tensor-parallel-size",
                    "--gpu-memory-utilization",
                    "--quantization",
                    "--dtype",
                    "--kv-cache-dtype",
                    "--tool-call-parser",
                    "--reasoning-parser",
                }
                and i + 1 < len(strs)
                and not strs[i + 1].startswith("--")
            ):
                cleaned.append(strs[i + 1])
                i += 2
                continue
        i += 1
    return cleaned or fallback


async def plan_local_llm_setup(
    env: LocalLlmEnvironment,
    *,
    cwd: Path,
    user_model_hint: str | None = None,
    helper_spec: ModelSpec | None = None,
    auth_path: Path | None = None,
    http_client: httpx.AsyncClient | None = None,
    on_status: Callable[[str], None] | None = None,
) -> LocalLlmPlan:
    """Combine hardware probe + preinstalled/API helper agent to pick the optimal local LLM."""
    baseline = build_deterministic_local_llm_plan(env, user_model_hint=user_model_hint)
    agent_spec = helper_spec or select_local_setup_helper_agent(auth_path=auth_path)
    if agent_spec is None or not (env.engines or env.running_servers):
        return baseline

    if on_status:
        on_status(
            f"Consulting `{agent_spec.display_label}` to select optimal local LLM for this machine..."
        )

    prompt = (
        "Analyze this machine's hardware, serving engines, running endpoints, and cached checkpoints, "
        "and choose the single best, most capable scientific/coding LLM that fits reliably.\n"
        "DO NOT run shell commands or inspect files — everything you need is in `<machine_profile>` below.\n\n"
        f"<machine_profile>\n{json.dumps(env.to_dict(), indent=2)}\n</machine_profile>\n"
        f"<user_model_preference>{user_model_hint or '(none — choose optimal default)'}</user_model_preference>\n"
        f"<baseline_candidate>\n{json.dumps(baseline.to_dict(), indent=2)}\n</baseline_candidate>\n\n"
        "Respond ONLY with a single JSON object wrapped in `<local_llm_plan>...</local_llm_plan>` tags using keys:\n"
        '{"can_deploy": bool, "engine": "existing"|"ollama"|"vllm"|"none", '
        '"model_source": "<exact disk path, ollama tag, or HF repo ID>", '
        '"served_model_name": "<short slug>", "base_url": "<http://127.0.0.1:PORT/v1>", '
        '"context_window": int, "estimated_vram_gb": float, "extra_args": [str], "rationale": "<1-2 concise sentences>"}'
    )

    try:
        backend = create_backend(
            agent_spec,
            cwd=cwd,
            auth_path=auth_path,
            http_client=http_client,
            readonly=True,
        )
        res = await asyncio.wait_for(
            backend.stream_turn(
                system_prompt="You are a scientific HPC & local LLM deployment architect. Output strict JSON inside <local_llm_plan> tags without running tools.",
                messages=[ChatMessage(role="user", text=prompt)],
                tools=[],
                reasoning_effort="low",
            ),
            timeout=75.0,
        )
        txt = res.message.text or ""
        m = re.search(r"<local_llm_plan>\s*(\{.*?\})\s*</local_llm_plan>", txt, re.DOTALL)
        raw_json = m.group(1) if m else txt[txt.find("{") : txt.rfind("}") + 1]
        parsed = json.loads(raw_json)
        if not isinstance(parsed, dict):
            return baseline

        eng = str(parsed.get("engine") or baseline.engine).strip().lower()
        if eng not in {"existing", "ollama", "vllm", "none"}:
            return baseline
        if eng in {"ollama", "vllm"} and eng not in env.engines:
            return baseline

        msrc = str(parsed.get("model_source") or baseline.model_source).strip()
        if not msrc and bool(parsed.get("can_deploy", baseline.can_deploy)):
            return baseline

        burl = str(parsed.get("base_url") or baseline.base_url).strip().rstrip("/")
        if eng == "ollama" and not burl:
            burl = "http://127.0.0.1:11434/v1"
        elif eng == "vllm" and not burl:
            burl = baseline.base_url or f"http://127.0.0.1:{_pick_free_local_port(8000)}/v1"

        return LocalLlmPlan(
            can_deploy=bool(parsed.get("can_deploy", baseline.can_deploy)),
            engine=eng,
            model_source=msrc,
            served_model_name=str(
                parsed.get("served_model_name") or _slug_served_name(msrc)
            ).strip(),
            base_url=burl,
            context_window=max(4096, int(parsed.get("context_window") or baseline.context_window)),
            estimated_vram_gb=float(
                parsed.get("estimated_vram_gb") or baseline.estimated_vram_gb
            ),
            extra_args=_sanitize_vllm_args(parsed.get("extra_args"), baseline.extra_args),
            rationale=str(parsed.get("rationale") or baseline.rationale).strip(),
            planner_source=agent_spec.display_label,
            install_hint=baseline.install_hint,
        )
    except Exception:
        return baseline


def get_managed_local_llm_status() -> dict[str, Any] | None:
    path = _managed_server_state_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    pid = int(data.get("pid") or 0)
    alive = False
    if pid > 0:
        try:
            os.kill(pid, 0)
            alive = True
        except OSError:
            alive = False
    data["alive"] = alive
    return data


def stop_managed_local_llm() -> str:
    st = get_managed_local_llm_status()
    path = _managed_server_state_path()
    if not st:
        return "No FermiLink-managed local LLM server recorded."
    pid = int(st.get("pid") or 0)
    if pid > 0 and st.get("alive"):
        try:
            os.kill(pid, 15)
            time.sleep(0.4)
        except OSError:
            pass
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
    return f"Stopped managed local LLM server (PID {pid}, `{st.get('served_model_name', '')}`)."


async def _wait_for_openai_server(
    base_url: str,
    *,
    proc: subprocess.Popen[Any] | None = None,
    timeout_sec: float = 180.0,
    on_status: Callable[[str], None] | None = None,
) -> tuple[bool, list[str]]:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return False, []
        try:
            async with httpx.AsyncClient(timeout=1.5) as client:
                resp = await client.get(f"{base_url.rstrip('/')}/models")
                if resp.status_code == 200:
                    mids = [
                        str(it["id"])
                        for it in (resp.json().get("data") or [])
                        if isinstance(it, dict) and it.get("id")
                    ]
                    return True, mids
        except Exception:
            pass
        if on_status:
            rem = int(max(0, deadline - time.monotonic()))
            on_status(f"Waiting for local LLM endpoint `{base_url}` ({rem}s remaining)...")
        await asyncio.sleep(1.5)
    return False, []


async def deploy_and_bind_local_llm(
    plan: LocalLlmPlan,
    env: LocalLlmEnvironment,
    *,
    auth_path: Path | None = None,
    on_status: Callable[[str], None] | None = None,
) -> tuple[bool, ModelSpec | None, str]:
    """Execute `plan`: pull/load checkpoint, launch server if needed, and bind `local/<model>`."""
    if not plan.can_deploy or plan.engine == "none":
        msg = plan.rationale
        if plan.install_hint:
            msg = f"{msg}\n  {plan.install_hint}"
        return False, None, msg

    # 1. Existing live server
    if plan.engine == "existing":
        save_stored_auth(
            "local",
            api_key="EMPTY",
            base_url=plan.base_url,
            default_model=plan.served_model_name,
            auth_path=auth_path,
        )
        spec = ModelSpec(
            backend="api",
            provider="local",
            model_id=plan.served_model_name,
            context_window=plan.context_window,
            base_url=plan.base_url,
        )
        return (
            True,
            spec,
            f"Connected live local LLM `local/{plan.served_model_name}` at `{plan.base_url}`.",
        )

    state_dir = _resolve_local_llm_state_dir()
    log_path = state_dir / "server.log"

    # 2. Ollama automatic daemon + `ollama pull`
    if plan.engine == "ollama":
        ollama_bin = env.engines.get("ollama")
        if not ollama_bin:
            return False, None, "Ollama binary not found."
        ok, _ = await _wait_for_openai_server(plan.base_url, timeout_sec=1.6)
        proc: subprocess.Popen[Any] | None = None
        if not ok:
            if on_status:
                on_status("Starting `ollama serve` daemon...")
            log_f = log_path.open("a", encoding="utf-8")
            proc = subprocess.Popen(
                [ollama_bin, "serve"],
                stdout=log_f,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            ok, _ = await _wait_for_openai_server(
                plan.base_url, proc=proc, timeout_sec=15.0, on_status=on_status
            )
            if not ok:
                return False, None, f"`ollama serve` failed to bind `{plan.base_url}` (see `{log_path}`)."
            _managed_server_state_path().write_text(
                json.dumps(
                    {
                        "pid": proc.pid,
                        "engine": "ollama",
                        "base_url": plan.base_url,
                        "served_model_name": plan.served_model_name,
                        "model_source": plan.model_source,
                        "log_path": str(log_path),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

        if on_status:
            on_status(f"Ensuring Ollama checkpoint `{plan.model_source}` is pulled...")
        pull_proc = await asyncio.create_subprocess_exec(
            ollama_bin,
            "pull",
            plan.model_source,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out_b, _ = await pull_proc.communicate()
        if pull_proc.returncode != 0:
            err = (out_b or b"").decode("utf-8", errors="replace").strip()[-300:]
            return False, None, f"`ollama pull {plan.model_source}` failed: {err}"

        save_stored_auth(
            "local",
            api_key="EMPTY",
            base_url=plan.base_url,
            default_model=plan.served_model_name,
            auth_path=auth_path,
        )
        spec = ModelSpec(
            backend="api",
            provider="local",
            model_id=plan.served_model_name,
            context_window=plan.context_window,
            base_url=plan.base_url,
        )
        return (
            True,
            spec,
            f"Local LLM ready -> `local/{plan.served_model_name}` (`{plan.base_url}`).",
        )

    # 3. vLLM automatic checkpoint serving
    if plan.engine == "vllm":
        vllm_bin = env.engines.get("vllm")
        if not vllm_bin:
            return False, None, "vLLM binary not found."
        needed_vram = max(4.0, plan.estimated_vram_gb or 8.0)
        if env.gpus and env.max_free_vram_gb < needed_vram:
            # Still save optimal model config & report clearly why GPU cannot allocate right now
            slurm_note = (
                " Submit/allocate a GPU job via SLURM first (`salloc` / `sbatch`), then run `/local auto`."
                if env.slurm_available and not env.inside_slurm_job
                else " Free GPU memory or pass a smaller model (`/local auto <smaller-model>`)."
            )
            return (
                False,
                None,
                (
                    f"GPU currently has {env.max_free_vram_gb:.1f} GB free / {env.max_total_vram_gb:.1f} GB total "
                    f"(selected `{plan.model_source}` needs ~{needed_vram:.1f} GB).{slurm_note}"
                ),
            )

        port_m = re.search(r":(\d+)/v1", plan.base_url)
        port = int(port_m.group(1)) if port_m else _pick_free_local_port(8000)
        base_url = f"http://127.0.0.1:{port}/v1"
        cmd = [
            vllm_bin,
            "serve",
            plan.model_source,
            "--served-model-name",
            plan.served_model_name,
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            *plan.extra_args,
        ]
        if on_status:
            on_status(
                f"Launching vLLM (`{plan.served_model_name}`) on `{base_url}`..."
            )
        log_f = log_path.open("w", encoding="utf-8")
        proc = subprocess.Popen(
            cmd,
            stdout=log_f,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        _managed_server_state_path().write_text(
            json.dumps(
                {
                    "pid": proc.pid,
                    "engine": "vllm",
                    "base_url": base_url,
                    "served_model_name": plan.served_model_name,
                    "model_source": plan.model_source,
                    "log_path": str(log_path),
                    "command": cmd,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        ok, _ = await _wait_for_openai_server(
            base_url, proc=proc, timeout_sec=240.0, on_status=on_status
        )
        if not ok:
            tail = ""
            if log_path.is_file():
                tail = "\n".join(
                    log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-8:]
                )
            stop_managed_local_llm()
            return (
                False,
                None,
                f"vLLM failed to become ready at `{base_url}` (log `{log_path}`):\n{tail}",
            )

        save_stored_auth(
            "local",
            api_key="EMPTY",
            base_url=base_url,
            default_model=plan.served_model_name,
            auth_path=auth_path,
        )
        spec = ModelSpec(
            backend="api",
            provider="local",
            model_id=plan.served_model_name,
            context_window=plan.context_window,
            base_url=base_url,
        )
        return (
            True,
            spec,
            f"Local LLM deployed & active -> `local/{plan.served_model_name}` (`{base_url}`, PID {proc.pid}).",
        )

    return False, None, f"Unsupported local engine `{plan.engine}`."


def format_local_llm_plan_summary(
    env: LocalLlmEnvironment, plan: LocalLlmPlan
) -> str:
    gpu_summary = (
        ", ".join(
            f"{g.name} ({g.free_vram_gb:.1f}/{g.total_vram_gb:.1f} GB free)"
            for g in env.gpus
        )
        if env.gpus
        else (
            f"Apple Unified Memory ({env.total_ram_gb:.1f} GB)"
            if env.apple_unified_memory
            else f"CPU-only ({env.cpu_cores} cores, {env.available_ram_gb:.1f}/{env.total_ram_gb:.1f} GB RAM)"
        )
    )
    eng_summary = ", ".join(sorted(env.engines)) if env.engines else "(none installed)"
    ckpt_summary = (
        ", ".join(
            f"{c.name}" + (f" ({c.size_gb:.1f}G)" if c.size_gb else "")
            for c in env.local_checkpoints[:4]
        )
        if env.local_checkpoints
        else "(none cached)"
    )
    lines = [
        "Local LLM Hardware & Deployment Plan:",
        f"  Hardware    : {gpu_summary} • Disk free: {env.free_disk_gb:.0f} GB",
        f"  Engines     : {eng_summary}" + (" • SLURM detected" if env.slurm_available else ""),
        f"  Checkpoints : {ckpt_summary}",
        f"  Planner     : {plan.planner_source}",
        f"  Selected    : {'deployable' if plan.can_deploy else 'not ready'}"
        + (f" -> `{plan.served_model_name}` via `{plan.engine}` ({plan.base_url})" if plan.can_deploy else ""),
    ]
    if plan.model_source:
        lines.append(f"  Checkpoint  : {plan.model_source}")
    if plan.rationale:
        lines.append(f"  Rationale   : {plan.rationale}")
    if plan.install_hint and not plan.can_deploy:
        lines.append(f"  Setup hint  : {plan.install_hint}")
    return "\n".join(lines)
