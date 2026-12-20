"""Unified model provider & coding-tool subscription profile manager (`~/.ray-fh/providers.json`, 0600).

Zero new SQLite databases: persists named profiles and active selection in gitignored JSON, redacts all
secrets in CLI/API output, and bridges literal keys into FreeHand's 0600 `auth.Store` so `src/freehand/runtime/`
stays completely untouched.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from freehand import net
from freehand.assistant import home as assistant_home
from freehand.runtime import auth as runtime_auth
from freehand.runtime import providers as runtime_providers

PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "openai": {
        "protocol": runtime_providers.RESPONSES,
        "api_base": "https://api.openai.com/v1",
        "api_key_env": "OPENAI_API_KEY",
        "auth": "api_key",
        "default_model": "gpt-6.1-sol",
        "label": "OpenAI API",
    },
    "chatgpt": {
        "protocol": runtime_providers.RESPONSES,
        "api_base": "https://api.openai.com/v1",
        "api_key_env": None,
        "auth": "chatgpt",
        "default_model": "gpt-6-astra",
        "label": "ChatGPT / Codex OAuth",
    },
    "codex": {
        "protocol": runtime_providers.RESPONSES,
        "api_base": "https://api.openai.com/v1",
        "api_key_env": None,
        "auth": "chatgpt",
        "default_model": "gpt-6-astra",
        "label": "ChatGPT / Codex OAuth",
    },
    "copilot": {
        "protocol": runtime_providers.COPILOT,
        "api_base": "",
        "api_key_env": None,
        "auth": "auto",
        "default_model": "auto",
        "label": "GitHub Copilot OAuth",
    },
    "anthropic": {
        "protocol": runtime_providers.ANTHROPIC,
        "api_base": "https://api.anthropic.com",
        "api_key_env": "ANTHROPIC_API_KEY",
        "auth": "api_key",
        "default_model": "claude-opus-5.5",
        "label": "Anthropic Claude",
    },
    "claude": {
        "protocol": runtime_providers.ANTHROPIC,
        "api_base": "https://api.anthropic.com",
        "api_key_env": "ANTHROPIC_API_KEY",
        "auth": "api_key",
        "default_model": "claude-opus-5.5",
        "label": "Anthropic Claude",
    },
    "grok": {
        "protocol": runtime_providers.CHAT,
        "api_base": "https://api.x.ai/v1",
        "api_key_env": "XAI_API_KEY",
        "auth": "api_key",
        "default_model": "grok-4.6",
        "label": "xAI Grok",
    },
    "xai": {
        "protocol": runtime_providers.CHAT,
        "api_base": "https://api.x.ai/v1",
        "api_key_env": "XAI_API_KEY",
        "auth": "api_key",
        "default_model": "grok-4.6",
        "label": "xAI Grok",
    },
    "deepseek": {
        "protocol": runtime_providers.CHAT,
        "api_base": "https://api.deepseek.com/v1",
        "api_key_env": "DEEPSEEK_API_KEY",
        "auth": "api_key",
        "default_model": "deepseek-chat",
        "label": "DeepSeek",
    },
    "openrouter": {
        "protocol": runtime_providers.CHAT,
        "api_base": "https://openrouter.ai/api/v1",
        "api_key_env": "OPENROUTER_API_KEY",
        "auth": "api_key",
        "default_model": "openai/gpt-6.1-sol",
        "label": "OpenRouter",
    },
    "ollama": {
        "protocol": runtime_providers.CHAT,
        "api_base": "http://127.0.0.1:11434/v1",
        "api_key_env": None,
        "auth": "none",
        "default_model": "",
        "label": "Ollama (local)",
    },
    "custom": {
        "protocol": runtime_providers.CHAT,
        "api_base": "",
        "api_key_env": None,
        "auth": "api_key",
        "default_model": "",
        "label": "Custom compatible endpoint",
    },
    "proxy": {
        "protocol": runtime_providers.CHAT,
        "api_base": "http://127.0.0.1:8317/v1",
        "api_key_env": None,
        "auth": "api_key",
        "default_model": "",
        "label": "Local compatible proxy",
    },
    "agy-sub": {
        "protocol": runtime_providers.CHAT,
        "api_base": "",
        "api_key_env": None,
        "auth": "subscription_bridge",
        "backend": "agy-sub",
        "default_model": "agy-sub/default",
        "label": "Antigravity CLI subscription bridge (ACP)",
    },
    "codex-sub": {
        "protocol": runtime_providers.CHAT,
        "api_base": "",
        "api_key_env": None,
        "auth": "subscription_bridge",
        "backend": "codex-sub",
        "default_model": "codex-sub/default",
        "label": "Codex CLI ChatGPT subscription bridge",
    },
    "claude-sub": {
        "protocol": runtime_providers.CHAT,
        "api_base": "",
        "api_key_env": None,
        "auth": "subscription_bridge",
        "backend": "claude-sub",
        "default_model": "claude-sub/default",
        "label": "Claude Code CLI subscription bridge",
    },
    "grok-sub": {
        "protocol": runtime_providers.CHAT,
        "api_base": "",
        "api_key_env": None,
        "auth": "subscription_bridge",
        "backend": "grok-sub",
        "default_model": "grok-sub/default",
        "label": "Grok Build CLI subscription bridge",
    },
    "cursor-sub": {
        "protocol": runtime_providers.CHAT,
        "api_base": "",
        "api_key_env": None,
        "auth": "subscription_bridge",
        "backend": "cursor-sub",
        "default_model": "cursor-sub/default",
        "label": "Cursor Agent CLI subscription bridge",
    },
    "dsh-sub": {
        "protocol": runtime_providers.CHAT,
        "api_base": "",
        "api_key_env": None,
        "auth": "subscription_bridge",
        "backend": "dsh-sub",
        "default_model": "dsh-sub/default",
        "label": "DeepSeek Harness CLI bridge",
    },
    "copilot-acp": {
        "protocol": runtime_providers.CHAT,
        "api_base": "",
        "api_key_env": None,
        "auth": "subscription_bridge",
        "backend": "copilot-acp",
        "default_model": "copilot-acp/default",
        "label": "GitHub Copilot CLI ACP bridge",
    },
}

PROVIDER_ALIASES: dict[str, str] = {
    "agy": "agy-sub",
    "antigravity": "agy-sub",
    "antigravity-acp": "agy-sub",
    "codex": "codex-sub",
    "openai-codex": "codex-sub",
    "claude": "claude-sub",
    "claude-code": "claude-sub",
    "grok": "grok-sub",
    "cursor": "cursor-sub",
    "cursor-agent": "cursor-sub",
    "dsh": "dsh-sub",
    "copilot": "copilot-acp",
}

VALID_EFFORTS: tuple[str, ...] = ("", "none", "low", "medium", "high", "xhigh", "max")
VALID_ENGINES: tuple[str, ...] = ("", "parked-mcp", "replay")


def resolve_provider_alias(name: str, *, prefer_subscription: bool = True) -> str:
    """Resolve friendly provider aliases (`agy`, `codex`, `claude`, `copilot`, etc.) to canonical preset keys."""
    key = str(name or "").strip().lower()
    if not key:
        return ""
    if prefer_subscription and key in PROVIDER_ALIASES:
        return PROVIDER_ALIASES[key]
    if key in PROVIDER_PRESETS:
        return key
    return PROVIDER_ALIASES.get(key, key)


@dataclass
class ProviderProfile:
    """Redacted provider profile record with backwards-compatible optional `effort` and `engine` fields."""

    name: str
    active: bool = False
    preset: str = ""
    protocol: str = runtime_providers.CHAT
    api_base: str = ""
    auth: str = "auto"
    backend: str = ""
    model: str = ""
    models: list[str] = field(default_factory=list)
    effort: str = ""
    engine: str = ""
    api_key_env: str = ""
    api_key_masked: str = ""
    has_api_key: bool = False
    env_present: bool = False
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "active": self.active,
            "preset": self.preset,
            "protocol": self.protocol,
            "api_base": self.api_base,
            "auth": self.auth,
            "backend": self.backend,
            "model": self.model,
            "models": list(self.models),
            "effort": self.effort,
            "engine": self.engine,
            "api_key_env": self.api_key_env,
            "api_key_masked": self.api_key_masked,
            "has_api_key": self.has_api_key,
            "env_present": self.env_present,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ProviderProfile":
        return cls(
            name=str(data.get("name") or ""),
            active=bool(data.get("active")),
            preset=str(data.get("preset") or ""),
            protocol=str(data.get("protocol") or runtime_providers.CHAT),
            api_base=str(data.get("api_base") or ""),
            auth=str(data.get("auth") or "auto"),
            backend=str(data.get("backend") or ""),
            model=str(data.get("model") or ""),
            models=[str(m) for m in (data.get("models") or [])],
            effort=str(data.get("effort") or ""),
            engine=str(data.get("engine") or ""),
            api_key_env=str(data.get("api_key_env") or ""),
            api_key_masked=str(data.get("api_key_masked") or ""),
            has_api_key=bool(data.get("has_api_key")),
            env_present=bool(data.get("env_present")),
            updated_at=float(data.get("updated_at") or 0.0),
        )

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9]+")
_ENV_CANDIDATES = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "XAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPENROUTER_API_KEY",
    "GEMINI_API_KEY",
    "DASHSCOPE_API_KEY",
    "MOONSHOT_API_KEY",
    "ZAI_API_KEY",
    "FREEHAND_API_BASE",
    "FREEHAND_API_KEY",
    "FREEHAND_MODEL",
)
_LOCAL_PROBES = (
    ("cliproxy_8317", "http://127.0.0.1:8317/v1/models"),
    ("ollama_11434", "http://127.0.0.1:11434/api/tags"),
)


class ProviderError(ValueError):
    """Raised when a provider profile operation is invalid."""


class ProviderNotFoundError(ProviderError):
    """Raised when a named provider profile does not exist."""


def mask_secret(value: str | None) -> str:
    """Return a non-reversible masked representation of an API key or token."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw) <= 8:
        return "****"
    prefix = raw[:3] if raw[:3].isalpha() or "-" in raw[:4] else ""
    if prefix:
        return f"{prefix}...{raw[-4:]}"
    return f"****{raw[-4:]}"


def _normalize_name(name: str) -> str:
    cleaned = str(name or "").strip().lower()
    if not cleaned or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", cleaned):
        raise ProviderError(f"Invalid profile name {name!r}; use letters, digits, '.', '_', or '-'.")
    return cleaned


def _profile_key_env(name: str) -> str:
    safe = _SAFE_NAME_RE.sub("_", name.upper()).strip("_") or "PROFILE"
    return f"FREEHAND_PROFILE_KEY_{safe}"


def _resolve_path(path: Path | None = None, home_root: Path | None = None) -> Path:
    if path is not None:
        return Path(path).expanduser()
    if home_root is not None:
        return Path(home_root).expanduser() / "providers.json"
    return assistant_home._resolve_home_path() / "providers.json"


def _default_data() -> dict[str, Any]:
    return {"active": "", "profiles": {}}


def _validate_effort(effort: str) -> str:
    val = str(effort or "").strip().lower()
    if val not in VALID_EFFORTS:
        choices = ", ".join(e for e in VALID_EFFORTS if e)
        raise ProviderError(f"Invalid effort {effort!r}; expected one of: {choices}.")
    return val


def _validate_engine(engine: str) -> str:
    val = str(engine or "").strip().lower()
    if val not in VALID_ENGINES:
        choices = ", ".join(e for e in VALID_ENGINES if e)
        raise ProviderError(f"Invalid engine {engine!r}; expected one of: {choices}.")
    return val


def _redact_profile(name: str, raw: dict[str, Any], active: str) -> dict[str, Any]:
    has_key = bool(raw.get("api_key"))
    key_env = str(raw.get("api_key_env") or "")
    env_present = bool(key_env and os.environ.get(key_env))
    return ProviderProfile(
        name=name,
        active=name == active,
        preset=str(raw.get("preset") or ""),
        protocol=str(raw.get("protocol") or runtime_providers.CHAT),
        api_base=str(raw.get("api_base") or ""),
        auth=str(raw.get("auth") or "auto"),
        backend=str(raw.get("backend") or ""),
        model=str(raw.get("model") or ""),
        models=list(raw.get("models") or []),
        effort=str(raw.get("effort") or ""),
        engine=str(raw.get("engine") or ""),
        api_key_env=key_env,
        api_key_masked=mask_secret(raw.get("api_key")) if has_key else "",
        has_api_key=has_key,
        env_present=env_present,
        updated_at=float(raw.get("updated_at") or 0.0),
    ).to_dict()


def _sync_key_to_auth(env_name: str, raw_key: str | None) -> None:
    if not env_name:
        return
    try:
        runtime_auth.Store().set_api_key(env_name, raw_key)
    except Exception:  # noqa: BLE001
        pass


def _normalize_bridge_model(backend: str, model: str) -> str:
    cleaned = str(model or "").strip()
    if not cleaned:
        return f"{backend}/default"
    if "/" in cleaned:
        return cleaned
    return f"{backend}/{cleaned}"


def profile_to_overrides(
    name: str,
    raw: dict[str, Any],
    *,
    model: str | None = None,
    bridge_url: str = "",
    bridge_token: str = "",
    start_bridge: bool = True,
) -> dict[str, Any]:
    """Translate a stored profile dict into FreeHand session config overrides (never exposes raw keys)."""
    proto = str(raw.get("protocol") or runtime_providers.CHAT)
    auth_mode = str(raw.get("auth") or "").strip()
    if auth_mode == "subscription_bridge":
        from freehand.assistant import sub_bridge

        backend = str(raw.get("backend") or raw.get("preset") or "").strip().lower()
        chosen_raw = str(model if model is not None else (raw.get("model") or "")).strip()
        if not backend and "/" in chosen_raw:
            backend = chosen_raw.partition("/")[0].strip().lower()
        if backend not in sub_bridge.SUBSCRIPTION_BACKENDS:
            raise ProviderError(f"Profile {name!r} has unknown subscription backend {backend!r}.")
        eff_model = _normalize_bridge_model(backend, chosen_raw)
        url, token = sub_bridge.resolve_bridge_endpoint(
            bridge_url=bridge_url,
            bridge_token=bridge_token,
            start_ephemeral=start_bridge,
        )
        # Keep the loopback bridge bearer token strictly in process memory (never written to auth.json).
        os.environ[sub_bridge.BRIDGE_TOKEN_ENV] = token
        effort = str(raw.get("effort") or "").strip().lower()
        engine = str(raw.get("engine") or "").strip().lower()
        fb: dict[str, str] = {"profile": name}
        if effort:
            fb["effort"] = effort
        if engine:
            fb["engine"] = engine
        out_bridge: dict[str, Any] = {
            "provider": runtime_providers.CHAT,
            "profile_name": name,
            "profile_auth": "subscription_bridge",
            "api_base": url,
            "model": eff_model,
            # runtime/agent.py reads `api_key_env` only when session auth is "auto" or "api_key".
            "auth": "api_key",
            "api_key_env": sub_bridge.BRIDGE_TOKEN_ENV,
            "request_extra": {"freehand_bridge": fb},
        }
        if effort:
            out_bridge["reasoning_effort"] = effort
        return out_bridge
    out: dict[str, Any] = {"provider": proto, "profile_name": name}
    api_base = str(raw.get("api_base") or "").strip()
    if api_base:
        out["api_base"] = api_base
    chosen_model = str(model if model is not None else (raw.get("model") or "")).strip()
    if chosen_model:
        out["model"] = chosen_model
    if auth_mode:
        out["auth"] = auth_mode
    effort = str(raw.get("effort") or "").strip().lower()
    if effort:
        out["reasoning_effort"] = effort
    key_env = str(raw.get("api_key_env") or "").strip()
    raw_key = str(raw.get("api_key") or "").strip()
    if raw_key:
        if not key_env:
            key_env = _profile_key_env(name)
        _sync_key_to_auth(key_env, raw_key)
    if key_env:
        out["api_key_env"] = key_env
    return out


class ProviderStore:
    """Thread-safe JSON store for named provider profiles at `~/.ray-fh/providers.json` (0600)."""

    def __init__(self, path: Path | None = None, *, home_root: Path | None = None) -> None:
        self._explicit_path = Path(path).expanduser() if path is not None else None
        self._explicit_home = Path(home_root).expanduser() if home_root is not None else None
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return _resolve_path(self._explicit_path, self._explicit_home)

    def _load(self) -> dict[str, Any]:
        target = self.path
        if not target.is_file():
            return _default_data()
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return _default_data()
        if not isinstance(raw, dict):
            return _default_data()
        profiles = raw.get("profiles") if isinstance(raw.get("profiles"), dict) else {}
        active = str(raw.get("active") or "")
        return {"active": active, "profiles": dict(profiles)}

    def _save(self, data: dict[str, Any]) -> None:
        assistant_home.atomic_write_json(self.path, data, mode=0o600)

    def add_profile(
        self,
        name: str,
        *,
        preset: str = "",
        protocol: str = "",
        api_base: str = "",
        model: str = "",
        models: list[str] | str | None = None,
        api_key: str | None = None,
        api_key_env: str = "",
        auth: str = "",
        effort: str = "",
        engine: str = "",
        activate: bool = False,
    ) -> dict[str, Any]:
        prof_name = _normalize_name(name)
        preset_key = str(preset or "").strip().lower()
        p_defaults: dict[str, Any] = {}
        if preset_key:
            if preset_key not in PROVIDER_PRESETS:
                mapped = PROVIDER_ALIASES.get(preset_key)
                if mapped and mapped in PROVIDER_PRESETS:
                    preset_key = mapped
                else:
                    choices = ", ".join(sorted(PROVIDER_PRESETS))
                    raise ProviderError(f"Unknown preset {preset!r}; expected one of: {choices}.")
            p_defaults = dict(PROVIDER_PRESETS[preset_key])
        eff_effort = _validate_effort(effort)
        eff_engine = _validate_engine(engine)

        eff_proto = str(protocol or p_defaults.get("protocol") or runtime_providers.CHAT).strip()
        if eff_proto not in runtime_providers.PROVIDERS:
            choices = ", ".join(runtime_providers.PROVIDERS)
            raise ProviderError(f"Unknown protocol {eff_proto!r}; expected one of: {choices}.")

        eff_base = str(api_base or p_defaults.get("api_base") or "").strip().rstrip("/")
        eff_model = str(model or p_defaults.get("default_model") or "").strip()
        if isinstance(models, str):
            eff_models = [m.strip() for m in models.split(",") if m.strip()]
        elif isinstance(models, list):
            eff_models = [str(m).strip() for m in models if str(m).strip()]
        else:
            eff_models = []
        if eff_model and eff_model not in eff_models:
            eff_models.insert(0, eff_model)

        clean_key = str(api_key).strip() if api_key is not None else ""
        eff_key_env = str(api_key_env or "").strip()
        if clean_key:
            eff_key_env = eff_key_env or _profile_key_env(prof_name)
        elif not eff_key_env and p_defaults.get("api_key_env"):
            eff_key_env = str(p_defaults["api_key_env"])

        eff_auth = str(auth or p_defaults.get("auth") or ("api_key" if (clean_key or eff_key_env) else "auto")).strip()
        eff_backend = str(p_defaults.get("backend") or "").strip()
        if eff_auth == "subscription_bridge":
            from freehand.assistant import sub_bridge

            if not eff_backend:
                if preset_key in sub_bridge.SUBSCRIPTION_BACKENDS:
                    eff_backend = preset_key
                elif "/" in eff_model:
                    eff_backend, _ = sub_bridge.parse_bridge_model(eff_model)
            if eff_backend not in sub_bridge.SUBSCRIPTION_BACKENDS:
                choices = ", ".join(sub_bridge.SUBSCRIPTION_BACKENDS)
                raise ProviderError(
                    f"subscription_bridge profile {prof_name!r} needs a valid backend ({choices})."
                )
            eff_proto = runtime_providers.CHAT
            eff_base = ""
            eff_key_env = ""
            clean_key = ""
            eff_model = _normalize_bridge_model(eff_backend, eff_model)
            eff_models = [_normalize_bridge_model(eff_backend, m) for m in eff_models]
            if eff_model not in eff_models:
                eff_models.insert(0, eff_model)
        elif eff_proto == runtime_providers.CHAT and not eff_base:
            raise ProviderError(f"Profile {prof_name!r} with protocol 'openai-chat' requires --base-url.")

        record: dict[str, Any] = {
            "preset": preset_key,
            "protocol": eff_proto,
            "api_base": eff_base,
            "auth": eff_auth,
            "model": eff_model,
            "models": eff_models,
            "api_key_env": eff_key_env,
            "updated_at": time.time(),
        }
        if eff_effort:
            record["effort"] = eff_effort
        if eff_engine:
            record["engine"] = eff_engine
        if eff_backend:
            record["backend"] = eff_backend
        if clean_key:
            record["api_key"] = clean_key

        with self._lock:
            data = self._load()
            prev = data["profiles"].get(prof_name)
            if isinstance(prev, dict) and prev.get("api_key") and not clean_key and not api_key_env:
                # Preserve existing literal key when updating unrelated fields.
                record["api_key"] = prev["api_key"]
                record["api_key_env"] = prev.get("api_key_env") or _profile_key_env(prof_name)
            if isinstance(prev, dict):
                if not eff_effort and prev.get("effort"):
                    record["effort"] = str(prev["effort"])
                if not eff_engine and prev.get("engine"):
                    record["engine"] = str(prev["engine"])
            data["profiles"][prof_name] = record
            if activate or not data.get("active"):
                data["active"] = prof_name
            self._save(data)
            active = str(data.get("active") or "")

        if record.get("api_key") and record.get("api_key_env"):
            _sync_key_to_auth(str(record["api_key_env"]), str(record["api_key"]))
        return _redact_profile(prof_name, record, active)

    def remove_profile(self, name: str) -> dict[str, Any]:
        prof_name = _normalize_name(name)
        with self._lock:
            data = self._load()
            removed = data["profiles"].pop(prof_name, None)
            if removed is None:
                raise ProviderNotFoundError(f"No provider profile named {prof_name!r}.")
            if data.get("active") == prof_name:
                data["active"] = ""
            self._save(data)
        if isinstance(removed, dict) and removed.get("api_key") and removed.get("api_key_env"):
            _sync_key_to_auth(str(removed["api_key_env"]), None)
        return {"removed": True, "name": prof_name}

    def get_profile(self, name: str, *, include_secret: bool = False) -> dict[str, Any]:
        prof_name = _normalize_name(name)
        with self._lock:
            data = self._load()
            raw = data["profiles"].get(prof_name)
            if not isinstance(raw, dict):
                raise ProviderNotFoundError(f"No provider profile named {prof_name!r}.")
            active = str(data.get("active") or "")
        if include_secret:
            return {"name": prof_name, "active": prof_name == active, **raw}
        return _redact_profile(prof_name, raw, active)

    def list_profiles(self) -> list[dict[str, Any]]:
        with self._lock:
            data = self._load()
            active = str(data.get("active") or "")
            profiles = data.get("profiles") or {}
            items = [
                _redact_profile(str(k), v, active)
                for k, v in sorted(profiles.items())
                if isinstance(v, dict)
            ]
        return items

    def use_profile(
        self,
        name: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        engine: str | None = None,
        bridge_url: str = "",
        bridge_token: str = "",
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Activate *name* (and optional default model/effort/engine overrides)."""
        prof_name = _normalize_name(name)
        eff_effort = _validate_effort(effort) if effort is not None else None
        eff_engine = _validate_engine(engine) if engine is not None else None
        with self._lock:
            data = self._load()
            raw = data["profiles"].get(prof_name)
            if not isinstance(raw, dict):
                raise ProviderNotFoundError(f"No provider profile named {prof_name!r}.")
            mutated = False
            if model is not None and str(model).strip():
                chosen = str(model).strip()
                if str(raw.get("auth") or "") == "subscription_bridge":
                    backend = str(raw.get("backend") or raw.get("preset") or "").strip().lower()
                    if backend:
                        chosen = _normalize_bridge_model(backend, chosen)
                raw = dict(raw)
                raw["model"] = chosen
                models = list(raw.get("models") or [])
                if chosen not in models:
                    models.insert(0, chosen)
                raw["models"] = models
                mutated = True
            if eff_effort is not None:
                raw = dict(raw)
                if eff_effort:
                    raw["effort"] = eff_effort
                else:
                    raw.pop("effort", None)
                mutated = True
            if eff_engine is not None:
                raw = dict(raw)
                if eff_engine:
                    raw["engine"] = eff_engine
                else:
                    raw.pop("engine", None)
                mutated = True
            if mutated:
                raw["updated_at"] = time.time()
                data["profiles"][prof_name] = raw
            data["active"] = prof_name
            self._save(data)
        overrides = profile_to_overrides(
            prof_name,
            raw,
            model=raw.get("model") if model is not None and str(model).strip() else model,
            bridge_url=bridge_url,
            bridge_token=bridge_token,
        )
        return _redact_profile(prof_name, raw, prof_name), overrides

    def readonly_summary(self) -> dict[str, Any]:
        return readonly_summary(self.path)


def readonly_summary(path: Path | None = None, *, home_root: Path | None = None) -> dict[str, Any]:
    """Strictly read-only summary of providers.json (never creates files or exposes secrets)."""
    target = _resolve_path(path, home_root)
    if not target.is_file():
        return {"exists": False, "path": str(target), "active": "", "count": 0, "profiles": []}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"exists": False, "path": str(target), "active": "", "count": 0, "profiles": []}
    if not isinstance(raw, dict):
        return {"exists": False, "path": str(target), "active": "", "count": 0, "profiles": []}
    active = str(raw.get("active") or "")
    profiles_raw = raw.get("profiles") if isinstance(raw.get("profiles"), dict) else {}
    profiles = [
        _redact_profile(str(k), v, active)
        for k, v in sorted(profiles_raw.items())
        if isinstance(v, dict)
    ]
    return {
        "exists": True,
        "path": str(target),
        "active": active,
        "count": len(profiles),
        "profiles": profiles,
    }


def active_profile_overrides(
    home_root: Path | None = None,
    *,
    bridge_url: str = "",
    bridge_token: str = "",
) -> dict[str, Any]:
    """Read-only lookup of the active profile's session overrides (returns {} if absent)."""
    target = _resolve_path(home_root=home_root)
    if not target.is_file():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    active = str(raw.get("active") or "").strip()
    profiles = raw.get("profiles") if isinstance(raw.get("profiles"), dict) else {}
    prof = profiles.get(active)
    if not active or not isinstance(prof, dict):
        return {}
    return profile_to_overrides(active, prof, bridge_url=bridge_url, bridge_token=bridge_token)


def _probe_loopback(url: str, *, timeout: float = 0.5) -> dict[str, Any]:
    req = urllib.request.Request(url, method="GET")
    try:
        with net.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            return {"reachable": 200 <= status < 500, "status": status}
    except urllib.error.HTTPError as exc:
        return {"reachable": True, "status": int(exc.code)}
    except Exception:  # noqa: BLE001
        return {"reachable": False, "status": 0}


def detect_host_providers(home_root: Path | None = None, *, probe_local: bool = True) -> dict[str, Any]:
    """Read-only discovery of sanctioned FreeHand OAuth, coding-tool CLIs, env vars, and local proxies."""
    home = Path.home()
    native: dict[str, Any] = {
        "chatgpt_oauth": False,
        "copilot_oauth": False,
        "saved_api_key_names": [],
    }
    try:
        store = runtime_auth.Store()
        native["chatgpt_oauth"] = bool(store.has_login())
        native["saved_api_key_names"] = sorted(store.api_keys().keys())
    except Exception:  # noqa: BLE001
        pass
    try:
        from freehand.runtime import copilot
        native["copilot_oauth"] = bool(copilot.available() and copilot.ready())
    except Exception:  # noqa: BLE001
        pass

    coding_tools: dict[str, Any] = {}
    codex_auth = home / ".codex" / "auth.json"
    coding_tools["codex"] = {
        "cli": bool(shutil.which("codex")),
        "auth_file_present": codex_auth.is_file(),
    }
    claude_settings = home / ".claude" / "settings.json"
    claude_env_names: list[str] = []
    if claude_settings.is_file():
        data = assistant_home._read_json(claude_settings)
        env_map = data.get("env")
        if isinstance(env_map, dict):
            claude_env_names = sorted(str(k) for k in env_map.keys())
    coding_tools["claude"] = {
        "cli": bool(shutil.which("claude")),
        "settings_present": claude_settings.is_file(),
        "env_keys": claude_env_names,
    }
    for tool in ("agy", "grok", "copilot", "cursor-agent", "dsh", "ollama"):
        coding_tools[tool] = {"cli": bool(shutil.which(tool))}

    readiness: dict[str, Any] = {
        "codex_chatgpt_logged_in": False,
        "agy_models_available": 0,
        "grok_authenticated": False,
        "claude_cli": bool(coding_tools["claude"]["cli"]),
        "copilot_acp_cli": bool(coding_tools["copilot"]["cli"]),
        "cursor_agent_cli": bool(coding_tools["cursor-agent"]["cli"]),
        "dsh_cli": bool(coding_tools["dsh"]["cli"]),
    }
    if probe_local:
        from freehand.assistant import sub_bridge

        if coding_tools["codex"]["cli"]:
            c_info = sub_bridge.check_codex_auth(timeout=4.0)
            coding_tools["codex"]["chatgpt_logged_in"] = bool(c_info.get("chatgpt_logged_in"))
            readiness["codex_chatgpt_logged_in"] = bool(c_info.get("chatgpt_logged_in"))
        if coding_tools["agy"]["cli"]:
            a_info = sub_bridge.discover_agy_models(timeout=4.0, use_cache=True)
            models = list(a_info.get("models") or [])
            coding_tools["agy"]["models_available"] = len(models)
            coding_tools["agy"]["models_sample"] = models[:8]
            readiness["agy_models_available"] = len(models)
        if coding_tools["grok"]["cli"]:
            g_info = sub_bridge.probe_grok_auth(timeout=4.0)
            coding_tools["grok"]["authenticated"] = bool(g_info.get("authenticated"))
            readiness["grok_authenticated"] = bool(g_info.get("authenticated"))

    env_vars_present = [name for name in _ENV_CANDIDATES if os.environ.get(name)]
    local_endpoints: dict[str, Any] = {}
    if probe_local:
        for label, url in _LOCAL_PROBES:
            local_endpoints[label] = {"url": url, **_probe_loopback(url, timeout=0.5)}
    return {
        "native_auth": native,
        "coding_tools": coding_tools,
        "subscription_readiness": readiness,
        "env_vars_present": env_vars_present,
        "local_endpoints": local_endpoints,
        "configured_profiles": readonly_summary(home_root=home_root),
    }


def _resolve_profile_secret(name: str, raw: dict[str, Any]) -> str:
    if raw.get("api_key"):
        return str(raw["api_key"]).strip()
    env_name = str(raw.get("api_key_env") or "").strip()
    if env_name:
        val = runtime_providers.api_key(env_name)
        if val:
            return val
    return ""


def test_profile(
    name: str,
    *,
    model: str | None = None,
    home_root: Path | None = None,
    timeout: float = 15.0,
    opener: Any = None,
) -> dict[str, Any]:
    """Run a lightweight connectivity check against *name* without printing secrets."""
    store = ProviderStore(home_root=home_root)
    raw = store.get_profile(name, include_secret=True)
    proto = str(raw.get("protocol") or runtime_providers.CHAT)
    api_base = str(raw.get("api_base") or "").rstrip("/")
    chosen_model = str(model or raw.get("model") or "").strip()
    token = _resolve_profile_secret(raw["name"], raw)
    t0 = time.monotonic()

    if str(raw.get("auth") or "") == "subscription_bridge":
        from freehand.assistant import sub_bridge

        backend = str(raw.get("backend") or raw.get("preset") or "").strip().lower()
        target_model = chosen_model or f"{backend}/default"
        return sub_bridge.test_subscription_backend(
            backend,
            model=target_model,
            profile=raw["name"],
            timeout=timeout,
        )

    if proto == runtime_providers.COPILOT:
        from freehand.runtime import copilot
        ok = bool(copilot.available() and copilot.ready())
        return {
            "ok": ok,
            "profile": raw["name"],
            "protocol": proto,
            "model": chosen_model or "auto",
            "http_status": 200 if ok else 0,
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "models_sample": [],
            "error": "" if ok else "GitHub Copilot SDK unavailable or not signed in.",
        }

    if not api_base:
        if proto == runtime_providers.ANTHROPIC:
            api_base = "https://api.anthropic.com"
        else:
            api_base = "https://api.openai.com/v1"

    def _do_open(req: urllib.request.Request) -> tuple[int, str]:
        if opener is not None:
            with opener(req, timeout=timeout) as resp:
                return int(getattr(resp, "status", 200)), resp.read().decode("utf-8", errors="replace")
        with net.urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)), resp.read().decode("utf-8", errors="replace")

    if proto == runtime_providers.ANTHROPIC:
        url = f"{api_base}/v1/models" if not api_base.endswith("/v1") else f"{api_base}/models"
        headers = {"anthropic-version": "2023-06-01"}
        if token:
            headers["x-api-key"] = token
    else:
        url = f"{api_base}/models"
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"

    try:
        status, text = _do_open(urllib.request.Request(url, method="GET", headers=headers))
        models_sample: list[str] = []
        try:
            parsed = json.loads(text or "{}")
            items = parsed.get("data") or parsed.get("models") or []
            if isinstance(items, list):
                for item in items[:10]:
                    if isinstance(item, dict) and (item.get("id") or item.get("slug")):
                        models_sample.append(str(item.get("id") or item.get("slug")))
        except ValueError:
            pass
        return {
            "ok": 200 <= status < 300,
            "profile": raw["name"],
            "protocol": proto,
            "model": chosen_model,
            "http_status": status,
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "models_sample": models_sample,
            "error": "",
        }
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 405, 501) and proto == runtime_providers.CHAT and chosen_model:
            chat_url = f"{api_base}/chat/completions"
            body = json.dumps({
                "model": chosen_model,
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 1,
            }).encode("utf-8")
            hdrs = {"Content-Type": "application/json", **headers}
            try:
                status, _text = _do_open(urllib.request.Request(chat_url, data=body, method="POST", headers=hdrs))
                return {
                    "ok": 200 <= status < 300,
                    "profile": raw["name"],
                    "protocol": proto,
                    "model": chosen_model,
                    "http_status": status,
                    "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
                    "models_sample": [],
                    "error": "",
                }
            except urllib.error.HTTPError as exc2:
                return {
                    "ok": False,
                    "profile": raw["name"],
                    "protocol": proto,
                    "model": chosen_model,
                    "http_status": int(exc2.code),
                    "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
                    "models_sample": [],
                    "error": f"HTTP {exc2.code}",
                }
            except Exception as exc2:  # noqa: BLE001
                return {
                    "ok": False,
                    "profile": raw["name"],
                    "protocol": proto,
                    "model": chosen_model,
                    "http_status": 0,
                    "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
                    "models_sample": [],
                    "error": f"{type(exc2).__name__}: {exc2}",
                }
        return {
            "ok": False,
            "profile": raw["name"],
            "protocol": proto,
            "model": chosen_model,
            "http_status": int(exc.code),
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "models_sample": [],
            "error": f"HTTP {exc.code}",
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "profile": raw["name"],
            "protocol": proto,
            "model": chosen_model,
            "http_status": 0,
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "models_sample": [],
            "error": f"{type(exc).__name__}: {exc}",
        }
