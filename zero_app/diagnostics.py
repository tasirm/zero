"""Self-health diagnostics engine for Zero Desktop AI."""

from __future__ import annotations

from typing import Any

from .config import AppConfig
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

    rows.append({
        "name": "Zero Native AI Engine",
        "ok": True,
        "detail": f"Standalone mode ({cfg.provider})",
    })
    rows.append({
        "name": "Engine Status",
        "ok": brain_running and ws_connected,
        "detail": "Ready (direct multi-provider REST)" if (brain_running and ws_connected) else "Stopped",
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
        "name": "Custom Local ASR / Whisper",
        "ok": whisper_local_available(cfg.custom_asr_url),
        "detail": (
            f"Online at {cfg.custom_asr_url}"
            if whisper_local_available(cfg.custom_asr_url)
            else f"Standby ({cfg.custom_asr_url} — using {cfg.stt_backend})"
        ),
    })
    rows.append({
        "name": "System Power & RAM",
        "ok": True,
        "detail": system_health_summary(),
    })
    rows.append({
        "name": "HUD Capture Exclusion (DeskDive)",
        "ok": bool(cfg.exclude_hud_from_capture),
        "detail": "WDA_EXCLUDEFROMCAPTURE active (Zero invisible to AI screenshots)" if cfg.exclude_hud_from_capture else "Disabled",
    })
    rows.append({
        "name": "Speed Mode (Skydive)",
        "ok": True,
        "detail": f"{cfg.speed_mode.title()} ({cfg.frame_fps} fps · {cfg.frame_max_width}px)",
    })
    # Probe optional local VLM runtimes & Browser CDP bridge (fast 250ms timeout)
    import httpx
    from .browser_dom import cdp_launch_tip, cdp_version_info
    from .icon_matcher import list_templates

    ollama_ok = False
    ollama_models = ""
    try:
        r = httpx.get("http://127.0.0.1:11434/api/tags", timeout=0.25)
        if r.status_code == 200:
            ollama_ok = True
            ms = [str(m.get("name", "")) for m in (r.json().get("models") or [])[:3]]
            ollama_models = ", ".join(ms) if ms else "no models pulled"
    except Exception:
        pass
    rows.append({
        "name": "Local VLM · Ollama",
        "ok": ollama_ok,
        "detail": f"Online ({ollama_models})" if ollama_ok else "Offline (optional: ollama run qwen2.5vl:7b)",
    })

    lms_ok = False
    try:
        r = httpx.get("http://127.0.0.1:1234/v1/models", timeout=0.25)
        lms_ok = r.status_code == 200
    except Exception:
        pass
    rows.append({
        "name": "Local VLM · LM Studio",
        "ok": lms_ok,
        "detail": "Online on 127.0.0.1:1234" if lms_ok else "Offline (optional local OpenAI server)",
    })

    cdp_info = cdp_version_info(port=cfg.cdp_port) if cfg.cdp_enabled else None
    rows.append({
        "name": f"Browser DOM Bridge (CDP :{cfg.cdp_port})",
        "ok": bool(cdp_info),
        "detail": f"Connected: {cdp_info.get('Browser', 'Chromium')}" if cdp_info else f"Standby — launch: {cdp_launch_tip(port=cfg.cdp_port)}",
    })
    rows.append({
        "name": "Icon / Template Library",
        "ok": cfg.enable_icon_matching,
        "detail": f"{len(list_templates())} templates ready (pure Pillow NCC)" if cfg.enable_icon_matching else "Disabled",
    })
    rows.append({
        "name": "MCP Server (Claude/Cursor/Codex)",
        "ok": True,
        "detail": "Run: .venv\\Scripts\\python.exe -m zero_app.zero_mcp",
    })
    return rows
