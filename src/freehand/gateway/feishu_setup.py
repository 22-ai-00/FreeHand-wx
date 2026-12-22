"""Feishu / Lark official QR-code one-click bot registration and auto-authorization.

Wraps `lark_oapi.scene.registration.register_app` (shipped in `lark-oapi>=1.10.0`) with
compact Unicode half-block terminal QR rendering (optional `segno`), bilingual `zh`/`en`
prompts, strict secret redaction, `0600` `channels.json` persistence, owner auto-pairing,
and non-fatal live Hub gateway hot-reload.
"""
from __future__ import annotations

import copy
import inspect
import io
import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Callable

from freehand.assistant import i18n
from freehand.assistant import providers as asst_providers
from freehand.gateway.security import ChannelStore, resolve_secret

FEISHU_ACCOUNTS_DOMAIN = "https://accounts.feishu.cn"
LARK_ACCOUNTS_DOMAIN = "https://accounts.larksuite.com"

DEFAULT_RAY_FEISHU_ADDONS: dict[str, Any] = {
    "preset": True,
    "scopes": {
        "tenant": [
            "im:message",
            "im:message.p2p_msg:readonly",
            "im:message.group_at_msg:readonly",
            "im:message:send_as_bot",
            "im:message:update",
            "im:resource",
            "im:chat:readonly",
            "contact:user.basic_profile:readonly",
            "cardkit:card:write",
            "cardkit:card",
        ]
    },
    "events": {
        "items": {
            "tenant": [
                "im.message.receive_v1",
                "im.message.reaction.created_v1",
                "im.message.reaction.deleted_v1",
            ]
        }
    },
    "callbacks": {
        "items": [
            "card.action.trigger",
        ]
    },
}
RAY_FEISHU_ADDONS = DEFAULT_RAY_FEISHU_ADDONS

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_SECRET_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{8,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\b(client_secret|app_secret)\s*[:=]\s*[^\s,;\"']+"),
)


class _SdkLoadError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _sanitize_error(text: str) -> str:
    cleaned = " ".join(str(text or "").split())
    cleaned = _EMAIL_RE.sub("<redacted>", cleaned)
    for pat in _SECRET_RES:
        cleaned = pat.sub("<redacted>", cleaned)
    return cleaned[:220]


def render_terminal_qr(url: str) -> str:
    """Render a compact Unicode half-block terminal QR code via `segno`, or `""` when unavailable."""
    target = str(url or "").strip()
    if not target:
        return ""
    try:
        import segno  # type: ignore[import-not-found]
    except ImportError:
        return ""
    try:
        buf = io.StringIO()
        qr = segno.make(target, error="l")
        qr.terminal(out=buf, compact=True)
        return buf.getvalue().rstrip("\n")
    except Exception:  # noqa: BLE001
        return ""


def _load_registration_sdk(lang: str) -> Callable[..., dict[str, Any]]:
    t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=lang)
    try:
        import lark_oapi  # type: ignore[import-not-found]
        _ = lark_oapi
    except ImportError as exc:
        raise _SdkLoadError(
            "sdk_missing",
            t(
                "未安装 `lark-oapi>=1.10.0`，无法使用飞书扫码一键创建。"
                "请运行 `uv pip install \"lark-oapi>=1.10.0\" \"segno>=1.6.0\"` "
                "或安装 `freehand-ai[feishu]`，也可改为手动填入 App ID / App Secret。",
                "`lark-oapi>=1.10.0` is not installed, so Feishu QR registration is unavailable. "
                "Install it with `uv pip install \"lark-oapi>=1.10.0\" \"segno>=1.6.0\"` "
                "or `freehand-ai[feishu]`, or enter App ID / App Secret manually.",
            ),
        ) from exc
    try:
        from lark_oapi.scene.registration import register_app  # type: ignore[import-not-found]
    except (ImportError, AttributeError) as exc:
        raise _SdkLoadError(
            "sdk_outdated",
            t(
                "当前安装的 `lark-oapi` 版本过旧（需要 >=1.10.0）才能支持扫码一键创建与自动授权。"
                "请运行 `uv pip install -U \"lark-oapi>=1.10.0\"`，或改为手动填入 App ID / App Secret。",
                "Installed `lark-oapi` is too old (requires >=1.10.0) for QR registration with addons. "
                "Upgrade with `uv pip install -U \"lark-oapi>=1.10.0\"`, or enter App ID / App Secret manually.",
            ),
        ) from exc
    return register_app


def _sdk_error_classes() -> tuple[type[BaseException], ...]:
    try:
        from lark_oapi.scene.registration import (  # type: ignore[import-not-found]
            AppAccessDeniedError,
            AppExpiredError,
            RegisterAppError,
        )
        return (AppExpiredError, AppAccessDeniedError, RegisterAppError)
    except (ImportError, AttributeError):
        return ()


def _classify_registration_error(exc: BaseException, *, cancelled: bool) -> tuple[str, bool]:
    """Return `(kind, is_cancelled)` for real SDK exceptions and lightweight test doubles."""
    cls_names = {c.__name__ for c in type(exc).__mro__}
    sdk_classes = _sdk_error_classes()
    raw_code = str(getattr(exc, "code", "") or "").strip().lower()
    if cancelled or raw_code == "abort":
        return ("cancelled", True)
    if (len(sdk_classes) == 3 and isinstance(exc, sdk_classes[0])) or "AppExpiredError" in cls_names:
        return ("expired", False)
    if (len(sdk_classes) == 3 and isinstance(exc, sdk_classes[1])) or "AppAccessDeniedError" in cls_names:
        return ("denied", False)
    if (len(sdk_classes) == 3 and isinstance(exc, sdk_classes[2])) or "RegisterAppError" in cls_names:
        return ("register_error", False)
    return ("unexpected", False)


def _manual_fallback_hint(lang: str) -> str:
    return i18n.tr(
        "提示：也可改用手动配置：在 `ray setup channels` 中选择手动输入，"
        "或运行 `ray gateway add-channel feishu --env-ref app_id=FEISHU_APP_ID "
        "--env-ref app_secret=FEISHU_APP_SECRET --reload`。",
        "Tip: you can fall back to manual setup via `ray setup channels`, "
        "or run `ray gateway add-channel feishu --env-ref app_id=FEISHU_APP_ID "
        "--env-ref app_secret=FEISHU_APP_SECRET --reload`.",
        lang=lang,
    )


def _resolve_existing_feishu_app(home_root: Path | None) -> tuple[str, str]:
    """Read existing Feishu `(app_id, domain)` from channels.json, optional gateway.json, or env."""
    ch_path = (Path(home_root).expanduser() / "channels.json") if home_root is not None else None
    cfg = ChannelStore(ch_path).adapter_config("feishu")
    app_id = resolve_secret(cfg, "app_id", "app_id_env")
    domain = str(cfg.get("domain") or "").strip().lower()
    if not app_id and home_root is not None:
        gw_path = Path(home_root).expanduser() / "gateway.json"
        if gw_path.is_file():
            try:
                raw = json.loads(gw_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = {}
            fs_node = (
                (raw.get("adapters") or {}).get("feishu")
                if isinstance(raw, dict) and isinstance(raw.get("adapters"), dict)
                else (raw.get("feishu") if isinstance(raw, dict) else {})
            )
            if isinstance(fs_node, dict):
                app_id = resolve_secret(fs_node, "app_id", "app_id_env")
                if not domain:
                    domain = str(fs_node.get("domain") or "").strip().lower()
    if not app_id:
        app_id = str(os.environ.get("FEISHU_APP_ID") or "").strip()
    if not domain:
        domain = str(os.environ.get("FEISHU_DOMAIN") or "").strip().lower()
    return app_id, ("lark" if domain == "lark" else "feishu")


def _filter_supported_kwargs(fn: Callable[..., Any], kwargs: dict[str, Any]) -> dict[str, Any]:
    """Drop optional registration kwargs unsupported by older SDK builds or test doubles."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return kwargs
    params = sig.parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return kwargs
    return {k: v for k, v in kwargs.items() if k in params}


def run_feishu_qr_registration(
    *,
    home_root: Path | None = None,
    brand: str = "feishu",
    bot_name: str = "Ray",
    bot_desc: str | None = None,
    app_id: str | None = None,
    upgrade_scopes: bool = False,
    show_qr: bool = True,
    reload_gateway: bool = True,
    output_fn: Callable[[str], None] | None = None,
    register_fn: Callable[..., dict[str, Any]] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Run Feishu's official QR-code registration flow, persist `0600` config, and auto-pair owner."""
    lang = i18n.resolve_language(home_root)
    t = lambda zh_s, en_s: i18n.tr(zh_s, en_s, lang=lang)
    out_fn = output_fn or (lambda line: print(line, flush=True))

    clean_brand = str(brand or "feishu").strip().lower()
    if clean_brand not in ("feishu", "lark"):
        msg = t(
            f"不支持的飞书品牌区域 `{brand}`，请使用 `feishu` 或 `lark`。",
            f"Unsupported brand `{brand}`; choose `feishu` or `lark`.",
        )
        out_fn(msg)
        return {"ok": False, "platform": "feishu", "error_code": "invalid_brand", "error": msg}

    clean_app_id = str(app_id or "").strip() or None
    if upgrade_scopes and not clean_app_id:
        existing_id, existing_domain = _resolve_existing_feishu_app(home_root)
        if not existing_id:
            msg = t(
                "未找到已配置的飞书 App ID。请传入 `--app-id <cli_...>` 或先运行 `ray gateway feishu-init` 创建机器人。",
                "No configured Feishu App ID found. Pass `--app-id <cli_...>` or run "
                "`ray gateway feishu-init` first.",
            )
            out_fn(msg)
            return {"ok": False, "platform": "feishu", "error_code": "missing_app_id", "error": msg}
        clean_app_id = existing_id
        if clean_brand == "feishu" and existing_domain == "lark":
            clean_brand = "lark"

    effective_brand = clean_brand
    start_domain = LARK_ACCOUNTS_DOMAIN if clean_brand == "lark" else FEISHU_ACCOUNTS_DOMAIN
    clean_name = str(bot_name or "Ray").strip() or "Ray"
    default_desc = t("Ray（文鳐）本地个人 AI 助手", "Ray — always-on local personal AI assistant")
    clean_desc = str(bot_desc).strip() if bot_desc and str(bot_desc).strip() else default_desc
    app_preset = {"name": clean_name, "desc": clean_desc}
    eff_cancel = cancel_event if cancel_event is not None else threading.Event()

    if register_fn is not None:
        reg_fn = register_fn
    else:
        try:
            reg_fn = _load_registration_sdk(lang)
        except _SdkLoadError as exc:
            msg = str(exc)
            out_fn(msg)
            out_fn(_manual_fallback_hint(lang))
            return {"ok": False, "platform": "feishu", "error_code": exc.code, "error": msg}

    last_slow_down: int | None = None

    def on_qr_code(info: dict[str, Any]) -> None:
        url = str((info or {}).get("url") or "").strip()
        try:
            expire_in = int((info or {}).get("expire_in") or 600)
        except (TypeError, ValueError):
            expire_in = 600
        mins = max(1, (expire_in + 59) // 60)
        brand_label = "Lark" if effective_brand == "lark" else t("飞书", "Feishu")
        if clean_app_id:
            header = t(
                f"请使用手机{brand_label}扫码，为已有应用 `{clean_app_id}` 自动补齐权限与事件并授权：",
                f"Scan with mobile {brand_label} to authorize & upgrade existing app `{clean_app_id}`:",
            )
        else:
            header = t(
                f"请使用手机{brand_label}扫码，一键创建并授权「{clean_name}」机器人（自动预配权限、事件与回调）：",
                f"Scan with mobile {brand_label} to create & authorize '{clean_name}' "
                "(scopes, events, and callback are pre-configured):",
            )
        out_fn(header)
        if show_qr and url:
            qr_art = render_terminal_qr(url)
            if qr_art:
                out_fn(qr_art)
        if url:
            out_fn(t(f"授权链接：{url}", f"Verification URL: {url}"))
        out_fn(
            t(
                f"等待扫码确认中… 有效期约 {mins} 分钟（{expire_in}s），按 Ctrl+C 可取消。",
                f"Waiting for scan confirmation… expires in ~{mins} min ({expire_in}s). Press Ctrl+C to cancel.",
            )
        )

    def on_status_change(info: dict[str, Any]) -> None:
        nonlocal effective_brand, last_slow_down
        status = str((info or {}).get("status") or "").strip().lower()
        if not status or status == "polling":
            return
        if status == "domain_switched":
            effective_brand = "lark"
            out_fn(
                t(
                    "检测到国际版租户，已自动切换到 Lark 国际域名（accounts.larksuite.com）继续等待授权…",
                    "Detected international tenant; switched to Lark domain (accounts.larksuite.com)…",
                )
            )
            return
        if status == "slow_down":
            raw_iv = (info or {}).get("interval")
            try:
                iv = int(raw_iv) if raw_iv is not None else None
            except (TypeError, ValueError):
                iv = None
            if iv != last_slow_down:
                last_slow_down = iv
                iv_txt = f" ({iv}s)" if iv is not None else ""
                out_fn(
                    t(
                        f"服务端要求降低轮询频率{iv_txt}，继续等待授权…",
                        f"Server requested slower polling{iv_txt}; continuing to wait…",
                    )
                )
            return
        out_fn(t(f"授权状态：{status}", f"Authorization status: {status}"))

    try:
        reg_kwargs = _filter_supported_kwargs(
            reg_fn,
            {
                "on_qr_code": on_qr_code,
                "on_status_change": on_status_change,
                "source": "ray",
                "cancel_event": eff_cancel,
                "domain": start_domain,
                "lark_domain": LARK_ACCOUNTS_DOMAIN,
                "app_preset": app_preset,
                "addons": copy.deepcopy(DEFAULT_RAY_FEISHU_ADDONS),
                "app_id": clean_app_id,
            },
        )
        result = reg_fn(**reg_kwargs)
    except KeyboardInterrupt:
        eff_cancel.set()
        msg = t("已取消飞书扫码创建与授权。", "Cancelled Feishu QR registration.")
        out_fn(msg)
        out_fn(_manual_fallback_hint(lang))
        return {"ok": False, "platform": "feishu", "cancelled": True, "error": msg}
    except Exception as exc:  # noqa: BLE001
        kind, is_cancelled = _classify_registration_error(exc, cancelled=eff_cancel.is_set())
        if is_cancelled:
            msg = t("已取消飞书扫码创建与授权。", "Cancelled Feishu QR registration.")
            out_fn(msg)
            out_fn(_manual_fallback_hint(lang))
            return {"ok": False, "platform": "feishu", "cancelled": True, "error": msg}
        detail = _sanitize_error(str(getattr(exc, "description", "") or exc))
        if kind == "expired":
            msg = t(
                "扫码二维码已过期，请重新运行 `ray gateway feishu-init` 或改为手动配置。",
                "QR code expired. Re-run `ray gateway feishu-init` or configure credentials manually.",
            )
            out_fn(msg)
            out_fn(_manual_fallback_hint(lang))
            return {"ok": False, "platform": "feishu", "error_code": "expired_token", "error": msg}
        if kind == "denied":
            msg = t(
                "扫码授权被拒绝，未保存任何凭据。",
                "QR authorization was denied; no credentials were saved.",
            )
            out_fn(msg)
            out_fn(_manual_fallback_hint(lang))
            return {"ok": False, "platform": "feishu", "error_code": "access_denied", "error": msg}
        raw_code = str(getattr(exc, "code", "") or "").strip() or "register_failed"
        suffix = f" ({detail})" if detail else ""
        msg = t(
            f"飞书扫码注册失败{suffix}。",
            f"Feishu QR registration failed{suffix}.",
        )
        out_fn(msg)
        out_fn(_manual_fallback_hint(lang))
        return {"ok": False, "platform": "feishu", "error_code": raw_code, "error": msg}

    if not isinstance(result, dict):
        msg = t(
            "飞书扫码注册返回了无效结果，未写入任何配置。",
            "Feishu QR registration returned an unexpected payload; nothing was saved.",
        )
        out_fn(msg)
        return {"ok": False, "platform": "feishu", "error_code": "invalid_response", "error": msg}

    client_id = str(result.get("client_id") or "").strip()
    client_secret = str(result.get("client_secret") or "").strip()
    if not client_id or not client_secret:
        msg = t(
            "飞书扫码注册未返回完整的 App ID / App Secret，未写入任何配置。",
            "Feishu QR registration omitted App ID or App Secret; nothing was saved.",
        )
        out_fn(msg)
        return {"ok": False, "platform": "feishu", "error_code": "incomplete_credentials", "error": msg}

    user_info = result.get("user_info") if isinstance(result.get("user_info"), dict) else {}
    if str(user_info.get("tenant_brand") or "").strip().lower() == "lark":
        effective_brand = "lark"
    owner_open_id = str(user_info.get("open_id") or "").strip()

    ch_path = (Path(home_root).expanduser() / "channels.json") if home_root is not None else None
    store = ChannelStore(ch_path)
    cfg = store.adapter_config("feishu")
    # Clear stale env references or previous bot identity so newly issued QR creds take effect immediately.
    cfg.pop("app_id_env", None)
    cfg.pop("app_secret_env", None)
    cfg.pop("bot_open_id", None)
    cfg["enabled"] = True
    cfg["app_id"] = client_id
    cfg["app_secret"] = client_secret
    if effective_brand == "lark":
        cfg["domain"] = "lark"
    else:
        cfg.pop("domain", None)
    store.set_adapter_config("feishu", cfg)

    owner_paired = False
    if owner_open_id:
        store.allow_owner("feishu", owner_open_id)
        owner_paired = True
    elif upgrade_scopes:
        existing_owners = (store.redacted_status().get("owners") or {}).get("feishu") or []
        owner_paired = bool(existing_owners)

    reloaded = False
    if reload_gateway and home_root is None:
        try:
            from freehand.attach import discover_hub

            reload_res = discover_hub().request("/api/gateway/reload", {})
            reloaded = bool(isinstance(reload_res, dict) and reload_res.get("ok"))
        except Exception:  # noqa: BLE001
            reloaded = False

    app_secret_masked = asst_providers.mask_secret(client_secret)
    owner_open_id_masked = asst_providers.mask_secret(owner_open_id) if owner_open_id else ""

    out_fn(
        t(
            f"✅ 飞书机器人已授权并保存到 `0600` {store.path}。",
            f"✅ Feishu bot authorized and saved to `0600` {store.path}.",
        )
    )
    domain_tail = f" · domain={effective_brand}" if effective_brand == "lark" else ""
    out_fn(f"  App ID: {client_id} · App Secret: {app_secret_masked}{domain_tail}")
    if owner_paired:
        out_fn(
            t(
                f"✅ Owner 已自动配对（{owner_open_id_masked}），无需配对码，直接私聊机器人即可开始对话。",
                f"✅ Owner auto-paired ({owner_open_id_masked}) — no pairing code needed, just DM your bot!",
            )
        )
    else:
        out_fn(
            t(
                "提示：未返回扫码用户 open_id；请私聊机器人获取配对码后执行 `ray gateway approve <CODE>`。",
                "Hint: no user open_id was returned; DM the bot for a pairing code "
                "and run `ray gateway approve <CODE>`.",
            )
        )
    if reloaded:
        out_fn(t("✅ 已热重载运行中的网关。", "✅ Hot-reloaded the running gateway."))

    return {
        "ok": True,
        "platform": "feishu",
        "domain": effective_brand,
        "app_id": client_id,
        "app_secret_masked": app_secret_masked,
        "owner_paired": owner_paired,
        "owner_open_id_masked": owner_open_id_masked,
        "reloaded": reloaded,
        "config_path": str(store.path),
    }


__all__ = [
    "DEFAULT_RAY_FEISHU_ADDONS",
    "FEISHU_ACCOUNTS_DOMAIN",
    "LARK_ACCOUNTS_DOMAIN",
    "RAY_FEISHU_ADDONS",
    "render_terminal_qr",
    "run_feishu_qr_registration",
]
