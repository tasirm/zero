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
from io import BytesIO
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw

from .capture import CapturedFrame


@dataclass
class SceneElement:
    id: int
    source: str  # "uia" | "desktop" | "taskbar" | "ocr"
    role: str
    text: str
    rect: tuple[int, int, int, int]  # physical px (x1, y1, x2, y2)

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
    r"AK[Il1]A[0-9A-Z]{16})",
    re.I,
)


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
    return 0


def dedupe_elements(elements: list[SceneElement], iou_threshold: float = 0.72) -> list[SceneElement]:
    """Deduplicate overlapping boxes while keeping higher-priority sources (uia > desktop > taskbar > ocr)."""
    prio = {"uia": 4, "desktop": 3, "taskbar": 2, "ocr": 1}
    ordered = sorted(
        elements,
        key=lambda e: (prio.get(e.source, 0), 1 if e.text.strip() else 0, -e.area),
        reverse=True,
    )
    kept: list[SceneElement] = []
    for cand in ordered:
        duplicate = False
        for existing in kept:
            if box_iou(cand.rect, existing.rect) >= iou_threshold:
                if (
                    cand.text.strip().lower() == existing.text.strip().lower()
                    or prio.get(existing.source, 0) >= prio.get(cand.source, 0)
                ):
                    duplicate = True
                    break
        if not duplicate:
            kept.append(cand)
    for idx, el in enumerate(kept, 1):
        el.id = idx
    return kept


def match_elements(elements: list[SceneElement], query: str, min_score: int = 40) -> list[tuple[int, SceneElement]]:
    """Return all elements matching query, sorted best-first."""
    scored: list[tuple[int, SceneElement]] = []
    for el in elements:
        sc = score_text_match(el.text, query)
        if sc >= min_score:
            scored.append((sc, el))
    prio = {"uia": 4, "desktop": 3, "taskbar": 2, "ocr": 1}
    scored.sort(key=lambda pair: (pair[0], prio.get(pair[1].source, 0), -len(pair[1].text)), reverse=True)
    return scored


def classify_element_group(el: SceneElement) -> str:
    """Classify a SceneElement into a semantic category for screen understanding."""
    if el.source == "desktop":
        return "desktop"
    if el.source == "taskbar":
        return "taskbar"
    if el.source == "ocr":
        return "ocr"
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
    """Human-readable & VLM-friendly summary of what files, options, and controls are on screen."""
    groups: dict[str, list[str]] = {
        "files": [],
        "options": [],
        "controls": [],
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
        ("files", "Files / Folders / Drives"),
        ("options", "Tabs / Menu options"),
        ("controls", "Buttons / Inputs"),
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


def ocr_image_lines(
    image_bytes: bytes,
    timeout_s: float = 8.0,
    use_cache: bool = True,
) -> list[dict[str, Any]]:
    """Run offline Windows.Media.Ocr via persistent worker (with hash cache)."""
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
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            tmp_img = Path(f.name)
        img.save(tmp_img, format="PNG")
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


def redact_visible_secrets_from_jpeg(jpeg_bytes: bytes) -> tuple[bytes, int]:
    """Mask visible API keys/tokens detected by offline OCR before sending a screenshot to cloud AI."""
    if not jpeg_bytes:
        return jpeg_bytes, 0
    lines = ocr_image_lines(jpeg_bytes, timeout_s=5.0)
    rects: list[tuple[int, int, int, int]] = []
    for ln in lines:
        for w in ln.get("words") or []:
            wt = str(w.get("t") or "")
            if _SECRET_PATTERNS.search(wt):
                rects.append((int(w["x1"]), int(w["y1"]), int(w["x2"]), int(w["y2"])))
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
) -> list[SceneElement]:
    """Build a unified, deduplicated pixel-accurate map of all visible screen elements."""
    collected: list[SceneElement] = []
    next_id = 1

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
                )
            )
            next_id += 1

    if include_ocr and frame is not None:
        collected.extend(ocr_frame_to_elements(frame, include_words=False, start_id=next_id))

    return dedupe_elements(collected)
