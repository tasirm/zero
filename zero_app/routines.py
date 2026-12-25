"""Multi-step workflow / routine recorder and persistent store (#7)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from .config import CONFIG_DIR

ROUTINES_FILE = CONFIG_DIR / "routines.json"


class RoutineStore:
    """Records and replays named command sequences with 0 API calls."""

    def __init__(self, path: Path = ROUTINES_FILE) -> None:
        self.path = path
        self.routines: dict[str, list[dict[str, Any]]] = self._load()
        self.recording_name: str = ""
        self._buffer: list[dict[str, Any]] = []

    def _load(self) -> dict[str, list[dict[str, Any]]]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.routines, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    @property
    def is_recording(self) -> bool:
        return bool(self.recording_name)

    def start_recording(self, name: str) -> str:
        clean = " ".join((name or "").strip().lower().split())[:48]
        if not clean:
            return ""
        self.recording_name = clean
        self._buffer = []
        return clean

    def record_step(self, text: str, mode: str) -> None:
        if not self.recording_name:
            return
        clean = (text or "").strip()
        if not clean:
            return
        self._buffer.append({"text": clean, "mode": mode, "ts": time.time()})

    def stop_recording(self) -> tuple[str, int]:
        name = self.recording_name
        steps = list(self._buffer)
        self.recording_name = ""
        self._buffer = []
        if name and steps:
            self.routines[name] = steps
            self._save()
        return name, len(steps)

    def get(self, name: str) -> list[dict[str, Any]]:
        q = " ".join((name or "").strip().lower().split())
        if q in self.routines:
            return list(self.routines[q])
        for k, steps in self.routines.items():
            if q in k or k in q:
                return list(steps)
        return []

    def delete(self, name: str) -> bool:
        q = " ".join((name or "").strip().lower().split())
        if q in self.routines:
            del self.routines[q]
            self._save()
            return True
        return False

    def list_names(self) -> list[str]:
        return sorted(self.routines.keys())
