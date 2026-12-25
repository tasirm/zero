"""Tests for jiwa-inspired Fast Mode, C# UIA worker, aim() click-snapping, custom LLM/ASR APIs & Gemini Live."""

from __future__ import annotations

import json
import os
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def test_clean_label_and_aim_click_snapping():
    from zero_app.aim import aim_click, build_aim_controls, clean_label, format_compact_hints

    assert clean_label("Search") == "Search"
    assert clean_label("sk-proj-1234567890abcdefghijklmnop") == ""
    assert clean_label("user@example.com") == ""
    assert clean_label("Bearer secret") == ""
    assert clean_label("OTP 123456") == ""

    raw = [
        {"role": "button", "name": "Search", "rect": [500, 100, 580, 140]},
        {"role": "field", "name": "Address", "rect": [100, 100, 480, 140]},
        {"role": "button", "name": "Submit", "rect": [600, 200, 680, 240]},
        {"role": "button", "name": "sk-proj-1234567890abcdefghij", "rect": [700, 200, 780, 240]},
    ]
    ctrls = build_aim_controls(raw, 0, 0, 1000, 500)
    assert len(ctrls) == 3  # secret button scrubbed!

    compact = format_compact_hints(ctrls)
    assert "Search" in compact and "sk-proj" not in compact

    # Model lands 45 px off the Search button, names target="Search" -> snaps to exact center (540, 240 norm)!
    hit = aim_click(ctrls, nx=495, ny=240, target="Search", phys_w=1000, phys_h=500)
    assert hit is not None and hit["named"] is True
    assert hit["control"].name == "Search"
    assert round(hit["nx"]) == 540 and round(hit["ny"]) == 240

    # Inside a text field: keeps model's X coordinate so caret lands where intended!
    fhit = aim_click(ctrls, nx=250, ny=238, target="Address", phys_w=1000, phys_h=500)
    assert fhit is not None and round(fhit["nx"]) == 250 and round(fhit["ny"]) == 240


def test_parse_agent_reply_supports_native_tool_steps_and_commands():
    from zero_app.engine import parse_agent_reply

    tool_json = json.dumps({
        "say": "Clicking Search.",
        "done": False,
        "steps": [
            {"action": "click", "x": 510, "y": 240, "target": "Search", "effect": "none"},
            {"action": "type", "text": "hello world", "effect": "none"},
            {"action": "click", "x": 800, "y": 400, "target": "Send", "effect": "send"},
        ],
    })
    parsed = parse_agent_reply(tool_json)
    assert parsed["commands"] == ['click 510 240', 'type "hello world"', 'click 800 400']
    assert parsed["targets"] == ["Search", "", "Send"]
    assert parsed["effects"] == ["none", "none", "send"]
    assert parsed["done"] is False

    legacy = parse_agent_reply('{"say":"ok","commands":["scroll 500 500 0 -5"],"done":true}')
    assert legacy["commands"] == ["scroll 500 500 0 -5"]
    assert legacy["targets"] == [""]


def test_providers_custom_openai_and_lmstudio_and_tool_extraction():
    from zero_app.config import AppConfig, is_free_model_spec
    from zero_app.providers import call_vision_provider, extract_gemini_text, extract_openai_text

    assert is_free_model_spec("lmstudio:qwen2.5-vl") is True
    assert is_free_model_spec("custom:my-local-model") is True

    # Gemini functionCall extraction
    g_payload = {
        "candidates": [{"content": {"parts": [{"functionCall": {"name": "desktop", "args": {"steps": [{"action": "done"}]}}}]}}]
    }
    assert '"steps"' in extract_gemini_text(g_payload)

    # OpenAI tool_calls extraction
    o_payload = {
        "choices": [{"message": {"tool_calls": [{"function": {"name": "desktop", "arguments": '{"steps":[{"action":"done"}]}'}}]}}]
    }
    assert '"steps"' in extract_openai_text(o_payload)

    # Custom base URL call works with zero API key!
    cfg = AppConfig(provider="custom:my-vlm", custom_llm_base_url="http://127.0.0.1:9999/v1")
    fake_client = MagicMock()
    fake_resp = MagicMock(status_code=200)
    fake_resp.json.return_value = {"choices": [{"message": {"content": '{"commands":["done"],"done":true}'}}]}
    fake_client.post.return_value = fake_resp
    raw, err, status = call_vision_provider(fake_client, "custom:my-vlm", "sys", "usr", b"img", cfg, lambda: False)
    assert status == 200 and err == "" and '"done"' in raw
    called_url = fake_client.post.call_args[0][0]
    assert called_url == "http://127.0.0.1:9999/v1/chat/completions"


def test_custom_asr_url_posts_language_and_gemini_live_protocol():
    from zero_app.capture import ScreenCapturer
    from zero_app.gemini_live import GeminiLiveSession
    from zero_app.local_stt_status import transcribe_wav_whisper_local

    fake_resp = MagicMock(status_code=200)
    fake_resp.json.return_value = {"text": "नमस्ते दुनिया"}
    fake_resp.raise_for_status = lambda: None
    with patch("zero_app.local_stt_status.httpx.Client") as mock_cls:
        inst = mock_cls.return_value.__enter__.return_value
        inst.post.return_value = fake_resp
        txt, err = transcribe_wav_whisper_local(b"RIFFdata", language="hi-IN", base_url="http://127.0.0.1:9000/v1")
    assert err == "" and txt == "नमस्ते दुनिया"
    assert inst.post.call_args[0][0] == "http://127.0.0.1:9000/v1/audio/transcriptions"
    assert inst.post.call_args[1]["data"] == {"language": "hi"}

    live = GeminiLiveSession(ScreenCapturer(), lambda _: None, lambda *_: None, on_tool_calls=lambda _: [])
    setup = live.build_setup_payload(resume_handle="tok_123")["setup"]
    assert setup["sessionResumption"] == {"handle": "tok_123"}
    assert "contextWindowCompression" in setup
    assert setup["realtimeInputConfig"]["automaticActivityDetection"]["silenceDurationMs"] == 450
    assert setup["tools"][0]["functionDeclarations"][0]["behavior"] == "NON_BLOCKING"


def test_hinglish_multiclause_jiwa_patterns():
    from zero_app.hinglish import normalize_hinglish_command

    assert normalize_hinglish_command("aadha page neeche scroll karo") == "scroll down"
    assert normalize_hinglish_command("naye tab mein youtube kholo") == "open https://www.youtube.com"
    assert normalize_hinglish_command("is window ko left side mein laga do") == "snap left"
    assert normalize_hinglish_command("chrome aur notepad side by side laga do") == "split chrome left and notepad right"


def test_settings_dialog_exposes_fast_mode_and_custom_urls():
    from PySide6.QtWidgets import QApplication

    from zero_app.config import AppConfig
    from zero_app.quota import QuotaGuard
    from zero_app.settings_dialog import SettingsDialog

    _app = QApplication.instance() or QApplication([])
    cfg = AppConfig(fast_mode=True, custom_llm_base_url="http://127.0.0.1:1234/v1", custom_asr_url="http://127.0.0.1:8178/v1", vad_silence_s=0.35)
    dlg = SettingsDialog(cfg, QuotaGuard(), lambda *_: None)
    assert dlg.fast_mode_chk.isChecked() is True
    assert dlg.custom_llm_edit.text() == "http://127.0.0.1:1234/v1"
    assert dlg.asr_url_edit.text() == "http://127.0.0.1:8178/v1"
    assert abs(dlg.vad_spin.value() - 0.35) < 0.01
    stt_values = [dlg.stt_combo.itemData(i) for i in range(dlg.stt_combo.count())]
    assert "whisper-local" in stt_values
    dlg.close()


def test_cdp_negative_cache_and_fast_hit_test_and_capture_no_optimize():
    from zero_app.browser_dom import discover_cdp_tabs, reset_cdp_probe_cache
    from zero_app.uia_fast import fast_hit_test

    reset_cdp_probe_cache()
    with patch("zero_app.browser_dom.httpx.get", side_effect=OSError("refused")) as mock_get:
        assert discover_cdp_tabs(19999) == []
        assert discover_cdp_tabs(19999) == []
        assert mock_get.call_count == 1  # 2nd call served instantly from 30s negative cache!
    reset_cdp_probe_cache()

    # In-process Win32 ctypes WindowFromPoint never hangs or throws
    res = fast_hit_test(100, 100, 1)
    assert res in (True, False, None)

