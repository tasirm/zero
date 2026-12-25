"""Regression tests for desktop minimize+find flow, routing accuracy, and speed fixes."""

from __future__ import annotations

from unittest.mock import patch

from zero_app.local_router import parse_local_intent
from zero_app.numbers_overlay import parse_number_command
from zero_app.win_platform import resolve_windows_app


def test_desktop_action_intents():
    for phrase, exp_action, exp_q in [
        ("Open zero from desktop.", "open", "zero"),
        ("open the Zero icon on my desktop", "open", "zero"),
        ("launch chrome from the desktop", "open", "chrome"),
        ("find Recycle Bin on desktop", "find", "recycle bin"),
        ("where is Zero on desktop?", "find", "zero"),
        ("minimize all and open zero from desktop", "open", "zero"),
        ("minimize all apps and find docs on desktop", "find", "docs"),
        ("go to desktop and open notepad", "open", "notepad"),
        ("double click my folder on desktop", "open", "folder"),
    ]:
        intent = parse_local_intent(phrase)
        assert intent is not None, f"missed intent for {phrase!r}"
        assert intent.kind == "desktop_action", f"wrong kind for {phrase!r}: {intent}"
        assert intent.args["action"] == exp_action, f"{phrase!r}: {intent.args}"
        assert intent.args["query"] == exp_q, f"{phrase!r}: {intent.args}"


def test_new_tab_and_numbers_overlay_intents():
    i1 = parse_local_intent("Open a new tab.")
    assert i1 is not None and i1.kind == "new_tab" and i1.args["app"] == ""

    i2 = parse_local_intent("Open a new tab in Chrome.")
    assert i2 is not None and i2.kind == "new_tab" and i2.args["app"] == "chrome"

    i3 = parse_local_intent("new tab on edge")
    assert i3 is not None and i3.kind == "new_tab" and i3.args["app"] == "edge"

    assert parse_number_command("Scan this screen and show me numbers.") == "show"
    assert parse_number_command("show me numbers") == "show"
    assert parse_number_command("show numbers") == "show"


def test_resolve_windows_app_never_confuses_desktop_phrase_with_rdp():
    fake_shortcuts = {
        "remote desktop connection": r"C:\Windows\system32\mstsc.exe",
        "google chrome": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    }
    with patch("zero_app.win_platform._start_menu_shortcuts", return_value=fake_shortcuts):
        with patch("zero_app.win_platform._app_paths_exe", return_value=None):
            with patch("shutil.which", return_value=None):
                assert resolve_windows_app("zero from desktop") is None
                assert resolve_windows_app("a new tab in chrome") != r"C:\Windows\system32\mstsc.exe"
                # Exact legitimate match for Remote Desktop Connection still works!
                assert resolve_windows_app("remote desktop connection") == r"C:\Windows\system32\mstsc.exe"


def test_desktop_action_minimizes_and_opens_exact_icon_without_api():
    """Verify ZeroController._execute_desktop_action minimizes all windows and double-clicks the desktop icon."""
    from types import SimpleNamespace

    from zero_app.app import ZeroController

    calls: list[tuple] = []

    fake_self = SimpleNamespace(
        popover=SimpleNamespace(
            isVisible=lambda: True,
            hide=lambda: calls.append(("hide",)),
            set_task_title=lambda t: calls.append(("title", t)),
            add_step=lambda msg, col="": calls.append(("step", msg)),
        ),
        uia=SimpleNamespace(
            scan_desktop_icons=lambda: [
                {"name": "Antigravity", "rect": (0, 233, 75, 318), "cx": 37, "cy": 275},
                {"name": "Zero", "rect": (525, 233, 600, 318), "cx": 562, "cy": 275},
            ]
        ),
        drive=SimpleNamespace(
            click=lambda x, y, button="left", count=1: calls.append(("click", x, y, button, count))
        ),
        overlay=SimpleNamespace(
            handle_overlay_event=lambda evt: calls.append(("overlay", evt)),
            set_state=lambda st, txt, ttl_s=2.0: calls.append(("state", st)),
        ),
        quota=SimpleNamespace(record_request=lambda prov, instant=False: calls.append(("quota", instant))),
        _refresh_quota_ui=lambda: None,
        _active_provider="gemini:gemini-3.5-flash-lite",
        cfg=SimpleNamespace(
            mode="drive",
            frame_max_width=1024,
            jpeg_quality=62,
            blackout_password_managers=True,
            blocked_apps=[],
            speak_replies=False,
            tts_rate=1.0,
        ),
        _last_located=None,
    )

    with (
        patch("zero_app.win_platform.minimize_all_windows", side_effect=lambda **kw: calls.append(("minimize",)) or True),
        patch("zero_app.app.frontmost_window", return_value=SimpleNamespace(hwnd=100, exe="explorer.exe")),
        patch("zero_app.app.append_history", side_effect=lambda row: calls.append(("history", row.get("source")))),
    ):
        ok = ZeroController._execute_desktop_action(fake_self, "zero", "open", "Open zero from desktop.")

    assert ok is True
    # Order MUST be hide -> minimize -> double-click exact icon center (562, 275)
    names = [c[0] for c in calls]
    assert names.index("hide") < names.index("minimize") < names.index("click")
    assert ("click", 562, 275, "left", 2) in calls
    assert ("quota", True) in calls
    assert ("history", "desktop-icon") in calls
    assert fake_self._last_located["name"] == "Zero"


def test_desktop_action_find_highlights_without_clicking():
    from types import SimpleNamespace

    from zero_app.app import ZeroController

    calls: list[tuple] = []

    fake_self = SimpleNamespace(
        popover=SimpleNamespace(
            isVisible=lambda: False,
            hide=lambda: None,
            set_task_title=lambda t: None,
            add_step=lambda msg, col="": calls.append(("step", msg)),
        ),
        uia=SimpleNamespace(
            scan_desktop_icons=lambda: [
                {"name": "Recycle Bin", "rect": (75, 119, 150, 204), "cx": 112, "cy": 161},
            ]
        ),
        drive=SimpleNamespace(click=lambda *a, **k: calls.append(("click",))),
        _draw_point_guide=lambda name, rect, src, col: calls.append(("guide", name, rect, src)),
        quota=SimpleNamespace(record_request=lambda prov, instant=False: calls.append(("quota", instant))),
        _refresh_quota_ui=lambda: None,
        _active_provider="gemini:gemini-3.5-flash-lite",
        cfg=SimpleNamespace(mode="drive", frame_max_width=1024, jpeg_quality=62, blackout_password_managers=True, blocked_apps=[]),
        _last_located=None,
    )

    with (
        patch("zero_app.win_platform.minimize_all_windows", return_value=True),
        patch("zero_app.app.frontmost_window", return_value=SimpleNamespace(hwnd=100, exe="explorer.exe")),
    ):
        ok = ZeroController._execute_desktop_action(fake_self, "recycle bin", "find", "find recycle bin on desktop")

    assert ok is True
    assert ("click",) not in calls
    assert any(c[0] == "guide" and c[1] == "Recycle Bin" for c in calls)
