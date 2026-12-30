"""Top model selection toolbar with provider refresh, error reporting, and theme toggle."""

from collections.abc import Sequence
from dataclasses import dataclass

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QPushButton, QWidget

from aura.ai.capabilities import ModelMetadata
from aura.ai.manager import AIProviderManager, ProviderDiscoveryFailure


@dataclass(frozen=True, slots=True)
class ModelFetchResult:
    """Structured result of loading or discovering models for UI selection."""

    models: tuple[ModelMetadata, ...]
    failures: tuple[ProviderDiscoveryFailure, ...] = ()

    @property
    def error_message(self) -> str | None:
        """Return a concise combined error message when any provider discovery failed."""
        if not self.failures:
            return None
        return "; ".join(f"{f.provider_id}: {f.message}" for f in self.failures)


async def fetch_available_models_with_status(
    ai_manager: AIProviderManager,
    *,
    refresh: bool = False,
    timeout_seconds: float | None = 5.0,
) -> ModelFetchResult:
    """Load registered models and optionally discover live models with structured errors."""
    failures: tuple[ProviderDiscoveryFailure, ...] = ()
    if refresh:
        report = await ai_manager.discover_models(
            register=True,
            timeout_seconds=timeout_seconds,
        )
        failures = report.failures

    collected: list[ModelMetadata] = list(ai_manager.list_models())
    selected = ai_manager.selected_model
    if selected is not None and ai_manager.is_model_available(
        selected.provider_id, selected.model_id
    ):
        collected.append(selected)

    deduped: list[ModelMetadata] = []
    seen: set[tuple[str, str]] = set()
    for item in collected:
        key = (item.provider_id, item.model_id)
        if key not in seen:
            seen.add(key)
            deduped.append(item)

    return ModelFetchResult(models=tuple(deduped), failures=failures)


async def fetch_available_models(
    ai_manager: AIProviderManager,
    *,
    refresh: bool = False,
) -> tuple[ModelMetadata, ...]:
    """Return deduplicated available models (backward-compatible helper)."""
    result = await fetch_available_models_with_status(ai_manager, refresh=refresh)
    return result.models


class ModelSelectorBar(QWidget):
    """Compact header toolbar for model selection, refresh, and theme switching."""

    model_selected = Signal(str, str)
    models_updated = Signal()
    refresh_requested = Signal()
    theme_toggle_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._models: tuple[ModelMetadata, ...] = ()
        self._last_error: str | None = None

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(8)

        self._brand_label = QLabel("AURA AI")
        self._brand_label.setProperty("role", "title")
        layout.addWidget(self._brand_label)

        self._status_pill = QLabel("Local-first")
        self._status_pill.setProperty("role", "muted")
        layout.addWidget(self._status_pill)
        layout.addStretch(1)

        self._model_label = QLabel("Model:")
        self._model_label.setProperty("role", "muted")
        layout.addWidget(self._model_label)

        self._combo = QComboBox()
        self._combo.setMinimumWidth(220)
        self._combo.currentIndexChanged.connect(self._on_index_changed)
        layout.addWidget(self._combo)

        self._refresh_button = QPushButton("Refresh")
        self._refresh_button.clicked.connect(self.refresh_requested.emit)
        layout.addWidget(self._refresh_button)

        self._theme_button = QPushButton("Light Theme")
        self._theme_button.clicked.connect(self.theme_toggle_requested.emit)
        layout.addWidget(self._theme_button)

    @property
    def selected_model_key(self) -> tuple[str, str] | None:
        """Return currently selected (provider_id, model_id), if any."""
        data = self._combo.currentData()
        if isinstance(data, tuple) and len(data) == 2:
            return str(data[0]), str(data[1])
        return None

    @property
    def status_text(self) -> str:
        """Return current status pill text."""
        return self._status_pill.text()

    @property
    def last_error(self) -> str | None:
        """Return the last surfaced model discovery error, if any."""
        return self._last_error

    def set_compact_mode(self, compact: bool) -> None:
        """Toggle compact Studio header mode (single sleek inline Model pill)."""
        self._brand_label.setVisible(not compact)
        self._status_pill.setVisible(not compact)
        self._model_label.setVisible(not compact)
        self._theme_button.setVisible(not compact)
        self._refresh_button.setVisible(not compact)
        if compact:
            self._combo.setMinimumWidth(200)
            self._combo.setMaximumWidth(285)
            self.layout().setContentsMargins(0, 0, 0, 0)
            self.layout().setSpacing(0)
        else:
            self._combo.setMinimumWidth(220)
            self._combo.setMaximumWidth(16777215)
            self.layout().setContentsMargins(8, 6, 8, 6)
            self.layout().setSpacing(8)

    def open_model_popup(self) -> None:
        """Open the model selector dropdown menu."""
        self._combo.showPopup()

    def set_theme_label(self, theme_mode: str) -> None:
        """Update theme button text to indicate the opposite mode."""
        if theme_mode == "dark":
            self._theme_button.setText("Light Theme")
        else:
            self._theme_button.setText("Dark Theme")

    def set_status_message(self, message: str, *, is_error: bool = False) -> None:
        """Update the status pill and tooltip cleanly for normal or error states."""
        self._last_error = message if is_error else None
        if is_error:
            compact = message if len(message) <= 64 else message[:61] + "..."
            self._status_pill.setText(f"Provider issue: {compact}")
            self._status_pill.setToolTip(message)
            self._combo.setToolTip(f"Provider issue: {message}")
        else:
            self._status_pill.setText(message)
            self._status_pill.setToolTip("")
            self._combo.setToolTip("")

    def set_models(
        self,
        models: Sequence[ModelMetadata],
        *,
        selected: ModelMetadata | None = None,
        error_message: str | None = None,
    ) -> None:
        """Populate model dropdown, highlight the active model, and surface any error."""
        self._models = tuple(models)
        selected_key = (selected.provider_id, selected.model_id) if selected is not None else None

        if error_message:
            self.set_status_message(error_message, is_error=True)
        else:
            self.set_status_message("Local-first", is_error=False)

        self._combo.blockSignals(True)
        try:
            self._combo.clear()
            if not self._models:
                placeholder = "No models (provider error)" if error_message else "No model selected"
                self._combo.addItem(placeholder, None)
                self._combo.setEnabled(False)
                return

            self._combo.setEnabled(True)
            target_idx = 0
            for idx, model in enumerate(self._models):
                key = (model.provider_id, model.model_id)
                label = f"{model.provider_id} / {model.model_id}"
                self._combo.addItem(label, key)
                if selected_key is not None and key == selected_key:
                    target_idx = idx
            self._combo.setCurrentIndex(target_idx)
        finally:
            self._combo.blockSignals(False)
        self.models_updated.emit()

    def _on_index_changed(self, index: int) -> None:
        if index < 0:
            return
        data = self._combo.itemData(index)
        if isinstance(data, tuple) and len(data) == 2:
            self.model_selected.emit(str(data[0]), str(data[1]))
