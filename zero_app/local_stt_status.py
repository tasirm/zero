"""Local offline STT/ASR server integration (whisper.cpp /inference + OpenAI /v1/audio/transcriptions).

Supports:
- whisper.cpp `whisper-server.exe` (native `/inference` endpoint — zero cloud latency!)
- OpenAI-compatible servers (`faster-whisper-server`, Speaches, LocalAI `/v1/audio/transcriptions`)
- Negative-caching probe (avoids wasting 450 ms per utterance when no local server is running)
"""

from __future__ import annotations

import time
import httpx

DEFAULT_ASR_URL = "http://127.0.0.1:8178/v1"

_PROBE_CACHE: dict[str, tuple[bool, float]] = {}
_PROBE_TTL_OK = 8.0
_PROBE_TTL_DOWN = 10.0


def reset_asr_probe_cache() -> None:
    _PROBE_CACHE.clear()


def _origin(base_url: str) -> str:
    url = (base_url or DEFAULT_ASR_URL).strip().rstrip("/")
    return url[:-3] if url.lower().endswith("/v1") else url


def whisper_local_available(base_url: str = DEFAULT_ASR_URL, timeout_s: float = 0.25) -> bool:
    url = (base_url or DEFAULT_ASR_URL).strip().rstrip("/")
    if not url:
        return False
    now = time.monotonic()
    cached = _PROBE_CACHE.get(url)
    if cached is not None and now < cached[1]:
        return cached[0]
    root = _origin(url)
    ok = False
    for probe in (url + "/models", root + "/"):
        try:
            r = httpx.get(probe, timeout=timeout_s, trust_env=False)
            if r.status_code < 500:
                ok = True
                break
        except Exception:
            continue
    _PROBE_CACHE[url] = (ok, now + (_PROBE_TTL_OK if ok else _PROBE_TTL_DOWN))
    return ok


def transcribe_wav_whisper_local(
    wav_bytes: bytes,
    language: str = "auto",
    base_url: str = DEFAULT_ASR_URL,
) -> tuple[str, str]:
    """Post WAV directly to local whisper.cpp (`/inference`) or OpenAI `/v1/audio/transcriptions`."""
    if not wav_bytes:
        return "", "No audio captured"
    url = (base_url or DEFAULT_ASR_URL).strip().rstrip("/")
    if not url:
        return "", "Custom ASR URL is empty — set it in Settings → Voice & Extras."
    root = _origin(url)
    lang_code = ""
    low = (language or "").strip().lower()
    if low and low not in ("auto", "hinglish", "hi-en"):
        lang_code = low.split("-")[0].split("_")[0]

    files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
    use_whisper_first = (":8178" in url) or (not url.lower().endswith("/v1"))
    endpoints = (
        [("whisper", root + "/inference"), ("openai", url + "/audio/transcriptions")]
        if use_whisper_first
        else [("openai", url + "/audio/transcriptions"), ("whisper", root + "/inference")]
    )
    try:
        with httpx.Client(timeout=20.0, trust_env=False) as client:
            last_resp = None
            for kind, ep in endpoints:
                data = (
                    {"response_format": "json", "temperature": "0.0", **({"language": lang_code} if lang_code else {})}
                    if kind == "whisper"
                    else ({"language": lang_code} if lang_code else {})
                )
                r = client.post(ep, files=files, data=data)
                last_resp = r
                if r.status_code == 200:
                    txt = str(r.json().get("text", "")).strip()
                    if txt in ("[BLANK_AUDIO]", "(silence)", "[silence]"):
                        return "", ""
                    return txt, ""
                if r.status_code not in (404, 405):
                    r.raise_for_status()
            if last_resp is not None:
                last_resp.raise_for_status()
            return "", f"Local Whisper ({root}) returned no transcript"
    except Exception as exc:
        return "", f"Local Whisper ({root}) unavailable: {exc}"
