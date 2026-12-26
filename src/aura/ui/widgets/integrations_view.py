"""Interactive Phase 13C external integrations dashboard and permission inspector."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QGroupBox,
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

from aura.core.config import DEFAULT_ROUTER_LOCAL_MODEL
from aura.integrations.contracts import (
    IntegrationAuditEntry,
    IntegrationConnectionRecord,
    IntegrationProviderId,
    IntegrationScopePolicy,
)
from aura.integrations.messaging_bridge import MessagingPlatform
from aura.integrations.service import ExternalIntegrationManager


class IntegrationsView(QWidget):
    extension_revoked = Signal(str)
    """UI widget for connecting, inspecting permissions/audits, and revoking integrations."""

    connect_requested = Signal(str, str, str, str)
    disconnect_requested = Signal(str)
    refresh_requested = Signal()
    router_cloud_toggled = Signal(bool)
    allow_sender_requested = Signal(str, str)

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

        eco_group = QGroupBox("Hybrid Model Router, MCP Servers & Messaging Bridge")
        eco_layout = QVBoxLayout(eco_group)

        router_row = QHBoxLayout()
        self._router_status_label = QLabel(
            f"Router: local={DEFAULT_ROUTER_LOCAL_MODEL} | cloud=gpt-4o (cloud=enabled)"
        )
        self._cloud_toggle = QCheckBox("Allow Cloud Escalation")
        self._cloud_toggle.setChecked(True)
        self._cloud_toggle.toggled.connect(self.router_cloud_toggled.emit)
        router_row.addWidget(self._router_status_label, 1)
        router_row.addWidget(self._cloud_toggle)
        eco_layout.addLayout(router_row)

        self._mcp_status_label = QLabel("MCP Servers: none | Tools: 0")
        eco_layout.addWidget(self._mcp_status_label)

        bridge_row = QHBoxLayout()
        self._bridge_status_label = QLabel("Messaging Bridge: telegram=0, whatsapp=0, discord=0")
        self._platform_combo = QComboBox()
        for plat in MessagingPlatform:
            self._platform_combo.addItem(plat.value)
        self._sender_input = QLineEdit()
        self._sender_input.setPlaceholderText("Authorized sender ID")
        self._allow_sender_btn = QPushButton("Allow Sender")
        self._allow_sender_btn.clicked.connect(self._on_allow_sender_clicked)

        bridge_row.addWidget(self._bridge_status_label, 1)
        bridge_row.addWidget(self._platform_combo)
        bridge_row.addWidget(self._sender_input, 1)
        bridge_row.addWidget(self._allow_sender_btn)
        eco_layout.addLayout(bridge_row)

        layout.addWidget(eco_group)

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

    def router_status_text(self) -> str:
        """Return current HybridModelRouter status text."""
        return self._router_status_label.text()

    def mcp_status_text(self) -> str:
        """Return current MCP server/tool status text."""
        return self._mcp_status_label.text()

    def bridge_status_text(self) -> str:
        """Return current messaging bridge status text."""
        return self._bridge_status_label.text()

    def _on_allow_sender_clicked(self) -> None:
        platform = self._platform_combo.currentText().strip()
        sender = self._sender_input.text().strip()
        if sender:
            self.allow_sender_requested.emit(platform, sender)
            self._sender_input.clear()

    def set_section8_state(
        self,
        *,
        router: Any = None,
        mcp_registry: Any = None,
        messaging_bridge: Any = None,
    ) -> None:
        """Refresh status labels and controls for HybridModelRouter, MCP, and messaging."""
        if router is not None:
            local_model = getattr(router, "local_model", "local")
            cloud_model = getattr(router, "cloud_model", "cloud")
            cloud_enabled = bool(getattr(router, "cloud_enabled", False))
            self._cloud_toggle.blockSignals(True)
            self._cloud_toggle.setChecked(cloud_enabled)
            self._cloud_toggle.blockSignals(False)
            state_str = "enabled" if cloud_enabled else "disabled"
            self._router_status_label.setText(
                f"Router: local={local_model} | cloud={cloud_model} (cloud={state_str})"
            )

        if mcp_registry is not None:
            servers = list(mcp_registry.server_names())
            tools = list(mcp_registry.discover_tools())
            srv_str = ", ".join(servers) if servers else "none"
            tool_names = ", ".join(t.name for t in tools) if tools else "none"
            self._mcp_status_label.setText(
                f"MCP Servers: {srv_str} | Tools ({len(tools)}): {tool_names}"
            )

        if messaging_bridge is not None:
            allowed_map = getattr(messaging_bridge, "_allowed", {})
            counts = []
            for plat in MessagingPlatform:
                count = len(allowed_map.get(plat, ()))
                counts.append(f"{plat.value}={count}")
            self._bridge_status_label.setText("Messaging Bridge: " + ", ".join(counts))


    def set_external_governance(
        self,
        registry: object,
        *,
        mcp_registry: object | None = None,
        audit_logger: object | None = None,
    ) -> None:
        """Attach governance registries and populate the authorized extensions table."""
        self._external_registry = registry
        self._mcp_registry = mcp_registry
        self._audit_logger = audit_logger
        self._ensure_external_extensions_table()
        self.refresh_external_extensions()

    def _ensure_external_extensions_table(self) -> None:
        if getattr(self, "_external_extensions_table", None) is not None:
            return
        from PySide6.QtWidgets import QHeaderView, QLabel, QTableWidget, QVBoxLayout

        layout = getattr(self, "_layout", None) or self.layout()
        if layout is None:
            layout = QVBoxLayout(self)
            self.setLayout(layout)

        heading = QLabel("Authorized External Extensions")
        table = QTableWidget(0, 5, self)
        table.setObjectName("externalExtensionsTable")
        table.setHorizontalHeaderLabels(["Extension", "License", "Risk", "Status", "Action"])
        header = table.horizontalHeader()
        if header is not None:
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)

        layout.addWidget(heading)
        layout.addWidget(table)
        self._external_extensions_table = table

    def refresh_external_extensions(self) -> None:
        """Reload rows from AuthorizedExternalRegistry and wire 1-click Revoke buttons."""
        table = getattr(self, "_external_extensions_table", None)
        registry = getattr(self, "_external_registry", None)
        if table is None or registry is None:
            return

        from PySide6.QtWidgets import QPushButton, QTableWidgetItem

        from aura.integrations.extension_status import list_extension_rows

        rows = list_extension_rows(registry)  # type: ignore[arg-type]
        table.setRowCount(len(rows))
        for row_idx, ext in enumerate(rows):
            table.setItem(row_idx, 0, QTableWidgetItem(f"{ext.display_name} ({ext.source_id})"))
            table.setItem(row_idx, 1, QTableWidgetItem(ext.license_status))
            table.setItem(row_idx, 2, QTableWidgetItem(ext.risk_tier))
            reason = ext.revocation_reason or "disabled"
            status_text = "Authorized" if ext.authorized else f"Revoked: {reason}"
            table.setItem(row_idx, 3, QTableWidgetItem(status_text))

            btn = QPushButton("Revoke" if ext.authorized else "Revoked", table)
            btn.setObjectName(f"revoke_{ext.source_id}")
            btn.setEnabled(ext.authorized)
            if ext.authorized:
                source_id = ext.source_id
                btn.clicked.connect(
                    lambda _checked=False, sid=source_id: self._on_revoke_extension(sid)
                )
            table.setCellWidget(row_idx, 4, btn)

    def _on_revoke_extension(self, source_id: str) -> None:
        registry = getattr(self, "_external_registry", None)
        if registry is None:
            return
        from aura.integrations.extension_status import revoke_extension

        revoke_extension(
            source_id,
            registry=registry,  # type: ignore[arg-type]
            mcp_registry=getattr(self, "_mcp_registry", None),
            reason="Revoked from IntegrationsView",
            audit_logger=getattr(self, "_audit_logger", None),
        )
        self.refresh_external_extensions()
        self.extension_revoked.emit(source_id)
