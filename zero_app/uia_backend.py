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
            "DataItemControl", "ImageControl",
        }
        chrome_names = {
            "minimize", "maximize", "restore", "close", "system",
            "back", "forward", "up", "refresh", "scroll left", "scroll right",
            "line up", "line down", "page up", "page down",
        }
        content_roles = {"listitem", "treeitem", "dataitem", "hyperlink", "tabitem", "edit"}
        raw_limit = max(max_elements * 2, 320)
        candidates: list[tuple[int, int, str, str, tuple[int, int, int, int], bool, bool, Any, int, int, int, int]] = []

        try:
            with auto.UIAutomationInitializerInThread():
                root = auto.ControlFromHandle(hwnd)
                if root is None:
                    return {"table": "", "frame_seq": int(frame_seq), "frame": [int(fw), int(fh)], "elements": []}
                queue = [(root, 0)]
                deadline = time.monotonic() + 1.8
                seen_rects: set[tuple[int, int, int, int, str]] = set()
                while queue and len(candidates) < raw_limit and time.monotonic() < deadline:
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
                            if r.width() >= 8 and r.height() >= 8:
                                fx = int((r.left - ox) * sx)
                                fy = int((r.top - oy) * sy)
                                fwidth = max(1, int(r.width() * sx))
                                fheight = max(1, int(r.height() * sy))
                                # Skip off-screen elements so #N slots go to visible controls only
                                if fx < fw and fy < fh and fx + fwidth > 0 and fy + fheight > 0:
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
                                    sig = (int(r.left) // 4, int(r.top) // 4, int(r.right) // 4, int(r.bottom) // 4, name.lower())
                                    if sig not in seen_rects:
                                        seen_rects.add(sig)
                                        # Priority score: named content items (folders/files/drives/links) FIRST,
                                        # window chrome buttons (min/max/close) LAST!
                                        n_low = name.lower()
                                        prio = 0
                                        if role in content_roles:
                                            prio += 40
                                        if name and not is_pw:
                                            prio += 25
                                        if role in ("button", "menuitem", "checkbox", "radio", "combobox"):
                                            prio += 15
                                        if n_low in chrome_names or (r.top - oy) < 34:
                                            prio -= 35
                                        if not name:
                                            prio -= 20
                                        # Prefer deeper content items over giant outer wrappers
                                        if fwidth > fw * 0.9 and fheight > fh * 0.9:
                                            prio -= 50
                                        candidates.append((
                                            prio, depth, role, name,
                                            (r.left, r.top, r.right, r.bottom),
                                            is_pw, enabled, ctrl,
                                            fx, fy, fwidth, fheight,
                                        ))
                        except Exception:
                            pass
                    try:
                        for child in ctrl.GetChildren():
                            queue.append((child, depth + 1))
                    except Exception:
                        continue
        except Exception:
            return {"table": "", "frame_seq": int(frame_seq), "frame": [int(fw), int(fh)], "elements": []}

        # Rank best content controls into #1..#max_elements
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        for idx, (_prio, _depth, role, name, rect, is_pw, enabled, ctrl, fx, fy, fwidth, fheight) in enumerate(candidates[:max_elements], 1):
            entries[idx] = UIElementEntry(
                n=idx,
                role=role,
                name=name,
                rect=rect,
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

    def find_element_by_name(self, hwnd: int, query: str, max_depth: int = 14) -> Optional[dict[str, Any]]:
        """Full-tree UIA search ignoring max_elements caps (finds the 300th folder in Explorer!)."""
        if auto is None or not hwnd:
            return None
        from .screen_map import score_text_match

        q = (query or "").strip().strip('"').strip("'").rstrip("?.!")
        if not q:
            return None

        best: Optional[dict[str, Any]] = None
        best_score = 0
        try:
            with auto.UIAutomationInitializerInThread():
                root = auto.ControlFromHandle(hwnd)
                if root is None:
                    return None
                queue = [(root, 0)]
                deadline = time.monotonic() + 2.2
                while queue and time.monotonic() < deadline:
                    ctrl, depth = queue.pop(0)
                    if depth > max_depth:
                        continue
                    try:
                        name = (ctrl.Name or "").strip()
                        r = ctrl.BoundingRectangle
                        if name and r.width() >= 8 and r.height() >= 8:
                            sc = score_text_match(name, q)
                            if sc >= 55:
                                # Prefer smaller focused items over huge container panes on ties
                                area = r.width() * r.height()
                                is_pw = False
                                try:
                                    is_pw = bool(ctrl.IsPassword)
                                except Exception:
                                    pass
                                if not is_pw:
                                    ct = ctrl.ControlTypeName.removesuffix("Control").lower()
                                    if sc > best_score or (sc == best_score and best and area < best["area"]):
                                        best_score = sc
                                        best = {
                                            "name": name[:80],
                                            "role": ct,
                                            "rect": (int(r.left), int(r.top), int(r.right), int(r.bottom)),
                                            "cx": int((r.left + r.right) // 2),
                                            "cy": int((r.top + r.bottom) // 2),
                                            "score": sc,
                                            "area": area,
                                        }
                                        if sc == 100 and ct in ("listitem", "treeitem", "button", "hyperlink", "tabitem"):
                                            break
                    except Exception:
                        pass
                    try:
                        for ch in ctrl.GetChildren():
                            queue.append((ch, depth + 1))
                    except Exception:
                        continue
        except Exception:
            return None
        return best

    def scan_desktop_icons(self) -> list[dict[str, Any]]:
        """Enumerate visible Desktop icons/folders/shortcuts with exact physical pixel rects."""
        if auto is None:
            return []
        import ctypes

        items: list[dict[str, Any]] = []
        lv_hwnd = 0

        def _find_listview(parent: int) -> int:
            shell_view = ctypes.windll.user32.FindWindowExW(parent, 0, "SHELLDLL_DefView", None)
            if shell_view:
                return ctypes.windll.user32.FindWindowExW(shell_view, 0, "SysListView32", None)
            return 0

        progman = ctypes.windll.user32.FindWindowW("Progman", None)
        if progman:
            lv_hwnd = _find_listview(progman)
        if not lv_hwnd:
            worker = 0
            while True:
                worker = ctypes.windll.user32.FindWindowExW(0, worker, "WorkerW", None)
                if not worker:
                    break
                lv_hwnd = _find_listview(worker)
                if lv_hwnd:
                    break
        if not lv_hwnd:
            return []

        try:
            with auto.UIAutomationInitializerInThread():
                lv = auto.ControlFromHandle(lv_hwnd)
                if lv is None:
                    return []
                for ch in lv.GetChildren():
                    try:
                        name = (ch.Name or "").strip()
                        r = ch.BoundingRectangle
                        if name and r.width() >= 12 and r.height() >= 12:
                            items.append({
                                "name": name[:80],
                                "rect": (int(r.left), int(r.top), int(r.right), int(r.bottom)),
                                "cx": int((r.left + r.right) // 2),
                                "cy": int((r.top + r.bottom) // 2),
                            })
                    except Exception:
                        continue
        except Exception:
            return []
        return items

    def find_desktop_icon(self, query: str) -> Optional[dict[str, Any]]:
        from .screen_map import score_text_match

        best = None
        best_score = 0
        for item in self.scan_desktop_icons():
            sc = score_text_match(item["name"], query)
            if sc > best_score and sc >= 55:
                best_score = sc
                best = {**item, "score": sc}
        return best

