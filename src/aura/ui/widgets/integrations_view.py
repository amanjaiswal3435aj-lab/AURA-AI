"""Interactive Phase 13C external integrations dashboard and permission inspector."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from aura.integrations.contracts import (
    IntegrationAuditEntry,
    IntegrationConnectionRecord,
    IntegrationProviderId,
    IntegrationScopePolicy,
)
from aura.integrations.service import ExternalIntegrationManager


class IntegrationsView(QWidget):
    """UI widget for connecting, inspecting permissions/audits, and revoking integrations."""

    connect_requested = Signal(str, str, str, str)
    disconnect_requested = Signal(str)
    refresh_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._policies: dict[IntegrationProviderId, IntegrationScopePolicy] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("External Integrations & OAuth Permissions")
        title.setProperty("role", "title")
        header.addWidget(title)
        header.addStretch(1)

        self._status_label = QLabel("0 / 7 connected")
        self._status_label.setProperty("role", "muted")
        header.addWidget(self._status_label)
        layout.addLayout(header)

        ctrl_row = QHBoxLayout()
        self._provider_combo = QComboBox()
        for pid in IntegrationProviderId:
            self._provider_combo.addItem(pid.value)
        ctrl_row.addWidget(self._provider_combo, 1)

        self._account_input = QLineEdit()
        self._account_input.setPlaceholderText("Account label (e.g., user@example.com)")
        ctrl_row.addWidget(self._account_input, 2)

        self._token_input = QLineEdit()
        self._token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._token_input.setPlaceholderText("OAuth access token (stored encrypted)")
        ctrl_row.addWidget(self._token_input, 2)

        self._scope_preset_combo = QComboBox()
        self._scope_preset_combo.addItem("read_only")
        self._scope_preset_combo.addItem("read_and_draft")
        self._scope_preset_combo.addItem("all_supported")
        ctrl_row.addWidget(self._scope_preset_combo, 1)

        self._connect_button = QPushButton("Connect")
        self._connect_button.clicked.connect(self._on_connect_clicked)
        ctrl_row.addWidget(self._connect_button)

        self._disconnect_button = QPushButton("Disconnect & Revoke")
        self._disconnect_button.clicked.connect(self._on_disconnect_clicked)
        ctrl_row.addWidget(self._disconnect_button)

        self._refresh_button = QPushButton("Refresh")
        self._refresh_button.clicked.connect(self.refresh_requested.emit)
        ctrl_row.addWidget(self._refresh_button)
        layout.addLayout(ctrl_row)

        self._info_label = QLabel(
            "Reading, drafting, creating, and sending use separate least-privilege scopes."
        )
        self._info_label.setProperty("role", "muted")
        self._info_label.setWordWrap(True)
        layout.addWidget(self._info_label)

        self._table = QTableWidget(0, 5)
        self._table.setHorizontalHeaderLabels(
            ["Provider", "Status", "Account", "Granted Scopes", "Approval-Gated Actions"]
        )
        self._table.setAlternatingRowColors(True)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self._table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self._table, 2)

        audit_title = QLabel("Redacted Integration Audit Log")
        audit_title.setProperty("role", "muted")
        layout.addWidget(audit_title)
        self._audit_list = QListWidget()
        layout.addWidget(self._audit_list, 1)

    @property
    def connection_row_count(self) -> int:
        return self._table.rowCount()

    @property
    def audit_row_count(self) -> int:
        return self._audit_list.count()

    def _on_connect_clicked(self) -> None:
        provider = self._provider_combo.currentText().strip()
        account = self._account_input.text().strip() or "default_account"
        token = self._token_input.text().strip()
        preset = self._scope_preset_combo.currentText().strip()
        self._token_input.clear()
        self.connect_requested.emit(provider, account, token, preset)

    def _on_disconnect_clicked(self) -> None:
        provider = self._provider_combo.currentText().strip()
        self.disconnect_requested.emit(provider)

    def set_snapshot(
        self,
        connections: tuple[IntegrationConnectionRecord, ...],
        policies: tuple[IntegrationScopePolicy, ...],
        audit_entries: tuple[IntegrationAuditEntry, ...],
    ) -> None:
        """Render current integration connections, permission gates, and redacted audit log."""
        self._policies = {pol.provider_id: pol for pol in policies}
        connected_count = sum(1 for c in connections if c.status.value == "connected")
        self._status_label.setText(f"{connected_count} / {len(connections)} connected")

        self._table.setRowCount(len(connections))
        for row, conn in enumerate(connections):
            pol = self._policies.get(conn.provider_id)
            gated = []
            if pol is not None:
                gated = [act.value for act in pol.supported_actions if pol.requires_approval(act)]
            scopes_text = ", ".join(conn.granted_scopes) if conn.granted_scopes else "none"
            gated_text = ", ".join(gated) if gated else "none (read-only)"
            values = (
                pol.display_name if pol else conn.provider_id.value,
                conn.status.value,
                conn.account_label,
                scopes_text,
                gated_text,
            )
            for col, text in enumerate(values):
                self._table.setItem(row, col, QTableWidgetItem(text))

        self._audit_list.clear()
        for entry in reversed(audit_entries[-100:]):
            action_part = f"/{entry.action.value}" if entry.action else ""
            self._audit_list.addItem(
                f"[{entry.outcome}] {entry.provider_id.value}{action_part} "
                f"{entry.operation_name}: {entry.detail}"
            )

    def sync_from_manager(self, manager: ExternalIntegrationManager) -> None:
        """Convenience helper populating the view directly from ExternalIntegrationManager."""
        self.set_snapshot(
            manager.list_connections(),
            manager.list_policies(),
            manager.audit_entries(),
        )
