"""Hermes-style interactive authentication, model picker, and setup wizards for FreeHand-wx.

Pure Python stdlib only. Persists profiles in `0600` `~/.ray-fh/providers.json` and channels in
`0600` `~/.ray-fh/channels.json`, redacts emails and credentials from all status/JSON/log outputs,
and hot-switches the running Hub daemon when online.
"""
from __future__ import annotations

import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from freehand import net
from freehand.assistant import i18n
from freehand.assistant import providers as asst_providers
from freehand.assistant import sub_bridge
from freehand.runtime import auth as runtime_auth
from freehand.runtime import providers as runtime_providers

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_SECRET_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{8,}\b"),
    re.compile(r"\bxox[abp]-[A-Za-z0-9-]{8,}\b"),
    re.compile(r"\bxapp-[A-Za-z0-9-]{8,}\b"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
)

_SUBSCRIPTION_META: tuple[dict[str, str], ...] = (
    {"id": "agy-sub", "label": "Antigravity CLI (ACP)", "binary": "agy"},
    {"id": "codex-sub", "label": "Codex CLI (ChatGPT sub)", "binary": "codex"},
    {"id": "claude-sub", "label": "Claude Code CLI", "binary": "claude"},
    {"id": "grok-sub", "label": "Grok Build CLI", "binary": "grok"},
    {"id": "copilot-acp", "label": "GitHub Copilot CLI (ACP)", "binary": "copilot"},
    {"id": "cursor-sub", "label": "Cursor Agent CLI", "binary": "cursor-agent"},
    {"id": "dsh-sub", "label": "DeepSeek Harness CLI", "binary": "dsh"},
)

_API_KEY_META: tuple[dict[str, str], ...] = (
    {"id": "chatgpt", "label": "ChatGPT / Codex OAuth", "env": ""},
    {"id": "openai", "label": "OpenAI API", "env": "OPENAI_API_KEY"},
    {"id": "anthropic", "label": "Anthropic API", "env": "ANTHROPIC_API_KEY"},
    {"id": "deepseek", "label": "DeepSeek API", "env": "DEEPSEEK_API_KEY"},
    {"id": "openrouter", "label": "OpenRouter API", "env": "OPENROUTER_API_KEY"},
    {"id": "xai", "label": "xAI Grok API", "env": "XAI_API_KEY"},
    {"id": "ollama", "label": "Ollama (local)", "env": ""},
)

_SUB_IDS = {item["id"] for item in _SUBSCRIPTION_META}
_DEFAULT_THOUGHT_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh")
_ENGINE_CHOICES: tuple[str, ...] = ("parked-mcp", "replay")
_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CUSTOM_PROTOCOLS: tuple[str, ...] = (
    runtime_providers.CHAT,
    runtime_providers.RESPONSES,
    runtime_providers.ANTHROPIC,
)

_CHANNEL_TEMPLATES: dict[str, tuple[tuple[str, str, bool], ...]] = {
    "feishu": (
        ("app_id", "FEISHU_APP_ID", False),
        ("app_secret", "FEISHU_APP_SECRET", True),
        ("domain", "FEISHU_DOMAIN", False),
    ),
    "telegram": (("bot_token", "TELEGRAM_BOT_TOKEN", True),),
    "discord": (("bot_token", "DISCORD_BOT_TOKEN", True),),
    "slack": (
        ("app_token", "SLACK_APP_TOKEN", True),
        ("bot_token", "SLACK_BOT_TOKEN", True),
    ),
    "dingtalk": (
        ("client_id", "DINGTALK_CLIENT_ID", False),
        ("client_secret", "DINGTALK_CLIENT_SECRET", True),
    ),
    "email": (
        ("imap_host", "EMAIL_IMAP_HOST", False),
        ("smtp_host", "EMAIL_SMTP_HOST", False),
        ("address", "EMAIL_ADDRESS", False),
        ("password", "EMAIL_PASSWORD", True),
    ),
}


def redact_detail(text: str) -> str:
    """Strip email addresses and token-like substrings before storing, printing JSON, or replying in chat."""
    cleaned = " ".join(str(text or "").split())
    cleaned = asst_providers.redact_error_text(cleaned, limit=220)
    cleaned = _EMAIL_RE.sub("<redacted>", cleaned)
    for pat in _SECRET_RES:
        cleaned = pat.sub("<redacted>", cleaned)
    return cleaned[:220]


def _default_output(line: str) -> None:
    print(line, flush=True)


def _default_input(prompt: str) -> str:
    try:
        return input(prompt)
    except EOFError:
        return ""


def _default_secret(prompt: str) -> str:
    if sys.stdin.isatty():
        try:
            return getpass.getpass(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            return ""
    return sys.stdin.readline().strip()


def _default_runner(argv: list[str], env: dict[str, str]) -> int:
    proc = subprocess.run(argv, env=env, check=False)
    return int(proc.returncode)


def _run_quiet(argv: list[str], *, timeout: float = 5.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv,
            env=sub_bridge.build_clean_env(loopback_no_proxy=True),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1.0, float(timeout)),
            check=False,
        )
        return int(proc.returncode), proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, "", str(exc)


def _profile_map(home_root: Path | None) -> tuple[str, dict[str, dict[str, Any]]]:
    summary = asst_providers.readonly_summary(home_root=home_root)
    active = str(summary.get("active") or "")
    by_preset: dict[str, dict[str, Any]] = {}
    for prof in summary.get("profiles") or []:
        key = str(prof.get("backend") or prof.get("preset") or prof.get("name") or "").lower()
        if prof.get("active") or key not in by_preset:
            by_preset[key] = prof
        by_preset[str(prof.get("name") or "").lower()] = prof
    return active, by_preset


def _check_subscription_status(
    meta: dict[str, str],
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    pid = meta["id"]
    binary = meta["binary"]
    exe = shutil.which(binary)
    if pid == "copilot-acp":
        try:
            cmd = sub_bridge.resolve_copilot_acp_command()
            exe = cmd[0]
        except sub_bridge.BridgeError:
            cmd = []
        if not exe:
            return {
                "id": pid,
                "label": meta["label"],
                "kind": "subscription",
                "installed": False,
                "authenticated": False,
                "badge": "✗",
                "status": "missing",
                "detail": f"`{binary}` not found on PATH",
            }
        probe = sub_bridge.probe_copilot_acp_support(cmd, timeout=min(timeout, 4.0))
        gh_exe = shutil.which("gh")
        authed = False
        detail = str(probe.get("detail") or "")
        rc, out, err = _run_quiet([exe, "auth", "status"], timeout=min(timeout, 4.0))
        if rc == 0 and not sub_bridge._AUTH_HINT_RE.search(f"{out}\n{err}"):
            authed = True
            detail = f"{detail}; signed in" if detail else "signed in"
        elif gh_exe:
            rc2, out2, err2 = _run_quiet([gh_exe, "auth", "status"], timeout=min(timeout, 4.0))
            if rc2 == 0:
                authed = True
                detail = f"{detail}; gh authenticated" if detail else "gh authenticated"
            else:
                detail = redact_detail(out2 or err2 or detail or "login required")
        return {
            "id": pid,
            "label": meta["label"],
            "kind": "subscription",
            "installed": True,
            "authenticated": authed and bool(probe.get("supported")),
            "acp_supported": bool(probe.get("supported")),
            "badge": "✓" if (authed and probe.get("supported")) else "○",
            "status": "ready" if (authed and probe.get("supported")) else "needs_login",
            "detail": redact_detail(detail),
        }

    if not exe:
        return {
            "id": pid,
            "label": meta["label"],
            "kind": "subscription",
            "installed": False,
            "authenticated": False,
            "badge": "✗",
            "status": "missing",
            "detail": f"`{binary}` not found on PATH",
        }

    if pid == "agy-sub":
        rc, out, err = _run_quiet([exe, "login", "--status"], timeout=timeout)
        authed = rc == 0
        detail = "Google OAuth signed in" if authed else (err or out or "Not signed in")
    elif pid == "codex-sub":
        info = sub_bridge.check_codex_auth(timeout=timeout, binary=exe)
        authed = bool(info.get("chatgpt_logged_in"))
        detail = str(info.get("detail") or ("Logged in using ChatGPT" if authed else "Not signed in"))
    elif pid == "claude-sub":
        rc, out, err = _run_quiet([exe, "auth", "status", "--json"], timeout=timeout)
        authed = rc == 0
        detail = "Claude CLI signed in" if authed else (err or out or "Not signed in")
    elif pid == "grok-sub":
        info = sub_bridge.probe_grok_auth(timeout=timeout, binary=exe)
        authed = bool(info.get("authenticated"))
        detail = "Grok CLI authenticated" if authed else str(info.get("detail") or "Not signed in")
    elif pid == "cursor-sub":
        rc, out, err = _run_quiet([exe, "status"], timeout=timeout)
        combined = f"{out}\n{err}"
        authed = rc == 0 and not sub_bridge._AUTH_HINT_RE.search(combined)
        detail = "Cursor CLI signed in" if authed else (combined or "Not signed in")
    else:  # dsh-sub
        rc, out, err = _run_quiet([exe, "--version"], timeout=timeout)
        authed = rc == 0
        detail = (out or err or "dsh ready").strip()

    return {
        "id": pid,
        "label": meta["label"],
        "kind": "subscription",
        "installed": True,
        "authenticated": authed,
        "badge": "✓" if authed else "○",
        "status": "ready" if authed else "needs_login",
        "detail": redact_detail(detail),
    }


def _check_api_status(
    meta: dict[str, str],
    prof: dict[str, Any] | None,
) -> dict[str, Any]:
    pid = meta["id"]
    env_name = meta.get("env") or ""
    if pid == "chatgpt":
        has_login = False
        try:
            has_login = bool(runtime_auth.Store().has_login())
        except Exception:  # noqa: BLE001
            pass
        return {
            "id": pid,
            "label": meta["label"],
            "kind": "oauth",
            "installed": True,
            "authenticated": has_login,
            "badge": "✓" if has_login else "○",
            "status": "ready" if has_login else "needs_login",
            "detail": "ChatGPT OAuth token present" if has_login else "Run `freehand login chatgpt`",
        }
    if pid == "ollama":
        installed = bool(shutil.which("ollama"))
        return {
            "id": pid,
            "label": meta["label"],
            "kind": "local",
            "installed": installed,
            "authenticated": installed,
            "badge": "·" if installed else "✗",
            "status": "local" if installed else "missing",
            "detail": "Local endpoint http://127.0.0.1:11434/v1" if installed else "`ollama` not found on PATH",
        }
    env_set = bool(env_name and os.environ.get(env_name))
    saved_key = False
    try:
        saved_key = bool(env_name and env_name in runtime_auth.Store().api_keys())
    except Exception:  # noqa: BLE001
        pass
    prof_key = bool(prof and (prof.get("has_api_key") or prof.get("env_present")))
    configured = env_set or saved_key or prof_key
    if env_set:
        detail = f"env:{env_name}"
    elif saved_key:
        detail = f"saved:{env_name}"
    elif prof and prof.get("api_key_masked"):
        detail = f"profile:{prof['api_key_masked']}"
    else:
        detail = f"Needs {env_name}" if env_name else "Needs API key"
    return {
        "id": pid,
        "label": meta["label"],
        "kind": "api_key",
        "installed": True,
        "authenticated": configured,
        "badge": "·",
        "status": "configured" if configured else "unconfigured",
        "detail": redact_detail(detail),
    }


def get_auth_status(
    provider: str | None = None,
    *,
    home_root: Path | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Return safe, redacted login status across subscription CLIs and configured API-key providers."""
    active_name, by_key = _profile_map(home_root)
    target = asst_providers.resolve_provider_alias(provider, prefer_subscription=True) if provider else ""
    entries: list[dict[str, Any]] = []

    for meta in _SUBSCRIPTION_META:
        if target and meta["id"] != target:
            continue
        item = _check_subscription_status(meta, timeout=timeout)
        prof = by_key.get(meta["id"])
        if prof:
            item["profile"] = prof["name"]
            item["active"] = bool(prof.get("active"))
            item["model"] = str(prof.get("model") or "")
            item["effort"] = str(prof.get("effort") or "")
            item["engine"] = str(prof.get("engine") or "")
        else:
            item["active"] = False
        entries.append(item)

    for meta in _API_KEY_META:
        if target and meta["id"] != target and not (
            provider and provider.strip().lower() == meta["id"]
        ):
            continue
        prof = by_key.get(meta["id"])
        item = _check_api_status(meta, prof)
        if prof:
            item["profile"] = prof["name"]
            item["active"] = bool(prof.get("active"))
            item["model"] = str(prof.get("model") or "")
            item["effort"] = str(prof.get("effort") or "")
            item["engine"] = str(prof.get("engine") or "")
        else:
            item["active"] = False
        entries.append(item)

    if not entries and target:
        prof = by_key.get(target) or by_key.get((provider or "").strip().lower())
        if prof:
            entries.append({
                "id": prof["name"],
                "label": f"Custom profile ({prof.get('protocol')})",
                "kind": "profile",
                "installed": True,
                "authenticated": bool(prof.get("has_api_key") or prof.get("env_present")),
                "badge": "·",
                "status": "configured" if (prof.get("has_api_key") or prof.get("env_present")) else "unconfigured",
                "detail": redact_detail(prof.get("api_key_masked") or prof.get("api_base") or prof.get("auth") or ""),
                "profile": prof["name"],
                "active": bool(prof.get("active")),
                "model": str(prof.get("model") or ""),
                "effort": str(prof.get("effort") or ""),
                "engine": str(prof.get("engine") or ""),
            })
        else:
            return {
                "ok": False,
                "active_profile": active_name,
                "providers": [],
                "error": f"Unknown provider {provider!r}.",
            }

    return {"ok": True, "active_profile": active_name, "providers": entries}


def format_auth_status(
    status_data: dict[str, Any],
    *,
    use_color: bool = False,
    markdown: bool = False,
    lang: str | None = None,
    home_root: Path | None = None,
) -> str:
    """Format `get_auth_status()` output cleanly for TTY CLI or gateway `/auth`."""
    eff = lang if lang in i18n.SUPPORTED_LANGUAGES else i18n.resolve_language(home_root)
    entries = status_data.get("providers") or []
    active = status_data.get("active_profile") or i18n.tr("无", "none", lang=eff)
    if not entries:
        return str(status_data.get("error") or i18n.tr("未找到任何模型服务商。", "No providers found.", lang=eff))
    header = (
        i18n.tr(f"认证状态（当前配置：`{active}`）：", f"Auth status (active profile: `{active}`):", lang=eff)
        if markdown
        else i18n.tr(f"认证状态（当前配置：{active}）：", f"Auth status (active profile: {active}):", lang=eff)
    )
    lines = [header]
    for item in entries:
        badge = item.get("badge") or "·"
        if use_color and not markdown:
            if badge == "✓":
                badge = f"\033[32m{badge}\033[0m"
            elif badge == "○":
                badge = f"\033[33m{badge}\033[0m"
            elif badge == "✗":
                badge = f"\033[31m{badge}\033[0m"
        mark = " *" if item.get("active") else ""
        pid = f"`{item['id']}`" if markdown else f"{item['id']:<12}"
        extras: list[str] = []
        if item.get("model"):
            extras.append(f"model={item['model']}")
        if item.get("effort"):
            extras.append(f"effort={item['effort']}")
        if item.get("engine"):
            extras.append(f"engine={item['engine']}")
        meta_tail = f" [{', '.join(extras)}]" if extras else ""
        detail = f" — {item['detail']}" if item.get("detail") else ""
        prefix = "- " if markdown else "  "
        lines.append(f"{prefix}{badge} {pid}{mark}{meta_tail}{detail}")
    return "\n".join(lines)


def discover_provider_models(
    provider_id: str,
    *,
    force_refresh: bool = False,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Discover selectable models (and `thought_level` options for `agy-sub`)."""
    canon = asst_providers.resolve_provider_alias(provider_id, prefer_subscription=True)
    if canon == "agy-sub":
        cat = sub_bridge.probe_agy_acp_catalog(timeout=timeout, force_refresh=force_refresh)
        base_opts = [o["value"] for o in ((cat.get("config_options") or {}).get("model") or []) if o.get("value")]
        level_opts = [
            o["value"] for o in ((cat.get("config_options") or {}).get("thought_level") or []) if o.get("value")
        ]
        models = base_opts or list(cat.get("models") or [])
        return {
            "ok": bool(cat.get("ok")),
            "provider": canon,
            "source": str(cat.get("source") or "acp"),
            "supports_http_mcp": bool(cat.get("supports_http_mcp")),
            "models": models,
            "available_models": list(cat.get("available_models") or []),
            "thought_levels": level_opts or list(_DEFAULT_THOUGHT_LEVELS),
            "engines": list(_ENGINE_CHOICES),
            "error": str(cat.get("error") or ""),
        }
    if canon == "copilot-acp":
        probe = sub_bridge.probe_copilot_acp_support(timeout=min(timeout, 5.0))
        return {
            "ok": bool(probe.get("supported")),
            "provider": canon,
            "source": "acp_probe",
            "supports_http_mcp": False,
            "models": ["default"],
            "available_models": [{"modelId": "default", "name": "Copilot default"}],
            "thought_levels": [],
            "engines": ["replay"],
            "error": "" if probe.get("supported") else str(probe.get("detail") or ""),
        }
    if canon in _SUB_IDS:
        return {
            "ok": True,
            "provider": canon,
            "source": "default",
            "supports_http_mcp": False,
            "models": ["default"],
            "available_models": [{"modelId": "default", "name": f"{canon} default"}],
            "thought_levels": [],
            "engines": ["replay"],
            "error": "",
        }
    preset = asst_providers.PROVIDER_PRESETS.get(provider_id.strip().lower()) or asst_providers.PROVIDER_PRESETS.get(
        canon
    )
    default_model = str((preset or {}).get("default_model") or "")
    models = [default_model] if default_model else []
    return {
        "ok": True,
        "provider": canon,
        "source": "preset",
        "supports_http_mcp": False,
        "models": models,
        "available_models": [{"modelId": m, "name": m} for m in models],
        "thought_levels": [],
        "engines": [],
        "error": "",
    }


def _hot_switch_hub(
    profile_name: str,
    *,
    model: str = "",
    effort: str | None = None,
    engine: str | None = None,
) -> dict[str, Any] | None:
    try:
        from freehand.attach import discover_hub

        payload: dict[str, Any] = {"name": profile_name}
        if model:
            payload["model"] = model
        if effort is not None:
            payload["effort"] = effort
        if engine is not None:
            payload["engine"] = engine
        return discover_hub().request("/api/assistant/providers/use", payload)
    except Exception:  # noqa: BLE001
        return None


def _prompt_choice(
    title: str,
    items: list[tuple[str, str]],
    *,
    default_idx: int = 0,
    allow_custom: bool = False,
    custom_label: str | None = None,
    lang: str | None = None,
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
) -> str:
    eff = lang if lang in i18n.SUPPORTED_LANGUAGES else i18n.resolve_language()
    output_fn(title)
    default_mark = i18n.tr(" [默认]", " [default]", lang=eff)
    for idx, (val, label) in enumerate(items, 1):
        suffix = f"  ({label})" if label and label != val else ""
        mark = default_mark if (idx - 1) == default_idx else ""
        output_fn(f"  {idx}. {val}{suffix}{mark}")
    if allow_custom:
        c_label = custom_label if custom_label is not None else i18n.tr(
            "输入自定义模型名",
            "Enter custom model name",
            lang=eff,
        )
        output_fn(f"  {len(items) + 1}. {c_label}")
    default_num = default_idx + 1 if items else 1
    total = len(items) + (1 if allow_custom else 0)
    raw = input_fn(
        i18n.tr(
            f"请选择 [1-{total}]（回车默认 {default_num}）: ",
            f"Select [1-{total}] (Enter={default_num}): ",
            lang=eff,
        )
    ).strip()
    if not raw:
        return items[default_idx][0] if items else ""
    if raw.isdigit():
        pick = int(raw)
        if 1 <= pick <= len(items):
            return items[pick - 1][0]
        if allow_custom and pick == len(items) + 1:
            return input_fn(i18n.tr("输入自定义值: ", "Custom value: ", lang=eff)).strip()
    return raw


def _default_profile_name(canon: str) -> str:
    return canon.replace("/", "-")


def _validate_base_url(raw: str) -> str:
    cleaned = str(raw or "").strip().rstrip("/")
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return ""
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        return ""
    return cleaned


def _parse_api_key_input(raw: str, *, lang: str) -> tuple[str | None, str, str]:
    """Parse user key input into `(literal_key, api_key_env, error_msg)`."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        return None, "", ""
    if cleaned.lower().startswith("env:"):
        var_name = cleaned[4:].strip()
        if not _ENV_VAR_RE.fullmatch(var_name):
            return (
                None,
                "",
                i18n.tr(
                    "无效的环境变量名，请使用如 env:MY_API_KEY 的格式。",
                    "Invalid env var name; use format like env:MY_API_KEY.",
                    lang=lang,
                ),
            )
        return None, var_name, ""
    return cleaned, "", ""


def _suggest_custom_profile_name(store: asst_providers.ProviderStore, api_base: str) -> str:
    existing = {str(p.get("name") or "").lower() for p in store.list_profiles()}
    if "custom" not in existing:
        return "custom"
    parsed = urllib.parse.urlsplit(api_base)
    host = (parsed.hostname or "").lower()
    if net.is_loopback_url(api_base):
        candidate = f"local-{parsed.port}" if parsed.port else "local"
    else:
        if host.startswith("api."):
            host = host[4:]
        candidate = re.sub(r"[^a-z0-9._-]+", "-", host).strip("._-")[:32]
    if re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", candidate) and candidate not in existing:
        return candidate
    idx = 2
    while f"custom-{idx}" in existing:
        idx += 1
    return f"custom-{idx}"


def probe_endpoint_models(
    api_base: str,
    *,
    protocol: str = runtime_providers.CHAT,
    api_key: str = "",
    api_key_env: str = "",
    timeout: float = 3.0,
) -> list[str]:
    """Best-effort GET `/models` probe (loopback proxy-safe, never logs credentials or raises)."""
    base = str(api_base or "").strip().rstrip("/")
    if not base:
        return []
    token = str(api_key or "").strip()
    if not token and api_key_env.strip():
        env_name = api_key_env.strip()
        try:
            token = str(runtime_providers.api_key(env_name) or "").strip()
        except Exception:  # noqa: BLE001
            token = str(os.environ.get(env_name) or "").strip()
    if protocol == runtime_providers.ANTHROPIC:
        url = f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"
        headers: dict[str, str] = {"anthropic-version": "2023-06-01"}
        if token:
            headers["x-api-key"] = token
    else:
        url = f"{base}/models"
        headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        req = urllib.request.Request(url, method="GET", headers=headers)
        no_redir = net.build_opener_for_url(url, asst_providers._NoRedirect())
        with no_redir.open(req, timeout=timeout) as resp:
            raw_bytes = resp.read(524_288)
        parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return []
    if isinstance(parsed, dict):
        items = parsed.get("data")
        if not isinstance(items, list):
            items = parsed.get("models")
    elif isinstance(parsed, list):
        items = parsed
    else:
        items = None
    if not isinstance(items, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        mid = ""
        if isinstance(item, dict):
            mid = str(item.get("id") or item.get("slug") or item.get("name") or "").strip()
        elif isinstance(item, str):
            mid = item.strip()
        if mid and mid not in seen:
            seen.add(mid)
            out.append(mid)
            if len(out) >= 50:
                break
    return out


def _run_custom_api_flow(
    store: asst_providers.ProviderStore,
    *,
    lang: str,
    protocol: str = "",
    api_base: str = "",
    api_key_env: str = "",
    model: str = "",
    effort: str = "",
    engine: str = "",
    profile_name: str = "",
    input_fn: Callable[[str], str],
    secret_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
) -> dict[str, Any]:
    t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=lang)
    chosen_proto = protocol.strip().lower()
    if not chosen_proto:
        chosen_proto = _prompt_choice(
            t("选择接口协议：", "Select API protocol:"),
            [
                (
                    runtime_providers.CHAT,
                    t("OpenAI 兼容 Chat Completions（默认）", "OpenAI-compatible Chat Completions (default)"),
                ),
                (runtime_providers.RESPONSES, "OpenAI Responses API"),
                (runtime_providers.ANTHROPIC, "Anthropic Messages API"),
            ],
            default_idx=0,
            lang=lang,
            input_fn=input_fn,
            output_fn=output_fn,
        ).strip().lower()
    if chosen_proto not in _CUSTOM_PROTOCOLS:
        choices = ", ".join(_CUSTOM_PROTOCOLS)
        return {
            "ok": False,
            "error": t(
                f"不支持的协议 {chosen_proto!r}，可选：{choices}。",
                f"Unsupported protocol {chosen_proto!r}; expected one of: {choices}.",
            ),
        }

    if chosen_proto == runtime_providers.ANTHROPIC:
        url_example = "https://api.example.com / http://127.0.0.1:8317"
    else:
        url_example = "https://api.example.com/v1 / http://127.0.0.1:8317/v1"
    raw_base = api_base.strip() or input_fn(
        t(f"输入 Base URL（如 {url_example}）: ", f"Enter Base URL (e.g. {url_example}): ")
    )
    clean_base = _validate_base_url(raw_base)
    if not clean_base:
        return {
            "ok": False,
            "error": t(
                "Base URL 无效：请填写以 http:// 或 https:// 开头的完整地址。",
                "Invalid Base URL: enter a full http:// or https:// URL.",
            ),
        }

    literal_key: str | None = None
    key_env = api_key_env.strip()
    if key_env:
        if key_env.lower().startswith("env:"):
            key_env = key_env[4:].strip()
        if not _ENV_VAR_RE.fullmatch(key_env):
            return {
                "ok": False,
                "error": t(
                    "无效的环境变量名，请使用如 env:MY_API_KEY 的格式。",
                    "Invalid env var name; use format like env:MY_API_KEY.",
                ),
            }
    else:
        raw_key = secret_fn(
            t(
                "输入 API Key（不回显；本地免密直接回车，或填 env:VAR_NAME 引用环境变量）: ",
                "Enter API key (hidden; Enter for keyless local endpoint, or env:VAR_NAME): ",
            )
        )
        literal_key, key_env, key_err = _parse_api_key_input(raw_key, lang=lang)
        if key_err:
            return {"ok": False, "error": key_err}
    eff_auth = "api_key" if (literal_key or key_env) else "none"

    chosen_model = model.strip()
    discovered: list[str] = []
    if not chosen_model:
        discovered = probe_endpoint_models(
            clean_base,
            protocol=chosen_proto,
            api_key=literal_key or "",
            api_key_env=key_env,
            timeout=3.0,
        )
        if discovered:
            chosen_model = _prompt_choice(
                t(
                    f"选择模型（已自动探测到 {len(discovered)} 个）：",
                    f"Select model ({len(discovered)} discovered):",
                ),
                [(m, m) for m in discovered],
                default_idx=0,
                allow_custom=True,
                custom_label=t("手动输入自定义模型名", "Enter custom model name"),
                lang=lang,
                input_fn=input_fn,
                output_fn=output_fn,
            ).strip()
        else:
            chosen_model = input_fn(
                t("输入模型名称（Model Name，必填）: ", "Enter model name (required): ")
            ).strip()
    if not chosen_model:
        return {
            "ok": False,
            "error": t("必须填写模型名称。", "Model name is required."),
        }

    default_pname = _suggest_custom_profile_name(store, clean_base)
    pname = profile_name.strip() or (
        input_fn(
            t(
                f"配置名称（Profile Name，回车默认 {default_pname}）: ",
                f"Profile name (Enter={default_pname}): ",
            )
        ).strip()
        or default_pname
    )
    chosen_effort = effort.strip().lower()
    chosen_engine = engine.strip().lower()
    try:
        prof = store.add_profile(
            pname,
            preset="custom",
            protocol=chosen_proto,
            api_base=clean_base,
            model=chosen_model,
            models=discovered or None,
            api_key=literal_key,
            api_key_env=key_env,
            auth=eff_auth,
            effort=chosen_effort,
            engine=chosen_engine,
            activate=True,
        )
    except asst_providers.ProviderError as exc:
        return {"ok": False, "error": str(exc)}
    hot = _hot_switch_hub(
        prof["name"],
        model=chosen_model,
        effort=chosen_effort or None,
        engine=chosen_engine or None,
    )
    return {"ok": True, "profile": prof, "hub": hot}


def is_headless_linux(
    env: dict[str, str] | None = None,
    platform: str | None = None,
) -> bool:
    """Return True when running on Linux without an X11 or Wayland display."""
    plat = sys.platform if platform is None else platform
    if not str(plat or "").startswith("linux"):
        return False
    source = os.environ if env is None else env
    return not (str(source.get("DISPLAY") or "").strip() or str(source.get("WAYLAND_DISPLAY") or "").strip())


def _login_command(canon: str, *, no_browser: bool = False) -> list[str] | None:
    if canon == "agy-sub":
        exe = shutil.which("agy")
        if not exe:
            return None
        return [exe, "login", "--no-browser"] if no_browser else [exe, "login"]
    if canon == "codex-sub":
        exe = shutil.which("codex")
        if not exe:
            return None
        return [exe, "login", "--device-auth"] if no_browser else [exe, "login"]
    if canon == "grok-sub":
        exe = shutil.which("grok")
        return [exe, "login"] if exe else None
    if canon == "claude-sub":
        exe = shutil.which("claude")
        return [exe, "auth", "login"] if exe else None
    if canon == "cursor-sub":
        exe = shutil.which("cursor-agent")
        return [exe, "login"] if exe else None
    if canon == "copilot-acp":
        try:
            cmd = sub_bridge.resolve_copilot_acp_command()
            return [cmd[0], "login"]
        except sub_bridge.BridgeError:
            gh = shutil.which("gh")
            return [gh, "auth", "login"] if gh else None
    return None


def _logout_command(canon: str) -> list[str] | None:
    if canon == "agy-sub":
        exe = shutil.which("agy")
        return [exe, "logout"] if exe else None
    if canon == "codex-sub":
        exe = shutil.which("codex")
        return [exe, "logout"] if exe else None
    if canon == "grok-sub":
        exe = shutil.which("grok")
        return [exe, "logout"] if exe else None
    if canon == "claude-sub":
        exe = shutil.which("claude")
        return [exe, "auth", "logout"] if exe else None
    if canon == "cursor-sub":
        exe = shutil.which("cursor-agent")
        return [exe, "logout"] if exe else None
    if canon == "copilot-acp":
        try:
            cmd = sub_bridge.resolve_copilot_acp_command()
            return [cmd[0], "logout"]
        except sub_bridge.BridgeError:
            gh = shutil.which("gh")
            return [gh, "auth", "logout"] if gh else None
    return None


def run_interactive_login(
    provider_id: str,
    *,
    no_browser: bool | None = None,
    force: bool = False,
    model: str = "",
    effort: str = "",
    engine: str = "",
    profile_name: str = "",
    activate: bool = True,
    interactive: bool = True,
    home_root: Path | None = None,
    input_fn: Callable[[str], str] | None = None,
    secret_fn: Callable[[str], str] | None = None,
    output_fn: Callable[[str], None] | None = None,
    runner_fn: Callable[[list[str], dict[str, str]], int] | None = None,
) -> dict[str, Any]:
    """Authenticate a subscription CLI or API-key provider, select model/options, save, and hot-switch."""
    in_fn = input_fn or _default_input
    sec_fn = secret_fn or _default_secret
    out_fn = output_fn or _default_output
    run_fn = runner_fn or _default_runner
    lang = i18n.resolve_language(home_root)
    t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=lang)
    auto_headless = (no_browser is None) and is_headless_linux()
    effective_no_browser = auto_headless if no_browser is None else bool(no_browser)
    canon = asst_providers.resolve_provider_alias(provider_id, prefer_subscription=True)
    raw_lower = str(provider_id or "").strip().lower()
    use_preset = canon if canon in asst_providers.PROVIDER_PRESETS else raw_lower
    if use_preset not in asst_providers.PROVIDER_PRESETS:
        return {"ok": False, "error": t(f"未知的服务商 {provider_id!r}。", f"Unknown provider {provider_id!r}.")}

    preset = asst_providers.PROVIDER_PRESETS[use_preset]
    store = asst_providers.ProviderStore(home_root=home_root)
    api_key: str | None = None
    if preset.get("auth") == "subscription_bridge":
        st = get_auth_status(use_preset, home_root=home_root)
        entry = (st.get("providers") or [{}])[0]
        if not entry.get("installed"):
            return {
                "ok": False,
                "provider": use_preset,
                "error": entry.get("detail") or t(f"缺少 {use_preset} CLI。", f"{use_preset} CLI missing."),
            }
        if not entry.get("authenticated") or force:
            cmd = _login_command(use_preset, no_browser=effective_no_browser)
            if cmd is not None:
                if auto_headless:
                    out_fn(
                        t(
                            "检测到无头 Linux（无 DISPLAY/WAYLAND_DISPLAY），自动启用无浏览器登录流程。",
                            "Headless Linux detected (no DISPLAY/WAYLAND_DISPLAY); using non-browser auth flow.",
                        )
                    )
                out_fn(t(f"正在启动交互式登录：{' '.join(cmd)}", f"Starting interactive login: {' '.join(cmd)}"))
                clean_env = sub_bridge.build_clean_env(loopback_no_proxy=True)
                rc = run_fn(cmd, clean_env)
                if rc != 0 and use_preset == "claude-sub":
                    alt = [cmd[0], "setup-token"]
                    out_fn(t(f"重试命令：{' '.join(alt)}", f"Retrying with: {' '.join(alt)}"))
                    rc = run_fn(alt, clean_env)
                if rc != 0 and use_preset == "copilot-acp" and shutil.which("gh"):
                    alt = [shutil.which("gh") or "gh", "auth", "login"]
                    out_fn(t(f"重试命令：{' '.join(alt)}", f"Retrying with: {' '.join(alt)}"))
                    rc = run_fn(alt, clean_env)
                if rc != 0:
                    return {
                        "ok": False,
                        "provider": use_preset,
                        "error": t(
                            f"交互式登录命令退出，错误码 {rc}。",
                            f"Interactive login command exited with code {rc}.",
                        ),
                    }
        verify = get_auth_status(use_preset, home_root=home_root)
        v_entry = (verify.get("providers") or [{}])[0]
        if not v_entry.get("authenticated") and use_preset != "dsh-sub":
            detail = v_entry.get("detail") or t("未登录", "not signed in")
            return {
                "ok": False,
                "provider": use_preset,
                "error": t(
                    f"{use_preset} 登录校验失败：{detail}",
                    f"Login verification failed for {use_preset}: {detail}",
                ),
            }
    elif preset.get("auth") == "chatgpt":
        return {
            "ok": False,
            "provider": use_preset,
            "error": t(
                "ChatGPT OAuth 请使用 `freehand login chatgpt` 登录。",
                "Use `freehand login chatgpt` for ChatGPT OAuth.",
            ),
        }
    elif preset.get("auth") == "api_key":
        label = preset.get("label", use_preset)
        key = sec_fn(t(f"{label} API Key（不回显）: ", f"{label} API key (not shown): ")).strip()
        if not key:
            return {
                "ok": False,
                "provider": use_preset,
                "error": t("未输入 API Key，未保存任何配置。", "No API key provided; nothing was saved."),
            }
        api_key = key

    disc = discover_provider_models(use_preset, force_refresh=True)
    chosen_model = str(model or "").strip()
    chosen_effort = str(effort or "").strip().lower()
    chosen_engine = str(engine or "").strip().lower()
    if not chosen_model:
        models = list(disc.get("models") or [])
        if interactive and models:
            items = [(m, m) for m in models]
            chosen_model = _prompt_choice(
                t(f"选择 {use_preset} 的模型：", f"Select model for {use_preset}:"),
                items,
                default_idx=0,
                allow_custom=True,
                lang=lang,
                input_fn=in_fn,
                output_fn=out_fn,
            )
        else:
            chosen_model = models[0] if models else str(preset.get("default_model") or "")
    if use_preset == "agy-sub":
        if not chosen_effort and interactive:
            levels = list(disc.get("thought_levels") or _DEFAULT_THOUGHT_LEVELS)
            chosen_effort = _prompt_choice(
                t("选择 agy-sub 的推理档位（thought_level）：", "Select thought_level for agy-sub:"),
                [(lvl, lvl) for lvl in levels],
                default_idx=0,
                lang=lang,
                input_fn=in_fn,
                output_fn=out_fn,
            )
        if not chosen_engine:
            if interactive:
                chosen_engine = _prompt_choice(
                    t("选择 agy-sub 运行引擎：", "Select engine for agy-sub:"),
                    [
                        (
                            "parked-mcp",
                            t("常驻 ACP + 回环 MCP（推荐）", "persistent ACP + loopback MCP, recommended"),
                        ),
                        ("replay", t("单次回放模式", "one-shot replay")),
                    ],
                    default_idx=0,
                    lang=lang,
                    input_fn=in_fn,
                    output_fn=out_fn,
                )
            else:
                chosen_engine = "parked-mcp"

    pname = profile_name.strip() or _default_profile_name(use_preset)
    prof = store.add_profile(
        pname,
        preset=use_preset,
        model=chosen_model,
        api_key=api_key,
        effort=chosen_effort,
        engine=chosen_engine,
        activate=activate,
    )
    hot = _hot_switch_hub(
        prof["name"],
        model=chosen_model,
        effort=chosen_effort if use_preset == "agy-sub" else None,
        engine=chosen_engine if use_preset == "agy-sub" else None,
    ) if activate else None
    tail = (
        (f", effort={prof['effort']}" if prof.get("effort") else "")
        + (f", engine={prof['engine']}" if prof.get("engine") else "")
    )
    out_fn(
        t(
            f"已保存配置 `{prof['name']}`（{prof['model']}{tail}）。",
            f"Saved profile `{prof['name']}` ({prof['model']}{tail}).",
        )
    )
    return {"ok": True, "provider": use_preset, "profile": prof, "hub": hot}


def run_logout(
    provider_id: str,
    *,
    yes: bool = False,
    home_root: Path | None = None,
    input_fn: Callable[[str], str] | None = None,
    output_fn: Callable[[str], None] | None = None,
    runner_fn: Callable[[list[str], dict[str, str]], int] | None = None,
) -> dict[str, Any]:
    """Run official CLI logout for a subscription backend or remove a stored API-key profile."""
    in_fn = input_fn or _default_input
    out_fn = output_fn or _default_output
    run_fn = runner_fn or _default_runner
    lang = i18n.resolve_language(home_root)
    t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=lang)
    canon = asst_providers.resolve_provider_alias(provider_id, prefer_subscription=True)
    if not yes:
        ans = in_fn(
            t(
                f"确认退出登录 / 移除 {canon} 的凭据吗？[y/N]: ",
                f"Sign out / remove credentials for {canon}? [y/N]: ",
            )
        ).strip().lower()
        if ans not in ("y", "yes"):
            return {"ok": False, "cancelled": True, "provider": canon, "error": t("已取消。", "Cancelled.")}

    if canon in _SUB_IDS:
        cmd = _logout_command(canon)
        if cmd is None:
            return {
                "ok": False,
                "provider": canon,
                "error": t(
                    f"未找到可用于退出 {canon} 的 CLI 可执行文件。",
                    f"No CLI binary found to log out from {canon}.",
                ),
            }
        rc = run_fn(cmd, sub_bridge.build_clean_env(loopback_no_proxy=True))
        if rc != 0:
            return {
                "ok": False,
                "provider": canon,
                "error": t(f"退出登录命令返回错误码 {rc}。", f"Logout exited with code {rc}."),
            }
        out_fn(t(f"已退出 {canon} 登录。", f"Logged out from {canon}."))
        return {"ok": True, "provider": canon}

    store = asst_providers.ProviderStore(home_root=home_root)
    target_name = provider_id.strip().lower()
    try:
        res = store.remove_profile(target_name)
    except asst_providers.ProviderNotFoundError:
        try:
            res = store.remove_profile(canon)
        except asst_providers.ProviderNotFoundError as exc:
            return {"ok": False, "provider": canon, "error": str(exc)}
    out_fn(t(f"已移除保存的配置 `{res['name']}`。", f"Removed stored profile `{res['name']}`."))
    return {"ok": True, "provider": res["name"], "removed": True}


def run_model_picker(
    *,
    provider: str = "",
    protocol: str = "",
    api_base: str = "",
    api_key_env: str = "",
    model: str = "",
    effort: str = "",
    engine: str = "",
    profile_name: str = "",
    refresh: bool = False,
    list_only: bool = False,
    no_browser: bool | None = None,
    home_root: Path | None = None,
    input_fn: Callable[[str], str] | None = None,
    secret_fn: Callable[[str], str] | None = None,
    output_fn: Callable[[str], None] | None = None,
    runner_fn: Callable[[list[str], dict[str, str]], int] | None = None,
) -> dict[str, Any]:
    """Hermes-style interactive or non-interactive model selector writing `0600` `providers.json`."""
    in_fn = input_fn or _default_input
    sec_fn = secret_fn or _default_secret
    out_fn = output_fn or _default_output
    lang = i18n.resolve_language(home_root)
    t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=lang)
    store = asst_providers.ProviderStore(home_root=home_root)

    if list_only:
        st = get_auth_status(provider or None, home_root=home_root)
        return {
            "ok": bool(st.get("ok")),
            "active_profile": st.get("active_profile") or "",
            "providers": st.get("providers") or [],
            "profiles": store.list_profiles(),
        }

    # Non-interactive direct selection when flags are passed.
    if provider or model or protocol or api_base or api_key_env:
        raw_p = provider.strip()
        if not raw_p:
            summary = store.readonly_summary()
            active = str(summary.get("active") or "")
            for p in summary.get("profiles") or []:
                if p.get("name") == active:
                    raw_p = str(p.get("backend") or p.get("preset") or p.get("name") or "")
                    break
        if not raw_p and (api_base.strip() or protocol.strip()):
            raw_p = "custom"
        if not raw_p:
            return {
                "ok": False,
                "error": t(
                    "当前没有激活的模型配置，请通过 --provider 指定服务商。",
                    "Specify --provider when no active profile is configured.",
                ),
            }
        canon = asst_providers.resolve_provider_alias(raw_p, prefer_subscription=True)
        use_preset = canon if canon in asst_providers.PROVIDER_PRESETS else raw_p.lower()
        if use_preset not in asst_providers.PROVIDER_PRESETS:
            return {"ok": False, "error": t(f"未知的服务商 {raw_p!r}。", f"Unknown provider {raw_p!r}.")}

        if use_preset == "custom":
            clean_proto = protocol.strip().lower() or runtime_providers.CHAT
            if clean_proto not in _CUSTOM_PROTOCOLS:
                choices = ", ".join(_CUSTOM_PROTOCOLS)
                return {
                    "ok": False,
                    "error": t(
                        f"不支持的协议 {clean_proto!r}，可选：{choices}。",
                        f"Unsupported protocol {clean_proto!r}; expected one of: {choices}.",
                    ),
                }
            clean_base = _validate_base_url(api_base)
            if not clean_base:
                return {
                    "ok": False,
                    "error": t(
                        "custom 模式需要有效的 --api-base（以 http:// 或 https:// 开头）。",
                        "Custom provider requires a valid --api-base (http:// or https:// URL).",
                    ),
                }
            chosen_model = model.strip()
            if not chosen_model:
                return {
                    "ok": False,
                    "error": t(
                        "custom 模式必须指定 --model。",
                        "Custom provider requires --model.",
                    ),
                }
            clean_key_env = api_key_env.strip()
            if clean_key_env.lower().startswith("env:"):
                clean_key_env = clean_key_env[4:].strip()
            if clean_key_env and not _ENV_VAR_RE.fullmatch(clean_key_env):
                return {
                    "ok": False,
                    "error": t(
                        "无效的环境变量名，请使用如 MY_API_KEY 的格式。",
                        "Invalid env var name; use format like MY_API_KEY.",
                    ),
                }
            eff_auth = "api_key" if clean_key_env else "none"
            chosen_effort = effort.strip().lower()
            chosen_engine = engine.strip().lower()
            pname = profile_name.strip() or "custom"
            try:
                prof = store.add_profile(
                    pname,
                    preset="custom",
                    protocol=clean_proto,
                    api_base=clean_base,
                    model=chosen_model,
                    api_key_env=clean_key_env,
                    auth=eff_auth,
                    effort=chosen_effort,
                    engine=chosen_engine,
                    activate=True,
                )
            except asst_providers.ProviderError as exc:
                return {"ok": False, "error": str(exc)}
            hot = _hot_switch_hub(
                prof["name"],
                model=chosen_model,
                effort=chosen_effort or None,
                engine=chosen_engine or None,
            )
            return {"ok": True, "profile": prof, "hub": hot}

        preset = asst_providers.PROVIDER_PRESETS[use_preset]
        clean_base = ""
        if api_base.strip():
            clean_base = _validate_base_url(api_base)
            if not clean_base:
                return {
                    "ok": False,
                    "error": t(
                        "Base URL 无效：请填写以 http:// 或 https:// 开头的完整地址。",
                        "Invalid Base URL: enter a full http:// or https:// URL.",
                    ),
                }
        clean_key_env = api_key_env.strip()
        if clean_key_env.lower().startswith("env:"):
            clean_key_env = clean_key_env[4:].strip()
        if clean_key_env and not _ENV_VAR_RE.fullmatch(clean_key_env):
            return {
                "ok": False,
                "error": t(
                    "无效的环境变量名，请使用如 MY_API_KEY 的格式。",
                    "Invalid env var name; use format like MY_API_KEY.",
                ),
            }
        chosen_model = model.strip() or str(preset.get("default_model") or "")
        chosen_effort = effort.strip().lower()
        chosen_engine = engine.strip().lower()
        if use_preset == "agy-sub" and not chosen_engine:
            chosen_engine = "parked-mcp"
        pname = profile_name.strip() or _default_profile_name(use_preset)
        try:
            prof = store.add_profile(
                pname,
                preset=use_preset,
                protocol=protocol.strip(),
                api_base=clean_base,
                api_key_env=clean_key_env,
                model=chosen_model,
                effort=chosen_effort,
                engine=chosen_engine,
                activate=True,
            )
        except asst_providers.ProviderError as exc:
            return {"ok": False, "error": str(exc)}
        hot = _hot_switch_hub(
            prof["name"],
            model=chosen_model,
            effort=chosen_effort or None,
            engine=chosen_engine or None,
        )
        return {"ok": True, "profile": prof, "hub": hot}

    # Interactive picker flow.
    status_data = get_auth_status(home_root=home_root)
    entries = list(status_data.get("providers") or [])
    if not entries:
        return {"ok": False, "error": t("没有可用的模型服务商。", "No providers available.")}
    active_profile = str(status_data.get("active_profile") or "")
    picker_items: list[tuple[str, str]] = []
    active_idx: int | None = None
    first_ready_idx: int | None = None
    for idx, item in enumerate(entries):
        active_mark = " *" if item.get("active") else ""
        label = f"{item.get('badge', '·')} {item['label']}{active_mark}"
        picker_items.append((item["id"], label))
        if item.get("active"):
            active_idx = idx
        if first_ready_idx is None and item.get("authenticated"):
            first_ready_idx = idx
    custom_idx = len(picker_items)
    custom_active_mark = " *" if (active_profile and active_idx is None) else ""
    custom_label = t(
        f"· 自定义第三方 API（直接填 Base URL / API Key / Model）{custom_active_mark}",
        f"· Custom third-party API (Base URL / API Key / Model){custom_active_mark}",
    )
    picker_items.append(("custom", custom_label))
    if active_idx is not None:
        default_idx = active_idx
    elif active_profile:
        default_idx = custom_idx
    elif entries[0].get("authenticated"):
        default_idx = 0
    elif first_ready_idx is not None:
        default_idx = first_ready_idx
    else:
        default_idx = custom_idx

    chosen_id = _prompt_choice(
        t("选择模型服务商：", "Select provider:"),
        picker_items,
        default_idx=default_idx,
        lang=lang,
        input_fn=in_fn,
        output_fn=out_fn,
    )
    if chosen_id.strip().lower() == "custom":
        return _run_custom_api_flow(
            store,
            lang=lang,
            protocol=protocol,
            api_base=api_base,
            api_key_env=api_key_env,
            model=model,
            effort=effort,
            engine=engine,
            profile_name=profile_name,
            input_fn=in_fn,
            secret_fn=sec_fn,
            output_fn=out_fn,
        )

    chosen_entry = next((e for e in entries if e["id"] == chosen_id), None)
    if chosen_entry is None:
        chosen_id = asst_providers.resolve_provider_alias(chosen_id, prefer_subscription=True)
        chosen_entry = next((e for e in entries if e["id"] == chosen_id), None)
    if chosen_entry is None:
        return {"ok": False, "error": t(f"无效的服务商选择 {chosen_id!r}。", f"Unknown provider selection {chosen_id!r}.")}

    # Login gate for unsigned subscription providers.
    if chosen_entry.get("kind") == "subscription" and not chosen_entry.get("authenticated"):
        if not chosen_entry.get("installed"):
            return {
                "ok": False,
                "error": chosen_entry.get("detail") or t(
                    f"未安装 {chosen_id} CLI。",
                    f"{chosen_id} CLI is not installed.",
                ),
            }
        ans = in_fn(
            t(
                f"尚未登录 {chosen_entry['label']}。现在启动交互式登录吗？[Y/n]: ",
                f"Not signed in to {chosen_entry['label']}. Start interactive login now? [Y/n]: ",
            )
        ).strip().lower()
        if ans in ("", "y", "yes"):
            return run_interactive_login(
                chosen_id,
                no_browser=no_browser,
                profile_name=profile_name,
                activate=True,
                interactive=True,
                home_root=home_root,
                input_fn=in_fn,
                secret_fn=sec_fn,
                output_fn=out_fn,
                runner_fn=runner_fn,
            )
        return {
            "ok": False,
            "cancelled": True,
            "error": t(f"请先登录 {chosen_id}。", f"Sign in to {chosen_id} first."),
        }

    override_base = ""
    literal_key: str | None = None
    key_env = ""
    if chosen_entry.get("kind") == "api_key" and not chosen_entry.get("authenticated"):
        preset_meta = asst_providers.PROVIDER_PRESETS.get(chosen_id, {})
        official_base = str(preset_meta.get("api_base") or "")
        default_env = str(preset_meta.get("api_key_env") or "")
        raw_base = in_fn(
            t(
                f"自定义 Base URL（回车默认官方地址 {official_base}）: ",
                f"Custom Base URL (Enter for default {official_base}): ",
            )
        ).strip()
        if raw_base:
            override_base = _validate_base_url(raw_base)
            if not override_base:
                return {
                    "ok": False,
                    "error": t(
                        "Base URL 无效：请填写以 http:// 或 https:// 开头的完整地址。",
                        "Invalid Base URL: enter a full http:// or https:// URL.",
                    ),
                }
        raw_key = sec_fn(
            t(
                f"输入 API Key（不回显；回车跳过使用环境变量 {default_env}，或填 env:VAR_NAME）: ",
                f"Enter API key (hidden; Enter to use env {default_env}, or env:VAR_NAME): ",
            )
        )
        literal_key, key_env, key_err = _parse_api_key_input(raw_key, lang=lang)
        if key_err:
            return {"ok": False, "error": key_err}

    disc = discover_provider_models(chosen_id, force_refresh=refresh)
    models = list(disc.get("models") or [])
    if not models:
        chosen_model = in_fn(
            t(f"输入 {chosen_id} 的模型名称: ", f"Enter model name for {chosen_id}: ")
        ).strip()
    else:
        chosen_model = _prompt_choice(
            t(
                f"选择 {chosen_id} 的模型（{disc.get('source', 'catalog')}）：",
                f"Select model for {chosen_id} ({disc.get('source', 'catalog')}):",
            ),
            [(m, m) for m in models],
            default_idx=0,
            allow_custom=True,
            lang=lang,
            input_fn=in_fn,
            output_fn=out_fn,
        )
    chosen_effort = effort.strip().lower()
    chosen_engine = engine.strip().lower()
    if chosen_id == "agy-sub":
        if not chosen_effort:
            levels = list(disc.get("thought_levels") or _DEFAULT_THOUGHT_LEVELS)
            chosen_effort = _prompt_choice(
                t("选择推理档位（thought_level）：", "Select thought_level:"),
                [(lvl, lvl) for lvl in levels],
                default_idx=0,
                lang=lang,
                input_fn=in_fn,
                output_fn=out_fn,
            )
        if not chosen_engine:
            chosen_engine = _prompt_choice(
                t("选择运行引擎：", "Select engine:"),
                [
                    (
                        "parked-mcp",
                        t("常驻 ACP + 回环 MCP（推荐）", "persistent ACP + loopback MCP, recommended"),
                    ),
                    ("replay", t("单次回放模式", "one-shot replay")),
                ],
                default_idx=0,
                lang=lang,
                input_fn=in_fn,
                output_fn=out_fn,
            )

    pname = profile_name.strip() or _default_profile_name(chosen_id)
    prof = store.add_profile(
        pname,
        preset=chosen_id,
        api_base=override_base,
        api_key=literal_key,
        api_key_env=key_env,
        model=chosen_model,
        effort=chosen_effort,
        engine=chosen_engine,
        activate=True,
    )
    hot = _hot_switch_hub(
        prof["name"],
        model=chosen_model,
        effort=chosen_effort or None,
        engine=chosen_engine or None,
    )
    return {"ok": True, "profile": prof, "hub": hot}


def _format_pairing_hint(
    home_root: Path | None,
    status: dict[str, Any] | None = None,
    *,
    lang: str | None = None,
) -> str:
    """Return a 1-line pairing hint when a non-local channel is configured with zero paired owners."""
    from freehand.gateway.security import ChannelStore

    eff = lang if lang in i18n.SUPPORTED_LANGUAGES else i18n.resolve_language(home_root)
    ch_path = (Path(home_root).expanduser() / "channels.json") if home_root else None
    redacted = ChannelStore(ch_path).redacted_status()
    owners = redacted.get("owners") if isinstance(redacted.get("owners"), dict) else {}
    configured = set()
    adapters_cfg = redacted.get("adapters_config") if isinstance(redacted.get("adapters_config"), dict) else {}
    for plat, cfg in adapters_cfg.items():
        if plat != "local" and isinstance(cfg, dict) and cfg.get("enabled", True) is not False:
            configured.add(str(plat))
    gw = (status or {}).get("gateway") if isinstance((status or {}).get("gateway"), dict) else {}
    for item in gw.get("adapters") or []:
        plat = str(item.get("platform") or "")
        if plat and plat != "local":
            configured.add(plat)
    unpaired = sorted(p for p in configured if not owners.get(p))
    if not unpaired:
        return ""
    joined = "/".join(unpaired)
    return i18n.tr(
        f"配对提示：请私聊你的 {joined} 机器人获取一次性配对码，然后运行 "
        f"`ray gateway approve <CODE>`（或 `ray gateway allow {unpaired[0]} <user-id>`）。",
        f"Pairing hint: send a DM to your {joined} bot, then run "
        f"`ray gateway approve <CODE>` (or `ray gateway allow {unpaired[0]} <user-id>`).",
        lang=eff,
    )


def _configure_channel_manual(
    plat: str,
    *,
    home_root: Path | None,
    input_fn: Callable[[str], str],
    secret_fn: Callable[[str], str],
    output_fn: Callable[[str], None],
    lang: str | None = None,
) -> dict[str, Any]:
    from freehand.gateway.security import ChannelStore

    eff = lang if lang in i18n.SUPPORTED_LANGUAGES else i18n.resolve_language(home_root)
    t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=eff)
    cfg: dict[str, Any] = {"enabled": True}
    for key, env_default, is_secret in _CHANNEL_TEMPLATES[plat]:
        ref = input_fn(
            t(
                f"  {key} 环境变量名（回车默认 {env_default}，或输入 'literal' 直接填值）: ",
                f"  {key} env var (Enter={env_default}, or type 'literal' to enter value): ",
            )
        ).strip()
        if ref.lower() == "literal":
            val = (
                secret_fn(t(f"  {key} 值（不回显）: ", f"  {key} value (not shown): ")).strip()
                if is_secret
                else input_fn(t(f"  {key} 值: ", f"  {key} value: ")).strip()
            )
            if val:
                cfg[key] = val
        else:
            cfg[f"{key}_env"] = ref or env_default
    ch_path = (Path(home_root).expanduser() / "channels.json") if home_root else None
    ChannelStore(ch_path).set_adapter_config(plat, cfg)
    reloaded = None
    if home_root is None:
        try:
            from freehand.attach import discover_hub

            reloaded = discover_hub().request("/api/gateway/reload", {})
        except Exception:  # noqa: BLE001
            pass
    output_fn(t(f"已保存通道 `{plat}` 至 0600 channels.json。", f"Saved channel `{plat}` to 0600 channels.json."))
    return {"ok": True, "platform": plat, "reload": reloaded}


def run_setup_wizard(
    section: str | None = None,
    *,
    from_backup: str | Path | None = None,
    force_backup: bool = False,
    home_root: Path | None = None,
    input_fn: Callable[[str], str] | None = None,
    secret_fn: Callable[[str], str] | None = None,
    output_fn: Callable[[str], None] | None = None,
    runner_fn: Callable[[list[str], dict[str, str]], int] | None = None,
    provider_tester: Callable[..., dict[str, Any]] | None = None,
    service_installer: Callable[..., dict[str, Any]] | None = None,
    daemon_starter: Callable[[], dict[str, Any]] | None = None,
    daemon_status_fn: Callable[[], dict[str, Any]] | None = None,
    feishu_register_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """End-to-end setup wizard: home/backup, model (+test), channels, living presets, and 24x7 service."""
    from freehand.assistant import home as assistant_home
    from freehand.assistant import portable

    in_fn = input_fn or _default_input
    sec_fn = secret_fn or _default_secret
    out_fn = output_fn or _default_output
    lang = i18n.resolve_language(home_root)
    t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=lang)
    target = str(section or "").strip().lower()
    if target and target not in ("model", "channels", "daemon"):
        return {
            "ok": False,
            "error": t(
                f"未知的配置分区 {section!r}，可选：model、channels 或 daemon。",
                f"Unknown setup section {section!r}; choose model, channels, or daemon.",
            ),
        }
    sections = [target] if target else ["model", "channels", "daemon"]
    results: dict[str, Any] = {}

    # Step 1: Bootstrap assistant home or restore from portable backup tarball.
    if from_backup:
        try:
            imp = portable.import_home(from_backup, home_root=home_root, force=bool(force_backup))
        except portable.PortableError as exc:
            return {"ok": False, "error": t(f"备份恢复失败：{exc}", f"Backup import failed: {exc}")}
        results["home"] = {"ok": True, "action": "import", **imp}
        out_fn(
            t(
                f"已恢复 {imp['restored_count']} 个文件到 {imp['home']}。",
                f"Restored {imp['restored_count']} file(s) into {imp['home']}.",
            )
        )
        missing = imp.get("missing_credentials") or []
        if missing:
            out_fn(t("待补齐的凭据清单：", "Missing credentials checklist:"))
            for item in missing:
                out_fn(f"  - {item['item']}: {item['action']}")
    else:
        boot = assistant_home.AssistantHome(home_root).ensure()
        results["home"] = {"ok": True, "action": "ensure", "root": boot["root"], "created": boot["created"]}
        out_fn(t(f"助手家目录已就绪：{boot['root']}。", f"Assistant home ready at {boot['root']}."))

    # Step 2: Model / subscription binding + optional live connectivity test.
    if "model" in sections:
        ans = (
            "y"
            if target == "model"
            else in_fn(t("现在配置模型 / 订阅吗？[Y/n]: ", "Configure model / subscription now? [Y/n]: ")).strip().lower()
        )
        if ans in ("", "y", "yes"):
            model_res = run_model_picker(
                home_root=home_root,
                input_fn=in_fn,
                secret_fn=sec_fn,
                output_fn=out_fn,
                runner_fn=runner_fn,
            )
            if model_res.get("ok") and isinstance(model_res.get("profile"), dict):
                pname = str(model_res["profile"].get("name") or "")
                if pname:
                    t_ans = in_fn(
                        t(
                            f"立即测试 `{pname}` 的连通性吗？[Y/n]: ",
                            f"Run live connectivity check for `{pname}`? [Y/n]: ",
                        )
                    ).strip().lower()
                    if t_ans in ("", "y", "yes"):
                        tester = provider_tester or asst_providers.test_profile
                        try:
                            t_res = tester(pname, home_root=home_root)
                        except Exception as exc:  # noqa: BLE001
                            t_res = {"ok": False, "error": redact_detail(str(exc))}
                        model_res["test"] = t_res
                        if t_res.get("ok"):
                            lat = t_res.get("latency_ms")
                            lat_str = f" ({lat} ms)" if lat is not None else ""
                            out_fn(
                                t(
                                    f"`{pname}` 连通性测试通过{lat_str}。",
                                    f"Connectivity check passed for `{pname}`{lat_str}.",
                                )
                            )
                        else:
                            err_msg = redact_detail(str(t_res.get("error") or t("检查失败", "check failed")))
                            out_fn(
                                t(
                                    f"`{pname}` 连通性测试失败：{err_msg}",
                                    f"Connectivity check failed for `{pname}`: {err_msg}",
                                )
                            )
            elif not model_res.get("ok") and model_res.get("error"):
                out_fn(redact_detail(str(model_res["error"])))
            results["model"] = model_res
        else:
            results["model"] = {"skipped": True}

    # Step 3: Optional messaging channel setup (writes 0600 channels.json).
    if "channels" in sections:
        ans = (
            "y"
            if target == "channels"
            else in_fn(t("现在配置消息通道吗？[y/N]: ", "Configure a messaging channel now? [y/N]: ")).strip().lower()
        )
        if ans in ("y", "yes"):
            plat = _prompt_choice(
                t("选择消息通道：", "Select messaging channel:"),
                [(k, k) for k in _CHANNEL_TEMPLATES],
                default_idx=0,
                lang=lang,
                input_fn=in_fn,
                output_fn=out_fn,
            ).strip().lower()
            if plat == "feishu":
                from freehand.gateway import feishu_setup

                mode = _prompt_choice(
                    t("选择飞书机器人配置方式：", "Select Feishu bot setup mode:"),
                    [
                        (
                            "qr",
                            t(
                                "扫码一键创建飞书智能体并自动授权（推荐）",
                                "Scan QR code to create & authorize Feishu bot automatically (Recommended)",
                            ),
                        ),
                        (
                            "manual",
                            t(
                                "手动填入已有应用的 App ID / App Secret",
                                "Enter existing App ID / App Secret manually",
                            ),
                        ),
                    ],
                    default_idx=0,
                    lang=lang,
                    input_fn=in_fn,
                    output_fn=out_fn,
                ).strip().lower()
                if mode == "manual":
                    results["channels"] = _configure_channel_manual(
                        "feishu",
                        home_root=home_root,
                        input_fn=in_fn,
                        secret_fn=sec_fn,
                        output_fn=out_fn,
                        lang=lang,
                    )
                else:
                    qr_res = feishu_setup.run_feishu_qr_registration(
                        home_root=home_root,
                        output_fn=out_fn,
                        register_fn=feishu_register_fn,
                    )
                    if qr_res.get("ok"):
                        results["channels"] = qr_res
                    else:
                        fb_ans = in_fn(
                            t(
                                "是否改为手动填写已有应用的 App ID / App Secret？[y/N]: ",
                                "Fall back to entering an existing App ID / App Secret manually? [y/N]: ",
                            )
                        ).strip().lower()
                        if fb_ans in ("y", "yes"):
                            results["channels"] = _configure_channel_manual(
                                "feishu",
                                home_root=home_root,
                                input_fn=in_fn,
                                secret_fn=sec_fn,
                                output_fn=out_fn,
                                lang=lang,
                            )
                        else:
                            results["channels"] = qr_res
            elif plat in _CHANNEL_TEMPLATES:
                results["channels"] = _configure_channel_manual(
                    plat,
                    home_root=home_root,
                    input_fn=in_fn,
                    secret_fn=sec_fn,
                    output_fn=out_fn,
                    lang=lang,
                )
            else:
                results["channels"] = {"skipped": True}
        else:
            results["channels"] = {"skipped": True}

    # Step 4: Proactive living presets (default Y on full setup).
    if not target:
        ans = in_fn(
            t(
                "启用主动生命心跳预设（idle-explore + daily-reflection）？[Y/n]: ",
                "Enable proactive living presets (idle-explore + daily-reflection)? [Y/n]: ",
            )
        ).strip().lower()
        if ans in ("", "y", "yes"):
            living_res: dict[str, Any]
            installed_via_hub = False
            if home_root is None:
                try:
                    from freehand.attach import discover_hub

                    living_res = discover_hub().request("/api/assistant/schedules/install-living", {"enable": True})
                    installed_via_hub = True
                except Exception:  # noqa: BLE001
                    living_res = {}
            else:
                living_res = {}
            if not installed_via_hub:
                from freehand.assistant import scheduler as sched_mod

                db_path = (Path(home_root).expanduser() / "schedules.sqlite") if home_root else None
                living_res = sched_mod.SchedulerManager(None, db_path=db_path).install_living_presets(enable=True)
            created_n = len(living_res.get("created") or [])
            existing_n = len(living_res.get("existing") or [])
            out_fn(
                t(
                    f"已启用主动生命心跳预设（新建 {created_n} 项，已有 {existing_n} 项）。",
                    f"Living presets enabled ({created_n} created, {existing_n} already present).",
                )
            )
            results["living"] = {"ok": True, "created": created_n, "existing": existing_n}
        else:
            results["living"] = {"skipped": True}

    # Step 5: 7x24 service install & start (+ health check, Web IDE URL, pairing hint).
    if "daemon" in sections:
        if target == "daemon":
            choice = _prompt_choice(
                t("守护进程操作：", "Daemon action:"),
                [
                    (
                        "install",
                        t(
                            "安装 launchd/systemd 开机自启并立即启动",
                            "install launchd/systemd auto-start & start now",
                        ),
                    ),
                    (
                        "once",
                        t("仅本次启动常驻守护进程（不注册自启）", "start persistent daemon for this session only"),
                    ),
                    ("skip", t("暂时跳过", "skip for now")),
                ],
                default_idx=0,
                lang=lang,
                input_fn=in_fn,
                output_fn=out_fn,
            ).strip().lower()
        else:
            raw = in_fn(
                t(
                    "现在安装并启动 7x24 后台服务吗？[Y/n]（或输入 'once' 仅本次启动）: ",
                    "Install and start 7x24 background service now? [Y/n] (or 'once' without auto-start): ",
                )
            ).strip().lower()
            if raw in ("", "y", "yes", "install"):
                choice = "install"
            elif raw in ("once", "start"):
                choice = "once"
            else:
                choice = "skip"

        if choice == "install":
            from freehand.gateway import service as gw_service

            if service_installer is not None:
                svc_res = dict(service_installer("auto", start=True))
            else:
                svc_res = dict(gw_service.install_service("auto", start=True, daemon_starter=daemon_starter))

            if svc_res.get("systemd_unavailable") and not svc_res.get("running"):
                reason = redact_detail(str(svc_res.get("systemd_reason") or "systemd unavailable"))
                out_fn(
                    t(
                        f"当前环境不支持 systemd（{reason}）；自动回退到常驻后台守护进程（`ray daemon start`）。",
                        f"Systemd unavailable ({reason}); falling back to persistent background daemon "
                        "(`freehand daemon start`).",
                    )
                )
                try:
                    if daemon_starter is not None:
                        started_info = daemon_starter()
                    else:
                        from freehand import daemon

                        started_info = daemon.ensure(Path.cwd(), persistent=True, start_gateway=True)
                    fb_st = dict(started_info) if isinstance(started_info, dict) else {}
                    if daemon_status_fn is not None:
                        probed = daemon_status_fn()
                        if isinstance(probed, dict) and probed:
                            fb_st = {**fb_st, **probed}
                    fb_st.setdefault("running", True)
                    if isinstance(fb_st.get("url"), str) and "/?" in fb_st["url"]:
                        fb_st["url"] = fb_st["url"].split("/?", 1)[0]
                    svc_res = {
                        **svc_res,
                        "fallback": "daemon",
                        "started": True,
                        "running": bool(fb_st.get("running")),
                        "status": fb_st,
                    }
                except Exception as exc:  # noqa: BLE001
                    svc_res["start_error"] = f"{reason}; daemon fallback failed: {redact_detail(str(exc))}"

            st = svc_res.get("status") if isinstance(svc_res.get("status"), dict) else {}
            if not st and svc_res.get("started"):
                if daemon_status_fn is not None:
                    st = daemon_status_fn()
                else:
                    from freehand import daemon

                    st = daemon.status()
            if svc_res.get("fallback") == "daemon":
                reason = redact_detail(str(svc_res.get("systemd_reason") or "systemd unavailable"))
                out_fn(
                    t(
                        f"当前环境不支持 systemd（{reason}）；已改用常驻后台守护进程启动。",
                        f"Systemd unavailable ({reason}); started persistent background daemon instead.",
                    )
                )
                if svc_res.get("running"):
                    safe_fb_url = str(st.get("url") or "").split("/?", 1)[0]
                    pid_txt = f"pid={st.get('pid')}" if st.get("pid") else t("运行中", "running")
                    out_fn(
                        t(
                            f"常驻守护进程运行中（{pid_txt}{', ' + safe_fb_url if safe_fb_url else ''}）。",
                            f"Persistent daemon running ({pid_txt}{', ' + safe_fb_url if safe_fb_url else ''}).",
                        )
                    )
            else:
                out_fn(t(f"已安装服务配置：{svc_res.get('path')}", f"Installed service config: {svc_res.get('path')}"))
                if svc_res.get("running"):
                    out_fn(t(f"服务运行中（pid={st.get('pid')}）。", f"Service running (pid={st.get('pid')})."))
                elif svc_res.get("started"):
                    out_fn(
                        t(
                            "服务已加载，正在预热（可运行 `ray doctor` 查看）。",
                            "Service loaded; still warming up (check `freehand doctor`).",
                        )
                    )
                elif svc_res.get("start_error"):
                    err_txt = redact_detail(str(svc_res["start_error"]))
                    out_fn(
                        t(
                            f"服务配置已写入，但启动失败：{err_txt}",
                            f"Service wrote config, start failed: {err_txt}",
                        )
                    )
                    out_fn(t(f"手动启用命令：{svc_res.get('hint', '')}", f"Manual enable: {svc_res.get('hint', '')}"))
                if svc_res.get("autostart") == "startup":
                    out_fn(
                        t(
                            f"任务计划不可用，已写入启动文件夹静默脚本：{svc_res.get('startup_path', '')}",
                            f"Task Scheduler unavailable; copied silent launcher to Startup: "
                            f"{svc_res.get('startup_path', '')}",
                        )
                    )
                if svc_res.get("linger_enabled") is True:
                    out_fn(
                        t(
                            "已启用 Linux 登出保活（loginctl enable-linger 成功）。",
                            "Linux boot persistence enabled (loginctl enable-linger succeeded).",
                        )
                    )
                elif svc_res.get("linger_tip"):
                    out_fn(
                        t(
                            f"提示（Linux SSH 退出保活）：{svc_res['linger_tip']}",
                            f"Tip (Linux SSH logout persistence): {svc_res['linger_tip']}",
                        )
                    )
            results["daemon"] = {"ok": True, "action": "install", **svc_res}
        elif choice == "once":
            if daemon_starter is not None:
                st = daemon_starter()
            else:
                from freehand import daemon

                st = daemon.ensure(Path.cwd(), persistent=True, start_gateway=True)
            safe_url = str(st.get("url") or "").split("/?", 1)[0]
            out_fn(
                t(
                    f"常驻守护进程已启动：{safe_url or '（已启动）'}。",
                    f"Persistent daemon running at {safe_url or '(started)'}.",
                )
            )
            if daemon_status_fn is not None:
                st = daemon_status_fn() or st
            results["daemon"] = {"ok": True, "action": "once", "running": True, "url": safe_url}
        else:
            st = {}
            results["daemon"] = {"skipped": True}

        if choice in ("install", "once"):
            if isinstance(st, dict):
                gw = st.get("gateway") if isinstance(st.get("gateway"), dict) else {}
                summary = gw.get("summary") if isinstance(gw.get("summary"), dict) else {}
                if summary:
                    out_fn(
                        t(
                            f"已连接通道：{summary.get('connected', 0)}/{summary.get('total', 0)}",
                            f"Adapters connected: {summary.get('connected', 0)}/{summary.get('total', 0)}",
                        )
                    )
                web_url = str(st.get("url") or "").split("/?", 1)[0]
                if web_url:
                    out_fn(f"Web IDE: {web_url}")
            ch_res = results.get("channels")
            if isinstance(ch_res, dict) and ch_res.get("owner_paired"):
                out_fn(
                    t(
                        "Owner 已自动配对：扫码账号已加入飞书主人白名单，无需配对码，直接私聊机器人即可开始对话。",
                        "Owner already paired: your scanned Feishu account was added automatically — "
                        "no pairing code needed, just DM your bot!",
                    )
                )
            hint = _format_pairing_hint(home_root, st if isinstance(st, dict) else None, lang=lang)
            if hint:
                out_fn(hint)

    return {"ok": True, "sections": results}
