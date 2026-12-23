"""Frameless always-on-top Floating Desktop Companion Orb for AURA AI."""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum

from PySide6.QtCore import QPoint, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import QMenu, QWidget

from aura.ui.theme_palette import get_palette


class OrbState(StrEnum):
    """Visual presence state reflected by the floating Companion Orb."""

    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"
    ACTING = "acting"
    APPROVAL_NEEDED = "approval_needed"
    INTERRUPTED = "interrupted"


_STATE_LABELS: dict[OrbState, str] = {
    OrbState.IDLE: "AURA Ready",
    OrbState.LISTENING: "Listening…",
    OrbState.THINKING: "Thinking…",
    OrbState.SPEAKING: "Speaking…",
    OrbState.ACTING: "Working…",
    OrbState.APPROVAL_NEEDED: "Approval Needed",
    OrbState.INTERRUPTED: "Interrupted",
}


@dataclass
class OrbCadenceState:
    """Smoothed speaking-cadence energy tracker with privacy and interrupt guards."""

    mode: str = OrbState.IDLE.value
    energy: float = 0.0
    private_mode: bool = False

    def set_mode(self, mode: str) -> None:
        self.mode = mode
        if mode in {OrbState.IDLE.value, OrbState.INTERRUPTED.value}:
            self.energy = 0.0
        elif mode != OrbState.SPEAKING.value:
            self.energy = max(0.0, self.energy * 0.5)

    def set_private_mode(self, enabled: bool) -> None:
        self.private_mode = bool(enabled)
        if self.private_mode:
            self.energy = 0.0

    def apply_pulse(self, level: float) -> float:
        if self.private_mode:
            self.energy = 0.0
            return 0.0
        if self.mode != OrbState.SPEAKING.value:
            self.energy = max(0.0, self.energy * 0.5)
            return self.energy
        clamped = max(0.0, min(1.0, float(level)))
        self.energy = max(clamped, self.energy * 0.72)
        return self.energy

    def decay_tick(self) -> float:
        if self.private_mode or self.mode != OrbState.SPEAKING.value:
            self.energy = 0.0
            return 0.0
        self.energy = 0.0 if self.energy < 0.02 else self.energy * 0.88
        return self.energy

    def interrupt(self) -> None:
        self.mode = OrbState.INTERRUPTED.value
        self.energy = 0.0


class CompanionOrbWidget(QWidget):
    """Compact translucent floating orb with zero idle animation CPU usage."""

    clicked = Signal()
    double_clicked = Signal()
    interrupt_requested = Signal()
    listen_requested = Signal()
    show_main_requested = Signal()
    hide_requested = Signal()
    theme_toggle_requested = Signal()

    def __init__(self, *, is_dark: bool = True, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("companionOrbWidget")
        self.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFixedSize(68, 68)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self._is_dark = bool(is_dark)
        self._state = OrbState.IDLE
        self._phase = 0.0
        self._cadence = OrbCadenceState()
        self._dragging = False
        self._moved = False
        self._drag_offset = QPoint()

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(45)
        self._anim_timer.timeout.connect(self._advance_animation)

        self.setToolTip(_STATE_LABELS[self._state])
        self.position_default()

    @property
    def state(self) -> OrbState:
        """Return the current OrbState."""
        return self._state

    @property
    def is_animating(self) -> bool:
        """Return whether the pulse animation timer is currently active."""
        return self._anim_timer.isActive()

    @property
    def status_label(self) -> str:
        """Return human-readable label for the current OrbState."""
        return _STATE_LABELS[self._state]

    def set_state(self, state: OrbState | str, *, detail: str = "") -> None:
        """Update orb state and start/stop animation timer to save laptop battery."""
        resolved = state if isinstance(state, OrbState) else OrbState(state)
        self._state = resolved
        self._cadence.set_mode(resolved.value)
        tip = f"{_STATE_LABELS[resolved]} — {detail}" if detail else _STATE_LABELS[resolved]
        self.setToolTip(tip)
        should_animate = self.isVisible() and resolved not in {
            OrbState.IDLE,
            OrbState.INTERRUPTED,
        }
        if should_animate and not self._anim_timer.isActive():
            self._anim_timer.start()
        elif not should_animate and self._anim_timer.isActive():
            self._anim_timer.stop()
            self._phase = 0.0
        self.update()

    def apply_theme(self, is_dark: bool) -> None:
        """Switch palette tokens between Obsidian-Slate Dark and Studio Daylight Light."""
        self._is_dark = bool(is_dark)
        self.update()

    def position_default(self) -> None:
        """Place the orb cleanly near the bottom-right corner of the primary screen."""
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        self.move(avail.right() - self.width() - 28, avail.bottom() - self.height() - 36)

    def _state_color(self) -> QColor:
        palette = get_palette(self._is_dark)
        if self._state is OrbState.LISTENING:
            return QColor("#10B981")
        if self._state is OrbState.SPEAKING:
            return QColor("#38BDF8")
        if self._state is OrbState.THINKING:
            return QColor("#818CF8")
        if self._state is OrbState.ACTING:
            return QColor("#F59E0B")
        if self._state is OrbState.APPROVAL_NEEDED:
            return QColor(palette.danger)
        if self._state is OrbState.INTERRUPTED:
            return QColor("#94A3B8")
        return QColor(palette.accent)

    @property
    def cadence_energy(self) -> float:
        """Return current smoothed speaking cadence energy (0.0-1.0)."""
        return self._cadence.energy

    def set_private_mode(self, enabled: bool) -> None:
        """Suppress speaking cadence pulses when privacy mode is active."""
        self._cadence.set_private_mode(enabled)
        self.update()

    def set_cadence_level(self, level: float) -> float:
        """Apply a normalized TTS chunk cadence pulse (0.0-1.0)."""
        energy = self._cadence.apply_pulse(level)
        if self.isVisible():
            self.update()
        return energy

    def _advance_animation(self) -> None:
        self._phase = (self._phase + 0.18) % (2.0 * math.pi)
        self._cadence.decay_tick()
        self.update()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        if self._state not in {OrbState.IDLE, OrbState.INTERRUPTED}:
            self._anim_timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt override
        if self._anim_timer.isActive():
            self._anim_timer.stop()
        super().hideEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt override
        palette = get_palette(self._is_dark)
        accent = self._state_color()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        cx = self.width() / 2.0
        cy = self.height() / 2.0
        base_pulse = (
            (math.sin(self._phase) + 1.0) * 0.5 if self._anim_timer.isActive() else 0.0
        )
        cadence = self._cadence.energy if self._state is OrbState.SPEAKING else 0.0
        pulse = min(1.0, max(base_pulse, cadence)) if cadence > 0.0 else base_pulse

        halo_r = 25.0 + (pulse * 5.0)
        halo_color = QColor(accent)
        halo_color.setAlpha(int(45 + pulse * 70))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(halo_color)
        painter.drawEllipse(QRectF(cx - halo_r, cy - halo_r, halo_r * 2, halo_r * 2))

        core_r = 21.0
        bg_color = QColor(palette.panel_bg)
        bg_color.setAlpha(242)
        painter.setBrush(bg_color)
        ring_pen = QPen(accent, 2.2)
        painter.setPen(ring_pen)
        painter.drawEllipse(QRectF(cx - core_r, cy - core_r, core_r * 2, core_r * 2))

        if self._state in {OrbState.LISTENING, OrbState.SPEAKING, OrbState.ACTING}:
            bar_pen = QPen(accent, 2.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            painter.setPen(bar_pen)
            cadence_scale = (
                0.55 + (0.65 * cadence)
                if self._state is OrbState.SPEAKING and cadence > 0.0
                else 1.0
            )
            offsets = (-9.0, -3.0, 3.0, 9.0)
            for idx, dx in enumerate(offsets):
                amp = (4.5 + 7.0 * abs(math.sin(self._phase + idx * 0.9))) * cadence_scale
                painter.drawLine(
                    int(cx + dx),
                    int(cy - amp),
                    int(cx + dx),
                    int(cy + amp),
                )
        elif self._state is OrbState.APPROVAL_NEEDED:
            painter.setPen(QPen(accent, 3.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawLine(int(cx), int(cy - 8), int(cx), int(cy + 2))
            painter.setBrush(accent)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(QRectF(cx - 2.0, cy + 5.5, 4.0, 4.0))
        else:
            mark_color = QColor(
                accent if self._state is OrbState.THINKING else palette.text_primary
            )
            painter.setPen(QPen(mark_color, 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawLine(int(cx - 7), int(cy + 7), int(cx), int(cy - 8))
            painter.drawLine(int(cx), int(cy - 8), int(cx + 7), int(cy + 7))
            painter.drawLine(int(cx - 4), int(cy + 2), int(cx + 4), int(cy + 2))

        painter.end()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._moved = False
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if self._dragging and (event.buttons() & Qt.MouseButton.LeftButton):
            target = event.globalPosition().toPoint() - self._drag_offset
            self.move(target)
            self._moved = True
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            if not self._moved:
                if self._state is OrbState.SPEAKING:
                    self.interrupt_requested.emit()
                else:
                    self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton:
            self.double_clicked.emit()
            self.show_main_requested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event) -> None:  # noqa: N802 - Qt override
        menu = QMenu(self)
        act_show = menu.addAction("Open Studio Workspace")
        act_listen = menu.addAction("Start Listening")
        act_stop = menu.addAction("Interrupt Speech")
        menu.addSeparator()
        act_theme = menu.addAction("Toggle Dark / Light")
        act_hide = menu.addAction("Hide Companion Orb")
        chosen = menu.exec(event.globalPos())
        if chosen == act_show:
            self.show_main_requested.emit()
        elif chosen == act_listen:
            self.listen_requested.emit()
        elif chosen == act_stop:
            self.interrupt_requested.emit()
        elif chosen == act_theme:
            self.theme_toggle_requested.emit()
        elif chosen == act_hide:
            self.hide()
            self.hide_requested.emit()
