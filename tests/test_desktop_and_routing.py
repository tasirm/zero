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
        patch("zero_app.uia_fast.scan_desktop_icons_fast", return_value=None),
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
        patch("zero_app.uia_fast.scan_desktop_icons_fast", return_value=None),
        patch("zero_app.app.frontmost_window", return_value=SimpleNamespace(hwnd=100, exe="explorer.exe")),
    ):
        ok = ZeroController._execute_desktop_action(fake_self, "recycle bin", "find", "find recycle bin on desktop")

    assert ok is True
    assert ("click",) not in calls
    assert any(c[0] == "guide" and c[1] == "Recycle Bin" for c in calls)


def test_search_domain_close_window_and_dialog_intents():
    s1 = parse_local_intent("Search facebook.com")
    assert s1 is not None and s1.kind == "search_domain" and s1.args["domain"] == "facebook.com" and s1.args["query"] == ""

    s2 = parse_local_intent("search github.com for fastapi")
    assert s2 is not None and s2.kind == "search_domain" and s2.args["domain"] == "github.com" and s2.args["query"] == "fastapi"

    # RAG & web search should NOT be hijacked by search_domain
    assert parse_local_intent("search my notes for docker").kind == "rag_search"
    assert parse_local_intent("search google for python") is None

    c1 = parse_local_intent("Close recycle bin.")
    assert c1 is not None and c1.kind == "close_window" and c1.args["target"] == "recycle bin"
    assert parse_local_intent("close window").kind == "close_window"
    # Tab commands must skip close_window
    assert parse_local_intent("close youtube tab") is None

    d1 = parse_local_intent("Yes.")
    assert d1 is not None and d1.kind == "dialog_button" and d1.args["button"] == "Yes"
    d2 = parse_local_intent("don't save")
    assert d2 is not None and d2.kind == "dialog_button" and d2.args["button"] == "Don't Save"


def test_gemini_thinking_config_and_400_fallback():
    from unittest.mock import MagicMock

    import httpx

    from zero_app.config import AppConfig
    from zero_app.providers import _NO_THINKING_MODELS, _gemini_thinking_config, call_vision_provider

    _NO_THINKING_MODELS.clear()
    assert _gemini_thinking_config("gemini-3.5-flash-lite") == {"thinkingLevel": "MINIMAL"}
    assert _gemini_thinking_config("gemini-2.5-flash") == {"thinkingBudget": 0}
    assert _gemini_thinking_config("gemini-1.5-flash") is None

    # Simulate HTTP 400 complaining about thinkingConfig -> caches model & retries cleanly without it
    bad = MagicMock(status_code=400, text="Unknown field thinkingConfig")
    ok = MagicMock(status_code=200)
    ok.json.return_value = {"candidates": [{"content": {"parts": [{"text": '{"commands":["done"]}'}]}}]}
    client = MagicMock(spec=httpx.Client)
    client.post.side_effect = [bad, ok]

    cfg = AppConfig()
    with patch("zero_app.providers.get_keys", return_value=[("env", "env", "fake-key")]):
        raw, err, status = call_vision_provider(
            client, "gemini:gemini-3.5-flash-lite", "SYS", "USER", b"", cfg, lambda: False, max_tokens=256, use_tools=False
        )
    assert err == "" and status == 200 and "done" in raw
    assert client.post.call_count == 2
    first_body = client.post.call_args_list[0].kwargs["json"]
    second_body = client.post.call_args_list[1].kwargs["json"]
    assert "systemInstruction" in first_body
    assert "thinkingConfig" in first_body["generationConfig"]
    assert "thinkingConfig" not in second_body["generationConfig"]
    assert "gemini-3.5-flash-lite" in _NO_THINKING_MODELS
    _NO_THINKING_MODELS.clear()


def test_aim_precomputed_norm_and_early_exit():
    from zero_app.aim import aim_click, build_aim_controls

    raw = [
        {"role": "button", "name": "Search", "rect": [500, 200, 600, 240]},
        {"role": "button", "name": "Close (Ctrl+W)", "rect": [900, 10, 940, 40]},
    ]
    ctrls = build_aim_controls(raw, 0, 0, 1366, 768)
    assert ctrls[0].norm_words == "search"
    # Early-exit exact match under cursor
    res = aim_click(ctrls, ctrls[0].cx_norm, ctrls[0].cy_norm, target="Search", phys_w=1366, phys_h=768)
    assert res is not None and res["named"] is True and res["control"].name == "Search"


def test_bare_url_window_state_and_gemini_live_native_audio():
    from zero_app.capture import ScreenCapturer
    from zero_app.gemini_live import GeminiLiveSession
    from zero_app.win_platform import WindowInfo, find_target_windows

    u1 = parse_local_intent("facebook.com")
    assert u1 is not None and u1.kind == "open_url" and u1.args["url"] == "https://facebook.com"
    u2 = parse_local_intent("github.com/tasirm/zero")
    assert u2 is not None and u2.kind == "open_url" and u2.args["url"] == "https://github.com/tasirm/zero"
    # Local filenames must NOT trigger open_url
    assert parse_local_intent("notes.md") is None
    assert parse_local_intent("report.pdf") is None

    w1 = parse_local_intent("Can you minimize anti-gravity?")
    assert w1 is not None and w1.kind == "window_state" and w1.args == {"state": "minimize", "target": "anti-gravity"}
    w2 = parse_local_intent("maximize anti gravity")
    assert w2 is not None and w2.kind == "window_state" and w2.args == {"state": "maximize", "target": "anti gravity"}
    w3 = parse_local_intent("restore chrome")
    assert w3 is not None and w3.kind == "window_state" and w3.args == {"state": "restore", "target": "chrome"}
    assert parse_local_intent("minimize all") is None

    fake_wins = [WindowInfo(hwnd=42, pid=99, exe="Antigravity.exe", title="Workspace", rect=(0, 0, 800, 600))]
    with patch("zero_app.win_platform.list_visible_windows", return_value=fake_wins):
        assert find_target_windows("anti-gravity")[0].hwnd == 42
        assert find_target_windows("anti gravity")[0].hwnd == 42

    sess = GeminiLiveSession(ScreenCapturer(), on_text=lambda t: None, on_state=lambda o, m: None)
    payload = sess.build_setup_payload()
    assert payload["setup"]["generationConfig"]["responseModalities"] == ["AUDIO"]
    assert "outputAudioTranscription" in payload["setup"]


def test_browser_targeted_urls_compound_tab_url_and_no_nodejs_cmd_false_match():
    from zero_app.win_platform import open_url_in_browser, resolve_windows_app

    for phrase, exp_url, exp_browser in [
        ("facebook.com", "https://facebook.com", ""),
        ("facebook.com in chrome", "https://facebook.com", "chrome"),
        ("open facebook.com in chrome", "https://facebook.com", "chrome"),
        ("Open a new tab and open facebook.com", "https://facebook.com", ""),
        ("Open a new tab in Chrome and open facebook.com", "https://facebook.com", "chrome"),
        ("open chrome and go to github.com", "https://github.com", "chrome"),
    ]:
        it = parse_local_intent(phrase)
        assert it is not None and it.kind == "open_url", f"{phrase!r} -> {it}"
        assert it.args["url"] == exp_url, f"{phrase!r}: {it.args}"
        assert it.args["browser"] == exp_browser, f"{phrase!r}: {it.args}"

    # "Open a new tab in Chrome" still stays new_tab
    it_t = parse_local_intent("Open a new tab in Chrome.")
    assert it_t is not None and it_t.kind == "new_tab" and it_t.args["app"] == "chrome"

    # Never falsely match "Node.js command prompt" via "and" or "com" substrings!
    fake_shortcuts = {
        "node.js command prompt": r"C:\Windows\system32\cmd.exe",
        "google chrome": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    }
    with patch("zero_app.win_platform._start_menu_shortcuts", return_value=fake_shortcuts):
        with patch("zero_app.win_platform._app_paths_exe", return_value=None):
            with patch("shutil.which", return_value=None):
                assert resolve_windows_app("a new tab and open facebook.com") is None
                assert resolve_windows_app("facebook.com in chrome") is None
                assert resolve_windows_app("open facebook.com in chrome") is None
                assert resolve_windows_app("google chrome") == r"C:\Program Files\Google\Chrome\Application\chrome.exe"

    # open_url_in_browser launches explicit browser executable directly with URL
    with patch("zero_app.win_platform._app_paths_exe", return_value=r"C:\Program Files\Google\Chrome\Application\chrome.exe"):
        with patch("subprocess.Popen") as mock_popen:
            ok, used = open_url_in_browser("facebook.com", "chrome")
            assert ok is True and used == "chrome"
            mock_popen.assert_called_once()
            args_c, kwargs_c = mock_popen.call_args
            assert args_c[0] == [r"C:\Program Files\Google\Chrome\Application\chrome.exe", "https://facebook.com"]
            assert kwargs_c.get("shell") is False
