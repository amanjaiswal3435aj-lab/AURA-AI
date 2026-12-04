"""Fail-closed PySide6 approval dialog for policy-gated tool invocations."""

import json

from PySide6.QtCore import Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from aura.agent.policy import ApprovalRequest


class ApprovalDialog(QDialog):
    """Non-blocking user confirmation dialog defaulting to Deny if dismissed."""

    decision_made = Signal(object, bool, str)

    def __init__(
        self,
        request: ApprovalRequest,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._request = request
        self._resolved = False

        self.setWindowTitle(f"Approval Required — {request.tool_name}")
        self.setMinimumWidth(480)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        heading = QLabel(f"Approve tool execution: {request.tool_name}")
        heading.setProperty("role", "title")
        layout.addWidget(heading)

        meta = QLabel(
            f"Risk level: {request.risk_level.value} | Reason: {request.reason}"
        )
        meta.setWordWrap(True)
        meta.setProperty("role", "muted")
        layout.addWidget(meta)

        args_label = QLabel("Sanitized arguments preview:")
        args_label.setProperty("role", "muted")
        layout.addWidget(args_label)

        self._args_view = QPlainTextEdit()
        self._args_view.setReadOnly(True)
        self._args_view.setMaximumHeight(150)
        self._args_view.setPlainText(
            json.dumps(request.arguments_preview, indent=2, sort_keys=True)
        )
        layout.addWidget(self._args_view)

        self._note_input = QLineEdit()
        self._note_input.setPlaceholderText("Optional approval/denial note...")
        layout.addWidget(self._note_input)

        buttons = QHBoxLayout()
        buttons.addStretch(1)

        self._deny_button = QPushButton("Deny")
        self._deny_button.setProperty("role", "danger")
        self._deny_button.setDefault(True)
        self._deny_button.clicked.connect(self.deny_request)
        buttons.addWidget(self._deny_button)

        self._approve_button = QPushButton("Approve Once")
        self._approve_button.setProperty("role", "primary")
        self._approve_button.clicked.connect(self.approve_request)
        buttons.addWidget(self._approve_button)

        layout.addLayout(buttons)

    @property
    def request(self) -> ApprovalRequest:
        """Return the ApprovalRequest presented by this dialog."""
        return self._request

    def _emit_once(self, *, approved: bool, default_note: str) -> None:
        if self._resolved:
            return
        self._resolved = True
        note = self._note_input.text().strip() or default_note
        self.decision_made.emit(self._request.request_id, approved, note)

    def approve_request(self) -> None:
        """Approve the gated tool invocation and close the dialog."""
        self._emit_once(approved=True, default_note="Approved in desktop dialog.")
        self.accept()

    def deny_request(self) -> None:
        """Deny the gated tool invocation and close the dialog."""
        self._emit_once(approved=False, default_note="Denied in desktop dialog.")
        self.reject()

    def reject(self) -> None:
        """Fail closed if the user cancels with Escape or Reject."""
        self._emit_once(approved=False, default_note="Approval dialog dismissed.")
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        """Ensure closing the dialog window denies the pending tool request."""
        self._emit_once(approved=False, default_note="Approval dialog closed.")
        super().closeEvent(event)
