"""Regression tests for post-011b058 log failures & Skydive-alternative upgrades."""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

from zero_app.browser_tabs import parse_tab_command
from zero_app.capture import CapturedFrame
from zero_app.config import AppConfig
from zero_app.engine import ZeroEngine, _provider_chain
from zero_app.local_router import parse_local_intent
from zero_app.smart_actions import universal_uia_click


def test_close_this_browser_tab():
    assert parse_tab_command("Close this Chrome tab.") == {"target": "current", "browser": "chrome"}
    assert parse_tab_command("Close current Edge tab.") == {"target": "current", "browser": "edge"}
    assert parse_tab_command("close this brave tab") == {"target": "current", "browser": "brave"}
    assert parse_tab_command("Close this tab.") == {"target": "current", "browser": ""}
    assert parse_tab_command("Close other Chrome tabs") == {"target": "others", "browser": "chrome"}


def test_named_website_routing():
    r1 = parse_local_intent("Open Gmail in new tab.")
    assert r1 is not None and r1.kind == "open_url"
    assert r1.args["url"] == "https://mail.google.com"
    assert r1.args.get("new_tab") is True

    r2 = parse_local_intent("open youtube in chrome")
    assert r2 is not None and r2.kind == "open_url"
    assert r2.args["url"] == "https://www.youtube.com"
    assert r2.args["browser"] == "chrome"

    r3 = parse_local_intent("open a new tab in edge and open github")
    assert r3 is not None and r3.kind == "open_url"
    assert r3.args["url"] == "https://github.com"
    assert r3.args["browser"] == "edge"
    assert r3.args.get("new_tab") is True

    r4 = parse_local_intent("open whatsapp web")
    assert r4 is not None and r4.kind == "open_url"
    assert r4.args["url"] == "https://web.whatsapp.com"

    # Desktop app names should NOT be hijacked into web URLs
    assert parse_local_intent("open whatsapp") is None
    assert parse_local_intent("open spotify") is None


def test_field_write_and_asr_typos():
    r1 = parse_local_intent("In the subject section write resume.")
    assert r1 is not None and r1.kind == "field_write"
    assert r1.args["field"] == "subject"
    assert r1.args["text"] == "resume"

    # Real log voice typo: "il" -> "in", "right" -> "write"
    r2 = parse_local_intent("il subject section right notification")
    assert r2 is not None and r2.kind == "field_write"
    assert r2.args["field"] == "subject"
    assert r2.args["text"] == "notification"

    r3 = parse_local_intent("In the to section write alice@example.com")
    assert r3 is not None and r3.kind == "field_write"
    assert r3.args["field"] == "to"
    assert r3.args["text"] == "alice@example.com"

    r4 = parse_local_intent("In the body section write an email saying that I won't be able to get to the location and")
    assert r4 is not None and r4.kind == "field_write"
    assert r4.args["field"] == "body"
    assert r4.args["text"] == "I won't be able to get to the location"

    r5 = parse_local_intent("write hello world in subject")
    assert r5 is not None and r5.kind == "field_write"
    assert r5.args["field"] == "subject"
    assert r5.args["text"] == "hello world"

    # Generative requests stay with AI
    assert parse_local_intent("In the body section write an email about my vacation") is None


def test_bare_on_desktop_routes_locally():
    for phrase in ("on desktop", "show desktop", "go to desktop"):
        res = parse_local_intent(phrase)
        assert res is not None and res.kind == "show_desktop"


def test_speculative_frame_cache():
    eng = ZeroEngine(
        cfg_getter=AppConfig,
        capturer=MagicMock(),
        uia=MagicMock(),
        executor=MagicMock(),
        on_event=lambda _: None,
        cancel_event=threading.Event(),
    )
    frame = CapturedFrame(
        jpeg=b"abc",
        width=800,
        height=600,
        phys_width=800,
        phys_height=600,
        origin_x=0,
        origin_y=0,
        target_hwnd=123,
        target_pid=1,
        target_exe="msedge.exe",
        target_title="Gmail",
        captured_ts=time.monotonic(),
        changed=True,
    )
    eng.stash_speculative_frame(frame, hwnd=123)
    assert eng.consume_speculative_frame(hwnd=999) is None  # wrong window invalidates

    eng.stash_speculative_frame(frame, hwnd=123)
    got = eng.consume_speculative_frame(hwnd=123)
    assert got is frame
    assert eng.consume_speculative_frame(hwnd=123) is None  # single-consume

    eng.stash_speculative_frame(frame, hwnd=123)
    eng._spec_ts = time.monotonic() - 10.0
    assert eng.consume_speculative_frame(hwnd=123, max_age_s=3.5) is None  # expired


def test_provider_chain_primary_then_cross_vendor_fallback():
    cfg = AppConfig(
        provider="gemini:gemini-3.1-flash-lite",
        fallback_provider="groq:meta-llama/llama-4-scout-17b-16e-instruct",
        strictly_free_mode=True,
        auto_fallback_on_429=True,
    )
    with patch("zero_app.engine.has_key", side_effect=lambda v: v in ("gemini", "groq")):
        chain = _provider_chain(cfg.provider, cfg.fallback_provider, cfg)
    # No same-vendor secondary: provider walks all healthy Gemini keys
    # first, then cross-vendor Groq.
    assert chain == ["gemini:gemini-3.1-flash-lite", "groq:meta-llama/llama-4-scout-17b-16e-instruct"]


def test_universal_uia_click_prefers_fast_csharp_finder():
    fake_uia = MagicMock()
    fake_uia.find_taskbar_app.return_value = None
    with patch("zero_app.uia_fast.find_control_fast", return_value={
        "found": True,
        "role": "button",
        "name": "Compose",
        "rect": [10, 120, 110, 160],
        "cx": 60,
        "cy": 140,
        "source": "uia-doc",
    }) as mock_find:
        ok, label, rect = universal_uia_click(fake_uia, "compose", target_hwnd=42)
    mock_find.assert_called_once()
    assert ok is True
    assert label == "coord:Compose"
    assert rect == (10, 120, 110, 160)
