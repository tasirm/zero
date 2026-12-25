"""Free-tier Smart Guard: tracks RPM/RPD usage, detects 429s, and auto-fallbacks."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import QUOTA_FILE, preset_for, split_provider


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class QuotaGuard:
    """Tracks requests per provider against free-tier caps and handles 429 cooldowns."""

    def __init__(self, path: Path = QUOTA_FILE) -> None:
        self.path = path
        self.data: dict[str, Any] = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"day": _today_utc(), "providers": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("day") != _today_utc():
                return {"day": _today_utc(), "providers": {}}
            return data
        except Exception:
            return {"day": _today_utc(), "providers": {}}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def _ensure_today(self) -> None:
        today = _today_utc()
        if self.data.get("day") != today:
            self.data = {"day": today, "providers": {}}

    def _entry(self, spec: str) -> dict[str, Any]:
        self._ensure_today()
        provs = self.data.setdefault("providers", {})
        if spec not in provs:
            provs[spec] = {
                "daily_count": 0,
                "recent_ts": [],
                "cooldown_until": 0.0,
                "last_error": "",
                "instant_saved": 0,
            }
        return provs[spec]

    def limits_for(self, spec: str) -> tuple[int, int]:
        preset = preset_for(spec)
        if preset:
            return int(preset["rpm"]), int(preset["rpd"])
        vendor, _ = split_provider(spec)
        if vendor == "gemini":
            return 10, 250
        if vendor == "openrouter":
            return 20, 50
        return 999, 99999

    def record_request(self, spec: str, instant: bool = False) -> None:
        now = time.time()
        entry = self._entry(spec)
        if instant:
            entry["instant_saved"] = int(entry.get("instant_saved", 0)) + 1
            self._save()
            return
        entry["daily_count"] = int(entry.get("daily_count", 0)) + 1
        recent = [t for t in entry.get("recent_ts", []) if now - t < 60.0]
        recent.append(now)
        entry["recent_ts"] = recent[-100:]
        self._save()

    def record_rate_limit(self, spec: str, message: str = "", cooldown_s: int = 90) -> None:
        entry = self._entry(spec)
        entry["cooldown_until"] = max(float(entry.get("cooldown_until", 0.0)), time.time() + cooldown_s)
        entry["last_error"] = message[:200]
        self._save()

    def status(self, spec: str) -> dict[str, Any]:
        now = time.time()
        entry = self._entry(spec)
        rpm_limit, rpd_limit = self.limits_for(spec)
        recent = [t for t in entry.get("recent_ts", []) if now - t < 60.0]
        cooldown_left = max(0.0, float(entry.get("cooldown_until", 0.0)) - now)
        used = int(entry.get("daily_count", 0))
        return {
            "spec": spec,
            "rpm_used": len(recent),
            "rpm_limit": rpm_limit,
            "rpd_used": used,
            "rpd_limit": rpd_limit,
            "rpd_pct": min(100, int(used * 100 / max(1, rpd_limit))),
            "cooldown_s": int(cooldown_left),
            "instant_saved": int(entry.get("instant_saved", 0)),
            "available": cooldown_left <= 0 and used < rpd_limit,
        }

    def total_instant_saved(self) -> int:
        self._ensure_today()
        return sum(int(v.get("instant_saved", 0)) for v in self.data.get("providers", {}).values())

    def pick_available(self, primary: str, fallback: str, has_key_fn) -> tuple[str, str]:
        """Return (selected_spec, reason). Auto-switches when primary is cooled down or capped."""
        p_vendor, _ = split_provider(primary)
        p_stat = self.status(primary)
        if p_stat["available"] and has_key_fn(p_vendor):
            return primary, ""
        if fallback and fallback != primary:
            f_vendor, _ = split_provider(fallback)
            f_stat = self.status(fallback)
            if f_stat["available"] and has_key_fn(f_vendor):
                if p_stat["cooldown_s"] > 0:
                    return fallback, f"Primary cooled down ({p_stat['cooldown_s']}s left) — switched to {fallback}"
                if p_stat["rpd_used"] >= p_stat["rpd_limit"]:
                    return fallback, f"Daily free limit reached on {primary} — switched to {fallback}"
        return primary, ""

    @staticmethod
    def is_rate_limit_error(message: str) -> bool:
        m = (message or "").lower()
        return any(tok in m for tok in ("429", "rate limit", "quota", "resource_exhausted", "too many requests"))
