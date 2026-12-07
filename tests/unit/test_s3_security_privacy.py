"""Security and privacy regression tests for S3 boundaries."""

from pathlib import Path

import pytest

from aura.agent import (
    AgentEngine,
    AgentEngineConfig,
    ApprovalDecision,
    ApprovalRequest,
    ExecutionPlan,
    PlanStep,
    PlanStepKind,
    PolicyConfig,
    PolicyEngine,
    ToolExecutor,
)
from aura.agent.audit import redact_sensitive_text, redact_sensitive_values
from aura.agent.planner import TaskInterpreter
from aura.agent.policy import SENSITIVE_LOCAL_DATA_TOOLS
from aura.ai.capabilities import ModelMetadata, ProviderCapabilities
from aura.ai.contracts import (
    GenerationRequest,
    GenerationResponse,
    StructuredGenerationRequest,
    StructuredGenerationResponse,
)
from aura.ai.manager import AIProviderManager
from aura.core.config import Settings
from aura.tools import (
    ToolExecutionStatus,
    ToolInvocationRequest,
    ToolRegistry,
    create_desktop_ops_tools,
    create_system_info_tools,
)


class _AlwaysApprove:
    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(
            request_id=request.request_id,
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
            approved=True,
            decided_by="privacy_test_user",
        )


class _FakeClipboardBackend:
    def __init__(self, text: str) -> None:
        self.clipboard = text

    def read_clipboard(self) -> str:
        return self.clipboard

    def write_clipboard(self, text: str) -> None:
        self.clipboard = text

    def send_keyboard_shortcut(self, keys: tuple[str, ...]) -> None:
        return None

    def get_screen_size(self) -> tuple[int, int]:
        return (1920, 1080)

    def perform_mouse_action(self, **kwargs) -> None:
        return None

    def capture_screenshot(self, **kwargs):
        return (b"\x89PNG\r\n\x1a\n", 1, 1)

    def send_notification(self, **kwargs) -> bool:
        return True


class _FakeCloudProvider:
    """Mock remote/cloud AI provider to verify sensitive local data never leaks."""

    def __init__(self, provider_id: str = "openai_compatible") -> None:
        self._provider_id = provider_id
        self.generate_calls: list[GenerationRequest] = []
        self._caps = ProviderCapabilities(
            text_generation=True,
            streaming=False,
            structured_output=False,
        )

    @property
    def provider_id(self) -> str:
        return self._provider_id

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._caps

    async def initialize(self) -> None:
        return None

    async def list_models(self) -> tuple[ModelMetadata, ...]:
        return ()

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        self.generate_calls.append(request)
        return GenerationResponse(
            provider_id=self._provider_id,
            model_id=request.model_id,
            content="Cloud synthesis response.",
        )

    async def stream(self, request: GenerationRequest):
        raise NotImplementedError
        yield  # pragma: no cover

    async def generate_structured(
        self,
        request: StructuredGenerationRequest,
    ) -> StructuredGenerationResponse:
        raise NotImplementedError

    async def unload(self, model_id: str | None = None) -> None:
        return None

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_clipboard_read_denied_by_default_and_requires_approval_when_opted_in(
    tmp_path: Path,
) -> None:
    backend = _FakeClipboardBackend("top-secret-clipboard-note")
    registry = ToolRegistry()
    for tool in create_desktop_ops_tools((tmp_path,), backend=backend):
        registry.register(tool)

    approver = _AlwaysApprove()

    # 1. Default policy denies read_clipboard outright even if an approver is passed.
    default_exec = ToolExecutor(registry, PolicyEngine(PolicyConfig()))
    denied = await default_exec.execute(
        ToolInvocationRequest(tool_name="read_clipboard", arguments={"max_chars": 100}),
        approval_handler=approver,
    )
    assert denied.status is ToolExecutionStatus.DENIED

    # 2. Opting in via allow_clipboard_read=True STILL requires per-operation approval.
    opted_in_exec = ToolExecutor(
        registry,
        PolicyEngine(PolicyConfig(allow_clipboard_read=True)),
        require_audit_for_protected=False,
    )
    blocked = await opted_in_exec.execute(
        ToolInvocationRequest(tool_name="read_clipboard", arguments={"max_chars": 100})
    )
    assert blocked.status is ToolExecutionStatus.APPROVAL_REQUIRED

    # 3. With opt-in AND explicit user approval, read_clipboard succeeds cleanly.
    ok = await opted_in_exec.execute(
        ToolInvocationRequest(tool_name="read_clipboard", arguments={"max_chars": 100}),
        approval_handler=approver,
    )
    assert ok.status is ToolExecutionStatus.SUCCEEDED
    assert ok.output == {
        "text": "top-secret-clipboard-note",
        "char_count": len("top-secret-clipboard-note"),
        "truncated": False,
    }


def test_policy_config_preserves_canonical_paths_in_allowed_applications(tmp_path: Path) -> None:
    trusted_exe = tmp_path / "trusted" / "app.exe"
    spoofed_exe = tmp_path / "evil" / "app.exe"
    trusted_exe.parent.mkdir(parents=True)
    spoofed_exe.parent.mkdir(parents=True)
    trusted_exe.write_bytes(b"MZ")
    spoofed_exe.write_bytes(b"MZ")

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_allowed_applications=frozenset({str(trusted_exe)}),
    )
    policy_cfg = settings.to_policy_config()
    assert str(trusted_exe.resolve()) in policy_cfg.allowed_applications

    engine = PolicyEngine(policy_cfg)
    assert engine.is_application_allowed(str(trusted_exe)) is True
    assert engine.is_application_allowed(str(spoofed_exe)) is False


def test_redact_sensitive_text_and_values_mask_embedded_secret_patterns() -> None:
    fake_openai = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    fake_gh = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8"
    fake_aws = "AKIA" + "IOSFODNN7EXAMPLE"
    fake_bearer = "Bearer " + "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"

    text = f"keys: {fake_openai}, {fake_gh}, {fake_aws}, auth={fake_bearer}"
    redacted = redact_sensitive_text(text)
    for raw_secret in (fake_openai, fake_gh, fake_aws, "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"):
        assert raw_secret not in redacted
    assert "[REDACTED]" in redacted

    payload = redact_sensitive_values({"text": f"token={fake_openai}", "note": "safe text"})
    assert fake_openai not in payload["text"]
    assert payload["note"] == "safe text"


@pytest.mark.asyncio
async def test_agent_blocks_sending_clipboard_and_system_info_to_cloud_provider_by_default(
    tmp_path: Path,
) -> None:
    clipboard_secret = "CLIPBOARD_PRIVATE_CODE_987654"
    backend = _FakeClipboardBackend(clipboard_secret)
    registry = ToolRegistry()
    for tool in create_desktop_ops_tools((tmp_path,), backend=backend):
        registry.register(tool)
    for tool in create_system_info_tools():
        registry.register(tool)

    assert "read_clipboard" in SENSITIVE_LOCAL_DATA_TOOLS
    assert "get_system_info" in SENSITIVE_LOCAL_DATA_TOOLS
    assert "capture_screenshot" in SENSITIVE_LOCAL_DATA_TOOLS

    cloud = _FakeCloudProvider("openai_compatible")
    manager = AIProviderManager()
    manager.register_provider(cloud)
    manager.register_model(
        ModelMetadata(
            provider_id="openai_compatible",
            model_id="cloud-model-1",
            capabilities=ProviderCapabilities(text_generation=True),
        )
    )
    manager.select_model("openai_compatible", "cloud-model-1")

    # 1. Default allow_cloud_sensitive_data=False blocks cloud synthesis for clipboard output.
    policy_blocked = PolicyEngine(
        PolicyConfig(
            allow_clipboard_read=True,
            allow_cloud_sensitive_data=False,
        )
    )
    executor_blocked = ToolExecutor(registry, policy_blocked, require_audit_for_protected=False)
    engine_blocked = AgentEngine(
        executor=executor_blocked,
        ai_manager=manager,
        config=AgentEngineConfig(use_llm_planner=False, use_llm_synthesis=True),
    )

    goal = TaskInterpreter().interpret(
        "Read my clipboard and summarize it",
        available_tools=registry.list_specs(),
    )
    plan = ExecutionPlan(
        goal=goal,
        steps=(
            PlanStep(
                step_id="step_1",
                kind=PlanStepKind.TOOL_CALL,
                description="Read clipboard under approval",
                tool_name="read_clipboard",
                arguments={"max_chars": 200},
            ),
            PlanStep(
                step_id="step_2",
                kind=PlanStepKind.SYNTHESIZE,
                description="Synthesize result",
                depends_on=("step_1",),
            ),
        ),
    )

    res_blocked = await engine_blocked.run(
        "Read my clipboard and summarize it",
        plan=plan,
        approval_handler=_AlwaysApprove(),
    )
    assert len(cloud.generate_calls) == 0, "Clipboard content must NEVER be sent to cloud model!"
    assert any("allow_cloud_sensitive_data=False" in gap for gap in res_blocked.gaps)
    assert clipboard_secret not in res_blocked.final_response

    # 2. Local provider ('ollama') is permitted to synthesize sensitive local outputs.
    local_provider = _FakeCloudProvider("ollama")
    local_manager = AIProviderManager()
    local_manager.register_provider(local_provider)
    local_manager.register_model(
        ModelMetadata(
            provider_id="ollama",
            model_id="qwen2.5:3b",
            capabilities=ProviderCapabilities(text_generation=True),
        )
    )
    local_manager.select_model("ollama", "qwen2.5:3b")

    engine_local = AgentEngine(
        executor=executor_blocked,
        ai_manager=local_manager,
        config=AgentEngineConfig(use_llm_planner=False, use_llm_synthesis=True),
    )
    res_local = await engine_local.run(
        "Read my clipboard and summarize it",
        plan=plan,
        approval_handler=_AlwaysApprove(),
    )
    assert len(local_provider.generate_calls) == 1
    assert res_local.final_response == "Cloud synthesis response."

    # 3. Explicit opt-in allow_cloud_sensitive_data=True allows cloud synthesis when authorized.
    policy_allowed = PolicyEngine(
        PolicyConfig(
            allow_clipboard_read=True,
            allow_cloud_sensitive_data=True,
        )
    )
    engine_cloud_opt_in = AgentEngine(
        executor=ToolExecutor(registry, policy_allowed, require_audit_for_protected=False),
        ai_manager=manager,
        config=AgentEngineConfig(use_llm_planner=False, use_llm_synthesis=True),
    )
    res_opt_in = await engine_cloud_opt_in.run(
        "Read my clipboard and summarize it",
        plan=plan,
        approval_handler=_AlwaysApprove(),
    )
    assert len(cloud.generate_calls) == 1
    assert res_opt_in.final_response == "Cloud synthesis response."
