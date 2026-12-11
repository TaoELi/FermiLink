"""Configuration, credential resolution, and dynamic model catalogs for FermiLink harness."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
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

SUPPORTED_CLI_HARNESSES: tuple[str, ...] = ("codex", "claude", "agy", "opencode")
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
    "anthropic": "Anthropic API (Direct — Claude)",
    "openai": "OpenAI / Codex API (Direct — GPT / o-series / Codex)",
    "gemini": "Google Gemini API (Direct — Gemini)",
    "deepseek": "DeepSeek API (Direct — R1 / V3)",
    "openrouter": "OpenRouter API (Direct — Multi-model gateway)",
    "local": "Local / HPC Endpoint (Direct — Ollama / vLLM / OpenAI-compat)",
}

CLI_HARNESS_DISPLAY_NAMES: dict[str, str] = {
    "codex": "harness::codex    (Local Codex CLI — subscription/local login)",
    "claude": "harness::claude   (Local Claude Code CLI — subscription/local login)",
    "agy": "harness::agy      (Local Google Antigravity CLI — Gemini 4 / Claude)",
    "opencode": "harness::opencode (Local OpenCode CLI)",
}

# Curated models per Direct API provider: (model_id, context_window, description)
API_PROVIDER_MODEL_CATALOG: dict[str, tuple[tuple[str, int, str], ...]] = {
    "anthropic": (
        ("claude-sonnet-4-6", 200_000, "Balanced speed & scientific coding"),
        ("claude-opus-4-6", 200_000, "Frontier reasoning & complex synthesis"),
        ("claude-sonnet-4-5", 200_000, "High-reliability coding & analysis"),
        ("claude-opus-4-5", 200_000, "Deep theoretical & architectural work"),
        ("claude-haiku-4-5", 200_000, "Fast recon & lightweight tasks"),
    ),
    "openai": (
        ("gpt-5.4", 272_000, "Frontier reasoning, math & scientific coding"),
        ("gpt-5.3-codex", 272_000, "Codex-tuned engineering & simulation model"),
        ("gpt-5", 272_000, "General flagship GPT-5"),
        ("gpt-5-mini", 272_000, "Fast, low-cost reasoning"),
        ("o3", 200_000, "Deep analytical & mathematical verification"),
        ("o4-mini", 200_000, "Fast STEM reasoning"),
        ("codex-mini-latest", 200_000, "Fast Responses-API coding specialist"),
        ("gpt-4.1", 1_000_000, "1M-context non-reasoning instruction model"),
    ),
    "gemini": (
        ("gemini-2.5-pro", 1_048_576, "1M-context scientific & multimodal reasoning"),
        ("gemini-2.5-flash", 1_048_576, "Fast 1M-context multimodal analysis"),
        ("gemini-3-pro-preview", 1_048_576, "Next-gen Gemini 3 Pro preview"),
        ("gemini-3-flash-preview", 1_048_576, "Next-gen Gemini 3 Flash preview"),
    ),
    "deepseek": (
        ("deepseek-reasoner", 128_000, "DeepSeek-R1 long-chain analytical derivation"),
        ("deepseek-chat", 128_000, "DeepSeek-V3 fast general coding"),
    ),
    "openrouter": (
        ("anthropic/claude-sonnet-4.6", 200_000, "Claude Sonnet 4.6 via OpenRouter"),
        ("anthropic/claude-opus-4.6", 200_000, "Claude Opus 4.6 via OpenRouter"),
        ("openai/gpt-5.4", 272_000, "GPT-5.4 via OpenRouter"),
        ("google/gemini-2.5-pro", 1_048_576, "Gemini 2.5 Pro via OpenRouter"),
        ("deepseek/deepseek-r1", 128_000, "DeepSeek R1 via OpenRouter"),
        ("qwen/qwen3-coder", 256_000, "Qwen3 Coder open-weight specialist"),
    ),
    "local": (
        ("qwen2.5-coder:32b", 128_000, "Local Ollama / vLLM Qwen Coder"),
        ("deepseek-r1:32b", 128_000, "Local Ollama / vLLM DeepSeek R1"),
        ("llama3.3:70b", 128_000, "Local Ollama / vLLM Llama 3.3"),
    ),
}

# Curated models per Local CLI Harness (`harness::<cli>`): (model_id, description)
CLI_HARNESS_MODEL_CATALOG: dict[str, tuple[tuple[str, str], ...]] = {
    "codex": (
        ("default", "Use Codex CLI's own configured default (no --model override)"),
        ("gpt-5.4", "Override Codex CLI -> gpt-5.4"),
        ("gpt-5.3-codex", "Override Codex CLI -> gpt-5.3-codex"),
        ("gpt-5.2-codex", "Override Codex CLI -> gpt-5.2-codex"),
        ("gpt-5.1-codex-max", "Override Codex CLI -> gpt-5.1-codex-max"),
        ("gpt-5-codex", "Override Codex CLI -> gpt-5-codex"),
        ("gpt-5-mini", "Override Codex CLI -> gpt-5-mini"),
        ("o3", "Override Codex CLI -> o3"),
        ("o4-mini", "Override Codex CLI -> o4-mini"),
    ),
    "claude": (
        ("default", "Use Claude CLI's own configured default (no --model override)"),
        ("sonnet", "Claude CLI alias -> latest Sonnet (recommended)"),
        ("opus", "Claude CLI alias -> latest Opus (deepest reasoning)"),
        ("haiku", "Claude CLI alias -> latest Haiku (fastest)"),
        ("claude-sonnet-4-6", "Explicit pin -> claude-sonnet-4-6"),
        ("claude-opus-4-6", "Explicit pin -> claude-opus-4-6"),
        ("claude-sonnet-4-5", "Explicit pin -> claude-sonnet-4-5"),
        ("claude-haiku-4-5", "Explicit pin -> claude-haiku-4-5"),
    ),
    "agy": (
        ("default", "Use Antigravity (`agy`) CLI default (no --model override)"),
        ("gemini-4-neon-high", "Antigravity -> Gemini 4 Neon (High)"),
        ("gemini-4-neon-xhigh", "Antigravity -> Gemini 4 Neon (XHigh)"),
        ("gemini-4-carbon-high", "Antigravity -> Gemini 4 Carbon (High)"),
        ("gemini-4-hydrogen-high", "Antigravity -> Gemini 4 Hydrogen (High)"),
        ("gemini-pro-orchestrator-neon", "Antigravity -> Orchestrator (Neon)"),
    ),
    "opencode": (
        ("default", "Use OpenCode CLI's own configured default (no --model override)"),
        ("anthropic/claude-sonnet-4-5", "OpenCode -> Claude Sonnet"),
        ("openai/gpt-5.4", "OpenCode -> GPT-5.4"),
        ("google/gemini-2.5-pro", "OpenCode -> Gemini 2.5 Pro"),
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

    base_url = (
        spec.base_url
        or os.getenv(f"FERMILINK_{provider.upper()}_BASE_URL", "").strip()
        or stored.get("base_url")
        or PROVIDER_DEFAULT_BASE_URLS.get(provider, "")
    )
    if provider == "local" and not base_url:
        base_url = (
            os.getenv("FERMILINK_LOCAL_BASE_URL", "").strip()
            or os.getenv("OPENAI_BASE_URL", "").strip()
            or "http://127.0.0.1:11434/v1"
        )
    if provider == "local" and not api_key:
        if (
            os.getenv("FERMILINK_LOCAL_BASE_URL")
            or stored.get("base_url")
            or stored.get("api_key")
        ):
            api_key = "EMPTY"

    return api_key, base_url.rstrip("/")


def resolve_cli_harness_binary(provider: str) -> str | None:
    """Resolve executable path for a local CLI harness (`codex`, `claude`, `agy`, `opencode`)."""
    normalized = _CLI_HARNESS_ALIASES.get(
        provider.strip().lower(), provider.strip().lower()
    )
    if normalized not in SUPPORTED_CLI_HARNESSES:
        return None
    if normalized == "agy":
        raw_bin = (os.getenv("FERMILINK_AGY_BIN") or "agy").strip() or "agy"
        parts = shlex.split(raw_bin)
        exe = parts[0] if parts else raw_bin
        found = shutil.which(exe)
        if found:
            return found
        local_agy = Path.home() / ".local" / "bin" / "agy"
        if local_agy.is_file() and os.access(local_agy, os.X_OK):
            return str(local_agy)
        return None

    env_key = provider_bin_env_key(normalized)
    raw_bin = resolve_provider_binary(
        normalized,
        provider_bin_override=os.getenv(env_key),
    )
    parts = shlex.split(raw_bin)
    exe = parts[0] if parts else raw_bin
    return shutil.which(exe)


def is_cli_harness_installed(provider: str) -> tuple[bool, str | None]:
    """Check if a local preset CLI harness (`codex`, `claude`, `agy`, `opencode`) exists."""
    resolved = resolve_cli_harness_binary(provider)
    return (resolved is not None), resolved


def probe_local_cli_configured_model(harness_provider: str) -> str | None:
    """Inspect user's local CLI config (e.g. `~/.codex/config.toml` or `~/.claude/settings.json`)."""
    prov = harness_provider.strip().lower()
    home = Path.home()
    if prov == "codex":
        codex_home = Path(os.getenv("CODEX_HOME") or (home / ".codex"))
        codex_cfg = codex_home / "config.toml"
        if codex_cfg.is_file():
            try:
                raw = codex_cfg.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None
            match = re.search(r'^\s*model\s*=\s*["\']([^"\']+)["\']', raw, re.MULTILINE)
            if match:
                return match.group(1).strip()
    elif prov == "claude":
        claude_cfg = home / ".claude" / "settings.json"
        if claude_cfg.is_file():
            try:
                parsed = json.loads(claude_cfg.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return None
            if isinstance(parsed, dict) and isinstance(parsed.get("model"), str):
                return parsed["model"].strip()
    return None


def probe_local_cli_cached_models(harness_provider: str) -> list[tuple[str, str]]:
    """Discover live models cached locally by installed CLI harnesses (`codex`, `claude`)."""
    prov = harness_provider.strip().lower()
    home = Path.home()
    discovered: list[tuple[str, str]] = []

    if prov == "codex":
        codex_home = Path(os.getenv("CODEX_HOME") or (home / ".codex"))
        cache_file = codex_home / "models_cache.json"
        if cache_file.is_file():
            try:
                payload = json.loads(cache_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = {}
            models = payload.get("models") if isinstance(payload, dict) else None
            if isinstance(models, list):
                for item in models:
                    if not isinstance(item, dict):
                        continue
                    if item.get("visibility") == "hide":
                        continue
                    slug = str(item.get("slug") or item.get("id") or "").strip()
                    if not slug:
                        continue
                    desc = str(
                        item.get("description") or item.get("display_name") or ""
                    ).strip()
                    discovered.append((slug, desc or "Available in local Codex CLI"))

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
    configured_default = probe_local_cli_configured_model(prov)
    cached_live = probe_local_cli_cached_models(prov)
    entries: list[tuple[ModelSpec, str]] = []
    seen: set[str] = set()

    base_catalog = list(
        CLI_HARNESS_MODEL_CATALOG.get(prov, (("default", "CLI default"),))
    )
    # Put `default` first, then live models discovered from the user's local CLI cache/config,
    # then standard fallback presets!
    catalog: list[tuple[str, str]] = []
    if base_catalog and base_catalog[0][0] == "default":
        catalog.append(base_catalog[0])
        fallback_rest = base_catalog[1:]
    else:
        catalog.append(("default", f"Use {prov} CLI default"))
        fallback_rest = base_catalog

    if configured_default:
        catalog.append(
            (configured_default, f"Configured default in local {prov} settings")
        )
    catalog.extend(cached_live)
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
        if mid == "default" and configured_default:
            desc = f"CLI default (currently `{configured_default}` in local config)"
        entries.append(
            (
                ModelSpec(
                    backend="harness",
                    provider=prov,
                    model_id=mid,
                    context_window=200_000,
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
        return ModelSpec(
            backend="harness",
            provider=prov_norm,
            model_id=model_id.strip() or "default",
            context_window=200_000,
            role_hint="cli-harness",
        )

    if lower_tok in {"codex", "opencode", "agy"}:
        return ModelSpec(
            backend="harness",
            provider=lower_tok,
            model_id="default",
            context_window=200_000,
            role_hint="cli-harness",
        )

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

    for harness_prov in SUPPORTED_CLI_HARNESSES:
        found, bin_path = is_cli_harness_installed(harness_prov)
        if found:
            spec = ModelSpec(
                backend="harness",
                provider=harness_prov,
                model_id="default",
                context_window=200_000,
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
    reasoning_effort: str = "high"
    collab_mode: str = "consult"
    pinned_packages: list[str] = field(default_factory=list)
    hpc_profile_path: str | None = None
    show_thinking: bool = True
    auto_compact: bool = True
    animations: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "master": self.master.to_dict(),
            "peers": [peer.to_dict() for peer in self.peers],
            "reasoning_effort": self.reasoning_effort,
            "collab_mode": self.collab_mode,
            "pinned_packages": list(self.pinned_packages),
            "hpc_profile_path": self.hpc_profile_path,
            "show_thinking": self.show_thinking,
            "auto_compact": self.auto_compact,
            "animations": self.animations,
        }


def select_default_master_and_peers(
    *, auth_path: Path | None = None
) -> tuple[ModelSpec, list[ModelSpec]]:
    """Choose best default Master model and multi-provider Peer pool from environment."""
    available = [
        spec for spec, _reason in discover_available_models(auth_path=auth_path)
    ]
    api_specs = [s for s in available if s.backend == "api"]
    harness_specs = [s for s in available if s.backend == "harness"]

    master: ModelSpec
    if api_specs:
        master = api_specs[0]
    elif harness_specs:
        master = harness_specs[0]
    else:
        master = DEFAULT_PRIMARY_MODEL_BY_PROVIDER["anthropic"]

    peers: list[ModelSpec] = []
    seen_providers = {master.provider}
    if api_specs:
        for candidate in api_specs:
            if candidate.provider not in seen_providers:
                seen_providers.add(candidate.provider)
                peers.append(candidate)
    else:
        # Pure local CLI-harness mode: include other installed CLI harnesses (`codex`, `claude`, `agy`)
        # so `/council` works out of the box without API keys!
        for candidate in harness_specs:
            if (
                candidate.provider in {"codex", "claude", "agy"}
                and candidate.provider not in seen_providers
            ):
                seen_providers.add(candidate.provider)
                peers.append(candidate)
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

    return HarnessConfig(
        master=master,
        peers=peers,
        reasoning_effort=effort,
        collab_mode=collab,
        pinned_packages=pinned_packages,
        hpc_profile_path=hpc_profile_path,
        show_thinking=bool(payload.get("show_thinking", True)),
        auto_compact=bool(payload.get("auto_compact", True)),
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
