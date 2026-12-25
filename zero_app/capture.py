"""Change-gated screen & Private-app capture with password-manager blackout and DPI scaling."""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from io import BytesIO
from typing import Optional

import mss  # type: ignore
from PIL import Image

from .config import is_window_blocked
from .verifier import compute_thumb, perceptual_diff
from .win_platform import (
    blackout_rects,
    find_target_windows,
    frontmost_window,
    list_visible_windows,
    monitor_rect_for_window,
    password_manager_rects,
    primary_screen_rect,
    virtual_screen_rect,
)


@dataclass
class CapturedFrame:
    jpeg: bytes
    width: int
    height: int
    origin_x: int  # physical px of top-left of captured area
    origin_y: int
    phys_width: int
    phys_height: int
    captured_ts: float
    changed: bool
    target_hwnd: int = 0
    target_pid: int = 0
    target_title: str = ""
    target_exe: str = ""
    blacked_out_count: int = 0

    def frame_to_screen(self, fx: float, fy: float, offset_x: int = 0, offset_y: int = 0) -> tuple[int, int]:
        """Convert screenshot-frame coordinates [0, w-1] to exact clamped physical desktop pixels."""
        if self.width <= 1:
            sx = self.origin_x
        else:
            sx = self.origin_x + int(round(fx * (self.phys_width - 1) / (self.width - 1)))
        if self.height <= 1:
            sy = self.origin_y
        else:
            sy = self.origin_y + int(round(fy * (self.phys_height - 1) / (self.height - 1)))
        sx += int(offset_x)
        sy += int(offset_y)
        sx = max(self.origin_x, min(self.origin_x + max(0, self.phys_width - 1), sx))
        sy = max(self.origin_y, min(self.origin_y + max(0, self.phys_height - 1), sy))
        return sx, sy

    def screen_to_frame(self, sx: float, sy: float) -> tuple[float, float]:
        fx = (sx - self.origin_x) * max(0, self.width - 1) / max(1, self.phys_width - 1)
        fy = (sy - self.origin_y) * max(0, self.height - 1) / max(1, self.phys_height - 1)
        return fx, fy


class ScreenCapturer:
    """Fast, low-RAM screen capturer with reused mss handle (#4), Private Mode & pw-manager blackout."""

    def __init__(self) -> None:
        self._last_thumb = b""
        self._last_sent = 0.0
        self.last_frame: Optional[CapturedFrame] = None
        self.last_grab_ms: float = 0.0
        self._sct_local = None

    def _get_sct(self):
        # Thread-local persistent mss handle cuts ~20-40ms of GDI setup per frame!
        import threading

        if self._sct_local is None:
            self._sct_local = threading.local()
        sct = getattr(self._sct_local, "sct", None)
        if sct is None:
            mss_cls = getattr(mss, "MSS", mss.mss)
            sct = mss_cls()
            self._sct_local.sct = sct
        return sct

    def grab(
        self,
        capture_scope: str = "screen",
        target_app: str = "",
        max_width: int = 1280,
        jpeg_quality: int = 72,
        blackout_pw_mgrs: bool = True,
        force_send: bool = False,
        blocked_apps: Optional[list[str]] = None,
        auto_window_roi: bool = False,
    ) -> Optional[CapturedFrame]:
        now = time.monotonic()
        t0 = now
        wins = list_visible_windows()
        target_hwnd = 0
        target_pid = 0
        target_title = ""
        target_exe = ""

        effective_scope = capture_scope
        if effective_scope == "screen" and auto_window_roi:
            effective_scope = "window_roi"

        if effective_scope == "app" and target_app:
            matched = find_target_windows(target_app)
            if not matched:
                return None
            tw = matched[0]
            l, t, r, b = tw.rect
            origin_x, origin_y = l, t
            phys_w = max(1, r - l)
            phys_h = max(1, b - t)
            target_hwnd = tw.hwnd
            target_pid = tw.pid
            target_title = tw.title
            target_exe = tw.exe
        elif effective_scope == "window_roi":
            vx, vy, vw, vh = virtual_screen_rect()
            fg = frontmost_window()
            if fg is not None and fg.hwnd:
                mx, my, mw, mh = monitor_rect_for_window(fg.hwnd)
                origin_x, origin_y, phys_w, phys_h = mx, my, mw, mh
                l, t, r, b = fg.rect
                # Clamp against full virtual desktop so Monitor 2 (including negative X/Y) works!
                cl = max(vx, l)
                ct = max(vy, t)
                cr = min(vx + vw, r)
                cb = min(vy + vh, b)
                rw, rh = cr - cl, cb - ct
                if rw >= 320 and rh >= 240 and (rw * rh) < int(mw * mh * 0.75):
                    origin_x, origin_y, phys_w, phys_h = cl, ct, rw, rh
                    target_hwnd = fg.hwnd
                    target_pid = fg.pid
                    target_title = fg.title
                    target_exe = fg.exe
            else:
                origin_x, origin_y, phys_w, phys_h = primary_screen_rect()
        elif effective_scope == "virtual":
            origin_x, origin_y, phys_w, phys_h = virtual_screen_rect()
        else:
            origin_x, origin_y, phys_w, phys_h = primary_screen_rect()

        try:
            sct = self._get_sct()
            mon = {"left": origin_x, "top": origin_y, "width": phys_w, "height": phys_h}
            raw = sct.grab(mon)
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        except Exception:
            try:
                self._sct_local.sct = None  # reset stale handle on display change
            except Exception:
                pass
            return None
        self.last_grab_ms = round((time.monotonic() - t0) * 1000.0, 1)

        # Black out visible password managers & user-configured hands-off apps before ANY compression or upload
        bo_count = 0
        redact_rects: list[tuple[int, int, int, int]] = []
        if blackout_pw_mgrs:
            redact_rects.extend(password_manager_rects(wins))
        if blocked_apps:
            for w_info in wins:
                if is_window_blocked(w_info.exe, w_info.title, blocked_apps):
                    redact_rects.append(w_info.rect)
        if redact_rects:
            blackout_rects(img, redact_rects, origin_x=origin_x, origin_y=origin_y)
            bo_count = len(redact_rects)

        # Downscale for faster streaming & lower free-tier token usage
        w, h = img.size
        if max_width > 0 and w > max_width:
            new_h = max(1, int(round(h * max_width / w)))
            img = img.resize((max_width, new_h), Image.Resampling.BILINEAR)
            w, h = img.size

        # Perceptual MAD change detection (ignores ticking clock & tiny cursor blinks!)
        thumb = compute_thumb(img, size=(64, 36), mask_clock=(capture_scope != "app"))
        changed = (not self._last_thumb) or (perceptual_diff(self._last_thumb, thumb) >= 1.5)
        # Always send a heartbeat frame every 5s even if unchanged
        if not changed and not force_send and (now - self._last_sent) < 5.0:
            return None

        # Skip expensive single-threaded Pillow optimize=True Huffman pass (~80-130 ms saved per frame!)
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=max(40, min(92, jpeg_quality)), optimize=False)
        jpeg = buf.getvalue()

        self._last_thumb = thumb
        self._last_sent = now
        frame = CapturedFrame(
            jpeg=jpeg,
            width=w,
            height=h,
            origin_x=origin_x,
            origin_y=origin_y,
            phys_width=phys_w,
            phys_height=phys_h,
            captured_ts=now,
            changed=changed,
            target_hwnd=target_hwnd,
            target_pid=target_pid,
            target_title=target_title,
            target_exe=target_exe,
            blacked_out_count=bo_count,
        )
        self.last_frame = frame
        return frame
