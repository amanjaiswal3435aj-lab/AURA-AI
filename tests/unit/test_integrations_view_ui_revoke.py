"""Offscreen UI test for AuthorizedExternalRegistry table and 1-click Revoke."""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QPushButton, QTableWidget  # noqa: E402

from aura.integrations.mcp_governance import OFFICIAL_MCP_MANIFESTS  # noqa: E402
from aura.security.external_intake import AuthorizedExternalRegistry  # noqa: E402
from aura.ui.widgets.integrations_view import IntegrationsView  # noqa: E402

pytestmark = pytest.mark.governance


def _find_action_button(table: QTableWidget, source_id: str) -> QPushButton | None:
    for row in range(table.rowCount()):
        name_item = table.item(row, 0)
        if name_item is not None and f"({source_id})" in name_item.text():
            widget = table.cellWidget(row, 4)
            if isinstance(widget, QPushButton):
                return widget
    return None


def test_integrations_view_one_click_revoke() -> None:
    app = QApplication.instance() or QApplication([])

    registry = AuthorizedExternalRegistry()
    registry.register(OFFICIAL_MCP_MANIFESTS["github_mcp"])
    registry.register(OFFICIAL_MCP_MANIFESTS["context7_mcp"])

    view = IntegrationsView()
    revoked_signals: list[str] = []
    view.extension_revoked.connect(revoked_signals.append)
    view.set_external_governance(registry)

    table = view.findChild(QTableWidget, "externalExtensionsTable")
    assert table is not None
    assert table.rowCount() == 2

    btn = _find_action_button(table, "github_mcp")
    assert btn is not None
    assert btn.isEnabled()

    btn.click()
    app.processEvents()

    assert not registry.is_authorized("github_mcp")
    assert registry.is_authorized("context7_mcp")

    refreshed_btn = _find_action_button(table, "github_mcp")
    assert refreshed_btn is not None
    assert not refreshed_btn.isEnabled()
    assert refreshed_btn.text() == "Revoked"
    assert revoked_signals == ["github_mcp"]
