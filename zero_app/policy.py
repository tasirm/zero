"""Unified policy engine, audit log and checkpoint/undo journal for Zero.

Pure stdlib, no Windows imports.  Every action — whether it arrives by voice,
MCP, a remote client, a routine or a plugin — is described as an
:class:`ActionRequest` and judged by one :class:`PolicyEngine`, so trust
rules live in exactly one place instead of being re-implemented per surface.

Decision order (first match wins)
---------------------------------
1. Blocked app                       -> deny   (never overridable)
2. Local-only + cloud provider       -> deny   (never overridable)
3. Refused user intent               -> deny   (never overridable; parsed from
   the user's own words via ``safety_guard.IntentScope`` when available)
4. Explicit per-effect override      -> allow / confirm / deny as configured
5. Risk tier rules:
   * READ_ONLY  -> allow
   * ORDINARY   -> allow, except remote/MCP/plugin sources confirm unless
     autonomous mode is on (or confirmations are off)
   * SENSITIVE / CRITICAL -> confirm, *even in autonomous mode*; only an
     explicit per-effect ``allow`` override (step 4) skips confirmation.
   * Unknown verbs fail safe as SENSITIVE.

``credentials.scrub_secret`` is deliberately *not* reused here: it touches
Windows Credential Manager / DPAPI.  :func:`zero_app.privacy.redact_text`
provides the same redaction guarantee in pure stdlib.
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum, IntEnum
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

try:  # Package import (normal) with a plain-module fallback for tooling.
    from .privacy import _scrub_value, is_local_provider, redact_text
except ImportError:  # pragma: no cover
    from privacy import _scrub_value, is_local_provider, redact_text  # type: ignore

try:
    from .safety_guard import IntentScope
except Exception:  # pragma: no cover - safety_guard is pure stdlib today
    IntentScope = None  # type: ignore

__all__ = [
    "RiskTier", "Outcome", "ActionSource", "ActionRequest", "PolicyConfig",
    "Decision", "PolicyEngine", "AuditLog", "CheckpointJournal",
    "UndoEntry", "classify", "normalize_effect", "scrub_secrets",
]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def scrub_secrets(text: str) -> str:
    """Redact secrets/PII from a string (see :mod:`zero_app.privacy`)."""
    return redact_text(text or "")


class RiskTier(IntEnum):
    READ_ONLY = 0
    ORDINARY = 1
    SENSITIVE = 2
    CRITICAL = 3

    @property
    def label(self) -> str:
        return self.name.lower().replace("_", "-")


class Outcome(str, Enum):
    ALLOW = "allow"
    CONFIRM = "confirm"
    DENY = "deny"


class ActionSource(str, Enum):
    VOICE = "voice"
    MCP = "mcp"
    REMOTE = "remote"
    ROUTINE = "routine"
    PLUGIN = "plugin"


# Sources that did not originate from the user speaking right now; their
# ordinary actions confirm unless autonomous mode is on.
_EXTERNAL_SOURCES = frozenset({ActionSource.MCP, ActionSource.REMOTE, ActionSource.PLUGIN})

_EFFECT_ALIASES = {
    "": "none", "none": "none", "read": "none", "readonly": "none",
    "share": "send", "publish": "send", "submit": "send", "post": "send",
    "reply": "send", "forward": "send",
    "purchase": "pay", "buy": "pay", "checkout": "pay", "transfer": "pay",
    "subscribe": "pay", "donate": "pay",
    "remove": "delete", "trash": "delete", "erase": "delete",
    "discard": "delete", "uninstall": "delete",
    "attach": "upload", "attachment": "upload",
    "execute": "run", "shell": "run", "command": "run",
    "grant": "agree", "allow": "agree", "accept": "agree",
    "approve": "agree", "install": "agree", "authorize": "agree",
    "authorise": "agree",
    "download": "download", "close": "close", "type": "type",
    "send": "send", "pay": "pay", "delete": "delete", "upload": "upload",
    "run": "run", "agree": "agree",
}

# Effect -> IntentScope kind in safety_guard.
_INTENT_KIND = {
    "send": "send", "pay": "pay", "delete": "delete",
    "upload": "upload", "agree": "grant", "run": "run",
}

_CRITICAL_EFFECTS = frozenset({"pay", "delete", "run", "agree"})
_SENSITIVE_EFFECTS = frozenset({"send", "upload", "download", "close"})

_READ_ONLY_VERBS = frozenset({
    "read", "look", "describe", "find", "search", "list", "get", "show",
    "screenshot", "capture", "wait", "check", "inspect", "summarize",
    "summarise", "locate", "identify", "observe", "query", "fetch",
})
_ORDINARY_VERBS = frozenset({
    "open", "launch", "switch", "focus", "click", "double_click", "scroll",
    "move", "hover", "press", "key", "hotkey", "volume", "brightness",
    "minimize", "maximize", "restore", "navigate", "back", "forward_nav",
    "new_tab", "select", "copy", "paste", "zoom", "play", "pause",
    "mute", "unmute", "drag", "resize",
})
_VERB_EFFECTS = {
    "send": "send", "submit": "send", "publish": "send", "share": "send",
    "post": "send", "reply": "send",
    "pay": "pay", "buy": "pay", "purchase": "pay", "checkout": "pay",
    "delete": "delete", "remove": "delete", "trash": "delete",
    "erase": "delete", "uninstall": "delete",
    "upload": "upload", "attach": "upload", "attach_file": "upload",
    "run": "run", "execute": "run", "shell": "run",
    "agree": "agree", "accept": "agree", "approve": "agree",
    "install": "agree", "grant": "agree",
    "download": "download",
    "close": "close", "close_tab": "close", "close_window": "close",
    "quit": "close", "exit": "close",
    "type": "type", "dictate": "type", "write": "type",
}

# Click targets that escalate an otherwise ordinary click.
_TARGET_EFFECT_RES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(pay|buy|purchase|checkout|place order|subscribe|donate|transfer)\b", re.I), "pay"),
    (re.compile(r"\b(delete|remove|trash|erase|discard|uninstall)\b", re.I), "delete"),
    (re.compile(r"\b(run|execute)\b", re.I), "run"),
    (re.compile(r"\b(agree|accept|allow|approve|install|grant|i agree)\b", re.I), "agree"),
    (re.compile(r"\b(send|submit|publish|post|share|forward)\b", re.I), "send"),
    (re.compile(r"\b(upload|attach)\b", re.I), "upload"),
    (re.compile(r"\b(close|quit|exit)\b", re.I), "close"),
)
_SECURE_FIELD_RE = re.compile(
    r"\b(password|passcode|pin|otp|one[- ]time|verification code|card number|"
    r"cvv|cvc|secret|credential|api key)\b", re.I,
)
_COMPOSE_RE = re.compile(
    r"\b(message|email|mail|chat|reply|comment|compose|whatsapp|telegram)\b", re.I,
)


def normalize_effect(effect: str) -> str:
    """Canonical effect name (aliases folded, unknown values kept lowercased)."""
    key = (effect or "").strip().lower().replace("-", "_").replace(" ", "_")
    return _EFFECT_ALIASES.get(key, key)


@dataclass
class ActionRequest:
    """One proposed action from any surface."""

    source: ActionSource | str = ActionSource.VOICE
    verb: str = ""
    target: str = ""
    text: str = ""
    effect: str = "none"
    app: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    user_text: str = ""       # the user's own words, for refused-intent checks
    provider_spec: str = ""   # model provider involved, for local-only checks

    def __post_init__(self) -> None:
        if isinstance(self.source, str):
            try:
                self.source = ActionSource(self.source.strip().lower())
            except ValueError as exc:
                raise ValueError(
                    f"unknown action source {self.source!r}; expected one of "
                    f"{sorted(s.value for s in ActionSource)}"
                ) from exc
        self.verb = (self.verb or "").strip().lower().replace("-", "_").replace(" ", "_")
        if not self.verb:
            raise ValueError("ActionRequest.verb must not be empty")
        self.effect = normalize_effect(self.effect)
        if not self.user_text:
            self.user_text = str(self.metadata.get("user_text") or "")
        if not self.provider_spec:
            self.provider_spec = str(
                self.metadata.get("provider_spec") or self.metadata.get("provider") or ""
            )

    def to_dict(self, *, scrub: bool = True) -> dict[str, Any]:
        data = {
            "source": self.source.value,
            "verb": self.verb,
            "target": self.target,
            "text": self.text,
            "effect": self.effect,
            "app": self.app,
            "metadata": dict(self.metadata),
            "provider_spec": self.provider_spec,
        }
        return _scrub_value(data) if scrub else data


@dataclass
class PolicyConfig:
    """User trust settings.  Defaults are conservative."""

    autonomous: bool = False
    confirmations: bool = True
    per_effect_overrides: dict[str, str] = field(default_factory=dict)
    blocked_apps: list[str] = field(default_factory=list)
    local_only: bool = False

    def __post_init__(self) -> None:
        cleaned: dict[str, str] = {}
        for effect, outcome in (self.per_effect_overrides or {}).items():
            value = str(outcome).strip().lower()
            if value not in ("allow", "confirm", "deny"):
                raise ValueError(
                    f"per-effect override for {effect!r} must be allow/confirm/deny, "
                    f"got {outcome!r}"
                )
            cleaned[normalize_effect(str(effect))] = value
        self.per_effect_overrides = cleaned
        self.blocked_apps = [str(a) for a in (self.blocked_apps or []) if str(a).strip()]

    def to_dict(self) -> dict[str, Any]:
        return {
            "autonomous": self.autonomous,
            "confirmations": self.confirmations,
            "per_effect_overrides": dict(self.per_effect_overrides),
            "blocked_apps": list(self.blocked_apps),
            "local_only": self.local_only,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PolicyConfig":
        return cls(
            autonomous=bool(data.get("autonomous", False)),
            confirmations=bool(data.get("confirmations", True)),
            per_effect_overrides=dict(data.get("per_effect_overrides") or {}),
            blocked_apps=list(data.get("blocked_apps") or []),
            local_only=bool(data.get("local_only", False)),
        )


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    reason: str
    tier: RiskTier
    effect: str = "none"

    @property
    def allowed(self) -> bool:
        return self.outcome is Outcome.ALLOW

    @property
    def requires_confirmation(self) -> bool:
        return self.outcome is Outcome.CONFIRM

    @property
    def denied(self) -> bool:
        return self.outcome is Outcome.DENY

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "reason": self.reason,
            "tier": self.tier.label,
            "effect": self.effect,
        }


def _is_secure_field(request: ActionRequest) -> bool:
    meta = request.metadata
    if meta.get("secure_field") or meta.get("password_field") or meta.get("is_password"):
        return True
    field_kind = str(meta.get("field_kind") or meta.get("field_type") or "").lower()
    if field_kind in ("password", "otp", "pin", "secure", "credential"):
        return True
    return bool(_SECURE_FIELD_RE.search(request.target or ""))


def classify(request: ActionRequest) -> tuple[RiskTier, str]:
    """Return ``(tier, effective_effect)`` for a request.  Pure and total."""
    effect = request.effect
    verb = request.verb

    # An explicit effect from the caller wins; otherwise infer from the verb,
    # then from a click's target label ("click 'Send'" is a send).
    if effect == "none":
        effect = _VERB_EFFECTS.get(verb, "none")
    if effect == "none" and verb in ("click", "double_click", "press", "select"):
        for pattern, target_effect in _TARGET_EFFECT_RES:
            if pattern.search(request.target or ""):
                effect = target_effect
                break

    if verb in ("type", "dictate", "write") or effect == "type":
        if _is_secure_field(request):
            return RiskTier.CRITICAL, "type_secure"
        if _COMPOSE_RE.search(request.target or "") or _COMPOSE_RE.search(request.app or ""):
            return RiskTier.SENSITIVE, "type"
        return RiskTier.ORDINARY, "type"

    if effect in _CRITICAL_EFFECTS:
        return RiskTier.CRITICAL, effect
    if effect in _SENSITIVE_EFFECTS:
        # Closing with unsaved work can destroy data: escalate.
        if effect == "close" and request.metadata.get("unsaved_changes"):
            return RiskTier.CRITICAL, effect
        return RiskTier.SENSITIVE, effect
    if effect != "none":
        # A caller-declared effect we do not know: fail safe.
        return RiskTier.SENSITIVE, effect
    if verb in _READ_ONLY_VERBS:
        return RiskTier.READ_ONLY, "none"
    if verb in _ORDINARY_VERBS:
        return RiskTier.ORDINARY, "none"
    return RiskTier.SENSITIVE, "unknown"


def _norm_app(value: str) -> str:
    s = (value or "").strip().lower().replace("\\", "/").rsplit("/", 1)[-1]
    return s[:-4] if s.endswith(".exe") else s


class PolicyEngine:
    """Stateless decider over a :class:`PolicyConfig` (swap config freely)."""

    def __init__(self, config: Optional[PolicyConfig] = None) -> None:
        self.config = config or PolicyConfig()

    def _blocked_app(self, request: ActionRequest) -> Optional[str]:
        app = _norm_app(request.app)
        target = _norm_app(request.target)
        for blocked in self.config.blocked_apps:
            norm = _norm_app(blocked)
            if norm and (norm == app or norm in app or (app and app in norm)
                         or norm == target):
                return blocked
        return None

    def decide(
        self,
        request: ActionRequest,
        user_text: Optional[str] = None,
        intent: Any = None,
    ) -> Decision:
        """Judge one action.  See module docstring for the decision order."""
        tier, effect = classify(request)
        cfg = self.config

        blocked = self._blocked_app(request)
        if blocked:
            return Decision(Outcome.DENY,
                            f"App {request.app or blocked!r} is on the blocked list.",
                            tier, effect)

        if cfg.local_only and request.provider_spec:
            base_url = str(request.metadata.get("base_url") or "") or None
            if not is_local_provider(request.provider_spec, base_url):
                return Decision(
                    Outcome.DENY,
                    f"Local-only mode blocks cloud provider {request.provider_spec!r}.",
                    tier, effect)

        kind = _INTENT_KIND.get(effect)
        if kind:
            scope = intent
            if scope is None:
                words = user_text if user_text is not None else request.user_text
                if words and IntentScope is not None:
                    scope = IntentScope(words)
            if scope is not None and scope.allows(kind) == "refused":
                return Decision(
                    Outcome.DENY,
                    f"The user explicitly refused to {effect}; action blocked.",
                    tier, effect)

        override = cfg.per_effect_overrides.get(effect)
        if override is None and effect == "type_secure":
            override = cfg.per_effect_overrides.get("type")
        if override is not None:
            return Decision(
                Outcome(override),
                f"Per-effect override for '{effect}' is set to {override}.",
                tier, effect)

        if tier is RiskTier.READ_ONLY:
            return Decision(Outcome.ALLOW, "Read-only action.", tier, effect)
        if tier is RiskTier.ORDINARY:
            if (request.source in _EXTERNAL_SOURCES and cfg.confirmations
                    and not cfg.autonomous):
                return Decision(
                    Outcome.CONFIRM,
                    f"Ordinary action from {request.source.value} source needs "
                    "confirmation (autonomous mode is off).",
                    tier, effect)
            return Decision(Outcome.ALLOW, "Ordinary action.", tier, effect)
        # SENSITIVE / CRITICAL: always confirm, autonomous or not.
        label = "Critical" if tier is RiskTier.CRITICAL else "Sensitive"
        what = effect if effect != "unknown" else f"unknown verb '{request.verb}'"
        return Decision(
            Outcome.CONFIRM,
            f"{label} action ({what}) always needs confirmation"
            + (" even in autonomous mode." if cfg.autonomous else "."),
            tier, effect)


# --------------------------------------------------------------------------
# Audit log
# --------------------------------------------------------------------------

class AuditLog:
    """Append-only JSONL audit trail with secret scrubbing and size rotation."""

    def __init__(self, path: Path | str, max_bytes: int = 1_000_000, backups: int = 3) -> None:
        self.path = Path(path)
        self.max_bytes = max(1024, int(max_bytes))
        self.backups = max(0, int(backups))
        self._lock = threading.Lock()

    def _rotate_if_needed(self, incoming: int) -> None:
        if not self.path.exists():
            return
        if self.path.stat().st_size + incoming <= self.max_bytes:
            return
        if self.backups == 0:
            self.path.write_text("", encoding="utf-8")
            return
        for i in range(self.backups, 0, -1):
            src = self.path if i == 1 else self.path.with_suffix(f"{self.path.suffix}.{i - 1}")
            dst = self.path.with_suffix(f"{self.path.suffix}.{i}")
            if src.exists():
                os.replace(src, dst)

    def record(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """Append one scrubbed event; returns what was stored."""
        row = dict(_scrub_value(dict(event)))
        row.setdefault("timestamp", _now_iso())
        line = json.dumps(row, ensure_ascii=False, default=str) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._rotate_if_needed(len(line.encode("utf-8")))
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        return row

    def log_decision(self, request: ActionRequest, decision: Decision) -> dict[str, Any]:
        return self.record({
            "kind": "policy_decision",
            "request": request.to_dict(scrub=True),
            "decision": decision.to_dict(),
        })

    def _read_all(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        rows: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows

    def tail(self, n: int = 20) -> list[dict[str, Any]]:
        rows = self._read_all()
        return rows[-max(0, n):] if n else []

    def query(
        self,
        *,
        source: Optional[str] = None,
        outcome: Optional[str] = None,
        effect: Optional[str] = None,
        app: Optional[str] = None,
        kind: Optional[str] = None,
        since: Optional[str] = None,
        until: Optional[str] = None,
        text_contains: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Filter entries; ISO timestamps compare lexicographically."""
        out: list[dict[str, Any]] = []
        for row in self._read_all():
            req = row.get("request") or {}
            dec = row.get("decision") or {}
            if kind and row.get("kind") != kind:
                continue
            if source and req.get("source") != source:
                continue
            if outcome and dec.get("outcome") != outcome:
                continue
            if effect and dec.get("effect") != effect and req.get("effect") != effect:
                continue
            if app and app.lower() not in str(req.get("app") or "").lower():
                continue
            ts = str(row.get("timestamp") or "")
            if since and ts < since:
                continue
            if until and ts > until:
                continue
            if text_contains and text_contains.lower() not in json.dumps(row).lower():
                continue
            out.append(row)
        return out[-limit:] if limit else out


# --------------------------------------------------------------------------
# Checkpoint / undo journal
# --------------------------------------------------------------------------

@dataclass
class UndoEntry:
    label: str
    timestamp: str = field(default_factory=_now_iso)
    metadata: dict[str, Any] = field(default_factory=dict)
    entry_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    restored: bool = False  # loaded from disk: callables did not survive
    undo_fn: Optional[Callable[[], str]] = field(default=None, repr=False)
    redo_fn: Optional[Callable[[], str]] = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        """Persistable metadata only — never callables."""
        return {
            "entry_id": self.entry_id,
            "label": scrub_secrets(self.label),
            "timestamp": self.timestamp,
            "metadata": _scrub_value(dict(self.metadata)),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "UndoEntry":
        return cls(
            label=str(data.get("label") or ""),
            timestamp=str(data.get("timestamp") or _now_iso()),
            metadata=dict(data.get("metadata") or {}),
            entry_id=str(data.get("entry_id") or uuid.uuid4().hex[:12]),
            restored=True,
        )


class CheckpointJournal:
    """Generalised undo/redo stack, API-compatible with ``assistant_tools.UndoJournal``.

    ``push(label, undo_fn)`` / ``undo_last() -> (bool, message)`` behave as the
    existing journal does; redo, labels, timestamps and metadata persistence
    are added on top.  Persisted entries keep their metadata across restarts
    but their callables do not, so undoing a restored entry reports honestly
    instead of pretending to have rolled anything back.
    """

    def __init__(self, max_entries: int = 50) -> None:
        self._undo: list[UndoEntry] = []
        self._redo: list[UndoEntry] = []
        self._max = max(1, int(max_entries))
        self._lock = threading.Lock()

    # -- stack operations --------------------------------------------------
    def push(
        self,
        label: str,
        undo_fn: Optional[Callable[[], str]] = None,
        redo_fn: Optional[Callable[[], str]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> UndoEntry:
        entry = UndoEntry(label=label, metadata=dict(metadata or {}),
                          undo_fn=undo_fn, redo_fn=redo_fn)
        with self._lock:
            self._undo.append(entry)
            del self._undo[:-self._max]
            self._redo.clear()  # a new action invalidates redo history
        return entry

    def checkpoint(self, label: str, **kwargs: Any) -> UndoEntry:
        """Alias for :meth:`push`, for callers that think in checkpoints."""
        return self.push(label, **kwargs)

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo)

    def labels(self) -> list[str]:
        return [e.label for e in self._undo]

    def entries(self) -> list[dict[str, Any]]:
        return [e.to_dict() for e in self._undo]

    def redo_entries(self) -> list[dict[str, Any]]:
        return [e.to_dict() for e in self._redo]

    def peek(self) -> Optional[UndoEntry]:
        return self._undo[-1] if self._undo else None

    def clear(self) -> None:
        with self._lock:
            self._undo.clear()
            self._redo.clear()

    def undo_last(self) -> tuple[bool, str]:
        with self._lock:
            if not self._undo:
                return False, ""
            entry = self._undo.pop()
            self._redo.append(entry)
        if entry.undo_fn is None:
            why = "restored from disk; its undo action did not survive restart" \
                if entry.restored else "no undo action was registered"
            return False, f"Cannot undo '{entry.label}': {why}."
        try:
            msg = entry.undo_fn()
            return True, msg or f"Undid: {entry.label}"
        except Exception as exc:  # surfaced, never swallowed silently
            return False, f"Undo failed for {entry.label}: {scrub_secrets(str(exc))}"

    def redo_last(self) -> tuple[bool, str]:
        with self._lock:
            if not self._redo:
                return False, ""
            entry = self._redo.pop()
            self._undo.append(entry)
        if entry.redo_fn is None:
            return False, f"Cannot redo '{entry.label}': no redo action was registered."
        try:
            msg = entry.redo_fn()
            return True, msg or f"Redid: {entry.label}"
        except Exception as exc:
            return False, f"Redo failed for {entry.label}: {scrub_secrets(str(exc))}"

    # -- persistence (metadata only) ---------------------------------------
    def save(self, path: Path | str) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "undo": [e.to_dict() for e in self._undo],
            "redo": [e.to_dict() for e in self._redo],
        }
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
        return p

    @classmethod
    def load(cls, path: Path | str, max_entries: int = 50) -> "CheckpointJournal":
        journal = cls(max_entries=max_entries)
        p = Path(path)
        if not p.exists():
            return journal
        data = json.loads(p.read_text(encoding="utf-8"))
        journal._undo = [UndoEntry.from_dict(d) for d in data.get("undo") or []][-journal._max:]
        journal._redo = [UndoEntry.from_dict(d) for d in data.get("redo") or []][-journal._max:]
        return journal
