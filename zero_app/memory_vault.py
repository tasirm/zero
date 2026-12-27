"""Persistent, user-controlled memory for Zero.

Three collections, all inspectable and deletable by the user:

* **Approved preferences** — key/value facts with provenance (``source``) and
  an explicit ``approved`` flag, so a preference inferred by a model is never
  silently treated as one the user confirmed.
* **Task history** — searchable records of what was done, forgettable by id,
  by query, or by date.
* **Per-app notes** — free-text notes scoped to an application.

Everything is scrubbed of secrets/PII on write (see
:mod:`zero_app.privacy`), stored as one JSON document under a configurable
directory (default ``~/.zero-ai``), and written atomically (temp file +
``os.replace``) so a crash mid-write cannot corrupt the vault.  A corrupt
vault file is preserved as ``*.corrupt-<timestamp>`` and a fresh vault is
started rather than discarding the evidence.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

try:
    from .privacy import _scrub_value, redact_text
except ImportError:  # pragma: no cover
    from privacy import _scrub_value, redact_text  # type: ignore

__all__ = ["MemoryVault", "DEFAULT_VAULT_DIR"]

DEFAULT_VAULT_DIR = Path.home() / ".zero-ai"
_VAULT_FILENAME = "memory_vault.json"
_SCHEMA_VERSION = 1


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat()


def _to_iso(value: Any) -> str:
    """Normalise datetime / epoch / ISO string input to an ISO timestamp."""
    if value is None:
        return _now_iso()
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    text = str(value).strip()
    # Accept a bare date ("2026-12-27") as start-of-day UTC.
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return f"{text}T00:00:00+00:00"
    return text


def _norm_app(app: str) -> str:
    s = (app or "").strip().lower().replace("\\", "/").rsplit("/", 1)[-1]
    if s.endswith(".exe"):
        s = s[:-4]
    return " ".join(s.split())


class MemoryVault:
    """JSON-backed vault.  One instance owns one directory; thread-safe."""

    def __init__(self, base_dir: Path | str | None = None,
                 filename: str = _VAULT_FILENAME) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else DEFAULT_VAULT_DIR
        self.path = self.base_dir / filename
        self._lock = threading.RLock()
        self._recovered_from_corruption = False
        self._data: dict[str, Any] = self._empty()
        self._load()

    # -- storage -----------------------------------------------------------
    @staticmethod
    def _empty() -> dict[str, Any]:
        return {"version": _SCHEMA_VERSION, "preferences": {},
                "tasks": [], "app_notes": {}}

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("vault root is not an object")
        except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
            stamp = _now().strftime("%Y%m%dT%H%M%S")
            backup = self.path.with_suffix(f"{self.path.suffix}.corrupt-{stamp}")
            try:
                os.replace(self.path, backup)
            except OSError:
                pass
            self._recovered_from_corruption = True
            self._data = self._empty()
            return
        data = self._empty()
        if isinstance(raw.get("preferences"), dict):
            data["preferences"] = raw["preferences"]
        if isinstance(raw.get("tasks"), list):
            data["tasks"] = [t for t in raw["tasks"] if isinstance(t, dict)]
        if isinstance(raw.get("app_notes"), dict):
            data["app_notes"] = raw["app_notes"]
        self._data = data

    def _save_locked(self) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self._data, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
        os.replace(tmp, self.path)

    def reload(self) -> None:
        with self._lock:
            self._load()

    # -- preferences ---------------------------------------------------------
    def set_preference(
        self,
        key: str,
        value: Any,
        source: str = "user",
        approved: bool = False,
    ) -> dict[str, Any]:
        """Create/update a preference.  Values are scrubbed before storage."""
        norm_key = " ".join(str(key or "").strip().lower().split())
        if not norm_key:
            raise ValueError("preference key must not be empty")
        with self._lock:
            existing = self._data["preferences"].get(norm_key) or {}
            now = _now_iso()
            record = {
                "key": norm_key,
                "value": _scrub_value(value),
                "source": redact_text(str(source or "user")),
                "approved": bool(approved),
                "created_at": existing.get("created_at") or now,
                "updated_at": now,
            }
            self._data["preferences"][norm_key] = record
            self._save_locked()
            return dict(record)

    def get_preference(self, key: str, default: Any = None,
                       *, approved_only: bool = False) -> Any:
        record = self._data["preferences"].get(
            " ".join(str(key or "").strip().lower().split()))
        if record is None or (approved_only and not record.get("approved")):
            return default
        return record.get("value", default)

    def get_preference_record(self, key: str) -> Optional[dict[str, Any]]:
        record = self._data["preferences"].get(
            " ".join(str(key or "").strip().lower().split()))
        return dict(record) if record else None

    def approve_preference(self, key: str, approved: bool = True) -> bool:
        norm_key = " ".join(str(key or "").strip().lower().split())
        with self._lock:
            record = self._data["preferences"].get(norm_key)
            if record is None:
                return False
            record["approved"] = bool(approved)
            record["updated_at"] = _now_iso()
            self._save_locked()
            return True

    def list_preferences(self, *, approved_only: bool = False) -> list[dict[str, Any]]:
        rows = [dict(r) for r in self._data["preferences"].values()
                if not approved_only or r.get("approved")]
        return sorted(rows, key=lambda r: r.get("key") or "")

    def delete_preference(self, key: str) -> bool:
        norm_key = " ".join(str(key or "").strip().lower().split())
        with self._lock:
            if norm_key not in self._data["preferences"]:
                return False
            del self._data["preferences"][norm_key]
            self._save_locked()
            return True

    # -- task history --------------------------------------------------------
    def record_task(
        self,
        title: str,
        outcome: str = "",
        app: str = "",
        tags: Optional[list[str]] = None,
        timestamp: Any = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """Append a task record; returns the stored record (with its id)."""
        clean_title = redact_text(str(title or "").strip())
        if not clean_title:
            raise ValueError("task title must not be empty")
        record = {
            "id": uuid.uuid4().hex[:16],
            "title": clean_title,
            "outcome": redact_text(str(outcome or "")),
            "app": _norm_app(app),
            "tags": [redact_text(str(t).strip().lower()) for t in (tags or []) if str(t).strip()],
            "timestamp": _to_iso(timestamp),
            "metadata": _scrub_value(dict(metadata or {})),
        }
        with self._lock:
            self._data["tasks"].append(record)
            self._save_locked()
        return dict(record)

    def get_task(self, task_id: str) -> Optional[dict[str, Any]]:
        for task in self._data["tasks"]:
            if task.get("id") == task_id:
                return dict(task)
        return None

    def search_tasks(
        self,
        query: str = "",
        *,
        since: Any = None,
        until: Any = None,
        app: str = "",
        tag: str = "",
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Substring search over title/outcome/tags, newest first."""
        needle = (query or "").strip().lower()
        since_iso = _to_iso(since) if since is not None else None
        until_iso = _to_iso(until) if until is not None else None
        app_norm = _norm_app(app)
        tag_norm = (tag or "").strip().lower()
        out: list[dict[str, Any]] = []
        for task in self._data["tasks"]:
            ts = str(task.get("timestamp") or "")
            if since_iso and ts < since_iso:
                continue
            if until_iso and ts > until_iso:
                continue
            if app_norm and task.get("app") != app_norm:
                continue
            if tag_norm and tag_norm not in (task.get("tags") or []):
                continue
            if needle:
                haystack = " ".join([
                    str(task.get("title") or ""), str(task.get("outcome") or ""),
                    str(task.get("app") or ""), " ".join(task.get("tags") or []),
                ]).lower()
                if needle not in haystack:
                    continue
            out.append(dict(task))
        out.sort(key=lambda t: str(t.get("timestamp") or ""), reverse=True)
        return out[:limit] if limit else out

    def forget_task(self, task_id: str) -> bool:
        with self._lock:
            before = len(self._data["tasks"])
            self._data["tasks"] = [t for t in self._data["tasks"]
                                   if t.get("id") != task_id]
            if len(self._data["tasks"]) == before:
                return False
            self._save_locked()
            return True

    def forget_tasks(
        self,
        *,
        query: str = "",
        before: Any = None,
        after: Any = None,
        app: str = "",
    ) -> int:
        """Forget tasks matching a query and/or date window; returns the count.

        At least one criterion is required, so an accidental bare call cannot
        wipe the whole history (use :meth:`delete_all` for that).
        """
        if not query and before is None and after is None and not app:
            raise ValueError("forget_tasks needs a query, date bound or app")
        matches = self.search_tasks(
            query,
            since=after,
            until=before,
            app=app,
        )
        # search_tasks' until is inclusive of the bound; "before" should
        # exclude tasks exactly at the bound only when a full timestamp is
        # given — inclusive is the safer, more predictable reading for dates.
        ids = {t["id"] for t in matches}
        with self._lock:
            self._data["tasks"] = [t for t in self._data["tasks"]
                                   if t.get("id") not in ids]
            if ids:
                self._save_locked()
        return len(ids)

    # -- per-app notes ---------------------------------------------------------
    def add_app_note(self, app: str, note: str, source: str = "user") -> dict[str, Any]:
        app_norm = _norm_app(app)
        clean = redact_text(str(note or "").strip())
        if not app_norm:
            raise ValueError("app must not be empty")
        if not clean:
            raise ValueError("note must not be empty")
        record = {
            "id": uuid.uuid4().hex[:12],
            "app": app_norm,
            "note": clean,
            "source": redact_text(str(source or "user")),
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }
        with self._lock:
            self._data["app_notes"].setdefault(app_norm, []).append(record)
            self._save_locked()
        return dict(record)

    def set_app_note(self, app: str, note: str, source: str = "user") -> dict[str, Any]:
        """Replace all notes for an app with a single note."""
        app_norm = _norm_app(app)
        with self._lock:
            self._data["app_notes"][app_norm] = []
        return self.add_app_note(app, note, source=source)

    def get_app_notes(self, app: str) -> list[dict[str, Any]]:
        return [dict(n) for n in self._data["app_notes"].get(_norm_app(app), [])]

    def list_app_notes(self) -> dict[str, list[dict[str, Any]]]:
        return {app: [dict(n) for n in notes]
                for app, notes in sorted(self._data["app_notes"].items()) if notes}

    def delete_app_note(self, app: str, note_id: str) -> bool:
        app_norm = _norm_app(app)
        with self._lock:
            notes = self._data["app_notes"].get(app_norm) or []
            kept = [n for n in notes if n.get("id") != note_id]
            if len(kept) == len(notes):
                return False
            if kept:
                self._data["app_notes"][app_norm] = kept
            else:
                self._data["app_notes"].pop(app_norm, None)
            self._save_locked()
            return True

    def clear_app_notes(self, app: str) -> int:
        app_norm = _norm_app(app)
        with self._lock:
            removed = len(self._data["app_notes"].pop(app_norm, []))
            if removed:
                self._save_locked()
            return removed

    # -- whole-vault operations ------------------------------------------------
    def export_json(self, path: Path | str | None = None) -> str:
        """Return the vault as JSON; also write it when ``path`` is given."""
        with self._lock:
            payload = json.dumps(self._data, indent=2, ensure_ascii=False, default=str)
        if path is not None:
            dest = Path(path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(dest.suffix + ".tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, dest)
        return payload

    def import_json(self, data: str | Mapping[str, Any], *, merge: bool = False) -> None:
        """Load an exported vault.  Replaces by default; ``merge`` unions records.

        Imported content is re-scrubbed, so an export edited by hand cannot
        smuggle secrets back in.
        """
        raw = json.loads(data) if isinstance(data, str) else dict(data)
        incoming = self._empty()
        if isinstance(raw.get("preferences"), dict):
            incoming["preferences"] = _scrub_value(raw["preferences"])
        if isinstance(raw.get("tasks"), list):
            incoming["tasks"] = _scrub_value(
                [t for t in raw["tasks"] if isinstance(t, dict)])
        if isinstance(raw.get("app_notes"), dict):
            incoming["app_notes"] = _scrub_value(raw["app_notes"])
        with self._lock:
            if merge:
                self._data["preferences"].update(incoming["preferences"])
                known = {t.get("id") for t in self._data["tasks"]}
                self._data["tasks"].extend(
                    t for t in incoming["tasks"] if t.get("id") not in known)
                for app, notes in incoming["app_notes"].items():
                    existing = {n.get("id") for n in self._data["app_notes"].get(app, [])}
                    self._data["app_notes"].setdefault(app, []).extend(
                        n for n in notes if n.get("id") not in existing)
            else:
                self._data = incoming
            self._save_locked()

    def delete_all(self) -> None:
        """Erase every preference, task and note, on disk and in memory."""
        with self._lock:
            self._data = self._empty()
            self._save_locked()

    def inspect(self) -> dict[str, Any]:
        """Summary a memory/settings UI can render directly."""
        prefs = self._data["preferences"]
        tasks = self._data["tasks"]
        stamps = sorted(str(t.get("timestamp") or "") for t in tasks)
        return {
            "path": str(self.path),
            "exists": self.path.exists(),
            "size_bytes": self.path.stat().st_size if self.path.exists() else 0,
            "preferences": len(prefs),
            "approved_preferences": sum(1 for r in prefs.values() if r.get("approved")),
            "unapproved_preferences": sum(1 for r in prefs.values() if not r.get("approved")),
            "tasks": len(tasks),
            "oldest_task": stamps[0] if stamps else None,
            "newest_task": stamps[-1] if stamps else None,
            "apps_with_notes": sorted(a for a, n in self._data["app_notes"].items() if n),
            "notes": sum(len(n) for n in self._data["app_notes"].values()),
            "recovered_from_corruption": self._recovered_from_corruption,
        }
