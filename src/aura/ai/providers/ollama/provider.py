"""Local Ollama provider adapter behind the provider-neutral AIProvider contract."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
from pydantic import ValidationError

from aura.ai.capabilities import ModelMetadata, ProviderCapabilities
from aura.ai.contracts import (
    GenerationParameters,
    GenerationRequest,
    GenerationResponse,
    Message,
    StreamingChunk,
    StructuredGenerationRequest,
    StructuredGenerationResponse,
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
from aura.ai.providers.ollama.config import OllamaProviderConfig
from aura.core.redaction import redact_secret_text


class OllamaProvider:
    """Local-only Ollama adapter behind the provider-neutral AIProvider contract.

    Constructing this adapter performs no network I/O and does not allocate an
    HTTP client. Call ``await initialize()`` explicitly before invoking models.
    """

    _PROVIDER_ID = "ollama"
    _CAPABILITIES = ProviderCapabilities(
        text_generation=True,
        streaming=True,
        structured_output=True,
        model_listing=True,
        model_unloading=True,
    )
    _MODEL_CAPABILITIES = ProviderCapabilities(
        text_generation=True,
        streaming=True,
        structured_output=True,
        model_listing=False,
        model_unloading=False,
    )

    def __init__(
        self,
        config: OllamaProviderConfig | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if config is None:
            resolved_config = OllamaProviderConfig()
        elif isinstance(config, OllamaProviderConfig):
            resolved_config = config
        else:
            raise ProviderConfigurationError(
                "OllamaProvider requires an OllamaProviderConfig instance."
            )

        self._config = resolved_config
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._initialized = False
        self._closed = False
        self._server_version: str | None = None
        self._lifecycle_lock = asyncio.Lock()

    @property
    def provider_id(self) -> str:
        """Return the stable Ollama provider identifier."""
        return self._PROVIDER_ID

    @property
    def capabilities(self) -> ProviderCapabilities:
        """Return capabilities supported by this adapter."""
        return self._CAPABILITIES

    @property
    def config(self) -> OllamaProviderConfig:
        """Return the immutable local Ollama configuration."""
        return self._config

    @property
    def is_initialized(self) -> bool:
        """Return whether the provider has been initialized and remains open."""
        return self._initialized and not self._closed

    @property
    def is_closed(self) -> bool:
        """Return whether the provider has been permanently closed."""
        return self._closed

    @property
    def server_version(self) -> str | None:
        """Return the Ollama server version verified during initialization."""
        return self._server_version

    def _build_client(self) -> httpx.AsyncClient:
        """Construct an isolated loopback HTTP client from validated settings."""
        timeout = httpx.Timeout(
            connect=self._config.connect_timeout_seconds,
            read=self._config.read_timeout_seconds,
            write=self._config.write_timeout_seconds,
            pool=self._config.pool_timeout_seconds,
        )
        limits = httpx.Limits(
            max_connections=self._config.max_connections,
            max_keepalive_connections=self._config.max_keepalive_connections,
        )
        return httpx.AsyncClient(
            base_url=self._config.base_url,
            timeout=timeout,
            limits=limits,
            trust_env=False,
            follow_redirects=False,
            transport=self._transport,
        )

    def _require_client(self) -> httpx.AsyncClient:
        """Return the active HTTP client or raise if closed or uninitialized."""
        if self._closed:
            raise ProviderUnavailableError("Ollama provider has been closed.")
        if not self._initialized or self._client is None:
            raise ProviderUnavailableError(
                "Ollama provider is not initialized. Call initialize() first."
            )
        return self._client

    async def _request_json(
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        model_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute an HTTP request and return a validated JSON object."""
        try:
            response = await client.request(method, path, json=json_body)
        except asyncio.CancelledError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(f"Local Ollama request to '{path}' timed out.") from exc
        except httpx.RequestError as exc:
            safe_url = redact_secret_text(str(self._config.base_url))
            raise ProviderUnavailableError(
                f"Unable to reach local Ollama server at {safe_url}."
            ) from exc
        except RuntimeError as exc:
            raise ProviderUnavailableError("Ollama provider HTTP client is closed.") from exc

        self._raise_for_status(response, path, model_id=model_id)

        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderResponseError(
                f"Local Ollama server returned invalid JSON for '{path}'."
            ) from exc

        if not isinstance(payload, dict):
            raise ProviderResponseError(
                f"Local Ollama server returned a non-object JSON payload for '{path}'."
            )

        self._check_payload_error(payload, path, model_id=model_id)
        return payload

    def _raise_for_status(
        self,
        response: httpx.Response,
        path: str,
        *,
        model_id: str | None = None,
    ) -> None:
        """Translate non-2xx HTTP status codes into stable provider exceptions."""
        status = response.status_code
        if 200 <= status < 300:
            return
        if status == 404 and model_id is not None:
            raise ModelNotFoundError(
                f"Model '{model_id}' was not found on the local Ollama server."
            )
        if status in (401, 403):
            raise ProviderAuthenticationError(
                f"Local Ollama server rejected request to '{path}' with HTTP {status}."
            )
        if status == 429:
            raise ProviderRateLimitError(
                f"Local Ollama server rate-limited request to '{path}' (HTTP 429)."
            )
        if status >= 500:
            raise ProviderUnavailableError(
                f"Local Ollama server returned HTTP {status} for '{path}'."
            )
        raise ProviderResponseError(
            f"Local Ollama server returned unexpected HTTP {status} for '{path}'."
        )

    @staticmethod
    def _check_payload_error(
        payload: dict[str, Any],
        path: str,
        *,
        model_id: str | None = None,
    ) -> None:
        """Normalize explicit error fields embedded inside an Ollama JSON payload."""
        error_value = payload.get("error")
        if error_value is None:
            return

        error_text = str(error_value).strip()
        if model_id is not None and "not found" in error_text.lower():
            raise ModelNotFoundError(
                f"Model '{model_id}' was not found on the local Ollama server."
            )
        safe_error = redact_secret_text(error_text, max_len=300) if error_text else "unknown error"
        raise ProviderResponseError(
            f"Local Ollama server reported an error for '{path}': {safe_error}."
        )

    @staticmethod
    def _serialize_messages(messages: tuple[Message, ...]) -> list[dict[str, str]]:
        """Convert provider-neutral messages into Ollama chat message dictionaries."""
        return [{"role": message.role.value, "content": message.content} for message in messages]

    @staticmethod
    def _serialize_options(parameters: GenerationParameters) -> dict[str, Any]:
        """Map explicitly set provider-neutral parameters to Ollama option names."""
        options: dict[str, Any] = {}
        if parameters.temperature is not None:
            options["temperature"] = parameters.temperature
        if parameters.top_p is not None:
            options["top_p"] = parameters.top_p
        if parameters.max_tokens is not None:
            options["num_predict"] = parameters.max_tokens
        if parameters.stop_sequences:
            options["stop"] = list(parameters.stop_sequences)
        if parameters.seed is not None:
            options["seed"] = parameters.seed
        return options

    def _build_chat_payload(
        self,
        *,
        model_id: str,
        messages: tuple[Message, ...],
        parameters: GenerationParameters,
        stream: bool,
        response_format: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build a POST /api/chat payload without injecting unset defaults."""
        body: dict[str, Any] = {
            "model": model_id,
            "messages": self._serialize_messages(messages),
            "stream": stream,
        }
        options = self._serialize_options(parameters)
        if self._config.num_ctx is not None and "num_ctx" not in options:
            options["num_ctx"] = self._config.num_ctx
        if options:
            body["options"] = options
        if parameters.think is not None:
            body["think"] = parameters.think
        if response_format is not None:
            body["format"] = response_format
        return body

    @staticmethod
    def _parse_version(payload: dict[str, Any]) -> str:
        """Extract and validate the version string returned by GET /api/version."""
        version = payload.get("version")
        if not isinstance(version, str) or not version.strip():
            raise ProviderResponseError(
                "Local Ollama /api/version response is missing a valid 'version' string."
            )
        return version.strip()

    @staticmethod
    def _parse_non_negative_int(value: Any, field_name: str) -> int | None:
        """Validate an optional non-negative integer field (excluding booleans)."""
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ProviderResponseError(
                f"Local Ollama response contained invalid '{field_name}' token count."
            )
        return value

    def _parse_usage(self, payload: dict[str, Any]) -> TokenUsage | None:
        """Extract TokenUsage from Ollama prompt/eval token counters when present."""
        input_tokens = self._parse_non_negative_int(
            payload.get("prompt_eval_count"),
            "prompt_eval_count",
        )
        output_tokens = self._parse_non_negative_int(
            payload.get("eval_count"),
            "eval_count",
        )
        if input_tokens is None and output_tokens is None:
            return None

        total_tokens = (
            input_tokens + output_tokens
            if input_tokens is not None and output_tokens is not None
            else None
        )
        return TokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
        )

    @staticmethod
    def _parse_finish_reason(payload: dict[str, Any]) -> str | None:
        """Extract a normalized finish reason when Ollama provides one."""
        raw_reason = payload.get("done_reason")
        if raw_reason is not None:
            if not isinstance(raw_reason, str):
                raise ProviderResponseError(
                    "Local Ollama response contained a non-string 'done_reason'."
                )
            stripped = raw_reason.strip()
            if stripped:
                return stripped

        if payload.get("done") is True:
            return "stop"
        return None

    @staticmethod
    def _parse_message_content(
        payload: dict[str, Any],
        *,
        allow_missing: bool = False,
    ) -> str:
        """Extract assistant message text while preserving exact whitespace."""
        raw_message = payload.get("message")
        if raw_message is None:
            if allow_missing:
                return ""
            raise ProviderResponseError(
                "Local Ollama /api/chat response is missing a 'message' object."
            )
        if not isinstance(raw_message, dict):
            raise ProviderResponseError(
                "Local Ollama /api/chat response contained a non-object 'message'."
            )

        content = raw_message.get("content")
        if content is None and allow_missing:
            return ""
        if not isinstance(content, str):
            raise ProviderResponseError(
                "Local Ollama /api/chat message is missing a string 'content' field."
            )
        return content

    def _parse_models(self, payload: dict[str, Any]) -> tuple[ModelMetadata, ...]:
        """Translate a GET /api/tags payload into immutable ModelMetadata entries."""
        raw_models = payload.get("models")
        if not isinstance(raw_models, list):
            raise ProviderResponseError(
                "Local Ollama /api/tags response is missing a 'models' list."
            )

        discovered: list[ModelMetadata] = []
        seen_model_ids: set[str] = set()

        for entry in raw_models:
            if not isinstance(entry, dict):
                raise ProviderResponseError(
                    "Local Ollama /api/tags response contains a non-object model entry."
                )

            raw_name = entry.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise ProviderResponseError(
                    "Local Ollama /api/tags model entry is missing a valid 'name'."
                )

            model_id = raw_name.strip()
            if model_id in seen_model_ids:
                raise ProviderResponseError(
                    f"Local Ollama /api/tags returned duplicate model '{model_id}'."
                )
            seen_model_ids.add(model_id)

            try:
                metadata = ModelMetadata(
                    provider_id=self._PROVIDER_ID,
                    model_id=model_id,
                    display_name=model_id,
                    capabilities=self._MODEL_CAPABILITIES,
                )
            except ValidationError as exc:
                raise ProviderResponseError(
                    f"Local Ollama model '{model_id}' failed metadata validation."
                ) from exc

            discovered.append(metadata)

        return tuple(discovered)

    @staticmethod
    def _parse_running_model_ids(payload: dict[str, Any]) -> tuple[str, ...]:
        """Extract loaded model IDs from GET /api/ps for explicit unloading."""
        raw_models = payload.get("models")
        if not isinstance(raw_models, list):
            raise ProviderResponseError("Local Ollama /api/ps response is missing a 'models' list.")

        loaded: list[str] = []
        seen: set[str] = set()
        for entry in raw_models:
            if not isinstance(entry, dict):
                raise ProviderResponseError(
                    "Local Ollama /api/ps response contains a non-object model entry."
                )
            raw_name = entry.get("name") or entry.get("model")
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise ProviderResponseError(
                    "Local Ollama /api/ps model entry is missing a valid model name."
                )
            model_id = raw_name.strip()
            if model_id not in seen:
                seen.add(model_id)
                loaded.append(model_id)

        return tuple(loaded)

    async def initialize(self) -> None:
        """Create the local HTTP client and verify runtime reachability via /api/version."""
        async with self._lifecycle_lock:
            if self._closed:
                raise ProviderUnavailableError("Ollama provider has been closed.")
            if self._initialized:
                return

            client = self._build_client()
            committed = False
            try:
                payload = await self._request_json(client, "GET", "/api/version")
                version = self._parse_version(payload)
                self._client = client
                self._server_version = version
                self._initialized = True
                committed = True
            finally:
                if not committed:
                    await client.aclose()

    async def list_models(self) -> tuple[ModelMetadata, ...]:
        """List models already installed on the local Ollama server via /api/tags."""
        client = self._require_client()
        payload = await self._request_json(client, "GET", "/api/tags")
        return self._parse_models(payload)

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        """Generate one complete text response via POST /api/chat."""
        client = self._require_client()
        body = self._build_chat_payload(
            model_id=request.model_id,
            messages=request.messages,
            parameters=request.parameters,
            stream=False,
        )
        payload = await self._request_json(
            client,
            "POST",
            "/api/chat",
            json_body=body,
            model_id=request.model_id,
        )
        content = self._parse_message_content(payload)
        return GenerationResponse(
            provider_id=self._PROVIDER_ID,
            model_id=request.model_id,
            content=content,
            finish_reason=self._parse_finish_reason(payload),
            usage=self._parse_usage(payload),
        )

    def stream(self, request: GenerationRequest) -> AsyncIterator[StreamingChunk]:
        """Stream ordered response chunks via POST /api/chat NDJSON streaming."""
        client = self._require_client()
        body = self._build_chat_payload(
            model_id=request.model_id,
            messages=request.messages,
            parameters=request.parameters,
            stream=True,
        )
        return self._stream_chat(client, request.model_id, body)

    async def _stream_chat(
        self,
        client: httpx.AsyncClient,
        model_id: str,
        body: dict[str, Any],
    ) -> AsyncIterator[StreamingChunk]:
        """Consume Ollama NDJSON chunks and yield ordered StreamingChunk objects."""
        index = 0
        saw_final = False

        try:
            async with client.stream("POST", "/api/chat", json=body) as response:
                if not 200 <= response.status_code < 300:
                    await response.aread()
                    self._raise_for_status(response, "/api/chat", model_id=model_id)

                async for raw_line in response.aiter_lines():
                    if self._closed:
                        raise ProviderUnavailableError("Ollama provider has been closed.")
                    if not raw_line.strip():
                        continue

                    try:
                        payload = json.loads(raw_line)
                    except ValueError as exc:
                        raise ProviderResponseError(
                            "Local Ollama stream emitted invalid JSON."
                        ) from exc

                    if not isinstance(payload, dict):
                        raise ProviderResponseError(
                            "Local Ollama stream emitted a non-object JSON payload."
                        )

                    self._check_payload_error(payload, "/api/chat", model_id=model_id)

                    done = payload.get("done", False)
                    if not isinstance(done, bool):
                        raise ProviderResponseError(
                            "Local Ollama stream emitted a non-boolean 'done' flag."
                        )

                    delta = self._parse_message_content(payload, allow_missing=done)
                    finish_reason = self._parse_finish_reason(payload) if done else None
                    usage = self._parse_usage(payload) if done else None

                    yield StreamingChunk(
                        provider_id=self._PROVIDER_ID,
                        model_id=model_id,
                        index=index,
                        delta=delta,
                        is_final=done,
                        finish_reason=finish_reason,
                        usage=usage,
                    )
                    index += 1

                    if done:
                        saw_final = True
                        break
        except asyncio.CancelledError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(
                "Local Ollama streaming request to '/api/chat' timed out."
            ) from exc
        except httpx.RequestError as exc:
            safe_url = redact_secret_text(str(self._config.base_url))
            raise ProviderUnavailableError(
                f"Unable to reach local Ollama server at {safe_url}."
            ) from exc
        except RuntimeError as exc:
            raise ProviderUnavailableError("Ollama provider HTTP client is closed.") from exc

        if not saw_final:
            raise ProviderResponseError(
                "Local Ollama stream ended before sending a final completion chunk."
            )

    async def generate_structured(
        self,
        request: StructuredGenerationRequest,
    ) -> StructuredGenerationResponse:
        """Generate and validate a Pydantic response model via Ollama structured format."""
        client = self._require_client()
        schema = request.response_model.model_json_schema()
        body = self._build_chat_payload(
            model_id=request.model_id,
            messages=request.messages,
            parameters=request.parameters,
            stream=False,
            response_format=schema,
        )
        payload = await self._request_json(
            client,
            "POST",
            "/api/chat",
            json_body=body,
            model_id=request.model_id,
        )
        raw_content = self._parse_message_content(payload)

        try:
            validated_output = request.response_model.model_validate_json(raw_content)
        except ValidationError as exc:
            raise ProviderResponseError(
                "Local Ollama structured output failed validation for "
                f"'{request.response_model.__name__}'."
            ) from exc

        return StructuredGenerationResponse(
            provider_id=self._PROVIDER_ID,
            model_id=request.model_id,
            output=validated_output,
            finish_reason=self._parse_finish_reason(payload),
            usage=self._parse_usage(payload),
        )

    async def unload(self, model_id: str | None = None) -> None:
        """Unload one model (or all currently loaded models) using keep_alive=0."""
        client = self._require_client()

        if model_id is not None:
            normalized = model_id.strip()
            if not normalized:
                raise ProviderConfigurationError("Model ID to unload must be a non-empty string.")
            targets: tuple[str, ...] = (normalized,)
        else:
            ps_payload = await self._request_json(client, "GET", "/api/ps")
            targets = self._parse_running_model_ids(ps_payload)

        for target_model in targets:
            await self._request_json(
                client,
                "POST",
                "/api/chat",
                json_body={
                    "model": target_model,
                    "messages": [],
                    "keep_alive": 0,
                    "stream": False,
                },
                model_id=target_model,
            )

    async def close(self) -> None:
        """Close the underlying HTTP client and prevent further provider operations."""
        async with self._lifecycle_lock:
            self._closed = True
            self._initialized = False
            client = self._client
            self._client = None
            if client is not None:
                await client.aclose()
