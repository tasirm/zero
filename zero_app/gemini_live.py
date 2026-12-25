"""Gemini Live Multimodal Streaming Client (Skydive feature #7).

Streams screen frames + audio in a single bidirectional WebSocket session to Gemini Live API
using the encrypted Gemini multi-key pool for sub-second responses.
"""

from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
from typing import Callable, Optional

import websockets

from .capture import ScreenCapturer
from .credentials import get_key, key_pool

LIVE_WS_BASE = "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
LIVE_MODELS = (
    "models/gemini-2.5-flash-native-audio-preview-12-2025",
    "models/gemini-live-2.5-flash-preview",
    "models/gemini-2.0-flash-exp",
)


class GeminiLiveSession:
    """Lightweight background bidirectional streaming session for Skydive-style speed."""

    def __init__(
        self,
        capturer: ScreenCapturer,
        on_text: Callable[[str], None],
        on_state: Callable[[bool, str], None],
        model: str = LIVE_MODELS[0],
    ) -> None:
        self.capturer = capturer
        self.on_text = on_text
        self.on_state = on_state
        self.model = model
        self._running = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._ws = None

    @property
    def is_running(self) -> bool:
        return self._running

    def start(self, rotation_mode: str = "failover") -> tuple[bool, str]:
        if self._running:
            return True, "Live session already active"
        from .credentials import get_keys

        keys = get_keys("gemini", mode=rotation_mode)
        if not keys:
            return False, "No Gemini API key saved for Live Mode."
        self._running = True
        self._thread = threading.Thread(
            target=self._run_loop, args=(keys,), name="ZeroGeminiLive", daemon=True
        )
        self._thread.start()
        return True, "Starting Gemini Live session..."

    def stop(self) -> None:
        self._running = False
        if self._loop and self._ws:
            try:
                asyncio.run_coroutine_threadsafe(self._ws.close(), self._loop)
            except Exception:
                pass
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None
        self.on_state(False, "Live stopped")

    def send_text(self, text: str) -> None:
        if not self._running or not self._loop or not self._ws:
            return
        payload = {
            "clientContent": {
                "turns": [{"role": "user", "parts": [{"text": text}]}],
                "turnComplete": True,
            }
        }
        try:
            asyncio.run_coroutine_threadsafe(self._ws.send(json.dumps(payload)), self._loop)
        except Exception:
            pass

    def _run_loop(self, keys: list[tuple[str, str, str]]) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        last_err = ""
        try:
            for key_id, _label, api_key in keys:
                if not self._running:
                    break
                try:
                    loop.run_until_complete(self._session(key_id, api_key))
                    break
                except Exception as exc:
                    msg = str(exc).replace(api_key, "[KEY]")
                    last_err = msg[:120]
                    if "429" in msg or "quota" in msg.lower() or "exhausted" in msg.lower():
                        if key_id != "env":
                            key_pool.record_rate_limit("gemini", key_id, cooldown_s=90)
                        continue
                    break
            if last_err and not self._running:
                return
            if last_err:
                self.on_state(False, f"Live error: {last_err}")
        finally:
            self._running = False
            self._ws = None
            loop.close()
            self._loop = None

    async def _session(self, key_id: str, api_key: str) -> None:
        url = f"{LIVE_WS_BASE}?key={api_key}"
        async with websockets.connect(url, open_timeout=10, max_size=4 << 20) as ws:
            self._ws = ws
            setup = {
                "setup": {
                    "model": self.model,
                    "generationConfig": {"responseModalities": ["TEXT"]},
                    "systemInstruction": {
                        "parts": [{
                            "text": (
                                "You are Zero, a fast concise Windows desktop assistant watching the user's screen. "
                                "Understand Indian English and code-mixed Hinglish (Hindi+English) naturally. "
                                "Reply briefly and clearly in the user's style (English or simple Hinglish)."
                            )
                        }]
                    },
                }
            }
            await ws.send(json.dumps(setup))
            self.on_state(True, f"Live connected ({self.model.split('/')[-1]})")
            if key_id != "env":
                key_pool.record_success("gemini", key_id)

            async def _frame_pump():
                while self._running:
                    frame = await asyncio.to_thread(self.capturer.grab, "screen", "", 960, 62, True, False)
                    if frame is not None:
                        await ws.send(json.dumps({
                            "realtimeInput": {
                                "mediaChunks": [{
                                    "mimeType": "image/jpeg",
                                    "data": base64.b64encode(frame.jpeg).decode("ascii"),
                                }]
                            }
                        }))
                    await asyncio.sleep(1.5)

            pump = asyncio.create_task(_frame_pump())
            try:
                async for raw in ws:
                    if not self._running:
                        break
                    try:
                        data = json.loads(raw)
                    except Exception:
                        continue
                    sc = data.get("serverContent") or {}
                    mt = sc.get("modelTurn") or {}
                    for part in mt.get("parts") or []:
                        txt = part.get("text")
                        if txt:
                            self.on_text(txt)
            finally:
                pump.cancel()
                try:
                    await pump
                except asyncio.CancelledError:
                    pass
