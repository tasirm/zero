"""Live control cores for Zero: barge-in, guide mode, dry-run, per-app
permissions and standing rules learned from approval.

Pure stdlib, no Qt / Windows / network imports, so every rule here is
unit-testable anywhere.  This module is the *decision* layer only:

* :func:`parse_barge_in` + :class:`TaskSteeringCoordinator` — steering a
  running task by voice (stop / redirect / queue / pause / resume, English
  and Hinglish) with a generation counter so stale steps abort.
* :func:`parse_guide_query` + :class:`GuideSession` — "show me where X is"
  without clicking: ordered highlight steps, ambiguity becomes a choice.
* :func:`parse_dry_run` + :class:`DryRunPlanner` — preview what *would*
  happen (verb, target, effect, tier, policy outcome, confidence) and
  never execute anything.
* :class:`AppPermissionStore` — per-app allow-once / always / just-show /
  deny, persisted, combined with :class:`~zero_app.privacy.PrivacyCenter`
  capture consent.
* :class:`StandingRulesStore` — learn "always allow this effect in this
  app" from approvals, with a hard blocklist: critical effects
  (pay/delete/send/type_secure/run/upload/agree) are *never* learned, and
  sensitive effects need explicit opt-in.

Wiring order for a spoken utterance (parent / router):
dry-run parse -> guide parse -> barge-in parse (when a task is running)
-> normal routing.  Dry-run first because "pehle dikhao X" contains the
guide verb ``dikhao``; guide before barge-in because "where is X" while a
task runs is a question, not a redirect.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

try:  # Package import (normal) with a plain-module fallback for tooling.
    from .policy import (
        ActionRequest,
        Decision,
        Outcome,
        PolicyEngine,
        RiskTier,
        classify,
        normalize_effect,
    )
    from .teach_mode import SemanticStep, parse_command
except ImportError:  # pragma: no cover
    from policy import (  # type: ignore
        ActionRequest,
        Decision,
        Outcome,
        PolicyEngine,
        RiskTier,
        classify,
        normalize_effect,
    )
    from teach_mode import SemanticStep, parse_command  # type: ignore

__all__ = [
    # Barge-in / steering
    "BargeInKind", "BargeIn", "parse_barge_in",
    "SteeringSnapshot", "TaskSteeringCoordinator",
    "SpeculativePlan", "parse_speculative",
    # Guide mode
    "GuideStep", "GuideSession", "parse_guide_query",
    "build_guide_steps", "guide_session_from_grounding",
    # Dry-run
    "PlannedStep", "DryRunPlan", "DryRunPlanner", "parse_dry_run",
    # Per-app permissions
    "AppPermission", "ResolvedPermission", "AppPermissionStore",
    "guide_only",
    # Standing rules
    "NEVER_LEARN_EFFECTS", "StandingRule", "StandingRulesStore",
    "decide_with_rules",
]


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _clean(text: Any) -> str:
    return " ".join(str(text or "").strip().split())


def _norm_app(value: Any) -> str:
    """Same normalisation as privacy/policy: basename, no ``.exe``, lower."""
    s = str(value or "").strip().lower().replace("\\", "/").rsplit("/", 1)[-1]
    if s.endswith(".exe"):
        s = s[:-4]
    return " ".join(s.split())


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, path)


def _load_json(path: Optional[Path]) -> dict[str, Any]:
    """Corrupt-safe JSON load: missing/corrupt/non-dict -> ``{}``."""
    if path is None:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# 1. Barge-in parsing + task steering
# ---------------------------------------------------------------------------

class BargeInKind(str, Enum):
    STOP = "stop"
    REDIRECT = "redirect"
    QUEUE = "queue"
    PAUSE = "pause"
    RESUME = "resume"
    NONE = "none"


@dataclass
class BargeIn:
    """Parsed steering intent. ``new_task`` is set for redirect/queue."""

    kind: BargeInKind
    new_task: str = ""
    raw: str = ""

    @property
    def text(self) -> str:
        return self.new_task

    @property
    def is_steering(self) -> bool:
        return self.kind is not BargeInKind.NONE

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind.value, "new_task": self.new_task,
                "raw": self.raw}


_STOP_EXACT = frozenset({
    "stop", "stop it", "stop that", "stop this", "stop karo", "stop kar do",
    "stop everything", "halt", "abort", "cancel", "cancel karo",
    "cancel kar do", "cancel that", "cancel it", "cancel this",
    "ruko", "ruk", "ruk jao", "rukjao", "ruk ja", "bas", "bas karo",
    "band karo", "band kar do", "chhod do", "chhodo", "rehne do",
    "mat karo", "enough",
})
_PAUSE_EXACT = frozenset({
    "pause", "pause karo", "pause kar do", "pause it", "pause that",
    "pause this", "hold", "hold on", "wait", "thodi der ruko",
    "ek minute ruko", "ek second ruko",
})
_RESUME_EXACT = frozenset({
    "resume", "resume karo", "resume kar do", "continue", "continue karo",
    "aage badho", "phir se chalao", "phir se shuru karo", "phir se start karo",
    "wapas chalao", "chalao",
})
# Words that make an extracted fragment look like an actionable task.
_ACTION_WORDS = frozenset({
    "open", "launch", "click", "tap", "press", "type", "write", "send",
    "close", "search", "play", "scroll", "select", "choose", "show",
    "kholo", "khol", "dabao", "daba", "likho", "bhejo", "bhej", "chalao",
    "band", "badhao", "kam", "karo", "kar", "lagao", "sunao", "bolo",
})

_QUEUE_RES = (
    re.compile(r"^(?:after this|after that|afterwards|then after this|"
               r"when (?:this|that) (?:is )?done|next up)\b[,:]?\s+(.+)$", re.I),
    re.compile(r"^next\s*,\s*(.+)$", re.I),
    re.compile(r"^then\b[,:]?\s+(.+)$", re.I),
    re.compile(r"^(?:uske baad|iske baad|uske bad|baad mein|baad me|"
               r"phir|fir)\b[,:]?\s+(.+)$", re.I),
    re.compile(r"^queue(?: up)?\b[,:]?\s+(.+)$", re.I),
    re.compile(r"^(.+?)\s+after this$", re.I),
)
_REDIRECT_RES = (
    # "no, do X instead" / "nahi, X" / "wait, X karo" / "stop, X" ...
    re.compile(r"^(?:no|nope|nahi|nahin|wait|ruko|stop|actually|instead|"
               r"rather|cancel(?: that| it| this)?|change of plan)\b[,:]?\s+(.+)$",
               re.I),
    re.compile(r"^do\s+(.+?)\s+instead$", re.I),
    re.compile(r"^(.+?)\s+instead$", re.I),
)


def _clean_task(text: str) -> str:
    s = _clean(text).strip(" ,.!?")
    s = re.sub(r"^(?:please|pls|zara|bhai|yaar)\s+", "", s, flags=re.I)
    s = re.sub(r"\s+(?:please|pls|na|bhai|yaar)$", "", s, flags=re.I)
    s = re.sub(r"^and\s+", "", s, flags=re.I)
    s = re.sub(r"\s+instead$", "", s, flags=re.I)
    # "do open chrome" -> "open chrome", but keep "do the thing".
    m = re.match(r"^do\s+(\S+)\s+(.+)$", s, re.I)
    if m and m.group(1).lower() in _ACTION_WORDS:
        s = f"{m.group(1)} {m.group(2)}"
    return s.strip(" ,.!?")


def _looks_actionable(text: str) -> bool:
    words = set(re.findall(r"[a-z]+", text.lower()))
    if words & _ACTION_WORDS:
        return True
    try:
        return parse_command(text).confidence >= 0.8
    except Exception:
        return False


def parse_barge_in(text: str, task_running: bool = False) -> BargeIn:
    """Parse a steering utterance (English + Hinglish).

    Explicit steering (stop/pause/resume/queue/redirect markers) is parsed
    whether or not a task is running, so the caller can decide to ignore
    it.  A plain actionable command only counts as a redirect while a
    task is running; questions and guide/dry-run requests never do.
    """
    raw = _clean(text)
    if not raw:
        return BargeIn(BargeInKind.NONE, raw=raw)
    low = raw.lower().strip(" ,.!?")
    low = re.sub(r"^(?:please|zara|bhai|yaar)\s+", "", low)
    low = re.sub(r"\s+(?:please|na|bhai|yaar)$", "", low)

    if low in _RESUME_EXACT:
        return BargeIn(BargeInKind.RESUME, raw=raw)
    if low in _PAUSE_EXACT:
        return BargeIn(BargeInKind.PAUSE, raw=raw)
    if low in _STOP_EXACT:
        return BargeIn(BargeInKind.STOP, raw=raw)
    if task_running and low in ("no", "nahi", "nahin", "nope"):
        return BargeIn(BargeInKind.STOP, raw=raw)

    for pattern in _QUEUE_RES:
        m = pattern.match(raw)
        if m:
            task = _clean_task(m.group(1))
            if task:
                return BargeIn(BargeInKind.QUEUE, task, raw)

    for pattern in _REDIRECT_RES:
        m = pattern.match(raw)
        if m:
            task = _clean_task(m.group(1))
            # "wait for me" / "no thanks" are not redirects.
            if not task or re.match(r"^(?:for|a minute|a second|thanks|thank)\b",
                                    task, re.I):
                continue
            if _looks_actionable(task):
                return BargeIn(BargeInKind.REDIRECT, task, raw)

    if task_running:
        if re.match(r"^(?:wait|no|nahi|nahin|thanks|thank)\b", low):
            return BargeIn(BargeInKind.NONE, raw=raw)
        if parse_dry_run(raw) is not None or parse_guide_query(raw) is not None:
            return BargeIn(BargeInKind.NONE, raw=raw)
        if _looks_actionable(raw):
            return BargeIn(BargeInKind.REDIRECT, _clean_task(raw), raw)
    return BargeIn(BargeInKind.NONE, raw=raw)


@dataclass
class SteeringSnapshot:
    current_task: Optional[str]
    queued_tasks: list[str]
    paused: bool
    generation: int
    running: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_task": self.current_task,
            "queued_tasks": list(self.queued_tasks),
            "paused": self.paused,
            "generation": self.generation,
            "running": self.running,
        }


class TaskSteeringCoordinator:
    """Thread-safe state machine for one running task plus a queue.

    Every change of *which* task is current (begin / redirect / stop /
    dequeue-on-complete) increments ``generation``.  A worker captures the
    generation when it starts a step and checks :meth:`is_current`
    between steps; a redirect therefore makes in-flight steps stale and
    they abort instead of acting on the old task.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._current: Optional[str] = None
        self._queue: list[str] = []
        self._paused = False
        self._generation = 0

    # -- read-only views ----------------------------------------------------
    @property
    def current_task(self) -> Optional[str]:
        with self._lock:
            return self._current

    @property
    def queued_tasks(self) -> list[str]:
        with self._lock:
            return list(self._queue)

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def running(self) -> bool:
        with self._lock:
            return self._current is not None

    is_running = running

    def snapshot(self) -> SteeringSnapshot:
        with self._lock:
            return SteeringSnapshot(self._current, list(self._queue),
                                    self._paused, self._generation,
                                    self._current is not None)

    def is_current(self, generation: int) -> bool:
        """True if ``generation`` still owns the running task."""
        with self._lock:
            return self._current is not None and generation == self._generation

    def should_continue(self, generation: int) -> bool:
        """``is_current`` and not paused — the between-steps worker check."""
        with self._lock:
            return (self._current is not None
                    and generation == self._generation and not self._paused)

    # -- transitions ----------------------------------------------------------
    def begin_task(self, task: str) -> int:
        """Start ``task`` as current; returns its generation."""
        with self._lock:
            self._current = _clean(task) or None
            self._paused = False
            self._generation += 1
            return self._generation

    def complete(self, generation: Optional[int] = None) -> Optional[str]:
        """Mark current done; dequeue the next task as current.

        Returns the next task (now current, new generation) or ``None``.
        A stale ``generation`` is ignored so a redirected worker cannot
        complete the task that replaced it.
        """
        with self._lock:
            if generation is not None and generation != self._generation:
                return None
            self._paused = False
            self._generation += 1
            self._current = self._queue.pop(0) if self._queue else None
            return self._current

    def request_stop(self, clear_queue: bool = True) -> int:
        """Stop current (and by default the queue); returns new generation."""
        with self._lock:
            self._current = None
            if clear_queue:
                self._queue.clear()
            self._paused = False
            self._generation += 1
            return self._generation

    def redirect(self, new_task: str) -> int:
        """Replace current with ``new_task`` (queue kept); new generation."""
        with self._lock:
            self._current = _clean(new_task) or None
            self._paused = False
            self._generation += 1
            return self._generation

    def queue_next(self, task: str) -> int:
        """Append to the queue; returns 1-based queue position."""
        with self._lock:
            task = _clean(task)
            if task:
                self._queue.append(task)
            return len(self._queue)

    def pause(self) -> bool:
        with self._lock:
            if self._current is None:
                return False
            self._paused = True
            return True

    def resume(self) -> bool:
        with self._lock:
            if self._current is None:
                return False
            self._paused = False
            return True

    def apply_barge_in(self, barge: BargeIn) -> SteeringSnapshot:
        """Apply a parsed barge-in; returns the resulting snapshot."""
        if barge.kind is BargeInKind.STOP:
            self.request_stop()
        elif barge.kind is BargeInKind.REDIRECT:
            self.redirect(barge.new_task)
        elif barge.kind is BargeInKind.QUEUE:
            if self.running:
                self.queue_next(barge.new_task)
            else:
                self.begin_task(barge.new_task)
        elif barge.kind is BargeInKind.PAUSE:
            self.pause()
        elif barge.kind is BargeInKind.RESUME:
            self.resume()
        return self.snapshot()


@dataclass
class SpeculativePlan:
    """Best-effort plan from a *partial* transcript.

    Honest by construction: ``speculative`` is always True and confidence
    is discounted, because the user may still be mid-sentence.  Callers
    may pre-warm read-only work (grounding, app lookup) from it but must
    not execute irreversible steps until the final transcript lands.
    """

    partial_text: str
    clause: str = ""
    step: Optional[SemanticStep] = None
    confidence: float = 0.0
    speculative: bool = True
    note: str = "speculative: parsed from a partial transcript"

    @property
    def is_actionable(self) -> bool:
        return self.step is not None and self.confidence > 0.0

    @classmethod
    def from_partial(cls, partial: str) -> "SpeculativePlan":
        return parse_speculative(partial)


_CLAUSE_SPLIT_RE = re.compile(
    r"\s*(?:;|,|\band then\b|\bthen\b|\baur phir\b|\bphir\b|\buske baad\b)\s*",
    re.I,
)


def parse_speculative(partial: str) -> SpeculativePlan:
    """Parse the first actionable clause of a partial transcript."""
    text = _clean(partial)
    if not text:
        return SpeculativePlan(partial_text=text)
    for clause in _CLAUSE_SPLIT_RE.split(text):
        clause = _clean_task(clause)
        if not clause or not _looks_actionable(clause):
            continue
        step = parse_command(clause)
        if step.confidence < 0.8:
            continue
        return SpeculativePlan(
            partial_text=text, clause=clause, step=step,
            confidence=round(step.confidence * 0.7, 3),
        )
    return SpeculativePlan(partial_text=text)


# ---------------------------------------------------------------------------
# 2. Guide mode
# ---------------------------------------------------------------------------

@dataclass
class GuideStep:
    label: str
    cx: Optional[int] = None
    cy: Optional[int] = None
    rect: Optional[tuple[int, int, int, int]] = None
    confidence: float = 0.0
    candidates: list[dict[str, Any]] = field(default_factory=list)
    role: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label, "cx": self.cx, "cy": self.cy,
            "rect": list(self.rect) if self.rect else None,
            "confidence": self.confidence, "role": self.role,
            "note": self.note, "candidates": list(self.candidates),
        }


@dataclass
class GuideSession:
    """Ordered highlight steps the UI walks with next/back.

    When grounding was ambiguous, ``needs_choice`` is True and the steps
    are the candidate choices; :meth:`choose` collapses the session to
    the picked candidate.
    """

    steps: list[GuideStep] = field(default_factory=list)
    index: int = 0
    query: str = ""
    needs_choice: bool = False
    note: str = ""

    def __len__(self) -> int:
        return len(self.steps)

    @property
    def current(self) -> Optional[GuideStep]:
        if not self.steps:
            return None
        return self.steps[max(0, min(self.index, len(self.steps) - 1))]

    @property
    def is_first(self) -> bool:
        return self.index <= 0

    @property
    def is_last(self) -> bool:
        return not self.steps or self.index >= len(self.steps) - 1

    def progress_text(self) -> str:
        if not self.steps:
            return "Step 0 of 0"
        return f"Step {self.index + 1} of {len(self.steps)}"

    @property
    def progress(self) -> str:
        return self.progress_text()

    def next(self) -> Optional[GuideStep]:
        """Advance one step; ``None`` when already at the last step."""
        if not self.steps or self.index >= len(self.steps) - 1:
            return None
        self.index += 1
        return self.current

    def back(self) -> Optional[GuideStep]:
        """Go back one step; ``None`` when already at the first step."""
        if not self.steps or self.index <= 0:
            return None
        self.index -= 1
        return self.current

    def goto(self, index: int) -> Optional[GuideStep]:
        """Jump to ``index`` (clamped to range); returns that step."""
        if not self.steps:
            return None
        self.index = max(0, min(int(index), len(self.steps) - 1))
        return self.current

    def choose(self, index: int) -> Optional[GuideStep]:
        """Resolve an ambiguous session to candidate ``index``."""
        if not self.steps:
            return None
        picked = self.steps[max(0, min(int(index), len(self.steps) - 1))]
        self.steps = [picked]
        self.index = 0
        self.needs_choice = False
        return picked

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query, "index": self.index,
            "needs_choice": self.needs_choice, "note": self.note,
            "progress": self.progress_text(),
            "steps": [s.to_dict() for s in self.steps],
        }


_GUIDE_ACTION_RE = re.compile(
    r"^(?:click|tap|press|open|close|type|send|delete|pay|buy|launch|"
    r"select|choose|submit|scroll|play|kholo|dabao|bhejo|likho)\b"
    r"|\b(?:click|tap|dabao|dabana)\b.*\b(?:karo|kar do)?\s*$",
    re.I,
)
_GUIDE_RES = (
    re.compile(r"^where(?:'s| is| are)?\s+(.+)$", re.I),
    re.compile(r"^kahan\s+(?:hai|hain)\s+(.+)$", re.I),
    re.compile(r"^(.+?)\s+kahan\s+(?:hai|hain)$", re.I),
    re.compile(r"^show\s+me\s+(?:how to\s+)?(.+)$", re.I),
    re.compile(r"^(?:point\s+(?:to|at)|highlight|locate)\s+(.+)$", re.I),
    re.compile(r"^dikhao\s+(.+)$", re.I),
    re.compile(r"^(.+?)\s+(?:dikhao|dikha do)$", re.I),
)


def _clean_query(text: str) -> str:
    s = _clean(text).strip(" ,.!?")
    s = re.sub(r"^(?:the|a|an)\s+", "", s, flags=re.I)
    s = re.sub(r"\s+(?:please|on the screen|on screen|screen par|screen pe)$",
               "", s, flags=re.I)
    return s.strip(" ,.!?")


def parse_guide_query(text: str) -> Optional[str]:
    """Return the thing to point at, or ``None`` if not a guide request.

    ``where is unmute button`` / ``unmute button kahan hai`` /
    ``show me X`` / ``X dikhao`` -> query.  Action commands
    (``click X``, ``X dabao``) and dry-run requests return ``None``.
    """
    raw = _clean(text)
    if not raw or parse_dry_run(raw) is not None:
        return None
    # Guide-shaped phrasing wins over a leading noun that is also a verb
    # ("send button dikhao" points at Send; it does not send anything),
    # but an explicit click/tap/dabao anywhere is always an action.
    guide_shaped = bool(re.match(
        r"^(?:where|kahan|show me|dikhao|point|highlight|locate)\b"
        r"|^.+?\s+(?:kahan\s+(?:hai|hain)|dikhao|dikha do)$", raw, re.I))
    if re.search(r"\b(?:click|tap|dabao|dabana)\b", raw, re.I):
        return None
    if not guide_shaped and _GUIDE_ACTION_RE.search(raw):
        return None
    for pattern in _GUIDE_RES:
        m = pattern.match(raw)
        if m:
            query = _clean_query(m.group(1))
            if query and query.lower() not in ("me", "it", "that", "this"):
                return query
    return None


def _get(obj: Any, *names: str) -> Any:
    for name in names:
        if isinstance(obj, Mapping):
            if obj.get(name) not in (None, ""):
                return obj[name]
        elif getattr(obj, name, None) not in (None, ""):
            return getattr(obj, name)
    return None


def _as_rect(value: Any) -> Optional[tuple[int, int, int, int]]:
    try:
        vals = [int(round(float(v))) for v in value]
    except (TypeError, ValueError):
        return None
    return (vals[0], vals[1], vals[2], vals[3]) if len(vals) == 4 else None


def _step_from_candidate(candidate: Any, fallback_label: str = "") -> GuideStep:
    """Adapt a ScoredElement / element dict / plain object to a GuideStep."""
    label = _get(candidate, "text", "name", "title", "label") or fallback_label
    rect = _as_rect(_get(candidate, "rect", "bounds", "bbox"))
    if rect is None:
        x, y = _get(candidate, "x", "left"), _get(candidate, "y", "top")
        w, h = _get(candidate, "width", "w"), _get(candidate, "height", "h")
        if None not in (x, y, w, h):
            rect = (int(x), int(y), int(x) + int(w), int(y) + int(h))
    center = _get(candidate, "center", "centre")
    cx = cy = None
    if center is not None:
        try:
            cx, cy = int(round(float(center[0]))), int(round(float(center[1])))
        except (TypeError, ValueError, IndexError):
            cx = cy = None
    if cx is None:
        raw_cx, raw_cy = _get(candidate, "cx"), _get(candidate, "cy")
        if raw_cx is not None and raw_cy is not None:
            cx, cy = int(round(float(raw_cx))), int(round(float(raw_cy)))
    if cx is None and rect is not None:
        cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
    confidence = _get(candidate, "confidence", "score")
    try:
        confidence = max(0.0, min(1.0, float(confidence)))
    except (TypeError, ValueError):
        confidence = 0.0
    return GuideStep(
        label=str(label or fallback_label or "element"),
        cx=cx, cy=cy, rect=rect, confidence=confidence,
        role=str(_get(candidate, "role") or ""),
    )


def build_guide_steps(result: Any, query: str = "",
                      label: str = "") -> GuideSession:
    """Build a :class:`GuideSession` from a grounding result, tolerantly.

    Accepts a ``grounding.GroundingResult`` (status/best/candidates), its
    ``to_dict()`` shape, a list of candidates/elements, a single element
    dict/object, or ``None``.  ``ambiguous`` results become candidate
    choices with ``needs_choice=True`` instead of a guessed highlight.
    """
    if result is None:
        return GuideSession(query=query, note="nothing found")
    status = str(_get(result, "status") or "")
    best = _get(result, "best")
    candidates = _get(result, "candidates")
    query = query or str(_get(result, "query") or "")

    if isinstance(result, (list, tuple)):
        candidates = list(result)
        best = candidates[0] if candidates else None
        status = status or "ok"
    elif best is None and candidates is None:
        # A single element / ScoredElement.
        best = result
        candidates = [result]
        status = status or "ok"
    candidates = list(candidates or ([best] if best is not None else []))

    if status == "not_found" or not candidates:
        return GuideSession(query=query,
                            note=str(_get(result, "reason") or "nothing found"))

    if status == "ambiguous" and len(candidates) > 1:
        steps = [_step_from_candidate(c, query) for c in candidates]
        labels = [s.label for s in steps]
        for i, step in enumerate(steps):
            if labels.count(step.label) > 1:
                step.note = f"option {i + 1} of {len(steps)}"
                step.label = f"{step.label} ({i + 1})"
            step.candidates = [
                {"label": s.label, "cx": s.cx, "cy": s.cy,
                 "rect": list(s.rect) if s.rect else None,
                 "confidence": s.confidence}
                for s in steps
            ]
        return GuideSession(steps=steps, query=query, needs_choice=True,
                            note="multiple matches — ask the user to choose")

    step = _step_from_candidate(best if best is not None else candidates[0],
                                label or query)
    if label:
        step.label = label
    if status == "low_confidence":
        step.note = "low confidence match"
    return GuideSession(steps=[step], query=query,
                        note=str(_get(result, "reason") or ""))


guide_session_from_grounding = build_guide_steps


# ---------------------------------------------------------------------------
# 3. Universal dry-run
# ---------------------------------------------------------------------------

@dataclass
class PlannedStep:
    index: int
    verb: str
    target: str = ""
    effect: str = "none"
    tier: RiskTier = RiskTier.ORDINARY
    policy_outcome: str = "allow"       # allow | confirm | deny
    confidence: float = 0.0
    confidence_label: str = "unknown"   # grounded | low | unknown
    cx: Optional[int] = None
    cy: Optional[int] = None
    note: str = ""
    text: str = ""                      # the clause this step came from
    reason: str = ""                    # policy decision reason

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index, "verb": self.verb, "target": self.target,
            "effect": self.effect, "tier": self.tier.label,
            "policy_outcome": self.policy_outcome,
            "confidence": self.confidence,
            "confidence_label": self.confidence_label,
            "cx": self.cx, "cy": self.cy, "note": self.note,
            "text": self.text, "reason": self.reason,
        }


@dataclass
class DryRunPlan:
    task_text: str
    steps: list[PlannedStep] = field(default_factory=list)
    app: str = ""

    @property
    def needs_confirmation(self) -> bool:
        return any(s.policy_outcome == "confirm" for s in self.steps)

    @property
    def blocked(self) -> bool:
        return any(s.policy_outcome == "deny" for s in self.steps)

    def summary_text(self) -> str:
        lines = ["Dry run — nothing will be executed."]
        if not self.steps:
            lines.append("No steps could be planned.")
        for s in self.steps:
            where = f" at ({s.cx}, {s.cy})" if s.cx is not None else ""
            lines.append(
                f"{s.index + 1}. {s.verb} {s.target}".rstrip()
                + f"{where} [{s.effect}/{s.tier.label} -> "
                  f"{s.policy_outcome}, confidence {s.confidence_label}]"
                + (f" — {s.note}" if s.note else "")
            )
        if self.blocked:
            lines.append("At least one step would be blocked by policy.")
        elif self.needs_confirmation:
            lines.append("Confirmation would be asked before the marked steps.")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {"task_text": self.task_text, "app": self.app,
                "steps": [s.to_dict() for s in self.steps],
                "summary": self.summary_text()}


_DRY_RUN_RES = (
    re.compile(r"^dry[ -]?run(?: mode)?\b\s*[:,-]?\s*(.+)$", re.I),
    re.compile(r"^show me what you would do"
               r"(?: if i (?:ask|say)(?: you)?(?: to)?)?\b\s*[:,-]?\s*(.+)$", re.I),
    re.compile(r"^what would you do\b\s*[:,-]?\s*(.+)$", re.I),
    re.compile(r"^pehle\s+(?:dikhao|dikha do|batao)\b\s*[:,-]?\s*(.+)$", re.I),
    re.compile(r"^plan\s+(?:batao|dikhao)\b\s*[:,-]?\s*(.+)$", re.I),
    re.compile(r"^(?:preview|simulate)\b\s*[:,-]?\s*(.+)$", re.I),
    re.compile(r"^(.+?)\s+pehle\s+(?:dikhao|dikha do)$", re.I),
)


def parse_dry_run(text: str) -> Optional[str]:
    """Return the task to preview, or ``None`` if not a dry-run request.

    ``dry run: X`` / ``preview X`` / ``show me what you would do: X`` /
    ``pehle dikhao X`` -> ``X``.  A bare ``preview`` returns ``None``.
    """
    raw = _clean(text)
    if not raw:
        return None
    for pattern in _DRY_RUN_RES:
        m = pattern.match(raw)
        if m:
            task = _clean_task(m.group(1))
            return task or None
    return None


_PLAN_SPLIT_RE = re.compile(
    r"\s*(?:;|\band then\b|\bthen\b|\baur phir\b|\bphir\b|\buske baad\b|\n)\s*",
    re.I,
)
_GROUNDABLE_VERBS = frozenset({"click", "open", "send", "type", "select"})


class DryRunPlanner:
    """Plan a task without executing it.  Pure: no clicks, no typing."""

    def __init__(self, policy_engine: Optional[PolicyEngine] = None) -> None:
        self.policy_engine = policy_engine

    def plan(self, task_text: str, elements: Optional[Sequence[Any]] = None,
             policy_engine: Optional[PolicyEngine] = None,
             app: str = "") -> DryRunPlan:
        engine = policy_engine or self.policy_engine or PolicyEngine()
        clauses = [c for c in (_clean_task(p) for p in
                               _PLAN_SPLIT_RE.split(_clean(task_text))) if c]
        steps: list[PlannedStep] = []
        for clause in clauses:
            semantic = parse_command(clause)
            verb = semantic.action
            target = semantic.element_text or semantic.value
            request = ActionRequest(
                source="voice", verb=verb, target=target,
                text=semantic.value, app=app or semantic.app,
                user_text=clause,
            )
            decision = engine.decide(request)
            step = PlannedStep(
                index=len(steps), verb=verb, target=target,
                effect=decision.effect, tier=decision.tier,
                policy_outcome=decision.outcome.value,
                confidence=round(semantic.confidence * 0.6, 3),
                confidence_label="unknown", text=clause,
                reason=decision.reason,
                note="not grounded (no screen elements supplied)"
                     if elements is None else "",
            )
            if elements is not None and target and verb in _GROUNDABLE_VERBS:
                self._ground_step(step, elements, verb, target)
            steps.append(step)
        return DryRunPlan(task_text=_clean(task_text), steps=steps, app=app)

    @staticmethod
    def _ground_step(step: PlannedStep, elements: Sequence[Any],
                     verb: str, target: str) -> None:
        try:
            try:
                from .grounding import ground
            except ImportError:  # pragma: no cover
                from grounding import ground  # type: ignore
            result = ground(list(elements), target,
                            action="click" if verb == "send" else verb)
        except Exception:
            step.confidence_label = "low"
            step.note = "grounding unavailable"
            return
        if result.status == "ok" and result.best is not None:
            guide_step = _step_from_candidate(result.best, target)
            step.cx, step.cy = guide_step.cx, guide_step.cy
            step.confidence = round(float(result.best.confidence), 3)
            step.confidence_label = "grounded"
            step.note = f"grounded to {guide_step.label!r}"
        elif result.status == "ambiguous":
            step.confidence = min(step.confidence, 0.5)
            step.confidence_label = "low"
            step.note = "ambiguous on screen — would ask which one"
        else:
            step.confidence = min(step.confidence, 0.3)
            step.confidence_label = "low"
            step.note = "target not found on screen"


# ---------------------------------------------------------------------------
# 4. Per-app permissions
# ---------------------------------------------------------------------------

class AppPermission(str, Enum):
    ALLOW_ONCE = "allow_once"
    ALWAYS = "always"
    JUST_SHOW = "just_show"   # guide-only: point, never act
    DENY = "deny"

    @classmethod
    def from_str(cls, value: Any) -> Optional["AppPermission"]:
        if isinstance(value, cls):
            return value
        key = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
        aliases = {
            "once": cls.ALLOW_ONCE, "allow": cls.ALWAYS,
            "guide_only": cls.JUST_SHOW, "show_only": cls.JUST_SHOW,
            "justshow": cls.JUST_SHOW, "never": cls.DENY, "block": cls.DENY,
        }
        if key in aliases:
            return aliases[key]
        try:
            return cls(key)
        except ValueError:
            return None


@dataclass
class ResolvedPermission:
    app: str
    permission: Optional[AppPermission]   # None -> ask the user
    source: str = "default"               # session|store|privacy|default
    guide_only: bool = False
    capture_decision: str = ""            # allow|deny|ask from PrivacyCenter

    @property
    def allowed(self) -> bool:
        return self.permission in (AppPermission.ALWAYS,
                                   AppPermission.ALLOW_ONCE)

    @property
    def denied(self) -> bool:
        return self.permission is AppPermission.DENY

    @property
    def needs_prompt(self) -> bool:
        return self.permission is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "app": self.app,
            "permission": self.permission.value if self.permission else None,
            "source": self.source, "guide_only": self.guide_only,
            "capture_decision": self.capture_decision,
        }


def guide_only(value: Any) -> bool:
    """Guide-only check for a permission / resolved permission / store row."""
    if isinstance(value, ResolvedPermission):
        return value.guide_only or value.permission is AppPermission.JUST_SHOW
    permission = AppPermission.from_str(value)
    return permission is AppPermission.JUST_SHOW


class AppPermissionStore:
    """Per-app permission choices, persisted as JSON (atomic, corrupt-safe).

    ``allow_once`` is session-only: it lives in memory, is consumed by
    :meth:`resolve` with ``consume=True`` (or :meth:`consume_allow_once`),
    and is never written to disk as ``always``.  The other choices persist
    with a timestamp.  :meth:`apply_choice` also syncs PrivacyCenter
    capture consent (always->allow, deny->deny, just_show->ask); an
    allow-once grant deliberately leaves persistent consent untouched.
    """

    def __init__(self, path: Optional[Path | str] = None) -> None:
        self.path = Path(path) if path else None
        self._lock = threading.RLock()
        self._session_once: set[str] = set()
        self._apps: dict[str, dict[str, Any]] = {}
        self.reload()

    def reload(self) -> None:
        data = _load_json(self.path)
        apps = data.get("apps") if isinstance(data.get("apps"), dict) else {}
        with self._lock:
            self._apps = {}
            for app, row in apps.items():
                if not isinstance(row, Mapping):
                    continue
                permission = AppPermission.from_str(row.get("decision"))
                # An allow_once on disk is never honoured as persistent.
                if permission is None or permission is AppPermission.ALLOW_ONCE:
                    continue
                self._apps[_norm_app(app)] = {
                    "decision": permission.value,
                    "ts": float(row.get("ts") or 0.0),
                    "guide_only": bool(row.get("guide_only"))
                                  or permission is AppPermission.JUST_SHOW,
                }

    def _save_locked(self) -> None:
        if self.path is not None:
            _atomic_write_json(self.path,
                               {"version": 1, "apps": self._apps})

    def get(self, app: str) -> Optional[AppPermission]:
        """Persisted choice for ``app`` (session allow-once excluded)."""
        with self._lock:
            row = self._apps.get(_norm_app(app))
            return AppPermission.from_str(row["decision"]) if row else None

    def set(self, app: str, choice: AppPermission | str) -> AppPermission:
        permission = AppPermission.from_str(choice)
        if permission is None:
            raise ValueError(f"unknown app permission {choice!r}")
        key = _norm_app(app)
        if not key:
            raise ValueError("app must not be empty")
        with self._lock:
            if permission is AppPermission.ALLOW_ONCE:
                self._session_once.add(key)
                # Downgrading from a persisted choice must not resurface.
                if self._apps.pop(key, None) is not None:
                    self._save_locked()
            else:
                self._session_once.discard(key)
                self._apps[key] = {
                    "decision": permission.value,
                    "ts": time.time(),
                    "guide_only": permission is AppPermission.JUST_SHOW,
                }
                self._save_locked()
        return permission

    def apply_choice(self, app: str, choice: AppPermission | str,
                     privacy_center: Any = None) -> ResolvedPermission:
        """Record ``choice`` and sync PrivacyCenter capture consent."""
        permission = self.set(app, choice)
        if privacy_center is not None:
            consent = {
                AppPermission.ALWAYS: "allow",
                AppPermission.DENY: "deny",
                AppPermission.JUST_SHOW: "ask",
            }.get(permission)
            if consent is not None:
                privacy_center.set_capture_consent(_norm_app(app), consent)
        return self.resolve(app, privacy_center)

    def consume_allow_once(self, app: str) -> bool:
        with self._lock:
            key = _norm_app(app)
            if key in self._session_once:
                self._session_once.discard(key)
                return True
            return False

    def resolve(self, app: str, privacy_center: Any = None,
                consume: bool = False) -> ResolvedPermission:
        """Combine store + session + privacy consent.  Any deny wins.

        Privacy ``allow`` maps to ``always`` (source ``privacy``) and
        ``ask`` to no permission yet (prompt); a stored/session choice
        takes precedence over a privacy ``allow``/``ask``.
        """
        key = _norm_app(app)
        capture = ""
        if privacy_center is not None:
            capture = str(privacy_center.capture_decision(key) or "")
        with self._lock:
            stored = self.get(key)
            if stored is AppPermission.DENY or capture == "deny":
                return ResolvedPermission(key, AppPermission.DENY,
                                          "store" if stored is AppPermission.DENY
                                          else "privacy",
                                          capture_decision=capture)
            if key in self._session_once:
                if consume:
                    self._session_once.discard(key)
                return ResolvedPermission(key, AppPermission.ALLOW_ONCE,
                                          "session", capture_decision=capture)
            if stored is not None:
                row = self._apps.get(key, {})
                return ResolvedPermission(
                    key, stored, "store",
                    guide_only=bool(row.get("guide_only"))
                               or stored is AppPermission.JUST_SHOW,
                    capture_decision=capture)
            if capture == "allow":
                return ResolvedPermission(key, AppPermission.ALWAYS,
                                          "privacy", capture_decision=capture)
            return ResolvedPermission(key, None, "default",
                                      capture_decision=capture)

    def permission_for(self, app: str,
                       privacy_center: Any = None) -> Optional[AppPermission]:
        return self.resolve(app, privacy_center).permission

    def is_guide_only(self, app: str, privacy_center: Any = None) -> bool:
        return self.resolve(app, privacy_center).guide_only

    def clear(self, app: str) -> bool:
        key = _norm_app(app)
        with self._lock:
            removed = self._apps.pop(key, None) is not None
            removed = (key in self._session_once) or removed
            self._session_once.discard(key)
            if removed:
                self._save_locked()
            return removed

    def list_apps(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {app: dict(row) for app, row in sorted(self._apps.items())}

    def to_dict(self) -> dict[str, Any]:
        return {"version": 1, "apps": self.list_apps()}


# ---------------------------------------------------------------------------
# 5. Standing rules learned from approval
# ---------------------------------------------------------------------------

#: Effects that are never learned, even with explicit opt-in.  ``agree``
#: (granting permissions / installing) is included beyond the spec list:
#: it is a critical effect in policy.py and must always confirm.
NEVER_LEARN_EFFECTS = frozenset({
    "pay", "delete", "send", "type_secure", "run", "upload", "agree",
})


@dataclass
class StandingRule:
    effect: str
    app: str = ""                 # "" = app-agnostic
    outcome: str = "allow"
    created_ts: float = field(default_factory=time.time)
    source: str = "approval"
    uses: int = 0
    tier: str = RiskTier.ORDINARY.label

    def __post_init__(self) -> None:
        self.effect = _normalize_rule_effect(self.effect)
        self.app = _norm_app(self.app)
        self.outcome = "allow"

    def to_dict(self) -> dict[str, Any]:
        return {
            "effect": self.effect, "app": self.app,
            "outcome": self.outcome, "created_ts": self.created_ts,
            "source": self.source, "uses": self.uses, "tier": self.tier,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "StandingRule":
        return cls(
            effect=str(data.get("effect") or ""),
            app=str(data.get("app") or ""),
            outcome=str(data.get("outcome") or "allow"),
            created_ts=float(data.get("created_ts") or time.time()),
            source=str(data.get("source") or "approval"),
            uses=int(data.get("uses") or 0),
            tier=str(data.get("tier") or RiskTier.ORDINARY.label),
        )


def _normalize_rule_effect(effect: Any) -> str:
    key = str(effect or "").strip().lower().replace("-", "_").replace(" ", "_")
    if key in ("secure_type", "type_password", "password"):
        return "type_secure"
    return normalize_effect(key)


def _coerce_tier(tier: Any) -> RiskTier:
    if isinstance(tier, RiskTier):
        return tier
    if isinstance(tier, int):
        try:
            return RiskTier(tier)
        except ValueError:
            return RiskTier.SENSITIVE
    key = str(tier or "").strip().lower().replace("-", "_").replace(" ", "_")
    return {
        "read_only": RiskTier.READ_ONLY, "readonly": RiskTier.READ_ONLY,
        "ordinary": RiskTier.ORDINARY, "sensitive": RiskTier.SENSITIVE,
        "critical": RiskTier.CRITICAL,
    }.get(key, RiskTier.SENSITIVE)  # unknown tier fails safe


class StandingRulesStore:
    """Learned "always allow <effect> in <app>" rules, persisted as JSON.

    Safety contract of :meth:`learn`: CRITICAL tier and
    :data:`NEVER_LEARN_EFFECTS` are refused even with explicit opt-in;
    SENSITIVE needs ``explicit_opt_in=True``; ORDINARY is learnable from
    an approval.  Rules loaded from disk are re-checked against the same
    blocklist, so a tampered file cannot smuggle in a pay/delete rule.
    """

    def __init__(self, path: Optional[Path | str] = None,
                 audit: Any = None) -> None:
        """``audit``: callable(dict) or an AuditLog-like with ``record``."""
        self.path = Path(path) if path else None
        self._audit_hook = audit
        self._lock = threading.RLock()
        self._rules: list[StandingRule] = []
        self.reload()

    # -- persistence ---------------------------------------------------------
    def reload(self) -> None:
        data = _load_json(self.path)
        rows = data.get("rules") if isinstance(data.get("rules"), list) else []
        rules: list[StandingRule] = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            try:
                rule = StandingRule.from_dict(row)
            except (TypeError, ValueError):
                continue
            if (not rule.effect or rule.effect == "none"
                    or rule.effect in NEVER_LEARN_EFFECTS
                    or _coerce_tier(rule.tier) is RiskTier.CRITICAL):
                continue
            rules.append(rule)
        with self._lock:
            self._rules = rules

    def _save_locked(self) -> None:
        if self.path is not None:
            _atomic_write_json(self.path, {
                "version": 1,
                "rules": [r.to_dict() for r in self._rules],
            })

    def _audit(self, event: dict[str, Any]) -> None:
        if self._audit_hook is None:
            return
        try:
            record = getattr(self._audit_hook, "record", None)
            if callable(record):
                record(event)
            elif callable(self._audit_hook):
                self._audit_hook(event)
        except Exception:
            pass  # auditing must never break the user's action

    # -- learning --------------------------------------------------------------
    def learn(self, effect: str, app: str = "",
              tier: RiskTier | str | int = RiskTier.ORDINARY,
              explicit_opt_in: bool = False,
              source: str = "approval") -> tuple[bool, str]:
        """Try to learn a rule; returns ``(learned, reason)``."""
        effect = _normalize_rule_effect(effect)
        app = _norm_app(app)
        tier = _coerce_tier(tier)
        if not effect or effect == "none":
            return False, "nothing to learn for a read-only/no-op effect"
        if effect in NEVER_LEARN_EFFECTS:
            return False, (f"{effect} is never learned; it always "
                           "requires confirmation")
        if tier is RiskTier.CRITICAL:
            return False, "critical actions are never learned"
        if tier is RiskTier.READ_ONLY:
            return False, "read-only actions are already allowed"
        if tier is RiskTier.SENSITIVE and not explicit_opt_in:
            return False, (f"sensitive effect {effect} needs explicit "
                           "opt-in to learn")
        with self._lock:
            for rule in self._rules:
                if rule.effect == effect and rule.app == app:
                    rule.created_ts = time.time()
                    rule.source = source
                    self._save_locked()
                    self._audit({"kind": "standing_rule_learned",
                                 "effect": effect, "app": app,
                                 "tier": tier.label, "source": source,
                                 "refreshed": True})
                    return True, f"standing rule refreshed: allow {effect}" \
                                 + (f" in {app}" if app else "")
            self._rules.append(StandingRule(
                effect=effect, app=app, source=source, tier=tier.label))
            self._save_locked()
        self._audit({"kind": "standing_rule_learned", "effect": effect,
                     "app": app, "tier": tier.label, "source": source})
        return True, f"learned: always allow {effect}" \
                     + (f" in {app}" if app else "")

    def revoke(self, effect: str, app: str = "") -> bool:
        effect = _normalize_rule_effect(effect)
        app = _norm_app(app)
        with self._lock:
            before = len(self._rules)
            self._rules = [r for r in self._rules
                           if not (r.effect == effect and r.app == app)]
            removed = len(self._rules) != before
            if removed:
                self._save_locked()
        if removed:
            self._audit({"kind": "standing_rule_revoked",
                         "effect": effect, "app": app})
        return removed

    def list_rules(self) -> list[StandingRule]:
        with self._lock:
            return [StandingRule.from_dict(r.to_dict())
                    for r in sorted(self._rules,
                                    key=lambda r: (r.effect, r.app))]

    def match(self, effect: str, app: str = "") -> Optional[StandingRule]:
        """Rule for (effect, app); app-specific beats app-agnostic."""
        effect = _normalize_rule_effect(effect)
        app = _norm_app(app)
        with self._lock:
            agnostic = None
            for rule in self._rules:
                if rule.effect != effect:
                    continue
                if rule.app == app and app:
                    return rule
                if not rule.app:
                    agnostic = rule
            if agnostic is not None:
                return agnostic
            # An app-scoped rule also matches a bare effect query for
            # inspection, but decide_with_rules passes the real app.
            return None

    def record_use(self, effect: str, app: str = "") -> bool:
        with self._lock:
            rule = self.match(effect, app)
            if rule is None:
                return False
            rule.uses += 1
            self._save_locked()
            return True

    def to_policy_overrides(self) -> dict[str, str]:
        """``PolicyConfig.per_effect_overrides`` for app-agnostic rules only.

        PolicyConfig cannot scope an override to one app, so app-scoped
        rules are deliberately excluded here; use
        :meth:`decide_with_rules` for those.
        """
        with self._lock:
            return {r.effect: "allow" for r in self._rules if not r.app}

    def decide_with_rules(self, engine: PolicyEngine,
                          request: ActionRequest) -> Decision:
        """Engine decision, upgraded confirm->allow by a matching rule.

        A deny (blocked app, refused intent, local-only) is never
        overridden, and a rule only applies when its app scope matches
        the request app (app-agnostic rules match any app).
        """
        decision = engine.decide(request)
        if decision.outcome is not Outcome.CONFIRM:
            return decision
        if (decision.effect in NEVER_LEARN_EFFECTS
                or decision.tier is RiskTier.CRITICAL):
            return decision
        rule = self.match(decision.effect, request.app)
        if rule is None:
            return decision
        if rule.app and rule.app != _norm_app(request.app):
            return decision
        self.record_use(decision.effect, request.app)
        self._audit({"kind": "standing_rule_applied",
                     "effect": decision.effect, "app": _norm_app(request.app),
                     "verb": request.verb})
        return Decision(
            Outcome.ALLOW,
            f"Allowed by standing rule: {decision.effect}"
            + (f" in {rule.app}" if rule.app else "") + ".",
            decision.tier, decision.effect,
        )


def decide_with_rules(store: StandingRulesStore, engine: PolicyEngine,
                      request: ActionRequest) -> Decision:
    """Module-level convenience wrapper for ``store.decide_with_rules``."""
    return store.decide_with_rules(engine, request)
