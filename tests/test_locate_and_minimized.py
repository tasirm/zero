"""Regression tests for minimized window restore, pointer-first locate -> guide fallback, and voice fillers."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from zero_app.app_switcher import switch_or_launch_app
from zero_app.local_router import clean_locate_query, parse_local_intent, strip_voice_fillers
from zero_app.win_platform import WindowInfo


def test_strip_voice_fillers_and_clean_locate_query():
    assert strip_voice_fillers("to show me the recycle bin with the pointer") == "show me the recycle bin with the pointer"
    assert strip_voice_fillers("Hey Zero, open facebook.com in chrome") == "open facebook.com in chrome"
    assert clean_locate_query("the recycle bin with the pointer") == "recycle bin"
    assert clean_locate_query("my downloads folder on screen using the mouse") == "downloads folder"
    assert clean_locate_query("the Settings button with cursor") == "Settings button"

    it = parse_local_intent("Hey Zero, open facebook.com in chrome")
    assert it is not None and it.kind == "open_url" and it.args == {"url": "https://facebook.com", "browser": "chrome"}


def test_switch_or_launch_app_restores_minimized_chrome_instead_of_spawning_duplicate():
    minimized_chrome = WindowInfo(hwnd=999, pid=1234, exe="chrome.exe", title="New Tab - Google Chrome", rect=(0, 0, 100, 100))
    with (
        patch("zero_app.app_switcher.list_visible_windows", return_value=[minimized_chrome]) as mock_list,
        patch("zero_app.app_switcher.focus_window", return_value=True) as mock_focus,
        patch("zero_app.app_switcher.launch_windows_app") as mock_launch,
    ):
        ok, info, kind = switch_or_launch_app("Google Chrome", verify_launch=True)
    assert ok is True and kind == "switched" and "chrome" in info.lower()
    mock_list.assert_called_once_with(include_minimized=True)
    mock_focus.assert_called_once_with(999)
    mock_launch.assert_not_called()


def test_locate_visible_target_moves_real_pointer_and_guides_when_occluded():
    from zero_app.app import ZeroController

    moves: list[tuple[int, int]] = []
    overlays: list[dict] = []
    steps: list[str] = []

    fake_self = SimpleNamespace(
        cfg=SimpleNamespace(
            mode="drive",
            pointer_offset_x=0,
            pointer_offset_y=0,
            speak_replies=False,
            tts_rate=1,
            cdp_enabled=False,
            cdp_port=9222,
            frame_max_width=896,
            jpeg_quality=55,
            blackout_password_managers=True,
            blocked_apps=[],
            enable_icon_matching=False,
        ),
        _last_user_hwnd=0,
        _last_located=None,
        _last_reply_text="",
        memory=SimpleNamespace(record=lambda a, b: None),
        hooks=SimpleNamespace(notify_synthetic_input=lambda s: None),
        drive=SimpleNamespace(move=lambda x, y: moves.append((x, y))),
        overlay=SimpleNamespace(handle_overlay_event=lambda e: overlays.append(e)),
        popover=SimpleNamespace(add_step=lambda msg, col="": steps.append(msg)),
        uia=SimpleNamespace(
            find_element_by_name=lambda hwnd, q: None,
            scan_desktop_icons=lambda: [],
            find_taskbar_app=lambda q: None,
        ),
        capturer=SimpleNamespace(grab=lambda *a, **k: None),
    )

    fake_self._draw_point_guide = lambda *a, **k: ZeroController._draw_point_guide(fake_self, *a, **k)
    desk_icon = [{"name": "Recycle Bin", "rect": (75, 119, 150, 204), "cx": 112, "cy": 161}]

    # Case 1: Desktop IS visible -> moves real Windows pointer to exact center (112, 161) AND draws reticle!
    with (
        patch("zero_app.app.frontmost_window", return_value=None),
        patch("zero_app.uia_fast.scan_desktop_icons_fast", return_value=desk_icon),
        patch("zero_app.win_platform.is_desktop_foreground", return_value=True),
    ):
        ok = ZeroController._locate_single_pass(fake_self, "recycle bin", 0)
    assert ok is True
    assert moves == [(112, 161)]
    assert any(e.get("kind") == "reticle" and e.get("x") == 112 and e.get("y") == 161 for e in overlays)

    # Case 2: Desktop icon is occluded behind another window -> shows Guide message, does NOT move pointer blindly!
    moves.clear()
    overlays.clear()
    steps.clear()
    fake_u32 = MagicMock()
    fake_u32.WindowFromPoint.return_value = 555
    fake_u32.GetAncestor.return_value = 555
    with (
        patch("zero_app.app.frontmost_window", return_value=SimpleNamespace(hwnd=555, exe="chrome.exe", title="Tab", rect=(0, 0, 1280, 720))),
        patch("zero_app.uia_fast.scan_desktop_icons_fast", return_value=desk_icon),
        patch("zero_app.win_platform.is_desktop_foreground", return_value=False),
        patch("ctypes.windll.user32", fake_u32),
    ):
        ok2 = ZeroController._locate_single_pass(fake_self, "recycle bin", 555)
    assert ok2 is True
    assert moves == []
    assert any("behind this window" in s for s in steps)
