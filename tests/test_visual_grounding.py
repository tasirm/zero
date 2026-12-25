"""Pixel-level visual grounding and Windows drive-resolution regression tests."""

from __future__ import annotations

from io import BytesIO

from PIL import Image

from zero_app.capture import CapturedFrame
from zero_app.engine import _convert_command_coords, parse_agent_reply
from zero_app.visual_grounding import (
    annotate_frame_for_vlm,
    crop_norm_to_frame,
    make_zoom_crop,
    norm_to_frame,
    parse_drive_or_path,
)
from zero_app.win_platform import resolve_windows_app


def _sample_frame(fw: int = 1280, fh: int = 720, pw: int = 1920, ph: int = 1080) -> CapturedFrame:
    buf = BytesIO()
    Image.new("RGB", (fw, fh), color=(18, 26, 24)).save(buf, format="JPEG", quality=80)
    return CapturedFrame(
        jpeg=buf.getvalue(),
        width=fw,
        height=fh,
        origin_x=0,
        origin_y=0,
        phys_width=pw,
        phys_height=ph,
        captured_ts=0.0,
        changed=True,
    )


def test_local_disk_never_matches_disk_cleanup():
    # Regression test: previously "Local Disk D" fuzzy-matched "Disk Cleanup.lnk"!
    for query in ("Local Disk D", "Local Disk C", "C drive", "D:", "explorer.exe C:\\"):
        resolved = resolve_windows_app(query)
        if resolved is not None:
            assert "cleanup" not in resolved.lower(), f"{query!r} wrongly matched {resolved!r}"

    # C:\ always exists on Windows
    assert parse_drive_or_path("Local Disk C") == "C:\\"
    assert parse_drive_or_path("C:") == "C:\\"
    assert parse_drive_or_path("explorer.exe C:\\") == "C:\\"


def test_norm1000_to_physical_pixel_accuracy_across_dpi():
    for fw, fh, pw, ph in ((1280, 720, 1366, 768), (1280, 720, 1920, 1080), (1920, 1080, 1920, 1080)):
        frame = _sample_frame(fw, fh, pw, ph)
        # Corners and exact center must map within <= 1 px
        fx0, fy0 = norm_to_frame(0, 0, fw, fh)
        assert frame.frame_to_screen(fx0, fy0) == (0, 0)

        fx1, fy1 = norm_to_frame(1000, 1000, fw, fh)
        assert frame.frame_to_screen(fx1, fy1) == (pw - 1, ph - 1)

        fxc, fyc = norm_to_frame(500, 500, fw, fh)
        sx, sy = frame.frame_to_screen(fxc, fyc)
        assert abs(sx - (pw - 1) / 2) <= 1
        assert abs(sy - (ph - 1) / 2) <= 1


def test_zoom_crop_roundtrip_pixel_precision():
    frame = _sample_frame(1280, 720, 1366, 768)
    target_fx, target_fy = 642.0, 318.0
    crop_jpeg, crop_box = make_zoom_crop(frame, target_fx, target_fy, radius_px=115, scale=3)
    assert len(crop_jpeg) > 500
    x1, y1, x2, y2 = crop_box
    # Center of crop (500, 500) must map back within <= 1 px of target_fx, target_fy
    rfx, rfy = crop_norm_to_frame(500.0, 500.0, crop_box, frame.width, frame.height)
    assert abs(rfx - target_fx) <= 1.0
    assert abs(rfy - target_fy) <= 1.0

    # Also test off-center corner inside the crop
    rfx_e, rfy_e = crop_norm_to_frame(0.0, 1000.0, crop_box, frame.width, frame.height)
    assert abs(rfx_e - x1) <= 1.0
    assert abs(rfy_e - (y2 - 1)) <= 1.0


def test_annotate_frame_renders_som_and_grid():
    frame = _sample_frame(1280, 720, 1366, 768)
    elements = [
        {"n": 1, "role": "listitem", "title": "Local Disk (C:)", "x": 300, "y": 200, "w": 180, "h": 54},
        {"n": 2, "role": "listitem", "title": "Local Disk (D:)", "x": 500, "y": 200, "w": 180, "h": 54},
    ]
    out_jpeg = annotate_frame_for_vlm(frame, elements, draw_som=True, draw_grid=True)
    out_img = Image.open(BytesIO(out_jpeg))
    assert out_img.size == (1280, 720)
    # Image must differ from blank original (grid + SoM boxes actually drawn)
    assert out_jpeg != frame.jpeg


def test_convert_command_coords_preserves_uia_refs_and_converts_norm1000():
    frame = _sample_frame(1280, 720, 1366, 768)
    # #N element IDs stay untouched
    line_uia, pt_uia, _ = _convert_command_coords("double #14", "norm1000", frame)
    assert line_uia == "double #14"
    assert pt_uia is None

    # Normalized coordinates convert accurately
    line_norm, pt_norm, _ = _convert_command_coords("double 500 250", "norm1000", frame)
    assert line_norm == "double 640 180"
    assert pt_norm is not None
    assert abs(pt_norm[0] - 639.5) <= 1.0
    assert abs(pt_norm[1] - 179.75) <= 1.0

    # Reply parser preserves coord_space
    parsed = parse_agent_reply('{"say": "Opening D", "coord_space": "norm1000", "commands": ["double #14"], "done": true}')
    assert parsed["coord_space"] == "norm1000"
    assert parsed["commands"] == ["double #14"]
