"""Real end-to-end integration test against the installed Freefall v0.3.1 brain."""

from __future__ import annotations

import asyncio
import json
import struct
import time
import uuid
from io import BytesIO

import websockets
from PIL import Image

from freefall_win.brain_manager import BrainManager
from freefall_win.config import AppConfig

MEDIA_HEADER = struct.Struct(">BdI")


def _make_jpeg(color=(40, 80, 160), size=(640, 360)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def test_real_brain_owner_handshake_and_instant_command():
    cfg = AppConfig(
        provider="fake:demo",
        decider="local",
        strictly_free_mode=True,
        mode="dry-run",
        brain_port=8797,
        allow_drive_mode=True,
        stt_backend="windows-local",
    )
    bm = BrainManager()
    ok, msg = bm.start(cfg)
    assert ok, f"Brain failed to start: {msg}"

    try:
        async def _run():
            handshake, expected_proof = bm.make_handshake_fields()
            async with websockets.connect(bm.ws_url, max_size=8 << 20) as ws:
                await ws.send(json.dumps({
                    "type": "session.create",
                    "id": "evt_1",
                    "ts": time.monotonic(),
                    "data": {
                        "modes": ["dry-run", "background", "drive", "guide"],
                        "mode": "dry-run",
                        "displays": [{"id": 0, "width": 640, "height": 360, "scale": 1.0}],
                        "capabilities": ["draw", "draw.visible"],
                        "capture": "app",
                        "target_app": "notepad.exe",
                        "drive_consent": True,
                        "confirmations": True,
                        "platform": "windows",
                        **handshake,
                    },
                }))
                created = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                assert created["type"] == "session.created"
                assert created["data"]["owner_proof"] == expected_proof

                # Send frame + valid ax.elements table matching Freefall schema
                jpeg = _make_jpeg()
                await ws.send(MEDIA_HEADER.pack(1, time.monotonic(), 1) + jpeg)
                await ws.send(json.dumps({
                    "type": "media.frame.meta",
                    "id": "evt_m1",
                    "ts": time.monotonic(),
                    "data": {"seq": 1, "display": 0, "scale": 1.0, "captured": time.monotonic()},
                }))
                await ws.send(json.dumps({
                    "type": "ax.elements",
                    "id": "evt_ax1",
                    "ts": time.monotonic(),
                    "data": {
                        "table": "t_1",
                        "frame_seq": 1,
                        "frame": [640, 360],
                        "elements": [
                            {"n": 1, "role": "button", "title": "OK", "x": 100, "y": 100, "w": 60, "h": 30, "enabled": True}
                        ],
                    },
                }))

                # Send instant command (0 API calls!)
                await ws.send(json.dumps({
                    "type": "input.text.append",
                    "id": "evt_" + uuid.uuid4().hex,
                    "ts": time.monotonic(),
                    "data": {"text": "scroll down", "pointer": {"x": 320, "y": 180}, "replay": False},
                }))

                got_cmd = False
                got_error = None
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    raw = await asyncio.wait_for(ws.recv(), timeout=5)
                    evt = json.loads(raw)
                    if evt["type"] == "error":
                        got_error = evt["data"]
                        break
                    if evt["type"] == "computer.commands":
                        cmds = evt["data"]["cmds"]
                        assert cmds and "scroll" in cmds[0]["line"]
                        await ws.send(json.dumps({
                            "type": "computer.command.results",
                            "id": "evt_res",
                            "ts": time.monotonic(),
                            "data": {"results": [{"cmd_id": cmds[0]["cmd_id"], "ok": True, "at": time.monotonic()}]},
                        }))
                        got_cmd = True
                        break
                assert got_error is None, f"Brain returned error: {got_error}"
                assert got_cmd, "Did not receive computer.commands for scroll down"

        asyncio.run(_run())
    finally:
        bm.stop()
