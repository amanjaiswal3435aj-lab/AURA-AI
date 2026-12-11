"""Offline unit tests for OpenAICompatibleConfig and OpenAICompatibleProvider."""

import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest
from pydantic import BaseModel, Field, SecretStr, ValidationError

from aura.ai import (
    AIProvider,
    AIProviderManager,
    GenerationParameters,
    GenerationRequest,
    Message,
    MessageRole,
    ModelMetadata,
    ModelNotFoundError,
    ProviderAuthenticationError,
    ProviderCapabilities,
    ProviderConfigurationError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    StructuredGenerationRequest,
    TokenUsage,
    UnsupportedProviderCapabilityError,
)
from aura.ai.providers.openai_compatible import (
    OpenAICompatibleConfig,
    OpenAICompatibleProvider,
)


class _StructuredAnswer(BaseModel):
    answer: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)


class _BlockingSSEStream(httpx.AsyncByteStream):
    """SSE byte stream that emits one frame, signals, then blocks until cancelled."""

    def __init__(
        self,
        first_frame: bytes,
        emitted: asyncio.Event,
        allow_finish: asyncio.Event,
    ) -> None:
        self._first_frame = first_frame
        self._emitted = emitted
        self._allow_finish = allow_finish
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._first_frame
        self._emitted.set()
        await self._allow_finish.wait()

    async def aclose(self) -> None:
        self.closed = True


def _make_config(
    *,
    provider_id: str = "openai",
    base_url: str = "https://api.openai.com/v1",
    verify_on_initialize: bool = False,
) -> OpenAICompatibleConfig:
    return OpenAICompatibleConfig(
        provider_id=provider_id,
        base_url=base_url,
        api_key=SecretStr("sk-test-secret-value"),
        verify_on_initialize=verify_on_initialize,
    )


def _make_request(
    *,
    model_id: str = "gpt-4o-mini",
    parameters: GenerationParameters | None = None,
) -> GenerationRequest:
    return GenerationRequest(
        model_id=model_id,
        messages=(Message(role=MessageRole.USER, content="Hello"),),
        parameters=parameters or GenerationParameters(),
    )


def _make_structured_request(model_id: str = "gpt-4o-mini") -> StructuredGenerationRequest:
    return StructuredGenerationRequest(
        model_id=model_id,
        messages=(Message(role=MessageRole.USER, content="Answer"),),
        response_model=_StructuredAnswer,
    )


def test_config_enforces_https_redacts_api_key_and_normalizes_url() -> None:
    config = _make_config(base_url="https://generativelanguage.googleapis.com/v1beta/openai/")

    assert config.base_url == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert "sk-test-secret-value" not in repr(config)
    assert "sk-test-secret-value" not in str(config)


@pytest.mark.parametrize(
    "base_url",
    [
        "http://api.openai.com/v1",
        "http://127.0.0.1:8000/v1",
        "https://user:pass@api.openai.com/v1",
        "https://api.openai.com/v1?key=123",
        "https://api.openai.com/v1#frag",
        "not-a-url",
    ],
)
def test_config_rejects_non_https_or_unsafe_urls(base_url: str) -> None:
    with pytest.raises(ValidationError):
        _make_config(base_url=base_url)


def test_config_rejects_blank_api_key_and_invalid_pool() -> None:
    with pytest.raises(ValidationError):
        OpenAICompatibleConfig(api_key=SecretStr("   "))

    with pytest.raises(ValidationError):
        OpenAICompatibleConfig(
            api_key=SecretStr("sk-valid"),
            max_connections=2,
            max_keepalive_connections=3,
        )


def test_provider_satisfies_protocol_and_makes_no_network_calls_on_construction() -> None:
    async def fail_if_called(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Unexpected network call during construction.")

    provider = OpenAICompatibleProvider(
        _make_config(),
        transport=httpx.MockTransport(fail_if_called),
    )

    assert isinstance(provider, AIProvider)
    assert provider.provider_id == "openai"
    assert provider.capabilities == ProviderCapabilities(
        text_generation=True,
        streaming=True,
        structured_output=True,
        model_listing=True,
        model_unloading=False,
    )
    assert not provider.is_initialized
    assert not provider.is_closed


def test_provider_rejects_invalid_config_type() -> None:
    with pytest.raises(ProviderConfigurationError):
        OpenAICompatibleProvider(config={"base_url": "https://api.openai.com/v1"})  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_initialize_lazy_default_and_optional_verification() -> None:
    seen_urls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        assert request.headers["Authorization"] == "Bearer sk-test-secret-value"
        return httpx.Response(200, json={"data": [{"id": "gpt-4o-mini"}]})

    provider = OpenAICompatibleProvider(_make_config(), transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        assert provider.is_initialized
        assert provider._client is not None
        assert provider._client.follow_redirects is False
        assert seen_urls == []
    finally:
        await provider.close()

    verified = OpenAICompatibleProvider(
        _make_config(
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            verify_on_initialize=True,
        ),
        transport=httpx.MockTransport(handler),
    )
    try:
        await verified.initialize()
        assert seen_urls == ["https://generativelanguage.googleapis.com/v1beta/openai/models"]
    finally:
        await verified.close()


@pytest.mark.asyncio
async def test_list_models_preserves_base_path_and_returns_metadata() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.openai.com/v1/models"
        return httpx.Response(
            200,
            json={"data": [{"id": "gpt-4o-mini"}, {"id": "gpt-4o-mini"}, {"id": "gpt-4.1"}]},
        )

    provider = OpenAICompatibleProvider(_make_config(), transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        models = await provider.list_models()
        expected_caps = ProviderCapabilities(
            text_generation=True,
            streaming=True,
            structured_output=True,
        )
        assert models == (
            ModelMetadata(
                provider_id="openai",
                model_id="gpt-4o-mini",
                display_name="gpt-4o-mini",
                capabilities=expected_caps,
            ),
            ModelMetadata(
                provider_id="openai",
                model_id="gpt-4.1",
                display_name="gpt-4.1",
                capabilities=expected_caps,
            ),
        )
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_generate_sends_parameters_and_maps_usage() -> None:
    captured_body: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == "https://api.openai.com/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer sk-test-secret-value"
        captured_body.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "  code()\n"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16},
            },
        )

    provider = OpenAICompatibleProvider(_make_config(), transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        response = await provider.generate(
            _make_request(
                parameters=GenerationParameters(
                    temperature=0.2,
                    top_p=0.95,
                    max_tokens=64,
                    stop_sequences=("STOP",),
                    seed=42,
                )
            )
        )

        assert captured_body == {
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "Hello"}],
            "stream": False,
            "temperature": 0.2,
            "top_p": 0.95,
            "max_tokens": 64,
            "stop": ["STOP"],
            "seed": 42,
        }
        assert response.content == "  code()\n"
        assert response.finish_reason == "stop"
        assert response.usage == TokenUsage(input_tokens=11, output_tokens=5, total_tokens=16)
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_stream_parses_sse_preserving_whitespace_and_usage() -> None:
    sse_payload = "\n".join(
        [
            ": keep-alive comment",
            "data: " + json.dumps({"choices": [{"delta": {"role": "assistant"}}]}),
            "data: " + json.dumps({"choices": [{"delta": {"content": "Hello"}}]}),
            "data: " + json.dumps({"choices": [{"delta": {"content": " world\n"}}]}),
            "data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
            "data: "
            + json.dumps(
                {
                    "choices": [],
                    "usage": {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7},
                }
            ),
            "data: [DONE]",
            "",
        ]
    ).encode("utf-8")

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["stream"] is True
        return httpx.Response(200, content=sse_payload)

    provider = OpenAICompatibleProvider(_make_config(), transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        chunks = [chunk async for chunk in provider.stream(_make_request())]

        assert [c.index for c in chunks] == [0, 1, 2]
        assert "".join(c.delta for c in chunks) == "Hello world\n"
        assert [c.is_final for c in chunks] == [False, False, True]
        assert chunks[-1].finish_reason == "stop"
        assert chunks[-1].usage == TokenUsage(input_tokens=4, output_tokens=3, total_tokens=7)
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_stream_propagates_cancellation_and_closes_stream() -> None:
    emitted = asyncio.Event()
    allow_finish = asyncio.Event()
    frame = ("data: " + json.dumps({"choices": [{"delta": {"content": "First"}}]}) + "\n\n").encode(
        "utf-8"
    )
    stream_body = _BlockingSSEStream(frame, emitted, allow_finish)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream_body)

    provider = OpenAICompatibleProvider(_make_config(), transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        received: list[str] = []

        async def consume() -> None:
            async for chunk in provider.stream(_make_request()):
                received.append(chunk.delta)

        task = asyncio.create_task(consume())
        await emitted.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert received == ["First"]
        assert stream_body.closed is True
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_stream_rejects_truncated_sse_without_done() -> None:
    sse_payload = (
        "data: " + json.dumps({"choices": [{"delta": {"content": "Partial"}}]}) + "\n"
    ).encode("utf-8")

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse_payload)

    provider = OpenAICompatibleProvider(_make_config(), transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        with pytest.raises(ProviderResponseError, match=r"\[DONE\]"):
            async for _ in provider.stream(_make_request()):
                pass
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_generate_structured_sends_json_schema_and_validates() -> None:
    captured_body: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured_body.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps({"answer": "42", "confidence": 0.9}),
                        },
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    provider = OpenAICompatibleProvider(_make_config(), transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        response = await provider.generate_structured(_make_structured_request())

        assert captured_body["response_format"] == {
            "type": "json_schema",
            "json_schema": {
                "name": "_StructuredAnswer",
                "strict": True,
                "schema": _StructuredAnswer.model_json_schema(),
            },
        }
        assert response.output == _StructuredAnswer(answer="42", confidence=0.9)
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_generate_structured_rejects_invalid_json_output() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"answer": ""}'}, "finish_reason": "stop"}]},
        )

    provider = OpenAICompatibleProvider(_make_config(), transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        with pytest.raises(ProviderResponseError, match="_StructuredAnswer"):
            await provider.generate_structured(_make_structured_request())
    finally:
        await provider.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "expected_error"),
    [
        (httpx.ReadTimeout("timeout"), ProviderTimeoutError),
        (httpx.ConnectError("network down"), ProviderUnavailableError),
        (
            httpx.Response(401, json={"error": {"message": "invalid api key"}}),
            ProviderAuthenticationError,
        ),
        (
            httpx.Response(403, json={"error": {"message": "forbidden"}}),
            ProviderAuthenticationError,
        ),
        (httpx.Response(404, json={"error": {"message": "not found"}}), ModelNotFoundError),
        (httpx.Response(429, json={"error": {"message": "rate limit"}}), ProviderRateLimitError),
        (httpx.Response(503, json={"error": {"message": "overloaded"}}), ProviderUnavailableError),
        (httpx.Response(302, headers={"Location": "https://evil.example/"}), ProviderResponseError),
    ],
)
async def test_errors_are_normalized_without_leaking_api_key(
    outcome: Exception | httpx.Response,
    expected_error: type[Exception],
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    provider = OpenAICompatibleProvider(_make_config(), transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        with pytest.raises(expected_error) as exc_info:
            await provider.generate(_make_request())
        assert "sk-test-secret-value" not in str(exc_info.value)
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_unload_is_unsupported_and_close_blocks_future_calls() -> None:
    provider = OpenAICompatibleProvider(_make_config())
    with pytest.raises(UnsupportedProviderCapabilityError):
        await provider.unload("gpt-4o-mini")

    await provider.initialize()
    await provider.close()
    await provider.close()
    assert provider.is_closed

    with pytest.raises(ProviderUnavailableError, match="closed"):
        await provider.generate(_make_request())


@pytest.mark.asyncio
async def test_cloud_provider_registers_and_runs_through_manager() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "cloud ok"}, "finish_reason": "stop"}],
            },
        )

    provider = OpenAICompatibleProvider(_make_config(), transport=httpx.MockTransport(handler))
    manager = AIProviderManager()
    manager.register_provider(provider)
    manager.register_model(
        ModelMetadata(
            provider_id="openai",
            model_id="gpt-4o-mini",
            capabilities=ProviderCapabilities(
                text_generation=True,
                streaming=True,
                structured_output=True,
            ),
        )
    )
    manager.select_model("openai", "gpt-4o-mini")

    try:
        response = await manager.generate(_make_request(model_id="gpt-4o-mini"))
        assert response.provider_id == "openai"
        assert response.content == "cloud ok"
    finally:
        await manager.close_all()


@pytest.mark.asyncio
async def test_sec007_client_disables_trust_env_and_redirects() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example/v1/chat"})

    provider = OpenAICompatibleProvider(_make_config(), transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        assert provider._client is not None
        assert provider._client._trust_env is False
        assert provider._client.follow_redirects is False
        with pytest.raises(ProviderResponseError, match="HTTP 302"):
            await provider.generate(_make_request())
    finally:
        await provider.close()
