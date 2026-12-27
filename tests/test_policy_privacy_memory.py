"""Offline unit tests for policy engine, privacy centre and memory vault.

Pure stdlib + pytest tmp dirs; no Windows, network or GUI dependencies.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from zero_app.memory_vault import MemoryVault
from zero_app.policy import (
    ActionRequest,
    AuditLog,
    CheckpointJournal,
    Outcome,
    PolicyConfig,
    PolicyEngine,
    RiskTier,
    classify,
)
from zero_app.privacy import (
    DataFlowLedger,
    PrivacyCenter,
    PrivacyError,
    is_cloud_provider,
    is_local_provider,
    luhn_valid,
    redact_text,
    redact_with_report,
)


def req(verb="click", **kw):
    return ActionRequest(verb=verb, **kw)


# ---------------------------------------------------------------------------
# Policy: classification
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("verb,kw,tier,effect", [
    ("read", {}, RiskTier.READ_ONLY, "none"),
    ("screenshot", {}, RiskTier.READ_ONLY, "none"),
    ("open", {"target": "Notepad"}, RiskTier.ORDINARY, "none"),
    ("click", {"target": "File menu"}, RiskTier.ORDINARY, "none"),
    ("click", {"target": "Send"}, RiskTier.SENSITIVE, "send"),
    ("click", {"target": "Pay now"}, RiskTier.CRITICAL, "pay"),
    ("click", {"target": "Delete"}, RiskTier.CRITICAL, "delete"),
    ("click", {"target": "I agree"}, RiskTier.CRITICAL, "agree"),
    ("send", {}, RiskTier.SENSITIVE, "send"),
    ("upload", {}, RiskTier.SENSITIVE, "upload"),
    ("close_window", {}, RiskTier.SENSITIVE, "close"),
    ("close_tab", {"metadata": {"unsaved_changes": True}}, RiskTier.CRITICAL, "close"),
    ("pay", {}, RiskTier.CRITICAL, "pay"),
    ("delete", {}, RiskTier.CRITICAL, "delete"),
    ("run", {}, RiskTier.CRITICAL, "run"),
    ("agree", {}, RiskTier.CRITICAL, "agree"),
    ("type", {"target": "search box"}, RiskTier.ORDINARY, "type"),
    ("type", {"target": "message box", "app": "WhatsApp"}, RiskTier.SENSITIVE, "type"),
    ("type", {"target": "password field"}, RiskTier.CRITICAL, "type_secure"),
    ("type", {"metadata": {"secure_field": True}}, RiskTier.CRITICAL, "type_secure"),
    ("frobnicate", {}, RiskTier.SENSITIVE, "unknown"),
])
def test_classify(verb, kw, tier, effect):
    assert classify(req(verb, **kw)) == (tier, effect)


def test_explicit_effect_wins_and_aliases_fold():
    tier, effect = classify(req("click", target="OK", effect="purchase"))
    assert (tier, effect) == (RiskTier.CRITICAL, "pay")
    tier, effect = classify(req("click", effect="grant"))
    assert (tier, effect) == (RiskTier.CRITICAL, "agree")


def test_action_request_validation():
    with pytest.raises(ValueError):
        ActionRequest(verb="")
    with pytest.raises(ValueError):
        ActionRequest(verb="click", source="carrier-pigeon")
    r = ActionRequest(source="mcp", verb="Click", metadata={"provider": "gemini:flash"})
    assert r.verb == "click" and r.provider_spec == "gemini:flash"


# ---------------------------------------------------------------------------
# Policy: decisions
# ---------------------------------------------------------------------------

def test_read_only_and_ordinary_voice_allowed():
    engine = PolicyEngine()
    assert engine.decide(req("read")).outcome is Outcome.ALLOW
    assert engine.decide(req("open", target="Notepad")).allowed


def test_sensitive_and_critical_confirm_even_when_autonomous():
    engine = PolicyEngine(PolicyConfig(autonomous=True, confirmations=False))
    for verb in ("send", "upload", "close_window", "pay", "delete", "run", "agree"):
        decision = engine.decide(req(verb))
        assert decision.outcome is Outcome.CONFIRM, verb
        assert "autonomous" in decision.reason


def test_per_effect_override_can_allow_or_deny():
    engine = PolicyEngine(PolicyConfig(
        autonomous=True,
        per_effect_overrides={"send": "allow", "pay": "deny", "purchase": "deny"},
    ))
    assert engine.decide(req("send")).allowed
    assert engine.decide(req("pay")).denied
    # Critical without an override still confirms.
    assert engine.decide(req("delete")).requires_confirmation


def test_override_validation():
    with pytest.raises(ValueError):
        PolicyConfig(per_effect_overrides={"send": "maybe"})


def test_external_sources_confirm_ordinary_unless_autonomous():
    engine = PolicyEngine()
    for source in ("mcp", "remote", "plugin"):
        assert engine.decide(req("open", source=source)).requires_confirmation
    assert engine.decide(req("open", source="routine")).allowed
    auto = PolicyEngine(PolicyConfig(autonomous=True))
    assert auto.decide(req("open", source="remote")).allowed
    no_conf = PolicyEngine(PolicyConfig(confirmations=False))
    assert no_conf.decide(req("open", source="mcp")).allowed


def test_blocked_apps_deny_and_cannot_be_overridden():
    engine = PolicyEngine(PolicyConfig(
        autonomous=True,
        blocked_apps=["KeePass.exe", "banking"],
        per_effect_overrides={"send": "allow"},
    ))
    assert engine.decide(req("read", app="keepass")).denied
    assert engine.decide(req("send", app="C:\\Apps\\KeePass.exe")).denied
    assert engine.decide(req("open", app="Notepad")).allowed


def test_local_only_denies_cloud_provider():
    engine = PolicyEngine(PolicyConfig(local_only=True))
    assert engine.decide(req("read", provider_spec="gemini:flash")).denied
    assert engine.decide(req("read", provider_spec="ollama:qwen3-vl")).allowed
    assert engine.decide(req("read", provider_spec="custom",
                             metadata={"base_url": "http://127.0.0.1:1234/v1"})).allowed
    assert engine.decide(req("read", provider_spec="custom",
                             metadata={"base_url": "https://api.example.com/v1"})).denied
    # No provider involved -> local-only does not block local actions.
    assert engine.decide(req("open")).allowed


def test_refused_intent_denies_even_with_override():
    engine = PolicyEngine(PolicyConfig(
        autonomous=True, per_effect_overrides={"send": "allow", "pay": "allow"}))
    assert engine.decide(req("send"), user_text="do not send it").denied
    assert engine.decide(req("pay"), user_text="mat kharido, sirf price dekho").denied
    # A later explicit yes wins over an earlier refusal (IntentScope semantics).
    assert engine.decide(req("send"), user_text="don't send yet. ok now send it").allowed
    # user_text on the request itself is honoured too.
    assert engine.decide(req("delete", user_text="never delete that file")).denied


def test_unknown_verb_confirms():
    decision = PolicyEngine(PolicyConfig(autonomous=True)).decide(req("frobnicate"))
    assert decision.requires_confirmation and decision.tier is RiskTier.SENSITIVE


def test_config_round_trip():
    cfg = PolicyConfig(autonomous=True, blocked_apps=["x.exe"],
                       per_effect_overrides={"share": "allow"}, local_only=True)
    restored = PolicyConfig.from_dict(cfg.to_dict())
    assert restored == cfg
    assert restored.per_effect_overrides == {"send": "allow"}


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------

def test_audit_log_records_scrubs_and_queries(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    engine = PolicyEngine()
    request = req("send", app="Gmail", text="key sk-abcdefghijklmnopqrstuvwx")
    log.log_decision(request, engine.decide(request))
    log.record({"kind": "note", "api_key": "supersecretvalue", "msg": "hi a@b.com"})
    rows = log.tail(10)
    assert len(rows) == 2
    blob = json.dumps(rows)
    assert "sk-abcdefghijklmnopqrstuvwx" not in blob
    assert "supersecretvalue" not in blob and "a@b.com" not in blob
    assert log.query(outcome="confirm")[0]["decision"]["effect"] == "send"
    assert log.query(app="gmail")
    assert log.query(kind="note")
    assert log.query(text_contains="policy_decision")
    assert log.query(since="2999-01-01") == []


def test_audit_log_rotation(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl", max_bytes=1024, backups=2)
    for i in range(60):
        log.record({"kind": "x", "i": i, "pad": "y" * 40})
    assert (tmp_path / "audit.jsonl.1").exists()
    assert log.tail(1)[0]["i"] == 59
    assert log.path.stat().st_size <= 1024 + 200


# ---------------------------------------------------------------------------
# Checkpoint / undo journal
# ---------------------------------------------------------------------------

def test_undo_redo_stack_and_redo_invalidation():
    journal = CheckpointJournal()
    done = []
    journal.push("first", undo_fn=lambda: done.append("undo1") or "undid first",
                 redo_fn=lambda: done.append("redo1") or "redid first")
    journal.push("second", undo_fn=lambda: "undid second")
    assert journal.can_undo and journal.labels() == ["first", "second"]
    assert journal.undo_last() == (True, "undid second")
    assert journal.undo_last() == (True, "undid first")
    assert journal.can_redo
    assert journal.redo_last() == (True, "redid first")
    assert done == ["undo1", "redo1"]
    journal.push("third", undo_fn=lambda: "x")
    assert not journal.can_redo
    assert CheckpointJournal().undo_last() == (False, "")


def test_undo_failure_and_missing_callable_are_honest():
    journal = CheckpointJournal()
    journal.push("boom", undo_fn=lambda: (_ for _ in ()).throw(RuntimeError("nope")))
    ok, msg = journal.undo_last()
    assert not ok and "boom" in msg
    journal.push("metadata only", metadata={"file": "a.txt"})
    ok, msg = journal.undo_last()
    assert not ok and "no undo action" in msg


def test_journal_persistence_is_metadata_only(tmp_path):
    path = tmp_path / "journal.json"
    journal = CheckpointJournal()
    journal.push("typed greeting", undo_fn=lambda: "undid",
                 metadata={"api_key": "sk-abcdefghijklmnopqrstuvwx"})
    journal.save(path)
    raw = path.read_text(encoding="utf-8")
    assert "sk-abcdefghijklmnopqrstuvwx" not in raw
    restored = CheckpointJournal.load(path)
    assert restored.labels() == ["typed greeting"]
    ok, msg = restored.undo_last()
    assert not ok and "did not survive" in msg
    assert CheckpointJournal.load(tmp_path / "missing.json").labels() == []


def test_journal_max_entries():
    journal = CheckpointJournal(max_entries=3)
    for i in range(5):
        journal.push(f"e{i}")
    assert journal.labels() == ["e2", "e3", "e4"]


# ---------------------------------------------------------------------------
# Privacy: local-only gate
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("spec,local", [
    ("fake:demo", True), ("ollama:qwen3-vl", True), ("lmstudio:local", True),
    ("vllm:model", True), ("local:model", True),
    ("gemini:gemini-2.5-flash", False), ("groq:meta-llama/llama-4-scout-17b-16e-instruct", False),
    ("nvidia:nemotron", False), ("openai:gpt-5", False),
    ("anthropic:claude", False), ("some-new-cloud:model", False),
    ("custom", False),
    ("custom:http://127.0.0.1:1234/v1", True),
    ("custom:http://localhost:11434", True),
    ("custom:https://api.example.com/v1", False),
    ("custom:http://192.168.1.50:1234/v1", False),  # LAN is not loopback
    ("http://127.0.0.1:8080/v1", True),
    ("https://generativelanguage.googleapis.com", False),
    ("", False),
])
def test_is_local_provider(spec, local):
    assert is_local_provider(spec) is local
    assert is_cloud_provider(spec) is (not local)


def test_local_vendor_pointed_at_remote_url_is_cloud():
    assert not is_local_provider("ollama:model", base_url="https://gpu.example.com")
    assert is_local_provider({"vendor": "custom", "base_url": "http://localhost:1234"})


def test_privacy_center_local_only_gate():
    centre = PrivacyCenter(local_only=True)
    assert centre.is_cloud_provider_allowed("ollama:qwen")
    assert not centre.is_cloud_provider_allowed("gemini:flash")
    with pytest.raises(PrivacyError):
        centre.assert_provider_allowed("groq:llama")
    open_centre = PrivacyCenter(local_only=False)
    assert open_centre.is_cloud_provider_allowed("gemini:flash")


# ---------------------------------------------------------------------------
# Privacy: redaction
# ---------------------------------------------------------------------------

def test_redact_email_phone_card_jwt_keys_otp():
    text = (
        "mail tasir@example.com, call +91 98765 43210 or (415) 555-0132, "
        "card 4111 1111 1111 1111, otp is 482913, "
        "key sk-abcdefghijklmnopqrstuvwx, "
        "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturepart123, "
        "password=hunter2secret"
    )
    clean, counts = redact_with_report(text)
    for secret in ("tasir@example.com", "98765", "555-0132", "4111",
                   "482913", "sk-abcdefghijklmnopqrstuvwx", "eyJhbGci",
                   "hunter2secret"):
        assert secret not in clean, secret
    assert counts["email"] == 1 and counts["card"] == 1 and counts["otp"] == 1
    assert counts["phone"] >= 2


def test_redact_leaves_non_card_numbers_and_plain_text():
    assert luhn_valid("4111111111111111")
    assert not luhn_valid("4111111111111112")
    clean = redact_text("order 1234 5678 9012 3456 shipped in 2026, 3 items")
    assert "1234 5678 9012 3456" in clean  # not Luhn-valid -> not a card
    assert redact_text("open notepad and write hello") == "open notepad and write hello"


def test_should_redact_default_and_toggle():
    centre = PrivacyCenter()
    assert centre.should_redact is True
    assert "a@b.com" not in centre.redact("mail a@b.com")
    centre.should_redact = False
    assert centre.redact("mail a@b.com") == "mail a@b.com"
    # Explicit redact_text always redacts regardless of the toggle.
    assert "a@b.com" not in redact_text("mail a@b.com")


# ---------------------------------------------------------------------------
# Privacy: capture consent + ledger + dashboard
# ---------------------------------------------------------------------------

def test_capture_consent_matching_and_deny_wins():
    centre = PrivacyCenter(capture_allow=["Notepad.exe"], capture_deny=["bank*"],
                           capture_ask=["chrome"])
    assert centre.capture_decision(app="notepad") == "allow"
    assert centre.capture_decision(exe=r"C:\Windows\notepad.exe") == "allow"
    assert centre.capture_decision(title="My Bank - login") == "deny"
    assert centre.capture_decision(app="chrome") == "ask"
    assert centre.capture_decision(app="unknown-app") == "ask"  # default
    centre.set_capture_consent("notepad", "deny")
    assert centre.capture_decision(app="notepad") == "deny"
    assert centre.remove_capture_consent("notepad")
    assert centre.capture_decision(app="notepad") == "ask"
    with pytest.raises(ValueError):
        centre.set_capture_consent("x", "maybe")
    assert PrivacyCenter(default_capture="deny").capture_decision(app="x") == "deny"


def test_data_flow_ledger_summary_and_persistence(tmp_path):
    path = tmp_path / "flow.jsonl"
    ledger = DataFlowLedger(path)
    ledger.record("gemini:flash", "screen understanding", "screenshot", 50_000, app="chrome")
    ledger.record("ollama:qwen", "screen understanding", "screenshot", 40_000, app="chrome")
    ledger.record("gemini:flash", "transcription", "audio", 10_000)
    summary = ledger.summary()
    assert summary["total_events"] == 3 and summary["total_bytes"] == 100_000
    assert summary["cloud_bytes"] == 60_000 and summary["local_bytes"] == 40_000
    assert summary["by_modality"]["screenshot"] == {"events": 2, "bytes": 90_000}
    assert summary["by_provider"]["gemini:flash"]["local"] is False
    reloaded = DataFlowLedger(path)
    assert reloaded.summary()["total_events"] == 3
    assert len(reloaded.tail(2)) == 2


def test_privacy_center_records_and_dashboard(tmp_path):
    centre = PrivacyCenter(local_only=True,
                           ledger=DataFlowLedger(tmp_path / "flow.jsonl"))
    centre.record_data_flow("ollama:qwen", "vision", "screenshot", 1234, app="notepad")
    with pytest.raises(PrivacyError):
        centre.record_data_flow("gemini:flash", "vision", "screenshot", 1234)
    model = centre.dashboard_model()
    assert model["local_only"] is True and model["should_redact"] is True
    assert model["data_flow"]["total_bytes"] == 1234
    assert model["cloud_providers_used"] == []
    assert model["capture"]["default"] == "ask"


def test_privacy_center_persistence(tmp_path):
    path = tmp_path / "privacy.json"
    PrivacyCenter(local_only=True, capture_deny=["keepass"]).save(path)
    loaded = PrivacyCenter.load(path)
    assert loaded.local_only and loaded.capture_decision(app="keepass") == "deny"
    assert PrivacyCenter.load(tmp_path / "missing.json").local_only is False


# ---------------------------------------------------------------------------
# Memory vault
# ---------------------------------------------------------------------------

@pytest.fixture()
def vault(tmp_path):
    return MemoryVault(tmp_path / "vault")


def test_preferences_crud_and_approval(vault):
    record = vault.set_preference("Reply Style", "short and warm",
                                  source="user", approved=True)
    assert record["key"] == "reply style" and record["approved"]
    vault.set_preference("inferred city", "Pune", source="model", approved=False)
    assert vault.get_preference("reply style") == "short and warm"
    assert vault.get_preference("inferred city", approved_only=True) is None
    assert vault.approve_preference("inferred city")
    assert vault.get_preference("inferred city", approved_only=True) == "Pune"
    assert [p["key"] for p in vault.list_preferences(approved_only=True)] == [
        "inferred city", "reply style"]
    assert vault.delete_preference("reply style")
    assert not vault.delete_preference("reply style")
    with pytest.raises(ValueError):
        vault.set_preference("  ", "x")


def test_vault_persists_and_scrubs_on_write(tmp_path):
    vault = MemoryVault(tmp_path)
    vault.set_preference("contact", "mail me at tasir@example.com", approved=True)
    vault.record_task("sent key sk-abcdefghijklmnopqrstuvwx to a@b.com")
    vault.add_app_note("chrome", "password=hunter2secret")
    raw = (tmp_path / "memory_vault.json").read_text(encoding="utf-8")
    for secret in ("tasir@example.com", "sk-abcdefghijklmnopqrstuvwx",
                   "a@b.com", "hunter2secret"):
        assert secret not in raw
    reloaded = MemoryVault(tmp_path)
    assert reloaded.get_preference("contact") == "mail me at [EMAIL_REDACTED]"
    assert reloaded.inspect()["tasks"] == 1


def test_task_history_search_and_forget(vault):
    now = datetime.now(timezone.utc)
    old = vault.record_task("opened notepad", app="Notepad.exe",
                            timestamp=now - timedelta(days=10))
    vault.record_task("sent email to team", outcome="delivered", app="gmail",
                      tags=["email"], timestamp=now - timedelta(days=1))
    recent = vault.record_task("sent invoice", app="gmail", tags=["email", "billing"],
                               timestamp=now)
    assert [t["id"] for t in vault.search_tasks("sent")] == [
        recent["id"], vault.search_tasks(app="gmail")[1]["id"]]
    assert len(vault.search_tasks(tag="email")) == 2
    assert len(vault.search_tasks(since=now - timedelta(days=2))) == 2
    assert vault.get_task(old["id"])["app"] == "notepad"
    assert vault.forget_task(old["id"]) and not vault.forget_task(old["id"])
    assert vault.forget_tasks(query="invoice") == 1
    assert vault.forget_tasks(before=now + timedelta(days=1)) == 1
    with pytest.raises(ValueError):
        vault.forget_tasks()
    with pytest.raises(ValueError):
        vault.record_task("   ")


def test_app_notes_crud(vault):
    first = vault.add_app_note("Chrome.exe", "work profile is default")
    vault.add_app_note("chrome", "downloads go to D drive")
    assert len(vault.get_app_notes("chrome")) == 2
    assert vault.delete_app_note("chrome", first["id"])
    assert [n["note"] for n in vault.get_app_notes("CHROME")] == [
        "downloads go to D drive"]
    vault.set_app_note("chrome", "only note now")
    assert len(vault.get_app_notes("chrome")) == 1
    assert vault.clear_app_notes("chrome") == 1
    assert vault.list_app_notes() == {}


def test_export_import_delete_all_inspect(vault, tmp_path):
    vault.set_preference("theme", "dark", approved=True)
    vault.record_task("did a thing")
    vault.add_app_note("notepad", "scratchpad")
    exported = vault.export_json(tmp_path / "export.json")
    assert json.loads(exported)["preferences"]["theme"]["value"] == "dark"
    assert (tmp_path / "export.json").exists()
    info = vault.inspect()
    assert info["preferences"] == 1 and info["approved_preferences"] == 1
    assert info["tasks"] == 1 and info["apps_with_notes"] == ["notepad"]

    other = MemoryVault(tmp_path / "other")
    other.import_json(exported)
    assert other.get_preference("theme") == "dark"
    other.delete_all()
    assert other.inspect()["tasks"] == 0
    assert other.list_preferences() == []
    # Import re-scrubs hand-edited exports.
    other.import_json({"preferences": {"k": {"key": "k", "value": "a@b.com",
                                             "source": "user", "approved": True}}})
    assert other.get_preference("k") == "[EMAIL_REDACTED]"


def test_corrupt_vault_is_preserved_and_recovered(tmp_path):
    (tmp_path / "memory_vault.json").write_text("{not json", encoding="utf-8")
    vault = MemoryVault(tmp_path)
    assert vault.inspect()["recovered_from_corruption"] is True
    assert list(tmp_path.glob("memory_vault.json.corrupt-*"))
    vault.set_preference("theme", "dark", approved=True)
    assert MemoryVault(tmp_path).get_preference("theme") == "dark"


def test_atomic_write_leaves_no_tmp(vault, tmp_path):
    vault.set_preference("theme", "dark")
    assert not list(Path(vault.base_dir).glob("*.tmp"))
