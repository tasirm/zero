"""Tests for post-ea36bd2 log fixes, native zero_native.exe helper, and Skydive/Opensky/Jiwa parity."""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

from zero_app.config import AppConfig
from zero_app.engine import ZeroEngine
from zero_app.local_router import parse_local_intent
from zero_app.skydive_features import (
    LayoutHistory,
    glide_points,
    is_acknowledgement,
    is_likely_ambient_chatter,
    parse_browser_voice,
    parse_layout_command,
    parse_voice_math,
)


def test_post_ea36bd2_log_regressions():
    # 1. Address bar direct navigation (was 15,179 ms via LLM!)
    ab = parse_local_intent("In the address bar type facebook.com")
    assert ab is not None and ab.kind == "address_bar_write" and ab.args["text"] == "facebook.com"

    # 2. Compound "in that" phrasing (was 11,141 ms via LLM!)
    ig = parse_local_intent("Open a new tab and open Instagram in that.")
    assert ig is not None and ig.kind == "open_url"
    assert ig.args["url"] == "https://www.instagram.com"
    assert ig.args.get("new_tab") is True

    # 3. Zero self-settings command (previously right-clicked Zero's desktop icon!)
    sc = parse_local_intent("Click on settings in Zero.")
    assert sc is not None and sc.kind == "self_command" and sc.args["action"] == "settings"
    sk = parse_local_intent("open api keys in zero")
    assert sk is not None and sk.kind == "self_command" and sk.args["action"] == "keys"

    # 4. Pure Hinglish ack ("Sahi hai.") -> 0-API ack
    ack = parse_local_intent("Sahi hai.")
    assert ack is not None and ack.kind == "ack"
    assert is_acknowledgement("Theek hai.") is True

    # 5. Self-diagnostics & screen recording intents
    assert parse_local_intent("check my computer").kind == "self_check"  # type: ignore[union-attr]
    rec = parse_local_intent("record screen for 7 seconds")
    assert rec is not None and rec.kind == "record_screen" and rec.args["seconds"] == 7


def test_ambient_chatter_safety_gate():
    assert is_likely_ambient_chatter("Isliye aaj subah saaf kuch chahiye.") is True
    assert is_likely_ambient_chatter("Pagal ho gaye ho kya?") is True
    assert is_likely_ambient_chatter("Sahi hai.") is True

    assert is_likely_ambient_chatter("Open Chrome") is False
    assert is_likely_ambient_chatter("click compose") is False
    assert is_likely_ambient_chatter("chrome kholo") is False
    assert is_likely_ambient_chatter("facebook.com") is False
    assert is_likely_ambient_chatter("what is on this screen?") is False


def test_voice_math_english_and_hinglish():
    assert parse_voice_math("what is 24 times 15") == {"expr": "24 * 15", "result": "360"}
    assert parse_voice_math("calculate 450 / 9") == {"expr": "450 / 9", "result": "50"}
    assert parse_voice_math("23 ko 7 se multiply karo") == {"expr": "23 * 7", "result": "161"}
    assert parse_voice_math("45 aur 18 jodo") == {"expr": "45 + 18", "result": "63"}
    assert parse_voice_math("100 me se 35 ghatao") == {"expr": "100 - 35", "result": "65"}
    assert parse_voice_math("divide 10 by 0") == {"expr": "10 / 0", "result": "Cannot divide by zero"}
    # Date/phone hyphenation must NOT trigger math
    assert parse_voice_math("2026-12") is None


def test_layout_commands_and_undo_stack():
    assert parse_layout_command("put chrome on left and edge on right") == {
        "kind": "split", "left": "chrome", "right": "edge"
    }
    assert parse_layout_command("chrome aur notepad side by side laga do") == {
        "kind": "split", "left": "chrome", "right": "notepad"
    }
    assert parse_layout_command("swap windows") == {"kind": "swap"}
    assert parse_layout_command("undo layout") == {"kind": "undo"}

    hist = LayoutHistory()
    hist.push([(1, (0, 0, 500, 500)), (2, (500, 0, 1000, 500))])
    popped = hist.pop()
    assert popped is not None and len(popped.rects) == 2
    assert hist.pop() is None


def test_browser_voice_and_scroll_memory():
    assert parse_browser_voice("page reload karo") == {"kind": "hotkey", "combo": "ctrl+r", "label": "Reloaded page"}
    assert parse_browser_voice("scroll down 2 pages") == {"kind": "scroll", "dy": -14, "dir": 1}
    assert parse_browser_voice("scroll up half a page") == {"kind": "scroll", "dy": 4, "dir": -1}
    # Opensky CMD-5: "a little more" remembers scroll direction for 15 s
    assert parse_browser_voice("a little more", last_scroll_dir=1, last_scroll_age_s=3.0) == {"kind": "scroll", "dy": -4}
    assert parse_browser_voice("a little more", last_scroll_dir=1, last_scroll_age_s=20.0) is None


def test_quintic_glide_monotonic():
    pts = glide_points((10, 20), (210, 120), slow=False)
    assert pts[-1] == (210, 120)
    assert all(10 <= x <= 210 and 20 <= y <= 120 for x, y in pts)
    assert all(pts[i][0] <= pts[i + 1][0] for i in range(len(pts) - 1))


def test_hedged_failover_rescues_slow_primary():
    cfg = AppConfig(provider="gemini:gemini-3.1-flash-lite", fallback_provider="groq:meta-llama/llama-4-scout-17b-16e-instruct", fast_mode=True)
    eng = ZeroEngine(
        cfg_getter=lambda: cfg,
        capturer=MagicMock(),
        uia=MagicMock(),
        executor=MagicMock(),
        on_event=lambda _: None,
        cancel_event=threading.Event(),
    )
    eng._running = True

    def _fake_call(client, spec, *args, **kwargs):
        if "3.1-flash-lite" in spec:
            time.sleep(0.05)
            return "", "HTTP 429 rate limit", 429
        return '{"say":"ok","commands":["done"],"done":true}', "", 200

    with patch("zero_app.engine.has_key", return_value=True):
        with patch("zero_app.engine.call_vision_provider", side_effect=_fake_call):
            plan, err, used = eng._call_model_with_failover(
                cfg.provider, "prompt", None, b"", cfg, "open chrome", "drive"
            )
    assert err == ""
    assert plan["say"] == "ok"
    # Cross-vendor fallback (Groq) rescues; no same-vendor secondary.
    assert used == "groq:meta-llama/llama-4-scout-17b-16e-instruct"


def test_latest_run_regressions_tabs_hinglish_and_identity():
    from zero_app.browser_tabs import parse_tab_command, select_tab_targets
    from zero_app.hinglish import normalize_hinglish_command

    # 1. "Close the previous tab." MUST select idx-1, NEVER current tab!
    assert parse_tab_command("Close the previous tab.") == {"target": "previous", "browser": ""}
    assert parse_tab_command("Close the next tab.") == {"target": "next", "browser": ""}
    tabs = [
        {"name": "Tab A", "selected": False, "close": [10, 10]},
        {"name": "Tab B", "selected": True, "close": [50, 10]},
        {"name": "Tab C", "selected": False, "close": [90, 10]},
    ]
    assert [t["name"] for t in select_tab_targets(tabs, "previous")] == ["Tab A"]
    assert [t["name"] for t in select_tab_targets(tabs, "next")] == ["Tab C"]

    # 2. Compound Hinglish must NOT be mangled by greedy m_open into "open Nayi tab open karo..."!
    norm = normalize_hinglish_command("Nayi tab open karo aur usmein instagram.com open karo.")
    it = parse_local_intent(norm)
    assert it is not None and it.kind == "open_url", f"{norm!r} -> {it}"
    assert it.args["url"] == "https://instagram.com"
    assert it.args.get("new_tab") is True

    # 3. Identity & greetings answer in 0 API calls (no screenshot + UIA scan!)
    qr = parse_local_intent("kya naam hai tumhara?")
    assert qr is not None and qr.kind == "quick_reply" and "Zero" in qr.args["text"]
    assert parse_local_intent("what is your name?").kind == "quick_reply"  # type: ignore[union-attr]
    assert parse_local_intent("hello").kind == "quick_reply"  # type: ignore[union-attr]

    # 4. Fused STT URL ("OpenGithub.com") still routes locally
    fg = parse_local_intent("OpenGithub.com")
    assert fg is not None and fg.kind == "open_url" and fg.args["url"].lower() == "https://github.com"

    # 5. Focused search ("Search for zero") routes to fast focused_search without blocking RAG/web search
    fs = parse_local_intent("Search for zero")
    assert fs is not None and fs.kind == "focused_search" and fs.args["query"] == "zero"
    assert parse_local_intent("search my notes for taxes").kind == "rag_search"  # type: ignore[union-attr]
    assert parse_local_intent("search github.com for fastapi").kind == "search_domain"  # type: ignore[union-attr]
