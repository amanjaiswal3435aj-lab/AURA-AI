"""Top model selection toolbar with provider refresh and theme toggle."""

import inspect
from collections.abc import Sequence

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QPushButton, QWidget

from aura.ai.capabilities import ModelMetadata
from aura.ai.manager import AIProviderManager


async def fetch_available_models(
    ai_manager: AIProviderManager,
    *,
    refresh: bool = False,
) -> tuple[ModelMetadata, ...]:
    """Collect registered or discovered models safely without crashing on offline daemons."""
    if refresh:
        discover_fn = getattr(ai_manager, "discover_models", None)
        if callable(discover_fn):
            try:
                maybe = discover_fn()
                if inspect.isawaitable(maybe):
                    await maybe
            except Exception:
                pass

    collected: list[ModelMetadata] = []
    for attr_name in ("list_models", "list_registered_models", "registered_models"):
        attr = getattr(ai_manager, attr_name, None)
        if attr is None:
            continue
        try:
            value = attr() if callable(attr) else attr
            if inspect.isawaitable(value):
                value = await value
            if isinstance(value, (list, tuple)):
                collected.extend(m for m in value if isinstance(m, ModelMetadata))
                if collected:
                    break
        except Exception:
            continue

    selected = ai_manager.selected_model
    if selected is not None:
        collected.append(selected)

    deduped: list[ModelMetadata] = []
    seen: set[tuple[str, str]] = set()
    for item in collected:
        key = (item.provider_id, item.model_id)
        if key not in seen:
            seen.add(key)
            deduped.append(item)
    return tuple(deduped)


class ModelSelectorBar(QWidget):
    """Compact header toolbar for model selection, refresh, and theme switching."""

    model_selected = Signal(str, str)
    refresh_requested = Signal()
    theme_toggle_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._models: tuple[ModelMetadata, ...] = ()

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(8)

        brand = QLabel("AURA AI")
        brand.setProperty("role", "title")
        layout.addWidget(brand)

        self._status_pill = QLabel("Local-first")
        self._status_pill.setProperty("role", "muted")
        layout.addWidget(self._status_pill)
        layout.addStretch(1)

        model_label = QLabel("Model:")
        model_label.setProperty("role", "muted")
        layout.addWidget(model_label)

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

    def set_theme_label(self, theme_mode: str) -> None:
        """Update theme button text to indicate the opposite mode."""
        if theme_mode == "dark":
            self._theme_button.setText("Light Theme")
        else:
            self._theme_button.setText("Dark Theme")

    def set_models(
        self,
        models: Sequence[ModelMetadata],
        *,
        selected: ModelMetadata | None = None,
    ) -> None:
        """Populate model dropdown and highlight the active model."""
        self._models = tuple(models)
        selected_key = (
            (selected.provider_id, selected.model_id) if selected is not None else None
        )

        self._combo.blockSignals(True)
        try:
            self._combo.clear()
            if not self._models:
                self._combo.addItem("No model selected", None)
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

    def _on_index_changed(self, index: int) -> None:
        if index < 0:
            return
        data = self._combo.itemData(index)
        if isinstance(data, tuple) and len(data) == 2:
            self.model_selected.emit(str(data[0]), str(data[1]))
