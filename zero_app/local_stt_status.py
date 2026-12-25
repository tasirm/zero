"""Optional local whisper.cpp STT server integration (#21) for 100% offline voice."""

from __future__ import annotations

import httpx


def whisper_local_available(base_url: str = "http://127.0.0.1:8178/v1") -> bool:
    try:
        r = httpx.get(base_url.rstrip("/") + "/models", timeout=1.0)
        return r.status_code < 500
    except Exception:
        return False


def transcribe_wav_whisper_local(wav_bytes: bytes, language: str = "auto", base_url: str = "http://127.0.0.1:8178/v1") -> tuple[str, str]:
    """Post WAV directly to loopback whisper.cpp server (zero internet, zero API cost)."""
    if not wav_bytes:
        return "", "No audio captured"
    try:
        files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
        data = {"language": (language.split("-")[0] if language and language != "auto" else "auto")}
        with httpx.Client(timeout=20.0, trust_env=False) as client:
            r = client.post(base_url.rstrip("/") + "/audio/transcriptions", files=files, data=data)
            r.raise_for_status()
            return str(r.json().get("text", "")).strip(), ""
    except Exception as exc:
        return "", f"Local Whisper unavailable: {exc}"
