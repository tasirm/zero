"""Offline unit tests for features #16-#25 and complete build health."""

from __future__ import annotations

import tempfile
import threading
from pathlib import Path

from freefall_win.assistant_tools import (
    AliasStore,
    NotesAndTimers,
    UndoJournal,
    battery_info,
    ram_info,
    system_health_summary,
)
from freefall_win.memory_store import ConversationMemory
from freefall_win.power_guard import PowerGuard


def test_notes_and_timer():
    with tempfile.TemporaryDirectory() as td:
        nt = NotesAndTimers(Path(td) / "notes.json")
        nt.add_note("call Alex tomorrow")
        notes = nt.list_notes(5)
        assert len(notes) == 1 and "Alex" in notes[0]["text"]

        fired = threading.Event()
        got = []
        pretty = nt.set_timer(0.15, "stretch", on_fire=lambda m: (got.append(m), fired.set()))
        assert pretty == "1s"
        assert fired.wait(timeout=3.0)
        assert got == ["stretch"]
        nt.cancel_all_timers()


def test_undo_journal_lifo():
    uj = UndoJournal()
    log = []
    uj.push("step 1", lambda: (log.append(1) or "undid 1"))
    uj.push("step 2", lambda: (log.append(2) or "undid 2"))
    ok, msg = uj.undo_last()
    assert ok and msg == "undid 2"
    ok2, msg2 = uj.undo_last()
    assert ok2 and msg2 == "undid 1"
    ok3, _ = uj.undo_last()
    assert not ok3


def test_alias_store_defaults_and_custom():
    with tempfile.TemporaryDirectory() as td:
        st = AliasStore(Path(td) / "aliases.json")
        assert st.match("study mode") is not None
        st.set_alias("coding time", ["open vs code", "mute"])
        assert st.match("Coding Time!") == ["open vs code", "mute"]


def test_conversation_memory_summary():
    mem = ConversationMemory()
    mem.record("open edge", "opened msedge", app="msedge.exe")
    mem.record("search python", "searched google", url="https://google.com")
    s = mem.summary_prompt()
    assert "open edge" in s and "last_app=msedge.exe" in s
    mem.clear()
    assert mem.summary_prompt() == ""


def test_power_guard_and_system_health():
    b = battery_info()
    r = ram_info()
    assert 0 <= b["percent"] <= 100
    assert r["total_gb"] > 0
    summary = system_health_summary()
    assert "RAM:" in summary
    ev = PowerGuard().evaluate(1.5)
    assert ev["mode"] in ("normal", "low_battery", "idle_saver")
    assert 0.5 <= ev["fps"] <= 1.5
