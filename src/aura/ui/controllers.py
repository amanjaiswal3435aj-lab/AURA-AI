"""Domain UI controllers extracted from MainWindow for cleaner separation of concerns."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from aura.ui.approval_bridge import DesktopApprovalBridge
from aura.ui.bridge import AsyncBackendBridge, AsyncTaskHandle, ProgressEmitter
from aura.ui.widgets.integrations_view import IntegrationsView
from aura.ui.widgets.proactive_view import ProactiveDashboardView
from aura.ui.widgets.vision_view import VisionView
from aura.ui.widgets.workflow_view import WorkflowView


class WorkflowController:
    """Coordinate WorkflowView signals with WorkflowEngine over AsyncBackendBridge."""

    def __init__(
        self,
        bridge: AsyncBackendBridge,
        view: WorkflowView,
        approval_bridge: DesktopApprovalBridge,
        *,
        on_error: Callable[[str], None],
        on_status: Callable[[str, int], None],
    ) -> None:
        self._bridge = bridge
        self._view = view
        self._approval_bridge = approval_bridge
        self._on_error = on_error
        self._on_status = on_status
        self._active_handle: AsyncTaskHandle | None = None

    def connect_signals(self) -> None:
        self._view.plan_requested.connect(self.plan)
        self._view.approve_and_run_requested.connect(self.approve_and_run)
        self._view.cancel_run_requested.connect(self.cancel_run)
        self._view.resume_run_requested.connect(self.resume_run)
        self._view.refresh_runs_requested.connect(self.refresh_runs)

    def cancel_active(self) -> None:
        if self._active_handle is not None and not self._active_handle.is_done:
            self._active_handle.cancel()

    def plan(self, prompt: str, template_name: str) -> None:
        app = self._bridge.application
        engine = app.workflow_engine
        cleaned = prompt.strip()
        if template_name == "python_project_scaffold":
            project_name = cleaned or "expense_tracker"
            request_text = (
                f"Create a Python {project_name} project, configure it, implement the initial "
                "application, test it, and prepare documentation."
            )
        elif template_name == "workspace_audit":
            request_text = f"Audit workspace and inspect files: {cleaned or 'project files'}"
        else:
            if not cleaned:
                self._view.set_summary("Enter a workflow prompt or select a template.")
                return
            request_text = cleaned

        roots = app.settings.agent_approved_directories
        root_dir = Path(roots[0]).as_posix() if roots else None
        try:
            definition = engine.plan_from_request(request_text, root_dir=root_dir)
            preview = engine.preview_workflow(definition)
        except Exception as exc:
            self._on_error(f"Workflow planning failed: {exc}")
            return
        self._view.set_plan_preview(definition, preview)

    def approve_and_run(self, definition: object) -> None:
        if not self._bridge.is_running:
            self._on_error("Backend is not running; cannot execute workflow.")
            return
        self._view.set_run_state("Status: starting...", cancel_enabled=True)

        async def _run(emit: ProgressEmitter) -> tuple[object, object, object]:
            engine = self._bridge.application.workflow_engine

            async def _on_progress(ev: object) -> None:
                emit(ev)

            result = await engine.execute_workflow(
                definition,  # type: ignore[arg-type]
                plan_approved=True,
                approval_handler=self._approval_bridge,
                progress_callback=_on_progress,
            )
            ckpt = await engine.get_latest_checkpoint(result.run_id)
            runs = await engine.list_runs(limit=15)
            return result, ckpt, runs

        def _on_done(payload: object) -> None:
            self._active_handle = None
            if not isinstance(payload, tuple) or len(payload) != 3:
                self._on_error("Unexpected workflow execution result payload.")
                return
            result, ckpt, runs = payload
            self._view.set_result(result)  # type: ignore[arg-type]
            self._view.set_checkpoint(ckpt)  # type: ignore[arg-type]
            self._view.set_runs(runs)  # type: ignore[arg-type]
            self._on_status("Workflow execution finished.", 4000)

        def _on_failed(err: str) -> None:
            self._active_handle = None
            self._view.set_run_state(cancel_enabled=False)
            self._on_error(f"Workflow execution failed: {err}")

        self._active_handle = self._bridge.submit(
            _run,
            on_progress=lambda ev: self._view.update_progress(ev),  # type: ignore[arg-type]
            on_succeeded=_on_done,
            on_failed=_on_failed,
        )

    def cancel_run(self, run_id: str) -> None:
        self._view.set_run_state("Status: cancelling...", cancel_enabled=False)
        loop = self._bridge.loop
        engine = self._bridge.application.workflow_engine
        if loop is not None and self._bridge.is_running:
            loop.call_soon_threadsafe(engine.cancel_run, run_id)

    def resume_run(self, run_id: str) -> None:
        if not self._bridge.is_running:
            self._on_error("Backend is not running; cannot resume workflow.")
            return
        self._view.set_run_state("Status: resuming...", cancel_enabled=True)

        async def _resume(emit: ProgressEmitter) -> tuple[object, object, object]:
            engine = self._bridge.application.workflow_engine

            async def _on_progress(ev: object) -> None:
                emit(ev)

            result = await engine.resume_workflow(
                run_id,
                approval_handler=self._approval_bridge,
                progress_callback=_on_progress,
            )
            ckpt = await engine.get_latest_checkpoint(result.run_id)
            runs = await engine.list_runs(limit=15)
            return result, ckpt, runs

        def _on_done(payload: object) -> None:
            self._active_handle = None
            if not isinstance(payload, tuple) or len(payload) != 3:
                self._on_error("Unexpected workflow resume result payload.")
                return
            result, ckpt, runs = payload
            self._view.set_result(result)  # type: ignore[arg-type]
            self._view.set_checkpoint(ckpt)  # type: ignore[arg-type]
            self._view.set_runs(runs)  # type: ignore[arg-type]
            self._on_status("Workflow resume finished.", 4000)

        def _on_failed(err: str) -> None:
            self._active_handle = None
            self._view.set_run_state(cancel_enabled=False)
            self._on_error(f"Workflow resume failed: {err}")

        self._active_handle = self._bridge.submit(
            _resume,
            on_progress=lambda ev: self._view.update_progress(ev),  # type: ignore[arg-type]
            on_succeeded=_on_done,
            on_failed=_on_failed,
        )

    def set_count_callback(self, callback: Callable[[int], None] | None) -> None:
        """Register an optional callback notified with the workflow run count."""
        self._count_callback = callback

    def refresh_runs(self) -> AsyncTaskHandle | None:
        if not self._bridge.is_running:
            return None

        async def _fetch(_emit: ProgressEmitter) -> object:
            engine = self._bridge.application.workflow_engine
            if not engine.is_started:
                return ()
            return await engine.list_runs(limit=15)

        def _apply(payload: object) -> None:
            self._view.set_runs(payload)  # type: ignore[arg-type]
            cb = getattr(self, "_count_callback", None)
            if cb is not None and hasattr(payload, "__len__"):
                cb(len(payload))  # type: ignore[arg-type]

        return self._bridge.submit(
            _fetch,
            on_succeeded=_apply,
            on_failed=lambda err: self._on_error(f"Workflow history refresh failed: {err}"),
        )


class IntegrationsController:
    """Coordinate IntegrationsView with ExternalIntegrationManager over AsyncBackendBridge."""

    def __init__(
        self,
        bridge: AsyncBackendBridge,
        view: IntegrationsView,
        *,
        on_error: Callable[[str], None],
    ) -> None:
        self._bridge = bridge
        self._view = view
        self._on_error = on_error

    def _apply_snapshot(self, payload: object) -> None:
        if not isinstance(payload, tuple) or len(payload) != 3:
            return
        self._view.set_snapshot(payload[0], payload[1], payload[2])

    def set_count_callback(self, callback: Callable[[int], None] | None) -> None:
        """Register an optional callback notified with connected integrations."""
        self._count_callback = callback

    def refresh(self) -> AsyncTaskHandle:
        async def _fetch(_emit: ProgressEmitter) -> tuple[object, object, object]:
            mgr = self._bridge.application.integration_manager
            return mgr.list_connections(), mgr.list_policies(), mgr.audit_entries()

        def _apply(payload: object) -> None:
            self._apply_snapshot(payload)
            cb = getattr(self, "_count_callback", None)
            if cb is not None and isinstance(payload, tuple) and len(payload) == 3:
                conns = payload[0]
                if hasattr(conns, "__iter__"):
                    connected = sum(
                        1
                        for c in conns
                        if str(getattr(getattr(c, "status", None), "value", "")) == "connected"
                    )
                    cb(connected)

        return self._bridge.submit(
            _fetch,
            on_succeeded=_apply,
            on_failed=self._on_error,
        )

    def connect(
        self,
        provider: str,
        account_label: str,
        access_token: str,
        scope_preset: str,
    ) -> AsyncTaskHandle:
        async def _connect(_emit: ProgressEmitter) -> tuple[object, object, object]:
            from aura.integrations import IntegrationProviderId

            mgr = self._bridge.application.integration_manager
            pid = IntegrationProviderId(provider)
            policy = mgr.get_policy(pid)
            if scope_preset == "all_supported":
                scopes = (
                    policy.read_scopes
                    + policy.draft_scopes
                    + policy.create_scopes
                    + policy.send_scopes
                )
            elif scope_preset == "read_and_draft":
                scopes = policy.read_scopes + policy.draft_scopes
            else:
                scopes = policy.read_scopes
            mgr.connect(pid, account_label, access_token, scopes)
            return mgr.list_connections(), mgr.list_policies(), mgr.audit_entries()

        return self._bridge.submit(
            _connect,
            on_succeeded=self._apply_snapshot,
            on_failed=self._on_error,
        )

    def disconnect(self, provider: str) -> AsyncTaskHandle:
        async def _disconnect(_emit: ProgressEmitter) -> tuple[object, object, object]:
            from aura.integrations import IntegrationProviderId

            mgr = self._bridge.application.integration_manager
            mgr.disconnect_and_revoke(IntegrationProviderId(provider))
            return mgr.list_connections(), mgr.list_policies(), mgr.audit_entries()

        return self._bridge.submit(
            _disconnect,
            on_succeeded=self._apply_snapshot,
            on_failed=self._on_error,
        )


class VisionController:
    """Coordinate VisionView with MultimodalEngine over AsyncBackendBridge."""

    def __init__(
        self,
        bridge: AsyncBackendBridge,
        view: VisionView,
        *,
        on_error: Callable[[str], None],
    ) -> None:
        self._bridge = bridge
        self._view = view
        self._on_error = on_error

    def _apply_snapshot(self, payload: object) -> None:
        if not isinstance(payload, tuple) or len(payload) != 3:
            return
        self._view.set_snapshot(payload[0], payload[1], payload[2])

    def refresh(self) -> AsyncTaskHandle:
        async def _fetch(_emit: ProgressEmitter) -> tuple[object, object, object]:
            eng = self._bridge.application.multimodal_engine
            return eng.router.list_specs(), eng.pending_fixes(), eng.audit_entries()

        return self._bridge.submit(
            _fetch,
            on_succeeded=self._apply_snapshot,
            on_failed=self._on_error,
        )

    def analyze(
        self,
        task_kind: str,
        file_path: str,
        page_number: int,
        prompt: str,
        screenshot_authorized: bool,
    ) -> AsyncTaskHandle:
        async def _run(_emit: ProgressEmitter) -> tuple[object, object, object, object]:
            from aura.multimodal import (
                ImageSourceKind,
                VisualTaskKind,
                analyze_pdf_page_file,
                load_approved_image_file,
            )

            app = self._bridge.application
            eng = app.multimodal_engine
            roots = app.settings.agent_approved_directories
            kind = VisualTaskKind(task_kind)

            if kind is VisualTaskKind.PDF_PAGE_ANALYSIS:
                res = await analyze_pdf_page_file(
                    eng,
                    file_path,
                    page_number,
                    prompt=prompt,
                    approved_directories=roots,
                )
            elif kind in (
                VisualTaskKind.SCREENSHOT_UNDERSTANDING,
                VisualTaskKind.UI_UNDERSTANDING,
            ):
                raw_bytes = None
                if file_path:
                    _, raw_bytes = load_approved_image_file(
                        file_path,
                        approved_directories=roots,
                        config=eng.config,
                        source_kind=ImageSourceKind.SCREENSHOT,
                    )
                res = await eng.analyze_screenshot(
                    prompt=prompt,
                    authorized=screenshot_authorized,
                    screenshot_bytes=raw_bytes,
                    task_kind=kind,
                )
            elif kind is VisualTaskKind.VOICE_IMAGE_WORKFLOW:
                _, raw_bytes = load_approved_image_file(
                    file_path,
                    approved_directories=roots,
                    config=eng.config,
                    source_kind=ImageSourceKind.SCREENSHOT,
                )
                res = await eng.run_voice_image_workflow(
                    voice_transcript=prompt,
                    image_bytes=raw_bytes,
                    source_kind=ImageSourceKind.SCREENSHOT,
                    authorized=screenshot_authorized,
                )
            else:
                res = await eng.analyze_image_file(file_path, prompt=prompt, task_kind=kind)
            return res, eng.router.list_specs(), eng.pending_fixes(), eng.audit_entries()

        def _apply(payload: object) -> None:
            if not isinstance(payload, tuple) or len(payload) != 4:
                return
            self._view.set_analysis_result(payload[0])
            self._view.set_snapshot(payload[1], payload[2], payload[3])

        return self._bridge.submit(_run, on_succeeded=_apply, on_failed=self._on_error)

    def approve_fix(self, action_id: str) -> AsyncTaskHandle:
        async def _approve(_emit: ProgressEmitter) -> tuple[object, object, object]:
            eng = self._bridge.application.multimodal_engine

            async def _confirm(fix: object) -> dict[str, object]:
                return {"approved": True, "action_id": getattr(fix, "action_id", action_id)}

            await eng.execute_proposed_fix(action_id, approved=True, executor=_confirm)
            return eng.router.list_specs(), eng.pending_fixes(), eng.audit_entries()

        return self._bridge.submit(
            _approve,
            on_succeeded=self._apply_snapshot,
            on_failed=self._on_error,
        )


class ProactiveController:
    """Coordinate ProactiveDashboardView with ProactiveService over AsyncBackendBridge."""

    def __init__(
        self,
        bridge: AsyncBackendBridge,
        view: ProactiveDashboardView,
        *,
        on_error: Callable[[str], None],
        on_status: Callable[[str, int], None],
    ) -> None:
        self._bridge = bridge
        self._view = view
        self._on_error = on_error
        self._on_status = on_status

    async def _snapshot(self) -> tuple[object, object, object]:
        svc = self._bridge.application.proactive_service
        return (
            await svc.get_status_snapshot(),
            await svc.list_tasks(limit=200),
            await svc.notifications.list_notifications(limit=100),
        )

    def refresh(self) -> AsyncTaskHandle:
        async def _fetch(_emit: ProgressEmitter) -> tuple[object, object, object]:
            return await self._snapshot()

        def _apply(payload: object) -> None:
            if isinstance(payload, tuple) and len(payload) == 3:
                self._view.set_snapshot(payload[0], payload[1], payload[2])

        return self._bridge.submit(_fetch, on_succeeded=_apply, on_failed=self._on_error)

    def pause_scheduler(self) -> AsyncTaskHandle:
        async def _pause(_emit: ProgressEmitter) -> tuple[object, object, object]:
            self._bridge.application.proactive_service.pause_scheduler()
            return await self._snapshot()

        def _apply(payload: object) -> None:
            if isinstance(payload, tuple) and len(payload) == 3:
                self._view.set_snapshot(payload[0], payload[1], payload[2])
                self._on_status("Proactive scheduler paused", 3000)

        return self._bridge.submit(_pause, on_succeeded=_apply, on_failed=self._on_error)

    def resume_scheduler(self) -> AsyncTaskHandle:
        async def _resume(_emit: ProgressEmitter) -> tuple[object, object, object]:
            self._bridge.application.proactive_service.resume_scheduler()
            return await self._snapshot()

        def _apply(payload: object) -> None:
            if isinstance(payload, tuple) and len(payload) == 3:
                self._view.set_snapshot(payload[0], payload[1], payload[2])
                self._on_status("Proactive scheduler resumed", 3000)

        return self._bridge.submit(_resume, on_succeeded=_apply, on_failed=self._on_error)

    def tick_scheduler(self) -> AsyncTaskHandle:
        async def _tick(_emit: ProgressEmitter) -> tuple[int, object, object, object]:
            runs = await self._bridge.application.proactive_service.tick()
            snap, tasks, notifs = await self._snapshot()
            return len(runs), snap, tasks, notifs

        def _apply(payload: object) -> None:
            if isinstance(payload, tuple) and len(payload) == 4:
                self._view.set_snapshot(payload[1], payload[2], payload[3])
                self._on_status(f"Executed {payload[0]} due proactive task(s)", 3000)

        return self._bridge.submit(_tick, on_succeeded=_apply, on_failed=self._on_error)

    def schedule_task(self, payload: dict[str, Any]) -> AsyncTaskHandle:
        async def _schedule(_emit: ProgressEmitter) -> tuple[str, object, object, object]:
            from datetime import UTC, datetime, timedelta

            from aura.proactive import ProactiveTaskKind, ScheduleKind, ScheduleSpec

            svc = self._bridge.application.proactive_service
            now = datetime.now(UTC)
            title = str(payload.get("title") or "").strip()
            task_kind = ProactiveTaskKind(str(payload["task_kind"]))
            sched_kind = ScheduleKind(str(payload["schedule_kind"]))
            raw_val = str(payload.get("schedule_value") or "").strip()
            tz_name = str(payload.get("timezone") or "UTC").strip() or "UTC"

            if sched_kind is ScheduleKind.ONCE:
                mins = float(raw_val or "15")
                spec = ScheduleSpec(
                    kind=ScheduleKind.ONCE,
                    timezone=tz_name,
                    run_at=now + timedelta(minutes=max(0.0, mins)),
                )
            elif sched_kind is ScheduleKind.INTERVAL:
                mins = float(raw_val or "30")
                spec = ScheduleSpec(
                    kind=ScheduleKind.INTERVAL,
                    timezone=tz_name,
                    interval_seconds=max(10, int(mins * 60)),
                )
            else:
                spec = ScheduleSpec(
                    kind=ScheduleKind.DAILY,
                    timezone=tz_name,
                    time_of_day=raw_val or "09:00",
                )

            rec = await svc.schedule_task(
                title=title,
                task_kind=task_kind,
                schedule=spec,
                payload={"message": title},
                user_configured=True,
                now=now,
            )
            snap, tasks, notifs = await self._snapshot()
            return rec.title, snap, tasks, notifs

        def _apply(result: object) -> None:
            if isinstance(result, tuple) and len(result) == 4:
                self._view.set_snapshot(result[1], result[2], result[3])
                self._on_status(f"Scheduled proactive task: {result[0]}", 3000)

        return self._bridge.submit(_schedule, on_succeeded=_apply, on_failed=self._on_error)

    def manage_task(self, task_id: str, operation: str) -> AsyncTaskHandle:
        async def _manage(_emit: ProgressEmitter) -> tuple[str, object, object, object]:
            svc = self._bridge.application.proactive_service
            if operation == "pause_task":
                rec = await svc.pause_task(task_id)
            elif operation == "resume_task":
                rec = await svc.resume_task(task_id)
            elif operation == "approve_task":
                rec = await svc.approve_task(task_id)
            elif operation == "cancel_task":
                rec = await svc.cancel_task(task_id)
            else:
                raise ValueError(f"Unsupported proactive task operation: '{operation}'.")
            snap, tasks, notifs = await self._snapshot()
            return rec.status.value, snap, tasks, notifs

        def _apply(result: object) -> None:
            if isinstance(result, tuple) and len(result) == 4:
                self._view.set_snapshot(result[1], result[2], result[3])
                self._on_status(f"Task updated: {result[0]}", 3000)

        return self._bridge.submit(_manage, on_succeeded=_apply, on_failed=self._on_error)

    def update_notification(
        self,
        notification_id: str,
        operation: str,
        snooze_minutes: int = 15,
    ) -> AsyncTaskHandle:
        async def _update(_emit: ProgressEmitter) -> tuple[str, object, object, object]:
            from aura.proactive import NotificationStatus

            svc = self._bridge.application.proactive_service
            if operation == "snooze":
                rec = await svc.notifications.snooze(notification_id, minutes=snooze_minutes)
            else:
                status_map = {
                    "read": NotificationStatus.READ,
                    "acknowledge": NotificationStatus.ACKNOWLEDGED,
                    "dismiss": NotificationStatus.DISMISSED,
                }
                rec = await svc.notifications.mark_status(notification_id, status_map[operation])
            snap, tasks, notifs = await self._snapshot()
            return rec.status.value, snap, tasks, notifs

        def _apply(result: object) -> None:
            if isinstance(result, tuple) and len(result) == 4:
                self._view.set_snapshot(result[1], result[2], result[3])
                self._on_status(f"Notification marked {result[0]}", 3000)

        return self._bridge.submit(_update, on_succeeded=_apply, on_failed=self._on_error)
