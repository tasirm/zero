"""Free natural neural TTS (#3): Microsoft Edge neural voices (edge-tts) played via
native Windows winmm MCI — instant offline Windows SAPI fallback if offline."""

from __future__ import annotations

import asyncio
import ctypes
import os
import tempfile
import threading
import uuid
from typing import Callable, Optional

from .voice import OfflineTTS

DEFAULT_NEURAL_VOICE = "en-US-AriaNeural"


class NeuralTTS:
    """Natural-sounding FREE speech synthesis with zero-delay stop & SAPI fallback."""

    def __init__(
        self,
        voice: str = DEFAULT_NEURAL_VOICE,
        on_speaking_change: Optional[Callable[[bool], None]] = None,
    ) -> None:
        self.voice = voice
        self.on_speaking_change = on_speaking_change
        self._sapi = OfflineTTS()
        self._mci_alias: Optional[str] = None
        self._tmp_file: Optional[str] = None
        self._stop_evt = threading.Event()
        self._lock = threading.Lock()

    def _notify_speaking(self, state: bool) -> None:
        if self.on_speaking_change is not None:
            try:
                self.on_speaking_change(state)
            except Exception:
                pass

    def stop(self) -> None:
        self._stop_evt.set()
        self._sapi.stop()
        with self._lock:
            alias = self._mci_alias
            self._mci_alias = None
            tmp = self._tmp_file
            self._tmp_file = None
        if alias:
            try:
                ctypes.windll.winmm.mciSendStringW(f"stop {alias}", None, 0, 0)
                ctypes.windll.winmm.mciSendStringW(f"close {alias}", None, 0, 0)
            except Exception:
                pass
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except Exception:
                pass
        self._notify_speaking(False)

    def speak(
        self,
        text: str,
        use_neural: bool = True,
        rate: int = 1,
        on_done: Optional[Callable[[], None]] = None,
    ) -> None:
        clean = (text or "").strip()[:700]
        if not clean:
            if on_done:
                on_done()
            return
        self.stop()
        self._stop_evt.clear()
        self._notify_speaking(True)

        def _finish() -> None:
            self._notify_speaking(False)
            if on_done:
                on_done()

        if not use_neural:
            self._sapi.speak(clean, rate=rate, on_done=_finish)
            return

        def _worker():
            tmp_path = None
            try:
                import edge_tts  # type: ignore

                fd, tmp_path = tempfile.mkstemp(prefix="ff_tts_", suffix=".mp3")
                os.close(fd)
                pct = max(-35, min(40, int(rate) * 6))
                rate_str = f"{pct:+d}%"

                async def _synth():
                    comm = edge_tts.Communicate(clean, self.voice, rate=rate_str)
                    await comm.save(tmp_path)

                asyncio.run(_synth())
                if self._stop_evt.is_set():
                    return

                alias = f"ff_{uuid.uuid4().hex[:8]}"
                with self._lock:
                    self._mci_alias = alias
                    self._tmp_file = tmp_path
                winmm = ctypes.windll.winmm
                if winmm.mciSendStringW(f'open "{tmp_path}" type mpegvideo alias {alias}', None, 0, 0) != 0:
                    raise RuntimeError("MCI open failed")
                winmm.mciSendStringW(f"play {alias} wait", None, 0, 0)
                winmm.mciSendStringW(f"close {alias}", None, 0, 0)
                with self._lock:
                    if self._mci_alias == alias:
                        self._mci_alias = None
            except Exception:
                if not self._stop_evt.is_set():
                    self._sapi.speak(clean, rate=rate, on_done=_finish)
                    return
            finally:
                if tmp_path and os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except Exception:
                        pass
                with self._lock:
                    if self._tmp_file == tmp_path:
                        self._tmp_file = None
                _finish()

        threading.Thread(target=_worker, name="ZeroNeuralTTS", daemon=True).start()
