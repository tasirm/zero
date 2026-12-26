"""Zero-API native browser tab control in English, Hinglish & Hindi Devanagari.

Ported from jiwa/app/browser-tabs.js:
- 'close other tabs' / 'baaki tabs band karo'
- 'close tabs to the right' / 'right wale tabs band karo'
- 'close YouTube tab' / 'YouTube wala tab band karo'
- 'close 3rd tab' / 'teesra tab band karo'
- 'close last tab' / 'aakhri tab band karo'
- 'close 2 tabs' / 'do tabs band karo'
"""

from __future__ import annotations

import re
from typing import Any, Optional

_NUM_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "do": 2, "teen": 3, "chaar": 4, "char": 4, "paanch": 5,
    "दो": 2, "तीन": 3, "चार": 4, "पाँच": 5,
}
_ORDINALS = {
    "first": 1, "second": 2, "third": 3,
    "pehla": 1, "dusra": 2, "doosra": 2, "teesra": 3,
    "पहला": 1, "दूसरा": 2, "तीसरा": 3,
}


def parse_tab_command(raw_text: str) -> Optional[dict[str, str]]:
    """Parse a browser tab-close command. Returns {target, browser} or None."""
    text = (raw_text or "").strip().lower().rstrip("?.!।")
    text = text.replace("टैब्स", "tabs").replace("टैब", "tab")
    text = re.sub(r"^(?:ab|अब|bhai|please|zara)\s+", "", text)
    if not re.search(r"\btabs?\b", text):
        return None
    if text.startswith("close "):
        body = text[6:].strip()
    else:
        m_end = re.search(
            r"\s+(?:ko\s+|को\s+)?(?:(?:band|bandh|close)(?:\s+karo|\s+kar\s*(?:de|do|dena)|\s+kar)?|(?:बंद|क्लोज़?)(?:\s+करो|\s+कर\s*(?:दो|दे|दीजिए))?)$",
            text,
        )
        if not m_end:
            return None
        body = text[: m_end.start()].strip()

    body = re.sub(r"^(?:the|my)\s+", "", body)
    body = re.sub(
        r"^(?:all|sare|saare|sab|sabhi|सारे|सभी)\s+(chrome|क्रोम|edge|firefox|brave)\s+(tabs?)$",
        r"\1 all \2",
        body,
    )
    body = re.sub(r"^(?:google chrome|(?:गूगल\s*)?क्रोम)\s+", "chrome ", body)
    # Normalize "this chrome tab" / "other chrome tabs" / "all other edge tabs" -> "chrome this tab"
    body = re.sub(
        r"^(this|current|active|all\s+other|other|others|ye|yeh|is)\s+(?:google\s+|microsoft\s+)?(chrome|edge|brave|firefox|browser)\s+(?:(?:ka|ki|ke|mein|me)\s+)?(tabs?)$",
        r"\2 \1 \3",
        body,
    )
    body = re.sub(
        r"^(?:google chrome|(?:गूगल\s*)?क्रोम)\s+",
        "chrome ",
        body,
    )
    browser = ""
    m_br = re.match(r"^(?:(?:google|microsoft)\s+)?(chrome|edge|brave|firefox|browser)\s+(?:(?:ka|ki|ke|mein|me|का|की|के|में)\s+)?", body)
    if m_br:
        b = m_br.group(1)
        browser = "" if b == "browser" else b
        body = body[m_br.end():].strip()

    if re.match(r"^(?:this|current|active|ye|yeh|is|abhi wala|ye wala|yeh wala|ये|ये वाला|यह|इस|करंट)?\s*tab$", body):
        return {"target": "current", "browser": browser}
    if re.match(r"^(?:all(?:\s+(?:the|my|open))?|sab|sabhi|saare|sare|saari|sari|सारे|सभी|सब)\s+tabs?$", body):
        return {"target": "all", "browser": browser}
    if re.match(r"^(?:all\s+other|other|others|baaki(?:\s+(?:ke|sab|saare))?|baki(?:\s+(?:ke|sab|sare))?|बाकी(?:\s+(?:के|सब|सारे))?)\s+tabs?$", body):
        return {"target": "others", "browser": browser}
    m_side = re.match(r"^(?:tabs?\s+(?:to\s+(?:the\s+)?)?(left|right)|(left|right)(?:\s+side)?(?:\s+(?:ke|wale))?\s+tabs?)$", body)
    if m_side:
        return {"target": m_side.group(1) or m_side.group(2), "browser": browser}
    if re.match(r"^(?:last|aakhri|akhri|आखिरी)\s+tab$", body):
        return {"target": "last", "browser": browser}
    if re.match(r"^(?:prev|previous|pichla|pichhla|पिछला)\s+tab$", body):
        return {"target": "previous", "browser": browser}
    if re.match(r"^(?:next|agla|अगला)\s+tab$", body):
        return {"target": "next", "browser": browser}
    m_num = re.match(r"^(?:tab\s+(?:number\s+)?([1-9]\d{0,2})|([1-9]\d{0,2})(?:st|nd|rd|th)\s+tab)$", body)
    if m_num:
        return {"target": f"index:{m_num.group(1) or m_num.group(2)}", "browser": browser}
    m_ord = re.match(r"^(first|second|third|pehla|dusra|doosra|teesra|पहला|दूसरा|तीसरा)\s+tab$", body)
    if m_ord:
        return {"target": f"index:{_ORDINALS[m_ord.group(1)]}", "browser": browser}
    m_cnt = re.match(r"^([1-9]\d{0,2}|one|two|three|four|five|do|teen|chaar|char|paanch|दो|तीन|चार|पाँच)\s+tabs?$", body)
    if m_cnt:
        tok = m_cnt.group(1)
        val = int(tok) if tok.isdigit() else _NUM_WORDS[tok]
        return {"target": f"count:{val}", "browser": browser}
    m_title = re.match(r"^([\w\u0900-\u097f.\-]{2,70})(?:\s+(?:wala|वाला))?\s+tab$", body)
    if m_title and m_title.group(1) not in ("not", "mat", "other", "next", "previous", "left", "right", "all", "any", "every", "no", "मत"):
        return {"target": f"title:{m_title.group(1)}", "browser": browser}
    return None


def select_tab_targets(tabs: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    """Return ordered list of tab dicts matching query (safe reverse order for index deletion)."""
    if not tabs:
        return []
    selected_indices = [i for i, t in enumerate(tabs) if t.get("selected")]
    if len(selected_indices) != 1:
        # Allow index/last/title/all even when selection flag missing
        idx = 0
    else:
        idx = selected_indices[0]
    if query == "current":
        return [tabs[idx]]
    if query == "last":
        return [tabs[-1]]
    if query == "previous":
        return [tabs[idx - 1]] if idx > 0 else []
    if query == "next":
        return [tabs[idx + 1]] if idx + 1 < len(tabs) else []
    if query == "left":
        return list(reversed(tabs[:idx]))
    if query == "right":
        return list(reversed(tabs[idx + 1:]))
    others = list(tabs[idx + 1:]) + list(reversed(tabs[:idx]))
    if query == "others":
        return others
    if query == "all":
        return others + [tabs[idx]]
    if query.startswith("count:"):
        n = int(query.split(":", 1)[1])
        return (list(tabs[idx:]) + list(reversed(tabs[:idx])))[: min(n, len(tabs))]
    if query.startswith("index:"):
        n = int(query.split(":", 1)[1])
        return [tabs[n - 1]] if 1 <= n <= len(tabs) else []
    if query.startswith("title:"):
        needle = query[6:].strip().lower()
        return [t for t in tabs if needle in str(t.get("name") or "").lower()]
    return []


def execute_tab_close(hwnd: int, cmd: dict[str, str], drive: Any) -> tuple[bool, str]:
    """Close requested browser tab(s) using the fast C# UIA tab strip (fallback: ctrl+w for 'current')."""
    from .uia_fast import scan_browser_tabs_fast

    query = cmd.get("target", "current")
    if query == "current":
        drive.press("ctrl+w")
        return True, "Closed current tab"

    tabs = scan_browser_tabs_fast(hwnd)
    if not tabs:
        return False, "Could not read browser tab strip (bring browser to front)"
    chosen = select_tab_targets(tabs, query)
    if not chosen:
        return False, f"No matching tab for '{query}'"

    closed = 0
    for tab in chosen:
        if tab.get("close"):
            cx, cy = int(tab["close"][0]), int(tab["close"][1])
            drive.click(cx, cy)
            closed += 1
        elif tab.get("header"):
            hx, hy = int(tab["header"][0]), int(tab["header"][1])
            drive.click(hx, hy, button="middle")
            closed += 1
    if closed == 0:
        return False, "Tab close buttons were not clickable"
    return True, f"Closed {closed} tab(s) ({query})"
