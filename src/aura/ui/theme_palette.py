"""Unified Dark (Studio Obsidian Slate) and Light (Studio Daylight) theme tokens and QSS."""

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
    window_bg="#0B1014",
    panel_bg="#0E1418",
    surface_bg="#0F151A",
    elevated_bg="#141D24",
    hover_bg="#19242D",
    selected_bg="#162129",
    selected_border="#243440",
    border="#1C2730",
    border_strong="#273642",
    text_primary="#EAF0F5",
    text_secondary="#B2C0CC",
    text_muted="#738494",
    accent="#10B981",
    accent_hover="#18CA8F",
    accent_text="#FFFFFF",
    danger="#DC2626",
    danger_hover="#EF4444",
    user_bubble_bg="#141C23",
    user_bubble_border="#202D37",
    user_speaker="#EAF0F5",
    assistant_bubble_bg="#0F151A",
    assistant_bubble_border="#0F151A",
    assistant_speaker="#EAF0F5",
    inline_code_bg="#18232C",
    inline_code_fg="#C8D6E2",
    card_bg="#131C23",
    card_border="#212F39",
    code_bg="#0B1014",
    code_header_bg="#131C23",
    code_border="#22313C",
    code_fg="#E6EDF3",
    scrollbar_track="#0B1014",
    scrollbar_thumb="#22313C",
    scrollbar_thumb_hover="#314656",
)

LIGHT_PALETTE = ThemePalette(
    is_dark=False,
    window_bg="#F3F6F9",
    panel_bg="#EBF0F5",
    surface_bg="#FFFFFF",
    elevated_bg="#F1F5F9",
    hover_bg="#E2E8F0",
    selected_bg="#E2E8F0",
    selected_border="#94A3B8",
    border="#D5DEE6",
    border_strong="#94A3B8",
    text_primary="#0F172A",
    text_secondary="#334155",
    text_muted="#64748B",
    accent="#059669",
    accent_hover="#047857",
    accent_text="#FFFFFF",
    danger="#DC2626",
    danger_hover="#B91C1C",
    user_bubble_bg="#F1F5F9",
    user_bubble_border="#CBD5E1",
    user_speaker="#0F172A",
    assistant_bubble_bg="#FFFFFF",
    assistant_bubble_border="#FFFFFF",
    assistant_speaker="#0F172A",
    inline_code_bg="#E2E8F0",
    inline_code_fg="#065F46",
    card_bg="#F8FAFC",
    card_border="#CBD5E1",
    code_bg="#0E1418",
    code_header_bg="#162028",
    code_border="#22313C",
    code_fg="#E6EDF3",
    scrollbar_track="#EBF0F5",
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
            "PENDING": ("#FCD34D", "#3B280E"),
            "APPROVED": ("#34D399", "#0E261F"),
            "RUNNING": ("#7DD3FC", "#0C354C"),
            "SUCCESS": ("#34D399", "#0E261F"),
            "FAILED": ("#FCA5A5", "#3B1C20"),
            "DENIED": ("#FCA5A5", "#3B1C20"),
        }
        return mapping.get(key, ("#B2C0CC", "#18232C"))

    mapping = {
        "PENDING": ("#92400E", "#FEF3C7"),
        "APPROVED": ("#065F46", "#D1FAE5"),
        "RUNNING": ("#0369A1", "#E0F2FE"),
        "SUCCESS": ("#065F46", "#D1FAE5"),
        "FAILED": ("#991B1B", "#FEE2E2"),
        "DENIED": ("#7F1D1D", "#FECACA"),
    }
    return mapping.get(key, ("#334155", "#E2E8F0"))


def build_unified_qss(is_dark: bool) -> str:
    """Generate the exact Upgraded Studio Workspace Qt stylesheet."""
    p = get_palette(is_dark)
    titlebar_bg = "#131B20" if is_dark else "#E3EBF2"
    amber_bg = "#1F190F" if is_dark else "#FFFBEB"
    amber_border = "#7B561A" if is_dark else "#D97706"
    amber_fg = "#FBBF24" if is_dark else "#92400E"
    amber_pill_bg = "#3A290E" if is_dark else "#FEF3C7"
    emerald_soft_bg = "#0E261F" if is_dark else "#ECFDF5"
    emerald_soft_border = "#1A5240" if is_dark else "#6EE7B7"
    emerald_fg = "#34D399" if is_dark else "#047857"
    deny_bg = "#3B1C20" if is_dark else "#FEE2E2"
    deny_hover = "#4F2329" if is_dark else "#FECACA"
    deny_border = "#772B33" if is_dark else "#DC2626"
    deny_fg = "#F4B0B6" if is_dark else "#991B1B"

    return f"""
QMainWindow, QDialog {{
    background-color: {p.window_bg};
    color: {p.text_primary};
    font-family: "Segoe UI", "Inter", sans-serif;
    font-size: 13px;
}}
QWidget {{
    color: {p.text_primary};
    font-family: "Segoe UI", "Inter", sans-serif;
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
    background-color: transparent;
    border-color: {p.border};
}}
QSplitter::handle {{
    background-color: {p.border};
}}
QSplitter::handle:horizontal {{
    width: 1px;
}}
QSplitter::handle:vertical {{
    height: 1px;
}}
QScrollArea#richTranscriptView {{
    background-color: {p.surface_bg};
    border: none;
    border-radius: 0px;
}}
QScrollArea#richTranscriptView > QWidget > QWidget {{
    background-color: {p.surface_bg};
}}
QLineEdit, QPlainTextEdit, QTextEdit, QTextBrowser {{
    background-color: {p.elevated_bg};
    color: {p.text_primary};
    border: 1px solid {p.border};
    border-radius: 8px;
    padding: 6px 10px;
    selection-background-color: {p.accent};
    selection-color: {p.accent_text};
}}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus {{
    border: 1px solid {p.accent};
}}
QComboBox {{
    background-color: {emerald_soft_bg};
    color: {p.text_primary};
    border: 1px solid {emerald_soft_border};
    border-radius: 7px;
    padding: 4px 10px;
    min-height: 20px;
    font-size: 12px;
    font-weight: 500;
}}
QComboBox:hover {{
    border-color: {p.accent};
}}
QComboBox::drop-down {{
    border: none;
    width: 20px;
    background: transparent;
}}
QComboBox QAbstractItemView {{
    background-color: {p.elevated_bg};
    color: {p.text_primary};
    border: 1px solid {p.border_strong};
    selection-background-color: {emerald_soft_bg};
    selection-color: {p.text_primary};
    outline: 0;
}}
QListWidget, QTableWidget, QTreeWidget {{
    background-color: {p.panel_bg};
    color: {p.text_primary};
    border: 1px solid {p.border};
    border-radius: 8px;
    padding: 4px;
    outline: 0;
    alternate-background-color: {p.surface_bg};
}}
QListWidget::item {{
    color: {p.text_secondary};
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
    border: none;
}}
QHeaderView::section {{
    background-color: {p.elevated_bg};
    color: {p.text_secondary};
    border: none;
    border-bottom: 1px solid {p.border};
    padding: 6px 8px;
    font-weight: 600;
}}
QTabWidget::pane {{
    border: none;
    background-color: {p.panel_bg};
}}
QTabBar {{
    background-color: {p.panel_bg};
}}
QTabBar::tab {{
    background: transparent;
    color: {p.text_muted};
    padding: 13px 16px 11px 16px;
    font-size: 13px;
    font-weight: 600;
    border: none;
    border-bottom: 2px solid transparent;
}}
QTabBar::tab:hover {{
    color: {p.text_primary};
}}
QTabBar::tab:selected {{
    color: {p.text_primary};
    border-bottom: 2px solid {p.accent};
}}
QPushButton {{
    background-color: {p.elevated_bg};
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
    font-weight: 700;
}}
QPushButton[role="primary"]:hover {{
    background-color: {p.accent_hover};
    border-color: {p.accent_hover};
}}
QPushButton[role="danger"] {{
    background-color: {deny_bg};
    color: {deny_fg};
    border: 1px solid {deny_border};
    font-weight: 600;
}}
QPushButton[role="danger"]:hover {{
    background-color: {deny_hover};
}}
QPushButton[role="icon_ghost"] {{
    background: transparent;
    border: none;
    border-radius: 6px;
    padding: 5px;
    color: {p.text_muted};
}}
QPushButton[role="icon_ghost"]:hover {{
    background-color: {p.hover_bg};
    color: {p.text_primary};
}}
QPushButton[role="mode_toggle"] {{
    background-color: transparent;
    color: {p.text_muted};
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 4px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton[role="mode_toggle"]:hover {{
    color: {p.text_primary};
}}
QPushButton[role="mode_toggle"]:checked {{
    background-color: {p.elevated_bg};
    color: {p.text_primary};
    border: 1px solid {p.border_strong};
    font-weight: 600;
}}
QCheckBox {{
    color: {p.text_muted};
    spacing: 8px;
    background: transparent;
    font-size: 11.5px;
}}
QCheckBox::indicator {{
    width: 14px;
    height: 14px;
    border: 1px solid {p.border_strong};
    border-radius: 3px;
    background-color: {p.surface_bg};
}}
QCheckBox::indicator:checked {{
    background-color: {p.accent};
    border-color: {p.accent};
}}
QProgressBar {{
    background-color: {p.elevated_bg};
    border: none;
    border-radius: 3px;
    text-align: center;
}}
QProgressBar::chunk {{
    background-color: {p.accent};
    border-radius: 3px;
}}
QMenu {{
    background-color: {p.elevated_bg};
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
    background-color: {emerald_soft_bg};
    color: {emerald_fg};
}}
QScrollBar:vertical {{
    background: {p.scrollbar_track};
    width: 7px;
    margin: 2px;
    border-radius: 3px;
}}
QScrollBar::handle:vertical {{
    background: {p.scrollbar_thumb};
    min-height: 24px;
    border-radius: 3px;
}}
QScrollBar::handle:vertical:hover {{
    background: {p.scrollbar_thumb_hover};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0px;
}}
QScrollBar:horizontal {{
    background: {p.scrollbar_track};
    height: 7px;
    margin: 2px;
    border-radius: 3px;
}}
QScrollBar::handle:horizontal {{
    background: {p.scrollbar_thumb};
    min-width: 24px;
    border-radius: 3px;
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
    width: 0px;
}}

/* --- Exact Upgraded Studio Workspace Chrome --- */
QFrame#studioTitleBar {{
    background-color: {titlebar_bg};
    border: none;
    border-bottom: 1px solid {p.border};
}}
QFrame#studioLeftPane {{
    background-color: {p.panel_bg};
    border: none;
    border-right: 1px solid {p.border};
}}
QPushButton#studioNewChatButton {{
    background-color: {p.accent};
    color: #FFFFFF;
    border: none;
    border-radius: 7px;
    padding: 8px 12px;
    font-size: 13px;
    font-weight: 700;
}}
QPushButton#studioNewChatButton:hover {{
    background-color: {p.accent_hover};
}}
QFrame#studioTopBar {{
    background-color: {p.surface_bg};
    border: none;
    border-bottom: 1px solid {p.border};
}}
QPushButton#studioSearchButton {{
    background-color: {p.elevated_bg};
    color: {p.text_muted};
    border: 1px solid {p.border_strong};
    border-radius: 7px;
    padding: 6px 12px;
    text-align: left;
    font-size: 12.5px;
    font-weight: 400;
}}
QPushButton#studioSearchButton:hover {{
    border-color: {p.accent};
    color: {p.text_secondary};
}}
QFrame#studioModePill, QFrame#studioTargetPill {{
    background-color: {p.elevated_bg};
    border: 1px solid {p.border_strong};
    border-radius: 7px;
}}
QComboBox#connectivityModeCombo {{
    background: transparent;
    border: none;
    color: {p.text_primary};
    padding: 2px 4px;
    font-size: 12px;
    font-weight: 600;
}}
QLabel#activeTargetLabel {{
    color: {p.text_secondary};
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#resetTargetButton {{
    background: transparent;
    border: none;
    color: {p.text_muted};
    padding: 0px 4px;
    font-size: 12px;
    font-weight: 700;
}}
QPushButton#resetTargetButton:hover {{
    color: {p.text_primary};
}}
QWidget#studioCenterPane {{
    background-color: {p.surface_bg};
}}
QFrame#studioChatHeader {{
    background-color: {p.surface_bg};
    border: none;
    border-bottom: 1px solid {p.border};
}}
QPushButton#studioVoicePill {{
    background-color: {p.elevated_bg};
    color: {p.text_muted};
    border: 1px solid {p.border_strong};
    border-radius: 7px;
    padding: 4px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#studioVoicePill:checked {{
    background-color: {emerald_soft_bg};
    color: {emerald_fg};
    border: 1px solid {emerald_soft_border};
    font-weight: 600;
}}
QFrame#studioComposerCard {{
    background-color: {p.elevated_bg};
    border: 1px solid {p.border_strong};
    border-radius: 10px;
}}
QFrame#studioModeTrack {{
    background-color: {p.window_bg};
    border: 1px solid {p.border};
    border-radius: 7px;
}}
QFrame#studioPolicyBadge {{
    background-color: {emerald_soft_bg};
    border: 1px solid {emerald_soft_border};
    border-radius: 6px;
}}
QLabel#studioPolicyBadgeLabel {{
    color: {emerald_fg};
    font-size: 11.5px;
    font-weight: 600;
}}
QPushButton#studioPttButton {{
    background-color: {emerald_soft_bg};
    color: {emerald_fg};
    border: 1px solid {emerald_soft_border};
    border-radius: 16px;
    padding: 5px 14px;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.4px;
}}
QPushButton#studioPttButton:hover {{
    border-color: {p.accent};
    color: {p.text_primary};
}}
QPushButton#studioSendButton {{
    background-color: {p.accent};
    color: #FFFFFF;
    border: none;
    border-radius: 8px;
    padding: 0px;
}}
QPushButton#studioSendButton:hover {{
    background-color: {p.accent_hover};
}}
QFrame#studioInspectorPane {{
    background-color: {p.panel_bg};
    border: none;
    border-left: 1px solid {p.border};
}}
QFrame#studioTaskCard {{
    background-color: {p.card_bg};
    border: 1px solid {p.card_border};
    border-radius: 9px;
}}
QLabel#studioTaskStatusPill {{
    background-color: {amber_pill_bg};
    color: {amber_fg};
    border: 1px solid {amber_border};
    border-radius: 4px;
    padding: 2px 7px;
    font-size: 10px;
    font-weight: 700;
}}
QLabel#studioTaskStatusPill[state="ready"] {{
    background-color: {emerald_soft_bg};
    color: {emerald_fg};
    border: 1px solid {emerald_soft_border};
}}
QFrame#studioApprovalCard {{
    background-color: {amber_bg};
    border: 1px solid {amber_border};
    border-radius: 10px;
}}
QLabel#studioApprovalHeading {{
    color: {amber_fg};
    font-size: 12px;
    font-weight: 700;
    letter-spacing: 0.3px;
}}
QLabel#studioRiskBadge {{
    background-color: {amber_pill_bg};
    color: {amber_fg};
    border: 1px solid {amber_border};
    border-radius: 5px;
    padding: 2px 7px;
    font-size: 10px;
    font-weight: 700;
}}
QLabel#studioDigestBadge {{
    background-color: {p.card_bg};
    color: {p.text_secondary};
    border: 1px solid {p.border_strong};
    border-radius: 4px;
    padding: 2px 7px;
    font-family: "Cascadia Code", "Consolas", monospace;
    font-size: 10.5px;
}}
QPushButton#studioApproveBtn {{
    background-color: {p.accent};
    color: #FFFFFF;
    border: none;
    border-radius: 7px;
    padding: 8px 12px;
    font-size: 12px;
    font-weight: 700;
}}
QPushButton#studioApproveBtn:hover {{
    background-color: {p.accent_hover};
}}
QPushButton#studioApproveBtn:disabled {{
    background-color: {emerald_soft_bg};
    color: {p.text_muted};
}}
QPushButton#studioDenyBtn {{
    background-color: {deny_bg};
    color: {deny_fg};
    border: 1px solid {deny_border};
    border-radius: 7px;
    padding: 8px 12px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#studioDenyBtn:hover {{
    background-color: {deny_hover};
}}
QPushButton#studioDenyBtn:disabled {{
    background-color: {p.elevated_bg};
    color: {p.text_muted};
    border-color: {p.border};
}}
QFrame#studioPrivacyFooter {{
    background-color: {p.window_bg};
    border: none;
    border-top: 1px solid {p.border};
}}
"""
