"""Unified multi-layer screen perception engine for Zero Desktop AI.

Fuses:
  1. Active window UI Automation elements (content-prioritized)
  2. Visible Desktop icons (Progman / WorkerW / SysListView32)
  3. Windows taskbar buttons
  4. Offline Windows built-in OCR (Windows.Media.Ocr) word/line bounding boxes

All coordinates are normalized into exact physical desktop pixels (left, top, right, bottom).
"""

from __future__ import annotations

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

from PIL import Image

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
    # Ignore trailing drive/paren hints like "Local Disk (D:)" vs "local disk d"
    t_norm = re.sub(r"[^a-z0-9]+", " ", t).strip()
    q_norm = re.sub(r"[^a-z0-9]+", " ", q).strip()
    if t_norm == q_norm:
        return 98
    if t_norm.startswith(q_norm + " ") or t_norm.startswith(q_norm):
        return 86
    # Whole-word boundary hit
    if re.search(rf"(?:^|\s){re.escape(q_norm)}(?:\s|$)", t_norm):
        return 80
    if q_norm and q_norm in t_norm:
        # Favor tighter matches over giant container sentences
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
                # If both have the same label or existing is UIA with higher priority, skip cand
                if cand.text.strip().lower() == existing.text.strip().lower() or prio.get(existing.source, 0) >= prio.get(cand.source, 0):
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


# ---------------- Offline Windows Built-in OCR (Windows.Media.Ocr) ----------------

_OCR_CACHE_LOCK = threading.Lock()
_OCR_CACHE_HASH = ""
_OCR_CACHE_ITEMS: list[dict[str, Any]] = []

_PS_OCR_SCRIPT = r"""
param([string]$ImgPath)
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

$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($ImgPath)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) {
  Write-Output '[]'
  exit 0
}
$result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
$out = @()
foreach ($line in $result.Lines) {
  $minX = 999999; $minY = 999999; $maxX = 0; $maxY = 0
  $words = @()
  foreach ($w in $line.Words) {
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
    $out += @{ text = $line.Text; x1 = $minX; y1 = $minY; x2 = $maxX; y2 = $maxY; words = $words }
  }
}
$stream.Dispose()
ConvertTo-Json -InputObject $out -Compress -Depth 4
"""


def ocr_image_lines(
    image_bytes: bytes,
    timeout_s: float = 8.0,
    use_cache: bool = True,
) -> list[dict[str, Any]]:
    """Run offline Windows.Media.Ocr on image bytes.

    Returns list of dicts: {text, x1, y1, x2, y2, words: [{t,x1,y1,x2,y2}]}
    in image pixel coordinates.
    """
    global _OCR_CACHE_HASH, _OCR_CACHE_ITEMS
    if os.name != "nt" or not image_bytes:
        return []

    digest = hashlib.blake2b(image_bytes, digest_size=8).hexdigest()
    if use_cache:
        with _OCR_CACHE_LOCK:
            if digest == _OCR_CACHE_HASH:
                return list(_OCR_CACHE_ITEMS)

    tmp_img: Optional[Path] = None
    tmp_ps1: Optional[Path] = None
    try:
        img = Image.open(BytesIO(image_bytes)).convert("RGB")
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            tmp_img = Path(f.name)
        img.save(tmp_img, format="PNG")

        with tempfile.NamedTemporaryFile(suffix=".ps1", delete=False, mode="w", encoding="utf-8") as f:
            tmp_ps1 = Path(f.name)
            f.write(_PS_OCR_SCRIPT)

        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(tmp_ps1),
                "-ImgPath",
                str(tmp_img),
            ],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        raw = (proc.stdout or "").strip()
        if not raw or proc.returncode != 0:
            return []
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            return []
        with _OCR_CACHE_LOCK:
            _OCR_CACHE_HASH = digest
            _OCR_CACHE_ITEMS = list(data)
        return data
    except Exception:
        return []
    finally:
        for p in (tmp_img, tmp_ps1):
            if p is not None:
                try:
                    p.unlink(missing_ok=True)
                except Exception:
                    pass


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

    # 1. Active window UIA elements (content-prioritized)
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

    # 2. Visible Desktop icons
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

    # 3. Windows taskbar buttons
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

    # 4. Offline Windows OCR (for images, PDFs, canvases, terminals, remote desktops)
    if include_ocr and frame is not None:
        collected.extend(ocr_frame_to_elements(frame, include_words=False, start_id=next_id))

    return dedupe_elements(collected)
