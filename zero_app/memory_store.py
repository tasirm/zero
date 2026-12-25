"""Privacy-safe conversational memory across tasks (inspired by jiwa/context-memory.js).

Tracks:
- Short rolling Q&A excerpts scrubbed of secrets, paths, emails, digits & dictation.
- Recently opened/switched apps so 'switch back' / 'previous app' works with 0 API calls.
"""

from __future__ import annotations

import re
import time
from collections import deque
from typing import Any

_UNSAFE_EXCERPT_RE = re.compile(
    r"(?:[@\\/:]|www\.|"
    r"\b(?:type|paste|copy|dictate|write|likho|email|address|phone|card|password|passcode|"
    r"key|pin|login|token|secret|otp|code|credential|bank|bearer|private|ssn|verification|auth|"
    r"clipboard|screenshot|save|attach|send)\b|"
    r"लिखो|पासवर्ड|भेजो|कोड|[\w\-]{24,}|(?:\d[ \-]?){5,}|[\x00-\x1f\x7f-\x9f])",
    re.I | re.U,
)


def safe_excerpt(value: str, max_len: int = 240) -> str:
    """Return trimmed text only when free of secrets, emails, paths, digits & dictation."""
    s = (value or "").strip()
    if not s or len(s) > max_len or _UNSAFE_EXCERPT_RE.search(s):
        return ""
    return s


class ConversationMemory:
    """Short-term rolling memory kept in RAM for safe follow-up understanding."""

    def __init__(self, max_turns: int = 8, ttl_s: float = 1800.0) -> None:
        self._turns: deque[dict[str, Any]] = deque(maxlen=max_turns)
        self._apps: deque[str] = deque(maxlen=8)
        self.ttl_s = ttl_s
        self.last_app: str = ""
        self.last_url: str = ""
        self.last_file: str = ""

    def record(self, user_text: str, outcome: str, app: str = "", url: str = "", file_path: str = "") -> None:
        self._prune()
        u_safe = safe_excerpt(user_text)
        o_safe = safe_excerpt(outcome)
        if u_safe or o_safe:
            self._turns.append({
                "ts": time.time(),
                "user": u_safe[:200],
                "outcome": o_safe[:200],
            })
        if app:
            self.record_app(app)
        if url:
            self.last_url = url
        if file_path:
            self.last_file = file_path

    def record_app(self, app_name: str) -> None:
        raw = (app_name or "").strip()
        if not raw or "\\" in raw or "/" in raw:
            return
        stem = raw.lower().removesuffix(".exe")
        if not self._apps or self._apps[-1] != stem:
            self._apps.append(stem)
        self.last_app = raw

    def previous_app(self) -> str:
        """Return the app active BEFORE the current one (for 'switch back')."""
        if len(self._apps) >= 2:
            return self._apps[-2]
        return self._apps[-1] if self._apps else ""

    def _prune(self) -> None:
        cutoff = time.time() - self.ttl_s
        while self._turns and self._turns[0]["ts"] < cutoff:
            self._turns.popleft()

    def summary_prompt(self) -> str:
        self._prune()
        if not self._turns and not self.last_app:
            return ""
        lines = [f"- User: {t['user']} -> Result: {t['outcome']}" for t in list(self._turns)[-5:] if t["user"] or t["outcome"]]
        extra = []
        if self.last_app:
            extra.append(f"last_app={self.last_app}")
        if self.last_file:
            extra.append(f"last_file={self.last_file}")
        if extra:
            lines.append("Context: " + ", ".join(extra))
        return "\n".join(lines)

    def clear(self) -> None:
        self._turns.clear()
        self._apps.clear()
        self.last_app = ""
        self.last_url = ""
        self.last_file = ""
