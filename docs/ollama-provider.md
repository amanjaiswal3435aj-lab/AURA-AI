# Ollama Provider

## Purpose

AURA's Ollama integration is a provider adapter behind the provider-neutral
`AIProvider` contract. Ollama-specific URLs, HTTP payloads, and response formats
must remain inside `aura.ai.providers.ollama`.

## Local-only configuration

`OllamaProviderConfig` is immutable and rejects non-loopback hosts. The default
endpoint is `http://127.0.0.1:11434`. A different local port may be configured,
but remote hosts, credentials, URL paths, query strings, and fragments are
rejected.

Timeouts and connection-pool limits are explicit and bounded. The defaults
allow a longer response-read window for local inference while keeping the
connection pool small.

## Lifecycle and side-effect boundaries

- Constructing configuration or `OllamaProvider` does not contact Ollama and
  does not allocate an HTTP client.
- Importing the provider package does not contact Ollama.
- AURA does not start the Ollama process.
- AURA does not pull, create, delete, or modify models.
- `await provider.initialize()` creates an isolated `httpx.AsyncClient`
  (`trust_env=False`, `follow_redirects=False`) and verifies reachability with
  `GET /api/version`.
- Failed or cancelled initialization attempts close the temporary client and
  leave the provider uninitialized so callers can retry explicitly.
- `await provider.close()` is idempotent and permanently prevents subsequent
  operations on that provider instance.
- Application `Settings` builds `OllamaProviderConfig` via
  `Settings.to_ollama_config()` and registers `OllamaProvider` lazily inside
  `Application.ai_manager` (M3.7).

## Implemented API surface (M3.3.2 + M3.4)

- `GET /api/version` — verified during `initialize()` and exposed through
  `server_version`.
- `GET /api/tags` — queried by `list_models()` and translated into immutable
  `ModelMetadata` objects.
- `POST /api/chat` (`stream=False`) — used by `generate()` with optional
  parameter translation (`temperature`, `top_p`, `max_tokens` -> `num_predict`,
  `stop_sequences` -> `stop`, `seed`) and token accounting.
- `POST /api/chat` (`stream=True`) — consumed as NDJSON by `stream()`, yielding
  ordered `StreamingChunk` items with preserved token whitespace and immediate
  `asyncio.CancelledError` propagation.
- `POST /api/chat` (`format=<json_schema>`) — used by `generate_structured()`,
  validating the returned JSON strictly against the caller's Pydantic model.
- `POST /api/chat` (`keep_alive=0`) and `GET /api/ps` — used by `unload()` to
  evict a named model or all currently resident local models from RAM.

## Error normalization

HTTP and transport failures are mapped deterministically into
`aura.ai.exceptions`:

- Timeouts -> `ProviderTimeoutError`
- Connection/network errors and HTTP 5xx -> `ProviderUnavailableError`
- HTTP 404 on model operations (or embedded model-not-found errors) ->
  `ModelNotFoundError`
- HTTP 401 / 403 -> `ProviderAuthenticationError`
- HTTP 429 -> `ProviderRateLimitError`
- Unexpected non-2xx statuses (including redirects), truncated streams,
  malformed JSON, or schema-validation failures -> `ProviderResponseError`
- `asyncio.CancelledError` propagates unchanged.

## Current implementation scope

- **M3.3.1:** Validated local-only `OllamaProviderConfig`, package boundaries,
  and configuration tests.
- **M3.3.2:** Read-only `OllamaProvider` adapter using `httpx`, runtime version
  verification, local model discovery, and error normalization.
- **M3.4:** Complete local generation, NDJSON streaming, Pydantic structured
  outputs, and explicit model unloading, plus contract whitespace preservation.
- **M3.5–M3.7:** Integrated with `AIProviderManager` retries/fallback,
  `Settings` validation, and `Application` lifecycle shutdown.
