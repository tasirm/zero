"""Tests for v1.2 Stronger Visual Intelligence, Browser CDP, Icon Matching, Privacy & Multi-Monitor."""

from __future__ import annotations

import os
import time
from io import BytesIO
from unittest.mock import MagicMock, patch

from PIL import Image, ImageOps

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _jpeg_frame(img: Image.Image, origin_x: int = 0, origin_y: int = 0) -> object:
    from zero_app.capture import CapturedFrame

    buf = BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=92)
    return CapturedFrame(
        jpeg=buf.getvalue(),
        width=img.width,
        height=img.height,
        origin_x=origin_x,
        origin_y=origin_y,
        phys_width=img.width,
        phys_height=img.height,
        captured_ts=0.0,
        changed=True,
    )


def test_browser_dom_rect_mapping_and_loopback_security():
    from zero_app.browser_dom import _is_loopback_ws, cdp_launch_tip, discover_cdp_tabs, dom_rect_to_screen

    # Negative-offset Monitor 2 with 1.25 DPR
    rect = dom_rect_to_screen(
        (100, 40, 220, 80),
        win_rect=(-1920, 0, -640, 800),
        metrics={"dpr": 1.25, "innerW": 1000, "innerH": 560},
    )
    assert rect[0] < 0 and rect[2] - rect[0] == 150 and rect[3] - rect[1] == 50

    # Fallback without win_rect
    fb = dom_rect_to_screen(
        (10, 20, 110, 60),
        win_rect=None,
        metrics={"dpr": 1.0, "screenX": 100, "screenY": 50, "chromeLeft": 8, "chromeTop": 80, "innerW": 800, "innerH": 600},
    )
    assert fb == (118, 150, 218, 190)

    assert _is_loopback_ws("ws://127.0.0.1:9222/devtools/page/ABC") is True
    assert _is_loopback_ws("ws://localhost:9222/devtools/page/ABC") is True
    assert _is_loopback_ws("ws://evil.example.com:9222/devtools/page/ABC") is False
    assert "--remote-debugging-port=9333" in cdp_launch_tip("chrome.exe", 9333)

    fake_resp = MagicMock(status_code=200)
    fake_resp.json.return_value = [
        {"type": "page", "url": "https://example.com", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/1"},
        {"type": "page", "url": "https://evil.com", "webSocketDebuggerUrl": "ws://evil.com:9222/devtools/page/2"},
        {"type": "worker", "url": "blob:x", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/worker/3"},
    ]
    with patch("zero_app.browser_dom.httpx.get", return_value=fake_resp):
        tabs = discover_cdp_tabs(9222)
    assert len(tabs) == 1 and tabs[0]["url"] == "https://example.com"


def test_icon_matcher_builtin_light_dark_and_custom_template(tmp_path):
    from zero_app import icon_matcher

    canvas = Image.new("RGB", (320, 80), (20, 24, 28))
    tpl = icon_matcher._BUILTIN_GLYPHS["search"]
    patch_img = Image.merge("RGB", (tpl, tpl, tpl))
    canvas.paste(patch_img, (180, 26))

    found = icon_matcher.match_icon_template(canvas, tpl, threshold=0.65)
    assert found is not None and abs(found[0][0] - 180) <= 8

    # Both light-on-dark and dark-on-light classify cleanly
    n1, _ = icon_matcher.classify_icon_crop(patch_img)
    n2, _ = icon_matcher.classify_icon_crop(ImageOps.invert(patch_img))
    assert n1 == "search" and n2 == "search"

    # Unlabeled toolbar candidate skips overlapping UIA box
    frame = _jpeg_frame(canvas)
    unlabeled = icon_matcher.detect_unlabeled_icon_candidates(frame, existing_rects=[], max_items=10, min_glyph_score=0.45)  # type: ignore[arg-type]
    assert isinstance(unlabeled, list)

    # Custom template round-trip
    with patch.object(icon_matcher, "TEMPLATES_DIR", tmp_path):
        saved = icon_matcher.save_template("my_btn", patch_img)
        assert saved.exists()
        custom_hit = icon_matcher.match_named_template(frame, "my_btn", threshold=0.70)  # type: ignore[arg-type]
        assert custom_hit is not None and abs(custom_hit[0][0] - 180) <= 10


def test_fuzzy_matching_cross_layer_boost_and_spatial_queries():
    from zero_app.screen_map import (
        SceneElement,
        dedupe_elements,
        format_scene_summary,
        match_elements,
        resolve_spatial_query,
    )

    els = [
        SceneElement(1, "dom", "input", "Email", (400, 200, 650, 236), confidence=0.99, selector="#email"),
        SceneElement(2, "uia", "button", "Submit", (668, 200, 760, 236), confidence=0.95),
        SceneElement(3, "ocr", "text", "Submit", (668, 200, 760, 236), confidence=0.80),
        SceneElement(4, "uia", "listitem", "Downloads", (100, 140, 260, 170), confidence=0.95),
        SceneElement(5, "uia", "listitem", "Projects", (100, 184, 260, 214), confidence=0.95),
        SceneElement(6, "icon", "icon_button", "icon:close", (1200, 20, 1226, 46), confidence=0.84),
        SceneElement(7, "uia", "checkbox", "Remember me", (360, 250, 384, 272), confidence=0.95),
    ]
    deduped = dedupe_elements(els)
    assert len(deduped) == 6  # OCR Submit merged into UIA Submit
    submit = match_elements(deduped, "Submit")[0][1]
    assert submit.source == "uia" and submit.confidence >= 0.99  # boosted by OCR corroboration

    # Fuzzy typo match
    assert match_elements(deduped, "Downlaods")[0][1].text == "Downloads"
    assert match_elements(deduped, "Setings", min_score=40) == []

    # Spatial queries
    assert resolve_spatial_query(deduped, "button next to Email")[1].text == "Submit"  # type: ignore[index]
    assert resolve_spatial_query(deduped, "item below Downloads")[1].text == "Projects"  # type: ignore[index]
    assert resolve_spatial_query(deduped, "checkbox below Email")[1].text == "Remember me"  # type: ignore[index]

    summary = format_scene_summary(deduped)
    assert "Browser DOM controls: Email" in summary
    assert "Unlabeled icons: icon:close" in summary


def test_expanded_secret_jwt_luhn_and_optional_pii_redaction():
    from zero_app.screen_map import find_secret_rects_in_ocr_lines, is_luhn_valid

    assert is_luhn_valid("4532 0151 1283 0366") is True
    assert is_luhn_valid("4532 0151 1283 0367") is False
    assert is_luhn_valid("0000 0000 0000 0000") is False

    lines = [
        {"text": "Authorization: Bearer my_super_secret_bearer_token", "words": [
            {"t": "Authorization:", "x1": 0, "y1": 0, "x2": 90, "y2": 16},
            {"t": "Bearer", "x1": 95, "y1": 0, "x2": 140, "y2": 16},
            {"t": "my_super_secret_bearer_token", "x1": 145, "y1": 0, "x2": 320, "y2": 16},
        ]},
        {"text": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc123def", "words": [
            {"t": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc123def", "x1": 0, "y1": 22, "x2": 360, "y2": 38},
        ]},
        {"text": "4532 0151 1283 0366", "words": [
            {"t": "4532", "x1": 0, "y1": 44, "x2": 40, "y2": 60},
            {"t": "0151", "x1": 45, "y1": 44, "x2": 85, "y2": 60},
            {"t": "1283", "x1": 90, "y1": 44, "x2": 130, "y2": 60},
            {"t": "0366", "x1": 135, "y1": 44, "x2": 175, "y2": 60},
        ]},
        {"text": "alice@company.com", "words": [{"t": "alice@company.com", "x1": 0, "y1": 66, "x2": 150, "y2": 82}]},
    ]
    strict = find_secret_rects_in_ocr_lines(lines, redact_pii=False)
    with_pii = find_secret_rects_in_ocr_lines(lines, redact_pii=True)
    assert len(strict) == 6  # bearer token + JWT + 4 card groups
    assert len(with_pii) == 7  # + email


def test_blocklist_and_multimonitor_window_roi_capture():
    from zero_app import capture
    from zero_app.config import is_window_blocked
    from zero_app.win_platform import WindowInfo

    assert is_window_blocked("chrome.exe", "Chase Online Banking - Account", ["chase", "payroll"]) is True
    assert is_window_blocked("notepad.exe", "notes.txt", ["chase", "payroll"]) is False

    class _FakeGrab:
        def __init__(self, w, h):
            self.size = (w, h)
            self.bgra = bytes([180, 120, 60, 255]) * (w * h)

    class _FakeMSS:
        def grab(self, mon):
            return _FakeGrab(mon["width"], mon["height"])

    cap = capture.ScreenCapturer()
    cap._get_sct = lambda: _FakeMSS()  # type: ignore[method-assign]
    fg_mon2 = WindowInfo(hwnd=77, pid=444, exe="secretbank.exe", title="Vault", rect=(-1600, 100, -1000, 600))

    with (
        patch.object(capture, "virtual_screen_rect", return_value=(-1920, 0, 3286, 1080)),
        patch.object(capture, "monitor_rect_for_window", return_value=(-1920, 0, 1920, 1080)),
        patch.object(capture, "list_visible_windows", return_value=[fg_mon2]),
        patch.object(capture, "frontmost_window", return_value=fg_mon2),
    ):
        frame = cap.grab(
            capture_scope="screen",
            auto_window_roi=True,
            blocked_apps=["secretbank"],
            force_send=True,
        )

    assert frame is not None
    assert (frame.origin_x, frame.origin_y, frame.phys_width, frame.phys_height) == (-1600, 100, 600, 500)
    assert frame.blacked_out_count == 1


def test_screen_map_overlay_filter_layers_and_local_router():
    from PySide6.QtWidgets import QApplication

    from zero_app.local_router import is_followup_fresh, parse_local_intent
    from zero_app.screen_map import SceneElement
    from zero_app.screen_map_overlay import ScreenMapOverlay

    _app = QApplication.instance() or QApplication([])
    ov = ScreenMapOverlay()
    els = [
        SceneElement(1, "dom", "button", "Login", (100, 100, 200, 140), selector="#login-btn"),
        SceneElement(2, "ocr", "text", "Welcome", (100, 200, 220, 230)),
        SceneElement(3, "icon", "icon_button", "icon:settings", (300, 60, 328, 88)),
    ]
    ov._elements = els
    ov.layer_checks["ocr"].setChecked(False)
    assert [e.id for e in ov.visible_elements()] == [1, 3]
    ov.search_edit.setText("login-btn")
    assert [e.id for e in ov.visible_elements()] == [1]
    ov.close()

    # Local router checks
    assert parse_local_intent("click the gear icon").args == {"name": "settings", "click": True}  # type: ignore[union-attr]
    assert parse_local_intent("where is the hamburger button").args == {"name": "menu", "click": False}  # type: ignore[union-attr]
    assert parse_local_intent("open terminal here").kind == "explorer_shortcut"  # type: ignore[union-attr]
    assert parse_local_intent("set timer for 5 min tea").args["seconds"] == 300.0  # type: ignore[union-attr]

    now = time.monotonic()
    assert is_followup_fresh({"ts": now - 10, "hwnd": 100}, 100, now=now) == (True, "ok")
    assert is_followup_fresh({"ts": now - 65, "hwnd": 100}, 100, now=now) == (False, "expired_age")
    assert is_followup_fresh({"ts": now - 5, "hwnd": 100}, 200, now=now) == (False, "window_changed")


def test_mcp_diagnostics_and_settings_v12():
    from PySide6.QtWidgets import QApplication

    from zero_app import zero_mcp
    from zero_app.config import AppConfig
    from zero_app.diagnostics import run_diagnostics
    from zero_app.quota import QuotaGuard
    from zero_app.settings_dialog import SettingsDialog

    tl = zero_mcp.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = {t["name"] for t in tl["result"]["tools"]}
    assert {"zero_browser_dom", "zero_icon_match"}.issubset(names)

    cfg = AppConfig(cdp_enabled=False)
    with patch("httpx.get", side_effect=OSError("offline")):
        rows = run_diagnostics(cfg, QuotaGuard(), True, True, True, False)
    row_names = {r["name"] for r in rows}
    assert "Local VLM · Ollama" in row_names
    assert "Local VLM · LM Studio" in row_names
    assert "Icon / Template Library" in row_names

    _app = QApplication.instance() or QApplication([])
    dlg = SettingsDialog(cfg, QuotaGuard(), lambda *_: None, on_rerun_task=lambda _: None)
    assert dlg.scope_combo.count() == 4
    assert dlg.blocked_apps_edit is not None
    dlg.close()
