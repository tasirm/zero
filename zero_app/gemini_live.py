"""Gemini Live Multimodal Streaming Client (Skydive feature #7).

Streams screen frames + audio in a single bidirectional WebSocket session to Gemini Live API
using the encrypted Gemini multi-key pool for sub-second responses.
"""

from __future__ import annotations

import array
import asyncio
import base64
import json
import queue
import threading
import time
from typing import Callable, Optional

import websockets

from .capture import ScreenCapturer
from .credentials import get_key, key_pool

LIVE_WS_BASE = "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
LIVE_MODELS = (
    "models/gemini-2.5-flash-native-audio-preview-12-2025",
    "models/gemini-3.1-flash-live-preview",
    "models/gemini-2.5-flash-native-audio-latest",
)


class GeminiLiveSession:
    """Lightweight background bidirectional streaming session for Skydive-style speed."""

    def __init__(
        self,
        capturer: ScreenCapturer,
        on_text: Callable[[str], None],
        on_state: Callable[[bool, str], None],
        model: str = LIVE_MODELS[0],
        on_tool_calls: Optional[Callable[[list[dict]], list[dict]]] = None,
        enable_audio_io: bool = False,
        external_frame_pump: bool = False,
    ) -> None:
        self.capturer = capturer
        self.on_text = on_text
        self.on_state = on_state
        self.on_tool_calls = on_tool_calls
        self.enable_audio_io = enable_audio_io
        # When True, LiveFeedEngine supplies change-gated keyframes via
        # send_frame() instead of the internal 1fps capturer pump.
        self.external_frame_pump = external_frame_pump
        self.model = model
        self._running = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._ws = None
        self._resume_handle: str = ""
        self._play_queue: queue.Queue[bytes] = queue.Queue(maxsize=250)

    def flush_audio_output(self) -> None:
        """Instant barge-in audio flush when the user interrupts Gemini Live."""
        while not self._play_queue.empty():
            try:
                self._play_queue.get_nowait()
            except queue.Empty:
                break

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

    def send_frame(self, jpeg: bytes, ts: float = 0.0) -> bool:
        """Send one live-feed keyframe over the realtime websocket.

        Public sink interface for LiveFeedEngine (SessionSinkAdapter).
        Returns False when no session is connected (caller falls back).
        """
        if not jpeg or not self._running or not self._loop or not self._ws:
            return False
        payload = {
            "realtimeInput": {
                "mediaChunks": [{
                    "mimeType": "image/jpeg",
                    "data": base64.b64encode(jpeg).decode("ascii"),
                }]
            }
        }
        try:
            asyncio.run_coroutine_threadsafe(self._ws.send(json.dumps(payload)), self._loop)
            return True
        except Exception:
            return False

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

    def build_setup_payload(self, resume_handle: str = "") -> dict:
        """jiwa-style Gemini Live setup: AUDIO + outputAudioTranscription + sessionResumption + 450ms VAD."""
        is_native_audio = "native-audio" in self.model.lower()
        gen_cfg: dict = {"responseModalities": ["AUDIO"] if is_native_audio else ["TEXT"]}
        setup_cfg: dict = {
            "model": self.model,
            "generationConfig": gen_cfg,
            "systemInstruction": {
                "parts": [{
                    "text": (
                        "You are Zero, a fast concise Windows desktop assistant watching the user's screen. "
                        "Understand Indian English and code-mixed Hinglish (Hindi+English) naturally. "
                        "Call the desktop tool directly without narration and wait for the fresh post-action frame. "
                        "Reply briefly and clearly in the user's style (English or simple Hinglish)."
                    )
                }]
            },
            "realtimeInputConfig": {
                "automaticActivityDetection": {"silenceDurationMs": 450},
            },
            "contextWindowCompression": {"slidingWindow": {}},
            "sessionResumption": {"handle": resume_handle} if resume_handle else {},
        }
        if is_native_audio:
            setup_cfg["outputAudioTranscription"] = {}
        if self.on_tool_calls is not None:
            from .providers import DESKTOP_TOOL_SCHEMA

            setup_cfg["tools"] = [{
                "functionDeclarations": [{
                    "name": "desktop",
                    "description": "Execute 1-5 ordered desktop actions with optional 'target' label.",
                    "parameters": DESKTOP_TOOL_SCHEMA,
                    "behavior": "NON_BLOCKING",
                }]
            }]
        return {"setup": setup_cfg}

    def send_tool_response(self, responses: list[dict], fresh_jpeg: bytes = b"") -> None:
        """Send toolResponse with the fresh post-action screenshot attached inline (prevents stale frames!)."""
        if not self._running or not self._loop or not self._ws or not responses:
            return
        if fresh_jpeg:
            responses[-1]["parts"] = [{
                "inlineData": {
                    "mimeType": "image/jpeg",
                    "data": base64.b64encode(fresh_jpeg).decode("ascii"),
                }
            }]
        payload = {"toolResponse": {"functionResponses": responses}}
        try:
            asyncio.run_coroutine_threadsafe(self._ws.send(json.dumps(payload)), self._loop)
        except Exception:
            pass

    async def _session(self, key_id: str, api_key: str) -> None:
        url = f"{LIVE_WS_BASE}?key={api_key}"
        async with websockets.connect(url, open_timeout=10, max_size=4 << 20) as ws:
            self._ws = ws
            await ws.send(json.dumps(self.build_setup_payload(self._resume_handle)))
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
                    await asyncio.sleep(1.0)

            pump = None if self.external_frame_pump else asyncio.create_task(_frame_pump())
            mic_pump = None
            in_stream = None
            out_stream = None
            mic_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=60)
            out_buf = bytearray()
            if self.enable_audio_io and "native-audio" in self.model.lower():
                try:
                    import sounddevice as sd  # type: ignore

                    loop = asyncio.get_running_loop()

                    def _mic_cb(indata, _frames, _ti, _st):
                        if not self._running:
                            return
                        pcm = bytes(indata)
                        try:
                            loop.call_soon_threadsafe(mic_q.put_nowait, pcm)
                        except Exception:
                            pass

                    def _spk_cb(outdata, frames, _ti, _st):
                        need = frames * 2
                        while len(out_buf) < need:
                            try:
                                out_buf.extend(self._play_queue.get_nowait())
                            except queue.Empty:
                                break
                        if len(out_buf) >= need:
                            outdata[:] = bytes(out_buf[:need])
                            del out_buf[:need]
                        else:
                            outdata[:] = b"\x00" * need

                    in_stream = sd.RawInputStream(samplerate=16000, channels=1, dtype="int16", blocksize=1600, callback=_mic_cb)
                    out_stream = sd.RawOutputStream(samplerate=24000, channels=1, dtype="int16", blocksize=1200, callback=_spk_cb)
                    in_stream.start()
                    out_stream.start()

                    async def _mic_sender():
                        while self._running:
                            chunk = await mic_q.get()
                            await ws.send(json.dumps({
                                "realtimeInput": {
                                    "mediaChunks": [{
                                        "mimeType": "audio/pcm;rate=16000",
                                        "data": base64.b64encode(chunk).decode("ascii"),
                                    }]
                                }
                            }))

                    mic_pump = asyncio.create_task(_mic_sender())
                except Exception:
                    pass
            try:
                async for raw in ws:
                    if not self._running:
                        break
                    try:
                        data = json.loads(raw)
                    except Exception:
                        continue
                    res_upd = data.get("sessionResumptionUpdate") or {}
                    if res_upd.get("newHandle"):
                        self._resume_handle = str(res_upd["newHandle"])
                    tcall = data.get("toolCall") or {}
                    fcs = tcall.get("functionCalls") or []
                    if fcs and self.on_tool_calls is not None:
                        resps = await asyncio.to_thread(self.on_tool_calls, fcs)
                        fresh = await asyncio.to_thread(self.capturer.grab, "screen", "", 960, 68, True, True)
                        self.send_tool_response(resps, fresh.jpeg if fresh is not None else b"")
                    sc = data.get("serverContent") or {}
                    if sc.get("interrupted"):
                        self.flush_audio_output()
                        out_buf.clear()
                    out_tr = sc.get("outputTranscription") or {}
                    if out_tr.get("text"):
                        self.on_text(str(out_tr["text"]))
                    mt = sc.get("modelTurn") or {}
                    for part in mt.get("parts") or []:
                        inline = part.get("inlineData") or {}
                        if inline.get("data") and str(inline.get("mimeType", "")).startswith("audio/pcm"):
                            try:
                                self._play_queue.put_nowait(base64.b64decode(inline["data"]))
                            except Exception:
                                pass
                        txt = part.get("text")
                        if txt:
                            self.on_text(txt)
            finally:
                self.flush_audio_output()
                for st in (in_stream, out_stream):
                    if st is not None:
                        try:
                            st.stop()
                            st.close()
                        except Exception:
                            pass
                for task in (pump, mic_pump):
                    if task is not None:
                        task.cancel()
                        try:
                            await task
                        except asyncio.CancelledError:
                            pass
