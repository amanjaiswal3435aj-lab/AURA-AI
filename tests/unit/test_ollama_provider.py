"""Offline unit tests for the local Ollama provider adapter (M3.3.2 + M3.4)."""

import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest
from pydantic import BaseModel, Field

from aura.ai.capabilities import ModelMetadata, ProviderCapabilities
from aura.ai.contracts import (
    GenerationParameters,
    GenerationRequest,
    Message,
    MessageRole,
    StructuredGenerationRequest,
    TokenUsage,
)
from aura.ai.exceptions import (
    ModelNotFoundError,
    ProviderAuthenticationError,
    ProviderConfigurationError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from aura.ai.manager import AIProviderManager
from aura.ai.provider import AIProvider
from aura.ai.providers.ollama import OllamaProvider, OllamaProviderConfig


class _AnswerSchema(BaseModel):
    answer: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)


class _BlockingByteStream(httpx.AsyncByteStream):
    """Stream that emits one chunk, signals, then blocks until cancelled."""

    def __init__(
        self,
        first_chunk: bytes,
        chunk_emitted: asyncio.Event,
        allow_finish: asyncio.Event,
    ) -> None:
        self._first_chunk = first_chunk
        self._chunk_emitted = chunk_emitted
        self._allow_finish = allow_finish
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._first_chunk
        self._chunk_emitted.set()
        await self._allow_finish.wait()

    async def aclose(self) -> None:
        self.closed = True


def _make_generation_request(
    *,
    model_id: str = "qwen2.5:3b",
    parameters: GenerationParameters | None = None,
) -> GenerationRequest:
    return GenerationRequest(
        model_id=model_id,
        messages=(
            Message(role=MessageRole.SYSTEM, content="Be concise."),
            Message(role=MessageRole.USER, content="Hello"),
        ),
        parameters=parameters or GenerationParameters(),
    )


def _make_structured_request(model_id: str = "qwen2.5:3b") -> StructuredGenerationRequest:
    return StructuredGenerationRequest(
        model_id=model_id,
        messages=(Message(role=MessageRole.USER, content="Answer in JSON"),),
        response_model=_AnswerSchema,
    )


def test_ollama_provider_satisfies_ai_provider_protocol() -> None:
    provider = OllamaProvider()

    assert isinstance(provider, AIProvider)
    assert provider.provider_id == "ollama"
    assert provider.capabilities == ProviderCapabilities(
        text_generation=True,
        streaming=True,
        structured_output=True,
        model_listing=True,
        model_unloading=True,
    )
    assert not provider.is_initialized
    assert not provider.is_closed
    assert provider.server_version is None


def test_construction_and_registration_make_no_network_requests() -> None:
    calls: list[httpx.Request] = []

    async def fail_if_called(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise AssertionError("Unexpected network call during construction or registration.")

    provider = OllamaProvider(transport=httpx.MockTransport(fail_if_called))
    manager = AIProviderManager()
    manager.register_provider(provider)

    assert calls == []
    assert not provider.is_initialized
    assert not manager.is_initialized("ollama")


def test_invalid_config_object_is_rejected() -> None:
    with pytest.raises(ProviderConfigurationError):
        OllamaProvider(config={"base_url": "http://127.0.0.1:11434"})  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_initialize_checks_version_and_is_idempotent() -> None:
    requested_paths: list[tuple[str, str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append((request.method, request.url.path))
        return httpx.Response(200, json={"version": "0.40.16"})

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        await provider.initialize()

        assert provider.is_initialized
        assert provider.server_version == "0.40.16"
        assert requested_paths == [("GET", "/api/version")]
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_initialize_configures_isolated_loopback_client() -> None:
    config = OllamaProviderConfig(
        base_url="http://localhost:12000",
        connect_timeout_seconds=2.0,
        read_timeout_seconds=45.0,
        write_timeout_seconds=5.0,
        pool_timeout_seconds=1.5,
        max_connections=4,
        max_keepalive_connections=1,
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://localhost:12000/api/version"
        return httpx.Response(200, json={"version": "0.40.16"})

    provider = OllamaProvider(config=config, transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        assert provider._client is not None
        assert provider._client._trust_env is False
        assert provider._client.follow_redirects is False
        assert provider._client.timeout == httpx.Timeout(
            connect=2.0,
            read=45.0,
            write=5.0,
            pool=1.5,
        )
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_initialize_does_not_follow_redirects() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://example.com/api/version"})

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    with pytest.raises(ProviderResponseError, match="HTTP 302"):
        await provider.initialize()

    assert not provider.is_initialized


@pytest.mark.asyncio
async def test_initialize_failure_can_be_retried() -> None:
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200, json={"version": "0.40.16"})

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ProviderUnavailableError):
            await provider.initialize()

        assert not provider.is_initialized
        assert provider._client is None

        await provider.initialize()
        assert provider.is_initialized
        assert provider.server_version == "0.40.16"
        assert attempts == 2
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_initialize_cancellation_propagates_and_allows_retry() -> None:
    started = asyncio.Event()
    allow_finish = asyncio.Event()
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            started.set()
            await allow_finish.wait()
        return httpx.Response(200, json={"version": "0.40.16"})

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    try:
        task = asyncio.create_task(provider.initialize())
        await started.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert not provider.is_initialized
        assert provider._client is None

        await provider.initialize()
        assert provider.is_initialized
        assert attempts == 2
    finally:
        await provider.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, content=b"not-json"),
        httpx.Response(200, json=["0.40.16"]),
        httpx.Response(200, json={}),
        httpx.Response(200, json={"version": "   "}),
        httpx.Response(200, json={"version": 123}),
    ],
)
async def test_initialize_rejects_malformed_version_payload(
    response: httpx.Response,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return response

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    with pytest.raises(ProviderResponseError):
        await provider.initialize()

    assert not provider.is_initialized


@pytest.mark.asyncio
async def test_operations_require_initialization() -> None:
    provider = OllamaProvider()

    with pytest.raises(ProviderUnavailableError, match="not initialized"):
        await provider.list_models()

    with pytest.raises(ProviderUnavailableError, match="not initialized"):
        await provider.generate(_make_generation_request())

    with pytest.raises(ProviderUnavailableError, match="not initialized"):
        provider.stream(_make_generation_request())

    with pytest.raises(ProviderUnavailableError, match="not initialized"):
        await provider.generate_structured(_make_structured_request())

    with pytest.raises(ProviderUnavailableError, match="not initialized"):
        await provider.unload("qwen2.5:3b")


@pytest.mark.asyncio
async def test_list_models_returns_provider_neutral_metadata() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        if request.url.path == "/api/tags":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {"name": "qwen2.5:3b", "size": 1929912432},
                        {"name": "llama3.1:latest", "size": 4920753328},
                    ]
                },
            )
        raise AssertionError(f"Unexpected path: {request.url.path}")

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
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
                provider_id="ollama",
                model_id="qwen2.5:3b",
                display_name="qwen2.5:3b",
                capabilities=expected_caps,
            ),
            ModelMetadata(
                provider_id="ollama",
                model_id="llama3.1:latest",
                display_name="llama3.1:latest",
                capabilities=expected_caps,
            ),
        )
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_list_models_handles_empty_model_list() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        return httpx.Response(200, json={"models": []})

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        assert await provider.list_models() == ()
    finally:
        await provider.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tags_response",
    [
        httpx.Response(200, content=b"{invalid"),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={}),
        httpx.Response(200, json={"models": "not-a-list"}),
        httpx.Response(200, json={"models": ["qwen2.5:3b"]}),
        httpx.Response(200, json={"models": [{}]}),
        httpx.Response(200, json={"models": [{"name": "   "}]}),
        httpx.Response(
            200,
            json={"models": [{"name": "qwen2.5:3b"}, {"name": "qwen2.5:3b"}]},
        ),
    ],
)
async def test_list_models_rejects_malformed_tags_payload(
    tags_response: httpx.Response,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        return tags_response

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        with pytest.raises(ProviderResponseError):
            await provider.list_models()
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_generate_sends_chat_payload_and_maps_parameters_and_usage() -> None:
    captured_body: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        assert request.method == "POST"
        assert request.url.path == "/api/chat"
        captured_body.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "model": "qwen2.5:3b",
                "message": {"role": "assistant", "content": "    indented reply\n"},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 14,
                "eval_count": 6,
            },
        )

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        response = await provider.generate(
            _make_generation_request(
                parameters=GenerationParameters(
                    temperature=0.3,
                    top_p=0.9,
                    max_tokens=128,
                    stop_sequences=("END",),
                    seed=7,
                )
            )
        )

        assert captured_body == {
            "model": "qwen2.5:3b",
            "messages": [
                {"role": "system", "content": "Be concise."},
                {"role": "user", "content": "Hello"},
            ],
            "stream": False,
            "options": {
                "temperature": 0.3,
                "top_p": 0.9,
                "num_predict": 128,
                "stop": ["END"],
                "seed": 7,
            },
        }
        assert response.provider_id == "ollama"
        assert response.model_id == "qwen2.5:3b"
        assert response.content == "    indented reply\n"
        assert response.finish_reason == "stop"
        assert response.usage == TokenUsage(input_tokens=14, output_tokens=6, total_tokens=20)
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_generate_omits_options_when_parameters_unset() -> None:
    captured_body: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        captured_body.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"message": {"role": "assistant", "content": "Hi"}, "done": True},
        )

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        response = await provider.generate(_make_generation_request())

        assert "options" not in captured_body
        assert response.content == "Hi"
        assert response.finish_reason == "stop"
        assert response.usage is None
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_generate_maps_404_and_embedded_not_found_to_model_not_found() -> None:
    async def handler_404(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        return httpx.Response(404, json={"error": "model 'missing' not found"})

    provider = OllamaProvider(transport=httpx.MockTransport(handler_404))
    try:
        await provider.initialize()
        with pytest.raises(ModelNotFoundError):
            await provider.generate(_make_generation_request(model_id="missing"))
    finally:
        await provider.close()

    async def handler_embedded(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        return httpx.Response(200, json={"error": "model 'missing' not found"})

    provider_embedded = OllamaProvider(transport=httpx.MockTransport(handler_embedded))
    try:
        await provider_embedded.initialize()
        with pytest.raises(ModelNotFoundError):
            await provider_embedded.generate(_make_generation_request(model_id="missing"))
    finally:
        await provider_embedded.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chat_response",
    [
        httpx.Response(200, json={}),
        httpx.Response(200, json={"message": "wrong"}),
        httpx.Response(200, json={"message": {"content": 123}}),
        httpx.Response(200, json={"message": {"content": "ok"}, "eval_count": True}),
        httpx.Response(200, json={"message": {"content": "ok"}, "prompt_eval_count": -1}),
        httpx.Response(200, json={"error": "runner crashed"}),
    ],
)
async def test_generate_rejects_malformed_chat_payload(
    chat_response: httpx.Response,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        return chat_response

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        with pytest.raises(ProviderResponseError):
            await provider.generate(_make_generation_request())
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_stream_yields_ordered_chunks_preserving_whitespace() -> None:
    ndjson = "\n".join(
        [
            json.dumps({"message": {"role": "assistant", "content": "Hello"}, "done": False}),
            "",
            json.dumps({"message": {"role": "assistant", "content": " world"}, "done": False}),
            json.dumps(
                {
                    "message": {"role": "assistant", "content": "\n"},
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 5,
                    "eval_count": 3,
                }
            ),
        ]
    ).encode("utf-8")

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        body = json.loads(request.content.decode("utf-8"))
        assert body["stream"] is True
        return httpx.Response(200, content=ndjson)

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        chunks = [chunk async for chunk in provider.stream(_make_generation_request())]

        assert [chunk.index for chunk in chunks] == [0, 1, 2]
        assert "".join(chunk.delta for chunk in chunks) == "Hello world\n"
        assert [chunk.is_final for chunk in chunks] == [False, False, True]
        assert chunks[0].usage is None
        assert chunks[2].finish_reason == "stop"
        assert chunks[2].usage == TokenUsage(input_tokens=5, output_tokens=3, total_tokens=8)
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_stream_propagates_cancellation_and_closes_response_stream() -> None:
    chunk_emitted = asyncio.Event()
    allow_finish = asyncio.Event()
    first_line = (
        json.dumps({"message": {"role": "assistant", "content": "First"}, "done": False}) + "\n"
    ).encode("utf-8")
    stream_body = _BlockingByteStream(first_line, chunk_emitted, allow_finish)

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        return httpx.Response(200, stream=stream_body)

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        received: list[str] = []

        async def consume() -> None:
            async for chunk in provider.stream(_make_generation_request()):
                received.append(chunk.delta)

        task = asyncio.create_task(consume())
        await chunk_emitted.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert received == ["First"]
        assert stream_body.closed is True
    finally:
        await provider.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        b"not-json\n",
        b'["unexpected"]\n',
        json.dumps({"message": {"content": "Hi"}, "done": "yes"}).encode("utf-8") + b"\n",
        json.dumps({"message": {"content": "Partial"}, "done": False}).encode("utf-8") + b"\n",
        json.dumps({"error": "stream error"}).encode("utf-8") + b"\n",
    ],
)
async def test_stream_rejects_malformed_or_truncated_ndjson(content: bytes) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        return httpx.Response(200, content=content)

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        with pytest.raises(ProviderResponseError):
            async for _ in provider.stream(_make_generation_request()):
                pass
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_stream_maps_http_404_and_timeout() -> None:
    async def handler_404(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        return httpx.Response(404, json={"error": "model not found"})

    provider = OllamaProvider(transport=httpx.MockTransport(handler_404))
    try:
        await provider.initialize()
        with pytest.raises(ModelNotFoundError):
            async for _ in provider.stream(_make_generation_request(model_id="missing")):
                pass
    finally:
        await provider.close()

    async def handler_timeout(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        raise httpx.ReadTimeout("stream timed out", request=request)

    provider_timeout = OllamaProvider(transport=httpx.MockTransport(handler_timeout))
    try:
        await provider_timeout.initialize()
        with pytest.raises(ProviderTimeoutError):
            async for _ in provider_timeout.stream(_make_generation_request()):
                pass
    finally:
        await provider_timeout.close()


@pytest.mark.asyncio
async def test_generate_structured_sends_schema_and_validates_output() -> None:
    captured_body: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        captured_body.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "message": {
                    "role": "assistant",
                    "content": json.dumps({"answer": "42", "confidence": 0.95}),
                },
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 10,
                "eval_count": 12,
            },
        )

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        response = await provider.generate_structured(_make_structured_request())

        assert captured_body["stream"] is False
        assert captured_body["format"] == _AnswerSchema.model_json_schema()
        assert isinstance(response.output, _AnswerSchema)
        assert response.output == _AnswerSchema(answer="42", confidence=0.95)
        assert response.finish_reason == "stop"
        assert response.usage == TokenUsage(input_tokens=10, output_tokens=12, total_tokens=22)
    finally:
        await provider.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_content",
    [
        "not json at all",
        json.dumps({"answer": "42"}),
        json.dumps({"answer": "42", "confidence": 1.5}),
        json.dumps({"answer": "", "confidence": 0.5}),
    ],
)
async def test_generate_structured_rejects_invalid_schema_output(raw_content: str) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        return httpx.Response(
            200,
            json={"message": {"role": "assistant", "content": raw_content}, "done": True},
        )

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        with pytest.raises(ProviderResponseError, match="_AnswerSchema"):
            await provider.generate_structured(_make_structured_request())
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_unload_specific_model_sends_keep_alive_zero() -> None:
    captured_bodies: list[dict[str, object]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        captured_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"done": True, "done_reason": "unload"})

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        await provider.unload("qwen2.5:3b")

        assert captured_bodies == [
            {
                "model": "qwen2.5:3b",
                "messages": [],
                "keep_alive": 0,
                "stream": False,
            }
        ]
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_unload_without_model_id_unloads_all_running_models() -> None:
    unloaded_models: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        if request.url.path == "/api/ps":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {"name": "qwen2.5:3b"},
                        {"name": "llama3.1:latest"},
                    ]
                },
            )
        if request.url.path == "/api/chat":
            body = json.loads(request.content.decode("utf-8"))
            assert body["keep_alive"] == 0
            assert body["stream"] is False
            unloaded_models.append(body["model"])
            return httpx.Response(200, json={"done": True, "done_reason": "unload"})
        raise AssertionError(f"Unexpected path: {request.url.path}")

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        await provider.unload()

        assert unloaded_models == ["qwen2.5:3b", "llama3.1:latest"]
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_unload_rejects_blank_model_id() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"version": "0.40.16"})

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        with pytest.raises(ProviderConfigurationError):
            await provider.unload("   ")
    finally:
        await provider.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "expected_error"),
    [
        (httpx.ConnectTimeout("connect timeout"), ProviderTimeoutError),
        (httpx.ReadTimeout("read timeout"), ProviderTimeoutError),
        (httpx.ConnectError("connection refused"), ProviderUnavailableError),
        (httpx.Response(401, json={"error": "unauthorized"}), ProviderAuthenticationError),
        (httpx.Response(403, json={"error": "forbidden"}), ProviderAuthenticationError),
        (httpx.Response(429, json={"error": "rate limited"}), ProviderRateLimitError),
        (httpx.Response(500, json={"error": "internal error"}), ProviderUnavailableError),
        (httpx.Response(503, json={"error": "unavailable"}), ProviderUnavailableError),
        (httpx.Response(404, json={"error": "not found"}), ProviderResponseError),
    ],
)
async def test_transport_and_http_errors_are_normalized(
    outcome: Exception | httpx.Response,
    expected_error: type[Exception],
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    try:
        await provider.initialize()
        with pytest.raises(expected_error):
            await provider.list_models()
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_close_is_idempotent_and_blocks_further_operations() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"version": "0.40.16"})

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    await provider.initialize()
    await provider.close()
    await provider.close()

    assert provider.is_closed
    assert not provider.is_initialized
    assert provider._client is None

    with pytest.raises(ProviderUnavailableError, match="closed"):
        await provider.initialize()

    with pytest.raises(ProviderUnavailableError, match="closed"):
        await provider.list_models()

    with pytest.raises(ProviderUnavailableError, match="closed"):
        await provider.generate(_make_generation_request())


@pytest.mark.asyncio
async def test_close_before_initialize_prevents_future_initialization() -> None:
    provider = OllamaProvider()
    await provider.close()

    assert provider.is_closed
    with pytest.raises(ProviderUnavailableError, match="closed"):
        await provider.initialize()


@pytest.mark.asyncio
async def test_manager_can_initialize_and_register_discovered_ollama_models() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        return httpx.Response(
            200,
            json={"models": [{"name": "qwen2.5:3b"}]},
        )

    provider = OllamaProvider(transport=httpx.MockTransport(handler))
    manager = AIProviderManager()
    manager.register_provider(provider)

    try:
        await manager.initialize_provider("ollama")
        assert manager.is_initialized("ollama")

        discovered = await provider.list_models()
        for metadata in discovered:
            manager.register_model(metadata)

        selected = manager.select_model("ollama", "qwen2.5:3b")
        assert selected.model_id == "qwen2.5:3b"
        assert selected.capabilities.streaming is True
        assert selected.capabilities.structured_output is True
        assert manager.selected_model == selected
    finally:
        await provider.close()
