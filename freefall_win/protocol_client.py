"""Async WebSocket client speaking the native Freefall v0.3.1 brain protocol."""

from __future__ import annotations

import asyncio
import json
import struct
import threading
import time
import uuid
from typing import Any, Callable, Optional

import websockets  # type: ignore

from .capture import CapturedFrame, ScreenCapturer
from .command_exec import CommandExecutor
from .config import AppConfig
from .uia_backend import UIABackend
from .win_platform import cursor_pos, frontmost_window, primary_screen_rect

MEDIA_HEADER = struct.Struct(">BdI")


class ProtocolClient:
    """Runs the Freefall WebSocket session on a dedicated asyncio background thread."""

    def __init__(
        self,
        cfg_getter: Callable[[], AppConfig],
        capturer: ScreenCapturer,
        uia: UIABackend,
        executor: CommandExecutor,
        handshake_fn: Callable[[], tuple[dict[str, str], str]],
        on_event: Callable[[dict[str, Any]], None],
    ) -> None:
        self.cfg_getter = cfg_getter
        self.capturer = capturer
        self.uia = uia
        self.executor = executor
        self.handshake_fn = handshake_fn
        self.on_event = on_event

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._ws = None
        self._ws_url = ""
        self._connected = False
        self._stop_flag = False
        self._seq = 0
        self._pending_confirms: dict[str, Any] = {}
        self._session_info: dict[str, Any] = {}
        self._last_task_sent_t = 0.0
        self._last_action_ms = 0.0

    @property
    def connected(self) -> bool:
        return self._connected

    def connect(self, ws_url: str) -> None:
        self.disconnect()
        self._ws_url = ws_url
        self._stop_flag = False
        self._thread = threading.Thread(target=self._run_thread, name="FreefallWS", daemon=True)
        self._thread.start()

    def disconnect(self) -> None:
        self._stop_flag = True
        self._connected = False
        if self._loop and self._ws:
            try:
                asyncio.run_coroutine_threadsafe(self._ws.close(), self._loop)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _display_scale(self) -> float:
        try:
            import ctypes

            dpi = ctypes.windll.user32.GetDpiForSystem()
            return max(1.0, round(float(dpi) / 96.0, 3))
        except Exception:
            return 1.0

    def send_task(self, text: str) -> None:
        self._last_task_sent_t = time.monotonic()
        px, py = cursor_pos()
        frame = self.capturer.last_frame
        if frame is not None:
            fx, fy = frame.screen_to_frame(px, py)
            ptr = {"x": int(round(fx)), "y": int(round(fy))}
        else:
            ptr = {"x": px, "y": py}
        self._emit_async("input.text.append", {
            "text": text,
            "pointer": ptr,
            "replay": False,
        })

    def send_confirm_reply(self, confirm_id: str, approved: bool) -> None:
        self._emit_async("confirm.reply", {"confirm_id": confirm_id, "approved": bool(approved)})

    def send_escape_stop(self) -> None:
        self._emit_async("computer.input.nack", {"scope": "escape"})

    def send_takeover(self) -> None:
        self._emit_async("computer.input.nack", {"scope": "takeover"})

    def send_task_action(self, action: str, task_id: int) -> None:
        if action in ("activate", "dismiss", "finish"):
            self._emit_async(f"task.{action}", {"task_id": int(task_id)})

    def _emit_async(self, event_type: str, data: dict[str, Any]) -> None:
        if not self._loop or not self._ws or not self._connected:
            return
        msg = json.dumps({
            "type": event_type,
            "id": "evt_" + uuid.uuid4().hex,
            "ts": time.monotonic(),
            "data": data,
        })
        try:
            asyncio.run_coroutine_threadsafe(self._ws.send(msg), self._loop)
        except Exception:
            pass

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._session_loop())
        except Exception as exc:
            self.on_event({"type": "client.disconnected", "reason": str(exc)})
        finally:
            self._connected = False
            loop.close()
            self._loop = None

    async def _send_json(self, ws, event_type: str, data: dict[str, Any]) -> None:
        await ws.send(json.dumps({
            "type": event_type,
            "id": "evt_" + uuid.uuid4().hex,
            "ts": time.monotonic(),
            "data": data,
        }))

    async def _session_loop(self) -> None:
        cfg = self.cfg_getter()
        _, _, sw, sh = primary_screen_rect()
        modes = ["dry-run", "background", "guide"]
        if cfg.allow_drive_mode:
            modes.append("drive")
        active_mode = cfg.mode if cfg.mode in modes else "dry-run"
        handshake, expected_proof = self.handshake_fn()

        scale = self._display_scale()
        create_data: dict[str, Any] = {
            "modes": modes,
            "mode": active_mode,
            "displays": [{"id": 0, "width": sw, "height": sh, "scale": scale}],
            "capabilities": ["draw", "draw.visible"],
            "capture": cfg.capture_scope if cfg.target_app else "screen",
            "drive_consent": bool(cfg.allow_drive_mode),
            "confirmations": bool(cfg.confirmations),
            "platform": "windows",
            "app_notes": bool(cfg.app_notes_enabled),
            **handshake,
        }
        if cfg.target_app:
            create_data["target_app"] = cfg.target_app

        try:
            async with websockets.connect(self._ws_url, max_size=8 << 20, open_timeout=8) as ws:
                self._ws = ws
                await self._send_json(ws, "session.create", create_data)
                raw = await asyncio.wait_for(ws.recv(), timeout=8)
                created = json.loads(raw)
                if created.get("type") != "session.created":
                    self.on_event({"type": "client.disconnected", "reason": "Unexpected brain reply"})
                    return
                cdata = created.get("data") or {}
                if expected_proof and cdata.get("owner_proof") != expected_proof:
                    self.on_event({"type": "client.disconnected", "reason": "Brain owner verification failed"})
                    return

                self._connected = True
                self._session_info = cdata
                self.on_event({"type": "session.created", "data": cdata})

                # Send initial frame immediately so first task has fresh context
                await self._push_frame(ws, cfg, force=True)

                sender_task = asyncio.create_task(self._frame_and_state_loop(ws))
                try:
                    async for msg in ws:
                        if self._stop_flag:
                            break
                        if isinstance(msg, bytes):
                            continue
                        try:
                            event = json.loads(msg)
                        except Exception:
                            continue
                        await self._handle_brain_event(ws, event)
                finally:
                    sender_task.cancel()
                    try:
                        await sender_task
                    except asyncio.CancelledError:
                        pass
        except Exception as exc:
            if not self._stop_flag:
                self.on_event({"type": "client.disconnected", "reason": str(exc)})
        finally:
            self._connected = False
            self._ws = None

    async def _push_frame(self, ws, cfg: AppConfig, force: bool = False) -> Optional[CapturedFrame]:
        max_w = 0 if cfg.native_frame_capture else cfg.frame_max_width
        frame = await asyncio.to_thread(
            self.capturer.grab,
            cfg.capture_scope if cfg.target_app else "screen",
            cfg.target_app,
            max_w,
            cfg.jpeg_quality,
            cfg.blackout_password_managers,
            force,
        )
        if frame is None:
            return None
        self._seq += 1
        scale = self._display_scale()
        header = MEDIA_HEADER.pack(1, time.monotonic(), self._seq)
        await ws.send(header + frame.jpeg)
        await self._send_json(ws, "media.frame.meta", {
            "seq": self._seq,
            "display": 0,
            "scale": scale,
            "captured": frame.captured_ts,
        })
        ax_hwnd = frame.target_hwnd or getattr(self.executor, "last_user_hwnd", 0)
        if ax_hwnd:
            ax = await asyncio.to_thread(
                self.uia.scan_window,
                ax_hwnd,
                (frame.origin_x, frame.origin_y),
                (frame.width, frame.height),
                (frame.phys_width, frame.phys_height),
                self._seq,
            )
            if ax.get("table") and ax.get("elements"):
                await self._send_json(ws, "ax.elements", ax)
        if frame.blacked_out_count > 0:
            self.on_event({"type": "privacy.blackout", "count": frame.blacked_out_count})
        return frame

    async def _frame_and_state_loop(self, ws) -> None:
        while not self._stop_flag:
            cfg = self.cfg_getter()
            interval = 1.0 / max(0.3, min(4.0, cfg.frame_fps))
            try:
                await self._push_frame(ws, cfg, force=False)
                fg = frontmost_window()
                state: dict[str, Any] = {
                    "held": [],
                    "drive_consent": bool(cfg.allow_drive_mode),
                }
                if fg is not None:
                    state["frontmost_app"] = fg.exe or fg.title
                await self._send_json(ws, "client.state", state)
            except Exception:
                break
            await asyncio.sleep(interval)

    async def _handle_brain_event(self, ws, event: dict[str, Any]) -> None:
        etype = event.get("type", "")
        data = event.get("data") or {}

        if etype == "computer.commands":
            cfg = self.cfg_getter()
            cmds = data.get("cmds") or []
            results = []
            for item in cmds:
                res = await asyncio.to_thread(
                    self.executor.execute,
                    item,
                    self.capturer.last_frame,
                    str(item.get("mode") or cfg.mode),
                    cfg.target_app,
                    cfg.dry_run_ghost_preview,
                )
                results.append(res)
                if self._last_task_sent_t > 0:
                    self._last_action_ms = (time.monotonic() - self._last_task_sent_t) * 1000.0
                    self.on_event({
                        "type": "client.action_executed",
                        "line": item.get("line", ""),
                        "mode": item.get("mode", cfg.mode),
                        "ok": res.get("ok", False),
                        "error": res.get("error", ""),
                        "latency_ms": round(self._last_action_ms, 1),
                    })
            await self._send_json(ws, "computer.command.results", {"results": results})
            return

        if etype == "ink.draw":
            shape = data.get("shape", "rect")
            params = data.get("params") or {}
            frame = self.capturer.last_frame
            if frame and "x" in params and "y" in params and "w" in params and "h" in params:
                ox = int(getattr(self.executor, "pointer_offset_x", 0))
                oy = int(getattr(self.executor, "pointer_offset_y", 0))
                x1, y1 = frame.frame_to_screen(float(params["x"]), float(params["y"]), offset_x=ox, offset_y=oy)
                x2, y2 = frame.frame_to_screen(float(params["x"]) + float(params["w"]), float(params["y"]) + float(params["h"]), offset_x=ox, offset_y=oy)
                self.on_event({
                    "type": "ink.draw",
                    "payload": {
                        "kind": "highlight",
                        "rect": (x1, y1, x2, y2),
                        "color": data.get("color", "#4F8CFF"),
                        "ttl_ms": int(data.get("ttl_ms", 1400)),
                    },
                })
            return

        self.on_event({"type": etype, "data": data})
