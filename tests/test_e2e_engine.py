"""End-to-end offline integration test for Zero's standalone native AI engine."""

from __future__ import annotations

import threading
import time
from io import BytesIO

from PIL import Image

from zero_app.capture import CapturedFrame
from zero_app.config import AppConfig
from zero_app.engine import ZeroEngine


def _dummy_frame() -> CapturedFrame:
    buf = BytesIO()
    Image.new("RGB", (640, 360), color=(40, 80, 160)).save(buf, format="JPEG", quality=75)
    return CapturedFrame(
        jpeg=buf.getvalue(),
        width=640,
        height=360,
        phys_width=640,
        phys_height=360,
        origin_x=0,
        origin_y=0,
        captured_ts=time.monotonic(),
        changed=True,
        target_hwnd=0,
        target_pid=0,
        blacked_out_count=0,
    )


class _FakeCapturer:
    def __init__(self):
        self.last_frame = _dummy_frame()

    def grab(self, *args, **kwargs):
        return self.last_frame


class _FakeUIA:
    def scan_window(self, *args, **kwargs):
        return {"elements": []}


class _FakeExecutor:
    def __init__(self):
        self.executed = []
        self.last_user_hwnd = 0

    def execute(self, item, frame, mode, target_app="", dry_run_ghost_preview=True):
        self.executed.append((item["line"], mode))
        return {"cmd_id": item["cmd_id"], "ok": True, "at": time.monotonic()}


def test_native_engine_demo_task_execution():
    events = []
    done = threading.Event()

    def on_event(evt):
        events.append(evt)
        if evt.get("type") == "task.updated" and (evt.get("data") or {}).get("state") == "done":
            done.set()

    cfg = AppConfig(provider="fake:demo", mode="dry-run", strictly_free_mode=True)
    executor = _FakeExecutor()
    engine = ZeroEngine(
        cfg_getter=lambda: cfg,
        capturer=_FakeCapturer(),  # type: ignore[arg-type]
        uia=_FakeUIA(),  # type: ignore[arg-type]
        executor=executor,  # type: ignore[arg-type]
        on_event=on_event,
    )
    ok, msg = engine.start(cfg)
    assert ok, f"Engine failed to start: {msg}"
    try:
        engine.send_task("scroll down")
        assert done.wait(timeout=5.0), "Native engine did not complete demo task"
        assert executor.executed and "scroll" in executor.executed[0][0]
        assert any(e.get("type") == "session.created" for e in events)
        assert any(e.get("type") == "client.action_executed" and e.get("ok") for e in events)
    finally:
        engine.stop()
