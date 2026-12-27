"""Offline unit tests for Zero Desktop AI core logic."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from PIL import Image

from zero_app.command_exec import parse_command_line
from zero_app.config import AppConfig, is_free_model_spec
from zero_app.engine import parse_agent_reply
from zero_app.quota import QuotaGuard
from zero_app.win_platform import blackout_rects, parse_hotkey


def test_strict_free_mode_blocks_paid_models():
    cfg = AppConfig(provider="gemini:gemini-2.5-flash", decider="local", strictly_free_mode=True)
    ok, _ = cfg.validate_strict_free()
    assert ok

    assert is_free_model_spec("gemini:gemini-2.5-flash")
    assert is_free_model_spec("groq:meta-llama/llama-4-scout-17b-16e-instruct")
    assert not is_free_model_spec("openrouter:openrouter/free")  # removed
    assert is_free_model_spec("fake:demo")
    assert not is_free_model_spec("openai:gpt-6-luna")
    assert not is_free_model_spec("anthropic:claude-sonnet-4-5")

    bad = AppConfig(provider="openai:gpt-6-luna", strictly_free_mode=True)
    ok2, msg = bad.validate_strict_free()
    assert not ok2 and "Strictly Free Mode" in msg


def test_config_roundtrip():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "config.json"
        cfg = AppConfig(provider="groq:meta-llama/llama-4-scout-17b-16e-instruct", mode="guide", frame_max_width=1024)
        cfg.save(p)
        loaded = AppConfig.load(p)
        assert loaded.provider == "groq:meta-llama/llama-4-scout-17b-16e-instruct"
        assert loaded.mode == "guide"
        assert loaded.frame_max_width == 1024


def test_quota_guard_fallback_on_429():
    with tempfile.TemporaryDirectory() as td:
        q = QuotaGuard(Path(td) / "quota.json")
        q.record_request("gemini:gemini-2.5-flash")
        q.record_request("gemini:gemini-2.5-flash", instant=True)
        st = q.status("gemini:gemini-2.5-flash")
        assert st["rpd_used"] == 1
        assert st["instant_saved"] == 1

        q.record_rate_limit("gemini:gemini-2.5-flash", "429 Resource Exhausted", cooldown_s=60)
        picked, reason = q.pick_available(
            "gemini:gemini-2.5-flash",
            "groq:meta-llama/llama-4-scout-17b-16e-instruct",
            has_key_fn=lambda v: True,
        )
        assert picked == "groq:meta-llama/llama-4-scout-17b-16e-instruct"
        assert "cooled down" in reason
        assert QuotaGuard.is_rate_limit_error("HTTP 429 Too Many Requests")


def test_parse_agent_reply_variants():
    parsed = parse_agent_reply('```json\n{"say": "Done", "commands": ["scroll 10 20 0 -5"], "done": true}\n```')
    assert parsed["say"] == "Done"
    assert parsed["commands"] == ["scroll 10 20 0 -5"]
    assert parsed["done"] is True

    fallback = parse_agent_reply("Just a plain answer")
    assert fallback["commands"] == []
    assert "plain answer" in fallback["say"]


def test_blackout_rects_zeroes_sensitive_area():
    img = Image.new("RGB", (200, 100), color=(255, 255, 255))
    blackout_rects(img, [(10, 20, 60, 70)], origin_x=0, origin_y=0)
    assert img.getpixel((30, 40)) == (0, 0, 0)
    assert img.getpixel((150, 50)) == (255, 255, 255)


def test_command_parser_and_hotkey():
    verb, args = parse_command_line('type "hello world"')
    assert verb == "type" and args == ["hello world"]
    verb2, args2 = parse_command_line("click 120 340 right x2")
    assert verb2 == "click" and args2 == ["120", "340", "right", "x2"]
    mods, vk = parse_hotkey("Ctrl+Space")
    assert mods > 0 and vk == 0x20


def test_windows_app_resolver_and_taskbar():
    from zero_app.win_platform import resolve_windows_app
    from zero_app.uia_backend import UIABackend

    edge = resolve_windows_app("microsoft edge")
    edge_typo = resolve_windows_app("microsft edge")
    assert edge is not None and "edge" in edge.lower()
    assert edge_typo is not None and "edge" in edge_typo.lower()

    uia = UIABackend()
    hit = uia.find_taskbar_app("microsoft edge")
    if hit is not None:
        assert "edge" in hit["name"].lower()
        assert hit["cx"] > 0 and hit["cy"] > 0
