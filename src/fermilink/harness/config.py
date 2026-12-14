"""Configuration, credential resolution, and dynamic model catalogs for FermiLink harness."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import glob
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import tomllib
from typing import Any

import httpx

from fermilink.config import resolve_fermilink_home
from fermilink.harness.types import (
    SUPPORTED_COLLAB_MODES,
    SUPPORTED_REASONING_LEVELS,
    ModelSpec,
)
from fermilink.providers import provider_bin_env_key, resolve_provider_binary

HARNESS_CONFIG_FILENAME = "harness.json"
HARNESS_AUTH_FILENAME = "harness_auth.json"
HARNESS_HPC_PROFILES_FILENAME = "hpc_profiles.json"

SUPPORTED_CLI_HARNESSES: tuple[str, ...] = (
    "codex",
    "claude",
    "agy",
    "pi",
    "opencode",
    "goose",
    "aider",
)
_CLI_HARNESS_ALIASES: dict[str, str] = {"gemini": "agy", "antigravity": "agy"}

_PLACEHOLDER_KEYS = {
    "YOUR_KEY_HERE",
    "YOUR_REAL_OPENAI_API_KEY",
    "YOUR_KEY*HERE",
    "CHANGEME",
}

PROVIDER_ENV_KEYS: dict[str, tuple[str, ...]] = {
    "anthropic": ("FERMILINK_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"),
    "openai": (
        "FERMILINK_OPENAI_API_KEY",
        "OPENAI_API_KEY",
        "FERMILINK_CODEX_API_KEY",
        "CODEX_API_KEY",
    ),
    "gemini": (
        "FERMILINK_GEMINI_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    ),
    "deepseek": ("FERMILINK_DEEPSEEK_API_KEY", "DEEPSEEK_API_KEY"),
    "openrouter": ("FERMILINK_OPENROUTER_API_KEY", "OPENROUTER_API_KEY"),
    "together": ("FERMILINK_TOGETHER_API_KEY", "TOGETHER_API_KEY"),
    "groq": ("FERMILINK_GROQ_API_KEY", "GROQ_API_KEY"),
    "local": ("FERMILINK_LOCAL_API_KEY", "LOCAL_LLM_API_KEY"),
}

_LOCAL_SERVER_CANDIDATE_PORTS: tuple[int, ...] = (8000, 11434, 30000, 1234)


def _autodetect_local_openai_base_url() -> str:
    """Probe common localhost LLM ports (vLLM :8000, Ollama :11434, SGLang :30000, LM Studio :1234)."""
    for port in _LOCAL_SERVER_CANDIDATE_PORTS:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.06):
                return f"http://127.0.0.1:{port}/v1"
        except OSError:
            continue
    return "http://127.0.0.1:11434/v1"


PROVIDER_DEFAULT_BASE_URLS: dict[str, str] = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "deepseek": "https://api.deepseek.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "together": "https://api.together.xyz/v1",
    "groq": "https://api.groq.com/openai/v1",
}

PROVIDER_DISPLAY_NAMES: dict[str, str] = {
    "anthropic": "anthropic         · Claude API",
    "openai": "openai            · GPT / o-series API",
    "gemini": "gemini            · Gemini API",
    "deepseek": "deepseek          · DeepSeek API",
    "openrouter": "openrouter        · OpenRouter API",
    "local": "local             · Local GPU / vLLM / Ollama",
}

CLI_HARNESS_DISPLAY_NAMES: dict[str, str] = {
    "codex": "harness::codex    · Codex CLI",
    "claude": "harness::claude   · Claude Code CLI",
    "agy": "harness::agy      · Antigravity CLI",
    "pi": "harness::pi       · Pi open-source CLI",
    "opencode": "harness::opencode · OpenCode CLI",
    "goose": "harness::goose    · Goose open-source CLI",
    "aider": "harness::aider    · Aider open-source CLI",
}

# Curated models per Direct API provider: (model_id, context_window, description)
API_PROVIDER_MODEL_CATALOG: dict[str, tuple[tuple[str, int, str], ...]] = {
    "anthropic": (
        ("claude-sonnet-4-6", 200_000, "Balanced coding & science"),
        ("claude-opus-4-6", 200_000, "Deepest reasoning"),
        ("claude-sonnet-4-5", 200_000, "Reliable coding"),
        ("claude-opus-4-5", 200_000, "Theoretical synthesis"),
        ("claude-haiku-4-5", 200_000, "Fast lightweight"),
    ),
    "openai": (
        ("gpt-5.4", 272_000, "Frontier math & coding"),
        ("gpt-5.3-codex", 272_000, "Codex simulation model"),
        ("gpt-5", 272_000, "Flagship general"),
        ("gpt-5-mini", 272_000, "Fast low-cost"),
        ("o3", 200_000, "Analytical derivations"),
        ("o4-mini", 200_000, "Fast STEM reasoning"),
        ("codex-mini-latest", 200_000, "Fast coding"),
        ("gpt-4.1", 1_000_000, "1M context"),
    ),
    "gemini": (
        ("gemini-2.5-pro", 1_048_576, "1M multimodal reasoning"),
        ("gemini-2.5-flash", 1_048_576, "Fast 1M multimodal"),
        ("gemini-3-pro-preview", 1_048_576, "Gemini 3 Pro preview"),
        ("gemini-3-flash-preview", 1_048_576, "Gemini 3 Flash preview"),
    ),
    "deepseek": (
        ("deepseek-reasoner", 128_000, "DeepSeek-R1 derivations"),
        ("deepseek-chat", 128_000, "DeepSeek-V3 coding"),
    ),
    "openrouter": (
        ("anthropic/claude-sonnet-4.6", 200_000, "Claude Sonnet 4.6"),
        ("anthropic/claude-opus-4.6", 200_000, "Claude Opus 4.6"),
        ("openai/gpt-5.4", 272_000, "GPT-5.4"),
        ("google/gemini-2.5-pro", 1_048_576, "Gemini 2.5 Pro"),
        ("deepseek/deepseek-r1", 128_000, "DeepSeek R1"),
        ("qwen/qwen3-coder", 256_000, "Qwen3 Coder"),
    ),
    "local": (
        ("qwen2.5-coder:32b", 128_000, "Qwen2.5 Coder 32B"),
        ("deepseek-r1:32b", 128_000, "DeepSeek R1 32B"),
        ("llama3.3:70b", 128_000, "Llama 3.3 70B"),
    ),
}

# Curated models per Local CLI Harness (`harness::<cli>`): (model_id, description)
CLI_HARNESS_MODEL_CATALOG: dict[str, tuple[tuple[str, str], ...]] = {
    "codex": (
        ("default", "CLI default"),
        ("gpt-5.4", "GPT-5.4"),
        ("gpt-5.3-codex", "GPT-5.3 Codex"),
        ("gpt-5.2-codex", "GPT-5.2 Codex"),
        ("gpt-5.1-codex-max", "GPT-5.1 Codex Max"),
        ("gpt-5-codex", "GPT-5 Codex"),
        ("gpt-5-mini", "GPT-5 Mini"),
        ("o3", "o3"),
        ("o4-mini", "o4-mini"),
    ),
    "claude": (
        ("default", "CLI default"),
        ("sonnet", "Latest Sonnet"),
        ("opus", "Latest Opus"),
        ("haiku", "Latest Haiku"),
        ("claude-sonnet-4-6", "Sonnet 4.6"),
        ("claude-opus-4-6", "Opus 4.6"),
        ("claude-sonnet-4-5", "Sonnet 4.5"),
        ("claude-haiku-4-5", "Haiku 4.5"),
    ),
    "agy": (
        ("default", "CLI default"),
        ("gemini-4-neon-high", "Gemini 4 Neon High"),
        ("gemini-4-neon-xhigh", "Gemini 4 Neon XHigh"),
        ("gemini-4-carbon-high", "Gemini 4 Carbon High"),
        ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen High"),
        ("gemini-pro-orchestrator-neon", "Orchestrator Neon"),
    ),
    "pi": (
        ("default", "CLI default"),
        ("anthropic/claude-sonnet-4-6", "Claude Sonnet 4.6"),
        ("openai/gpt-5.4", "GPT-5.4"),
        ("google/gemini-2.5-pro", "Gemini 2.5 Pro"),
    ),
    "opencode": (
        ("default", "CLI default"),
        ("anthropic/claude-sonnet-4-5", "Claude Sonnet 4.5"),
        ("openai/gpt-5.4", "GPT-5.4"),
        ("google/gemini-2.5-pro", "Gemini 2.5 Pro"),
    ),
    "goose": (
        ("default", "CLI default"),
    ),
    "aider": (
        ("default", "CLI default"),
    ),
}

BUILTIN_API_MODELS: tuple[ModelSpec, ...] = tuple(
    ModelSpec(
        backend="api",
        provider=prov,
        model_id=mid,
        context_window=ctx,
        base_url=PROVIDER_DEFAULT_BASE_URLS.get(prov),
        supports_images=(prov != "deepseek"),
        role_hint=desc,
    )
    for prov, items in API_PROVIDER_MODEL_CATALOG.items()
    if prov != "local"
    for mid, ctx, desc in items[:2]
)

DEFAULT_PRIMARY_MODEL_BY_PROVIDER: dict[str, ModelSpec] = {
    prov: ModelSpec(
        backend="api",
        provider=prov,
        model_id=items[0][0],
        context_window=items[0][1],
        base_url=PROVIDER_DEFAULT_BASE_URLS.get(prov),
        supports_images=(prov != "deepseek"),
    )
    for prov, items in API_PROVIDER_MODEL_CATALOG.items()
    if prov != "local"
}


def resolve_harness_config_path() -> Path:
    return resolve_fermilink_home() / HARNESS_CONFIG_FILENAME


def resolve_harness_auth_path() -> Path:
    return resolve_fermilink_home() / HARNESS_AUTH_FILENAME


def resolve_hpc_profiles_path() -> Path:
    return resolve_fermilink_home() / HARNESS_HPC_PROFILES_FILENAME


def load_saved_hpc_profiles(
    *, profiles_path: Path | None = None
) -> dict[str, dict[str, Any]]:
    """Load named SLURM/HPC cluster profiles from `~/.fermilink/hpc_profiles.json`."""
    path = profiles_path or resolve_hpc_profiles_path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    container = raw.get("profiles") if isinstance(raw.get("profiles"), dict) else raw
    out: dict[str, dict[str, Any]] = {}
    for name, entry in container.items():
        if isinstance(name, str) and name.strip() and isinstance(entry, dict):
            out[name.strip()] = dict(entry)
    return out


def save_named_hpc_profile(
    name: str,
    profile: dict[str, Any],
    *,
    profiles_path: Path | None = None,
) -> Path:
    """Persist a named SLURM/HPC profile into `~/.fermilink/hpc_profiles.json`."""
    path = profiles_path or resolve_hpc_profiles_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = load_saved_hpc_profiles(profiles_path=path)
    key = name.strip()
    stored = dict(profile)
    stored["profile_name"] = key
    existing[key] = stored
    path.write_text(
        json.dumps({"version": 1, "profiles": existing}, indent=2, sort_keys=True)
        + "\n",
        encoding="utf-8",
    )
    return path


def delete_named_hpc_profile(
    name: str,
    *,
    profiles_path: Path | None = None,
) -> bool:
    """Remove a named SLURM/HPC profile from `~/.fermilink/hpc_profiles.json`."""
    path = profiles_path or resolve_hpc_profiles_path()
    existing = load_saved_hpc_profiles(profiles_path=path)
    key = name.strip()
    if key not in existing:
        return False
    existing.pop(key, None)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": 1, "profiles": existing}, indent=2, sort_keys=True)
        + "\n",
        encoding="utf-8",
    )
    return True


def load_stored_auth(*, auth_path: Path | None = None) -> dict[str, dict[str, str]]:
    path = auth_path or resolve_harness_auth_path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    result: dict[str, dict[str, str]] = {}
    for provider, entry in raw.items():
        if not isinstance(provider, str) or not isinstance(entry, dict):
            continue
        cleaned: dict[str, str] = {}
        for k in ("api_key", "base_url", "default_model"):
            val = entry.get(k)
            if isinstance(val, str) and val.strip():
                cleaned[k] = val.strip()
        if cleaned:
            result[provider.strip().lower()] = cleaned
    return result


def save_stored_auth(
    provider: str,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    default_model: str | None = None,
    auth_path: Path | None = None,
) -> Path:
    path = auth_path or resolve_harness_auth_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    current = load_stored_auth(auth_path=path)
    key = provider.strip().lower()
    entry = dict(current.get(key) or {})
    if api_key is not None:
        if api_key.strip():
            entry["api_key"] = api_key.strip()
        else:
            entry.pop("api_key", None)
    if base_url is not None:
        if base_url.strip():
            entry["base_url"] = base_url.strip()
        else:
            entry.pop("base_url", None)
    if default_model is not None:
        if default_model.strip():
            entry["default_model"] = default_model.strip()
        else:
            entry.pop("default_model", None)
    if entry:
        current[key] = entry
    else:
        current.pop(key, None)
    path.write_text(
        json.dumps(current, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def resolve_api_credentials(
    spec: ModelSpec,
    *,
    auth_path: Path | None = None,
) -> tuple[str | None, str]:
    """Return `(api_key, base_url)` for an API `ModelSpec`."""
    provider = spec.provider.strip().lower()
    stored = load_stored_auth(auth_path=auth_path).get(provider, {})

    api_key: str | None = None
    if spec.api_key_env:
        candidate = os.getenv(spec.api_key_env, "").strip()
        if candidate and candidate not in _PLACEHOLDER_KEYS:
            api_key = candidate

    if not api_key:
        for env_key in PROVIDER_ENV_KEYS.get(provider, ()):
            candidate = os.getenv(env_key, "").strip()
            if candidate and candidate not in _PLACEHOLDER_KEYS:
                api_key = candidate
                break

    if not api_key and stored.get("api_key"):
        api_key = stored["api_key"]

    # Model specs are pre-filled with the provider's public endpoint, so that value alone must
    # not outrank an endpoint the user configured (env var or `/login <provider> <key> <url>`);
    # otherwise a gateway key would be sent to the vendor's default host.
    default_url = PROVIDER_DEFAULT_BASE_URLS.get(provider, "")
    spec_url = (spec.base_url or "").strip()
    spec_url_is_custom = bool(spec_url) and spec_url.rstrip("/") != default_url.rstrip("/")
    base_url = (
        (spec_url if spec_url_is_custom else "")
        or os.getenv(f"FERMILINK_{provider.upper()}_BASE_URL", "").strip()
        or stored.get("base_url")
        or spec_url
        or default_url
    )
    if provider == "local" and not base_url:
        base_url = (
            os.getenv("FERMILINK_LOCAL_BASE_URL", "").strip()
            or os.getenv("OPENAI_BASE_URL", "").strip()
            or _autodetect_local_openai_base_url()
        )
    if provider == "local" and not api_key:
        if (
            spec.base_url
            or os.getenv("FERMILINK_LOCAL_BASE_URL", "").strip()
            or os.getenv("OPENAI_BASE_URL", "").strip()
            or stored.get("base_url")
            or stored.get("api_key")
            or spec.model_id not in {"probe", "check"}
        ):
            api_key = "EMPTY"

    return api_key, base_url.rstrip("/")


def _search_common_cli_binary_paths(exe_name: str) -> str | None:
    """Search common user/package-manager CLI directories when `PATH` is minimal."""
    if os.path.isabs(exe_name):
        p = Path(exe_name)
        return str(p) if (p.is_file() and os.access(p, os.X_OK)) else None

    home = Path.home()
    candidates: list[Path] = []
    if exe_name == "pi":
        candidates.append(home / ".pi" / "agent" / "bin" / "pi")
    candidates.extend(
        [
            home / ".local" / "bin" / exe_name,
            home / ".npm-global" / "bin" / exe_name,
            home / ".bun" / "bin" / exe_name,
            home / ".cargo" / "bin" / exe_name,
            home / "bin" / exe_name,
            Path("/opt/homebrew/bin") / exe_name,
            Path("/usr/local/bin") / exe_name,
        ]
    )
    for nvm_bin in sorted(
        glob.glob(str(home / ".nvm" / "versions" / "node" / "*" / "bin" / exe_name)),
        reverse=True,
    )[:4]:
        candidates.append(Path(nvm_bin))

    for cand in candidates:
        try:
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        except OSError:
            continue
    return None


def resolve_cli_harness_binary(provider: str) -> str | None:
    """Resolve executable path for a local CLI harness (`codex`, `claude`, `agy`, `pi`, `opencode`, `goose`, `aider`)."""
    normalized = _CLI_HARNESS_ALIASES.get(
        provider.strip().lower(), provider.strip().lower()
    )
    if normalized not in SUPPORTED_CLI_HARNESSES:
        return None
    if normalized in {"agy", "pi", "goose", "aider"}:
        env_var = f"FERMILINK_{normalized.upper()}_BIN"
        raw_bin = (os.getenv(env_var) or normalized).strip() or normalized
    else:
        env_key = provider_bin_env_key(normalized)
        raw_bin = resolve_provider_binary(
            normalized,
            provider_bin_override=os.getenv(env_key),
        )
    parts = shlex.split(raw_bin)
    exe = parts[0] if parts else raw_bin
    found = shutil.which(exe)
    if found:
        return found
    # Only search standard default install locations when no custom override path failed
    env_override_key = (
        f"FERMILINK_{normalized.upper()}_BIN"
        if normalized in {"agy", "pi", "goose", "aider"}
        else provider_bin_env_key(normalized)
    )
    if os.getenv(env_override_key, "").strip():
        return _search_common_cli_binary_paths(exe) if os.path.isabs(exe) else None
    return _search_common_cli_binary_paths(exe)


def is_cli_harness_installed(provider: str) -> tuple[bool, str | None]:
    """Check if a local preset CLI harness (`codex`, `claude`, `agy`, `pi`, `opencode`, `goose`, `aider`) exists."""
    resolved = resolve_cli_harness_binary(provider)
    return (resolved is not None), resolved


def _resolve_codex_home() -> Path:
    raw = (
        os.getenv("FERMILINK_CODEX_HOME", "").strip()
        or os.getenv("CODEX_HOME", "").strip()
    )
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".codex"


@lru_cache(maxsize=16)
def _probe_codex_login_status_cmd(codex_bin: str, codex_home_str: str) -> bool:
    """Fallback auth check via `codex login status` for OS Keychain / Keyring credential stores."""
    env = dict(os.environ)
    env["CODEX_HOME"] = codex_home_str
    try:
        res = subprocess.run(
            [codex_bin, "login", "status"],
            check=False,
            capture_output=True,
            text=True,
            env=env,
            timeout=1.5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    combined = f"{res.stdout or ''}\n{res.stderr or ''}".lower()
    return res.returncode == 0 and "logged in" in combined and "not logged in" not in combined


def _has_any_provider_env_key() -> bool:
    return any(
        bool(os.getenv(k, "").strip())
        for keys in PROVIDER_ENV_KEYS.values()
        for k in keys
    )


def is_cli_harness_authenticated(provider: str) -> bool:
    """Best-effort check that an installed CLI harness has local login/API credentials."""
    normalized = _CLI_HARNESS_ALIASES.get(
        provider.strip().lower(), provider.strip().lower()
    )
    home = Path.home()
    if normalized == "codex":
        codex_home = _resolve_codex_home()
        for fn in ("auth.json", ".credentials.json"):
            fp = codex_home / fn
            if fp.is_file():
                try:
                    if fp.stat().st_size > 0:
                        return True
                except OSError:
                    return True
        auth_mode = (
            os.getenv("FERMILINK_CODEX_AUTH_MODE", "").strip()
            or os.getenv("CODEX_AUTH_MODE", "").strip()
        ).lower()
        if auth_mode in {"login", "oauth", "keychain", "keyring", "stored"}:
            return True
        if any(
            bool(os.getenv(k, "").strip())
            and os.getenv(k, "").strip() not in _PLACEHOLDER_KEYS
            for k in (*PROVIDER_ENV_KEYS["openai"], "CODEX_ACCESS_TOKEN")
        ):
            return True
        # Check OS Keychain / Keyring store via `codex login status` if codex_home has config/state
        if codex_home.is_dir() and any(
            (codex_home / marker).exists()
            for marker in ("config.toml", "models_cache.json", "version.json")
        ):
            codex_bin = resolve_cli_harness_binary("codex")
            if codex_bin and _probe_codex_login_status_cmd(codex_bin, str(codex_home)):
                return True
        return False
    if normalized == "claude":
        if (home / ".claude" / ".credentials.json").is_file():
            return True
        return any(
            bool(os.getenv(k, "").strip())
            for k in (*PROVIDER_ENV_KEYS["anthropic"], "ANTHROPIC_AUTH_TOKEN")
        )
    if normalized == "agy":
        if (
            home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        ).is_file():
            return True
        return any(
            bool(os.getenv(k, "").strip())
            for k in PROVIDER_ENV_KEYS["gemini"]
        )
    if normalized == "pi":
        pi_dir = Path(os.getenv("PI_CODING_AGENT_DIR") or (home / ".pi" / "agent"))
        auth_f = pi_dir / "auth.json"
        if auth_f.is_file():
            try:
                data = json.loads(auth_f.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data:
                    return True
            except (OSError, json.JSONDecodeError):
                pass
        return _has_any_provider_env_key()
    if normalized == "opencode":
        if (home / ".local" / "share" / "opencode" / "auth.json").is_file():
            return True
        return _has_any_provider_env_key()
    if normalized in {"goose", "aider"}:
        return _has_any_provider_env_key()
    return False


@dataclass
class CodexModelMeta:
    slug: str
    description: str = ""
    context_window: int = 272_000
    default_reasoning_level: str = "high"
    supported_reasoning_levels: tuple[str, ...] = ()
    visibility: str = "list"


@dataclass
class CodexLocalState:
    configured_model: str | None = None
    raw_configured_model: str | None = None
    stale_configured_model: str | None = None
    configured_reasoning_effort: str | None = None
    has_custom_agent_profile: bool = False
    migrations: dict[str, str] = field(default_factory=dict)
    models_by_slug: dict[str, CodexModelMeta] = field(default_factory=dict)
    visible_models: list[tuple[str, str]] = field(default_factory=list)

    def migrate_slug(self, slug: str | None) -> str | None:
        if not slug:
            return slug
        cur = slug.strip()
        visited: set[str] = set()
        while cur in self.migrations and cur not in visited:
            visited.add(cur)
            nxt = self.migrations[cur].strip()
            if not nxt:
                break
            cur = nxt
        return cur


def _parse_toml_dict_lenient(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    try:
        parsed = tomllib.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except tomllib.TOMLDecodeError:
        pass
    # Fallback line scan for top-level `model = ...` before first `[table]` header
    fallback: dict[str, Any] = {}
    for ln in raw.splitlines():
        stripped = ln.strip()
        if stripped.startswith("["):
            break
        m = re.match(r'^model\s*=\s*["\']?([^"\'#\s]+)["\']?', stripped)
        if m:
            fallback["model"] = m.group(1).strip()
        em = re.match(
            r'^model_reasoning_effort\s*=\s*["\']?([^"\'#\s]+)["\']?', stripped
        )
        if em:
            fallback["model_reasoning_effort"] = em.group(1).strip()
        apm = re.match(r'^agent_profile\s*=\s*["\']?([^"\'#\s]+)["\']?', stripped)
        if apm:
            fallback["agent_profile"] = apm.group(1).strip()
    return fallback


def _codex_uses_chatgpt_auth(codex_home: Path) -> bool:
    """Return True when Codex uses ChatGPT/OAuth login (where unlisted slugs fail) rather than an API key."""
    for env_k in (*PROVIDER_ENV_KEYS["openai"], "CODEX_ACCESS_TOKEN"):
        val = os.getenv(env_k, "").strip()
        if val and val not in _PLACEHOLDER_KEYS:
            return False
    auth_mode = (
        os.getenv("FERMILINK_CODEX_AUTH_MODE", "").strip()
        or os.getenv("CODEX_AUTH_MODE", "").strip()
    ).lower()
    if auth_mode in {"api", "api_key", "apikey"}:
        return False
    auth_file = codex_home / "auth.json"
    if auth_file.is_file():
        try:
            parsed = json.loads(auth_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, dict):
            file_key = parsed.get("OPENAI_API_KEY")
            if (
                isinstance(file_key, str)
                and file_key.strip()
                and file_key.strip() not in _PLACEHOLDER_KEYS
            ):
                return False
            if parsed.get("tokens") or str(parsed.get("auth_mode") or "").lower() in {
                "chatgpt",
                "oauth",
            }:
                return True
    return (codex_home / "models_cache.json").is_file()


def probe_codex_local_state() -> CodexLocalState:
    """Read `$CODEX_HOME/config.toml` (TOML + profiles + migrations) and `models_cache.json`."""
    state = CodexLocalState()
    codex_home = _resolve_codex_home()

    cfg = _parse_toml_dict_lenient(codex_home / "config.toml")
    notice = cfg.get("notice")
    if isinstance(notice, dict) and isinstance(notice.get("model_migrations"), dict):
        for old_m, new_m in notice["model_migrations"].items():
            if isinstance(old_m, str) and isinstance(new_m, str) and old_m.strip() and new_m.strip():
                state.migrations[old_m.strip()] = new_m.strip()

    raw_model = cfg.get("model") if isinstance(cfg.get("model"), str) else None
    raw_effort = (
        cfg.get("model_reasoning_effort")
        if isinstance(cfg.get("model_reasoning_effort"), str)
        else None
    )
    raw_agent_prof = (
        cfg.get("agent_profile") if isinstance(cfg.get("agent_profile"), str) else None
    )
    if raw_agent_prof and raw_agent_prof.strip() and raw_agent_prof.strip() != "default":
        state.has_custom_agent_profile = True

    # Support Codex `profile = "<name>"` (`[profiles.<name>]` & `<name>.config.toml`)
    active_profile = cfg.get("profile") if isinstance(cfg.get("profile"), str) else None
    if active_profile and active_profile.strip():
        prof_name = active_profile.strip()
        profiles_tbl = cfg.get("profiles")
        if isinstance(profiles_tbl, dict) and isinstance(profiles_tbl.get(prof_name), dict):
            ptbl = profiles_tbl[prof_name]
            if isinstance(ptbl.get("model"), str) and ptbl["model"].strip():
                raw_model = ptbl["model"]
            if isinstance(ptbl.get("model_reasoning_effort"), str):
                raw_effort = ptbl["model_reasoning_effort"]
        prof_v2 = _parse_toml_dict_lenient(codex_home / f"{prof_name}.config.toml")
        if isinstance(prof_v2.get("model"), str) and prof_v2["model"].strip():
            raw_model = prof_v2["model"]
        if isinstance(prof_v2.get("model_reasoning_effort"), str):
            raw_effort = prof_v2["model_reasoning_effort"]

    cache_file = codex_home / "models_cache.json"
    if cache_file.is_file():
        try:
            payload = json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {}
        models = (
            payload.get("models")
            if isinstance(payload, dict)
            else (payload if isinstance(payload, list) else None)
        )
        if isinstance(models, list):
            for item in models:
                if not isinstance(item, dict):
                    continue
                slug = str(
                    item.get("slug") or item.get("id") or item.get("model") or ""
                ).strip()
                if not slug:
                    continue
                vis = str(item.get("visibility") or "list").strip().lower()
                desc = str(
                    item.get("description") or item.get("display_name") or ""
                ).strip()
                raw_ctx = item.get("context_window") or item.get("max_input_tokens")
                ctx = int(raw_ctx) if isinstance(raw_ctx, int) and raw_ctx > 0 else 272_000
                def_eff = str(item.get("default_reasoning_level") or "high").strip().lower()
                lvls: list[str] = []
                raw_lvls = item.get("supported_reasoning_levels")
                if isinstance(raw_lvls, list):
                    for lv in raw_lvls:
                        if isinstance(lv, dict) and isinstance(lv.get("effort"), str):
                            lvls.append(lv["effort"].strip().lower())
                        elif isinstance(lv, str) and lv.strip():
                            lvls.append(lv.strip().lower())
                meta = CodexModelMeta(
                    slug=slug,
                    description=desc or "Available in local Codex CLI",
                    context_window=ctx,
                    default_reasoning_level=def_eff,
                    supported_reasoning_levels=tuple(lvls),
                    visibility=vis,
                )
                state.models_by_slug[slug] = meta
                if vis not in {"hide", "hidden", "none"}:
                    state.visible_models.append((slug, meta.description))

    migrated_model = state.migrate_slug(raw_model) if raw_model else None
    state.raw_configured_model = migrated_model
    if migrated_model:
        if (
            state.visible_models
            and migrated_model not in state.models_by_slug
            and _codex_uses_chatgpt_auth(codex_home)
        ):
            state.stale_configured_model = migrated_model
            state.configured_model = state.visible_models[0][0]
        else:
            state.configured_model = migrated_model
    elif state.visible_models:
        # When `config.toml` omits `model`, Codex uses its server-pushed top default in `models_cache.json`
        state.configured_model = state.visible_models[0][0]

    if raw_effort and raw_effort.strip():
        state.configured_reasoning_effort = raw_effort.strip().lower()

    return state


def resolve_codex_model_and_effort(
    requested_model: str | None,
    requested_effort: str | None,
) -> tuple[str | None, str | None, int]:
    """Normalize a Codex CLI model override and clamp reasoning effort to what that model supports."""
    state = probe_codex_local_state()
    if requested_model and requested_model != "default":
        migrated = state.migrate_slug(requested_model)
        if (
            migrated
            and state.visible_models
            and migrated not in state.models_by_slug
            and _codex_uses_chatgpt_auth(_resolve_codex_home())
        ):
            effective_model: str | None = state.visible_models[0][0]
        else:
            effective_model = migrated
    elif state.stale_configured_model and state.configured_model:
        # Override stale/unsupported `config.toml` slug so bare `harness::codex` succeeds on ChatGPT auth
        effective_model = state.configured_model
    else:
        effective_model = None
    lookup_slug = effective_model or state.configured_model
    meta = state.models_by_slug.get(lookup_slug or "")
    ctx_window = meta.context_window if meta else 272_000

    eff = (requested_effort or "").strip().lower()
    if not eff or eff == "off":
        return effective_model, None, ctx_window

    if meta and meta.supported_reasoning_levels:
        supported = list(meta.supported_reasoning_levels)
        if eff in supported:
            return effective_model, eff, ctx_window
        rank_order = ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"]
        if eff in rank_order:
            target_idx = rank_order.index(eff)
            # Pick closest <= target_idx, else first supported
            lower_or_eq = [
                s for s in supported if s in rank_order and rank_order.index(s) <= target_idx
            ]
            if lower_or_eq:
                return effective_model, lower_or_eq[-1], ctx_window
        return effective_model, supported[-1], ctx_window

    if eff in {"low", "medium", "high", "xhigh", "max"}:
        return effective_model, eff, ctx_window
    return effective_model, None, ctx_window


def probe_local_cli_configured_model(harness_provider: str) -> str | None:
    """Inspect user's local CLI config (e.g. `~/.codex/config.toml` or `~/.claude/settings.json`)."""
    prov = harness_provider.strip().lower()
    home = Path.home()
    if prov == "codex":
        return probe_codex_local_state().configured_model
    elif prov == "claude":
        claude_cfg = home / ".claude" / "settings.json"
        if claude_cfg.is_file():
            try:
                parsed = json.loads(claude_cfg.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return None
            if isinstance(parsed, dict) and isinstance(parsed.get("model"), str):
                return parsed["model"].strip()
    elif prov == "pi":
        pi_dir = Path(os.getenv("PI_CODING_AGENT_DIR") or (home / ".pi" / "agent"))
        pi_cfg = pi_dir / "settings.json"
        if pi_cfg.is_file():
            try:
                parsed = json.loads(pi_cfg.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return None
            if isinstance(parsed, dict):
                dm = str(parsed.get("defaultModel") or "").strip()
                dp = str(parsed.get("defaultProvider") or "").strip()
                if dm and dp and "/" not in dm:
                    return f"{dp}/{dm}"
                if dm:
                    return dm
    return None


def probe_local_cli_cached_models(harness_provider: str) -> list[tuple[str, str]]:
    """Discover live models cached locally by installed CLI harnesses (`codex`, `claude`)."""
    prov = harness_provider.strip().lower()
    home = Path.home()
    discovered: list[tuple[str, str]] = []

    if prov == "codex":
        return list(probe_codex_local_state().visible_models)

    elif prov == "claude":
        claude_cfg = home / ".claude" / "settings.json"
        if claude_cfg.is_file():
            try:
                parsed = json.loads(claude_cfg.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                parsed = {}
            if isinstance(parsed, dict):
                active_m = parsed.get("model")
                if isinstance(active_m, str) and active_m.strip():
                    discovered.append(
                        (active_m.strip(), "Active model in ~/.claude/settings.json")
                    )
                m_settings = parsed.get("modelSettings")
                if isinstance(m_settings, dict):
                    for mid in m_settings:
                        if isinstance(mid, str) and mid.strip():
                            discovered.append(
                                (
                                    mid.strip(),
                                    "Available in local ~/.claude/settings.json",
                                )
                            )

    return discovered


def list_cli_harness_models(harness_provider: str) -> list[tuple[ModelSpec, str]]:
    """Return selectable `(ModelSpec, description)` entries for a local CLI harness."""
    prov = harness_provider.strip().lower()
    codex_state = probe_codex_local_state() if prov == "codex" else None
    configured_default = (
        codex_state.configured_model
        if codex_state is not None
        else probe_local_cli_configured_model(prov)
    )
    cached_live = (
        list(codex_state.visible_models)
        if codex_state is not None
        else probe_local_cli_cached_models(prov)
    )
    entries: list[tuple[ModelSpec, str]] = []
    seen: set[str] = set()

    base_catalog = list(
        CLI_HARNESS_MODEL_CATALOG.get(prov, (("default", "CLI default"),))
    )
    catalog: list[tuple[str, str]] = []
    if base_catalog and base_catalog[0][0] == "default":
        catalog.append(base_catalog[0])
        fallback_rest = base_catalog[1:]
    else:
        catalog.append(("default", f"Use {prov} CLI default"))
        fallback_rest = base_catalog

    if configured_default:
        catalog.append((configured_default, f"Default in {prov} config"))
    catalog.extend(cached_live)
    # Only append hardcoded legacy Codex presets when local `models_cache.json` had no live models
    if not (prov == "codex" and cached_live):
        catalog.extend(fallback_rest)

    # For agy / opencode, dynamically query `<cli> models` if installed!
    if prov == "agy":
        ok, exe = is_cli_harness_installed("agy")
        if ok and exe:
            try:
                res = subprocess.run(
                    [exe, "models"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                )
                if res.returncode == 0:
                    live_agy: list[tuple[str, str]] = []
                    for ln in res.stdout.splitlines():
                        stripped = ln.strip()
                        if not stripped or stripped.lower().startswith("fetching"):
                            continue
                        if "\t" in stripped:
                            mid, disp = stripped.split("\t", 1)
                            live_agy.append(
                                (mid.strip(), f"Antigravity -> {disp.strip()}")
                            )
                        elif " " not in stripped:
                            live_agy.append((stripped, "Detected from `agy models`"))
                    if live_agy:
                        catalog = [catalog[0], *live_agy, *fallback_rest]
            except (OSError, subprocess.TimeoutExpired):
                pass
    elif prov == "pi":
        ok, exe = is_cli_harness_installed("pi")
        if ok and exe:
            try:
                res = subprocess.run(
                    [exe, "--offline", "--list-models"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=1.5,
                )
                if res.returncode == 0:
                    for ln in res.stdout.splitlines()[:25]:
                        parts = ln.strip().split()
                        if (
                            len(parts) >= 2
                            and parts[0].lower() != "provider"
                            and not parts[0].startswith("-")
                        ):
                            catalog.append((f"{parts[0]}/{parts[1]}", "Pi catalog"))
            except (OSError, subprocess.TimeoutExpired):
                pass
    elif prov == "opencode":
        ok, exe = is_cli_harness_installed("opencode")
        if ok and exe:
            try:
                res = subprocess.run(
                    [exe, "models"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=1.2,
                )
                if res.returncode == 0:
                    for ln in res.stdout.splitlines()[:25]:
                        tok = ln.strip()
                        if tok and "/" in tok and " " not in tok:
                            catalog.append((tok, "Detected from `opencode models`"))
            except (OSError, subprocess.TimeoutExpired):
                pass

    for mid, desc in catalog:
        if mid in seen:
            continue
        seen.add(mid)
        ctx_win = 200_000
        if codex_state is not None:
            lookup_m = configured_default if mid == "default" else mid
            if lookup_m and lookup_m in codex_state.models_by_slug:
                ctx_win = codex_state.models_by_slug[lookup_m].context_window
            else:
                ctx_win = 272_000
        if mid == "default" and configured_default:
            desc = f"CLI default (`{configured_default}`)"
        entries.append(
            (
                ModelSpec(
                    backend="harness",
                    provider=prov,
                    model_id=mid,
                    context_window=ctx_win,
                    role_hint="cli-harness",
                ),
                desc,
            )
        )
    return entries


async def fetch_live_api_models(
    provider: str,
    *,
    auth_path: Path | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> list[tuple[ModelSpec, str]]:
    """Combine curated scientific API models with fast live `/models` discovery when available."""
    prov = provider.strip().lower()
    dummy = ModelSpec(backend="api", provider=prov, model_id="probe")
    api_key, base_url = resolve_api_credentials(dummy, auth_path=auth_path)

    entries: list[tuple[ModelSpec, str]] = []
    seen: set[str] = set()

    for mid, ctx, desc in API_PROVIDER_MODEL_CATALOG.get(prov, ()):
        seen.add(mid)
        entries.append(
            (
                ModelSpec(
                    backend="api",
                    provider=prov,
                    model_id=mid,
                    context_window=ctx,
                    base_url=base_url or PROVIDER_DEFAULT_BASE_URLS.get(prov),
                    supports_images=(prov != "deepseek"),
                    role_hint=desc,
                ),
                desc,
            )
        )

    # Fast 1.8s live `/models` probe for OpenAI-compatible, Anthropic, or Gemini endpoints
    if not base_url or (not api_key and prov != "local"):
        return entries

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=httpx.Timeout(1.8, connect=1.2))
    try:
        live_ids: list[str] = []
        if prov == "anthropic":
            url = (
                f"{base_url}/models"
                if base_url.endswith("/v1")
                else f"{base_url}/v1/models"
            )
            resp = await client.get(
                url,
                headers={
                    "x-api-key": api_key or "",
                    "anthropic-version": "2023-06-01",
                },
            )
            if resp.status_code == 200:
                for item in resp.json().get("data") or []:
                    if isinstance(item, dict) and isinstance(item.get("id"), str):
                        live_ids.append(item["id"])
        elif prov == "gemini":
            resp = await client.get(
                f"{base_url}/models",
                headers={"x-goog-api-key": api_key or ""},
            )
            if resp.status_code == 200:
                for item in resp.json().get("models") or []:
                    if isinstance(item, dict) and isinstance(item.get("name"), str):
                        mid = item["name"].removeprefix("models/")
                        if mid.startswith("gemini-"):
                            live_ids.append(mid)
        else:
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            resp = await client.get(f"{base_url}/models", headers=headers)
            if resp.status_code == 200:
                for item in resp.json().get("data") or []:
                    if isinstance(item, dict) and isinstance(item.get("id"), str):
                        mid = item["id"]
                        # Filter non-chat embedding/audio/image models on OpenAI
                        if any(
                            skip in mid
                            for skip in (
                                "embed",
                                "whisper",
                                "tts",
                                "dall-e",
                                "moderation",
                                "realtime",
                                "audio",
                            )
                        ):
                            continue
                        live_ids.append(mid)

        for mid in live_ids[:40]:
            if mid in seen:
                continue
            seen.add(mid)
            ctx = (
                1_048_576
                if prov == "gemini"
                else (128_000 if prov == "deepseek" else 200_000)
            )
            entries.append(
                (
                    ModelSpec(
                        backend="api",
                        provider=prov,
                        model_id=mid,
                        context_window=ctx,
                        base_url=base_url,
                        supports_images=(prov != "deepseek"),
                    ),
                    "Live model from provider API",
                )
            )
    except Exception:
        pass
    finally:
        if owns_client:
            await client.aclose()

    return entries


def parse_model_spec(raw: str) -> ModelSpec:
    """Parse flexible model identifier strings into a `ModelSpec`.

    Supports both `harness::codex` / `harness::codex/gpt-5.4` and `harness:codex`,
    as well as `anthropic/claude-sonnet-4-6`, `openai/gpt-5.4`, `gemini/...`, `deepseek/...`.
    """
    token = (raw or "").strip()
    if not token:
        raise ValueError("Model identifier cannot be empty.")

    lower_tok = token.lower()
    if lower_tok.startswith("harness::") or lower_tok.startswith("harness:"):
        rest = (
            token[len("harness::") :].strip()
            if lower_tok.startswith("harness::")
            else token[len("harness:") :].strip()
        )
        if "/" in rest:
            prov, model_id = rest.split("/", 1)
        elif "::" in rest:
            prov, model_id = rest.split("::", 1)
        else:
            prov, model_id = rest, "default"
        prov_norm = _CLI_HARNESS_ALIASES.get(prov.strip().lower(), prov.strip().lower())
        if prov_norm not in SUPPORTED_CLI_HARNESSES:
            valid = ", ".join(SUPPORTED_CLI_HARNESSES)
            raise ValueError(
                f"Unsupported local CLI harness '{prov}'. Valid harnesses: {valid}"
            )
        mid_clean = model_id.strip() or "default"
        ctx_win = 200_000
        if prov_norm == "codex":
            cstate = probe_codex_local_state()
            lookup_m = cstate.configured_model if mid_clean == "default" else cstate.migrate_slug(mid_clean)
            meta = cstate.models_by_slug.get(lookup_m or "")
            ctx_win = meta.context_window if meta else 272_000
        return ModelSpec(
            backend="harness",
            provider=prov_norm,
            model_id=mid_clean,
            context_window=ctx_win,
            role_hint="cli-harness",
        )

    if lower_tok in set(SUPPORTED_CLI_HARNESSES) | set(_CLI_HARNESS_ALIASES):
        norm = _CLI_HARNESS_ALIASES.get(lower_tok, lower_tok)
        return parse_model_spec(f"harness::{norm}")

    if "/" in token:
        provider, model_id = token.split("/", 1)
        provider_norm = provider.strip().lower()
        if provider_norm == "google":
            provider_norm = "gemini"
        model_clean = model_id.strip()
        for mid, ctx, desc in API_PROVIDER_MODEL_CATALOG.get(provider_norm, ()):
            if mid == model_clean:
                return ModelSpec(
                    backend="api",
                    provider=provider_norm,
                    model_id=mid,
                    context_window=ctx,
                    base_url=PROVIDER_DEFAULT_BASE_URLS.get(provider_norm),
                    supports_images=(provider_norm != "deepseek"),
                    role_hint=desc,
                )
        ctx = 1_048_576 if provider_norm == "gemini" else 200_000
        if provider_norm == "deepseek":
            ctx = 128_000
        return ModelSpec(
            backend="api",
            provider=provider_norm,
            model_id=model_clean,
            context_window=ctx,
            base_url=PROVIDER_DEFAULT_BASE_URLS.get(provider_norm),
            supports_images=(provider_norm != "deepseek"),
        )

    for prov, items in API_PROVIDER_MODEL_CATALOG.items():
        for mid, _ctx, _desc in items:
            if mid.lower() == lower_tok:
                return parse_model_spec(f"{prov}/{mid}")

    if lower_tok.startswith("claude-") or lower_tok in {"sonnet", "opus", "haiku"}:
        return parse_model_spec(f"anthropic/{token}")

    # Route local Codex CLI model slugs (e.g. `gpt-6.3-astra`, `gpt-6.2-sol`) to `harness::codex/<slug>`
    # when no direct OpenAI API key is set and local `codex` CLI is installed!
    codex_state = probe_codex_local_state()
    migrated_tok = codex_state.migrate_slug(token) or token
    if (
        migrated_tok in codex_state.models_by_slug
        or token == codex_state.configured_model
    ):
        oa_key, _ = resolve_api_credentials(
            ModelSpec(backend="api", provider="openai", model_id=migrated_tok)
        )
        codex_installed, _ = is_cli_harness_installed("codex")
        if not oa_key and codex_installed:
            return parse_model_spec(f"harness::codex/{migrated_tok}")

    if lower_tok.startswith(("gpt-", "o1", "o3", "o4", "codex-")):
        return parse_model_spec(f"openai/{token}")
    if lower_tok.startswith("gemini-"):
        return parse_model_spec(f"gemini/{token}")
    if lower_tok.startswith("deepseek-"):
        return parse_model_spec(f"deepseek/{token}")
    return parse_model_spec(f"openai/{token}")


def discover_available_models(
    *, auth_path: Path | None = None
) -> list[tuple[ModelSpec, str]]:
    """Return `(ModelSpec, readiness_reason)` for all ready APIs and local CLI harnesses."""
    discovered: list[tuple[ModelSpec, str]] = []
    seen: set[str] = set()
    stored = load_stored_auth(auth_path=auth_path)

    for provider in (
        "anthropic",
        "openai",
        "gemini",
        "deepseek",
        "openrouter",
        "together",
        "groq",
        "local",
    ):
        custom_model = stored.get(provider, {}).get("default_model")
        if custom_model:
            primary = parse_model_spec(f"{provider}/{custom_model}")
        elif provider in DEFAULT_PRIMARY_MODEL_BY_PROVIDER:
            primary = DEFAULT_PRIMARY_MODEL_BY_PROVIDER[provider]
        else:
            continue
        api_key, base_url = resolve_api_credentials(primary, auth_path=auth_path)
        if api_key:
            spec = (
                ModelSpec(
                    backend="api",
                    provider=primary.provider,
                    model_id=primary.model_id,
                    context_window=primary.context_window,
                    base_url=base_url or primary.base_url,
                    supports_thinking=primary.supports_thinking,
                    supports_images=primary.supports_images,
                    role_hint=primary.role_hint,
                )
                if base_url
                else primary
            )
            if spec.spec_id not in seen:
                seen.add(spec.spec_id)
                discovered.append((spec, "direct-api"))

    codex_state: CodexLocalState | None = None
    for harness_prov in SUPPORTED_CLI_HARNESSES:
        found, bin_path = is_cli_harness_installed(harness_prov)
        if found:
            ctx_win = 200_000
            if harness_prov == "codex":
                codex_state = codex_state or probe_codex_local_state()
                def_m = codex_state.configured_model
                meta = codex_state.models_by_slug.get(def_m or "")
                ctx_win = meta.context_window if meta else 272_000
            spec = ModelSpec(
                backend="harness",
                provider=harness_prov,
                model_id="default",
                context_window=ctx_win,
                role_hint="cli-harness",
            )
            if spec.spec_id not in seen:
                seen.add(spec.spec_id)
                discovered.append((spec, f"cli:{bin_path}"))

    return discovered


@dataclass
class HarnessConfig:
    """Persisted user configuration for the interactive FermiLink scientific harness."""

    master: ModelSpec
    peers: list[ModelSpec] = field(default_factory=list)
    worker: ModelSpec | None = None
    reasoning_effort: str = "high"
    collab_mode: str = "coexplore"
    pinned_packages: list[str] = field(default_factory=list)
    hpc_profile_path: str | None = None
    hpc_profile: dict[str, Any] | None = None
    memory_path: str | None = None
    show_thinking: bool = True
    auto_compact: bool = True
    # Automatic compaction is driven by context-window pressure only. The turn-count and
    # cache-read thresholds below are an opt-in cost-saving mode (`auto_compact_economy`).
    auto_compact_economy: bool = False
    # Shorten old log-like tool outputs in the working context (full text stays on disk).
    auto_trim_outputs: bool = True
    auto_compact_turn_threshold: int = 6
    auto_compact_cache_read_threshold: int = 900_000
    turn_budget_sec: int = 0
    # Maximum model/tool steps in one turn for API and local models.
    max_tool_steps: int = 50
    animations: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "master": self.master.to_dict(),
            "peers": [peer.to_dict() for peer in self.peers],
            "worker": self.worker.to_dict() if self.worker is not None else None,
            "reasoning_effort": self.reasoning_effort,
            "collab_mode": self.collab_mode,
            "pinned_packages": list(self.pinned_packages),
            "hpc_profile_path": self.hpc_profile_path,
            "hpc_profile": dict(self.hpc_profile) if isinstance(self.hpc_profile, dict) else None,
            "memory_path": self.memory_path,
            "show_thinking": self.show_thinking,
            "auto_compact": self.auto_compact,
            "auto_compact_economy": self.auto_compact_economy,
            "auto_trim_outputs": self.auto_trim_outputs,
            "auto_compact_turn_threshold": self.auto_compact_turn_threshold,
            "auto_compact_cache_read_threshold": self.auto_compact_cache_read_threshold,
            "turn_budget_sec": self.turn_budget_sec,
            "max_tool_steps": self.max_tool_steps,
            "animations": self.animations,
        }


def resolve_effective_turn_budget_sec(configured: int = 0) -> int:
    """Resolve active per-turn wall-clock budget in seconds (`0` means unbounded)."""
    if isinstance(configured, int) and configured > 0:
        return configured
    raw_env = os.getenv("FERMILINK_TURN_BUDGET_SEC", "").strip()
    if raw_env:
        try:
            parsed = int(float(raw_env))
            if parsed > 0:
                return parsed
        except ValueError:
            pass
    return 0


def select_default_master_and_peers(
    *, auth_path: Path | None = None
) -> tuple[ModelSpec, list[ModelSpec]]:
    """Auto-load Master + 1 complementary Peer from locally installed agent harnesses or ready APIs."""
    available = [
        spec for spec, _reason in discover_available_models(auth_path=auth_path)
    ]
    api_specs = [s for s in available if s.backend == "api"]
    harness_specs = [s for s in available if s.backend == "harness"]
    authed_harness_specs = [
        s for s in harness_specs if is_cli_harness_authenticated(s.provider)
    ]
    ready_harnesses = authed_harness_specs if authed_harness_specs else harness_specs

    master: ModelSpec
    peers: list[ModelSpec] = []
    if api_specs:
        master = api_specs[0]
        for candidate in api_specs[1:]:
            if candidate.provider != master.provider:
                peers.append(candidate)
                break
    elif ready_harnesses:
        master = ready_harnesses[0]
        for candidate in ready_harnesses[1:]:
            if candidate.provider != master.provider:
                peers.append(candidate)
                break
    else:
        master = DEFAULT_PRIMARY_MODEL_BY_PROVIDER["anthropic"]
    return master, peers


def load_harness_config(
    *,
    config_path: Path | None = None,
    auth_path: Path | None = None,
) -> HarnessConfig:
    """Load persisted harness configuration (completely independent of legacy `agent_runtime.json`)."""
    path = config_path or resolve_harness_config_path()
    default_master, default_peers = select_default_master_and_peers(auth_path=auth_path)

    if not path.is_file():
        return HarnessConfig(
            master=default_master,
            peers=default_peers,
            reasoning_effort="high",
        )

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return HarnessConfig(
            master=default_master,
            peers=default_peers,
            reasoning_effort="high",
        )

    if not isinstance(payload, dict):
        return HarnessConfig(
            master=default_master,
            peers=default_peers,
            reasoning_effort="high",
        )

    raw_master = payload.get("master")
    master = (
        ModelSpec.from_dict(raw_master)
        if isinstance(raw_master, dict)
        else default_master
    )
    if master.backend == "harness" and master.provider in _CLI_HARNESS_ALIASES:
        master = ModelSpec(
            backend="harness",
            provider=_CLI_HARNESS_ALIASES[master.provider],
            model_id=master.model_id,
            context_window=master.context_window,
            role_hint=master.role_hint,
        )
    raw_peers = payload.get("peers")
    peers = (
        [ModelSpec.from_dict(item) for item in raw_peers if isinstance(item, dict)]
        if isinstance(raw_peers, list)
        else default_peers
    )
    raw_worker = payload.get("worker")
    worker = ModelSpec.from_dict(raw_worker) if isinstance(raw_worker, dict) else None
    if worker is not None and worker.backend == "harness" and worker.provider in _CLI_HARNESS_ALIASES:
        worker = ModelSpec(
            backend="harness",
            provider=_CLI_HARNESS_ALIASES[worker.provider],
            model_id=worker.model_id,
            context_window=worker.context_window,
            role_hint=worker.role_hint,
        )
    effort = str(payload.get("reasoning_effort") or "high").strip().lower()
    if effort not in SUPPORTED_REASONING_LEVELS:
        effort = "high"

    collab = str(payload.get("collab_mode") or "consult").strip().lower()
    if collab not in SUPPORTED_COLLAB_MODES:
        collab = "consult"

    raw_pkgs = payload.get("pinned_packages")
    pinned_packages = (
        [str(x).strip() for x in raw_pkgs if isinstance(x, str) and str(x).strip()]
        if isinstance(raw_pkgs, list)
        else []
    )
    raw_hpc = payload.get("hpc_profile_path")
    hpc_profile_path = (
        str(raw_hpc).strip()
        if isinstance(raw_hpc, str) and str(raw_hpc).strip()
        else None
    )
    raw_hpc_dict = payload.get("hpc_profile")
    hpc_profile = dict(raw_hpc_dict) if isinstance(raw_hpc_dict, dict) else None
    raw_mem = payload.get("memory_path")
    memory_path = (
        str(raw_mem).strip()
        if isinstance(raw_mem, str) and str(raw_mem).strip()
        else None
    )

    return HarnessConfig(
        master=master,
        peers=peers,
        worker=worker,
        reasoning_effort=effort,
        collab_mode=collab,
        pinned_packages=pinned_packages,
        hpc_profile_path=hpc_profile_path,
        hpc_profile=hpc_profile,
        memory_path=memory_path,
        show_thinking=bool(payload.get("show_thinking", True)),
        auto_compact=bool(payload.get("auto_compact", True)),
        auto_compact_economy=bool(payload.get("auto_compact_economy", False)),
        auto_trim_outputs=bool(payload.get("auto_trim_outputs", True)),
        auto_compact_turn_threshold=max(
            0, int(payload.get("auto_compact_turn_threshold", 6) or 0)
        ),
        auto_compact_cache_read_threshold=max(
            0, int(payload.get("auto_compact_cache_read_threshold", 900_000) or 0)
        ),
        turn_budget_sec=max(0, int(payload.get("turn_budget_sec", 0) or 0)),
        max_tool_steps=max(1, int(payload.get("max_tool_steps", 50) or 50)),
        animations=bool(payload.get("animations", True)),
    )


def save_harness_config(
    config: HarnessConfig,
    *,
    config_path: Path | None = None,
) -> Path:
    """Persist harness configuration atomically to disk."""
    path = config_path or resolve_harness_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(config.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return path
