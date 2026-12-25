"""Configurable OpenAI-compatible local STT/ASR server integration (/v1/audio/transcriptions).

Supports whisper.cpp, faster-whisper-server, Speaches, LocalAI, or any custom language-specific
ASR model serving the OpenAI `/audio/transcriptions` endpoint.
"""

from __future__ import annotations

import httpx

DEFAULT_ASR_URL = "http://127.0.0.1:8178/v1"


def whisper_local_available(base_url: str = DEFAULT_ASR_URL, timeout_s: float = 0.45) -> bool:
    url = (base_url or DEFAULT_ASR_URL).strip().rstrip("/")
    if not url:
        return False
    try:
        r = httpx.get(url + "/models", timeout=timeout_s)
        return r.status_code < 500
    except Exception:
        return False


def transcribe_wav_whisper_local(
    wav_bytes: bytes,
    language: str = "auto",
    base_url: str = DEFAULT_ASR_URL,
) -> tuple[str, str]:
    """Post WAV directly to any OpenAI-compatible /audio/transcriptions server."""
    if not wav_bytes:
        return "", "No audio captured"
    url = (base_url or DEFAULT_ASR_URL).strip().rstrip("/")
    if not url:
        return "", "Custom ASR URL is empty — set it in Settings → Voice & Extras."
    lang_code = ""
    low = (language or "").strip().lower()
    if low and low not in ("auto", "hinglish", "hi-en"):
        lang_code = low.split("-")[0].split("_")[0]
    try:
        files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
        data = {"language": lang_code} if lang_code else {}
        with httpx.Client(timeout=20.0, trust_env=False) as client:
            r = client.post(url + "/audio/transcriptions", files=files, data=data)
            r.raise_for_status()
            return str(r.json().get("text", "")).strip(), ""
    except Exception as exc:
        return "", f"Custom ASR ({url}) unavailable: {exc}"
