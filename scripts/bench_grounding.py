r"""Synthetic pixel-accuracy & latency benchmark for Zero's grounding pipeline.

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

from zero_app.capture import CapturedFrame
from zero_app.screen_map import match_elements, ocr_frame_to_elements, shutdown_ocr_worker
from zero_app.visual_grounding import crop_norm_to_frame, make_zoom_crop, norm_to_frame


def main() -> int:
    # 1. Coordinate conversion round-trip precision across common Windows resolutions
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
        # Zoom crop round-trip check
        _, box = make_zoom_crop(frame, fw * 0.43, fh * 0.61)
        rfx, rfy = crop_norm_to_frame(500, 500, box, fw, fh)
        errors_px.append(((rfx - fw * 0.43) ** 2 + (rfy - fh * 0.61) ** 2) ** 0.5)

    # 2. Persistent OCR worker latency benchmark (cold vs warm)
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

    # Force a fresh image (bypass hash cache) to measure warm daemon latency!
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

    print(f"Coord round-trip error: mean={statistics.mean(errors_px):.2f}px  max={max(errors_px):.2f}px")
    print(f"OCR worker cold: {cold_ms:.0f} ms ({len(els1)} items)  warm: {warm_ms:.0f} ms ({len(els2)} items)  box_x_err={ocr_err}px")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
