"""Zero Desktop AI built-in MCP Server (stdio JSON-RPC 2.0).

Lets Claude Code, Cursor, Codex, or Antigravity observe your Windows desktop,
run offline Windows OCR (~117 ms warm), map every visible element, locate folders/files,
and act safely.

Run with:  python -m zero_app.zero_mcp
"""

from __future__ import annotations

import base64
import json
import sys
from typing import Any

from .assistant_tools import snap_window, system_health_summary
from .capture import ScreenCapturer
from .screen_map import (
    build_scene_map,
    detect_explorer_folder_path,
    format_scene_summary,
    match_elements,
    ocr_frame_to_elements,
)
from .smart_actions import ai_vision_with_fallback, take_screenshot_to_desktop, universal_uia_click
from .uia_backend import UIABackend
from .win_platform import (
    DriveInput,
    find_active_popup_hwnd,
    find_target_windows,
    focus_window,
    frontmost_window,
    launch_windows_app,
    list_visible_windows,
)

PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "zero_observe",
        "description": "Capture the current Windows desktop (password managers blacked out) and list visible windows.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "zero_screen_map",
        "description": "Return the unified multi-layer map of all visible UIA, Desktop, Taskbar, and offline OCR elements with exact pixel rects.",
        "inputSchema": {
            "type": "object",
            "properties": {"include_ocr": {"type": "boolean"}},
        },
    },
    {
        "name": "zero_ocr_offline",
        "description": "Run fast offline Windows.Media.Ocr on the current screen (0 API cost) and return text lines with pixel boxes.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "zero_locate_element",
        "description": "Find any visible folder, file, button, tab, Desktop icon, or OCR text on screen and return its exact pixel center.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
    {
        "name": "zero_open_app",
        "description": "Open any installed Windows app, drive ('Local Disk D'), or folder.",
        "inputSchema": {
            "type": "object",
            "properties": {"app": {"type": "string"}},
            "required": ["app"],
        },
    },
    {
        "name": "zero_click_ui",
        "description": "Find and click a visible button/tab/link by label via Windows UI Automation.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    },
    {
        "name": "zero_type_text",
        "description": "Type text into the currently focused window (or target app if provided).",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}, "app": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "zero_ocr_screen",
        "description": "Read visible text on screen using Zero's cloud multi-key vision pool.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "zero_snap_window",
        "description": "Snap a window to left, right, top, bottom, center, or maximize.",
        "inputSchema": {
            "type": "object",
            "properties": {"app": {"type": "string"}, "position": {"type": "string"}},
            "required": ["position"],
        },
    },
    {
        "name": "zero_system_health",
        "description": "Return battery status, RAM usage, and visible window count.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "zero_screenshot",
        "description": "Save a PNG screenshot of the primary screen to the user's Desktop.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "zero_browser_dom",
        "description": "Read exact interactive DOM elements (CSS selector + physical desktop rect) from a Chrome/Edge tab with --remote-debugging-port enabled.",
        "inputSchema": {"type": "object", "properties": {"port": {"type": "integer"}}},
    },
    {
        "name": "zero_icon_match",
        "description": "Locate a built-in glyph (close, settings, search, plus, menu, back, refresh, play, pause) or saved template icon on screen without vision tokens.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "threshold": {"type": "number"}},
            "required": ["name"],
        },
    },
    {
        "name": "zero_rag_search",
        "description": "Search Zero's local offline SQLite FTS5 knowledge base of indexed notes and documents, returning ranked chunk citations.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "k": {"type": "integer"}},
            "required": ["query"],
        },
    },
]

# Accept legacy igris_* names cleanly so existing Claude/Cursor configs keep working!
_ALIAS_MAP = {
    "igris_observe": "zero_observe",
    "igris_open_app": "zero_open_app",
    "igris_click_ui": "zero_click_ui",
    "igris_type_text": "zero_type_text",
    "igris_ocr_screen": "zero_ocr_screen",
    "igris_snap_window": "zero_snap_window",
    "igris_system_health": "zero_system_health",
    "igris_screenshot": "zero_screenshot",
}


def _handle_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    canonical = _ALIAS_MAP.get(name, name)
    uia = UIABackend()
    drive = DriveInput()

    if canonical == "zero_observe":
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

    if canonical == "zero_screen_map":
        cap = ScreenCapturer()
        frame = cap.grab(max_width=1280, jpeg_quality=76, blackout_pw_mgrs=True, force_send=True)
        fg = frontmost_window()
        hwnd = find_active_popup_hwnd() or (fg.hwnd if fg else 0)
        els = build_scene_map(
            uia, frame, active_hwnd=hwnd, include_desktop=True, include_taskbar=True,
            include_ocr=bool(args.get("include_ocr", True)),
            include_dom=True,
            active_exe=(fg.exe if fg else ""),
            active_title=(fg.title if fg else ""),
            active_rect=(fg.rect if fg else None),
            include_icons=True,
        )
        folder = detect_explorer_folder_path(hwnd) if fg and "explorer" in (fg.exe or "").lower() else ""
        payload = {
            "summary": format_scene_summary(els, active_folder=folder),
            "count": len(els),
            "elements": [
                {
                    "id": e.id, "source": e.source, "role": e.role, "text": e.text,
                    "rect": list(e.rect), "center": [e.cx, e.cy],
                    "confidence": e.confidence, "selector": e.selector,
                }
                for e in els[:120]
            ],
        }
        return {"content": [{"type": "text", "text": json.dumps(payload)}]}

    if canonical == "zero_ocr_offline":
        cap = ScreenCapturer()
        frame = cap.grab(max_width=1280, jpeg_quality=78, blackout_pw_mgrs=True, force_send=True)
        if frame is None:
            return {"content": [{"type": "text", "text": "Capture failed"}], "isError": True}
        els = ocr_frame_to_elements(frame, include_words=False)
        payload = [{"text": e.text, "rect": list(e.rect), "center": [e.cx, e.cy]} for e in els[:100]]
        return {"content": [{"type": "text", "text": json.dumps(payload)}]}

    if canonical == "zero_locate_element":
        query = str(args.get("query", "")).strip()
        cap = ScreenCapturer()
        frame = cap.grab(max_width=1280, jpeg_quality=78, blackout_pw_mgrs=True, force_send=True)
        fg = frontmost_window()
        hwnd = find_active_popup_hwnd() or (fg.hwnd if fg else 0)
        els = build_scene_map(uia, frame, active_hwnd=hwnd, include_desktop=True, include_taskbar=True, include_ocr=True)
        hits = match_elements(els, query, min_score=50)
        if not hits:
            return {"content": [{"type": "text", "text": json.dumps({"found": False, "query": query})}], "isError": True}
        sc, best = hits[0]
        return {"content": [{"type": "text", "text": json.dumps({
            "found": True, "score": sc, "source": best.source, "role": best.role,
            "text": best.text, "rect": list(best.rect), "center": [best.cx, best.cy],
        })}]}

    if canonical == "zero_open_app":
        ok, info = launch_windows_app(str(args.get("app", "")))
        return {"content": [{"type": "text", "text": f"Opened: {info}" if ok else f"Failed: {info}"}], "isError": not ok}

    if canonical == "zero_click_ui":
        ok, label, rect = universal_uia_click(uia, str(args.get("name", "")), retries=2)
        if ok and rect and (label.startswith("coord:") or label.startswith("taskbar:")):
            drive.click((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2)
        return {"content": [{"type": "text", "text": f"Clicked {label}" if ok else f"Not found: {label}"}], "isError": not ok}

    if canonical == "zero_type_text":
        app_q = str(args.get("app", "")).strip()
        if app_q:
            wins = find_target_windows(app_q)
            if wins:
                focus_window(wins[0].hwnd)
        ok, err = drive.type_text(str(args.get("text", "")))
        return {"content": [{"type": "text", "text": "Typed text" if ok else err}], "isError": not ok}

    if canonical == "zero_ocr_screen":
        txt, model = ai_vision_with_fallback("Extract all clearly visible text from this screenshot. Plain text only.")
        return {"content": [{"type": "text", "text": txt or model}]}

    if canonical == "zero_snap_window":
        pos = str(args.get("position", "left"))
        app_q = str(args.get("app", "")).strip()
        wins = find_target_windows(app_q) if app_q else list_visible_windows()
        if not wins:
            return {"content": [{"type": "text", "text": "No window found"}], "isError": True}
        ok = snap_window(wins[0].hwnd, pos)
        return {"content": [{"type": "text", "text": f"Snapped {wins[0].exe} -> {pos}" if ok else "Snap failed"}], "isError": not ok}

    if canonical == "zero_system_health":
        return {"content": [{"type": "text", "text": system_health_summary()}]}

    if canonical == "zero_screenshot":
        p = take_screenshot_to_desktop()
        return {"content": [{"type": "text", "text": f"Saved screenshot to {p}"}]}

    if canonical == "zero_browser_dom":
        from .browser_dom import cdp_launch_tip, scan_active_browser_dom

        port = int(args.get("port") or 9222)
        fg = frontmost_window()
        els, url = scan_active_browser_dom(port=port, win_rect=(fg.rect if fg else None), active_title=(fg.title if fg else ""))
        if not els and not url:
            return {"content": [{"type": "text", "text": json.dumps({"available": False, "tip": cdp_launch_tip(port=port)})}]}
        return {"content": [{"type": "text", "text": json.dumps({
            "available": True, "url": url, "count": len(els),
            "elements": [{"id": e.id, "role": e.role, "text": e.text, "selector": e.selector, "rect": list(e.rect), "center": [e.cx, e.cy]} for e in els[:120]],
        })}]}

    if canonical == "zero_icon_match":
        from .icon_matcher import match_named_template

        icon_name = str(args.get("name", "")).strip()
        thr = float(args.get("threshold") or 0.68)
        cap = ScreenCapturer()
        frame = cap.grab(max_width=1280, jpeg_quality=82, blackout_pw_mgrs=True, force_send=True)
        if frame is None:
            return {"content": [{"type": "text", "text": "Capture failed"}], "isError": True}
        hit = match_named_template(frame, icon_name, threshold=thr)
        if not hit:
            return {"content": [{"type": "text", "text": json.dumps({"found": False, "name": icon_name})}], "isError": True}
        rect, score = hit
        cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
        return {"content": [{"type": "text", "text": json.dumps({"found": True, "name": icon_name, "score": score, "rect": list(rect), "center": [cx, cy]})}]}

    if canonical == "zero_rag_search":
        from .local_rag import LocalRAGStore

        q = str(args.get("query", "")).strip()
        k = int(args.get("k") or 4)
        hits = LocalRAGStore().search(q, k=k)
        return {"content": [{"type": "text", "text": json.dumps({"query": q, "results": hits})}]}

    return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}


def handle_rpc(msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method", "")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if req_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "zero", "version": "1.3.0"},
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
