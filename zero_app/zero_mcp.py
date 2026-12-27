"""Zero Desktop AI built-in MCP Server (stdio JSON-RPC 2.0).

Lets Claude Code, Cursor, Codex, or Antigravity observe your Windows desktop,
run offline Windows OCR (~117 ms warm), map every visible element, locate folders/files,
and act safely.

Run with:  python -m zero_app.zero_mcp
"""

from __future__ import annotations

import base64
import json
import os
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
    {
        "name": "zero_list_windows",
        "description": "List visible top-level Windows apps with hwnd, exe, title, pid, and physical pixel rect.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "zero_focus_window",
        "description": "Focus, minimize, maximize, restore, or close a window by title/exe substring or hwnd (lazy VK_MENU unlock).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "hwnd": {"type": "integer"},
                "action": {"type": "string", "enum": ["focus", "minimize", "maximize", "restore", "close"]},
            },
        },
    },
    {
        "name": "zero_mouse_action",
        "description": "Fast direct Win32 SendInput mouse action (move, click, double_click, right_click, drag, scroll) in physical desktop pixels.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["move", "click", "double_click", "right_click", "drag", "scroll"]},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "to_x": {"type": "integer"},
                "to_y": {"type": "integer"},
                "dy": {"type": "integer"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "zero_keyboard_action",
        "description": "Fast keyboard action: type_text (clipboard paste >6 chars), press_key, or hotkey (e.g. 'ctrl+t').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["type_text", "press_key", "hotkey"]},
                "text": {"type": "string"},
                "key": {"type": "string"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "zero_speak",
        "description": "Speak a short message aloud using local offline Windows SAPI5 TTS (zero API key, non-blocking).",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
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

# --- Unified policy gate (shared with voice/remote/routines) -----------------
_READ_ONLY_TOOLS = frozenset({
    "zero_observe", "zero_screen_map", "zero_ocr_offline", "zero_locate_element",
    "zero_ocr_screen", "zero_system_health", "zero_browser_dom", "zero_icon_match",
    "zero_rag_search", "zero_list_windows",
})
_DESTRUCTIVE_TOOLS = frozenset({"zero_click_ui", "zero_type_text", "zero_mouse_action", "zero_keyboard_action"})
for _tool in TOOLS:
    _tool["annotations"] = {
        "readOnlyHint": _tool["name"] in _READ_ONLY_TOOLS,
        "destructiveHint": _tool["name"] in _DESTRUCTIVE_TOOLS,
        "openWorldHint": _tool["name"] in ("zero_ocr_screen", "zero_browser_dom"),
    }
    if _tool["name"] not in _READ_ONLY_TOOLS:
        _tool["inputSchema"].setdefault("properties", {})["confirmed"] = {
            "type": "boolean",
            "description": "Set true only after the user approved this exact action in the MCP client.",
        }


def _policy_gate(canonical: str, args: dict[str, Any]) -> str:
    """Return '' if allowed, else a human-readable block/confirm message.

    MCP has no native confirmation UI, so a CONFIRM decision is returned as an
    error the client must surface to the user; retrying with confirmed=true
    (after real user approval) or setting mcp_write_policy=allow proceeds.
    """
    if canonical in _READ_ONLY_TOOLS:
        return ""
    try:
        from .config import AppConfig
        from .policy import ActionRequest, AuditLog, PolicyConfig, PolicyEngine

        cfg = AppConfig.load()
        write_policy = os.environ.get("ZERO_MCP_WRITE_POLICY", getattr(cfg, "mcp_write_policy", "confirm")).lower()
        if write_policy == "deny":
            return "MCP write tools are disabled (mcp_write_policy=deny)."
        verb_map = {
            "zero_click_ui": ("click", str(args.get("name", ""))),
            "zero_type_text": ("type", str(args.get("app", ""))),
            "zero_open_app": ("open", str(args.get("app", ""))),
            "zero_focus_window": (str(args.get("action", "focus")), str(args.get("title", ""))),
            "zero_mouse_action": (str(args.get("action", "click")), ""),
            "zero_keyboard_action": ("press", str(args.get("key") or args.get("text", ""))),
            "zero_snap_window": ("snap", str(args.get("app", ""))),
            "zero_screenshot": ("screenshot", ""),
            "zero_speak": ("speak", ""),
        }
        verb, target = verb_map.get(canonical, (canonical, ""))
        effect = "close" if canonical == "zero_focus_window" and verb == "close" else "none"
        engine = PolicyEngine(PolicyConfig(
            autonomous=bool(cfg.autonomous_mode),
            confirmations=bool(cfg.confirmations),
            per_effect_overrides=dict(getattr(cfg, "policy_overrides", {}) or {}),
            blocked_apps=list(cfg.blocked_apps or []),
            local_only=bool(getattr(cfg, "local_only_mode", False)),
        ))
        request = ActionRequest(source="mcp", verb=verb, target=target, effect=effect,
                                text=str(args.get("text", ""))[:200], app=str(args.get("app", "")))
        decision = engine.decide(request)
        if getattr(cfg, "audit_logging", True):
            try:
                from .config import CONFIG_DIR
                AuditLog(CONFIG_DIR / "audit.jsonl").log_decision(request, decision)
            except Exception:
                pass
        if decision.denied:
            return f"Blocked by Zero policy: {decision.reason}"
        if decision.requires_confirmation and write_policy != "allow" and not args.get("confirmed"):
            return (
                f"Confirmation required by Zero policy: {decision.reason} "
                "Ask the user to approve this exact action, then retry with confirmed=true."
            )
        return ""
    except Exception:
        # Fail closed for write tools if policy cannot be evaluated.
        return "Blocked: Zero policy check failed; write tool not executed."


def _handle_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    canonical = _ALIAS_MAP.get(name, name)
    blocked = _policy_gate(canonical, args or {})
    if blocked:
        return {"content": [{"type": "text", "text": blocked}], "isError": True}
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

    if canonical == "zero_list_windows":
        wins = list_visible_windows()
        return {"content": [{"type": "text", "text": json.dumps({
            "count": len(wins),
            "windows": [{"hwnd": w.hwnd, "pid": w.pid, "exe": w.exe, "title": w.title, "rect": list(w.rect)} for w in wins],
        })}]}

    if canonical == "zero_focus_window":
        import ctypes
        from .win_platform import set_window_state

        action = str(args.get("action") or "focus").lower()
        hwnd = int(args.get("hwnd") or 0)
        title_q = str(args.get("title") or "").strip()
        if not hwnd and title_q:
            hits = find_target_windows(title_q)
            hwnd = hits[0].hwnd if hits else 0
        if not hwnd:
            return {"content": [{"type": "text", "text": "Window not found"}], "isError": True}
        if action == "focus":
            ok = focus_window(hwnd)
        elif action == "close":
            ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)
            ok = True
        else:
            ok = set_window_state(hwnd, action)
        return {"content": [{"type": "text", "text": f"{action} hwnd={hwnd} ok={ok}"}], "isError": not ok}

    if canonical == "zero_mouse_action":
        act = str(args.get("action") or "").lower()
        x = int(args.get("x") or 0)
        y = int(args.get("y") or 0)
        if act == "move":
            drive.move(x, y)
        elif act == "click":
            drive.click(x, y, button="left", count=1)
        elif act == "double_click":
            drive.click(x, y, button="left", count=2)
        elif act == "right_click":
            drive.click(x, y, button="right", count=1)
        elif act == "drag":
            drive.drag(x, y, int(args.get("to_x") or x), int(args.get("to_y") or y))
        elif act == "scroll":
            drive.scroll(x, y, dx=0, dy=int(args.get("dy") or -3))
        else:
            return {"content": [{"type": "text", "text": f"Unknown mouse action: {act}"}], "isError": True}
        return {"content": [{"type": "text", "text": f"mouse {act} ({x},{y}) ok"}]}

    if canonical == "zero_keyboard_action":
        act = str(args.get("action") or "").lower()
        if act == "type_text":
            ok, err = drive.type_text(str(args.get("text") or ""))
            return {"content": [{"type": "text", "text": "Typed" if ok else err}], "isError": not ok}
        if act in ("press_key", "hotkey"):
            combo = str(args.get("key") or args.get("text") or "").strip()
            if not combo:
                return {"content": [{"type": "text", "text": "Missing key"}], "isError": True}
            drive.press(combo)
            return {"content": [{"type": "text", "text": f"Pressed {combo}"}]}
        return {"content": [{"type": "text", "text": f"Unknown keyboard action: {act}"}], "isError": True}

    if canonical == "zero_speak":
        from .voice import OfflineTTS

        msg = str(args.get("text") or "").strip()
        if not msg:
            return {"content": [{"type": "text", "text": "Empty text"}], "isError": True}
        OfflineTTS().speak(msg)
        return {"content": [{"type": "text", "text": f"Speaking ({len(msg)} chars)"}]}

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
                "serverInfo": {"name": "zero", "version": "1.4.0"},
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
