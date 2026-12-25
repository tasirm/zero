"""Windows UI Automation backend: safe element table (#N), password protection, and actions."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Optional

try:
    import uiautomation as auto  # type: ignore
except Exception:
    auto = None


@dataclass
class UIElementEntry:
    n: int
    role: str
    name: str
    rect: tuple[int, int, int, int]  # left, top, right, bottom (physical px)
    is_password: bool
    is_enabled: bool
    control: Any


class UIABackend:
    """Thread-safe snapshot of target window accessibility elements."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._table_id = 0
        self._elements: dict[int, UIElementEntry] = {}
        self._taskbar_cache: list[dict[str, Any]] = []
        self._taskbar_cache_ts: float = 0.0
        self._taskbar_win_sig: tuple[int, ...] = ()

    @property
    def available(self) -> bool:
        return auto is not None

    def scan_window(
        self,
        hwnd: int,
        frame_origin: tuple[int, int],
        frame_size: tuple[int, int],
        screen_size: tuple[int, int],
        frame_seq: int = 0,
        max_elements: int = 160,
    ) -> dict[str, Any]:
        """Collect interactive UI elements from hwnd for Zero's UI grounding table.

        Scans up to depth 12 so Windows 11 File Explorer items (e.g. 'Local Disk (C:)',
        'Local Disk (D:)', files, folders) and deeply nested Chromium controls are captured
        with exact physical pixel rectangles.
        """
        if auto is None or not hwnd:
            return {"table": "", "frame_seq": frame_seq, "frame": list(frame_size), "elements": []}

        ox, oy = frame_origin
        fw, fh = frame_size
        sw, sh = max(1, screen_size[0]), max(1, screen_size[1])
        sx = fw / sw
        sy = fh / sh

        entries: dict[int, UIElementEntry] = {}
        wire_elements: list[dict[str, Any]] = []
        interesting_types = {
            "ButtonControl", "EditControl", "DocumentControl", "HyperlinkControl",
            "MenuItemControl", "TabItemControl", "ListItemControl", "CheckBoxControl",
            "RadioButtonControl", "ComboBoxControl", "TreeItemControl", "SliderControl",
        }

        try:
            with auto.UIAutomationInitializerInThread():
                root = auto.ControlFromHandle(hwnd)
                if root is None:
                    return {"table": "", "frame_seq": int(frame_seq), "frame": [int(fw), int(fh)], "elements": []}
                idx = 1
                queue = [(root, 0)]
                deadline = time.monotonic() + 1.6
                while queue and idx <= max_elements and time.monotonic() < deadline:
                    ctrl, depth = queue.pop(0)
                    if depth > 12:
                        continue
                    try:
                        ctype = ctrl.ControlTypeName
                    except Exception:
                        continue
                    if ctype in interesting_types:
                        try:
                            r = ctrl.BoundingRectangle
                            if r.width() >= 6 and r.height() >= 6:
                                is_pw = False
                                try:
                                    is_pw = bool(ctrl.IsPassword)
                                except Exception:
                                    pass
                                enabled = True
                                try:
                                    enabled = bool(ctrl.IsEnabled)
                                except Exception:
                                    pass
                                name = ""
                                if not is_pw:
                                    try:
                                        name = (ctrl.Name or "").strip()[:80]
                                    except Exception:
                                        pass
                                else:
                                    name = "[password field]"
                                role = ctype.removesuffix("Control").lower()
                                fx = int((r.left - ox) * sx)
                                fy = int((r.top - oy) * sy)
                                fwidth = max(1, int(r.width() * sx))
                                fheight = max(1, int(r.height() * sy))
                                # Skip off-screen elements so #N slots go to visible controls only
                                if fx >= fw or fy >= fh or fx + fwidth <= 0 or fy + fheight <= 0:
                                    pass
                                else:
                                    entries[idx] = UIElementEntry(
                                        n=idx,
                                        role=role,
                                        name=name,
                                        rect=(r.left, r.top, r.right, r.bottom),
                                        is_password=is_pw,
                                        is_enabled=enabled,
                                        control=ctrl,
                                    )
                                    el_role = "password" if is_pw else role
                                    el_payload: dict[str, Any] = {
                                        "n": idx,
                                        "role": el_role,
                                        "x": fx,
                                        "y": fy,
                                        "w": fwidth,
                                        "h": fheight,
                                        "enabled": enabled,
                                    }
                                    if not is_pw and name:
                                        el_payload["title"] = name
                                    wire_elements.append(el_payload)
                                    idx += 1
                        except Exception:
                            pass
                    try:
                        for child in ctrl.GetChildren():
                            queue.append((child, depth + 1))
                    except Exception:
                        continue
        except Exception:
            return {"table": "", "frame_seq": int(frame_seq), "frame": [int(fw), int(fh)], "elements": []}

        with self._lock:
            self._table_id += 1
            self._elements = entries
            tid = f"t_{self._table_id}"
        return {
            "table": tid,
            "frame_seq": int(frame_seq),
            "frame": [int(fw), int(fh)],
            "elements": wire_elements,
        }

    def get_element(self, n: int) -> Optional[UIElementEntry]:
        with self._lock:
            return self._elements.get(n)

    def perform_element_action(self, n: int, verb: str, text: str = "", confirmed: bool = False) -> tuple[bool, str]:
        """Safely execute press/type/focus on element #N via UI Automation patterns."""
        entry = self.get_element(n)
        if entry is None:
            return False, "stale_target"
        if not entry.is_enabled:
            return False, "element_disabled"
        if entry.is_password and verb == "type" and not confirmed:
            return False, "password_field_requires_confirmation"
        if auto is None:
            return False, "uia_unavailable"

        try:
            with auto.UIAutomationInitializerInThread():
                ctrl = entry.control
                if verb == "focus":
                    ctrl.SetFocus()
                    return True, ""
                if verb == "press":
                    try:
                        inv = ctrl.GetInvokePattern()
                        if inv is not None:
                            inv.Invoke()
                            return True, ""
                    except Exception:
                        pass
                    try:
                        tog = ctrl.GetTogglePattern()
                        if tog is not None:
                            tog.Toggle()
                            return True, ""
                    except Exception:
                        pass
                    try:
                        sel = ctrl.GetSelectionItemPattern()
                        if sel is not None:
                            sel.Select()
                            return True, ""
                    except Exception:
                        pass
                    try:
                        exp = ctrl.GetExpandCollapsePattern()
                        if exp is not None:
                            exp.Expand()
                            return True, ""
                    except Exception:
                        pass
                    return False, "element_not_invokable"
                if verb == "type":
                    try:
                        val = ctrl.GetValuePattern()
                        if val is not None:
                            val.SetValue(text)
                            return True, ""
                    except Exception:
                        pass
                    return False, "element_no_value_pattern"
        except Exception as exc:
            return False, f"uia_error: {exc}"
        return False, "unsupported_element_verb"

    def _visible_win_signature(self) -> tuple[int, ...]:
        """Fast Win32 snapshot of open top-level windows to catch Win11 centered-taskbar shifts."""
        try:
            from .win_platform import list_visible_windows

            return tuple(sorted(w.hwnd for w in list_visible_windows()))
        except Exception:
            return ()

    def invalidate_taskbar_cache(self) -> None:
        self._taskbar_cache = []
        self._taskbar_cache_ts = 0.0
        self._taskbar_win_sig = ()

    def scan_taskbar_targets(self, force_refresh: bool = False) -> list[dict[str, Any]]:
        """Return visible Windows 11/10 taskbar button names and rects.

        Uses a short 2.0s TTL AND invalidates immediately whenever windows open/close,
        because Windows 11 centers taskbar icons and shifts every icon sideways!
        """
        now = time.monotonic()
        sig = self._visible_win_signature()
        cache_valid = (
            not force_refresh
            and self._taskbar_cache
            and (now - self._taskbar_cache_ts) < 2.0
            and sig == self._taskbar_win_sig
        )
        if cache_valid:
            return self._taskbar_cache
        if auto is None:
            return []
        import ctypes

        hwnd = ctypes.windll.user32.FindWindowW("Shell_TrayWnd", None)
        if not hwnd:
            return []
        items: list[dict[str, Any]] = []
        try:
            with auto.UIAutomationInitializerInThread():
                tb = auto.ControlFromHandle(hwnd)
                if tb is None:
                    return []

                def _walk(ctrl, depth: int = 0) -> None:
                    if depth > 7:
                        return
                    try:
                        name = (ctrl.Name or "").strip()
                        ct = ctrl.ControlTypeName
                        r = ctrl.BoundingRectangle
                        if name and ct in ("ButtonControl", "EditControl") and r.width() >= 16 and r.height() >= 16:
                            items.append({
                                "name": name,
                                "rect": (int(r.left), int(r.top), int(r.right), int(r.bottom)),
                                "cx": int((r.left + r.right) // 2),
                                "cy": int((r.top + r.bottom) // 2),
                            })
                    except Exception:
                        pass
                    try:
                        for ch in ctrl.GetChildren():
                            _walk(ch, depth + 1)
                    except Exception:
                        pass

                _walk(tb)
        except Exception:
            return []
        self._taskbar_cache = items
        self._taskbar_cache_ts = time.monotonic()
        self._taskbar_win_sig = sig
        return items

    def find_taskbar_app(self, query: str) -> Optional[dict[str, Any]]:
        """Find a pinned/running app button, Start, or Search on the Windows taskbar."""
        q = (query or "").strip().lower().rstrip("?.!")
        if not q:
            return None
        items = self.scan_taskbar_targets()
        if not items:
            return None
        # Exact or substring match
        for it in items:
            nl = it["name"].lower()
            if nl == q or q in nl:
                return it
        # Distinctive token match (handles typos like "microsft edge" -> matches "edge")
        tokens = [t for t in q.replace("-", " ").split() if len(t) >= 3]
        for tok in reversed(tokens):
            for it in items:
                if tok in it["name"].lower():
                    return it
        return None

