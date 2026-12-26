"""Hardcoded Python security gate, owner allowlist, one-time pairing codes, and chat bindings.

This gate always runs in Python before any Controller or LLM call:
- Unknown DM senders are denied by default and issued a short-lived one-time pairing code.
- Non-owner messages in group chats are silently ignored.
- Owner DMs route to the canonical assistant session; owner group chats route via explicit bindings.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from freehand.assistant import home as assistant_home
from freehand.gateway.types import InboundMessage

PAIRING_TTL_S = 15 * 60
PAIRING_MAX_PENDING = 20
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_SECRET_KEYS = (
    "secret", "token", "app_secret", "bot_token", "app_token",
    "client_secret", "api_key", "encrypt_key", "verification_token", "password",
)


@dataclass
class AuthDecision:
    allowed: bool
    reason: str
    challenge_code: str | None = None
    reply_text: str | None = None


def resolve_secret(cfg: dict[str, Any], key: str, env_key: str | None = None) -> str:
    """Resolve a credential from env_key, ${VAR} indirection, or direct config value."""
    if env_key:
        env_name = cfg.get(env_key)
        if isinstance(env_name, str) and env_name.strip():
            value = os.environ.get(env_name.strip(), "").strip()
            if value:
                return value
    raw = cfg.get(key)
    if not isinstance(raw, str):
        return ""
    raw = raw.strip()
    match = re.fullmatch(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", raw)
    if match:
        return os.environ.get(match.group(1), "").strip()
    return raw


def _new_code() -> str:
    chars = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
    return f"{chars[:4]}-{chars[4:]}"


def _normalize_code(code: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]", "", code or "").upper()
    if len(cleaned) == 8:
        return f"{cleaned[:4]}-{cleaned[4:]}"
    return cleaned


def _default_data() -> dict[str, Any]:
    return {
        "owners": {},
        "pairings": {},
        "bindings": {},
        "adapters": {},
        "primary_dm": None,
        "owner_dms": {},
    }


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            kl = str(k).lower()
            if any(s in kl for s in _SECRET_KEYS) and not kl.endswith("_env"):
                out[k] = "<configured>" if v else ""
            else:
                out[k] = _redact(v)
        return out
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


class ChannelStore:
    """Thread-safe store persisted in $FREEHAND_ASSISTANT_HOME/channels.json (0600)."""

    def __init__(self, path: Path | None = None) -> None:
        self._explicit_path = path
        self._lock = threading.RLock()
        self._mtime_ns: int = -1
        self._data: dict[str, Any] = _default_data()

    @property
    def path(self) -> Path:
        return self._explicit_path if self._explicit_path is not None else assistant_home.channels_config_path()

    def _reload_if_changed(self) -> None:
        path = self.path
        try:
            st = path.stat()
            mtime_ns = st.st_mtime_ns
        except OSError:
            self._data = _default_data()
            self._mtime_ns = -1
            return
        if mtime_ns == self._mtime_ns:
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return
        if not isinstance(raw, dict):
            return
        data = _default_data()
        for key in ("owners", "pairings", "bindings", "adapters", "owner_dms"):
            if isinstance(raw.get(key), dict):
                data[key] = raw[key]
        if isinstance(raw.get("primary_dm"), dict):
            data["primary_dm"] = dict(raw["primary_dm"])
        self._data = data
        self._mtime_ns = mtime_ns

    def _save(self) -> None:
        path = self.path
        assistant_home.atomic_write_json(path, self._data, mode=0o600)
        try:
            self._mtime_ns = path.stat().st_mtime_ns
        except OSError:
            self._mtime_ns = -1

    def _prune_pairings(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        pairings = self._data.setdefault("pairings", {})
        expired = [code for code, rec in pairings.items()
                   if not isinstance(rec, dict) or float(rec.get("expires_at") or 0) <= now]
        for code in expired:
            pairings.pop(code, None)
        return bool(expired)

    def is_owner(self, platform: str, user_id: str) -> bool:
        if not platform or not user_id:
            return False
        needle = str(user_id).strip().lower() if platform == "email" else str(user_id).strip()
        with self._lock:
            self._reload_if_changed()
            owners = self._data.get("owners", {}).get(platform)
            if not isinstance(owners, list):
                return False
            normalized = {str(x).strip().lower() if platform == "email" else str(x).strip() for x in owners}
            return needle in normalized

    def allow_owner(self, platform: str, user_id: str) -> bool:
        platform, user_id = str(platform).strip(), str(user_id).strip()
        if not platform or not user_id:
            raise ValueError("platform and user_id are required")
        with self._lock:
            self._reload_if_changed()
            owners = self._data.setdefault("owners", {}).setdefault(platform, [])
            if user_id in owners:
                return False
            owners.append(user_id)
            self._save()
            return True

    def revoke_owner(self, platform: str, user_id: str) -> bool:
        platform, user_id = str(platform).strip(), str(user_id).strip()
        with self._lock:
            self._reload_if_changed()
            owners = self._data.get("owners", {}).get(platform)
            if not isinstance(owners, list) or user_id not in owners:
                return False
            owners.remove(user_id)
            if not owners:
                self._data["owners"].pop(platform, None)
            self._save()
            return True

    def create_pairing_code(
        self,
        platform: str = "any",
        user_id: str = "",
        *,
        sender_name: str = "",
        chat_id: str = "",
        ttl_s: float = PAIRING_TTL_S,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            self._reload_if_changed()
            self._prune_pairings(now)
            pairings = self._data.setdefault("pairings", {})
            # Reuse an unexpired code for the same sender so repeated DMs don't exhaust the cap.
            if user_id:
                for code, rec in pairings.items():
                    if rec.get("platform") == platform and rec.get("user_id") == user_id:
                        return {"code": code, **rec}
            while len(pairings) >= PAIRING_MAX_PENDING:
                oldest = min(pairings.items(), key=lambda kv: float(kv[1].get("created_at") or 0))[0]
                pairings.pop(oldest, None)
            code = _new_code()
            while code in pairings:
                code = _new_code()
            record = {
                "platform": str(platform).strip() or "any",
                "user_id": str(user_id).strip(),
                "sender_name": str(sender_name)[:80],
                "chat_id": str(chat_id),
                "created_at": now,
                "expires_at": now + max(60.0, float(ttl_s)),
            }
            pairings[code] = record
            self._save()
            return {"code": code, **record}

    def approve_code(self, code: str, *, platform: str = "", user_id: str = "") -> dict[str, Any]:
        normalized = _normalize_code(code)
        now = time.time()
        with self._lock:
            self._reload_if_changed()
            expired = self._prune_pairings(now)
            pairings = self._data.setdefault("pairings", {})
            rec = pairings.pop(normalized, None)
            if rec is None:
                if expired:
                    self._save()
                raise ValueError(f"Unknown or expired pairing code: {code!r}")
            target_platform = str(platform or rec.get("platform") or "").strip()
            target_user = str(user_id or rec.get("user_id") or "").strip()
            if not target_platform or target_platform == "any" or not target_user:
                pairings[normalized] = rec
                raise ValueError("This pairing code is not bound to a sender; specify platform and user_id.")
            owners = self._data.setdefault("owners", {}).setdefault(target_platform, [])
            if target_user not in owners:
                owners.append(target_user)
            self._save()
            return {"code": normalized, "platform": target_platform, "user_id": target_user}

    def pending_pairings(self) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            self._reload_if_changed()
            if self._prune_pairings(now):
                self._save()
            rows = [{"code": code, **rec} for code, rec in self._data.get("pairings", {}).items()]
            rows.sort(key=lambda r: float(r.get("created_at") or 0), reverse=True)
            return rows

    def authorize(self, msg: InboundMessage) -> AuthDecision:
        """Enforce default-deny DM pairing and silent non-owner group isolation.

        Peer bots explicitly allowlisted via adapter config ``peer_bot_open_ids``
        are permitted in group chats only when they explicitly @-mention this bot.
        Bot DMs and unmentioned group chatter remain denied.
        """
        if self.is_owner(msg.platform, msg.sender_id):
            return AuthDecision(allowed=True, reason="owner_dm" if msg.is_dm else "owner_group")
        if not msg.is_dm:
            if getattr(msg, "is_bot", False) and getattr(msg, "mentioned_bot", False):
                cfg = self.adapter_config(msg.platform) or {}
                raw_peers = cfg.get("peer_bot_open_ids")
                peers: set[str] = set()
                if isinstance(raw_peers, str):
                    peers = {p.strip() for p in raw_peers.split(",") if p.strip()}
                elif isinstance(raw_peers, (list, tuple, set, frozenset)):
                    peers = {str(p).strip() for p in raw_peers if str(p or "").strip()}
                self_ids: set[str] = set()
                bot_oid = str(cfg.get("bot_open_id") or "").strip()
                if bot_oid:
                    self_ids.add(bot_oid)
                raw_self = cfg.get("self_open_ids")
                if isinstance(raw_self, str):
                    self_ids.update(p.strip() for p in raw_self.split(",") if p.strip())
                elif isinstance(raw_self, (list, tuple, set, frozenset)):
                    self_ids.update(str(p).strip() for p in raw_self if str(p or "").strip())
                if peers and msg.sender_id in peers and msg.sender_id not in self_ids:
                    return AuthDecision(allowed=True, reason="peer_bot_group_mention")
            return AuthDecision(allowed=False, reason="group_non_owner_ignored", reply_text=None)
        if getattr(msg, "is_bot", False):
            return AuthDecision(allowed=False, reason="bot_dm_ignored", reply_text=None)
        rec = self.create_pairing_code(
            msg.platform,
            msg.sender_id,
            sender_name=msg.sender_name,
            chat_id=msg.chat_id,
        )
        code = rec["code"]
        reply = (
            f"Access denied: sender `{msg.sender_id}` is not paired with this assistant.\n"
            f"Pairing code: `{code}` (expires in 15 min).\n"
            f"Approve on the host with:\n"
            f"```sh\nfreehand gateway approve {code}\n```"
        )
        return AuthDecision(
            allowed=False,
            reason="pairing_required",
            challenge_code=code,
            reply_text=reply,
        )

    @staticmethod
    def _binding_key(platform: str, chat_id: str) -> str:
        return f"{platform}:{chat_id}"

    def bind_chat(
        self,
        platform: str,
        chat_id: str,
        mode: str,
        *,
        path: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        if mode not in ("canonical", "project"):
            raise ValueError("mode must be 'canonical' or 'project'")
        record: dict[str, Any] = {
            "platform": str(platform),
            "chat_id": str(chat_id),
            "mode": mode,
            "updated": time.time(),
        }
        if mode == "project":
            if not path:
                raise ValueError("project binding requires a directory path")
            resolved = Path(path).expanduser().resolve()
            if not resolved.is_dir():
                raise ValueError(f"Directory does not exist: {resolved}")
            record["path"] = str(resolved)
        if session_id:
            record["session_id"] = str(session_id)
        with self._lock:
            self._reload_if_changed()
            self._data.setdefault("bindings", {})[self._binding_key(platform, chat_id)] = record
            self._save()
        return dict(record)

    def unbind_chat(self, platform: str, chat_id: str) -> bool:
        key = self._binding_key(platform, chat_id)
        with self._lock:
            self._reload_if_changed()
            removed = self._data.get("bindings", {}).pop(key, None)
            if removed is None:
                return False
            self._save()
            return True

    def get_binding(self, platform: str, chat_id: str) -> dict[str, Any] | None:
        key = self._binding_key(platform, chat_id)
        with self._lock:
            self._reload_if_changed()
            rec = self._data.get("bindings", {}).get(key)
            return dict(rec) if isinstance(rec, dict) else None

    def update_binding_session(self, platform: str, chat_id: str, session_id: str) -> None:
        key = self._binding_key(platform, chat_id)
        with self._lock:
            self._reload_if_changed()
            rec = self._data.get("bindings", {}).get(key)
            if isinstance(rec, dict):
                rec["session_id"] = str(session_id)
                rec["updated"] = time.time()
                self._save()

    def adapter_config(self, platform: str) -> dict[str, Any]:
        with self._lock:
            self._reload_if_changed()
            cfg = self._data.get("adapters", {}).get(platform)
            return dict(cfg) if isinstance(cfg, dict) else {}

    def set_adapter_config(self, platform: str, cfg: dict[str, Any]) -> None:
        with self._lock:
            self._reload_if_changed()
            self._data.setdefault("adapters", {})[platform] = dict(cfg)
            self._save()

    def remove_adapter_config(self, platform: str) -> bool:
        plat = str(platform or "").strip()
        with self._lock:
            self._reload_if_changed()
            removed = self._data.get("adapters", {}).pop(plat, None)
            if removed is None:
                return False
            self._save()
            return True

    def record_owner_dm(self, platform: str, chat_id: str, *, user_id: str = "") -> None:
        plat, cid = str(platform or "").strip(), str(chat_id or "").strip()
        if not plat or not cid:
            return
        now = time.time()
        entry = {
            "platform": plat,
            "chat_id": cid,
            "user_id": str(user_id or "").strip(),
            "updated_at": now,
            "last_active_at": now,
        }
        with self._lock:
            self._reload_if_changed()
            owner_dms = self._data.setdefault("owner_dms", {})
            owner_dms[plat] = {
                "chat_id": cid,
                "user_id": entry["user_id"],
                "updated_at": now,
                "last_active_at": now,
            }
            self._data["primary_dm"] = entry
            self._save()

    def primary_owner_dm(self) -> dict[str, Any] | None:
        with self._lock:
            self._reload_if_changed()
            raw = self._data.get("primary_dm")
            return dict(raw) if isinstance(raw, dict) and raw.get("platform") and raw.get("chat_id") else None

    def owner_dms(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            self._reload_if_changed()
            raw = self._data.get("owner_dms")
            if not isinstance(raw, dict):
                return {}
            return {
                str(k): dict(v)
                for k, v in raw.items()
                if isinstance(v, dict) and v.get("chat_id")
            }

    def redacted_status(self) -> dict[str, Any]:
        with self._lock:
            self._reload_if_changed()
            if self._prune_pairings():
                self._save()
            owners = {p: list(ids) for p, ids in self._data.get("owners", {}).items() if isinstance(ids, list)}
            bindings = dict(self._data.get("bindings", {}))
            pairings = [{"code": code, **rec} for code, rec in self._data.get("pairings", {}).items()]
            pairings.sort(key=lambda r: float(r.get("created_at") or 0), reverse=True)
            adapters_cfg = _redact(self._data.get("adapters", {}))
            primary_dm = (
                dict(self._data["primary_dm"])
                if isinstance(self._data.get("primary_dm"), dict)
                else None
            )
        return {
            "config_path": str(self.path),
            "owners": owners,
            "pairings": pairings,
            "bindings": bindings,
            "adapters_config": adapters_cfg,
            "primary_dm": primary_dm,
        }
