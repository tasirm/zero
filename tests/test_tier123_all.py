"""Comprehensive tests for all 13 Tier 1, Tier 2, and Tier 3 upgrades (Zero v1.3.0)."""

from __future__ import annotations

import os
import struct
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def test_action_attempts_blocks_duplicates_and_allows_safe_reads():
    from zero_app.safety_guard import ActionAttempts, DuplicateActionError

    att = ActionAttempts()
    assert att.claim("move", text="100 200") is False
    assert att.claim("click", target="Send", effect="send") is True
    with pytest.raises(DuplicateActionError):
        att.claim("click", target="Send", effect="send")
    assert att.unknown is True
    att.clear()
    assert att.unknown is False
    assert att.claim("type", text="hello") is True


def test_semantic_expectations_and_verification():
    from zero_app.safety_guard import build_expectation, verify_expectation

    exp_sw = build_expectation("click", {"role": "switch", "name": "Dark Mode", "selected": False})
    assert exp_sw == {"kind": "state", "role": "switch", "name": "Dark Mode", "desired": True}
    assert verify_expectation(exp_sw, [{"name": "Dark Mode", "selected": True}]) is True
    assert verify_expectation(exp_sw, [{"name": "Dark Mode", "selected": False}]) is False

    exp_play = build_expectation("click", {"role": "button", "name": "Play"})
    assert verify_expectation(exp_play, [{"name": "Pause"}]) is True

    exp_foc = build_expectation("click", {"role": "field", "name": "Search", "rect": [10, 10, 200, 40]})
    assert verify_expectation(exp_foc, [], focused_info={"is_field": True, "name": "Search"}) is True
    assert verify_expectation(exp_foc, [], focused_info={"is_field": False, "name": ""}) is False


def test_intent_scope_english_hinglish_devanagari_and_corrections():
    from zero_app.safety_guard import parse_intent_scope

    s1 = parse_intent_scope("open Gmail and draft a reply, mat bhejna")
    assert s1.allows("send") == "refused"

    s2 = parse_intent_scope("don't delete the file, just open it")
    assert s2.allows("delete") == "refused"

    # Last correction wins!
    s3 = parse_intent_scope("mat bhejna, nahi, bhej do")
    assert s3.allows("send") == "yes"

    s4 = parse_intent_scope("ye PDF Riya ko bhej do")
    assert s4.allows("send") == "yes" and s4.allows("upload") == "yes"

    s5 = parse_intent_scope("फाइल डिलीट मत करना")
    assert s5.allows("delete") == "refused"


def test_app_switcher_finds_existing_and_verifies_launch():
    from zero_app.app_switcher import find_existing_app_window, verify_app_opened
    from zero_app.win_platform import WindowInfo

    wins = [
        WindowInfo(1, 10, "chrome.exe", "Lo-fi Beats - YouTube - Google Chrome", (0, 0, 1280, 720)),
        WindowInfo(2, 20, "ApplicationFrameHost.exe", "Calculator", (0, 0, 400, 600)),
        WindowInfo(3, 30, "notepad.exe", "notes.txt - Notepad", (0, 0, 600, 400)),
    ]
    assert find_existing_app_window(wins, "youtube").hwnd == 1  # type: ignore[union-attr]
    assert find_existing_app_window(wins, "calculator").hwnd == 2  # type: ignore[union-attr]
    assert find_existing_app_window(wins, "notepad").hwnd == 3  # type: ignore[union-attr]
    assert find_existing_app_window(wins, "Local Disk D") is None

    assert verify_app_opened("chrome", before_hwnd=9, timeout_s=0.2, poll_s=0.01, front_fn=lambda: wins[0]) is True
    assert verify_app_opened("chrome", before_hwnd=9, timeout_s=0.08, poll_s=0.01, front_fn=lambda: wins[2]) is False


def test_browser_tabs_english_hinglish_and_selection():
    from zero_app.browser_tabs import parse_tab_command, select_tab_targets

    assert parse_tab_command("close other tabs") == {"target": "others", "browser": ""}
    assert parse_tab_command("baaki tabs band karo") == {"target": "others", "browser": ""}
    assert parse_tab_command("YouTube wala tab band karo") == {"target": "title:youtube", "browser": ""}
    assert parse_tab_command("teesra tab band karo") == {"target": "index:3", "browser": ""}
    assert parse_tab_command("aakhri tab band karo") == {"target": "last", "browser": ""}
    assert parse_tab_command("close 2 tabs") == {"target": "count:2", "browser": ""}

    tabs = [
        {"name": "Google", "selected": False, "close": [100, 10]},
        {"name": "YouTube", "selected": True, "close": [250, 10]},
        {"name": "GitHub", "selected": False, "close": [400, 10]},
    ]
    assert [t["name"] for t in select_tab_targets(tabs, "others")] == ["GitHub", "Google"]
    assert [t["name"] for t in select_tab_targets(tabs, "right")] == ["GitHub"]
    assert [t["name"] for t in select_tab_targets(tabs, "title:youtube")] == ["YouTube"]


def test_numbers_overlay_parser_and_non_overlapping_layout():
    from zero_app.numbers_overlay import layout_badges, parse_number_command

    assert parse_number_command("show numbers") == "show"
    assert parse_number_command("hide numbers") == "hide"
    assert parse_number_command("click 3") == 3
    assert parse_number_command("click twenty one") == 21
    assert parse_number_command("click 99", active=True) == 0

    ctrls = [
        {"role": "button", "name": "Back", "rect": [100, 100, 160, 136]},
        {"role": "button", "name": "Forward", "rect": [170, 100, 230, 136]},
        {"role": "button", "name": "Refresh", "rect": [240, 100, 300, 136]},
    ]
    placed = layout_badges(ctrls, (0, 0, 1366, 768))
    assert len(placed) == 3
    assert [b["num"] for b in placed] == [1, 2, 3]


def test_voice_guard_continuation_hallucination_idle_keys_and_vad():
    from zero_app.voice_guard import (
        OptionalNeuralVAD,
        is_ignorable_idle_key,
        is_suspicious_transcript,
        may_continue_speech,
    )

    assert may_continue_speech("open Chrome and") is True
    assert may_continue_speech("scroll down aur") is True
    assert may_continue_speech("open Chrome", voiced_ms=500) is False
    assert may_continue_speech("kholo", voiced_ms=500) is True

    assert is_suspicious_transcript("thank you thank you thank you thank you") is True
    assert is_suspicious_transcript("hello " * 15, duration_s=0.5) is True
    assert is_suspicious_transcript("type hello hello hello hello") is False  # explicit dictation preserved!
    assert is_suspicious_transcript("open chrome") is False

    assert is_ignorable_idle_key(0xB3) is True
    assert is_ignorable_idle_key(0xC5) is True
    assert is_ignorable_idle_key(0x41) is False

    vad = OptionalNeuralVAD(stop_secs=0.25)
    silent = struct.pack("<160h", *([0] * 160))
    loud = struct.pack("<160h", *([4000] * 160))
    assert vad.is_speech(silent) is False
    assert vad.is_speech(loud) is True


def test_local_rag_sqlite_fts5_and_privacy_safe_memory(tmp_path):
    from zero_app.local_rag import LocalRAGStore
    from zero_app.memory_store import ConversationMemory, safe_excerpt

    rag = LocalRAGStore(db_path=tmp_path / "kb.db")
    (tmp_path / "internship.txt").write_text(
        "My summer internship starts on June 15 in Bengaluru with the ML platform team.",
        encoding="utf-8",
    )
    (tmp_path / "recipes.md").write_text("Masala chai uses ginger, cardamom, milk and black tea.", encoding="utf-8")
    fc, cc = rag.index_folder(tmp_path)
    assert fc == 2 and cc == 2
    hits = rag.search("internship start date Bengaluru", k=2)
    assert hits and "internship.txt" in hits[0]["source"]
    assert "June 15" in hits[0]["text"]

    # Privacy-safe memory scrubs secrets/emails/paths/digits
    assert safe_excerpt("my password is abc") == ""
    assert safe_excerpt("email bob@company.com") == ""
    assert safe_excerpt("C:\\Users\\Tasir\\secret.txt") == ""
    assert safe_excerpt("open chrome") == "open chrome"

    mem = ConversationMemory()
    mem.record_app("chrome.exe")
    mem.record_app("notepad.exe")
    assert mem.previous_app() == "chrome"


def test_zero_mcp_lists_rag_and_popover_cards():
    from PySide6.QtWidgets import QApplication

    from zero_app import zero_mcp
    from zero_app.popover import ZeroPopover

    resp = zero_mcp.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = {t["name"] for t in resp["result"]["tools"]}
    assert "zero_rag_search" in names

    _app = QApplication.instance() or QApplication([])
    pop = ZeroPopover(
        on_submit_task=lambda _: None, on_stop=lambda: None, on_mode_change=lambda _: None,
        on_target_change=lambda *_: None, on_mic_toggle=lambda: None,
        on_always_listen_toggle=lambda _: None, on_autonomous_toggle=lambda _: None,
        on_speed_change=lambda _: None, on_live_toggle=lambda _: None,
        on_show_timeline=lambda: None, on_open_settings=lambda _: None,
        on_macro=lambda _: None, on_quit=lambda: None,
    )
    pop.set_partial_transcript("open youtube")
    assert "open youtube" in pop.task_title.text()
    pop.add_citation_card("notes.md", "Meeting moved to Friday at 10 AM.")
    pop.close()


def test_sse_stream_openai_text_and_local_router_v13():
    from unittest.mock import MagicMock

    from zero_app.local_router import parse_local_intent
    from zero_app.providers import stream_openai_text

    assert parse_local_intent("switch back").kind == "switch_back"  # type: ignore[union-attr]
    assert parse_local_intent("index folder C:\\docs").kind == "rag_index"  # type: ignore[union-attr]
    assert parse_local_intent("what do my notes say about chai").args["query"] == "chai"  # type: ignore[union-attr]

    chunks = [
        'data: {"choices":[{"delta":{"content":"Hel"}}]}',
        'data: {"choices":[{"delta":{"content":"lo!"}}]}',
        "data: [DONE]",
    ]
    fake_resp = MagicMock(status_code=200)
    fake_resp.iter_lines.return_value = chunks
    fake_client = MagicMock()
    fake_client.stream.return_value.__enter__.return_value = fake_resp
    got = []
    full, err = stream_openai_text(fake_client, "http://127.0.0.1:1234/v1", "", "local", [], got.append, lambda: False)
    assert err == "" and full == "Hello!" and got == ["Hel", "lo!"]
