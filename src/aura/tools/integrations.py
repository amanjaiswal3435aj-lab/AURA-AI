"""Least-privilege agent tools for Phase 13 external application integrations."""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel, Field

from aura.integrations.contracts import (
    IntegrationActionKind,
    IntegrationActionRequest,
    IntegrationProviderId,
)
from aura.integrations.service import ExternalIntegrationManager
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)


class IntegrationToolOutput(StrictToolModel):
    """Structured output returned by all Phase 13 external integration tools."""

    provider_id: str
    action: str
    operation_name: str
    allowed: bool
    status: str
    message: str
    data: dict[str, Any] = Field(default_factory=dict)


class SearchEmailInput(StrictToolModel):
    """Input for searching and summarizing email messages (READ only)."""

    provider: str = Field(default="gmail", pattern="^(gmail|microsoft_outlook)$")
    query: str = Field(default="in:inbox", min_length=1, max_length=256)


class DraftEmailInput(StrictToolModel):
    """Input for drafting an email reply without sending (DRAFT only)."""

    provider: str = Field(default="gmail", pattern="^(gmail|microsoft_outlook)$")
    thread_or_subject: str = Field(min_length=1, max_length=256)
    body_text: str = Field(min_length=1, max_length=1000)


class SendEmailInput(StrictToolModel):
    """Input for sending an explicitly approved email (SEND only)."""

    provider: str = Field(default="gmail", pattern="^(gmail|microsoft_outlook)$")
    recipient_or_draft_id: str = Field(min_length=1, max_length=256)
    body_text: str = Field(min_length=1, max_length=1000)
    approved: bool = False


class ReadCalendarInput(StrictToolModel):
    """Input for reading upcoming calendar events (READ only)."""

    provider: str = Field(
        default="google_calendar",
        pattern="^(google_calendar|microsoft_calendar)$",
    )
    calendar_id: str = Field(default="primary", min_length=1, max_length=128)


class CreateCalendarEventInput(StrictToolModel):
    """Input for creating an explicitly approved calendar event (CREATE only)."""

    provider: str = Field(
        default="google_calendar",
        pattern="^(google_calendar|microsoft_calendar)$",
    )
    calendar_id: str = Field(default="primary", min_length=1, max_length=128)
    summary: str = Field(min_length=1, max_length=300)
    approved: bool = False


class SearchContactsInput(StrictToolModel):
    """Input for searching Google Contacts (READ only)."""

    query: str = Field(min_length=1, max_length=200)


class SearchDriveFilesInput(StrictToolModel):
    """Input for listing/searching authorized Google Drive files (READ only)."""

    query: str = Field(default="trashed = false", min_length=1, max_length=256)


class CreateDriveFileInput(StrictToolModel):
    """Input for creating an explicitly approved Google Drive file (CREATE only)."""

    file_name: str = Field(min_length=1, max_length=256)
    approved: bool = False


class GitHubRepoStatusInput(StrictToolModel):
    """Input for reading GitHub repository status (READ only)."""

    repo: str = Field(min_length=3, max_length=200)


class CreateGitHubIssueInput(StrictToolModel):
    """Input for creating an explicitly approved GitHub issue (CREATE only)."""

    repo: str = Field(min_length=3, max_length=200)
    title: str = Field(min_length=1, max_length=300)
    approved: bool = False


class _IntegrationToolBase:
    """Shared structural implementation of Tool for external integration operations."""

    def __init__(
        self,
        manager: ExternalIntegrationManager,
        metadata: ToolMetadata,
        input_cls: type[BaseModel],
    ) -> None:
        self._manager = manager
        self._metadata = metadata
        self._input_cls = input_cls

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[BaseModel]:
        return self._input_cls

    @property
    def output_model(self) -> type[BaseModel]:
        return IntegrationToolOutput

    async def _run(
        self,
        *,
        provider_id: IntegrationProviderId,
        action: IntegrationActionKind,
        operation_name: str,
        target_resource: str = "",
        payload_summary: str = "",
        approved: bool = False,
    ) -> IntegrationToolOutput:
        req = IntegrationActionRequest(
            request_id=f"tool-{uuid.uuid4().hex[:12]}",
            provider_id=provider_id,
            action=action,
            operation_name=operation_name,
            target_resource=target_resource,
            payload_summary=payload_summary,
            approved=approved,
        )
        res = await self._manager.execute_action(req)
        return IntegrationToolOutput(
            provider_id=res.provider_id.value,
            action=res.action.value,
            operation_name=res.operation_name,
            allowed=res.allowed,
            status=res.status,
            message=res.message,
            data=dict(res.data),
        )


class IntegrationSearchEmailTool(_IntegrationToolBase):
    def __init__(self, manager: ExternalIntegrationManager) -> None:
        super().__init__(
            manager,
            ToolMetadata(
                name="integration_search_email",
                description="Search and summarize email via Gmail or Outlook (read-only).",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
                side_effects=False,
                idempotent=True,
                retryable=True,
            ),
            SearchEmailInput,
        )

    async def execute(self, params: SearchEmailInput) -> IntegrationToolOutput:
        return await self._run(
            provider_id=IntegrationProviderId(params.provider),
            action=IntegrationActionKind.READ,
            operation_name="search_email",
            target_resource=params.query,
        )


class IntegrationDraftEmailTool(_IntegrationToolBase):
    def __init__(self, manager: ExternalIntegrationManager) -> None:
        super().__init__(
            manager,
            ToolMetadata(
                name="integration_draft_email",
                description="Create an email draft via Gmail or Outlook without sending.",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
                side_effects=True,
                idempotent=False,
                retryable=False,
            ),
            DraftEmailInput,
        )

    async def execute(self, params: DraftEmailInput) -> IntegrationToolOutput:
        return await self._run(
            provider_id=IntegrationProviderId(params.provider),
            action=IntegrationActionKind.DRAFT,
            operation_name="draft_email",
            target_resource=params.thread_or_subject,
            payload_summary=params.body_text,
        )


class IntegrationSendEmailTool(_IntegrationToolBase):
    def __init__(self, manager: ExternalIntegrationManager) -> None:
        super().__init__(
            manager,
            ToolMetadata(
                name="integration_send_email",
                description="Send an explicitly approved email via Gmail or Outlook.",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
                side_effects=True,
                idempotent=False,
                retryable=False,
            ),
            SendEmailInput,
        )

    async def execute(self, params: SendEmailInput) -> IntegrationToolOutput:
        return await self._run(
            provider_id=IntegrationProviderId(params.provider),
            action=IntegrationActionKind.SEND,
            operation_name="send_email",
            target_resource=params.recipient_or_draft_id,
            payload_summary=params.body_text,
            approved=params.approved,
        )


class IntegrationReadCalendarTool(_IntegrationToolBase):
    def __init__(self, manager: ExternalIntegrationManager) -> None:
        super().__init__(
            manager,
            ToolMetadata(
                name="integration_read_calendar",
                description="Read calendar events via Google or Microsoft Calendar.",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
                side_effects=False,
                idempotent=True,
                retryable=True,
            ),
            ReadCalendarInput,
        )

    async def execute(self, params: ReadCalendarInput) -> IntegrationToolOutput:
        return await self._run(
            provider_id=IntegrationProviderId(params.provider),
            action=IntegrationActionKind.READ,
            operation_name="read_calendar",
            target_resource=params.calendar_id,
        )


class IntegrationCreateCalendarEventTool(_IntegrationToolBase):
    def __init__(self, manager: ExternalIntegrationManager) -> None:
        super().__init__(
            manager,
            ToolMetadata(
                name="integration_create_calendar_event",
                description="Create an approved event in Google or Microsoft Calendar.",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
                side_effects=True,
                idempotent=False,
                retryable=False,
            ),
            CreateCalendarEventInput,
        )

    async def execute(self, params: CreateCalendarEventInput) -> IntegrationToolOutput:
        return await self._run(
            provider_id=IntegrationProviderId(params.provider),
            action=IntegrationActionKind.CREATE,
            operation_name="create_calendar_event",
            target_resource=params.calendar_id,
            payload_summary=params.summary,
            approved=params.approved,
        )


class IntegrationSearchContactsTool(_IntegrationToolBase):
    def __init__(self, manager: ExternalIntegrationManager) -> None:
        super().__init__(
            manager,
            ToolMetadata(
                name="integration_search_contacts",
                description="Search contacts via connected Google Contacts (read-only).",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
                side_effects=False,
                idempotent=True,
                retryable=True,
            ),
            SearchContactsInput,
        )

    async def execute(self, params: SearchContactsInput) -> IntegrationToolOutput:
        return await self._run(
            provider_id=IntegrationProviderId.GOOGLE_CONTACTS,
            action=IntegrationActionKind.READ,
            operation_name="search_contacts",
            target_resource=params.query,
        )


class IntegrationSearchDriveFilesTool(_IntegrationToolBase):
    def __init__(self, manager: ExternalIntegrationManager) -> None:
        super().__init__(
            manager,
            ToolMetadata(
                name="integration_search_drive_files",
                description="List or search authorized Google Drive files (read-only).",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
                side_effects=False,
                idempotent=True,
                retryable=True,
            ),
            SearchDriveFilesInput,
        )

    async def execute(self, params: SearchDriveFilesInput) -> IntegrationToolOutput:
        return await self._run(
            provider_id=IntegrationProviderId.GOOGLE_DRIVE,
            action=IntegrationActionKind.READ,
            operation_name="search_drive_files",
            target_resource=params.query,
        )


class IntegrationCreateDriveFileTool(_IntegrationToolBase):
    def __init__(self, manager: ExternalIntegrationManager) -> None:
        super().__init__(
            manager,
            ToolMetadata(
                name="integration_create_drive_file",
                description="Create an approved file in authorized Google Drive scope.",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
                side_effects=True,
                idempotent=False,
                retryable=False,
            ),
            CreateDriveFileInput,
        )

    async def execute(self, params: CreateDriveFileInput) -> IntegrationToolOutput:
        return await self._run(
            provider_id=IntegrationProviderId.GOOGLE_DRIVE,
            action=IntegrationActionKind.CREATE,
            operation_name="create_drive_file",
            target_resource=params.file_name,
            approved=params.approved,
        )


class IntegrationGitHubRepoStatusTool(_IntegrationToolBase):
    def __init__(self, manager: ExternalIntegrationManager) -> None:
        super().__init__(
            manager,
            ToolMetadata(
                name="integration_github_repo_status",
                description="Read repository status via GitHub integration (read-only).",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
                side_effects=False,
                idempotent=True,
                retryable=True,
            ),
            GitHubRepoStatusInput,
        )

    async def execute(self, params: GitHubRepoStatusInput) -> IntegrationToolOutput:
        return await self._run(
            provider_id=IntegrationProviderId.GITHUB,
            action=IntegrationActionKind.READ,
            operation_name="github_repo_status",
            target_resource=params.repo,
        )


class IntegrationCreateGitHubIssueTool(_IntegrationToolBase):
    def __init__(self, manager: ExternalIntegrationManager) -> None:
        super().__init__(
            manager,
            ToolMetadata(
                name="integration_create_github_issue",
                description="Create an explicitly approved GitHub issue via official API.",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
                side_effects=True,
                idempotent=False,
                retryable=False,
            ),
            CreateGitHubIssueInput,
        )

    async def execute(self, params: CreateGitHubIssueInput) -> IntegrationToolOutput:
        return await self._run(
            provider_id=IntegrationProviderId.GITHUB,
            action=IntegrationActionKind.CREATE,
            operation_name="create_github_issue",
            target_resource=params.repo,
            payload_summary=params.title,
            approved=params.approved,
        )


def create_integration_tools(
    manager: ExternalIntegrationManager,
) -> tuple[_IntegrationToolBase, ...]:
    """Build all 10 separated read/draft/create/send Phase 13 integration tools."""
    return (
        IntegrationSearchEmailTool(manager),
        IntegrationDraftEmailTool(manager),
        IntegrationSendEmailTool(manager),
        IntegrationReadCalendarTool(manager),
        IntegrationCreateCalendarEventTool(manager),
        IntegrationSearchContactsTool(manager),
        IntegrationSearchDriveFilesTool(manager),
        IntegrationCreateDriveFileTool(manager),
        IntegrationGitHubRepoStatusTool(manager),
        IntegrationCreateGitHubIssueTool(manager),
    )
