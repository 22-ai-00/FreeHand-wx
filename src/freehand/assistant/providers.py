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
from pathlib import Path
from typing import Any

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
}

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


def _redact_profile(name: str, raw: dict[str, Any], active: str) -> dict[str, Any]:
    has_key = bool(raw.get("api_key"))
    key_env = str(raw.get("api_key_env") or "")
    env_present = bool(key_env and os.environ.get(key_env))
    return {
        "name": name,
        "active": name == active,
        "preset": str(raw.get("preset") or ""),
        "protocol": str(raw.get("protocol") or runtime_providers.CHAT),
        "api_base": str(raw.get("api_base") or ""),
        "auth": str(raw.get("auth") or "auto"),
        "model": str(raw.get("model") or ""),
        "models": list(raw.get("models") or []),
        "api_key_env": key_env,
        "api_key_masked": mask_secret(raw.get("api_key")) if has_key else "",
        "has_api_key": has_key,
        "env_present": env_present,
        "updated_at": float(raw.get("updated_at") or 0.0),
    }


def _sync_key_to_auth(env_name: str, raw_key: str | None) -> None:
    if not env_name:
        return
    try:
        runtime_auth.Store().set_api_key(env_name, raw_key)
    except Exception:  # noqa: BLE001
        pass


def profile_to_overrides(name: str, raw: dict[str, Any], *, model: str | None = None) -> dict[str, Any]:
    """Translate a stored profile dict into FreeHand session config overrides (never exposes raw keys)."""
    proto = str(raw.get("protocol") or runtime_providers.CHAT)
    out: dict[str, Any] = {"provider": proto, "profile_name": name}
    api_base = str(raw.get("api_base") or "").strip()
    if api_base:
        out["api_base"] = api_base
    chosen_model = str(model if model is not None else (raw.get("model") or "")).strip()
    if chosen_model:
        out["model"] = chosen_model
    auth_mode = str(raw.get("auth") or "").strip()
    if auth_mode:
        out["auth"] = auth_mode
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
        activate: bool = False,
    ) -> dict[str, Any]:
        prof_name = _normalize_name(name)
        preset_key = str(preset or "").strip().lower()
        p_defaults: dict[str, Any] = {}
        if preset_key:
            if preset_key not in PROVIDER_PRESETS:
                choices = ", ".join(sorted(PROVIDER_PRESETS))
                raise ProviderError(f"Unknown preset {preset!r}; expected one of: {choices}.")
            p_defaults = dict(PROVIDER_PRESETS[preset_key])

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
        if eff_proto == runtime_providers.CHAT and not eff_base:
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
        if clean_key:
            record["api_key"] = clean_key

        with self._lock:
            data = self._load()
            prev = data["profiles"].get(prof_name)
            if isinstance(prev, dict) and prev.get("api_key") and not clean_key and not api_key_env:
                # Preserve existing literal key when updating unrelated fields.
                record["api_key"] = prev["api_key"]
                record["api_key_env"] = prev.get("api_key_env") or _profile_key_env(prof_name)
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

    def use_profile(self, name: str, *, model: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        """Activate *name* (and optional default model override); returns (redacted_profile, session_overrides)."""
        prof_name = _normalize_name(name)
        with self._lock:
            data = self._load()
            raw = data["profiles"].get(prof_name)
            if not isinstance(raw, dict):
                raise ProviderNotFoundError(f"No provider profile named {prof_name!r}.")
            if model is not None and str(model).strip():
                chosen = str(model).strip()
                raw = dict(raw)
                raw["model"] = chosen
                models = list(raw.get("models") or [])
                if chosen not in models:
                    models.insert(0, chosen)
                raw["models"] = models
                raw["updated_at"] = time.time()
                data["profiles"][prof_name] = raw
            data["active"] = prof_name
            self._save(data)
        overrides = profile_to_overrides(prof_name, raw, model=model)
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


def active_profile_overrides(home_root: Path | None = None) -> dict[str, Any]:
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
    return profile_to_overrides(active, prof)


def _probe_loopback(url: str, *, timeout: float = 0.5) -> dict[str, Any]:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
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
    for tool in ("agy", "dsh", "ollama"):
        coding_tools[tool] = {"cli": bool(shutil.which(tool))}

    env_vars_present = [name for name in _ENV_CANDIDATES if os.environ.get(name)]
    local_endpoints: dict[str, Any] = {}
    if probe_local:
        for label, url in _LOCAL_PROBES:
            local_endpoints[label] = {"url": url, **_probe_loopback(url, timeout=0.5)}
    return {
        "native_auth": native,
        "coding_tools": coding_tools,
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
        with urllib.request.urlopen(req, timeout=timeout) as resp:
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
