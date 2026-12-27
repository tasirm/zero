"""Improved multi-signal element grounding for Zero (pure stdlib, no Windows imports).

This module is the ranking/decision layer that sits *after* perception
(UIA / DOM / OCR / icon layers in ``screen_map``) and *before* acting
(``aim.aim_click`` snapping, click dispatch).  The legacy path scored text
alone (``screen_map.score_text_match``) and always returned its best hit,
which meant two identical "Delete" buttons, a disabled "Send", or an OCR
ghost could silently become a wrong click.

Here every candidate is scored on several independent signals and the
result is a *decision*, not just a winner:

- text match (exact / word-boundary / token / substring / fuzzy, with
  Hinglish + English synonym canonicalisation: ``bhej`` -> ``send``,
  ``khoj``/``dhundo`` -> ``search``, ``band`` -> ``close`` ...),
- role suitability for the intended action (click -> button/link/tab,
  type -> field/edit/combobox, toggle -> switch/checkbox ...),
- enabled / visible / selected state,
- source reliability (DOM/UIA > desktop/taskbar > OCR > icon/VLM),
- proximity to a hint point (e.g. the VLM's 0..1000 click, mapped to px)
  or to the previously acted-on element,
- size sanity (tiny specks and full-screen panes are poor click targets),
- the element's own perception confidence, calibrated into 0..1.

If the top two distinct candidates are within a margin, or the best is
below a confidence floor, :func:`ground` returns ``ambiguous`` /
``low_confidence`` with a recommendation (``ask`` / ``zoom`` / ``retry``)
instead of guessing.  Companion helpers cover the rest of the loop:
:func:`dedup_elements` merges multi-source duplicates before ranking,
:class:`ElementIndex` makes repeated queries over a large scene fast,
:func:`verify_click` decides from before/after scenes whether an action
worked (and what recovery to try), and :func:`choose_capture_roi` picks
full-frame vs window vs zoom-crop capture balancing latency vs accuracy.

Element shape (dicts; objects with matching attributes also work, e.g.
``screen_map.SceneElement``)::

    {"text"|"name"|"title"|"label": str, "role": str,
     "rect": [x1, y1, x2, y2]  (or x/y/width/height, left/top/w/h),
     "center": [cx, cy] (optional), "source": "dom"|"uia"|"ocr"|...,
     "confidence": 0..1, "enabled": bool, "selected": bool,
     "state": str|list|dict (optional), "app": str (optional), ...}

Unknown extra keys are preserved untouched (selector, id, tab_url ...).
Inputs are never mutated.
"""

from __future__ import annotations

import copy
import difflib
import math
import re
import time
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, Sequence

__all__ = [
    "SYNONYMS",
    "SOURCE_WEIGHTS",
    "ACTION_ROLES",
    "normalize_text",
    "canonical_tokens",
    "text_score",
    "element_text",
    "element_role",
    "element_rect",
    "element_center",
    "box_iou",
    "score_element",
    "rank_elements",
    "ground",
    "dedup_elements",
    "merge_scene",
    "ElementIndex",
    "verify_click",
    "choose_capture_roi",
    "ScoredElement",
    "GroundingResult",
    "VerificationResult",
    "RoiDecision",
]

# ---------------------------------------------------------------------------
# Text normalisation + synonyms
# ---------------------------------------------------------------------------

# Variant token -> canonical token.  Hinglish (Roman + Devanagari) UI verbs
# and labels first, then common English near-synonyms.  Canonicalisation is
# used as a *secondary* signal capped below an exact match, so "Submit"
# still beats a synonym-only hit for the query "send" when both exist as
# exact/synonym respectively... (exact 1.0 > canonical-exact 0.93).
SYNONYMS: dict[str, str] = {
    # Hinglish verbs / labels (Roman script)
    "bhej": "send", "bhejo": "send", "bhejna": "send", "bhejdo": "send",
    "khoj": "search", "khojo": "search", "dhund": "search", "dhundo": "search",
    "dhoondo": "search", "dhundho": "search", "talash": "search",
    "band": "close", "bandkaro": "close",
    "khol": "open", "kholo": "open", "kholna": "open",
    "likh": "write", "likho": "write", "likhna": "write",
    "mita": "delete", "mitao": "delete", "hata": "delete", "hatao": "delete",
    "wapas": "back", "peechhe": "back", "pichhe": "back",
    "aage": "next", "agla": "next", "agli": "next",
    "ruk": "stop", "ruko": "stop", "rukjao": "stop",
    "chalu": "start", "shuru": "start", "chalao": "play", "chala": "play",
    "tasveer": "photo", "gaana": "song", "gana": "song",
    "awaaz": "volume", "awaz": "volume", "aawaz": "volume",
    "roshni": "brightness", "chamak": "brightness",
    "dastavez": "documents", "hisab": "calculator", "ginti": "calculator",
    "suraksha": "security", "gopniyata": "privacy",
    "madad": "help", "sahayata": "help",
    "naya": "new", "nayi": "new", "purana": "old",
    "sahi": "ok", "theek": "ok", "thik": "ok",
    "radd": "cancel", "mana": "cancel",
    "surakshit": "save", "bachao": "save",
    "jodo": "add", "jod": "add", "shamil": "add",
    "badlo": "change", "badal": "change",
    "dikhao": "show", "dikha": "show", "chhupao": "hide", "chhupa": "hide",
    "chuno": "select", "chun": "select",
    "dabao": "press", "dabana": "press",
    # Devanagari equivalents
    "भेजो": "send", "भेज": "send", "खोजो": "search", "ढूंढो": "search",
    "बंद": "close", "खोलो": "open", "लिखो": "write", "हटाओ": "delete",
    "वापस": "back", "रुको": "stop", "चालू": "start", "मदद": "help",
    "सेटिंग": "settings", "सेटिंग्स": "settings",
    # English near-synonyms (canonical form on the right)
    "submit": "send", "post": "send",
    "find": "search", "lookup": "search",
    "exit": "close", "quit": "close", "dismiss": "close",
    "launch": "open", "run": "open",
    "type": "write", "enter": "write", "input": "write",
    "remove": "delete", "erase": "delete", "trash": "delete",
    "previous": "back", "prev": "back", "return": "back",
    "continue": "next", "forward": "next",
    "halt": "stop", "abort": "stop",
    "begin": "start",
    "preferences": "settings", "options": "settings", "config": "settings",
    "configuration": "settings",
    "confirm": "ok", "done": "ok", "apply": "ok", "accept": "ok",
    "discard": "cancel",
    "store": "save",
    "create": "new", "add": "add",
    "edit": "change", "modify": "change", "update": "change",
    "display": "show", "view": "show",
    "choose": "select", "pick": "select",
    "click": "press", "tap": "press",
    "signin": "login", "sign": "login", "log": "login",
    "signout": "logout",
    "photos": "photo", "pictures": "photo", "images": "photo",
    "docs": "documents", "files": "explorer", "file": "explorer",
    "browser": "edge", "internet": "edge",
    "mail": "email", "inbox": "email",
    "tel": "phone", "call": "phone",
    "msg": "message", "chat": "message",
    "download": "downloads", "document": "documents",
    "setting": "settings", "account": "profile", "user": "profile",
    "home": "home", "main": "home",
    "refresh": "reload", "restart": "reload",
    "copy": "copy", "duplicate": "copy",
    "share": "share", "forwarding": "share",
}

# Multi-token phrases canonicalised before tokenising (order matters).
_PHRASE_SYNONYMS: tuple[tuple[str, str], ...] = (
    ("sign in", "login"), ("sign out", "logout"), ("log in", "login"),
    ("log out", "logout"), ("band karo", "close"), ("bhej do", "send"),
    ("khoj karo", "search"), ("search karo", "search"),
    ("this pc", "computer"), ("my computer", "computer"),
    ("recycle bin", "trash"), ("start menu", "start"),
)

_TOKEN_RE = re.compile(r"[^\w]+", re.UNICODE)
_SHORTCUT_RE = re.compile(
    r"\s*\((?:(?:ctrl|alt|cmd|command|shift)\s*\+\s*)+[a-z0-9+ ]+\)$", re.I
)
_TRAILING_RE = re.compile(r"(?:…|\.{3}|:)+$")


def normalize_text(text: Any) -> str:
    """Lowercase, strip punctuation/shortcut hints/accents, collapse spaces.

    ``"Send (Ctrl+Enter)…"`` -> ``"send"``; ``"Séttings!"`` -> ``"settings"``.
    Devanagari is preserved (only combining marks that NFKD splits off Latin
    letters are dropped; Indic vowel signs are kept by re-composing first
    and only stripping marks in the Latin diacritic block).
    """
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    if text.isascii():
        s = text.strip().lower()
        if s and all(c.isalnum() or c == " " for c in s):
            return " ".join(s.split())
    s = unicodedata.normalize("NFKC", text).strip().lower()
    s = _TRAILING_RE.sub("", s.strip())
    if "(" in s:
        s = _SHORTCUT_RE.sub("", s)
    s = _TRAILING_RE.sub("", s.strip())
    # Strip Latin accents (é -> e) without mangling Indic scripts: decompose,
    # drop combining marks in U+0300..U+036F only, recompose.
    if not s.isascii():
        decomposed = unicodedata.normalize("NFKD", s)
        s = "".join(c for c in decomposed if not (0x0300 <= ord(c) <= 0x036F))
        s = unicodedata.normalize("NFC", s)
    s = _TOKEN_RE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def _tokens(text: Any) -> list[str]:
    norm = normalize_text(text)
    return norm.split() if norm else []


def _canonical_from_norm(norm: str) -> list[str]:
    if not norm:
        return []
    padded = f" {norm} "
    for phrase, canon in _PHRASE_SYNONYMS:
        if phrase in padded:
            padded = padded.replace(f" {phrase} ", f" {canon} ")
    return [SYNONYMS.get(tok, tok) for tok in padded.split()]


def canonical_tokens(text: Any) -> list[str]:
    """Normalised tokens with synonyms mapped to their canonical form."""
    return _canonical_from_norm(normalize_text(text))


def _canonical_str(text: Any) -> str:
    return " ".join(canonical_tokens(text))


def _token_match(q_tok: str, t_tok: str) -> float:
    """Best single-token similarity: exact 1, prefix, substring, fuzzy."""
    if q_tok == t_tok:
        return 1.0
    if len(q_tok) >= 3 and t_tok.startswith(q_tok):
        return 0.86
    if len(t_tok) >= 3 and q_tok.startswith(t_tok):
        return 0.82
    if len(q_tok) >= 3 and q_tok in t_tok:
        return 0.74
    if len(t_tok) >= 3 and t_tok in q_tok:
        return 0.70
    if len(q_tok) >= 4 and len(t_tok) >= 4 and abs(len(q_tok) - len(t_tok)) <= 3:
        # Cheap pre-filter: typos preserve most bigrams ("setings" ~
        # "settings"); unrelated same-initial words ("settings"/"send")
        # share almost none and skip difflib entirely.
        q_bi = {q_tok[i:i + 2] for i in range(len(q_tok) - 1)}
        t_bi = {t_tok[i:i + 2] for i in range(len(t_tok) - 1)}
        if len(q_bi & t_bi) < max(2, min(len(q_bi), len(t_bi)) // 2):
            return 0.0
        ratio = difflib.SequenceMatcher(None, q_tok, t_tok).ratio()
        if ratio >= 0.72:
            return 0.45 + 0.45 * ratio  # 0.77 .. 0.90
    return 0.0


def _text_score_norm(q_norm: str, q_canon: str, t_norm: str, t_canon: str) -> float:
    """Score pre-normalised strings; see :func:`text_score`."""
    if not q_norm or not t_norm:
        return 0.0
    if q_norm == t_norm:
        return 1.0
    if q_canon and q_canon == t_canon:
        return 0.93
    best = 0.0
    # Word-boundary containment (query inside label or label inside query).
    if f" {q_norm} " in f" {t_norm} ":
        coverage = len(q_norm) / max(1, len(t_norm))
        best = max(best, 0.76 + 0.16 * coverage)
    elif f" {t_norm} " in f" {q_norm} ":
        coverage = len(t_norm) / max(1, len(q_norm))
        best = max(best, 0.78 + 0.12 * coverage)
    if q_canon and t_canon and q_canon != q_norm or (t_canon != t_norm and q_canon):
        if f" {q_canon} " in f" {t_canon} ":
            best = max(best, 0.76 + 0.10 * len(q_canon) / max(1, len(t_canon)))
        elif f" {t_canon} " in f" {q_canon} ":
            best = max(best, 0.74 + 0.10 * len(t_canon) / max(1, len(q_canon)))
    # Prefix of the whole label ("sett" -> "settings page").
    if len(q_norm) >= 3 and t_norm.startswith(q_norm):
        best = max(best, 0.84)
    # Token-level: greedy best match per query token, penalised by
    # unmatched label tokens (precision) so "send" prefers "Send" over
    # "Send feedback to the team".
    q_toks = q_canon.split() or q_norm.split()
    t_toks = t_canon.split() or t_norm.split()
    matrix: list[list[float]] = []
    if q_toks and t_toks:
        matrix = [[_token_match(qt, tt) for tt in t_toks] for qt in q_toks]
        per_q = [max(row) for row in matrix]
        recall = sum(per_q) / len(per_q)
        matched_label = sum(
            1 for j in range(len(t_toks))
            if max(matrix[i][j] for i in range(len(q_toks))) >= 0.7
        )
        precision = matched_label / len(t_toks)
        if recall > 0:
            token_score = recall * (0.62 + 0.38 * precision)
            # All query tokens present exactly is strong even in a long label.
            if all(v == 1.0 for v in per_q):
                token_score = max(token_score, 0.76 + 0.16 * precision)
            best = max(best, token_score)
    # Extra unmatched *content* words in the query ("quantum settings" vs
    # "Settings", "bluetooth pairing wizard" vs "Bluetooth") mean this is
    # probably a different control: cap by query-token recall.  Filler /
    # action / generic-UI words don't count against recall.
    _filler = {"the", "a", "an", "to", "on", "in", "of", "please", "now",
               "click", "press", "tap", "open", "button", "page", "icon",
               "menu", "window", "option", "item", "link", "field", "box",
               "app", "screen", "karo", "do", "hai", "mein", "pe", "ko",
               "wala", "wali", "bhai", "yaar"}
    q_content = [t for t in q_toks if t not in _filler]
    if q_content and len(q_content) > 1:
        matched = sum(
            1 for i, qt in enumerate(q_toks)
            if qt not in _filler and matrix and max(matrix[i]) >= 0.7)
        recall_q = matched / len(q_content)
        if recall_q < 1.0:
            best = min(best, 0.25 + 0.50 * recall_q)
    # Raw substring (partial word, e.g. "mail" in "email").
    if len(q_norm) >= 3 and q_norm in t_norm:
        best = max(best, 0.62 + 0.18 * len(q_norm) / max(1, len(t_norm)))
    # Whole-string fuzzy for typos that token matching underrates.
    if best < 0.78 and len(q_norm) >= 4 and q_norm[0] == t_norm[0] \
            and abs(len(q_norm) - len(t_norm)) <= max(3, len(q_norm) // 2):
        ratio = difflib.SequenceMatcher(None, q_norm, t_norm).ratio()
        if ratio >= 0.74:
            best = max(best, 0.40 + 0.52 * ratio)
    if 'recall_q' in locals() and recall_q < 1.0:
        best = min(best, 0.25 + 0.50 * recall_q)
    return min(1.0, best)


def text_score(query: str, text: str) -> float:
    """0..1 similarity between a user/VLM query and an element label.

    Exact = 1.0, synonym-canonical exact = 0.93, word-boundary containment
    ~0.80-0.92, token overlap and difflib fuzzy below that.  Unrelated
    labels score 0 (or near it), which the ranker uses as a hard gate.
    """
    return _text_score_norm(
        normalize_text(query), _canonical_str(query),
        normalize_text(text), _canonical_str(text),
    )


# ---------------------------------------------------------------------------
# Element accessors (dicts and attribute objects)
# ---------------------------------------------------------------------------

def _get(el: Any, *keys: str, default: Any = None) -> Any:
    for key in keys:
        if isinstance(el, dict):
            if key in el and el[key] not in (None, ""):
                return el[key]
        else:
            val = getattr(el, key, None)
            if val not in (None, ""):
                return val
    return default


def element_text(el: Any) -> str:
    val = _get(el, "text", "name", "title", "label", "value", default="")
    return val if isinstance(val, str) else str(val)


_ROLE_ALIASES = {
    "hyperlink": "link", "tabitem": "tab", "radiobutton": "radio",
    "edit": "field", "textbox": "field", "input": "field",
    "textarea": "field", "searchbox": "field", "password": "field",
    "icon_button": "button", "pushbutton": "button", "splitbutton": "button",
    "togglebutton": "button", "menuitemcheckbox": "menuitem",
    "menuitemradio": "menuitem", "listbox": "list", "tree": "list",
    "combobox": "combobox", "dropdown": "combobox",
    "statictext": "text", "label": "text", "heading": "text",
    "image": "icon", "picture": "icon", "graphic": "icon",
    "desktop_icon": "desktop_icon", "taskbar_button": "taskbar",
    "window": "window", "dialog": "dialog", "pane": "pane",
    "document": "document", "group": "group", "toolbar": "toolbar",
    "slider": "slider", "scrollbar": "scrollbar", "progressbar": "progressbar",
    "checkbox": "checkbox", "switch": "switch", "button": "button",
    "link": "link", "tab": "tab", "menuitem": "menuitem",
    "listitem": "listitem", "treeitem": "treeitem", "dataitem": "listitem",
    "radio": "radio", "field": "field", "text": "text", "icon": "icon",
    "menu": "menu", "list": "list", "table": "table", "cell": "cell",
    "row": "row", "taskbar": "taskbar",
}


def element_role(el: Any) -> str:
    raw = str(_get(el, "role", "type", "kind", default="") or "").strip().lower()
    raw = raw.replace(" ", "").replace("-", "_")
    return _ROLE_ALIASES.get(raw, raw)


def element_source(el: Any) -> str:
    return str(_get(el, "source", "layer", default="") or "").strip().lower()


def element_rect(el: Any) -> Optional[tuple[float, float, float, float]]:
    """(x1, y1, x2, y2) in px from rect / x,y,w,h / left,top,width,height."""
    rect = _get(el, "rect", "bbox", "bounds", "box")
    if rect is not None:
        try:
            vals = [float(v) for v in rect]  # type: ignore[arg-type]
        except (TypeError, ValueError):
            vals = []
        if len(vals) == 4:
            x1, y1, x2, y2 = vals
            if x2 < x1:
                x1, x2 = x2, x1
            if y2 < y1:
                y1, y2 = y2, y1
            return (x1, y1, x2, y2)
    x = _get(el, "x", "left")
    y = _get(el, "y", "top")
    w = _get(el, "width", "w")
    h = _get(el, "height", "h")
    if x is not None and y is not None and w is not None and h is not None:
        try:
            x1, y1 = float(x), float(y)
            return (x1, y1, x1 + abs(float(w)), y1 + abs(float(h)))
        except (TypeError, ValueError):
            return None
    return None


def element_center(el: Any) -> Optional[tuple[float, float]]:
    center = _get(el, "center", "centre")
    if center is not None:
        try:
            cx, cy = float(center[0]), float(center[1])  # type: ignore[index]
            return (cx, cy)
        except (TypeError, ValueError, IndexError, KeyError):
            pass
    cx = _get(el, "cx")
    cy = _get(el, "cy")
    if cx is not None and cy is not None:
        try:
            return (float(cx), float(cy))
        except (TypeError, ValueError):
            pass
    rect = element_rect(el)
    if rect is not None:
        return ((rect[0] + rect[2]) / 2.0, (rect[1] + rect[3]) / 2.0)
    return None


def _state_flags(el: Any) -> dict[str, Optional[bool]]:
    """enabled / visible / selected / focused from fields or a state blob."""
    flags: dict[str, Optional[bool]] = {
        "enabled": None, "visible": None, "selected": None, "focused": None,
    }
    if isinstance(el, dict) and not (el.keys() & {
            "enabled", "visible", "selected", "focused", "checked",
            "is_selected", "is_enabled", "disabled", "hidden",
            "is_focused", "state", "states"}):
        return flags
    for key in flags:
        val = _get(el, key)
        if isinstance(val, bool):
            flags[key] = val
    for alias, key in (("checked", "selected"), ("is_selected", "selected"),
                       ("is_enabled", "enabled"), ("disabled", "enabled"),
                       ("hidden", "visible"), ("is_focused", "focused")):
        val = _get(el, alias)
        if isinstance(val, bool):
            flags[key] = (not val) if alias in ("disabled", "hidden") else val
    state = _get(el, "state", "states")
    words: set[str] = set()
    if isinstance(state, dict):
        for k, v in state.items():
            if isinstance(v, bool):
                lk = str(k).strip().lower()
                if lk in flags:
                    flags[lk] = v
                elif lk == "checked":
                    flags["selected"] = v
                elif lk == "disabled":
                    flags["enabled"] = not v
                elif lk == "hidden":
                    flags["visible"] = not v
            elif v:
                words.add(str(k).strip().lower())
    elif isinstance(state, (list, tuple, set)):
        words = {str(s).strip().lower() for s in state}
    elif isinstance(state, str):
        words = {w for w in re.split(r"[\s,|/]+", state.strip().lower()) if w}
    if words:
        if "disabled" in words:
            flags["enabled"] = False
        elif "enabled" in words:
            flags["enabled"] = True
        if words & {"hidden", "invisible", "offscreen", "collapsed"}:
            flags["visible"] = False
        elif "visible" in words:
            flags["visible"] = True
        if words & {"selected", "checked", "on", "active", "pressed"}:
            flags["selected"] = True
        elif words & {"unselected", "unchecked", "off"}:
            flags["selected"] = False
        if "focused" in words:
            flags["focused"] = True
    return flags


SOURCE_WEIGHTS: dict[str, float] = {
    "dom": 1.00, "uia": 0.97, "accessibility": 0.97, "ax": 0.97,
    "desktop": 0.92, "taskbar": 0.90, "window": 0.88,
    "ocr": 0.78, "icon": 0.70, "vlm": 0.65, "model": 0.65, "vision": 0.65,
}
_DEFAULT_SOURCE_WEIGHT = 0.75
_DEFAULT_CONFIDENCE = {"dom": 0.98, "uia": 0.95, "desktop": 0.92,
                       "taskbar": 0.90, "ocr": 0.80, "icon": 0.75, "vlm": 0.70}


def source_weight(source: str) -> float:
    return SOURCE_WEIGHTS.get((source or "").strip().lower(), _DEFAULT_SOURCE_WEIGHT)


def element_confidence(el: Any) -> float:
    val = _get(el, "confidence", "conf", "score")
    try:
        conf = float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return _DEFAULT_CONFIDENCE.get(element_source(el), 0.85)
    if conf > 1.0:  # tolerate 0..100 scales
        conf /= 100.0
    return max(0.0, min(1.0, conf))


def box_iou(a: Sequence[float], b: Sequence[float]) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0:
        return 0.0
    area_a = max(1.0, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1.0, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / (area_a + area_b - inter)


# ---------------------------------------------------------------------------
# Multi-signal scoring
# ---------------------------------------------------------------------------

# Role suitability per intended action (1.0 = ideal target for that action).
ACTION_ROLES: dict[str, dict[str, float]] = {
    "click": {"button": 1.0, "link": 0.95, "tab": 0.95, "menuitem": 0.92,
              "checkbox": 0.88, "switch": 0.88, "radio": 0.88,
              "listitem": 0.85, "treeitem": 0.85, "desktop_icon": 0.85,
              "taskbar": 0.85, "combobox": 0.80, "field": 0.62, "icon": 0.72,
              "cell": 0.65, "row": 0.65, "text": 0.30, "pane": 0.15,
              "window": 0.10, "document": 0.25, "group": 0.20},
    "type": {"field": 1.0, "combobox": 0.88, "document": 0.55, "cell": 0.45,
             "button": 0.25, "link": 0.15, "tab": 0.15, "text": 0.20,
             "listitem": 0.20, "checkbox": 0.10, "switch": 0.10},
    "toggle": {"switch": 1.0, "checkbox": 0.96, "radio": 0.72,
               "menuitem": 0.65, "button": 0.58, "tab": 0.40, "link": 0.30,
               "listitem": 0.35, "text": 0.15, "field": 0.10},
    "select": {"listitem": 1.0, "treeitem": 1.0, "tab": 0.95, "radio": 0.92,
               "menuitem": 0.90, "checkbox": 0.85, "cell": 0.85, "row": 0.85,
               "button": 0.70, "link": 0.65, "combobox": 0.80, "text": 0.30,
               "field": 0.30, "desktop_icon": 0.70},
    "open": {"button": 0.95, "link": 0.95, "listitem": 0.92, "treeitem": 0.92,
             "desktop_icon": 0.95, "tab": 0.85, "menuitem": 0.90,
             "taskbar": 0.85, "icon": 0.75, "text": 0.35, "field": 0.30},
}
ACTION_ROLES["press"] = ACTION_ROLES["click"]
ACTION_ROLES["submit"] = ACTION_ROLES["click"]
ACTION_ROLES["send"] = ACTION_ROLES["click"]
ACTION_ROLES["close"] = ACTION_ROLES["click"]
ACTION_ROLES["write"] = ACTION_ROLES["type"]
ACTION_ROLES["enter"] = ACTION_ROLES["type"]
ACTION_ROLES["check"] = ACTION_ROLES["toggle"]
ACTION_ROLES["uncheck"] = ACTION_ROLES["toggle"]
_DEFAULT_ROLE_SCORE = 0.45


_ACTION_ALIASES = {
    "press": "click", "tap": "click", "send": "click", "submit": "click",
    "close": "click", "bhej": "click", "band": "click", "dabao": "click",
    "write": "type", "enter": "type", "likh": "type", "likho": "type",
    "check": "toggle", "uncheck": "toggle", "switch": "toggle",
    "choose": "select", "pick": "select", "chuno": "select",
    "launch": "open", "khol": "open", "kholo": "open",
}


def normalize_action(action: Optional[str]) -> str:
    act = normalize_text(action or "click") or "click"
    act = _ACTION_ALIASES.get(act, act)
    return act if act in ("click", "type", "toggle", "select", "open") else "click"


def role_score(role: str, action: str) -> float:
    table = ACTION_ROLES.get(action)
    if table is None:
        table = ACTION_ROLES.get(normalize_action(action), ACTION_ROLES["click"])
    return table.get(role, _DEFAULT_ROLE_SCORE)


def _size_score(rect: Optional[tuple[float, float, float, float]],
                screen_size: Optional[Sequence[float]]) -> float:
    if rect is None:
        return 0.55  # unknown geometry: neutral-low, not fatal
    w, h = rect[2] - rect[0], rect[3] - rect[1]
    if w <= 0 or h <= 0:
        return 0.05
    score = 1.0
    if min(w, h) < 6:
        score -= 0.85
    elif min(w, h) < 12:
        score -= 0.55
    elif min(w, h) < 18:
        score -= 0.12
    if screen_size and screen_size[0] > 0 and screen_size[1] > 0:
        frac = (w * h) / float(screen_size[0] * screen_size[1])
        if frac > 0.60:
            score -= 0.65
        elif frac > 0.35:
            score -= 0.45
        elif frac > 0.18:
            score -= 0.22
    else:
        area = w * h
        if area > 900_000:
            score -= 0.50
        elif area > 450_000:
            score -= 0.28
    aspect = max(w, h) / max(1.0, min(w, h))
    if aspect > 24:
        score -= 0.25
    elif aspect > 14:
        score -= 0.12
    return max(0.05, min(1.0, score))


def _proximity_score(rect, center, hint, scale: float = 260.0) -> float:
    if hint is None or center is None:
        return 0.5
    hx, hy = float(hint[0]), float(hint[1])
    if rect is not None and rect[0] <= hx <= rect[2] and rect[1] <= hy <= rect[3]:
        return 1.0
    dist = math.hypot(center[0] - hx, center[1] - hy)
    return math.exp(-dist / scale)


@dataclass
class _Prepared:
    element: Any
    index: int
    text: str
    norm: str
    canon: str
    tokens: frozenset
    canon_tokens: frozenset
    role: str
    source: str
    rect: Optional[tuple[float, float, float, float]]
    center: Optional[tuple[float, float]]
    confidence: float
    flags: dict


def _prepare(el: Any, index: int = 0) -> _Prepared:
    if isinstance(el, dict) and "rect" in el and ("text" in el or "name" in el):
        text = el.get("text") or el.get("name") or ""
        if not isinstance(text, str):
            text = str(text)
        norm = normalize_text(text)
        canon_toks = _canonical_from_norm(norm)
        rect = element_rect(el)
        center = element_center(el) if "center" in el else (
            ((rect[0] + rect[2]) / 2.0, (rect[1] + rect[3]) / 2.0) if rect else None)
        return _Prepared(
            element=el, index=index, text=text, norm=norm,
            canon=" ".join(canon_toks), tokens=frozenset(norm.split()),
            canon_tokens=frozenset(canon_toks), role=element_role(el),
            source=element_source(el), rect=rect, center=center,
            confidence=element_confidence(el), flags=_state_flags(el))
    text = element_text(el)
    norm = normalize_text(text)
    canon_toks = _canonical_from_norm(norm)
    return _Prepared(
        element=el, index=index, text=text,
        norm=norm, canon=" ".join(canon_toks),
        tokens=frozenset(norm.split()),
        canon_tokens=frozenset(canon_toks),
        role=element_role(el), source=element_source(el),
        rect=element_rect(el), center=element_center(el),
        confidence=element_confidence(el), flags=_state_flags(el),
    )


@dataclass
class ScoredElement:
    """One ranked candidate with its calibrated confidence and breakdown."""

    element: Any
    score: float            # weighted multi-signal score, 0..1
    confidence: float       # calibrated P(this is the intended target)
    text_score: float
    role_score: float
    breakdown: dict = field(default_factory=dict)
    _prep: Any = field(default=None, repr=False, compare=False)

    @property
    def text(self) -> str:
        return self._prep.text if self._prep is not None else element_text(self.element)

    @property
    def role(self) -> str:
        return self._prep.role if self._prep is not None else element_role(self.element)

    @property
    def rect(self):
        return self._prep.rect if self._prep is not None else element_rect(self.element)

    @property
    def center(self):
        return self._prep.center if self._prep is not None else element_center(self.element)

    def to_dict(self) -> dict:
        return {
            "text": self.text, "role": self.role,
            "source": element_source(self.element),
            "rect": list(self.rect) if self.rect else None,
            "center": list(self.center) if self.center else None,
            "score": round(self.score, 4),
            "confidence": round(self.confidence, 4),
            "text_score": round(self.text_score, 4),
            "role_score": round(self.role_score, 4),
            "breakdown": {k: round(v, 4) for k, v in self.breakdown.items()},
        }


def _calibrate(score: float, txt: float) -> float:
    """Map raw score to a conservative probability-like confidence.

    Anchors (approx): exact DOM button ~0.93, exact OCR text ~0.78,
    synonym-only ~0.82, fuzzy typo ~0.55-0.70, weak partial < 0.40.
    """
    if txt <= 0.05:
        return min(0.20, score * 0.4)
    conf = 1.0 / (1.0 + math.exp(-9.0 * (score - 0.62)))
    conf = 0.08 + 0.90 * conf
    # A weak text match can never be highly confident, however good the rest.
    conf = min(conf, 0.25 + 0.75 * txt)
    return max(0.0, min(0.99, conf))


def _score_prepared(prep: _Prepared, q_norm: str, q_canon: str, action: str,
                    hint_point, previous_center, screen_size, app_hint,
                    desired_selected) -> ScoredElement:
    txt = _text_score_norm(q_norm, q_canon, prep.norm, prep.canon)
    # Unlabelled icon whose role/name encodes the glyph ("icon:settings").
    if txt < 0.5 and prep.role == "icon" and q_norm:
        txt = max(txt, _text_score_norm(q_norm, q_canon, prep.norm.replace("icon", "").strip(),
                                        prep.canon.replace("icon", "").strip()))
    role_s = role_score(prep.role, action)
    src_s = source_weight(prep.source)
    flags = prep.flags
    state_s = 0.85
    if flags["enabled"] is True:
        state_s = 1.0
    elif flags["enabled"] is False:
        state_s = 0.15
    if flags["visible"] is False:
        state_s = min(state_s, 0.05)
    if desired_selected is not None and flags["selected"] is not None:
        # Already in the desired state: acting again would undo it.
        state_s = min(state_s, 0.35) if flags["selected"] == desired_selected else max(state_s, 0.95)
    elif action in ("select",) and flags["selected"] is True:
        state_s = min(state_s, 0.55)
    size_s = _size_score(prep.rect, screen_size)
    prox_hint = _proximity_score(prep.rect, prep.center, hint_point)
    prox_prev = _proximity_score(prep.rect, prep.center, previous_center, scale=520.0)
    app_s = 0.5
    if app_hint:
        el_app = normalize_text(_get(prep.element, "app", "application", "window", default=""))
        app_s = 1.0 if el_app and (el_app == normalize_text(app_hint)
                                    or normalize_text(app_hint) in el_app) else 0.25

    signals = {"text": txt, "role": role_s, "source": src_s,
               "elem_conf": prep.confidence, "state": state_s, "size": size_s}
    weighted = (0.58 * txt + 0.13 * role_s + 0.07 * src_s
                + 0.06 * prep.confidence + 0.06 * state_s + 0.07 * size_s)
    total_w = 0.97
    if hint_point is not None:
        weighted += 0.14 * prox_hint
        total_w += 0.14
        signals["proximity"] = prox_hint
    if previous_center is not None:
        weighted += 0.14 * prox_prev
        total_w += 0.14
        signals["previous"] = prox_prev
    if app_hint:
        weighted += 0.05 * app_s
        total_w += 0.05
        signals["app"] = app_s
    score = weighted / total_w

    # Hard gates: unrelated text cannot win on role/source alone, unless the
    # hint lands inside it and the role fits (unlabelled icon under cursor).
    hint_inside = prox_hint >= 1.0 and hint_point is not None
    if txt < 0.30 and not (hint_inside and role_s >= 0.7):
        score = min(score, 0.18 + 0.35 * txt)
    if flags["enabled"] is False:
        score *= 0.45
    if flags["visible"] is False:
        score *= 0.25
    score = max(0.0, min(1.0, score))
    breakdown = dict(signals)
    breakdown.update({"proximity": prox_hint, "previous": prox_prev, "app": app_s})
    return ScoredElement(
        element=prep.element, score=score,
        confidence=_calibrate(score, txt), text_score=txt,
        role_score=role_s, breakdown=breakdown, _prep=prep,
    )


def score_element(element: Any, query: str, action: str = "click",
                  hint_point: Optional[Sequence[float]] = None,
                  previous: Any = None,
                  screen_size: Optional[Sequence[float]] = None,
                  app: Optional[str] = None,
                  desired_selected: Optional[bool] = None) -> ScoredElement:
    """Score one element against a query/action; see module docstring."""
    prev_center = _as_center(previous)
    return _score_prepared(
        _prepare(element), normalize_text(query), _canonical_str(query),
        normalize_action(action), hint_point, prev_center, screen_size,
        app, desired_selected,
    )


def _as_center(value: Any) -> Optional[tuple[float, float]]:
    if value is None:
        return None
    if isinstance(value, (list, tuple)) and len(value) == 2 and all(
            isinstance(v, (int, float)) for v in value):
        return (float(value[0]), float(value[1]))
    if isinstance(value, ScoredElement):
        return value.center
    return element_center(value)


def _rank_prepared(preps: Iterable[_Prepared], query: str, action: str,
                   hint_point, previous, screen_size, app,
                   desired_selected, top_k: Optional[int]) -> list[ScoredElement]:
    q_norm, q_canon = normalize_text(query), _canonical_str(query)
    act = normalize_action(action)
    prev_center = _as_center(previous)
    scored = [
        _score_prepared(p, q_norm, q_canon, act, hint_point, prev_center,
                        screen_size, app, desired_selected)
        for p in preps
    ]
    # Deterministic ordering: score, then text, source reliability, smaller
    # area, then position — identical inputs always rank identically.
    def sort_key(s: ScoredElement):
        rect = s.rect
        area = (rect[2] - rect[0]) * (rect[3] - rect[1]) if rect else 1e12
        center = s.center or (1e9, 1e9)
        return (-s.score, -s.text_score, -s.breakdown.get('source', 0.0),
                area, center[1], center[0], s.text.lower())
    scored.sort(key=sort_key)
    return scored[:top_k] if top_k else scored


def rank_elements(elements: Sequence[Any], query: str, action: str = "click",
                  hint_point: Optional[Sequence[float]] = None,
                  previous: Any = None,
                  screen_size: Optional[Sequence[float]] = None,
                  app: Optional[str] = None,
                  desired_selected: Optional[bool] = None,
                  top_k: Optional[int] = None) -> list[ScoredElement]:
    """Linear-scan ranking of every element, best first (no dedup)."""
    preps = [_prepare(el, i) for i, el in enumerate(elements)]
    return _rank_prepared(preps, query, action, hint_point, previous,
                          screen_size, app, desired_selected, top_k)


# ---------------------------------------------------------------------------
# Grounding decision (ambiguity / low-confidence instead of guessing)
# ---------------------------------------------------------------------------

@dataclass
class GroundingResult:
    status: str                 # ok | ambiguous | low_confidence | not_found
    query: str
    action: str
    best: Optional[ScoredElement] = None
    candidates: list = field(default_factory=list)   # list[ScoredElement]
    recommendation: str = "retry"  # click | ask | zoom | retry | reobserve
    margin: float = 0.0         # best.score - runner-up.score (distinct place)
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok" and self.best is not None

    def to_dict(self) -> dict:
        return {
            "status": self.status, "query": self.query, "action": self.action,
            "recommendation": self.recommendation,
            "margin": round(self.margin, 4), "reason": self.reason,
            "best": self.best.to_dict() if self.best else None,
            "candidates": [c.to_dict() for c in self.candidates],
        }


def _distinct_place(a: ScoredElement, b: ScoredElement) -> bool:
    """True when two candidates are not the same control seen twice."""
    ra, rb = a.rect, b.rect
    if ra and rb and box_iou(ra, rb) >= 0.5:
        return False
    ca, cb = a.center, b.center
    if ca and cb and math.hypot(ca[0] - cb[0], ca[1] - cb[1]) < 14.0:
        return False
    return True


def _decide(ranked: list[ScoredElement], query: str, action: str,
            hint_point, ambiguity_margin: float,
            min_confidence: float, min_text_score: float = 0.62) -> GroundingResult:
    act = normalize_action(action)
    plausible = [s for s in ranked if s.text_score >= 0.30 or s.score >= 0.45]
    if not ranked or not plausible:
        return GroundingResult(
            status="not_found", query=query, action=act,
            best=ranked[0] if ranked else None, candidates=ranked[:5],
            recommendation="zoom" if hint_point is not None else "reobserve",
            reason="no element plausibly matches the query",
        )
    best = ranked[0]
    runner = next((s for s in ranked[1:] if _distinct_place(best, s)), None)
    margin = best.score - runner.score if runner else 1.0
    candidates = ranked[:5]
    hint_inside = hint_point is not None and best.breakdown.get("proximity", 0) >= 1.0
    if best.confidence < min_confidence or \
            (best.text_score < min_text_score and not hint_inside):
        # A hint or a weak source (OCR/icon) means a zoom crop may resolve
        # it; without either, asking beats a blind retry of the same frame.
        src = element_source(best.element)
        if hint_point is not None or src in ("ocr", "icon", "vlm", "model", "vision"):
            rec = "zoom"
        elif best.text_score >= 0.55:
            rec = "ask"
        else:
            rec = "retry"
        return GroundingResult(
            status="low_confidence", query=query, action=act, best=best,
            candidates=candidates, recommendation=rec, margin=margin,
            reason=(f"best confidence {best.confidence:.2f} / text "
                    f"{best.text_score:.2f} below act threshold "
                    f"({min_confidence:.2f} / {min_text_score:.2f})"),
        )
    runner_defective = runner is not None and (
        runner.breakdown.get("size", 1.0) < 0.35
        or runner.breakdown.get("state", 1.0) < 0.50)
    if runner is not None and margin <= ambiguity_margin \
            and not runner_defective \
            and best.text_score - runner.text_score <= 0.08 \
            and runner.confidence >= min_confidence:
        # A hint that clearly separates them already widened the margin via
        # proximity; what remains is a genuine coin flip -> ask, don't guess.
        return GroundingResult(
            status="ambiguous", query=query, action=act, best=best,
            candidates=candidates, recommendation="ask", margin=margin,
            reason=(f"top candidates within {margin:.3f}: "
                    f"{best.text!r} vs {runner.text!r}"),
        )
    return GroundingResult(
        status="ok", query=query, action=act, best=best,
        candidates=candidates, recommendation=act, margin=margin,
        reason=f"confident match (confidence {best.confidence:.2f}, margin {margin:.3f})",
    )


def ground(elements: Sequence[Any], query: str, action: str = "click",
           hint_point: Optional[Sequence[float]] = None,
           previous: Any = None,
           screen_size: Optional[Sequence[float]] = None,
           app: Optional[str] = None,
           desired_selected: Optional[bool] = None,
           ambiguity_margin: float = 0.06,
           min_confidence: float = 0.45,
           dedup: bool = True) -> GroundingResult:
    """Ground ``query`` in ``elements``; never guesses on a coin flip.

    Returns a :class:`GroundingResult`.  Only ``status == "ok"`` should be
    acted on directly; ``ambiguous`` -> ask the user (candidates attached),
    ``low_confidence`` -> zoom/retry per ``recommendation``.
    """
    els = dedup_elements(list(elements)) if dedup else list(elements)
    ranked = rank_elements(els, query, action=action, hint_point=hint_point,
                           previous=previous, screen_size=screen_size,
                           app=app, desired_selected=desired_selected)
    return _decide(ranked, query, action, hint_point,
                   ambiguity_margin, min_confidence)


# ---------------------------------------------------------------------------
# Scene dedup / merge across sources
# ---------------------------------------------------------------------------

def _merge_group(group: list[_Prepared]) -> dict:
    """Collapse one duplicate group into a single element dict."""
    def keeper_key(p: _Prepared):
        informative = 0 if p.role in ("text", "", "pane", "group") else 1
        return (source_weight(p.source), informative, p.confidence,
                len(p.text), -p.index)
    ordered = sorted(group, key=keeper_key, reverse=True)
    keeper = ordered[0]
    base = keeper.element
    merged: dict = copy.deepcopy(base) if isinstance(base, dict) else {
        "text": keeper.text, "role": keeper.role, "source": keeper.source,
        "rect": list(keeper.rect) if keeper.rect else None,
        "confidence": keeper.confidence,
    }
    if not isinstance(base, dict):
        for key in ("selector", "app", "id", "tab_url"):
            val = _get(base, key)
            if val is not None:
                merged[key] = val
    # Fill gaps from the other layers; prefer the longest equivalent label.
    for p in ordered[1:]:
        src = p.element if isinstance(p.element, dict) else {}
        for key, val in src.items():
            if key not in merged or merged[key] in (None, ""):
                merged[key] = copy.deepcopy(val)
        if not element_text(merged) and p.text:
            merged["text"] = p.text
    # Corroboration raises confidence, but never to certainty.
    miss = 1.0
    for p in group:
        miss *= (1.0 - p.confidence * source_weight(p.source))
    merged["confidence"] = round(min(0.99, 1.0 - miss), 4)
    sources = sorted({p.source for p in group if p.source},
                     key=source_weight, reverse=True)
    if sources:
        merged["source"] = sources[0]
        merged["sources"] = sources
    merged["merged_count"] = len(group)
    rect = element_rect(merged)
    if rect:
        merged["rect"] = [round(v, 1) if float(v) % 1 else int(v) for v in rect]
        merged["center"] = [round((rect[0] + rect[2]) / 2.0, 1),
                            round((rect[1] + rect[3]) / 2.0, 1)]
    return merged


def dedup_elements(elements: Sequence[Any],
                   iou_threshold: float = 0.55) -> list[dict]:
    """Merge duplicates of the same control reported by multiple layers.

    Two elements merge when their boxes overlap (IoU >= ``iou_threshold``)
    and their labels agree (canonical-equal, one empty, or text similarity
    >= 0.80), or when they share a label and near-identical centre (an icon
    glyph inside its button).  The most reliable source wins (DOM/UIA >
    OCR > icon), missing metadata is filled from the other layers, and
    confidence is boosted by corroboration.  Distinct same-label controls
    at different places are *kept separate* — that ambiguity is real and
    belongs to :func:`ground`, not to dedup.  Input order of first
    occurrence is preserved; inputs are not mutated.

    Candidate pairs come from a spatial grid + same-label index, so this is
    near-linear on real scenes instead of O(n^2).
    """
    preps = [_prepare(el, i) for i, el in enumerate(elements)]
    n = len(preps)
    if n == 0:
        return []
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    def labels_agree(a: _Prepared, b: _Prepared) -> bool:
        if not a.norm or not b.norm:
            return True
        if a.canon == b.canon or a.norm == b.norm:
            return True
        return _text_score_norm(a.norm, a.canon, b.norm, b.canon) >= 0.80

    def should_merge(a: _Prepared, b: _Prepared) -> bool:
        if a.rect is None or b.rect is None:
            return bool(a.canon and a.canon == b.canon
                        and a.center and b.center
                        and math.hypot(a.center[0] - b.center[0],
                                       a.center[1] - b.center[1]) < 14.0)
        iou = box_iou(a.rect, b.rect)
        if iou >= iou_threshold and labels_agree(a, b):
            return True
        # Glyph-inside-button: same label, same centre, one box inside other.
        if a.canon and a.canon == b.canon and a.center and b.center:
            if math.hypot(a.center[0] - b.center[0],
                          a.center[1] - b.center[1]) <= 10.0:
                inter = (max(0.0, min(a.rect[2], b.rect[2]) - max(a.rect[0], b.rect[0]))
                         * max(0.0, min(a.rect[3], b.rect[3]) - max(a.rect[1], b.rect[1])))
                smaller = min((a.rect[2] - a.rect[0]) * (a.rect[3] - a.rect[1]),
                              (b.rect[2] - b.rect[0]) * (b.rect[3] - b.rect[1]))
                if iou >= 0.12 or (smaller > 0 and inter / smaller >= 0.80):
                    return True
        return False

    cell = 160.0
    grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    big: list[int] = []  # boxes spanning many cells: check against all
    for p in preps:
        if p.rect is None:
            big.append(p.index)
            continue
        x1, y1, x2, y2 = p.rect
        cells = [(cx, cy)
                 for cx in range(int(x1 // cell), int(x2 // cell) + 1)
                 for cy in range(int(y1 // cell), int(y2 // cell) + 1)]
        if len(cells) > 24:
            big.append(p.index)
        else:
            for c in cells:
                grid[c].append(p.index)
    seen_pairs: set[tuple[int, int]] = set()

    def consider(i: int, j: int) -> None:
        if i == j:
            return
        pair = (min(i, j), max(i, j))
        if pair in seen_pairs:
            return
        seen_pairs.add(pair)
        if should_merge(preps[i], preps[j]):
            union(i, j)

    for members in grid.values():
        for a_pos in range(len(members)):
            for b_pos in range(a_pos + 1, len(members)):
                consider(members[a_pos], members[b_pos])
    for i in big:
        for j in range(n):
            consider(i, j)
    # Same-label near-centre pairs that the grid might split across cells.
    by_label: dict[str, list[int]] = defaultdict(list)
    for p in preps:
        if p.canon:
            by_label[p.canon].append(p.index)
    for members in by_label.values():
        if len(members) > 64:
            continue  # pathological label flood; grid already covered overlap
        for a_pos in range(len(members)):
            for b_pos in range(a_pos + 1, len(members)):
                consider(members[a_pos], members[b_pos])

    groups: dict[int, list[_Prepared]] = defaultdict(list)
    for p in preps:
        groups[find(p.index)].append(p)
    ordered_groups = sorted(groups.values(), key=lambda g: min(p.index for p in g))
    return [_merge_group(g) if len(g) > 1 else _merge_group(g)
            for g in ordered_groups]


# Backwards-friendly alias: parent integration may call either name.
merge_scene = dedup_elements


# ---------------------------------------------------------------------------
# ElementIndex: token + role inverted index for repeated queries
# ---------------------------------------------------------------------------

def _trigrams(token: str) -> set[str]:
    padded = f"  {token} "
    return {padded[i:i + 3] for i in range(len(padded) - 2)}


class ElementIndex:
    """Inverted index over a scene for fast repeated grounding queries.

    Indexes canonical + raw label tokens, token prefixes (for ``sett`` ->
    ``settings``), character trigrams (for typos: ``setings``), and roles.
    A query only scores the union of plausible postings instead of the
    whole scene; scoring itself is identical to :func:`rank_elements`, so
    results match a brute-force scan for exact/synonym/prefix/fuzzy
    queries (verified in tests).  Build once per scene, query many times
    (e.g. resolving every step of a workflow against one capture).
    """

    def __init__(self, elements: Sequence[Any], dedup: bool = False):
        t0 = time.perf_counter()
        els = dedup_elements(list(elements)) if dedup else list(elements)
        self._preps: list[_Prepared] = [_prepare(el, i) for i, el in enumerate(els)]
        self._token_index: dict[str, set[int]] = defaultdict(set)
        self._prefix_index: dict[str, set[int]] = defaultdict(set)
        self._trigram_index: dict[str, set[int]] = defaultdict(set)
        self._role_index: dict[str, set[int]] = defaultdict(set)
        for prep in self._preps:
            self._index_prep(prep)
        self.build_seconds = time.perf_counter() - t0

    def _index_prep(self, prep: _Prepared) -> None:
        toks = prep.tokens | prep.canon_tokens
        for tok in toks:
            self._token_index[tok].add(prep.index)
            for cut in range(3, min(len(tok), 8) + 1):
                self._prefix_index[tok[:cut]].add(prep.index)
            for tri in _trigrams(tok):
                self._trigram_index[tri].add(prep.index)
        if prep.role:
            self._role_index[prep.role].add(prep.index)
            self._token_index[prep.role].add(prep.index)

    def __len__(self) -> int:
        return len(self._preps)

    @property
    def elements(self) -> list:
        return [p.element for p in self._preps]

    @property
    def stats(self) -> dict:
        return {"elements": len(self._preps),
                "tokens": len(self._token_index),
                "prefixes": len(self._prefix_index),
                "trigrams": len(self._trigram_index),
                "roles": len(self._role_index),
                "build_ms": round(self.build_seconds * 1000.0, 3)}

    def add(self, element: Any) -> None:
        prep = _prepare(element, len(self._preps))
        self._preps.append(prep)
        self._index_prep(prep)

    def _candidate_ids(self, query: str, action: str) -> set[int]:
        q_toks = set(_tokens(query)) | set(canonical_tokens(query))
        ids: set[int] = set()
        for tok in q_toks:
            ids |= self._token_index.get(tok, set())
            if len(tok) >= 3:
                ids |= self._prefix_index.get(tok[:8], set())
                if len(ids) >= 24:
                    continue  # exact/prefix hits already dominate fuzzy ones
                # Label token is a prefix of the query token ("settings" in
                # "settingspage") or query is a substring: trigram overlap.
                tri_hits: dict[int, int] = defaultdict(int)
                for tri in _trigrams(tok):
                    for idx in self._trigram_index.get(tri, ()):
                        tri_hits[idx] += 1
                need = max(3, (len(_trigrams(tok)) + 1) // 2)
                ids |= {idx for idx, hits in tri_hits.items() if hits >= need}
        if not ids:
            # No text signal at all: fall back to action-suitable roles so a
            # hint point can still ground an unlabelled control.
            table = ACTION_ROLES.get(normalize_action(action), {})
            for role, suit in table.items():
                if suit >= 0.85:
                    ids |= self._role_index.get(role, set())
        return ids

    def rank(self, query: str, action: str = "click",
             hint_point: Optional[Sequence[float]] = None,
             previous: Any = None,
             screen_size: Optional[Sequence[float]] = None,
             app: Optional[str] = None,
             desired_selected: Optional[bool] = None,
             top_k: Optional[int] = 10) -> list[ScoredElement]:
        ids = self._candidate_ids(query, action)
        preps = [self._preps[i] for i in sorted(ids)]
        return _rank_prepared(preps, query, action, hint_point, previous,
                              screen_size, app, desired_selected, top_k)

    def query(self, query: str, action: str = "click",
              hint_point: Optional[Sequence[float]] = None,
              previous: Any = None,
              screen_size: Optional[Sequence[float]] = None,
              app: Optional[str] = None,
              desired_selected: Optional[bool] = None,
              ambiguity_margin: float = 0.06,
              min_confidence: float = 0.45) -> GroundingResult:
        ranked = self.rank(query, action=action, hint_point=hint_point,
                           previous=previous, screen_size=screen_size,
                           app=app, desired_selected=desired_selected,
                           top_k=10)
        return _decide(ranked, query, action, hint_point,
                       ambiguity_margin, min_confidence)


# ---------------------------------------------------------------------------
# Click / action verification from before/after scenes
# ---------------------------------------------------------------------------

@dataclass
class VerificationResult:
    status: str                 # success | failure | indeterminate
    confidence: float
    reason: str
    recovery: str = "none"      # none | retry_next_candidate | reobserve | ask_user
    signals: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "success"

    def to_dict(self) -> dict:
        return {"status": self.status,
                "confidence": round(self.confidence, 4),
                "reason": self.reason, "recovery": self.recovery,
                "signals": self.signals}


def _element_key(prep: _Prepared) -> tuple:
    rect = prep.rect
    bucket = (round(rect[0] / 24), round(rect[1] / 24)) if rect else (0, 0)
    return (prep.canon, prep.role, bucket)


def _find_like(preps: list[_Prepared], target: _Prepared) -> Optional[_Prepared]:
    """Same control in another scene: label+role match, nearest centre."""
    best, best_dist = None, float("inf")
    for p in preps:
        if p.canon != target.canon or not target.canon:
            continue
        if target.role and p.role and p.role != target.role:
            continue
        if p.center and target.center:
            dist = math.hypot(p.center[0] - target.center[0],
                              p.center[1] - target.center[1])
        else:
            dist = 0.0
        if dist < best_dist:
            best, best_dist = p, dist
    if best is not None and best_dist <= 160.0:
        return best
    return None


def _focused_matches(focused: Any, target: Optional[_Prepared]) -> Optional[bool]:
    if focused is None or target is None:
        return None
    if isinstance(focused, str):
        return normalize_text(focused) == target.norm or \
            _canonical_str(focused) == target.canon
    fprep = _prepare(focused)
    if not fprep.canon or not target.canon:
        return None
    return fprep.canon == target.canon and (
        not target.role or not fprep.role or fprep.role == target.role)


def verify_click(before: Sequence[Any], after: Sequence[Any],
                 target: Any = None, action: str = "click",
                 focused_before: Any = None, focused_after: Any = None,
                 expected_text: Optional[str] = None,
                 candidates: Optional[Sequence[Any]] = None,
                 desired_selected: Optional[bool] = None) -> VerificationResult:
    """Decide whether an action worked, from before/after element lists.

    Signals, strongest first: toggle state flip, typed value appearing,
    focus moving onto the target, target/dialog/menu appearing or
    disappearing, and overall scene churn.  An (almost) identical scene
    with unchanged focus is a failure; a missing after-scene or a tiny
    unexplained change is indeterminate — never silently "success".
    ``candidates`` (remaining ranked alternatives) turns a failure into
    ``retry_next_candidate`` instead of ``reobserve``.
    """
    act = normalize_action(action)
    if not after:
        return VerificationResult(
            "indeterminate", 0.30,
            "after-scene is empty (capture may have failed)", "reobserve",
            {"after_count": 0})
    if not before:
        return VerificationResult(
            "indeterminate", 0.30,
            "before-scene is empty; nothing to compare against", "reobserve",
            {"before_count": 0})
    b_preps = [_prepare(el, i) for i, el in enumerate(before)]
    a_preps = [_prepare(el, i) for i, el in enumerate(after)]
    tgt = _prepare(target.element if isinstance(target, ScoredElement) else target) \
        if target is not None else None
    tgt_after = _find_like(a_preps, tgt) if tgt else None
    tgt_before = _find_like(b_preps, tgt) if tgt else None

    b_keys = {_element_key(p) for p in b_preps}
    a_keys = {_element_key(p) for p in a_preps}
    union = b_keys | a_keys
    churn = 1.0 - (len(b_keys & a_keys) / len(union)) if union else 0.0
    new_roles = {p.role for p in a_preps if _element_key(p) not in b_keys}
    dialog_appeared = bool(new_roles & {"dialog", "menu", "list", "window"})
    focus_was = _focused_matches(focused_before, tgt)
    focus_now = _focused_matches(focused_after, tgt)
    focus_changed = (focused_before is not None and focused_after is not None
                     and _canonical_str(str(_get(focused_after, "text", "name",
                                                  default=focused_after)))
                     != _canonical_str(str(_get(focused_before, "text", "name",
                                                 default=focused_before))))
    signals = {
        "churn": round(churn, 4),
        "before_count": len(b_preps), "after_count": len(a_preps),
        "target_present_after": tgt_after is not None,
        "dialog_or_menu_appeared": dialog_appeared,
        "focus_on_target_before": focus_was, "focus_on_target_after": focus_now,
        "focus_changed": bool(focus_changed),
    }
    has_next = bool(candidates)
    fail_recovery = "retry_next_candidate" if has_next else "reobserve"

    # Toggle: the state flip is ground truth.
    if act == "toggle" or desired_selected is not None:
        before_sel = (tgt_before.flags["selected"] if tgt_before else
                      (tgt.flags["selected"] if tgt else None))
        after_sel = tgt_after.flags["selected"] if tgt_after else None
        signals["selected_before"], signals["selected_after"] = before_sel, after_sel
        if after_sel is not None and desired_selected is not None:
            if after_sel == desired_selected and before_sel != desired_selected:
                return VerificationResult("success", 0.97,
                                          "toggle reached the desired state",
                                          "none", signals)
            if after_sel != desired_selected and churn < 0.05:
                return VerificationResult("failure", 0.88,
                                          "toggle state unchanged", fail_recovery,
                                          signals)
        if before_sel is not None and after_sel is not None:
            if before_sel != after_sel:
                return VerificationResult("success", 0.97,
                                          "toggle state flipped", "none", signals)
            if churn < 0.05 and not focus_changed:
                return VerificationResult("failure", 0.88,
                                          "toggle state did not flip",
                                          fail_recovery, signals)

    # Typing: the expected text showing up in a field (or anywhere new).
    if act == "type" or expected_text:
        want = normalize_text(expected_text or "")
        if want:
            in_field = any(want in p.norm and p.role in ("field", "combobox", "document")
                           for p in a_preps)
            was_there = any(want in p.norm for p in b_preps)
            signals["expected_text_in_field"] = in_field
            if in_field and not was_there:
                return VerificationResult("success", 0.95,
                                          "typed text appeared in the field",
                                          "none", signals)
            if focus_now and churn < 0.30:
                return VerificationResult(
                    "indeterminate", 0.55,
                    "field focused but typed text not visible yet",
                    "reobserve", signals)
        if focus_now and not focus_was:
            return VerificationResult("success", 0.85,
                                      "focus moved into the target field",
                                      "none", signals)

    # Focus landing on the target is strong evidence for click/select too.
    if focus_now and not focus_was and act in ("click", "select", "open"):
        return VerificationResult("success", 0.88,
                                  "focus moved onto the target", "none", signals)
    if tgt is not None and tgt_after is None and tgt_before is not None:
        return VerificationResult(
            "success", 0.90,
            "target disappeared (navigation/dialog dismissed)", "none", signals)
    if dialog_appeared and churn >= 0.04:
        return VerificationResult("success", 0.86,
                                  "a dialog/menu/list appeared", "none", signals)
    if churn >= 0.35:
        return VerificationResult("success", 0.84,
                                  f"scene changed substantially (churn {churn:.2f})",
                                  "none", signals)
    if churn >= 0.12 or focus_changed:
        return VerificationResult("success", 0.68,
                                  f"scene changed (churn {churn:.2f})",
                                  "none", signals)
    if churn <= 0.02 and not focus_changed:
        return VerificationResult(
            "failure", 0.85,
            "scene and focus unchanged after the action", fail_recovery, signals)
    return VerificationResult(
        "indeterminate", 0.50,
        f"only a small unexplained change (churn {churn:.2f})",
        "reobserve" if not has_next else "ask_user", signals)


# ---------------------------------------------------------------------------
# Adaptive capture ROI / width
# ---------------------------------------------------------------------------

@dataclass
class RoiDecision:
    mode: str                   # full | window | zoom
    rect: tuple                 # (x1, y1, x2, y2) px to capture
    capture_width: int          # width to send to the model (down/up-scaled)
    capture_height: int
    scale: float                # capture_width / rect width
    estimated_latency_ms: float
    reason: str

    def to_dict(self) -> dict:
        return {"mode": self.mode, "rect": list(self.rect),
                "capture_width": self.capture_width,
                "capture_height": self.capture_height,
                "scale": round(self.scale, 4),
                "estimated_latency_ms": round(self.estimated_latency_ms, 1),
                "reason": self.reason}


def _clamp_rect(rect, screen_w: float, screen_h: float,
                min_w: float = 160.0, min_h: float = 120.0):
    x1, y1, x2, y2 = (float(v) for v in rect)
    w, h = max(min_w, x2 - x1), max(min_h, y2 - y1)
    w, h = min(w, screen_w), min(h, screen_h)
    cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    x1 = min(max(0.0, cx - w / 2.0), max(0.0, screen_w - w))
    y1 = min(max(0.0, cy - h / 2.0), max(0.0, screen_h - h))
    return (int(round(x1)), int(round(y1)),
            int(round(x1 + w)), int(round(y1 + h)))


def _latency_ms(capture_w: int, capture_h: int) -> float:
    """Rough capture+encode+model latency model: fixed + per-megapixel."""
    megapixels = capture_w * capture_h / 1_000_000.0
    return 18.0 + 95.0 * megapixels


def choose_capture_roi(screen_size: Sequence[float],
                       hint_point: Optional[Sequence[float]] = None,
                       confidence: Optional[float] = None,
                       window_rect: Optional[Sequence[float]] = None,
                       target_rect: Optional[Sequence[float]] = None,
                       element_count: Optional[int] = None,
                       latency_budget_ms: Optional[float] = None,
                       previous_status: Optional[str] = None) -> RoiDecision:
    """Pick full-frame vs window vs zoom-crop capture for the next look.

    Policy (latency grows with captured pixels, accuracy with pixels per
    control): no hint yet -> full frame at moderate width (wider when the
    scene is dense, narrower under a tight latency budget); a window rect
    with middling confidence -> window crop; low confidence / ambiguity /
    a known-but-uncertain target -> zoom crop around the hint/target,
    sized inversely to confidence.  High confidence with a known target
    gets a tight verification crop instead of a full re-capture.
    """
    screen_w, screen_h = float(screen_size[0]), float(screen_size[1])
    conf = 0.5 if confidence is None else max(0.0, min(1.0, float(confidence)))
    uncertain = previous_status in ("ambiguous", "low_confidence", "not_found")

    def decide(mode: str, rect, capture_width: int, reason: str) -> RoiDecision:
        rect = _clamp_rect(rect, screen_w, screen_h)
        rw, rh = max(1, rect[2] - rect[0]), max(1, rect[3] - rect[1])
        capture_width = max(320, min(2048, int(capture_width)))
        capture_height = max(1, int(round(capture_width * rh / rw)))
        return RoiDecision(mode, rect, capture_width, capture_height,
                           capture_width / rw,
                           _latency_ms(capture_width, capture_height), reason)

    # Zoom: uncertain + somewhere to look.
    anchor = None
    if target_rect is not None:
        anchor = ((target_rect[0] + target_rect[2]) / 2.0,
                  (target_rect[1] + target_rect[3]) / 2.0)
    elif hint_point is not None:
        anchor = (float(hint_point[0]), float(hint_point[1]))
    if anchor is not None and (uncertain or conf < 0.55 or target_rect is not None):
        if target_rect is not None and conf >= 0.85 and not uncertain:
            pad_x = max(90.0, (target_rect[2] - target_rect[0]) * 1.2)
            pad_y = max(70.0, (target_rect[3] - target_rect[1]) * 1.2)
            rect = (anchor[0] - pad_x, anchor[1] - pad_y,
                    anchor[0] + pad_x, anchor[1] + pad_y)
            return decide("zoom", rect, 640,
                          "high-confidence target: tight verification crop")
        # Lower confidence -> wider crop so the real control stays in frame.
        crop_w = 420.0 + (0.55 - min(conf, 0.55)) * 900.0
        if uncertain:
            crop_w = max(crop_w, 640.0)
        crop_h = crop_w * 0.72
        if target_rect is not None:
            crop_w = max(crop_w, (target_rect[2] - target_rect[0]) * 3.0)
            crop_h = max(crop_h, (target_rect[3] - target_rect[1]) * 3.0)
        if window_rect is not None:
            crop_w = min(crop_w, max(320.0, window_rect[2] - window_rect[0]))
            crop_h = min(crop_h, max(240.0, window_rect[3] - window_rect[1]))
        rect = (anchor[0] - crop_w / 2, anchor[1] - crop_h / 2,
                anchor[0] + crop_w / 2, anchor[1] + crop_h / 2)
        return decide("zoom", rect, 1024,
                      f"confidence {conf:.2f}: zoom crop around hint/target")

    # Window crop: known window, decent confidence, no precise target.
    if window_rect is not None:
        width = 1280
        if element_count is not None and element_count > 120:
            width = 1600
        if latency_budget_ms is not None and latency_budget_ms < 90:
            width = 1024
        return decide("window", tuple(window_rect), width,
                      "window known: crop to it instead of full frame")

    # Full frame: first look / no hint.
    width = 1280
    reason = "no hint yet: full frame at moderate width"
    if element_count is not None and element_count > 120:
        width, reason = 1600, "dense scene: wider full frame for small controls"
    if latency_budget_ms is not None and latency_budget_ms < 90:
        width, reason = 1024, "tight latency budget: narrower full frame"
    elif latency_budget_ms is not None and latency_budget_ms > 220 and width < 1600:
        width, reason = 1600, "generous latency budget: wider full frame"
    return decide("full", (0, 0, screen_w, screen_h), width, reason)


plan_capture = choose_capture_roi
