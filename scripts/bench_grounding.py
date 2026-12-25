r"""Multi-fixture grounding, spatial intelligence, icon matching, security & latency benchmark.

Run:  .\.venv\Scripts\python.exe scripts\bench_grounding.py
"""

from __future__ import annotations

import statistics
import sys
import time
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from zero_app.browser_dom import dom_rect_to_screen
from zero_app.capture import CapturedFrame
from zero_app.icon_matcher import _BUILTIN_GLYPHS, classify_icon_crop, match_icon_template
from zero_app.screen_map import (
    SceneElement,
    dedupe_elements,
    find_secret_rects_in_ocr_lines,
    match_elements,
    ocr_frame_to_elements,
    resolve_spatial_query,
    shutdown_ocr_worker,
)
from zero_app.visual_grounding import crop_norm_to_frame, make_zoom_crop, norm_to_frame


def _bench_coords() -> tuple[float, float]:
    errors_px: list[float] = []
    for pw, ph in ((1366, 768), (1920, 1080), (2560, 1440)):
        fw, fh = 1280, int(round(1280 * ph / pw))
        buf = BytesIO()
        Image.new("RGB", (fw, fh), (12, 18, 16)).save(buf, format="JPEG")
        frame = CapturedFrame(
            jpeg=buf.getvalue(), width=fw, height=fh,
            origin_x=0, origin_y=0, phys_width=pw, phys_height=ph,
            captured_ts=0.0, changed=True,
        )
        for tx_n in (0, 125, 250, 500, 750, 875, 1000):
            for ty_n in (0, 200, 500, 800, 1000):
                fx, fy = norm_to_frame(tx_n, ty_n, fw, fh)
                sx, sy = frame.frame_to_screen(fx, fy)
                exp_x = tx_n * (pw - 1) / 1000.0
                exp_y = ty_n * (ph - 1) / 1000.0
                errors_px.append(((sx - exp_x) ** 2 + (sy - exp_y) ** 2) ** 0.5)
        _, box = make_zoom_crop(frame, fw * 0.43, fh * 0.61)
        rfx, rfy = crop_norm_to_frame(500, 500, box, fw, fh)
        errors_px.append(((rfx - fw * 0.43) ** 2 + (rfy - fh * 0.61) ** 2) ** 0.5)

    # Also verify CDP DOM rect mapping on a negative-offset secondary monitor at 1.25 DPR
    sr = dom_rect_to_screen(
        (100, 50, 220, 90),
        win_rect=(-1920, 0, -640, 800),
        metrics={"dpr": 1.25, "innerW": 1000, "innerH": 560},
    )
    assert sr[0] < 0 and sr[2] > sr[0] and sr[3] > sr[1], f"Bad CDP rect: {sr}"
    return statistics.mean(errors_px), max(errors_px)


def _bench_fusion_and_spatial() -> tuple[int, int]:
    fixtures = [
        SceneElement(1, "dom", "input", "Email", (420, 220, 680, 258), confidence=0.99, selector="#email"),
        SceneElement(2, "uia", "button", "Submit", (696, 220, 786, 258), confidence=0.95),
        SceneElement(3, "ocr", "text", "Submit", (696, 220, 786, 258), confidence=0.80),
        SceneElement(4, "uia", "listitem", "Downloads", (120, 180, 280, 212), confidence=0.95),
        SceneElement(5, "uia", "listitem", "Projects", (120, 224, 280, 256), confidence=0.95),
        SceneElement(6, "icon", "icon_button", "icon:settings", (1240, 54, 1268, 82), confidence=0.82),
        SceneElement(7, "uia", "checkbox", "Remember me", (420, 276, 444, 298), confidence=0.95),
    ]
    deduped = dedupe_elements(fixtures)
    checks = [
        (match_elements(deduped, "Downlaods")[0][1].text == "Downloads"),  # fuzzy typo
        (match_elements(deduped, "Submit")[0][1].confidence >= 0.99),      # cross-layer boost
        (resolve_spatial_query(deduped, "button next to Email")[1].text == "Submit"),  # type: ignore[index]
        (resolve_spatial_query(deduped, "item below Downloads")[1].text == "Projects"),  # type: ignore[index]
        (resolve_spatial_query(deduped, "checkbox below Email")[1].text == "Remember me"),  # type: ignore[index]
        (match_elements(deduped, "email")[0][1].selector == "#email"),     # DOM selector preserved
    ]
    return sum(1 for c in checks if c), len(checks)


def _bench_icons() -> tuple[int, int, float]:
    t0 = time.monotonic()
    hits = 0
    for name in ("close", "plus", "search", "settings", "menu", "play"):
        tpl = _BUILTIN_GLYPHS[name]
        # Paste onto a synthetic dark toolbar canvas
        canvas = Image.new("RGB", (320, 80), (24, 28, 32))
        patch = Image.merge("RGB", (tpl, tpl, tpl))
        canvas.paste(patch, (140, 28))
        found = match_icon_template(canvas, tpl, threshold=0.65)
        cls_name, _ = classify_icon_crop(patch, min_score=0.55)
        if found is not None and abs(found[0][0] - 140) <= 8 and cls_name == name:
            hits += 1
    return hits, 6, (time.monotonic() - t0) * 1000.0


def _bench_redaction() -> tuple[int, int]:
    lines = [
        {"text": "Authorization: Bearer super_secret_token_123456", "words": [
            {"t": "Authorization:", "x1": 0, "y1": 0, "x2": 90, "y2": 20},
            {"t": "Bearer", "x1": 95, "y1": 0, "x2": 140, "y2": 20},
            {"t": "super_secret_token_123456", "x1": 145, "y1": 0, "x2": 320, "y2": 20},
        ]},
        {"text": "Card 4532 0151 1283 0366", "words": [
            {"t": "4532", "x1": 0, "y1": 30, "x2": 40, "y2": 50},
            {"t": "0151", "x1": 45, "y1": 30, "x2": 85, "y2": 50},
            {"t": "1283", "x1": 90, "y1": 30, "x2": 130, "y2": 50},
            {"t": "0366", "x1": 135, "y1": 30, "x2": 175, "y2": 50},
        ]},
        {"text": "user@example.com", "words": [{"t": "user@example.com", "x1": 0, "y1": 60, "x2": 140, "y2": 80}]},
    ]
    r_strict = find_secret_rects_in_ocr_lines(lines, redact_pii=False)
    r_pii = find_secret_rects_in_ocr_lines(lines, redact_pii=True)
    ok = sum([len(r_strict) >= 5, len(r_pii) == len(r_strict) + 1])
    return ok, 2


def main() -> int:
    mean_err, max_err = _bench_coords()
    sp_ok, sp_tot = _bench_fusion_and_spatial()
    ic_ok, ic_tot, ic_ms = _bench_icons()
    sec_ok, sec_tot = _bench_redaction()

    # Persistent OCR worker latency benchmark (cold vs warm)
    img = Image.new("RGB", (800, 320), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("segoeui.ttf", 28)
    except OSError:
        font = ImageFont.load_default()
    draw.text((80, 70), "Local Disk (D:)", fill=(0, 0, 0), font=font)
    draw.text((80, 140), "Projects Folder", fill=(0, 0, 0), font=font)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=90)
    frame_ocr = CapturedFrame(
        jpeg=buf.getvalue(), width=800, height=320,
        origin_x=0, origin_y=0, phys_width=800, phys_height=320,
        captured_ts=0.0, changed=True,
    )
    t0 = time.monotonic()
    els1 = ocr_frame_to_elements(frame_ocr, include_words=True)
    cold_ms = (time.monotonic() - t0) * 1000.0

    draw.text((80, 210), "Downloads Backup", fill=(0, 0, 0), font=font)
    buf2 = BytesIO()
    img.save(buf2, format="JPEG", quality=90)
    frame_ocr2 = CapturedFrame(
        jpeg=buf2.getvalue(), width=800, height=320,
        origin_x=0, origin_y=0, phys_width=800, phys_height=320,
        captured_ts=0.0, changed=True,
    )
    t1 = time.monotonic()
    els2 = ocr_frame_to_elements(frame_ocr2, include_words=True)
    warm_ms = (time.monotonic() - t1) * 1000.0
    hits = match_elements(els2, "Projects", min_score=60)
    ocr_err = abs(hits[0][1].rect[0] - 80) if hits else -1

    shutdown_ocr_worker()

    print(f"Coord round-trip error: mean={mean_err:.2f}px  max={max_err:.2f}px")
    print(f"OCR worker cold: {cold_ms:.0f} ms ({len(els1)} items)  warm: {warm_ms:.0f} ms ({len(els2)} items)  box_x_err={ocr_err}px")
    print(f"Fusion + fuzzy + spatial eval: {sp_ok}/{sp_tot}")
    print(f"Icon NCC + glyph classifier:   {ic_ok}/{ic_tot}  ({ic_ms:.0f} ms total)")
    print(f"Secret + Luhn + PII redaction: {sec_ok}/{sec_tot}")
    return 0 if (sp_ok == sp_tot and ic_ok == ic_tot and sec_ok == sec_tot) else 1


if __name__ == "__main__":
    raise SystemExit(main())