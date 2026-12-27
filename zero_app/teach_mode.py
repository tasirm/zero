"""Teach Mode 2.0: semantic workflows, replay planning and skill packages.

Teach Mode records *what the user meant* (intent + semantic target) instead of
raw pixels, so a taught workflow can be replayed on a screen whose layout has
moved.  A recorded step keeps the element text/role it referred to plus the
original coordinates as a fallback; at replay time :func:`plan_replay`
re-resolves every step against the *current* screen-map elements and flags
steps that are unresolved or ambiguous instead of guessing silently.

Workflows can be exported as ``.zero-skill`` JSON packages with a SHA-256
integrity digest over the canonical payload and an optional HMAC-SHA256
signature made with a user-held key, so shared skills can be verified before
they are trusted.  :class:`SkillStore` keeps packages in a directory.

Pure stdlib; no Windows imports.  Element dicts follow the screen-map shape
(``text`` / ``role`` / ``rect`` / ``center`` / ``source``) and routine step
dicts follow ``routines.py`` (``{"text", "mode", "ts"}``).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
import unicodedata
import zipfile
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence, Union

__all__ = [
    "SemanticStep",
    "MappedPoint",
    "normalize_point",
    "scale_mapped_point",
    "mapped_click_step",
    "MappedRecorder",
    "TeachWorkflow",
    "TeachRecorder",
    "parse_command",
    "step_from_element",
    "steps_from_elements",
    "record_from_routine",
    "ResolvedStep",
    "ReplayPlan",
    "plan_replay",
    "score_element_match",
    "SKILL_FORMAT",
    "SKILL_FORMAT_VERSION",
    "SkillPackageError",
    "SkillIntegrityError",
    "SkillSignatureError",
    "canonical_json",
    "compute_digest",
    "export_skill",
    "import_skill",
    "verify_package",
    "SkillStore",
    "slugify",
    "SkillImportResult",
    "import_skills",
]

SKILL_FORMAT = "zero-skill"
SKILL_FORMAT_VERSION = 1
SKILL_SUFFIX = ".zero-skill"

# Actions a semantic step can carry.
ACTIONS = ("open", "click", "click_at", "type", "press", "scroll", "scroll_at", "wait", "say", "send")

# Actions that do not need a screen element to be replayed.
_NO_TARGET_ACTIONS = frozenset({"wait", "say", "press", "scroll", "click_at", "scroll_at"})

# ---------------------------------------------------------------------------
# Command parsing (English + Hinglish)
# ---------------------------------------------------------------------------

# Verb -> action.  Hinglish variants cover the phrasings Zero users actually
# say ("chrome kholo", "send dabao", "yeh bhej do", "likho hello").
_VERBS: dict[str, str] = {
    "open": "open", "launch": "open", "start": "open", "run": "open",
    "khol": "open", "kholo": "open", "kholna": "open", "chalao": "open",
    "chala": "open", "khul": "open",
    "click": "click", "tap": "click", "select": "click", "choose": "click",
    "dabao": "click", "dabana": "click", "daba": "click",
    "type": "type", "write": "type", "enter": "type", "input": "type",
    "likho": "type", "likh": "type", "likhna": "type",
    "press": "press", "hit": "press",
    "scroll": "scroll", "swipe": "scroll",
    "wait": "wait", "pause": "wait", "ruko": "wait", "ruk": "wait",
    "say": "say", "speak": "say", "bolo": "say", "bol": "say",
    "send": "send", "bhej": "send", "bhejo": "send", "bhejna": "send",
}

_FILLERS = {
    "please", "pls", "zara", "bhai", "yaar", "na", "toh", "to", "the", "a",
    "an", "on", "at", "in", "into", "par", "pe", "mein", "me", "ko", "do",
    "karo", "kar", "dena", "de", "now", "abhi", "jaldi", "just",
}

# Well-known apps, used to tag steps with an app context.
_KNOWN_APPS = {
    "chrome", "edge", "firefox", "brave", "notepad", "calculator", "calc",
    "explorer", "file explorer", "settings", "whatsapp", "telegram",
    "spotify", "vlc", "word", "excel", "powerpoint", "outlook", "gmail",
    "youtube", "vscode", "vs code", "code", "terminal", "powershell",
    "cmd", "paint", "photos", "camera", "clock", "calendar", "teams",
    "slack", "discord", "zoom", "notion", "github", "drive",
}

_KEY_NAMES = {
    "enter", "escape", "esc", "tab", "space", "backspace", "delete",
    "home", "end", "pageup", "pagedown", "up", "down", "left", "right",
    "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9", "f10", "f11",
    "f12",
}

_ROLE_HINTS = {
    "button": "button", "btn": "button", "link": "link", "tab": "tab",
    "menu": "menu", "checkbox": "checkbox", "icon": "icon",
    "field": "edit", "box": "edit", "input": "edit", "textbox": "edit",
    "dropdown": "combobox", "folder": "listitem", "file": "listitem",
}

_QUOTED_RE = re.compile(r"[\"'“”‘’]([^\"'“”‘’]+)[\"'“”‘’]")


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", (text or "").lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^a-z0-9+ ]+", " ", text).split())


def _strip_fillers(words: list[str]) -> list[str]:
    return [w for w in words if w not in _FILLERS]


# Hinglish verbs are usually sentence-final ("chrome kholo", "send dabao",
# "hello likho"), so a final Hinglish verb wins over an earlier verb word
# that is really the target element ("send" in "send dabao").
_FINAL_VERBS = {"dabao", "dabana", "kholo", "khol", "bhej", "bhejo",
                "likho", "bolo", "ruko", "chalao"}


def _detect_app(text_norm: str) -> str:
    for app in sorted(_KNOWN_APPS, key=len, reverse=True):
        if re.search(rf"\b{re.escape(app)}\b", text_norm):
            return app
    return ""



@dataclass
class MappedPoint:
    """Exact tapped point, stored absolute + normalized to its window.

    ``rel_x``/``rel_y`` are 0..1 fractions of ``window_rect`` so replay can
    scale to the current maximized window even if resolution/DPI changed.
    """

    x: int
    y: int
    rel_x: float
    rel_y: float
    window_rect: tuple[int, int, int, int]
    window_title: str = ""
    app: str = ""  # process exe, e.g. "chrome.exe"
    screen_size: tuple[int, int] = (0, 0)
    dpi_scale: float = 1.0
    maximized: bool = False
    zoom_percent: int = 100  # mapped skills assume window zoom 100%

    def __post_init__(self) -> None:
        self.x, self.y = int(self.x), int(self.y)
        self.rel_x = max(0.0, min(1.0, float(self.rel_x)))
        self.rel_y = max(0.0, min(1.0, float(self.rel_y)))
        r = tuple(int(v) for v in self.window_rect)
        if len(r) != 4:
            raise ValueError("window_rect must have 4 coordinates")
        self.window_rect = r  # type: ignore[assignment]
        ss = tuple(int(v) for v in (self.screen_size or (0, 0)))
        self.screen_size = (ss + (0, 0))[:2]  # type: ignore[assignment]
        self.dpi_scale = float(self.dpi_scale) or 1.0
        self.maximized = bool(self.maximized)
        self.zoom_percent = int(self.zoom_percent or 100)

    def to_dict(self) -> dict[str, Any]:
        return {"x": self.x, "y": self.y, "rel_x": self.rel_x,
                "rel_y": self.rel_y, "window_rect": list(self.window_rect),
                "window_title": self.window_title, "app": self.app,
                "screen_size": list(self.screen_size),
                "dpi_scale": self.dpi_scale, "maximized": self.maximized,
                "zoom_percent": self.zoom_percent}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MappedPoint":
        return cls(x=int(data.get("x", 0)), y=int(data.get("y", 0)),
                   rel_x=float(data.get("rel_x", 0.0)),
                   rel_y=float(data.get("rel_y", 0.0)),
                   window_rect=tuple(data.get("window_rect") or (0, 0, 0, 0)),  # type: ignore[arg-type]
                   window_title=str(data.get("window_title", "")),
                   app=str(data.get("app", "")),
                   screen_size=tuple(data.get("screen_size") or (0, 0)),  # type: ignore[arg-type]
                   dpi_scale=float(data.get("dpi_scale", 1.0)),
                   maximized=bool(data.get("maximized", False)),
                   zoom_percent=int(data.get("zoom_percent", 100) or 100))


def normalize_point(x: int, y: int,
                    rect: Sequence[int]) -> tuple[float, float]:
    """Absolute point -> 0..1 fractions of rect (clamped)."""
    left, top, right, bottom = (int(v) for v in rect)
    w, h = max(1, right - left), max(1, bottom - top)
    return (max(0.0, min(1.0, (int(x) - left) / w)),
            max(0.0, min(1.0, (int(y) - top) / h)))


def scale_mapped_point(point: MappedPoint,
                       current_rect: Sequence[int]) -> tuple[int, int]:
    """Resolve a mapped point against the current window rect.

    Exact absolute coordinates when the window rect is unchanged; otherwise
    normalized scaling (handles resolution/DPI/monitor-offset changes),
    clamped inside the current rect.
    """
    rect = tuple(int(v) for v in current_rect)
    if rect == point.window_rect:
        return point.x, point.y
    left, top, right, bottom = rect
    x = left + point.rel_x * max(1, right - left)
    y = top + point.rel_y * max(1, bottom - top)
    return (max(left, min(right - 1, int(round(x)))),
            max(top, min(bottom - 1, int(round(y)))))


def mapped_click_step(label: str, x: int, y: int,
                      window_rect: Sequence[int], *, app: str = "",
                      window_title: str = "",
                      screen_size: Sequence[int] = (0, 0),
                      dpi_scale: float = 1.0, maximized: bool = False,
                      zoom_percent: int = 100,
                      action: str = "click_at", value: str = "") -> SemanticStep:
    """Build a mapped click/scroll step from a tapped point."""
    rect = tuple(int(v) for v in window_rect)
    rel_x, rel_y = normalize_point(x, y, rect)
    point = MappedPoint(x=int(x), y=int(y), rel_x=rel_x, rel_y=rel_y,
                        window_rect=rect, window_title=window_title,
                        app=app, screen_size=tuple(screen_size),  # type: ignore[arg-type]
                        dpi_scale=dpi_scale, maximized=maximized,
                        zoom_percent=zoom_percent)
    label = (label or "mapped point").strip()
    verb = "scroll at" if action == "scroll_at" else "click"
    return SemanticStep(
        intent=f"{verb} {label} at {int(x)},{int(y)}", action=action,
        app=app, element_text=label, value=value,
        fallback_rect=rect, fallback_center=(int(x), int(y)),
        mapped=point, origin="mapped")


@dataclass
class SemanticStep:
    """One taught step: intent + semantic target + coordinate fallback."""

    intent: str
    action: str = "click"
    app: str = ""
    role: str = ""
    element_text: str = ""
    value: str = ""
    fallback_rect: Optional[tuple[int, int, int, int]] = None
    fallback_center: Optional[tuple[int, int]] = None
    confidence: float = 1.0
    wait_for: str = ""
    verify: str = ""
    mapped: Optional[MappedPoint] = None
    origin: str = "semantic"  # "semantic" | "mapped"

    def __post_init__(self) -> None:
        self.action = (self.action or "click").strip().lower()
        if self.fallback_rect is not None:
            r = tuple(int(v) for v in self.fallback_rect)  # type: ignore[arg-type]
            if len(r) != 4:
                raise ValueError("fallback_rect must have 4 coordinates")
            self.fallback_rect = r  # type: ignore[assignment]
            if self.fallback_center is None:
                self.fallback_center = ((r[0] + r[2]) // 2, (r[1] + r[3]) // 2)
        if self.fallback_center is not None:
            c = tuple(int(v) for v in self.fallback_center)  # type: ignore[arg-type]
            if len(c) != 2:
                raise ValueError("fallback_center must have 2 coordinates")
            self.fallback_center = c  # type: ignore[assignment]
        self.confidence = max(0.0, min(1.0, float(self.confidence)))
        if isinstance(self.mapped, Mapping):
            self.mapped = MappedPoint.from_dict(self.mapped)
        if self.mapped is not None and self.origin == "semantic":
            self.origin = "mapped"

    @property
    def needs_element(self) -> bool:
        if self.mapped is not None:
            return False
        return bool(self.element_text) and self.action not in _NO_TARGET_ACTIONS

    @property
    def is_mapped(self) -> bool:
        return self.mapped is not None or self.origin == "mapped"

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent,
            "action": self.action,
            "app": self.app,
            "role": self.role,
            "element_text": self.element_text,
            "value": self.value,
            "fallback_rect": list(self.fallback_rect) if self.fallback_rect else None,
            "fallback_center": list(self.fallback_center) if self.fallback_center else None,
            "confidence": self.confidence,
            "wait_for": self.wait_for,
            "verify": self.verify,
            "mapped": self.mapped.to_dict() if self.mapped else None,
            "origin": self.origin,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SemanticStep":
        return cls(
            intent=str(data.get("intent", "")),
            action=str(data.get("action", "click")),
            app=str(data.get("app", "")),
            role=str(data.get("role", "")),
            element_text=str(data.get("element_text", "")),
            value=str(data.get("value", "")),
            fallback_rect=data.get("fallback_rect"),  # type: ignore[arg-type]
            fallback_center=data.get("fallback_center"),  # type: ignore[arg-type]
            confidence=float(data.get("confidence", 1.0)),
            wait_for=str(data.get("wait_for", "")),
            verify=str(data.get("verify", "")),
            mapped=(MappedPoint.from_dict(data["mapped"])
                    if isinstance(data.get("mapped"), Mapping) else None),
            origin=str(data.get("origin", "semantic")),
        )


@dataclass
class TeachWorkflow:
    """A named, versioned sequence of semantic steps."""

    name: str
    steps: list[SemanticStep] = field(default_factory=list)
    description: str = ""
    created: float = field(default_factory=time.time)
    version: str = "1.0.0"
    author: str = ""

    @property
    def intents(self) -> list[str]:
        return [s.intent for s in self.steps if s.intent]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "steps": [s.to_dict() for s in self.steps],
            "created": self.created,
            "version": self.version,
            "author": self.author,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TeachWorkflow":
        steps = [SemanticStep.from_dict(s) for s in data.get("steps", [])]
        return cls(
            name=str(data.get("name", "untitled")),
            steps=steps,
            description=str(data.get("description", "")),
            created=float(data.get("created", time.time())),
            version=str(data.get("version", "1.0.0")),
            author=str(data.get("author", "")),
        )


def parse_command(text: str, mode: str = "") -> SemanticStep:
    """Convert one spoken/typed command into a :class:`SemanticStep`.

    Handles the common verbs (open/click/type/press/scroll/wait/say/send)
    plus Hinglish equivalents (khol, dabao, likho, bhej, ruko, bolo).
    Unknown phrasings still produce a step (action ``click``, low
    confidence, whole text as the element target) rather than being dropped.
    """
    raw = " ".join((text or "").strip().split())
    norm = _normalize(raw)
    words = norm.split()
    app = _detect_app(norm)

    quoted = _QUOTED_RE.search(raw)
    quoted_value = quoted.group(1).strip() if quoted else ""

    # Find the first recognised verb; everything after it is the argument.
    verb_idx = -1
    action = ""
    for i, w in enumerate(words):
        if w in _VERBS:
            # "enter" as a key name after press is not the type verb.
            if w == "enter" and i > 0 and words[i - 1] in ("press", "hit"):
                continue
            verb_idx, action = i, _VERBS[w]
            break

    # Sentence-final Hinglish verb wins: "send dabao" is click(Send).
    meaningful = [i for i, w in enumerate(words) if w not in _FILLERS]
    if meaningful:
        last = meaningful[-1]
        if words[last] in _FINAL_VERBS and last != verb_idx:
            verb_idx, action = last, _VERBS[words[last]]

    if verb_idx < 0:
        # Bare key name, e.g. a recorded "enter".
        if norm in _KEY_NAMES or "+" in norm:
            return SemanticStep(intent=f"press {norm}", action="press",
                                value=norm, app=app, confidence=0.8)
        return SemanticStep(intent=raw, action="click", app=app,
                            element_text=raw, confidence=0.4)

    rest_words = _strip_fillers(words[verb_idx + 1:])
    # Hinglish verbs often come last: "chrome kholo", "send dabao".
    lead_words = _strip_fillers(words[:verb_idx])
    if not rest_words and lead_words:
        rest_words = lead_words
    rest = " ".join(rest_words)

    role = ""
    for hint, mapped in _ROLE_HINTS.items():
        if hint in rest_words:
            role = mapped
            rest_words = [w for w in rest_words if w != hint]
            rest = " ".join(rest_words)
            break

    if action == "open":
        target = rest or app
        return SemanticStep(intent=f"open {target}".strip(), action="open",
                            app=target if target in _KNOWN_APPS else app,
                            element_text=target, role=role or "app",
                            confidence=0.95 if target else 0.5)
    if action == "click":
        return SemanticStep(intent=f"click {rest}".strip(), action="click",
                            app=app, role=role, element_text=rest,
                            confidence=0.95 if rest else 0.5)
    if action == "send":
        target = rest or "send"
        return SemanticStep(intent=f"send {target}".strip(), action="send",
                            app=app, role=role or "button",
                            element_text=target, confidence=0.9)
    if action == "type":
        # "type hello in search box" / "search box me hello likho".
        # Work on the unstripped words so the in/mein/me marker survives.
        element = ""
        value = quoted_value
        tail = words[verb_idx + 1:] or words[:verb_idx]
        marker = next((i for i, w in enumerate(tail)
                       if w in ("in", "into", "mein", "me")), -1)
        if marker >= 0:
            element = " ".join(_strip_fillers(tail[marker + 1:]))
            if not value:
                value = " ".join(_strip_fillers(tail[:marker]))
        if not value:
            value = rest
        return SemanticStep(intent=f"type {value}".strip(), action="type",
                            app=app, role=role or "edit",
                            element_text=element, value=value, confidence=0.9)
    if action == "press":
        key = rest.replace(" ", "+") if rest else ""
        return SemanticStep(intent=f"press {key}".strip(), action="press",
                            app=app, value=key,
                            confidence=0.95 if key else 0.5)
    if action == "scroll":
        direction = "up" if "up" in rest_words or "upar" in rest_words else "down"
        amount = next((w for w in rest_words if w.isdigit()), "")
        value = f"{direction} {amount}".strip()
        return SemanticStep(intent=f"scroll {value}", action="scroll",
                            app=app, value=value, confidence=0.95)
    if action == "wait":
        secs = next((w for w in rest_words if w.replace(".", "").isdigit()), "")
        value = secs or "1"
        return SemanticStep(intent=f"wait {value}s", action="wait", app=app,
                            value=value, wait_for=rest if not secs else "",
                            confidence=0.9)
    if action == "say":
        value = quoted_value or rest
        return SemanticStep(intent=f"say {value}".strip(), action="say",
                            app=app, value=value, confidence=0.95)
    return SemanticStep(intent=raw, action=action, app=app,
                        element_text=rest, confidence=0.6)


def _element_rect(el: Mapping[str, Any]) -> Optional[tuple[int, int, int, int]]:
    rect = el.get("rect") or el.get("bbox") or el.get("bounds")
    if rect and len(rect) == 4:
        return tuple(int(v) for v in rect)  # type: ignore[return-value]
    return None


def _element_center(el: Mapping[str, Any]) -> Optional[tuple[int, int]]:
    center = el.get("center")
    if center and len(center) == 2:
        return (int(center[0]), int(center[1]))
    if "cx" in el and "cy" in el:
        return (int(el["cx"]), int(el["cy"]))  # type: ignore[arg-type]
    rect = _element_rect(el)
    if rect:
        return ((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2)
    return None


def step_from_element(
    element: Mapping[str, Any],
    action: str = "click",
    value: str = "",
    app: str = "",
    intent: str = "",
) -> SemanticStep:
    """Build a semantic step from a screen-map element dict."""
    text = str(element.get("text") or element.get("label") or
               element.get("name") or "").strip()
    role = str(element.get("role") or "").strip()
    return SemanticStep(
        intent=intent or f"{action} {text}".strip(),
        action=action,
        app=app or str(element.get("app", "")),
        role=role,
        element_text=text,
        value=value,
        fallback_rect=_element_rect(element),
        fallback_center=_element_center(element),
        confidence=float(element.get("confidence", 1.0)),
    )


def steps_from_elements(
    elements: Iterable[Mapping[str, Any]], action: str = "click"
) -> list[SemanticStep]:
    return [step_from_element(el, action=action) for el in elements]


class TeachRecorder:
    """Accumulates semantic steps from commands, history and screen elements."""

    def __init__(self, name: str, description: str = "", author: str = "",
                 version: str = "1.0.0") -> None:
        self.name = name
        self.description = description
        self.author = author
        self.version = version
        self.steps: list[SemanticStep] = []

    def add_command(self, text: str, mode: str = "") -> SemanticStep:
        step = parse_command(text, mode=mode)
        self.steps.append(step)
        return step

    def add_history_step(self, step_dict: Mapping[str, Any]) -> SemanticStep:
        """Accept a routines.py step dict: ``{"text", "mode", "ts"}``."""
        return self.add_command(str(step_dict.get("text", "")),
                                mode=str(step_dict.get("mode", "")))

    def add_element_step(self, element: Mapping[str, Any],
                         action: str = "click", value: str = "") -> SemanticStep:
        step = step_from_element(element, action=action, value=value)
        self.steps.append(step)
        return step

    def add_step(self, step: SemanticStep) -> SemanticStep:
        self.steps.append(step)
        return step

    def add_mapped_tap(self, label: str, x: int, y: int,
                       window_rect: Sequence[int], **kw: Any) -> SemanticStep:
        step = mapped_click_step(label, x, y, window_rect, **kw)
        self.steps.append(step)
        return step

    def add_type_step(self, text: str) -> SemanticStep:
        step = SemanticStep(intent=f"type {text}", action="type",
                            value=text, origin="mapped")
        self.steps.append(step)
        return step

    def add_press_step(self, combo: str) -> SemanticStep:
        combo = (combo or "").strip().lower()
        step = SemanticStep(intent=f"press {combo}", action="press",
                            value=combo, origin="mapped")
        self.steps.append(step)
        return step

    def add_wait_step(self, seconds: float) -> SemanticStep:
        secs = max(0.0, float(seconds))
        step = SemanticStep(intent=f"wait {secs:g} seconds", action="wait",
                            value=f"{secs:g}", origin="mapped")
        self.steps.append(step)
        return step

    def build(self) -> TeachWorkflow:
        return TeachWorkflow(name=self.name, steps=list(self.steps),
                             description=self.description,
                             version=self.version, author=self.author)

    @classmethod
    def from_routine(cls, name: str, routine_steps: Sequence[Mapping[str, Any]],
                     description: str = "", author: str = "") -> TeachWorkflow:
        rec = cls(name, description=description, author=author)
        for s in routine_steps:
            if isinstance(s, Mapping) and str(s.get("text", "")).strip():
                rec.add_history_step(s)
        return rec.build()


class MappedRecorder:
    """State machine for tap-by-tap mapped recording (pure, testable).

    Sequence: tap -> (label) -> type/press/wait -> tap ...  Steps can be
    deleted/reordered before building the workflow.
    """

    def __init__(self, name: str = "", description: str = "") -> None:
        self.name = name
        self.description = description
        self.steps: list[SemanticStep] = []
        self.pending_label: str = ""

    def set_label(self, label: str) -> None:
        self.pending_label = (label or "").strip()

    def tap(self, x: int, y: int, window_rect: Sequence[int],
            label: str = "", **kw: Any) -> SemanticStep:
        step = mapped_click_step(label or self.pending_label or "mapped point",
                                 x, y, window_rect, **kw)
        self.steps.append(step)
        self.pending_label = ""
        return step

    def type_text(self, text: str) -> SemanticStep:
        step = SemanticStep(intent=f"type {text}", action="type",
                            value=text, origin="mapped")
        self.steps.append(step)
        return step

    def press(self, combo: str) -> SemanticStep:
        combo = (combo or "").strip().lower()
        step = SemanticStep(intent=f"press {combo}", action="press",
                            value=combo, origin="mapped")
        self.steps.append(step)
        return step

    def wait(self, seconds: float) -> SemanticStep:
        secs = max(0.0, float(seconds))
        step = SemanticStep(intent=f"wait {secs:g} seconds", action="wait",
                            value=f"{secs:g}", origin="mapped")
        self.steps.append(step)
        return step

    def delete(self, index: int) -> bool:
        if 0 <= index < len(self.steps):
            del self.steps[index]
            return True
        return False

    def move(self, index: int, delta: int) -> bool:
        target = index + delta
        if 0 <= index < len(self.steps) and 0 <= target < len(self.steps):
            self.steps[index], self.steps[target] = \
                self.steps[target], self.steps[index]
            return True
        return False

    def clear(self) -> None:
        self.steps.clear()
        self.pending_label = ""

    def build(self, name: str = "", description: str = "") -> TeachWorkflow:
        return TeachWorkflow(name=name or self.name or "untitled",
                             steps=list(self.steps),
                             description=description or self.description)


def record_from_routine(name: str, routine_steps: Sequence[Mapping[str, Any]],
                        description: str = "", author: str = "") -> TeachWorkflow:
    return TeachRecorder.from_routine(name, routine_steps,
                                      description=description, author=author)


# ---------------------------------------------------------------------------
# Replay planning
# ---------------------------------------------------------------------------

_SOURCE_BONUS = {"dom": 0.03, "uia": 0.025, "desktop": 0.015,
                 "taskbar": 0.01, "ocr": 0.0, "icon": 0.0}


def score_element_match(step: SemanticStep, element: Mapping[str, Any]) -> float:
    """Score how well a current screen element matches a taught step (0..1)."""
    target = _normalize(step.element_text)
    text = _normalize(str(element.get("text") or element.get("label") or
                           element.get("name") or ""))
    if not target or not text:
        return 0.0
    if target == text:
        score = 1.0
    elif target in text or text in target:
        shorter, longer = sorted((len(target), len(text)))
        score = 0.75 + 0.2 * (shorter / max(longer, 1))
    else:
        t_tokens, e_tokens = set(target.split()), set(text.split())
        overlap = len(t_tokens & e_tokens) / max(len(t_tokens | e_tokens), 1)
        ratio = SequenceMatcher(None, target, text).ratio()
        score = max(overlap, ratio * 0.9)
    role = str(element.get("role") or "").strip().lower()
    if step.role and role:
        score += 0.05 if step.role.lower() == role else -0.05
    score += _SOURCE_BONUS.get(str(element.get("source", "")).lower(), 0.0)
    return max(0.0, min(1.0, score))


@dataclass
class ResolvedStep:
    """One step of a replay plan, resolved against the current screen."""

    step: SemanticStep
    status: str  # "resolved" | "unresolved" | "ambiguous"
    element: Optional[dict[str, Any]] = None
    score: float = 0.0
    needs_confirmation: bool = False
    candidates: list[tuple[float, dict[str, Any]]] = field(default_factory=list)
    reason: str = ""
    point: Optional[tuple[int, int]] = None
    needs_maximize: bool = False
    warning: str = ""

    @property
    def target_center(self) -> Optional[tuple[int, int]]:
        if self.point is not None:
            return self.point
        if self.element is not None:
            center = _element_center(self.element)
            if center is not None:
                return center
        return self.step.fallback_center

    @property
    def using_fallback(self) -> bool:
        return self.element is None and self.step.fallback_center is not None


@dataclass
class ReplayPlan:
    workflow_name: str
    steps: list[ResolvedStep] = field(default_factory=list)

    @property
    def resolved(self) -> list[ResolvedStep]:
        return [s for s in self.steps if s.status == "resolved"]

    @property
    def unresolved(self) -> list[ResolvedStep]:
        return [s for s in self.steps if s.status == "unresolved"]

    @property
    def ambiguous(self) -> list[ResolvedStep]:
        return [s for s in self.steps if s.status == "ambiguous"]

    @property
    def ready(self) -> bool:
        """True when every step can run without asking the user."""
        return all(s.status == "resolved" and not s.needs_confirmation
                   for s in self.steps)

    def summary(self) -> str:
        return (f"{self.workflow_name}: {len(self.resolved)} resolved, "
                f"{len(self.ambiguous)} ambiguous, "
                f"{len(self.unresolved)} unresolved of {len(self.steps)} steps")


def plan_replay(
    workflow: TeachWorkflow,
    elements: Sequence[Mapping[str, Any]],
    min_score: float = 0.45,
    ambiguity_margin: float = 0.08,
    current_window: Optional[Mapping[str, Any]] = None,
) -> ReplayPlan:
    """Resolve every workflow step against the current screen elements.

    Steps that need no element (wait/say/press/scroll, or type with no
    target field) resolve immediately.  Element steps pick the best-scoring
    element; if the runner-up is within ``ambiguity_margin`` the step is
    flagged ``ambiguous`` / ``needs_confirmation`` instead of guessing, and
    if nothing reaches ``min_score`` the step is ``unresolved`` and carries
    its recorded fallback coordinates.
    """
    els = [dict(el) for el in elements]
    plan = ReplayPlan(workflow_name=workflow.name)
    for step in workflow.steps:
        if step.mapped is not None:
            mp = step.mapped
            cur_rect = None
            cur_max = None
            if current_window:
                cur_rect = current_window.get("rect")
                cur_max = current_window.get("maximized")
            point = (scale_mapped_point(mp, cur_rect) if cur_rect
                     else (mp.x, mp.y))
            warning = ""
            cur_zoom = current_window.get("zoom_percent") if current_window else None
            if cur_zoom is not None and int(cur_zoom) != mp.zoom_percent:
                warning = (f"window zoom is {int(cur_zoom)}%, mapped at "
                           f"{mp.zoom_percent}%; reset zoom to "
                           f"{mp.zoom_percent}% before replay")
            if cur_rect and tuple(int(v) for v in cur_rect) != mp.window_rect:
                warning = (warning + "; " if warning else "") + (
                    "window size/position differs from recording; "
                    "using normalized scaling")
            plan.steps.append(ResolvedStep(
                step=step, status="resolved", score=1.0, point=point,
                needs_maximize=bool(mp.maximized and cur_max is False),
                warning=warning,
                reason=(f"mapped point {point[0]},{point[1]} "
                        f"({mp.rel_x:.1%}, {mp.rel_y:.1%} of "
                        f"{mp.app or mp.window_title or 'window'}"
                        f"{', maximized' if mp.maximized else ''})")))
            continue
        if not step.needs_element:
            plan.steps.append(ResolvedStep(
                step=step, status="resolved", score=1.0,
                reason="no screen element required"))
            continue
        scored = sorted(
            ((score_element_match(step, el), el) for el in els),
            key=lambda pair: pair[0], reverse=True)
        scored = [(s, el) for s, el in scored if s > 0]
        if not scored or scored[0][0] < min_score:
            plan.steps.append(ResolvedStep(
                step=step, status="unresolved",
                score=scored[0][0] if scored else 0.0,
                candidates=scored[:3],
                reason=(f"no element matching {step.element_text!r} "
                        f"above {min_score:.2f}; using fallback coordinates"
                        if step.fallback_center else
                        f"no element matching {step.element_text!r}")))
            continue
        best_score, best_el = scored[0]
        if (len(scored) > 1 and scored[1][0] >= min_score
                and best_score - scored[1][0] <= ambiguity_margin):
            plan.steps.append(ResolvedStep(
                step=step, status="ambiguous", element=best_el,
                score=best_score, needs_confirmation=True,
                candidates=scored[:3],
                reason=(f"top matches too close "
                        f"({best_score:.2f} vs {scored[1][0]:.2f}); "
                        f"confirmation required")))
        else:
            plan.steps.append(ResolvedStep(
                step=step, status="resolved", element=best_el,
                score=best_score, candidates=scored[:3],
                reason="matched current screen element"))
    return plan


# ---------------------------------------------------------------------------
# Skill packages (.zero-skill): integrity digest + optional HMAC signature
# ---------------------------------------------------------------------------

class SkillPackageError(Exception):
    """Base error for skill package export/import problems."""


class SkillIntegrityError(SkillPackageError):
    """The payload does not match its recorded SHA-256 digest (tampered)."""


class SkillSignatureError(SkillPackageError):
    """Signature missing, required-but-absent, or does not verify."""


def canonical_json(payload: Any) -> bytes:
    """Deterministic JSON encoding used for digests and signatures."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def compute_digest(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload)).hexdigest()


def _key_bytes(key: Union[str, bytes]) -> bytes:
    return key.encode("utf-8") if isinstance(key, str) else bytes(key)


def _sign_digest(digest: str, key: Union[str, bytes]) -> str:
    return hmac.new(_key_bytes(key), digest.encode("ascii"),
                    hashlib.sha256).hexdigest()


def export_skill(
    workflow: TeachWorkflow,
    path: Optional[Union[str, Path]] = None,
    signing_key: Optional[Union[str, bytes]] = None,
) -> dict[str, Any]:
    """Build a ``.zero-skill`` package dict; also write it when *path* given.

    The manifest carries a SHA-256 digest of the canonical workflow payload.
    With *signing_key*, an HMAC-SHA256 signature over that digest is added,
    so recomputing the digest after tampering still fails verification.
    """
    payload = workflow.to_dict()
    digest = compute_digest(payload)
    manifest: dict[str, Any] = {
        "format": SKILL_FORMAT,
        "format_version": SKILL_FORMAT_VERSION,
        "name": workflow.name,
        "version": workflow.version,
        "author": workflow.author,
        "created": workflow.created,
        "exported_at": time.time(),
        "step_count": len(workflow.steps),
        "digest_alg": "sha256",
        "digest": digest,
        "signature_alg": "hmac-sha256" if signing_key else None,
        "signature": _sign_digest(digest, signing_key) if signing_key else None,
    }
    package = {"manifest": manifest, "payload": payload}
    if path is not None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(package, indent=2, ensure_ascii=False),
                     encoding="utf-8")
    return package


def verify_package(
    package: Mapping[str, Any],
    signing_key: Optional[Union[str, bytes]] = None,
    require_signature: bool = False,
) -> dict[str, Any]:
    """Verify format, digest and (when applicable) signature.

    Returns the manifest on success; raises :class:`SkillIntegrityError` or
    :class:`SkillSignatureError` otherwise.  Passing *signing_key* asserts
    the package must be signed with that key.
    """
    if not isinstance(package, Mapping):
        raise SkillPackageError("skill package must be a JSON object")
    manifest = package.get("manifest")
    payload = package.get("payload")
    if not isinstance(manifest, Mapping) or not isinstance(payload, Mapping):
        raise SkillPackageError("skill package needs 'manifest' and 'payload'")
    if manifest.get("format") != SKILL_FORMAT:
        raise SkillPackageError(
            f"unsupported skill format: {manifest.get('format')!r}")
    if int(manifest.get("format_version", 0)) > SKILL_FORMAT_VERSION:
        raise SkillPackageError(
            f"skill format_version {manifest.get('format_version')} is newer "
            f"than supported {SKILL_FORMAT_VERSION}")
    digest = compute_digest(payload)
    recorded = str(manifest.get("digest", ""))
    if not recorded or not hmac.compare_digest(digest, recorded):
        raise SkillIntegrityError(
            "skill payload digest mismatch; package was modified or corrupted")
    signature = manifest.get("signature")
    if require_signature and not signature:
        raise SkillSignatureError("skill package is not signed")
    if signature:
        if signing_key is None:
            if require_signature:
                raise SkillSignatureError(
                    "skill package is signed but no signing key was provided")
        else:
            expected = _sign_digest(digest, signing_key)
            if not hmac.compare_digest(expected, str(signature)):
                raise SkillSignatureError(
                    "skill signature does not verify with the provided key")
    elif signing_key is not None:
        raise SkillSignatureError(
            "signing key provided but skill package has no signature")
    return dict(manifest)


def import_skill(
    source: Union[str, Path, Mapping[str, Any]],
    signing_key: Optional[Union[str, bytes]] = None,
    require_signature: bool = False,
) -> TeachWorkflow:
    """Load and verify a skill package from a path, JSON text or dict."""
    if isinstance(source, Mapping):
        package: Any = source
    elif isinstance(source, Path) or (
            isinstance(source, str) and not source.lstrip().startswith("{")):
        text = Path(source).read_text(encoding="utf-8")
        package = json.loads(text)
    else:
        package = json.loads(source)
    verify_package(package, signing_key=signing_key,
                   require_signature=require_signature)
    return TeachWorkflow.from_dict(package["payload"])


# ---------------------------------------------------------------------------
# Skill store
# ---------------------------------------------------------------------------

def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", _normalize(name)).strip("-")
    return slug or "skill"


class SkillStore:
    """Directory of ``.zero-skill`` packages with save/list/load/search."""

    def __init__(self, directory: Union[str, Path]) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def _path_for(self, name: str) -> Path:
        return self.directory / f"{slugify(name)}{SKILL_SUFFIX}"

    def save(self, workflow: TeachWorkflow,
             signing_key: Optional[Union[str, bytes]] = None) -> Path:
        path = self._path_for(workflow.name)
        export_skill(workflow, path=path, signing_key=signing_key)
        return path

    def load(self, name: str,
             signing_key: Optional[Union[str, bytes]] = None,
             require_signature: bool = False) -> TeachWorkflow:
        candidate = Path(name)
        path = candidate if candidate.suffix == SKILL_SUFFIX and candidate.exists() \
            else self._path_for(name)
        if not path.exists():
            raise FileNotFoundError(f"no skill named {name!r} in {self.directory}")
        return import_skill(path, signing_key=signing_key,
                            require_signature=require_signature)

    def delete(self, name: str) -> bool:
        path = self._path_for(name)
        if path.exists():
            path.unlink()
            return True
        return False

    def list_skills(self) -> list[dict[str, Any]]:
        """Metadata for every readable package, sorted by name."""
        out: list[dict[str, Any]] = []
        for path in sorted(self.directory.glob(f"*{SKILL_SUFFIX}")):
            try:
                package = json.loads(path.read_text(encoding="utf-8"))
                manifest = package.get("manifest", {})
                out.append({
                    "name": manifest.get("name", path.stem),
                    "version": manifest.get("version", ""),
                    "author": manifest.get("author", ""),
                    "step_count": manifest.get("step_count", 0),
                    "signed": bool(manifest.get("signature")),
                    "path": str(path),
                })
            except Exception:
                continue
        return sorted(out, key=lambda m: str(m["name"]).lower())

    def list_names(self) -> list[str]:
        return [str(m["name"]) for m in self.list_skills()]

    def search(self, query: str) -> list[TeachWorkflow]:
        """Find skills whose name, description or step intents match *query*."""
        q = _normalize(query)
        if not q:
            return []
        results: list[TeachWorkflow] = []
        for meta in self.list_skills():
            try:
                workflow = self.load(str(meta["name"]))
            except Exception:
                continue
            haystack = _normalize(" ".join(
                [workflow.name, workflow.description, *workflow.intents,
                 *(s.element_text for s in workflow.steps)]))
            if q in haystack or all(w in haystack for w in q.split()):
                results.append(workflow)
        return results


# ---------------------------------------------------------------------------
# Batch import (multiple .zero-skill files and/or .zip skill packs)
# ---------------------------------------------------------------------------

MAX_IMPORT_SOURCES = 200          # files/archives per batch
MAX_ZIP_ENTRIES = 200             # entries inspected per archive
MAX_SKILLS_PER_ZIP = 100          # .zero-skill entries imported per archive
MAX_SKILL_BYTES = 1_000_000       # uncompressed size cap per skill package
MAX_ZIP_TOTAL_BYTES = 10_000_000  # uncompressed skill bytes per archive


@dataclass
class SkillImportResult:
    """Outcome of a batch import: what landed, what was skipped, what failed."""

    imported: list[str] = field(default_factory=list)
    # (source label, skill name, reason)
    skipped: list[tuple[str, str, str]] = field(default_factory=list)
    # (source label, reason)
    errors: list[tuple[str, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.imported) and not self.errors

    def summary(self) -> str:
        parts = [f"Imported {len(self.imported)}"]
        if self.skipped:
            parts.append(f"skipped {len(self.skipped)} duplicate"
                         + ("s" if len(self.skipped) != 1 else ""))
        if self.errors:
            parts.append(f"{len(self.errors)} failed")
        text = ", ".join(parts) + "."
        details = [f"{name} (already exists)" for _src, name, _r in self.skipped]
        details += [f"{src}: {reason}" for src, reason in self.errors]
        if details:
            text += " " + "; ".join(details)
        return text


def _is_traversal_entry(name: str) -> bool:
    parts = name.replace("\\", "/").split("/")
    return name.startswith(("/", "\\")) or ".." in parts or ":" in parts[0]


def _iter_zip_skills(path: Path, result: SkillImportResult):
    """Yield (label, workflow) for verified skills inside a .zip pack.

    Non-skill entries (README.md etc.) are ignored. Path-traversal entries
    and oversized/tampered packages are reported in ``result.errors`` and
    never extracted to disk — packages are parsed in memory only.
    """
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        result.errors.append((path.name, f"not a readable zip: {exc}"))
        return
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            result.errors.append(
                (path.name, f"zip has {len(infos)} entries "
                            f"(limit {MAX_ZIP_ENTRIES}); nothing imported"))
            return
        total = 0
        count = 0
        for info in infos:
            name = info.filename
            if info.is_dir() or not name.lower().endswith(SKILL_SUFFIX):
                continue  # README and friends are not skills; ignore quietly
            label = f"{path.name}:{Path(name).name}"
            if _is_traversal_entry(name):
                result.errors.append((label, "unsafe path in zip; rejected"))
                continue
            count += 1
            if count > MAX_SKILLS_PER_ZIP:
                result.errors.append(
                    (path.name, f"more than {MAX_SKILLS_PER_ZIP} skills "
                                "in zip; rest ignored"))
                return
            if info.file_size > MAX_SKILL_BYTES:
                result.errors.append(
                    (label, f"skill package too large "
                            f"({info.file_size} bytes, limit {MAX_SKILL_BYTES})"))
                continue
            total += info.file_size
            if total > MAX_ZIP_TOTAL_BYTES:
                result.errors.append(
                    (path.name, "zip skill content too large; rest ignored"))
                return
            try:
                text = archive.read(info).decode("utf-8")
                yield label, import_skill(text)  # verifies SHA-256 integrity
            except Exception as exc:  # tampered/corrupt: report, keep going
                result.errors.append((label, str(exc)))


def import_skills(store: SkillStore,
                  sources: Sequence[Union[str, Path]],
                  overwrite: bool = False) -> SkillImportResult:
    """Import many ``.zero-skill`` files and/or ``.zip`` packs into *store*.

    Every package is integrity-verified. Failures are collected per file and
    never abort the batch. A skill whose name (slug) already exists — in the
    store or earlier in this batch — is skipped and reported, never silently
    overwritten, unless *overwrite* is True.
    """
    result = SkillImportResult()
    seen = {slugify(n) for n in store.list_names()}
    paths = [Path(s) for s in sources]
    if len(paths) > MAX_IMPORT_SOURCES:
        result.errors.append(
            ("batch", f"{len(paths)} files selected "
                      f"(limit {MAX_IMPORT_SOURCES}); nothing imported"))
        return result

    def accept(label: str, workflow: TeachWorkflow) -> None:
        slug = slugify(workflow.name)
        if slug in seen and not overwrite:
            result.skipped.append((label, workflow.name, "duplicate"))
            return
        try:
            store.save(workflow)
        except Exception as exc:
            result.errors.append((label, f"could not save: {exc}"))
            return
        seen.add(slug)
        result.imported.append(workflow.name)

    for path in paths:
        suffix = path.suffix.lower()
        if suffix == ".zip":
            for label, workflow in _iter_zip_skills(path, result):
                accept(label, workflow)
        elif suffix == SKILL_SUFFIX:
            try:
                accept(path.name, import_skill(path))
            except Exception as exc:
                result.errors.append((path.name, str(exc)))
        else:
            result.errors.append(
                (path.name, "not a .zero-skill file or .zip pack"))
    return result
