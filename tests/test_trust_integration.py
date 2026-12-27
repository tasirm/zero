"""Integration tests for safer defaults and remote-session hardening."""

from __future__ import annotations

import time

from zero_app.config import AppConfig
from zero_app.remote_server import PhoneRemoteServer


def test_safer_defaults_confirm_sensitive_and_redact_pii():
    cfg = AppConfig()
    assert cfg.autonomous_mode is True  # ordinary actions stay instant
    assert cfg.confirmations is True  # sensitive actions still ask
    assert cfg.redact_pii_in_ocr is True
    assert cfg.local_only_mode is False
    assert cfg.data_flow_logging is True
    assert cfg.audit_logging is True
    assert cfg.mcp_write_policy == "confirm"
    assert cfg.update_check_opt_in is False
    assert cfg.crash_diagnostics_opt_in is False


def test_config_roundtrip_preserves_new_fields(tmp_path):
    cfg = AppConfig(local_only_mode=True, policy_overrides={"send": "allow"})
    path = tmp_path / "config.json"
    cfg.save(path)
    loaded = AppConfig.load(path)
    assert loaded.local_only_mode is True
    assert loaded.policy_overrides == {"send": "allow"}
    assert loaded.confirmations is True


def test_remote_token_expires_and_rotates():
    server = PhoneRemoteServer(on_task=lambda _t: None, on_stop=lambda: None, port=0)
    server.token = "old-token"
    server._token_expires_at = time.time() - 1
    assert server.url == ""  # expired token yields no usable URL
    server._server = object()  # pretend running for url/rotate checks
    new_url = server.rotate_token()
    assert server.token != "old-token"
    assert server.token in new_url
    assert server._token_expires_at > time.time()


def test_local_only_mode_blocks_cloud_provider():
    from zero_app.providers import call_vision_provider

    class _Client:
        def post(self, *a, **k):  # must never be called
            raise AssertionError("cloud call attempted in local-only mode")

    cfg = AppConfig(local_only_mode=True)
    text, err, status = call_vision_provider(
        _Client(), "gemini:gemini-3.1-flash-lite", "sys", "user", b"jpg", cfg, lambda: False
    )
    assert text == "" and "Local-only mode blocked" in err and status == 0


def test_mcp_policy_gate_and_annotations(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    from zero_app import zero_mcp

    tools = {t["name"]: t for t in zero_mcp.TOOLS}
    assert tools["zero_observe"]["annotations"]["readOnlyHint"] is True
    assert tools["zero_click_ui"]["annotations"]["destructiveHint"] is True
    # Sensitive click is blocked pending confirmation; confirmed retry passes gate.
    assert "Confirmation required" in zero_mcp._policy_gate("zero_click_ui", {"name": "Send"})
    assert zero_mcp._policy_gate("zero_click_ui", {"name": "Send", "confirmed": True}) == ""
    assert zero_mcp._policy_gate("zero_observe", {}) == ""
    monkeypatch.setenv("ZERO_MCP_WRITE_POLICY", "deny")
    assert "disabled" in zero_mcp._policy_gate("zero_open_app", {"app": "notepad"})


def test_cli_skills_route_and_privacy(capsys):
    from zero_app.cli import main

    assert main(["skills", "route", "github issues dikhao"]) == 0
    out = capsys.readouterr().out
    assert '"skill": "github"' in out
    assert main(["privacy"]) == 0
    assert '"local_only"' in capsys.readouterr().out


def test_grounding_wired_into_screen_map_hinglish():
    from zero_app.screen_map import SceneElement, ground_query, match_elements

    els = [
        SceneElement(1, "uia", "button", "Send", (0, 0, 80, 30)),
        SceneElement(2, "uia", "button", "Cancel", (90, 0, 170, 30)),
        SceneElement(3, "uia", "button", "Close", (180, 0, 260, 30)),
    ]
    assert match_elements(els, "bhejo")[0][1].text == "Send"
    assert match_elements(els, "band karo")[0][1].text == "Close"
    result = ground_query(els, "bhejo")
    assert result.status == "ok" and result.best.text == "Send"
