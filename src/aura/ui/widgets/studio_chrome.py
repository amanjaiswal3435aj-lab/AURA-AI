"""Upgraded Studio Workspace chrome: title bar, top command bar, 7-item nav, and footer."""

from __future__ import annotations

import getpass

from PySide6.QtCore import QPoint, QPointF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from aura import __version__ as AURA_VERSION
from aura.ui.theme_palette import get_palette
from aura.ui.widgets.studio_icons import render_studio_icon


class StudioBrandMark(QWidget):
    """Geometric emerald AURA emblem matching the Studio Workspace identity."""

    def __init__(
        self,
        size: int = 34,
        *,
        flat: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._flat = flat
        self.setFixedSize(size, size)

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt override
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())

        if not self._flat:
            bg_grad = QLinearGradient(0.0, 0.0, w, h)
            bg_grad.setColorAt(0.0, QColor("#12362B"))
            bg_grad.setColorAt(1.0, QColor("#0B201B"))
            painter.setBrush(bg_grad)
            painter.setPen(QPen(QColor("#1B5A47"), 1.0))
            painter.drawRoundedRect(1.0, 1.0, w - 2.0, h - 2.0, 8.0, 8.0)

        path = QPainterPath()
        path.moveTo(w * 0.50, h * 0.18)
        path.lineTo(w * 0.80, h * 0.78)
        path.lineTo(w * 0.65, h * 0.78)
        path.lineTo(w * 0.50, h * 0.45)
        path.lineTo(w * 0.35, h * 0.78)
        path.lineTo(w * 0.20, h * 0.78)
        path.closeSubpath()

        glyph_grad = QLinearGradient(0.0, h * 0.18, w, h * 0.80)
        glyph_grad.setColorAt(0.0, QColor("#34D399"))
        glyph_grad.setColorAt(1.0, QColor("#10B981"))
        painter.setBrush(glyph_grad)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawPath(path)

        painter.setBrush(QColor("#A7F3D0"))
        painter.drawEllipse(QPointF(w * 0.50, h * 0.66), w * 0.055, h * 0.055)
        painter.end()


class StudioTitleBar(QFrame):
    """Slim 34px frameless Studio title bar: emerald mark + title + window caption icons."""

    minimize_requested = Signal()
    maximize_requested = Signal()
    close_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("studioTitleBar")
        self.setFixedHeight(34)
        self._drag_offset: QPoint | None = None

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 0, 6, 0)
        layout.setSpacing(8)

        self._mark = StudioBrandMark(18, flat=True, parent=self)
        layout.addWidget(self._mark)

        self._left_label = QLabel("AURA AI — Studio Workspace", self)
        self._left_label.setStyleSheet("font-size: 11.5px; font-weight: 500;")
        layout.addWidget(self._left_label)
        layout.addStretch(1)

        self._min_btn = QPushButton(self)
        self._max_btn = QPushButton(self)
        self._close_btn = QPushButton(self)
        for btn, tip in (
            (self._min_btn, "Minimize"),
            (self._max_btn, "Maximize / Restore"),
            (self._close_btn, "Close"),
        ):
            btn.setFixedSize(32, 26)
            btn.setToolTip(tip)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setIconSize(QSize(13, 13))

        self._min_btn.clicked.connect(self.minimize_requested.emit)
        self._max_btn.clicked.connect(self.maximize_requested.emit)
        self._close_btn.clicked.connect(self.close_requested.emit)

        layout.addWidget(self._min_btn)
        layout.addWidget(self._max_btn)
        layout.addWidget(self._close_btn)

        self.apply_theme(True)

    def apply_theme(self, is_dark: bool) -> None:
        """Apply dark or light styling and vector caption buttons."""
        p = get_palette(is_dark)
        self._left_label.setStyleSheet(f"color: {p.text_secondary}; font-size: 11.5px;")
        self._min_btn.setIcon(render_studio_icon("minimize", color=p.text_secondary, size=13))
        self._max_btn.setIcon(render_studio_icon("maximize", color=p.text_secondary, size=13))
        self._close_btn.setIcon(render_studio_icon("close", color=p.text_secondary, size=13))
        win_qss = (
            "QPushButton { background: transparent; border: none; border-radius: 5px; }"
            f"QPushButton:hover {{ background: {p.hover_bg}; }}"
        )
        self._min_btn.setStyleSheet(win_qss)
        self._max_btn.setStyleSheet(win_qss)
        self._close_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; border-radius: 5px; }"
            "QPushButton:hover { background: #C42B1C; }"
        )

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton:
            win = self.window()
            if win is not None and not win.isMaximized():
                self._drag_offset = event.globalPosition().toPoint() - win.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if self._drag_offset is not None and bool(event.buttons() & Qt.MouseButton.LeftButton):
            win = self.window()
            if win is not None and not win.isMaximized():
                win.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        self._drag_offset = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton:
            self.maximize_requested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class StudioBrandHeader(QFrame):
    """Left-pane header with AURA emblem, Studio Workspace version, and emerald + New Chat CTA."""

    new_chat_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("studioBrandHeader")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 10)
        layout.setSpacing(12)

        brand_row = QHBoxLayout()
        brand_row.setContentsMargins(0, 0, 0, 0)
        brand_row.setSpacing(10)

        self._mark = StudioBrandMark(36, parent=self)
        brand_row.addWidget(self._mark)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(1)

        self._title_label = QLabel("AURA AI", self)
        title_font = QFont("Segoe UI", 12)
        title_font.setBold(True)
        self._title_label.setFont(title_font)

        self._subtitle_label = QLabel(f"Studio Workspace v{AURA_VERSION}", self)
        self._subtitle_label.setProperty("role", "muted")

        text_col.addWidget(self._title_label)
        text_col.addWidget(self._subtitle_label)
        brand_row.addLayout(text_col, 1)
        layout.addLayout(brand_row)

        self._new_chat_btn = QPushButton("  New Chat", self)
        self._new_chat_btn.setObjectName("studioNewChatButton")
        self._new_chat_btn.setIcon(render_studio_icon("plus", color="#FFFFFF", size=14, stroke=2.0))
        self._new_chat_btn.setIconSize(QSize(14, 14))
        self._new_chat_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._new_chat_btn.setFixedHeight(36)
        self._new_chat_btn.clicked.connect(self.new_chat_requested.emit)
        layout.addWidget(self._new_chat_btn)

        self.apply_theme(True)

    @property
    def new_chat_button(self) -> QPushButton:
        """Expose the primary emerald + New Chat button."""
        return self._new_chat_btn

    def apply_theme(self, is_dark: bool) -> None:
        """Update header typography colors for dark or light mode."""
        p = get_palette(is_dark)
        self.setStyleSheet("QFrame#studioBrandHeader { background: transparent; border: none; }")
        self._title_label.setStyleSheet(
            f"color: {p.text_primary}; font-size: 15px; font-weight: 700;"
        )
        self._subtitle_label.setStyleSheet(f"color: {p.text_muted}; font-size: 11px;")


class _StudioNavRow(QFrame):
    """Single left-sidebar navigation item with vector icon and right-aligned pill count badge."""

    clicked = Signal(str)

    def __init__(
        self,
        page_key: str,
        title: str,
        icon_name: str,
        *,
        show_badge: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._page_key = page_key
        self._icon_name = icon_name
        self._show_badge = show_badge
        self._active = False
        self._hovered = False
        self._is_dark = True
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(34)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 4, 10, 4)
        layout.setSpacing(10)

        self._icon_label = QLabel(self)
        self._icon_label.setFixedSize(16, 16)
        layout.addWidget(self._icon_label)

        self._title_label = QLabel(title, self)
        layout.addWidget(self._title_label, 1)

        self._badge_label = QLabel("0", self)
        self._badge_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._badge_label.setMinimumWidth(24)
        self._badge_label.setVisible(show_badge)
        layout.addWidget(self._badge_label)

        self._refresh_style()

    def set_count(self, count: int) -> None:
        """Update the right-aligned numeric pill badge."""
        self._badge_label.setText(str(max(0, int(count))))
        if self._show_badge:
            self._badge_label.setVisible(True)

    def set_active(self, active: bool) -> None:
        """Highlight this nav item with the emerald left accent bar."""
        self._active = bool(active)
        self._refresh_style()

    def apply_theme(self, is_dark: bool) -> None:
        """Sync dark or light mode styling."""
        self._is_dark = is_dark
        self._refresh_style()

    def _refresh_style(self) -> None:
        p = get_palette(self._is_dark)
        emerald_bg = "#0E261F" if self._is_dark else "#ECFDF5"
        emerald_border = "#1A5240" if self._is_dark else "#6EE7B7"
        emerald_fg = "#34D399" if self._is_dark else "#047857"
        pill_bg = (
            "#133B2E"
            if (self._active and self._is_dark)
            else ("#D1FAE5" if self._active else p.elevated_bg)
        )
        pill_fg = emerald_fg if self._active else p.text_muted

        if self._active:
            self.setStyleSheet(
                f"_StudioNavRow {{"
                f" background-color: {emerald_bg};"
                f" border: 1px solid {emerald_border};"
                f" border-left: 3px solid {p.accent};"
                f" border-radius: 6px;"
                f"}}"
            )
            fg = emerald_fg
            icon_color = emerald_fg
        elif self._hovered:
            self.setStyleSheet(
                f"_StudioNavRow {{"
                f" background-color: {p.hover_bg};"
                f" border: 1px solid transparent;"
                f" border-radius: 6px;"
                f"}}"
            )
            fg = p.text_primary
            icon_color = p.text_primary
        else:
            self.setStyleSheet(
                "_StudioNavRow { background: transparent; border: 1px solid transparent; }"
            )
            fg = p.text_secondary
            icon_color = p.text_muted

        weight = "600" if self._active else "500"
        self._title_label.setStyleSheet(f"color: {fg}; font-size: 12.5px; font-weight: {weight};")
        self._badge_label.setStyleSheet(
            f"background-color: {pill_bg}; color: {pill_fg};"
            " border-radius: 9px; padding: 1px 7px; font-size: 10.5px; font-weight: 600;"
        )
        self._icon_label.setPixmap(
            render_studio_icon(self._icon_name, color=icon_color, size=16).pixmap(16, 16)
        )

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._hovered = True
        self._refresh_style()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._hovered = False
        self._refresh_style()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self._page_key)
            event.accept()
            return
        super().mousePressEvent(event)


class StudioPrimaryNav(QFrame):
    """Exact 7-item left navigation matching the upgraded Studio Workspace mockup."""

    page_selected = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("studioPrimaryNav")
        self._rows: dict[str, _StudioNavRow] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 2, 10, 8)
        layout.setSpacing(2)

        specs = (
            ("chat", "Chats", "chat", True),
            ("knowledge", "Knowledge", "knowledge", True),
            ("memory", "Memory", "memory", True),
            ("workflows", "Workflows", "workflows", True),
            ("integrations", "Integrations", "plug", True),
            ("proactive", "Scheduler", "calendar", False),
            ("history", "Audit Log", "clipboard", False),
        )
        for key, label, icon_name, show_badge in specs:
            row = _StudioNavRow(key, label, icon_name, show_badge=show_badge, parent=self)
            row.clicked.connect(self.page_selected.emit)
            self._rows[key] = row
            layout.addWidget(row)

        self.set_active_page("chat")

    def set_active_page(self, page_key: str) -> None:
        """Mark the active navigation item."""
        for key, row in self._rows.items():
            row.set_active(key == page_key)

    def set_badge_counts(
        self,
        *,
        chats: int | None = None,
        knowledge_docs: int | None = None,
        memories: int | None = None,
        workflows: int | None = None,
        integrations: int | None = None,
    ) -> None:
        """Update numeric pill badges for nav modules."""
        mapping = {
            "chat": chats,
            "knowledge": knowledge_docs,
            "memory": memories,
            "workflows": workflows,
            "integrations": integrations,
        }
        for key, val in mapping.items():
            if val is not None and key in self._rows:
                self._rows[key].set_count(val)

    def apply_theme(self, is_dark: bool) -> None:
        """Sync nav rows to dark or light mode."""
        for row in self._rows.values():
            row.apply_theme(is_dark)


class StudioTopBar(QFrame):
    """50px command bar spanning Center & Right panes: Ctrl+K search, Mode, Target, Ctx meter."""

    search_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("studioTopBar")
        self.setFixedHeight(50)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 8, 16, 8)
        layout.setSpacing(10)

        self._search_btn = QPushButton(
            "  Search chats, memory, workflows, or tools... (Ctrl+K)",
            self,
        )
        self._search_btn.setObjectName("studioSearchButton")
        self._search_btn.setIconSize(QSize(14, 14))
        self._search_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._search_btn.setMinimumWidth(260)
        self._search_btn.setMaximumWidth(420)
        self._search_btn.setFixedHeight(34)
        self._search_btn.clicked.connect(self.search_clicked.emit)
        layout.addWidget(self._search_btn, 1)

        layout.addStretch(1)

        self._mode_pill = QFrame(self)
        self._mode_pill.setObjectName("studioModePill")
        self._mode_pill.setFixedHeight(32)
        self._mode_layout = QHBoxLayout(self._mode_pill)
        self._mode_layout.setContentsMargins(10, 0, 6, 0)
        self._mode_layout.setSpacing(6)

        self._mode_dot = QLabel(self._mode_pill)
        self._mode_dot.setFixedSize(9, 9)
        self._mode_prefix = QLabel("Mode:", self._mode_pill)
        self._mode_prefix.setProperty("role", "muted")
        self._mode_layout.addWidget(self._mode_dot)
        self._mode_layout.addWidget(self._mode_prefix)
        layout.addWidget(self._mode_pill)

        self._target_pill = QFrame(self)
        self._target_pill.setObjectName("studioTargetPill")
        self._target_pill.setFixedHeight(32)
        self._target_layout = QHBoxLayout(self._target_pill)
        self._target_layout.setContentsMargins(10, 0, 6, 0)
        self._target_layout.setSpacing(4)
        layout.addWidget(self._target_pill)

        ctx_col = QVBoxLayout()
        ctx_col.setContentsMargins(6, 0, 0, 0)
        ctx_col.setSpacing(4)

        self._ctx_label = QLabel("0 / 4k ctx", self)
        self._ctx_label.setObjectName("studioCtxMeterLabel")
        self._ctx_label.setAlignment(Qt.AlignmentFlag.AlignRight)

        self._ctx_bar = QProgressBar(self)
        self._ctx_bar.setObjectName("studioCtxMeterBar")
        self._ctx_bar.setRange(0, 100)
        self._ctx_bar.setValue(0)
        self._ctx_bar.setTextVisible(False)
        self._ctx_bar.setFixedSize(96, 5)

        ctx_col.addWidget(self._ctx_label)
        ctx_col.addWidget(self._ctx_bar)
        layout.addLayout(ctx_col)

        self.apply_theme(True)

    @property
    def search_button(self) -> QPushButton:
        """Expose the Ctrl+K search trigger button."""
        return self._search_btn

    @property
    def target_layout(self) -> QHBoxLayout:
        """Return layout hosting active_target_label and reset_target_button."""
        return self._target_layout

    def mount_connectivity_selector(self, widget: QWidget) -> None:
        """Mount the routing mode QComboBox inside the top-bar routing pill."""
        widget.setParent(self._mode_pill)
        self._mode_layout.addWidget(widget)

    def set_routing_dot_color(self, color_hex: str) -> None:
        """Update the live status indicator dot on the Mode pill."""
        self._mode_dot.setPixmap(render_studio_icon("dot", color=color_hex, size=9).pixmap(9, 9))

    def set_context_usage(self, used_tokens: int, max_tokens: int = 4096) -> None:
        """Update the compact context window usage meter."""
        safe_max = max(1, int(max_tokens))
        safe_used = max(0, int(used_tokens))
        pct = min(100, int(round((safe_used / safe_max) * 100)))

        def _fmt(val: int) -> str:
            if val >= 1000:
                return f"{val / 1000.0:.1f}k"
            return str(val)

        self._ctx_label.setText(f"{_fmt(safe_used)} / {_fmt(safe_max)} ctx")
        self._ctx_bar.setValue(pct)

    def apply_theme(self, is_dark: bool) -> None:
        """Apply dark or light styling and vector icons to top bar."""
        p = get_palette(is_dark)
        self._search_btn.setIcon(render_studio_icon("search", color=p.text_muted, size=14))
        self._mode_dot.setPixmap(render_studio_icon("dot", color="#10B981", size=9).pixmap(9, 9))
        self._ctx_label.setStyleSheet(f"color: {p.text_muted}; font-size: 11px;")
        self._mode_prefix.setStyleSheet(f"color: {p.text_muted}; font-size: 12px;")


class StudioSidebarFooter(QFrame):
    """Bottom-left telemetry strip (Ollama, CPU/RAM) and user profile with theme toggle."""

    settings_requested = Signal()
    theme_toggle_requested = Signal()

    def __init__(
        self,
        *,
        user_name: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("studioSidebarFooter")
        resolved_name = (user_name or getpass.getuser() or "Aman Jaiswal").strip()
        initials = "".join(part[0].upper() for part in resolved_name.split()[:2]) or "AJ"

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 10)
        layout.setSpacing(8)

        tel_row = QHBoxLayout()
        tel_row.setContentsMargins(0, 0, 0, 0)
        tel_row.setSpacing(6)

        self._ollama_dot = QLabel(self)
        self._ollama_dot.setFixedSize(9, 9)
        self._ollama_label = QLabel("Ollama Connected", self)

        self._telemetry_label = QLabel("CPU --% · RAM --", self)
        self._telemetry_label.setObjectName("studioTelemetryLabel")
        self._telemetry_label.setAlignment(Qt.AlignmentFlag.AlignRight)

        self._ollama_label.setMinimumWidth(0)
        self._telemetry_label.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self._telemetry_label.setMinimumWidth(0)
        tel_row.addWidget(self._ollama_dot)
        tel_row.addWidget(self._ollama_label, 1)
        layout.addLayout(tel_row)
        layout.addWidget(self._telemetry_label)

        sep = QFrame(self)
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setFixedHeight(1)
        layout.addWidget(sep)

        user_row = QHBoxLayout()
        user_row.setContentsMargins(0, 0, 0, 0)
        user_row.setSpacing(8)

        self._avatar = QLabel(initials, self)
        self._avatar.setFixedSize(30, 30)
        self._avatar.setAlignment(Qt.AlignmentFlag.AlignCenter)

        name_col = QVBoxLayout()
        name_col.setContentsMargins(0, 0, 0, 0)
        name_col.setSpacing(0)
        self._user_name_btn = QPushButton(resolved_name, self)
        self._user_name_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._user_name_btn.setToolTip("Open Settings")
        self._user_name_btn.clicked.connect(self.settings_requested.emit)
        self._user_role_label = QLabel("Admin · Local User", self)
        name_col.addWidget(self._user_name_btn)
        name_col.addWidget(self._user_role_label)

        self._theme_btn = QPushButton(self)
        self._theme_btn.setObjectName("studioThemeToggleButton")
        self._theme_btn.setProperty("role", "icon_ghost")
        self._theme_btn.setToolTip("Toggle Dark / Light theme")
        self._theme_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._theme_btn.setFixedSize(26, 26)
        self._theme_btn.setIconSize(QSize(15, 15))
        self._theme_btn.clicked.connect(self.theme_toggle_requested.emit)

        user_row.addWidget(self._avatar)
        user_row.addLayout(name_col, 1)
        user_row.addWidget(self._theme_btn)
        layout.addLayout(user_row)

        self.apply_theme(True)

    @property
    def theme_button(self) -> QPushButton:
        """Expose the theme toggle button."""
        return self._theme_btn

    def set_user_display(self, name: str, role: str = "Admin · Local User") -> None:
        """Update displayed local user profile name and initials."""
        cleaned = name.strip() or "Local User"
        initials = "".join(part[0].upper() for part in cleaned.split()[:2]) or "AJ"
        self._avatar.setText(initials)
        self._user_name_btn.setText(cleaned)
        self._user_role_label.setText(role)

    def set_ollama_status(self, label: str, *, connected: bool = True) -> None:
        """Update Ollama connectivity label and indicator dot."""
        self._ollama_label.setText(label)
        dot_color = "#10B981" if connected else "#F59E0B"
        self._ollama_dot.setPixmap(render_studio_icon("dot", color=dot_color, size=9).pixmap(9, 9))

    def set_system_telemetry(self, cpu_percent: float, ram_gb: float) -> None:
        """Update live CPU percentage and RAM gigabytes display."""
        self._telemetry_label.setText(f"CPU {cpu_percent:.0f}% · RAM {ram_gb:.1f}GB")

    def apply_theme(self, is_dark: bool) -> None:
        """Refresh footer typography, avatar badge, and sun/moon theme icon."""
        p = get_palette(is_dark)
        self._ollama_dot.setPixmap(render_studio_icon("dot", color="#10B981", size=9).pixmap(9, 9))
        self._ollama_label.setStyleSheet(f"color: {p.text_secondary}; font-size: 10.5px;")
        self._telemetry_label.setStyleSheet(f"color: {p.text_muted}; font-size: 10.5px;")
        self._user_name_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; padding: 0px;"
            f" text-align: left; color: {p.text_primary}; font-size: 12.5px; font-weight: 600; }}"
            f"QPushButton:hover {{ color: {p.accent}; }}"
        )
        self._user_role_label.setStyleSheet(f"color: {p.text_muted}; font-size: 10.5px;")
        self._avatar.setStyleSheet(
            f"background-color: {p.elevated_bg};"
            f"color: {p.accent};"
            f"border: 1px solid {p.border_strong};"
            "border-radius: 15px;"
            "font-size: 11px;"
            "font-weight: 700;"
        )
        self._theme_btn.setIcon(
            render_studio_icon("sun" if is_dark else "moon", color=p.text_muted, size=15)
        )
