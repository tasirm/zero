"""Hinglish & Indian English understanding for Zero.

Normalizes natural code-mixed Hindi+English (Roman script) and Indian English
commands into canonical English commands so Zero's zero-API instant engine,
taskbar Guide arrows, and Drive actions respond accurately in milliseconds.
"""

from __future__ import annotations

import re

# Filler words commonly spoken in casual Hinglish/Indian English commands (edge fillers only!)
_LEAD_FILLER_RE = re.compile(
    r"^(?:(?:hey\s+zero|zero|bhai|yaar|boss|bro|dost|sir|ji|zara|jara|plz|please|kindly|oye|sun|suno)\s+)+",
    re.I,
)
_TAIL_FILLER_RE = re.compile(
    r"(?:\s+(?:bhai|yaar|boss|bro|sir|ji|na|re|plz|please|kindly))+$",
    re.I,
)
_FILLERS_RE = re.compile(
    r"\b(?:bhai|yaar|boss|bro|dost|sir|ji|zara|jara|thoda|ek\s+baar|plz|please|kindly|na|re|oye|sun|suno|hey\s+zero|zero)\b",
    re.I,
)

# Stop / cancel phrases in Hinglish & English
HINGLISH_STOP_PHRASES = frozenset({
    "stop",
    "cancel",
    "stop everything",
    "halt",
    "ruk",
    "ruk jao",
    "ruko",
    "ruk ja",
    "bas",
    "bas karo",
    "band karo",
    "chhod do",
    "chhodo",
    "rehnde",
    "rehne do",
    "mat karo",
    "abort",
})

# Common Hindi app/item synonyms -> canonical English target names
_NOUN_ALIASES = {
    "gaana": "song",
    "gana": "song",
    "awaaz": "volume",
    "awaz": "volume",
    "aawaz": "volume",
    "aawaaz": "volume",
    "roshni": "brightness",
    "chamak": "brightness",
    "tasveer": "screenshot",
    "photo": "screenshot",
    "dastavez": "documents",
    "kaagaz": "documents",
    "hisab": "calculator",
    "ginti": "calculator",
    "browser": "edge",
    "internet": "edge",
    "file": "explorer",
    "files": "explorer",
}


def is_hinglish_stop(text: str) -> bool:
    low = _strip_fillers(text).lower().strip(" ?.!,")
    return low in HINGLISH_STOP_PHRASES


def _strip_edge_fillers(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip()).strip(" ,.!?")
    cleaned = _LEAD_FILLER_RE.sub("", cleaned).strip(" ,.!?")
    cleaned = _TAIL_FILLER_RE.sub("", cleaned).strip(" ,.!?")
    return cleaned


def _strip_fillers(text: str) -> str:
    cleaned = _FILLERS_RE.sub(" ", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,.!?")
    return cleaned


def is_hinglish_lang(language: str, hinglish_mode: bool = True) -> bool:
    low = (language or "").strip().lower()
    if low in ("hinglish", "en-in", "hi-in", "hi-en", "en_in", "hi_in"):
        return True
    return bool(hinglish_mode and low.startswith("en"))


def stt_prompt_for_language(language: str, hinglish_mode: bool = True) -> str:
    """Build a strict, anti-hallucination Gemini STT prompt supporting Hinglish/Indian English."""
    low = (language or "en-US").strip().lower()
    if low in ("hinglish", "hi-en", "en-in", "en_in") or (hinglish_mode and low.startswith("en")):
        # NOTE: never put concrete example commands in this prompt — on
        # silence/noise Gemini echoes them back as if spoken (the
        # 'Edge kholo' hallucination loop). Generic guidance only.
        return (
            "Strict Indian English and Hinglish (Hindi + English) STT. "
            "Write spoken Hindi words naturally in Roman/Latin script. "
            "Return ONLY the exact spoken words — never translate, invent, "
            "complete, or add commentary. If no clear speech is present, "
            "do not guess a command. "
            "For noise, silence, clicks, coughing, background chatter, or "
            "unclear audio return ONLY: [SILENCE]"
        )
    lang_label = "Hindi (Roman script or Devanagari)" if low.startswith("hi") else language
    return (
        f"Strict {lang_label} STT. Return ONLY the exact spoken words. "
        "For noise, silence, clicks, coughing, or unclear audio return ONLY: [SILENCE]"
    )


def brain_stt_language_code(language: str) -> str:
    """Map UI language codes (including 'hinglish') to standard STT language codes."""
    low = (language or "en-US").strip().lower()
    if low in ("hinglish", "hi-en", "en-in", "en_in"):
        return "en"
    return low.split("-")[0].split("_")[0] or "en"


def normalize_hinglish_command(text: str) -> str:
    """Normalize Hinglish / Indian English phrasing to canonical English commands.

    Preserves arbitrary dictation text inside 'write/type ... in ...' commands.
    If no Hinglish pattern matches, returns the original trimmed text unchanged.
    """
    raw = (text or "").strip()
    if not raw:
        return ""

    # Preserve dictated text inside write/type commands (strip only leading/trailing fillers!)
    edge = _strip_edge_fillers(raw)
    m_wr = re.match(
        r"^([a-zA-Z0-9 ._-]+?)\s+(?:mein|me|main|pe|par)\s+(.+?)\s+(?:likho|likh\s+do|likhdo|type\s+karo|type\s+kar\s+do|daal\s+do|paste\s+karo)$",
        edge,
        re.I,
    )
    if m_wr:
        app, content = m_wr.group(1).strip(), m_wr.group(2).strip()
        return f"write {content} in {app}"

    # e.g. "hello world likho notepad mein" OR "hello world likh do in notepad"
    m_wr2 = re.match(
        r"^(.+?)\s+(?:likho|likh\s+do|likhdo|type\s+karo)\s+(?:in\s+)?([a-zA-Z0-9 ._-]+?)(?:\s+(?:mein|me|main|pe|par))?$",
        edge,
        re.I,
    )
    if m_wr2:
        content, app = m_wr2.group(1).strip(), m_wr2.group(2).strip()
        return f"write {content} in {app}"

    # Preserve original string for exact fallback
    stripped = _strip_fillers(raw)
    if not stripped:
        return raw
    low = stripped.lower().rstrip("?.!")

    # ---------- Stop / Abort ----------
    if low in HINGLISH_STOP_PHRASES:
        return "stop"

    # ---------- Point / Show / Where is (Guide & precision UIA pointer) ----------
    # e.g. "edge kahan hai" / "calculator kidhar hai" / "chrome dikhao" / "settings batao kahan hai"
    m_where = re.match(
        r"^(.+?)\s+(?:kahan\s+hai|kaha\s+hai|kidhar\s+hai|kahan\s+par\s+hai|dikhao|dikha\s+do|dikhado|point\s+karo|batao\s+kahan\s+hai)$",
        low,
    )
    if m_where:
        target = m_where.group(1).strip()
        # Exclude "desktop dikhao" -> show desktop
        if target in ("desktop", "home"):
            return "show desktop"
        if target in ("notes", "mere notes"):
            return "show notes"
        return f"where is {target}"

    m_point = re.match(r"^(?:point\s+(?:to|at|on)|show\s+me\s+(?:the\s+)?|locate)\s+(.+)$", low)
    if m_point:
        return f"where is {m_point.group(1).strip()}"

    # ---------- Volume & Audio ----------
    if re.search(r"^(?:awaaz|awaz|aawaz|volume)\s+(?:mute|band)\s*(?:karo|kar\s+do|kardo)?$", low) or low in (
        "mute karo", "mute kar do", "chup ho jao", "silent karo", "sound band karo",
    ):
        return "mute"
    if low in ("unmute karo", "unmute kar do", "awaz chalu karo", "awaaz chalu karo", "sound chalu karo", "awaaz wapas lao"):
        return "unmute"

    m_vset = re.match(
        r"^(?:awaaz|awaz|aawaz|volume|sound)\s+(?:ko\s+)?(\d{1,3})\s*%?\s*(?:karo|kar\s+do|kardo|pe\s+rakho|set\s+karo)?$",
        low,
    )
    if m_vset:
        return f"volume {m_vset.group(1)}"

    if re.match(r"^(?:awaaz|awaz|aawaz|volume|sound)\s+(?:badhao|badha\s+do|zyada\s+karo|jyada\s+karo|tez\s+karo|up\s+karo|upar\s+karo)$", low):
        return "volume up"
    if re.match(r"^(?:awaaz|awaz|aawaz|volume|sound)\s+(?:kam\s+karo|kam\s+kar\s+do|kam\s+kardo|dheere\s+karo|slow\s+karo|neeche\s+karo|down\s+karo)$", low):
        return "volume down"

    # ---------- Media ----------
    if re.match(r"^(?:gaana|gana|music|video|song)?\s*(?:pause\s+karo|pause\s+kar\s+do|roko|rok\s+do)$", low) and low != "roko":
        return "pause"
    if re.match(r"^(?:gaana|gana|music|video|song)?\s*(?:play\s+karo|play\s+kar\s+do|chalu\s+karo|resume\s+karo|wapas\s+chalao)$", low):
        return "play"
    if low in ("agla gaana", "agla gana", "next gaana", "next gana", "gaana badlo", "gana badlo", "skip karo", "aage badhao"):
        return "next track"
    if low in ("pichla gaana", "pichla gana", "previous gaana", "peeche wala gaana", "wapas wala gaana"):
        return "previous track"

    # ---------- Brightness ----------
    if re.match(r"^(?:brightness|roshni|light)\s+(?:badhao|badha\s+do|zyada\s+karo|jyada\s+karo|tez\s+karo|up\s+karo)$", low):
        return "brightness up"
    if re.match(r"^(?:brightness|roshni|light)\s+(?:kam\s+karo|kam\s+kar\s+do|down\s+karo|dim\s+karo)$", low):
        return "brightness down"

    # ---------- System & Windows ----------
    if re.match(r"^(?:ek\s+)?screenshot\s+(?:le\s+lo|lelo|lo|khicho|kheecho|lo\s+lo|capture\s+karo)$", low):
        return "take screenshot"
    if low in ("pc lock karo", "laptop lock karo", "computer lock karo", "screen lock karo", "lock karo", "lock kar do"):
        return "lock pc"
    if low in ("minimize karo", "minimize kar do", "chhota karo", "window minimize karo", "neeche karo"):
        return "minimize window"
    if low in ("maximize karo", "maximize kar do", "bada karo", "full screen karo", "window bada karo"):
        return "maximize window"
    if low in ("downloads saaf karo", "downloads organize karo", "download saaf karo", "downloads folder saaf karo"):
        return "organize downloads"
    if low in ("battery kitni hai", "battery batao", "charge kitna hai", "system status batao"):
        return "battery status"
    if low in ("laptop slow kyun hai", "kya slow kar raha hai", "heavy apps dikhao", "ram kaun le raha hai"):
        return "what's slowing down my laptop"
    if low in ("wapas karo", "undo karo", "peeche jao", "pichla undo karo"):
        return "undo"

    # ---------- Browser / Tab / Navigation ----------
    if low in ("naya tab", "naya tab kholo", "new tab kholo", "tab kholo"):
        return "new tab"
    if low in ("tab band karo", "ye tab band karo", "is tab ko band karo", "close tab karo"):
        return "close tab"
    if low in ("tab wapas lao", "band tab kholo", "reopen tab karo"):
        return "reopen tab"
    if low in ("refresh karo", "page refresh karo", "reload karo", "dobara load karo"):
        return "reload"
    if low in ("wapas jao", "back jao", "piche jao"):
        return "go back"
    if low in ("aage jao", "forward jao"):
        return "go forward"
    if low in ("neeche scroll karo", "niche scroll karo", "thoda neeche", "scroll niche"):
        return "scroll down"
    if low in ("upar scroll karo", "thoda upar", "scroll upar"):
        return "scroll up"

    # ---------- Multi-clause Hinglish navigation & window tiling (jiwa-style instant bypass) ----------
    if re.search(r"\b(?:aadha|adha|half)\s+page\s+(?:neeche|niche|down)\b", low):
        return "scroll down"
    if re.search(r"\b(?:aadha|adha|half)\s+page\s+(?:upar|up)\b", low):
        return "scroll up"
    m_nt_site = re.match(
        r"^(?:naye|naya|nayi|new)\s+tab\s+(?:mein|me|pe|par|open\s+karo|kholo|khol\s+ke|khol\s+kar)(?:\s+(?:aur|and))?(?:\s+(?:usmein|usme|ismein|isme|in\s+that|in\s+it))?\s+(.+?)\s+(?:kholo|khol\s+do|open\s+karo|chalao)$",
        stripped,
        re.I,
    )
    if m_nt_site:
        site = m_nt_site.group(1).strip()
        if "." in site:
            u = site if site.lower().startswith(("http://", "https://")) else f"https://{site}"
            return f"open a new tab and open {u}"
        return f"search google for {site}" if " " in site else f"open https://www.{site.lower()}.com"
    m_snap_h = re.match(
        r"^(?:is|ye|yeh)\s+window\s+ko\s+(left|right|top|bottom|center)\s+(?:side\s+)?(?:mein|me|pe|par)?\s*(?:laga\s+do|snap\s+karo|kar\s+do|rakho)$",
        low,
    )
    if m_snap_h:
        return f"snap {m_snap_h.group(1)}"
    m_side = re.match(
        r"^(.+?)\s+(?:aur|and)\s+(.+?)\s+(?:ko\s+)?side\s+by\s+side\s+(?:laga\s+do|kar\s+do|rakho|tile\s+karo)$",
        low,
    )
    if m_side:
        return f"split {m_side.group(1).strip()} left and {m_side.group(2).strip()} right"

    # ---------- OCR / Translate / Search ----------
    if low in ("screen padho", "ye kya likha hai", "yeh kya likha hai", "isme kya likha hai", "screen pe kya hai", "error copy karo"):
        return "read text on screen"
    m_tr = re.match(r"^(?:isko|ye|yeh|screen\s+ko)\s+([a-zA-Z]+)\s+mein\s+(?:translate|anuvad)\s+(?:karo|kar\s+do)$", low)
    if m_tr:
        return f"translate screen to {m_tr.group(1)}"
    m_srch = re.match(
        r"^(google|youtube|yt|web)\s+(?:pe|par|mein)\s+(.+?)\s+(?:search\s+karo|dhundo|dhoondo|khojo|lagao|chalao|batao)$",
        stripped,
        re.I,
    )
    if m_srch:
        site = "youtube" if m_srch.group(1).lower() in ("youtube", "yt") else "google"
        return f"search {site} for {m_srch.group(2).strip()}"

    # ---------- Latest file ----------
    m_file = re.match(r"^(?:mera\s+|meri\s+)?(?:latest|last|nayi|naya|recent|aakhri)\s+(pdf|image|photo|png|jpg|video|doc|docx|zip|file)\s*(?:kholo|khol\s+do|dikhao|open\s+karo)?$", low)
    if m_file:
        ext = m_file.group(1)
        if ext in ("image", "photo"):
            ext = "jpg"
        return f"open latest {ext}"

    # ---------- Click / Press / Switch / Focus ----------
    m_clk = re.match(r"^(.+?)\s+(?:pe|par|ko)\s+(?:click|tap|press)\s*(?:karo|kar\s+do|kardo)?$", stripped, re.I)
    if m_clk:
        target = m_clk.group(1).strip()
        target = re.sub(r"\s+(?:button|tab|link|icon)$", "", target, flags=re.I)
        return f"click {target}"

    m_sw = re.match(r"^(.+?)\s+(?:pe|par)\s+(?:jao|switch\s+karo|aao)$", stripped, re.I)
    if m_sw:
        return f"switch to {m_sw.group(1).strip()}"

    # ---------- Open / Launch Apps ----------
    # e.g. "edge kholo", "chrome chalao", "notepad open karo", "calculator start kar do"
    m_open = re.match(
        r"^(.+?)\s+(?:kholo|khol\s+do|kholdo|open\s+karo|open\s+kar\s+do|chalao|chala\s+do|start\s+karo|launch\s+karo)$",
        stripped,
        re.I,
    )
    if m_open:
        target = m_open.group(1).strip()
        target_low = target.lower()
        # Avoid hijacking sentences like "screenshot kholo" or "naya tab kholo"
        if target_low in _NOUN_ALIASES:
            mapped = _NOUN_ALIASES[target_low]
            if mapped in ("edge", "calculator", "explorer", "documents"):
                return f"open {mapped}"
        if (
            target_low not in ("ise", "isko", "ye", "yeh", "wo")
            and " aur " not in f" {target_low} "
            and " and " not in f" {target_low} "
            and not re.search(r"\b(?:open\s+karo|kholo|khol\s+do|tab)\b", target_low)
        ):
            return f"open {target}"

    # e.g. "kholo edge", "open karo chrome"
    m_open2 = re.match(r"^(?:kholo|khol\s+do|chalao|open\s+karo)\s+(.+)$", stripped, re.I)
    if m_open2:
        return f"open {m_open2.group(1).strip()}"

    # ---------- Notes / Timers ----------
    m_tm = re.match(r"^(\d+(?:\.\d+)?)\s*(min|minute|minutes|sec|second|seconds|hr|hour|hours|ghanta|ghante)\s+(?:ka\s+)?timer\s*(?:lagao|laga\s+do|set\s+karo)?$", low)
    if m_tm:
        unit = m_tm.group(2)
        if unit.startswith("ghant"):
            unit = "hours"
        return f"set timer for {m_tm.group(1)} {unit}"

    return raw
