"""Conversational Memory across tasks (#22): tracks recent context for follow-ups
like 'search for Python' -> 'scroll down' -> 'summarize it'."""

from __future__ import annotations

import time
from collections import deque
from typing import Any


class ConversationMemory:
    """Short-term rolling memory kept in RAM for follow-up understanding."""

    def __init__(self, max_turns: int = 8, ttl_s: float = 1800.0) -> None:
        self._turns: deque[dict[str, Any]] = deque(maxlen=max_turns)
        self.ttl_s = ttl_s
        self.last_app: str = ""
        self.last_url: str = ""
        self.last_file: str = ""

    def record(self, user_text: str, outcome: str, app: str = "", url: str = "", file_path: str = "") -> None:
        self._prune()
        self._turns.append({
            "ts": time.time(),
            "user": (user_text or "").strip()[:200],
            "outcome": (outcome or "").strip()[:200],
        })
        if app:
            self.last_app = app
        if url:
            self.last_url = url
        if file_path:
            self.last_file = file_path

    def _prune(self) -> None:
        cutoff = time.time() - self.ttl_s
        while self._turns and self._turns[0]["ts"] < cutoff:
            self._turns.popleft()

    def summary_prompt(self) -> str:
        self._prune()
        if not self._turns:
            return ""
        lines = [f"- User: {t['user']} -> Result: {t['outcome']}" for t in list(self._turns)[-5:]]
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
        self.last_app = ""
        self.last_url = ""
        self.last_file = ""
