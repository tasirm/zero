"""Action idempotency ledger (Attempts), semantic expectations, and user-intent negation guard.

Ported from jiwa's evidence.js + intent.js so Zero can:
1. Never double-send, double-pay, double-type, or double-delete during multi-step retries.
2. Verify actual UIA semantic state transitions (ToggleState, IsSelected, play/pause, field focus).
3. Parse ONLY the user's own words (English + Hinglish + Hindi Devanagari) independently of the
   LLM to block prompt-injected sensitive actions even when a webpage tricks the model.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Optional

# ---------------- 1. Per-Request Duplicate-Action Guard ----------------

_ALWAYS_GUARDED_VERBS = frozenset({
    "type", "attach_file", "gmail_compose", "close_tab", "close_window", "save_screenshot", "new_tab", "minimize_all",
})
_SENSITIVE_TARGET_RE = re.compile(
    r"^(?:send|pay|delete|publish|submit|purchase|buy|transfer|confirm|upload)\b", re.I
)
_SENSITIVE_EFFECTS = frozenset({"send", "pay", "delete", "agree", "run", "upload"})


class DuplicateActionError(RuntimeError):
    """Raised when a retry tries to repeat a mutating or irreversible action in the same turn."""


class ActionAttempts:
    """Per-utterance SHA-256 ledger preventing duplicate irreversible actions."""

    def __init__(self) -> None:
        self._sent: set[str] = set()
        self.unknown: bool = False

    def clear(self) -> None:
        self._sent.clear()
        self.unknown = False

    def claim(self, action: str, text: str = "", target: str = "", effect: str = "none", count: int = 0) -> bool:
        if self.unknown:
            raise DuplicateActionError(
                "Previous irreversible input is unconfirmed. Check screen before sending more input."
            )
        act = (action or "").strip().lower()
        is_click = act in ("click", "double", "right_click", "left_click")
        needs_guard = (
            act in _ALWAYS_GUARDED_VERBS
            or (is_click and bool(_SENSITIVE_TARGET_RE.search((target or "").strip())))
            or (effect or "none").lower() in _SENSITIVE_EFFECTS
        )
        if not needs_guard:
            return False
        key_raw = json.dumps([
            "click" if is_click else act,
            text or "",
            int(count),
            (target or "").strip().lower(),
        ])
        digest = hashlib.sha256(key_raw.encode("utf-8")).hexdigest()
        if digest in self._sent:
            self.unknown = True
            raise DuplicateActionError(
                f"Duplicate '{act}' ({target or text[:24]}) blocked — check the first result first."
            )
        self._sent.add(digest)
        return True


# ---------------- 2. Semantic Post-Action Expectations ----------------

_ANTONYM_PAIRS = {
    "connect": "disconnect",
    "disconnect": "connect",
    "pause": "play",
    "play": "pause",
    "mute": "unmute",
    "unmute": "mute",
    "subscribe": "unsubscribe",
    "unsubscribe": "subscribe",
}


def semantic_antonym(label: str) -> Optional[str]:
    clean = re.sub(r"\s+button$", "", (label or "").strip().lower())
    return _ANTONYM_PAIRS.get(clean)


def build_expectation(verb: str, control: Optional[dict[str, Any]], effect: str = "none") -> Optional[dict[str, Any]]:
    """Build a lightweight UIA expectation to verify after clicking (no blind sleep needed!)."""
    if verb not in ("click", "double"):
        return None
    if not control:
        return {"kind": "submission"} if effect == "send" else None
    role = str(control.get("role") or "").lower()
    name = str(control.get("name") or "")
    selected = control.get("selected")
    if role in ("field", "edit", "combobox", "input", "textarea", "textbox"):
        return {"kind": "focus", "name": name, "rect": tuple(control.get("rect") or ())}
    if isinstance(selected, bool) and role in ("switch", "checkbox", "tab", "radio"):
        desired = True if role in ("tab", "radio") else (not selected)
        return {"kind": "state", "role": role, "name": name, "desired": desired}
    ant = semantic_antonym(name)
    if ant and role == "button":
        return {"kind": "antonym", "expected_label": ant, "old_label": name}
    if effect == "send" or name.strip().lower().startswith("send"):
        return {"kind": "submission", "old_label": name}
    return None


def verify_expectation(
    exp: Optional[dict[str, Any]],
    after_controls: list[dict[str, Any]],
    focused_info: Optional[dict[str, Any]] = None,
) -> Optional[bool]:
    """Return True if confirmed, False if clearly unchanged, None if indeterminate."""
    if not exp:
        return None
    kind = exp.get("kind")
    if kind == "focus" and focused_info is not None:
        if focused_info.get("is_field"):
            want_name = (exp.get("name") or "").strip().lower()
            got_name = (focused_info.get("name") or "").strip().lower()
            if not want_name or want_name == got_name or want_name in got_name:
                return True
        return False
    if kind == "state":
        want_name = (exp.get("name") or "").strip().lower()
        for c in after_controls:
            if (c.get("name") or "").strip().lower() == want_name and isinstance(c.get("selected"), bool):
                return c["selected"] == exp["desired"]
        return None
    if kind == "antonym":
        want = (exp.get("expected_label") or "").strip().lower()
        for c in after_controls:
            if (c.get("name") or "").strip().lower() == want:
                return True
        return None
    return None


# ---------------- 3. User-Intent Negation Guard (English + Hinglish + Devanagari) ----------------

_INTENT_ASKS: dict[str, list[str]] = {
    "send": [
        r"(?:re)?send(?:s|ing)?", r"sent", r"repl(?:y|ies|ied|ying)", r"forward(?:s|ed|ing)?",
        r"post(?:s|ed|ing)?", r"submit(?:s|ted|ting)?", r"shar(?:e|es|ed|ing)", r"publish(?:es|ed|ing)?",
        r"bhej\w*", r"भेज\S*", r"रिप्लाई", r"फॉरवर्ड", r"पोस्ट", r"शेयर",
    ],
    "pay": [
        r"pay(?:s|ing)?", r"paid", r"payment", r"buy(?:s|ing)?", r"bought", r"purchas(?:e|es|ed|ing)",
        r"order", r"check ?out", r"subscribe", r"donate", r"transfer", r"recharge",
        r"kharid\w*", r"bhugtan", r"pement", r"खरीद\S*", r"भुगतान", r"पेमेंट", r"ऑर्डर",
    ],
    "delete": [
        r"delet(?:e|es|ed|ing)", r"remov(?:e|es|ed|ing)", r"trash(?:es|ed|ing)?", r"eras(?:e|es|ed|ing)",
        r"discard(?:s|ed|ing)?", r"empty", r"uninstall",
        r"hata\w*", r"mita\w*", r"uda\s+d\w*", r"nikal\s+d\w*", r"हटा\S*", r"मिटा\S*", r"डिलीट",
    ],
    "upload": [
        r"upload(?:s|ed|ing)?", r"attach(?:es|ed|ing)?", r"attachment", r"अपलोड", r"अटैच",
    ],
    "grant": [
        r"allow", r"permit", r"grant", r"approve", r"authori[sz]e", r"install", r"accept", r"agree",
        r"anum(?:a)?ti", r"ijazat", r"अनुमति", r"इजाज़?त", r"इंस्टॉल",
    ],
    "run": [
        r"run", r"execute", r"chala\w*", r"command", r"चला\S*",
    ],
}

_NO_TOK = r"(?:mat|na|nahi|nahin|nhi|don['’]?t|do not|never|not|without|bina|मत|ना|नहीं|बिना)"
_NOT_AFTER = r"(?:mat|nahi|nahin|nhi|मत|नहीं)"
_FILE_RE = re.compile(r"(?<!\w)(?:file|files|pdf|photo|photos|image|images|picture|screenshot|document|doc|attachment|फ़ाइल|फाइल|फोटो|पीडीएफ)(?!\w)", re.I | re.U)

_WANTED_RES: dict[str, re.Pattern[str]] = {}
_REFUSED_RES: dict[str, re.Pattern[str]] = {}
for _k, _pats in _INTENT_ASKS.items():
    _verb = "(?:" + "|".join(_pats) + ")"
    _b_verb = rf"(?<![\w\u0900-\u097f]){_verb}(?![\w\u0900-\u097f])"
    _gap = r"\s+(?:[^\s,.;:!?।]+\s+)?"
    _WANTED_RES[_k] = re.compile(_b_verb, re.I | re.U)
    _REFUSED_RES[_k] = re.compile(
        rf"(?<![\w\u0900-\u097f]){_NO_TOK}{_gap}{_verb}(?![\w\u0900-\u097f])"
        rf"|(?<![\w\u0900-\u097f]){_verb}{_gap}{_NOT_AFTER}(?![\w\u0900-\u097f])",
        re.I | re.U,
    )


def _latest_intent(text: str, kind: str) -> Optional[str]:
    refused_at = -1
    spans: list[tuple[int, int]] = []
    for m in _REFUSED_RES[kind].finditer(text):
        spans.append((m.start(), m.end()))
        refused_at = max(refused_at, m.start())
    wanted_at = -1
    for m in _WANTED_RES[kind].finditer(text):
        if not any(a <= m.start() < b for a, b in spans):
            wanted_at = max(wanted_at, m.start())
    if refused_at < 0 and wanted_at < 0:
        return None
    return "yes" if wanted_at > refused_at else "refused"


class IntentScope:
    """Permission scope computed strictly from the user's own utterance (never from screen/LLM)."""

    def __init__(self, user_text: str) -> None:
        self.text = (user_text or "").strip()
        self._allowed: set[str] = set()
        self._refused: set[str] = set()
        low = self.text.lower()
        for kind in _INTENT_ASKS:
            ans = _latest_intent(low, kind)
            if ans == "refused":
                self._refused.add(kind)
            elif ans == "yes":
                self._allowed.add(kind)
        if "send" in self._allowed and "upload" not in self._refused and _FILE_RE.search(low):
            self._allowed.add("upload")

    def allows(self, kind: str) -> str:
        """Return 'yes' | 'refused' | 'no'."""
        k = (kind or "").strip().lower()
        if k in self._refused:
            return "refused"
        return "yes" if k in self._allowed else "no"


def parse_intent_scope(user_text: str) -> IntentScope:
    return IntentScope(user_text)
