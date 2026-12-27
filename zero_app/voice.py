"""Free Voice I/O: Push-to-talk mic recorder, FREE offline Windows SAPI TTS,
and FREE STT (Gemini Flash audio OR offline Windows Speech Recognition)."""

from __future__ import annotations

import base64
import io
import os
import subprocess
import sys
import tempfile
import threading
import wave
from typing import Callable, Optional

import httpx

from .credentials import get_key, get_keys, key_pool
from .hinglish import stt_prompt_for_language

# Persistent keep-alive HTTP client: eliminates ~300-600ms DNS+TCP+TLS handshake on EVERY STT call!
_STT_CLIENT = httpx.Client(
    trust_env=False,
    timeout=8.0,
    limits=httpx.Limits(max_connections=6, max_keepalive_connections=4, keepalive_expiry=120.0),
)


def warm_stt_connection(enabled: bool = True) -> None:
    """Pre-warm TLS keep-alive connection to Gemini API only when Gemini STT is enabled."""
    if not enabled:
        return

    def _warm():
        try:
            _STT_CLIENT.head("https://generativelanguage.googleapis.com/", timeout=4.0)
        except Exception:
            pass

    threading.Thread(target=_warm, name="ZeroSTTWarm", daemon=True).start()


def _trim_wav_silence(wav_bytes: bytes, threshold: int = 900) -> bytes:
    """Trim leading and trailing silence locally so uploads are smaller and STT responds faster."""
    import array

    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            params = wf.getparams()
            pcm = wf.readframes(wf.getnframes())
        samples = array.array("h")
        samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
        if not samples:
            return wav_bytes
        first = 0
        last = len(samples) - 1
        while first < last and abs(samples[first]) < threshold:
            first += 1
        while last > first and abs(samples[last]) < threshold:
            last -= 1
        pad = int((params.framerate or 16000) * 0.12)  # keep 120ms context padding
        first = max(0, first - pad)
        last = min(len(samples), last + pad)
        if last - first < 1600:
            return wav_bytes
        trimmed = samples[first:last].tobytes()
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(params.nchannels)
            wf.setsampwidth(params.sampwidth)
            wf.setframerate(params.framerate)
            wf.writeframes(trimmed)
        return buf.getvalue()
    except Exception:
        return wav_bytes

try:
    import sounddevice as sd  # type: ignore
except Exception:
    sd = None


class MicRecorder:
    """Lightweight PCM16 mono 16 kHz microphone recorder with hands-free VAD auto-stop."""

    def __init__(self, sample_rate: int = 16000) -> None:
        self.sample_rate = sample_rate
        self._frames: list[bytes] = []
        self._stream = None
        self._recording = False
        self._lock = threading.Lock()
        self.level: float = 0.0
        self._on_auto_stop: Optional[Callable[[], None]] = None
        self._heard_speech = False
        self._last_voice_ts = 0.0
        self._started_ts = 0.0
        self._auto_stop_fired = False

    @property
    def available(self) -> bool:
        return sd is not None

    @property
    def is_recording(self) -> bool:
        return self._recording

    def start(
        self,
        auto_stop_cb: Optional[Callable[[], None]] = None,
        silence_s: float = 0.70,
        max_duration_s: float = 15.0,
    ) -> tuple[bool, str]:
        if sd is None:
            return False, "sounddevice is not installed"
        import time

        with self._lock:
            if self._recording:
                return True, ""
            self._frames.clear()
            self._recording = True
            self._on_auto_stop = auto_stop_cb
            self._heard_speech = False
            self._started_ts = time.monotonic()
            self._last_voice_ts = self._started_ts
            self._auto_stop_fired = False

            def _cb(indata, frames, time_info, status):
                if not self._recording:
                    return
                raw = bytes(indata)
                self._frames.append(raw)
                # Compute peak energy for animated listening ring & VAD auto-stop
                now = time.monotonic()
                peak = 0
                if len(raw) >= 2:
                    import array

                    arr = array.array("h")
                    arr.frombytes(raw[: min(len(raw), 1024)])
                    if arr:
                        peak = max(abs(x) for x in arr)
                        self.level = min(1.0, peak / 10000.0)
                if peak > 900:
                    self._heard_speech = True
                    self._last_voice_ts = now

                should_stop = False
                if self._on_auto_stop and not self._auto_stop_fired:
                    if self._heard_speech and (now - self._last_voice_ts) >= silence_s:
                        should_stop = True
                    elif (now - self._started_ts) >= max_duration_s:
                        should_stop = True
                if should_stop:
                    self._auto_stop_fired = True
                    cb = self._on_auto_stop
                    threading.Thread(target=cb, daemon=True).start()

            try:
                self._stream = sd.RawInputStream(
                    samplerate=self.sample_rate,
                    channels=1,
                    dtype="int16",
                    blocksize=1024,
                    callback=_cb,
                )
                self._stream.start()
                return True, ""
            except Exception as exc:
                self._recording = False
                return False, f"Microphone error: {exc}"

    def stop_wav(self) -> bytes:
        with self._lock:
            self._recording = False
            self.level = 0.0
            stream = self._stream
            self._stream = None
            chunks = list(self._frames)
            self._frames.clear()
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
        if not chunks:
            return b""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(self.sample_rate)
            wf.writeframes(b"".join(chunks))
        return buf.getvalue()


class AlwaysListener:
    """Continuous hands-free voice listener with 0.5s pre-buffer and VAD auto-send.

    Stays 100% local & zero-cost while quiet (no network call until real speech happens).
    Automatically suppresses input while Zero itself is speaking (TTS).
    """

    def __init__(
        self,
        on_utterance: Callable[[bytes], None],
        sample_rate: int = 16000,
        speech_threshold: int = 2200,
        silence_s: float = 0.70,
        max_utterance_s: float = 15.0,
    ) -> None:
        self.on_utterance = on_utterance
        self.sample_rate = sample_rate
        self.speech_threshold = speech_threshold
        self._noise_floor = 450.0  # Adaptive rolling ambient RMS floor
        self.silence_s = silence_s
        self.max_utterance_s = max_utterance_s

        self._stream = None
        self._running = False
        self._muted = False
        self._in_speech = False
        self._speech_frames = 0
        self._last_voice_ts = 0.0
        self._utt_start_ts = 0.0
        self._prebuf: list[bytes] = []  # last ~0.5s before speech onset
        self._buf: list[bytes] = []
        self.level: float = 0.0
        self.speaking_now: bool = False
        self._tts_speaking: bool = False
        self._echo_until: float = 0.0

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_echo_guarded(self) -> bool:
        import time

        return self._tts_speaking or time.monotonic() < self._echo_until

    def set_speaking(self, speaking: bool, tail_ms: int = 450) -> None:
        """Anti-echo guard (UpDive pattern): mute VAD while TTS speaks + 450 ms room-echo tail."""
        import time

        self._tts_speaking = bool(speaking)
        if speaking:
            self._in_speech = False
            self.speaking_now = False
            self._buf.clear()
            self._prebuf.clear()
            self._speech_frames = 0
        else:
            self._echo_until = time.monotonic() + max(0, int(tail_ms)) / 1000.0

    def set_muted(self, muted: bool) -> None:
        """Mute briefly while TTS speaks or mic button is used manually."""
        self._muted = muted
        if muted:
            self._in_speech = False
            self.speaking_now = False
            self._buf.clear()
            self._speech_frames = 0

    def start(self) -> tuple[bool, str]:
        if sd is None:
            return False, "sounddevice is not installed"
        if self._running:
            return True, ""
        import array
        import time

        self._running = True
        self._in_speech = False
        self._prebuf.clear()
        self._buf.clear()
        self._speech_frames = 0

        def _cb(indata, frames, time_info, status):
            if not self._running or self._muted or self._tts_speaking or time.monotonic() < self._echo_until:
                self.level = 0.0
                if self._in_speech:
                    self._in_speech = False
                    self.speaking_now = False
                    self._buf.clear()
                    self._speech_frames = 0
                return
            raw = bytes(indata)
            peak = 0
            if len(raw) >= 2:
                arr = array.array("h")
                arr.frombytes(raw[: min(len(raw), 1024)])
                if arr:
                    peak = max(abs(x) for x in arr)
            self.level = min(1.0, peak / 10000.0)
            now = time.monotonic()

            if not self._in_speech:
                self._prebuf.append(raw)
                if len(self._prebuf) > 8:  # ~0.5s pre-buffer @ 1024 samples/16kHz
                    self._prebuf.pop(0)
                # Adaptive noise-floor calibration: tracks fan/room noise smoothly without drifting on speech
                if peak < self.speech_threshold:
                    self._noise_floor = self._noise_floor * 0.94 + peak * 0.06
                dyn_threshold = max(int(self.speech_threshold * 0.72), min(5200, int(self._noise_floor * 3.1 + 450)))
                if peak >= dyn_threshold:
                    self._speech_frames += 1
                    if self._speech_frames >= 4:  # Require ~250ms sustained voice (ignore bumps/clicks/noise)
                        self._in_speech = True
                        self.speaking_now = True
                        self._utt_start_ts = now
                        self._last_voice_ts = now
                        self._buf = list(self._prebuf)
                        self._prebuf.clear()
                else:
                    self._speech_frames = 0
            else:
                self._buf.append(raw)
                dyn_hold = max(int(self.speech_threshold * 0.50), int(self._noise_floor * 2.2 + 300))
                if peak >= dyn_hold:
                    self._last_voice_ts = now
                if (now - self._last_voice_ts) >= self.silence_s or (now - self._utt_start_ts) >= self.max_utterance_s:
                    chunks = self._buf
                    dur_s = (len(chunks) * 1024) / max(1, self.sample_rate)
                    self._buf = []
                    self._in_speech = False
                    self.speaking_now = False
                    self._speech_frames = 0
                    # Ignore ultra-short noise bursts (<0.45s) before ever calling AI STT
                    if dur_s >= 0.45:
                        wav_data = _pcm_chunks_to_wav(chunks, self.sample_rate)
                        if wav_data:
                            threading.Thread(target=self.on_utterance, args=(wav_data,), daemon=True).start()

        try:
            self._stream = sd.RawInputStream(
                samplerate=self.sample_rate,
                channels=1,
                dtype="int16",
                blocksize=1024,
                callback=_cb,
            )
            self._stream.start()
            return True, ""
        except Exception as exc:
            self._running = False
            return False, f"Always-listen mic error: {exc}"

    def stop(self) -> None:
        self._running = False
        self._in_speech = False
        self.speaking_now = False
        self.level = 0.0
        st = self._stream
        self._stream = None
        if st is not None:
            try:
                st.stop()
                st.close()
            except Exception:
                pass


def _pcm_chunks_to_wav(chunks: list[bytes], sample_rate: int) -> bytes:
    if not chunks:
        return b""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"".join(chunks))
    return buf.getvalue()


def transcribe_wav_windows_local(wav_bytes: bytes, language: str = "en-US") -> tuple[str, str]:
    """FREE 100% offline transcription using Windows built-in System.Speech.Recognition."""
    if not wav_bytes or sys.platform != "win32":
        return "", "No audio captured"
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".wav") as fh:
            fh.write(wav_bytes)
            tmp = fh.name
        escaped = tmp.replace("'", "''")
        ps_script = f"""
Add-Type -AssemblyName System.Speech
$culture = [System.Globalization.CultureInfo]::GetCultureInfo('{language}')
try {{
  $engine = New-Object System.Speech.Recognition.SpeechRecognitionEngine($culture)
}} catch {{
  $engine = New-Object System.Speech.Recognition.SpeechRecognitionEngine
}}
$engine.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
$engine.SetInputToWaveFile('{escaped}')
$res = $engine.Recognize([TimeSpan]::FromSeconds(15))
if ($res -ne $null) {{ Write-Output $res.Text }}
$engine.Dispose()
"""
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=creationflags,
        )
        txt = (proc.stdout or "").strip()
        if proc.returncode != 0 and not txt:
            return "", (proc.stderr or "Windows speech recognition unavailable").strip()[:200]
        return txt, ""
    except Exception as exc:
        return "", f"Offline STT failed: {exc}"
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except Exception:
                pass


def transcribe_wav_gemini(
    wav_bytes: bytes,
    language: str = "en-IN",
    rotation_mode: str = "failover",
    hinglish_mode: bool = True,
) -> tuple[str, str]:
    """FREE-tier transcription rotating across ALL healthy Gemini keys & Flash-Lite models."""
    pool_keys = get_keys("gemini", mode=rotation_mode)
    if not pool_keys:
        return "", "No Gemini API key saved (needed for Gemini voice transcription)."
    if not wav_bytes:
        return "", "No audio captured"
    # Strict local RMS + peak energy gate (prevents hallucinated Catalan/random text on noise!)
    try:
        import array
        import math

        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            pcm = wf.readframes(wf.getnframes())
            sr = wf.getframerate() or 16000
        samples = array.array("h")
        samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
        if not samples or len(samples) < int(sr * 0.35):
            return "", ""
        peak = max(abs(x) for x in samples)
        rms = math.sqrt(sum(x * x for x in samples[::4]) / max(1, len(samples[::4])))
        if peak < 750 or rms < 120:
            return "", ""
    except Exception:
        pass
    wav_bytes = _trim_wav_silence(wav_bytes)
    b64 = base64.b64encode(wav_bytes).decode("ascii")
    stt_prompt = stt_prompt_for_language(language, hinglish_mode=hinglish_mode)
    payload = {
        "contents": [{
            "parts": [
                {"text": stt_prompt},
                {"inline_data": {"mime_type": "audio/wav", "data": b64}},
            ]
        }],
        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 80},
    }
    models = ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-flash-lite-latest")
    last_err = ""
    for key_id, key_label, key in pool_keys:
        key_rate_limited = False
        for model in models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            try:
                r = _STT_CLIENT.post(url, params={"key": key}, json=payload)
                if r.status_code == 200:
                    if key_id != "env":
                        key_pool.record_success("gemini", key_id)
                    data = r.json()
                    cands = data.get("candidates") or []
                    if not cands:
                        return "", ""
                    parts = (cands[0].get("content") or {}).get("parts") or []
                    text = " ".join(p.get("text", "") for p in parts).strip()
                    low = text.lower()
                    if (
                        not text
                        or "[silence]" in low
                        or "[blank_audio]" in low
                        or "[noise]" in low
                        or "(music)" in low
                        or len(text) < 2
                    ):
                        return "", ""
                    return text, ""
                if r.status_code == 429:
                    if key_id != "env":
                        key_pool.record_rate_limit("gemini", key_id, cooldown_s=90)
                    last_err = f"429 on {key_label} ({model})"
                    key_rate_limited = True
                    break
                if r.status_code in (401, 403):
                    if key_id != "env":
                        key_pool.record_invalid("gemini", key_id)
                    last_err = f"Auth {r.status_code} on {key_label}"
                    key_rate_limited = True
                    break
                if r.status_code == 404:
                    last_err = f"404: {model} unavailable"
                    continue
                err_msg = ""
                try:
                    err_msg = (r.json().get("error") or {}).get("message", "")
                except Exception:
                    err_msg = r.text[:140]
                last_err = f"HTTP {r.status_code} ({key_label}/{model}): {err_msg}".replace(key, "[API_KEY_REDACTED]")
            except Exception as exc:
                last_err = str(exc).replace(key, "[API_KEY_REDACTED]")[:160]
        if key_rate_limited:
            continue
    return "", f"Gemini STT failed: {last_err}"


class OfflineTTS:
    """Zero-cost, instant, offline Windows SAPI speech synthesizer with interrupt support."""

    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()

    def stop(self) -> None:
        with self._lock:
            p = self._proc
            self._proc = None
        if p is not None and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass

    def speak(self, text: str, rate: int = 1, on_done: Optional[Callable[[], None]] = None) -> None:
        clean = (text or "").strip().replace("'", "''")
        if not clean or sys.platform != "win32":
            return
        self.stop()
        rate = max(-10, min(10, int(rate)))
        ps = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            f"$s.Rate = {rate}; "
            f"$s.Speak('{clean[:600]}'); "
            "$s.Dispose()"
        )

        def _worker():
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            try:
                p = subprocess.Popen(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=flags,
                )
                with self._lock:
                    self._proc = p
                p.wait(timeout=30)
            except Exception:
                pass
            finally:
                with self._lock:
                    self._proc = None
                if on_done:
                    on_done()

        threading.Thread(target=_worker, name="ZeroTTS", daemon=True).start()
