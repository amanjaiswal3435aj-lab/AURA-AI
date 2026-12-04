# Cloud AI Providers

## Purpose

AURA is local-first, with optional cloud inference behind the same
provider-neutral `AIProvider` contract. Vendor HTTP formats and credentials
remain strictly inside `aura.ai.providers.<vendor>`.

## OpenAI-compatible adapter (`aura.ai.providers.openai_compatible`)

`OpenAICompatibleProvider` supports any HTTPS OpenAI-compatible chat-completions
endpoint (such as OpenAI, Gemini's OpenAI-compatible API, Groq, or OpenRouter)
using `httpx` with no additional vendor SDK dependency.

### Security controls

- `OpenAICompatibleConfig` requires `https://` and rejects embedded URL
  credentials, query strings, and fragments.
- `api_key` is stored as a Pydantic `SecretStr` and redacted from `repr()`,
  `str()`, and normalized error messages.
- HTTP redirects are disabled (`follow_redirects=False`) so bearer tokens cannot
  be forwarded to third-party hosts.
- Cross-provider fallback from local Ollama to a cloud provider is blocked by
  default in `AIProviderManager` unless `FallbackPolicy(allow_cross_provider=True)`
  is explicitly configured.

### Implemented capabilities

- `list_models()` (`GET models`)
- `generate()` (`POST chat/completions`)
- `stream()` (`POST chat/completions` SSE with preserved token whitespace and
  `asyncio.CancelledError` propagation)
- `generate_structured()` (`response_format: json_schema` + strict Pydantic
  validation)
- `unload()` raises `UnsupportedProviderCapabilityError` (cloud APIs manage
  model residency remotely)
