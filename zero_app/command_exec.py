"""Executes Zero engine commands across Dry-Run, Background, Drive, and Guide modes."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import time
import webbrowser
from typing import Any, Callable, Optional

from .capture import CapturedFrame
from .uia_backend import UIABackend
from .win_platform import (
    DriveInput,
    background_click,
    background_press,
    background_scroll,
    background_type,
    find_target_windows,
    focus_window,
    frontmost_window,
    launch_windows_app,
)

# Simple parser for Zero command lines
_EL_RE = re.compile(r"^#(\d+)$")


def parse_command_line(line: str) -> tuple[str, list[str]]:
    raw = (line or "").strip()
    if not raw:
        return "", []
    try:
        tokens = shlex.split(raw, posix=True)
    except ValueError:
        tokens = raw.split()
    if not tokens:
        return "", []
    return tokens[0].lower(), tokens[1:]


class CommandExecutor:
    """Bridges Zero engine commands to Windows backends + visual companion overlay."""

    def __init__(
        self,
        uia: UIABackend,
        drive: DriveInput,
        on_overlay: Callable[[dict[str, Any]], None],
        on_say: Callable[[str], None],
        is_stopped: Callable[[], bool],
    ) -> None:
        self.uia = uia
        self.drive = drive
        self.on_overlay = on_overlay
        self.on_say = on_say
        self.is_stopped = is_stopped
        self.last_focused_hwnd = 0
        self.last_user_hwnd = 0
        self.pointer_offset_x = 0
        self.pointer_offset_y = 0

    def _ensure_not_self_focused(self, mode: str) -> None:
        """Never type, paste, or press keys into Zero's own window!"""
        if mode != "drive":
            return
        fg = frontmost_window()
        if fg is not None and fg.pid == os.getpid():
            target = self.last_focused_hwnd or self.last_user_hwnd
            if target:
                focus_window(target)
                time.sleep(0.18)

    def _screen_pt(self, frame: Optional[CapturedFrame], fx: float, fy: float) -> tuple[int, int]:
        if frame is None:
            return int(round(fx)) + int(self.pointer_offset_x), int(round(fy)) + int(self.pointer_offset_y)
        return frame.frame_to_screen(fx, fy, offset_x=self.pointer_offset_x, offset_y=self.pointer_offset_y)

    def _emit_companion(self, sx: int, sy: int, label: str = "", ghost: bool = False) -> None:
        self.on_overlay({"kind": "move_companion", "x": sx, "y": sy, "label": label, "ghost": ghost})

    def _emit_reticle(self, sx: int, sy: int, label: str = "", color: str = "#D2F56A", ttl_ms: int = 1600) -> None:
        self.on_overlay({"kind": "reticle", "x": sx, "y": sy, "label": label, "color": color, "ttl_ms": ttl_ms})

    def _emit_ghost_click(self, sx: int, sy: int, label: str) -> None:
        self.on_overlay({"kind": "ghost_click", "x": sx, "y": sy, "label": label})

    def execute(
        self,
        item: dict[str, Any],
        frame: Optional[CapturedFrame],
        mode: str,
        target_app: str = "",
        dry_run_ghost_preview: bool = True,
    ) -> dict[str, Any]:
        cmd_id = item.get("cmd_id", "")
        line = str(item.get("line", ""))
        confirmed = bool(item.get("confirmed", False))
        el_ref = item.get("element")
        verb, args = parse_command_line(line)
        now = time.monotonic()

        def ok(**extra):
            return {"cmd_id": cmd_id, "ok": True, "at": now, **extra}

        def fail(msg: str):
            return {"cmd_id": cmd_id, "ok": False, "at": now, "error": msg}

        if not verb:
            return fail("empty_command")

        # Handle informational / spoken / drawing verbs in ALL modes
        if verb == "say":
            txt = " ".join(args)
            self.on_say(txt)
            return ok()

        if verb == "done":
            return ok()

        if verb == "clear":
            self.on_overlay({"kind": "clear"})
            return ok()

        if verb in ("box", "highlight", "circle", "ellipse", "line", "arrow", "stroke", "step", "label", "card", "text", "answer", "pen", "marker", "erase"):
            self._dispatch_draw(verb, args, frame, el_ref)
            return ok()

        if verb == "point":
            if el_ref and isinstance(el_ref, dict):
                entry = self.uia.get_element(int(el_ref.get("n", 0)))
                if entry:
                    sx = (entry.rect[0] + entry.rect[2]) // 2 + int(self.pointer_offset_x)
                    sy = (entry.rect[1] + entry.rect[3]) // 2 + int(self.pointer_offset_y)
                    lbl = " ".join(args[1:]) if len(args) > 1 else entry.name
                    if mode == "drive":
                        self.drive.move(sx, sy)
                    self._emit_companion(sx, sy, lbl, ghost=False)
                    self.on_overlay({"kind": "highlight", "rect": entry.rect, "label": lbl, "ttl_ms": 4000})
                    self.on_overlay({"kind": "reticle", "x": sx, "y": sy, "label": lbl, "color": "#38BDF8", "ttl_ms": 4000})
                    return ok(sx=sx, sy=sy)
            if len(args) >= 2:
                try:
                    sx, sy = self._screen_pt(frame, float(args[0]), float(args[1]))
                    lbl = " ".join(args[2:])
                    if mode == "drive":
                        self.drive.move(sx, sy)
                    self._emit_companion(sx, sy, lbl, ghost=False)
                    self.on_overlay({"kind": "reticle", "x": sx, "y": sy, "label": lbl, "color": "#38BDF8", "ttl_ms": 4000})
                    return ok(sx=sx, sy=sy)
                except ValueError:
                    pass
            return ok()

        if verb == "wait":
            try:
                ms = min(5000, max(0, int(float(args[0]))))
                end = time.monotonic() + ms / 1000.0
                while time.monotonic() < end:
                    if self.is_stopped():
                        return fail("stopped")
                    time.sleep(0.05)
            except Exception:
                pass
            return ok()

        if verb == "inspect":
            if len(args) >= 4:
                try:
                    x1, y1 = self._screen_pt(frame, float(args[0]), float(args[1]))
                    x2, y2 = self._screen_pt(frame, float(args[0]) + float(args[2]), float(args[1]) + float(args[3]))
                    self.on_overlay({"kind": "highlight", "rect": (x1, y1, x2, y2), "label": "Inspecting", "ttl_ms": 1400})
                except Exception:
                    pass
            return ok()

        # Guide mode never acts!
        if mode == "guide":
            return fail("guide_mode: Guide never acts")

        # Dry-run: animate ghost cursor & show what WOULD happen, inject nothing!
        if mode == "dry-run":
            target = item.get("target")
            if isinstance(target, dict) and "x" in target and "y" in target:
                sx, sy = self._screen_pt(frame, float(target["x"]), float(target["y"]))
                if dry_run_ghost_preview:
                    self._emit_ghost_click(sx, sy, line)
            elif verb in ("click", "double", "move", "scroll") and len(args) >= 2:
                try:
                    sx, sy = self._screen_pt(frame, float(args[0]), float(args[1]))
                    if dry_run_ghost_preview:
                        self._emit_ghost_click(sx, sy, line)
                except ValueError:
                    pass
            return ok()

        # Resolve target app for Background mode
        target_hwnds: list[int] = []
        target_pids: set[int] = set()
        if target_app:
            matched = find_target_windows(target_app)
            target_hwnds = [w.hwnd for w in matched]
            target_pids = {w.pid for w in matched}
        elif frame and frame.target_hwnd:
            target_hwnds = [frame.target_hwnd]
            target_pids = {frame.target_pid}

        primary_hwnd = self.last_focused_hwnd or (target_hwnds[0] if target_hwnds else 0)

        # Element actions (#N)
        if args and _EL_RE.match(args[0]):
            n = int(args[0][1:])
            entry = self.uia.get_element(n)
            if entry:
                sx = (entry.rect[0] + entry.rect[2]) // 2 + int(self.pointer_offset_x)
                sy = (entry.rect[1] + entry.rect[3]) // 2 + int(self.pointer_offset_y)
                self._emit_companion(sx, sy, f"{verb} #{n}")
                self._emit_reticle(sx, sy, f"#{n} ({sx},{sy})", color="#34D399")
            else:
                sx = sy = None
            if verb == "double":
                # UIA Invoke on File Explorer list items opens them; otherwise exact double-click at center!
                if entry and mode == "drive":
                    self._ensure_not_self_focused(mode)
                    self.drive.click(sx, sy, button="left", count=2)
                    return ok(sx=sx, sy=sy, source=f"uia#{n}")
                if entry and mode == "background":
                    s_bg, e_bg = background_click(sx, sy, target_pids, button="left", count=2)
                    return ok(sx=sx, sy=sy, source=f"uia#{n}") if s_bg else fail(e_bg)
                success, err = self.uia.perform_element_action(n, "press", confirmed=confirmed)
                return ok(sx=sx, sy=sy, source=f"uia#{n}") if success else fail(err)
            if verb == "type":
                txt = args[1] if len(args) >= 2 else ""
                success, err = self.uia.perform_element_action(n, "type", txt, confirmed=confirmed)
            else:
                success, err = self.uia.perform_element_action(n, verb, confirmed=confirmed)
            if success:
                return ok(sx=sx, sy=sy, source=f"uia#{n}")
            if mode == "background":
                if entry and verb == "click":
                    s_bg, e_bg = background_click(sx, sy, target_pids, button="left", count=1)
                    return ok(sx=sx, sy=sy, source=f"uia#{n}") if s_bg else fail(e_bg)
                return fail(err)
            # In Drive mode fallback to exact UIA center coordinate click/type
            if entry:
                self._ensure_not_self_focused(mode)
                self.drive.click(sx, sy)
                if verb == "type" and len(args) >= 2:
                    s2, e2 = self.drive.type_text(args[1], abort_fn=self.is_stopped)
                    return ok(sx=sx, sy=sy, source=f"uia#{n}") if s2 else fail(e2)
                return ok(sx=sx, sy=sy, source=f"uia#{n}")
            return fail(err)

        # Open apps / drives / folders / URLs
        if verb == "open" and args:
            what = " ".join(args).strip().strip('"')
            if re.match(r"^(https?://|mailto:)", what, re.I):
                webbrowser.open(what)
                return ok(observed={"open": "url"})
            from .visual_grounding import parse_drive_or_path

            path_target = parse_drive_or_path(what)
            if path_target:
                try:
                    if path_target.startswith("shell:"):
                        subprocess.Popen(["explorer.exe", path_target], shell=False)
                        return ok(observed={"open": "path", "opened_app": "This PC"})
                    os.startfile(path_target)  # type: ignore[attr-defined]
                    return ok(observed={"open": "path", "opened_app": path_target})
                except Exception:
                    subprocess.Popen(["explorer.exe", path_target], shell=False)
                    return ok(observed={"open": "path", "opened_app": path_target})
            matched = find_target_windows(what)
            if matched:
                if mode == "drive":
                    focus_window(matched[0].hwnd)
                self.last_focused_hwnd = matched[0].hwnd
                return ok(observed={"open": "app", "opened_app": matched[0].title})
            launched, info = launch_windows_app(what)
            if launched:
                return ok(observed={"open": "app", "opened_app": info})
            return fail("open_not_found")

        # Coordinate & input actions
        if verb == "move" and len(args) >= 2:
            sx, sy = self._screen_pt(frame, float(args[0]), float(args[1]))
            self._emit_companion(sx, sy, f"({sx},{sy})")
            self._emit_reticle(sx, sy, f"({sx},{sy})", color="#38BDF8", ttl_ms=1400)
            if mode == "drive":
                self.drive.move(sx, sy)
            return ok(sx=sx, sy=sy)

        if verb in ("click", "double") and len(args) >= 2:
            sx, sy = self._screen_pt(frame, float(args[0]), float(args[1]))
            button = "left"
            count = 2 if verb == "double" else 1
            for tok in args[2:]:
                tl = tok.lower()
                if tl in ("left", "right", "middle"):
                    button = tl
                elif tl.startswith("x") and tl[1:].isdigit():
                    count = min(3, max(1, int(tl[1:])))
            self._emit_companion(sx, sy, f"{verb} ({sx},{sy})")
            self._emit_reticle(sx, sy, f"({sx},{sy})", color="#D2F56A", ttl_ms=1600)
            if mode == "background":
                s, e = background_click(sx, sy, target_pids, button=button, count=count)
                return ok(sx=sx, sy=sy) if s else fail(e)
            self._ensure_not_self_focused(mode)
            self.drive.click(sx, sy, button=button, count=count)
            return ok(sx=sx, sy=sy)

        if verb == "drag" and len(args) >= 4:
            x1, y1 = self._screen_pt(frame, float(args[0]), float(args[1]))
            x2, y2 = self._screen_pt(frame, float(args[2]), float(args[3]))
            self._emit_companion(x2, y2, "drag")
            if mode == "background":
                return fail("background_focus: drag needs Drive mode")
            self.drive.drag(x1, y1, x2, y2)
            return ok()

        if verb == "scroll" and len(args) >= 4:
            sx, sy = self._screen_pt(frame, float(args[0]), float(args[1]))
            dx = int(round(float(args[2])))
            dy = int(round(float(args[3])))
            self._emit_companion(sx, sy, "scroll")
            if mode == "background":
                s, e = background_scroll(sx, sy, target_pids, dy=dy)
                return ok() if s else fail(e)
            self.drive.scroll(sx, sy, dx=dx, dy=dy)
            return ok()

        if verb == "type" and args:
            txt = args[0] if len(args) == 1 else " ".join(args)
            if mode == "background":
                s, e = background_type(primary_hwnd, txt)
                return ok() if s else fail(e)
            self._ensure_not_self_focused(mode)
            s, e = self.drive.type_text(txt, abort_fn=self.is_stopped)
            return ok() if s else fail(e)

        if verb == "press" and args:
            combo = args[0]
            if mode == "background":
                s, e = background_press(primary_hwnd, combo)
                return ok() if s else fail(e)
            self._ensure_not_self_focused(mode)
            self.drive.press(combo)
            return ok()

        if verb == "hold" and args:
            if mode != "drive":
                return fail("background_focus: hold needs Drive mode")
            if args[0].lower() == "mouse":
                self.drive.hold_mouse(args[1].lower() if len(args) > 1 else "left")
            else:
                self.drive.key_down(args[0])
            return ok()

        if verb == "release":
            if not args or args[0].lower() == "all":
                self.drive.release_all()
            elif args[0].lower() == "mouse":
                self.drive.release_mouse(args[1].lower() if len(args) > 1 else "left")
            else:
                self.drive.key_up(args[0])
            return ok()

        return fail(f"unsupported_command: {verb}")

    def _dispatch_draw(
        self, verb: str, args: list[str], frame: Optional[CapturedFrame], el_ref: Any
    ) -> None:
        # Element-anchored drawing
        if el_ref and isinstance(el_ref, dict):
            entry = self.uia.get_element(int(el_ref.get("n", 0)))
            if entry:
                lbl = " ".join(args[1:]) if len(args) > 1 else ""
                self.on_overlay({"kind": "highlight", "rect": entry.rect, "label": lbl, "ttl_ms": 4500})
                return
        nums: list[float] = []
        texts: list[str] = []
        color = "#4F8CFF"
        ttl_ms = 4500
        for tok in args:
            if tok.startswith("color="):
                color = tok.split("=", 1)[1]
                continue
            if tok == "keep":
                ttl_ms = 30000
                continue
            try:
                nums.append(float(tok))
            except ValueError:
                if not tok.startswith("@") and "=" not in tok:
                    texts.append(tok)
        lbl = " ".join(texts).strip()
        if verb in ("box", "highlight", "ellipse") and len(nums) >= 4:
            x1, y1 = self._screen_pt(frame, nums[0], nums[1])
            x2, y2 = self._screen_pt(frame, nums[0] + nums[2], nums[1] + nums[3])
            self.on_overlay({"kind": verb, "rect": (x1, y1, x2, y2), "label": lbl, "color": color, "ttl_ms": ttl_ms})
        elif verb == "circle" and len(nums) >= 3:
            cx, cy = self._screen_pt(frame, nums[0], nums[1])
            r = int(round(nums[2] * (frame.phys_width / max(1, frame.width) if frame else 1)))
            self.on_overlay({"kind": "circle", "x": cx, "y": cy, "r": r, "label": lbl, "color": color, "ttl_ms": ttl_ms})
        elif verb in ("arrow", "line") and len(nums) >= 4:
            x1, y1 = self._screen_pt(frame, nums[0], nums[1])
            x2, y2 = self._screen_pt(frame, nums[2], nums[3])
            self.on_overlay({"kind": verb, "x1": x1, "y1": y1, "x2": x2, "y2": y2, "label": lbl, "color": color, "ttl_ms": ttl_ms})
        elif verb == "step" and len(nums) >= 3:
            sx, sy = self._screen_pt(frame, nums[1], nums[2])
            self.on_overlay({"kind": "step", "num": int(nums[0]), "x": sx, "y": sy, "label": lbl, "color": color, "ttl_ms": ttl_ms})
        elif verb in ("label", "card", "text") and len(nums) >= 2:
            sx, sy = self._screen_pt(frame, nums[0], nums[1])
            self.on_overlay({"kind": verb, "x": sx, "y": sy, "label": lbl, "color": color, "ttl_ms": ttl_ms})
        elif verb == "answer" and lbl:
            self.on_overlay({"kind": "answer", "label": lbl, "ttl_ms": 12000})
