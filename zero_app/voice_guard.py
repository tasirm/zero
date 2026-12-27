"""Smart voice continuation, STT hallucination filtering, stuck-key guard, and optional neural VAD.

Combines:
- jiwa/app/speech.js: mayContinue() connector hold + suspicious() loop/rate filter
- jiwa/app/input-guard.js: ignore latched media/gamepad keys (0xB3, 0xC3–0xDA)
- rag_voice_ai_agent/backend/app/bot.py: pluggable Silero VAD (stop_secs=0.25) with graceful RMS fallback
"""

from __future__ import annotations

import math
import re
import struct
from typing import Optional

_DANGLING_CONNECTOR_RE = re.compile(
    r"(?:^|\s)(?:then|and|aur|phir|fir|lekin|but|nahi|mat|or|with|to|in|on|mein|me|pe|par|और|फिर|मत)[,.!। ]*$",
    re.I | re.U,
)
_OPEN_INCOMPLETE_RE = re.compile(
    r"^(?:open|launch|start|create)\s*$"
    r"|(?:^|\s)(?:kholo|khol\s*(?:do|lo|de)|खोलो|खोल\s*(?:दो|लो|दे))[\s.!?।]*$"
    r"|^(?:scroll|स्क्रॉल|स्क्रोल)(?:\s+(?:ka?ro|ka?r\s*(?:do|lo|de)|करो|कर\s*(?:दो|लो|दे)))?[\s.!?।]*$",
    re.I | re.U,
)
_DICTATION_PREFIX_RE = re.compile(r"^(?:type|write|dictate|likho|लिखो)\s", re.I | re.U)
_REPEAT_LOOP_RE = re.compile(r"^(.{2,48}?)(?: \1){3,}$")

# Legacy STT-prompt example phrases. Gemini used to echo these on silence;
# a transcript that is (or contains several of) these is an echo, not speech.
_PROMPT_ECHO_PHRASES = (
    "edge kholo",
    "volume kam karo",
    "notepad mein hello likho",
    "edge kahan hai",
    "screenshot le lo",
)
_SILENCE_MARKERS = ("[silence]", "[blank_audio]", "[noise]", "(music)", "[inaudible]")


class DuplicateCommandGuard:
    """Debounce identical voice commands repeated within a short window.

    STT echo/background speech can re-fire the same command seconds apart
    (e.g. 'open Edge' x4). A deliberate repeat after the window still works.
    """

    def __init__(self, window_s: float = 3.0) -> None:
        self.window_s = window_s
        self._last_text = ""
        self._last_ts = 0.0

    def is_duplicate(self, text: str, now: float) -> bool:
        norm = re.sub(r"\s+", " ", (text or "").strip().lower()).strip(" .!?")
        if not norm:
            return False
        dup = norm == self._last_text and (now - self._last_ts) < self.window_s
        if not dup:
            self._last_text, self._last_ts = norm, now
        return dup

# Keys that frequently stay latched on Windows laptops/controllers without real user typing
IGNORED_IDLE_VKS = frozenset({0xB3, *range(0xC3, 0xDB)})


def is_ignorable_idle_key(vk: int) -> bool:
    """True for latched media play/pause or gamepad keys that shouldn't trigger false takeover."""
    return int(vk) in IGNORED_IDLE_VKS


def may_continue_speech(text: str, voiced_ms: int = 0) -> bool:
    """True when the speaker likely hasn't finished yet (dangling connector or bare verb)."""
    t = (text or "").strip()
    if not t:
        return False
    if _DANGLING_CONNECTOR_RE.search(t):
        return True
    if voiced_ms >= 300 and _OPEN_INCOMPLETE_RE.search(t):
        return True
    return False


def is_suspicious_transcript(text: str, duration_s: float = 0.0) -> bool:
    """Reject Whisper/STT hallucination loops ('you you you you') and impossible speech rates."""
    clean = (text or "").strip()
    if not clean or _DICTATION_PREFIX_RE.search(clean):
        return False
    low = re.sub(r"[.,!?।]+", " ", clean.lower()).strip()
    low = re.sub(r"\s+", " ", low)
    if any(marker in clean.lower() for marker in _SILENCE_MARKERS):
        return True
    # Prompt-echo guard: exact legacy example, or >=2 examples in one
    # transcript (a real user does not speak the prompt back verbatim).
    echo_hits = sum(1 for phrase in _PROMPT_ECHO_PHRASES if phrase in low)
    if echo_hits >= 2:
        return True
    # A single legacy example can be a real command ('Edge kholo' spoken
    # deliberately) — only reject it when the audio was too short to
    # plausibly contain it (silence/noise echo).
    if low in _PROMPT_ECHO_PHRASES and 0.0 < duration_s < 0.45:
        return True
    # Repeated-phrase loop with fewer repeats than _REPEAT_LOOP_RE allows,
    # e.g. 'open edge open edge open edge'.
    words0 = low.split()
    for n in (2, 3):
        if len(words0) >= n * 3 and len(words0) % n == 0:
            chunks = [" ".join(words0[i:i + n]) for i in range(0, len(words0), n)]
            if len(set(chunks)) == 1:
                return True
    words = [w for w in low.split() if w]
    if len(words) >= 4 and _REPEAT_LOOP_RE.match(" ".join(words)):
        return True
    if len(words) >= 10 and duration_s > 0.0:
        if len(words) > max(10.0, duration_s * 8.0 + 2.0):
            return True
    return False


def wav_duration_seconds(wav_bytes: bytes) -> float:
    """Fast RIFF WAV header duration reader (returns 0.0 if header invalid)."""
    if not wav_bytes or len(wav_bytes) < 44 or wav_bytes[:4] != b"RIFF":
        return 0.0
    byte_rate = struct.unpack_from("<I", wav_bytes, 28)[0]
    data_size = struct.unpack_from("<I", wav_bytes, 40)[0]
    if byte_rate <= 0:
        return 0.0
    return float(data_size) / float(byte_rate)


class OptionalNeuralVAD:
    """Pluggable Silero VAD wrapper (stop_secs=0.25 from rag_voice_ai_agent) with zero-dep fallback."""

    def __init__(self, sample_rate: int = 16000, stop_secs: float = 0.25) -> None:
        self.sample_rate = sample_rate
        self.stop_secs = stop_secs
        self._model = None
        self._backend = "rms"
        try:
            import silero_vad  # type: ignore

            self._model = silero_vad.load_silero_vad()
            self._backend = "silero"
        except Exception:
            self._model = None
            self._backend = "rms"

    @property
    def backend(self) -> str:
        return self._backend

    def is_speech(self, pcm16: bytes, rms_threshold: float = 380.0) -> bool:
        """Return True if pcm16 frame contains speech (neural Silero if installed, else RMS fallback)."""
        if not pcm16 or len(pcm16) < 2:
            return False
        if self._model is not None:
            try:
                import torch  # type: ignore

                count = len(pcm16) // 2
                samples = struct.unpack(f"<{count}h", pcm16[: count * 2])
                tensor = torch.tensor([s / 32768.0 for s in samples], dtype=torch.float32)
                prob = float(self._model(tensor, self.sample_rate).item())
                return prob >= 0.50
            except Exception:
                pass
        count = len(pcm16) // 2
        samples = struct.unpack(f"<{count}h", pcm16[: count * 2])
        rms = math.sqrt(sum(float(s) * float(s) for s in samples) / max(1, count))
        return rms >= rms_threshold
