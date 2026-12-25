"""Standalone native AI engine for Zero Desktop AI.

Directly connects to Google Gemini, NVIDIA Nemotron (NIM), OpenRouter, Ollama,
or Offline Demo mode — with:
- Set-of-Mark (#N) visual bounding boxes + 0..1000 ruler grid annotations
- 2-pass 3x zoom-crop pixel-level refinement for unlabeled coordinate targets
- Exact physical pixel telemetry (sx, sy, source) on every executed pointer action
- Encrypted multi-key pool rotation and HTTP 429 cooldown failover
"""

from __future__ import annotations

import base64
import json
import queue
import re
import threading
import time
import uuid
from typing import Any, Callable, Optional

import httpx

from .capture import CapturedFrame, ScreenCapturer
from .command_exec import CommandExecutor, parse_command_line
from .config import AppConfig, NVIDIA_NIM_BASE_URL, load_app_notes, split_provider
from .credentials import get_key, get_keys, key_pool, scrub_secret
from .uia_backend import UIABackend
from .visual_grounding import (
    annotate_frame_for_vlm,
    crop_norm_to_frame,
    make_zoom_crop,
    norm_to_frame,
)
from .win_platform import frontmost_window

_MAX_STEPS = 6
_SENSITIVE_ACTION_RE = re.compile(
    r"\b(delete|remove|format|shutdown|restart|pay|purchase|send email|submit order|rm -rf)\b",
    re.I,
)

_SYSTEM_PROMPT = """You are Zero, a pixel-accurate Windows desktop automation agent.
The screenshot you receive is annotated with:
1. A 0..1000 normalized ruler grid along the edges (X=0..1000 left→right, Y=0..1000 top→bottom).
2. Numbered Set-of-Mark boxes (#1, #2, ...) around interactive UI elements listed in UI_ELEMENTS.

Respond with STRICT JSON ONLY (no markdown, no explanation outside JSON):
{
  "say": "Optional short reply to the user (empty string if silent)",
  "coord_space": "norm1000",
  "commands": ["line1", "line2"],
  "done": true
}

Allowed command lines:
- click #N / double #N / type #N "text"   (ALWAYS PREFER #N when a matching labeled box exists — 0 px error!)
- click <nx> <ny> [left|right|middle] [x2]   (normalized 0..1000 coords read from the ruler grid)
- double <nx> <ny>   (use for opening desktop icons or File Explorer drives/folders!)
- move <nx> <ny>
- scroll <nx> <ny> <dx> <dy>
- drag <nx1> <ny1> <nx2> <ny2>
- type "text to type"
- press <combo>   (e.g. ctrl+l, enter, esc, alt+tab)
- open <app or D:\\ or folder>   (for drives ALWAYS use open D:\\ or double #N, NEVER Disk Cleanup!)
- point <nx> <ny> [label]
- highlight <nx> <ny> <nw> <nh> [label]
- circle <nx> <ny> <nr> [label]
- arrow <nx1> <ny1> <nx2> <ny2> [label]
- answer <short text>
- wait <ms>
- done

Rules:
1. STRONGLY prefer #N element IDs from UI_ELEMENTS / Set-of-Mark boxes over raw coordinates.
2. When no #N box matches, read coordinates carefully from the 0..1000 ruler grid and set "coord_space": "norm1000".
3. In "guide" mode, NEVER emit click/double/type/press/drag/scroll — only point, highlight, circle, arrow, answer, or say.
4. Prefer 1-2 precise commands per step. Set "done": true once the goal is completed or answered.
5. Keep "say" short and helpful. Never reveal API keys or secrets.
"""

_ZOOM_REFINE_PROMPT = """You are refining a pointer click to exact pixel precision.
This is a 3x zoomed crop around the user's target with a local 0..1000 ruler grid (0=left/top, 1000=right/bottom).
The amber ring marks the first-pass guess.
Find the EXACT VISUAL CENTER of the target described below.
Respond with STRICT JSON ONLY:
{"nx": 500, "ny": 500}
"""


def parse_agent_reply(raw_text: str) -> dict[str, Any]:
    """Parse strict JSON (or fenced JSON) from a model reply safely."""
    text = (raw_text or "").strip()
    if not text:
        return {"say": "", "coord_space": "norm1000", "commands": [], "done": True}

    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S).strip()
    match = re.search(r"\{.*\}", cleaned, flags=re.S)
    candidate = match.group(0) if match else cleaned
    try:
        obj = json.loads(candidate)
    except Exception:
        return {"say": text[:280], "coord_space": "norm1000", "commands": [], "done": True}

    if not isinstance(obj, dict):
        return {"say": str(obj)[:280], "coord_space": "norm1000", "commands": [], "done": True}

    cmds_raw = obj.get("commands") or []
    if isinstance(cmds_raw, str):
        cmds_raw = [cmds_raw]
    commands = [str(c).strip() for c in cmds_raw if str(c).strip()][:5]
    coord_space = str(obj.get("coord_space") or "norm1000").strip().lower()
    if coord_space not in ("norm1000", "frame"):
        coord_space = "norm1000"
    return {
        "say": str(obj.get("say") or "").strip()[:400],
        "coord_space": coord_space,
        "commands": commands,
        "done": bool(obj.get("done", True)),
    }


def _demo_reply(goal: str, frame: Optional[CapturedFrame], mode: str) -> dict[str, Any]:
    """Scripted offline response for fake:demo mode (zero network calls)."""
    low = (goal or "").strip().lower()
    cx, cy = 500, 500

    if "scroll down" in low:
        return {"say": "Scrolling down.", "coord_space": "norm1000", "commands": [f"scroll {cx} {cy} 0 -5"], "done": True}
    if "scroll up" in low:
        return {"say": "Scrolling up.", "coord_space": "norm1000", "commands": [f"scroll {cx} {cy} 0 5"], "done": True}
    if "click" in low:
        if mode == "guide":
            return {"say": "Pointing at the center of the screen.", "coord_space": "norm1000", "commands": [f"point {cx} {cy} target"], "done": True}
        return {"say": "Previewing click.", "coord_space": "norm1000", "commands": [f"click {cx} {cy}"], "done": True}
    if "explain" in low or mode == "guide":
        return {"say": "Offline demo mode is active. Add a free API key in Settings for live vision.", "coord_space": "norm1000", "commands": ["answer Demo mode active"], "done": True}
    return {"say": f"Demo mode received: {goal[:80]}", "coord_space": "norm1000", "commands": ["done"], "done": True}


def _extract_gemini_text(payload: dict[str, Any]) -> str:
    cands = payload.get("candidates") or []
    if not cands:
        return ""
    parts = ((cands[0].get("content") or {}).get("parts")) or []
    return "\n".join(str(p.get("text", "")) for p in parts if p.get("text")).strip()


def _extract_openai_text(payload: dict[str, Any]) -> str:
    choices = payload.get("choices") or []
    if not choices:
        return ""
    msg = choices[0].get("message") or {}
    content = msg.get("content", "")
    if isinstance(content, list):
        return "\n".join(str(item.get("text", "")) for item in content if isinstance(item, dict)).strip()
    return str(content or "").strip()


def _convert_command_coords(
    line: str,
    coord_space: str,
    frame: Optional[CapturedFrame],
) -> tuple[str, Optional[tuple[float, float]], list[str]]:
    """Convert normalized [0..1000] command args to exact frame pixel coords.

    Returns (rewritten_line, first_frame_point_or_None, tail_args).
    """
    verb, args = parse_command_line(line)
    if not frame or not args or args[0].startswith("#"):
        return line, None, args
    if coord_space != "norm1000":
        if verb in ("click", "double", "move", "point", "scroll") and len(args) >= 2:
            try:
                return line, (float(args[0]), float(args[1])), args[2:]
            except ValueError:
                return line, None, args
        return line, None, args

    fw, fh = frame.width, frame.height
    try:
        if verb in ("click", "double", "move") and len(args) >= 2:
            fx, fy = norm_to_frame(float(args[0]), float(args[1]), fw, fh)
            tail = args[2:]
            return " ".join([verb, str(int(round(fx))), str(int(round(fy))), *tail]), (fx, fy), tail
        if verb == "point" and len(args) >= 2:
            fx, fy = norm_to_frame(float(args[0]), float(args[1]), fw, fh)
            tail = args[2:]
            return " ".join([verb, str(int(round(fx))), str(int(round(fy))), *tail]), (fx, fy), tail
        if verb == "scroll" and len(args) >= 4:
            fx, fy = norm_to_frame(float(args[0]), float(args[1]), fw, fh)
            return " ".join([verb, str(int(round(fx))), str(int(round(fy))), args[2], args[3]]), (fx, fy), args[2:]
        if verb in ("drag", "arrow", "line") and len(args) >= 4:
            x1, y1 = norm_to_frame(float(args[0]), float(args[1]), fw, fh)
            x2, y2 = norm_to_frame(float(args[2]), float(args[3]), fw, fh)
            tail = args[4:]
            return " ".join([verb, str(int(round(x1))), str(int(round(y1))), str(int(round(x2))), str(int(round(y2))), *tail]), (x1, y1), tail
        if verb in ("box", "highlight", "ellipse") and len(args) >= 4:
            x1, y1 = norm_to_frame(float(args[0]), float(args[1]), fw, fh)
            bw = float(args[2]) * max(1, fw - 1) / 1000.0
            bh = float(args[3]) * max(1, fh - 1) / 1000.0
            tail = args[4:]
            return " ".join([verb, str(int(round(x1))), str(int(round(y1))), str(int(round(bw))), str(int(round(bh))), *tail]), (x1, y1), tail
        if verb == "circle" and len(args) >= 3:
            cx, cy = norm_to_frame(float(args[0]), float(args[1]), fw, fh)
            r = float(args[2]) * max(1, min(fw, fh) - 1) / 1000.0
            tail = args[3:]
            return " ".join([verb, str(int(round(cx))), str(int(round(cy))), str(int(round(r))), *tail]), (cx, cy), tail
    except ValueError:
        pass
    return line, None, args


class ZeroEngine:
    """Native standalone multi-provider vision agent engine with pixel-level grounding."""

    def __init__(
        self,
        cfg_getter: Callable[[], AppConfig],
        capturer: ScreenCapturer,
        uia: UIABackend,
        executor: CommandExecutor,
        on_event: Callable[[dict[str, Any]], None],
    ) -> None:
        self.cfg_getter = cfg_getter
        self.capturer = capturer
        self.uia = uia
        self.executor = executor
        self.on_event = on_event

        self._http = httpx.Client(
            timeout=25.0,
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=6, keepalive_expiry=120.0),
        )
        self._running = False
        self._stop_requested = False
        self._active_provider = ""
        self._task_queue: queue.Queue[Optional[str]] = queue.Queue()
        self._worker: Optional[threading.Thread] = None
        self._confirm_lock = threading.Lock()
        self._pending_confirms: dict[str, tuple[threading.Event, list[bool]]] = {}
        self._seq = 0

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def connected(self) -> bool:
        return self._running

    @property
    def active_provider(self) -> str:
        return self._active_provider

    def start(self, cfg: AppConfig, provider_override: str | None = None) -> tuple[bool, str]:
        ok_free, reason = cfg.validate_strict_free()
        if not ok_free:
            return False, reason

        chosen = provider_override or cfg.provider
        vendor, _ = split_provider(chosen)
        if vendor not in ("fake", "ollama", "lmstudio", "vllm", "local") and not get_key(vendor, mode=cfg.key_rotation_mode):
            note = f"Zero engine ready (no {vendor} API key set — zero-API mode active)"
        else:
            note = f"Zero native engine ready ({chosen})"

        self._active_provider = chosen
        self._stop_requested = False
        self._running = True
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._worker_loop, name="ZeroEngine", daemon=True)
            self._worker.start()

        self.on_event({"type": "session.created", "data": {"provider": chosen, "mode": cfg.mode}})
        return True, note

    def stop(self) -> None:
        self._running = False
        self._stop_requested = True
        self._release_confirms(False)
        try:
            self._task_queue.put_nowait(None)
        except Exception:
            pass
        if self._worker is not None and self._worker.is_alive():
            self._worker.join(timeout=1.5)
        self._worker = None

    def send_task(self, text: str) -> None:
        clean = (text or "").strip()
        if not clean or not self._running:
            return
        self._stop_requested = False
        self._task_queue.put(clean)

    def send_confirm_reply(self, confirm_id: str, approved: bool) -> None:
        with self._confirm_lock:
            entry = self._pending_confirms.get(confirm_id)
            if entry:
                ev, box = entry
                box.append(bool(approved))
                ev.set()

    def send_escape_stop(self) -> None:
        self._stop_requested = True
        self._release_confirms(False)
        self.on_event({"type": "computer.label.updated", "data": {"label": "Paused"}})

    def send_takeover(self) -> None:
        self._stop_requested = True
        self._release_confirms(False)
        self.on_event({"type": "computer.label.updated", "data": {"label": "Paused"}})

    def send_task_action(self, action: str, task_id: int) -> None:
        if action in ("dismiss", "finish"):
            self.on_event({"type": "task.updated", "data": {"task_id": int(task_id), "state": "done"}})

    def _release_confirms(self, approved: bool) -> None:
        with self._confirm_lock:
            for ev, box in list(self._pending_confirms.values()):
                if not box:
                    box.append(approved)
                ev.set()
            self._pending_confirms.clear()

    def _request_confirm(self, summary: str, timeout_s: int) -> bool:
        cid = "cfm_" + uuid.uuid4().hex[:12]
        ev = threading.Event()
        box: list[bool] = []
        with self._confirm_lock:
            self._pending_confirms[cid] = (ev, box)
        self.on_event({
            "type": "confirm.request",
            "data": {"confirm_id": cid, "summary": summary, "countdown_s": timeout_s},
        })
        ev.wait(timeout=max(5, timeout_s))
        with self._confirm_lock:
            self._pending_confirms.pop(cid, None)
        return bool(box and box[0])

    def _worker_loop(self) -> None:
        while self._running:
            try:
                task = self._task_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if task is None:
                break
            try:
                self._run_task(task)
            except Exception as exc:
                self.on_event({"type": "error", "data": {"message": scrub_secret(str(exc))}})
                self.on_event({"type": "computer.label.updated", "data": {"label": "Listening"}})

    def _build_prompt(
        self,
        goal: str,
        mode: str,
        frame: Optional[CapturedFrame],
        elements: list[dict[str, Any]],
        history: list[str],
        cfg: AppConfig,
    ) -> str:
        fg = frontmost_window()
        fw = frame.width if frame else 0
        fh = frame.height if frame else 0
        lines = [
            f"USER GOAL: {goal}",
            f"MODE: {mode}",
            f"FRAME_SIZE: [{fw}, {fh}] (use coord_space='norm1000' matching the 0..1000 border ruler, OR prefer #N!)",
            f"ACTIVE_WINDOW: {(fg.exe + ' — ' + fg.title[:60]) if fg else 'unknown'}",
        ]
        if cfg.app_notes_enabled and cfg.target_app:
            notes = load_app_notes().get(cfg.target_app) or []
            if notes:
                lines.append("APP_NOTES: " + " | ".join(notes[:5]))
        if elements:
            compact = []
            for el in elements[:95]:
                nx = int(round(el["x"] * 1000.0 / max(1, fw)))
                ny = int(round(el["y"] * 1000.0 / max(1, fh)))
                nw = int(round(el["w"] * 1000.0 / max(1, fw)))
                nh = int(round(el["h"] * 1000.0 / max(1, fh)))
                title = (el.get("title") or "").strip()[:52]
                compact.append(f'#{el["n"]} {el.get("role", "")} "{title}" norm[{nx},{ny},{nw},{nh}]')
            lines.append("UI_ELEMENTS (content-prioritized #N boxes on screenshot):\n" + "\n".join(compact))
        if history:
            lines.append("PREVIOUS_ACTIONS:\n" + "\n".join(history[-6:]))
        return "\n\n".join(lines)

    def _call_vision_raw(
        self,
        provider_spec: str,
        system_prompt: str,
        user_prompt: str,
        img_jpeg: bytes,
        cfg: AppConfig,
        max_tokens: int = 512,
    ) -> tuple[str, str]:
        vendor, model = split_provider(provider_spec)
        img_b64 = base64.b64encode(img_jpeg).decode("ascii") if img_jpeg else ""

        if vendor == "ollama":
            url = "http://127.0.0.1:11434/api/chat"
            user_msg: dict[str, Any] = {"role": "user", "content": user_prompt}
            if img_b64:
                user_msg["images"] = [img_b64]
            try:
                r = self._http.post(
                    url,
                    json={
                        "model": model or "qwen2.5vl:7b",
                        "stream": False,
                        "format": "json",
                        "messages": [{"role": "system", "content": system_prompt}, user_msg],
                    },
                    timeout=60.0,
                )
                if r.status_code != 200:
                    return "", f"Ollama HTTP {r.status_code}: {r.text[:160]}"
                return ((r.json().get("message") or {}).get("content")) or "", ""
            except Exception as exc:
                return "", scrub_secret(f"Ollama error: {exc}")

        if vendor == "gemini":
            model_name = model or "gemini-3.5-flash-lite"
            keys = get_keys("gemini", mode=cfg.key_rotation_mode)
            if not keys:
                return "", "No Gemini API key configured. Add one in Settings → API Keys."
            parts: list[dict[str, Any]] = [{"text": system_prompt + "\n\n" + user_prompt}]
            if img_b64:
                parts.append({"inline_data": {"mime_type": "image/jpeg", "data": img_b64}})
            last_err = ""
            for key_id, _, secret in keys:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
                try:
                    r = self._http.post(
                        url,
                        params={"key": secret},
                        json={
                            "contents": [{"parts": parts}],
                            "generationConfig": {
                                "temperature": 0.1,
                                "maxOutputTokens": max_tokens,
                                "responseMimeType": "application/json",
                            },
                        },
                        timeout=25.0,
                    )
                    if r.status_code == 200:
                        if key_id != "env":
                            key_pool.record_success("gemini", key_id)
                        return _extract_gemini_text(r.json()), ""
                    if r.status_code == 429:
                        if key_id != "env":
                            key_pool.record_rate_limit("gemini", key_id, cooldown_s=90)
                        last_err = "HTTP 429 rate limit on Gemini key"
                        continue
                    if r.status_code in (401, 403):
                        if key_id != "env":
                            key_pool.record_invalid("gemini", key_id)
                        last_err = f"HTTP {r.status_code} invalid Gemini key"
                        continue
                    last_err = f"Gemini HTTP {r.status_code}: {r.text[:160]}"
                except Exception as exc:
                    last_err = scrub_secret(f"Gemini error: {exc}")
            return "", last_err or "All Gemini keys failed"

        if vendor in ("nvidia", "openrouter", "openai", "deepseek"):
            base_map = {
                "nvidia": NVIDIA_NIM_BASE_URL,
                "openrouter": "https://openrouter.ai/api/v1",
                "openai": "https://api.openai.com/v1",
                "deepseek": "https://api.deepseek.com/v1",
            }
            keys = get_keys(vendor, mode=cfg.key_rotation_mode)
            if not keys:
                return "", f"No {vendor} API key configured. Add one in Settings → API Keys."
            content: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
            if img_b64:
                content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}})
            url = f"{base_map[vendor]}/chat/completions"
            last_err = ""
            for key_id, _, secret in keys:
                headers = {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}
                if vendor == "openrouter":
                    headers["HTTP-Referer"] = "https://askzero.vercel.app"
                    headers["X-Title"] = "Zero Desktop AI"
                try:
                    r = self._http.post(
                        url,
                        headers=headers,
                        json={
                            "model": model,
                            "temperature": 0.1,
                            "max_tokens": max_tokens,
                            "messages": [
                                {"role": "system", "content": system_prompt},
                                {"role": "user", "content": content},
                            ],
                        },
                        timeout=28.0,
                    )
                    if r.status_code == 200:
                        if key_id != "env":
                            key_pool.record_success(vendor, key_id)
                        return _extract_openai_text(r.json()), ""
                    if r.status_code == 429:
                        if key_id != "env":
                            key_pool.record_rate_limit(vendor, key_id, cooldown_s=90)
                        last_err = f"HTTP 429 rate limit on {vendor} key"
                        continue
                    if r.status_code in (401, 403):
                        if key_id != "env":
                            key_pool.record_invalid(vendor, key_id)
                        last_err = f"HTTP {r.status_code} invalid {vendor} key"
                        continue
                    last_err = f"{vendor} HTTP {r.status_code}: {r.text[:160]}"
                except Exception as exc:
                    last_err = scrub_secret(f"{vendor} error: {exc}")
            return "", last_err or f"All {vendor} keys failed"

        return "", f"Unsupported provider: {provider_spec}"

    def _call_model(
        self,
        provider_spec: str,
        prompt: str,
        frame: Optional[CapturedFrame],
        annotated_jpeg: bytes,
        cfg: AppConfig,
        goal: str,
        mode: str,
    ) -> tuple[dict[str, Any], str]:
        vendor, _ = split_provider(provider_spec)
        if vendor == "fake":
            return _demo_reply(goal, frame, mode), ""
        raw, err = self._call_vision_raw(provider_spec, _SYSTEM_PROMPT, prompt, annotated_jpeg, cfg, max_tokens=512)
        if err:
            return {}, err
        return parse_agent_reply(raw), ""

    def _refine_with_zoom(
        self,
        provider_spec: str,
        frame: CapturedFrame,
        goal: str,
        fx: float,
        fy: float,
        cfg: AppConfig,
    ) -> Optional[tuple[float, float]]:
        """2-pass 3x zoom crop to snap an unlabeled coordinate click to exact pixel center."""
        vendor, _ = split_provider(provider_spec)
        if vendor in ("fake", "ollama"):
            return None
        try:
            crop_jpeg, crop_box = make_zoom_crop(frame, fx, fy, radius_px=115, scale=3)
            raw, err = self._call_vision_raw(
                provider_spec,
                _ZOOM_REFINE_PROMPT,
                f"TARGET: {goal}",
                crop_jpeg,
                cfg,
                max_tokens=96,
            )
            if err or not raw:
                return None
            match = re.search(r"\{.*\}", raw, flags=re.S)
            if not match:
                return None
            data = json.loads(match.group(0))
            nx = float(data.get("nx"))
            ny = float(data.get("ny"))
            if 0.0 <= nx <= 1000.0 and 0.0 <= ny <= 1000.0:
                return crop_norm_to_frame(nx, ny, crop_box, frame.width, frame.height)
        except Exception:
            return None
        return None

    def _run_task(self, goal: str) -> None:
        cfg = self.cfg_getter()
        mode = cfg.mode if cfg.mode in ("dry-run", "background", "drive", "guide") else "dry-run"
        if mode == "drive" and not cfg.allow_drive_mode:
            mode = "dry-run"

        history: list[str] = []
        started_t = time.monotonic()

        self.on_event({"type": "computer.label.updated", "data": {"label": "Thinking"}})

        for step in range(_MAX_STEPS):
            if self._stop_requested or not self._running:
                self.on_event({"type": "computer.label.updated", "data": {"label": "Paused"}})
                return

            max_w = 0 if cfg.native_frame_capture else cfg.frame_max_width
            frame = self.capturer.grab(
                cfg.capture_scope if cfg.target_app else "screen",
                cfg.target_app,
                max_w,
                cfg.jpeg_quality,
                cfg.blackout_password_managers,
                force_send=(step == 0),
            )
            if frame is not None and frame.blacked_out_count > 0:
                self.on_event({"type": "privacy.blackout", "count": frame.blacked_out_count})

            elements: list[dict[str, Any]] = []
            fg_now = frontmost_window()
            ax_hwnd = (
                (frame.target_hwnd if frame else 0)
                or (fg_now.hwnd if fg_now and fg_now.hwnd else 0)
                or getattr(self.executor, "last_user_hwnd", 0)
            )
            if frame is not None and ax_hwnd:
                self._seq += 1
                ax = self.uia.scan_window(
                    ax_hwnd,
                    (frame.origin_x, frame.origin_y),
                    (frame.width, frame.height),
                    (frame.phys_width, frame.phys_height),
                    self._seq,
                )
                elements = list(ax.get("elements") or [])

            # When UIA finds very few named controls (PDFs, images, terminals, canvas apps),
            # enrich the prompt with offline Windows OCR text bounding boxes!
            ocr_note = ""
            named_count = sum(1 for e in elements if (e.get("title") or "").strip())
            if frame is not None and named_count < 15:
                try:
                    from .screen_map import ocr_frame_to_elements

                    ocr_els = ocr_frame_to_elements(frame, include_words=False)
                    if ocr_els:
                        lines_txt = []
                        for o in ocr_els[:40]:
                            onx = int(round((o.rect[0] - frame.origin_x) * 1000.0 / max(1, frame.phys_width)))
                            ony = int(round((o.rect[1] - frame.origin_y) * 1000.0 / max(1, frame.phys_height)))
                            onw = int(round((o.rect[2] - o.rect[0]) * 1000.0 / max(1, frame.phys_width)))
                            onh = int(round((o.rect[3] - o.rect[1]) * 1000.0 / max(1, frame.phys_height)))
                            lines_txt.append(f'"{o.text[:48]}" norm[{onx},{ony},{onw},{onh}]')
                        ocr_note = "\n\nVISIBLE_OCR_TEXT (exact boxes from offline Windows OCR):\n" + "\n".join(lines_txt)
                except Exception:
                    ocr_note = ""

            annotated_jpeg = frame.jpeg if frame is not None else b""
            if frame is not None:
                try:
                    annotated_jpeg = annotate_frame_for_vlm(frame, elements, draw_som=True, draw_grid=True)
                except Exception:
                    annotated_jpeg = frame.jpeg

            prompt = self._build_prompt(goal, mode, frame, elements, history, cfg) + ocr_note
            provider = self._active_provider or cfg.provider
            plan, err = self._call_model(provider, prompt, frame, annotated_jpeg, cfg, goal, mode)
            if err:
                self.on_event({"type": "error", "data": {"message": err}})
                self.on_event({"type": "computer.label.updated", "data": {"label": "Listening"}})
                return

            say_text = plan.get("say", "")
            coord_space = plan.get("coord_space", "norm1000")
            commands = plan.get("commands") or []
            if say_text:
                self.on_event({"type": "say", "data": {"text": say_text}})

            if not commands:
                break

            self.on_event({"type": "computer.label.updated", "data": {"label": "Working"}})

            for raw_line in commands:
                if self._stop_requested or not self._running:
                    self.on_event({"type": "computer.label.updated", "data": {"label": "Paused"}})
                    return

                line, first_pt, tail = _convert_command_coords(raw_line, coord_space, frame)
                verb, args = parse_command_line(line)
                source = "cmd"
                if args and args[0].startswith("#"):
                    source = f"UIA {args[0]}"
                elif first_pt is not None and frame is not None:
                    source = "norm-grid" if coord_space == "norm1000" else "px-grid"
                    # 2-pass 3x zoom-crop pixel refinement for coordinate clicks/doubles/moves
                    if verb in ("click", "double", "move") and mode != "guide":
                        refined = self._refine_with_zoom(provider, frame, goal, first_pt[0], first_pt[1], cfg)
                        if refined is not None:
                            rfx, rfy = refined
                            line = " ".join([verb, str(int(round(rfx))), str(int(round(rfy))), *tail])
                            source = "zoom-3x"

                if cfg.confirmations and not cfg.autonomous_mode and _SENSITIVE_ACTION_RE.search(line):
                    self.on_event({"type": "computer.label.updated", "data": {"label": "Waiting for you"}})
                    if not self._request_confirm(f"Run action: {line}", cfg.confirm_timeout_s):
                        self.on_event({"type": "computer.label.updated", "data": {"label": "Paused"}})
                        return
                    self.on_event({"type": "computer.label.updated", "data": {"label": "Working"}})

                item: dict[str, Any] = {
                    "cmd_id": "cmd_" + uuid.uuid4().hex[:10],
                    "line": line,
                    "mode": mode,
                    "confirmed": bool(cfg.autonomous_mode or not cfg.confirmations),
                }
                m_el = re.search(r"#(\d+)", line)
                if m_el:
                    item["element"] = {"n": int(m_el.group(1))}

                res = self.executor.execute(
                    item,
                    frame or self.capturer.last_frame,
                    mode,
                    cfg.target_app,
                    cfg.dry_run_ghost_preview,
                )
                lat_ms = round((time.monotonic() - started_t) * 1000.0, 1)
                evt_payload: dict[str, Any] = {
                    "type": "client.action_executed",
                    "line": line,
                    "mode": mode,
                    "ok": bool(res.get("ok")),
                    "error": str(res.get("error", "")),
                    "latency_ms": lat_ms,
                    "source": str(res.get("source") or source),
                }
                if "sx" in res and "sy" in res and res["sx"] is not None:
                    evt_payload["sx"] = int(res["sx"])
                    evt_payload["sy"] = int(res["sy"])
                self.on_event(evt_payload)
                history.append(f"{line} -> {'ok' if res.get('ok') else res.get('error', 'error')}")
                if line.strip().lower() == "done":
                    plan["done"] = True
                    break

            if plan.get("done", True):
                break
            time.sleep(0.25)

        self.on_event({"type": "task.updated", "data": {"state": "done"}})
        self.on_event({"type": "computer.label.updated", "data": {"label": "Listening"}})
