"""Offline unit tests for zero_app.control (barge-in, guide, dry-run,
per-app permissions, standing rules).  Pure stdlib + pytest tmp dirs;
no Qt, network or Windows dependencies.
"""

from __future__ import annotations

import json
import threading

import pytest

from zero_app.control import (
    NEVER_LEARN_EFFECTS,
    AppPermission,
    AppPermissionStore,
    BargeInKind,
    DryRunPlanner,
    GuideSession,
    GuideStep,
    StandingRulesStore,
    TaskSteeringCoordinator,
    build_guide_steps,
    decide_with_rules,
    guide_only,
    parse_barge_in,
    parse_dry_run,
    parse_guide_query,
    parse_speculative,
)
from zero_app.grounding import ground
from zero_app.policy import (
    ActionRequest,
    Outcome,
    PolicyConfig,
    PolicyEngine,
    RiskTier,
)
from zero_app.privacy import PrivacyCenter


# ---------------------------------------------------------------------------
# 1. Barge-in parsing
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "stop", "ruko", "ruk jao", "band karo", "cancel", "cancel karo",
    "bas karo", "chhod do", "stop it", "please ruko",
])
def test_barge_in_stop_english_and_hinglish(text):
    result = parse_barge_in(text, task_running=True)
    assert result.kind is BargeInKind.STOP
    assert result.raw == text


def test_barge_in_targeted_close_is_not_stop():
    # "chrome band karo" closes Chrome; it is not "stop everything".
    assert parse_barge_in("chrome band karo").kind is BargeInKind.NONE
    assert parse_barge_in("chrome band karo", task_running=True).kind \
        is BargeInKind.REDIRECT


@pytest.mark.parametrize("text,task", [
    ("no, do open chrome instead", "open chrome"),
    ("no, open chrome instead", "open chrome"),
    ("wait, settings kholo", "settings kholo"),
    ("nahi, chrome kholo", "chrome kholo"),
    ("nahi settings kholo", "settings kholo"),
    ("stop, open notepad", "open notepad"),
    ("actually click send", "click send"),
    ("open chrome instead", "open chrome"),
])
def test_barge_in_redirect(text, task):
    result = parse_barge_in(text, task_running=True)
    assert result.kind is BargeInKind.REDIRECT
    assert result.new_task == task


@pytest.mark.parametrize("text,task", [
    ("after this, open chrome", "open chrome"),
    ("after that click send", "click send"),
    ("phir chrome kholo", "chrome kholo"),
    ("uske baad settings kholo", "settings kholo"),
    ("baad mein notepad kholo", "notepad kholo"),
    ("queue open chrome", "open chrome"),
])
def test_barge_in_queue(text, task):
    result = parse_barge_in(text, task_running=True)
    assert result.kind is BargeInKind.QUEUE
    assert result.new_task == task


@pytest.mark.parametrize("text,kind", [
    ("pause", BargeInKind.PAUSE),
    ("pause karo", BargeInKind.PAUSE),
    ("hold on", BargeInKind.PAUSE),
    ("resume", BargeInKind.RESUME),
    ("continue karo", BargeInKind.RESUME),
    ("aage badho", BargeInKind.RESUME),
    ("phir se chalao", BargeInKind.RESUME),
])
def test_barge_in_pause_resume(text, kind):
    assert parse_barge_in(text, task_running=True).kind is kind


def test_barge_in_plain_command_only_redirects_while_running():
    assert parse_barge_in("open chrome").kind is BargeInKind.NONE
    result = parse_barge_in("open chrome", task_running=True)
    assert result.kind is BargeInKind.REDIRECT
    assert result.new_task == "open chrome"


def test_barge_in_questions_and_guide_are_not_redirects():
    for text in ("where is the unmute button", "unmute button kahan hai",
                 "yes", "ok", "wait for me", "no thanks", ""):
        assert parse_barge_in(text, task_running=True).kind is BargeInKind.NONE


def test_coordinator_redirect_invalidates_generation():
    coord = TaskSteeringCoordinator()
    gen1 = coord.begin_task("open chrome")
    assert coord.is_current(gen1) and coord.should_continue(gen1)
    gen2 = coord.redirect("open settings")
    assert gen2 > gen1
    assert not coord.is_current(gen1)          # stale steps abort
    assert coord.is_current(gen2)
    assert coord.current_task == "open settings"


def test_coordinator_queue_pause_complete_stop():
    coord = TaskSteeringCoordinator()
    gen = coord.begin_task("task one")
    assert coord.queue_next("task two") == 1
    assert coord.queue_next("task three") == 2
    assert coord.pause() is True
    assert coord.paused and not coord.should_continue(gen)
    assert coord.is_current(gen)               # paused, not stale
    assert coord.resume() is True and coord.should_continue(gen)
    # A stale worker cannot complete the current task.
    assert coord.complete(generation=gen + 99) is None
    assert coord.current_task == "task one"
    assert coord.complete(generation=gen) == "task two"
    snap = coord.snapshot()
    assert snap.current_task == "task two"
    assert snap.queued_tasks == ["task three"]
    assert snap.running and not snap.paused
    coord.request_stop()
    snap = coord.snapshot()
    assert snap.current_task is None and snap.queued_tasks == []
    assert not snap.running
    assert coord.pause() is False              # nothing to pause


def test_coordinator_apply_barge_in():
    coord = TaskSteeringCoordinator()
    coord.begin_task("open chrome")
    snap = coord.apply_barge_in(parse_barge_in("phir settings kholo", True))
    assert snap.current_task == "open chrome"
    assert snap.queued_tasks == ["settings kholo"]
    snap = coord.apply_barge_in(parse_barge_in("nahi, notepad kholo", True))
    assert snap.current_task == "notepad kholo"
    assert snap.queued_tasks == ["settings kholo"]
    snap = coord.apply_barge_in(parse_barge_in("ruko", True))
    assert snap.current_task is None and snap.queued_tasks == []


def test_coordinator_thread_safety_smoke():
    coord = TaskSteeringCoordinator()
    coord.begin_task("seed")

    def hammer(n):
        for i in range(200):
            coord.queue_next(f"task {n}-{i}")
            coord.snapshot()
            coord.is_current(coord.generation)

    threads = [threading.Thread(target=hammer, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(coord.queued_tasks) == 8 * 200
    assert coord.current_task == "seed"


def test_speculative_plan_first_actionable_clause():
    plan = parse_speculative("open chrome and then search for")
    assert plan.is_actionable and plan.speculative
    assert plan.clause == "open chrome"
    assert plan.step is not None and plan.step.action == "open"
    assert 0 < plan.confidence < plan.step.confidence  # discounted
    hinglish = parse_speculative("chrome kholo phir")
    assert hinglish.is_actionable and hinglish.step.action == "open"
    assert not parse_speculative("umm what was").is_actionable
    assert not parse_speculative("").is_actionable


# ---------------------------------------------------------------------------
# 2. Guide mode
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,query", [
    ("where is unmute button", "unmute button"),
    ("where is the unmute button?", "unmute button"),
    ("unmute button kahan hai", "unmute button"),
    ("kahan hai settings", "settings"),
    ("show me the send button", "send button"),
    ("send button dikhao", "send button"),
    ("dikhao settings", "settings"),
    ("point to volume icon", "volume icon"),
])
def test_parse_guide_query(text, query):
    assert parse_guide_query(text) == query


@pytest.mark.parametrize("text", [
    "click unmute button", "unmute button dabao", "open settings",
    "send the email", "pehle dikhao chrome kholo", "what time is it", "",
])
def test_parse_guide_query_rejects_actions(text):
    assert parse_guide_query(text) is None


def test_guide_session_next_back_goto_progress():
    session = GuideSession(steps=[
        GuideStep("A", cx=10, cy=10), GuideStep("B", cx=20, cy=20),
        GuideStep("C", cx=30, cy=30),
    ], query="thing")
    assert session.progress_text() == "Step 1 of 3"
    assert session.current.label == "A" and session.is_first
    assert session.back() is None
    assert session.next().label == "B"
    assert session.progress_text() == "Step 2 of 3"
    assert session.next().label == "C" and session.is_last
    assert session.next() is None and session.current.label == "C"
    assert session.back().label == "B"
    assert session.goto(99).label == "C"       # clamped
    assert session.goto(-5).label == "A"
    assert len(session) == 3
    empty = GuideSession()
    assert empty.current is None and empty.progress_text() == "Step 0 of 0"
    assert empty.next() is None


ELEMENTS = [
    {"text": "Unmute", "role": "button", "rect": [100, 200, 180, 240],
     "source": "uia", "confidence": 0.95},
    {"text": "Send", "role": "button", "rect": [300, 200, 380, 240],
     "source": "uia", "confidence": 0.95},
]


def test_build_guide_steps_from_real_grounding():
    result = ground(ELEMENTS, "unmute", action="click")
    assert result.status == "ok"
    session = build_guide_steps(result)
    assert not session.needs_choice and len(session) == 1
    step = session.current
    assert step.label == "Unmute"
    assert (step.cx, step.cy) == (140, 220)
    assert step.rect == (100, 200, 180, 240)
    assert step.confidence > 0.5


def test_build_guide_steps_ambiguous_needs_choice():
    twins = [
        {"text": "Delete", "role": "button", "rect": [0, 0, 80, 40],
         "source": "uia", "confidence": 0.95},
        {"text": "Delete", "role": "button", "rect": [400, 0, 480, 40],
         "source": "uia", "confidence": 0.95},
    ]
    result = ground(twins, "delete", action="click")
    assert result.status == "ambiguous"
    session = build_guide_steps(result)
    assert session.needs_choice and len(session) >= 2
    labels = [s.label for s in session.steps]
    assert len(set(labels)) == len(labels)     # disambiguated labels
    assert session.steps[0].candidates          # candidates attached
    picked = session.choose(1)
    assert picked is not None and not session.needs_choice
    assert len(session) == 1 and session.current is picked


def test_build_guide_steps_tolerant_shapes():
    # to_dict() shape
    session = build_guide_steps(ground(ELEMENTS, "send").to_dict())
    assert session.current.label == "Send"
    # bare element dict with x/y/width/height
    session = build_guide_steps(
        {"name": "Volume", "x": 10, "y": 20, "width": 30, "height": 10})
    assert session.current.label == "Volume"
    assert (session.current.cx, session.current.cy) == (25, 25)
    # list of elements, None, not_found
    assert len(build_guide_steps(ELEMENTS)) == 1
    assert len(build_guide_steps(None)) == 0
    assert len(build_guide_steps(ground(ELEMENTS, "zzzzqqqq"))) == 0
    # hand-built ambiguous dict
    session = build_guide_steps({
        "status": "ambiguous", "query": "ok",
        "candidates": [
            {"text": "OK", "rect": [0, 0, 10, 10], "confidence": 0.8},
            {"text": "OK", "rect": [50, 0, 60, 10], "confidence": 0.79},
        ],
    })
    assert session.needs_choice and len(session) == 2


# ---------------------------------------------------------------------------
# 3. Dry-run
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,task", [
    ("dry run: open chrome", "open chrome"),
    ("dry-run open chrome", "open chrome"),
    ("preview open chrome then click send", "open chrome then click send"),
    ("show me what you would do: send the email", "send the email"),
    ("pehle dikhao chrome kholo", "chrome kholo"),
    ("chrome kholo pehle dikhao", "chrome kholo"),
])
def test_parse_dry_run(text, task):
    assert parse_dry_run(text) == task


@pytest.mark.parametrize("text", [
    "open chrome", "show me the send button", "preview", "dry run", "",
])
def test_parse_dry_run_rejects(text):
    assert parse_dry_run(text) is None


def test_dry_run_plan_policy_outcomes():
    plan = DryRunPlanner().plan("open chrome and then click send button")
    assert len(plan.steps) == 2
    first, second = plan.steps
    assert first.verb == "open" and first.policy_outcome == "allow"
    # Clicking "Send" is a send effect: sensitive, must confirm.
    assert second.effect == "send"
    assert second.tier is RiskTier.SENSITIVE
    assert second.policy_outcome == "confirm"
    assert plan.needs_confirmation and not plan.blocked
    summary = plan.summary_text()
    assert "Dry run" in summary and "nothing will be executed" in summary
    assert "confirm" in summary


def test_dry_run_hinglish_clauses_and_send():
    plan = DryRunPlanner().plan("chrome kholo phir message bhejo")
    assert [s.verb for s in plan.steps] == ["open", "send"]
    assert plan.steps[1].policy_outcome == "confirm"


def test_dry_run_grounded_confidence_and_coordinates():
    plan = DryRunPlanner().plan("click unmute", elements=ELEMENTS)
    step = plan.steps[0]
    assert step.confidence_label == "grounded"
    assert (step.cx, step.cy) == (140, 220)
    assert step.confidence > 0.5
    missing = DryRunPlanner().plan("click zzzzqqqq", elements=ELEMENTS)
    assert missing.steps[0].confidence_label == "low"
    assert missing.steps[0].cx is None
    ungrounded = DryRunPlanner().plan("click unmute")
    assert ungrounded.steps[0].confidence_label == "unknown"


def test_dry_run_blocked_app_and_custom_engine():
    engine = PolicyEngine(PolicyConfig(blocked_apps=["chrome"]))
    plan = DryRunPlanner().plan("open chrome", policy_engine=engine,
                                app="chrome")
    assert plan.steps[0].policy_outcome == "deny" and plan.blocked
    assert "blocked" in plan.summary_text()


# ---------------------------------------------------------------------------
# 4. Per-app permissions
# ---------------------------------------------------------------------------

def test_app_permission_persistence_roundtrip(tmp_path):
    path = tmp_path / "perms.json"
    store = AppPermissionStore(path)
    store.apply_choice("Chrome.exe", AppPermission.ALWAYS)
    store.apply_choice("banking", "just_show")
    store.apply_choice("casino", AppPermission.DENY)
    reopened = AppPermissionStore(path)
    assert reopened.get("chrome") is AppPermission.ALWAYS
    assert reopened.get("banking") is AppPermission.JUST_SHOW
    assert reopened.is_guide_only("banking")
    assert reopened.get("casino") is AppPermission.DENY
    row = reopened.list_apps()["chrome"]
    assert row["decision"] == "always" and row["ts"] > 0
    assert guide_only(AppPermission.JUST_SHOW)
    assert not guide_only(AppPermission.ALWAYS)


def test_app_permission_allow_once_is_session_only_and_consumed(tmp_path):
    path = tmp_path / "perms.json"
    store = AppPermissionStore(path)
    store.apply_choice("zoom", AppPermission.ALLOW_ONCE)
    assert store.get("zoom") is None                    # not persisted
    if path.exists():
        assert "zoom" not in json.loads(path.read_text())["apps"]
    resolved = store.resolve("zoom")
    assert resolved.permission is AppPermission.ALLOW_ONCE
    assert resolved.source == "session" and resolved.allowed
    assert store.resolve("zoom").permission is AppPermission.ALLOW_ONCE
    consumed = store.resolve("zoom", consume=True)
    assert consumed.permission is AppPermission.ALLOW_ONCE
    assert store.resolve("zoom").permission is None     # spent
    assert AppPermissionStore(path).resolve("zoom").permission is None


def test_app_permission_allow_once_downgrades_persisted(tmp_path):
    store = AppPermissionStore(tmp_path / "perms.json")
    store.apply_choice("zoom", AppPermission.ALWAYS)
    store.apply_choice("zoom", AppPermission.ALLOW_ONCE)
    assert store.resolve("zoom", consume=True).allowed
    assert store.resolve("zoom").permission is None     # always gone


def test_app_permission_privacy_sync_and_deny_wins(tmp_path):
    privacy = PrivacyCenter()
    store = AppPermissionStore(tmp_path / "perms.json")
    store.apply_choice("chrome", AppPermission.ALWAYS, privacy)
    assert privacy.capture_decision("chrome") == "allow"
    store.apply_choice("banking", AppPermission.JUST_SHOW, privacy)
    assert privacy.capture_decision("banking") == "ask"
    assert store.is_guide_only("banking", privacy)
    store.apply_choice("casino", AppPermission.DENY, privacy)
    assert privacy.capture_decision("casino") == "deny"
    # Privacy deny beats a stored always; privacy allow resolves to always.
    privacy.set_capture_consent("chrome", "deny")
    resolved = store.resolve("chrome", privacy)
    assert resolved.permission is AppPermission.DENY
    privacy.set_capture_consent("notes", "allow")
    resolved = store.resolve("notes", privacy)
    assert resolved.permission is AppPermission.ALWAYS
    assert resolved.source == "privacy"
    assert store.resolve("unknown-app", privacy).needs_prompt


def test_app_permission_corrupt_file_is_safe(tmp_path):
    path = tmp_path / "perms.json"
    path.write_text("{not json", encoding="utf-8")
    store = AppPermissionStore(path)
    assert store.resolve("chrome").permission is None
    store.apply_choice("chrome", "always")              # rewrites cleanly
    assert AppPermissionStore(path).get("chrome") is AppPermission.ALWAYS
    with pytest.raises(ValueError):
        store.apply_choice("chrome", "sometimes")


# ---------------------------------------------------------------------------
# 5. Standing rules
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("effect", sorted(NEVER_LEARN_EFFECTS))
def test_standing_rules_never_learn_blocklist(effect):
    store = StandingRulesStore()
    for tier in (RiskTier.ORDINARY, RiskTier.SENSITIVE, RiskTier.CRITICAL):
        learned, reason = store.learn(effect, "chrome", tier,
                                      explicit_opt_in=True)
        assert not learned and reason
    assert store.list_rules() == []


def test_standing_rules_critical_tier_never_learned():
    store = StandingRulesStore()
    learned, _ = store.learn("close", "chrome", RiskTier.CRITICAL,
                             explicit_opt_in=True)
    assert not learned
    # Aliases of blocked effects are blocked too.
    assert not store.learn("purchase", "chrome", RiskTier.ORDINARY,
                           explicit_opt_in=True)[0]
    assert not store.learn("secure_type", "chrome", RiskTier.ORDINARY,
                           explicit_opt_in=True)[0]


def test_standing_rules_sensitive_needs_opt_in_ordinary_ok():
    store = StandingRulesStore()
    assert not store.learn("download", "chrome", RiskTier.SENSITIVE)[0]
    assert store.learn("download", "chrome", RiskTier.SENSITIVE,
                       explicit_opt_in=True)[0]
    assert store.learn("type", "notepad", RiskTier.ORDINARY)[0]
    assert not store.learn("none", "chrome", RiskTier.READ_ONLY)[0]
    assert {(r.effect, r.app) for r in store.list_rules()} == {
        ("download", "chrome"), ("type", "notepad")}


def test_standing_rules_persistence_revoke_and_tamper(tmp_path):
    path = tmp_path / "rules.json"
    store = StandingRulesStore(path)
    store.learn("download", "chrome", RiskTier.SENSITIVE,
                explicit_opt_in=True, source="approval")
    store.learn("close", "", RiskTier.SENSITIVE, explicit_opt_in=True)
    reopened = StandingRulesStore(path)
    assert reopened.match("download", "chrome") is not None
    assert reopened.match("download", "firefox") is None   # app-scoped
    assert reopened.match("close", "anything") is not None  # agnostic
    assert reopened.to_policy_overrides() == {"close": "allow"}
    assert reopened.revoke("download", "chrome") is True
    assert reopened.revoke("download", "chrome") is False
    assert StandingRulesStore(path).match("download", "chrome") is None
    # A tampered file cannot smuggle in a pay rule.
    path.write_text(json.dumps({"version": 1, "rules": [
        {"effect": "pay", "app": "chrome", "tier": "ordinary"},
        {"effect": "download", "app": "chrome", "tier": "sensitive"},
    ]}), encoding="utf-8")
    assert [r.effect for r in StandingRulesStore(path).list_rules()] == \
        ["download"]
    path.write_text("garbage", encoding="utf-8")           # corrupt-safe
    assert StandingRulesStore(path).list_rules() == []


def test_decide_with_rules_upgrades_confirm_only_on_app_match():
    events = []
    store = StandingRulesStore(audit=events.append)
    engine = PolicyEngine()
    request = ActionRequest(verb="download", target="report.pdf",
                            app="chrome", user_text="download report")
    assert engine.decide(request).outcome is Outcome.CONFIRM
    assert decide_with_rules(store, engine, request).outcome is Outcome.CONFIRM
    store.learn("download", "chrome", RiskTier.SENSITIVE,
                explicit_opt_in=True)
    decision = store.decide_with_rules(engine, request)
    assert decision.outcome is Outcome.ALLOW
    assert "standing rule" in decision.reason
    assert store.match("download", "chrome").uses == 1
    # Same effect, different app: rule does not apply.
    other = ActionRequest(verb="download", target="report.pdf",
                          app="firefox", user_text="download report")
    assert store.decide_with_rules(engine, other).outcome is Outcome.CONFIRM
    kinds = [e["kind"] for e in events]
    assert "standing_rule_learned" in kinds
    assert "standing_rule_applied" in kinds
    store.revoke("download", "chrome")
    assert events[-1]["kind"] == "standing_rule_revoked"
    assert store.decide_with_rules(engine, request).outcome is Outcome.CONFIRM


def test_decide_with_rules_never_overrides_deny_or_critical():
    store = StandingRulesStore()
    store.learn("download", "", RiskTier.SENSITIVE, explicit_opt_in=True)
    blocked = PolicyEngine(PolicyConfig(blocked_apps=["chrome"]))
    request = ActionRequest(verb="download", app="chrome",
                            user_text="download it")
    assert store.decide_with_rules(blocked, request).outcome is Outcome.DENY
    # Send always confirms; no rule can exist for it.
    send = ActionRequest(verb="send", target="email", app="chrome",
                         user_text="send email")
    assert store.decide_with_rules(PolicyEngine(), send).outcome \
        is Outcome.CONFIRM


def test_standing_rule_audit_log_object(tmp_path):
    from zero_app.policy import AuditLog
    audit = AuditLog(tmp_path / "audit.jsonl")
    store = StandingRulesStore(audit=audit)
    store.learn("type", "notepad", RiskTier.ORDINARY)
    lines = (tmp_path / "audit.jsonl").read_text().strip().splitlines()
    assert json.loads(lines[0])["kind"] == "standing_rule_learned"
