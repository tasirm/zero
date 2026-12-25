"""Tests for the unified multi-layer screen perception engine (screen_map + offline OCR)."""

from __future__ import annotations

from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

from zero_app.capture import CapturedFrame
from zero_app.screen_map import (
    SceneElement,
    box_iou,
    dedupe_elements,
    match_elements,
    ocr_frame_to_elements,
    score_text_match,
)


def test_text_match_ranking_prefers_exact_folder():
    assert score_text_match("Projects", "projects") == 100
    assert score_text_match("Local Disk (D:)", "local disk d") >= 90
    assert score_text_match("Projects", "projects") > score_text_match("Projects Archive Old 2024", "projects")
    assert score_text_match("Disk Cleanup", "Local Disk D") < 55


def test_dedupe_keeps_uia_over_ocr_and_merges_overlaps():
    els = [
        SceneElement(id=1, source="ocr", role="text", text="Projects", rect=(100, 100, 220, 130)),
        SceneElement(id=2, source="uia", role="listitem", text="Projects", rect=(100, 100, 222, 132)),
        SceneElement(id=3, source="uia", role="listitem", text="Downloads", rect=(100, 150, 222, 182)),
    ]
    assert box_iou(els[0].rect, els[1].rect) > 0.85
    deduped = dedupe_elements(els)
    assert len(deduped) == 2
    by_text = {e.text: e for e in deduped}
    assert by_text["Projects"].source == "uia"
    assert by_text["Downloads"].source == "uia"


def test_match_elements_returns_best_first():
    els = [
        SceneElement(id=1, source="uia", role="listitem", text="Archive Projects Old", rect=(0, 0, 100, 30)),
        SceneElement(id=2, source="uia", role="listitem", text="Projects", rect=(0, 40, 100, 70)),
        SceneElement(id=3, source="ocr", role="text", text="Projects Backup", rect=(0, 80, 100, 110)),
    ]
    matches = match_elements(els, "Projects")
    assert matches
    assert matches[0][1].text == "Projects"
    assert matches[0][0] == 100


def test_live_windows_offline_ocr_locates_text_box():
    img = Image.new("RGB", (640, 240), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("segoeui.ttf", 36)
    except OSError:
        font = ImageFont.load_default()
    draw.text((120, 90), "Projects Folder", fill=(0, 0, 0), font=font)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=92)
    frame = CapturedFrame(
        jpeg=buf.getvalue(),
        width=640,
        height=240,
        origin_x=0,
        origin_y=0,
        phys_width=640,
        phys_height=240,
        captured_ts=0.0,
        changed=True,
    )
    els = ocr_frame_to_elements(frame, include_words=True)
    assert els, "Expected offline Windows.Media.Ocr to detect rendered text"
    hits = match_elements(els, "Projects", min_score=60)
    assert hits, f"Expected to find 'Projects' in OCR output: {[e.text for e in els]}"
    box = hits[0][1].rect
    # Text was drawn at x=120, y=90 — verify bounding box locks right onto it!
    assert 95 <= box[0] <= 145
    assert 75 <= box[1] <= 125
