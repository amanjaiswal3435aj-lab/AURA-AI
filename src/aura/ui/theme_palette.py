"""Unified Dark (Midnight Slate) and Light (Crisp Daylight) theme tokens and QSS."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ThemePalette:
    """High-contrast semantic color tokens for AURA AI desktop UI."""

    is_dark: bool
    window_bg: str
    panel_bg: str
    surface_bg: str
    elevated_bg: str
    hover_bg: str
    selected_bg: str
    selected_border: str
    border: str
    border_strong: str
    text_primary: str
    text_secondary: str
    text_muted: str
    accent: str
    accent_hover: str
    accent_text: str
    danger: str
    danger_hover: str
    user_bubble_bg: str
    user_bubble_border: str
    user_speaker: str
    assistant_bubble_bg: str
    assistant_bubble_border: str
    assistant_speaker: str
    inline_code_bg: str
    inline_code_fg: str
    card_bg: str
    card_border: str
    code_bg: str
    code_header_bg: str
    code_border: str
    code_fg: str
    scrollbar_track: str
    scrollbar_thumb: str
    scrollbar_thumb_hover: str


DARK_PALETTE = ThemePalette(
    is_dark=True,
    window_bg="#0B1120",
    panel_bg="#111827",
    surface_bg="#162032",
    elevated_bg="#1E293B",
    hover_bg="#243247",
    selected_bg="#1D3557",
    selected_border="#38BDF8",
    border="#263248",
    border_strong="#3B4D6B",
    text_primary="#F1F5F9",
    text_secondary="#CBD5E1",
    text_muted="#94A3B8",
    accent="#2563EB",
    accent_hover="#3B82F6",
    accent_text="#FFFFFF",
    danger="#DC2626",
    danger_hover="#EF4444",
    user_bubble_bg="#172554",
    user_bubble_border="#2563EB",
    user_speaker="#93C5FD",
    assistant_bubble_bg="#131C2E",
    assistant_bubble_border="#263248",
    assistant_speaker="#E2E8F0",
    inline_code_bg="#1E293B",
    inline_code_fg="#7DD3FC",
    card_bg="#162032",
    card_border="#334155",
    code_bg="#090F1D",
    code_header_bg="#1E293B",
    code_border="#334155",
    code_fg="#F8FAFC",
    scrollbar_track="#0F172A",
    scrollbar_thumb="#334155",
    scrollbar_thumb_hover="#475569",
)

LIGHT_PALETTE = ThemePalette(
    is_dark=False,
    window_bg="#F8FAFC",
    panel_bg="#F1F5F9",
    surface_bg="#FFFFFF",
    elevated_bg="#F1F5F9",
    hover_bg="#E2E8F0",
    selected_bg="#DBEAFE",
    selected_border="#2563EB",
    border="#CBD5E1",
    border_strong="#94A3B8",
    text_primary="#0F172A",
    text_secondary="#334155",
    text_muted="#475569",
    accent="#2563EB",
    accent_hover="#1D4ED8",
    accent_text="#FFFFFF",
    danger="#DC2626",
    danger_hover="#B91C1C",
    user_bubble_bg="#EFF6FF",
    user_bubble_border="#93C5FD",
    user_speaker="#1D4ED8",
    assistant_bubble_bg="#FFFFFF",
    assistant_bubble_border="#CBD5E1",
    assistant_speaker="#0F172A",
    inline_code_bg="#E2E8F0",
    inline_code_fg="#0F172A",
    card_bg="#F1F5F9",
    card_border="#CBD5E1",
    code_bg="#0F172A",
    code_header_bg="#1E293B",
    code_border="#334155",
    code_fg="#F8FAFC",
    scrollbar_track="#F1F5F9",
    scrollbar_thumb="#CBD5E1",
    scrollbar_thumb_hover="#94A3B8",
)


def get_palette(is_dark: bool) -> ThemePalette:
    """Return the semantic palette matching dark or light mode."""
    return DARK_PALETTE if is_dark else LIGHT_PALETTE


def status_badge_colors(status: str, *, is_dark: bool) -> tuple[str, str]:
    """Return (foreground, background) hex pair for a tool status badge."""
    key = status.strip().upper()
    if is_dark:
        mapping = {
            "PENDING": ("#FDE68A", "#451A03"),
            "APPROVED": ("#BFDBFE", "#1E3A8A"),
            "RUNNING": ("#BAE6FD", "#0C4A6E"),
            "SUCCESS": ("#BBF7D0", "#14532D"),
            "FAILED": ("#FECACA", "#7F1D1D"),
            "DENIED": ("#FECACA", "#7F1D1D"),
        }
        return mapping.get(key, ("#E2E8F0", "#334155"))

    mapping = {
        "PENDING": ("#92400E", "#FEF3C7"),
        "APPROVED": ("#1E40AF", "#DBEAFE"),
        "RUNNING": ("#0369A1", "#E0F2FE"),
        "SUCCESS": ("#166534", "#DCFCE7"),
        "FAILED": ("#991B1B", "#FEE2E2"),
        "DENIED": ("#7F1D1D", "#FECACA"),
    }
    return mapping.get(key, ("#334155", "#E2E8F0"))


def build_unified_qss(is_dark: bool) -> str:
    """Generate a cohesive, high-contrast Qt stylesheet for the full desktop UI."""
    p = get_palette(is_dark)
    return f"""
QMainWindow, QDialog {{
    background-color: {p.window_bg};
    color: {p.text_primary};
}}
QWidget {{
    color: {p.text_primary};
}}
QLabel {{
    color: {p.text_primary};
    background: transparent;
}}
QLabel[role="title"] {{
    font-size: 15px;
    font-weight: 700;
    color: {p.text_primary};
}}
QLabel[role="muted"] {{
    color: {p.text_muted};
}}
QFrame, QScrollArea {{
    background-color: {p.window_bg};
    border-color: {p.border};
}}
QScrollArea#richTranscriptView {{
    background-color: {p.surface_bg};
    border: 1px solid {p.border};
    border-radius: 10px;
}}
QScrollArea#richTranscriptView > QWidget > QWidget {{
    background-color: {p.surface_bg};
}}
QLineEdit, QPlainTextEdit, QTextEdit, QTextBrowser {{
    background-color: {p.surface_bg};
    color: {p.text_primary};
    border: 1px solid {p.border};
    border-radius: 8px;
    padding: 6px 8px;
    selection-background-color: {p.accent};
    selection-color: {p.accent_text};
}}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus {{
    border: 1px solid {p.selected_border};
}}
QComboBox {{
    background-color: {p.surface_bg};
    color: {p.text_primary};
    border: 1px solid {p.border};
    border-radius: 7px;
    padding: 5px 10px;
    min-height: 20px;
}}
QComboBox:hover {{
    border-color: {p.border_strong};
}}
QComboBox::drop-down {{
    border-left: 1px solid {p.border};
    width: 24px;
    background-color: {p.elevated_bg};
    border-top-right-radius: 6px;
    border-bottom-right-radius: 6px;
}}
QComboBox QAbstractItemView {{
    background-color: {p.surface_bg};
    color: {p.text_primary};
    border: 1px solid {p.border_strong};
    selection-background-color: {p.selected_bg};
    selection-color: {p.text_primary};
    outline: 0;
}}
QListWidget {{
    background-color: {p.panel_bg};
    color: {p.text_primary};
    border: 1px solid {p.border};
    border-radius: 8px;
    padding: 4px;
    outline: 0;
}}
QListWidget::item {{
    color: {p.text_primary};
    border-radius: 6px;
    padding: 5px 8px;
    margin: 1px 0;
}}
QListWidget::item:hover {{
    background-color: {p.hover_bg};
    color: {p.text_primary};
}}
QListWidget::item:selected {{
    background-color: {p.selected_bg};
    color: {p.text_primary};
    border: 1px solid {p.selected_border};
}}
QPushButton {{
    background-color: {p.surface_bg};
    color: {p.text_primary};
    border: 1px solid {p.border};
    border-radius: 7px;
    padding: 6px 12px;
    font-weight: 600;
}}
QPushButton:hover {{
    background-color: {p.hover_bg};
    border-color: {p.border_strong};
}}
QPushButton:disabled {{
    color: {p.text_muted};
    background-color: {p.panel_bg};
    border-color: {p.border};
}}
QPushButton[role="primary"] {{
    background-color: {p.accent};
    color: {p.accent_text};
    border: 1px solid {p.accent};
}}
QPushButton[role="primary"]:hover {{
    background-color: {p.accent_hover};
    border-color: {p.accent_hover};
}}
QPushButton[role="danger"] {{
    background-color: {p.danger};
    color: #FFFFFF;
    border: 1px solid {p.danger};
}}
QPushButton[role="danger"]:hover {{
    background-color: {p.danger_hover};
}}
QPushButton[role="mode_toggle"] {{
    background-color: {p.surface_bg};
    color: {p.text_secondary};
    border: 1px solid {p.border};
}}
QPushButton[role="mode_toggle"]:checked {{
    background-color: {p.accent};
    color: {p.accent_text};
    border: 1px solid {p.accent};
}}
QCheckBox {{
    color: {p.text_primary};
    spacing: 6px;
    background: transparent;
}}
QCheckBox::indicator {{
    width: 15px;
    height: 15px;
    border: 1px solid {p.border_strong};
    border-radius: 4px;
    background-color: {p.surface_bg};
}}
QCheckBox::indicator:checked {{
    background-color: {p.accent};
    border-color: {p.accent};
}}
QMenu {{
    background-color: {p.surface_bg};
    color: {p.text_primary};
    border: 1px solid {p.border_strong};
    border-radius: 8px;
    padding: 4px;
}}
QMenu::item {{
    padding: 6px 14px;
    border-radius: 5px;
    color: {p.text_primary};
}}
QMenu::item:selected {{
    background-color: {p.selected_bg};
    color: {p.text_primary};
}}
QToolTip {{
    background-color: {p.elevated_bg};
    color: {p.text_primary};
    border: 1px solid {p.border_strong};
    border-radius: 6px;
    padding: 4px 8px;
}}
QScrollBar:vertical {{
    background: {p.scrollbar_track};
    width: 10px;
    margin: 2px;
    border-radius: 5px;
}}
QScrollBar::handle:vertical {{
    background: {p.scrollbar_thumb};
    min-height: 24px;
    border-radius: 5px;
}}
QScrollBar::handle:vertical:hover {{
    background: {p.scrollbar_thumb_hover};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0px;
}}
QScrollBar:horizontal {{
    background: {p.scrollbar_track};
    height: 10px;
    margin: 2px;
    border-radius: 5px;
}}
QScrollBar::handle:horizontal {{
    background: {p.scrollbar_thumb};
    min-width: 24px;
    border-radius: 5px;
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
    width: 0px;
}}
"""
