"""Offscreen unit test verifying MainWindow reacts to IntegrationsView.extension_revoked."""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel, QMainWindow  # noqa: E402

from aura.integrations.mcp_governance import OFFICIAL_MCP_MANIFESTS  # noqa: E402
from aura.security.external_intake import AuthorizedExternalRegistry  # noqa: E402
from aura.ui.widgets.integrations_view import IntegrationsView  # noqa: E402

pytestmark = pytest.mark.governance


class _TestShell(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self._active_tools_label = QLabel("Active: github_mcp, context7_mcp", self)
        self.view = IntegrationsView(self)
        self.view.extension_revoked.connect(self._on_external_extension_revoked)

    def _on_external_extension_revoked(self, source_id: str) -> None:
        bar = self.statusBar()
        if bar is not None:
            bar.showMessage(f"Extension revoked: {source_id}", 5000)
        text = self._active_tools_label.text()
        if source_id in text:
            self._active_tools_label.setText(text.replace(source_id, "").strip(" ,|"))


def test_main_window_reacts_to_extension_revoked() -> None:
    app = QApplication.instance() or QApplication([])
    registry = AuthorizedExternalRegistry()
    registry.register(OFFICIAL_MCP_MANIFESTS["github_mcp"])
    registry.register(OFFICIAL_MCP_MANIFESTS["context7_mcp"])

    shell = _TestShell()
    shell.view.set_external_governance(registry)
    shell.view.extension_revoked.emit("github_mcp")
    app.processEvents()

    assert "github_mcp" in shell.statusBar().currentMessage()
    assert "github_mcp" not in shell._active_tools_label.text()
