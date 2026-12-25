"""Encrypted API key storage using Windows Credential Manager + Multi-Key Pool.

Supports multiple keys per vendor for:
  - Google Gemini (gemini)
  - OpenRouter (openrouter)
  - NVIDIA Nemotron / NIM (nvidia)
All secrets stay encrypted in Windows Credential Manager (or DPAPI fallback) — never plaintext.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import json
import os
from typing import Optional

from .config import CONFIG_DIR, NVIDIA_NIM_BASE_URL, VENDOR_ENV_MAP
from .key_pool import KeyPool, POOL_VENDORS

SERVICE_NAME = "ZeroDesktopAI"
DPAPI_FALLBACK_FILE = CONFIG_DIR / "keys.dpapi"


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_protect(data: bytes) -> bytes:
    blob_in = _DATA_BLOB(len(data), ctypes.create_string_buffer(data, len(data)))
    blob_out = _DATA_BLOB()
    crypt32 = ctypes.windll.crypt32
    if not crypt32.CryptProtectData(
        ctypes.byref(blob_in), "ZeroKey", None, None, None, 0, ctypes.byref(blob_out)
    ):
        raise OSError("CryptProtectData failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _dpapi_unprotect(data: bytes) -> bytes:
    blob_in = _DATA_BLOB(len(data), ctypes.create_string_buffer(data, len(data)))
    blob_out = _DATA_BLOB()
    crypt32 = ctypes.windll.crypt32
    if not crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    ):
        raise OSError("CryptUnprotectData failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _try_keyring():
    try:
        import keyring  # type: ignore

        return keyring
    except Exception:
        return None


def _load_dpapi_store() -> dict[str, str]:
    if not DPAPI_FALLBACK_FILE.exists():
        return {}
    try:
        raw = base64.b64decode(DPAPI_FALLBACK_FILE.read_bytes())
        return json.loads(_dpapi_unprotect(raw).decode("utf-8"))
    except Exception:
        return {}


def _save_dpapi_store(store: dict[str, str]) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    enc = base64.b64encode(_dpapi_protect(json.dumps(store).encode("utf-8")))
    tmp = DPAPI_FALLBACK_FILE.with_suffix(".tmp")
    tmp.write_bytes(enc)
    os.replace(tmp, DPAPI_FALLBACK_FILE)


# Low-level single secret primitives (used by KeyPool too)
def _get_raw_secret(name: str) -> Optional[str]:
    kr = _try_keyring()
    if kr is not None:
        try:
            val = kr.get_password(SERVICE_NAME, name)
            if val:
                return val
        except Exception:
            pass
    store = _load_dpapi_store()
    return store.get(name) or None


def _set_raw_secret(name: str, secret: str) -> str:
    kr = _try_keyring()
    if kr is not None:
        try:
            kr.set_password(SERVICE_NAME, name, secret)
            return "Windows Credential Manager"
        except Exception:
            pass
    store = _load_dpapi_store()
    store[name] = secret
    _save_dpapi_store(store)
    return "Windows DPAPI (encrypted)"


def _delete_raw_secret(name: str) -> None:
    kr = _try_keyring()
    if kr is not None:
        try:
            kr.delete_password(SERVICE_NAME, name)
        except Exception:
            pass
    store = _load_dpapi_store()
    if name in store:
        del store[name]
        _save_dpapi_store(store)


# Singleton Multi-Key Pool
key_pool = KeyPool()
_migrated = False
_key_exists_cache: dict[str, tuple[float, bool]] = {}


def _invalidate_key_cache() -> None:
    _key_exists_cache.clear()


def _ensure_migrated() -> None:
    global _migrated
    if _migrated:
        return
    _migrated = True
    for v in POOL_VENDORS:
        if key_pool.count(v) == 0:
            legacy = _get_raw_secret(v)
            if legacy:
                key_pool.migrate_legacy_key(v, legacy)


def get_key(vendor: str, mode: str = "failover") -> str | None:
    """Return the active healthy key for vendor (pool-aware, with legacy + env fallback)."""
    _ensure_migrated()
    v = vendor.strip().lower()
    if v in POOL_VENDORS:
        _, sec = key_pool.pick_key(v, mode=mode)
        if sec:
            return sec
    legacy = _get_raw_secret(v)
    if legacy:
        return legacy
    env_name = VENDOR_ENV_MAP.get(v, "")
    if env_name:
        return os.environ.get(env_name) or None
    return None


def get_keys(vendor: str, mode: str = "failover") -> list[tuple[str, str, str]]:
    """Return ordered list [(key_id, label, secret), ...] for rotation & 429 failover."""
    _ensure_migrated()
    v = vendor.strip().lower()
    if v in POOL_VENDORS:
        ordered = key_pool.get_ordered_keys(v, mode=mode)
        if ordered:
            return ordered
    sec = get_key(v)
    if sec:
        return [("env", "Default", sec)]
    return []


def set_key(vendor: str, secret: str, label: str = "") -> str:
    """Save API key encrypted in Windows Credential Manager (adds to pool for pool vendors)."""
    _ensure_migrated()
    v = vendor.strip().lower()
    secret = (secret or "").strip()
    if not secret:
        delete_key(v)
        return "deleted"
    if v in POOL_VENDORS:
        _, backend = key_pool.add_key(v, secret, label=label)
        _invalidate_key_cache()
        return backend
    res = _set_raw_secret(v, secret)
    _invalidate_key_cache()
    return res


def delete_key(vendor: str) -> None:
    v = vendor.strip().lower()
    _delete_raw_secret(v)
    if v in POOL_VENDORS:
        for entry in list(key_pool.list_entries(v)):
            key_pool.remove_key(v, entry["id"])
    _invalidate_key_cache()


def has_key(vendor: str) -> bool:
    import time as _t

    v = vendor.strip().lower()
    if v in ("fake", "ollama", "lmstudio", "vllm", "local"):
        return True
    if v in POOL_VENDORS and key_pool.count(v) > 0:
        return True
    now = _t.monotonic()
    cached = _key_exists_cache.get(v)
    if cached and (now - cached[0]) < 30.0:
        return cached[1]
    present = bool(get_key(v))
    _key_exists_cache[v] = (now, present)
    return present


def key_status_map() -> dict[str, bool]:
    _ensure_migrated()
    return {v: bool(get_key(v)) for v in ("gemini", "openrouter", "nvidia", "openai", "anthropic", "deepseek")}


def engine_key_env(strictly_free: bool = True, rotation_mode: str = "failover", provider_spec: str = "") -> dict[str, str]:
    """Build environment dict of active healthy keys for direct provider calls."""
    _ensure_migrated()
    env: dict[str, str] = {}
    allowed_vendors = ("gemini", "openrouter", "nvidia") if strictly_free else tuple(VENDOR_ENV_MAP.keys())
    for vendor in allowed_vendors:
        val = get_key(vendor, mode=rotation_mode)
        if not val:
            continue
        if vendor == "nvidia":
            if (provider_spec or "").lower().startswith("nvidia:"):
                env["OPENAI_COMPATIBLE_API_KEY"] = val
                env["ZERO_OPENAI_COMPATIBLE_BASE_URL"] = NVIDIA_NIM_BASE_URL
        else:
            env_name = VENDOR_ENV_MAP.get(vendor, "")
            if env_name:
                env[env_name] = val
    return env


def scrub_secret(text: str) -> str:
    """Redact ALL stored API keys (including every key in every pool) from logs/errors."""
    _ensure_migrated()
    out = text or ""
    secrets_to_hide = key_pool.all_secrets_for_redaction()
    for v in ("gemini", "openrouter", "nvidia", "openai", "anthropic", "deepseek"):
        val = _get_raw_secret(v)
        if val and len(val) >= 8:
            secrets_to_hide.append(val)
    for sec in secrets_to_hide:
        if sec in out:
            out = out.replace(sec, "[API_KEY_REDACTED]")
    return out
