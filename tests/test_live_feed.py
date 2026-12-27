"""Offline unit tests for the live desktop feed engine.

Pure PIL + stdlib; no Qt, network or Windows APIs. Plain asserts so the file
also runs under a bare interpreter, and pytest collects it unchanged.
"""

from __future__ import annotations

import io
import time
from dataclasses import dataclass
from types import SimpleNamespace

from PIL import Image, ImageDraw

from zero_app.live_feed import (
    CollectingSink,
    KeyframeSelector,
    LiveFeedConfig,
    LiveFeedEngine,
    Rect,
    SessionSinkAdapter,
    average_hash,
    capability_for,
    coerce_image,
    difference_hash,
    diff_frames,
    hamming_distance,
    merge_rois,
    resolve_mode,
)
from zero_app.privacy import PrivacyCenter


def img(colour=(30, 30, 40), size=(640, 360)):
    return Image.new("RGB", size, colour)


def img_with_rect(rect=(320, 180, 480, 270), base=(240, 240, 240),
                  fill=(10, 10, 10)):
    frame = img(base)
    ImageDraw.Draw(frame).rectangle(list(rect), fill=fill)
    return frame


def selector(**kw):
    kw.setdefault("enabled", True)
    kw.setdefault("frame_budget", 0)
    kw.setdefault("max_duration_s", 0)
    return KeyframeSelector(LiveFeedConfig(**kw))


def expect_raises(exc_type, fn):
    try:
        fn()
    except exc_type:
        return
    raise AssertionError(f"expected {exc_type.__name__}")


@dataclass
class FakeFrame:
    jpeg: bytes
    width: int = 640
    height: int = 360
    target_exe: str = "notepad.exe"
    target_title: str = "notes.txt"


def fake_frame(image=None, exe="notepad.exe", title="notes.txt"):
    buf = io.BytesIO()
    (image or img()).save(buf, format="JPEG", quality=70)
    return FakeFrame(buf.getvalue(), target_exe=exe, target_title=title)


def engine(events, config=None, privacy=None, provider="gemini:flash",
           clock=None, **kw):
    cfg = config or LiveFeedConfig(enabled=True, frame_budget=0,
                                   max_duration_s=0, heartbeat_s=60)
    return LiveFeedEngine(lambda: fake_frame(), on_event=events.append,
                          config=cfg, privacy=privacy, provider_spec=provider,
                          clock=clock or (lambda: 1000.0), **kw)


# -- differencing core -------------------------------------------------------

def test_hash_stability_and_sensitivity():
    frame = img_with_rect()
    assert average_hash(frame) == average_hash(frame.copy())
    assert difference_hash(frame) == difference_hash(frame.copy())
    inverted = img_with_rect(base=(10, 10, 10), fill=(240, 240, 240))
    assert hamming_distance(difference_hash(frame),
                            difference_hash(inverted)) > 8
    noisy = frame.copy()
    ImageDraw.Draw(noisy).point((5, 5), fill=(0, 0, 0))
    assert hamming_distance(average_hash(frame), average_hash(noisy)) <= 2


def test_coerce_image_forms():
    frame = img((200, 100, 50), size=(64, 48))
    assert coerce_image(frame) is frame
    assert coerce_image(frame.tobytes(), size=(64, 48)).size == (64, 48)
    buf = io.BytesIO()
    frame.save(buf, format="JPEG")
    assert coerce_image(buf.getvalue()).size == (64, 48)
    assert coerce_image(fake_frame(frame)).size == (64, 48)
    expect_raises(TypeError, lambda: coerce_image(object()))


def test_diff_identical_and_roi_detection():
    base = img((240, 240, 240))
    same = diff_frames(base, base.copy())
    assert same.change_score == 0.0 and same.rois == []
    changed = diff_frames(base, img_with_rect())
    assert changed.change_score > 0.05
    assert changed.changed_tiles > 0
    # Some ROI must cover the drawn rectangle's centre.
    assert any(r.x <= 400 < r.right and r.y <= 225 < r.bottom
               for r in changed.rois)
    full = diff_frames(img((0, 0, 0)), img((255, 255, 255)))
    assert full.change_score > 0.9


def test_merge_rois():
    merged = merge_rois([Rect(0, 0, 40, 40), Rect(40, 0, 40, 40),
                         Rect(500, 300, 40, 40)])
    assert Rect(0, 0, 80, 40) in merged and len(merged) == 2


# -- config ------------------------------------------------------------------

def test_config_defaults_off_and_validation():
    cfg = LiveFeedConfig()
    assert cfg.enabled is False and cfg.mode == "keyframe"
    assert cfg.idle_fps <= cfg.active_fps <= cfg.fps_cap
    expect_raises(ValueError, lambda: LiveFeedConfig(mode="stream"))
    app_cfg = SimpleNamespace(live_feed_enabled=True, live_feed_mode="realtime",
                              live_feed_fps_cap=4.0, live_feed_max_minutes=2.5,
                              live_feed_frame_budget=42)
    built = LiveFeedConfig.from_app_config(app_cfg)
    assert built.enabled and built.mode == "realtime"
    assert built.fps_cap == 4.0 and built.max_duration_s == 150.0
    assert built.frame_budget == 42


# -- selector ----------------------------------------------------------------

def test_selector_static_reduction_over_90pct():
    sel = selector(heartbeat_s=15.0)
    frame = img_with_rect()
    for i in range(100):
        sel.consider(frame, ts=i / 10.0)
    assert sel.stats.seen == 100
    assert sel.stats.emitted == 1
    assert sel.stats.reduction_pct > 90.0


def test_selector_emits_on_big_change():
    sel = selector(active_fps=5.0, fps_cap=5.0)
    assert sel.consider(img((0, 0, 0)), ts=0.0).reason == "first"
    decision = sel.consider(img((255, 255, 255)), ts=1.0)
    assert decision.emit and decision.reason == "change"
    assert decision.change_score > 0.5 and decision.rois


def test_selector_fps_cap_too_soon_then_emits():
    sel = selector(active_fps=2.0, fps_cap=2.0, idle_fps=0.5)
    sel.consider(img((0, 0, 0)), ts=0.0)
    early = sel.consider(img((255, 255, 255)), ts=0.1)
    assert not early.emit and early.reason == "too-soon"
    # Reference is still the last emitted frame, so the change is not lost.
    later = sel.consider(img((255, 255, 255)), ts=0.6)
    assert later.emit and later.reason == "change"


def test_selector_budget_and_heartbeat():
    sel = selector(frame_budget=2, active_fps=10.0, fps_cap=10.0)
    assert sel.consider(img((0, 0, 0)), ts=0.0).emit
    assert sel.consider(img((255, 255, 255)), ts=1.0).emit
    blocked = sel.consider(img((0, 0, 0)), ts=2.0)
    assert not blocked.emit and blocked.reason == "budget-exhausted"

    heart = selector(heartbeat_s=5.0)
    frame = img_with_rect()
    heart.consider(frame, ts=0.0)
    assert heart.consider(frame, ts=4.0).reason == "static"
    beat = heart.consider(frame, ts=5.0)
    assert beat.emit and beat.reason == "heartbeat"


def test_selector_adaptive_fps():
    sel = selector(idle_fps=0.2, active_fps=4.0, fps_cap=4.0)
    sel.consider(img((0, 0, 0)), ts=0.0)
    sel.consider(img((255, 255, 255)), ts=1.0)
    assert sel.current_fps == 4.0
    frame = img((255, 255, 255))
    for i in range(20):
        sel.consider(frame, ts=2.0 + i)
    assert sel.current_fps <= 0.21  # decayed back to idle


# -- provider capability -----------------------------------------------------

def test_capability_and_mode_resolution():
    live = capability_for("gemini:gemini-2.5-flash-live-preview")
    assert live.supports_realtime_video and live.transport == "websocket"
    assert capability_for(
        "models/gemini-2.5-flash-native-audio-preview-12-2025"
    ).supports_realtime_video
    shot = capability_for("gemini:gemini-2.5-flash")
    assert not shot.supports_realtime_video and shot.supports_keyframes
    assert not capability_for("groq:meta-llama/llama-4-scout-17b-16e-instruct").supports_realtime_video
    assert capability_for("ollama:llava").transport == "local-screenshot"

    effective, reason = resolve_mode("realtime", "groq:some-model")
    assert effective == "keyframe" and "falling back" in reason
    assert resolve_mode("realtime", "gemini:x-live").effective == "realtime"
    assert resolve_mode("realtime", "gemini:x-live").fallback_reason == ""
    assert resolve_mode("off", "gemini:x-live").effective == "off"
    assert resolve_mode("keyframe", "anthropic:claude").effective == "keyframe"
    expect_raises(ValueError, lambda: resolve_mode("warp", "gemini:x"))


# -- engine gates ------------------------------------------------------------

def test_engine_refuses_when_disabled_or_off():
    events = []
    eng = engine(events, config=LiveFeedConfig(enabled=False))
    ok, reason = eng.start(threaded=False)
    assert not ok and "disabled" in reason and eng.indicator_text == "OFF"
    eng2 = engine(events, config=LiveFeedConfig(enabled=True, mode="off"))
    ok, _ = eng2.start(threaded=False)
    assert not ok and not eng2.is_running


def test_engine_local_only_refuses_cloud_allows_local():
    events = []
    privacy = PrivacyCenter(local_only=True, default_capture="allow")
    eng = engine(events, privacy=privacy, provider="gemini:flash-live")
    ok, reason = eng.start(threaded=False)
    assert not ok and "local-only" in reason
    assert not eng.is_running and eng.indicator_text == "OFF"
    assert any(e.kind == "error" for e in events)

    local = engine([], privacy=privacy, provider="ollama:llava")
    ok, _ = local.start(threaded=False)
    assert ok and local.indicator_text == "LIVE"
    local.stop()


def test_engine_blocked_app_pauses_and_resumes():
    events = []
    privacy = PrivacyCenter(capture_deny=["bank.exe"], default_capture="allow")
    eng = engine(events, privacy=privacy)
    assert eng.start(threaded=False)[0]
    assert eng.process_frame(fake_frame(), ts=1000.0) is not None
    assert eng.process_frame(fake_frame(exe="bank.exe"), ts=1001.0) is None
    assert eng.indicator_text == "PAUSED" and eng.is_paused
    assert eng.process_frame(fake_frame(exe="bank.exe"), ts=1002.0) is None
    paused = [e for e in events if e.kind == "paused_blocked_app"]
    assert len(paused) == 1  # one event per blocked episode, no spam
    assert eng.stats.blocked == 2
    assert eng.process_frame(fake_frame(img((255, 255, 255))), ts=1003.0)
    assert eng.indicator_text == "LIVE"
    assert any(e.kind == "resumed" for e in events)
    eng.stop()


def test_engine_ask_needs_session_consent():
    privacy = PrivacyCenter(default_capture="ask")
    eng = engine([], privacy=privacy)
    eng.start(threaded=False)
    assert eng.process_frame(fake_frame(), ts=1000.0) is None
    assert eng.indicator_text == "PAUSED"
    eng.stop()

    consented = engine([], privacy=PrivacyCenter(default_capture="ask"),
                       session_consent=True)
    consented.start(threaded=False)
    assert consented.process_frame(fake_frame(), ts=1000.0) is not None
    consented.stop()


def test_engine_records_data_flow_metadata_only():
    privacy = PrivacyCenter(default_capture="allow")
    eng = engine([], privacy=privacy, provider="gemini:flash")
    eng.start(threaded=False)
    event = eng.process_frame(fake_frame(), ts=1000.0)
    assert event is not None and event.jpeg
    entries = privacy.ledger.entries()
    assert len(entries) == 1
    assert entries[0]["purpose"] == "live_feed_keyframe"
    assert entries[0]["modality"] == "screenshot"
    assert entries[0]["bytes"] == len(event.jpeg)
    assert entries[0]["app"] == "notepad.exe"
    eng.stop()


# -- engine lifecycle --------------------------------------------------------

def test_engine_pause_resume_stop_idempotent():
    events = []
    eng = engine(events)
    eng.start(threaded=False)
    assert eng.indicator_text == "LIVE" and eng.is_live
    eng.pause()
    assert eng.indicator_text == "PAUSED"
    assert eng.process_frame(fake_frame(), ts=1000.0) is None
    eng.resume()
    assert eng.process_frame(fake_frame(), ts=1000.0) is not None
    eng.stop()
    eng.stop()  # idempotent
    assert eng.indicator_text == "OFF"
    assert [e.kind for e in events].count("stopped") == 1
    assert eng.process_frame(fake_frame(), ts=1001.0) is None


def test_engine_budget_auto_stop():
    events = []
    cfg = LiveFeedConfig(enabled=True, frame_budget=2, max_duration_s=0,
                         active_fps=10.0, fps_cap=10.0, heartbeat_s=60)
    eng = engine(events, config=cfg)
    eng.start(threaded=False)
    assert eng.process_frame(fake_frame(img((0, 0, 0))), ts=1000.0)
    assert eng.process_frame(fake_frame(img((255, 255, 255))), ts=1001.0)
    assert not eng.is_running
    kinds = [e.kind for e in events]
    assert "budget_exhausted" in kinds and "stopped" in kinds
    assert eng.stats.emitted == 2


def test_engine_max_duration_and_idle_auto_stop():
    now = [1000.0]
    events = []
    cfg = LiveFeedConfig(enabled=True, frame_budget=0, max_duration_s=30,
                         heartbeat_s=60)
    eng = engine(events, config=cfg, clock=lambda: now[0])
    eng.start(threaded=False)
    eng.process_frame(fake_frame(), ts=1000.0)
    now[0] = 1031.0
    assert eng.process_frame(fake_frame(), ts=1031.0) is None
    assert not eng.is_running
    assert any(e.kind == "max_duration" for e in events)

    idle_events = []
    cfg2 = LiveFeedConfig(enabled=True, frame_budget=0, max_duration_s=0,
                          heartbeat_s=60, idle_auto_stop_s=5.0)
    eng2 = engine(idle_events, config=cfg2, clock=lambda: now[0])
    now[0] = 2000.0
    eng2.start(threaded=False)
    eng2.process_frame(fake_frame(), ts=2000.0)
    assert eng2.process_frame(fake_frame(), ts=2006.0) is None
    assert not eng2.is_running
    stopped = [e for e in idle_events if e.kind == "stopped"]
    assert stopped and stopped[0].reason == "idle-auto-stop"


def test_engine_backpressure_drops_oldest():
    cfg = LiveFeedConfig(enabled=True, queue_maxsize=3, frame_budget=0,
                         max_duration_s=0)
    eng = engine([], config=cfg)
    eng.start(threaded=False)
    for _ in range(10):
        assert eng._enqueue(fake_frame())  # never blocks, never raises
    assert eng.queue_depth == 3
    assert eng.stats.dropped == 7
    eng.stop()


def test_engine_roi_only_crops_and_sink_receives():
    sink = CollectingSink()
    cfg = LiveFeedConfig(enabled=True, frame_budget=0, max_duration_s=0,
                         roi_only=True, active_fps=10.0, fps_cap=10.0,
                         heartbeat_s=60)
    eng = engine([], config=cfg, sink=sink)
    eng.start(threaded=False)
    eng.process_frame(img((240, 240, 240)), ts=1000.0)
    event = eng.process_frame(img_with_rect(), ts=1001.0)
    assert event is not None and event.rois
    assert event.width < 640 and event.height < 360
    assert len(sink.frames) == 2 and sink.frames[-1][0] == event.jpeg
    eng.stop()


def test_engine_realtime_mode_fps_capped():
    sink = CollectingSink()
    cfg = LiveFeedConfig(enabled=True, mode="realtime", fps_cap=2.0,
                         frame_budget=0, max_duration_s=0)
    eng = engine([], config=cfg, provider="gemini:flash-live", sink=sink)
    assert eng.effective_mode == "realtime" and eng.fallback_reason == ""
    eng.start(threaded=False)
    assert eng.process_frame(fake_frame(), ts=1000.0) is not None
    assert eng.process_frame(fake_frame(), ts=1000.1) is None  # fps cap
    assert eng.process_frame(fake_frame(), ts=1000.6) is not None
    assert len(sink.frames) == 2
    eng.stop()

    # Realtime requested on a screenshot provider falls back, visibly.
    fallback = engine([], config=cfg, provider="groq:some-model")
    assert fallback.effective_mode == "keyframe"
    assert "falling back" in fallback.fallback_reason


def test_session_sink_adapter_requires_send_frame():
    expect_raises(TypeError, lambda: SessionSinkAdapter(object()))
    sent = []
    adapter = SessionSinkAdapter(SimpleNamespace(send_frame=sent.append))
    adapter.send_frame(b"jpeg", 1.0)
    assert sent == [b"jpeg"]


def test_engine_threaded_start_stop():
    events = []
    frames = [fake_frame(img((i * 40 % 256, 0, 0))) for i in range(6)]
    state = {"i": 0}

    def capture():
        frame = frames[state["i"] % len(frames)]
        state["i"] += 1
        return frame

    cfg = LiveFeedConfig(enabled=True, frame_budget=0, max_duration_s=0,
                         fps_cap=50.0, active_fps=50.0, idle_fps=10.0,
                         heartbeat_s=60, poll_interval_s=0.01)
    eng = LiveFeedEngine(capture, on_event=events.append, config=cfg,
                         privacy=PrivacyCenter(default_capture="allow"),
                         provider_spec="gemini:flash")
    ok, _ = eng.start()
    assert ok
    deadline = time.time() + 5.0
    while time.time() < deadline:
        if any(e.kind == "keyframe" for e in events):
            break
        time.sleep(0.02)
    assert any(e.kind == "started" for e in events)
    assert any(e.kind == "keyframe" for e in events)
    assert eng.indicator_text == "LIVE"
    eng.stop()
    assert eng.indicator_text == "OFF"
    assert any(e.kind == "stopped" for e in events)
