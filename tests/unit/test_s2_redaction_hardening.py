"""Section 2.2 hardening regression tests for secret redaction across audit & AI providers."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest

from aura.agent.audit import AuditRepository, redact_sensitive_text, redact_sensitive_values
from aura.agent.policy import ApprovalStatus, PolicyDecisionKind
from aura.ai.exceptions import ProviderResponseError, ProviderUnavailableError
from aura.ai.manager import AIProviderManager, _redact_error_text
from aura.ai.providers.ollama.provider import OllamaProvider
from aura.ai.providers.openai_compatible.config import OpenAICompatibleConfig
from aura.ai.providers.openai_compatible.provider import OpenAICompatibleProvider
from aura.core.redaction import redact_secret_text
from aura.security.hardening import minimize_and_redact_payload
from aura.storage.database import DatabaseConfig, DatabaseManager
from aura.tools.contracts import ToolExecutionStatus, ToolRiskLevel

_SECRETS: dict[str, str] = {
    "openai_sk": "sk-proj-AUDITTEST1234567890abcdef1234567890",
    "groq_gsk": "gsk_AuditTestGroqKey1234567890abcdef1234",
    "google_aiza": "".join(["AIza", "Sy", "AuditTestKey1234567890abcdefghijk"]),
    "github_ghp": "ghp_AuditTestToken1234567890abcdefghijkl",
    "aws_akia": "AKIAIOSFODNN7EXAMPLE",
    "bearer_jwt": "eyJhbGciOiJIUzI1NiJ9.auditpayload.auditsig",
    "basic_auth": "dXNlcjpTdXBlclNlY3JldEJhc2ljUGFzcw==",
    "kv_password": "SuperSecretMailPass999",
    "json_password": "JsonSecretPassword123",
    "tg_token": "AAH_AuditSecretTelegramTokenXYZ12345",
    "url_password": "TopSecretUrlPass",
    "pem_body": "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC",
    "query_secret": "QueryParamApiSecret777",
}

_SAMPLES: dict[str, str] = {
    "openai_sk": f"Error calling OpenAI with {_SECRETS['openai_sk']}",
    "groq_gsk": f"Groq failed with {_SECRETS['groq_gsk']}",
    "google_aiza": f"Gemini key {_SECRETS['google_aiza']} rejected",
    "github_ghp": f"GitHub token {_SECRETS['github_ghp']} expired",
    "aws_akia": f"AWS key {_SECRETS['aws_akia']} denied",
    "bearer_jwt": f"Authorization: Bearer {_SECRETS['bearer_jwt']}",
    "basic_auth": f"Authorization: Basic {_SECRETS['basic_auth']}",
    "kv_password": f"SMTP login failed password={_SECRETS['kv_password']}",
    "json_password": (
        f'{{"password": "{_SECRETS["json_password"]}", "api_key": "{_SECRETS["openai_sk"]}"}}'
    ),
    "tg_token": f"https://api.telegram.org/bot123456789:{_SECRETS['tg_token']}/getUpdates",
    "url_password": f"Proxy error https://alice:{_SECRETS['url_password']}@proxy.example.com:8080/v1",
    "pem_body": f"-----BEGIN PRIVATE KEY-----\n{_SECRETS['pem_body']}\n-----END PRIVATE KEY-----",
    "query_secret": f"GET https://api.example.com/v1?api_key={_SECRETS['query_secret']}&mode=fast",
}


@pytest.mark.parametrize("secret_name", sorted(_SAMPLES))
def test_all_secret_classes_redacted_across_core_audit_and_ai_helpers(secret_name: str) -> None:
    sample = _SAMPLES[secret_name]
    secret_val = _SECRETS[secret_name]
    for fn in (
        lambda s: redact_secret_text(s, max_len=1000),
        lambda s: redact_sensitive_text(s, max_string_len=1000),
        lambda s: _redact_error_text(s, max_len=1000),
    ):
        redacted = fn(sample)
        assert secret_val not in redacted
        assert "[REDACTED]" in redacted
        assert fn(redacted) == redacted


def test_query_string_redaction_preserves_trailing_non_secret_params() -> None:
    out = redact_secret_text("https://api.example.com/v1?api_key=SecretQuery999&mode=fast")
    assert "SecretQuery999" not in out
    assert "&mode=fast" in out


def test_nested_argument_and_header_redaction_masks_all_secrets() -> None:
    payload = {
        "safe_field": "hello",
        "password": "DirectKeySecretValue",
        "X-Api-Key": "CustomRawHeaderKey999",
        "nested": {
            "authorization": f"Bearer {_SECRETS['bearer_jwt']}",
            "url": f"https://user:{_SECRETS['url_password']}@api.example.com",
            "telegram": f"bot123456789:{_SECRETS['tg_token']}",
            "raw_json": f'{{"client_secret": "{_SECRETS["json_password"]}"}}',
            "items": [_SECRETS["groq_gsk"], {"refresh_token": "RefTokSecret99"}],
        },
    }
    for fn in (redact_sensitive_values, minimize_and_redact_payload):
        out = fn(payload)
        assert out["safe_field"] == "hello"
        assert out["X-Api-Key"] == "[REDACTED]"
        dumped = json.dumps(out, sort_keys=True)
        for leak in (
            "DirectKeySecretValue",
            "CustomRawHeaderKey999",
            "RefTokSecret99",
            _SECRETS["bearer_jwt"],
            _SECRETS["url_password"],
            _SECRETS["tg_token"],
            _SECRETS["json_password"],
            _SECRETS["groq_gsk"],
        ):
            assert leak not in dumped


@pytest.mark.asyncio
async def test_audit_repository_persists_only_redacted_args_summary_and_error(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "audit_redaction.db"))
    await db.start()
    try:
        repo = AuditRepository(db)
        rec = await repo.record(
            invocation_id=uuid4(),
            tool_name="http_probe",
            risk_level=ToolRiskLevel.READ_ONLY,
            policy_decision=PolicyDecisionKind.ALLOW,
            approval_status=ApprovalStatus.NOT_REQUIRED,
            execution_status=ToolExecutionStatus.FAILED,
            arguments={
                "X-Api-Key": "RawKeyInArgs999",
                "endpoint": f"https://alice:{_SECRETS['url_password']}@api.example.com",
                "note": f"bot123456789:{_SECRETS['tg_token']}",
            },
            summary=f"Used {_SECRETS['groq_gsk']} and {_SECRETS['openai_sk']}",
            error=f'{{"password": "{_SECRETS["json_password"]}"}} Bearer {_SECRETS["bearer_jwt"]}',
        )
        blob = json.dumps(
            {"args": rec.arguments, "summary": rec.summary, "error": rec.error},
            sort_keys=True,
        )
        for secret in (
            "RawKeyInArgs999",
            _SECRETS["url_password"],
            _SECRETS["tg_token"],
            _SECRETS["groq_gsk"],
            _SECRETS["openai_sk"],
            _SECRETS["json_password"],
            _SECRETS["bearer_jwt"],
        ):
            assert secret not in blob
    finally:
        await db.stop()


def test_openai_compatible_and_ollama_payload_errors_redact_echoed_secrets() -> None:
    oai = OpenAICompatibleProvider(
        OpenAICompatibleConfig(
            provider_id="groq",
            base_url="https://api.groq.com/openai/v1",
            api_key="gsk_ConfigKey1234567890abcdef1234567890",
        )
    )
    with pytest.raises(ProviderResponseError) as oai_exc:
        oai._check_payload_error(
            {
                "error": {
                    "message": (
                        f"Invalid key {_SECRETS['groq_gsk']} via "
                        f"https://u:{_SECRETS['url_password']}@proxy.local"
                    )
                }
            },
            "/chat/completions",
        )
    assert _SECRETS["groq_gsk"] not in str(oai_exc.value)
    assert _SECRETS["url_password"] not in str(oai_exc.value)
    assert "[REDACTED]" in str(oai_exc.value)

    with pytest.raises(ProviderResponseError) as oll_exc:
        OllamaProvider._check_payload_error(
            {
                "error": (
                    f"Auth failed with Bearer {_SECRETS['bearer_jwt']} and {_SECRETS['openai_sk']}"
                )
            },
            "/api/chat",
        )
    assert _SECRETS["bearer_jwt"] not in str(oll_exc.value)
    assert _SECRETS["openai_sk"] not in str(oll_exc.value)
    assert "[REDACTED]" in str(oll_exc.value)


@pytest.mark.asyncio
async def test_ai_provider_manager_discover_models_redacts_failure_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = OpenAICompatibleProvider(
        OpenAICompatibleConfig(
            provider_id="leaky_cloud",
            base_url="https://api.example.com/v1",
            api_key="gsk_ConfigKey1234567890abcdef1234567890",
        )
    )

    async def _failing_list_models() -> tuple[object, ...]:
        raise ProviderUnavailableError(
            f"Rejected {_SECRETS['groq_gsk']} bot123456789:{_SECRETS['tg_token']} "
            f"https://u:{_SECRETS['url_password']}@api.example.com"
        )

    monkeypatch.setattr(provider, "list_models", _failing_list_models)
    manager = AIProviderManager()
    manager.register_provider(provider)
    report = await manager.discover_models()
    assert report.has_failures
    msg = report.failures[0].message
    assert _SECRETS["groq_gsk"] not in msg
    assert _SECRETS["tg_token"] not in msg
    assert _SECRETS["url_password"] not in msg
    assert "[REDACTED]" in msg
