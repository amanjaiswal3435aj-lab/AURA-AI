"""Section 6 BaseTool wrappers for Deep Research, Persistent Workflows, and Page Watcher."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from aura.browser.contracts import (
    UNTRUSTED_WEB_NOTICE,
    BrowserConfig,
    BrowserError,
)
from aura.browser.deep_research import (
    DeepResearchReport,
    DeepWebResearchEngine,
)
from aura.browser.page_watcher import (
    WatchKind,
    WebPageWatcherService,
)
from aura.browser.persistent_workflows import (
    FormFieldSpec,
    PersistentBrowserWorkflowEngine,
    PersistentProfileStore,
)
from aura.browser.report_exporter import (
    ExportFormat,
    export_research_report,
)
from aura.tools.base import BaseTool
from aura.tools.contracts import StrictToolModel, ToolCategory, ToolMetadata, ToolRiskLevel
from aura.tools.exceptions import ToolExecutionError


class DeepWebResearchInput(StrictToolModel):
    """Input schema for browser.deep_research."""

    topic: str = Field(min_length=2, max_length=400)
    queries: list[str] = Field(default_factory=list, max_length=6)
    seed_urls: list[str] = Field(default_factory=list, max_length=10)
    max_queries: int = Field(default=3, ge=1, le=6)
    max_sources: int = Field(default=5, ge=1, le=12)
    max_claims: int = Field(default=10, ge=1, le=20)


class DeepWebResearchOutput(StrictToolModel):
    """Output schema for browser.deep_research."""

    topic: str
    queries_executed: list[str]
    executive_summary: str
    key_findings: list[str]
    verified_claims: list[dict[str, Any]]
    citations: list[dict[str, Any]]
    verified: bool
    checked_sources: int
    valid_citations: int
    skipped_urls: list[str]
    report_payload: dict[str, Any]
    untrusted_notice: str = UNTRUSTED_WEB_NOTICE


class DeepWebResearchTool(BaseTool[DeepWebResearchInput, DeepWebResearchOutput]):
    """Run multi-query parallel web research with cross-source fact verification."""

    def __init__(self, engine: DeepWebResearchEngine) -> None:
        self._engine = engine
        self._metadata = ToolMetadata(
            name="browser.deep_research",
            description=(
                "Execute multi-query parallel web research across allowlisted domains with "
                "cross-source claim verification and auditable citations."
            ),
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
            side_effects=True,
            max_output_chars=32000,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[DeepWebResearchInput]:
        return DeepWebResearchInput

    @property
    def output_model(self) -> type[DeepWebResearchOutput]:
        return DeepWebResearchOutput

    async def execute(self, params: DeepWebResearchInput) -> DeepWebResearchOutput:
        try:
            report = await self._engine.research(
                params.topic,
                queries=params.queries,
                seed_urls=params.seed_urls,
                max_queries=params.max_queries,
                max_sources=params.max_sources,
                max_claims=params.max_claims,
            )
        except (BrowserError, ValueError) as exc:
            raise ToolExecutionError(str(exc)) from exc

        return DeepWebResearchOutput(
            topic=report.topic,
            queries_executed=list(report.queries_executed),
            executive_summary=report.executive_summary,
            key_findings=list(report.key_findings),
            verified_claims=[c.model_dump(mode="json") for c in report.verified_claims],
            citations=[c.model_dump(mode="json") for c in report.citations],
            verified=report.verification.verified,
            checked_sources=report.verification.checked_sources,
            valid_citations=report.verification.valid_citations,
            skipped_urls=list(report.skipped_urls),
            report_payload=report.model_dump(mode="json"),
        )


class ExportResearchReportInput(StrictToolModel):
    """Input schema for browser.export_research_report."""

    output_path: str = Field(min_length=1, max_length=500)
    export_format: ExportFormat | None = None
    report_payload: dict[str, Any] | None = None
    topic: str | None = Field(default=None, max_length=400)
    seed_urls: list[str] = Field(default_factory=list, max_length=10)
    max_queries: int = Field(default=2, ge=1, le=6)
    max_sources: int = Field(default=4, ge=1, le=10)


class ExportResearchReportOutput(StrictToolModel):
    """Output schema for browser.export_research_report."""

    format: Literal["markdown", "docx", "pdf"]
    output_path: str
    size_bytes: int
    sha256: str
    citation_count: int


class ExportResearchReportTool(BaseTool[ExportResearchReportInput, ExportResearchReportOutput]):
    """Export a cited DeepResearchReport to Markdown, DOCX, or PDF inside approved folders."""

    def __init__(
        self,
        engine: DeepWebResearchEngine,
        *,
        allowed_roots: Sequence[str | Path],
    ) -> None:
        self._engine = engine
        self._allowed_roots = tuple(Path(r) for r in allowed_roots)
        self._metadata = ToolMetadata(
            name="browser.export_research_report",
            description=(
                "Export a structured, cited research report to Markdown, DOCX, or PDF "
                "inside configured approved directories."
            ),
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            max_output_chars=8000,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ExportResearchReportInput]:
        return ExportResearchReportInput

    @property
    def output_model(self) -> type[ExportResearchReportOutput]:
        return ExportResearchReportOutput

    async def execute(
        self,
        params: ExportResearchReportInput,
    ) -> ExportResearchReportOutput:
        try:
            if params.report_payload is not None:
                report = DeepResearchReport.model_validate(params.report_payload)
            elif params.topic and params.topic.strip():
                report = await self._engine.research(
                    params.topic,
                    seed_urls=params.seed_urls,
                    max_queries=params.max_queries,
                    max_sources=params.max_sources,
                )
            else:
                raise ToolExecutionError(
                    "Provide either report_payload or a non-empty topic to export."
                )

            exported = export_research_report(
                report,
                params.output_path,
                params.export_format,
                allowed_roots=self._allowed_roots,
            )
        except ToolExecutionError:
            raise
        except (BrowserError, ValueError) as exc:
            raise ToolExecutionError(str(exc)) from exc

        return ExportResearchReportOutput(
            format=exported.format,
            output_path=exported.output_path,
            size_bytes=exported.size_bytes,
            sha256=exported.sha256,
            citation_count=exported.citation_count,
        )


class PersistentProfileManageInput(StrictToolModel):
    """Input schema for browser.persistent_profile_manage."""

    operation: Literal["create", "approve", "revoke", "list", "delete"]
    profile_name: str | None = Field(default=None, max_length=48)
    approved_domains: list[str] = Field(default_factory=list, max_length=20)
    description: str = Field(default="", max_length=240)
    mark_approved: bool = False


class PersistentProfileManageOutput(StrictToolModel):
    """Output schema for browser.persistent_profile_manage."""

    operation: str
    profiles: list[dict[str, Any]] = Field(default_factory=list)
    deleted: bool = False


class PersistentProfileManageTool(
    BaseTool[PersistentProfileManageInput, PersistentProfileManageOutput]
):
    """Manage isolated, user-approved Playwright persistent browser profiles."""

    def __init__(self, store: PersistentProfileStore) -> None:
        self._store = store
        self._metadata = ToolMetadata(
            name="browser.persistent_profile_manage",
            description=(
                "Create, approve, revoke, list, or delete isolated persistent browser "
                "profiles stored inside AURA's workspace."
            ),
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            max_output_chars=12000,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[PersistentProfileManageInput]:
        return PersistentProfileManageInput

    @property
    def output_model(self) -> type[PersistentProfileManageOutput]:
        return PersistentProfileManageOutput

    async def execute(
        self,
        params: PersistentProfileManageInput,
    ) -> PersistentProfileManageOutput:
        try:
            op = params.operation
            if op == "list":
                items = [p.model_dump(mode="json") for p in self._store.list_profiles()]
                return PersistentProfileManageOutput(operation=op, profiles=items)

            if not params.profile_name:
                raise ToolExecutionError(f"profile_name is required for operation '{op}'.")

            if op == "create":
                rec = self._store.create_profile(
                    params.profile_name,
                    approved_domains=params.approved_domains,
                    description=params.description,
                    approved=params.mark_approved,
                )
                return PersistentProfileManageOutput(
                    operation=op,
                    profiles=[rec.model_dump(mode="json")],
                )
            if op == "approve":
                domains = params.approved_domains if params.approved_domains else None
                rec = self._store.approve_profile(
                    params.profile_name,
                    approved_domains=domains,
                )
                return PersistentProfileManageOutput(
                    operation=op,
                    profiles=[rec.model_dump(mode="json")],
                )
            if op == "revoke":
                rec = self._store.revoke_profile(params.profile_name)
                return PersistentProfileManageOutput(
                    operation=op,
                    profiles=[rec.model_dump(mode="json")],
                )
            deleted = self._store.delete_profile(params.profile_name)
            return PersistentProfileManageOutput(operation=op, deleted=deleted)
        except ToolExecutionError:
            raise
        except (BrowserError, ValueError) as exc:
            raise ToolExecutionError(str(exc)) from exc


class Section6FormFieldInput(StrictToolModel):
    """Strict input entry for one non-sensitive form field in a persistent workflow."""

    selector: str = Field(min_length=1, max_length=200)
    value: str = Field(max_length=4000)
    field_name: str = Field(default="", max_length=120)
    redact_in_preview: bool = False


class PersistentBrowserWorkflowInput(StrictToolModel):
    """Input schema for browser.persistent_workflow."""

    workflow: Literal["form_fill", "track_status", "price_monitor", "dashboard_export"]
    profile_name: str = Field(min_length=1, max_length=48)
    url: str = Field(min_length=8, max_length=1000)
    fields: list[Section6FormFieldInput] = Field(default_factory=list, max_length=30)
    submit_selector: str | None = Field(default=None, max_length=200)
    dry_run: bool = True
    tracking_kind: Literal["package", "flight"] = "package"
    tracking_id: str | None = Field(default=None, max_length=120)
    status_selector: str | None = Field(default=None, max_length=200)
    eta_selector: str | None = Field(default=None, max_length=200)
    location_selector: str | None = Field(default=None, max_length=200)
    item_id: str | None = Field(default=None, max_length=120)
    item_name: str | None = Field(default=None, max_length=200)
    price_selector: str | None = Field(default=None, max_length=200)
    target_price: float | None = Field(default=None, ge=0.0)
    currency: str | None = Field(default=None, max_length=12)
    output_path: str | None = Field(default=None, max_length=500)
    export_format: Literal["csv", "json", "markdown", "screenshot", "pdf"] = "csv"
    table_selector: str | None = Field(default=None, max_length=200)
    wait_selector: str | None = Field(default=None, max_length=200)


class PersistentBrowserWorkflowOutput(StrictToolModel):
    """Output schema for browser.persistent_workflow."""

    workflow: str
    profile_name: str
    url: str
    result: dict[str, Any]


class PersistentBrowserWorkflowTool(
    BaseTool[PersistentBrowserWorkflowInput, PersistentBrowserWorkflowOutput]
):
    """Run authenticated form, tracking, price, and export workflows in an approved profile."""

    def __init__(self, engine: PersistentBrowserWorkflowEngine) -> None:
        self._engine = engine
        self._metadata = ToolMetadata(
            name="browser.persistent_workflow",
            description=(
                "Execute authenticated form-filling, package/flight tracking, price-drop "
                "monitoring, or dashboard exports inside an isolated approved profile."
            ),
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
            side_effects=True,
            max_output_chars=24000,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[PersistentBrowserWorkflowInput]:
        return PersistentBrowserWorkflowInput

    @property
    def output_model(self) -> type[PersistentBrowserWorkflowOutput]:
        return PersistentBrowserWorkflowOutput

    async def execute(
        self,
        params: PersistentBrowserWorkflowInput,
    ) -> PersistentBrowserWorkflowOutput:
        try:
            wf = params.workflow
            if wf == "form_fill":
                specs = [
                    FormFieldSpec(
                        selector=f.selector,
                        value=f.value,
                        field_name=f.field_name,
                        redact_in_preview=f.redact_in_preview,
                    )
                    for f in params.fields
                ]
                res = await self._engine.run_form_workflow(
                    params.profile_name,
                    params.url,
                    specs,
                    submit_selector=params.submit_selector,
                    dry_run=params.dry_run,
                )
            elif wf == "track_status":
                if not params.tracking_id:
                    raise ToolExecutionError("tracking_id is required for track_status.")
                res = await self._engine.track_shipment_or_flight(
                    params.profile_name,
                    kind=params.tracking_kind,
                    tracking_id=params.tracking_id,
                    url=params.url,
                    status_selector=params.status_selector,
                    eta_selector=params.eta_selector,
                    location_selector=params.location_selector,
                )
            elif wf == "price_monitor":
                if not params.item_id:
                    raise ToolExecutionError("item_id is required for price_monitor.")
                res = await self._engine.check_price_drop(
                    params.profile_name,
                    item_id=params.item_id,
                    item_name=params.item_name or params.item_id,
                    url=params.url,
                    price_selector=params.price_selector,
                    target_price=params.target_price,
                    currency=params.currency,
                )
            else:
                if not params.output_path:
                    raise ToolExecutionError("output_path is required for dashboard_export.")
                res = await self._engine.export_dashboard(
                    params.profile_name,
                    url=params.url,
                    output_path=params.output_path,
                    export_format=params.export_format,
                    table_selector=params.table_selector,
                    wait_selector=params.wait_selector,
                )
        except ToolExecutionError:
            raise
        except (BrowserError, ValueError) as exc:
            raise ToolExecutionError(str(exc)) from exc

        return PersistentBrowserWorkflowOutput(
            workflow=params.workflow,
            profile_name=params.profile_name,
            url=params.url,
            result=res.model_dump(mode="json"),
        )


class WebPageWatcherInput(StrictToolModel):
    """Input schema for browser.web_page_watcher."""

    operation: Literal[
        "add_watch",
        "list_watches",
        "check_watch",
        "check_due",
        "history",
        "set_enabled",
        "remove_watch",
    ]
    watch_id: str | None = Field(default=None, max_length=64)
    name: str | None = Field(default=None, max_length=160)
    url: str | None = Field(default=None, max_length=1000)
    kind: WatchKind = WatchKind.AUTO
    check_interval_seconds: float = Field(default=300.0, ge=5.0, le=604800.0)
    alert_cooldown_seconds: float = Field(default=900.0, ge=0.0, le=604800.0)
    selector: str | None = Field(default=None, max_length=200)
    ignore_patterns: list[str] = Field(default_factory=list, max_length=12)
    enabled: bool = True
    force_alert: bool = False
    force_all: bool = False
    limit: int = Field(default=10, ge=1, le=50)


class WebPageWatcherOutput(StrictToolModel):
    """Output schema for browser.web_page_watcher."""

    operation: str
    watches: list[dict[str, Any]] = Field(default_factory=list)
    check_results: list[dict[str, Any]] = Field(default_factory=list)
    snapshots: list[dict[str, Any]] = Field(default_factory=list)
    removed: bool = False


class WebPageWatcherTool(BaseTool[WebPageWatcherInput, WebPageWatcherOutput]):
    """Monitor webpages and RSS/Atom feeds and summarize only substantive changes."""

    def __init__(self, service: WebPageWatcherService) -> None:
        self._service = service
        self._metadata = ToolMetadata(
            name="browser.web_page_watcher",
            description=(
                "Register, inspect, and poll webpage or RSS/Atom watches in SQLite, "
                "summarizing only substantive changes with cooldown alert throttling."
            ),
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
            side_effects=True,
            max_output_chars=24000,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[WebPageWatcherInput]:
        return WebPageWatcherInput

    @property
    def output_model(self) -> type[WebPageWatcherOutput]:
        return WebPageWatcherOutput

    async def execute(self, params: WebPageWatcherInput) -> WebPageWatcherOutput:
        try:
            op = params.operation
            if op == "list_watches":
                items = [w.model_dump(mode="json") for w in self._service.list_watches()]
                return WebPageWatcherOutput(operation=op, watches=items)

            if op == "add_watch":
                if not params.name or not params.url:
                    raise ToolExecutionError("name and url are required for add_watch.")
                created = self._service.add_watch(
                    name=params.name,
                    url=params.url,
                    kind=params.kind,
                    check_interval_seconds=params.check_interval_seconds,
                    alert_cooldown_seconds=params.alert_cooldown_seconds,
                    selector=params.selector,
                    ignore_patterns=params.ignore_patterns,
                    watch_id=params.watch_id,
                )
                return WebPageWatcherOutput(
                    operation=op,
                    watches=[created.model_dump(mode="json")],
                )

            if op == "check_due":
                results = await self._service.check_due_watches(force_all=params.force_all)
                return WebPageWatcherOutput(
                    operation=op,
                    check_results=[r.model_dump(mode="json") for r in results],
                )

            if not params.watch_id:
                raise ToolExecutionError(f"watch_id is required for operation '{op}'.")

            if op == "check_watch":
                res = await self._service.check_watch(
                    params.watch_id,
                    force_alert=params.force_alert,
                )
                return WebPageWatcherOutput(
                    operation=op,
                    check_results=[res.model_dump(mode="json")],
                )
            if op == "history":
                snaps = self._service.get_snapshot_history(
                    params.watch_id,
                    limit=params.limit,
                )
                return WebPageWatcherOutput(
                    operation=op,
                    snapshots=[s.model_dump(mode="json") for s in snaps],
                )
            if op == "set_enabled":
                updated = self._service.set_watch_enabled(params.watch_id, params.enabled)
                return WebPageWatcherOutput(
                    operation=op,
                    watches=[updated.model_dump(mode="json")],
                )
            removed = self._service.remove_watch(params.watch_id)
            return WebPageWatcherOutput(operation=op, removed=removed)
        except ToolExecutionError:
            raise
        except (BrowserError, KeyError, ValueError) as exc:
            raise ToolExecutionError(str(exc)) from exc


def create_section6_browser_tools(
    config: BrowserConfig,
    *,
    approved_directories: Sequence[str | Path] = (),
    profiles_root: str | Path | None = None,
    watcher_db_path: str | Path | None = None,
    research_engine: DeepWebResearchEngine | None = None,
    workflow_engine: PersistentBrowserWorkflowEngine | None = None,
    watcher_service: WebPageWatcherService | None = None,
) -> tuple[BaseTool[StrictToolModel, StrictToolModel], ...]:
    """Instantiate all five Section 6 Web Research & Browser Automation tools."""
    roots = tuple(Path(d) for d in approved_directories)
    base_dir = roots[0] if roots else Path.cwd()

    r_engine = research_engine or DeepWebResearchEngine(config)
    if workflow_engine is not None:
        w_engine = workflow_engine
    else:
        p_root = Path(profiles_root) if profiles_root is not None else base_dir / "browser_profiles"
        store = PersistentProfileStore(p_root)
        w_engine = PersistentBrowserWorkflowEngine(
            config,
            store,
            allowed_export_roots=roots,
        )
    if watcher_service is not None:
        watch_svc = watcher_service
    else:
        db_file = (
            Path(watcher_db_path) if watcher_db_path is not None else base_dir / "web_watchers.db"
        )
        watch_svc = WebPageWatcherService(config, db_file)

    return (
        DeepWebResearchTool(r_engine),
        ExportResearchReportTool(r_engine, allowed_roots=roots),
        PersistentProfileManageTool(w_engine.profile_store),
        PersistentBrowserWorkflowTool(w_engine),
        WebPageWatcherTool(watch_svc),
    )
