"""Synthetic benchmark: naive 10 fps streaming vs keyframe selection.

Run:  python scripts/bench_live_feed.py

Four deterministic desktop-like sequences (static, typing, window switch,
video-like motion) are generated as PIL images, then fed to
``KeyframeSelector`` at a naive 10 fps capture rate. Reports how many frames
the selector would actually send, the reduction vs naive streaming, the
estimated jpeg bytes, and the mean per-frame decision latency. No screen
capture, network or Windows APIs involved.
"""

from __future__ import annotations

import io
import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw  # noqa: E402

from zero_app.live_feed import KeyframeSelector, LiveFeedConfig  # noqa: E402

WIDTH, HEIGHT = 640, 360
FPS = 10.0
SECONDS = 10.0
FRAMES = int(FPS * SECONDS)


def _desktop(rng: random.Random, base: tuple[int, int, int]) -> Image.Image:
    img = Image.new("RGB", (WIDTH, HEIGHT), base)
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, WIDTH, 28], fill=(40, 40, 48))          # title bar
    draw.rectangle([0, HEIGHT - 32, WIDTH, HEIGHT], fill=(30, 30, 36))  # taskbar
    for i in range(6):                                            # sidebar icons
        y = 48 + i * 44
        draw.rounded_rectangle([12, y, 44, y + 32], 6,
                               fill=(70 + i * 20, 90, 140))
    for i in range(10):                                           # text lines
        y = 56 + i * 24
        draw.rectangle([80, y, 80 + rng.randint(200, 460), y + 10],
                       fill=(200, 200, 205))
    return img


def static_sequence(rng: random.Random) -> list[Image.Image]:
    base = _desktop(rng, (24, 26, 32))
    frames = []
    for i in range(FRAMES):
        frame = base.copy()
        if i % 10 == 0:  # blinking cursor, 1 Hz
            ImageDraw.Draw(frame).rectangle([84, 300, 86, 316], fill=(255, 255, 255))
        frames.append(frame)
    return frames


def typing_sequence(rng: random.Random) -> list[Image.Image]:
    frame = _desktop(rng, (250, 250, 248))
    frames = []
    x, y = 80, 300
    for _ in range(FRAMES):
        frame = frame.copy()
        draw = ImageDraw.Draw(frame)
        word_w = rng.randint(18, 52)
        if x + word_w > WIDTH - 60:
            x, y = 80, y + 18
            if y > HEIGHT - 60:
                y = 300
                draw.rectangle([70, 290, WIDTH - 40, HEIGHT - 40],
                               fill=(250, 250, 248))
        draw.rectangle([x, y, x + word_w, y + 9], fill=(30, 30, 30))
        x += word_w + 8
        frames.append(frame)
    return frames


def window_switch_sequence(rng: random.Random) -> list[Image.Image]:
    windows = [_desktop(rng, c) for c in
               [(24, 26, 32), (240, 244, 250), (30, 60, 40), (70, 30, 60),
                (245, 240, 230)]]
    return [windows[min(len(windows) - 1, int(i / FPS // 2))]
            for i in range(FRAMES)]


def video_sequence(rng: random.Random) -> list[Image.Image]:
    frames = []
    balls = [(rng.uniform(60, WIDTH - 60), rng.uniform(60, HEIGHT - 80),
              rng.uniform(-90, 90), rng.uniform(-60, 60),
              (rng.randint(120, 255), rng.randint(60, 200), rng.randint(60, 200)))
             for _ in range(5)]
    for step in range(FRAMES):
        img = Image.new("RGB", (WIDTH, HEIGHT), (16, 18, 28))
        draw = ImageDraw.Draw(img)
        t = step / FPS
        for x0, y0, vx, vy, colour in balls:
            x = 40 + (x0 + vx * t) % (WIDTH - 80)
            y = 40 + (y0 + vy * t) % (HEIGHT - 110)
            draw.ellipse([x - 34, y - 34, x + 34, y + 34], fill=colour)
        frames.append(img)
    return frames


def _jpeg_len(img: Image.Image, quality: int = 70) -> int:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return len(buf.getvalue())


def bench(name: str, frames: list[Image.Image]) -> dict:
    config = LiveFeedConfig(enabled=True, mode="keyframe", fps_cap=2.0,
                            idle_fps=0.2, active_fps=2.0, heartbeat_s=15.0,
                            frame_budget=0, max_duration_s=0)
    selector = KeyframeSelector(config)
    naive_bytes = sum(_jpeg_len(f) for f in frames)
    sent_bytes = 0
    decision_s = 0.0
    for i, frame in enumerate(frames):
        start = time.perf_counter()
        decision = selector.consider(frame, ts=i / FPS)
        decision_s += time.perf_counter() - start
        if decision.emit:
            sent_bytes += _jpeg_len(frame)
    elapsed_ms = decision_s * 1000.0
    stats = selector.stats
    return {
        "name": name, "seen": stats.seen, "emitted": stats.emitted,
        "reduction_pct": stats.reduction_pct,
        "naive_kb": naive_bytes / 1024, "sent_kb": sent_bytes / 1024,
        "avg_ms": elapsed_ms / max(1, stats.seen),
        "reasons": dict(stats.reasons),
    }


def main() -> int:
    rng = random.Random(20261227)  # deterministic sequences
    sequences = [
        ("static desktop", static_sequence(rng)),
        ("typing", typing_sequence(rng)),
        ("window switch (2 s)", window_switch_sequence(rng)),
        ("video-like motion", video_sequence(rng)),
    ]
    print(f"Live feed keyframe bench: {FRAMES} frames/sequence at naive "
          f"{FPS:.0f} fps, {WIDTH}x{HEIGHT}, selector fps_cap=2 heartbeat=15s")
    print(f"{'sequence':<22} {'seen':>5} {'sent':>5} {'reduction':>10} "
          f"{'naive KB':>9} {'sent KB':>8} {'avg ms/frame':>13}")
    for name, frames in sequences:
        row = bench(name, frames)
        print(f"{row['name']:<22} {row['seen']:>5} {row['emitted']:>5} "
              f"{row['reduction_pct']:>9.1f}% {row['naive_kb']:>9.0f} "
              f"{row['sent_kb']:>8.0f} {row['avg_ms']:>13.2f}  {row['reasons']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
