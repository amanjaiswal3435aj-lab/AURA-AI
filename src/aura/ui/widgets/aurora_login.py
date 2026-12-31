"""Split-glass AURA AI Aurora login screen with animated aurora & orbital effects."""

from __future__ import annotations

import math
import random
import sys
from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import (
    QEasingCurve,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRectF,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QFont,
    QHideEvent,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPolygonF,
    QRadialGradient,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from aura import __version__ as AURA_VERSION

AuthValidator = Callable[[str, str], bool | tuple[bool, str]]


@dataclass
class _SparkParticle:
    x_norm: float
    y_norm: float
    radius: float
    speed_x: float
    speed_y: float
    twinkle_offset: float
    is_cyan: bool


class _AuraOrbitalEmblem(QWidget):
    """Glowing triangular A emblem with an animated tilted orbital ring."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._phase = 0.0
        self.setFixedSize(168, 118)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def set_phase(self, phase: float) -> None:
        self._phase = phase
        self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        cx = self.width() / 2.0
        cy = self.height() / 2.0 + 4.0
        pulse = 1.0 + 0.03 * math.sin(self._phase * 1.4)

        # Ambient aura behind emblem
        glow = QRadialGradient(QPointF(cx, cy), 58.0 * pulse)
        glow.setColorAt(0.0, QColor(56, 189, 248, 125))
        glow.setColorAt(0.5, QColor(168, 85, 247, 58))
        glow.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(glow)
        painter.drawEllipse(QPointF(cx, cy), 58.0 * pulse, 58.0 * pulse)

        # Outer & inner A chevron geometry
        top_pt = QPointF(cx, cy - 34.0 * pulse)
        base_left = QPointF(cx - 28.0 * pulse, cy + 24.0 * pulse)
        base_right = QPointF(cx + 28.0 * pulse, cy + 24.0 * pulse)
        inner_top = QPointF(cx, cy - 11.0 * pulse)
        inner_left = QPointF(cx - 11.0 * pulse, cy + 16.0 * pulse)
        inner_right = QPointF(cx + 11.0 * pulse, cy + 16.0 * pulse)

        left_leg = QPolygonF(
            [
                top_pt,
                QPointF(cx - 10.5 * pulse, cy + 24.0 * pulse),
                inner_left,
                inner_top,
            ]
        )
        right_leg = QPolygonF(
            [
                top_pt,
                inner_top,
                inner_right,
                QPointF(cx + 10.5 * pulse, cy + 24.0 * pulse),
            ]
        )

        left_grad = QLinearGradient(top_pt, base_left)
        left_grad.setColorAt(0.0, QColor(125, 211, 252, 245))
        left_grad.setColorAt(0.55, QColor(99, 102, 241, 235))
        left_grad.setColorAt(1.0, QColor(168, 85, 247, 235))

        right_grad = QLinearGradient(top_pt, base_right)
        right_grad.setColorAt(0.0, QColor(34, 211, 238, 240))
        right_grad.setColorAt(0.6, QColor(59, 130, 246, 225))
        right_grad.setColorAt(1.0, QColor(192, 132, 252, 225))

        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)
        painter.setPen(QPen(QColor(224, 242, 254, 150), 1.2))
        painter.setBrush(left_grad)
        painter.drawPolygon(left_leg)

        painter.setPen(QPen(QColor(165, 243, 252, 135), 1.1))
        painter.setBrush(right_grad)
        painter.drawPolygon(right_leg)

        # Tilted elliptical orbit ring
        painter.save()
        painter.translate(cx, cy + 4.0)
        painter.rotate(-17.0 + 3.0 * math.sin(self._phase * 0.7))

        orbit_grad = QLinearGradient(-64.0, 0.0, 64.0, 0.0)
        orbit_grad.setColorAt(0.0, QColor(217, 70, 239, 210))
        orbit_grad.setColorAt(0.35, QColor(129, 140, 248, 120))
        orbit_grad.setColorAt(0.75, QColor(34, 211, 238, 235))
        orbit_grad.setColorAt(1.0, QColor(167, 243, 208, 190))

        painter.setPen(QPen(orbit_grad, 2.2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(QPointF(0.0, 0.0), 62.0, 17.5)

        # Orbiting light node
        theta = self._phase * 1.15
        nx = math.cos(theta) * 62.0
        ny = math.sin(theta) * 17.5
        node_glow = QRadialGradient(QPointF(nx, ny), 11.0)
        node_glow.setColorAt(0.0, QColor(255, 255, 255, 255))
        node_glow.setColorAt(0.35, QColor(34, 211, 238, 210))
        node_glow.setColorAt(1.0, QColor(34, 211, 238, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(node_glow)
        painter.drawEllipse(QPointF(nx, ny), 11.0, 11.0)
        painter.restore()


class AuroraLoginScreen(QWidget):
    """Split-glass AURA AI login screen with animated aurora ribbons and refraction."""

    authenticated = Signal(str)
    forgot_password_requested = Signal(str)
    create_account_requested = Signal()
    google_sign_in_requested = Signal()

    def __init__(
        self,
        *,
        auth_validator: AuthValidator | None = None,
        version_label: str = f"AURA AI v{AURA_VERSION}",
        backend_label: str = "Powered by Local AI",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._auth_validator = auth_validator
        self._version_label = version_label
        self._backend_label = backend_label
        self._phase = 0.0
        self._target_norm = QPointF(0.55, 0.42)
        self._current_norm = QPointF(0.55, 0.42)

        rng = random.Random(2026)
        self._sparks: list[_SparkParticle] = [
            _SparkParticle(
                x_norm=rng.random(),
                y_norm=rng.random(),
                radius=rng.uniform(0.9, 2.2),
                speed_x=rng.uniform(-0.00035, 0.00035),
                speed_y=rng.uniform(-0.00025, 0.00025),
                twinkle_offset=rng.uniform(0.0, math.tau),
                is_cyan=(i % 2 == 0),
            )
            for i in range(44)
        ]

        self.setWindowTitle("AURA AI")
        self.setMinimumSize(940, 580)
        self.setMouseTracking(True)

        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._on_tick)

        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 22, 28, 20)
        root.setSpacing(0)

        self._glass_frame = QFrame(self)
        self._glass_frame.setObjectName("AuraSplitGlassFrame")
        self._glass_frame.setMouseTracking(True)
        self._glass_frame.setStyleSheet(
            """
            QFrame#AuraSplitGlassFrame {
                background-color: rgba(14, 22, 42, 128);
                border: 1.5px solid rgba(125, 211, 252, 115);
                border-radius: 20px;
            }
            """
        )

        frame_layout = QVBoxLayout(self._glass_frame)
        frame_layout.setContentsMargins(24, 16, 24, 14)
        frame_layout.setSpacing(8)

        # Top mini brand bar inside glass frame
        top_bar = QHBoxLayout()
        top_badge = QLabel("▲  AURA AI", self._glass_frame)
        top_badge.setStyleSheet(
            "color: #E0F2FE; font-size: 12px; font-weight: 700; "
            "letter-spacing: 0.6px; background: transparent;"
        )
        top_bar.addWidget(top_badge)
        top_bar.addStretch(1)
        frame_layout.addLayout(top_bar)

        # Two-column body: Brand showcase (left) + Sign-in form (right)
        body = QHBoxLayout()
        body.setContentsMargins(16, 6, 16, 6)
        body.setSpacing(24)

        left_col = QVBoxLayout()
        left_col.setAlignment(Qt.AlignmentFlag.AlignCenter)
        left_col.setSpacing(8)
        left_col.addStretch(1)

        emblem_row = QHBoxLayout()
        emblem_row.addStretch(1)
        self._emblem = _AuraOrbitalEmblem(self._glass_frame)
        emblem_row.addWidget(self._emblem)
        emblem_row.addStretch(1)
        left_col.addLayout(emblem_row)

        title_row = QHBoxLayout()
        title_row.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title_row.setSpacing(8)

        aura_word = QLabel("AURA", self._glass_frame)
        aura_font = QFont("Segoe UI", 30, QFont.Weight.Black)
        aura_font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 2.0)
        aura_word.setFont(aura_font)
        aura_word.setStyleSheet("color: #FFFFFF; background: transparent;")

        ai_word = QLabel("AI", self._glass_frame)
        ai_font = QFont("Segoe UI", 30, QFont.Weight.Black)
        ai_font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 2.0)
        ai_word.setFont(ai_font)
        ai_word.setStyleSheet("color: #38BDF8; background: transparent;")

        title_row.addWidget(aura_word)
        title_row.addWidget(ai_word)
        left_col.addLayout(title_row)

        subtitle = QLabel("Autonomous Utility and\nReasoning Assistant", self._glass_frame)
        subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        subtitle.setStyleSheet(
            "color: #E2E8F0; font-size: 13px; line-height: 1.35; background: transparent;"
        )
        left_col.addWidget(subtitle)

        divider = QFrame(self._glass_frame)
        divider.setFixedHeight(1)
        divider.setMaximumWidth(280)
        divider.setStyleSheet(
            "background: qlineargradient(x1:0, y1:0, x2:1, y2:0, "
            "stop:0 rgba(148,163,184,30), stop:0.5 rgba(125,211,252,210), "
            "stop:1 rgba(148,163,184,30));"
        )
        left_col.addWidget(divider, alignment=Qt.AlignmentFlag.AlignHCenter)

        pillars = QLabel("Think   •   Assist   •   Empower", self._glass_frame)
        pillars.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pillars_font = QFont("Segoe UI", 11)
        pillars_font.setItalic(True)
        pillars.setFont(pillars_font)
        pillars.setStyleSheet("color: #CBD5E1; background: transparent;")
        left_col.addWidget(pillars)
        left_col.addStretch(1)

        body.addLayout(left_col, 5)

        # Vertical glass divider
        v_sep = QFrame(self._glass_frame)
        v_sep.setFixedWidth(1)
        v_sep.setStyleSheet(
            "background: qlineargradient(x1:0, y1:0, x2:0, y2:1, "
            "stop:0 rgba(148,163,184,15), stop:0.5 rgba(186,230,253,125), "
            "stop:1 rgba(148,163,184,15));"
        )
        body.addWidget(v_sep)

        # Right column: Welcome Back + Form
        right_col = QVBoxLayout()
        right_col.setAlignment(Qt.AlignmentFlag.AlignCenter)
        right_col.setSpacing(10)
        right_col.addStretch(1)

        welcome = QLabel("Welcome Back  👋", self._glass_frame)
        welcome.setAlignment(Qt.AlignmentFlag.AlignCenter)
        welcome.setFont(QFont("Segoe UI", 22, QFont.Weight.Bold))
        welcome.setStyleSheet("color: #FFFFFF; background: transparent;")
        right_col.addWidget(welcome)

        sub_welcome = QLabel("Sign in to continue your journey with AURA AI", self._glass_frame)
        sub_welcome.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sub_welcome.setStyleSheet(
            "color: #CBD5E1; font-size: 12px; margin-bottom: 6px; background: transparent;"
        )
        right_col.addWidget(sub_welcome)

        field_style = """
            QLineEdit {
                background-color: rgba(15, 23, 42, 125);
                color: #F8FAFC;
                border: 1px solid rgba(186, 230, 253, 115);
                border-radius: 10px;
                padding: 10px 14px;
                font-size: 13px;
                selection-background-color: #38BDF8;
            }
            QLineEdit:hover {
                border: 1px solid rgba(103, 232, 249, 195);
                background-color: rgba(15, 23, 42, 150);
            }
            QLineEdit:focus {
                border: 1.5px solid #38BDF8;
                background-color: rgba(15, 23, 42, 175);
            }
        """

        self._email_input = QLineEdit(self._glass_frame)
        self._email_input.setPlaceholderText("👤   Username or Email")
        self._email_input.setMinimumHeight(40)
        self._email_input.setStyleSheet(field_style)
        self._email_input.returnPressed.connect(self._focus_password_or_submit)
        right_col.addWidget(self._email_input)

        pw_wrapper = QFrame(self._glass_frame)
        pw_wrapper.setMinimumHeight(40)
        pw_wrapper.setStyleSheet(
            """
            QFrame {
                background-color: rgba(15, 23, 42, 125);
                border: 1px solid rgba(186, 230, 253, 115);
                border-radius: 10px;
            }
            QFrame:focus-within {
                border: 1.5px solid #38BDF8;
                background-color: rgba(15, 23, 42, 175);
            }
            """
        )
        pw_row = QHBoxLayout(pw_wrapper)
        pw_row.setContentsMargins(12, 0, 8, 0)
        pw_row.setSpacing(6)

        self._password_input = QLineEdit(pw_wrapper)
        self._password_input.setPlaceholderText("🔒   Password")
        self._password_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._password_input.setStyleSheet(
            "QLineEdit { background: transparent; border: none; color: #F8FAFC; font-size: 13px; }"
        )
        self._password_input.returnPressed.connect(self._handle_submit)
        pw_row.addWidget(self._password_input, 1)

        self._toggle_pw_btn = QToolButton(pw_wrapper)
        self._toggle_pw_btn.setText("👁")
        self._toggle_pw_btn.setCheckable(True)
        self._toggle_pw_btn.setToolTip("Show or hide password")
        self._toggle_pw_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_pw_btn.setStyleSheet(
            "QToolButton { background: transparent; border: none; "
            "color: #CBD5E1; font-size: 14px; padding: 4px; }"
            "QToolButton:hover { color: #FFFFFF; }"
        )
        self._toggle_pw_btn.toggled.connect(self._on_toggle_password)
        pw_row.addWidget(self._toggle_pw_btn)
        right_col.addWidget(pw_wrapper)

        options_row = QHBoxLayout()
        self._remember_check = QCheckBox("Remember Me", self._glass_frame)
        self._remember_check.setStyleSheet(
            "QCheckBox { color: #E2E8F0; font-size: 12px; spacing: 6px; background: transparent; }"
        )
        options_row.addWidget(self._remember_check)
        options_row.addStretch(1)

        self._forgot_btn = QPushButton("Forgot Password?", self._glass_frame)
        self._forgot_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._forgot_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; "
            "color: #7DD3FC; font-size: 12px; text-decoration: underline; }"
            "QPushButton:hover { color: #BAE6FD; }"
        )
        self._forgot_btn.clicked.connect(
            lambda: self.forgot_password_requested.emit(self._email_input.text().strip())
        )
        options_row.addWidget(self._forgot_btn)
        right_col.addLayout(options_row)

        self._error_label = QLabel("", self._glass_frame)
        self._error_label.setWordWrap(True)
        self._error_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._error_label.setVisible(False)
        self._error_label.setStyleSheet(
            "color: #FECDD3; background-color: rgba(159, 18, 57, 130); "
            "border: 1px solid rgba(251, 113, 133, 140); "
            "border-radius: 8px; padding: 6px 10px; font-size: 12px;"
        )
        right_col.addWidget(self._error_label)

        self._sign_in_button = QPushButton("➔  Sign In", self._glass_frame)
        self._sign_in_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._sign_in_button.setMinimumHeight(42)
        self._sign_in_button.setStyleSheet(
            """
            QPushButton {
                background: qlineargradient(
                    x1: 0, y1: 0, x2: 1, y2: 0,
                    stop: 0 #8B5CF6,
                    stop: 0.48 #3B82F6,
                    stop: 1 #22D3EE
                );
                color: #FFFFFF;
                border: 1px solid rgba(224, 242, 254, 155);
                border-radius: 10px;
                font-size: 14px;
                font-weight: 700;
            }
            QPushButton:hover {
                background: qlineargradient(
                    x1: 0, y1: 0, x2: 1, y2: 0,
                    stop: 0 #A78BFA,
                    stop: 0.48 #60A5FA,
                    stop: 1 #67E8F9
                );
            }
            QPushButton:pressed {
                padding-top: 2px;
            }
            """
        )
        self._sign_in_button.clicked.connect(self._handle_submit)
        right_col.addWidget(self._sign_in_button)

        or_label = QLabel("OR", self._glass_frame)
        or_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        or_label.setStyleSheet(
            "color: #CBD5E1; font-size: 11px; font-weight: 600; background: transparent;"
        )
        right_col.addWidget(or_label)

        self._google_button = QPushButton("G   Continue with Google", self._glass_frame)
        self._google_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._google_button.setMinimumHeight(40)
        self._google_button.setStyleSheet(
            """
            QPushButton {
                background-color: rgba(15, 23, 42, 130);
                color: #F8FAFC;
                border: 1px solid rgba(186, 230, 253, 120);
                border-radius: 10px;
                font-size: 13px;
                font-weight: 600;
            }
            QPushButton:hover {
                background-color: rgba(30, 41, 59, 170);
                border-color: #7DD3FC;
            }
            """
        )
        self._google_button.clicked.connect(self.google_sign_in_requested.emit)
        right_col.addWidget(self._google_button)

        footer_link_row = QHBoxLayout()
        footer_link_row.setAlignment(Qt.AlignmentFlag.AlignCenter)
        footer_link_row.setSpacing(5)

        no_acc = QLabel("Don't have an account?", self._glass_frame)
        no_acc.setStyleSheet("color: #E2E8F0; font-size: 12px; background: transparent;")
        footer_link_row.addWidget(no_acc)

        create_btn = QPushButton("Create Account", self._glass_frame)
        create_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        create_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; "
            "color: #38BDF8; font-size: 12px; font-weight: 700; }"
            "QPushButton:hover { color: #7DD3FC; text-decoration: underline; }"
        )
        create_btn.clicked.connect(self.create_account_requested.emit)
        footer_link_row.addWidget(create_btn)
        right_col.addLayout(footer_link_row)
        right_col.addStretch(1)

        body.addLayout(right_col, 5)
        frame_layout.addLayout(body, 1)

        # Bottom glass status bar
        status_bar = QHBoxLayout()
        status_left = QLabel(
            f"🟢  {self._version_label}  |  {self._backend_label}", self._glass_frame
        )
        status_left.setStyleSheet("color: #E2E8F0; font-size: 11px; background: transparent;")
        status_bar.addWidget(status_left)
        status_bar.addStretch(1)

        status_right = QLabel("🛡  Secure & Private", self._glass_frame)
        status_right.setStyleSheet("color: #E2E8F0; font-size: 11px; background: transparent;")
        status_bar.addWidget(status_right)
        frame_layout.addLayout(status_bar)

        root.addWidget(self._glass_frame)

    @property
    def email_input(self) -> QLineEdit:
        return self._email_input

    @property
    def password_input(self) -> QLineEdit:
        return self._password_input

    @property
    def sign_in_button(self) -> QPushButton:
        return self._sign_in_button

    @property
    def remember_me_checked(self) -> bool:
        return self._remember_check.isChecked()

    def _on_toggle_password(self, visible: bool) -> None:
        self._password_input.setEchoMode(
            QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password
        )
        self._toggle_pw_btn.setText("🙈" if visible else "👁")

    def _focus_password_or_submit(self) -> None:
        if not self._password_input.text():
            self._password_input.setFocus()
        else:
            self._handle_submit()

    def _show_error(self, message: str) -> None:
        self._error_label.setText(message)
        self._error_label.setVisible(True)
        origin = self._glass_frame.pos()
        anim = QPropertyAnimation(self._glass_frame, b"pos", self)
        anim.setDuration(300)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.setKeyValueAt(0.0, origin)
        anim.setKeyValueAt(0.2, origin + QPoint(-9, 0))
        anim.setKeyValueAt(0.4, origin + QPoint(8, 0))
        anim.setKeyValueAt(0.6, origin + QPoint(-5, 0))
        anim.setKeyValueAt(0.8, origin + QPoint(3, 0))
        anim.setKeyValueAt(1.0, origin)
        anim.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)

    def _handle_submit(self) -> None:
        identifier = self._email_input.text().strip()
        password = self._password_input.text()
        if not identifier:
            self._show_error("Please enter your username or email.")
            self._email_input.setFocus()
            return
        if len(password) < 4:
            self._show_error("Please enter your password (at least 4 characters).")
            self._password_input.setFocus()
            return

        if self._auth_validator is not None:
            outcome = self._auth_validator(identifier, password)
            if isinstance(outcome, tuple):
                ok, reason = outcome
            else:
                ok, reason = bool(outcome), "Invalid credentials."
            if not ok:
                self._show_error(reason or "Invalid credentials.")
                return

        self._error_label.setVisible(False)
        self._sign_in_button.setEnabled(False)
        effect = QGraphicsOpacityEffect(self._glass_frame)
        self._glass_frame.setGraphicsEffect(effect)
        fade = QPropertyAnimation(effect, b"opacity", self)
        fade.setDuration(220)
        fade.setStartValue(1.0)
        fade.setEndValue(0.0)
        fade.setEasingCurve(QEasingCurve.Type.OutCubic)

        def _done() -> None:
            self._sign_in_button.setEnabled(True)
            self.authenticated.emit(identifier)

        fade.finished.connect(_done)
        fade.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)

    def _on_tick(self) -> None:
        self._phase += 0.025
        self._current_norm = QPointF(
            self._current_norm.x() + (self._target_norm.x() - self._current_norm.x()) * 0.08,
            self._current_norm.y() + (self._target_norm.y() - self._current_norm.y()) * 0.08,
        )
        for spark in self._sparks:
            spark.x_norm = (spark.x_norm + spark.speed_x) % 1.0
            spark.y_norm = (spark.y_norm + spark.speed_y) % 1.0
        self._emblem.set_phase(self._phase)
        self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        w = max(1, self.width())
        h = max(1, self.height())
        pos = event.position()
        self._target_norm = QPointF(
            max(0.0, min(1.0, pos.x() / w)),
            max(0.0, min(1.0, pos.y() / h)),
        )
        super().mouseMoveEvent(event)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._timer.isActive():
            self._timer.start()

    def hideEvent(self, event: QHideEvent) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:
        self._timer.stop()
        super().closeEvent(event)

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        w = float(self.width())
        h = float(self.height())
        px = (self._current_norm.x() - 0.5) * 70.0
        py = (self._current_norm.y() - 0.5) * 45.0

        # Sky & alpine lake reflection backdrop
        sky = QLinearGradient(0.0, 0.0, 0.0, h * 0.68)
        sky.setColorAt(0.0, QColor(9, 13, 30))
        sky.setColorAt(0.45, QColor(24, 34, 74))
        sky.setColorAt(0.82, QColor(45, 58, 108))
        sky.setColorAt(1.0, QColor(24, 30, 58))
        painter.fillRect(QRectF(0.0, 0.0, w, h * 0.68), sky)

        lake = QLinearGradient(0.0, h * 0.66, 0.0, h)
        lake.setColorAt(0.0, QColor(20, 28, 56))
        lake.setColorAt(0.45, QColor(12, 22, 46))
        lake.setColorAt(1.0, QColor(7, 14, 30))
        painter.fillRect(QRectF(0.0, h * 0.66, w, h * 0.34), lake)

        # Distant mountain silhouette
        mtn = QPainterPath()
        mtn.moveTo(0.0, h * 0.68)
        peaks = [
            (0.0, 0.63),
            (0.08, 0.52),
            (0.16, 0.60),
            (0.26, 0.49),
            (0.36, 0.61),
            (0.50, 0.54),
            (0.64, 0.62),
            (0.76, 0.50),
            (0.88, 0.59),
            (1.0, 0.55),
        ]
        for rx, ry in peaks:
            mtn.lineTo(w * rx, h * ry + py * 0.12)
        mtn.lineTo(w, h * 0.68)
        mtn.closeSubpath()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(19, 27, 52, 215))
        painter.drawPath(mtn)

        # Additive aurora light curtains & glowing glass refraction ribbons
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)

        curtains = [
            (0.24, 68.0, 1.2, 0.75, QColor(34, 211, 238, 88), QColor(16, 185, 129, 14)),
            (0.33, 84.0, 1.5, -0.55, QColor(168, 85, 247, 92), QColor(59, 130, 246, 18)),
            (0.44, 62.0, 1.8, 0.95, QColor(56, 189, 248, 78), QColor(192, 132, 252, 12)),
        ]
        steps = 40
        for idx, (y_r, amp, freq, spd, top_c, bot_c) in enumerate(curtains):
            base_y = h * y_r + py * (0.3 + idx * 0.12)
            band_h = h * 0.21
            path = QPainterPath()
            tops: list[QPointF] = []
            bots: list[QPointF] = []
            for s in range(steps + 1):
                t = s / steps
                x = t * w
                wave = math.sin(
                    t * math.pi * freq * 2.0 + self._phase * spd + idx * 1.4 + px * 0.004
                ) * amp + math.cos(t * math.pi * (freq + 0.8) - self._phase * spd * 0.6) * (
                    amp * 0.4
                )
                cy = base_y + wave
                tops.append(QPointF(x, cy - band_h))
                bots.append(QPointF(x, cy + band_h))

            path.moveTo(tops[0])
            for pt in tops[1:]:
                path.lineTo(pt)
            for pt in reversed(bots):
                path.lineTo(pt)
            path.closeSubpath()

            grad = QLinearGradient(0.0, base_y - band_h, 0.0, base_y + band_h)
            grad.setColorAt(0.0, QColor(top_c.red(), top_c.green(), top_c.blue(), 0))
            grad.setColorAt(0.45, top_c)
            grad.setColorAt(0.85, bot_c)
            grad.setColorAt(1.0, QColor(bot_c.red(), bot_c.green(), bot_c.blue(), 0))
            painter.setBrush(grad)
            painter.drawPath(path)

        # Twinkling stars & aurora sparks
        for spark in self._sparks:
            twinkle = 0.45 + 0.55 * math.sin(self._phase * 2.2 + spark.twinkle_offset)
            alpha = int(170 * twinkle)
            sx = spark.x_norm * w
            sy = spark.y_norm * h * 0.72
            color = QColor(125, 211, 252, alpha) if spark.is_cyan else QColor(233, 213, 255, alpha)
            painter.setBrush(color)
            painter.drawEllipse(QPointF(sx, sy), spark.radius, spark.radius)

        # Cursor-reactive refraction bloom
        bloom = QRadialGradient(QPointF(w * 0.5 + px * 1.6, h * 0.45 + py * 1.4), max(w, h) * 0.34)
        bloom.setColorAt(0.0, QColor(56, 189, 248, 36))
        bloom.setColorAt(0.5, QColor(168, 85, 247, 18))
        bloom.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.fillRect(self.rect(), bloom)


def main() -> int:
    """Preview the AURA AI split-glass login screen."""
    app = QApplication.instance() or QApplication(sys.argv)
    screen = AuroraLoginScreen()
    screen.resize(1180, 700)
    screen.authenticated.connect(lambda _user: app.quit())
    screen.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
