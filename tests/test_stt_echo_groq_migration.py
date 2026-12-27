"""Regression tests: STT prompt-echo, 0-API search/double-click,
OpenRouter removal -> Groq, key failover order, app launch verification."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from zero_app.app_switcher import verify_app_opened
from zero_app.config import AppConfig, is_free_model_spec
from zero_app.hinglish import stt_prompt_for_language
from zero_app.key_pool import POOL_VENDORS, KeyPool
from zero_app.local_router import parse_local_intent
from zero_app.providers import _resolve_openai_base, call_vision_provider
from zero_app.voice_guard import DuplicateCommandGuard, is_suspicious_transcript

GROQ = "groq:meta-llama/llama-4-scout-17b-16e-instruct"


def test_stt_prompt_has_no_concrete_example_commands():
    p = stt_prompt_for_language("en-IN", hinglish_mode=True)
    for phrase in ("Edge kholo", "volume kam karo", "notepad mein hello",
                   "Edge kahan hai", "screenshot le lo"):
        assert phrase not in p
    assert "[SILENCE]" in p


def test_prompt_echo_transcripts_rejected():
    echo = "Edge kholo. Volume kam karo. Notepad mein hello likho. Edge kahan hai?"
    assert is_suspicious_transcript(echo, duration_s=1.2)
    assert is_suspicious_transcript("[SILENCE]", duration_s=1.0)
    assert is_suspicious_transcript("open edge open edge open edge", duration_s=2.0)
    # Single legacy phrase on impossibly short audio = echo; spoken normally = real.
    assert is_suspicious_transcript("Edge kholo", duration_s=0.2)
    assert not is_suspicious_transcript("Edge kholo", duration_s=1.1)
    assert not is_suspicious_transcript("Open YouTube and search Tiny Tunes TV", duration_s=2.0)


def test_duplicate_command_debounce():
    g = DuplicateCommandGuard(window_s=3.0)
    assert not g.is_duplicate("open edge", now=100.0)
    assert g.is_duplicate("Open Edge.", now=101.0)
    assert not g.is_duplicate("open edge", now=105.0)
    assert not g.is_duplicate("open chrome", now=105.5)


def test_web_search_intents_zero_api():
    cases = {
        "Open YouTube and search Tiny Tunes TV.": ("youtube", "Tiny Tunes TV"),
        "search tiny tunes on youtube": ("youtube", "tiny tunes"),
        "search cats on google": ("google", "cats"),
        "open google and search zero ai": ("google", "zero ai"),
        "youtube pe tiny tunes search karo": ("youtube", "tiny tunes"),
    }
    for text, (engine, query) in cases.items():
        intent = parse_local_intent(text)
        assert intent and intent.kind == "web_search", text
        assert intent.args["engine"] == engine and intent.args["query"] == query
    assert "youtube.com/results?search_query=Tiny+Tunes+TV" in \
        parse_local_intent("Open YouTube and search Tiny Tunes TV").args["url"]


def test_double_click_standalone_intents():
    for text, q in [("double click on itunes", "itunes"),
                    ("double click itunes", "itunes"),
                    ("double-click the recycle bin", "recycle bin")]:
        intent = parse_local_intent(text)
        assert intent and intent.kind == "double_click" and intent.args["query"] == q
    assert parse_local_intent("double click it").kind == "followup"


def test_openrouter_removed_groq_is_free_pool_vendor():
    assert "groq" in POOL_VENDORS and "openrouter" not in POOL_VENDORS
    assert is_free_model_spec(GROQ)
    assert not is_free_model_spec("openrouter:openrouter/free")
    assert _resolve_openai_base("groq", AppConfig()) == "https://api.groq.com/openai/v1"
    assert _resolve_openai_base("openrouter", AppConfig()) is None
    assert AppConfig().fallback_provider == GROQ


def test_config_migrates_openrouter_specs_to_groq():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "config.json"
        p.write_text(json.dumps({
            "provider": "openrouter:openrouter/free",
            "fallback_provider": "openrouter:google/gemma-4-31b-it:free",
            "decider": "openrouter:openrouter/free",
            "mode": "drive",
        }))
        cfg = AppConfig.load(p)
        assert cfg.provider == GROQ and cfg.fallback_provider == GROQ
        assert cfg.decider == "local" and cfg.mode == "drive"


def test_key_pool_drops_openrouter_entries_on_load():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "key_pool.json"
        p.write_text(json.dumps({"day": "2999-01-01", "vendors": {
            "openrouter": [{"id": "abc", "label": "OR", "used_today": 3}],
            "gemini": [],
        }}))
        with patch.object(KeyPool, "_delete_secret", lambda self, v, i: None):
            pool = KeyPool(p)
        assert pool.count("openrouter") == 0
        assert "openrouter" not in pool._data["vendors"]


def _resp(status, payload=None):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = payload or {}
    r.text = ""
    return r


def test_gemini_429_tries_next_healthy_key_before_fallback():
    cfg = AppConfig()
    client = MagicMock()
    ok_payload = {"candidates": [{"content": {"parts": [{"text": '{"done": true}'}]}}]}
    client.post.side_effect = [_resp(429), _resp(200, ok_payload)]
    keys = [("k1", "Key #1", "secret-one"), ("k2", "Key #2", "secret-two")]
    with patch("zero_app.providers.get_keys", return_value=keys), \
            patch("zero_app.providers.key_pool") as pool:
        raw, err, status = call_vision_provider(
            client, "gemini:gemini-3.1-flash-lite", "sys", "user", b"jpg",
            cfg, lambda: False, timeout_s=10.0)
    assert status == 200 and not err and "done" in raw
    assert client.post.call_count == 2
    pool.record_rate_limit.assert_called_once_with("gemini", "k1", cooldown_s=90)
    pool.record_success.assert_called_once_with("gemini", "k2")


def test_groq_vision_call_uses_groq_endpoint_and_pool():
    cfg = AppConfig()
    client = MagicMock()
    client.post.return_value = _resp(200, {"choices": [{"message": {"content": "ok"}}]})
    with patch("zero_app.providers.get_keys", return_value=[("g1", "GQ", "gsk-x")]), \
            patch("zero_app.providers.key_pool"):
        raw, err, status = call_vision_provider(
            client, GROQ, "sys", "user", b"jpg", cfg, lambda: False)
    assert (raw, err, status) == ("ok", "", 200)
    assert client.post.call_args[0][0] == "https://api.groq.com/openai/v1/chat/completions"
    assert client.post.call_args[1]["json"]["model"] == "meta-llama/llama-4-scout-17b-16e-instruct"


def test_verify_app_opened_itunes_and_generic_stem():
    fg = SimpleNamespace(exe="iTunes.exe", hwnd=42, title="iTunes")
    assert verify_app_opened("itunes", timeout_s=0.5, poll_s=0.01,
                             front_fn=lambda: fg) is True
    fg2 = SimpleNamespace(exe="someapp.exe", hwnd=43, title="SomeApp")
    assert verify_app_opened("someapp", timeout_s=0.5, poll_s=0.01,
                             front_fn=lambda: fg2) is True
    other = SimpleNamespace(exe="msedge.exe", hwnd=44, title="Edge")
    assert verify_app_opened("itunes", before_hwnd=1, timeout_s=0.2, poll_s=0.01,
                             front_fn=lambda: other) is False
