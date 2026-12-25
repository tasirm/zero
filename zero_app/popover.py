"""Sleek macOS-inspired tray popover: ask box, mic button, 4-mode switch,
target app picker, live task steps, $0 quota guard bar, and quick macro pills."""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .config import AppConfig, VENDOR_DISPLAY_NAMES, split_provider
from .win_platform import list_visible_windows


class ZeroPopover(QWidget):
    """Frameless floating tray popover anchored near the Windows taskbar."""

    def __init__(
        self,
        on_submit_task: Callable[[str], None],
        on_stop: Callable[[], None],
        on_mode_change: Callable[[str], None],
        on_target_change: Callable[[str, str], None],
        on_mic_toggle: Callable[[], None],
        on_always_listen_toggle: Callable[[bool], None],
        on_autonomous_toggle: Callable[[bool], None],
        on_speed_change: Callable[[str], None],
        on_live_toggle: Callable[[bool], None],
        on_show_timeline: Callable[[], None],
        on_open_settings: Callable[[int], None],
        on_macro: Callable[[dict], None],
        on_quit: Callable[[], None],
        on_inspect_screen: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(None)
        self.on_submit_task = on_submit_task
        self.on_stop = on_stop
        self.on_mode_change = on_mode_change
        self.on_target_change = on_target_change
        self.on_mic_toggle = on_mic_toggle
        self.on_always_listen_toggle = on_always_listen_toggle
        self.on_autonomous_toggle = on_autonomous_toggle
        self.on_speed_change = on_speed_change
        self.on_live_toggle = on_live_toggle
        self.on_show_timeline = on_show_timeline
        self.on_open_settings = on_open_settings
        self.on_macro = on_macro
        self.on_quit = on_quit
        self.on_inspect_screen = on_inspect_screen

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedWidth(448)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        self.card = QFrame()
        self.card.setObjectName("PopoverCard")
        outer.addWidget(self.card)

        root = QVBoxLayout(self.card)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(11)

        # ---- Header ----
        hdr = QHBoxLayout()
        hdr.setSpacing(9)
        from .theme import make_app_pixmap
        self.avatar_lbl = QLabel()
        self.avatar_lbl.setFixedSize(36, 36)
        self.avatar_lbl.setPixmap(make_app_pixmap("idle", 36))
        hdr.addWidget(self.avatar_lbl)
        title_box = QVBoxLayout()
        title_box.setSpacing(1)
        title = QLabel("Zero")
        title.setFont(QFont("Segoe UI Variable", 15, QFont.Weight.Bold))
        title_box.addWidget(title)
        self.status_badge = QLabel("● Offline")
        self.status_badge.setStyleSheet("color: #969CB0; font-size: 11.5px; font-weight: 600;")
        title_box.addWidget(self.status_badge)
        hdr.addLayout(title_box)
        hdr.addStretch()

        self.free_pill = QLabel("$0 FREE")
        self.free_pill.setStyleSheet(
            "background-color: rgba(52,199,123,0.18); color: #34C77B; "
            "border: 1px solid rgba(52,199,123,0.4); border-radius: 9px; "
            "padding: 2px 8px; font-size: 10.5px; font-weight: 700;"
        )
        hdr.addWidget(self.free_pill)

        settings_btn = QPushButton("⚙")
        settings_btn.setObjectName("IconBtn")
        settings_btn.setFixedSize(32, 32)
        settings_btn.setToolTip("Settings & Onboarding")
        settings_btn.clicked.connect(lambda: self.on_open_settings(0))
        hdr.addWidget(settings_btn)

        hide_btn = QPushButton("–")
        hide_btn.setObjectName("IconBtn")
        hide_btn.setFixedSize(32, 32)
        hide_btn.setToolTip("Hide to tray")
        hide_btn.clicked.connect(self.hide)
        hdr.addWidget(hide_btn)
        root.addLayout(hdr)

        # ---- Ask Input + Mic ----
        ask_row = QHBoxLayout()
        ask_row.setSpacing(7)
        self.ask_input = QLineEdit()
        self.ask_input.setPlaceholderText("Zero, what should we do?")
        self.ask_input.setMinimumHeight(38)
        self.ask_input.returnPressed.connect(self._submit)
        ask_row.addWidget(self.ask_input, 1)

        self.mic_btn = QPushButton("🎤")
        self.mic_btn.setObjectName("IconBtn")
        self.mic_btn.setFixedSize(38, 38)
        self.mic_btn.setToolTip("Push-to-talk (click or hold Ctrl+Space)")
        self.mic_btn.clicked.connect(self.on_mic_toggle)
        ask_row.addWidget(self.mic_btn)

        self.send_btn = QPushButton("Go")
        self.send_btn.setObjectName("PrimaryBtn")
        self.send_btn.setFixedHeight(38)
        self.send_btn.setFixedWidth(48)
        self.send_btn.clicked.connect(self._submit)
        ask_row.addWidget(self.send_btn)
        root.addLayout(ask_row)

        self.hotkey_hint = QLabel("Tap 🎤 or Ctrl+Space  ·  Esc×2 stops everything")
        self.hotkey_hint.setStyleSheet("color: #98A1B3; font-size: 11px;")
        root.addWidget(self.hotkey_hint)

        # ---- Autonomous & Always-Listening Quick Toggles ----
        quick_toggles = QHBoxLayout()
        quick_toggles.setSpacing(7)
        self.always_btn = QPushButton("Always Listen: OFF")
        self.always_btn.setCheckable(True)
        self.always_btn.setFixedHeight(28)
        self.always_btn.clicked.connect(lambda checked: self.on_always_listen_toggle(checked))
        quick_toggles.addWidget(self.always_btn, 1)

        self.auto_btn = QPushButton("Autonomous: ON")
        self.auto_btn.setCheckable(True)
        self.auto_btn.setFixedHeight(28)
        self.auto_btn.clicked.connect(lambda checked: self.on_autonomous_toggle(checked))
        quick_toggles.addWidget(self.auto_btn, 1)
        root.addLayout(quick_toggles)

        # ---- Skydive Speed Mode (Eco / Balanced / Turbo) + Live + Timeline ----
        skydive_row = QHBoxLayout()
        skydive_row.setSpacing(6)
        self.speed_combo = QComboBox()
        self.speed_combo.setFixedHeight(28)
        self.speed_combo.addItem("Speed: Eco (0.5 fps)", "eco")
        self.speed_combo.addItem("Speed: Balanced (1.5 fps)", "balanced")
        self.speed_combo.addItem("Speed: Turbo (3.5 fps)", "turbo")
        self.speed_combo.currentIndexChanged.connect(
            lambda _i: self.on_speed_change(str(self.speed_combo.currentData() or "balanced"))
        )
        skydive_row.addWidget(self.speed_combo, 1)

        self.live_btn = QPushButton("Live")
        self.live_btn.setCheckable(True)
        self.live_btn.setFixedHeight(28)
        self.live_btn.setToolTip("Gemini Live streaming mode (Skydive-style)")
        self.live_btn.clicked.connect(lambda checked: self.on_live_toggle(checked))
        skydive_row.addWidget(self.live_btn)

        self.timeline_btn = QPushButton("Steps")
        self.timeline_btn.setFixedHeight(28)
        self.timeline_btn.setToolTip("Show action timeline markers on screen")
        self.timeline_btn.clicked.connect(self.on_show_timeline)
        skydive_row.addWidget(self.timeline_btn)
        root.addLayout(skydive_row)

        # ---- Mode Segmented Switch ----
        mode_frame = QFrame()
        mode_frame.setObjectName("SubCard")
        mode_layout = QHBoxLayout(mode_frame)
        mode_layout.setContentsMargins(4, 4, 4, 4)
        mode_layout.setSpacing(2)
        self.mode_group = QButtonGroup(self)
        self.mode_group.setExclusive(True)
        self.mode_buttons: dict[str, QPushButton] = {}
        for mid, mlabel in [
            ("dry-run", "Dry-run"),
            ("background", "Background"),
            ("drive", "Drive"),
            ("guide", "Guide"),
        ]:
            b = QPushButton(mlabel)
            b.setObjectName("ModeBtn")
            b.setCheckable(True)
            b.clicked.connect(lambda _checked=False, m=mid: self.on_mode_change(m))
            self.mode_group.addButton(b)
            mode_layout.addWidget(b)
            self.mode_buttons[mid] = b
        root.addWidget(mode_frame)

        # ---- Smart Target App Picker (Private Mode) ----
        target_row = QHBoxLayout()
        target_row.setSpacing(6)
        lbl = QLabel("Target:")
        lbl.setStyleSheet("color: #98A1B3; font-size: 12px;")
        target_row.addWidget(lbl)
        self.target_combo = QComboBox()
        self.target_combo.setMinimumHeight(30)
        self.target_combo.activated.connect(self._target_selected)
        target_row.addWidget(self.target_combo, 1)
        refresh_btn = QPushButton("↻")
        refresh_btn.setObjectName("IconBtn")
        refresh_btn.setFixedSize(30, 30)
        refresh_btn.setToolTip("Refresh running windows")
        refresh_btn.clicked.connect(self.refresh_windows)
        target_row.addWidget(refresh_btn)
        root.addLayout(target_row)

        # ---- Quick Macros ----
        self.macro_row = QHBoxLayout()
        self.macro_row.setSpacing(6)
        root.addLayout(self.macro_row)

        # ---- Active Task & Activity Card ----
        task_card = QFrame()
        task_card.setObjectName("SubCard")
        tc = QVBoxLayout(task_card)
        tc.setContentsMargins(12, 10, 12, 10)
        tc.setSpacing(6)

        tc_hdr = QHBoxLayout()
        self.task_title = QLabel("Ready for a task")
        self.task_title.setStyleSheet("font-weight: 600; font-size: 12.5px;")
        tc_hdr.addWidget(self.task_title, 1)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setObjectName("DangerBtn")
        self.stop_btn.setFixedHeight(24)
        self.stop_btn.clicked.connect(self.on_stop)
        self.stop_btn.hide()
        tc_hdr.addWidget(self.stop_btn)
        tc.addLayout(tc_hdr)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFixedHeight(105)
        self.steps_container = QWidget()
        self.steps_layout = QVBoxLayout(self.steps_container)
        self.steps_layout.setContentsMargins(0, 0, 0, 0)
        self.steps_layout.setSpacing(3)
        self.steps_layout.addStretch()
        scroll.setWidget(self.steps_container)
        tc.addWidget(scroll)
        root.addWidget(task_card)

        # ---- Free-Tier Quota Bar ----
        quota_card = QFrame()
        quota_card.setObjectName("SubCard")
        ql = QVBoxLayout(quota_card)
        ql.setContentsMargins(11, 8, 11, 8)
        ql.setSpacing(5)
        qr_top = QHBoxLayout()
        self.quota_label = QLabel("Model: Offline Demo")
        self.quota_label.setStyleSheet("font-size: 11.5px; font-weight: 600;")
        qr_top.addWidget(self.quota_label, 1)
        self.quota_count = QLabel("0 / ∞")
        self.quota_count.setStyleSheet("color: #98A1B3; font-size: 11px;")
        qr_top.addWidget(self.quota_count)
        ql.addLayout(qr_top)
        self.quota_bar = QProgressBar()
        self.quota_bar.setTextVisible(False)
        self.quota_bar.setRange(0, 100)
        self.quota_bar.setValue(0)
        ql.addWidget(self.quota_bar)
        self.privacy_line = QLabel("Nothing leaves your PC (offline mode)")
        self.privacy_line.setWordWrap(True)
        self.privacy_line.setStyleSheet("color: #98A1B3; font-size: 10.5px;")
        ql.addWidget(self.privacy_line)
        root.addWidget(quota_card)

        # ---- Footer ----
        foot = QHBoxLayout()
        hist_btn = QPushButton("History")
        hist_btn.clicked.connect(lambda: self.on_open_settings(5))
        foot.addWidget(hist_btn)
        keys_btn = QPushButton("API Keys")
        keys_btn.clicked.connect(lambda: self.on_open_settings(1))
        foot.addWidget(keys_btn)
        if self.on_inspect_screen is not None:
            map_btn = QPushButton("Map")
            map_btn.setToolTip("Inspect Screen Map — overlay every UIA, Desktop, Taskbar & OCR box Zero sees")
            map_btn.clicked.connect(self.on_inspect_screen)
            foot.addWidget(map_btn)
        foot.addStretch()
        quit_btn = QPushButton("Quit")
        quit_btn.clicked.connect(self.on_quit)
        foot.addWidget(quit_btn)
        root.addLayout(foot)

        sig = QLabel(
            'Zero · Crafted by <a href="https://github.com/tasirm" style="color:#38BDF8; text-decoration:none;">Tasir (@tasirm)</a>'
        )
        sig.setOpenExternalLinks(True)
        sig.setTextFormat(Qt.TextFormat.RichText)
        sig.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sig.setStyleSheet("color: #6B7085; font-size: 10px; letter-spacing: 0.4px;")
        root.addWidget(sig)

    def _submit(self) -> None:
        txt = self.ask_input.text().strip()
        if not txt:
            return
        self.ask_input.clear()
        self.on_submit_task(txt)

    def _target_selected(self) -> None:
        data = str(self.target_combo.currentData() or "")
        if not data:
            self.on_target_change("screen", "")
        elif data == "__window_roi__":
            self.on_target_change("window_roi", "")
        elif data == "__virtual__":
            self.on_target_change("virtual", "")
        else:
            self.on_target_change("app", data)

    def refresh_windows(self) -> None:
        cur = self.target_combo.currentData()
        self.target_combo.blockSignals(True)
        self.target_combo.clear()
        self.target_combo.addItem("Entire Screen", "")
        self.target_combo.addItem("Active Window ROI", "__window_roi__")
        self.target_combo.addItem("All Monitors (Virtual)", "__virtual__")
        seen: set[str] = set()
        for w in list_visible_windows():
            key = w.exe or w.title
            if not key or key.lower() in seen:
                continue
            seen.add(key.lower())
            label = f"{w.exe.removesuffix('.exe')} — {w.title[:30]}"
            self.target_combo.addItem(label, w.exe)
        if cur:
            idx = self.target_combo.findData(cur)
            if idx >= 0:
                self.target_combo.setCurrentIndex(idx)
        self.target_combo.blockSignals(False)

    def rebuild_macros(self, macros: list[dict[str, str]]) -> None:
        while self.macro_row.count():
            item = self.macro_row.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        for m in macros[:4]:
            name = str(m.get("name", "Run"))
            if name == "Explain Screen":
                name = "Explain"
            btn = QPushButton(f"{m.get('icon', '▶')} {name}")
            btn.setObjectName("MacroPill")
            btn.clicked.connect(lambda _c=False, mac=m: self.on_macro(mac))
            self.macro_row.addWidget(btn)
        self.macro_row.addStretch()

    def apply_config(self, cfg: AppConfig) -> None:
        if cfg.mode in self.mode_buttons:
            self.mode_buttons[cfg.mode].setChecked(True)
        self.hotkey_hint.setText(f"Tap 🎤 or {cfg.talk_hotkey} (auto-sends when you pause)  ·  Esc×2 stops")
        self.free_pill.setVisible(cfg.strictly_free_mode)
        self.always_btn.blockSignals(True)
        self.always_btn.setChecked(cfg.always_listening)
        self.always_btn.setText("Always Listen: ON" if cfg.always_listening else "Always Listen: OFF")
        self.always_btn.setStyleSheet(
            "background-color: rgba(52,199,123,0.22); border: 1px solid #34C77B; color: #34C77B; font-weight: 600;"
            if cfg.always_listening else ""
        )
        self.always_btn.blockSignals(False)

        self.auto_btn.blockSignals(True)
        self.auto_btn.setChecked(cfg.autonomous_mode)
        self.auto_btn.setText("Autonomous: ON" if cfg.autonomous_mode else "Autonomous: OFF")
        self.auto_btn.setStyleSheet(
            "background-color: rgba(56,189,248,0.20); border: 1px solid #38BDF8; color: #5CCBFF; font-weight: 600;"
            if cfg.autonomous_mode else ""
        )
        self.auto_btn.blockSignals(False)

        self.speed_combo.blockSignals(True)
        sidx = self.speed_combo.findData(cfg.speed_mode)
        if sidx >= 0:
            self.speed_combo.setCurrentIndex(sidx)
        self.speed_combo.blockSignals(False)
        self.rebuild_macros(cfg.macros)
        self.refresh_windows()
        if cfg.capture_scope == "window_roi":
            idx = self.target_combo.findData("__window_roi__")
            if idx >= 0:
                self.target_combo.setCurrentIndex(idx)
        elif cfg.capture_scope == "virtual":
            idx = self.target_combo.findData("__virtual__")
            if idx >= 0:
                self.target_combo.setCurrentIndex(idx)
        elif cfg.target_app:
            idx = self.target_combo.findData(cfg.target_app)
            if idx >= 0:
                self.target_combo.setCurrentIndex(idx)

        vendor, model = split_provider(cfg.provider)
        vname = VENDOR_DISPLAY_NAMES.get(vendor, vendor)
        if vendor == "fake":
            self.privacy_line.setText("Offline Demo — nothing leaves your PC")
        elif cfg.target_app and cfg.capture_scope == "app":
            self.privacy_line.setText(f"Private: {cfg.target_app} → {vname} (pw managers blacked out)")
        else:
            self.privacy_line.setText(f"Screen → {vname} ({model}) · pw managers blacked out")

    def update_quota(self, stat: dict, instant_saved: int) -> None:
        spec = stat.get("spec", "")
        vendor, model = split_provider(spec)
        self.quota_label.setText(f"{VENDOR_DISPLAY_NAMES.get(vendor, vendor)} · {model or 'demo'}")
        rpd_lim = stat.get("rpd_limit", 99999)
        rpd_used = stat.get("rpd_used", 0)
        if rpd_lim >= 99999:
            self.quota_count.setText(f"Unlimited · {instant_saved} free instant")
            self.quota_bar.setValue(0)
        else:
            cd = stat.get("cooldown_s", 0)
            extra = f" · ⏳{cd}s" if cd > 0 else f" · {instant_saved} saved"
            self.quota_count.setText(f"{rpd_used}/{rpd_lim}{extra}")
            self.quota_bar.setValue(int(stat.get("rpd_pct", 0)))

    def set_status(self, text: str, color: str = "#98A1B3", busy: bool = False) -> None:
        self.status_badge.setText(f"● {text}")
        self.status_badge.setStyleSheet(f"color: {color}; font-size: 11.5px; font-weight: 600;")
        self.stop_btn.setVisible(busy)

    def set_recording(self, recording: bool) -> None:
        if recording:
            self.mic_btn.setText("⏹")
            self.mic_btn.setStyleSheet("background-color: #F05665; color: white; border: none; border-radius: 8px;")
        else:
            self.mic_btn.setText("🎤")
            self.mic_btn.setStyleSheet("")

    def add_step(self, text: str, color: str = "#F2F4F8") -> None:
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setStyleSheet(f"color: {color}; font-size: 11.5px;")
        self.steps_layout.insertWidget(max(0, self.steps_layout.count() - 1), lbl)
        while self.steps_layout.count() > 22:
            item = self.steps_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    def set_partial_transcript(self, text: str) -> None:
        """Show live streaming partial speech words in the popover header (pipecat/jiwa UX)."""
        clean = (text or "").strip()
        if clean:
            self.task_title.setText(f'🎤 "{clean[:50]}..."')

    def add_citation_card(self, source: str, snippet: str) -> None:
        """Render a compact source-cited snippet card (for local RAG / file references)."""
        from pathlib import Path

        card = QLabel(f"<b>{Path(source).name}</b> — {snippet[:120]}")
        card.setWordWrap(True)
        card.setTextFormat(Qt.TextFormat.RichText)
        card.setStyleSheet(
            "background: rgba(56,189,248,0.12); border-left: 2px solid #38BDF8; "
            "border-radius: 4px; padding: 4px 6px; color: #E2E8F0; font-size: 10.5px;"
        )
        self.steps_layout.insertWidget(max(0, self.steps_layout.count() - 1), card)
        while self.steps_layout.count() > 22:
            item = self.steps_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    def set_task_title(self, text: str) -> None:
        self.task_title.setText(text[:56])

    def showEvent(self, event) -> None:
        super().showEvent(event)
        try:
            from .win_platform import exclude_from_capture
            exclude_from_capture(int(self.winId()))
        except Exception:
            pass

    def show_near_tray(self) -> None:
        self.refresh_windows()
        scr = self.screen()
        if scr:
            geo = scr.availableGeometry()
            self.adjustSize()
            self.move(geo.right() - self.width() - 14, geo.bottom() - self.height() - 14)
        self.show()
        self.raise_()
        self.activateWindow()
        self.ask_input.setFocus()
