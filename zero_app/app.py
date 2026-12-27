"""Main application controller for Zero Desktop AI."""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from .assistant_tools import (
    AliasStore,
    NotesAndTimers,
    UndoJournal,
    WorkspaceStore,
    find_latest_file,
    organize_downloads,
    snap_window,
    split_two_apps,
    system_health_summary,
    top_memory_apps,
    undo_organize_downloads,
)
from .engine import ZeroEngine
from .capture import ScreenCapturer
from .clipboard_mgr import ClipboardManager
from .command_exec import CommandExecutor
from .config import AppConfig, append_history, split_provider
from .confirm_pill import ConfirmPill
from .credentials import has_key, key_pool, scrub_secret
from .diagnostics import run_diagnostics
from .gemini_live import GeminiLiveSession
from .hinglish import is_hinglish_stop, normalize_hinglish_command
from .local_stt_status import transcribe_wav_whisper_local, whisper_local_available
from .memory_store import ConversationMemory
from .mini_dock import CaptionBubble, MiniDock
from .neural_tts import NeuralTTS
from .overlay import CompanionOverlay
from .popover import ZeroPopover
from .power_guard import PowerGuard
from .app_switcher import switch_or_launch_app
from .browser_tabs import execute_tab_close, parse_tab_command
from .local_rag import LocalRAGStore
from .local_router import is_followup_fresh, parse_local_intent
from .numbers_overlay import NumbersOverlay, parse_number_command
from .quota import QuotaGuard
from .voice_guard import DuplicateCommandGuard, is_suspicious_transcript, wav_duration_seconds
from .remote_server import PhoneRemoteServer
from .routines import RoutineStore
from .screen_map_overlay import ScreenMapOverlay
from .settings_dialog import SettingsDialog, minimized_popover
from .smart_actions import pick_model_profile, try_smart_local_action
from .theme import build_qss, make_app_icon
from .uia_backend import UIABackend
from .uia_fast import is_secure_field_focused, prepare_fast_uia, scan_window_fast, shutdown_fast_uia
from .verifier import ActionTimeline, fast_screen_hash, screen_changed
from .voice import AlwaysListener, MicRecorder, transcribe_wav_gemini, transcribe_wav_windows_local, warm_stt_connection
from .win_platform import (
    DriveInput,
    SafetyHookThread,
    find_active_popup_hwnd,
    find_target_windows,
    focus_window,
    frontmost_window,
    launch_windows_app,
    monitor_rect_for_window,
    primary_screen_rect,
    set_windows_autostart,
)


class Bridge(QObject):
    """Thread-safe signal bridge into Qt main thread."""

    brain_event = Signal(dict)
    overlay_event = Signal(dict)
    say_event = Signal(str)
    transcript_ready = Signal(str, str)
    escape_twice = Signal()
    takeover = Signal()
    toggle_popover = Signal()
    toggle_map = Signal()
    talk_down = Signal()
    talk_up = Signal()
    mic_auto_stop = Signal()
    always_utterance = Signal(bytes)
    remote_task = Signal(str)
    remote_stop = Signal()
    live_text = Signal(str)
    live_state = Signal(bool, str)
    live_feed_event = Signal(object)
    brain_started = Signal(bool, str)
    screen_map_ready = Signal(list, str)
    wake_requested = Signal()


class ZeroController:
    def __init__(self, qt_app: QApplication) -> None:
        self.qt_app = qt_app
        self.cfg = AppConfig.load()
        self.quota = QuotaGuard()
        self.capturer = ScreenCapturer()
        self.uia = UIABackend()
        self.drive = DriveInput()
        self.mic = MicRecorder()
        self.always_listener = AlwaysListener(
            on_utterance=lambda wav: self.bridge.always_utterance.emit(wav),
            silence_s=max(0.20, float(self.cfg.vad_silence_s)),
        )
        warm_stt_connection(enabled=(self.cfg.stt_backend == "gemini"))
        if self.cfg.stt_backend == "whisper-local":
            from .local_servers import local_servers

            threading.Thread(target=local_servers.ensure_whisper, name="ZeroWhisperBoot", daemon=True).start()
        self.tts = NeuralTTS(voice=self.cfg.neural_voice, on_speaking_change=self.always_listener.set_speaking)
        self.clipboard_mgr = ClipboardManager()
        self.routines = RoutineStore()
        self.notes_timers = NotesAndTimers()
        self.workspaces = WorkspaceStore()
        self.undo_journal = UndoJournal()
        self.aliases = AliasStore()
        self.memory = ConversationMemory()
        self.power_guard = PowerGuard()
        self.timeline = ActionTimeline()
        self.gemini_live = GeminiLiveSession(
            capturer=self.capturer,
            on_text=lambda t: self.bridge.live_text.emit(t),
            on_state=lambda on, msg: self.bridge.live_state.emit(on, msg),
            enable_audio_io=True,
        )
        self._task_busy = False
        # Live guide/control bundle state
        from .control import TaskSteeringCoordinator

        self.steering = TaskSteeringCoordinator()
        self._guide_session = None
        self._live_feed = None
        self._live_feed_on = False
        self._last_power_mode = "normal"
        self._cancel_event = threading.Event()
        self._last_located: dict[str, Any] | None = None
        self._last_status_text = "Ready"
        self._last_reply_text = ""
        self.remote = PhoneRemoteServer(
            on_task=lambda txt: self.bridge.remote_task.emit(txt),
            on_stop=lambda: self.bridge.remote_stop.emit(),
            port=self.cfg.remote_port,
            status_getter=lambda: {"status": self._last_status_text, "last_reply": self._last_reply_text},
        )
        self.bridge = Bridge()
        self._stop_requested = False
        self._active_provider = self.cfg.provider
        self._last_task_text = ""
        self._last_user_hwnd = 0
        self._transcribing = False
        from .skydive_features import LayoutHistory

        self._layout_history = LayoutHistory()
        self._last_scroll_dir = 0
        self._last_scroll_ts = 0.0

        # Apply theme
        self.qt_app.setStyleSheet(build_qss(self.cfg.theme))
        self.qt_app.setQuitOnLastWindowClosed(False)
        self.qt_app.setWindowIcon(make_app_icon("idle"))

        # Executor (shares single cancellation Event with ZeroEngine)
        self.executor = CommandExecutor(
            uia=self.uia,
            drive=self.drive,
            on_overlay=lambda evt: self.bridge.overlay_event.emit(evt),
            on_say=lambda txt: self.bridge.say_event.emit(txt),
            is_stopped=lambda: self._cancel_event.is_set() or self._stop_requested,
        )
        self.executor.pointer_offset_x = self.cfg.pointer_offset_x
        self.executor.pointer_offset_y = self.cfg.pointer_offset_y

        # Standalone native AI engine (direct Gemini / Groq / NVIDIA / Ollama / Demo)
        self.brain = ZeroEngine(
            cfg_getter=lambda: self.cfg,
            capturer=self.capturer,
            uia=self.uia,
            executor=self.executor,
            on_event=lambda evt: self.bridge.brain_event.emit(evt),
            cancel_event=self._cancel_event,
            memory_getter=self.memory.summary_prompt,
        )
        self.client = self.brain
        self.screen_map_overlay = ScreenMapOverlay(
            on_selected=lambda el, assertion: self.popover.add_step(
                f"📌 Copied #{el.id} [{el.source}] {el.text[:28]} @ ({el.cx}, {el.cy})", "#D2F56A"
            ),
            on_action=self._on_map_element_action,
        )
        self.numbers_overlay = NumbersOverlay()
        self.rag = LocalRAGStore()

        # UI components (overlay stays HIDDEN when idle — zero click interference!)
        self.overlay = CompanionOverlay()
        self.overlay.show_companion = self.cfg.show_companion
        self.overlay.pointer_offset_x = self.cfg.pointer_offset_x
        self.overlay.pointer_offset_y = self.cfg.pointer_offset_y

        self.confirm_pill = ConfirmPill(on_reply=self._on_confirm_reply)
        self.caption_bubble = CaptionBubble(on_cancel=self.stop_all)
        self.mini_dock = MiniDock(
            on_open_popover=self.toggle_popover_visible,
            on_toggle_mic=self.toggle_mic,
            on_stop=self.stop_all,
        )
        if self.cfg.show_mini_dock:
            self.mini_dock.show()

        self.popover = ZeroPopover(
            on_submit_task=self.submit_task,
            on_stop=self.stop_all,
            on_mode_change=self.set_mode,
            on_target_change=self.set_target,
            on_mic_toggle=self.toggle_mic,
            on_always_listen_toggle=self.set_always_listening,
            on_autonomous_toggle=self.set_autonomous_mode,
            on_speed_change=self.set_speed_mode,
            on_live_toggle=self.toggle_live_mode,
            on_show_timeline=self.show_action_timeline,
            on_open_settings=self.open_settings,
            on_macro=self.run_macro,
            on_quit=self.quit,
            on_inspect_screen=self.inspect_screen_map,
        )
        self.popover.apply_config(self.cfg)
        self._refresh_quota_ui()

        # System Tray (with quick Map, Always-Listen, and Mode actions)
        self.tray = QSystemTrayIcon(make_app_icon("idle"), self.qt_app)
        self.tray.setToolTip("Zero by Tasir (@tasirm) — Desktop AI Agent · Click to open")
        tray_menu = QMenu()
        tray_menu.addAction("Open Zero", self.toggle_popover_visible)
        tray_menu.addAction("Inspect Screen Map (Ctrl+Shift+M)", self.inspect_screen_map)
        tray_menu.addAction("Stop Task (Esc×2)", self.stop_all)
        tray_menu.addSeparator()
        mode_menu = tray_menu.addMenu("Mode")
        for mid, mlabel in (("dry-run", "Dry-run"), ("guide", "Guide"), ("background", "Background"), ("drive", "Drive")):
            mode_menu.addAction(mlabel, lambda m=mid: self.set_mode(m))
        self._tray_listen_action = tray_menu.addAction(
            "Pause Always-Listening" if self.cfg.always_listening else "Enable Always-Listening",
            lambda: self.set_always_listening(not self.cfg.always_listening),
        )
        tray_menu.addSeparator()
        tray_menu.addAction("Settings & API Keys...", lambda: self.open_settings(0))
        tray_menu.addAction("Teach Mode...", lambda: self.open_settings(5))
        self._tray_live_action = tray_menu.addAction("Live Feed (share screen with model)")
        self._tray_live_action.setCheckable(True)
        self._tray_live_action.triggered.connect(lambda checked: self.toggle_live_feed(bool(checked)))
        tray_menu.addAction("About Zero...", lambda: self.open_settings(8))
        tray_menu.addAction("Restart Brain", self.restart_brain_async)
        tray_menu.addSeparator()
        tray_menu.addAction("Quit Zero", self.quit)
        self.tray.setContextMenu(tray_menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

        # Global Windows Hooks (Esc×2, takeover, push-to-talk, toggle popover, Screen Map)
        self.hooks = SafetyHookThread(
            on_escape_twice=lambda: self.bridge.escape_twice.emit(),
            on_takeover=lambda: self.bridge.takeover.emit(),
            on_toggle_popover=lambda: self.bridge.toggle_popover.emit(),
            on_talk_down=lambda: self.bridge.talk_down.emit(),
            on_talk_up=lambda: self.bridge.talk_up.emit(),
            on_toggle_map=lambda: self.bridge.toggle_map.emit(),
            talk_hotkey=self.cfg.talk_hotkey,
            toggle_hotkey=self.cfg.toggle_popover_hotkey,
        )
        self.hooks.assistive_pointer = self.cfg.pointer_tolerance == "assistive"
        self.hooks.start()
        self._wrap_drive_guard()

        # Connect signals
        self.bridge.brain_event.connect(self._handle_brain_event)
        self.bridge.overlay_event.connect(self.overlay.handle_overlay_event)
        self.bridge.say_event.connect(self._handle_say)
        self.bridge.transcript_ready.connect(self._handle_transcript)
        self.bridge.escape_twice.connect(self.stop_all)
        self.bridge.takeover.connect(self._handle_takeover)
        self.bridge.toggle_popover.connect(self.toggle_popover_visible)
        self.bridge.toggle_map.connect(self.inspect_screen_map)
        self.bridge.talk_down.connect(self._start_mic)
        self.bridge.talk_up.connect(self._stop_mic_and_transcribe)
        self.bridge.mic_auto_stop.connect(self._stop_mic_and_transcribe)
        self.bridge.always_utterance.connect(self._handle_always_utterance)
        self.bridge.remote_task.connect(self.submit_task)
        self.bridge.remote_stop.connect(self.stop_all)
        self.bridge.live_text.connect(self._handle_live_text)
        self.bridge.live_state.connect(self._handle_live_state)
        self.bridge.live_feed_event.connect(self._handle_live_feed_event)
        self.bridge.brain_started.connect(self._on_brain_started)
        self.bridge.screen_map_ready.connect(self._show_screen_map_overlay)
        self.bridge.wake_requested.connect(self._wake_popover)

        # Periodic UI updater (audio ring + Private Mode border + quota timer)
        self._ui_timer = QTimer(self.qt_app)
        self._ui_timer.setInterval(120)
        self._ui_timer.timeout.connect(self._periodic_tick)
        self._ui_timer.start()

        # Show popover immediately & start brain (+ prewarm UIA & OCR daemons so command #1 isn't 2.5–3.8s!)
        self.popover.show_near_tray()
        try:
            from .screen_map import prewarm_ocr_worker
            from .uia_fast import prepare_fast_uia
            from .win_platform import prewarm_app_index

            prepare_fast_uia()
            prewarm_ocr_worker()
            prewarm_app_index()
        except Exception:
            pass
        if self.cfg.auto_start_brain:
            self.restart_brain_async()
        if self.cfg.always_listening:
            self.set_always_listening(True)
        if self.cfg.remote_enabled:
            self.remote.start()

    # ---------------- Lifecycle ----------------
    def restart_brain_async(self, provider_override: str | None = None) -> None:
        # Pick available free provider via QuotaGuard
        chosen = provider_override or self.cfg.provider
        if not provider_override and self.cfg.auto_fallback_on_429:
            chosen, reason = self.quota.pick_available(self.cfg.provider, self.cfg.fallback_provider, has_key)
            if reason:
                self.popover.add_step(f"↻ {reason}", "#F5A623")
        self._active_provider = chosen
        self.popover.set_status("Starting engine...", "#5B8CFF", busy=False)
        self.tray.setIcon(make_app_icon("thinking"))

        def _worker():
            ok, msg = self.brain.start(self.cfg, provider_override=chosen)
            self.bridge.brain_started.emit(ok, msg)

        threading.Thread(target=_worker, name="ZeroEngineStarter", daemon=True).start()

    def _on_brain_started(self, ok: bool, msg: str) -> None:
        if not ok:
            self.popover.set_status("Engine failed", "#F05665", busy=False)
            self.popover.add_step(f"✕ {msg}", "#F05665")
            self.tray.setIcon(make_app_icon("error"))
            return
        self.popover.add_step(f"✓ {msg}", "#34C77B")

    def _show_screen_map_overlay(self, elements: list, summary: str) -> None:
        self.screen_map_overlay.show_map(elements, summary)

    def _wake_popover(self) -> None:
        self.popover.show_near_tray()

    def _toast(self, title: str, message: str) -> None:
        try:
            if not self.popover.isVisible():
                self.tray.showMessage(title, message[:200], QSystemTrayIcon.MessageIcon.Information, 3500)
        except Exception:
            pass

    def quit(self) -> None:
        from .screen_map import shutdown_ocr_worker

        self._cancel_event.set()
        self.stop_live_feed()
        self.gemini_live.stop()
        self.notes_timers.cancel_all_timers()
        self.remote.stop()
        self.always_listener.stop()
        self.tts.stop()
        self.hooks.stop()
        self.drive.release_all()
        self.brain.stop()
        shutdown_ocr_worker()
        shutdown_fast_uia()
        self.screen_map_overlay.close()
        self.numbers_overlay.clear_badges()
        self.overlay.close()
        self.confirm_pill.close()
        self.caption_bubble.close()
        self.mini_dock.close()
        self.popover.close()
        self.tray.hide()
        self.qt_app.quit()

    # ---------------- User actions ----------------
    def toggle_popover_visible(self) -> None:
        if self.popover.isVisible():
            self.popover.hide()
        else:
            self.popover.show_near_tray()

    def _on_tray_activated(self, reason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.toggle_popover_visible()

    def set_mode(self, mode: str) -> None:
        if mode == "drive" and not self.cfg.allow_drive_mode:
            ans = QMessageBox.question(
                self.popover,
                "Enable Drive Mode?",
                "Drive mode lets Zero move your real mouse and type on your keyboard.\n"
                "Moving your mouse, pressing a key, or pressing Esc twice stops it instantly.\n\n"
                "Allow Drive mode?",
            )
            if ans != QMessageBox.StandardButton.Yes:
                self.popover.apply_config(self.cfg)
                return
            self.cfg.allow_drive_mode = True
        self.cfg.mode = mode
        self.cfg.save()
        self.popover.apply_config(self.cfg)
        self.overlay.set_mode_badge(mode)
        self.popover.add_step(f"Mode → {mode}", "#5B8CFF")

    def set_target(self, scope: str, app_exe: str) -> None:
        self.cfg.capture_scope = scope
        self.cfg.target_app = app_exe
        self.cfg.save()
        self.popover.apply_config(self.cfg)
        if app_exe:
            self.popover.add_step(f"Private Mode → {app_exe}", "#34C77B")
        elif scope == "window_roi":
            self.popover.add_step("Scope → Active Window ROI", "#38BDF8")
        elif scope == "virtual":
            self.popover.add_step("Scope → All Monitors (Virtual Desktop)", "#38BDF8")
        else:
            self.popover.add_step("Scope → Entire Screen", "#98A1B3")

    def run_macro(self, macro: dict) -> None:
        mode = str(macro.get("mode", self.cfg.mode))
        text = str(macro.get("text", "")).strip()
        if not text:
            return
        if mode in ("dry-run", "background", "guide") and mode != self.cfg.mode:
            self.set_mode(mode)
        self.submit_task(text)

    def set_always_listening(self, enabled: bool) -> None:
        self.cfg.always_listening = bool(enabled)
        self.cfg.save()
        if enabled:
            if self.cfg.stt_backend == "off":
                self.popover.add_step("Pick a speech-to-text backend in Settings > Voice first.", "#F5A623")
                self.cfg.always_listening = False
                self.cfg.save()
                self.popover.apply_config(self.cfg)
                return
            ok, err = self.always_listener.start()
            if not ok:
                self.popover.add_step(f"🎤 {err}", "#F05665")
                self.cfg.always_listening = False
                self.cfg.save()
            else:
                ww = f' (wake word: "{self.cfg.wake_word}")' if self.cfg.wake_word else " (say any command)"
                self.popover.add_step(f"👂 Always Listening ON{ww}", "#34C77B")
                self.overlay.set_state("listening", "Always listening")
        else:
            self.always_listener.stop()
            self.popover.add_step("👂 Always Listening OFF", "#98A1B3")
            self.overlay.set_state("idle")
        self.popover.apply_config(self.cfg)
        if hasattr(self, "_tray_listen_action"):
            self._tray_listen_action.setText(
                "Pause Always-Listening" if self.cfg.always_listening else "Enable Always-Listening"
            )

    def set_speed_mode(self, speed: str) -> None:
        profiles = {
            "eco": (0.5, 960, 62),
            "balanced": (1.5, 1280, 74),
            "turbo": (3.5, 1600, 82),
        }
        fps, width, q = profiles.get(speed, profiles["balanced"])
        self.cfg.speed_mode = speed if speed in profiles else "balanced"
        self.cfg.frame_fps = fps
        self.cfg.frame_max_width = width
        self.cfg.jpeg_quality = q
        self.cfg.save()
        self.popover.add_step(f"⚡ Speed → {self.cfg.speed_mode.title()} ({fps} fps · {width}px)", "#E13C55")

    def toggle_live_mode(self, enabled: bool) -> None:
        # Popover Live button = live desktop feed (keyframe or realtime
        # per Settings > Safety & Privacy > Live mode).
        self.toggle_live_feed(enabled)

    def _handle_live_text(self, text: str) -> None:
        self._handle_say(text)

    def _handle_live_state(self, on: bool, msg: str) -> None:
        self.popover.live_btn.blockSignals(True)
        self.popover.live_btn.setChecked(on)
        self.popover.live_btn.blockSignals(False)
        self.popover.add_step(f"● Live: {msg}", "#34C77B" if on else "#969CB0")


    # ---------------- Live guide/control bundle ----------------
    def _privacy_center(self):
        from .config import CONFIG_DIR
        from .privacy import DataFlowLedger, PrivacyCenter

        return PrivacyCenter(
            local_only=bool(getattr(self.cfg, "local_only_mode", False)),
            should_redact=bool(getattr(self.cfg, "redact_pii_in_ocr", True)),
            capture_allow=list(getattr(self.cfg, "capture_allowed_apps", []) or []),
            capture_deny=list(getattr(self.cfg, "capture_denied_apps", []) or []),
            default_capture=str(getattr(self.cfg, "capture_consent_mode", "ask") or "ask"),
            ledger=DataFlowLedger(CONFIG_DIR / "data_flow.jsonl"),
        )

    def _policy_engine(self):
        from .policy import PolicyConfig, PolicyEngine

        return PolicyEngine(PolicyConfig(
            autonomous=bool(self.cfg.autonomous_mode),
            confirmations=bool(self.cfg.confirmations),
            per_effect_overrides=dict(getattr(self.cfg, "policy_overrides", {}) or {}),
            blocked_apps=list(self.cfg.blocked_apps or []),
            local_only=bool(getattr(self.cfg, "local_only_mode", False)),
        ))

    def _scene_elements(self):
        """Current scene elements (DOM+UIA+OCR+icons) for guide/dry-run grounding."""
        from .screen_map import build_scene_map

        fg = frontmost_window()
        target_hwnd = (
            find_active_popup_hwnd()
            or (fg.hwnd if fg and fg.pid != os.getpid() and fg.hwnd else 0)
            or self._last_user_hwnd
        )
        frame = self.capturer.grab(
            "screen", "", self.cfg.frame_max_width, self.cfg.jpeg_quality,
            self.cfg.blackout_password_managers, force_send=True,
            blocked_apps=self.cfg.blocked_apps,
        )
        elements = build_scene_map(
            self.uia, frame, active_hwnd=target_hwnd,
            include_desktop=True, include_taskbar=True, include_ocr=True,
            include_dom=self.cfg.cdp_enabled, cdp_port=self.cfg.cdp_port,
            active_exe=(fg.exe if fg else ""), active_title=(fg.title if fg else ""),
            active_rect=(fg.rect if fg else None),
            include_icons=self.cfg.enable_icon_matching,
        )
        return elements, (fg.exe if fg else "")

    def _run_guide_query(self, query: str) -> bool:
        """Guide mode: point/circle the target, never click. True if handled."""
        query = (query or "").strip()
        if not query:
            return False
        try:
            from .control import GuideSession, build_guide_steps
            from .screen_map import ground_query

            elements, _exe = self._scene_elements()
            result = ground_query(elements, query)
            steps = build_guide_steps(result, query)
            if not steps:
                self.popover.add_step(f'🧭 Guide: could not find "{query}" on screen', "#F5A623")
                return False
            self._guide_session = GuideSession(steps=steps, query=query)
            self._show_guide_current()
            return True
        except Exception:
            return False

    def _show_guide_current(self) -> None:
        session = self._guide_session
        if session is None or session.current is None:
            return
        step = session.current
        if step.cx is None or step.cy is None:
            self.popover.add_step(f"🧭 Guide: {step.label} (no on-screen position)", "#F5A623")
            return
        total = len(session.steps)
        idx = session.index + 1 if hasattr(session, "index") else 1
        self.overlay.show_guide_step(
            cx=float(step.cx), cy=float(step.cy), label=str(step.label),
            rect=tuple(step.rect) if getattr(step, "rect", None) else None,
            step_num=idx, total=total,
        )
        hint = " · say 'next'" if total > 1 and idx < total else ""
        amb = " (multiple matches — say 'next' to see others)" if getattr(session, "needs_choice", False) else ""
        self.popover.add_step(
            f"🧭 Guide {session.progress_text()}: {step.label}{amb}{hint} — not clicking",
            "#34C77B",
        )
        self._last_located = {
            "name": str(step.label), "rect": tuple(step.rect) if getattr(step, "rect", None) else (int(step.cx), int(step.cy), int(step.cx), int(step.cy)),
            "cx": int(step.cx), "cy": int(step.cy), "source": "guide",
            "ts": time.monotonic(), "hwnd": self._last_user_hwnd,
        }

    def _guide_advance(self, delta: int) -> None:
        session = self._guide_session
        if session is None:
            return
        step = session.next() if delta > 0 else session.back()
        if step is None:
            self.popover.add_step("🧭 Guide: end of steps", "#98A1B3")
            return
        self._show_guide_current()

    def _run_dry_run(self, task: str) -> None:
        """Universal dry-run: planned actions + policy per step, zero execution."""
        task = (task or "").strip()
        if not task:
            return
        try:
            from .control import DryRunPlanner

            try:
                elements, exe = self._scene_elements()
            except Exception:
                elements, exe = [], ""
            plan = DryRunPlanner(self._policy_engine()).plan(task, elements=elements, app=exe)
            summary = plan.summary_text()
            self.popover.set_task_title(f"Dry run: {task}")
            for line in summary.splitlines():
                self.popover.add_step(f"👁 {line}", "#5B8CFF")
            self.overlay.handle_overlay_event({"kind": "answer", "label": summary[:600], "ttl_ms": 14000})
            for step in plan.steps:
                if getattr(step, "cx", None) is not None and getattr(step, "cy", None) is not None:
                    self.overlay.handle_overlay_event({
                        "kind": "ghost_click", "x": float(step.cx), "y": float(step.cy),
                        "label": f"{step.index}. {step.verb} {step.target}"[:44],
                    })
            self._last_reply_text = summary[:240]
        except Exception as exc:
            self.popover.add_step(f"⚠ Dry-run failed: {scrub_secret(str(exc))[:100]}", "#F5A623")

    def _check_app_permission(self) -> bool:
        """Per-app permission gate before a Drive task. False = do not execute."""
        if self.cfg.mode != "drive":
            return True
        try:
            from .config import CONFIG_DIR
            from .control import AppPermission, AppPermissionStore

            fg = frontmost_window()
            exe = (fg.exe if fg and fg.pid != os.getpid() else "") or ""
            if not exe:
                return True
            store = AppPermissionStore(CONFIG_DIR / "app_permissions.json")
            resolved = store.resolve(exe, self._privacy_center())
            decision = getattr(resolved, "permission", None)
            value = str(getattr(decision, "value", decision) or "").lower()
            if value in ("always", "allow", "allow_once"):
                return True
            if value == "deny":
                self.popover.add_step(f"⛔ {exe} is set to Deny — not acting there. Change it in Settings > Safety.", "#F05665")
                return False
            if value in ("just_show", "guide_only", "show"):
                self.popover.add_step(f"🧭 {exe} is 'just show me' — guiding instead of clicking.", "#F5A623")
                self._run_dry_run(self._last_task_text)
                return False
            # ask: prompt once with Skyfall-style choices
            box = QMessageBox(self.popover)
            box.setWindowTitle("Allow Zero in this app?")
            box.setText(f"Zero is about to act in {exe}.\nHow should it behave here?")
            once_btn = box.addButton("Allow once", QMessageBox.ButtonRole.AcceptRole)
            always_btn = box.addButton("Always allow", QMessageBox.ButtonRole.AcceptRole)
            show_btn = box.addButton("Just show me", QMessageBox.ButtonRole.ActionRole)
            deny_btn = box.addButton("Deny", QMessageBox.ButtonRole.RejectRole)
            box.exec()
            clicked = box.clickedButton()
            if clicked is once_btn:
                store.apply_choice(exe, AppPermission.ALLOW_ONCE, self._privacy_center())
                return True
            if clicked is always_btn:
                store.apply_choice(exe, AppPermission.ALWAYS, self._privacy_center())
                return True
            if clicked is show_btn:
                store.apply_choice(exe, AppPermission.JUST_SHOW, self._privacy_center())
                self._run_dry_run(self._last_task_text)
                return False
            store.apply_choice(exe, AppPermission.DENY, self._privacy_center())
            return False
        except Exception:
            return True

    # ---- live desktop feed ----
    def toggle_live_feed(self, enabled: bool) -> None:
        if enabled:
            self.start_live_feed()
        else:
            self.stop_live_feed()

    def start_live_feed(self) -> None:
        if self._live_feed_on:
            return
        try:
            from .live_feed import LiveFeedConfig, LiveFeedEngine, SessionSinkAdapter, resolve_mode

            cfg = self.cfg
            feed_cfg = LiveFeedConfig.from_app_config(cfg)
            feed_cfg.enabled = True  # explicit user toggle = opt-in
            if feed_cfg.mode == "off":
                feed_cfg.mode = "keyframe"
            provider = cfg.provider
            effective, fallback = resolve_mode(feed_cfg.mode, provider)
            sink = None
            if effective == "realtime":
                # Gemini Live websocket carries frames; engine supplies
                # change-gated keyframes instead of the internal 1fps pump.
                self.gemini_live.external_frame_pump = True
                ok, msg = self.gemini_live.start(rotation_mode=cfg.key_rotation_mode)
                if not ok:
                    self.popover.add_step(f"⚠ {msg} — falling back to keyframe feed", "#F5A623")
                    effective = "keyframe"
                else:
                    sink = SessionSinkAdapter(self.gemini_live)
            feed_cfg.mode = effective
            self._live_last_frame = None

            def _capture():
                frame = self.capturer.grab(
                    "screen", "", 960, 62, cfg.blackout_password_managers,
                    force_send=True, blocked_apps=cfg.blocked_apps,
                )
                if frame is not None:
                    self._live_last_frame = frame
                return frame

            engine = LiveFeedEngine(
                _capture,
                on_event=lambda evt: self.bridge.live_feed_event.emit(evt),
                config=feed_cfg,
                privacy=self._privacy_center(),
                provider_spec=provider,
                sink=sink,
                session_consent=True,  # user explicitly turned live feed on
            )
            ok, reason = engine.start()
            if not ok:
                self.popover.add_step(f"⛔ Live feed refused: {reason}", "#F05665")
                if sink is not None:
                    self.gemini_live.stop()
                self._sync_live_ui(False)
                return
            self._live_feed = engine
            self._live_feed_on = True
            self.cfg.live_feed_enabled = True
            self.cfg.save()
            self.overlay.set_live_indicator("LIVE")
            self._sync_live_ui(True)
            note = f" ({fallback})" if fallback else ""
            self.popover.add_step(
                f"🔴 Live feed ON [{effective}] — changed keyframes only, "
                f"max {cfg.live_feed_max_minutes} min / {cfg.live_feed_frame_budget} frames{note}. "
                "Say 'live off' to stop.", "#E13C55")
        except Exception as exc:
            self.popover.add_step(f"⚠ Live feed failed: {scrub_secret(str(exc))[:120]}", "#F5A623")
            self._sync_live_ui(False)

    def stop_live_feed(self) -> None:
        engine = getattr(self, "_live_feed", None)
        if engine is not None:
            try:
                engine.stop()
            except Exception:
                pass
            self._live_feed = None
        if getattr(self, "_live_feed_on", False):
            self._live_feed_on = False
            self.cfg.live_feed_enabled = False
            try:
                self.cfg.save()
            except Exception:
                pass
            self.popover.add_step("⏹ Live feed OFF", "#98A1B3")
        if hasattr(self, "overlay"):
            self.overlay.set_live_indicator("")
        self._sync_live_ui(False)

    def _sync_live_ui(self, on: bool) -> None:
        try:
            self.popover.live_btn.blockSignals(True)
            self.popover.live_btn.setChecked(on)
            self.popover.live_btn.blockSignals(False)
        except Exception:
            pass
        try:
            if hasattr(self, "_tray_live_action"):
                self._tray_live_action.setChecked(on)
        except Exception:
            pass

    def _handle_live_feed_event(self, evt) -> None:
        kind = str(getattr(evt, "kind", "") or "")
        if kind in ("keyframe", "heartbeat"):
            frame = getattr(self, "_live_last_frame", None)
            if frame is not None:
                # Fresh keyframe for engine step loop + barge-in state.
                self.client.stash_live_frame(frame)
            return
        if kind == "paused_blocked_app":
            self.overlay.set_live_indicator("LIVE PAUSED")
            self.popover.add_step("⏸ Live feed paused — blocked/private app in front", "#F5A623")
        elif kind == "resumed":
            self.overlay.set_live_indicator("LIVE")
            self.popover.add_step("🔴 Live feed resumed", "#E13C55")
        elif kind in ("budget_exhausted", "max_duration"):
            self.popover.add_step(f"⏹ Live feed auto-stopped ({kind.replace('_', ' ')})", "#F5A623")
            self.stop_live_feed()
        elif kind == "error":
            msg = str(getattr(evt, "message", "") or getattr(evt, "reason", ""))
            self.popover.add_step(f"⚠ Live feed: {msg[:140]}", "#F5A623")
            self.stop_live_feed()
        elif kind == "stopped":
            self.overlay.set_live_indicator("")
            self._sync_live_ui(False)


    def show_action_timeline(self) -> None:
        steps = self.timeline.recent(6)
        if not steps:
            self.popover.add_step("No coordinate actions recorded yet.", "#969CB0")
            return
        self.overlay.show_guide_path(
            [{"cx": s["cx"], "cy": s["cy"], "label": s["line"][:30]} for s in steps],
            ttl_ms=9000,
        )
        self.popover.add_step(f"Showing last {len(steps)} action markers on screen", "#E13C55")

    def set_autonomous_mode(self, enabled: bool) -> None:
        self.cfg.autonomous_mode = bool(enabled)
        # Confirmations stay independent: sensitive actions ask even in autonomous mode.
        if enabled:
            self.cfg.confirmations = True
        self.cfg.save()
        self.popover.apply_config(self.cfg)
        msg = "⚡ Autonomous ON — ordinary actions instant, sensitive actions still ask" if enabled else "Safety confirmations ON"
        self.popover.add_step(msg, "#5B8CFF" if enabled else "#F5A623")

    def _play_earcon(self, kind: str = "heard") -> None:
        """Subtle non-blocking audio chime so voice users get instant acknowledgement (<10 ms)."""
        if sys.platform != "win32" or getattr(self.tts, "is_speaking", False):
            return

        def _beep():
            try:
                import winsound

                if kind == "heard":
                    winsound.Beep(740, 45)
                elif kind == "done":
                    winsound.Beep(980, 40)
            except Exception:
                pass

        threading.Thread(target=_beep, name="ZeroEarcon", daemon=True).start()

    def _speculate_frame_async(self) -> None:
        """Speculatively capture the active screen while STT runs (hides ~120-170 ms!)."""
        if self.cfg.capture_scope != "screen" or not hasattr(self.client, "stash_speculative_frame"):
            return

        def _grab():
            try:
                fg_s = frontmost_window()
                shwnd = fg_s.hwnd if fg_s and fg_s.pid != os.getpid() else self._last_user_hwnd
                max_w = 0 if self.cfg.native_frame_capture else (min(self.cfg.frame_max_width, 896) if self.cfg.fast_mode else self.cfg.frame_max_width)
                cap_q = min(self.cfg.jpeg_quality, 55) if self.cfg.fast_mode else self.cfg.jpeg_quality
                fr = self.capturer.grab(
                    "screen", "", max_w, cap_q,
                    self.cfg.blackout_password_managers, force_send=True,
                    blocked_apps=self.cfg.blocked_apps, auto_window_roi=self.cfg.auto_window_roi,
                )
                if fr is not None:
                    self.client.stash_speculative_frame(fr, shwnd)
            except Exception:
                pass

        threading.Thread(target=_grab, name="ZeroSpecCap", daemon=True).start()

    def _handle_always_utterance(self, wav_bytes: bytes) -> None:
        if self._transcribing or not wav_bytes:
            return
        self._transcribing = True
        self._last_wav_dur_s = wav_duration_seconds(wav_bytes)
        self.overlay.set_state("thinking", "Hearing you...")
        self._play_earcon("heard")
        self._speculate_frame_async()

        def _worker():
            try:
                asr_url = self.cfg.custom_asr_url
                if self.cfg.stt_backend == "whisper-local":
                    txt, err = transcribe_wav_whisper_local(wav_bytes, self.cfg.stt_language, base_url=asr_url)
                    if err:
                        txt_w, err_w = transcribe_wav_windows_local(wav_bytes, self.cfg.stt_language)
                        if not err_w:
                            txt, err = txt_w, ""
                elif self.cfg.stt_backend == "gemini":
                    txt, err = transcribe_wav_gemini(
                        wav_bytes,
                        self.cfg.stt_language,
                        rotation_mode=self.cfg.key_rotation_mode,
                        hinglish_mode=self.cfg.hinglish_mode,
                    )
                else:
                    txt, err = transcribe_wav_windows_local(wav_bytes, self.cfg.stt_language)
                self.bridge.transcript_ready.emit(txt, err)
            finally:
                self._transcribing = False

        threading.Thread(target=_worker, name="ZeroAlwaysSTT", daemon=True).start()

    def _focus_target_app_for_writing(self, app_query: str) -> bool:
        """Focus or launch app_query with fast adaptive 30ms polling (zero blind sleeps)."""
        matched = find_target_windows(app_query)
        if matched:
            target_hwnd = matched[0].hwnd
            focus_window(target_hwnd)
            self.executor.last_focused_hwnd = target_hwnd
            for _ in range(10):
                fg = frontmost_window()
                if fg and fg.hwnd == target_hwnd:
                    return True
                time.sleep(0.03)
            return True
        ok, _info = launch_windows_app(app_query)
        if not ok:
            return False
        deadline = time.monotonic() + 3.5
        while time.monotonic() < deadline:
            time.sleep(0.06)
            matched = find_target_windows(app_query)
            if matched:
                focus_window(matched[0].hwnd)
                self.executor.last_focused_hwnd = matched[0].hwnd
                time.sleep(0.05)
                return True
        return True

    def submit_task(self, text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        self._stop_requested = False
        self._cancel_event.clear()
        self._last_task_text = text

        # 0) Hinglish / Indian English normalization (zero latency!)
        if self.cfg.hinglish_mode:
            norm = normalize_hinglish_command(text)
            if norm and norm.lower() != text.lower():
                self.popover.add_step(f'🌐 "{text}" → "{norm}"', "#818CF8")
                text = norm
        if is_hinglish_stop(text):
            self.stop_all()
            return

        # 0.0) BARGE-IN steering while a task is running (stop/redirect/queue/
        # pause/resume by voice or text). Speculative pre-capture already ran
        # during STT, so a redirect starts with a fresh frame ready.
        if self._task_busy and getattr(self.cfg, "barge_in_enabled", True):
            from .control import BargeInKind, parse_barge_in

            barge = parse_barge_in(text, task_running=True)
            if barge.is_steering:
                self.tts.stop()
                if barge.kind is BargeInKind.STOP:
                    self.steering.request_stop()
                    self.stop_all()
                    return
                if barge.kind is BargeInKind.PAUSE:
                    self.steering.pause()
                    self.client.pause_task()
                    self.popover.add_step("⏸ Paused — say 'resume' to continue", "#F5A623")
                    return
                if barge.kind is BargeInKind.RESUME:
                    self.steering.resume()
                    self.client.resume_task()
                    self.popover.add_step("▶ Resumed", "#34C77B")
                    return
                if barge.kind is BargeInKind.QUEUE and barge.new_task:
                    pos = self.steering.queue_next(barge.new_task)
                    self.client.queue_task(barge.new_task)
                    self.popover.add_step(f'⏭ Queued (#{pos}): "{barge.new_task}"', "#5B8CFF")
                    return
                if barge.kind is BargeInKind.REDIRECT and barge.new_task:
                    self.steering.redirect(barge.new_task)
                    self.client.redirect("")  # cancel + drain stale queue
                    self._task_busy = False
                    self.popover.add_step(f'↻ Redirected → "{barge.new_task}"', "#E13C55")
                    self.submit_task(barge.new_task)
                    return

        # 0) CUSTOM VOICE ALIASES (#24): e.g. "study mode", "focus mode", "work setup"
        import re as _re
        alias_cmds = self.aliases.match(text)
        if alias_cmds:
            self.popover.add_step(f'⚡ Alias "{text}" → {len(alias_cmds)} actions', "#34C77B")
            for cmd_text in alias_cmds:
                self.submit_task(cmd_text)
            return

        # 0.1) UNDO / ROLLBACK JOURNAL (#23)
        low_txt = text.strip().lower().rstrip("?.!")
        if low_txt in ("undo", "undo that", "undo last"):
            did, msg = self.undo_journal.undo_last()
            if did:
                self.popover.add_step(f"↶ {msg}", "#34C77B")
                if self.cfg.show_captions:
                    self.caption_bubble.show_caption(msg, 2400, show_cancel=False)
                return
            if self._last_user_hwnd:
                focus_window(self._last_user_hwnd)
                time.sleep(0.08)
            self.drive.press("ctrl+z")
            self.popover.add_step("↶ Sent Ctrl+Z", "#34C77B")
            return

        # 0.2) NOTES, REMINDERS & TIMERS (#16)
        m_timer = _re.match(r"^(?:set\s+(?:a\s+)?)?(?:timer|remind\s+me)\s+(?:in|for)\s+(\d+(?:\.\d+)?)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours)(?:\s+(?:to|for)\s+(.+))?$", text.strip(), _re.I)
        if m_timer:
            val = float(m_timer.group(1))
            unit = m_timer.group(2).lower()
            secs = val * (3600 if unit.startswith("h") else (60 if unit.startswith("m") else 1))
            label = (m_timer.group(3) or "Timer finished!").strip()
            pretty = self.notes_timers.set_timer(secs, label, on_fire=lambda msg: self.bridge.say_event.emit(f"⏰ Reminder: {msg}"))
            self.popover.add_step(f'⏰ Timer set for {pretty}: "{label}"', "#34C77B")
            if self.cfg.show_captions:
                self.caption_bubble.show_caption(f"Timer set: {pretty}", 2200, show_cancel=False)
            return

        m_note = _re.match(r"^(?:save|add|take)\s+(?:a\s+)?(?:quick\s+)?note[:\s]+(.+)$", text.strip(), _re.I)
        if m_note:
            self.notes_timers.add_note(m_note.group(1))
            self.popover.add_step("📝 Saved note locally (0 API calls)", "#34C77B")
            return

        if low_txt in ("show notes", "list notes", "my notes", "read notes"):
            notes = self.notes_timers.list_notes(5)
            msg = "\n".join(f"• {n['text']}" for n in notes) if notes else "No saved notes yet."
            self._handle_say(msg)
            return

        # 0.3) SMART FILE FINDER & DOWNLOADS ORGANIZER (#17)
        if low_txt in ("organize downloads", "organize my downloads", "clean downloads"):
            cnt, msg = organize_downloads()
            if cnt > 0:
                self.undo_journal.push("organize downloads", lambda: undo_organize_downloads()[1])
            self.popover.add_step(f"📁 {msg}", "#34C77B")
            return
        if low_txt in ("undo organize", "undo organize downloads"):
            _, msg = undo_organize_downloads()
            self.popover.add_step(f"↶ {msg}", "#34C77B")
            return
        m_file = _re.match(r"^(?:find|open)\s+(?:my\s+)?(?:latest|last|newest|recent)\s+(pdf|image|png|jpg|video|mp4|doc|docx|zip|file)(?:\s+(.+))?$", low_txt)
        if m_file:
            ext = "" if m_file.group(1) == "file" else ("jpg" if m_file.group(1) == "image" else m_file.group(1))
            found = find_latest_file(ext=ext, query=(m_file.group(2) or "").strip())
            if found:
                os.startfile(str(found))  # type: ignore[attr-defined]
                self.memory.record(text, f"opened {found.name}", file_path=str(found))
                self.popover.add_step(f"📄 Opened {found.name}", "#34C77B")
            else:
                self.popover.add_step("No matching recent file found.", "#F5A623")
            return

        # 0.4) WINDOW TILING & WORKSPACES (#19)
        m_split = _re.match(r"^(?:split|tile)\s+(.+?)\s+left\s+(?:and\s+)?(.+?)\s+right$", low_txt)
        if m_split:
            ok, msg = split_two_apps(m_split.group(1).strip(), m_split.group(2).strip())
            self.popover.add_step(f"🪟 {msg}", "#34C77B" if ok else "#F5A623")
            return
        m_snap = _re.match(r"^snap\s+(?:window\s+)?(left|right|top|bottom|center|maximize)$", low_txt)
        if m_snap and self._last_user_hwnd:
            snap_window(self._last_user_hwnd, m_snap.group(1))
            self.popover.add_step(f"🪟 Snapped window {m_snap.group(1)}", "#34C77B")
            return
        m_wsave = _re.match(r"^save\s+(?:this\s+)?(?:layout|workspace)\s+(?:as\s+)?(.+)$", text.strip(), _re.I)
        if m_wsave:
            name, cnt = self.workspaces.save_current(m_wsave.group(1))
            self.popover.add_step(f'🪟 Saved workspace "{name}" ({cnt} windows)', "#34C77B")
            return
        m_wrest = _re.match(r"^restore\s+(?:layout|workspace)\s+(.+)$", text.strip(), _re.I)
        if m_wrest:
            ok, msg = self.workspaces.restore(m_wrest.group(1))
            self.popover.add_step(f"🪟 {msg}", "#34C77B" if ok else "#F5A623")
            return

        # 0.5) BATTERY, RAM & PERFORMANCE GUARD (#20)
        if low_txt in ("battery status", "battery", "ram usage", "memory usage", "system status", "system health"):
            self._handle_say(system_health_summary())
            return
        if low_txt in ("what's slowing down my laptop", "whats slowing down my laptop", "top apps", "heavy apps", "close heavy apps"):
            self._handle_say(top_memory_apps(4))
            return

        # 0.6) MULTI-STEP ROUTINE RECORDER & REPLAY (#7)
        m_rec = _re.match(r"^record\s+(?:routine|workflow|macro)\s+(.+)$", text.strip(), _re.I)
        if m_rec:
            rname = self.routines.start_recording(m_rec.group(1))
            self.popover.add_step(f'⏺ Recording routine "{rname}" — say "stop recording" when done', "#F05665")
            if self.cfg.show_captions:
                self.caption_bubble.show_caption(f'Recording routine "{rname}"...', 3000, show_cancel=False)
            return
        if low_txt in ("stop recording", "finish recording", "save routine") and self.routines.is_recording:
            rname, count = self.routines.stop_recording()
            self.popover.add_step(f'✓ Saved routine "{rname}" ({count} steps)', "#34C77B")
            if self.cfg.show_captions:
                self.caption_bubble.show_caption(f'Saved routine "{rname}" ({count} steps)', 3000, show_cancel=False)
            return
        m_run = _re.match(r"^(?:run|play|replay)\s+(?:routine|workflow|macro)\s+(.+)$", text.strip(), _re.I)
        if m_run:
            rname = m_run.group(1).strip()
            steps = self.routines.get(rname)
            if steps:
                self.popover.add_step(f'▶ Replaying routine "{rname}" ({len(steps)} steps)', "#34C77B")
                for st in steps:
                    self.submit_task(str(st.get("text", "")))
                return
            self.popover.add_step(f'No routine named "{rname}" found.', "#F5A623")
            return
        if self.routines.is_recording:
            self.routines.record_step(text, self.cfg.mode)

        # 0.5) Show live caption bubble (#2)
        if self.cfg.show_captions:
            self.caption_bubble.show_caption(f'Running: "{text}"', 2600, show_cancel=True)

        # 0.85) SAVE LAST TASK AS MACRO/ROUTINE (0-API replay!)
        m_savetask = _re.match(r"^save\s+(?:the\s+)?last\s+task\s+as\s+(.+)$", text.strip(), _re.I)
        if m_savetask:
            rname = m_savetask.group(1).strip().lower()
            recent = self.timeline.recent_lines(8)
            if recent:
                self.routines.start_recording(rname)
                for line_cmd, m_mode in recent:
                    self.routines.record_step(line_cmd, m_mode)
                saved_name, cnt = self.routines.stop_recording()
                self.popover.add_step(f'💾 Saved routine "{saved_name}" ({cnt} steps)', "#34C77B")
            else:
                self.popover.add_step("No recent actions to save yet.", "#F5A623")
            return

        # 0.88) FOLLOW-UP TARGET MEMORY via local_router freshness check
        intent = parse_local_intent(text)

        # 0.87) LIVE GUIDE/CONTROL intents: guide walkthrough, universal
        # dry-run, live feed toggle, pause/resume (0-API, never click).
        if intent and intent.kind == "guide_next" and self._guide_session is not None:
            self._guide_advance(1)
            return
        if intent and intent.kind == "guide_back" and self._guide_session is not None:
            self._guide_advance(-1)
            return
        if intent and intent.kind == "task_pause" and self._task_busy:
            self.steering.pause()
            self.client.pause_task()
            self.popover.add_step("⏸ Paused — say 'resume' to continue", "#F5A623")
            return
        if intent and intent.kind == "task_resume" and (self._task_busy or self.client.is_paused):
            self.steering.resume()
            self.client.resume_task()
            if self._live_feed is not None:
                try:
                    self._live_feed.resume()
                    self.overlay.set_live_indicator("LIVE")
                except Exception:
                    pass
            self.popover.add_step("▶ Resumed", "#34C77B")
            return
        if intent and intent.kind == "live_feed":
            self.toggle_live_feed(bool(intent.args.get("enabled")))
            return
        if intent and intent.kind == "dry_run":
            self._run_dry_run(str(intent.args.get("task") or ""))
            return
        if intent and intent.kind == "guide_query" and getattr(self.cfg, "guide_mode_enabled", True):
            if self._run_guide_query(str(intent.args.get("query") or "")):
                return
            # Not grounded locally: fall through to existing locator/vision.

        if intent and intent.kind == "icon_action":
            icon_name = str(intent.args["name"])
            do_click = bool(intent.args.get("click"))
            frame_ic = self.capturer.grab(
                "screen", "", self.cfg.frame_max_width, self.cfg.jpeg_quality,
                self.cfg.blackout_password_managers, force_send=True, blocked_apps=self.cfg.blocked_apps,
            )
            if frame_ic is not None:
                from .icon_matcher import match_named_template

                ihit = match_named_template(frame_ic, icon_name, threshold=0.62)
                if ihit:
                    irect, iscore = ihit
                    if do_click and self.cfg.mode == "drive":
                        cx, cy = (irect[0] + irect[2]) // 2, (irect[1] + irect[3]) // 2
                        if self.popover.isVisible():
                            self.popover.hide()
                            time.sleep(0.05)
                        self.drive.click(cx, cy)
                        self.overlay.handle_overlay_event({"kind": "reticle", "x": cx, "y": cy, "label": f"icon:{icon_name}", "color": "#FB7185", "ttl_ms": 1800})
                        self.popover.add_step(f"⚡ Clicked icon:{icon_name} @ ({cx},{cy}) conf={iscore:.2f} · 0 API", "#34C77B")
                    else:
                        self._draw_point_guide(f"icon:{icon_name}", irect, f"Icon ({iscore:.2f})", "#FB7185")
                    self.quota.record_request(self._active_provider, instant=True)
                    self._refresh_quota_ui()
                    return

        if self._last_located and intent and intent.kind == "followup":
            fg_now = frontmost_window()
            cur_hwnd = (fg_now.hwnd if fg_now and fg_now.pid != os.getpid() and fg_now.hwnd else 0) or self._last_user_hwnd
            fresh, _reason = is_followup_fresh(self._last_located, cur_hwnd)
            if not fresh:
                self._last_located = None
                self.popover.add_step("↻ Previous highlighted target expired — locate it again first.", "#F5A623")
                return
            loc = self._last_located
            cx, cy = int(loc["cx"]), int(loc["cy"])
            is_right = "right" in low_txt
            is_double = ("open" in low_txt or "double" in low_txt)
            self.popover.set_task_title(f"{text} → {loc['name']}")
            if self.cfg.mode == "drive":
                if self.popover.isVisible():
                    self.popover.hide()
                    time.sleep(0.05)
                self.drive.click(cx, cy, button="right" if is_right else "left", count=2 if is_double else 1)
                self.overlay.handle_overlay_event({"kind": "reticle", "x": cx, "y": cy, "label": loc["name"], "color": "#34D399", "ttl_ms": 1800})
                self.popover.add_step(f"⚡ {text} → '{loc['name']}' @ ({cx}, {cy}) · 0 API", "#34C77B")
                self.quota.record_request(self._active_provider, instant=True)
                self._refresh_quota_ui()
                append_history({"mode": self.cfg.mode, "line": f"{'double' if is_double else 'click'} {cx} {cy}", "text": text, "sx": cx, "sy": cy, "source": "followup", "status": "ok"})
                return
            elif self.cfg.mode == "dry-run":
                self.overlay.handle_overlay_event({"kind": "ghost_click", "x": cx, "y": cy, "label": loc["name"]})
                self.popover.add_step(f"Dry-run: would act on '{loc['name']}' @ ({cx}, {cy})", "#5B8CFF")
                return

        # 0.89) ZERO-API EXPLORER CONTEXT SHORTCUTS
        if intent and intent.kind == "explorer_shortcut":
            if self._run_explorer_shortcut(low_txt, text):
                return

        # 0.892) QUICK NUMBERED OVERLAY ("show numbers" / "hide numbers" / "click 3")
        num_cmd = parse_number_command(text, active=self.numbers_overlay.active)
        if num_cmd is not None:
            if num_cmd == "show":
                fg_n = frontmost_window()
                t_hwnd = (fg_n.hwnd if fg_n and fg_n.pid != os.getpid() and fg_n.hwnd else 0) or self._last_user_hwnd
                raw_ctrls = scan_window_fast(t_hwnd, max_nodes=512, max_items=48, budget_ms=320) if t_hwnd else None
                if not raw_ctrls:
                    self.popover.add_step("No supported controls found in active window.", "#F5A623")
                    return
                placed = self.numbers_overlay.show_badges(raw_ctrls, ttl_ms=20000)
                self.popover.add_step(f"🔢 Showing {len(placed)} badges — say 'click 1' or 'hide numbers' (20s)", "#D2F56A")
                return
            if num_cmd == "hide":
                self.numbers_overlay.clear_badges()
                self.popover.add_step("Numbers hidden.", "#98A1B3")
                return
            if isinstance(num_cmd, int) and num_cmd > 0:
                badge = self.numbers_overlay.get_badge(num_cmd)
                self.numbers_overlay.clear_badges()
                if badge is not None:
                    if self.cfg.mode == "drive":
                        if self.popover.isVisible():
                            self.popover.hide()
                            time.sleep(0.04)
                        self.drive.click(badge["cx"], badge["cy"])
                        self.popover.add_step(f"⚡ Clicked #{num_cmd} '{badge['name'][:28]}' @ ({badge['cx']},{badge['cy']}) · 0 API", "#34C77B")
                    else:
                        self.overlay.handle_overlay_event({"kind": "reticle", "x": badge["cx"], "y": badge["cy"], "label": badge["name"], "color": "#D2F56A", "ttl_ms": 2000})
                        self.popover.add_step(f"Dry-run: would click #{num_cmd} '{badge['name'][:28]}'", "#5B8CFF")
                    self.quota.record_request(self._active_provider, instant=True)
                    self._refresh_quota_ui()
                    return
                self.popover.add_step(f"No badge #{num_cmd} visible. Say 'show numbers' first.", "#F5A623")
                return
            self.numbers_overlay.clear_badges()
            self.popover.add_step("No matching number. Try 'show numbers'.", "#F5A623")
            return

        # 0.894) RICH NATIVE BROWSER TAB CONTROL (English + Hinglish + Devanagari)
        tab_cmd = parse_tab_command(text)
        if tab_cmd and self.cfg.mode in ("drive", "background"):
            t0_tab = time.monotonic()
            want_br = str(tab_cmd.get("browser") or "").strip()
            t_hwnd = 0
            if want_br:
                hits_br = find_target_windows(want_br)
                if hits_br:
                    t_hwnd = hits_br[0].hwnd
                    if self.popover.isVisible():
                        self.popover.hide()
                    focus_window(t_hwnd)
                    time.sleep(0.04)
            if not t_hwnd:
                fg_t = frontmost_window()
                t_hwnd = (fg_t.hwnd if fg_t and fg_t.pid != os.getpid() and fg_t.hwnd else 0) or self._last_user_hwnd
            ok_t, msg_t = execute_tab_close(t_hwnd, tab_cmd, self.drive)
            lat_tab = (time.monotonic() - t0_tab) * 1000.0
            self.popover.add_step(f"🗂 {msg_t}  ({lat_tab:.0f} ms · 0 API)" if ok_t else f"⚠ {msg_t}", "#34C77B" if ok_t else "#F5A623")
            if ok_t:
                self.quota.record_request(self._active_provider, instant=True)
                self._refresh_quota_ui()
                append_history({"mode": self.cfg.mode, "line": "press ctrl+w" if tab_cmd.get("target") == "current" else f"tab:{tab_cmd.get('target')}", "text": text, "latency_ms": round(lat_tab, 1), "source": "local-tab", "status": "ok"})
            else:
                append_history({"mode": self.cfg.mode, "line": f"tab:{tab_cmd.get('target')}", "text": text, "latency_ms": round(lat_tab, 1), "source": "local-tab", "status": msg_t})
            return

        # 0.896) SWITCH BACK / PREVIOUS APP (0-API)
        if intent and intent.kind == "switch_back":
            prev_app = self.memory.previous_app()
            if prev_app:
                ok_sw, info_sw, _ = switch_or_launch_app(prev_app, verify_launch=False)
                self.popover.add_step(f"⇄ Switched back to {info_sw}" if ok_sw else f"Could not switch to {prev_app}", "#34C77B" if ok_sw else "#F5A623")
                return
            self.drive.press("alt+tab")
            self.popover.add_step("⇄ Alt+Tab", "#34C77B")
            return

        # 0.8961) ZERO SELF COMMANDS ("Click on settings in Zero.", "open api keys in zero") — 0 API!
        if intent and intent.kind == "self_command":
            act = str(intent.args.get("action") or "settings")
            tab_idx = {"settings": 0, "keys": 1, "models": 0, "teach": 5}.get(act, 0)
            self.open_settings(tab_idx)
            self.popover.add_step(f"⚡ Opened Zero {act.title()}  (0 API)", "#34C77B")
            self.quota.record_request(self._active_provider, instant=True)
            self._refresh_quota_ui()
            return

        # 0.8962) PURE CONVERSATIONAL ACKNOWLEDGEMENTS & IDENTITY ("Sahi hai.", "kya naam hai tumhara?") — 0 API!
        if intent and intent.kind == "quick_reply":
            qr = str(intent.args.get("text") or "Ready!")
            self.popover.set_task_title(text)
            self.popover.add_step(f"💬 {qr}  (0 API)", "#749EFF")
            self.overlay.handle_overlay_event({"kind": "answer", "label": qr, "ttl_ms": 5000})
            self._last_reply_text = qr
            if self.cfg.speak_replies:
                self.tts.speak(qr, rate=self.cfg.tts_rate)
            append_history({"mode": self.cfg.mode, "line": f"answer {qr}", "text": text, "latency_ms": 0.5, "source": "local-reply", "status": "ok"})
            return
        if intent and intent.kind == "ack":
            self.popover.add_step(f"💬 Got it! ('{text[:32]}')  · 0 API", "#98A1B3")
            self.overlay.set_state("idle")
            return

        # 0.8963) INSTANT EXACT VOICE MATH (English + Hinglish, zero eval(), zero API!)
        if intent and intent.kind == "voice_math":
            expr = str(intent.args.get("expr") or "")
            res_m = str(intent.args.get("result") or "")
            msg_m = f"{expr} = {res_m}"
            self.popover.set_task_title(text)
            self.popover.add_step(f"🧮 {msg_m}  (0 API)", "#34C77B")
            self.overlay.handle_overlay_event({"kind": "answer", "label": msg_m, "ttl_ms": 7500})
            self._last_reply_text = msg_m
            if self.cfg.speak_replies:
                self.tts.speak(f"Equals {res_m}", rate=self.cfg.tts_rate)
            self.quota.record_request(self._active_provider, instant=True)
            self._refresh_quota_ui()
            append_history({"mode": self.cfg.mode, "line": f"math {msg_m}", "text": text, "latency_ms": 0.5, "source": "local-math", "status": "ok"})
            return

        # 0.8964) LOCAL SELF-DIAGNOSTICS ("check my computer", Opensky PERM-6) — 0 network!
        if intent and intent.kind == "self_check":
            from .skydive_features import run_self_diagnostics

            self.popover.set_task_title("Check my computer")
            self.popover.add_step("🩺 Running local hardware & helper checks...", "#38BDF8")

            def _diag():
                info = run_self_diagnostics()
                summary = (
                    f"UIA: {info['uia_backend']} · Capture: {info['capture']} · "
                    f"Display: {info['desktop']} · Mic: {info['microphone']} · "
                    f"OCR: {info['ocr']} · FFmpeg: {'yes' if info['ffmpeg'] else 'gif-fallback'}"
                )
                self.bridge.say_event.emit(summary)

            threading.Thread(target=_diag, name="ZeroDiag", daemon=True).start()
            return

        # 0.89645) SILENT LOCAL SCREEN RECORDING ("record 5", Opensky REC-1..4: 1–15 s)
        if intent and intent.kind == "record_screen":
            from .skydive_features import record_screen_clip

            secs = int(intent.args.get("seconds") or 5)
            self.popover.set_task_title(f"Record screen ({secs}s)")
            self.popover.add_step(f"● Recording screen silently for {secs}s...", "#F05665")
            self.overlay.set_state("error", f"Recording {secs}s...", ttl_s=float(secs))

            def _rec():
                ok_r, path_or_err = record_screen_clip(seconds=secs)
                if ok_r:
                    self.bridge.say_event.emit(f"Saved silent recording → {Path(path_or_err).name}")
                else:
                    self.bridge.say_event.emit(path_or_err)

            threading.Thread(target=_rec, name="ZeroRec", daemon=True).start()
            return

        # 0.89648) MULTI-WINDOW LAYOUT TILING + UNDO / SWAP (jiwa desktop-voice.js) — 0 API!
        if intent and intent.kind == "layout" and self.cfg.mode in ("drive", "background"):
            import ctypes
            import ctypes.wintypes as wt

            lk = str(intent.args.get("kind") or "")
            u32 = ctypes.windll.user32
            if lk == "undo":
                prev_lay = self._layout_history.pop()
                if prev_lay is None:
                    self.popover.add_step("No previous layout saved to undo.", "#F5A623")
                    return
                for hw, (l, t, r, b) in prev_lay.rects:
                    u32.ShowWindow(int(hw), 9)
                    u32.MoveWindow(int(hw), int(l), int(t), max(200, int(r - l)), max(200, int(b - t)), True)
                self.popover.add_step("⇄ Restored previous window layout  (0 API)", "#34C77B")
                return
            mx, my, mw, mh = monitor_rect_for_window(self._last_user_hwnd) if self._last_user_hwnd else primary_screen_rect()
            if lk == "split":
                w_left = find_target_windows(str(intent.args.get("left") or ""))
                w_right = find_target_windows(str(intent.args.get("right") or ""))
                if w_left and w_right and w_left[0].hwnd != w_right[0].hwnd:
                    self._layout_history.push([(w_left[0].hwnd, w_left[0].rect), (w_right[0].hwnd, w_right[0].rect)])
                    hw_l, hw_r = w_left[0].hwnd, w_right[0].hwnd
                    half_w = mw // 2
                    u32.ShowWindow(hw_l, 9)
                    u32.ShowWindow(hw_r, 9)
                    u32.MoveWindow(hw_l, mx, my, half_w, mh, True)
                    u32.MoveWindow(hw_r, mx + half_w, my, mw - half_w, mh, True)
                    self.popover.add_step(f"⚡ Tiled {w_left[0].exe.removesuffix('.exe')} | {w_right[0].exe.removesuffix('.exe')}  (0 API)", "#34C77B")
                    self.quota.record_request(self._active_provider, instant=True)
                    self._refresh_quota_ui()
                    return
            elif lk == "swap":
                wins_s = list_visible_windows(include_minimized=False)
                if len(wins_s) >= 2:
                    a, b = wins_s[0], wins_s[1]
                    self._layout_history.push([(a.hwnd, a.rect), (b.hwnd, b.rect)])
                    u32.MoveWindow(a.hwnd, b.rect[0], b.rect[1], max(200, b.rect[2] - b.rect[0]), max(200, b.rect[3] - b.rect[1]), True)
                    u32.MoveWindow(b.hwnd, a.rect[0], a.rect[1], max(200, a.rect[2] - a.rect[0]), max(200, a.rect[3] - a.rect[1]), True)
                    self.popover.add_step(f"⇄ Swapped {a.exe.removesuffix('.exe')} ↔ {b.exe.removesuffix('.exe')}  (0 API)", "#34C77B")
                    return

        # 0.89649) BROWSER VOICE / SCROLL PAGES / "A LITTLE MORE" (Opensky CMD-5) — 0 API!
        from .skydive_features import parse_browser_voice

        bv = parse_browser_voice(text, self._last_scroll_dir, time.monotonic() - self._last_scroll_ts)
        if bv is not None and self.cfg.mode in ("drive", "background"):
            t0_bv = time.monotonic()
            if self.popover.isVisible():
                self.popover.hide()
                time.sleep(0.02)
            if self._last_user_hwnd:
                focus_window(self._last_user_hwnd)
            if bv["kind"] == "hotkey":
                self.drive.press(str(bv["combo"]))
                label_bv = str(bv["label"])
            else:
                mx, my, mw, mh = monitor_rect_for_window(self._last_user_hwnd) if self._last_user_hwnd else primary_screen_rect()
                self.drive.scroll(mx + mw // 2, my + mh // 2, dx=0, dy=int(bv["dy"]))
                self._last_scroll_dir = int(bv.get("dir") or (1 if bv["dy"] < 0 else -1))
                self._last_scroll_ts = time.monotonic()
                label_bv = f"Scrolled ({bv['dy']:+d})"
            lat_bv = (time.monotonic() - t0_bv) * 1000.0
            self.popover.add_step(f"⚡ {label_bv}  ({lat_bv:.0f} ms · 0 API)", "#34C77B")
            self.quota.record_request(self._active_provider, instant=True)
            self._refresh_quota_ui()
            append_history({"mode": self.cfg.mode, "line": label_bv, "text": text, "latency_ms": round(lat_bv, 1), "source": "local-scroll", "status": "ok"})
            return

        # 0.8965) BARE "SHOW DESKTOP" / "ON DESKTOP" (never burn a 3s Vision call on stray fragments!)
        if intent and intent.kind == "show_desktop":
            from .win_platform import minimize_all_windows

            t0_sd = time.monotonic()
            if self.popover.isVisible():
                self.popover.hide()
                time.sleep(0.02)
            minimize_all_windows(exclude_pid=os.getpid(), wait_s=0.35)
            lat_sd = (time.monotonic() - t0_sd) * 1000.0
            self.popover.set_task_title(text)
            self.popover.add_step(f"⚡ Showing desktop  ({lat_sd:.0f} ms · 0 API)", "#34C77B")
            self.quota.record_request(self._active_provider, instant=True)
            self._refresh_quota_ui()
            append_history({"mode": self.cfg.mode, "line": "minimize_all", "text": text, "latency_ms": round(lat_sd, 1), "source": "local-desktop", "status": "ok"})
            return

        # 0.8967) FAST BROWSER ADDRESS BAR ("In the address bar type facebook.com" -> 15.1s LLM -> ~35ms 0-API!)
        if intent and intent.kind == "address_bar_write" and self.cfg.mode == "drive":
            t0_ab = time.monotonic()
            ab_text = str(intent.args.get("text") or "").strip()
            fg_ab = frontmost_window()
            ab_hwnd = (fg_ab.hwnd if fg_ab and fg_ab.pid != os.getpid() and fg_ab.hwnd else 0) or self._last_user_hwnd
            if not ab_hwnd or not any(
                (w.exe or "").lower() in ("chrome.exe", "msedge.exe", "brave.exe", "firefox.exe")
                for w in [fg_ab] if w is not None
            ):
                for br_n in ("chrome", "msedge", "brave", "firefox"):
                    bh = find_target_windows(br_n)
                    if bh:
                        ab_hwnd = bh[0].hwnd
                        break
            if ab_hwnd and ab_text:
                if self.popover.isVisible():
                    self.popover.hide()
                    time.sleep(0.02)
                focus_window(ab_hwnd)
                time.sleep(0.03)
                self.drive.press("ctrl+l")
                time.sleep(0.04)
                self.drive.type_text(ab_text, abort_fn=lambda: self._stop_requested, check_hwnd=ab_hwnd)
                self.drive.press("enter")
                lat_ab = (time.monotonic() - t0_ab) * 1000.0
                self.popover.set_task_title(text)
                self.popover.add_step(f"⚡ Address bar → '{ab_text[:32]}'  ({lat_ab:.0f} ms · 0 API)", "#34C77B")
                self.quota.record_request(self._active_provider, instant=True)
                self._refresh_quota_ui()
                append_history({"mode": self.cfg.mode, "line": f'ctrl+l type "{ab_text}" + enter', "text": text, "latency_ms": round(lat_ab, 1), "source": "local-address", "status": "ok"})
                return

        # 0.8968) FAST FORM / GMAIL FIELD WRITER ("In the subject section write resume.", "il subject section right ...") — 0 API!
        if intent and intent.kind == "field_write" and self.cfg.mode == "drive":
            from .uia_fast import find_control_fast

            t0_fw = time.monotonic()
            fg_fw = frontmost_window()
            fw_hwnd = (fg_fw.hwnd if fg_fw and fg_fw.pid != os.getpid() and fg_fw.hwnd else 0) or self._last_user_hwnd
            fw_text = str(intent.args.get("text") or "")
            fw_field = str(intent.args.get("field") or "")
            aliases = list(intent.args.get("aliases") or [fw_field])
            hit_fw = None
            if fw_hwnd and fw_text:
                for alias in aliases:
                    cand = find_control_fast(fw_hwnd, alias, budget_ms=350)
                    if cand and cand.get("rect"):
                        hit_fw = cand
                        break
            if hit_fw is not None:
                fx_c, fy_c = int(hit_fw["cx"]), int(hit_fw["cy"])
                if self.popover.isVisible():
                    self.popover.hide()
                    time.sleep(0.02)
                focus_window(fw_hwnd)
                self.drive.click(fx_c, fy_c)
                time.sleep(0.05)
                if is_secure_field_focused() is True:
                    self.popover.add_step("🔒 Blocked typing into a password field for safety.", "#F5A623")
                    return
                ok_tp, err_tp = self.drive.type_text(fw_text, abort_fn=lambda: self._stop_requested, check_hwnd=fw_hwnd)
                if ok_tp:
                    lat_fw = (time.monotonic() - t0_fw) * 1000.0
                    self.popover.set_task_title(text)
                    self.popover.add_step(f"⚡ Wrote in '{hit_fw['name'][:24]}'  ({lat_fw:.0f} ms · 0 API)", "#34C77B")
                    self.overlay.handle_overlay_event({"kind": "reticle", "x": fx_c, "y": fy_c, "label": fw_field, "color": "#34D399", "ttl_ms": 1600})
                    self.quota.record_request(self._active_provider, instant=True)
                    self._refresh_quota_ui()
                    append_history({"mode": self.cfg.mode, "line": f'field:{fw_field} type [{len(fw_text)} chars]', "text": text, "latency_ms": round(lat_fw, 1), "sx": fx_c, "sy": fy_c, "source": hit_fw.get("source", "uia-fast"), "status": "ok"})
                    return
                self.popover.add_step(f"⏸ Typing stopped ({err_tp}).", "#F5A623")
                return

        # 0.896) 0-API WEB SEARCH + STANDALONE DOUBLE-CLICK
        if intent and intent.kind == "web_search" and self.cfg.mode in ("drive", "background"):
            from .win_platform import open_url_in_browser

            t0 = time.monotonic()
            target_url = str(intent.args.get("url") or "")
            _ok_u, used_browser = open_url_in_browser(target_url, "", new_tab=False)
            lat_ms = (time.monotonic() - t0) * 1000.0
            self.popover.set_task_title(text)
            self.popover.add_step(f"⚡ Searched {intent.args.get('engine')} for '{intent.args.get('query')}'  ({lat_ms:.0f} ms · 0 API)", "#34C77B")
            self.quota.record_request(self._active_provider, instant=True)
            self._refresh_quota_ui()
            append_history({"mode": self.cfg.mode, "line": f"Opened {target_url}", "text": text, "latency_ms": lat_ms, "source": "local-search", "status": "ok"})
            return
        if intent and intent.kind == "double_click" and self.cfg.mode in ("drive", "background"):
            dc_query = str(intent.args.get("query") or "").strip()
            if dc_query and self._execute_desktop_action(dc_query, "open", text):
                return
            self.popover.add_step(f"👁 '{dc_query}' not on desktop icons — checking screen visually...", "#38BDF8")

        # 0.897) DESKTOP-SCOPED ACTIONS ("open X from desktop", "find X on desktop", "minimize all and open X")
        if intent and intent.kind == "desktop_action":
            d_query = str(intent.args.get("query") or "").strip()
            d_action = str(intent.args.get("action") or "open")
            if self._execute_desktop_action(d_query, d_action, text):
                return
            if d_action == "find":
                return
            # Not matched in desktop icons or OCR -> fall through directly to Vision AI on the minimized desktop!
            self.popover.add_step(f"👁 '{d_query}' not in desktop icon labels — checking minimized desktop visually...", "#38BDF8")

        # 0.8975) DIRECT NEW TAB ("open a new tab", "open a new tab in chrome") — 0 API!
        if intent and intent.kind == "new_tab" and self.cfg.mode in ("drive", "background"):
            t0 = time.monotonic()
            browser_q = str(intent.args.get("app") or "").strip()
            if self.popover.isVisible():
                self.popover.hide()
                time.sleep(0.03)
            if browser_q:
                ok_b, info_b, _ = switch_or_launch_app(browser_q, verify_launch=False)
                if ok_b:
                    time.sleep(0.09)
                    self.memory.record_app(info_b.split(" ")[0])
            elif self._last_user_hwnd:
                focus_window(self._last_user_hwnd)
                time.sleep(0.04)
            self.drive.press("ctrl+t")
            lat_ms = (time.monotonic() - t0) * 1000.0
            label = f"New tab in {browser_q}" if browser_q else "New tab"
            self.popover.set_task_title(text)
            self.popover.add_step(f"⚡ {label}  ({lat_ms:.0f} ms · 0 API)", "#34C77B")
            self.quota.record_request(self._active_provider, instant=True)
            self._refresh_quota_ui()
            append_history({"mode": self.cfg.mode, "line": "press ctrl+t", "text": text, "latency_ms": lat_ms, "source": "local-tab", "status": "ok"})
            return

        # 0.8976) DIRECT DOMAIN SEARCH ("search facebook.com", "search github.com for fastapi") — 0 API!
        if intent and intent.kind == "search_domain" and self.cfg.mode in ("drive", "background"):
            import urllib.parse
            import webbrowser

            dom = str(intent.args.get("domain") or "").strip()
            sq = str(intent.args.get("query") or "").strip()
            base_u = dom if dom.lower().startswith(("http://", "https://")) else f"https://{dom}"
            if sq:
                q_enc = urllib.parse.quote_plus(sq)
                target_url = f"https://www.google.com/search?q={urllib.parse.quote_plus(f'site:{dom} {sq}')}" if "youtube" not in dom.lower() else f"https://www.youtube.com/results?search_query={q_enc}"
            else:
                target_url = base_u
            t0 = time.monotonic()
            webbrowser.open_new_tab(target_url)
            lat_ms = (time.monotonic() - t0) * 1000.0
            self.popover.set_task_title(text)
            self.popover.add_step(f"⚡ Opened {target_url}  ({lat_ms:.0f} ms · 0 API)", "#34C77B")
            self.quota.record_request(self._active_provider, instant=True)
            self._refresh_quota_ui()
            append_history({"mode": self.cfg.mode, "line": f"Opened {target_url}", "text": text, "latency_ms": lat_ms, "source": "local-url", "status": "ok"})
            return

        # 0.8976) DIRECT / BROWSER-TARGETED URL ("facebook.com", "facebook.com in chrome", "open a new tab and open facebook.com") — 0 API!
        if intent and intent.kind == "open_url" and self.cfg.mode in ("drive", "background"):
            from .win_platform import open_url_in_browser

            target_url = str(intent.args.get("url") or "").strip()
            target_browser = str(intent.args.get("browser") or "").strip()
            if not target_browser and self._last_user_hwnd:
                try:
                    import ctypes
                    import ctypes.wintypes as wt

                    from .win_platform import _exe_for_pid

                    pid_b = wt.DWORD(0)
                    ctypes.windll.user32.GetWindowThreadProcessId(int(self._last_user_hwnd), ctypes.byref(pid_b))
                    exe_b = _exe_for_pid(pid_b.value).lower()
                    if exe_b in ("chrome.exe", "msedge.exe", "brave.exe", "firefox.exe"):
                        target_browser = exe_b.removesuffix(".exe")
                except Exception:
                    pass
            t0 = time.monotonic()
            wants_nt = bool(intent.args.get("new_tab"))
            _ok_u, used_browser = open_url_in_browser(target_url, target_browser, new_tab=wants_nt)
            lat_ms = (time.monotonic() - t0) * 1000.0
            where = f" in {used_browser}" if used_browser and used_browser != "default" else ""
            self.popover.set_task_title(text)
            self.popover.add_step(f"⚡ Opened {target_url}{where}  ({lat_ms:.0f} ms · 0 API)", "#34C77B")
            self.quota.record_request(self._active_provider, instant=True)
            self._refresh_quota_ui()
            append_history({"mode": self.cfg.mode, "line": f"Opened {target_url}{where}", "text": text, "latency_ms": lat_ms, "source": "local-url", "status": "ok"})
            return

        # 0.8976b) FAST LOCAL WINDOW MINIMIZE / MAXIMIZE / RESTORE — 0 API (<15 ms)!
        if intent and intent.kind == "window_state" and self.cfg.mode in ("drive", "background"):
            from .win_platform import set_window_state

            t0 = time.monotonic()
            w_state = str(intent.args.get("state") or "minimize")
            w_target = str(intent.args.get("target") or "").strip()
            hwnd_w = 0
            label_w = ""
            if w_target:
                hits_ws = find_target_windows(w_target)
                if hits_ws:
                    hwnd_w = hits_ws[0].hwnd
                    label_w = hits_ws[0].exe.removesuffix(".exe") or hits_ws[0].title[:28]
            else:
                fg_ws = frontmost_window()
                if fg_ws and fg_ws.pid != os.getpid():
                    hwnd_w = fg_ws.hwnd
                    label_w = fg_ws.exe.removesuffix(".exe") or fg_ws.title[:28]
                elif self._last_user_hwnd:
                    hwnd_w = self._last_user_hwnd
                    label_w = "active window"
            if hwnd_w and set_window_state(hwnd_w, w_state):
                lat_ms = (time.monotonic() - t0) * 1000.0
                verb_done = {"minimize": "Minimized", "maximize": "Maximized", "restore": "Restored"}.get(w_state, w_state.title())
                self.popover.set_task_title(text)
                self.popover.add_step(f"⚡ {verb_done} {label_w}  ({lat_ms:.0f} ms · 0 API)", "#34C77B")
                self.quota.record_request(self._active_provider, instant=True)
                self._refresh_quota_ui()
                append_history({"mode": self.cfg.mode, "line": f"{w_state} {label_w}", "text": text, "latency_ms": lat_ms, "source": "local-window", "status": "ok"})
                return

        # 0.8977) FAST LOCAL WINDOW CLOSE ("close recycle bin", "close chrome", "close window") — 0 API!
        if intent and intent.kind == "close_window" and self.cfg.mode in ("drive", "background"):
            import ctypes

            t0 = time.monotonic()
            target_w = str(intent.args.get("target") or "").strip()
            matched_hwnd = 0
            matched_label = ""
            if target_w:
                hits_w = find_target_windows(target_w)
                if hits_w:
                    matched_hwnd = hits_w[0].hwnd
                    matched_label = hits_w[0].title[:36] or hits_w[0].exe
            else:
                fg_c = frontmost_window()
                if fg_c and fg_c.pid != os.getpid():
                    matched_hwnd = fg_c.hwnd
                    matched_label = fg_c.title[:36] or fg_c.exe
                elif self._last_user_hwnd:
                    matched_hwnd = self._last_user_hwnd
                    matched_label = "active window"
            if matched_hwnd:
                ctypes.windll.user32.PostMessageW(matched_hwnd, 0x0010, 0, 0)  # WM_CLOSE (never clicks 0,0!)
                lat_ms = (time.monotonic() - t0) * 1000.0
                self.popover.set_task_title(text)
                self.popover.add_step(f"⚡ Closed {matched_label}  ({lat_ms:.0f} ms · 0 API)", "#34C77B")
                self.quota.record_request(self._active_provider, instant=True)
                self._refresh_quota_ui()
                append_history({"mode": self.cfg.mode, "line": f"WM_CLOSE {matched_label}", "text": text, "latency_ms": lat_ms, "source": "local-close", "status": "ok"})
                return

        # 0.8978) FAST DIALOG BUTTON ("yes", "ok", "cancel", "don't save") when a popup dialog is open — 0 API!
        if intent and intent.kind == "dialog_button" and self.cfg.mode == "drive":
            popup_h = find_active_popup_hwnd()
            if popup_h:
                btn_lbl = str(intent.args.get("button") or "")
                hit_b = self.uia.find_element_by_name(popup_h, btn_lbl)
                if hit_b and hit_b.get("rect"):
                    t0 = time.monotonic()
                    bx = (int(hit_b["rect"][0]) + int(hit_b["rect"][2])) // 2
                    by = (int(hit_b["rect"][1]) + int(hit_b["rect"][3])) // 2
                    if self.popover.isVisible():
                        self.popover.hide()
                        time.sleep(0.02)
                    self.drive.click(bx, by)
                    lat_ms = (time.monotonic() - t0) * 1000.0
                    self.popover.add_step(f"⚡ Clicked dialog '{hit_b['name']}' @ ({bx},{by})  ({lat_ms:.0f} ms · 0 API)", "#34C77B")
                    self.quota.record_request(self._active_provider, instant=True)
                    self._refresh_quota_ui()
                    append_history({"mode": self.cfg.mode, "line": f"click {bx} {by}", "text": text, "latency_ms": lat_ms, "sx": bx, "sy": by, "source": "local-dialog", "status": "ok"})
                    return

        # 0.8979) FAST FOCUSED SEARCH ("Search for zero" when Start/search box already focused!) — 0 API!
        if intent and intent.kind == "focused_search" and self.cfg.mode == "drive":
            from .uia_fast import get_focused_field_info

            t0_fs = time.monotonic()
            foc_info = get_focused_field_info()
            if foc_info and foc_info.get("is_field") and not foc_info.get("is_password"):
                sq_text = str(intent.args.get("query") or "")
                if sq_text:
                    if self.popover.isVisible():
                        self.popover.hide()
                        time.sleep(0.02)
                    ok_tp, _ = self.drive.type_text(sq_text, abort_fn=lambda: self._stop_requested)
                    if ok_tp:
                        lat_fs = (time.monotonic() - t0_fs) * 1000.0
                        self.popover.set_task_title(text)
                        self.popover.add_step(f"⚡ Typed '{sq_text[:28]}' in {foc_info.get('name') or 'search'}  ({lat_fs:.0f} ms · 0 API)", "#34C77B")
                        self.quota.record_request(self._active_provider, instant=True)
                        self._refresh_quota_ui()
                        append_history({"mode": self.cfg.mode, "line": f'type "{sq_text}"', "text": text, "latency_ms": round(lat_fs, 1), "source": "local-search", "status": "ok"})
                        return

        # 0.898) OFFLINE DESKTOP RAG (SQLite FTS5 notes & PDF search with citation cards!)
        if intent and intent.kind == "rag_index":
            raw_p = str(intent.args.get("path") or "").strip()
            target_dir = Path(raw_p) if raw_p else (Path.home() / "Documents")
            f_cnt, c_cnt = self.rag.index_folder(target_dir)
            self.popover.add_step(f"📚 Indexed {f_cnt} file(s) ({c_cnt} chunks) from {target_dir.name}", "#34C77B")
            return
        if intent and intent.kind == "rag_search":
            rq = str(intent.args.get("query") or "")
            hits = self.rag.search(rq, k=3)
            if not hits:
                self.popover.add_step(f"📚 No indexed notes matched '{rq}'. Say 'index folder <path>' first.", "#F5A623")
                return
            self.popover.set_task_title(f"Notes: {rq}")
            for h in hits:
                self.popover.add_citation_card(h["source"], h["text"])
            self._last_reply_text = hits[0]["text"][:220]
            self.quota.record_request(self._active_provider, instant=True)
            self._refresh_quota_ui()
            return

        # 0.9) LIVE SCREEN MAP INSPECTOR: "inspect screen" / "show screen map" / "what can you see"
        if low_txt in ("inspect screen", "show screen map", "screen map", "show elements", "show boxes"):
            self.inspect_screen_map()
            return

        # 0.92) SEMANTIC SCREEN INVENTORY (0-API): "what is on my screen" / "list files" / "list options"
        if low_txt in (
            "what is on my screen", "whats on my screen", "what's on my screen",
            "what can you see", "list files", "list folders", "list options", "describe screen",
        ):
            self.describe_screen_inventory()
            return

        # 1) POINTER-FIRST VISUAL LOCATOR ("show me recycle bin with pointer", "where is X", "locate X"):
        #    Checks visible screen FIRST (points real Windows pointer + reticle!),
        #    and if NOT visibly on screen, automatically falls back to Guide mode!
        from .local_router import clean_locate_query, strip_voice_fillers

        clean_spoken = strip_voice_fillers(text)
        guide_m = _re.search(
            r"(?:(how\s+to\s+(?:open|launch|start|find))|where\s+is|show\s+me(?:\s+where)?|point\s+(?:to|at|on)|locate)\s+(.+)",
            clean_spoken,
            _re.I,
        )
        if guide_m:
            is_how_to = bool(guide_m.group(1))
            app_query = clean_locate_query(guide_m.group(2))
            if app_query and self._locate_visible_target(app_query, allow_start_fallback=True, allow_scroll=not is_how_to):
                self.popover.set_task_title(text)
                self.popover.add_step(f"▶ {text}", "#F2F4F8")
                self.quota.record_request(self._active_provider, instant=True)
                self._refresh_quota_ui()
                return
            # Not found by local layers or Start/Taskbar guide -> fall through cleanly to Vision AI in guide mode!

        # 2) SMART LOCAL APP OPEN (URLs & compound tab+URL already handled by intent.kind == "open_url"!)
        open_m = _re.match(r"^(?:open|launch|start)\s+(.+)$", clean_spoken, _re.I)
        if open_m and not _re.match(r"^(https?://|mailto:)", open_m.group(1).strip(), _re.I):
            app_query = open_m.group(1).strip(" ?.!'\"")
            self.popover.set_task_title(text)
            self.popover.add_step(f"▶ {text}", "#F2F4F8")
            if self.cfg.mode == "dry-run":
                if self._show_visual_app_guide(app_query):
                    self.popover.add_step(f'Dry-run preview: would open "{app_query}"', "#5B8CFF")
                    self.quota.record_request(self._active_provider, instant=True)
                    self._refresh_quota_ui()
                    return
            elif self.cfg.mode in ("drive", "background"):
                t0 = time.monotonic()
                launched, info, kind = switch_or_launch_app(app_query, verify_launch=True)
                if launched:
                    lat_ms = (time.monotonic() - t0) * 1000.0
                    self.memory.record_app(info.split(" ")[0])
                    verb_lbl = "Switched to" if kind == "switched" else "Opened"
                    self.popover.add_step(f"✓ {verb_lbl} {info}  ({lat_ms:.0f} ms · free instant)", "#34C77B")
                    self.overlay.set_state("done", f"{verb_lbl} {info[:28]}", ttl_s=2.2)
                    self.quota.record_request(self._active_provider, instant=True)
                    self._refresh_quota_ui()
                    append_history({"mode": self.cfg.mode, "line": f'open "{info}"', "text": text, "latency_ms": lat_ms, "status": "ok" if (kind == "switched" or "verified open" in info) else "launched_unverified", "verified": kind == "switched" or "verified open" in info})
                    if self.cfg.speak_replies:
                        self.tts.speak(f"{verb_lbl} {info.split(' (')[0]}", rate=self.cfg.tts_rate)
                    return

        # 3) SMART "WRITE / TYPE <text> IN <app>": ALWAYS focuses the requested app (never Zero!)
        write_m = _re.match(r"^(?:write|type|put|paste)\s+(.+?)\s+(?:in|into|inside|on)\s+([a-zA-Z0-9 ._-]+)$", text.strip(), _re.I)
        if write_m and self.cfg.mode in ("drive", "background"):
            content = write_m.group(1).strip().strip('"').strip("'")
            app_name = write_m.group(2).strip(" ?.!'\"")
            self.popover.set_task_title(text)
            self.popover.add_step(f"▶ {text}", "#F2F4F8")
            if self.popover.isVisible():
                self.popover.hide()
            if self._focus_target_app_for_writing(app_name):
                fg = frontmost_window()
                if fg is None or fg.pid != os.getpid():
                    if is_secure_field_focused() is True:
                        self.popover.add_step("🔒 Blocked typing into a password field for safety.", "#F5A623")
                        return
                    chk_hwnd = fg.hwnd if fg else 0
                    ok_tp, err_tp = self.drive.type_text(content, abort_fn=lambda: self._stop_requested, check_hwnd=chk_hwnd)
                    if not ok_tp:
                        self.popover.add_step(f"⏸ Typing stopped ({err_tp}).", "#F5A623")
                        return
                    self.popover.add_step(f"✓ Wrote text in {app_name} (free instant)", "#34C77B")
                    self.overlay.set_state("done", f"Wrote in {app_name}", ttl_s=2.0)
                    self.quota.record_request(self._active_provider, instant=True)
                    self._refresh_quota_ui()
                    append_history({"mode": self.cfg.mode, "line": f'type [{len(content)} chars] in {app_name}', "text": f"write in {app_name}", "latency_ms": 0.0, "status": "ok"})
                    return

        # 3.5) ZERO-API SMART ACTIONS (#4 Universal UIA Clicker, #6 System/Context, #8 Clipboard AI, #12 App Power Modes, #13 Media/Volume/Search)
        handled, summary = try_smart_local_action(
            text=text,
            mode=self.cfg.mode,
            uia=self.uia,
            drive=self.drive,
            last_user_hwnd=self._last_user_hwnd,
            clipboard_last_url=self.clipboard_mgr.last_url(),
            clipboard_latest=self.clipboard_mgr.latest(),
            on_say=lambda s: self.bridge.say_event.emit(s),
            on_overlay=lambda evt: self.bridge.overlay_event.emit(evt),
        )
        if handled:
            self.memory.record(text, summary)
            self.popover.set_task_title(text)
            self.popover.add_step(f"⚡ {summary}", "#34C77B")
            self.overlay.set_state("done", summary[:36], ttl_s=1.8)
            self.quota.record_request(self._active_provider, instant=True)
            self._refresh_quota_ui()
            append_history({"mode": self.cfg.mode, "line": summary, "text": text, "latency_ms": 0.0, "status": "ok"})
            return

        # Forward to Gemini Live if Live session is running!
        if self.gemini_live.is_running and not text.lower().startswith(("stop", "cancel")):
            self.gemini_live.send_text(text)
            self.popover.add_step(f"🔴 Sent to Live: {text}", "#E13C55")
            return

        # Dual-Profile Model Routing tag (#3)
        profile = pick_model_profile(text) if self.cfg.dual_routing else "fast"
        if profile == "reasoning":
            self.popover.add_step("🧠 Routing to reasoning profile", "#8B5CF6")

        # Keep Zero out of focus before Drive actions so it NEVER types into itself!
        if self.cfg.mode == "drive" and self.popover.isVisible():
            self.popover.hide()
            if self._last_user_hwnd:
                focus_window(self._last_user_hwnd)
                time.sleep(0.04)

        # Strictly Free Mode check before sending
        ok, err = self.cfg.validate_strict_free()
        if not ok:
            self.popover.add_step(f"⛔ {err}", "#F05665")
            return

        vendor, _ = split_provider(self._active_provider)
        if vendor != "fake" and not has_key(vendor):
            self.popover.add_step(f"⚠ No API key for {vendor}. Open API Keys to add a free key!", "#F5A623")
            self.open_settings(1)
            return

        if not self.client.connected:
            self.popover.add_step("⚠ Connecting to brain first — please retry in a moment.", "#F5A623")
            self.restart_brain_async()
            return

        if not self._check_app_permission():
            return
        self.steering.begin_task(text)
        self.popover.set_task_title(text)
        self.popover.add_step(f"▶ {text}", "#F2F4F8")
        self.overlay.set_state("thinking", "Thinking...")
        self.hooks.detect_takeover = self.cfg.mode == "drive" and getattr(self.cfg, "touch_pause_enabled", True)

        # Heuristic for free instant commands vs API request
        low = text.lower()
        is_instant = any(low.startswith(p) for p in ("scroll ", "next tab", "previous tab", "zoom ", "press ", "open ", "click", "again"))
        self.quota.record_request(self._active_provider, instant=is_instant)
        self._refresh_quota_ui()
        self.client.send_task(text)

    def stop_all(self) -> None:
        self.steering.request_stop()
        self.client.pause_event.clear()
        self._stop_requested = True
        self._cancel_event.set()
        self.tts.stop()
        self.drive.release_all()
        self.hooks.detect_takeover = False
        self.confirm_pill.hide()
        self.client.send_escape_stop()
        self.overlay.set_state("paused", "Stopped (Esc×2)", ttl_s=2.0)
        self.popover.set_status("Stopped", "#F5A623", busy=False)
        self._last_status_text = "Stopped"
        self.remote.set_status("Stopped")
        self.popover.add_step("■ Stopped by user", "#F5A623")
        self.tray.setIcon(make_app_icon("paused"))

    def _handle_takeover(self) -> None:
        if not self.hooks.detect_takeover:
            return
        self.drive.release_all()
        self.hooks.detect_takeover = False
        if getattr(self.cfg, "touch_pause_enabled", True) and self._task_busy:
            # Touch-to-pause: hold the task, don't kill it. Live feed pauses too.
            self.steering.pause()
            self.client.pause_task()
            if self._live_feed is not None:
                try:
                    self._live_feed.pause()
                except Exception:
                    pass
                self.overlay.set_live_indicator("LIVE PAUSED")
            self.overlay.set_state("paused", "You took over", ttl_s=2.2)
            self.popover.set_status("Paused (you took over)", "#F5A623", busy=True)
            self.popover.add_step("⏸ Touch-pause — say 'resume' to continue, Esc×2 to stop", "#F5A623")
            return
        self._stop_requested = True
        self.client.send_takeover()
        self.overlay.set_state("paused", "You took over", ttl_s=2.2)
        self.popover.set_status("Paused (you took over)", "#F5A623", busy=False)
        self.popover.add_step("⏸ Paused — mouse/keyboard moved", "#F5A623")

    # ---------------- Voice ----------------
    def toggle_mic(self) -> None:
        # Poll clipboard history safely (#8)
        self.clipboard_mgr.poll_qt(self.qt_app.clipboard())
        # Smart Battery / Idle Power Guard (#25)
        pwr = self.power_guard.evaluate(self.cfg.frame_fps)
        if pwr["mode"] != self._last_power_mode:
            self._last_power_mode = pwr["mode"]
            if pwr["mode"] == "low_battery":
                self.popover.add_step(f"🔋 Low battery ({pwr['battery_pct']}%) — lowered capture rate to save power", "#F5A623")
        # Sync floating mini-dock state (#14)
        listening = self.mic.is_recording or self.always_listener.speaking_now
        lvl = self.mic.level if self.mic.is_recording else self.always_listener.level
        self.mini_dock.set_state(self.cfg.mode, listening=listening, level=lvl)
        if self.mic.is_recording:
            self._stop_mic_and_transcribe()
        else:
            self._start_mic()

    def _run_explorer_shortcut(self, low_txt: str, orig_text: str) -> bool:
        """Zero-API Explorer shortcuts: terminal here, open in VS Code, copy folder path."""
        import shutil
        import subprocess
        from .screen_map import detect_explorer_folder_path

        fg = frontmost_window()
        target_hwnd = (fg.hwnd if fg and fg.pid != os.getpid() and fg.hwnd else 0) or self._last_user_hwnd
        folder = detect_explorer_folder_path(target_hwnd) if target_hwnd else ""
        if not folder or not os.path.isdir(folder):
            if low_txt == "copy path":
                return False  # let non-Explorer "copy path" fall through
            self.popover.add_step("Open a File Explorer folder first to use this shortcut.", "#F5A623")
            return True

        self.popover.set_task_title(orig_text)
        if "copy" in low_txt:
            self.qt_app.clipboard().setText(folder)
            self.popover.add_step(f"📋 Copied folder path: {folder} · 0 API", "#34C77B")
            self.quota.record_request(self._active_provider, instant=True)
            self._refresh_quota_ui()
            append_history({"mode": self.cfg.mode, "line": f'copy "{folder}"', "text": orig_text, "source": "explorer", "status": "ok"})
            return True

        if "vs code" in low_txt or "vscode" in low_txt:
            code_bin = shutil.which("code") or shutil.which("code.cmd")
            if not code_bin:
                self.popover.add_step("VS Code CLI ('code') was not found on PATH.", "#F5A623")
                return True
            subprocess.Popen([code_bin, folder], cwd=folder, shell=False)
            self.popover.add_step(f"⚡ Opened VS Code in {folder} · 0 API", "#34C77B")
        else:
            if "cmd" in low_txt:
                subprocess.Popen(["cmd.exe"], cwd=folder, shell=False)
            elif "powershell" in low_txt:
                subprocess.Popen(["powershell.exe", "-NoExit"], cwd=folder, shell=False)
            else:
                wt_bin = shutil.which("wt") or shutil.which("wt.exe")
                if wt_bin:
                    subprocess.Popen([wt_bin, "-d", folder], shell=False)
                else:
                    subprocess.Popen(["powershell.exe", "-NoExit"], cwd=folder, shell=False)
            self.popover.add_step(f"⚡ Opened terminal in {folder} · 0 API", "#34C77B")

        self.quota.record_request(self._active_provider, instant=True)
        self._refresh_quota_ui()
        append_history({"mode": self.cfg.mode, "line": f'shortcut "{folder}"', "text": orig_text, "source": "explorer", "status": "ok"})
        return True

    def _draw_point_guide(
        self,
        name: str,
        rect: tuple[int, int, int, int],
        source: str,
        color: str = "#34D399",
        target_hwnd: int = 0,
        move_pointer: bool = True,
    ) -> None:
        cx = (rect[0] + rect[2]) // 2 + int(self.cfg.pointer_offset_x)
        cy = (rect[1] + rect[3]) // 2 + int(self.cfg.pointer_offset_y)
        self._last_located = {
            "name": name,
            "rect": rect,
            "cx": cx,
            "cy": cy,
            "source": source,
            "ts": time.monotonic(),
            "hwnd": int(target_hwnd or self._last_user_hwnd or 0),
        }
        self.memory.record(f"locate {name}", f"Found {name} @ ({cx},{cy}) via {source}")
        # Move the real Windows pointer onto visible targets when requested (Drive mode!)
        if move_pointer and getattr(self.cfg, "mode", "drive") == "drive":
            try:
                if hasattr(self, "hooks"):
                    self.hooks.notify_synthetic_input(0.45)
                self.drive.move(cx, cy)
            except Exception:
                pass
        mx, my, mw, mh = monitor_rect_for_window(target_hwnd) if target_hwnd else primary_screen_rect()
        start_x = mx + mw // 2
        start_y = my + max(140, mh // 2 - 40)
        msg = f'Found "{name}" ({source} · {cx}, {cy}). Say "open it" to open.'
        self.overlay.handle_overlay_event({"kind": "clear"})
        self.overlay.handle_overlay_event({"kind": "highlight", "rect": rect, "label": name, "color": color, "ttl_ms": 9500})
        self.overlay.handle_overlay_event({"kind": "reticle", "x": cx, "y": cy, "label": f"{name} ({cx},{cy})", "color": color, "ttl_ms": 9500})
        self.overlay.handle_overlay_event({"kind": "arrow", "x1": start_x, "y1": start_y, "x2": cx, "y2": max(my + 10, rect[1] - 6), "label": name, "color": color, "ttl_ms": 9500})
        self.overlay.handle_overlay_event({"kind": "move_companion", "x": cx, "y": cy, "label": name, "ghost": False})
        self.overlay.handle_overlay_event({"kind": "answer", "label": msg, "ttl_ms": 9500})
        self.popover.add_step(f"🎯 {name} @ ({cx}, {cy}) · {source}", "#34C77B")
        self._last_reply_text = msg
        if self.cfg.speak_replies:
            self.tts.speak(f"Found {name} right here.", rate=self.cfg.tts_rate)

    def _on_map_element_action(self, el: Any, verb: str) -> None:
        """Execute direct click/double/right from ScreenMapOverlay (zero vision tokens!)."""
        if el.source == "dom" and el.selector and verb == "click" and self.cfg.cdp_enabled:
            from .browser_dom import cdp_click

            ok, _msg = cdp_click(el.selector, port=self.cfg.cdp_port)
            if ok:
                self.popover.add_step(f"⚡ DOM click #{el.id} ({el.selector[:36]}) · 0 API", "#A78BFA")
                return
        if self.cfg.mode != "drive":
            self.overlay.handle_overlay_event({"kind": "reticle", "x": el.cx, "y": el.cy, "label": el.text[:28], "color": "#38BDF8", "ttl_ms": 2500})
            self.popover.add_step(f"Map highlighted #{el.id} @ ({el.cx}, {el.cy}) (switch to Drive to click)", "#38BDF8")
            return
        if self.popover.isVisible():
            self.popover.hide()
            time.sleep(0.04)
        self.drive.click(el.cx, el.cy, button="right" if verb == "right" else "left", count=2 if verb == "double" else 1)
        self.overlay.handle_overlay_event({"kind": "reticle", "x": el.cx, "y": el.cy, "label": el.text[:28], "color": "#34D399", "ttl_ms": 1800})
        self.popover.add_step(f"⚡ Map {verb} #{el.id} [{el.source}] @ ({el.cx}, {el.cy}) · 0 API", "#34C77B")
        append_history({"mode": "drive", "line": f"{verb} {el.cx} {el.cy}", "text": f"map {verb} {el.text[:30]}", "sx": el.cx, "sy": el.cy, "source": el.source, "status": "ok"})

    def _execute_desktop_action(self, query: str, action: str, raw_text: str) -> bool:
        """Minimize all windows cleanly, scan desktop icons (+ OCR fallback), and highlight or open the target."""
        from .screen_map import match_elements, ocr_frame_to_elements, score_text_match
        from .win_platform import minimize_all_windows

        t0 = time.monotonic()
        clean_q = (query or "").strip().strip('"').strip("'").rstrip("?.!")
        if not clean_q:
            return False

        self.popover.set_task_title(raw_text)
        if self.popover.isVisible():
            self.popover.hide()
            time.sleep(0.03)
        minimize_all_windows(exclude_pid=os.getpid(), wait_s=0.45)

        from .uia_fast import scan_desktop_icons_fast

        icons = scan_desktop_icons_fast()
        if icons is None:
            icons = self.uia.scan_desktop_icons()
        best_hit: Optional[dict[str, Any]] = None
        best_score = 0
        for item in icons:
            nm = str(item.get("name") or "")
            stem = os.path.splitext(nm)[0]
            sc = max(score_text_match(nm, clean_q), score_text_match(stem, clean_q))
            if sc > best_score and sc >= 55:
                best_score = sc
                best_hit = {**item, "source": "desktop-icon", "score": sc}

        # Fallback: offline OCR on the cleanly revealed desktop
        if best_hit is None:
            frame = self.capturer.grab(
                "screen", "", self.cfg.frame_max_width, self.cfg.jpeg_quality,
                self.cfg.blackout_password_managers, force_send=True, blocked_apps=self.cfg.blocked_apps,
            )
            if frame is not None:
                ocr_els = ocr_frame_to_elements(frame, include_words=True)
                ocr_hits = match_elements(ocr_els, clean_q, min_score=55)
                if ocr_hits:
                    el = ocr_hits[0][1]
                    best_hit = {
                        "name": el.text[:60],
                        "rect": el.rect,
                        "cx": el.cx,
                        "cy": el.cy,
                        "source": "desktop-ocr",
                        "score": int(ocr_hits[0][0]),
                    }

        if best_hit is None:
            if action == "find":
                self.popover.add_step(f"🔍 Minimized all windows — checked {len(icons)} desktop icons & OCR, '{clean_q}' not found.", "#F5A623")
            return False

        cx, cy = int(best_hit["cx"]), int(best_hit["cy"])
        rect = tuple(int(v) for v in best_hit["rect"])
        src = str(best_hit["source"])
        fg_after = frontmost_window()
        self._last_located = {
            "name": best_hit["name"],
            "rect": rect,
            "cx": cx,
            "cy": cy,
            "hwnd": int(fg_after.hwnd) if fg_after else 0,
            "source": src,
            "ts": time.monotonic(),
        }
        lat_ms = (time.monotonic() - t0) * 1000.0

        if action == "open" and self.cfg.mode == "drive":
            self.drive.click(cx, cy, button="left", count=2)
            self.overlay.handle_overlay_event({"kind": "reticle", "x": cx, "y": cy, "label": best_hit["name"], "color": "#34D399", "ttl_ms": 2200})
            self.popover.add_step(f"⚡ Minimized apps & opened '{best_hit['name']}' from desktop @ ({cx},{cy}) · {src} ({lat_ms:.0f} ms · 0 API)", "#34C77B")
            self.overlay.set_state("done", f"Opened {best_hit['name'][:26]}", ttl_s=2.0)
            append_history({
                "mode": self.cfg.mode,
                "line": f"double {cx} {cy}",
                "text": raw_text,
                "latency_ms": round(lat_ms, 1),
                "sx": cx,
                "sy": cy,
                "source": src,
                "status": "ok",
                "verified": True,
            })
            if self.cfg.speak_replies:
                self.tts.speak(f"Opened {best_hit['name']} from desktop.", rate=self.cfg.tts_rate)
        else:
            self._draw_point_guide(best_hit["name"], rect, f"Desktop ({src})", "#38BDF8")
            self.popover.add_step(f"🎯 Minimized apps & found '{best_hit['name']}' on desktop @ ({cx},{cy}) ({lat_ms:.0f} ms · 0 API)", "#34C77B")

        self.quota.record_request(self._active_provider, instant=True)
        self._refresh_quota_ui()
        return True

    def _locate_single_pass(self, clean_q: str, target_hwnd: int) -> bool:
        from .screen_map import build_scene_map, match_elements, resolve_spatial_query

        # 0. Relative spatial queries ("button next to Email", "item below Downloads")
        fg = frontmost_window()
        if any(k in clean_q.lower() for k in ("next to", "beside", "right of", "left of", "below", "under", "above")):
            frame_sp = self.capturer.grab(
                "screen", "", self.cfg.frame_max_width, self.cfg.jpeg_quality,
                self.cfg.blackout_password_managers, force_send=True, blocked_apps=self.cfg.blocked_apps,
            )
            els_sp = build_scene_map(
                self.uia, frame_sp, active_hwnd=target_hwnd,
                include_desktop=True, include_taskbar=True, include_ocr=True,
                include_dom=self.cfg.cdp_enabled, cdp_port=self.cfg.cdp_port,
                active_exe=(fg.exe if fg else ""), active_title=(fg.title if fg else ""),
                active_rect=(fg.rect if fg else None), include_icons=self.cfg.enable_icon_matching,
            )
            sp_hit = resolve_spatial_query(els_sp, clean_q)
            if sp_hit:
                el = sp_hit[1]
                self._draw_point_guide(el.text[:48], el.rect, f"Spatial {el.source}", "#A78BFA", target_hwnd=target_hwnd)
                return True

        # 1. Exact Browser DOM lookup via loopback CDP (when active window is Chromium/Edge)
        if self.cfg.cdp_enabled and fg is not None:
            try:
                from .browser_dom import is_browser_exe, scan_active_browser_dom

                if is_browser_exe(fg.exe):
                    dom_els, _ = scan_active_browser_dom(port=self.cfg.cdp_port, win_rect=fg.rect, active_title=fg.title)
                    dhits = match_elements(dom_els, clean_q, min_score=55)
                    if dhits:
                        el = dhits[0][1]
                        self._draw_point_guide(el.text[:48], el.rect, f"DOM {el.role}", "#A78BFA", target_hwnd=target_hwnd)
                        return True
            except Exception:
                pass

        if target_hwnd:
            from .uia_fast import find_control_fast

            hit_fast = find_control_fast(target_hwnd, clean_q, budget_ms=380)
            if hit_fast and hit_fast.get("rect"):
                self._draw_point_guide(
                    str(hit_fast["name"]),
                    tuple(int(v) for v in hit_fast["rect"]),
                    f"{hit_fast.get('source', 'UIA')} {hit_fast.get('role', '')}".strip(),
                    "#34D399",
                    target_hwnd=target_hwnd,
                    move_pointer=True,
                )
                return True
            hit_u = self.uia.find_element_by_name(target_hwnd, clean_q)
            if hit_u:
                self._draw_point_guide(hit_u["name"], hit_u["rect"], f"UIA {hit_u['role']}", "#34D399", target_hwnd=target_hwnd)
                return True

        # Desktop icon check via fast C# daemon (4.3x faster than Python COM!)
        from .screen_map import score_text_match
        from .uia_fast import scan_desktop_icons_fast
        from .win_platform import is_desktop_foreground

        desk_icons = scan_desktop_icons_fast()
        if desk_icons is None:
            desk_icons = self.uia.scan_desktop_icons()
        hit_d = None
        best_ds = 0
        for item in desk_icons:
            nm = str(item.get("name") or "")
            stem = os.path.splitext(nm)[0]
            sc = max(score_text_match(nm, clean_q), score_text_match(stem, clean_q))
            if sc > best_ds and sc >= 55:
                best_ds = sc
                hit_d = {**item, "score": sc}
        if hit_d:
            # Verify whether the icon is actually visible right now (not buried under an open window!)
            dcx, dcy = int(hit_d["cx"]), int(hit_d["cy"])
            is_visible_now = is_desktop_foreground()
            if not is_visible_now and sys.platform == "win32":
                try:
                    import ctypes
                    import ctypes.wintypes as wt

                    hit_h = ctypes.windll.user32.WindowFromPoint(wt.POINT(dcx, dcy))
                    if hit_h:
                        root_h = int(ctypes.windll.user32.GetAncestor(hit_h, 2) or hit_h)
                        cbuf = ctypes.create_unicode_buffer(64)
                        ctypes.windll.user32.GetClassNameW(root_h, cbuf, 64)
                        is_visible_now = cbuf.value in ("Progman", "WorkerW", "SysListView32")
                except Exception:
                    is_visible_now = False
            if is_visible_now:
                self._draw_point_guide(hit_d["name"], tuple(hit_d["rect"]), "Desktop", "#38BDF8", target_hwnd=target_hwnd, move_pointer=True)
                return True
            # Hidden behind another window -> use Guide instead of moving pointer onto the wrong window!
            guide_msg = f'"{hit_d["name"]}" is on your Desktop behind this window. Say "open {hit_d["name"]} from desktop" or press Win+D.'
            self.overlay.handle_overlay_event({"kind": "clear"})
            self.overlay.handle_overlay_event({"kind": "answer", "label": guide_msg, "ttl_ms": 8000})
            self.popover.add_step(f"🧭 Guide: {guide_msg}", "#F5A623")
            self._last_reply_text = guide_msg
            if self.cfg.speak_replies:
                self.tts.speak(f"{hit_d['name']} is on your desktop behind this window.", rate=self.cfg.tts_rate)
            return True

        hit_tb = self.uia.find_taskbar_app(clean_q)
        if hit_tb:
            tb_name = hit_tb["name"].split(" - ")[0].strip()
            self._draw_point_guide(tb_name, hit_tb["rect"], "Taskbar", "#38BDF8", target_hwnd=target_hwnd)
            return True

        frame = self.capturer.grab(
            "screen", "", self.cfg.frame_max_width, self.cfg.jpeg_quality,
            self.cfg.blackout_password_managers, force_send=True, blocked_apps=self.cfg.blocked_apps,
        )
        if frame is not None:
            from .screen_map import ocr_frame_to_elements

            ocr_els = ocr_frame_to_elements(frame, include_words=True)
            matches = match_elements(ocr_els, clean_q, min_score=55)
            if matches:
                best = matches[0][1]
                self._draw_point_guide(best.text[:48], best.rect, "OCR", "#D2F56A", target_hwnd=target_hwnd)
                return True
        return False

    def _locate_visible_target(self, query: str, allow_start_fallback: bool = False, allow_scroll: bool = True) -> bool:
        """Multi-layer visual lookup with auto-scroll search loop (up to 3 viewports)."""
        clean_q = (query or "").strip().strip('"').strip("'").rstrip("?.!")
        if not clean_q:
            return False

        fg = frontmost_window()
        target_hwnd = (
            find_active_popup_hwnd()
            or (fg.hwnd if fg and fg.pid != os.getpid() and fg.hwnd else 0)
            or self._last_user_hwnd
        )

        # Pass 0: current viewport
        if self._locate_single_pass(clean_q, target_hwnd):
            return True

        # Auto-scroll search loop when target may be slightly below the fold in Explorer/browser
        if allow_scroll and target_hwnd and self.cfg.mode == "drive" and not self._cancel_event.is_set():
            if self.popover.isVisible():
                self.popover.hide()
            focus_window(target_hwnd)
            for _step in range(3):
                if self._cancel_event.is_set():
                    break
                mx, my, mw, mh = monitor_rect_for_window(target_hwnd)
                self.drive.scroll(mx + mw // 2, my + mh // 2, dx=0, dy=-6)
                time.sleep(0.32)
                if self._locate_single_pass(clean_q, target_hwnd):
                    return True

        if allow_start_fallback:
            return self._show_visual_app_guide(clean_q)
        return False

    def describe_screen_inventory(self) -> None:
        """Zero-API semantic summary of all visible files, folders, options, buttons, and OCR text."""
        self.popover.add_step("👁 Reading visible files, folders & options...", "#38BDF8")

        def _worker():
            from .screen_map import (
                build_scene_map,
                detect_explorer_folder_path,
                format_scene_summary,
            )

            fg = frontmost_window()
            popup_hwnd = find_active_popup_hwnd()
            target_hwnd = (
                popup_hwnd
                or (fg.hwnd if fg and fg.pid != os.getpid() and fg.hwnd else 0)
                or self._last_user_hwnd
            )
            frame = self.capturer.grab(
                "screen", "", self.cfg.frame_max_width, self.cfg.jpeg_quality,
                self.cfg.blackout_password_managers, force_send=True, blocked_apps=self.cfg.blocked_apps,
            )
            elements = build_scene_map(
                self.uia, frame, active_hwnd=target_hwnd,
                include_desktop=True, include_taskbar=True, include_ocr=True,
                include_dom=self.cfg.cdp_enabled, cdp_port=self.cfg.cdp_port,
                active_exe=(fg.exe if fg else ""), active_title=(fg.title if fg else ""),
                active_rect=(fg.rect if fg else None), include_icons=self.cfg.enable_icon_matching,
            )
            folder = detect_explorer_folder_path(target_hwnd) if (not popup_hwnd and fg and "explorer" in (fg.exe or "").lower()) else ""
            summary = format_scene_summary(elements, active_folder=folder, max_per_group=10)
            self._last_reply_text = summary
            self.bridge.say_event.emit(summary)

        threading.Thread(target=_worker, name="ZeroInventory", daemon=True).start()

    def inspect_screen_map(self) -> None:
        """Launch interactive click-to-inspect & click-to-act Screen Map overlay (DOM + UIA + Desktop + Taskbar + OCR + Icon)."""
        self.popover.add_step("🗺 Scanning DOM + UIA + Desktop + Taskbar + OCR + Icons...", "#38BDF8")

        def _worker():
            from .screen_map import build_scene_map

            fg = frontmost_window()
            target_hwnd = (
                find_active_popup_hwnd()
                or (fg.hwnd if fg and fg.pid != os.getpid() and fg.hwnd else 0)
                or self._last_user_hwnd
            )
            frame = self.capturer.grab(
                "screen", "", self.cfg.frame_max_width, self.cfg.jpeg_quality,
                self.cfg.blackout_password_managers, force_send=True, blocked_apps=self.cfg.blocked_apps,
            )
            elements = build_scene_map(
                self.uia,
                frame,
                active_hwnd=target_hwnd,
                include_desktop=True,
                include_taskbar=True,
                include_ocr=True,
                include_dom=self.cfg.cdp_enabled,
                cdp_port=self.cfg.cdp_port,
                active_exe=(fg.exe if fg else ""),
                active_title=(fg.title if fg else ""),
                active_rect=(fg.rect if fg else None),
                include_icons=self.cfg.enable_icon_matching,
            )
            counts: dict[str, int] = {"dom": 0, "uia": 0, "desktop": 0, "taskbar": 0, "ocr": 0, "icon": 0}
            for el in elements:
                counts[el.source] = counts.get(el.source, 0) + 1
            summary = (
                f"Map: {len(elements)} (DOM {counts['dom']} · UIA {counts['uia']} · "
                f"Desk {counts['desktop']} · TB {counts['taskbar']} · OCR {counts['ocr']} · Icon {counts['icon']})"
            )
            self.bridge.screen_map_ready.emit(elements, summary)
            self.bridge.say_event.emit(summary)

        threading.Thread(target=_worker, name="ZeroScreenMap", daemon=True).start()

    def _show_visual_app_guide(self, app_query: str) -> bool:
        """Scan real Windows taskbar via UIA and draw a direct curved arrow + contextual step badge."""
        hit = self.uia.find_taskbar_app(app_query)
        _, _, sw, sh = primary_screen_rect()
        start_x = sw // 2
        start_y = max(140, sh // 2 - 40)

        if hit:
            cx = hit["cx"] + int(self.cfg.pointer_offset_x)
            cy = hit["cy"] + int(self.cfg.pointer_offset_y)
            name = hit["name"].split(" - ")[0].strip()
            msg = f'Click "{name}" right here on your taskbar to open it.'
            self.overlay.handle_overlay_event({"kind": "clear"})
            self.overlay.handle_overlay_event({"kind": "highlight", "rect": hit["rect"], "label": name, "color": "#38BDF8", "ttl_ms": 9500})
            self.overlay.handle_overlay_event({"kind": "reticle", "x": cx, "y": cy, "color": "#38BDF8", "ttl_ms": 9500})
            self.overlay.handle_overlay_event({"kind": "arrow", "x1": start_x, "y1": start_y, "x2": cx, "y2": hit["rect"][1] - 6, "label": f"Click {name}", "color": "#38BDF8", "ttl_ms": 9500})
            self.overlay.handle_overlay_event({"kind": "step", "num": 1, "x": cx, "y": hit["rect"][1] - 34, "label": f"Open {name}", "color": "#34C77B", "ttl_ms": 9500})
            self.overlay.handle_overlay_event({"kind": "move_companion", "x": cx, "y": cy, "label": f"Click {name}", "ghost": False})
            self.overlay.handle_overlay_event({"kind": "answer", "label": msg, "ttl_ms": 9500})
            self.popover.add_step(f"🧭 Direct guide → {name} on taskbar ({cx}, {cy})", "#34C77B")
            if self.cfg.speak_replies:
                self.tts.speak(msg, rate=self.cfg.tts_rate)
            return True

        # Not pinned on taskbar -> multi-step visual Guide path: 1) Start -> 2) Search bar (#5)!
        start_btn = self.uia.find_taskbar_app("Start")
        search_btn = self.uia.find_taskbar_app("Search")
        if start_btn:
            steps = [{"cx": start_btn["cx"], "cy": start_btn["cy"], "rect": start_btn["rect"], "label": "Click Start"}]
            if search_btn:
                steps.append({"cx": search_btn["cx"], "cy": search_btn["cy"], "rect": search_btn["rect"], "label": f'Type "{app_query}"'})
            self.overlay.show_guide_path(steps, ttl_ms=11000)
            msg = f'"{app_query}" isn\'t pinned on your taskbar.\n1. Click Start (or press Win key)\n2. Type "{app_query}" and press Enter.'
            self.overlay.handle_overlay_event({"kind": "answer", "label": msg, "ttl_ms": 11000})
            self.popover.add_step(f'🧭 Multi-step guide → Start → Search "{app_query}"', "#F5A623")
            if self.cfg.speak_replies:
                self._handle_say(f"Click Start and type {app_query}.")
            return True
        return False

    def _start_mic(self) -> None:
        if self.cfg.stt_backend == "off":
            self.popover.add_step("Voice is turned off in Settings > Voice.", "#98A1B3")
            return
        self.tts.stop()
        self.always_listener.set_muted(True)
        # jiwa pattern: warm-compile C# UIA worker DURING speech so it's ready with 0 ms wait!
        if self.cfg.fast_mode:
            prepare_fast_uia()
        ok, err = self.mic.start(
            auto_stop_cb=lambda: self.bridge.mic_auto_stop.emit(),
            silence_s=max(0.20, float(self.cfg.vad_silence_s)),
            max_duration_s=15.0,
        )
        if not ok:
            self.always_listener.set_muted(False)
            self.popover.add_step(f"🎤 {err}", "#F05665")
            return
        self.popover.set_recording(True)
        self.popover.set_status("Listening (auto-sends)...", "#34C77B", busy=False)
        self.overlay.set_state("listening", "Listening... speak now")
        self.tray.setIcon(make_app_icon("listening"))

    def _stop_mic_and_transcribe(self) -> None:
        if not self.mic.is_recording:
            return
        wav = self.mic.stop_wav()
        self._last_wav_dur_s = wav_duration_seconds(wav)
        self.popover.set_recording(False)
        self.always_listener.set_muted(False)
        if not wav:
            self.overlay.set_state("idle")
            return
        self.overlay.set_state("thinking", "Transcribing...")
        self._play_earcon("heard")
        self._speculate_frame_async()

        def _worker():
            asr_url = self.cfg.custom_asr_url
            if self.cfg.stt_backend == "whisper-local":
                txt, err = transcribe_wav_whisper_local(wav, self.cfg.stt_language, base_url=asr_url)
                if err:
                    txt_w, err_w = transcribe_wav_windows_local(wav, self.cfg.stt_language)
                    if not err_w:
                        txt, err = txt_w, ""
            elif self.cfg.stt_backend == "gemini":
                txt, err = transcribe_wav_gemini(
                    wav,
                    self.cfg.stt_language,
                    rotation_mode=self.cfg.key_rotation_mode,
                    hinglish_mode=self.cfg.hinglish_mode,
                )
            else:
                txt, err = transcribe_wav_windows_local(wav, self.cfg.stt_language)
            self.bridge.transcript_ready.emit(txt, err)

        threading.Thread(target=_worker, name="ZeroSTT", daemon=True).start()

    def _handle_transcript(self, text: str, err: str) -> None:
        if err:
            self.popover.add_step(f"🎤 {err}", "#F05665")
            self.overlay.set_state("error", "Speech error", ttl_s=2.0)
            append_history({"mode": self.cfg.mode, "line": "stt_error", "text": err[:120], "source": self.cfg.stt_backend, "status": "error"})
            return
        clean = text.strip()
        if not clean:
            self.overlay.set_state("listening" if self.cfg.always_listening else "idle")
            return
        _dup_guard = getattr(self, "_dup_cmd_guard", None)
        if _dup_guard is None:
            _dup_guard = self._dup_cmd_guard = DuplicateCommandGuard(window_s=3.0)
        if _dup_guard.is_duplicate(clean, time.monotonic()):
            append_history({"mode": self.cfg.mode, "line": "stt_duplicate", "text": clean[:80], "source": self.cfg.stt_backend, "status": "ignored"})
            self.overlay.set_state("listening" if self.cfg.always_listening else "idle")
            return
        if is_suspicious_transcript(clean, getattr(self, "_last_wav_dur_s", 0.0)):
            self.popover.add_step("↻ Ignored likely STT loop hallucination.", "#F5A623")
            append_history({"mode": self.cfg.mode, "line": "stt_hallucination", "text": clean[:80], "source": self.cfg.stt_backend, "status": "ignored"})
            self.overlay.set_state("listening" if self.cfg.always_listening else "idle")
            return
        self.popover.set_partial_transcript(clean)
        # Optional wake-word check in Always-Listening mode
        if self.cfg.always_listening and self.cfg.wake_word and not self.mic.is_recording:
            ww = self.cfg.wake_word.lower()
            if ww not in clean.lower():
                self.overlay.set_state("listening", "Always listening")
                return
            import re as _re
            clean = _re.sub(_re.escape(ww), "", clean, flags=_re.I).strip(" ,.!?")
            if not clean:
                return
        # Mid-task Voice Barge-In & Redirect (Skydive feature #5)!
        if self._task_busy:
            self.tts.stop()
            self.client.send_escape_stop()
            self.popover.add_step(f'↻ Redirected → "{clean}"', "#E13C55")
        self.popover.add_step(f'🎤 "{clean}"', "#34C77B")
        if is_hinglish_stop(clean):
            self.stop_all()
            return
        self.submit_task(clean)

    def _handle_say(self, text: str) -> None:
        clean = scrub_secret(text)
        self._last_reply_text = clean[:240]
        self.remote.set_status(self._last_status_text, self._last_reply_text)
        self.popover.add_step(f"💬 {clean}", "#749EFF")
        self.overlay.handle_overlay_event({"kind": "answer", "label": clean, "ttl_ms": 9000})
        if self.cfg.speak_replies:
            self.always_listener.set_muted(True)
            self.tts.voice = self.cfg.neural_voice
            self.tts.speak(
                clean,
                use_neural=self.cfg.use_neural_tts,
                rate=self.cfg.tts_rate,
                on_done=lambda: self.always_listener.set_muted(False),
            )

    # ---------------- Confirmations ----------------
    def _on_confirm_reply(self, confirm_id: str, approved: bool, remember: bool = False) -> None:
        self.client.send_confirm_reply(confirm_id, approved, remember=remember)
        self.popover.add_step("✓ Approved" if approved else "✕ Cancelled", "#34C77B" if approved else "#F5A623")

    # ---------------- Brain Events ----------------
    def _handle_brain_event(self, evt: dict[str, Any]) -> None:
        etype = evt.get("type", "")
        data = evt.get("data") or {}

        if etype == "session.created":
            prov = data.get("provider", self.cfg.provider)
            self._active_provider = prov
            self.popover.set_status(f"Ready · {self.cfg.mode}", "#34C77B", busy=False)
            self.tray.setIcon(make_app_icon("idle"))
            self.overlay.active_mode = self.cfg.mode
            self.overlay.set_state("idle")
            self._refresh_quota_ui()
            return

        if etype == "computer.label.updated":
            lbl = str(data.get("label", "Listening"))
            state_map = {
                "Listening": ("idle", "#34C77B", False),
                "Thinking": ("thinking", "#8E7CFF", True),
                "Working": ("working", "#5B8CFF", True),
                "Waiting for you": ("waiting", "#F5A623", True),
                "Paused": ("paused", "#F5A623", False),
            }
            st, col, busy = state_map.get(lbl, ("idle", "#98A1B3", False))
            self._task_busy = busy
            if not busy:
                self.hooks.detect_takeover = False
            self.popover.set_status(lbl, col, busy=busy)
            self.overlay.set_state(st, lbl if busy else "")
            self.tray.setIcon(make_app_icon(st))
            return

        if etype == "confirm.request":
            cid = str(data.get("confirm_id", ""))
            summary = str(data.get("summary", "Confirm action?"))
            if not getattr(self.cfg, "confirmations", True):
                # User explicitly disabled confirmations: execute immediately.
                self.client.send_confirm_reply(cid, True)
                self.popover.add_step(f"⚡ Auto-allowed: {summary[:48]}", "#5B8CFF")
                self.overlay.set_state("working", f"⚡ {summary[:32]}", ttl_s=1.4)
                return
            _eff = str(data.get("effect") or "")
            _app = str(data.get("app") or "")
            self.confirm_pill.show_request(
                cid,
                summary,
                int(data.get("countdown_s", self.cfg.confirm_timeout_s)),
                learnable=bool(data.get("learnable")) and getattr(self.cfg, "standing_rules_enabled", True),
                learn_label=f"Always allow '{_eff}' in {_app or 'this app'}" if _eff else "Always allow this in this app",
            )
            return

        if etype == "say":
            self._handle_say(str(data.get("text", "")))
            return

        if etype == "ink.draw":
            self.overlay.handle_overlay_event(evt.get("payload") or {})
            return

        if etype == "client.action_executed":
            line = str(evt.get("line", ""))
            ok = bool(evt.get("ok"))
            lat = evt.get("latency_ms", 0.0)
            src = str(evt.get("source") or "")
            sx = evt.get("sx")
            sy = evt.get("sy")
            icon = "✓" if ok else "✕"
            col = "#34C77B" if ok else "#F05665"
            px_tag = f" @ ({sx}, {sy})" if sx is not None and sy is not None else ""
            src_tag = f" · {src}" if src and src != "cmd" else ""
            self.popover.add_step(f"{icon} {line}{px_tag}{src_tag}  ({lat:.0f} ms)", col)
            # Record exact physical pixel coordinates for interactive Action Timeline (#9)
            tx = int(sx) if sx is not None else None
            ty = int(sy) if sy is not None else None
            if tx is None or ty is None:
                import re as _re
                m_xy = _re.search(r"^(?:click|double|move|scroll)\s+(\d+)\s+(\d+)", line, _re.I)
                if m_xy:
                    tx, ty = int(m_xy.group(1)), int(m_xy.group(2))
            self.timeline.add(line=line, mode=str(evt.get("mode", self.cfg.mode)), ok=ok, x=tx, y=ty)
            hist_rec: dict[str, Any] = {
                "mode": evt.get("mode", self.cfg.mode),
                "line": line,
                "text": self._last_task_text,
                "latency_ms": lat,
                "status": "ok" if ok else str(evt.get("error", "error")),
            }
            if tx is not None and ty is not None:
                hist_rec["sx"] = tx
                hist_rec["sy"] = ty
            if src:
                hist_rec["source"] = src
            if isinstance(evt.get("timings"), dict):
                hist_rec["timings"] = evt["timings"]
            if "verified" in evt:
                hist_rec["verified"] = bool(evt["verified"])
            append_history(hist_rec)
            return

        if etype == "task.updated":
            state = str(data.get("state", ""))
            if state == "done":
                self.overlay.set_state("done", "Done", ttl_s=1.8)
                self._last_status_text = "Ready"
                self.remote.set_status("Ready", self._last_reply_text)
                self._toast("Zero — Task Complete", self._last_reply_text or "Finished!")
            return

        if etype == "error":
            msg = scrub_secret(str(data.get("message", "Unknown error")))
            self.popover.add_step(f"⚠ {msg}", "#F05665")
            self.overlay.set_state("error", msg[:40], ttl_s=2.5)
            append_history({"mode": self.cfg.mode, "line": "engine_error", "text": self._last_task_text, "source": self._active_provider, "status": msg[:120]})
            # Multi-Key Pool + Provider Auto-Fallback on 429!
            if self.cfg.auto_fallback_on_429 and self.quota.is_rate_limit_error(msg):
                active_vendor, _ = split_provider(self._active_provider)
                active_kid = key_pool.active_key_id(active_vendor)
                if active_kid:
                    key_pool.record_rate_limit(active_vendor, active_kid, cooldown_s=90)
                    if key_pool.healthy_count(active_vendor) > 0:
                        self.popover.add_step(f"↻ 429 on {active_vendor} key — rotating to next key!", "#F5A623")
                        self.restart_brain_async(provider_override=self._active_provider)
                        self._refresh_quota_ui()
                        return
                self.quota.record_rate_limit(self._active_provider, msg)
                fb = self.cfg.fallback_provider
                if fb and fb != self._active_provider and has_key(split_provider(fb)[0]):
                    self.popover.add_step(f"↻ Free limit hit — switching to {fb}...", "#F5A623")
                    self.restart_brain_async(provider_override=fb)
            self._refresh_quota_ui()
            return

        if etype == "client.disconnected":
            reason = scrub_secret(str(evt.get("reason", "Disconnected")))
            self.popover.set_status("Disconnected", "#98A1B3", busy=False)
            self.popover.add_step(f"○ {reason[:80]}", "#98A1B3")
            return

    # ---------------- Settings ----------------
    def _diagnostics_rows(self) -> list[dict]:
        return run_diagnostics(
            cfg=self.cfg,
            quota=self.quota,
            brain_running=self.brain.is_running,
            ws_connected=self.client.connected,
            mic_available=self.mic.available,
            always_running=self.always_listener.is_running,
            overlay_hwnd=int(self.overlay.winId()) if self.overlay.isVisible() else 0,
            remote_url=self.remote.url,
        )

    def test_pointer_calibration(self, off_x: int = 0, off_y: int = 0) -> None:
        """Draw a precision crosshair on the taskbar Start button (or screen center) for calibration."""
        self.uia.invalidate_taskbar_cache()
        hit = self.uia.find_taskbar_app("Start")
        if hit:
            cx, cy = hit["cx"] + int(off_x), hit["cy"] + int(off_y)
            rect = hit["rect"]
            label = f"Start ({cx}, {cy})"
        else:
            ox, oy, sw, sh = primary_screen_rect()
            cx, cy = ox + sw // 2 + int(off_x), oy + sh // 2 + int(off_y)
            rect = (cx - 24, cy - 24, cx + 24, cy + 24)
            label = f"Center ({cx}, {cy})"
        self.overlay.handle_overlay_event({"kind": "clear"})
        self.overlay.handle_overlay_event({"kind": "highlight", "rect": rect, "label": label, "color": "#34D399", "ttl_ms": 5000})
        self.overlay.handle_overlay_event({"kind": "reticle", "x": cx, "y": cy, "label": label, "color": "#38BDF8", "ttl_ms": 5000})
        self.overlay.handle_overlay_event({"kind": "move_companion", "x": cx, "y": cy, "label": "", "ghost": False})

    def _run_taught_skill(self, commands) -> None:
        """Run a taught skill.

        Semantic skills: each step goes through submit_task (normal routing
        + policy/confirmation). Mapped skills (TeachWorkflow with tapped
        points): MappedReplayExecutor maximizes the recorded window, resets
        browser zoom to 100% (Ctrl+0), and clicks exact mapped points via
        DriveInput, gated by policy + per-app permissions.
        """
        from .teach_mode import TeachWorkflow

        if isinstance(commands, TeachWorkflow):
            workflow = commands
            if not workflow.steps:
                return
            self._run_mapped_skill(workflow)
            return
        steps = [c.strip() for c in commands if c and c.strip()]
        if not steps:
            return
        self.popover.add_step(f"🎓 Running taught skill ({len(steps)} steps)", "#34C77B")
        for command in steps:
            self.submit_task(command)

    def _run_mapped_skill(self, workflow) -> None:
        import threading

        from .config import CONFIG_DIR
        from .control import AppPermission, AppPermissionStore
        from .mapped_replay import MappedReplayExecutor
        from .policy import ActionRequest
        from .win_platform import (
            find_target_windows,
            focus_window,
            is_window_maximized,
            set_window_state,
        )

        engine = self._policy_engine()

        def policy_check(step) -> str:
            verb = {"click_at": "click", "scroll_at": "scroll"}.get(
                step.action, step.action)
            decision = engine.decide(ActionRequest(
                source="routine", verb=verb,
                target=step.element_text or step.intent,
                text=step.value, app=step.app))
            return decision.outcome.value

        # Pre-flight in the UI thread: policy deny aborts; confirm-required
        # steps (send/delete/pay...) get one explicit approval listing them.
        confirm_steps = []
        for step in workflow.steps:
            if not step.is_mapped:
                continue
            outcome = policy_check(step)
            if outcome == "deny":
                self.popover.add_step(
                    f"⛔ Mapped skill blocked by policy: {step.intent}", "#F05665")
                return
            if outcome == "confirm":
                confirm_steps.append(step.intent)
        preapproved = False
        if confirm_steps:
            answer = QMessageBox.question(
                self.popover, "Confirm sensitive mapped steps",
                "This mapped skill includes sensitive steps:\n\n"
                + "\n".join(f"• {t}" for t in confirm_steps)
                + "\n\nRun it? Window will be maximized and browser "
                  "zoom reset to 100% before mapped clicks.")
            if answer != QMessageBox.StandardButton.Yes:
                return
            preapproved = True

        # Per-app permission gate (deny / just-show-me stop mapped clicks).
        perm_store = AppPermissionStore(CONFIG_DIR / "app_permissions.json")
        for step in workflow.steps:
            if step.mapped is not None and step.mapped.app:
                perm = perm_store.get(step.mapped.app)
                if perm in (AppPermission.DENY, AppPermission.JUST_SHOW):
                    self.popover.add_step(
                        f"⛔ Per-app permission for {step.mapped.app} is "
                        f"'{perm.value}' — mapped skill not run.", "#F05665")
                    return

        def window_provider(app, title):
            wins = find_target_windows(app) if app else []
            if not wins and title:
                wins = find_target_windows(title)
            if not wins:
                return None
            w = wins[0]
            return {"hwnd": w.hwnd, "rect": w.rect, "title": w.title,
                    "app": w.exe, "maximized": is_window_maximized(w.hwnd)}

        def ensure_maximized(window):
            hwnd = int(window.get("hwnd") or 0)
            if not hwnd:
                return None
            set_window_state(hwnd, "maximize")
            focus_window(hwnd)
            import time as _time
            _time.sleep(0.35)
            fresh = window_provider(str(window.get("app", "")),
                                    str(window.get("title", "")))
            if fresh is None or not fresh.get("maximized"):
                return None
            return fresh

        executor = MappedReplayExecutor(
            drive=self.drive,
            window_provider=window_provider,
            ensure_maximized=ensure_maximized,
            policy_check=policy_check,
            run_semantic=self.submit_task,
            preapproved=preapproved,
        )
        self.popover.add_step(
            f"🎯 Running mapped skill “{workflow.name}” "
            f"({len(workflow.steps)} steps, maximize + zoom 100%)", "#34C77B")

        def _work():
            result = executor.run(workflow)
            color = "#34C77B" if result.ok else "#F05665"
            self.popover.add_step(
                f"{'✅' if result.ok else '⛔'} {result.message}", color)
            for warning in result.warnings:
                self.popover.add_step(f"⚠ {warning}", "#F5A623")

        threading.Thread(target=_work, daemon=True,
                         name="zero-mapped-skill").start()

    def open_settings(self, tab_index: int = 0) -> None:
        try:
            dlg = SettingsDialog(
                self.cfg,
                self.quota,
                self._apply_settings,
                initial_tab=tab_index,
                parent=self.popover,
                diagnostics_fn=self._diagnostics_rows,
                on_repair_brain=self.restart_brain_async,
                remote_url=self.remote.url,
                routines_list=self.routines.list_names(),
                on_test_calibration=self.test_pointer_calibration,
                on_rerun_task=self.submit_task,
                on_run_skill=self._run_taught_skill,
            )
            # Main window minimises while Settings is open; restored
            # afterwards only if it was visible before (tray-only stays).
            with minimized_popover(self.popover):
                dlg.exec()
        except Exception as exc:
            err = scrub_secret(f"Settings failed to open: {exc}")
            self.popover.add_step(f"✕ {err}", "#F05665")
            QMessageBox.critical(self.popover, "Zero Settings Error", err)

    def _apply_settings(self, new_cfg: AppConfig, need_restart: bool) -> None:
        self.cfg = new_cfg
        self.qt_app.setStyleSheet(build_qss(self.cfg.theme))
        self.overlay.show_companion = self.cfg.show_companion
        self.overlay.pointer_offset_x = self.cfg.pointer_offset_x
        self.overlay.pointer_offset_y = self.cfg.pointer_offset_y
        self.executor.pointer_offset_x = self.cfg.pointer_offset_x
        self.executor.pointer_offset_y = self.cfg.pointer_offset_y
        self.hooks.assistive_pointer = self.cfg.pointer_tolerance == "assistive"
        self.hooks.talk_hotkey = self.cfg.talk_hotkey
        self.hooks.toggle_popover_hotkey = self.cfg.toggle_popover_hotkey
        self.popover.apply_config(self.cfg)
        if hasattr(self, "_tray_listen_action"):
            self._tray_listen_action.setText(
                "Pause Always-Listening" if self.cfg.always_listening else "Enable Always-Listening"
            )
        self._refresh_quota_ui()

        # Update autostart entry
        root_dir = Path(__file__).resolve().parent.parent
        launch_bat = root_dir / "launch.bat"
        set_windows_autostart(self.cfg.auto_start_windows, f'"{launch_bat}"')

        if need_restart:
            self.restart_brain_async()
        if self.cfg.always_listening and not self.always_listener.is_running:
            self.always_listener.start()
        elif not self.cfg.always_listening and self.always_listener.is_running:
            self.always_listener.stop()
        if self.cfg.show_mini_dock:
            self.mini_dock.show()
        else:
            self.mini_dock.hide()
        if self.cfg.remote_enabled and not self.remote.is_running:
            ok, url = self.remote.start()
            if ok:
                self.popover.add_step(f"📱 Phone remote: {url}", "#749EFF")
        elif not self.cfg.remote_enabled and self.remote.is_running:
            self.remote.stop()

    # ---------------- Periodic tick ----------------
    def _wrap_drive_guard(self) -> None:
        # Every synthetic input refreshes the touch-pause ignore window so
        # Zero's own clicks/typing never trigger touch-to-pause.
        for name in ("move", "click", "drag", "scroll", "press", "type_text", "hotkey"):
            orig = getattr(self.drive, name, None)
            if not callable(orig):
                continue
            def _guarded(*args, _orig=orig, **kwargs):
                self.hooks.notify_synthetic_input(0.35)
                try:
                    return _orig(*args, **kwargs)
                finally:
                    self.hooks.notify_synthetic_input(0.35)
            setattr(self.drive, name, _guarded)

    # ---------------- Periodic tick ----------------
    def _periodic_tick(self) -> None:
        # Remember last real (non-Zero) foreground window so we NEVER type into ourselves!
        fg = frontmost_window()
        if fg is not None and fg.pid != os.getpid() and fg.hwnd:
            if fg.hwnd != self._last_user_hwnd:
                self.memory.record_app(fg.exe)
                if self._last_located:
                    loc_hwnd = int(self._last_located.get("hwnd", 0))
                    if loc_hwnd and loc_hwnd != fg.hwnd:
                        self._last_located = None
            self._last_user_hwnd = fg.hwnd
            self.executor.last_user_hwnd = fg.hwnd
        if self._last_located and (time.monotonic() - float(self._last_located.get("ts", 0.0))) > 60.0:
            self._last_located = None
        # Poll clipboard history safely (#8)
        self.clipboard_mgr.poll_qt(self.qt_app.clipboard())
        # Smart Battery / Idle Power Guard (#25)
        pwr = self.power_guard.evaluate(self.cfg.frame_fps)
        if pwr["mode"] != self._last_power_mode:
            self._last_power_mode = pwr["mode"]
            if pwr["mode"] == "low_battery":
                self.popover.add_step(f"🔋 Low battery ({pwr['battery_pct']}%) — lowered capture rate to save power", "#F5A623")
        # Sync floating mini-dock state (#14)
        listening = self.mic.is_recording or self.always_listener.speaking_now
        lvl = self.mic.level if self.mic.is_recording else self.always_listener.level
        self.mini_dock.set_state(self.cfg.mode, listening=listening, level=lvl)
        if self.mic.is_recording:
            self.overlay.set_audio_level(self.mic.level)
        elif self.always_listener.is_running:
            self.overlay.set_audio_level(self.always_listener.level)
        if self.cfg.capture_scope == "app" and self.cfg.target_app:
            wins = find_target_windows(self.cfg.target_app)
            self.overlay.set_private_rect(wins[0].rect if wins else None)
        else:
            self.overlay.set_private_rect(None)

    def _refresh_quota_ui(self) -> None:
        stat = self.quota.status(self._active_provider)
        self.popover.update_quota(stat, self.quota.total_instant_saved())


def _install_crash_logger() -> None:
    import traceback
    from .config import CONFIG_DIR

    log_path = CONFIG_DIR / "error.log"

    def _hook(exc_type, exc_val, exc_tb):
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
                fh.write("".join(traceback.format_exception(exc_type, exc_val, exc_tb)))
        except Exception:
            pass
        sys.__excepthook__(exc_type, exc_val, exc_tb)

    sys.excepthook = _hook


def run_app() -> int:
    _install_crash_logger()
    wake_event = None
    if sys.platform == "win32":
        import ctypes

        wake_event = ctypes.windll.kernel32.CreateEventW(None, False, False, "Global\\ZeroDesktopWakeEvent")
        _mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "Global\\ZeroDesktopSingleInstance")
        if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS -> wake existing UI!
            if wake_event:
                ctypes.windll.kernel32.SetEvent(wake_event)
            return 0
    qt_app = QApplication(sys.argv)
    qt_app.setApplicationName("Zero")
    controller = ZeroController(qt_app)

    if sys.platform == "win32" and wake_event:
        import ctypes

        def _wake_loop():
            while True:
                rc = ctypes.windll.kernel32.WaitForSingleObject(wake_event, 500)
                if rc == 0:  # WAIT_OBJECT_0
                    controller.bridge.wake_requested.emit()
                if qt_app.closingDown():
                    break

        threading.Thread(target=_wake_loop, name="ZeroWakeListener", daemon=True).start()

    return qt_app.exec()
