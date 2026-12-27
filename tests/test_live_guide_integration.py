"""Integration tests: live guide/control bundle wiring (router, overlay,
confirm card, touch-pause, engine steering, settings)."""
from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from zero_app.local_router import parse_local_intent
from zero_app.win_platform import touch_pause_trigger


def test_router_guide_dry_live_steering_intents():
    assert parse_local_intent("where is the unmute button").kind == "guide_query"
    assert parse_local_intent("unmute button kahan hai").kind == "guide_query"
    dry = parse_local_intent("dry run: open chrome and click send")
    assert dry.kind == "dry_run" and "open chrome" in dry.args["task"]
    assert parse_local_intent("pehle dikhao chrome kholo").kind == "dry_run"
    assert parse_local_intent("live on").args["enabled"] is True
    assert parse_local_intent("live band karo").args["enabled"] is False
    assert parse_local_intent("next step").kind == "guide_next"
    assert parse_local_intent("pause karo").kind == "task_pause"
    # Click commands must NOT become guide queries.
    intent = parse_local_intent("click the unmute button")
    assert intent is None or intent.kind != "guide_query"


def test_touch_pause_trigger_fresh_press_only():
    assert touch_pause_trigger(set(), {0x41}) is True          # fresh key
    assert touch_pause_trigger({0x41}, {0x41}) is False        # held key
    assert touch_pause_trigger(set(), {0x01}) is True          # fresh click
    assert touch_pause_trigger(set(), set(), mouse_moved_px=30) is True
    assert touch_pause_trigger(set(), set(), mouse_moved_px=5) is False
    assert touch_pause_trigger(set(), {0x1B}, ignore_vks={0x1B}) is False


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def test_overlay_live_indicator_and_guide_step(qapp):
    from zero_app.overlay import CompanionOverlay

    ov = CompanionOverlay()
    ov.set_live_indicator("LIVE")
    assert ov.live_indicator == "LIVE"
    ov.set_live_indicator("LIVE PAUSED")
    assert ov.live_indicator == "LIVE PAUSED"
    ov.set_live_indicator("")
    assert ov.live_indicator == ""
    ov.show_guide_step(cx=100, cy=120, label="Unmute", rect=(80, 100, 120, 140),
                       step_num=1, total=2)
    assert ov._drawings  # highlight + circle + step drawn, nothing clicked
    ov.close()


def test_confirm_pill_arm_delay_and_remember(qapp):
    from zero_app.confirm_pill import ConfirmPill

    replies = []
    pill = ConfirmPill(on_reply=lambda cid, ok, remember=False: replies.append((cid, ok, remember)))
    pill.show_request("cfm_1", "Close window?", 30, learnable=True,
                      learn_label="Always allow 'close' in chrome.exe")
    assert pill.remember_chk.isVisibleTo(pill) or not pill.remember_chk.isHidden()
    pill.remember_chk.setChecked(True)
    pill._decide(True)  # inside arming window: ignored (agent can't self-approve)
    assert replies == []
    pill._shown_at_ms -= ConfirmPill.ARM_DELAY_MS + 50
    pill._decide(True)
    assert replies == [("cfm_1", True, True)]
    # Cancel is honoured instantly even inside the arming window.
    pill.show_request("cfm_2", "Delete?", 30, learnable=False)
    pill._decide(False)
    assert replies[-1] == ("cfm_2", False, False)
    pill.close()


def test_engine_redirect_pause_and_standing_rule(tmp_path, monkeypatch):
    from zero_app.config import AppConfig
    import zero_app.config as config_mod
    from zero_app.engine import ZeroEngine

    monkeypatch.setattr(config_mod, "CONFIG_DIR", tmp_path)
    cfg = AppConfig()
    cfg.learn_from_approval_opt_in = True
    events = []
    engine = ZeroEngine(
        cfg_getter=lambda: cfg, capturer=None, uia=None, executor=None,
        on_event=events.append,
    )
    gen0 = engine.generation
    engine.redirect("")
    assert engine.generation == gen0 + 1
    engine.pause_task()
    assert engine.is_paused
    engine.resume_task()
    assert not engine.is_paused
    # Critical effects are never learned, even with opt-in.
    engine._learn_standing_rule("pay", "chrome.exe")
    assert engine._standing_rule_allows("pay", "chrome.exe") is False
    engine._learn_standing_rule("close", "chrome.exe")
    assert engine._standing_rule_allows("close", "chrome.exe") is True
    assert engine._standing_rule_allows("close", "notepad.exe") is False


def test_settings_safety_live_controls_exist(qapp, tmp_path, monkeypatch):
    import zero_app.settings_dialog as sd
    from zero_app.config import AppConfig
    from zero_app.quota import QuotaGuard

    monkeypatch.setattr(sd, "CONFIG_DIR", tmp_path)
    dlg = sd.SettingsDialog(AppConfig(), QuotaGuard(), lambda cfg, restart: None,
                            initial_tab=sd.TAB_SAFETY)
    for attr in ("barge_in_chk", "touch_pause_chk", "guide_chk", "standing_chk",
                 "learn_optin_chk", "live_feed_chk", "live_mode_combo",
                 "live_fps_spin", "live_mins_spin", "live_budget_spin", "rules_list"):
        assert hasattr(dlg, attr), attr
    assert dlg.live_feed_chk.isChecked() is False  # off by default (opt-in)
    dlg.close()
