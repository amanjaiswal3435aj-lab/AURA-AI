"""Slash commands, parameterized prompt templates, inline tray, and template library."""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from aura.ui.theme_palette import get_palette

_COMMAND_ROLE = Qt.ItemDataRole.UserRole + 201
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
_KV_TOKEN_RE = re.compile(r"^([a-zA-Z_][a-zA-Z0-9_]*)=(.+)$")
_COMMAND_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


@dataclass(frozen=True, slots=True)
class PromptTemplate:
    """Reusable slash command and parameterized prompt definition."""

    command: str
    title: str
    description: str
    template: str
    default_params: dict[str, str] | None = None
    preferred_mode: str | None = None
    is_builtin: bool = False

    @property
    def slash_trigger(self) -> str:
        return f"/{self.command}"


BUILTIN_PROMPT_TEMPLATES: tuple[PromptTemplate, ...] = (
    PromptTemplate(
        command="summarize",
        title="Summarize Content",
        description="Distill text or attached files into concise takeaways and action items.",
        template=(
            "Summarize the following content in {style} format.\n"
            "Highlight key takeaways, decisions, and concrete action items.\n\n"
            "Content:\n{input}"
        ),
        default_params={"style": "concise bullet points"},
        preferred_mode=None,
        is_builtin=True,
    ),
    PromptTemplate(
        command="code",
        title="Write & Explain Code",
        description="Generate clean, typed, production-ready code with edge-case handling.",
        template=(
            "Write clean, well-structured {lang} code for the following requirement.\n"
            "Include type hints, handle edge cases, and add a short verification example.\n\n"
            "Requirement:\n{input}"
        ),
        default_params={"lang": "Python"},
        preferred_mode=None,
        is_builtin=True,
    ),
    PromptTemplate(
        command="plan",
        title="Architecture & Implementation Plan",
        description="Break a goal into phased milestones, files, and verification steps.",
        template=(
            "Create a structured {scope} implementation plan for the following objective.\n"
            "List phases, key files or modules, risks, and concrete verification checks.\n\n"
            "Objective:\n{input}"
        ),
        default_params={"scope": "phased"},
        preferred_mode=None,
        is_builtin=True,
    ),
    PromptTemplate(
        command="research",
        title="Deep Research Brief",
        description="Investigate a topic thoroughly in Agent mode with structured findings.",
        template=(
            "Research the following topic with depth level '{depth}'.\n"
            "Provide a clear synthesis, trade-offs, concrete recommendations, and open questions."
            "\n\nTopic:\n{input}"
        ),
        default_params={"depth": "comprehensive"},
        preferred_mode="agent",
        is_builtin=True,
    ),
    PromptTemplate(
        command="debug",
        title="Root-Cause Debugging",
        description="Diagnose an error, pinpoint root cause, and suggest a minimal fix.",
        template=(
            "Diagnose the following issue in {context}.\n"
            "Identify the most likely root cause, explain why it happens, and give a minimal "
            "verified fix.\n\nIssue details:\n{input}"
        ),
        default_params={"context": "this codebase"},
        preferred_mode=None,
        is_builtin=True,
    ),
    PromptTemplate(
        command="explain",
        title="Layered Concept Explanation",
        description="Explain a concept clearly at a chosen depth with a concrete example.",
        template=(
            "Explain the following topic for a {level} reader.\n"
            "Start with a crisp core intuition, then walk through one concrete example.\n\n"
            "Topic:\n{input}"
        ),
        default_params={"level": "practical engineering"},
        preferred_mode=None,
        is_builtin=True,
    ),
)


def normalize_command_name(raw: str) -> str:
    """Normalize a slash command name (strip leading '/', whitespace, lowercase)."""
    cleaned = raw.strip().lstrip("/").lower()
    if not _COMMAND_NAME_RE.match(cleaned):
        raise ValueError("Command name must be 1-32 lowercase letters, digits, '-' or '_'.")
    return cleaned


def extract_template_variables(template_text: str) -> list[str]:
    """Return unique placeholder names in order of first appearance."""
    seen: set[str] = set()
    ordered: list[str] = []
    for match in _PLACEHOLDER_RE.finditer(template_text):
        name = match.group(1)
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered


def parse_slash_arguments(raw_args: str) -> tuple[dict[str, str], str]:
    """Parse leading/inline key=value parameters and preserve remaining freeform text."""
    text = raw_args.strip()
    if not text:
        return {}, ""

    params: dict[str, str] = {}
    remaining_tokens: list[str] = []
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()

    for token in tokens:
        match = _KV_TOKEN_RE.match(token)
        if match:
            params[match.group(1)] = match.group(2)
        else:
            remaining_tokens.append(token)

    return params, " ".join(remaining_tokens).strip()


def render_prompt_template(
    template: PromptTemplate,
    raw_args: str = "",
    *,
    extra_params: Mapping[str, str] | None = None,
) -> str:
    """Expand a PromptTemplate safely using defaults, inline key=value pairs, and {input}."""
    inline_params, freeform_input = parse_slash_arguments(raw_args)
    values: dict[str, str] = dict(template.default_params or {})
    if extra_params:
        for key, val in extra_params.items():
            if val is not None and str(val).strip():
                values[key] = str(val).strip()
    values.update(inline_params)
    if "input" not in values or freeform_input:
        values["input"] = freeform_input or values.get("input", "(see attached context)")

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        return values.get(key, f"<{key}>")

    rendered = _PLACEHOLDER_RE.sub(_replace, template.template).strip()
    if freeform_input and "{input}" not in template.template:
        rendered = f"{rendered}\n\n{freeform_input}"
    return rendered


class PromptTemplateStore:
    """Registry for built-in and locally persisted custom slash commands."""

    def __init__(self, storage_path: Path | None = None) -> None:
        self._storage_path = storage_path
        self._builtins: dict[str, PromptTemplate] = {
            tpl.command: tpl for tpl in BUILTIN_PROMPT_TEMPLATES
        }
        self._custom: dict[str, PromptTemplate] = {}
        self.reload()

    @property
    def storage_path(self) -> Path | None:
        return self._storage_path

    def set_storage_path(self, storage_path: Path | None) -> None:
        self._storage_path = storage_path
        self.reload()

    def reload(self) -> None:
        self._custom.clear()
        if self._storage_path is None or not self._storage_path.exists():
            return
        try:
            payload = json.loads(self._storage_path.read_text(encoding="utf-8"))
        except OSError, json.JSONDecodeError:
            return
        if not isinstance(payload, list):
            return
        for item in payload:
            if not isinstance(item, dict):
                continue
            raw_cmd = str(item.get("command", ""))
            try:
                cmd = normalize_command_name(raw_cmd)
            except ValueError:
                continue
            title = str(item.get("title") or cmd.title()).strip()
            description = str(item.get("description") or "").strip()
            template_text = str(item.get("template") or "").strip()
            if not template_text:
                continue
            raw_defaults = item.get("default_params")
            defaults = (
                {str(k): str(v) for k, v in raw_defaults.items()}
                if isinstance(raw_defaults, dict)
                else None
            )
            pref_mode = item.get("preferred_mode")
            mode_val = str(pref_mode) if pref_mode in {"chat", "agent"} else None
            self._custom[cmd] = PromptTemplate(
                command=cmd,
                title=title,
                description=description,
                template=template_text,
                default_params=defaults,
                preferred_mode=mode_val,
                is_builtin=False,
            )

    def _persist(self) -> None:
        if self._storage_path is None:
            return
        self._storage_path.parent.mkdir(parents=True, exist_ok=True)
        serialized = [
            {
                **asdict(tpl),
                "is_builtin": False,
            }
            for tpl in sorted(self._custom.values(), key=lambda t: t.command)
        ]
        self._storage_path.write_text(
            json.dumps(serialized, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def list_all(self) -> list[PromptTemplate]:
        """Return built-in and custom templates (custom overrides same command name)."""
        merged = dict(self._builtins)
        merged.update(self._custom)
        return sorted(merged.values(), key=lambda t: (not t.is_builtin, t.command))

    def get(self, command: str) -> PromptTemplate | None:
        cleaned = command.strip().lstrip("/").lower()
        if cleaned in self._custom:
            return self._custom[cleaned]
        return self._builtins.get(cleaned)

    def filter(self, query: str) -> list[PromptTemplate]:
        """Filter templates matching a leading command prefix or keyword."""
        q = query.strip().lstrip("/").lower()
        all_items = self.list_all()
        if not q:
            return all_items
        prefix_matches: list[PromptTemplate] = []
        other_matches: list[PromptTemplate] = []
        for tpl in all_items:
            if tpl.command.startswith(q):
                prefix_matches.append(tpl)
            elif q in f"{tpl.command} {tpl.title} {tpl.description}".lower():
                other_matches.append(tpl)
        return prefix_matches + other_matches

    def save_custom(
        self,
        *,
        command: str,
        title: str,
        description: str,
        template: str,
        default_params: dict[str, str] | None = None,
        preferred_mode: str | None = None,
    ) -> PromptTemplate:
        """Create or update a custom slash command template and persist to JSON."""
        cmd = normalize_command_name(command)
        body = template.strip()
        if not body:
            raise ValueError("Template body cannot be empty.")
        mode_val = preferred_mode if preferred_mode in {"chat", "agent"} else None
        saved = PromptTemplate(
            command=cmd,
            title=title.strip() or cmd.title(),
            description=description.strip(),
            template=body,
            default_params=default_params or None,
            preferred_mode=mode_val,
            is_builtin=False,
        )
        self._custom[cmd] = saved
        self._persist()
        return saved

    def delete_custom(self, command: str) -> bool:
        """Delete a user-defined slash command (built-ins are preserved)."""
        cleaned = command.strip().lstrip("/").lower()
        if cleaned not in self._custom:
            return False
        del self._custom[cleaned]
        self._persist()
        return True

    def expand_message(self, raw_text: str) -> tuple[str, PromptTemplate | None]:
        """Expand a '/command ...' string if it matches a known template."""
        stripped = raw_text.strip()
        if not stripped.startswith("/"):
            return raw_text, None
        parts = stripped[1:].split(None, 1)
        if not parts:
            return raw_text, None
        cmd = parts[0].lower()
        raw_args = parts[1] if len(parts) > 1 else ""
        tpl = self.get(cmd)
        if tpl is None:
            return raw_text, None
        return render_prompt_template(tpl, raw_args), tpl


class SlashCommandTray(QFrame):
    """Inline autocomplete tray positioned above the composer when typing '/'."""

    command_chosen = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("slashCommandTray")
        self.setVisible(False)
        self._is_dark = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(4)

        self._header = QLabel("Slash Commands  (Up/Down, Tab/Enter to insert, Esc to close)", self)
        layout.addWidget(self._header)

        self._list = QListWidget(self)
        self._list.setObjectName("slashCommandList")
        self._list.setMaximumHeight(160)
        self._list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._list.itemClicked.connect(self._on_item_clicked)
        layout.addWidget(self._list)

        self.apply_theme(False)

    def apply_theme(self, is_dark: bool) -> None:
        self._is_dark = is_dark
        p = get_palette(is_dark)
        self.setStyleSheet(
            f"QFrame#slashCommandTray {{"
            f" background-color: {p.panel_bg};"
            f" border: 1px solid {p.selected_border};"
            f" border-radius: 8px;"
            f"}}"
        )
        self._header.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {p.text_muted}; background: transparent;"
        )
        self._list.setStyleSheet(
            f"QListWidget#slashCommandList {{"
            f" background-color: {p.surface_bg};"
            f" color: {p.text_primary};"
            f" border: 1px solid {p.border};"
            f" border-radius: 6px;"
            f" padding: 2px;"
            f"}}"
            f"QListWidget#slashCommandList::item {{"
            f" padding: 5px 8px;"
            f" border-radius: 5px;"
            f" color: {p.text_primary};"
            f"}}"
            f"QListWidget#slashCommandList::item:selected {{"
            f" background-color: {p.selected_bg};"
            f" color: {p.text_primary};"
            f" border: 1px solid {p.selected_border};"
            f"}}"
        )

    def update_suggestions(self, templates: Sequence[PromptTemplate]) -> None:
        self._list.clear()
        for tpl in templates:
            mode_tag = f" [{tpl.preferred_mode.title()}]" if tpl.preferred_mode else ""
            item = QListWidgetItem(f"/{tpl.command}{mode_tag}  —  {tpl.description}")
            item.setData(_COMMAND_ROLE, tpl)
            self._list.addItem(item)
        if self._list.count() > 0:
            self._list.setCurrentRow(0)
            self.setVisible(True)
        else:
            self.setVisible(False)

    def visible_commands(self) -> list[str]:
        result: list[str] = []
        for idx in range(self._list.count()):
            item = self._list.item(idx)
            tpl = item.data(_COMMAND_ROLE)
            if isinstance(tpl, PromptTemplate):
                result.append(tpl.command)
        return result

    def move_selection(self, delta: int) -> None:
        count = self._list.count()
        if count <= 0:
            return
        next_row = (self._list.currentRow() + delta) % count
        self._list.setCurrentRow(next_row)

    def selected_template(self) -> PromptTemplate | None:
        item = self._list.currentItem()
        if item is None:
            return None
        tpl = item.data(_COMMAND_ROLE)
        return tpl if isinstance(tpl, PromptTemplate) else None

    def accept_selected(self) -> PromptTemplate | None:
        tpl = self.selected_template()
        if tpl is None:
            return None
        self.setVisible(False)
        self.command_chosen.emit(tpl)
        return tpl

    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        tpl = item.data(_COMMAND_ROLE)
        if isinstance(tpl, PromptTemplate):
            self.setVisible(False)
            self.command_chosen.emit(tpl)


class PromptTemplateLibraryDialog(QDialog):
    """Browse, parameterize, insert, and manage custom slash command prompt templates."""

    template_inserted = Signal(str, object)

    def __init__(
        self,
        store: PromptTemplateStore,
        *,
        is_dark: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("promptTemplateLibraryDialog")
        self.setWindowTitle("Prompt Templates & Slash Commands")
        self.setModal(True)
        self.resize(740, 480)
        self._store = store
        self._is_dark = is_dark
        self._inserted_text: str | None = None
        self._inserted_mode: str | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        top_bar = QHBoxLayout()
        self._search = QLineEdit(self)
        self._search.setPlaceholderText("Filter slash commands or prompt templates...")
        self._search.textChanged.connect(self._refresh_list)
        top_bar.addWidget(self._search, 1)

        self._new_btn = QPushButton("+ New Template", self)
        self._new_btn.clicked.connect(self._clear_editor_for_new)
        top_bar.addWidget(self._new_btn)
        root.addLayout(top_bar)

        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        root.addWidget(splitter, 1)

        self._list = QListWidget(self)
        self._list.currentItemChanged.connect(self._on_selection_changed)
        splitter.addWidget(self._list)

        editor_panel = QWidget(self)
        editor_layout = QVBoxLayout(editor_panel)
        editor_layout.setContentsMargins(8, 0, 0, 0)
        editor_layout.setSpacing(8)

        form = QFormLayout()
        self._cmd_edit = QLineEdit(self)
        self._cmd_edit.setPlaceholderText("e.g., review (invoked as /review)")
        form.addRow("Slash Command:", self._cmd_edit)

        self._title_edit = QLineEdit(self)
        self._title_edit.setPlaceholderText("Short template title")
        form.addRow("Title:", self._title_edit)

        self._desc_edit = QLineEdit(self)
        self._desc_edit.setPlaceholderText("When should this prompt be used?")
        form.addRow("Description:", self._desc_edit)

        self._mode_combo = QComboBox(self)
        self._mode_combo.addItem("Keep current mode", None)
        self._mode_combo.addItem("Chat", "chat")
        self._mode_combo.addItem("Agent (Tools)", "agent")
        form.addRow("Preferred Mode:", self._mode_combo)

        self._args_edit = QLineEdit(self)
        self._args_edit.setPlaceholderText("Optional args, e.g. lang=python Write a parser")
        form.addRow("Quick Args:", self._args_edit)
        editor_layout.addLayout(form)

        body_label = QLabel("Template Body (supports {input} and {param} placeholders):", self)
        editor_layout.addWidget(body_label)

        self._body_edit = QPlainTextEdit(self)
        self._body_edit.setPlaceholderText("Write your reusable prompt template using {input}...")
        editor_layout.addWidget(self._body_edit, 1)

        actions = QHBoxLayout()
        self._save_btn = QPushButton("Save Custom", self)
        self._save_btn.clicked.connect(self.save_current_template)
        actions.addWidget(self._save_btn)

        self._delete_btn = QPushButton("Delete Custom", self)
        self._delete_btn.setProperty("role", "danger")
        self._delete_btn.clicked.connect(self.delete_selected_template)
        actions.addWidget(self._delete_btn)

        actions.addStretch(1)

        self._insert_raw_btn = QPushButton("Insert /command", self)
        self._insert_raw_btn.clicked.connect(self.insert_slash_trigger)
        actions.addWidget(self._insert_raw_btn)

        self._insert_expanded_btn = QPushButton("Insert Expanded", self)
        self._insert_expanded_btn.setProperty("role", "primary")
        self._insert_expanded_btn.clicked.connect(self.insert_expanded_prompt)
        actions.addWidget(self._insert_expanded_btn)
        editor_layout.addLayout(actions)

        splitter.addWidget(editor_panel)
        splitter.setSizes([250, 470])

        self.apply_theme(is_dark)
        self._refresh_list("")

    @property
    def inserted_text(self) -> str | None:
        return self._inserted_text

    @property
    def inserted_mode(self) -> str | None:
        return self._inserted_mode

    def apply_theme(self, is_dark: bool) -> None:
        self._is_dark = is_dark
        p = get_palette(is_dark)
        self.setStyleSheet(
            f"QDialog#promptTemplateLibraryDialog {{"
            f" background-color: {p.panel_bg};"
            f" color: {p.text_primary};"
            f"}}"
        )

    def _refresh_list(self, query: str = "") -> None:
        self._list.clear()
        for tpl in self._store.filter(query):
            badge = "Built-in" if tpl.is_builtin else "Custom"
            item = QListWidgetItem(f"/{tpl.command}  ({badge})\n{tpl.title}")
            item.setData(_COMMAND_ROLE, tpl)
            self._list.addItem(item)
        if self._list.count() > 0:
            self._list.setCurrentRow(0)

    def _selected_template(self) -> PromptTemplate | None:
        item = self._list.currentItem()
        if item is None:
            return None
        tpl = item.data(_COMMAND_ROLE)
        return tpl if isinstance(tpl, PromptTemplate) else None

    def _on_selection_changed(
        self,
        current: QListWidgetItem | None,
        _previous: QListWidgetItem | None,
    ) -> None:
        if current is None:
            return
        tpl = current.data(_COMMAND_ROLE)
        if not isinstance(tpl, PromptTemplate):
            return
        self._cmd_edit.setText(tpl.command)
        self._title_edit.setText(tpl.title)
        self._desc_edit.setText(tpl.description)
        self._body_edit.setPlainText(tpl.template)
        mode_idx = self._mode_combo.findData(tpl.preferred_mode)
        self._mode_combo.setCurrentIndex(mode_idx if mode_idx >= 0 else 0)
        self._delete_btn.setEnabled(not tpl.is_builtin)

    def _clear_editor_for_new(self) -> None:
        self._list.clearSelection()
        self._cmd_edit.clear()
        self._title_edit.clear()
        self._desc_edit.clear()
        self._args_edit.clear()
        self._body_edit.setPlainText("Task:\n{input}")
        self._mode_combo.setCurrentIndex(0)
        self._delete_btn.setEnabled(False)
        self._cmd_edit.setFocus()

    def save_current_template(self) -> PromptTemplate | None:
        try:
            saved = self._store.save_custom(
                command=self._cmd_edit.text(),
                title=self._title_edit.text(),
                description=self._desc_edit.text(),
                template=self._body_edit.toPlainText(),
                preferred_mode=self._mode_combo.currentData(),
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid Template", str(exc))
            return None
        self._refresh_list(self._search.text())
        for idx in range(self._list.count()):
            item = self._list.item(idx)
            tpl = item.data(_COMMAND_ROLE)
            if isinstance(tpl, PromptTemplate) and tpl.command == saved.command:
                self._list.setCurrentRow(idx)
                break
        return saved

    def delete_selected_template(self) -> bool:
        tpl = self._selected_template()
        if tpl is None or tpl.is_builtin:
            return False
        deleted = self._store.delete_custom(tpl.command)
        if deleted:
            self._refresh_list(self._search.text())
        return deleted

    def insert_slash_trigger(self) -> str | None:
        cmd = self._cmd_edit.text().strip().lstrip("/").lower()
        if not cmd:
            return None
        args = self._args_edit.text().strip()
        text = f"/{cmd} {args}".strip() + (" " if not args else "")
        mode = self._mode_combo.currentData()
        self._inserted_text = text
        self._inserted_mode = str(mode) if mode in {"chat", "agent"} else None
        self.template_inserted.emit(text, self._inserted_mode)
        self.accept()
        return text

    def insert_expanded_prompt(self) -> str | None:
        tpl = self._selected_template()
        body = self._body_edit.toPlainText().strip()
        if not body:
            return None
        active = PromptTemplate(
            command=(self._cmd_edit.text().strip().lstrip("/").lower() or "custom"),
            title=self._title_edit.text().strip() or "Custom",
            description=self._desc_edit.text().strip(),
            template=body,
            default_params=tpl.default_params if tpl is not None else None,
            preferred_mode=self._mode_combo.currentData(),
            is_builtin=False,
        )
        expanded = render_prompt_template(active, self._args_edit.text())
        self._inserted_text = expanded
        self._inserted_mode = active.preferred_mode
        self.template_inserted.emit(expanded, active.preferred_mode)
        self.accept()
        return expanded
