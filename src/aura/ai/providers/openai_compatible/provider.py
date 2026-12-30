"""OpenAI-compatible HTTPS cloud AI provider adapter."""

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
    UnsupportedProviderCapabilityError,
)
from aura.ai.providers.openai_compatible.config import OpenAICompatibleConfig
from aura.core.redaction import redact_secret_text


class OpenAICompatibleProvider:
    """Configurable HTTPS adapter for OpenAI-compatible chat completion APIs.

    Constructing this adapter performs zero network I/O and allocates no HTTP
    client. Call ``await initialize()`` explicitly before making API requests.
    """

    _CAPABILITIES = ProviderCapabilities(
        text_generation=True,
        streaming=True,
        structured_output=True,
        model_listing=True,
        model_unloading=False,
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
        config: OpenAICompatibleConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not isinstance(config, OpenAICompatibleConfig):
            raise ProviderConfigurationError(
                "OpenAICompatibleProvider requires an OpenAICompatibleConfig instance."
            )

        self._config = config
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._initialized = False
        self._closed = False
        self._lifecycle_lock = asyncio.Lock()

    @property
    def provider_id(self) -> str:
        """Return the configured stable provider identifier."""
        return self._config.provider_id

    @property
    def capabilities(self) -> ProviderCapabilities:
        """Return capabilities supported by this cloud adapter."""
        return self._CAPABILITIES

    @property
    def config(self) -> OpenAICompatibleConfig:
        """Return the immutable provider configuration."""
        return self._config

    @property
    def is_initialized(self) -> bool:
        """Return whether the provider has been initialized and remains open."""
        return self._initialized and not self._closed

    @property
    def is_closed(self) -> bool:
        """Return whether the provider has been permanently closed."""
        return self._closed

    def _build_client(self) -> httpx.AsyncClient:
        """Construct an HTTPS client with bearer authentication and redirects disabled."""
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
        headers = {
            "Authorization": f"Bearer {self._config.api_key.get_secret_value()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        return httpx.AsyncClient(
            base_url=f"{self._config.base_url}/",
            headers=headers,
            timeout=timeout,
            limits=limits,
            trust_env=False,
            follow_redirects=False,
            transport=self._transport,
        )

    def _require_client(self) -> httpx.AsyncClient:
        """Return the active HTTP client or raise if closed or uninitialized."""
        if self._closed:
            raise ProviderUnavailableError(f"Provider '{self.provider_id}' has been closed.")
        if not self._initialized or self._client is None:
            raise ProviderUnavailableError(
                f"Provider '{self.provider_id}' is not initialized. Call initialize() first."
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
            raise ProviderTimeoutError(
                f"Cloud provider '{self.provider_id}' timed out requesting '{path}'."
            ) from exc
        except httpx.RequestError as exc:
            raise ProviderUnavailableError(
                f"Unable to reach cloud provider '{self.provider_id}'."
            ) from exc
        except RuntimeError as exc:
            raise ProviderUnavailableError(
                f"Provider '{self.provider_id}' HTTP client is closed."
            ) from exc

        self._raise_for_status(response, path, model_id=model_id)

        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderResponseError(
                f"Cloud provider '{self.provider_id}' returned invalid JSON for '{path}'."
            ) from exc

        if not isinstance(payload, dict):
            raise ProviderResponseError(
                f"Cloud provider '{self.provider_id}' returned non-object JSON for '{path}'."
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
        if status in (401, 403):
            raise ProviderAuthenticationError(
                f"Cloud provider '{self.provider_id}' rejected authentication (HTTP {status})."
            )
        if status == 404 and model_id is not None:
            raise ModelNotFoundError(
                f"Model '{model_id}' was not found on provider '{self.provider_id}'."
            )
        if status == 429:
            raise ProviderRateLimitError(
                f"Cloud provider '{self.provider_id}' rate-limited request to '{path}' (HTTP 429)."
            )
        if status >= 500:
            raise ProviderUnavailableError(
                f"Cloud provider '{self.provider_id}' returned HTTP {status} for '{path}'."
            )
        raise ProviderResponseError(
            f"Cloud provider '{self.provider_id}' returned HTTP {status} for '{path}'."
        )

    def _check_payload_error(
        self,
        payload: dict[str, Any],
        path: str,
        *,
        model_id: str | None = None,
    ) -> None:
        """Normalize explicit error objects embedded inside JSON payloads."""
        error_obj = payload.get("error")
        if error_obj is None:
            return

        if isinstance(error_obj, dict):
            message = str(error_obj.get("message") or error_obj.get("code") or "unknown error")
            code = str(error_obj.get("code") or "").lower()
        else:
            message = str(error_obj)
            code = ""

        lowered = message.lower()
        if model_id is not None and ("model_not_found" in code or "not found" in lowered):
            raise ModelNotFoundError(
                f"Model '{model_id}' was not found on provider '{self.provider_id}'."
            )
        safe_message = redact_secret_text(message, max_len=300)
        raise ProviderResponseError(
            f"Cloud provider '{self.provider_id}' reported an error on '{path}': {safe_message}."
        )

    @staticmethod
    def _serialize_messages(messages: tuple[Message, ...]) -> list[dict[str, str]]:
        return [{"role": m.role.value, "content": m.content} for m in messages]

    def _build_chat_payload(
        self,
        *,
        model_id: str,
        messages: tuple[Message, ...],
        parameters: GenerationParameters,
        stream: bool,
        response_format: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build a POST chat/completions payload omitting unset optional fields."""
        body: dict[str, Any] = {
            "model": model_id,
            "messages": self._serialize_messages(messages),
            "stream": stream,
        }
        if parameters.temperature is not None:
            body["temperature"] = parameters.temperature
        if parameters.top_p is not None:
            body["top_p"] = parameters.top_p
        if parameters.max_tokens is not None:
            body["max_tokens"] = parameters.max_tokens
        if parameters.stop_sequences:
            body["stop"] = list(parameters.stop_sequences)
        if parameters.seed is not None:
            body["seed"] = parameters.seed
        if response_format is not None:
            body["response_format"] = response_format
        return body

    @staticmethod
    def _parse_non_negative_int(value: Any, field_name: str) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ProviderResponseError(
                f"Cloud provider response contained invalid '{field_name}' token count."
            )
        return value

    def _parse_usage(self, payload: dict[str, Any]) -> TokenUsage | None:
        raw_usage = payload.get("usage")
        if raw_usage is None:
            return None
        if not isinstance(raw_usage, dict):
            raise ProviderResponseError("Cloud provider response contained non-object 'usage'.")

        input_tokens = self._parse_non_negative_int(raw_usage.get("prompt_tokens"), "prompt_tokens")
        output_tokens = self._parse_non_negative_int(
            raw_usage.get("completion_tokens"),
            "completion_tokens",
        )
        total_tokens = self._parse_non_negative_int(raw_usage.get("total_tokens"), "total_tokens")
        if total_tokens is None and input_tokens is not None and output_tokens is not None:
            total_tokens = input_tokens + output_tokens

        if input_tokens is None and output_tokens is None and total_tokens is None:
            return None

        return TokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
        )

    @staticmethod
    def _parse_choice(payload: dict[str, Any]) -> tuple[str, str | None]:
        """Extract assistant content and finish_reason from choices[0]."""
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ProviderResponseError(
                "Cloud provider chat response is missing a valid 'choices' entry."
            )

        choice = choices[0]
        message = choice.get("message")
        if not isinstance(message, dict):
            raise ProviderResponseError("Cloud provider chat choice is missing a 'message' object.")

        content = message.get("content")
        if not isinstance(content, str):
            raise ProviderResponseError(
                "Cloud provider chat message is missing a string 'content' field."
            )

        raw_finish = choice.get("finish_reason")
        if raw_finish is not None and not isinstance(raw_finish, str):
            raise ProviderResponseError(
                "Cloud provider chat choice contained a non-string 'finish_reason'."
            )
        finish_reason = (
            raw_finish.strip() if isinstance(raw_finish, str) and raw_finish.strip() else None
        )
        return content, finish_reason

    def _parse_models(self, payload: dict[str, Any]) -> tuple[ModelMetadata, ...]:
        raw_models = payload.get("data")
        if not isinstance(raw_models, list):
            raise ProviderResponseError(
                f"Cloud provider '{self.provider_id}' /models response is missing a 'data' list."
            )

        discovered: list[ModelMetadata] = []
        seen: set[str] = set()

        for entry in raw_models:
            if not isinstance(entry, dict):
                raise ProviderResponseError("Cloud provider /models contains a non-object entry.")
            raw_id = entry.get("id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise ProviderResponseError("Cloud provider /models entry is missing a valid 'id'.")
            model_id = raw_id.strip()
            if model_id in seen:
                continue
            seen.add(model_id)

            try:
                metadata = ModelMetadata(
                    provider_id=self.provider_id,
                    model_id=model_id,
                    display_name=model_id,
                    capabilities=self._MODEL_CAPABILITIES,
                )
            except ValidationError as exc:
                raise ProviderResponseError(
                    f"Cloud provider model '{model_id}' failed metadata validation."
                ) from exc

            discovered.append(metadata)

        return tuple(discovered)

    async def initialize(self) -> None:
        """Create the HTTPS client and optionally verify connectivity via GET models."""
        async with self._lifecycle_lock:
            if self._closed:
                raise ProviderUnavailableError(f"Provider '{self.provider_id}' has been closed.")
            if self._initialized:
                return

            client = self._build_client()
            committed = False
            try:
                if self._config.verify_on_initialize:
                    payload = await self._request_json(client, "GET", "models")
                    self._parse_models(payload)
                self._client = client
                self._initialized = True
                committed = True
            finally:
                if not committed:
                    await client.aclose()

    async def list_models(self) -> tuple[ModelMetadata, ...]:
        """List models advertised by the provider via GET models."""
        client = self._require_client()
        payload = await self._request_json(client, "GET", "models")
        return self._parse_models(payload)

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        """Generate one complete text response via POST chat/completions."""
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
            "chat/completions",
            json_body=body,
            model_id=request.model_id,
        )
        content, finish_reason = self._parse_choice(payload)
        return GenerationResponse(
            provider_id=self.provider_id,
            model_id=request.model_id,
            content=content,
            finish_reason=finish_reason,
            usage=self._parse_usage(payload),
        )

    def stream(self, request: GenerationRequest) -> AsyncIterator[StreamingChunk]:
        """Stream ordered response chunks via POST chat/completions SSE."""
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
        """Consume SSE data frames and emit ordered StreamingChunk objects."""
        index = 0
        saw_done = False
        last_finish_reason: str | None = None
        last_usage: TokenUsage | None = None

        try:
            async with client.stream(
                "POST",
                "chat/completions",
                json=body,
                headers={"Accept": "text/event-stream"},
            ) as response:
                if not 200 <= response.status_code < 300:
                    await response.aread()
                    self._raise_for_status(response, "chat/completions", model_id=model_id)

                async for raw_line in response.aiter_lines():
                    if self._closed:
                        raise ProviderUnavailableError(
                            f"Provider '{self.provider_id}' has been closed."
                        )
                    if not raw_line or raw_line.startswith(":"):
                        continue
                    if not raw_line.startswith("data:"):
                        continue

                    data = raw_line[5:].strip()
                    if not data:
                        continue
                    if data == "[DONE]":
                        saw_done = True
                        yield StreamingChunk(
                            provider_id=self.provider_id,
                            model_id=model_id,
                            index=index,
                            delta="",
                            is_final=True,
                            finish_reason=last_finish_reason or "stop",
                            usage=last_usage,
                        )
                        break

                    try:
                        payload = json.loads(data)
                    except ValueError as exc:
                        raise ProviderResponseError(
                            f"Cloud provider '{self.provider_id}' emitted invalid SSE JSON."
                        ) from exc

                    if not isinstance(payload, dict):
                        raise ProviderResponseError(
                            f"Cloud provider '{self.provider_id}' emitted non-object SSE JSON."
                        )

                    self._check_payload_error(payload, "chat/completions", model_id=model_id)

                    usage = self._parse_usage(payload)
                    if usage is not None:
                        last_usage = usage

                    choices = payload.get("choices")
                    if choices is None:
                        continue
                    if not isinstance(choices, list):
                        raise ProviderResponseError(
                            "Cloud provider SSE payload contained non-list 'choices'."
                        )
                    if not choices:
                        continue

                    choice = choices[0]
                    if not isinstance(choice, dict):
                        raise ProviderResponseError(
                            "Cloud provider SSE payload contained non-object choice."
                        )

                    raw_finish = choice.get("finish_reason")
                    if isinstance(raw_finish, str) and raw_finish.strip():
                        last_finish_reason = raw_finish.strip()

                    delta_obj = choice.get("delta")
                    if delta_obj is None:
                        continue
                    if not isinstance(delta_obj, dict):
                        raise ProviderResponseError(
                            "Cloud provider SSE choice contained non-object 'delta'."
                        )

                    content = delta_obj.get("content")
                    if content is None:
                        continue
                    if not isinstance(content, str):
                        raise ProviderResponseError(
                            "Cloud provider SSE delta contained non-string 'content'."
                        )
                    if content == "":
                        continue

                    yield StreamingChunk(
                        provider_id=self.provider_id,
                        model_id=model_id,
                        index=index,
                        delta=content,
                        is_final=False,
                    )
                    index += 1
        except asyncio.CancelledError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(
                f"Cloud provider '{self.provider_id}' streaming request timed out."
            ) from exc
        except httpx.RequestError as exc:
            raise ProviderUnavailableError(
                f"Unable to reach cloud provider '{self.provider_id}'."
            ) from exc
        except RuntimeError as exc:
            raise ProviderUnavailableError(
                f"Provider '{self.provider_id}' HTTP client is closed."
            ) from exc

        if not saw_done:
            raise ProviderResponseError(
                f"Cloud provider '{self.provider_id}' stream ended without [DONE]."
            )

    async def generate_structured(
        self,
        request: StructuredGenerationRequest,
    ) -> StructuredGenerationResponse:
        """Generate and validate a Pydantic response model via JSON Schema response_format."""
        client = self._require_client()
        response_format = {
            "type": "json_schema",
            "json_schema": {
                "name": request.response_model.__name__,
                "strict": True,
                "schema": request.response_model.model_json_schema(),
            },
        }
        body = self._build_chat_payload(
            model_id=request.model_id,
            messages=request.messages,
            parameters=request.parameters,
            stream=False,
            response_format=response_format,
        )
        payload = await self._request_json(
            client,
            "POST",
            "chat/completions",
            json_body=body,
            model_id=request.model_id,
        )
        raw_content, finish_reason = self._parse_choice(payload)

        try:
            validated_output = request.response_model.model_validate_json(raw_content)
        except ValidationError as exc:
            raise ProviderResponseError(
                f"Cloud provider '{self.provider_id}' structured output failed validation "
                f"for '{request.response_model.__name__}'."
            ) from exc

        return StructuredGenerationResponse(
            provider_id=self.provider_id,
            model_id=request.model_id,
            output=validated_output,
            finish_reason=finish_reason,
            usage=self._parse_usage(payload),
        )

    async def unload(self, model_id: str | None = None) -> None:
        """Cloud APIs do not support client-driven model unloading."""
        raise UnsupportedProviderCapabilityError(
            f"Cloud provider '{self.provider_id}' does not support model unloading."
        )

    async def close(self) -> None:
        """Close the HTTPS client and permanently prevent further operations."""
        async with self._lifecycle_lock:
            self._closed = True
            self._initialized = False
            client = self._client
            self._client = None
            if client is not None:
                await client.aclose()
