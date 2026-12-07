"""Unit tests for Phase 9B Knowledge desktop dashboard and MainWindow integration."""

from pathlib import Path
from types import SimpleNamespace

from PySide6.QtWidgets import QApplication

from aura.agent.policy import ExecutionLimits
from aura.core.config import Settings
from aura.knowledge.retrieval import SearchMode
from aura.ui.main_window import MainWindow
from aura.ui.widgets.knowledge_dashboard import KnowledgeDashboardView


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if isinstance(app, QApplication):
        return app
    return QApplication([])


def test_knowledge_dashboard_view_state_privacy_toggle_and_signals(tmp_path: Path) -> None:
    _ensure_qapp()
    view = KnowledgeDashboardView()

    assert view.privacy_status_text == "Cloud Privacy: Local-Only (Default)"
    assert view.llm_synthesis_enabled is True
    assert view.document_row_count == 0
    assert view.hit_count == 0

    view.set_privacy_posture(allow_cloud_sensitive_data=True)
    assert view.privacy_status_text == "Cloud Privacy: Cloud Opt-In Enabled"
    view.set_privacy_posture(allow_cloud_sensitive_data=False)
    assert view.privacy_status_text == "Cloud Privacy: Local-Only (Default)"

    view.set_llm_synthesis_enabled(False)
    assert view.llm_synthesis_enabled is False

    view.set_stats(
        SimpleNamespace(
            document_count=2,
            chunk_count=6,
            embedding_count=6,
            formats={"markdown": 2},
        )
    )
    doc = SimpleNamespace(
        document_id="doc_abc123",
        file_path=str(tmp_path / "notes.md"),
        relative_path="notes.md",
        title="Notes",
        format_kind="markdown",
        chunk_count=3,
        status="indexed",
    )
    view.set_documents([doc])
    assert view.document_row_count == 1

    hit = SimpleNamespace(
        chunk_id="doc_abc123:c0000",
        document_id="doc_abc123",
        file_path=str(tmp_path / "notes.md"),
        relative_path="notes.md",
        title="Notes",
        format_kind="markdown",
        location_label="section 'Intro', lines 1-3",
        snippet="AVL tree balance factor is in {-1, 0, +1}.",
        score=0.875,
        mode=SearchMode.HYBRID,
    )
    view.set_search_hits([hit])
    assert view.hit_count == 1

    cite = SimpleNamespace(
        citation_id="S1",
        document_id="doc_abc123",
        file_path=str(tmp_path / "notes.md"),
        relative_path="notes.md",
        title="Notes",
        format_kind="markdown",
        chunk_id="doc_abc123:c0000",
        location_label="section 'Intro', lines 1-3",
        snippet="AVL tree balance factor is in {-1, 0, +1}.",
        score=0.875,
    )
    answer = SimpleNamespace(
        question="What is the balance factor?",
        answer="AVL trees maintain balance factor in {-1, 0, +1}. [S1]",
        grounded=True,
        citations=(cite,),
    )
    view.set_grounded_answer(answer)
    assert "AVL trees maintain balance factor" in view.answer_text
    assert view.hit_count == 1

    captured_index: list[tuple[str, bool]] = []
    view.index_directory_requested.connect(lambda d, r: captured_index.append((d, r)))
    view._dir_input.setText(str(tmp_path))
    view._recursive_checkbox.setChecked(False)
    view._emit_index_directory()
    assert captured_index == [(str(tmp_path), False)]

    captured_ask: list[tuple[str, bool]] = []
    view.ask_requested.connect(lambda q, s: captured_ask.append((q, s)))
    view._search_input.setText("AVL balance?")
    view._emit_ask()
    assert captured_ask == [("AVL balance?", False)]


def test_main_window_wires_knowledge_dashboard_tab_and_bootstrap_payload(tmp_path: Path) -> None:
    _ensure_qapp()

    class _DummyBridge:
        is_running = False

    win = MainWindow(_DummyBridge(), enable_tray=False)  # type: ignore[arg-type]
    assert isinstance(win.knowledge_dashboard, KnowledgeDashboardView)
    assert "knowledge" in win._page_keys

    win.select_page("knowledge")
    assert win._page_keys[win._nav_list.currentRow()] == "knowledge"

    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    stats = SimpleNamespace(
        document_count=1, chunk_count=2, embedding_count=2, formats={"markdown": 1}
    )
    doc = SimpleNamespace(
        document_id="doc_001",
        file_path=str(tmp_path / "readme.md"),
        relative_path="readme.md",
        title="README",
        format_kind="markdown",
        chunk_count=2,
        status="indexed",
    )
    payload = (
        None,
        (),
        (),
        None,
        (),
        (),
        (),
        ExecutionLimits(),
        settings,
        stats,
        (doc,),
    )
    win._on_bootstrap_loaded(payload)
    assert win.knowledge_dashboard.document_row_count == 1
    assert win.knowledge_dashboard.llm_synthesis_enabled is settings.knowledge_enable_llm_synthesis
    win.close()
