"""Pure-Pillow visual icon/template matcher & unlabeled icon-button saliency detector.

Zero extra dependencies (no OpenCV or NumPy required).
Gives Zero eyes on unlabeled icon-only buttons (close, gear, search, plus, menu, back,
forward, refresh, play, pause, check, minus) inside custom toolbars, Electron apps,
and canvas UIs where UIA and OCR return nothing.
"""

from __future__ import annotations

import math
from io import BytesIO
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw, ImageOps

from .capture import CapturedFrame
from .config import CONFIG_DIR

TEMPLATES_DIR = CONFIG_DIR / "templates"


def _gray_vec(img: Image.Image, size: tuple[int, int] = (16, 16)) -> list[float]:
    g = img.convert("L").resize(size, Image.Resampling.BILINEAR)
    raw = list(g.tobytes())
    mean = sum(raw) / float(max(1, len(raw)))
    centered = [float(v) - mean for v in raw]
    norm = math.sqrt(sum(c * c for c in centered))
    if norm < 1e-6:
        return [0.0] * len(centered)
    return [c / norm for c in centered]


def _ncc(a: list[float], b: list[float]) -> float:
    """Normalized cross-correlation in [-1, 1] between two unit-norm centered vectors."""
    if not a or len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


def _make_builtin_glyphs(size: int = 24) -> dict[str, Image.Image]:
    """Generate crisp canonical binary glyphs for common unlabeled icon buttons."""
    glyphs: dict[str, Image.Image] = {}
    w = max(2, size // 10)
    m = size // 5

    def _canvas() -> tuple[Image.Image, ImageDraw.ImageDraw]:
        im = Image.new("L", (size, size), 0)
        return im, ImageDraw.Draw(im)

    # close (X)
    im, d = _canvas()
    d.line([(m, m), (size - m, size - m)], fill=255, width=w)
    d.line([(size - m, m), (m, size - m)], fill=255, width=w)
    glyphs["close"] = im

    # plus (+)
    im, d = _canvas()
    mid = size // 2
    d.line([(mid, m), (mid, size - m)], fill=255, width=w)
    d.line([(m, mid), (size - m, mid)], fill=255, width=w)
    glyphs["plus"] = im

    # minus (-)
    im, d = _canvas()
    d.line([(m, mid), (size - m, mid)], fill=255, width=w)
    glyphs["minus"] = im

    # menu (hamburger)
    im, d = _canvas()
    for yy in (m + 2, mid, size - m - 2):
        d.line([(m, yy), (size - m, yy)], fill=255, width=w)
    glyphs["menu"] = im

    # search (magnifier)
    im, d = _canvas()
    d.ellipse([m, m, size - m - 5, size - m - 5], outline=255, width=w)
    d.line([(size - m - 6, size - m - 6), (size - m + 1, size - m + 1)], fill=255, width=w)
    glyphs["search"] = im

    # back (<)
    im, d = _canvas()
    d.line([(size - m - 2, m), (m + 2, mid)], fill=255, width=w)
    d.line([(m + 2, mid), (size - m - 2, size - m)], fill=255, width=w)
    glyphs["back"] = im

    # forward (>)
    im, d = _canvas()
    d.line([(m + 2, m), (size - m - 2, mid)], fill=255, width=w)
    d.line([(size - m - 2, mid), (m + 2, size - m)], fill=255, width=w)
    glyphs["forward"] = im

    # check (checkmark)
    im, d = _canvas()
    d.line([(m, mid + 1), (mid - 1, size - m - 1)], fill=255, width=w)
    d.line([(mid - 1, size - m - 1), (size - m + 1, m + 1)], fill=255, width=w)
    glyphs["check"] = im

    # play (triangle)
    im, d = _canvas()
    d.polygon([(m + 2, m), (size - m, mid), (m + 2, size - m)], fill=255)
    glyphs["play"] = im

    # pause (two vertical bars)
    im, d = _canvas()
    d.rectangle([m + 1, m, mid - 2, size - m], fill=255)
    d.rectangle([mid + 2, m, size - m - 1, size - m], fill=255)
    glyphs["pause"] = im

    # settings (gear ring)
    im, d = _canvas()
    d.ellipse([m + 2, m + 2, size - m - 2, size - m - 2], outline=255, width=w + 1)
    d.ellipse([mid - 3, mid - 3, mid + 3, mid + 3], fill=0)
    for ang in range(0, 360, 45):
        rad = math.radians(ang)
        x1 = mid + int(math.cos(rad) * (size * 0.28))
        y1 = mid + int(math.sin(rad) * (size * 0.28))
        x2 = mid + int(math.cos(rad) * (size * 0.42))
        y2 = mid + int(math.sin(rad) * (size * 0.42))
        d.line([(x1, y1), (x2, y2)], fill=255, width=max(2, w))
    glyphs["settings"] = im

    # refresh (open circle arrow)
    im, d = _canvas()
    d.arc([m, m, size - m, size - m], start=35, end=330, fill=255, width=w)
    d.polygon([(size - m, m + 1), (size - m - 6, m + 4), (size - m + 1, m + 7)], fill=255)
    glyphs["refresh"] = im

    return glyphs


_BUILTIN_GLYPHS: dict[str, Image.Image] = _make_builtin_glyphs(24)
_BUILTIN_VECS: dict[str, list[float]] = {k: _gray_vec(v, (16, 16)) for k, v in _BUILTIN_GLYPHS.items()}


def save_template(name: str, crop_img: Image.Image) -> Path:
    """Save a custom app icon template under ~/.zero-ai/templates/<name>.png."""
    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(ch for ch in name.strip().lower() if ch.isalnum() or ch in ("_", "-")) or "icon"
    out = TEMPLATES_DIR / f"{safe}.png"
    crop_img.convert("RGB").save(out, format="PNG")
    return out


def list_templates() -> list[str]:
    names = sorted(_BUILTIN_GLYPHS.keys())
    if TEMPLATES_DIR.exists():
        for p in sorted(TEMPLATES_DIR.glob("*.png")):
            if p.stem not in names:
                names.append(p.stem)
    return names


def classify_icon_crop(crop_img: Image.Image, min_score: float = 0.56) -> tuple[str, float]:
    """Compare a cropped icon patch against canonical glyphs (handles both light & dark themes)."""
    g = crop_img.convert("L")
    v_norm = _gray_vec(g, (16, 16))
    v_inv = _gray_vec(ImageOps.invert(g), (16, 16))
    best_name = ""
    best_score = 0.0
    for name, ref in _BUILTIN_VECS.items():
        sc = max(_ncc(v_norm, ref), _ncc(v_inv, ref))
        if sc > best_score:
            best_score = sc
            best_name = name
    if best_score >= min_score:
        return best_name, round(best_score, 3)
    return "", round(best_score, 3)


def match_icon_template(
    image: Image.Image,
    template: Image.Image,
    threshold: float = 0.72,
    scales: tuple[float, ...] = (0.8, 1.0, 1.25),
    stride: int = 4,
) -> Optional[tuple[tuple[int, int, int, int], float]]:
    """Pure-Pillow two-stage coarse-to-fine template matcher (NCC) with blur tolerance for thin icons."""
    from PIL import ImageFilter

    gray = image.convert("L")
    # Downsample large screenshots so matching finishes in ~30-90 ms on CPU
    ds = 2 if max(gray.width, gray.height) > 720 else 1
    search_raw = gray.resize((max(8, gray.width // ds), max(8, gray.height // ds)), Image.Resampling.BILINEAR)
    search_blur = search_raw.filter(ImageFilter.GaussianBlur(radius=1.0))
    sw, sh = search_raw.size
    sb_raw = search_raw.tobytes()
    sb_blur = search_blur.tobytes()

    best_box: Optional[tuple[int, int, int, int]] = None
    best_score = -1.0
    tpl_gray = template.convert("L")

    def _score_at(buf: bytes, x0: int, y0: int, tw: int, pts: list[tuple[int, int, float]], t_sub_norm: float) -> float:
        vals = [float(buf[(y0 + py) * sw + (x0 + px)]) for px, py, _ in pts]
        vm = sum(vals) / float(len(vals))
        num = 0.0
        den = 0.0
        for v, (_, _, tc) in zip(vals, pts):
            dv = v - vm
            num += dv * tc
            den += dv * dv
        if den < 1.0:
            return -1.0
        return num / (math.sqrt(den) * t_sub_norm)

    # Try native 1.0 scale first and early-exit on strong match for 5x+ speedup
    ordered_scales = (1.0,) + tuple(s for s in scales if s != 1.0)
    for sc in ordered_scales:
        tw = max(8, int(round((tpl_gray.width * sc) / ds)))
        th = max(8, int(round((tpl_gray.height * sc) / ds)))
        if tw >= sw or th >= sh or tw < 6 or th < 6:
            continue
        t_res = tpl_gray.resize((tw, th), Image.Resampling.BILINEAR)
        t_blur = t_res.filter(ImageFilter.GaussianBlur(radius=1.0))

        # Sparse high-energy coarse points (max ~48 pts for blazing Python speed)
        tb_raw = list(t_blur.tobytes())
        tb_mean = sum(tb_raw) / float(len(tb_raw))
        c_step = max(2, min(tw, th) // 6)
        c_pts = [
            (px, py, float(tb_raw[py * tw + px]) - tb_mean)
            for py in range(0, th, c_step) for px in range(0, tw, c_step)
        ]
        c_norm = math.sqrt(sum(v * v for _, _, v in c_pts))
        if c_norm < 1e-6:
            continue

        # Dense-enough fine points sampled on a crisp 2px grid (<= 144 pts vs 576!)
        tr_raw = list(t_res.tobytes())
        tr_mean = sum(tr_raw) / float(len(tr_raw))
        f_step = 2 if max(tw, th) >= 18 else 1
        f_pts = [
            (px, py, float(tr_raw[py * tw + px]) - tr_mean)
            for py in range(0, th, f_step) for px in range(0, tw, f_step)
        ]
        f_norm = math.sqrt(sum(v * v for _, _, v in f_pts))
        if f_norm < 1e-6:
            continue

        step = max(2, stride // ds)
        coarse_hits: list[tuple[float, int, int]] = []
        for y in range(0, sh - th + 1, step):
            for x in range(0, sw - tw + 1, step):
                # Quick flat-region reject using 4 sample pixels
                p0 = sb_blur[y * sw + x]
                p1 = sb_blur[(y + th // 2) * sw + (x + tw // 2)]
                p2 = sb_blur[(y + th - 1) * sw + (x + tw - 1)]
                p3 = sb_blur[y * sw + (x + tw - 1)]
                if max(p0, p1, p2, p3) - min(p0, p1, p2, p3) < 12 and p1 == p0:
                    continue
                csc = _score_at(sb_blur, x, y, tw, c_pts, c_norm)
                if csc > 0.40:
                    coarse_hits.append((csc, x, y))
        coarse_hits.sort(key=lambda t: t[0], reverse=True)

        # Fine 1-pixel refinement around top 3 coarse candidates
        for _, cx, cy in coarse_hits[:3]:
            for yy in range(max(0, cy - step), min(sh - th, cy + step) + 1):
                for xx in range(max(0, cx - step), min(sw - tw, cx + step) + 1):
                    fsc = _score_at(sb_raw, xx, yy, tw, f_pts, f_norm)
                    if fsc > best_score:
                        best_score = fsc
                        best_box = (xx * ds, yy * ds, (xx + tw) * ds, (yy + th) * ds)
        if best_score >= max(0.88, threshold):
            break

    if best_box is not None and best_score >= threshold:
        return best_box, round(best_score, 3)
    return None


def match_named_template(
    frame: CapturedFrame,
    name: str,
    threshold: float = 0.68,
) -> Optional[tuple[tuple[int, int, int, int], float]]:
    """Find a built-in glyph or saved ~/.zero-ai/templates/<name>.png on frame (physical desktop px)."""
    key = (name or "").strip().lower()
    tpl: Optional[Image.Image] = None
    custom = TEMPLATES_DIR / f"{key}.png"
    if custom.exists():
        tpl = Image.open(custom)
    elif key in _BUILTIN_GLYPHS:
        tpl = _BUILTIN_GLYPHS[key]
    if tpl is None or not frame.jpeg:
        return None
    img = Image.open(BytesIO(frame.jpeg)).convert("RGB")
    hit = match_icon_template(img, tpl, threshold=threshold)
    if not hit:
        return None
    (x1, y1, x2, y2), sc = hit
    sx1, sy1 = frame.frame_to_screen(x1, y1)
    sx2, sy2 = frame.frame_to_screen(x2, y2)
    return (sx1, sy1, sx2, sy2), sc


def _overlaps_any(rect: tuple[int, int, int, int], existing: list[tuple[int, int, int, int]], pad: int = 2) -> bool:
    ax1, ay1, ax2, ay2 = rect[0] - pad, rect[1] - pad, rect[2] + pad, rect[3] + pad
    for bx1, by1, bx2, by2 in existing:
        if ax1 < bx2 and ax2 > bx1 and ay1 < by2 and ay2 > by1:
            return True
    return False


def detect_unlabeled_icon_candidates(
    frame: CapturedFrame,
    existing_rects: list[tuple[int, int, int, int]],
    start_id: int = 1,
    max_items: int = 18,
    min_glyph_score: float = 0.56,
) -> list[Any]:
    """Scan toolbar/chrome strips for compact high-contrast icon blobs not already covered by UIA/DOM/OCR."""
    from .screen_map import SceneElement

    if not frame.jpeg:
        return []
    try:
        img = Image.open(BytesIO(frame.jpeg)).convert("L")
    except Exception:
        return []

    fw, fh = img.size
    # Work at half-res to spot 14..44px glyphs in <25 ms
    ds = 2 if max(fw, fh) > 640 else 1
    sm = img.resize((max(16, fw // ds), max(16, fh // ds)), Image.Resampling.BILINEAR)
    sw, sh = sm.size
    px = sm.tobytes()

    # Scan top toolbar band (0..14%) and left rail (0..8%) where unlabeled icon buttons cluster most often
    strips = [
        (0, 0, sw, max(8, int(sh * 0.14))),
        (0, max(8, int(sh * 0.14)), max(8, int(sw * 0.08)), sh),
    ]
    win_s = max(8, 22 // ds)
    step = max(4, 10 // ds)
    candidates: list[tuple[float, tuple[int, int, int, int], str]] = []

    for sx0, sy0, sx1, sy1 in strips:
        for y in range(sy0, max(sy0, sy1 - win_s), step):
            for x in range(sx0, max(sx0, sx1 - win_s), step):
                # Measure local variance/contrast & border uniformity (classic icon-on-flat-bg signature)
                vals: list[int] = []
                for yy in range(y, y + win_s, 2):
                    off = yy * sw
                    for xx in range(x, x + win_s, 2):
                        vals.append(px[off + xx])
                if not vals:
                    continue
                vmin, vmax = min(vals), max(vals)
                if vmax - vmin < 65:
                    continue
                # Translate to physical rect first so overlap check against UIA/DOM/OCR is exact
                fx1, fy1, fx2, fy2 = x * ds, y * ds, (x + win_s) * ds, (y + win_s) * ds
                rx1, ry1 = frame.frame_to_screen(fx1, fy1)
                rx2, ry2 = frame.frame_to_screen(fx2, fy2)
                if _overlaps_any((rx1, ry1, rx2, ry2), existing_rects):
                    continue
                crop = img.crop((fx1, fy1, fx2, fy2))
                name, score = classify_icon_crop(crop, min_score=min_glyph_score)
                if name:
                    candidates.append((score, (rx1, ry1, rx2, ry2), name))

    # Greedy NMS by glyph score
    candidates.sort(key=lambda t: t[0], reverse=True)
    kept_rects: list[tuple[int, int, int, int]] = []
    out: list[SceneElement] = []
    idx = start_id
    for sc, rect, name in candidates:
        if len(out) >= max_items:
            break
        if _overlaps_any(rect, kept_rects, pad=6):
            continue
        kept_rects.append(rect)
        out.append(SceneElement(
            id=idx,
            source="icon",
            role="icon_button",
            text=f"icon:{name}",
            rect=rect,
            confidence=sc,
        ))
        idx += 1
    return out
