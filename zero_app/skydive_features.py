"""Skydive / Opensky / Jiwa / DeskDive parity features (zero-API, Qt-free, unit-testable).

Includes:
- Safe exact Voice Math (English + Hinglish, zero eval())
- Quintic smooth ease-in-out cursor glide curve (jiwa/pointer-tracking.js)
- Multi-window layout tiling + Undo stack (jiwa/desktop-voice.js)
- Hinglish & English browser scroll pages + "a little more" memory (opensky CMD-5 / jiwa browser-voice.js)
- Ambient chatter / acknowledgement guard (prevents random Hinglish speech triggering clicks/cleanmgr.exe!)
- Local-only "check my computer" diagnostics (opensky PERM-6)
- Silent local screen recording helper (opensky REC-1..4: 1-15s, MP4 via FFmpeg or GIF fallback)
"""

from __future__ import annotations

import ctypes
import datetime
import math
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

# ---------------- 1. Safe Exact Voice Math (zero eval()) ----------------

_NUM_WORDS: dict[str, int] = {
    "zero": 0, "shunya": 0, "one": 1, "ek": 1, "two": 2, "do": 2, "three": 3, "teen": 3,
    "four": 4, "char": 4, "chaar": 4, "five": 5, "panch": 5, "paanch": 5, "six": 6, "chhe": 6,
    "seven": 7, "saat": 7, "eight": 8, "aath": 8, "nine": 9, "nau": 9, "ten": 10, "das": 10,
    "eleven": 11, "gyarah": 11, "twelve": 12, "barah": 12, "thirteen": 13, "terah": 13,
    "fourteen": 14, "chaudah": 14, "fifteen": 15, "pandrah": 15, "sixteen": 16, "solah": 16,
    "seventeen": 17, "satrah": 17, "eighteen": 18, "atharah": 18, "nineteen": 19, "unnis": 19,
    "twenty": 20, "bees": 20, "thirty": 30, "tees": 30, "forty": 40, "chalis": 40,
    "fifty": 50, "pachas": 50, "pachaas": 50, "sixty": 60, "seventy": 70, "sattar": 70,
    "eighty": 80, "assi": 80, "ninety": 90, "nabbe": 90,
}


def _parse_operand(text: str) -> Optional[float]:
    raw = (text or "").strip().lower()
    if not raw:
        return None
    neg = False
    if raw.startswith(("-", "minus ", "negative ")):
        neg = True
        raw = re.sub(r"^(?:-|minus\s+|negative\s+)", "", raw).strip()
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        val = float(raw)
        return -val if neg else val
    if raw in _NUM_WORDS:
        val = float(_NUM_WORDS[raw])
        return -val if neg else val
    parts = re.split(r"[\s\-]+", raw)
    if len(parts) == 2 and parts[0] in _NUM_WORDS and parts[1] in _NUM_WORDS:
        a, b = _NUM_WORDS[parts[0]], _NUM_WORDS[parts[1]]
        if a >= 20 and 1 <= b <= 9:
            return float(-(a + b) if neg else (a + b))
    m_h = re.fullmatch(r"(\w+)\s+(?:hundred|sau)(?:\s+(?:and\s+)?(.+))?", raw)
    if m_h:
        h = _parse_operand(m_h.group(1))
        tail = _parse_operand(m_h.group(2)) if m_h.group(2) else 0.0
        if h is not None and 1 <= h <= 9 and tail is not None:
            val = h * 100.0 + tail
            return -val if neg else val
    return None


def _fmt_number(v: float) -> str:
    if abs(v - round(v)) < 1e-9:
        return str(int(round(v)))
    return f"{v:.6f}".rstrip("0").rstrip(".")


def parse_voice_math(raw_text: str) -> Optional[dict[str, str]]:
    """Parse safe two-operand arithmetic in English/Hinglish. Returns {expr, result} or None."""
    text = (raw_text or "").strip().lower().rstrip("?.!।")
    if not text or len(text) > 120:
        return None
    text = re.sub(r"^(?:can\s+you\s+|could\s+you\s+|please\s+)", "", text)
    # Hinglish rules: "23 ko 7 se multiply karo", "45 aur 18 jodo", "100 me se 35 ghatao"
    m_hi = re.fullmatch(r"(.+?)\s+(?:ko\s+)?(.+?)\s+se\s+(multiply|guna|divide|bhaag)(?:\s+karo|\s+kar\s+do)?", text)
    if m_hi:
        a, b = _parse_operand(m_hi.group(1)), _parse_operand(m_hi.group(2))
        op = "*" if m_hi.group(3) in ("multiply", "guna") else "/"
        if a is not None and b is not None:
            if op == "/" and b == 0:
                return {"expr": f"{_fmt_number(a)} / 0", "result": "Cannot divide by zero"}
            res = a * b if op == "*" else a / b
            return {"expr": f"{_fmt_number(a)} {op} {_fmt_number(b)}", "result": _fmt_number(res)}
    m_hi_add = re.fullmatch(r"(.+?)\s+(?:aur|mein|me)\s+(.+?)\s+(?:ko\s+)?(?:jodo|jod\s+do)", text)
    if m_hi_add:
        a, b = _parse_operand(m_hi_add.group(1)), _parse_operand(m_hi_add.group(2))
        if a is not None and b is not None:
            return {"expr": f"{_fmt_number(a)} + {_fmt_number(b)}", "result": _fmt_number(a + b)}
    m_hi_sub = re.fullmatch(r"(.+?)\s+(?:mein\s+se|me\s+se|se)\s+(.+?)\s+(?:ko\s+)?(?:ghatao|ghata\s+do)", text)
    if m_hi_sub:
        a, b = _parse_operand(m_hi_sub.group(1)), _parse_operand(m_hi_sub.group(2))
        if a is not None and b is not None:
            return {"expr": f"{_fmt_number(a)} - {_fmt_number(b)}", "result": _fmt_number(a - b)}

    body = re.sub(r"^(?:calculate|compute|what\s+is|what's|how\s+much\s+is|solve|evaluate)\s+", "", text)
    had_prefix = body != text
    body = re.sub(r"\s+(?:kitna\s+(?:hai|hoga)|equals?)$", "", body).strip()

    # Symbolic form: only accept when prefixed OR contains +, *, ×, ÷ (avoids matching phone/date hyphens!)
    m_sym = re.fullmatch(r"(-?\d+(?:\.\d+)?)\s*([+\-*/×÷])\s*(-?\d+(?:\.\d+)?)", body)
    if m_sym and (had_prefix or m_sym.group(2) in "+*×÷/"):
        a, b = float(m_sym.group(1)), float(m_sym.group(3))
        op = {"×": "*", "÷": "/"}.get(m_sym.group(2), m_sym.group(2))
        if op == "/" and b == 0:
            return {"expr": f"{_fmt_number(a)} / 0", "result": "Cannot divide by zero"}
        val = {"+": a + b, "-": a - b, "*": a * b, "/": a / b}[op]
        return {"expr": f"{_fmt_number(a)} {op} {_fmt_number(b)}", "result": _fmt_number(val)}

    # Prefix word forms: "divide 10 by 0", "multiply 6 by 7", "add 12 and 8", "subtract 5 from 12"
    m_sub = re.fullmatch(r"subtract\s+(.+?)\s+from\s+(.+)", body)
    if m_sub:
        a, b = _parse_operand(m_sub.group(2)), _parse_operand(m_sub.group(1))
        if a is not None and b is not None:
            return {"expr": f"{_fmt_number(a)} - {_fmt_number(b)}", "result": _fmt_number(a - b)}
    m_pref = re.fullmatch(r"(divide|multiply|add)\s+(.+?)\s+(by|with|and|to)\s+(.+)", body)
    if m_pref:
        a, b = _parse_operand(m_pref.group(2)), _parse_operand(m_pref.group(4))
        verb_m = m_pref.group(1)
        if a is not None and b is not None:
            if verb_m == "divide":
                return {"expr": f"{_fmt_number(a)} / {_fmt_number(b)}", "result": "Cannot divide by zero" if b == 0 else _fmt_number(a / b)}
            if verb_m == "multiply":
                return {"expr": f"{_fmt_number(a)} * {_fmt_number(b)}", "result": _fmt_number(a * b)}
            return {"expr": f"{_fmt_number(a)} + {_fmt_number(b)}", "result": _fmt_number(a + b)}
    m_w = re.fullmatch(r"(.+?)\s+(plus|minus|times|multiplied\s+by|into|divided\s+by|divide\s+by|over)\s+(.+)", body)
    if m_w and (had_prefix or m_w.group(2) != "over"):
        a, b = _parse_operand(m_w.group(1)), _parse_operand(m_w.group(3))
        if a is not None and b is not None:
            w = m_w.group(2)
            op = "+" if w == "plus" else ("-" if w == "minus" else ("*" if w in ("times", "multiplied by", "into") else "/"))
            if op == "/" and b == 0:
                return {"expr": f"{_fmt_number(a)} / 0", "result": "Cannot divide by zero"}
            val = {"+": a + b, "-": a - b, "*": a * b, "/": a / b}[op]
            return {"expr": f"{_fmt_number(a)} {op} {_fmt_number(b)}", "result": _fmt_number(val)}
    return None


# ---------------- 2. Quintic Smooth Glide Curve (jiwa pointer-tracking.js) ----------------

def glide_points(
    start: tuple[float, float],
    end: tuple[float, float],
    slow: bool = False,
    step_ms: int = 12,
) -> list[tuple[int, int]]:
    """Generate monotonic quintic ease-in-out points (never overshoots toolbar buttons!)."""
    sx, sy = start
    ex, ey = end
    dx, dy = ex - sx, ey - sy
    dist = math.hypot(dx, dy)
    if dist < 1.0:
        return [(int(round(ex)), int(round(ey)))]
    dur_ms = min(330.0 if slow else 198.0, (68.0 if slow else 35.0) + math.sqrt(dist) * (7.0 if slow else 4.7))
    frames = max(1, min(int(math.ceil(dist)), int(round(dur_ms / max(4, step_ms)))))
    pts: list[tuple[int, int]] = []
    prev: Optional[tuple[int, int]] = None
    for i in range(1, frames + 1):
        t = i / frames
        u = t * t * t * (10.0 + t * (-15.0 + 6.0 * t))
        p = (int(round(sx + dx * u)), int(round(sy + dy * u)))
        if p != prev:
            pts.append(p)
            prev = p
    if not pts or pts[-1] != (int(round(ex)), int(round(ey))):
        pts.append((int(round(ex)), int(round(ey))))
    return pts


# ---------------- 3. Multi-Window Layout Tiling + Undo Stack ----------------

@dataclass
class SavedLayout:
    rects: list[tuple[int, tuple[int, int, int, int]]]  # (hwnd, (l, t, r, b))


class LayoutHistory:
    """Remembers previous window rects so 'undo layout' restores them instantaneously."""

    def __init__(self, cap: int = 8) -> None:
        self._stack: list[SavedLayout] = []
        self._cap = cap

    def push(self, rects: list[tuple[int, tuple[int, int, int, int]]]) -> None:
        if not rects:
            return
        self._stack.append(SavedLayout(rects=list(rects)))
        if len(self._stack) > self._cap:
            self._stack.pop(0)

    def pop(self) -> Optional[SavedLayout]:
        return self._stack.pop() if self._stack else None


def parse_layout_command(raw_text: str) -> Optional[dict[str, Any]]:
    """Parse side-by-side layout, swap, and undo layout commands (English + Hinglish)."""
    text = (raw_text or "").strip().lower().rstrip("?.!।")
    text = re.sub(r"^(?:please\s+|zara\s+|bhai\s+|can\s+you\s+)", "", text)
    if re.fullmatch(r"(?:undo|restore)\s+(?:the\s+)?(?:last\s+|previous\s+)?(?:window\s+)?layout|layout\s+undo(?:\s+karo|\s+kar\s+do)?|pichla\s+layout\s+wapas\s+lao", text):
        return {"kind": "undo"}
    if re.fullmatch(r"swap\s+(?:the\s+)?(?:windows|sides|positions|left\s+and\s+right)|dono\s+swap\s+(?:karo|kar\s+do)", text):
        return {"kind": "swap"}
    text = re.sub(r"\s+(?:laga\s*do|lagao|rakho|kar\s*do|karo)$", "", text).strip()
    m_pair = re.fullmatch(
        r"(?:(?:put|place|tile|arrange|snap|show)\s+)?(.+?)\s+(?:on\s+|to\s+)?(?:the\s+)?left(?:\s+side|\s+half)?\s+(?:and|aur|,)\s+(.+?)\s+(?:on\s+|to\s+)?(?:the\s+)?right(?:\s+side|\s+half)?",
        text,
    )
    if m_pair:
        return {"kind": "split", "left": m_pair.group(1).strip(), "right": m_pair.group(2).strip()}
    m_sbs = re.fullmatch(
        r"(?:(?:put|place|tile|arrange|show)\s+)?(.+?)\s+(?:and|aur|,)\s+(.+?)\s+(?:side[\s\-]+by[\s\-]+side|next\s+to\s+each\s+other|saath\s+saath)",
        text,
    )
    if m_sbs:
        left = re.sub(r"\s+ko$", "", m_sbs.group(1).strip())
        right = re.sub(r"\s+ko$", "", m_sbs.group(2).strip())
        if left and right:
            return {"kind": "split", "left": left, "right": right}
    return None


# ---------------- 4. Browser Voice / Scroll Pages / "A little more" (CMD-5) ----------------

_PAGE_WORDS: dict[str, float] = {
    "half": 0.5, "aadha": 0.5, "adha": 0.5,
    "a": 1.0, "one": 1.0, "ek": 1.0, "1": 1.0,
    "two": 2.0, "do": 2.0, "2": 2.0,
    "three": 3.0, "teen": 3.0, "3": 3.0,
    "four": 4.0, "char": 4.0, "chaar": 4.0, "4": 4.0,
    "five": 5.0, "panch": 5.0, "paanch": 5.0, "5": 5.0,
}


def parse_browser_voice(raw_text: str, last_scroll_dir: int = 0, last_scroll_age_s: float = 999.0) -> Optional[dict[str, Any]]:
    """Fast 0-API scroll/reload/tab-navigation commands in English & Hinglish."""
    text = (raw_text or "").strip().lower().rstrip("?.!।")
    text = re.sub(r"^(?:please\s+|zara\s+|bhai\s+|can\s+you\s+|could\s+you\s+)", "", text)
    text = re.sub(r"\s+(?:please|karo|kar\s+do|kar\s+de|kijiye)$", "", text).strip()

    # Opensky CMD-5: "a little more" remembers the last scroll direction for 15 seconds
    if text in ("a little more", "little more", "scroll more", "more", "thoda aur", "aur neeche") and last_scroll_dir and last_scroll_age_s <= 15.0:
        d = 1 if "neeche" in text else last_scroll_dir
        return {"kind": "scroll", "dy": d * -4}

    if re.fullmatch(r"(?:reload|refresh)(?:\s+(?:this|the|current))?(?:\s+(?:page|tab|website))?|(?:(?:is|this|ye)\s+)?(?:page|tab|website)\s+(?:ko\s+)?(?:reload|refresh)", text):
        return {"kind": "hotkey", "combo": "ctrl+r", "label": "Reloaded page"}
    if text in ("next tab", "agla tab", "switch tab", "switch to next tab"):
        return {"kind": "hotkey", "combo": "ctrl+tab", "label": "Next tab"}
    if text in ("previous tab", "prev tab", "pichla tab", "last visited tab"):
        return {"kind": "hotkey", "combo": "ctrl+shift+tab", "label": "Previous tab"}
    if text in ("reopen tab", "restore tab", "undo close tab"):
        return {"kind": "hotkey", "combo": "ctrl+shift+t", "label": "Reopened tab"}
    if text in ("go back", "page back", "back page", "piche jao"):
        return {"kind": "hotkey", "combo": "alt+left", "label": "Back"}
    if text in ("go forward", "page forward", "aage jao"):
        return {"kind": "hotkey", "combo": "alt+right", "label": "Forward"}
    if text in ("scroll to top", "go to top", "top of page", "upar jao"):
        return {"kind": "hotkey", "combo": "home", "label": "Top of page"}
    if text in ("scroll to bottom", "go to bottom", "bottom of page", "neeche jao"):
        return {"kind": "hotkey", "combo": "end", "label": "Bottom of page"}

    # Hinglish / English scroll pages: "scroll down 2 pages", "scroll up half a page", "thoda neeche scroll karo"
    norm = (
        text.replace("neeche", "down").replace("niche", "down")
        .replace("upar", "up").replace("oopar", "up")
        .replace("thoda sa", "small").replace("thoda", "small").replace("a little", "small")
    )
    m_pg = re.fullmatch(r"(?:scroll\s+)?(up|down)\s+(?:by\s+)?(half(?:\s+of)?(?:\s+a)?|[a-z1-5]+)\s+(?:pages?|screens?)", norm)
    if m_pg:
        sign = 1 if m_pg.group(1) == "up" else -1
        amt_tok = m_pg.group(2).split()[0]
        pages = _PAGE_WORDS.get(amt_tok)
        if pages is not None:
            return {"kind": "scroll", "dy": int(round(sign * max(2, pages * 7))), "dir": -sign}
    if re.fullmatch(r"(?:small\s+)?(?:scroll\s+)?(up|down)(?:\s+scroll)?|scroll\s+(?:page\s+)?(up|down)", norm):
        d = "up" if "up" in norm else "down"
        step = 3 if "small" in norm else 6
        return {"kind": "scroll", "dy": step if d == "up" else -step, "dir": -1 if d == "up" else 1}
    return None


# ---------------- 5. Ambient Chatter & Acknowledgement Guard ----------------

_ACKS = frozenset({
    "ok", "okay", "k", "kk", "thanks", "thank you", "thankyou", "ty", "nice", "great",
    "good", "cool", "awesome", "perfect", "got it", "understood", "fine", "alright",
    "sahi hai", "theek hai", "thik hai", "achha", "accha", "acha", "haan", "han", "ha",
    "hm", "hmm", "hmmm", "uh", "um", "shukriya", "dhanyavad", "bahut badhiya", "badhiya",
    "no problem", "never mind", "nevermind", "chhodo", "rehne do",
})

_ACTION_VERBS_RE = re.compile(
    r"\b(?:open|launch|start|run|close|exit|quit|kill|click|double|right[\s-]?click|tap|press|"
    r"type|write|enter|paste|copy|cut|select|delete|remove|send|scroll|swipe|drag|move|point|"
    r"show|find|locate|where|search|look|read|summarize|translate|explain|describe|list|"
    r"minimize|minimise|maximize|maximise|restore|snap|split|tile|swap|undo|switch|focus|"
    r"go\s+to|visit|navigate|reload|refresh|zoom|mute|unmute|volume|brightness|play|pause|"
    r"next|previous|lock|screenshot|record|save|take|calculate|compute|check|set|remind|timer|"
    r"organize|index|inspect|compose|reply|draft|fix|format|"
    # Common Hinglish action verbs
    r"kholo|khol|band|chala|chalao|likho|likh|bhejo|bhej|dhundo|dhoondo|dikhao|dikha|"
    r"roko|rok|badhao|ghatao|hatao|laga|lagao|rakho|jodo|ghatao|batao)\b",
    re.I,
)


def is_acknowledgement(raw_text: str) -> bool:
    """True for pure conversational acks ('Sahi hai.', 'Okay', 'Thanks', 'Hmm') — 0 API, no action!"""
    low = re.sub(r"[,.!?।]+$", "", (raw_text or "").strip().lower()).strip()
    return low in _ACKS


def is_likely_ambient_chatter(raw_text: str) -> bool:
    """True when speech looks like casual ambient chatter with NO desktop/assistant action verb.

    Prevents catastrophic hallucinated clicks/opens (e.g. 'Isliye aaj subah saaf kuch chahiye' -> cleanmgr.exe!).
    """
    low = re.sub(r"[,.!?।]+$", "", (raw_text or "").strip().lower()).strip()
    if not low or low in _ACKS:
        return True
    if re.search(r"[a-z0-9-]+\.(?:com|org|net|io|dev|ai|app|in|co)\b", low):
        return False
    if _ACTION_VERBS_RE.search(low):
        return False
    # Questions with explicit screen/tech intent stay allowed; casual Hinglish/banter is reply-only!
    if re.match(r"^(?:what|how|why|who|when|which)\b", low) and any(k in low for k in ("screen", "window", "error", "page", "file", "app", "this", "that", "here")):
        return False
    return True


# ---------------- 6. Local-Only Self Diagnostics ("check my computer", Opensky PERM-6) ----------------

def run_self_diagnostics() -> dict[str, Any]:
    """Strictly local readiness check — no network, no saved screenshot, no synthetic input."""
    from .uia_fast import fast_uia_backend_name, prepare_fast_uia
    from .win_platform import virtual_screen_rect

    info: dict[str, Any] = {}
    prepare_fast_uia()
    info["uia_backend"] = fast_uia_backend_name()
    vx, vy, vw, vh = virtual_screen_rect()
    info["desktop"] = f"{vw}x{vh} (origin {vx},{vy})"
    info["ffmpeg"] = bool(shutil.which("ffmpeg"))
    try:
        import mss

        mss_cls = getattr(mss, "MSS", mss.mss)
        with mss_cls() as sct:
            mon_count = max(0, len(sct.monitors) - 1)
            info["capture"] = f"ok ({mon_count} display(s))"
    except Exception as exc:
        info["capture"] = f"error ({exc})"
    try:
        import sounddevice as sd

        devs = sd.query_devices()
        mics = [d for d in devs if d.get("max_input_channels", 0) > 0]
        info["microphone"] = f"ok ({len(mics)} input(s))"
    except Exception as exc:
        info["microphone"] = f"unavailable ({exc})"
    try:
        from .screen_map import prewarm_ocr_worker

        prewarm_ocr_worker()
        info["ocr"] = "winrt-ready"
    except Exception as exc:
        info["ocr"] = f"unavailable ({exc})"
    return info


# ---------------- 7. Silent Local Screen Recording (Opensky REC-1..4: 1–15 s) ----------------

def record_screen_clip(seconds: float = 5.0, fps: int = 8) -> tuple[bool, str]:
    """Record the primary screen silently (no audio) to Videos/Zero_Recording_<ts>.mp4|.gif."""
    import mss
    from PIL import Image

    dur = max(1.0, min(15.0, float(seconds)))
    vid_dir = Path.home() / "Videos"
    vid_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    ff = shutil.which("ffmpeg")
    mss_cls = getattr(mss, "MSS", mss.mss)

    if ff:
        out_path = vid_dir / f"Zero_Recording_{ts}.mp4"
        try:
            with mss_cls() as sct:
                mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                geo = f"{mon['width']}x{mon['height']}"
                ox, oy = str(mon["left"]), str(mon["top"])
            cmd = [
                ff, "-y", "-f", "gdigrab", "-framerate", str(max(4, min(15, fps))),
                "-offset_x", ox, "-offset_y", oy, "-video_size", geo,
                "-t", str(dur), "-i", "desktop",
                "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                str(out_path),
            ]
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            r = subprocess.run(cmd, capture_output=True, timeout=dur + 10.0, creationflags=flags)
            if r.returncode == 0 and out_path.exists():
                return True, str(out_path)
        except Exception:
            pass

    # Zero-dependency PIL animated GIF fallback (works even without FFmpeg on PATH!)
    out_gif = vid_dir / f"Zero_Recording_{ts}.gif"
    frames: list[Any] = []
    interval = 1.0 / max(2, min(6, fps))
    deadline = time.monotonic() + dur
    try:
        with mss_cls() as sct:
            mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            while time.monotonic() < deadline and len(frames) < 60:
                t0 = time.monotonic()
                raw = sct.grab(mon)
                img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
                if img.width > 960:
                    nh = max(1, int(round(img.height * 960 / img.width)))
                    img = img.resize((960, nh), Image.Resampling.BILINEAR)
                frames.append(img.convert("P", palette=Image.Palette.ADAPTIVE, colors=128))
                wait_s = interval - (time.monotonic() - t0)
                if wait_s > 0:
                    time.sleep(wait_s)
        if not frames:
            return False, "No frames captured"
        frames[0].save(
            out_gif, save_all=True, append_images=frames[1:],
            duration=int(round(interval * 1000)), loop=0, optimize=False,
        )
        return True, str(out_gif)
    except Exception as exc:
        return False, f"Recording failed: {exc}"
