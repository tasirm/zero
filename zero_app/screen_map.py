"""Unified multi-layer screen perception & intelligence engine for Zero Desktop AI.

Fuses:
  1. Active window UI Automation elements (content-prioritized)
  2. Active File Explorer folder path + directory listing awareness
  3. Visible Desktop icons (Progman / WorkerW / SysListView32)
  4. Windows taskbar buttons
  5. Persistent offline Windows.Media.Ocr daemon (~8x faster than spawning PowerShell)
  6. OCR-based secret redaction (masks visible API keys before cloud upload)
  7. Semantic scene classification (Files & Folders / Options & Controls / Tabs & Menus / Text)

All coordinates are normalized into exact physical desktop pixels (left, top, right, bottom).
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from difflib import SequenceMatcher
from io import BytesIO
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw

from .capture import CapturedFrame


@dataclass
class SceneElement:
    id: int
    source: str  # "dom" | "uia" | "desktop" | "taskbar" | "ocr" | "icon"
    role: str
    text: str
    rect: tuple[int, int, int, int]  # physical px (x1, y1, x2, y2)
    confidence: float = 1.0
    selector: str = ""
    tab_url: str = ""

    @property
    def cx(self) -> int:
        return (self.rect[0] + self.rect[2]) // 2

    @property
    def cy(self) -> int:
        return (self.rect[1] + self.rect[3]) // 2

    @property
    def area(self) -> int:
        return max(0, self.rect[2] - self.rect[0]) * max(0, self.rect[3] - self.rect[1])


# Patterns matching secrets that must NEVER be uploaded to a cloud VLM in a screenshot.
# Tolerates common OCR glyph confusions (I <-> l <-> 1, hyphen <-> en-dash).
_SECRET_PATTERNS = re.compile(
    r"(?:A[Il1]za[0-9A-Za-z\-_]{24,}|"
    r"sk[\-\u2013\u2014](?:proj[\-\u2013\u2014]|or[\-\u2013\u2014]v1[\-\u2013\u2014])?[0-9A-Za-z\-_]{20,}|"
    r"nvap[il1][\-\u2013\u2014][0-9A-Za-z\-_]{20,}|"
    r"gh[pousr]_[0-9A-Za-z]{20,}|"
    r"xox[baprs][\-\u2013\u2014][0-9A-Za-z\-]{18,}|"
    r"AK[Il1]A[0-9A-Z]{16}|"
    r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{6,})",
    re.I,
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"^\+?\d[\d\-\(\)\s]{7,}\d$")
_AUTH_HDR_WORDS = {"bearer", "authorization:", "authorization", "token:"}
_SOURCE_PRIORITY = {"dom": 6, "uia": 5, "desktop": 4, "taskbar": 3, "ocr": 2, "icon": 1}


def is_luhn_valid(raw_text: str) -> bool:
    """Return True if digits extracted from raw_text form a Luhn-valid payment card number (13–19 digits)."""
    digits = [int(ch) for ch in (raw_text or "") if ch.isdigit()]
    if not (13 <= len(digits) <= 19):
        return False
    # Reject monotonous dummy strings like 0000...
    if len(set(digits)) <= 1:
        return False
    checksum = 0
    for idx, d in enumerate(reversed(digits)):
        if idx % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        checksum += d
    return (checksum % 10) == 0


def box_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ix1 = max(a[0], b[0])
    iy1 = max(a[1], b[1])
    ix2 = min(a[2], b[2])
    iy2 = min(a[3], b[3])
    iw = max(0, ix2 - ix1)
    ih = max(0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    area_a = max(1, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / float(area_a + area_b - inter)


def score_text_match(text: str, query: str) -> int:
    """Rank how strongly an element label matches the user's target query."""
    t = (text or "").strip().lower()
    q = (query or "").strip().strip('"').strip("'").rstrip("?.!").lower()
    if not t or not q:
        return 0
    if t == q:
        return 100
    t_norm = re.sub(r"[^a-z0-9]+", " ", t).strip()
    q_norm = re.sub(r"[^a-z0-9]+", " ", q).strip()
    if t_norm == q_norm:
        return 98
    if t_norm.startswith(q_norm + " ") or t_norm.startswith(q_norm):
        return 86
    if re.search(rf"(?:^|\s){re.escape(q_norm)}(?:\s|$)", t_norm):
        return 80
    if q_norm and q_norm in t_norm:
        ratio = len(q_norm) / max(1, len(t_norm))
        return int(60 + min(15, ratio * 15))
    q_tokens = [tok for tok in q_norm.split() if len(tok) >= 2]
    t_tokens = set(t_norm.split())
    if q_tokens and all(tok in t_tokens for tok in q_tokens):
        return 56
    if q_tokens:
        hits = sum(1 for tok in q_tokens if tok in t_tokens or any(tok in tt for tt in t_tokens))
        if hits >= max(1, len(q_tokens) - 1) and len(q_tokens) > 1:
            return int(40 * hits / len(q_tokens))
    # Fuzzy typo-tolerant fallback (e.g. "Downlaods" -> "Downloads", "Setings" -> "Settings")
    if len(q_norm) >= 4 and len(t_norm) <= len(q_norm) * 3:
        ratio = SequenceMatcher(None, q_norm, t_norm).ratio()
        if ratio >= 0.78:
            return int(round(36 + (ratio - 0.78) * 140))
        for word in t_norm.split():
            if len(word) >= 4:
                wr = SequenceMatcher(None, q_norm, word).ratio()
                if wr >= 0.80:
                    return int(round(36 + (wr - 0.80) * 130))
    return 0


def dedupe_elements(elements: list[SceneElement], iou_threshold: float = 0.72) -> list[SceneElement]:
    """Deduplicate overlapping boxes keeping highest-priority sources (dom > uia > desktop > taskbar > ocr > icon),
    and boost confidence when a second layer corroborates the same label."""
    ordered = sorted(
        elements,
        key=lambda e: (_SOURCE_PRIORITY.get(e.source, 0), 1 if e.text.strip() else 0, e.confidence, -e.area),
        reverse=True,
    )
    kept: list[SceneElement] = []
    for cand in ordered:
        duplicate = False
        for existing in kept:
            if box_iou(cand.rect, existing.rect) >= iou_threshold:
                c_txt = cand.text.strip().lower()
                e_txt = existing.text.strip().lower()
                if c_txt and e_txt and (c_txt == e_txt or c_txt in e_txt or e_txt in c_txt):
                    if cand.source != existing.source:
                        existing.confidence = min(1.0, round(existing.confidence + 0.08, 3))
                    duplicate = True
                    break
                if _SOURCE_PRIORITY.get(existing.source, 0) >= _SOURCE_PRIORITY.get(cand.source, 0):
                    duplicate = True
                    break
        if not duplicate:
            kept.append(cand)
    for idx, el in enumerate(kept, 1):
        el.id = idx
    return kept


def ground_query(elements: list[SceneElement], query: str, action: str = "click"):
    """Grounding v2 decision for a query: confident pick, or explicit
    ambiguity/low-confidence instead of guessing (see zero_app.grounding)."""
    from .grounding import ground

    return ground(
        [{"text": el.text, "role": el.role, "source": el.source,
          "rect": el.rect, "confidence": el.confidence} for el in elements],
        query, action=action,
    )


def match_elements(elements: list[SceneElement], query: str, min_score: int = 40) -> list[tuple[int, SceneElement]]:
    """Return all elements matching query, sorted best-first.

    Legacy text scoring stays primary; Grounding v2's synonym/Hinglish
    text score rescues labels the legacy scorer misses entirely
    (e.g. query "bhejo" -> "Send", "band karo" -> "Close").
    """
    from .grounding import text_score as _grounding_text_score

    scored: list[tuple[int, SceneElement]] = []
    for el in elements:
        sc = score_text_match(el.text, query)
        if sc < min_score:
            g = _grounding_text_score(query, el.text)
            if g >= 0.85:  # synonym-canonical / near-exact only
                sc = max(sc, int(round(g * 90)))
        if sc >= min_score:
            scored.append((sc, el))
    scored.sort(
        key=lambda pair: (pair[0], _SOURCE_PRIORITY.get(pair[1].source, 0), pair[1].confidence, -len(pair[1].text)),
        reverse=True,
    )
    return scored


_SPATIAL_RE = re.compile(
    r"^(?:the\s+|first\s+|nearest\s+)?(.+?)\s+(next\s+to|beside|to\s+the\s+right\s+of|right\s+of|to\s+the\s+left\s+of|left\s+of|below|under|underneath|above|over)\s+(?:the\s+)?(.+)$",
    re.I,
)


def resolve_spatial_query(
    elements: list[SceneElement],
    query: str,
    min_anchor_score: int = 50,
) -> Optional[tuple[int, SceneElement]]:
    """Resolve relative spatial queries like 'button next to Email' or 'first item below Downloads'."""
    m = _SPATIAL_RE.match((query or "").strip().strip('"').strip("'").rstrip("?.!"))
    if not m:
        return None
    target_desc = m.group(1).strip().lower()
    rel = re.sub(r"\s+", " ", m.group(2).strip().lower())
    anchor_desc = m.group(3).strip()

    anchors = match_elements(elements, anchor_desc, min_score=min_anchor_score)
    if not anchors:
        return None
    anchor = anchors[0][1]
    acx, acy = anchor.cx, anchor.cy

    role_hints = {
        "button": ("button", "icon_button"),
        "btn": ("button", "icon_button"),
        "input": ("input", "edit", "textarea", "textbox"),
        "box": ("input", "edit", "textarea", "textbox", "combobox"),
        "field": ("input", "edit", "textarea", "textbox"),
        "checkbox": ("checkbox", "switch"),
        "toggle": ("checkbox", "switch"),
        "link": ("link", "hyperlink"),
        "tab": ("tab", "tabitem"),
        "icon": ("icon_button", "desktop_icon", "taskbar"),
        "item": ("listitem", "treeitem", "dataitem", "desktop_icon"),
        "folder": ("listitem", "treeitem", "dataitem", "desktop_icon"),
        "file": ("listitem", "treeitem", "dataitem", "desktop_icon"),
    }
    want_roles = role_hints.get(target_desc, ())

    candidates: list[tuple[float, SceneElement]] = []
    for el in elements:
        if el is anchor or el.id == anchor.id:
            continue
        dx = el.cx - acx
        dy = el.cy - acy
        # Directional filtering
        if rel in ("right of", "to the right of") and dx <= 8:
            continue
        if rel in ("left of", "to the left of") and dx >= -8:
            continue
        if rel in ("below", "under", "underneath") and dy <= 8:
            continue
        if rel in ("above", "over") and dy >= -8:
            continue
        if rel in ("next to", "beside"):
            if abs(dy) > max(48, (anchor.rect[3] - anchor.rect[1]) * 1.8):
                continue
            dist = (dx * dx + (dy * 2.0) ** 2) ** 0.5
        elif rel in ("right of", "to the right of", "left of", "to the left of"):
            dist = (abs(dx) + abs(dy) * 2.2)
        else:
            dist = (abs(dy) + abs(dx) * 1.8)

        role_ok = True
        if want_roles:
            role_ok = (el.role or "").lower() in want_roles
        elif target_desc not in ("element", "thing", "control", "option"):
            role_ok = score_text_match(el.text, target_desc) >= 45
        if not role_ok:
            continue
        # Mild bonus for higher-precision sources
        adj_dist = dist - _SOURCE_PRIORITY.get(el.source, 0) * 6.0
        candidates.append((adj_dist, el))

    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    return (88, candidates[0][1])


def classify_element_group(el: SceneElement) -> str:
    """Classify a SceneElement into a semantic category for screen understanding."""
    if el.source == "dom":
        return "dom"
    if el.source == "desktop":
        return "desktop"
    if el.source == "taskbar":
        return "taskbar"
    if el.source == "ocr":
        return "ocr"
    if el.source == "icon":
        return "icons"
    role = (el.role or "").lower()
    if role in ("listitem", "treeitem", "dataitem"):
        return "files"
    if role in ("menuitem", "tabitem"):
        return "options"
    if role in ("button", "hyperlink", "checkbox", "radio", "combobox", "edit", "slider"):
        return "controls"
    return "other"


def format_scene_summary(
    elements: list[SceneElement],
    active_folder: str = "",
    max_per_group: int = 12,
) -> str:
    """Human-readable & VLM-friendly summary of what files, options, DOM controls, icons & text are on screen."""
    groups: dict[str, list[str]] = {
        "dom": [],
        "files": [],
        "options": [],
        "controls": [],
        "icons": [],
        "desktop": [],
        "taskbar": [],
        "ocr": [],
    }
    for el in elements:
        txt = (el.text or "").strip()
        if not txt:
            continue
        grp = classify_element_group(el)
        bucket = groups.get(grp)
        if bucket is not None and txt not in bucket and len(bucket) < max_per_group:
            bucket.append(txt[:42])

    parts: list[str] = []
    if active_folder:
        parts.append(f"Open folder: {active_folder}")
    labels = [
        ("dom", "Browser DOM controls"),
        ("files", "Files / Folders / Drives"),
        ("options", "Tabs / Menu options"),
        ("controls", "Buttons / Inputs"),
        ("icons", "Unlabeled icons"),
        ("desktop", "Desktop icons"),
        ("taskbar", "Taskbar"),
        ("ocr", "Visible text (OCR)"),
    ]
    for key, label in labels:
        if groups[key]:
            parts.append(f"{label}: " + ", ".join(groups[key]))
    if not parts:
        return "No named elements detected on screen."
    return "\n".join(parts)


def detect_explorer_folder_path(hwnd: int) -> str:
    """Read the current directory path if hwnd is a Windows File Explorer window."""
    if os.name != "nt" or not hwnd:
        return ""
    try:
        import uiautomation as auto  # type: ignore

        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            if root is None:
                return ""
            # Windows 11/10 Explorer exposes current path inside breadcrumb toolbar or Edit control named 'Address'
            queue = [(root, 0)]
            deadline = time.monotonic() + 0.45
            while queue and time.monotonic() < deadline:
                ctrl, depth = queue.pop(0)
                if depth > 9:
                    continue
                try:
                    nm = (ctrl.Name or "").strip()
                    if nm.lower().startswith("address:"):
                        candidate = nm.split(":", 1)[1].strip()
                        if candidate:
                            return candidate
                    if ctrl.ControlTypeName == "EditControl" and "address" in nm.lower():
                        vp = ctrl.GetValuePattern()
                        val = (vp.Value if vp else "").strip()
                        if val and (re.match(r"^[A-Za-z]:\\", val) or val.lower() == "this pc"):
                            return val
                except Exception:
                    pass
                try:
                    for ch in ctrl.GetChildren():
                        queue.append((ch, depth + 1))
                except Exception:
                    continue
    except Exception:
        pass
    return ""


def list_explorer_dir_entries(folder_path: str, limit: int = 40) -> list[str]:
    """Safely return sorted folder/file names inside an open Explorer directory."""
    if not folder_path or not re.match(r"^[A-Za-z]:\\", folder_path):
        return []
    p = Path(folder_path)
    if not p.exists() or not p.is_dir():
        return []
    try:
        entries = sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
        out = []
        for e in entries[:limit]:
            out.append(f"[DIR] {e.name}" if e.is_dir() else e.name)
        return out
    except Exception:
        return []


# ---------------- Persistent Offline Windows.Media.Ocr Worker ----------------

_OCR_CACHE_LOCK = threading.Lock()
_OCR_CACHE_HASH = ""
_OCR_CACHE_ITEMS: list[dict[str, Any]] = []

_PS_OCR_DAEMON_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await($WinRtTask, $ResultType) {
  $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
  $netTask = $asTask.Invoke($null, @($WinRtTask))
  $netTask.Wait(-1) | Out-Null
  return $netTask.Result
}

$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
[Console]::Out.WriteLine('__OCR_READY__')
[Console]::Out.Flush()

while ($null -ne ($line = [Console]::In.ReadLine())) {
  $path = $line.Trim()
  if ($path -eq '__QUIT__') { break }
  if (-not $path -or -not (Test-Path -LiteralPath $path) -or $null -eq $engine) {
    [Console]::Out.WriteLine('[]')
    [Console]::Out.Flush()
    continue
  }
  $stream = $null
  try {
    $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) ([Windows.Storage.StorageFile])
    $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    $out = @()
    foreach ($ln in $result.Lines) {
      $minX = 999999; $minY = 999999; $maxX = 0; $maxY = 0
      $words = @()
      foreach ($w in $ln.Words) {
        $r = $w.BoundingRect
        $x1 = [int][Math]::Round($r.X)
        $y1 = [int][Math]::Round($r.Y)
        $x2 = [int][Math]::Round($r.X + $r.Width)
        $y2 = [int][Math]::Round($r.Y + $r.Height)
        if ($x1 -lt $minX) { $minX = $x1 }
        if ($y1 -lt $minY) { $minY = $y1 }
        if ($x2 -gt $maxX) { $maxX = $x2 }
        if ($y2 -gt $maxY) { $maxY = $y2 }
        $words += @{ t = $w.Text; x1 = $x1; y1 = $y1; x2 = $x2; y2 = $y2 }
      }
      if ($maxX -gt $minX -and $maxY -gt $minY) {
        $out += @{ text = $ln.Text; x1 = $minX; y1 = $minY; x2 = $maxX; y2 = $maxY; words = $words }
      }
    }
    $json = ConvertTo-Json -InputObject $out -Compress -Depth 4
    if (-not $json) { $json = '[]' }
    [Console]::Out.WriteLine($json)
    [Console]::Out.Flush()
  } catch {
    [Console]::Out.WriteLine('[]')
    [Console]::Out.Flush()
  } finally {
    if ($null -ne $stream) { $stream.Dispose() }
  }
}
"""


class _PersistentOCRWorker:
    """Resident PowerShell WinRT OCR worker — avoids ~1s process startup per call."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._script_path: Optional[Path] = None

    def _ensure_started(self) -> bool:
        if os.name != "nt":
            return False
        if self._proc is not None and self._proc.poll() is None:
            return True
        self.stop()
        try:
            with tempfile.NamedTemporaryFile(suffix=".ps1", delete=False, mode="w", encoding="utf-8") as f:
                self._script_path = Path(f.name)
                f.write(_PS_OCR_DAEMON_SCRIPT)
            self._proc = subprocess.Popen(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(self._script_path),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            assert self._proc.stdout is not None
            ready = self._proc.stdout.readline().strip()
            if ready != "__OCR_READY__":
                self.stop()
                return False
            return True
        except Exception:
            self.stop()
            return False

    def recognize(self, png_path: Path, timeout_s: float = 6.0) -> Optional[list[dict[str, Any]]]:
        with self._lock:
            if not self._ensure_started():
                return None
            proc = self._proc
            if proc is None or proc.stdin is None or proc.stdout is None:
                return None
            result_box: list[str] = []
            err_box: list[Exception] = []

            def _io():
                try:
                    proc.stdin.write(str(png_path) + "\n")
                    proc.stdin.flush()
                    result_box.append(proc.stdout.readline())
                except Exception as exc:
                    err_box.append(exc)

            t = threading.Thread(target=_io, name="ZeroOCRIO", daemon=True)
            t.start()
            t.join(timeout=timeout_s)
            if t.is_alive() or err_box or not result_box:
                self.stop()
                return None
            raw = result_box[0].strip()
            if not raw:
                return []
            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    return [data]
                return data if isinstance(data, list) else []
            except Exception:
                return []

    def stop(self) -> None:
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            try:
                if proc.poll() is None and proc.stdin is not None:
                    proc.stdin.write("__QUIT__\n")
                    proc.stdin.flush()
                    proc.wait(timeout=0.5)
            except Exception:
                pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
        if self._script_path is not None:
            try:
                self._script_path.unlink(missing_ok=True)
            except Exception:
                pass
            self._script_path = None


_OCR_WORKER = _PersistentOCRWorker()
atexit.register(_OCR_WORKER.stop)


def shutdown_ocr_worker() -> None:
    _OCR_WORKER.stop()


def prewarm_ocr_worker() -> None:
    """Start the persistent PowerShell OCR worker in the background to eliminate ~2.5s cold spike."""
    if os.name != "nt":
        return

    def _warm():
        with _OCR_WORKER._lock:
            _OCR_WORKER._ensure_started()

    threading.Thread(target=_warm, name="ZeroOCRWarm", daemon=True).start()


def ocr_image_lines(
    image_bytes: bytes,
    timeout_s: float = 8.0,
    use_cache: bool = True,
) -> list[dict[str, Any]]:
    """Run offline Windows.Media.Ocr via persistent worker (with hash cache & fast BMP handoff)."""
    global _OCR_CACHE_HASH, _OCR_CACHE_ITEMS
    if os.name != "nt" or not image_bytes:
        return []

    digest = hashlib.blake2b(image_bytes, digest_size=8).hexdigest()
    if use_cache:
        with _OCR_CACHE_LOCK:
            if digest == _OCR_CACHE_HASH:
                return list(_OCR_CACHE_ITEMS)

    tmp_img: Optional[Path] = None
    try:
        img = Image.open(BytesIO(image_bytes)).convert("RGB")
        with tempfile.NamedTemporaryFile(suffix=".bmp", delete=False) as f:
            tmp_img = Path(f.name)
        img.save(tmp_img, format="BMP")
        data = _OCR_WORKER.recognize(tmp_img, timeout_s=timeout_s)
        if data is None:
            return []
        with _OCR_CACHE_LOCK:
            _OCR_CACHE_HASH = digest
            _OCR_CACHE_ITEMS = list(data)
        return data
    except Exception:
        return []
    finally:
        if tmp_img is not None:
            try:
                tmp_img.unlink(missing_ok=True)
            except Exception:
                pass


def find_secret_rects_in_ocr_lines(
    lines: list[dict[str, Any]],
    redact_pii: bool = False,
) -> list[tuple[int, int, int, int]]:
    """Return bounding rects of sensitive tokens (API keys, Bearer/Auth headers, JWT, Luhn CC, optional PII)."""
    rects: list[tuple[int, int, int, int]] = []
    for ln in lines:
        words = ln.get("words") or []
        prev_was_auth = False
        # Also detect multi-word Luhn credit card numbers on a line
        line_text = str(ln.get("text") or "")
        line_digits_only = re.sub(r"[\s\-]", "", line_text)
        card_groups = [m.group(0) for m in re.finditer(r"(?:\d[\s\-]?){13,19}", line_text) if is_luhn_valid(m.group(0))]
        if card_groups or (line_digits_only.isdigit() and is_luhn_valid(line_digits_only)):
            # Redact numeric words belonging to card numbers
            for w in words:
                wt = str(w.get("t") or "")
                if sum(ch.isdigit() for ch in wt) >= 4:
                    rects.append((int(w["x1"]), int(w["y1"]), int(w["x2"]), int(w["y2"])))

        for w in words:
            wt = str(w.get("t") or "").strip()
            wt_low = wt.lower()
            box = (int(w["x1"]), int(w["y1"]), int(w["x2"]), int(w["y2"]))
            if _SECRET_PATTERNS.search(wt) or is_luhn_valid(wt):
                rects.append(box)
                prev_was_auth = False
                continue
            if prev_was_auth and len(wt) >= 10:
                rects.append(box)
                prev_was_auth = False
                continue
            prev_was_auth = wt_low in _AUTH_HDR_WORDS
            if redact_pii and (_EMAIL_RE.search(wt) or _PHONE_RE.match(wt)):
                rects.append(box)
    return rects


def redact_visible_secrets_from_jpeg(jpeg_bytes: bytes, redact_pii: bool = False) -> tuple[bytes, int]:
    """Mask visible API keys, Bearer/JWT tokens, Luhn cards (and optional PII) detected by offline OCR."""
    if not jpeg_bytes:
        return jpeg_bytes, 0
    lines = ocr_image_lines(jpeg_bytes, timeout_s=5.0)
    rects = find_secret_rects_in_ocr_lines(lines, redact_pii=redact_pii)
    if not rects:
        return jpeg_bytes, 0
    try:
        img = Image.open(BytesIO(jpeg_bytes)).convert("RGB")
        draw = ImageDraw.Draw(img)
        for x1, y1, x2, y2 in rects:
            draw.rectangle([max(0, x1 - 4), max(0, y1 - 2), x2 + 4, y2 + 2], fill=(0, 0, 0))
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=80)
        return buf.getvalue(), len(rects)
    except Exception:
        return jpeg_bytes, 0


def ocr_frame_to_elements(
    frame: CapturedFrame,
    include_words: bool = False,
    start_id: int = 1,
) -> list[SceneElement]:
    """Convert Windows OCR detections on frame into physical-pixel SceneElements."""
    lines = ocr_image_lines(frame.jpeg)
    out: list[SceneElement] = []
    idx = start_id
    for item in lines:
        txt = str(item.get("text") or "").strip()
        if not txt:
            continue
        x1, y1 = frame.frame_to_screen(float(item["x1"]), float(item["y1"]))
        x2, y2 = frame.frame_to_screen(float(item["x2"]), float(item["y2"]))
        if x2 > x1 and y2 > y1:
            out.append(SceneElement(id=idx, source="ocr", role="text", text=txt, rect=(x1, y1, x2, y2)))
            idx += 1
        if include_words:
            for w in item.get("words") or []:
                wt = str(w.get("t") or "").strip()
                if len(wt) < 2:
                    continue
                wx1, wy1 = frame.frame_to_screen(float(w["x1"]), float(w["y1"]))
                wx2, wy2 = frame.frame_to_screen(float(w["x2"]), float(w["y2"]))
                if wx2 > wx1 and wy2 > wy1:
                    out.append(SceneElement(id=idx, source="ocr", role="word", text=wt, rect=(wx1, wy1, wx2, wy2)))
                    idx += 1
    return out


def build_scene_map(
    uia: Any,
    frame: Optional[CapturedFrame],
    active_hwnd: int = 0,
    include_desktop: bool = True,
    include_taskbar: bool = True,
    include_ocr: bool = False,
    include_dom: bool = True,
    cdp_port: int = 9222,
    active_exe: str = "",
    active_title: str = "",
    active_rect: Optional[tuple[int, int, int, int]] = None,
    include_icons: bool = False,
) -> list[SceneElement]:
    """Build a unified, deduplicated pixel-accurate map of DOM + UIA + Desktop + Taskbar + OCR + Icon elements."""
    collected: list[SceneElement] = []
    next_id = 1

    # 1. Browser DOM via loopback CDP (highest precision when enabled & active window is a Chromium browser)
    if include_dom and (not active_exe or "chrome" in active_exe.lower() or "edge" in active_exe.lower() or "brave" in active_exe.lower()):
        try:
            from .browser_dom import is_browser_exe, scan_active_browser_dom

            if not active_exe or is_browser_exe(active_exe):
                dom_els, _ = scan_active_browser_dom(
                    port=cdp_port,
                    win_rect=active_rect,
                    active_title=active_title,
                    start_id=next_id,
                )
                if dom_els:
                    collected.extend(dom_els)
                    next_id += len(dom_els)
        except Exception:
            pass

    if frame is not None and active_hwnd:
        ax = uia.scan_window(
            active_hwnd,
            (frame.origin_x, frame.origin_y),
            (frame.width, frame.height),
            (frame.phys_width, frame.phys_height),
            0,
        )
        for el in ax.get("elements") or []:
            entry = uia.get_element(int(el["n"]))
            if entry is None:
                continue
            title = (el.get("title") or entry.name or "").strip()
            collected.append(
                SceneElement(
                    id=next_id,
                    source="uia",
                    role=str(el.get("role") or entry.role),
                    text=title,
                    rect=entry.rect,
                    confidence=0.95 if title else 0.72,
                )
            )
            next_id += 1

    if include_desktop and hasattr(uia, "scan_desktop_icons"):
        for icon in uia.scan_desktop_icons():
            collected.append(
                SceneElement(
                    id=next_id,
                    source="desktop",
                    role="desktop_icon",
                    text=str(icon.get("name") or ""),
                    rect=tuple(icon["rect"]),
                    confidence=0.94,
                )
            )
            next_id += 1

    if include_taskbar and hasattr(uia, "scan_taskbar_targets"):
        for tb in uia.scan_taskbar_targets():
            collected.append(
                SceneElement(
                    id=next_id,
                    source="taskbar",
                    role="taskbar",
                    text=str(tb.get("name") or ""),
                    rect=tuple(tb["rect"]),
                    confidence=0.94,
                )
            )
            next_id += 1

    if include_ocr and frame is not None:
        ocr_els = ocr_frame_to_elements(frame, include_words=False, start_id=next_id)
        for o in ocr_els:
            o.confidence = 0.80
        collected.extend(ocr_els)
        next_id += len(ocr_els)

    if include_icons and frame is not None:
        try:
            from .icon_matcher import detect_unlabeled_icon_candidates

            existing_rects = [e.rect for e in collected]
            icon_els = detect_unlabeled_icon_candidates(frame, existing_rects, start_id=next_id)
            collected.extend(icon_els)
        except Exception:
            pass

    return dedupe_elements(collected)
