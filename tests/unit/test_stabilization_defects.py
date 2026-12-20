"""Comprehensive regression tests for all 16 Phase 1-7 stabilization defects."""

import asyncio
import errno
import logging
import os
import threading
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import Field
from tests.unit.tool_registry_constants import EXPECTED_REGISTERED_TOOL_COUNT

from aura.agent import (
    AgentEngine,
    ApprovalDecision,
    ApprovalRequest,
    AuditRepository,
    PolicyConfig,
    PolicyDecisionKind,
    PolicyEngine,
    ToolExecutor,
)
from aura.agent.policy import SENSITIVE_LOCAL_DATA_TOOLS
from aura.ai import (
    AIProviderManager,
    ModelMetadata,
    ModelNotFoundError,
    ProviderCapabilities,
    ProviderUnavailableError,
)
from aura.core.application import Application
from aura.core.config import Settings
from aura.storage import DatabaseConfig, DatabaseManager
from aura.tools import (
    CopyPathInput,
    CopyPathTool,
    ExtractArchiveInput,
    ExtractArchiveTool,
    FunctionTool,
    MovePathInput,
    MovePathTool,
    OperationLifecycleState,
    StrictToolModel,
    ToolExecutionError,
    ToolExecutionStatus,
    ToolInvocationRequest,
    ToolMetadata,
    ToolRegistry,
    ToolRiskLevel,
    Win32DesktopBackend,
)
from aura.tools.path_security import (
    PathSecurityError,
    ReparseInspectionStatus,
    inspect_reparse_point,
    is_reparse_point_or_symlink,
    resolve_approved_path,
)
from aura.tools.windows_apps import (
    CloseApplicationInput,
    Win32ApplicationBackend,
)
from aura.ui.approval_bridge import DesktopApprovalBridge
from aura.ui.runner import run_desktop_app


class _EchoIn(StrictToolModel):
    value: str = Field(min_length=1)


class _EchoOut(StrictToolModel):
    reply: str = Field(min_length=1)


class _BoundApprover:
    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(
            request_id=request.request_id,
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
            approved=True,
            decided_by="defect_test",
        )


# ---------------------------------------------------------------------------
# Defect 1: Fail-open reparse-point inspection
# ---------------------------------------------------------------------------
def test_defect_1_reparse_inspection_fails_closed_on_access_denied_and_native_failure(
    tmp_path: Path,
) -> None:
    target = tmp_path / "guarded.txt"
    target.write_text("ok", encoding="utf-8")

    # Non-existent path -> NOT_FOUND (not treated as reparse or failure).
    missing = tmp_path / "does_not_exist.txt"
    assert inspect_reparse_point(missing) is ReparseInspectionStatus.NOT_FOUND
    assert is_reparse_point_or_symlink(missing, fail_closed=True) is False

    # PermissionError on os.lstat -> INSPECTION_FAILED -> fail-closed rejects path.
    with patch("os.lstat", side_effect=PermissionError("Access denied")):
        assert inspect_reparse_point(target) is ReparseInspectionStatus.INSPECTION_FAILED
        assert is_reparse_point_or_symlink(target, fail_closed=True) is True
        with pytest.raises(PathSecurityError, match="inspected|fail-closed"):
            resolve_approved_path(target, (tmp_path,), must_exist=True)

    # Native GetFileAttributesW failure (INVALID_FILE_ATTRIBUTES with non-not-found error).
    fake_k32 = MagicMock()
    fake_k32.GetFileAttributesW.return_value = 0xFFFFFFFF
    with (
        patch("aura.tools.path_security._KERNEL32", fake_k32),
        patch("ctypes.get_last_error", return_value=5),  # ERROR_ACCESS_DENIED
    ):
        assert inspect_reparse_point(target) is ReparseInspectionStatus.INSPECTION_FAILED
        assert is_reparse_point_or_symlink(target, fail_closed=True) is True


# ---------------------------------------------------------------------------
# Defect 2: ZIP rollback must preserve backup directory when restoration fails
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_defect_2_zip_rollback_preserves_backup_dir_on_incomplete_restoration(
    tmp_path: Path,
) -> None:
    dest_dir = tmp_path / "target"
    dest_dir.mkdir()
    orig_file = dest_dir / "a.txt"
    orig_file.write_text("ORIGINAL_A", encoding="utf-8")

    zip_path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("a.txt", "NEW_A")
        zf.writestr("b.txt", "NEW_B")

    tool = ExtractArchiveTool((tmp_path,))
    real_replace = os.replace
    restore_attempted = False

    def _failing_commit_and_restore(
        src: str | os.PathLike[str], dst: str | os.PathLike[str]
    ) -> None:
        nonlocal restore_attempted
        if str(dst).endswith("b.txt"):
            raise OSError("simulated mid-commit failure on b.txt")
        if ".aura_zip_rb_" in str(src) and str(dst).endswith("a.txt"):
            restore_attempted = True
            raise PermissionError("simulated lock during rollback restore")
        real_replace(src, dst)

    with patch("os.replace", side_effect=_failing_commit_and_restore):
        with pytest.raises(ToolExecutionError, match="Rollback incomplete|recovery"):
            await tool.execute(
                ExtractArchiveInput(
                    archive_path=str(zip_path),
                    extract_to=str(dest_dir),
                    overwrite=True,
                )
            )

    assert restore_attempted is True
    # Backup directory MUST still exist and contain the original copy of a.txt!
    rb_dirs = list(tmp_path.glob(".aura_zip_rb_*"))
    assert len(rb_dirs) == 1
    preserved_files = list(rb_dirs[0].iterdir())
    assert len(preserved_files) == 1
    assert preserved_files[0].read_text(encoding="utf-8") == "ORIGINAL_A"


# ---------------------------------------------------------------------------
# Defect 3: Directory copy into existing destination stages & rolls back cleanly
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_defect_3_directory_copy_into_existing_dest_rolls_back_on_commit_failure(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src_tree"
    dst = tmp_path / "dst_tree"
    src.mkdir()
    dst.mkdir()
    (src / "a.txt").write_text("NEW_A", encoding="utf-8")
    (src / "b.txt").write_text("NEW_B", encoding="utf-8")
    (dst / "a.txt").write_text("OLD_A", encoding="utf-8")

    tool = CopyPathTool((tmp_path,))
    real_replace = os.replace

    def _fail_on_b(s: str | os.PathLike[str], d: str | os.PathLike[str]) -> None:
        if str(d).endswith("b.txt"):
            raise OSError("simulated failure committing b.txt")
        real_replace(s, d)

    with patch("os.replace", side_effect=_fail_on_b):
        with pytest.raises(ToolExecutionError, match="simulated failure"):
            await tool.execute(
                CopyPathInput(source_path=str(src), destination_path=str(dst), overwrite=True)
            )

    # Original a.txt must be restored and b.txt must not exist.
    assert (dst / "a.txt").read_text(encoding="utf-8") == "OLD_A"
    assert not (dst / "b.txt").exists()


# ---------------------------------------------------------------------------
# Defect 4: Cross-volume move only falls back on EXDEV, not permission errors
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_defect_4_move_does_not_fallback_on_permission_error_and_handles_exdev(
    tmp_path: Path,
) -> None:
    src = tmp_path / "file.txt"
    dst = tmp_path / "moved.txt"
    src.write_text("payload", encoding="utf-8")
    tool = MovePathTool((tmp_path,))

    # 1. PermissionError (not EXDEV) must fail directly without copy/delete fallback.
    with patch("os.replace", side_effect=PermissionError(errno.EACCES, "denied")):
        with pytest.raises(ToolExecutionError, match="Move failed|denied"):
            await tool.execute(MovePathInput(source_path=str(src), destination_path=str(dst)))
    assert src.exists()
    assert not dst.exists()

    # 2. EXDEV triggers staged copy + verify + source unlink.
    real_replace = os.replace
    first_call = True

    def _exdev_once(s: str | os.PathLike[str], d: str | os.PathLike[str]) -> None:
        nonlocal first_call
        if first_call and str(s) == str(src):
            first_call = False
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_replace(s, d)

    with patch("os.replace", side_effect=_exdev_once):
        out = await tool.execute(MovePathInput(source_path=str(src), destination_path=str(dst)))
    assert out.destination_path == str(dst)
    assert not src.exists()
    assert dst.read_text(encoding="utf-8") == "payload"


# ---------------------------------------------------------------------------
# Defects 5, 6, 7: Detached worker output validation, shutdown coordination & cancel race
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_defects_5_6_7_detached_worker_validates_output_handles_cancel_race_and_shutdown(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "defects_567.db"))
    await db.start()
    audit_repo = AuditRepository(db)

    worker_started = threading.Event()
    release_worker = threading.Event()

    def _bad_worker() -> str:
        worker_started.set()
        release_worker.wait(timeout=2.0)
        return "not-a-valid-model"

    async def bad_output_tool(_params: _EchoIn) -> _EchoOut:
        return await asyncio.to_thread(_bad_worker)  # type: ignore[return-value]

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="bad_detached_write",
                description="Detached write returning invalid output model.",
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
                timeout_seconds=0.05,
            ),
            input_model=_EchoIn,
            output_model=_EchoOut,
            handler=bad_output_tool,
        )
    )
    executor = ToolExecutor(registry, PolicyEngine(), audit_repository=audit_repo)
    engine = AgentEngine(executor=executor)

    try:
        req = ToolInvocationRequest(tool_name="bad_detached_write", arguments={"value": "x"})
        res = await executor.execute(req, approval_handler=_BoundApprover())
        assert res.status is ToolExecutionStatus.OUTCOME_UNKNOWN

        # Release worker; Defect 5 requires output validation -> FAILED (not SUCCEEDED!).
        release_worker.set()
        await engine.stop()  # Defect 6: AgentEngine.stop() drains reconciliations before DB stop!

        snap = executor.get_operation_snapshot(req.invocation_id)
        assert snap is not None
        assert snap.reconciled is True
        assert snap.lifecycle_state is OperationLifecycleState.FAILED

        records = await audit_repo.list_records(tool_name="bad_detached_write")
        assert len(records) == 1
        assert records[0].execution_status is ToolExecutionStatus.FAILED

        # After shutdown begins, executor refuses new invocations cleanly.
        rejected = await executor.execute(
            ToolInvocationRequest(tool_name="bad_detached_write", arguments={"value": "y"}),
            approval_handler=_BoundApprover(),
        )
        assert rejected.status is ToolExecutionStatus.DENIED
        assert "shutting down" in (rejected.error or "").lower()
    finally:
        release_worker.set()
        await db.stop()


# ---------------------------------------------------------------------------
# Defects 8, 9, 10: Audit update verification, fail-closed missing audit, mandatory binding
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_defects_8_9_10_audit_missing_row_missing_repo_and_mandatory_approval_binding(
    tmp_path: Path,
) -> None:
    runs = 0

    async def write_fn(params: _EchoIn) -> _EchoOut:
        nonlocal runs
        runs += 1
        return _EchoOut(reply=params.value)

    async def read_fn(params: _EchoIn) -> _EchoOut:
        return _EchoOut(reply=params.value)

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="write_op",
                description="Protected write tool.",
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
            ),
            input_model=_EchoIn,
            output_model=_EchoOut,
            handler=write_fn,
        )
    )
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="read_op",
                description="Read-only tool.",
                risk_level=ToolRiskLevel.READ_ONLY,
                side_effects=False,
            ),
            input_model=_EchoIn,
            output_model=_EchoOut,
            handler=read_fn,
        )
    )

    # Defect 9: Default ToolExecutor without audit_repository DENIES protected write_op,
    # and reports audit_persisted=False (never True!) for read_op.
    no_audit_exec = ToolExecutor(registry, PolicyEngine())
    denied_write = await no_audit_exec.execute(
        ToolInvocationRequest(tool_name="write_op", arguments={"value": "a"}),
        approval_handler=_BoundApprover(),
    )
    assert denied_write.status is ToolExecutionStatus.DENIED
    assert denied_write.audit_persisted is False
    assert runs == 0

    ok_read = await no_audit_exec.execute(
        ToolInvocationRequest(tool_name="read_op", arguments={"value": "b"})
    )
    assert ok_read.status is ToolExecutionStatus.SUCCEEDED
    assert ok_read.audit_persisted is False

    # Defect 8: update_outcome returning None (missing audit row) marks audit_persisted=False.
    class _MissingRowAudit:
        async def record(self, **kwargs):
            class _Stub:
                audit_id = uuid4()

            return _Stub()

        async def update_outcome(self, *args, **kwargs):
            return None

    missing_row_exec = ToolExecutor(
        registry,
        PolicyEngine(),
        audit_repository=_MissingRowAudit(),  # type: ignore[arg-type]
    )
    res_missing = await missing_row_exec.execute(
        ToolInvocationRequest(tool_name="write_op", arguments={"value": "c"}),
        approval_handler=_BoundApprover(),
    )
    assert res_missing.status is ToolExecutionStatus.SUCCEEDED
    assert res_missing.audit_persisted is False
    assert "not found" in (res_missing.audit_warning or "").lower()

    # Defect 10: Approved decision missing invocation_id or arguments_digest MUST be rejected.
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "defect_10.db"))
    await db.start()
    try:
        exec_bound = ToolExecutor(registry, PolicyEngine(), audit_repository=AuditRepository(db))

        class _UnboundApprover:
            async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
                return ApprovalDecision(
                    request_id=request.request_id,
                    approved=True,
                    decided_by="unbound",
                )

        prev_runs = runs
        rejected_unbound = await exec_bound.execute(
            ToolInvocationRequest(tool_name="write_op", arguments={"value": "d"}),
            approval_handler=_UnboundApprover(),
        )
        assert rejected_unbound.status is ToolExecutionStatus.APPROVAL_REQUIRED
        assert runs == prev_runs

        # DesktopApprovalBridge automatically binds invocation_id & arguments_digest on resolve().
        bridge = DesktopApprovalBridge(timeout_seconds=2.0)

        def _auto_approve(req: object) -> None:
            assert isinstance(req, ApprovalRequest)
            bridge.resolve(req.request_id, approved=True, decided_by="ui_user")

        bridge.approval_requested.connect(_auto_approve)
        ok_ui = await exec_bound.execute(
            ToolInvocationRequest(tool_name="write_op", arguments={"value": "e"}),
            approval_handler=bridge,
        )
        assert ok_ui.status is ToolExecutionStatus.SUCCEEDED
        assert runs == prev_runs + 1
    finally:
        await db.stop()


# ---------------------------------------------------------------------------
# Defects 11, 12, 13: Force-close create_time, SendMessageTimeoutW, sensitive telemetry
# ---------------------------------------------------------------------------
def test_defects_11_12_13_force_close_binding_timeout_message_and_sensitive_tools() -> None:
    # Defect 13: All 9 sensitive local data & telemetry tools are classified consistently.
    expected_sensitive = {
        "read_clipboard",
        "capture_screenshot",
        "get_system_info",
        "get_resource_usage",
        "get_disk_usage",
        "get_battery_status",
        "get_network_status",
        "list_running_processes",
        "list_windows",
    }
    assert expected_sensitive.issubset(SENSITIVE_LOCAL_DATA_TOOLS)

    # Defect 11: PolicyEngine denies force=True without both pid AND create_time.
    policy = PolicyEngine(PolicyConfig(allowed_applications=frozenset({"notepad.exe"})))
    meta = ToolMetadata(
        name="close_application",
        description="Close allowlisted application.",
        category="system",
        risk_level=ToolRiskLevel.SYSTEM_ACTION,
        side_effects=True,
    )
    deny_no_ct = policy.evaluate(
        meta,
        {"app_name": "notepad.exe", "force": True, "pid": 1234},
    )
    assert deny_no_ct.decision is PolicyDecisionKind.DENY
    assert "create_time" in deny_no_ct.reason

    allow_bound = policy.evaluate(
        meta,
        {"app_name": "notepad.exe", "force": True, "pid": 1234, "create_time": 1700000000.0},
    )
    assert allow_bound.decision is PolicyDecisionKind.REQUIRE_APPROVAL

    # Defect 12: SendMessageTimeoutW timeout raises ToolExecutionError (never blocks forever).
    backend = Win32ApplicationBackend()
    fake_user32 = MagicMock()
    fake_user32.SendMessageTimeoutW.return_value = 0
    with patch("ctypes.get_last_error", return_value=1460):
        with pytest.raises(ToolExecutionError, match="timed out|unresponsive"):
            backend._send_message_bounded(fake_user32, 12345, 0x000C, 0, 0)

    # Confirm CloseApplicationInput accepts create_time cleanly.
    inp = CloseApplicationInput(
        app_name="notepad.exe",
        force=True,
        pid=1234,
        create_time=1700000000.0,
    )
    assert inp.create_time == 1700000000.0


# ---------------------------------------------------------------------------
# Defect 14: Stale AI model reconciliation on successful discovery
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_defect_14_discover_models_marks_removed_models_unavailable_and_blocks_use() -> None:
    caps = ProviderCapabilities(text_generation=True, streaming=True, model_listing=True)

    class _DynamicProvider:
        def __init__(self) -> None:
            self.live_models = [
                ModelMetadata(provider_id="ollama", model_id="m1", capabilities=caps),
                ModelMetadata(provider_id="ollama", model_id="m2", capabilities=caps),
            ]
            self.fail_next = False

        @property
        def provider_id(self) -> str:
            return "ollama"

        @property
        def capabilities(self) -> ProviderCapabilities:
            return caps

        async def initialize(self) -> None:
            return None

        async def list_models(self) -> tuple[ModelMetadata, ...]:
            if self.fail_next:
                raise ProviderUnavailableError("offline")
            return tuple(self.live_models)

        async def generate(self, request):
            raise NotImplementedError

        async def stream(self, request):
            raise NotImplementedError
            yield  # pragma: no cover

        async def generate_structured(self, request):
            raise NotImplementedError

        async def unload(self, model_id=None) -> None:
            return None

        async def close(self) -> None:
            return None

    provider = _DynamicProvider()
    manager = AIProviderManager()
    manager.register_provider(provider)

    await manager.discover_models(register=True)
    manager.set_default_model("ollama", "m2")
    manager.select_model("ollama", "m2")
    assert len(manager.list_models("ollama")) == 2

    # Remove m2 from provider and rediscover -> m2 marked unavailable, default preserved,
    # selecting m2 now fails with ModelNotFoundError.
    provider.live_models = [
        ModelMetadata(provider_id="ollama", model_id="m1", capabilities=caps),
    ]
    report = await manager.discover_models(register=True)
    assert [m.model_id for m in report.models] == ["m1"]
    assert manager.is_model_available("ollama", "m2") is False
    assert manager.default_model is not None and manager.default_model.model_id == "m2"
    with pytest.raises(ModelNotFoundError):
        manager.select_model("ollama", "m2")

    # Failed discovery must NOT erase m1!
    provider.fail_next = True
    failed_report = await manager.discover_models(register=True)
    assert failed_report.has_failures is True
    assert manager.is_model_available("ollama", "m1") is True


# ---------------------------------------------------------------------------
# Defect 15: Desktop runner checks bridge.stop() return value
# ---------------------------------------------------------------------------
def test_defect_15_runner_returns_nonzero_when_bridge_stop_incomplete(tmp_path: Path) -> None:
    from aura.ui.bridge import AsyncBackendBridge

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    real_stop = AsyncBackendBridge.stop
    started_bridges: list[AsyncBackendBridge] = []

    def _simulate_incomplete_stop(
        bridge_self: AsyncBackendBridge,
        *args: object,
        **kwargs: object,
    ) -> bool:
        started_bridges.append(bridge_self)
        return False

    try:
        with patch(
            "aura.ui.runner.AsyncBackendBridge.stop",
            autospec=True,
            side_effect=_simulate_incomplete_stop,
        ) as mock_stop:
            code = run_desktop_app(
                settings=settings,
                logger=logging.getLogger("test.aura.defect15"),
                enable_tray=False,
                auto_close_ms=30,
            )
        assert mock_stop.called
        assert code == 1
    finally:
        for bridge in started_bridges:
            assert real_stop(bridge, timeout_seconds=5.0) is True


# ---------------------------------------------------------------------------
# Defect 16: Clipboard write allocates & populates memory BEFORE emptying clipboard
# ---------------------------------------------------------------------------
def test_defect_16_clipboard_write_preserves_existing_clipboard_when_alloc_fails() -> None:
    backend = Win32DesktopBackend()
    fake_user32 = MagicMock()
    fake_kernel32 = MagicMock()
    fake_gdi32 = MagicMock()
    fake_kernel32.GlobalAlloc.return_value = 0  # Allocation failure

    with patch.object(backend, "_apis", return_value=(fake_user32, fake_kernel32, fake_gdi32)):
        with pytest.raises(ToolExecutionError, match="allocate"):
            backend.write_clipboard("new text")

    # EmptyClipboard and OpenClipboard must NEVER have been called when GlobalAlloc failed!
    fake_user32.OpenClipboard.assert_not_called()
    fake_user32.EmptyClipboard.assert_not_called()


# ---------------------------------------------------------------------------
# Coordinated Application lifecycle smoke check (all 15 services & 30 tools)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_application_wires_all_services_and_drains_cleanly(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.defect_app"))
    await app.start()
    try:
        assert len(app.tool_registry.list_metadata()) == EXPECTED_REGISTERED_TOOL_COUNT
        assert app.tool_executor.is_shutting_down is False
    finally:
        await app.shutdown()
    assert app.tool_executor.is_shutting_down is True
