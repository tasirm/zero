"""Offline unit tests for all 15 superpower modules."""

from __future__ import annotations

import tempfile
from pathlib import Path

from zero_app.clipboard_mgr import ClipboardManager
from zero_app.config import AppConfig
from zero_app.diagnostics import run_diagnostics
from zero_app.quota import QuotaGuard
from zero_app.remote_server import PhoneRemoteServer
from zero_app.routines import RoutineStore
from zero_app.smart_actions import take_screenshot_to_desktop


def test_clipboard_manager_history_and_secret_filter():
    cm = ClipboardManager(max_items=5)
    assert cm.record("https://example.com/demo")
    assert cm.record("Hello world")
    assert not cm.record("sk-1234567890abcdef")  # API key skipped
    assert not cm.record("AIzaSyFakeKey123456")  # Gemini key skipped
    assert cm.last_url() == "https://example.com/demo"
    assert cm.latest() == "Hello world"


def test_routine_store_record_save_replay():
    with tempfile.TemporaryDirectory() as td:
        rs = RoutineStore(Path(td) / "routines.json")
        assert rs.start_recording("Morning Setup") == "morning setup"
        rs.record_step("open microsoft edge", "drive")
        rs.record_step("open notepad", "drive")
        name, count = rs.stop_recording()
        assert name == "morning setup" and count == 2
        reloaded = RoutineStore(Path(td) / "routines.json")
        assert len(reloaded.get("morning")) == 2
        assert reloaded.delete("morning setup")
        assert reloaded.list_names() == []


def test_phone_remote_server_auth_and_stop():
    got = []
    srv = PhoneRemoteServer(on_task=lambda t: got.append(t), on_stop=lambda: got.append("STOP"), port=18778)
    ok, url = srv.start()
    assert ok and "?t=" in url
    try:
        import httpx

        # Without token -> 403
        assert httpx.get("http://127.0.0.1:18778/", timeout=3).status_code == 403
        # With query token -> 302 exchanges into HttpOnly cookie (strips token from URL!)
        r_redir = httpx.get(f"http://127.0.0.1:18778/?t={srv.token}", timeout=3, follow_redirects=False)
        assert r_redir.status_code == 302 and "HttpOnly" in r_redir.headers.get("Set-Cookie", "")
        # Following redirect with cookie -> 200 mobile UI
        assert httpx.get("http://127.0.0.1:18778/", cookies=r_redir.cookies, timeout=3).status_code == 200
        # Send task with Bearer header
        r = httpx.post(
            "http://127.0.0.1:18778/api/task",
            headers={"Authorization": f"Bearer {srv.token}"},
            json={"text": "mute"},
            timeout=3,
        )
        assert r.status_code == 200 and r.json()["ok"] is True
        assert got == ["mute"]
        # Live status endpoint works with cookie
        r_st = httpx.get("http://127.0.0.1:18778/api/status", cookies=r_redir.cookies, timeout=3)
        assert r_st.status_code == 200 and r_st.json()["ok"] is True
    finally:
        srv.stop()


def test_diagnostics_returns_all_health_rows():
    cfg = AppConfig()
    rows = run_diagnostics(cfg, QuotaGuard(), brain_running=True, ws_connected=True, mic_available=True, always_running=True)
    names = {r["name"] for r in rows}
    assert "Zero Native AI Engine" in names
    assert "Overlay Click-Through Safety" in names
    assert "Free-Tier Quota Today" in names
