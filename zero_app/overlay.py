"""Transparent click-through 60fps overlay: animated Zero companion cursor,
Guide mode ink (box, highlight, circle, ellipse, arrow, line, step, label, card, answer),
Private Mode target border, and Dry-Run Ghost Click preview."""

from __future__ import annotations

import math
import time
from typing import Any, Optional

from PySide6.QtCore import QPointF, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QGuiApplication, QLinearGradient, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

from .win_platform import exclude_from_capture, make_window_click_through, virtual_screen_rect

STATE_COLORS = {
    "idle": QColor("#38BDF8"),
    "listening": QColor("#34D399"),
    "thinking": QColor("#818CF8"),
    "working": QColor("#38BDF8"),
    "waiting": QColor("#F5A623"),
    "paused": QColor("#F5A623"),
    "done": QColor("#34D399"),
    "error": QColor("#F43F5E"),
}


class CompanionOverlay(QWidget):
    """Full-screen transparent click-through overlay canvas."""

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self.fit_primary_screen()

        # Companion state
        self.show_companion = True
        self.state = "idle"
        self.active_mode = "dry-run"
        self.notice_text = ""
        self.notice_until = 0.0
        self.audio_level = 0.0

        # Smooth spring physics position (in widget coords)
        self._cx = 220.0
        self._cy = 180.0
        self._tx = 220.0
        self._ty = 180.0
        self._trail: list[tuple[float, float, float]] = []  # x, y, timestamp
        self._is_ghost = False
        self.pointer_offset_x = 0
        self.pointer_offset_y = 0

        # Guide drawings & answer card
        self._drawings: list[dict[str, Any]] = []
        self._live_indicator: str = ""  # "" | "LIVE" | "LIVE PAUSED" (live feed)
        self._answer_card: Optional[dict[str, Any]] = None
        self._private_rect: Optional[tuple[int, int, int, int]] = None

        self._anim_phase = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(16)  # ~60 FPS
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def fit_primary_screen(self) -> None:
        """Span all connected monitors accurately even with mixed per-monitor DPI scaling."""
        screens = QGuiApplication.screens()
        if screens:
            total = QRect()
            self._screen_maps: list[tuple[tuple[int, int, int, int], QRect, float]] = []
            for s in screens:
                g = s.geometry()
                dpr = max(1.0, float(s.devicePixelRatio()))
                phys = (
                    int(round(g.x() * dpr)),
                    int(round(g.y() * dpr)),
                    int(round((g.x() + g.width()) * dpr)),
                    int(round((g.y() + g.height()) * dpr)),
                )
                self._screen_maps.append((phys, g, dpr))
                total = total.united(g)
            self._dpr = max(1.0, float(self.screen().devicePixelRatio() if self.screen() else 1.0))
            self._ox = float(total.x())
            self._oy = float(total.y())
            self.setGeometry(total)
            return
        x, y, w, h = virtual_screen_rect()
        self._screen_maps = []
        self._dpr = 1.0
        self._ox = float(x)
        self._oy = float(y)
        self.setGeometry(x, y, w, h)

    def _to_logical(self, sx: float, sy: float) -> tuple[float, float]:
        """Convert physical desktop pixels to overlay-local Qt logical coordinates across mixed DPI."""
        for (px1, py1, px2, py2), lgeo, dpr in getattr(self, "_screen_maps", ()):
            if px1 <= sx <= px2 and py1 <= sy <= py2:
                lx = lgeo.x() + (sx - px1) / dpr
                ly = lgeo.y() + (sy - py1) / dpr
                return lx - self._ox, ly - self._oy
        return (sx / self._dpr) - self._ox, (sy / self._dpr) - self._oy

    def show_guide_path(self, steps: list[dict[str, Any]], ttl_ms: int = 12000) -> None:
        """Draw a chained multi-step visual Guide path: 1 -> 2 -> 3 (#5)."""
        self.handle_overlay_event({"kind": "clear"})
        prev_pt: Optional[tuple[float, float]] = None
        for idx, st in enumerate(steps, 1):
            cx, cy = float(st["cx"]), float(st["cy"])
            label = str(st.get("label", f"Step {idx}"))
            color = "#34C77B" if idx == 1 else "#5B8CFF"
            if "rect" in st:
                self.handle_overlay_event({
                    "kind": "highlight",
                    "rect": st["rect"],
                    "label": label,
                    "color": color,
                    "ttl_ms": ttl_ms,
                })
            if prev_pt is not None:
                self.handle_overlay_event({
                    "kind": "arrow",
                    "x1": prev_pt[0], "y1": prev_pt[1],
                    "x2": cx, "y2": cy - 8,
                    "label": f"Then step {idx}",
                    "color": "#5B8CFF",
                    "ttl_ms": ttl_ms,
                })
            self.handle_overlay_event({
                "kind": "step",
                "num": idx,
                "x": cx, "y": max(24.0, cy - 36.0),
                "label": label,
                "color": color,
                "ttl_ms": ttl_ms,
            })
            prev_pt = (cx, cy)
        if steps:
            self.handle_overlay_event({
                "kind": "move_companion",
                "x": steps[0]["cx"],
                "y": steps[0]["cy"],
                "label": str(steps[0].get("label", "Start here")),
                "ghost": False,
            })

    def set_live_indicator(self, text: str = "") -> None:
        """Persistent on-screen LIVE badge while the desktop feed is streaming.

        Deliberately has no TTL: it stays until explicitly cleared, so the
        user can always see when their screen is being shared with a model.
        """
        self._live_indicator = (text or "").strip()[:24]
        self._sync_visibility()
        self.update()

    @property
    def live_indicator(self) -> str:
        return self._live_indicator

    def show_guide_step(
        self, *, cx: float, cy: float, label: str,
        rect: Optional[tuple[float, float, float, float]] = None,
        step_num: int = 1, total: int = 1, ttl_ms: int = 20000,
    ) -> None:
        """Guide mode: point/circle one target WITHOUT clicking (walkthrough)."""
        self.handle_overlay_event({"kind": "clear"})
        if rect:
            self.handle_overlay_event({
                "kind": "highlight", "rect": rect, "label": label,
                "color": "#34C77B", "ttl_ms": ttl_ms,
            })
        self.handle_overlay_event({
            "kind": "circle", "x": cx, "y": cy, "r": 34,
            "label": label, "color": "#34C77B", "ttl_ms": ttl_ms,
        })
        self.handle_overlay_event({
            "kind": "step", "num": step_num,
            "x": cx, "y": max(24.0, cy - 52.0),
            "label": f"Step {step_num} of {total}" if total > 1 else label,
            "color": "#34C77B", "ttl_ms": ttl_ms,
        })
        self.handle_overlay_event({
            "kind": "move_companion", "x": cx, "y": cy,
            "label": label, "ghost": True,
        })

    def showEvent(self, event) -> None:
        super().showEvent(event)
        try:
            self.fit_primary_screen()
            hwnd = int(self.winId())
            make_window_click_through(hwnd)
            exclude_from_capture(hwnd)
        except Exception:
            pass

    def _sync_visibility(self) -> None:
        """Only keep the full-screen overlay mapped when there is actually something to show."""
        active = bool(
            self._live_indicator
            or self._drawings
            or self._trail
            or self._answer_card
            or self.notice_text
            or self._private_rect
            or (self.show_companion and (self.state != "idle" or self.active_mode == "drive"))
        )
        if active and not self.isVisible():
            self.show()
            try:
                make_window_click_through(int(self.winId()))
            except Exception:
                pass
        elif not active and self.isVisible():
            self.hide()

    def set_mode_badge(self, mode: str) -> None:
        self.active_mode = (mode or "dry-run").lower()
        mode_labels = {
            "dry-run": "Dry-run",
            "background": "Background",
            "drive": "Drive",
            "guide": "Guide",
        }
        self.notice_text = mode_labels.get(self.active_mode, self.active_mode)
        self.notice_until = time.monotonic() + 1.8
        self._sync_visibility()
        self.update()

    def set_state(self, state: str, notice: str = "", ttl_s: float = 3.5) -> None:
        self.state = (state or "idle").lower()
        if notice:
            self.notice_text = notice[:80]
            self.notice_until = time.monotonic() + ttl_s
        elif self.state == "idle":
            self.notice_text = ""
        self._sync_visibility()
        self.update()

    def set_audio_level(self, level: float) -> None:
        self.audio_level = max(0.0, min(1.0, float(level)))

    def set_private_rect(self, rect: Optional[tuple[int, int, int, int]]) -> None:
        self._private_rect = rect
        self._sync_visibility()
        self.update()

    def handle_overlay_event(self, evt: dict[str, Any]) -> None:
        kind = evt.get("kind", "")
        now = time.monotonic()
        ttl_s = max(0.8, min(30.0, float(evt.get("ttl_ms", 4000)) / 1000.0))

        if kind == "clear":
            self._drawings.clear()
            self._answer_card = None
            self._sync_visibility()
            self.update()
            return

        if kind == "move_companion":
            lx, ly = self._to_logical(float(evt["x"]), float(evt["y"]))
            self._tx, self._ty = lx, ly
            self._is_ghost = bool(evt.get("ghost", False))
            # Avoid stacking a companion caption when drawings already label the target
            if evt.get("label") and not self._drawings:
                self.notice_text = str(evt["label"])[:36]
                self.notice_until = now + 2.0
            self._sync_visibility()
            self.update()
            return

        if kind == "ghost_click":
            lx, ly = self._to_logical(float(evt["x"]), float(evt["y"]))
            self._tx, self._ty = lx, ly
            self._is_ghost = True
            self.notice_text = f"Dry-run: {str(evt.get('label', ''))[:50]}"
            self.notice_until = now + 3.5
            self._drawings.append({
                "kind": "pulse",
                "x": lx, "y": ly,
                "label": str(evt.get("label", ""))[:44],
                "color": "#5B8CFF",
                "born": now,
                "expires": now + 3.2,
                "ghost": True,
            })
            self._sync_visibility()
            self.update()
            return

        if kind == "answer":
            self._answer_card = {
                "text": str(evt.get("label", ""))[:600],
                "expires": now + max(8.0, ttl_s),
            }
            self._sync_visibility()
            self.update()
            return

        # Convert physical coordinates for drawing primitives
        item = dict(evt)
        item["born"] = now
        item["expires"] = now + ttl_s
        if "rect" in item:
            l, t, r, b = item["rect"]
            x1, y1 = self._to_logical(l, t)
            x2, y2 = self._to_logical(r, b)
            item["rect"] = (x1, y1, x2, y2)
        if "x" in item and "y" in item:
            item["x"], item["y"] = self._to_logical(float(item["x"]), float(item["y"]))
        if "r" in item:
            item["r"] = float(item["r"]) / self._dpr
        if "x1" in item and "y1" in item and "x2" in item and "y2" in item:
            item["x1"], item["y1"] = self._to_logical(float(item["x1"]), float(item["y1"]))
            item["x2"], item["y2"] = self._to_logical(float(item["x2"]), float(item["y2"]))
        self._drawings.append(item)
        if len(self._drawings) > 24:
            self._drawings = self._drawings[-24:]
        self._sync_visibility()
        self.update()

    def _tick(self) -> None:
        now = time.monotonic()
        self._anim_phase += 0.08
        # Smooth interpolation toward target, snapping cleanly to exact hotspot
        dx = self._tx - self._cx
        dy = self._ty - self._cy
        if abs(dx) > 0.8 or abs(dy) > 0.8:
            self._cx += dx * 0.28
            self._cy += dy * 0.28
            self._trail.append((self._cx, self._cy, now))
        elif dx != 0.0 or dy != 0.0:
            self._cx = self._tx
            self._cy = self._ty
        self._trail = [(x, y, ts) for x, y, ts in self._trail if now - ts < 0.35]
        self._drawings = [d for d in self._drawings if d["expires"] > now]
        if self._answer_card and self._answer_card["expires"] <= now:
            self._answer_card = None
        if self.notice_text and now > self.notice_until:
            self.notice_text = ""

        needs_repaint = (
            bool(self._live_indicator)
            or bool(self._drawings)
            or bool(self._trail)
            or bool(self._answer_card)
            or bool(self.notice_text)
            or bool(self._private_rect)
            or (self.show_companion and (self.state != "idle" or self.active_mode == "drive"))
        )
        if needs_repaint:
            self.update()
        else:
            self._sync_visibility()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        now = time.monotonic()

        # Private Mode subtle green border around target app
        if self._private_rect:
            l, t, r, b = self._private_rect
            x1, y1 = self._to_logical(l, t)
            x2, y2 = self._to_logical(r, b)
            pen = QPen(QColor(52, 199, 123, 180), 2.5)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(QRectF(x1, y1, x2 - x1, y2 - y1), 8, 8)
            self._draw_badge(p, x1 + 8, max(8, y1 - 24), "PRIVATE CAPTURE", QColor("#34C77B"))

        # Guide mode ink drawings & ghost pulses
        for d in self._drawings:
            age = now - d["born"]
            rem = max(0.0, d["expires"] - now)
            alpha = int(255 * min(1.0, age / 0.15) * min(1.0, rem / 0.5))
            col = QColor(str(d.get("color", "#4F8CFF")))
            if not col.isValid():
                col = QColor("#4F8CFF")
            col.setAlpha(alpha)
            kind = d.get("kind", "")

            if kind in ("highlight", "box"):
                x1, y1, x2, y2 = d["rect"]
                fill = QColor(col)
                fill.setAlpha(int(alpha * 0.14))
                p.setBrush(fill)
                p.setPen(QPen(col, 2.5))
                p.drawRoundedRect(QRectF(x1, y1, x2 - x1, y2 - y1), 8, 8)
                if d.get("label"):
                    self._draw_badge(p, x1, max(8, y1 - 26), str(d["label"]), col)
            elif kind == "ellipse":
                x1, y1, x2, y2 = d["rect"]
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(col, 2.8))
                p.drawEllipse(QRectF(x1, y1, x2 - x1, y2 - y1))
            elif kind == "circle":
                cx, cy, r = d["x"], d["y"], max(10.0, d["r"])
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(col, 3.0))
                p.drawEllipse(QPointF(cx, cy), r, r)
                if d.get("label"):
                    self._draw_badge(p, cx - 20, max(8, cy - r - 28), str(d["label"]), col)
            elif kind == "pulse":
                cx, cy = d["x"], d["y"]
                prog = (age * 1.4) % 1.0
                r = 12.0 + prog * 28.0
                ring = QColor(col)
                ring.setAlpha(int(alpha * (1.0 - prog)))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(ring, 2.5))
                p.drawEllipse(QPointF(cx, cy), r, r)
                dot = QColor(col)
                dot.setAlpha(alpha)
                p.setBrush(dot)
                p.setPen(QPen(QColor(255, 255, 255, alpha), 1.5))
                p.drawEllipse(QPointF(cx, cy), 6.0, 6.0)
                if d.get("label"):
                    self._draw_badge(p, cx + 14, cy - 12, str(d["label"]), col)
            elif kind == "reticle":
                cx, cy = d["x"], d["y"]
                arm = 16.0
                p.setPen(QPen(col, 2.0))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(QPointF(cx, cy), 10.0, 10.0)
                p.drawLine(QPointF(cx - arm, cy), QPointF(cx - 5.0, cy))
                p.drawLine(QPointF(cx + 5.0, cy), QPointF(cx + arm, cy))
                p.drawLine(QPointF(cx, cy - arm), QPointF(cx, cy - 5.0))
                p.drawLine(QPointF(cx, cy + 5.0), QPointF(cx, cy + arm))
                dot = QColor(col)
                dot.setAlpha(alpha)
                p.setBrush(dot)
                p.setPen(QPen(QColor(255, 255, 255, alpha), 1.0))
                p.drawEllipse(QPointF(cx, cy), 2.5, 2.5)
                if d.get("label"):
                    self._draw_badge(p, cx + 20, cy - 12, str(d["label"]), col)
            elif kind in ("arrow", "line"):
                x1, y1, x2, y2 = d["x1"], d["y1"], d["x2"], d["y2"]
                if kind == "arrow":
                    # Smooth glowing curved Bezier arrow straight to the target!
                    mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
                    dist = math.hypot(x2 - x1, y2 - y1)
                    curve = min(90.0, dist * 0.18)
                    ang = math.atan2(y2 - y1, x2 - x1)
                    ctrl_x = mx - math.sin(ang) * curve
                    ctrl_y = my + math.cos(ang) * curve
                    glow = QColor(col)
                    glow.setAlpha(int(alpha * 0.32))
                    path = QPainterPath(QPointF(x1, y1))
                    path.quadTo(QPointF(ctrl_x, ctrl_y), QPointF(x2, y2))
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.setPen(QPen(glow, 9.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                    p.drawPath(path)
                    p.setPen(QPen(col, 3.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                    p.drawPath(path)
                    # Arrowhead tangent to the curve end
                    end_ang = math.atan2(y2 - ctrl_y, x2 - ctrl_x)
                    head = 16.0
                    p1 = QPointF(x2 - head * math.cos(end_ang - 0.48), y2 - head * math.sin(end_ang - 0.48))
                    p2 = QPointF(x2 - head * math.cos(end_ang + 0.48), y2 - head * math.sin(end_ang + 0.48))
                    p.setBrush(col)
                    p.setPen(QPen(QColor(255, 255, 255, alpha), 1.4))
                    p.drawPolygon(QPolygonF([QPointF(x2, y2), p1, p2]))
                    if d.get("label"):
                        self._draw_badge(p, ctrl_x - 30, ctrl_y - 24, str(d["label"]), col)
                else:
                    p.setPen(QPen(col, 3.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                    p.drawLine(QPointF(x1, y1), QPointF(x2, y2))
                    if d.get("label"):
                        self._draw_badge(p, (x1 + x2) / 2, (y1 + y2) / 2 - 22, str(d["label"]), col)
            elif kind == "step":
                cx, cy = d["x"], d["y"]
                p.setBrush(col)
                p.setPen(QPen(QColor(255, 255, 255, alpha), 2))
                p.drawEllipse(QPointF(cx, cy), 14, 14)
                p.setPen(QColor(255, 255, 255, alpha))
                p.setFont(QFont("Segoe UI", 10, QFont.Weight.Bold))
                p.drawText(QRectF(cx - 14, cy - 14, 28, 28), Qt.AlignmentFlag.AlignCenter, str(d.get("num", 1)))
                if d.get("label"):
                    self._draw_badge(p, cx + 18, cy - 11, str(d["label"]), col)
            elif kind in ("label", "card", "text"):
                self._draw_badge(p, d["x"], d["y"], str(d.get("label", "")), col, big=(kind == "card"))

        # Motion trail for flying companion
        if len(self._trail) > 1:
            base = STATE_COLORS.get(self.state, QColor("#5B8CFF"))
            for i in range(1, len(self._trail)):
                x1, y1, ts = self._trail[i - 1]
                x2, y2, _ = self._trail[i]
                frac = max(0.0, 1.0 - (now - ts) / 0.35)
                tc = QColor(base)
                tc.setAlpha(int(120 * frac))
                p.setPen(QPen(tc, max(1.0, 4.0 * frac), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(QPointF(x1, y1), QPointF(x2, y2))

        # Companion cursor orb & state ring
        if self.show_companion and (self.state != "idle" or self.notice_text or self._trail or self.active_mode == "drive"):
            self._draw_companion(p)

        # Persistent LIVE feed badge (top-center, pulsing dot)
        if self._live_indicator:
            paused = "PAUSED" in self._live_indicator
            col = QColor("#F5A623") if paused else QColor("#E13C55")
            label = f"● {self._live_indicator}"
            self._draw_badge(p, self.width() / 2 - 52, 10, label, col, big=True)

        # Floating Guide answer card (top-center)
        if self._answer_card:
            self._draw_answer_card(p, self._answer_card["text"])

        p.end()

    def _draw_companion(self, p: QPainter) -> None:
        """OpenAI Skydive-inspired precision glowing cursor: luminous soft halo,
        crisp sleek rounded white pointer with dark edge, and subtle concentric ring."""
        from PySide6.QtGui import QRadialGradient

        col = STATE_COLORS.get(self.state, QColor("#38BDF8"))
        cx, cy = self._cx, self._cy

        # Soft radial halo behind cursor (Skydive signature luminous aura)
        halo_r = 26.0 + (self.audio_level * 22.0 if self.state == "listening" else math.sin(self._anim_phase * 1.4) * 3.0)
        grad = QRadialGradient(QPointF(cx + 6, cy + 8), halo_r)
        c_inner = QColor(col)
        c_inner.setAlpha(95 if self.state != "idle" else 55)
        c_outer = QColor(col)
        c_outer.setAlpha(0)
        grad.setColorAt(0.0, c_inner)
        grad.setColorAt(1.0, c_outer)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(grad)
        p.drawEllipse(QPointF(cx + 6, cy + 8), halo_r, halo_r)

        # Precision concentric ring centered squarely on cursor tip (hotspot)
        if self.state == "listening":
            r = 16.0 + self.audio_level * 20.0 + math.sin(self._anim_phase * 2.2) * 3.0
            ring = QColor(col)
            ring.setAlpha(165)
            p.setPen(QPen(ring, 2.0))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QPointF(cx, cy), r, r)
        elif self.state in ("thinking", "working"):
            r = 13.0 + math.sin(self._anim_phase * 2.0) * 3.5
            ring = QColor(col)
            ring.setAlpha(140)
            p.setPen(QPen(ring, 1.8))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QPointF(cx, cy), r, r)

        # Crisp sleek Skydive-style precision arrow (rounded smooth path, white core + accent hairline)
        arrow = QPainterPath()
        arrow.moveTo(cx, cy)
        arrow.lineTo(cx + 15.5, cy + 8.6)
        arrow.quadTo(cx + 16.6, cy + 9.4, cx + 15.2, cy + 10.1)
        arrow.lineTo(cx + 8.4, cy + 12.2)
        arrow.lineTo(cx + 5.8, cy + 19.0)
        arrow.quadTo(cx + 5.0, cy + 20.4, cx + 4.1, cy + 19.0)
        arrow.lineTo(cx - 0.3, cy + 1.1)
        arrow.quadTo(cx - 0.5, cy - 0.3, cx, cy)
        arrow.closeSubpath()

        # Subtle drop shadow
        p.save()
        p.translate(1.4, 2.2)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 120))
        p.drawPath(arrow)
        p.restore()

        # Luminous accent hairline + crisp white core (Skydive precision look!)
        p.setPen(QPen(col, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        fill = QColor(250, 252, 255, 195 if self._is_ghost else 250)
        p.setBrush(fill)
        p.drawPath(arrow)

        # Clean minimal cursor: NEVER stack a duplicate caption next to active drawing labels!
        has_drawing_labels = any(bool(d.get("label")) for d in self._drawings)
        label = ""
        if not has_drawing_labels and self.notice_text and self.state != "idle":
            label = self.notice_text[:34]
        if label:
            self._draw_badge(p, cx + 22, cy + 4, label, col)

    def _draw_badge(self, p: QPainter, x: float, y: float, text: str, accent: QColor, big: bool = False) -> None:
        if not text:
            return
        font = QFont("Segoe UI", 10 if big else 9, QFont.Weight.DemiBold)
        p.setFont(font)
        fm = p.fontMetrics()
        max_w = 340 if big else 260
        rect_text = fm.boundingRect(0, 0, max_w, 400, Qt.TextFlag.TextWordWrap, text)
        pad_x, pad_y = (12, 8) if big else (8, 4)
        bw = rect_text.width() + pad_x * 2
        bh = rect_text.height() + pad_y * 2
        x = max(8.0, min(self.width() - bw - 8.0, x))
        y = max(8.0, min(self.height() - bh - 8.0, y))
        bg = QColor(17, 19, 24, 225)
        p.setBrush(bg)
        p.setPen(QPen(accent, 1.3))
        p.drawRoundedRect(QRectF(x, y, bw, bh), 8, 8)
        p.setPen(QColor("#F2F4F8"))
        p.drawText(QRectF(x + pad_x, y + pad_y, rect_text.width() + 4, rect_text.height() + 4),
                   Qt.TextFlag.TextWordWrap, text)

    def _draw_answer_card(self, p: QPainter, text: str) -> None:
        font = QFont("Segoe UI", 10)
        p.setFont(font)
        fm = p.fontMetrics()
        card_w = min(560, self.width() - 48)
        rect_text = fm.boundingRect(0, 0, card_w - 32, 320, Qt.TextFlag.TextWordWrap, text)
        card_h = rect_text.height() + 46
        x = (self.width() - card_w) / 2
        y = 26
        bg = QColor(17, 19, 24, 238)
        p.setBrush(bg)
        p.setPen(QPen(QColor("#38BDF8"), 1.6))
        p.drawRoundedRect(QRectF(x, y, card_w, card_h), 14, 14)
        p.setPen(QColor("#38BDF8"))
        p.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        p.drawText(QRectF(x + 16, y + 10, card_w - 32, 18), Qt.AlignmentFlag.AlignLeft, "ZERO GUIDE")
        p.setPen(QColor("#F2F4F8"))
        p.setFont(font)
        p.drawText(QRectF(x + 16, y + 30, card_w - 32, rect_text.height() + 10),
                   Qt.TextFlag.TextWordWrap, text)
