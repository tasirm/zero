"""Tests for DeskDive & Skydive features ported into Igris."""

from __future__ import annotations

from zero_app.igris_mcp import handle_rpc
from zero_app.smart_actions import pick_model_profile
from zero_app.verifier import ActionTimeline, screen_changed, verify_action_with_retry


def test_mcp_server_initialize_and_tools():
    init = handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init["result"]["serverInfo"]["name"] == "zero"

    tl = handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {t["name"] for t in tl["result"]["tools"]}
    assert {
        "zero_observe", "zero_screen_map", "zero_ocr_offline", "zero_locate_element",
        "zero_open_app", "zero_click_ui", "zero_ocr_screen", "zero_system_health",
    }.issubset(names)

    # Legacy igris_* tool calls still route cleanly via alias map
    call = handle_rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "igris_system_health", "arguments": {}}})
    assert "RAM:" in call["result"]["content"][0]["text"]


def test_dual_profile_routing():
    assert pick_model_profile("click submit") == "fast"
    assert pick_model_profile("open edge") == "fast"
    assert pick_model_profile("explain step by step how this chart compares to last quarter") == "reasoning"
    assert pick_model_profile("summarize the email on screen") == "reasoning"


def test_action_timeline_and_verifier():
    tl = ActionTimeline(max_steps=5)
    tl.add("click 100 200", "drive", True, x=100, y=200)
    tl.add("click 300 400", "drive", True, x=300, y=400)
    rec = tl.recent()
    assert len(rec) == 2 and rec[0]["num"] == 1 and rec[1]["cx"] == 300
    assert tl.last_command() == "click 300 400"

    assert screen_changed("aaa", "bbb")
    assert not screen_changed("aaa", "aaa")

    retried = []
    ok, _verified, note = verify_action_with_retry(
        action_fn=lambda: (False, "missed"),
        fallback_fn=lambda: (retried.append(1) or True, "recovered"),
        settle_s=0.01,
    )
    assert ok and retried == [1]
