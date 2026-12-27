"""Right-hand Studio Inspector pane: Agent | Tools (N) | Health + Policy Approval Card."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from PySide6.QtCore import QPointF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPen, QShortcut
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from aura.tools.contracts import ToolMetadata
from aura.ui.theme_palette import get_palette
from aura.ui.widgets.studio_icons import render_studio_icon


class _TimelineStepWidget(QFrame):
    """Timestamped step row with vector status icon and vertical connector line."""

    def __init__(
        self,
        *,
        step_index: int,
        title: str,
        subtitle: str = "",
        details: Sequence[str] = (),
        state: str = "queued",
        timestamp: str = "",
        show_connector: bool = True,
        is_dark: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._state = state.lower()
        self._show_connector = show_connector
        self._is_dark = is_dark
        self._highlighted = self._state in {"permission", "pending"}

        layout = QHBoxLayout(self)
        if self._highlighted:
            layout.setContentsMargins(10, 9, 10, 9)
        else:
            layout.setContentsMargins(4, 5, 4, 11)
        layout.setSpacing(8)

        self._icon_label = QLabel(self)
        self._icon_label.setFixedSize(16, 16)
        layout.addWidget(self._icon_label, 0, Qt.AlignmentFlag.AlignTop)

        self._ts_label = QLabel(timestamp or datetime.now().strftime("%H:%M:%S"), self)
        self._ts_label.setFixedWidth(54)
        layout.addWidget(self._ts_label, 0, Qt.AlignmentFlag.AlignTop)

        body = QVBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(2)

        self._title_label = QLabel(f"Step {step_index}: {title}", self)
        self._title_label.setWordWrap(True)
        body.addWidget(self._title_label)

        self._sub_label = QLabel(subtitle, self)
        self._sub_label.setWordWrap(True)
        self._sub_label.setVisible(bool(subtitle))
        body.addWidget(self._sub_label)

        self._detail_labels: list[QLabel] = []
        for line in details:
            dl = QLabel(line, self)
            dl.setWordWrap(True)
            body.addWidget(dl)
            self._detail_labels.append(dl)

        layout.addLayout(body, 1)
        self.apply_theme(is_dark)

    def set_show_connector(self, show: bool) -> None:
        """Toggle vertical connector line below this step."""
        self._show_connector = show
        self.update()

    def apply_theme(self, is_dark: bool) -> None:
        """Apply exact step icon, timestamp, and amber highlight styling."""
        self._is_dark = is_dark
        p = get_palette(is_dark)

        if self._state in {"success", "completed"}:
            icon_name, icon_color = "check", "#10B981"
        elif self._state in {"permission", "pending"}:
            icon_name, icon_color = "warning", "#FBBF24"
        elif self._state == "failed":
            icon_name, icon_color = "warning", "#EF4444"
        else:
            icon_name, icon_color = "circle", p.text_muted

        self._icon_label.setPixmap(
            render_studio_icon(icon_name, color=icon_color, size=15).pixmap(15, 15)
        )
        self._ts_label.setStyleSheet(
            f"color: {p.text_muted}; font-family: 'Cascadia Code', Consolas, monospace;"
            " font-size: 10.5px; padding-top: 1px;"
        )

        if self._highlighted:
            bg = "#241C0F" if is_dark else "#FFFBEB"
            border = "#6A4B18" if is_dark else "#D97706"
            self.setStyleSheet(
                f"_TimelineStepWidget {{"
                f" background-color: {bg};"
                f" border: 1px solid {border};"
                f" border-left: 3px solid #EAB308;"
                f" border-radius: 7px;"
                f"}}"
            )
            self._title_label.setStyleSheet(
                f"color: {p.text_primary}; font-size: 12px; font-weight: 600;"
            )
            self._sub_label.setStyleSheet(f"color: {p.text_secondary}; font-size: 11px;")
            for dl in self._detail_labels:
                dl.setStyleSheet(f"color: {p.text_secondary}; font-size: 11px;")
        else:
            self.setStyleSheet("_TimelineStepWidget { background: transparent; border: none; }")
            title_fg = p.text_primary if self._state != "queued" else p.text_secondary
            sub_fg = (
                "#34D399"
                if (self._state in {"success", "completed"} and is_dark)
                else ("#047857" if self._state in {"success", "completed"} else p.text_muted)
            )
            self._title_label.setStyleSheet(
                f"color: {title_fg}; font-size: 12px; font-weight: 500;"
            )
            self._sub_label.setStyleSheet(f"color: {sub_fg}; font-size: 11px;")
            for dl in self._detail_labels:
                dl.setStyleSheet(f"color: {p.text_muted}; font-size: 11px;")

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().paintEvent(event)
        if not self._show_connector or self._highlighted:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        line_color = QColor("#24333E" if self._is_dark else "#CBD5E1")
        painter.setPen(QPen(line_color, 1.3))
        x = 11.5
        y_start = 24.0
        y_end = float(self.height())
        if y_end > y_start + 2.0:
            painter.drawLine(QPointF(x, y_start), QPointF(x, y_end))
        painter.end()


class StudioInspectorPane(QFrame):
    """Exact tabbed right-hand inspector: Agent | Tools (N) | Health + Policy Approval Card."""

    approval_decided = Signal(object, bool, str)
    stop_requested = Signal()
    health_check_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("studioInspectorPane")
        self.setMinimumWidth(330)

        self._is_dark = True
        self._pending_request: Any | None = None
        self._step_widgets: list[_TimelineStepWidget] = []
        self._tools_cache: list[tuple[str, str, str, str]] = []
        self._step_counter = 0

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._tabs = QTabWidget(self)
        self._tabs.setObjectName("studioInspectorTabs")
        self._tabs.setDocumentMode(True)
        self._tabs.tabBar().setFixedHeight(46)

        self._agent_tab = self._build_agent_tab()
        self._tools_tab = self._build_tools_tab()
        self._health_tab = self._build_health_tab()

        self._tabs.addTab(self._agent_tab, "Agent")
        self._tabs.addTab(self._tools_tab, "Tools (0)")
        self._tabs.addTab(self._health_tab, "Health")
        root.addWidget(self._tabs, 1)

        self._privacy_footer = QFrame(self)
        self._privacy_footer.setObjectName("studioPrivacyFooter")
        self._privacy_footer.setFixedHeight(34)
        pf_layout = QHBoxLayout(self._privacy_footer)
        pf_layout.setContentsMargins(12, 0, 12, 0)
        pf_layout.setSpacing(6)
        pf_layout.addStretch(1)
        self._lock_icon = QLabel(self._privacy_footer)
        self._lock_icon.setFixedSize(13, 13)
        self._privacy_label = QLabel("Local-Only · Log Redaction Active", self._privacy_footer)
        pf_layout.addWidget(self._lock_icon)
        pf_layout.addWidget(self._privacy_label)
        pf_layout.addStretch(1)
        root.addWidget(self._privacy_footer)

        self._approve_shortcut = QShortcut(QKeySequence("Ctrl+Shift+A"), self)
        self._approve_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self._approve_shortcut.activated.connect(self._on_approve_shortcut)

        self._seed_idle_timeline()
        self.apply_theme(True)

    def _build_agent_tab(self) -> QWidget:
        tab = QWidget(self)
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(14, 14, 14, 12)
        layout.setSpacing(12)

        self._task_card = QFrame(tab)
        self._task_card.setObjectName("studioTaskCard")
        tc_layout = QVBoxLayout(self._task_card)
        tc_layout.setContentsMargins(12, 11, 12, 11)
        tc_layout.setSpacing(8)

        tc_top = QHBoxLayout()
        tc_top.setContentsMargins(0, 0, 0, 0)
        tc_top.setSpacing(6)
        self._task_title = QLabel("Task: Local Assistant Session", self._task_card)
        self._task_title.setWordWrap(True)
        self._task_title.setStyleSheet("font-size: 12.5px; font-weight: 700;")

        self._task_status_pill = QLabel("READY", self._task_card)
        self._task_status_pill.setObjectName("studioTaskStatusPill")
        self._task_status_pill.setProperty("state", "ready")
        tc_top.addWidget(self._task_title, 1)
        tc_top.addWidget(self._task_status_pill)
        tc_layout.addLayout(tc_top)

        prog_row = QHBoxLayout()
        prog_row.setContentsMargins(0, 0, 0, 0)
        prog_row.setSpacing(8)

        self._progress_bar = QProgressBar(self._task_card)
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._progress_bar.setTextVisible(False)
        self._progress_bar.setFixedHeight(6)

        self._progress_text = QLabel("0% (0/3 steps)", self._task_card)
        self._progress_text.setProperty("role", "muted")
        self._progress_text.setStyleSheet("font-size: 11px;")

        self._pause_btn = QPushButton(self._task_card)
        self._pause_btn.setToolTip("Pause active run")
        self._pause_btn.setFixedSize(24, 24)
        self._pause_btn.setIconSize(QSize(11, 11))
        self._pause_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pause_btn.setEnabled(False)

        self._stop_btn = QPushButton(self._task_card)
        self._stop_btn.setToolTip("Stop active agent task")
        self._stop_btn.setFixedSize(24, 24)
        self._stop_btn.setIconSize(QSize(11, 11))
        self._stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self.stop_requested.emit)

        prog_row.addWidget(self._progress_bar, 1)
        prog_row.addWidget(self._progress_text)
        prog_row.addWidget(self._pause_btn)
        prog_row.addWidget(self._stop_btn)
        tc_layout.addLayout(prog_row)

        self._task_subtitle = QLabel(
            "Local SQLite storage, policy guard, and registered tools are standing by.",
            self._task_card,
        )
        self._task_subtitle.setProperty("role", "muted")
        self._task_subtitle.setWordWrap(True)
        self._task_subtitle.setStyleSheet("font-size: 11px;")
        tc_layout.addWidget(self._task_subtitle)
        layout.addWidget(self._task_card)

        self._timeline_scroll = QScrollArea(tab)
        self._timeline_scroll.setWidgetResizable(True)
        self._timeline_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._timeline_container = QWidget(self._timeline_scroll)
        self._timeline_layout = QVBoxLayout(self._timeline_container)
        self._timeline_layout.setContentsMargins(0, 0, 4, 0)
        self._timeline_layout.setSpacing(4)
        self._timeline_layout.addStretch(1)
        self._timeline_scroll.setWidget(self._timeline_container)
        layout.addWidget(self._timeline_scroll, 1)

        self._approval_card = QFrame(tab)
        self._approval_card.setObjectName("studioApprovalCard")
        ap_layout = QVBoxLayout(self._approval_card)
        ap_layout.setContentsMargins(13, 11, 13, 11)
        ap_layout.setSpacing(7)

        ap_hdr = QHBoxLayout()
        ap_hdr.setContentsMargins(0, 0, 0, 0)
        ap_hdr.setSpacing(6)
        self._approval_icon = QLabel(self._approval_card)
        self._approval_icon.setFixedSize(15, 15)
        self._approval_heading = QLabel("POLICY APPROVAL REQUIRED", self._approval_card)
        self._approval_heading.setObjectName("studioApprovalHeading")
        self._risk_badge = QLabel("Guard Active", self._approval_card)
        self._risk_badge.setObjectName("studioRiskBadge")
        ap_hdr.addWidget(self._approval_icon)
        ap_hdr.addWidget(self._approval_heading, 1)
        ap_hdr.addWidget(self._risk_badge)
        ap_layout.addLayout(ap_hdr)

        self._approval_tool_label = QLabel("Tool: standing by", self._approval_card)
        self._approval_tool_label.setStyleSheet(
            "font-family: 'Cascadia Code', Consolas, monospace; font-size: 11px;"
        )
        self._approval_tool_label.setWordWrap(True)
        ap_layout.addWidget(self._approval_tool_label)

        self._approval_args_label = QLabel(
            "Ask-First policy guard active. Sensitive tool actions pause here.",
            self._approval_card,
        )
        self._approval_args_label.setProperty("role", "muted")
        self._approval_args_label.setWordWrap(True)
        self._approval_args_label.setStyleSheet("font-size: 11px;")
        ap_layout.addWidget(self._approval_args_label)

        digest_row = QHBoxLayout()
        digest_row.setContentsMargins(0, 0, 0, 0)
        self._digest_badge = QLabel("SHA-256: verified-binding", self._approval_card)
        self._digest_badge.setObjectName("studioDigestBadge")
        digest_row.addWidget(self._digest_badge)
        digest_row.addStretch(1)
        ap_layout.addLayout(digest_row)

        self._approval_prompt = QLabel(
            "Allow gated tool execution when prompted?",
            self._approval_card,
        )
        self._approval_prompt.setWordWrap(True)
        self._approval_prompt.setStyleSheet("font-size: 11.5px;")
        ap_layout.addWidget(self._approval_prompt)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 2, 0, 0)
        btn_row.setSpacing(10)

        self._deny_btn = QPushButton("Deny (Esc)", self._approval_card)
        self._deny_btn.setObjectName("studioDenyBtn")
        self._deny_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._deny_btn.setMinimumHeight(34)
        self._deny_btn.clicked.connect(self.deny_pending)

        self._approve_btn = QPushButton("Approve (Ctrl+Shift+A)", self._approval_card)
        self._approve_btn.setObjectName("studioApproveBtn")
        self._approve_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._approve_btn.setMinimumHeight(34)
        self._approve_btn.clicked.connect(self.approve_pending)

        btn_row.addWidget(self._deny_btn, 1)
        btn_row.addWidget(self._approve_btn, 1)
        ap_layout.addLayout(btn_row)

        self._session_allow_cb = QCheckBox(
            "Always allow gated read tools for this session",
            self._approval_card,
        )
        ap_layout.addWidget(self._session_allow_cb)

        self._set_approval_buttons_enabled(False)
        layout.addWidget(self._approval_card)
        return tab

    def _build_tools_tab(self) -> QWidget:
        tab = QWidget(self)
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        self._tools_filter = QLineEdit(tab)
        self._tools_filter.setPlaceholderText("Filter registered tools by name or category...")
        self._tools_filter.textChanged.connect(self._render_tools_list)
        layout.addWidget(self._tools_filter)

        self._tools_list = QListWidget(tab)
        layout.addWidget(self._tools_list, 1)
        return tab

    def _build_health_tab(self) -> QWidget:
        tab = QWidget(self)
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(14, 14, 14, 12)
        layout.setSpacing(10)

        card = QFrame(tab)
        card.setObjectName("studioTaskCard")
        c_layout = QVBoxLayout(card)
        c_layout.setContentsMargins(12, 11, 12, 11)
        c_layout.setSpacing(6)

        hdr = QLabel("Local System & Runtime Health", card)
        hdr.setStyleSheet("font-size: 13px; font-weight: 700;")
        c_layout.addWidget(hdr)

        self._health_cpu_label = QLabel("CPU Utilization: —", card)
        self._health_ram_label = QLabel("Memory Usage: —", card)
        self._health_ollama_label = QLabel("Ollama Endpoint: http://127.0.0.1:11434", card)
        self._health_security_label = QLabel(
            "Policy Guard: Deterministic Ask-First · Log Redaction Active",
            card,
        )
        self._health_security_label.setWordWrap(True)

        for lbl in (
            self._health_cpu_label,
            self._health_ram_label,
            self._health_ollama_label,
            self._health_security_label,
        ):
            lbl.setProperty("role", "muted")
            lbl.setStyleSheet("font-size: 12px;")
            c_layout.addWidget(lbl)

        layout.addWidget(card)

        self._health_check_btn = QPushButton("Run System Health Check", tab)
        self._health_check_btn.setProperty("role", "primary")
        self._health_check_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._health_check_btn.clicked.connect(self.health_check_requested.emit)
        layout.addWidget(self._health_check_btn)
        layout.addStretch(1)
        return tab

    @property
    def pending_approval_request(self) -> Any | None:
        """Return currently active inline ApprovalRequest, if any."""
        return self._pending_request

    @property
    def step_count(self) -> int:
        """Return number of timeline steps currently displayed."""
        return len(self._step_widgets)

    def _set_task_pill_state(self, text: str, state: str) -> None:
        self._task_status_pill.setText(text)
        self._task_status_pill.setProperty("state", state)
        self._task_status_pill.style().unpolish(self._task_status_pill)
        self._task_status_pill.style().polish(self._task_status_pill)

    def _seed_idle_timeline(self) -> None:
        self._clear_timeline()
        now = datetime.now().strftime("%H:%M:%S")
        self._append_step(
            step_index=1,
            title="Local SQLite & Alembic Schema Ready",
            subtitle="Success",
            state="success",
            timestamp=now,
        )
        self._append_step(
            step_index=2,
            title="Deterministic Policy Guard Active",
            subtitle="Success",
            state="success",
            timestamp=now,
        )
        self._append_step(
            step_index=3,
            title="Awaiting Agent Task or Tool Call",
            subtitle="Queued",
            state="queued",
            timestamp=now,
        )
        self._step_counter = 0

    def start_task(self, title: str) -> None:
        """Reset timeline and mark a new agent task as running."""
        self._clear_timeline()
        self._step_counter = 0
        clipped = title.strip()[:60] or "Local Agent Run"
        self._task_title.setText(f"Task: {clipped}")
        self._set_task_pill_state("RUNNING", "ready")
        self._progress_bar.setValue(15)
        self._progress_text.setText("15% (1 step)")
        self._task_subtitle.setText("Executing deterministic policy-gated local workflow...")
        self._stop_btn.setEnabled(True)
        self._tabs.setCurrentIndex(0)

    def update_progress(self, event: object) -> None:
        """Append a live AgentProgressEvent step to the execution timeline."""
        if self._step_counter == 0:
            self._clear_timeline()
        self._step_counter += 1
        step_num = max(self._step_counter, int(getattr(event, "step_index", self._step_counter)))
        total = max(step_num, int(getattr(event, "total_steps", step_num) or step_num))
        pct = min(99, int(round((step_num / max(1, total)) * 100)))
        self._progress_bar.setValue(pct)
        self._progress_text.setText(f"{pct}% ({step_num}/{total} steps)")
        self._stop_btn.setEnabled(True)

        tool_name = str(getattr(event, "tool_name", "") or "").strip()
        stage = str(getattr(event, "stage", "") or "step").strip()
        message = str(getattr(event, "message", "") or "").strip()
        title = tool_name or stage.replace("_", " ").title()
        low = stage.lower()
        state = "success"
        sub = "Success"
        if "fail" in low or "error" in low or "deny" in low:
            state = "failed"
            sub = "Failed"
        elif "approv" in low or "wait" in low:
            state = "permission"
            sub = "Pending approval"
        elif "plan" in low or "queue" in low:
            state = "queued"
            sub = "Queued"

        details = [message] if message else []
        self._append_step(
            step_index=step_num,
            title=title,
            subtitle=sub,
            details=details,
            state=state,
        )

    def set_result(self, result: object) -> None:
        """Finalize task card progress and status after an agent run completes."""
        status_obj = getattr(result, "status", None)
        status_text = str(getattr(status_obj, "value", status_obj) or "completed").upper()
        self._set_task_pill_state(status_text, "ready")
        self._progress_bar.setValue(100)
        self._progress_text.setText(f"100% ({self._step_counter} steps)")
        self._stop_btn.setEnabled(False)
        summary = str(getattr(result, "final_response", "") or "Task finished.").strip()
        self._task_subtitle.setText(summary[:140])

    def show_approval_request(self, request: Any) -> None:
        """Display an active policy-gated ApprovalRequest inside the timeline & bottom card."""
        if self._step_counter == 0:
            self._clear_timeline()
        self._pending_request = request
        self._tabs.setCurrentIndex(0)
        tool_name = str(getattr(request, "tool_name", "unknown_tool"))
        reason = str(getattr(request, "reason", "Policy requires explicit user confirmation."))
        risk_obj = getattr(request, "risk_level", "low")
        risk_val = str(getattr(risk_obj, "value", risk_obj)).title()
        args_preview = getattr(request, "arguments_preview", {})
        preview = json.dumps(args_preview, sort_keys=True, default=str)
        if len(preview) > 120:
            preview = preview[:117] + "..."

        self._set_task_pill_state("PENDING USER APPROVAL", "pending")
        self._risk_badge.setText(f"Risk: {risk_val}")
        self._approval_tool_label.setText(f"Tool: {tool_name}")
        self._approval_args_label.setText(f"target: {preview}")

        digest = str(getattr(request, "arguments_digest", "") or "")
        if digest:
            self._digest_badge.setText(f"SHA-256: {digest[:8]}..{digest[-4:]}")
        else:
            self._digest_badge.setText("SHA-256: bound")

        self._approval_prompt.setText(f"Allow {tool_name} to proceed ({reason})?")
        self._session_allow_cb.setText(f"Always allow {tool_name} for this session")
        self._session_allow_cb.setChecked(False)
        self._set_approval_buttons_enabled(True)

        self._step_counter += 1
        self._append_step(
            step_index=self._step_counter,
            title="Permission Required",
            subtitle="",
            details=[
                f"Tool: {tool_name}",
                f"Action: {reason}",
                f"Details: {preview}",
                f"Category: POLICY ({risk_val.upper()})",
            ],
            state="permission",
        )

    def clear_approval_request(self, *, status_note: str | None = None) -> None:
        """Reset the inline approval card back to its guarded standby state."""
        self._pending_request = None
        self._set_task_pill_state("READY", "ready")
        self._risk_badge.setText("Guard Active")
        self._approval_tool_label.setText("Tool: standing by")
        self._approval_args_label.setText(
            status_note or "Ask-First policy guard active. Sensitive tool actions pause here."
        )
        self._digest_badge.setText("SHA-256: verified-binding")
        self._approval_prompt.setText("Allow gated tool execution when prompted?")
        self._session_allow_cb.setChecked(False)
        self._set_approval_buttons_enabled(False)

    def approve_pending(self) -> bool:
        """Approve the currently active pending request."""
        req = self._pending_request
        if req is None:
            return False
        note = (
            "Approved in Studio Inspector (session preference noted)."
            if self._session_allow_cb.isChecked()
            else "Approved in Studio Inspector."
        )
        req_id = getattr(req, "request_id", None)
        tool_name = str(getattr(req, "tool_name", "tool"))
        self.clear_approval_request(status_note=f"Approved execution of {tool_name}.")
        self.approval_decided.emit(req_id, True, note)
        return True

    def deny_pending(self) -> bool:
        """Deny the currently active pending request."""
        req = self._pending_request
        if req is None:
            return False
        req_id = getattr(req, "request_id", None)
        tool_name = str(getattr(req, "tool_name", "tool"))
        self.clear_approval_request(status_note=f"Denied execution of {tool_name}.")
        self.approval_decided.emit(req_id, False, "Denied in Studio Inspector.")
        return True

    def set_registered_tools(self, tools: Sequence[tuple[ToolMetadata, str]]) -> None:
        """Populate Tools tab and update the dynamic Tools (N) tab header."""
        self._tools_cache = [
            (meta.name, meta.category.value, meta.risk_level.value, policy)
            for meta, policy in tools
        ]
        self._tabs.setTabText(1, f"Tools ({len(self._tools_cache)})")
        self._render_tools_list(self._tools_filter.text())

    def set_health_metrics(
        self,
        *,
        cpu_percent: float,
        ram_gb: float,
        ollama_status: str | None = None,
    ) -> None:
        """Update live CPU/RAM metrics in the Health tab."""
        self._health_cpu_label.setText(f"CPU Utilization: {cpu_percent:.1f}%")
        self._health_ram_label.setText(f"Memory Usage: {ram_gb:.1f} GB")
        if ollama_status:
            self._health_ollama_label.setText(f"Ollama Status: {ollama_status}")

    def apply_theme(self, is_dark: bool) -> None:
        """Apply obsidian dark or daylight light styling and vector icons."""
        self._is_dark = is_dark
        p = get_palette(is_dark)
        self._timeline_container.setStyleSheet("background: transparent;")
        self._approval_icon.setPixmap(
            render_studio_icon("warning", color="#FBBF24", size=15).pixmap(15, 15)
        )
        self._lock_icon.setPixmap(
            render_studio_icon("lock", color=p.text_muted, size=13).pixmap(13, 13)
        )
        self._privacy_label.setStyleSheet(f"color: {p.text_muted}; font-size: 11px;")
        self._pause_btn.setIcon(render_studio_icon("pause", color=p.text_secondary, size=11))
        self._stop_btn.setIcon(render_studio_icon("stop_square", color="#EF4444", size=11))
        btn_qss = (
            f"QPushButton {{ background: {p.elevated_bg}; border: 1px solid {p.border_strong};"
            f" border-radius: 5px; padding: 0px; }}"
            f"QPushButton:hover {{ border-color: {p.accent}; }}"
        )
        self._pause_btn.setStyleSheet(btn_qss)
        self._stop_btn.setStyleSheet(btn_qss)
        for step in self._step_widgets:
            step.apply_theme(is_dark)

    def _on_approve_shortcut(self) -> None:
        if self._pending_request is not None:
            self.approve_pending()

    def _set_approval_buttons_enabled(self, enabled: bool) -> None:
        self._approve_btn.setEnabled(enabled)
        self._deny_btn.setEnabled(enabled)
        self._session_allow_cb.setEnabled(enabled)

    def _clear_timeline(self) -> None:
        for w in self._step_widgets:
            self._timeline_layout.removeWidget(w)
            w.deleteLater()
        self._step_widgets.clear()

    def _append_step(
        self,
        *,
        step_index: int,
        title: str,
        subtitle: str = "",
        details: Sequence[str] = (),
        state: str = "queued",
        timestamp: str = "",
    ) -> None:
        if self._step_widgets:
            self._step_widgets[-1].set_show_connector(True)
        node = _TimelineStepWidget(
            step_index=step_index,
            title=title,
            subtitle=subtitle,
            details=details,
            state=state,
            timestamp=timestamp or datetime.now().strftime("%H:%M:%S"),
            show_connector=False,
            is_dark=self._is_dark,
            parent=self._timeline_container,
        )
        insert_pos = max(0, self._timeline_layout.count() - 1)
        self._timeline_layout.insertWidget(insert_pos, node)
        self._step_widgets.append(node)
        bar = self._timeline_scroll.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _render_tools_list(self, query: str) -> None:
        q = query.strip().lower()
        self._tools_list.clear()
        for name, cat, risk, policy in self._tools_cache:
            if q and q not in f"{name} {cat} {risk} {policy}".lower():
                continue
            self._tools_list.addItem(QListWidgetItem(f"{name}  ·  [{cat}]  ·  {risk} ({policy})"))
