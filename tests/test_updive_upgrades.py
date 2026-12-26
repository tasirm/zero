"""Tests for zero-overhead UpDive-borrowed upgrades (anti-echo, lazy VK_MENU, single-Esc, Live PCM, 19 MCP tools)."""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch


def test_anti_echo_guard_with_450ms_tail():
    from zero_app.voice import AlwaysListener

    al = AlwaysListener(on_utterance=lambda b: None)
    assert al.is_echo_guarded is False
    al.set_speaking(True)
    assert al.is_echo_guarded is True
    al.set_speaking(False, tail_ms=250)
    assert al.is_echo_guarded is True  # still inside room-echo tail
    time.sleep(0.28)
    assert al.is_echo_guarded is False


def test_lazy_vk_menu_focus_unlock_only_when_needed():
    from zero_app import win_platform as wp

    fake_u32 = MagicMock()
    fake_u32.IsIconic.return_value = False
    # Case 1: SetForegroundWindow succeeds -> NEVER taps VK_MENU!
    fake_u32.SetForegroundWindow.return_value = 1
    fake_u32.GetForegroundWindow.return_value = 123
    with patch.object(wp, "user32", fake_u32):
        assert wp.focus_window(123) is True
        fake_u32.keybd_event.assert_not_called()

    # Case 2: First SetForegroundWindow blocked -> taps VK_MENU (0x12) down & up and retries!
    fake_u32.reset_mock()
    fake_u32.SetForegroundWindow.side_effect = [0, 1]
    fake_u32.GetForegroundWindow.side_effect = [123]
    with patch.object(wp, "user32", fake_u32):
        assert wp.focus_window(123) is True
        assert fake_u32.keybd_event.call_count == 2
        assert fake_u32.keybd_event.call_args_list[0].args[0] == 0x12
        fake_u32.BringWindowToTop.assert_called_once_with(123)


def test_gemini_live_barge_in_flush():
    from zero_app.capture import ScreenCapturer
    from zero_app.gemini_live import GeminiLiveSession

    sess = GeminiLiveSession(ScreenCapturer(), on_text=lambda t: None, on_state=lambda o, m: None, enable_audio_io=True)
    sess._play_queue.put_nowait(b"\x01\x02" * 100)
    assert not sess._play_queue.empty()
    sess.flush_audio_output()
    assert sess._play_queue.empty()


def test_zero_mcp_exposes_19_tools_including_updive_additions():
    from zero_app.zero_mcp import handle_rpc

    resp = handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert resp is not None
    names = {t["name"] for t in resp["result"]["tools"]}
    assert len(names) >= 19
    for needed in ("zero_list_windows", "zero_focus_window", "zero_mouse_action", "zero_keyboard_action", "zero_speak"):
        assert needed in names

    # Call zero_list_windows cleanly
    r_win = handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "zero_list_windows", "arguments": {}}})
    assert r_win is not None and not r_win["result"].get("isError")
