"""Igris built-in MCP Server (DeskDive feature #2): stdio JSON-RPC 2.0 server letting
Claude Code, Cursor, Codex, or Antigravity inspect your screen and control Igris safely.

Run with:  python -m freefall_win.igris_mcp
"""

from __future__ import annotations

import base64
import json
import sys
from io import BytesIO
from typing import Any

from .assistant_tools import snap_window, system_health_summary
from .capture import ScreenCapturer
from .smart_actions import ai_vision_with_fallback, take_screenshot_to_desktop, universal_uia_click
from .uia_backend import UIABackend
from .win_platform import DriveInput, find_target_windows, focus_window, launch_windows_app, list_visible_windows

PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "igris_observe",
        "description": "Capture the current Windows desktop (password managers blacked out) and list visible windows.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "igris_open_app",
        "description": "Open any installed Windows application by friendly name (e.g. 'microsoft edge', 'notepad').",
        "inputSchema": {
            "type": "object",
            "properties": {"app": {"type": "string"}},
            "required": ["app"],
        },
    },
    {
        "name": "igris_click_ui",
        "description": "Find and click a visible button/tab/link by label via Windows UI Automation.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    },
    {
        "name": "igris_type_text",
        "description": "Type text into the currently focused window (or target app if provided).",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}, "app": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "igris_ocr_screen",
        "description": "Read visible text on screen using Igris's free multi-key vision pool.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "igris_snap_window",
        "description": "Snap a window to left, right, top, bottom, center, or maximize.",
        "inputSchema": {
            "type": "object",
            "properties": {"app": {"type": "string"}, "position": {"type": "string"}},
            "required": ["position"],
        },
    },
    {
        "name": "igris_system_health",
        "description": "Return battery status, RAM usage, and visible window count.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "igris_screenshot",
        "description": "Save a PNG screenshot of the primary screen to the user's Desktop.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _handle_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    uia = UIABackend()
    drive = DriveInput()

    if name == "igris_observe":
        cap = ScreenCapturer()
        frame = cap.grab(max_width=1024, jpeg_quality=68, blackout_pw_mgrs=True, force_send=True)
        wins = [{"exe": w.exe, "title": w.title[:60]} for w in list_visible_windows()[:12]]
        content: list[dict[str, Any]] = [{"type": "text", "text": json.dumps({"windows": wins})}]
        if frame is not None:
            content.append({
                "type": "image",
                "data": base64.b64encode(frame.jpeg).decode("ascii"),
                "mimeType": "image/jpeg",
            })
        return {"content": content}

    if name == "igris_open_app":
        ok, info = launch_windows_app(str(args.get("app", "")))
        return {"content": [{"type": "text", "text": f"Opened: {info}" if ok else f"Failed: {info}"}], "isError": not ok}

    if name == "igris_click_ui":
        ok, label, rect = universal_uia_click(uia, str(args.get("name", "")), retries=2)
        if ok and rect and (label.startswith("coord:") or label.startswith("taskbar:")):
            drive.click((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2)
        return {"content": [{"type": "text", "text": f"Clicked {label}" if ok else f"Not found: {label}"}], "isError": not ok}

    if name == "igris_type_text":
        app_q = str(args.get("app", "")).strip()
        if app_q:
            wins = find_target_windows(app_q)
            if wins:
                focus_window(wins[0].hwnd)
        ok, err = drive.type_text(str(args.get("text", "")))
        return {"content": [{"type": "text", "text": "Typed text" if ok else err}], "isError": not ok}

    if name == "igris_ocr_screen":
        txt, model = ai_vision_with_fallback("Extract all clearly visible text from this screenshot. Plain text only.")
        return {"content": [{"type": "text", "text": txt or model}]}

    if name == "igris_snap_window":
        pos = str(args.get("position", "left"))
        app_q = str(args.get("app", "")).strip()
        wins = find_target_windows(app_q) if app_q else list_visible_windows()
        if not wins:
            return {"content": [{"type": "text", "text": "No window found"}], "isError": True}
        ok = snap_window(wins[0].hwnd, pos)
        return {"content": [{"type": "text", "text": f"Snapped {wins[0].exe} -> {pos}" if ok else "Snap failed"}], "isError": not ok}

    if name == "igris_system_health":
        return {"content": [{"type": "text", "text": system_health_summary()}]}

    if name == "igris_screenshot":
        p = take_screenshot_to_desktop()
        return {"content": [{"type": "text", "text": f"Saved screenshot to {p}"}]}

    return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}


def handle_rpc(msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method", "")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if req_id is None:
        return None  # notification

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "zero", "version": "1.0.0"},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        res = _handle_tool(str(params.get("name", "")), params.get("arguments") or {})
        return {"jsonrpc": "2.0", "id": req_id, "result": res}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        resp = handle_rpc(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
