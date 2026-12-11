"""AURA AI modern split-pane login screen built natively with PySide6.

Draws a clean dark slate & cyan/indigo interface with QPainter and layered
native Qt widgets—no background image or glossy sweep overlays required.
"""

from __future__ import annotations

import sys

from PySide6.QtCore import QPoint, QPointF, QRectF, QSettings, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from aura.core.auth import LocalAuthService


class EyeToggleButton(QPushButton):
    """Vector eye icon button for toggling password visibility."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._password_visible = False
        self.setFixedSize(36, 36)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Show password")
        self.setAccessibleName("Show or hide password")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setStyleSheet(
            "QPushButton { background: transparent; border: none; border-radius: 8px; }"
            "QPushButton:hover { background: rgba(148, 163, 184, 0.14); }"
        )
        self.clicked.connect(self._toggle_state)

    def _toggle_state(self) -> None:
        self._password_visible = not self._password_visible
        self.setToolTip("Hide password" if self._password_visible else "Show password")
        self.update()

    @property
    def password_visible(self) -> bool:
        return self._password_visible

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = QColor("#38BDF8") if self._password_visible else QColor("#94A3B8")
        painter.setPen(QPen(color, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.setBrush(Qt.BrushStyle.NoBrush)

        cx = self.width() / 2.0
        cy = self.height() / 2.0
        eye = QPainterPath()
        eye.moveTo(cx - 10.0, cy)
        eye.cubicTo(cx - 4.5, cy - 6.5, cx + 4.5, cy - 6.5, cx + 10.0, cy)
        eye.cubicTo(cx + 4.5, cy + 6.5, cx - 4.5, cy + 6.5, cx - 10.0, cy)
        painter.drawPath(eye)
        painter.drawEllipse(QPointF(cx, cy), 2.6, 2.6)

        if not self._password_visible:
            painter.drawLine(QPointF(cx - 10.5, cy + 9.5), QPointF(cx + 10.5, cy - 9.5))


class CaptionButton(QPushButton):
    """Crisp vector window caption button for minimize, maximize/restore, and close."""

    def __init__(self, kind: str, tooltip: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._kind = kind
        self.setFixedSize(34, 30)
        self.setToolTip(tooltip)
        self.setAccessibleName(tooltip)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        if kind == "close":
            self.setStyleSheet(
                "QPushButton { background: transparent; border: none; border-radius: 7px; }"
                "QPushButton:hover { background: #E11D48; }"
                "QPushButton:pressed { background: #BE123C; }"
            )
        else:
            self.setStyleSheet(
                "QPushButton { background: transparent; border: none; border-radius: 7px; }"
                "QPushButton:hover { background: rgba(148, 163, 184, 0.16); }"
                "QPushButton:pressed { background: rgba(148, 163, 184, 0.26); }"
            )

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        hovered = self.underMouse()
        if self._kind == "close" and hovered:
            stroke_color = QColor("#FFFFFF")
        elif hovered:
            stroke_color = QColor("#F8FAFC")
        else:
            stroke_color = QColor("#94A3B8")

        pen = QPen(stroke_color, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        cx = self.width() / 2.0
        cy = self.height() / 2.0

        if self._kind == "minimize":
            painter.drawLine(QPointF(cx - 5.0, cy), QPointF(cx + 5.0, cy))
        elif self._kind == "maximize":
            painter.drawRoundedRect(QRectF(cx - 4.8, cy - 4.8, 9.6, 9.6), 1.8, 1.8)
        elif self._kind == "close":
            painter.drawLine(QPointF(cx - 4.5, cy - 4.5), QPointF(cx + 4.5, cy + 4.5))
            painter.drawLine(QPointF(cx + 4.5, cy - 4.5), QPointF(cx - 4.5, cy + 4.5))


class RememberCheckBox(QCheckBox):
    """Checkbox with a custom vector check mark instead of a solid filled square."""

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet(
            "QCheckBox {"
            " color: #CBD5E1; font-family: 'Segoe UI'; font-size: 13px;"
            " spacing: 9px; background: transparent;"
            "}"
        )

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        box_size = 18.0
        box_x = 1.0
        box_y = (self.height() - box_size) / 2.0
        box_rect = QRectF(box_x, box_y, box_size, box_size)

        checked = self.isChecked()
        hovered = self.underMouse()

        if checked:
            fill_color = QColor("#132642")
            border_color = QColor("#7DD3FC" if hovered else "#38BDF8")
        elif hovered:
            fill_color = QColor("#152038")
            border_color = QColor("#38BDF8")
        else:
            fill_color = QColor("#121B2E")
            border_color = QColor("#475569")

        painter.setBrush(fill_color)
        painter.setPen(QPen(border_color, 1.5))
        painter.drawRoundedRect(box_rect, 4.5, 4.5)

        if checked:
            tick = QPainterPath()
            tick.moveTo(box_x + 4.3, box_y + 9.4)
            tick.lineTo(box_x + 7.6, box_y + 12.8)
            tick.lineTo(box_x + 13.8, box_y + 5.6)

            tick_pen = QPen(
                QColor("#38BDF8"),
                2.0,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
            painter.setPen(tick_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(tick)

        label_text = self.text()
        if label_text:
            text_left = box_x + box_size + 9.0
            text_rect = QRectF(text_left, 0.0, max(0.0, self.width() - text_left), self.height())
            painter.setPen(QColor("#F8FAFC" if checked or hovered else "#CBD5E1"))
            painter.setFont(self.font())
            painter.drawText(
                text_rect,
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                label_text,
            )


class AuraEmblemWidget(QWidget):
    """Minimal geometric AURA prism mark painted with QPainter."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(76, 76)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        w = float(self.width())
        h = float(self.height())

        grad = QLinearGradient(0.0, 0.0, w, h)
        grad.setColorAt(0.0, QColor("#38BDF8"))
        grad.setColorAt(0.55, QColor("#818CF8"))
        grad.setColorAt(1.0, QColor("#C084FC"))

        card = QPainterPath()
        card.addRoundedRect(QRectF(2.0, 2.0, w - 4.0, h - 4.0), 20.0, 20.0)
        painter.fillPath(card, QColor("#111A2E"))
        painter.setPen(QPen(QColor("#263554"), 1.2))
        painter.drawPath(card)

        prism = QPainterPath()
        prism.moveTo(w * 0.50, h * 0.20)
        prism.lineTo(w * 0.78, h * 0.76)
        prism.lineTo(w * 0.61, h * 0.76)
        prism.lineTo(w * 0.50, h * 0.52)
        prism.lineTo(w * 0.39, h * 0.76)
        prism.lineTo(w * 0.22, h * 0.76)
        prism.closeSubpath()

        painter.setPen(Qt.PenStyle.NoPen)
        painter.fillPath(prism, grad)


class CreateAccountDialog(QDialog):
    """Modal dialog for registering a local AURA AI account."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("AURA AI — Create Local Account")
        self.setModal(True)
        self.setMinimumWidth(380)
        self.setStyleSheet(
            "QDialog { background-color: #0D1424; color: #F8FAFC; }"
            "QLabel { color: #CBD5E1; font-family: 'Segoe UI'; font-size: 13px; }"
            "QLineEdit {"
            " background-color: #121B2E; color: #F8FAFC;"
            " border: 1px solid #24324D; border-radius: 8px;"
            " padding: 8px 12px; font-family: 'Segoe UI'; font-size: 13.5px;"
            "}"
            "QLineEdit:focus { border: 1.5px solid #38BDF8; }"
            "QPushButton {"
            " min-height: 36px; border-radius: 8px; padding: 0 14px;"
            " font-family: 'Segoe UI'; font-size: 13px; font-weight: 600;"
            "}"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(14)

        title = QLabel("Create local account")
        title.setStyleSheet("color: #F8FAFC; font-size: 18px; font-weight: 700;")
        subtitle = QLabel("Credentials are hashed locally with scrypt (min. 8 chars).")
        subtitle.setWordWrap(True)
        subtitle.setStyleSheet("color: #94A3B8; font-size: 12px;")

        layout.addWidget(title)
        layout.addWidget(subtitle)

        form = QFormLayout()
        form.setSpacing(10)

        self.identifier_edit = QLineEdit(self)
        self.identifier_edit.setPlaceholderText("Username or email")

        self.password_edit = QLineEdit(self)
        self.password_edit.setPlaceholderText("At least 8 characters")
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)

        self.confirm_edit = QLineEdit(self)
        self.confirm_edit.setPlaceholderText("Repeat password")
        self.confirm_edit.setEchoMode(QLineEdit.EchoMode.Password)

        form.addRow("Account", self.identifier_edit)
        form.addRow("Password", self.password_edit)
        form.addRow("Confirm", self.confirm_edit)
        layout.addLayout(form)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)

        cancel_btn = QPushButton("Cancel", self)
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.setStyleSheet("background: #131D33; color: #CBD5E1; border: 1px solid #263554;")
        cancel_btn.clicked.connect(self.reject)

        create_btn = QPushButton("Create Account", self)
        create_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        create_btn.setStyleSheet(
            "background: qlineargradient(x1:0, y1:0, x2:1, y2:0,"
            " stop:0 #38BDF8, stop:1 #818CF8);"
            " color: #05101F; border: none;"
        )
        create_btn.clicked.connect(self._accept_if_valid)

        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(create_btn)
        layout.addLayout(btn_row)

    def _accept_if_valid(self) -> None:
        identifier = self.identifier_edit.text().strip()
        password = self.password_edit.text()
        confirm = self.confirm_edit.text()

        if not identifier:
            QMessageBox.warning(self, "Missing account", "Enter a username or email.")
            self.identifier_edit.setFocus()
            return
        if len(password) < 8:
            QMessageBox.warning(self, "Weak password", "Password must be at least 8 characters.")
            self.password_edit.setFocus()
            return
        if password != confirm:
            QMessageBox.warning(self, "Mismatch", "Passwords do not match.")
            self.confirm_edit.clear()
            self.confirm_edit.setFocus()
            return
        self.accept()

    def values(self) -> tuple[str, str]:
        return self.identifier_edit.text().strip(), self.password_edit.text()


class ResetPasswordDialog(QDialog):
    """Modal dialog for resetting a local AURA AI account password."""

    def __init__(self, initial_identifier: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("AURA AI — Reset Local Password")
        self.setModal(True)
        self.setMinimumWidth(380)
        self.setStyleSheet(
            "QDialog { background-color: #0D1424; color: #F8FAFC; }"
            "QLabel { color: #CBD5E1; font-family: 'Segoe UI'; font-size: 13px; }"
            "QLineEdit {"
            " background-color: #121B2E; color: #F8FAFC;"
            " border: 1px solid #24324D; border-radius: 8px;"
            " padding: 8px 12px; font-family: 'Segoe UI'; font-size: 13.5px;"
            "}"
            "QLineEdit:focus { border: 1.5px solid #38BDF8; }"
            "QPushButton {"
            " min-height: 36px; border-radius: 8px; padding: 0 14px;"
            " font-family: 'Segoe UI'; font-size: 13px; font-weight: 600;"
            "}"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(14)

        title = QLabel("Reset local password")
        title.setStyleSheet("color: #F8FAFC; font-size: 18px; font-weight: 700;")
        subtitle = QLabel("Enter an existing account and a new password (min. 8 chars).")
        subtitle.setWordWrap(True)
        subtitle.setStyleSheet("color: #94A3B8; font-size: 12px;")

        layout.addWidget(title)
        layout.addWidget(subtitle)

        form = QFormLayout()
        form.setSpacing(10)

        self.identifier_edit = QLineEdit(self)
        self.identifier_edit.setPlaceholderText("Username or email")
        if initial_identifier:
            self.identifier_edit.setText(initial_identifier)

        self.password_edit = QLineEdit(self)
        self.password_edit.setPlaceholderText("New password (at least 8 chars)")
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)

        self.confirm_edit = QLineEdit(self)
        self.confirm_edit.setPlaceholderText("Confirm new password")
        self.confirm_edit.setEchoMode(QLineEdit.EchoMode.Password)

        form.addRow("Account", self.identifier_edit)
        form.addRow("New Password", self.password_edit)
        form.addRow("Confirm", self.confirm_edit)
        layout.addLayout(form)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)

        cancel_btn = QPushButton("Cancel", self)
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.setStyleSheet("background: #131D33; color: #CBD5E1; border: 1px solid #263554;")
        cancel_btn.clicked.connect(self.reject)

        save_btn = QPushButton("Update Password", self)
        save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_btn.setStyleSheet(
            "background: qlineargradient(x1:0, y1:0, x2:1, y2:0,"
            " stop:0 #38BDF8, stop:1 #818CF8);"
            " color: #05101F; border: none;"
        )
        save_btn.clicked.connect(self._accept_if_valid)

        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(save_btn)
        layout.addLayout(btn_row)

    def _accept_if_valid(self) -> None:
        identifier = self.identifier_edit.text().strip()
        password = self.password_edit.text()
        confirm = self.confirm_edit.text()

        if not identifier:
            QMessageBox.warning(self, "Missing account", "Enter your username or email.")
            self.identifier_edit.setFocus()
            return
        if len(password) < 8:
            QMessageBox.warning(
                self, "Weak password", "New password must be at least 8 characters."
            )
            self.password_edit.setFocus()
            return
        if password != confirm:
            QMessageBox.warning(self, "Mismatch", "Passwords do not match.")
            self.confirm_edit.clear()
            self.confirm_edit.setFocus()
            return
        self.accept()

    def values(self) -> tuple[str, str]:
        return self.identifier_edit.text().strip(), self.password_edit.text()


class LoginCanvas(QWidget):
    """Modern split-pane login canvas with native PySide6 controls."""

    login_requested = Signal(str, str, bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(980, 620)
        self.setMouseTracking(True)

        self.settings = QSettings("AURA AI", "Desktop Login")
        self._drag_offset: QPoint | None = None

        self._build_ui()
        self._load_saved_username()

    def _style_input(self, edit: QLineEdit) -> None:
        edit.setMinimumHeight(46)
        edit.setStyleSheet(
            "QLineEdit {"
            " background-color: #121B2E;"
            " color: #F8FAFC;"
            " border: 1px solid #24324D;"
            " border-radius: 10px;"
            " padding: 0 14px;"
            " font-family: 'Segoe UI';"
            " font-size: 14px;"
            " selection-background-color: #38BDF8;"
            " selection-color: #06101E;"
            "}"
            "QLineEdit:hover {"
            " border: 1px solid #38507A;"
            "}"
            "QLineEdit:focus {"
            " background-color: #152038;"
            " border: 1.5px solid #38BDF8;"
            "}"
        )

    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Left brand panel
        left_panel = QWidget(self)
        left_panel.setObjectName("LeftBrandPanel")
        left_panel.setStyleSheet("QWidget#LeftBrandPanel { background: transparent; }")
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(52, 48, 44, 44)
        left_layout.setSpacing(14)

        badge = QLabel("LOCAL-FIRST WORKSPACE", left_panel)
        badge.setStyleSheet(
            "QLabel {"
            " color: #38BDF8;"
            " background-color: rgba(56, 189, 248, 0.10);"
            " border: 1px solid rgba(56, 189, 248, 0.28);"
            " border-radius: 11px;"
            " padding: 5px 11px;"
            " font-family: 'Segoe UI';"
            " font-size: 11px;"
            " font-weight: 600;"
            " letter-spacing: 0.8px;"
            "}"
        )
        badge.setFixedWidth(badge.sizeHint().width() + 8)

        emblem_row = QHBoxLayout()
        emblem_row.setSpacing(16)
        emblem = AuraEmblemWidget(left_panel)
        title_box = QVBoxLayout()
        title_box.setSpacing(2)

        app_title = QLabel("AURA AI", left_panel)
        title_font = QFont("Segoe UI", 28, QFont.Weight.Bold)
        app_title.setFont(title_font)
        app_title.setStyleSheet("color: #F8FAFC; background: transparent;")

        app_sub = QLabel("Autonomous Utility and Reasoning Assistant", left_panel)
        app_sub.setStyleSheet(
            "color: #94A3B8; font-family: 'Segoe UI'; font-size: 13px; background: transparent;"
        )
        title_box.addWidget(app_title)
        title_box.addWidget(app_sub)

        emblem_row.addWidget(emblem, alignment=Qt.AlignmentFlag.AlignVCenter)
        emblem_row.addLayout(title_box)
        emblem_row.addStretch(1)

        pitch = QLabel(
            "Fast local reasoning, workflow automation, and explicit permission "
            "guardrails—built to keep you in control.",
            left_panel,
        )
        pitch.setWordWrap(True)
        pitch.setStyleSheet(
            "color: #CBD5E1; font-family: 'Segoe UI'; font-size: 15px;"
            " line-height: 1.45; background: transparent;"
        )

        highlights = QLabel(
            "• Tiered approval controls for sensitive actions\n"
            "• Local & hybrid model routing with low latency\n"
            "• Desktop automation and persistent workspace state",
            left_panel,
        )
        highlights.setStyleSheet(
            "color: #94A3B8; font-family: 'Segoe UI'; font-size: 13px;"
            " background: transparent; padding-top: 4px;"
        )

        left_layout.addWidget(badge)
        left_layout.addSpacing(8)
        left_layout.addLayout(emblem_row)
        left_layout.addSpacing(10)
        left_layout.addWidget(pitch)
        left_layout.addWidget(highlights)
        left_layout.addStretch(1)

        footer_left = QLabel("AURA AI Desktop  •  Privacy-First Mode", left_panel)
        footer_left.setStyleSheet(
            "color: #64748B; font-family: 'Segoe UI'; font-size: 12px; background: transparent;"
        )
        left_layout.addWidget(footer_left)

        # Right sign-in panel
        right_panel = QWidget(self)
        right_panel.setObjectName("RightAuthPanel")
        right_panel.setMinimumWidth(460)
        right_panel.setMaximumWidth(560)
        right_panel.setStyleSheet(
            "QWidget#RightAuthPanel {"
            " background-color: rgba(13, 20, 36, 0.92);"
            " border-left: 1px solid #1E293B;"
            "}"
        )
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(44, 28, 44, 36)
        right_layout.setSpacing(0)

        # Top window caption bar
        win_bar = QHBoxLayout()
        win_bar.setSpacing(4)
        win_bar.addStretch(1)
        for kind, tooltip, slot in (
            ("minimize", "Minimize", self._minimize_window),
            ("maximize", "Maximize / restore", self._toggle_maximize),
            ("close", "Close", self._close_window),
        ):
            btn = CaptionButton(kind, tooltip, right_panel)
            btn.clicked.connect(slot)
            win_bar.addWidget(btn)

        right_layout.addLayout(win_bar)
        right_layout.addSpacing(14)

        heading = QLabel("Welcome back", right_panel)
        heading.setFont(QFont("Segoe UI", 24, QFont.Weight.Bold))
        heading.setStyleSheet("color: #F8FAFC; background: transparent;")

        subheading = QLabel("Sign in to access your AURA AI workspace.", right_panel)
        subheading.setStyleSheet(
            "color: #94A3B8; font-family: 'Segoe UI'; font-size: 13.5px;"
            " background: transparent; margin-top: 4px;"
        )

        right_layout.addWidget(heading)
        right_layout.addWidget(subheading)
        right_layout.addSpacing(24)

        # Username or Email
        user_label = QLabel("Username or Email", right_panel)
        user_label.setStyleSheet(
            "color: #CBD5E1; font-family: 'Segoe UI'; font-size: 12.5px;"
            " font-weight: 600; background: transparent; margin-bottom: 6px;"
        )
        self.email_edit = QLineEdit(right_panel)
        self.email_edit.setPlaceholderText("Enter your username or email")
        self.email_edit.setAccessibleName("Username or email")
        self.email_edit.setInputMethodHints(Qt.InputMethodHint.ImhEmailCharactersOnly)
        self._style_input(self.email_edit)

        right_layout.addWidget(user_label)
        right_layout.addWidget(self.email_edit)
        right_layout.addSpacing(16)

        # Password + Eye toggle
        pass_label = QLabel("Password", right_panel)
        pass_label.setStyleSheet(
            "color: #CBD5E1; font-family: 'Segoe UI'; font-size: 12.5px;"
            " font-weight: 600; background: transparent; margin-bottom: 6px;"
        )
        pass_container = QWidget(right_panel)
        pass_container.setFixedHeight(46)
        pass_row = QHBoxLayout(pass_container)
        pass_row.setContentsMargins(0, 0, 0, 0)
        pass_row.setSpacing(8)

        self.password_edit = QLineEdit(pass_container)
        self.password_edit.setPlaceholderText("Enter your password")
        self.password_edit.setAccessibleName("Password")
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._style_input(self.password_edit)

        self.eye_button = EyeToggleButton(pass_container)
        self.eye_button.clicked.connect(self._toggle_password)

        pass_row.addWidget(self.password_edit, stretch=1)
        pass_row.addWidget(self.eye_button)

        right_layout.addWidget(pass_label)
        right_layout.addWidget(pass_container)
        right_layout.addSpacing(14)

        # Remember Me + Forgot Password
        options_row = QHBoxLayout()
        self.remember_checkbox = RememberCheckBox("Remember me", right_panel)
        self.remember_checkbox.setAccessibleName("Remember me")

        self.forgot_button = QPushButton("Forgot password?", right_panel)
        self.forgot_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.forgot_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.forgot_button.setStyleSheet(
            "QPushButton {"
            " color: #38BDF8; background: transparent; border: none;"
            " font-family: 'Segoe UI'; font-size: 13px; font-weight: 500;"
            "}"
            "QPushButton:hover { color: #7DD3FC; text-decoration: underline; }"
        )

        options_row.addWidget(self.remember_checkbox)
        options_row.addStretch(1)
        options_row.addWidget(self.forgot_button)

        right_layout.addLayout(options_row)
        right_layout.addSpacing(22)

        # Primary Sign In button
        self.sign_in_button = QPushButton("Sign In", right_panel)
        self.sign_in_button.setMinimumHeight(46)
        self.sign_in_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sign_in_button.setAccessibleName("Sign in")
        self.sign_in_button.setStyleSheet(
            "QPushButton {"
            " color: #05101F;"
            " background: qlineargradient(x1:0, y1:0, x2:1, y2:0,"
            " stop:0 #38BDF8, stop:1 #818CF8);"
            " border: none; border-radius: 10px;"
            " font-family: 'Segoe UI'; font-size: 14.5px; font-weight: 700;"
            "}"
            "QPushButton:hover {"
            " background: qlineargradient(x1:0, y1:0, x2:1, y2:0,"
            " stop:0 #7DD3FC, stop:1 #A5B4FC);"
            "}"
            "QPushButton:pressed { background: #0284C7; color: #FFFFFF; }"
        )

        right_layout.addWidget(self.sign_in_button)
        right_layout.addSpacing(12)

        # Secondary Google button
        self.google_button = QPushButton("Continue with Google", right_panel)
        self.google_button.setMinimumHeight(44)
        self.google_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.google_button.setAccessibleName("Continue with Google")
        self.google_button.setStyleSheet(
            "QPushButton {"
            " color: #E2E8F0; background-color: #131D33;"
            " border: 1px solid #263554; border-radius: 10px;"
            " font-family: 'Segoe UI'; font-size: 13.5px; font-weight: 600;"
            "}"
            "QPushButton:hover {"
            " background-color: #192642; border-color: #3B527A;"
            "}"
        )

        right_layout.addWidget(self.google_button)
        right_layout.addSpacing(20)

        # Create account footer
        signup_row = QHBoxLayout()
        signup_row.setAlignment(Qt.AlignmentFlag.AlignCenter)
        signup_row.setSpacing(6)

        no_acc = QLabel("New to AURA AI?", right_panel)
        no_acc.setStyleSheet(
            "color: #94A3B8; font-family: 'Segoe UI'; font-size: 13px; background: transparent;"
        )
        self.create_account_button = QPushButton("Create account", right_panel)
        self.create_account_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.create_account_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.create_account_button.setAccessibleName("Create account")
        self.create_account_button.setStyleSheet(
            "QPushButton {"
            " color: #38BDF8; background: transparent; border: none;"
            " font-family: 'Segoe UI'; font-size: 13px; font-weight: 600;"
            "}"
            "QPushButton:hover { color: #7DD3FC; text-decoration: underline; }"
        )
        signup_row.addWidget(no_acc)
        signup_row.addWidget(self.create_account_button)

        right_layout.addLayout(signup_row)
        right_layout.addStretch(1)

        root.addWidget(left_panel, stretch=1)
        root.addWidget(right_panel)

        self.sign_in_button.clicked.connect(self._submit)
        self.google_button.clicked.connect(self._google_sign_in)
        self.forgot_button.clicked.connect(self._forgot_password)
        self.create_account_button.clicked.connect(self._create_account)
        self.email_edit.returnPressed.connect(self._focus_password)
        self.password_edit.returnPressed.connect(self._submit)

    def _load_saved_username(self) -> None:
        saved_email = self.settings.value("remembered_email", "", str)
        if saved_email:
            self.email_edit.setText(saved_email)
            self.remember_checkbox.setChecked(True)

    def _toggle_password(self) -> None:
        mode = (
            QLineEdit.EchoMode.Normal
            if self.eye_button.password_visible
            else QLineEdit.EchoMode.Password
        )
        self.password_edit.setEchoMode(mode)

    def _focus_password(self) -> None:
        self.password_edit.setFocus(Qt.FocusReason.TabFocusReason)

    def _submit(self) -> None:
        email = self.email_edit.text().strip()
        password = self.password_edit.text()

        if not email:
            QMessageBox.warning(self, "Missing username", "Enter your username or email address.")
            self.email_edit.setFocus()
            return
        if not password:
            QMessageBox.warning(self, "Missing password", "Enter your password.")
            self.password_edit.setFocus()
            return

        if self.remember_checkbox.isChecked():
            self.settings.setValue("remembered_email", email)
        else:
            self.settings.remove("remembered_email")

        window = self.window()
        auth_service = getattr(window, "auth_service", None)
        if isinstance(auth_service, LocalAuthService):
            result = auth_service.authenticate(email, password)
            if not result.ok:
                QMessageBox.warning(self, "Sign-in failed", result.message)
                self.password_edit.clear()
                self.password_edit.setFocus()
                return
            email = result.username

        self.login_requested.emit(email, password, self.remember_checkbox.isChecked())

    def _google_sign_in(self) -> None:
        QMessageBox.information(
            self,
            "Google sign-in",
            "Google OAuth is not configured in this standalone UI. Add your OAuth client "
            "and callback flow to enable it.",
        )

    def _forgot_password(self) -> None:
        window = self.window()
        auth_service = getattr(window, "auth_service", None)
        if not isinstance(auth_service, LocalAuthService):
            auth_service = LocalAuthService()

        current_id = self.email_edit.text().strip()
        dialog = ResetPasswordDialog(
            initial_identifier=current_id,
            parent=window if isinstance(window, QWidget) else self,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        identifier, new_password = dialog.values()
        result = auth_service.reset_password(identifier, new_password)
        if not result.ok:
            QMessageBox.warning(self, "Reset failed", result.message)
            return

        self.email_edit.setText(result.username or identifier)
        self.password_edit.clear()
        self.password_edit.setFocus()
        QMessageBox.information(
            self,
            "Password updated",
            f"Password updated for '{result.username or identifier}'. "
            "Enter your new password to sign in.",
        )

    def _create_account(self) -> None:
        window = self.window()
        auth_service = getattr(window, "auth_service", None)
        if not isinstance(auth_service, LocalAuthService):
            auth_service = LocalAuthService()

        dialog = CreateAccountDialog(window if isinstance(window, QWidget) else self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        identifier, password = dialog.values()
        result = auth_service.register_user(identifier, password)
        if not result.ok:
            QMessageBox.warning(self, "Registration failed", result.message)
            return

        self.email_edit.setText(result.username or identifier)
        self.password_edit.clear()
        self.password_edit.setFocus()
        QMessageBox.information(
            self,
            "Account created",
            f"Local account '{result.username or identifier}' is ready. Enter your password "
            "to sign in.",
        )

    def _minimize_window(self) -> None:
        window = self.window()
        if isinstance(window, QMainWindow):
            window.showMinimized()

    def _toggle_maximize(self) -> None:
        window = self.window()
        if not isinstance(window, QMainWindow):
            return
        if window.isMaximized():
            window.showNormal()
        else:
            window.showMaximized()

    def _close_window(self) -> None:
        self.window().close()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        w = float(self.width())
        h = float(self.height())
        painter.fillRect(self.rect(), QColor("#070B14"))

        glow_cyan = QRadialGradient(QPointF(w * 0.24, h * 0.30), max(w, h) * 0.45)
        glow_cyan.setColorAt(0.0, QColor(56, 189, 248, 42))
        glow_cyan.setColorAt(1.0, QColor(56, 189, 248, 0))
        painter.fillRect(self.rect(), glow_cyan)

        glow_indigo = QRadialGradient(QPointF(w * 0.42, h * 0.78), max(w, h) * 0.40)
        glow_indigo.setColorAt(0.0, QColor(129, 140, 248, 34))
        glow_indigo.setColorAt(1.0, QColor(129, 140, 248, 0))
        painter.fillRect(self.rect(), glow_indigo)

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton and event.position().y() < 56:
            self._drag_offset = (
                event.globalPosition().toPoint() - self.window().frameGeometry().topLeft()
            )
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt override
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.window().move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._drag_offset = None
        super().mouseReleaseEvent(event)


class LoginWindow(QMainWindow):
    def __init__(self, auth_service: LocalAuthService | None = None) -> None:
        super().__init__()
        self.auth_service = auth_service or LocalAuthService()
        self.setWindowTitle("AURA AI — Sign In")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window)
        self.setMinimumSize(QSize(980, 620))
        self.resize(1160, 700)

        self.canvas = LoginCanvas(self)
        self.setCentralWidget(self.canvas)
        self.canvas.login_requested.connect(self.on_login_requested)

    def on_login_requested(self, email: str, password: str, remember: bool) -> None:
        """Integration point after credentials are verified."""
        del email, password, remember


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("AURA AI")
    app.setOrganizationName("AURA AI")
    app.setStyle("Fusion")

    window = LoginWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
