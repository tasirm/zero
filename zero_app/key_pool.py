"""Encrypted Multi-Key Pool for Gemini, Groq, and NVIDIA Nemotron (NIM).

- Secrets are stored ONLY in Windows Credential Manager (or DPAPI encrypted fallback).
- Non-secret metadata (id, label, usage today, cooldown, status) lives in ~/.zero-ai/key_pool.json.
- Supports both Failover and Round-Robin rotation across healthy keys.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .config import CONFIG_DIR

POOL_META_FILE = CONFIG_DIR / "key_pool.json"
POOL_VENDORS = ("gemini", "groq", "nvidia")


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _mask_key(secret: str) -> str:
    s = (secret or "").strip()
    if len(s) <= 8:
        return "••••"
    return f"{s[:4]}••••{s[-4:]}"


class KeyPool:
    """Thread-safe encrypted pool supporting multiple keys per vendor."""

    def __init__(self, meta_path: Path = POOL_META_FILE) -> None:
        self.meta_path = meta_path
        self._lock = threading.Lock()
        self._rr_idx: dict[str, int] = {}
        self._active_id: dict[str, str] = {}
        self._data: dict[str, Any] = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.meta_path.exists():
            return {"day": _today_utc(), "vendors": {v: [] for v in POOL_VENDORS}}
        try:
            data = json.loads(self.meta_path.read_text(encoding="utf-8"))
            if data.get("day") != _today_utc():
                for v_list in (data.get("vendors") or {}).values():
                    for item in v_list:
                        item["used_today"] = 0
                data["day"] = _today_utc()
            vendors = data.setdefault("vendors", {})
            # Migration: drop removed vendors (openrouter) + their secrets.
            for v in list(vendors):
                if v not in POOL_VENDORS:
                    for item in vendors.pop(v) or []:
                        try:
                            self._delete_secret(v, item.get("id", ""))
                        except Exception:
                            pass
            for v in POOL_VENDORS:
                vendors.setdefault(v, [])
            return data
        except Exception:
            return {"day": _today_utc(), "vendors": {v: [] for v in POOL_VENDORS}}

    def _save(self) -> None:
        self.meta_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.meta_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
        os.replace(tmp, self.meta_path)

    def _ensure_today(self) -> None:
        today = _today_utc()
        if self._data.get("day") != today:
            self._data["day"] = today
            for v_list in self._data.get("vendors", {}).values():
                for item in v_list:
                    item["used_today"] = 0
            self._save()

    @staticmethod
    def _entry_secret_name(vendor: str, key_id: str) -> str:
        return f"pool:{vendor}:{key_id}"

    def _read_secret(self, vendor: str, key_id: str) -> Optional[str]:
        from .credentials import _get_raw_secret

        return _get_raw_secret(self._entry_secret_name(vendor, key_id))

    def _write_secret(self, vendor: str, key_id: str, secret: str) -> str:
        from .credentials import _set_raw_secret

        return _set_raw_secret(self._entry_secret_name(vendor, key_id), secret)

    def _delete_secret(self, vendor: str, key_id: str) -> None:
        from .credentials import _delete_raw_secret

        _delete_raw_secret(self._entry_secret_name(vendor, key_id))

    def migrate_legacy_key(self, vendor: str, legacy_secret: str) -> None:
        """Auto-import an existing single key once without losing it."""
        v = vendor.strip().lower()
        if v not in POOL_VENDORS or not legacy_secret:
            return
        with self._lock:
            items = self._data["vendors"].setdefault(v, [])
            if items:
                return
            key_id = secrets.token_hex(6)
            self._write_secret(v, key_id, legacy_secret)
            items.append({
                "id": key_id,
                "label": "Key #1",
                "masked": _mask_key(legacy_secret),
                "added_ts": time.time(),
                "used_today": 0,
                "cooldown_until": 0.0,
                "last_status": "OK",
            })
            self._save()

    def add_key(self, vendor: str, secret: str, label: str = "") -> tuple[str, str]:
        """Add an encrypted key to vendor pool. Returns (key_id, storage_backend)."""
        v = vendor.strip().lower()
        sec = (secret or "").strip()
        if v not in POOL_VENDORS or not sec:
            raise ValueError("Invalid vendor or empty key")
        with self._lock:
            items = self._data["vendors"].setdefault(v, [])
            # Avoid duplicate identical keys
            for it in items:
                existing = self._read_secret(v, it["id"])
                if existing == sec:
                    if label.strip():
                        it["label"] = label.strip()[:32]
                        self._save()
                    return it["id"], "already in pool"
            key_id = secrets.token_hex(6)
            backend = self._write_secret(v, key_id, sec)
            lbl = label.strip()[:32] or f"Key #{len(items) + 1}"
            items.append({
                "id": key_id,
                "label": lbl,
                "masked": _mask_key(sec),
                "added_ts": time.time(),
                "used_today": 0,
                "cooldown_until": 0.0,
                "last_status": "OK",
            })
            self._save()
            return key_id, backend

    def remove_key(self, vendor: str, key_id: str) -> bool:
        v = vendor.strip().lower()
        with self._lock:
            items = self._data["vendors"].get(v, [])
            new_items = [it for it in items if it.get("id") != key_id]
            if len(new_items) == len(items):
                return False
            self._delete_secret(v, key_id)
            self._data["vendors"][v] = new_items
            if self._active_id.get(v) == key_id:
                self._active_id.pop(v, None)
            self._save()
            return True

    def list_entries(self, vendor: str) -> list[dict[str, Any]]:
        v = vendor.strip().lower()
        now = time.time()
        with self._lock:
            self._ensure_today()
            out = []
            for it in self._data["vendors"].get(v, []):
                cd = max(0, int(float(it.get("cooldown_until", 0.0)) - now))
                out.append({
                    "id": it["id"],
                    "label": it.get("label", "Key"),
                    "masked": it.get("masked", "••••"),
                    "used_today": int(it.get("used_today", 0)),
                    "cooldown_s": cd,
                    "last_status": f"429 ({cd}s)" if cd > 0 else it.get("last_status", "OK"),
                    "active": self._active_id.get(v) == it["id"],
                })
            return out

    def count(self, vendor: str) -> int:
        with self._lock:
            return len(self._data["vendors"].get(vendor.strip().lower(), []))

    def healthy_count(self, vendor: str) -> int:
        now = time.time()
        with self._lock:
            return sum(
                1 for it in self._data["vendors"].get(vendor.strip().lower(), [])
                if float(it.get("cooldown_until", 0.0)) <= now
            )

    def get_ordered_keys(self, vendor: str, mode: str = "failover") -> list[tuple[str, str, str]]:
        """Return [(key_id, label, secret), ...] with healthy keys first.
        In round-robin mode, advances the starting index every call so traffic balances evenly."""
        v = vendor.strip().lower()
        now = time.time()
        with self._lock:
            self._ensure_today()
            items = list(self._data["vendors"].get(v, []))
            if not items:
                return []
            healthy = [it for it in items if float(it.get("cooldown_until", 0.0)) <= now]
            pool = healthy if healthy else sorted(items, key=lambda x: float(x.get("cooldown_until", 0.0)))
            if mode == "round-robin" and len(pool) > 1:
                idx = self._rr_idx.get(v, 0) % len(pool)
                self._rr_idx[v] = (idx + 1) % len(pool)
                pool = pool[idx:] + pool[:idx]
            result: list[tuple[str, str, str]] = []
            for it in pool:
                sec = self._read_secret(v, it["id"])
                if sec:
                    result.append((it["id"], it.get("label", "Key"), sec))
            if result:
                self._active_id[v] = result[0][0]
            return result

    def pick_key(self, vendor: str, mode: str = "failover") -> tuple[Optional[str], Optional[str]]:
        """Return (key_id, secret) for the next best key."""
        ordered = self.get_ordered_keys(vendor, mode=mode)
        if not ordered:
            return None, None
        return ordered[0][0], ordered[0][2]

    def active_key_id(self, vendor: str) -> Optional[str]:
        with self._lock:
            return self._active_id.get(vendor.strip().lower())

    def record_success(self, vendor: str, key_id: str) -> None:
        v = vendor.strip().lower()
        with self._lock:
            self._ensure_today()
            for it in self._data["vendors"].get(v, []):
                if it.get("id") == key_id:
                    it["used_today"] = int(it.get("used_today", 0)) + 1
                    it["last_status"] = "OK"
                    self._save()
                    return

    def record_rate_limit(self, vendor: str, key_id: str, cooldown_s: int = 90) -> None:
        v = vendor.strip().lower()
        with self._lock:
            for it in self._data["vendors"].get(v, []):
                if it.get("id") == key_id:
                    it["cooldown_until"] = max(float(it.get("cooldown_until", 0.0)), time.time() + cooldown_s)
                    it["last_status"] = "429"
                    self._save()
                    return

    def record_invalid(self, vendor: str, key_id: str) -> None:
        v = vendor.strip().lower()
        with self._lock:
            for it in self._data["vendors"].get(v, []):
                if it.get("id") == key_id:
                    it["cooldown_until"] = time.time() + 3600
                    it["last_status"] = "Invalid"
                    self._save()
                    return

    def all_secrets_for_redaction(self) -> list[str]:
        out: list[str] = []
        with self._lock:
            for v, items in self._data.get("vendors", {}).items():
                for it in items:
                    sec = self._read_secret(v, it["id"])
                    if sec and len(sec) >= 8:
                        out.append(sec)
        return out
