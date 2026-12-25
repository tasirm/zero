"""Global clipboard history manager (#8): tracks last 20 non-secret copies & smart paste."""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from typing import Optional

from PySide6.QtGui import QClipboard

_URL_RE = re.compile(r"^https?://\S+$", re.I)
_SECRET_HINT_RE = re.compile(r"^(sk-|AIza|ghp_|xoxb-|eyJ[A-Za-z0-9_-]{20,})")


class ClipboardManager:
    """Keeps recent non-sensitive clipboard items in memory (never written to disk)."""

    def __init__(self, max_items: int = 20) -> None:
        self._items: deque[tuple[float, str]] = deque(maxlen=max_items)
        self._lock = threading.Lock()
        self._last = ""

    def record(self, text: str) -> bool:
        clean = (text or "").strip()
        if not clean or len(clean) > 8000:
            return False
        # Skip obvious API keys / tokens
        if _SECRET_HINT_RE.match(clean):
            return False
        with self._lock:
            if clean == self._last:
                return False
            self._last = clean
            self._items.appendleft((time.time(), clean))
        return True

    def poll_qt(self, clipboard: QClipboard) -> None:
        try:
            self.record(clipboard.text() or "")
        except Exception:
            pass

    def recent(self, limit: int = 10) -> list[str]:
        with self._lock:
            return [txt for _, txt in list(self._items)[:limit]]

    def last_url(self) -> Optional[str]:
        with self._lock:
            for _, txt in self._items:
                if _URL_RE.match(txt.strip()):
                    return txt.strip()
        return None

    def latest(self) -> str:
        with self._lock:
            return self._items[0][1] if self._items else ""
