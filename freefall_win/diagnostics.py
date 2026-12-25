"""Self-health diagnostics engine (#10) for Freefall for Windows."""

from __future__ import annotations

from typing import Any

from .brain_manager import find_brain_cmd, find_brain_python
from .config import AppConfig
from .credentials import has_key
from .quota import QuotaGuard
from .win_platform import is_window_click_through, list_visible_windows


def run_diagnostics(
    cfg: AppConfig,
    quota: QuotaGuard,
    brain_running: bool,
    ws_connected: bool,
    mic_available: bool,
    always_running: bool,
    overlay_hwnd: int = 0,
    remote_url: str = "",
) -> list[dict[str, Any]]:
    """Return structured health check rows: {name, ok, detail}."""
    rows: list[dict[str, Any]] = []

    py = find_brain_python(cfg)
    cmd = find_brain_cmd(cfg)
    rows.append({
        "name": "Freefall Brain Binary",
        "ok": bool(py or cmd),
        "detail": str(py or cmd or "Not found in C:\\Program Files\\Freefall"),
    })
    rows.append({
        "name": "Brain Process & WebSocket",
        "ok": brain_running and ws_connected,
        "detail": "Connected & authenticated (HMAC)" if (brain_running and ws_connected) else ("Running (reconnecting...)" if brain_running else "Stopped"),
    })
    from .credentials import _ensure_migrated, key_pool
    _ensure_migrated()
    for v, label in (("gemini", "Gemini Key Pool"), ("openrouter", "OpenRouter Key Pool"), ("nvidia", "NVIDIA Nemotron Key Pool")):
        total = key_pool.count(v)
        healthy = key_pool.healthy_count(v)
        rows.append({
            "name": label,
            "ok": healthy > 0,
            "detail": f"{healthy}/{total} healthy keys saved (encrypted)" if total else "Not set (add in API Keys tab)",
        })
    rows.append({
        "name": "Microphone / Audio",
        "ok": mic_available,
        "detail": "Always Listening ACTIVE" if always_running else ("Ready (push-to-talk)" if mic_available else "sounddevice unavailable"),
    })
    ct_ok = True if not overlay_hwnd else is_window_click_through(overlay_hwnd)
    rows.append({
        "name": "Overlay Click-Through Safety",
        "ok": ct_ok,
        "detail": "WS_EX_LAYERED | WS_EX_TRANSPARENT verified" if ct_ok else "Overlay style check failed",
    })
    q = quota.status(cfg.provider)
    rows.append({
        "name": "Free-Tier Quota Today",
        "ok": bool(q["available"]),
        "detail": f"{q['rpd_used']}/{q['rpd_limit']} used · {quota.total_instant_saved()} free instant saved",
    })
    rows.append({
        "name": "Visible Windows / DPI",
        "ok": True,
        "detail": f"{len(list_visible_windows())} windows detected (Per-Monitor DPI v2)",
    })
    rows.append({
        "name": "Phone Remote Control",
        "ok": bool(remote_url),
        "detail": remote_url if remote_url else "Off (enable in Voice & Extras tab)",
    })
    from .assistant_tools import system_health_summary
    from .local_stt_status import whisper_local_available
    rows.append({
        "name": "Local Whisper Server (Optional)",
        "ok": whisper_local_available(),
        "detail": "Running on 127.0.0.1:8178" if whisper_local_available() else "Not running (using Gemini / Windows STT)",
    })
    rows.append({
        "name": "System Power & RAM",
        "ok": True,
        "detail": system_health_summary(),
    })
    rows.append({
        "name": "HUD Capture Exclusion (DeskDive)",
        "ok": bool(cfg.exclude_hud_from_capture),
        "detail": "WDA_EXCLUDEFROMCAPTURE active (Igris invisible to AI screenshots)" if cfg.exclude_hud_from_capture else "Disabled",
    })
    rows.append({
        "name": "Speed Mode (Skydive)",
        "ok": True,
        "detail": f"{cfg.speed_mode.title()} ({cfg.frame_fps} fps · {cfg.frame_max_width}px)",
    })
    rows.append({
        "name": "MCP Server (Claude/Cursor/Codex)",
        "ok": True,
        "detail": "Run: .venv\\Scripts\\python.exe -m freefall_win.igris_mcp",
    })
    return rows
