"""Visual design system for Zero — Ultra-clean Obsidian & Ice-Cyan/Indigo theme."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPen, QPixmap

ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"
ZERO_ICON_PNG = ASSETS_DIR / "zero_icon.png"
ZERO_ICON_ICO = ASSETS_DIR / "zero.ico"
# Back-compat aliases
IGRIS_ICON_PNG = ZERO_ICON_PNG
IGRIS_ICON_ICO = ZERO_ICON_ICO

DARK_TOKENS = {
    "bg": "#08090C",
    "surface": "#101218",
    "surface2": "#171A23",
    "border": "#252936",
    "text": "#F4F6FB",
    "muted": "#8F97AD",
    "accent": "#38BDF8",        # Zero Electric Ice-Blue / Cyan
    "accent_hover": "#5CCBFF",
    "secondary": "#6366F1",     # Zero Indigo-Violet
    "green": "#34D399",
    "amber": "#F5A623",
    "red": "#F43F5E",
    "purple": "#818CF8",
}

LIGHT_TOKENS = {
    "bg": "#F6F8FC",
    "surface": "#FFFFFF",
    "surface2": "#EDF1F8",
    "border": "#D4DCE8",
    "text": "#0F172A",
    "muted": "#64748B",
    "accent": "#0284C7",
    "accent_hover": "#0369A1",
    "secondary": "#4F46E5",
    "green": "#059669",
    "amber": "#D97706",
    "red": "#E11D48",
    "purple": "#4F46E5",
}


def tokens(theme: str = "dark") -> dict[str, str]:
    return LIGHT_TOKENS if theme == "light" else DARK_TOKENS


def build_qss(theme: str = "dark") -> str:
    t = tokens(theme)
    return f"""
    QWidget {{
        color: {t['text']};
        font-family: "Segoe UI Variable", "Segoe UI", "Inter", sans-serif;
        font-size: 13px;
    }}
    QDialog, QMainWindow {{
        background-color: {t['bg']};
    }}
    QFrame#PopoverCard {{
        background-color: {t['bg']};
        border: 1px solid {t['border']};
        border-radius: 18px;
    }}
    QFrame#SubCard {{
        background-color: {t['surface']};
        border: 1px solid {t['border']};
        border-radius: 12px;
    }}
    QFrame#ConfirmCard {{
        background-color: {t['surface']};
        border: 1.5px solid {t['accent']};
        border-radius: 14px;
    }}
    QLineEdit, QTextEdit, QPlainTextEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
        background-color: {t['surface2']};
        border: 1px solid {t['border']};
        border-radius: 10px;
        padding: 7px 11px;
        color: {t['text']};
        selection-background-color: {t['accent']};
        selection-color: #08090C;
    }}
    QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QComboBox:focus {{
        border: 1.5px solid {t['accent']};
    }}
    QComboBox::drop-down {{
        border: none;
        width: 22px;
    }}
    QComboBox QAbstractItemView {{
        background-color: {t['surface']};
        border: 1px solid {t['border']};
        color: {t['text']};
        selection-background-color: {t['accent']};
        selection-color: #08090C;
        padding: 4px;
    }}
    QPushButton {{
        background-color: {t['surface2']};
        border: 1px solid {t['border']};
        border-radius: 9px;
        padding: 6px 12px;
        font-weight: 500;
    }}
    QPushButton:hover {{
        background-color: {t['border']};
    }}
    QPushButton:pressed {{
        background-color: {t['surface']};
    }}
    QPushButton#PrimaryBtn {{
        background-color: {t['accent']};
        border: none;
        color: #08090C;
        font-weight: 700;
    }}
    QPushButton#PrimaryBtn:hover {{
        background-color: {t['accent_hover']};
    }}
    QPushButton#DangerBtn {{
        background-color: {t['red']};
        border: none;
        color: #FFFFFF;
        font-weight: 600;
    }}
    QPushButton#ModeBtn {{
        background-color: transparent;
        border: none;
        border-radius: 8px;
        padding: 5px 8px;
        color: {t['muted']};
        font-size: 12px;
        font-weight: 600;
    }}
    QPushButton#ModeBtn:hover {{
        color: {t['text']};
    }}
    QPushButton#ModeBtn:checked {{
        background-color: {t['accent']};
        color: #08090C;
    }}
    QPushButton#MacroPill {{
        background-color: {t['surface2']};
        border: 1px solid {t['border']};
        border-radius: 12px;
        padding: 4px 9px;
        font-size: 11.5px;
        color: {t['text']};
    }}
    QPushButton#MacroPill:hover {{
        border-color: {t['accent']};
        color: {t['accent']};
    }}
    QPushButton#IconBtn {{
        background-color: {t['surface2']};
        border: 1px solid {t['border']};
        border-radius: 9px;
        padding: 0px;
        font-size: 14px;
    }}
    QPushButton#IconBtn:hover {{
        background-color: {t['border']};
        border-color: {t['accent']};
    }}
    QTabWidget::pane {{
        border: 1px solid {t['border']};
        border-radius: 11px;
        background-color: {t['surface']};
        padding: 6px;
    }}
    QTabBar::tab {{
        background-color: transparent;
        color: {t['muted']};
        padding: 8px 12px;
        border-radius: 8px;
        margin-right: 3px;
        font-weight: 600;
        font-size: 12px;
    }}
    QTabBar::tab:selected {{
        background-color: {t['surface2']};
        color: {t['text']};
    }}
    QProgressBar {{
        background-color: {t['surface2']};
        border: none;
        border-radius: 4px;
        height: 6px;
        text-align: center;
    }}
    QProgressBar::chunk {{
        background-color: {t['accent']};
        border-radius: 4px;
    }}
    QCheckBox {{
        spacing: 8px;
    }}
    QScrollArea {{
        border: none;
        background: transparent;
    }}
    QScrollBar:vertical {{
        width: 8px;
        background: transparent;
    }}
    QScrollBar::handle:vertical {{
        background: {t['border']};
        border-radius: 4px;
        min-height: 24px;
    }}
    QTableWidget {{
        background-color: {t['surface']};
        border: 1px solid {t['border']};
        border-radius: 9px;
        gridline-color: {t['border']};
    }}
    QHeaderView::section {{
        background-color: {t['surface2']};
        color: {t['muted']};
        border: none;
        padding: 6px;
        font-weight: 600;
    }}
    """


def make_app_pixmap(state: str = "idle", size: int = 64) -> QPixmap:
    """Return the minimalist Zero emblem with an optional subtle live-state dot."""
    if ZERO_ICON_PNG.exists():
        base = QPixmap(str(ZERO_ICON_PNG))
        if not base.isNull():
            pm = base.scaled(
                size, size,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            if state != "idle":
                dot_color = {
                    "listening": QColor("#34D399"),
                    "thinking": QColor("#818CF8"),
                    "working": QColor("#38BDF8"),
                    "paused": QColor("#F5A623"),
                    "waiting": QColor("#F5A623"),
                    "error": QColor("#F43F5E"),
                }.get(state)
                if dot_color is not None:
                    p = QPainter(pm)
                    p.setRenderHint(QPainter.RenderHint.Antialiasing)
                    r = max(4.0, size * 0.14)
                    p.setBrush(dot_color)
                    p.setPen(QPen(QColor("#08090C"), max(1.5, size * 0.04)))
                    p.drawEllipse(QPointF(size - r - 2, size - r - 2), r, r)
                    p.end()
            return pm

    # Clean geometric Zero fallback emblem
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    m = size * 0.06
    p.setPen(QPen(QColor("#252936"), max(1.0, size * 0.025)))
    p.setBrush(QColor("#08090C"))
    p.drawRoundedRect(m, m, size - 2 * m, size - 2 * m, size * 0.24, size * 0.24)
    grad = QLinearGradient(size * 0.25, size * 0.2, size * 0.75, size * 0.8)
    grad.setColorAt(0, QColor("#38BDF8"))
    grad.setColorAt(1, QColor("#6366F1"))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(grad, max(3.0, size * 0.11)))
    p.drawEllipse(QPointF(size * 0.5, size * 0.5), size * 0.24, size * 0.24)
    p.setPen(QPen(QColor("#38BDF8"), max(2.0, size * 0.07), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.drawLine(QPointF(size * 0.34, size * 0.66), QPointF(size * 0.66, size * 0.34))
    p.end()
    return pm


def make_app_icon(state: str = "idle", size: int = 64) -> QIcon:
    return QIcon(make_app_pixmap(state=state, size=size))
