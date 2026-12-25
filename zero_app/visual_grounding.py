"""Pixel-level visual grounding helpers for Zero Desktop AI.

Provides:
- Set-of-Mark (SoM) numbered bounding-box overlay drawn onto VLM input frames
- Subtle 0..1000 normalized ruler grid for exact coordinate grounding
- Exact normalized <-> frame <-> physical screen coordinate conversion
- 2-pass 3x zoom-crop generation for pixel-level refinement on unlabeled UI
- Safe Windows drive / folder path parser ("Local Disk D", "D:", "explorer.exe D:\\")
"""

from __future__ import annotations

import os
import re
from io import BytesIO
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw, ImageFont

from .capture import CapturedFrame

_DRIVE_QUERY_RE = re.compile(
    r"^(?:explorer(?:\.exe)?\s+)?(?:(?:my|the)\s+)?"
    r"(?:(?:local\s+)?(?:disk|drive|volume)\s+([a-z])(?:\s*:\s*\\?)?|"
    r"([a-z])\s+(?:drive|disk)|"
    r"([a-z]):\\?)$",
    re.I,
)

_KNOWN_FOLDER_MAP = {
    "downloads": "Downloads",
    "download": "Downloads",
    "documents": "Documents",
    "my documents": "Documents",
    "docs": "Documents",
    "desktop": "Desktop",
    "pictures": "Pictures",
    "photos": "Pictures",
    "videos": "Videos",
    "music": "Music",
}


def parse_drive_or_path(query: str) -> Optional[str]:
    """Resolve drive names ('Local Disk D', 'D:', 'explorer.exe D:\\') or known folders to real paths."""
    raw = (query or "").strip().strip('"').strip("'").rstrip("?.!")
    if not raw:
        return None

    # Handle explicit "explorer.exe <path>" prefix
    stripped = re.sub(r"^explorer(?:\.exe)?\s+", "", raw, flags=re.I).strip().strip('"')

    # Check direct absolute Windows path (e.g. D:\, C:\Users\...)
    if re.match(r"^[a-zA-Z]:(?:\\|/).*$", stripped) or re.match(r"^[a-zA-Z]:$", stripped):
        p = stripped if len(stripped) > 2 else f"{stripped}\\"
        if os.path.exists(p):
            return os.path.normpath(p)
        return None

    m = _DRIVE_QUERY_RE.match(raw)
    if m:
        letter = (m.group(1) or m.group(2) or m.group(3) or "").upper()
        if letter:
            drive = f"{letter}:\\"
            if os.path.exists(drive):
                return drive
        return None

    folder_key = stripped.lower()
    if folder_key in _KNOWN_FOLDER_MAP:
        candidate = Path.home() / _KNOWN_FOLDER_MAP[folder_key]
        if candidate.exists():
            return str(candidate)

    if folder_key in ("this pc", "my computer", "computer"):
        return "shell:MyComputerFolder"

    return None


def norm_to_frame(nx: float, ny: float, frame_w: int, frame_h: int) -> tuple[float, float]:
    """Convert normalized [0..1000] coordinates to exact clamped frame pixel coordinates."""
    fw = max(1, int(frame_w))
    fh = max(1, int(frame_h))
    cnx = max(0.0, min(1000.0, float(nx)))
    cny = max(0.0, min(1000.0, float(ny)))
    fx = cnx * (fw - 1) / 1000.0
    fy = cny * (fh - 1) / 1000.0
    return fx, fy


def crop_norm_to_frame(
    nx: float,
    ny: float,
    crop_box: tuple[int, int, int, int],
    frame_w: int,
    frame_h: int,
) -> tuple[float, float]:
    """Map normalized [0..1000] coords inside a zoom crop back to exact frame pixels."""
    x1, y1, x2, y2 = crop_box
    cw = max(1, x2 - x1)
    ch = max(1, y2 - y1)
    cnx = max(0.0, min(1000.0, float(nx)))
    cny = max(0.0, min(1000.0, float(ny)))
    fx = x1 + cnx * (cw - 1) / 1000.0
    fy = y1 + cny * (ch - 1) / 1000.0
    fx = max(0.0, min(float(max(1, frame_w) - 1), fx))
    fy = max(0.0, min(float(max(1, frame_h) - 1), fy))
    return fx, fy


def _load_small_font(size: int = 11) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for name in ("consola.ttf", "segoeui.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def annotate_frame_for_vlm(
    frame: CapturedFrame,
    elements: list[dict[str, Any]],
    draw_som: bool = True,
    draw_grid: bool = True,
    max_som_boxes: int = 80,
    jpeg_quality: int = 78,
) -> bytes:
    """Return a copy of frame.jpeg annotated with a 0..1000 ruler grid and Set-of-Mark #N tags."""
    img = Image.open(BytesIO(frame.jpeg)).convert("RGBA")
    w, h = img.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay, "RGBA")
    font_grid = _load_small_font(10)
    font_tag = _load_small_font(11)

    if draw_grid:
        for step in range(100, 1000, 100):
            gx = int(round(step * (w - 1) / 1000.0))
            gy = int(round(step * (h - 1) / 1000.0))
            major = step in (200, 500, 800)
            line_col = (56, 189, 248, 52 if major else 28)
            draw.line([(gx, 0), (gx, h)], fill=line_col, width=1)
            draw.line([(0, gy), (w, gy)], fill=line_col, width=1)
            # Ruler badges on top and left edges
            lbl = str(step)
            draw.rectangle([gx - 12, 0, gx + 12, 13], fill=(11, 17, 16, 185))
            draw.text((gx - 10, 1), lbl, font=font_grid, fill=(210, 245, 106, 235))
            draw.rectangle([0, gy - 7, 24, gy + 7], fill=(11, 17, 16, 185))
            draw.text((2, gy - 6), lbl, font=font_grid, fill=(210, 245, 106, 235))

    if draw_som and elements:
        palette = [
            (210, 245, 106, 215),  # lime
            (56, 189, 248, 215),   # cyan
            (251, 191, 36, 215),   # amber
            (52, 211, 153, 215),   # emerald
        ]
        drawn = 0
        used_tags: list[tuple[int, int, int, int]] = []
        for el in elements:
            if drawn >= max_som_boxes:
                break
            ex = int(el.get("x", 0))
            ey = int(el.get("y", 0))
            ew = int(el.get("w", 0))
            eh = int(el.get("h", 0))
            if ew < 10 or eh < 10 or ex >= w or ey >= h or ex + ew <= 0 or ey + eh <= 0:
                continue
            # Skip full-screen container boxes that clutter the frame
            if ew > w * 0.92 and eh > h * 0.92:
                continue
            n = el.get("n", 0)
            col = palette[int(n) % len(palette)]
            x1 = max(0, ex)
            y1 = max(0, ey)
            x2 = min(w - 1, ex + ew)
            y2 = min(h - 1, ey + eh)
            draw.rectangle([x1, y1, x2, y2], outline=col, width=2)
            tag = f"#{n}"
            tw = len(tag) * 7 + 6
            th = 14
            tx = x1
            ty = max(0, y1 - th) if y1 >= th else y1
            # Nudge tag box right/down slightly if overlapping a previous tag pill
            for _ in range(3):
                cand = (tx, ty, min(w - 1, tx + tw), min(h - 1, ty + th))
                hit = any(not (cand[2] < u[0] or cand[0] > u[2] or cand[3] < u[1] or cand[1] > u[3]) for u in used_tags)
                if not hit:
                    break
                tx = min(max(0, w - tw - 1), tx + tw + 2)
            tag_rect = (tx, ty, min(w - 1, tx + tw), min(h - 1, ty + th))
            used_tags.append(tag_rect)
            draw.rectangle(list(tag_rect), fill=(11, 17, 16, 230))
            draw.text((tx + 3, ty + 1), tag, font=font_tag, fill=col)
            drawn += 1

    out_img = Image.alpha_composite(img, overlay).convert("RGB")
    buf = BytesIO()
    out_img.save(buf, format="JPEG", quality=jpeg_quality, optimize=False)
    return buf.getvalue()


def make_zoom_crop(
    frame: CapturedFrame,
    fx: float,
    fy: float,
    radius_px: int = 115,
    scale: int = 3,
    jpeg_quality: int = 85,
) -> tuple[bytes, tuple[int, int, int, int]]:
    """Crop tightly around (fx, fy), upscale cleanly, and draw a 0..1000 precision crosshair grid."""
    img = Image.open(BytesIO(frame.jpeg)).convert("RGBA")
    w, h = img.size
    cx = int(round(max(0, min(w - 1, fx))))
    cy = int(round(max(0, min(h - 1, fy))))
    x1 = max(0, cx - radius_px)
    y1 = max(0, cy - radius_px)
    x2 = min(w, cx + radius_px)
    y2 = min(h, cy + radius_px)
    if x2 - x1 < 40:
        x2 = min(w, x1 + 40)
    if y2 - y1 < 40:
        y2 = min(h, y1 + 40)

    crop = img.crop((x1, y1, x2, y2))
    zw = max(1, (x2 - x1) * scale)
    zh = max(1, (y2 - y1) * scale)
    zoomed = crop.resize((zw, zh), Image.Resampling.LANCZOS)

    overlay = Image.new("RGBA", (zw, zh), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay, "RGBA")
    font_grid = _load_small_font(12)

    for step in range(100, 1000, 100):
        gx = int(round(step * (zw - 1) / 1000.0))
        gy = int(round(step * (zh - 1) / 1000.0))
        col = (210, 245, 106, 95 if step == 500 else 42)
        draw.line([(gx, 0), (gx, zh)], fill=col, width=1)
        draw.line([(0, gy), (zw, gy)], fill=col, width=1)
        if step % 200 == 0 or step == 500:
            lbl = str(step)
            draw.rectangle([gx - 14, 0, gx + 14, 15], fill=(11, 17, 16, 200))
            draw.text((gx - 11, 1), lbl, font=font_grid, fill=(210, 245, 106, 245))
            draw.rectangle([0, gy - 8, 28, gy + 8], fill=(11, 17, 16, 200))
            draw.text((2, gy - 7), lbl, font=font_grid, fill=(210, 245, 106, 245))

    # Mark initial guess with a small red/amber ring
    ox = int(round((cx - x1) * scale))
    oy = int(round((cy - y1) * scale))
    draw.ellipse([ox - 8, oy - 8, ox + 8, oy + 8], outline=(245, 166, 35, 220), width=2)

    out_img = Image.alpha_composite(zoomed, overlay).convert("RGB")
    buf = BytesIO()
    out_img.save(buf, format="JPEG", quality=jpeg_quality, optimize=False)
    return buf.getvalue(), (x1, y1, x2, y2)
