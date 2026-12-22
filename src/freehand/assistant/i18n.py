"""Lightweight stdlib-only system-language resolver for Ray (`zh` / `en`).

Resolution priority:
1. Environment override: `RAY_LANG` (or `FREEHAND_LANG` when `RAY_LANG` is unset/empty).
2. Persistent preference: `$FREEHAND_ASSISTANT_HOME/assistant.json["language"]` (`"auto"|"zh"|"en"`).
3. System locale detection:
   - Explicit non-generic POSIX env vars (`LC_ALL`, `LC_MESSAGES`, `LANG`, `LANGUAGE`).
   - On macOS: `~/Library/Preferences/.GlobalPreferences.plist` (`AppleLanguages`), with a cached
     `defaults read -g AppleLanguages` fallback when the plist cannot be read.
   - On Windows: `ctypes.windll.kernel32.GetUserDefaultUILanguage()` mapped via `locale.windows_locale`.
   - On Linux/other POSIX: `/etc/locale.conf` and `/etc/default/locale`, then `locale.getlocale()`.
4. Final fallback: `"zh"`.
"""
from __future__ import annotations

import ctypes
import locale
import os
import plistlib
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from freehand.assistant import home as assistant_home

SUPPORTED_LANGUAGES: tuple[str, ...] = ("zh", "en")
VALID_PREFERENCES: tuple[str, ...] = ("auto", "zh", "en")

_GENERIC_LOCALES = frozenset({
    "",
    "c",
    "posix",
    "c.utf-8",
    "c.utf8",
    "posix.utf-8",
    "posix.utf8",
    "utf-8",
    "utf8",
})
_POSIX_ENV_ORDER: tuple[str, ...] = ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE")
_LINUX_LOCALE_FILES: tuple[Path, ...] = (Path("/etc/locale.conf"), Path("/etc/default/locale"))
_DEFAULTS_CACHE_TTL_S = 60.0
_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]*")

_CACHE_LOCK = threading.Lock()
_MACOS_PLIST_CACHE: dict[str, tuple[int, str | None]] = {}
_MACOS_DEFAULTS_CACHE: dict[str, tuple[float, str | None]] = {}
_LINUX_LOCALE_CACHE: dict[str, tuple[int, str | None]] = {}


def _resolve_home_root(home: Path | str | Any | None) -> Path:
    if home is None:
        return assistant_home._resolve_home_path()
    if isinstance(home, (str, Path, os.PathLike)):
        return Path(os.fspath(home)).expanduser()
    root = getattr(home, "root", None)
    if root is not None:
        return Path(root).expanduser()
    return assistant_home._resolve_home_path()


def _normalize_override(raw: Any) -> str | None:
    """Normalize an explicit override (`RAY_LANG`, `FREEHAND_LANG`, or `assistant.json["language"]`)."""
    val = str(raw or "").strip().lower()
    if not val:
        return None
    if val in ("auto", "system", "default"):
        return "auto"
    if val.startswith("zh") or val in ("chinese", "cn", "中文", "简体中文", "繁体中文", "zh_cn", "zh-cn"):
        return "zh"
    if val.startswith("en") or val in ("english", "英文", "英语"):
        return "en"
    return None


def _classify_locale_token(raw: Any) -> str | None:
    """Classify a POSIX/BCP-47 locale value into `'zh'`, `'en'`, or `None` when unset/generic."""
    val = str(raw or "").strip()
    if not val:
        return None
    low = val.lower()
    if low in _GENERIC_LOCALES:
        return None
    # Strip encoding/modifier suffixes such as `.UTF-8` or `@euro`.
    base = low.split("@", 1)[0].split(".", 1)[0].strip()
    if base in _GENERIC_LOCALES:
        return None
    if base == "zh" or base.startswith(("zh_", "zh-")):
        return "zh"
    return "en"


def _classify_apple_language(raw: Any) -> str | None:
    val = str(raw or "").strip().lower()
    if not val:
        return None
    if val == "zh" or val.startswith(("zh-", "zh_")):
        return "zh"
    return "en"


def _macos_global_prefs_path() -> Path:
    return Path.home() / "Library" / "Preferences" / ".GlobalPreferences.plist"


def _read_macos_defaults_languages() -> str | None:
    try:
        proc = subprocess.run(
            ["defaults", "read", "-g", "AppleLanguages"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    for match in _TOKEN_RE.finditer(proc.stdout or ""):
        token = match.group(0)
        classified = _classify_apple_language(token)
        if classified is not None:
            return classified
    return None


def _detect_macos_language() -> str | None:
    plist_path = _macos_global_prefs_path()
    cache_key = str(plist_path)
    try:
        mtime_ns = plist_path.stat().st_mtime_ns
    except OSError:
        mtime_ns = -1

    if mtime_ns >= 0:
        with _CACHE_LOCK:
            cached = _MACOS_PLIST_CACHE.get(cache_key)
            if cached is not None and cached[0] == mtime_ns:
                return cached[1]
        try:
            with plist_path.open("rb") as fh:
                data = plistlib.load(fh)
        except (OSError, plistlib.InvalidFileException, ValueError, TypeError):
            data = None
        if isinstance(data, dict):
            langs = data.get("AppleLanguages")
            resolved: str | None = None
            if isinstance(langs, (list, tuple)):
                for item in langs:
                    resolved = _classify_apple_language(item)
                    if resolved is not None:
                        break
            with _CACHE_LOCK:
                _MACOS_PLIST_CACHE[cache_key] = (mtime_ns, resolved)
            return resolved

    now = time.monotonic()
    with _CACHE_LOCK:
        def_cached = _MACOS_DEFAULTS_CACHE.get(cache_key)
        if def_cached is not None and (now - def_cached[0]) < _DEFAULTS_CACHE_TTL_S:
            return def_cached[1]
    resolved = _read_macos_defaults_languages()
    with _CACHE_LOCK:
        _MACOS_DEFAULTS_CACHE[cache_key] = (now, resolved)
    return resolved


def _parse_locale_file(path: Path) -> str | None:
    values: dict[str, str] = {}
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].lstrip()
        if "=" not in stripped:
            continue
        key, _, val = stripped.partition("=")
        key = key.strip().upper()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1].strip()
        if key in _POSIX_ENV_ORDER:
            values[key] = val
    for key in _POSIX_ENV_ORDER:
        raw = values.get(key, "")
        if key == "LANGUAGE":
            for part in raw.split(":"):
                lang = _classify_locale_token(part)
                if lang is not None:
                    return lang
        else:
            lang = _classify_locale_token(raw)
            if lang is not None:
                return lang
    return None


def _detect_linux_language() -> str | None:
    for path in _LINUX_LOCALE_FILES:
        cache_key = str(path)
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            continue
        with _CACHE_LOCK:
            cached = _LINUX_LOCALE_CACHE.get(cache_key)
            if cached is not None and cached[0] == mtime_ns:
                if cached[1] is not None:
                    return cached[1]
                continue
        resolved = _parse_locale_file(path)
        with _CACHE_LOCK:
            _LINUX_LOCALE_CACHE[cache_key] = (mtime_ns, resolved)
        if resolved is not None:
            return resolved
    try:
        loc_name, _enc = locale.getlocale()
    except (ValueError, TypeError):
        loc_name = None
    return _classify_locale_token(loc_name)


def clear_system_language_cache() -> None:
    """Clear in-memory OS locale caches (useful in tests)."""
    with _CACHE_LOCK:
        _MACOS_PLIST_CACHE.clear()
        _MACOS_DEFAULTS_CACHE.clear()
        _LINUX_LOCALE_CACHE.clear()


def _detect_posix_env_language() -> str | None:
    for key in _POSIX_ENV_ORDER:
        raw = os.environ.get(key, "")
        if key == "LANGUAGE":
            for part in raw.split(":"):
                lang = _classify_locale_token(part)
                if lang is not None:
                    return lang
        else:
            lang = _classify_locale_token(raw)
            if lang is not None:
                return lang
    return None


def _detect_windows_language() -> str | None:
    """Detect Windows UI language via `GetUserDefaultUILanguage()` (`en*` -> `'en'`, else `'zh'`)."""
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None
    try:
        lang_id = int(windll.kernel32.GetUserDefaultUILanguage())
    except (OSError, AttributeError, ValueError, TypeError):
        return None
    loc_name = locale.windows_locale.get(lang_id)
    if not loc_name:
        return "zh"
    low = str(loc_name).strip().lower()
    if low == "en" or low.startswith(("en_", "en-")):
        return "en"
    if low == "zh" or low.startswith(("zh_", "zh-")):
        return "zh"
    return "zh"


def detect_system_language() -> str:
    """Detect OS UI language (`'zh'` or `'en'`), handling `C.UTF-8` shells, launchd, and Windows UI culture."""
    posix_lang = _detect_posix_env_language()
    if posix_lang is not None:
        return posix_lang
    if sys.platform == "darwin":
        mac_lang = _detect_macos_language()
        if mac_lang is not None:
            return mac_lang
    elif sys.platform == "win32":
        return _detect_windows_language() or "zh"
    else:
        linux_lang = _detect_linux_language()
        if linux_lang is not None:
            return linux_lang
    return "zh"


def active_env_override() -> tuple[str, str] | None:
    """Return `(var_name, normalized_value)` when `RAY_LANG` or `FREEHAND_LANG` pins `zh`/`en`."""
    ray_raw = os.environ.get("RAY_LANG")
    if ray_raw is not None and ray_raw.strip():
        norm = _normalize_override(ray_raw)
        if norm in SUPPORTED_LANGUAGES:
            return ("RAY_LANG", norm)
        if norm == "auto":
            return None
    fh_raw = os.environ.get("FREEHAND_LANG")
    if fh_raw is not None and fh_raw.strip():
        norm = _normalize_override(fh_raw)
        if norm in SUPPORTED_LANGUAGES:
            return ("FREEHAND_LANG", norm)
    return None


def get_language_preference(home: Path | str | Any | None = None) -> str:
    """Strictly read-only lookup of `assistant.json['language']` (`'auto'`, `'zh'`, or `'en'`)."""
    root = _resolve_home_root(home)
    data = assistant_home._read_json(root / "assistant.json")
    norm = _normalize_override(data.get("language"))
    return norm if norm in VALID_PREFERENCES else "auto"


def set_language_preference(home: Path | str | Any | None, value: str) -> str:
    """Atomically update `assistant.json['language']`, preserving all other keys (mode 0600)."""
    norm = _normalize_override(value)
    if norm not in VALID_PREFERENCES:
        raise ValueError(f"Unsupported language {value!r}; expected auto, zh, or en.")
    root = _resolve_home_root(home)
    target = root / "assistant.json"
    with assistant_home._LOCK:
        data = assistant_home._read_json(target)
        data["language"] = norm
        data["updated"] = time.time()
        assistant_home.atomic_write_json(target, data, mode=0o600)
    return norm


def resolve_language(home: Path | str | Any | None = None) -> str:
    """Resolve effective UI language (`'zh'` or `'en'`) using strict override -> pref -> OS priority."""
    ray_raw = os.environ.get("RAY_LANG")
    if ray_raw is not None and ray_raw.strip():
        norm = _normalize_override(ray_raw)
        if norm in SUPPORTED_LANGUAGES:
            return norm
        if norm == "auto":
            pref = get_language_preference(home)
            return pref if pref in SUPPORTED_LANGUAGES else detect_system_language()
    else:
        fh_raw = os.environ.get("FREEHAND_LANG")
        if fh_raw is not None and fh_raw.strip():
            norm = _normalize_override(fh_raw)
            if norm in SUPPORTED_LANGUAGES:
                return norm
    pref = get_language_preference(home)
    if pref in SUPPORTED_LANGUAGES:
        return pref
    return detect_system_language()


def is_zh(home: Path | str | Any | None = None) -> bool:
    """Return True when the effective UI language resolves to Chinese (`'zh'`)."""
    return resolve_language(home) == "zh"


def tr(
    zh: str,
    en: str,
    *,
    lang: str | None = None,
    home: Path | str | Any | None = None,
) -> str:
    """Select Chinese or English string based on explicit *lang* or `resolve_language(home)`."""
    eff = lang if lang in SUPPORTED_LANGUAGES else resolve_language(home)
    return zh if eff == "zh" else en


def format_failover_notice(
    primary: str,
    fallback: str,
    *,
    lang: str | None = None,
    home: Path | str | Any | None = None,
) -> str:
    return tr(
        f"⚠️ 主模型 {primary} 暂不可用，已自动降级到备用模型 {fallback} 完成本次回复",
        f"⚠️ Primary model {primary} is unavailable; automatically fell back to {fallback} for this reply.",
        lang=lang,
        home=home,
    )


def format_recovery_notice(
    primary: str,
    *,
    lang: str | None = None,
    home: Path | str | Any | None = None,
) -> str:
    return tr(
        f"✅ 主模型 {primary} 已恢复",
        f"✅ Primary model {primary} has recovered.",
        lang=lang,
        home=home,
    )


__all__ = [
    "SUPPORTED_LANGUAGES",
    "VALID_PREFERENCES",
    "active_env_override",
    "clear_system_language_cache",
    "detect_system_language",
    "format_failover_notice",
    "format_recovery_notice",
    "get_language_preference",
    "is_zh",
    "resolve_language",
    "set_language_preference",
    "tr",
]
