"""Qt-free local command intent router extracted from ZeroController.

Handles zero-API command parsing and follow-up freshness checks so every local
shortcut can be unit-tested cleanly without instantiating Qt widgets.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Optional

FOLLOWUP_PHRASES = frozenset({
    "open it",
    "click it",
    "double click it",
    "double-click it",
    "press it",
    "right click it",
    "select it",
})

EXPLORER_SHORTCUT_PHRASES = frozenset({
    "open terminal here",
    "open powershell here",
    "open cmd here",
    "open in vs code",
    "open in vscode",
    "open folder in vs code",
    "open folder in vscode",
    "copy folder path",
    "copy current folder path",
    "copy path",
})

INSPECT_MAP_PHRASES = frozenset({
    "inspect screen",
    "show screen map",
    "screen map",
    "show elements",
    "show boxes",
})

INVENTORY_PHRASES = frozenset({
    "what is on my screen",
    "whats on my screen",
    "what's on my screen",
    "what can you see",
    "list files",
    "list folders",
    "list options",
    "describe screen",
})


@dataclass
class LocalIntent:
    kind: str
    args: dict[str, Any]


def is_followup_fresh(
    last_located: Optional[dict[str, Any]],
    current_hwnd: int,
    now: Optional[float] = None,
    max_age_s: float = 60.0,
) -> tuple[bool, str]:
    """Check whether cached 'where is X' target is still valid for 'open it'."""
    if not last_located:
        return False, "none"
    cur_t = time.monotonic() if now is None else now
    age_s = cur_t - float(last_located.get("ts", 0.0))
    if age_s > max_age_s:
        return False, "expired_age"
    loc_hwnd = int(last_located.get("hwnd", 0))
    if loc_hwnd and current_hwnd and current_hwnd != loc_hwnd:
        return False, "window_changed"
    return True, "ok"


_FILLER_PREFIX_RE = re.compile(
    r"^(?:(?:hey|hi|ok|okay)\s+zero[,.\s]+|zero[,:\s]+|i\s+want\s+you\s+to\s+|(?:can|could|would)\s+you\s+|please\s+|just\s+|help\s+me\s+|tell\s+me\s+|to\s+)+",
    re.I,
)
_POINTER_SUFFIX_RE = re.compile(
    r"\s+(?:with|using|via|by)\s+(?:the\s+|a\s+|my\s+)?(?:pointer|cursor|mouse|arrow)$|\s+on\s+(?:the\s+|my\s+)?screen$",
    re.I,
)


def strip_voice_fillers(raw_text: str) -> str:
    """Strip common spoken filler prefixes ('hey zero', 'can you', 'to') for instant local routing."""
    t = (raw_text or "").strip()
    t = _FILLER_PREFIX_RE.sub("", t).strip()
    return t


def clean_locate_query(raw_query: str) -> str:
    """Clean target phrases like 'the recycle bin with the pointer' -> 'recycle bin'."""
    q = (raw_query or "").strip().strip(" ?.!'\"")
    q = re.sub(r"^(?:the|my|a|an)\s+", "", q, flags=re.I).strip()
    # Loop in case both 'on screen' and 'with the pointer' appear
    for _ in range(2):
        nq = _POINTER_SUFFIX_RE.sub("", q).strip()
        if nq == q:
            break
        q = nq
    return q.strip(" ?.!'\"")


def parse_local_intent(raw_text: str) -> Optional[LocalIntent]:
    """Parse zero-API local desktop intents deterministically (returns None to defer to AI)."""
    text = strip_voice_fillers(raw_text)
    if not text:
        return None
    low = text.lower().rstrip("?.!")

    if low in ("undo", "undo that", "undo last"):
        return LocalIntent("undo", {})

    m_timer = re.match(
        r"^(?:set\s+(?:a\s+)?)?(?:timer|remind\s+me)\s+(?:in|for)\s+(\d+(?:\.\d+)?)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours)(?:\s+(?:(?:to|for)\s+)?(.+))?$",
        text, re.I,
    )
    if m_timer:
        val = float(m_timer.group(1))
        unit = m_timer.group(2).lower()
        secs = val * (3600 if unit.startswith("h") else (60 if unit.startswith("m") else 1))
        label = (m_timer.group(3) or "Timer finished!").strip()
        return LocalIntent("timer", {"seconds": secs, "label": label})

    m_note = re.match(r"^(?:save|add|take)\s+(?:a\s+)?(?:quick\s+)?note[:\s]+(.+)$", text, re.I)
    if m_note:
        return LocalIntent("note_add", {"text": m_note.group(1).strip()})

    if low in ("show notes", "list notes", "my notes", "read notes"):
        return LocalIntent("note_list", {})

    if low in ("organize downloads", "organize my downloads", "clean downloads"):
        return LocalIntent("downloads_organize", {})
    if low in ("undo organize", "undo organize downloads"):
        return LocalIntent("downloads_undo", {})

    m_file = re.match(
        r"^(?:find|open)\s+(?:my\s+)?(?:latest|last|newest|recent)\s+(pdf|image|png|jpg|video|mp4|doc|docx|zip|file)(?:\s+(.+))?$",
        low,
    )
    if m_file:
        ext = "" if m_file.group(1) == "file" else ("jpg" if m_file.group(1) == "image" else m_file.group(1))
        return LocalIntent("latest_file", {"ext": ext, "query": (m_file.group(2) or "").strip()})

    m_split = re.match(r"^(?:split|tile)\s+(.+?)\s+left\s+(?:and\s+)?(.+?)\s+right$", low)
    if m_split:
        return LocalIntent("split", {"left": m_split.group(1).strip(), "right": m_split.group(2).strip()})

    m_snap = re.match(r"^snap\s+(?:window\s+)?(left|right|top|bottom|center|maximize)$", low)
    if m_snap:
        return LocalIntent("snap", {"position": m_snap.group(1)})

    m_wsave = re.match(r"^save\s+(?:this\s+)?(?:layout|workspace)\s+(?:as\s+)?(.+)$", text, re.I)
    if m_wsave:
        return LocalIntent("workspace_save", {"name": m_wsave.group(1).strip()})

    m_wrest = re.match(r"^restore\s+(?:layout|workspace)\s+(.+)$", text, re.I)
    if m_wrest:
        return LocalIntent("workspace_restore", {"name": m_wrest.group(1).strip()})

    if low in ("battery status", "battery", "ram usage", "memory usage", "system status", "system health"):
        return LocalIntent("system_health", {})
    if low in ("what's slowing down my laptop", "whats slowing down my laptop", "top apps", "heavy apps", "close heavy apps"):
        return LocalIntent("top_apps", {})

    m_rec = re.match(r"^record\s+(?:routine|workflow|macro)\s+(.+)$", text, re.I)
    if m_rec:
        return LocalIntent("routine_start", {"name": m_rec.group(1).strip()})
    if low in ("stop recording", "finish recording", "save routine"):
        return LocalIntent("routine_stop", {})
    m_run = re.match(r"^(?:run|play|replay)\s+(?:routine|workflow|macro)\s+(.+)$", text, re.I)
    if m_run:
        return LocalIntent("routine_run", {"name": m_run.group(1).strip()})

    m_savetask = re.match(r"^save\s+(?:the\s+)?last\s+task\s+as\s+(.+)$", text, re.I)
    if m_savetask:
        return LocalIntent("routine_save_last", {"name": m_savetask.group(1).strip().lower()})

    if low in FOLLOWUP_PHRASES:
        return LocalIntent("followup", {"low": low})
    if low in EXPLORER_SHORTCUT_PHRASES:
        return LocalIntent("explorer_shortcut", {"low": low})
    if low in INSPECT_MAP_PHRASES:
        return LocalIntent("inspect_map", {})
    if low in INVENTORY_PHRASES:
        return LocalIntent("inventory", {})

    m_icon = re.match(r"^(?:where\s+is|find|locate|click|tap)\s+(?:the\s+)?(close|plus|minus|search|settings|gear|menu|hamburger|back|forward|refresh|play|pause|check)\s+(?:icon|button)$", low)
    if m_icon:
        name = m_icon.group(1)
        if name == "gear":
            name = "settings"
        elif name == "hamburger":
            name = "menu"
        return LocalIntent("icon_action", {"name": name, "click": low.startswith(("click", "tap"))})

    if low in ("switch back", "previous app", "go back to previous app", "pichla app", "wapas jao"):
        return LocalIntent("switch_back", {})

    # Desktop-scoped commands: minimize all apps first, then find/open the asked item on desktop
    _dt_verbs = r"(open|launch|start|run|find|locate|where\s+is|show\s+me|click|double[\s-]?click)"
    m_dt = (
        re.match(
            rf"^(?:minimize|minimise)\s+all(?:\s+(?:apps?|windows?))?\s+(?:and\s+)?{_dt_verbs}\s+(.+?)(?:\s+(?:from|on)\s+(?:the\s+|my\s+)?desktop)?$",
            low,
        )
        or re.match(
            rf"^(?:go\s+to|show)\s+(?:the\s+|my\s+)?desktop\s+(?:and\s+)?{_dt_verbs}\s+(.+)$",
            low,
        )
        or re.match(
            rf"^{_dt_verbs}\s+(.+?)\s+(?:from|on)\s+(?:the\s+|my\s+)?desktop$",
            low,
        )
    )
    if m_dt:
        verb_raw = m_dt.group(1).strip().lower()
        target_q = re.sub(r"^(?:the|my|a|an)\s+", "", m_dt.group(2).strip()).strip(" ?.!'\"")
        target_q = re.sub(r"\s+(?:icon|shortcut|app|file|folder)$", "", target_q, flags=re.I).strip()
        if target_q:
            action = "find" if verb_raw.startswith(("find", "locate", "where", "show")) else "open"
            return LocalIntent("desktop_action", {"action": action, "query": target_q})

    # Compound URL + browser / new-tab intents BEFORE standalone new_tab!
    # Matches: "facebook.com", "facebook.com in chrome", "open facebook.com in chrome",
    # "open a new tab and open facebook.com", "open a new tab in chrome and open facebook.com",
    # "open chrome and go to facebook.com"
    _br_pat = r"(google\s+chrome|chrome|microsoft\s+edge|ms\s+edge|edge|brave|firefox)"
    _url_pat = r"(?:https?://)?([a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|org|net|io|dev|ai|app|in|co|edu|gov|tv|me|gg|xyz|info|tech|cloud|site|online)(?:/\S*)?)"

    m_url_full = (
        re.match(
            rf"^(?:open\s+(?:a\s+)?new\s+tab(?:\s+(?:in|on)\s+{_br_pat})?\s+and\s+(?:open|go\s+to|visit|navigate\s+to)\s+){_url_pat}(?:\s+(?:in|on)\s+{_br_pat})?$",
            text.strip().rstrip("?.!"),
            re.I,
        )
        or re.match(
            rf"^(?:(?:open|switch\s+to)\s+{_br_pat}\s+and\s+)?(?:open|go\s+to|visit|navigate\s+to|launch)\s+{_url_pat}(?:\s+(?:in|on)\s+(?:a\s+new\s+tab\s+(?:in|on)\s+)?{_br_pat})?(?:\s+in\s+(?:a\s+)?new\s+tab)?$",
            text.strip().rstrip("?.!"),
            re.I,
        )
        or re.match(
            rf"^{_url_pat}(?:\s+(?:in|on)\s+{_br_pat})?$",
            text.strip().rstrip("?.!"),
            re.I,
        )
    )
    if m_url_full:
        groups = [g.strip() if g else "" for g in m_url_full.groups()]
        raw_dom = next((g for g in groups if "." in g), "")
        browser = next((g.lower() for g in groups if g and "." not in g), "")
        if raw_dom:
            target_u = raw_dom if raw_dom.lower().startswith(("http://", "https://")) else f"https://{raw_dom}"
            return LocalIntent("open_url", {"url": target_u, "browser": browser})

    # Direct new tab intent (strict browser list so it NEVER eats "chrome and open facebook.com"!)
    m_tab = re.match(rf"^(?:open\s+(?:a\s+)?)?new\s+tab(?:\s+(?:in|on)\s+{_br_pat})?$", low)
    if m_tab:
        return LocalIntent("new_tab", {"app": (m_tab.group(1) or "").strip()})

    # Direct domain search/visit (e.g. "search facebook.com", "search github.com for fastapi")
    m_sdom = re.match(
        rf"^search\s+(?:on\s+)?{_url_pat}(?:\s+for\s+(.+))?$",
        text.strip(),
        re.I,
    )
    if m_sdom:
        return LocalIntent("search_domain", {"domain": m_sdom.group(1).strip(), "query": (m_sdom.group(2) or "").strip(" ?.")})

    # Fast local window close (skips tabs so browser_tabs handles "close tab" / "close youtube tab")
    if low in ("close window", "close this window", "close active window", "close current window", "close app", "close this app"):
        return LocalIntent("close_window", {"target": ""})
    m_close = re.match(r"^close\s+(?:the\s+|my\s+)?(.+)$", low)
    if m_close:
        ct = m_close.group(1).strip()
        if ct and "tab" not in ct and not ct.startswith(("heavy ", "all ", "number ")):
            return LocalIntent("close_window", {"target": ct})

    # Fast local window minimize / maximize / restore (supports "Can you minimize anti-gravity?", "maximize anti gravity")
    m_ws = re.match(
        r"^(?:(?:can|could|would)\s+you\s+|please\s+|zara\s+|bhai\s+)?(minimize|minimise|maximize|maximise|restore|unminimize)\s+(?:the\s+|my\s+)?(.+?)(?:\s+window|\s+app)?$",
        low,
    )
    if m_ws:
        v_raw = m_ws.group(1)
        t_raw = m_ws.group(2).strip()
        if t_raw not in ("all", "all apps", "all windows", "everything", "windows") and " and " not in t_raw:
            state = "minimize" if v_raw.startswith("minim") else ("maximize" if v_raw.startswith("maxim") else "restore")
            tgt = "" if t_raw in ("window", "this window", "active window", "current window", "this", "it", "app", "this app") else t_raw
            return LocalIntent("window_state", {"state": state, "target": tgt})

    # Fast dialog confirmation clicks (only fires in app.py if a real popup/dialog button exists!)
    if low in ("yes", "ok", "okay", "confirm", "cancel", "no", "don't save", "dont save", "continue", "retry", "discard"):
        btn = "Don't Save" if low in ("don't save", "dont save") else ("OK" if low in ("ok", "okay") else low.title())
        return LocalIntent("dialog_button", {"button": btn})

    m_rag_idx = re.match(r"^index\s+(?:my\s+)?(?:folder|notes|docs|documents)(?:\s+(.+))?$", text, re.I)
    if m_rag_idx:
        return LocalIntent("rag_index", {"path": (m_rag_idx.group(1) or "").strip().strip('"')})

    m_rag_q = re.match(r"^(?:search\s+(?:my\s+)?(?:notes|docs|knowledge(?:\s+base)?|pdfs?)\s+(?:for\s+)?|what\s+do\s+my\s+(?:notes|docs|pdfs?)\s+say\s+about\s+)(.+)$", text, re.I)
    if m_rag_q:
        return LocalIntent("rag_search", {"query": m_rag_q.group(1).strip(" ?.")})

    return None
