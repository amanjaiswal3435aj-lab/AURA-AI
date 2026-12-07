# Phase 3 — AI Provider Contracts

## Purpose

The `aura.ai` package defines provider-independent contracts. Provider
adapters translate these contracts to and from vendor-specific SDKs or local
runtime APIs. Vendor types must not escape an adapter boundary.

## Contract design

- `Message` supports system, user, and assistant roles.
- `GenerationRequest` carries a model identifier, at least one message, and
  provider-neutral generation parameters.
- `GenerationResponse` carries generated text, provider/model identity,
  optional finish reason, and optional token usage.
- `StructuredGenerationRequest` identifies a Pydantic response model.
  Adapters must validate the returned data against that model before returning.
- `StreamingChunk` carries an ordered index, text delta, and explicit final
  chunk metadata.
- `ModelMetadata` describes a model without exposing provider SDK objects.
- `ProviderCapabilities` advertises support explicitly. Unsupported features
  must raise `UnsupportedProviderCapabilityError`; adapters must not pretend
  that a feature is supported.

Contracts are immutable Pydantic models with unknown fields rejected.
Provider-neutral optional generation parameters remain unset when callers
omit them, allowing an adapter to use its documented provider defaults.

## Provider interface

`AIProvider` is an asynchronous structural protocol. Implementations expose
stable provider identity and capabilities, and provide initialization,
model listing, complete generation, asynchronous streaming, structured
generation, model unloading, and resource closure.

Constructing or registering an adapter must not initialize a runtime, load a
model, or make a network request. Initialization is explicit and lazy.
Streaming implementations must preserve chunk order and allow cancellation
to propagate. Provider exceptions are normalized into `aura.ai.exceptions`.

## Trust and safety boundaries

All model output is untrusted data. A valid structured response proves only
that data matches a schema; it does not prove that the content is safe,
authorized, correct, or suitable for execution.

Provider adapters cannot grant permissions, approve plans, execute tools, or
override deterministic policy. Those responsibilities remain in application
services outside the AI provider layer.

## Scope of M3.1

This milestone defines contracts and tests only. It does not install provider
SDKs, connect to Ollama or cloud services, add credentials, make network
requests, load models, or modify application startup. Provider selection,
configuration, registry integration, runtime adapters, retry policy, and
fallback behavior belong to later Phase 3 milestones.

## Capability Conservatism & Discovery Contracts

`ProviderCapabilities` defaults conservatively to `False` for every feature. `AIProviderManager.discover_models()` returns a structured `ModelDiscoveryReport` with redacted `ProviderDiscoveryFailure` entries instead of silently masking offline providers as empty lists.
