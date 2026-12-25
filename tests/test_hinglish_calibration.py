"""Tests for Hinglish/Indian English understanding and pointer calibration fixes."""

from freefall_win.capture import CapturedFrame
from freefall_win.hinglish import (
    brain_stt_language_code,
    is_hinglish_stop,
    normalize_hinglish_command,
    stt_prompt_for_language,
)
from freefall_win.uia_backend import UIABackend


def test_hinglish_command_normalization():
    cases = {
        "bhai Edge kholo": "open Edge",
        "chrome chalao": "open chrome",
        "open karo notepad": "open notepad",
        "notepad mein hello world likho": "write hello world in notepad",
        "hello dost likh do notepad mein": "write hello dost in notepad",
        "volume kam karo": "volume down",
        "awaaz badhao": "volume up",
        "volume 50 kar do": "volume 50",
        "mute karo": "mute",
        "unmute karo": "unmute",
        "agla gaana": "next track",
        "pichla gaana": "previous track",
        "screenshot le lo": "take screenshot",
        "laptop lock karo": "lock pc",
        "downloads saaf karo": "organize downloads",
        "naya tab kholo": "new tab",
        "tab band karo": "close tab",
        "refresh karo": "reload",
        "edge kahan hai": "where is edge",
        "calculator dikhao": "where is calculator",
        "point to chrome": "where is chrome",
        "desktop dikhao": "show desktop",
        "screen padho": "read text on screen",
        "screen ko hindi mein translate karo": "translate screen to hindi",
        "youtube pe lo-fi music search karo": "search youtube for lo-fi music",
        "mera latest pdf kholo": "open latest pdf",
        "Submit button pe click karo": "click Submit",
        "5 min ka timer lagao": "set timer for 5 min",
        "ruk jao": "stop",
        "bas karo": "stop",
    }
    for spoken, expected in cases.items():
        assert normalize_hinglish_command(spoken) == expected, f"{spoken!r} -> got {normalize_hinglish_command(spoken)!r}"


def test_hinglish_stop_and_stt_prompt():
    assert is_hinglish_stop("ruk jao bhai")
    assert is_hinglish_stop("band karo")
    assert not is_hinglish_stop("open edge")
    assert brain_stt_language_code("hinglish") == "en"
    assert brain_stt_language_code("en-IN") == "en"
    assert brain_stt_language_code("hi-IN") == "hi"
    p = stt_prompt_for_language("en-IN", hinglish_mode=True)
    assert "Hinglish" in p and "[SILENCE]" in p


def test_frame_to_screen_exact_edges_and_offsets():
    f = CapturedFrame(
        jpeg=b"",
        width=1024,
        height=576,
        origin_x=0,
        origin_y=0,
        phys_width=1366,
        phys_height=768,
        captured_ts=0.0,
        changed=True,
    )
    assert f.frame_to_screen(0, 0) == (0, 0)
    assert f.frame_to_screen(1023, 575) == (1365, 767)
    # Clamping prevents out-of-bounds clicks
    assert f.frame_to_screen(-50, -50) == (0, 0)
    assert f.frame_to_screen(2000, 2000) == (1365, 767)
    # Offset fine-tuning works accurately
    assert f.frame_to_screen(512, 288, offset_x=5, offset_y=-4) == (688, 380)
    # Round-trip accuracy within 1px
    sx, sy = f.frame_to_screen(300, 450)
    rx, ry = f.screen_to_frame(sx, sy)
    assert abs(rx - 300) < 1.0 and abs(ry - 450) < 1.0


def test_frame_to_screen_private_app_origin():
    f = CapturedFrame(
        jpeg=b"",
        width=800,
        height=600,
        origin_x=200,
        origin_y=100,
        phys_width=800,
        phys_height=600,
        captured_ts=0.0,
        changed=True,
    )
    assert f.frame_to_screen(0, 0) == (200, 100)
    assert f.frame_to_screen(799, 599) == (999, 699)
    assert f.screen_to_frame(500, 350) == (300.0, 250.0)


def test_taskbar_cache_invalidates_on_window_change():
    uia = UIABackend()
    uia._taskbar_cache = [{"name": "Edge", "rect": (500, 720, 548, 768), "cx": 524, "cy": 744}]
    uia._taskbar_cache_ts = 1e12  # far future
    uia._taskbar_win_sig = (101, 102)
    uia.invalidate_taskbar_cache()
    assert uia._taskbar_cache == []
    assert uia._taskbar_win_sig == ()
