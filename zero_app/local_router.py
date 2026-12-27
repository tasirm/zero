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

    # Self-app commands ("Click on settings in Zero.", "open zero settings", "open api keys in zero")
    if re.fullmatch(r"(?:(?:open|click(?:\s+on)?|show|go\s+to)\s+)?(?:the\s+)?(?:settings\s+in\s+zero|zero(?:'s)?\s+settings)", low):
        return LocalIntent("self_command", {"action": "settings"})
    if re.fullmatch(r"(?:(?:open|click(?:\s+on)?|show|go\s+to)\s+)?(?:the\s+)?(?:api\s+keys?\s+in\s+zero|zero(?:'s)?\s+api\s+keys?)", low):
        return LocalIntent("self_command", {"action": "keys"})
    if re.fullmatch(r"(?:(?:open|click(?:\s+on)?|show)\s+)?(?:the\s+)?(?:models?\s+in\s+zero|zero(?:'s)?\s+models?)", low):
        return LocalIntent("self_command", {"action": "models"})
    if re.fullmatch(r"(?:(?:open|click(?:\s+on)?|show|go\s+to)\s+)?(?:the\s+)?(?:teach\s+mode(?:\s+in\s+zero)?|zero(?:'s)?\s+teach\s+mode)(?:\s+(?:kholo|khol\s+do|dikhao))?", low) or re.fullmatch(r"teach\s+mode\s+(?:kholo|khol\s+do|dikhao)", low):
        return LocalIntent("self_command", {"action": "teach"})

    # Live guide/control bundle: guide walkthrough, dry-run, live feed, steering.
    # Parsers live in control.py (pure logic); router only tags the intent.
    try:
        from .control import parse_dry_run, parse_guide_query

        dry_task = parse_dry_run(text)
        if dry_task:
            return LocalIntent("dry_run", {"task": dry_task})
        guide_q = parse_guide_query(text)
        # Desktop-scoped "where is X on desktop?" belongs to the desktop
        # parser below, not the on-screen guide.
        if guide_q and re.search(r"\s(?:from|on)\s+(?:the\s+|my\s+)?desktop$", low):
            guide_q = None
        if guide_q:
            return LocalIntent("guide_query", {"query": guide_q})
    except Exception:
        pass
    if low in ("next", "next step", "aage", "aage badho", "agla", "agla step"):
        return LocalIntent("guide_next", {})
    if low in ("previous step", "back", "pichla step", "peeche"):
        return LocalIntent("guide_back", {})
    if re.fullmatch(r"(?:live\s+(?:feed\s+)?(?:on|start|chalu(?:\s+karo)?)|start\s+live(?:\s+feed)?|screen\s+live\s+karo)", low):
        return LocalIntent("live_feed", {"enabled": True})
    if re.fullmatch(r"(?:live\s+(?:feed\s+)?(?:off|stop|band(?:\s+karo)?)|stop\s+live(?:\s+feed)?)", low):
        return LocalIntent("live_feed", {"enabled": False})
    if low in ("pause", "pause karo", "ruk jao", "thahro"):
        return LocalIntent("task_pause", {})
    if low in ("resume", "continue", "resume karo", "jaari rakho", "aage karo"):
        return LocalIntent("task_resume", {})

    # Instant 0-API identity & greetings (never burn a screenshot + UIA scan + 1.8s LLM call!)
    if re.fullmatch(r"(?:what(?:'s|\s+is)\s+your\s+name|who\s+are\s+you|kya\s+naam\s+hai\s+(?:tumhara|aapka)|(?:tumhara|aapka)\s+naam\s+kya\s+hai|tum\s+kaun\s+ho|aap\s+kaun\s+ho|who\s+r\s+u)", low):
        reply = "Mera naam Zero hai — your Windows desktop assistant." if any(w in low for w in ("naam", "tum", "aap", "kaun", "kya")) else "I'm Zero, your Windows desktop assistant."
        return LocalIntent("quick_reply", {"text": reply})
    if low in ("hello", "hi", "hey", "namaste", "hi zero", "hello zero", "how are you", "kaise ho", "kya haal hai"):
        reply = "Main bilkul theek hoon! Batao kya kaam hai?" if low in ("kaise ho", "kya haal hai") else "Hey! Ready — tell me what to do."
        return LocalIntent("quick_reply", {"text": reply})

    # Self-diagnostics ("check my computer", Opensky PERM-6) & silent recording ("record 5", Opensky REC-1..4)
    if low in ("check my computer", "run diagnostics", "self check", "system check", "check zero"):
        return LocalIntent("self_check", {})
    m_rec_scr = re.fullmatch(r"record(?:\s+(?:the\s+|my\s+)?screen)?(?:\s+(?:for\s+)?(\d{1,2})(?:\s*(?:s|sec|secs|seconds?))?)?", low)
    if m_rec_scr and "routine" not in low and "workflow" not in low and "macro" not in low:
        secs = int(m_rec_scr.group(1) or 5)
        return LocalIntent("record_screen", {"seconds": max(1, min(15, secs))})

    # Fast exact voice math (English + Hinglish, zero eval(), zero API!)
    from .skydive_features import is_acknowledgement, parse_layout_command, parse_voice_math

    if is_acknowledgement(low):
        return LocalIntent("ack", {"text": text.strip()})
    vm = parse_voice_math(text)
    if vm is not None:
        return LocalIntent("voice_math", vm)
    lay = parse_layout_command(text)
    if lay is not None:
        return LocalIntent("layout", lay)

    # Desktop-scoped commands: minimize all apps first, then find/open the asked item on desktop
    if low in ("on desktop", "to desktop", "show desktop", "show the desktop", "go to desktop", "go to the desktop", "desktop"):
        return LocalIntent("show_desktop", {})

    # Named website directory (Vox + Jiwa pattern — turns "Open Gmail in new tab" from 4.3s LLM -> ~20ms 0-API!)
    _KNOWN_SITES: dict[str, str] = {
        "gmail": "https://mail.google.com",
        "g mail": "https://mail.google.com",
        "youtube": "https://www.youtube.com",
        "you tube": "https://www.youtube.com",
        "google": "https://www.google.com",
        "github": "https://github.com",
        "git hub": "https://github.com",
        "facebook": "https://www.facebook.com",
        "reddit": "https://www.reddit.com",
        "instagram": "https://www.instagram.com",
        "twitter": "https://x.com",
        "linkedin": "https://www.linkedin.com",
        "chatgpt": "https://chatgpt.com",
        "chat gpt": "https://chatgpt.com",
        "gemini": "https://gemini.google.com",
        "claude": "https://claude.ai",
        "whatsapp web": "https://web.whatsapp.com",
        "google maps": "https://maps.google.com",
        "maps": "https://maps.google.com",
        "google drive": "https://drive.google.com",
        "drive": "https://drive.google.com",
        "google docs": "https://docs.google.com",
        "docs": "https://docs.google.com",
        "google sheets": "https://sheets.google.com",
        "sheets": "https://sheets.google.com",
        "google calendar": "https://calendar.google.com",
        "calendar": "https://calendar.google.com",
        "google meet": "https://meet.google.com",
        "meet": "https://meet.google.com",
        "google news": "https://news.google.com",
        "netflix": "https://www.netflix.com",
        "spotify web": "https://open.spotify.com",
        "amazon": "https://www.amazon.com",
        "flipkart": "https://www.flipkart.com",
        "stackoverflow": "https://stackoverflow.com",
        "stack overflow": "https://stackoverflow.com",
        "wikipedia": "https://www.wikipedia.org",
    }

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

    # 0-API web search: "search X on youtube/google", "open youtube and
    # search X", Hinglish "youtube pe X search karo" (also normalized form).
    import urllib.parse as _up

    _search_url = {
        "youtube": "https://www.youtube.com/results?search_query={q}",
        "google": "https://www.google.com/search?q={q}",
    }
    m_ws = (
        re.match(r"^(?:open\s+)?(youtube|you\s*tube|google)\s+(?:and\s+)?search\s+(?:for\s+)?(.+)$", text.strip().rstrip("?.!"), re.I)
        or re.match(r"^search\s+(?:for\s+)?(.+?)\s+(?:on|in)\s+(youtube|you\s*tube|google)$", text.strip().rstrip("?.!"), re.I)
        or re.match(r"^(youtube|you\s*tube|google)\s+(?:pe|par|mein|me)\s+(.+?)\s+search\s+(?:karo|kar\s*do|kardo)$", low)
        or re.match(r"^(.+?)\s+(youtube|you\s*tube|google)\s+(?:pe|par|mein|me)\s+search\s+(?:karo|kar\s*do|kardo)$", low)
    )
    if m_ws:
        g = [x.strip() for x in m_ws.groups()]
        engine = "youtube" if "tube" in g[0].lower() or "tube" in g[1].lower() else "google"
        query = g[1] if g[0].lower().replace(" ", "") in ("youtube", "google") else g[0]
        query = query.strip(" ?.!'\"")
        if query:
            return LocalIntent("web_search", {
                "engine": engine, "query": query,
                "url": _search_url[engine].format(q=_up.quote_plus(query)),
            })

    # Standalone double-click: "double click (on) itunes", "double-click the
    # recycle bin" (desktop_action above already covers "...from desktop").
    m_dc = re.match(r"^double[\s-]?click\s+(?:on\s+)?(?:the\s+|my\s+)?(.+)$", low)
    if m_dc:
        dc_q = clean_locate_query(m_dc.group(1))
        dc_q = re.sub(r"\s+(?:icon|shortcut|app)$", "", dc_q, flags=re.I).strip()
        if dc_q and dc_q != "it":
            return LocalIntent("double_click", {"query": dc_q})

    # Fast browser address bar navigation ("In the address bar type facebook.com" -> 15.1s LLM -> ~35ms 0-API!)
    _raw_clean = text.strip().rstrip(".")
    m_addr = (
        re.match(
            r"^(?:in|il|on)\s+(?:the\s+)?(?:address|url|location|search)\s+(?:bar|box|field)\s+(?:write|right|type|enter|put|go\s+to)\s+(.+)$",
            _raw_clean,
            re.I,
        )
        or re.match(
            r"^(?:write|right|type|enter|put)\s+(.+?)\s+(?:in|il|into|on)\s+(?:the\s+)?(?:address|url|location)\s+(?:bar|box|field)$",
            _raw_clean,
            re.I,
        )
    )
    if m_addr:
        addr_val = m_addr.group(1).strip().strip('"').strip("'")
        if addr_val:
            return LocalIntent("address_bar_write", {"text": addr_val})

    # Fast local form/email field writer (handles Gmail To/Subject/Body + ASR typos like "il subject section right ...")
    _FIELD_ALIASES: dict[str, list[str]] = {
        "to": ["to recipients", "to", "recipients"],
        "cc": ["cc recipients", "cc"],
        "bcc": ["bcc recipients", "bcc"],
        "subject": ["subject", "subject line"],
        "body": ["message body", "body", "email body", "compose"],
        "search": ["search", "search mail", "search box"],
    }
    m_fw = (
        re.match(
            r"^(?:in|il|on)\s+(?:the\s+)?(to|cc|bcc|subject|body|message\s+body|search)\s+(?:section|field|box|bar|line|area)\s+(?:write|right|type|enter|put)\s+(.+)$",
            _raw_clean,
            re.I,
        )
        or re.match(
            r"^(?:write|right|type|enter|put)\s+(.+?)\s+(?:in|il|into|on)\s+(?:the\s+)?(to|cc|bcc|subject|body|message\s+body|search)(?:\s+(?:section|field|box|bar|line|area))?$",
            _raw_clean,
            re.I,
        )
    )
    if m_fw:
        g1, g2 = m_fw.group(1).strip(), m_fw.group(2).strip()
        f_raw = g1.lower() if g1.lower() in ("to", "cc", "bcc", "subject", "body", "message body", "search") else g2.lower()
        val_raw = g2 if f_raw == g1.lower() else g1
        canon = "body" if "body" in f_raw else f_raw
        val_clean = re.sub(r"^(?:an?\s+(?:email|message|mail)\s+saying\s+(?:that\s+)?|saying\s+(?:that\s+)?)", "", val_raw, flags=re.I).strip().strip('"').strip("'")
        val_clean = re.sub(r"\s+(?:and|um|uh)$", "", val_clean, flags=re.I).strip()
        # Defer open-ended generative drafting ("write a polite email about ...") to AI
        is_generative = bool(re.match(r"^(?:an?\s+(?:email|message|reply|note|letter|paragraph)\s+(?:about|for|to|explaining)|something\s+about)\b", val_clean, re.I))
        if val_clean and not is_generative and canon in _FIELD_ALIASES:
            return LocalIntent("field_write", {"field": canon, "text": val_clean, "aliases": _FIELD_ALIASES[canon]})

    # Compound URL + browser / new-tab intents BEFORE standalone new_tab!
    # Matches: "facebook.com", "facebook.com in chrome", "open facebook.com in chrome",
    # "open gmail in new tab", "open youtube in edge", "open a new tab and open gmail",
    # "open a new tab in chrome and open facebook.com"
    _br_pat = r"(google\s+chrome|chrome|microsoft\s+edge|ms\s+edge|edge|brave|firefox)"
    _url_pat = r"(?:https?://)?([a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|org|net|io|dev|ai|app|in|co|edu|gov|tv|me|gg|xyz|info|tech|cloud|site|online)(?:/\S*)?)"
    _site_names_pat = "(" + "|".join(sorted((re.escape(k) for k in _KNOWN_SITES), key=len, reverse=True)) + ")"
    _wants_new_tab = bool(re.search(r"\bnew\s+tab\b", low))

    _tail_in_that = r"(?:\s+(?:in\s+(?:that|it|there)|on\s+(?:that|it)|there))?"
    m_url_full = (
        re.match(
            rf"^(?:open\s+(?:a\s+)?new\s+tab(?:\s+(?:in|on)\s+{_br_pat})?\s+and\s+(?:open|go\s+to|visit|navigate\s+to)\s+){_url_pat}(?:\s+(?:in|on)\s+{_br_pat})?{_tail_in_that}$",
            text.strip().rstrip("?.!"),
            re.I,
        )
        or re.match(
            rf"^(?:(?:open|switch\s+to)\s+{_br_pat}\s+and\s+)?(?:open\s*|go\s+to\s+|visit\s+|navigate\s+to\s+|launch\s+){_url_pat}(?:\s+(?:in|on)\s+(?:a\s+new\s+tab\s+(?:in|on)\s+)?{_br_pat})?(?:\s+in\s+(?:a\s+)?new\s+tab)?{_tail_in_that}$",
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
            url_args: dict[str, Any] = {"url": target_u, "browser": browser}
            if _wants_new_tab:
                url_args["new_tab"] = True
            return LocalIntent("open_url", url_args)

    # Named websites ("open gmail", "open gmail in new tab", "open a new tab and open instagram in that")
    m_site = (
        re.match(
            rf"^(?:open\s+(?:a\s+)?new\s+tab(?:\s+(?:in|on)\s+{_br_pat})?\s+and\s+(?:open|go\s+to|visit|navigate\s+to)\s+){_site_names_pat}(?:\s+(?:in|on)\s+{_br_pat})?{_tail_in_that}$",
            low,
        )
        or re.match(
            rf"^(?:(?:open|switch\s+to)\s+{_br_pat}\s+and\s+)?(?:open|go\s+to|visit|navigate\s+to|launch)\s+(?:the\s+)?{_site_names_pat}(?:\s+(?:website|site))?(?:\s+(?:in|on)\s+(?:(?:a|the)\s+)?new\s+tab)?(?:\s+(?:in|on)\s+{_br_pat})?(?:\s+(?:in|on)\s+(?:(?:a|the)\s+)?new\s+tab)?{_tail_in_that}$",
            low,
        )
        or re.match(
            rf"^{_site_names_pat}\s+(?:in|on)\s+(?:(?:a|the)\s+)?new\s+tab(?:\s+(?:in|on)\s+{_br_pat})?$",
            low,
        )
        or re.match(
            rf"^{_site_names_pat}\s+(?:in|on)\s+{_br_pat}$",
            low,
        )
    )
    if m_site:
        groups = [g.strip().lower() for g in m_site.groups() if g]
        site_key = next((g for g in groups if g in _KNOWN_SITES), "")
        browser = next((g for g in groups if g not in _KNOWN_SITES), "")
        if site_key:
            site_args: dict[str, Any] = {"url": _KNOWN_SITES[site_key], "browser": browser}
            if _wants_new_tab:
                site_args["new_tab"] = True
            return LocalIntent("open_url", site_args)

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

    # Fast local "search for <query>" when a text/search box (e.g. Start Menu) is already focused!
    m_sf = re.match(r"^(?:search\s+for|search)\s+(.+)$", text.strip().rstrip("?.!"), re.I)
    if m_sf and not re.match(r"^(?:google|youtube|web|bing|my\s+(?:notes|docs|knowledge|pdfs?)|(?:on\s+)?[a-z0-9-]+\.(?:com|org|net|io|dev|ai|app|in|co))\b", m_sf.group(1).strip(), re.I):
        sq = m_sf.group(1).strip().strip('"').strip("'")
        if sq:
            return LocalIntent("focused_search", {"query": sq})

    m_rag_q = re.match(r"^(?:search\s+(?:my\s+)?(?:notes|docs|knowledge(?:\s+base)?|pdfs?)\s+(?:for\s+)?|what\s+do\s+my\s+(?:notes|docs|pdfs?)\s+say\s+about\s+)(.+)$", text, re.I)
    if m_rag_q:
        return LocalIntent("rag_search", {"query": m_rag_q.group(1).strip(" ?.")})

    return None
