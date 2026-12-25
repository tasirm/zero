"""Unit tests for Sprint C hardening, MCP v1.1 tools, safety gating, and History UI."""

from __future__ import annotations

import os
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def test_should_retry_as_double_safety_gate():
    from zero_app.engine import should_retry_as_double

    assert should_retry_as_double("click", "explorer.exe", "listitem") is True
    assert should_retry_as_double("click", "explorer.exe", "treeitem") is True
    assert should_retry_as_double("click", "explorer.exe", "desktop_icon") is True
    assert should_retry_as_double("click", "explorer.exe", "") is True
    assert should_retry_as_double("click", "explorer.exe", "button") is False
    assert should_retry_as_double("click", "chrome.exe", "button") is False
    assert should_retry_as_double("click", "msedge.exe", "hyperlink") is False
    assert should_retry_as_double("double", "explorer.exe", "listitem") is False


def test_providers_module_exports():
    from zero_app import providers

    assert callable(providers.call_vision_provider)


def test_zero_mcp_lists_new_tools_and_legacy_alias_routes():
    from zero_app import igris_mcp, zero_mcp

    resp = zero_mcp.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = {t["name"] for t in resp["result"]["tools"]}
    assert "zero_screen_map" in names
    assert "zero_ocr_offline" in names
    assert "zero_locate_element" in names

    # Legacy alias shim points to zero_mcp and accepts igris_system_health
    assert igris_mcp.handle_rpc is zero_mcp.handle_rpc
    with patch("zero_app.zero_mcp.system_health_summary", return_value="Battery 90%"):
        r2 = zero_mcp.handle_rpc(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "igris_system_health", "arguments": {}}}
        )
    assert r2["result"]["content"][0]["text"] == "Battery 90%"


def test_safety_hook_accepts_map_hotkey():
    from zero_app.win_platform import SafetyHookThread, find_active_popup_hwnd

    cb_called = []
    hk = SafetyHookThread(
        on_escape_twice=lambda: None,
        on_takeover=lambda: None,
        on_toggle_map=lambda: cb_called.append(True),
    )
    assert hk.map_hotkey == "Ctrl+Shift+M"
    assert callable(find_active_popup_hwnd)


def test_window_roi_capture_crops_to_active_window():
    from zero_app import capture
    from zero_app.win_platform import WindowInfo

    class _FakeGrab:
        def __init__(self, w, h):
            self.size = (w, h)
            self.bgra = bytes([40, 0, 0, 255]) * (w * h)

    class _FakeMSS:
        def __init__(self):
            self.last_mon = None

        def grab(self, mon):
            self.last_mon = mon
            return _FakeGrab(mon["width"], mon["height"])

    fake_sct = _FakeMSS()
    cap = capture.ScreenCapturer()
    cap._get_sct = lambda: fake_sct  # type: ignore[method-assign]
    fg = WindowInfo(hwnd=123, pid=999, exe="notepad.exe", title="Untitled", rect=(100, 80, 700, 520))

    with (
        patch.object(capture, "primary_screen_rect", return_value=(0, 0, 1366, 768)),
        patch.object(capture, "list_visible_windows", return_value=[]),
        patch.object(capture, "frontmost_window", return_value=fg),
    ):
        frame = cap.grab(capture_scope="window_roi", max_width=1280, force_send=True)

    assert frame is not None
    assert (frame.origin_x, frame.origin_y, frame.phys_width, frame.phys_height) == (100, 80, 600, 440)
    assert fake_sct.last_mon == {"left": 100, "top": 80, "width": 600, "height": 440}


def test_screen_map_overlay_uses_virtual_screen_rect():
    import inspect
    from zero_app import screen_map_overlay

    src = inspect.getsource(screen_map_overlay.ScreenMapOverlay)
    assert "virtual_screen_rect" in src


def test_settings_history_tab_has_8_columns_and_tooltip():
    from PySide6.QtWidgets import QApplication, QTableWidget

    from zero_app.config import AppConfig
    from zero_app.quota import QuotaGuard
    from zero_app.settings_dialog import SettingsDialog

    app = QApplication.instance() or QApplication([])
    sample_hist = [{
        "ts": 1700000000,
        "mode": "drive",
        "line": "click 420 310",
        "text": "open folder",
        "sx": 420,
        "sy": 310,
        "source": "UIA #4",
        "verified": True,
        "latency_ms": 212.5,
        "timings": {"capture_ms": 22.0, "uia_ms": 38.0, "ocr_ms": 0.0, "llm_ms": 140.0, "exec_ms": 12.5},
        "status": "ok",
    }]
    with patch("zero_app.settings_dialog.load_history", return_value=sample_hist):
        dlg = SettingsDialog(AppConfig(), QuotaGuard(), lambda *_: None, initial_tab=5)
        tables = dlg.findChildren(QTableWidget)
        tbl = next((t for t in tables if t.columnCount() == 8), None)
        assert tbl is not None, f"Found tables with cols: {[t.columnCount() for t in tables]}"
        headers = [tbl.horizontalHeaderItem(i).text() for i in range(8)]
        assert headers == ["Time", "Mode", "Action / Task", "Coords", "Source", "Verified", "Latency", "Status"]
        assert tbl.item(0, 3).text() == "(420, 310)"
        assert tbl.item(0, 4).text() == "UIA #4"
        assert "capture_ms" in tbl.item(0, 6).toolTip() or "capture" in tbl.item(0, 6).toolTip().lower()
        dlg.close()
    assert app is not None
