# AI Provider Management

## Purpose

`AIProviderManager` manages provider adapters, explicitly registered model
metadata, resilient execution (bounded retries, deadlines, and explicit safe
fallback), and provider shutdown cleanup.

## Provider and model registration

Registering a provider validates its structural `AIProvider` contract and
unique identifier without initializing it. Model metadata is registered
explicitly against an existing provider and validated against provider
capabilities. Selection and default configuration perform no I/O.

## Explicit initialization and cleanup

Call `await manager.initialize_provider(provider_id)` or
`await manager.initialize_selected_provider()` directly, or invoke
`generate()`, `stream()`, or `generate_structured()`, which coalesce lazy
initialization safely per provider.

- `await manager.unload_provider(provider_id, model_id=None)` evicts loaded
  models when supported and initialized.
- `await manager.close_provider(provider_id)` and `await manager.close_all()`
  release provider resources and clear initialized state; `close_all()` closes
  remaining providers even if one raises an error.

## Resilience and safe fallback (M3.5)

- **Retries (`RetryPolicy`):** Bounded (`max_attempts` 1–5) exponential backoff
  for transient failures only (`ProviderTimeoutError`,
  `ProviderUnavailableError`, `ProviderRateLimitError`). Configuration,
  authentication, model-not-found, capability, and response errors fail fast.
- **Deadlines:** Optional per-call `timeout_seconds` converts elapsed deadlines
  into `ProviderTimeoutError`.
- **Fallback (`FallbackPolicy`):** Disabled by default. Requires explicit
  registered `FallbackTarget` entries and blocks cross-provider failover unless
  `allow_cross_provider=True` is explicitly configured.
- **Stream safety:** Retries and fallback on `stream()` apply only before chunk
  0 is yielded; mid-stream errors propagate immediately without splicing output.

## Application lifecycle integration (M3.6–M3.7)

`AIProviderManager` implements `LifecycleComponent`:

- `start()` remains strictly lazy and performs no network calls or model loads.
- `stop()` delegates to `close_all()` to close active provider HTTP clients.
- `Application` registers `AIProviderManager` after `SessionManager` and before
  `TaskManager` so in-flight background tasks drain before provider connections
  close during shutdown.

## Boundaries

- No model loading during registration or selection.
- No automatic model discovery or implicit cloud failover.
- Provider output remains untrusted and cannot authorize application actions.

## Monotonic Deadlines & Stale Model Reconciliation

`AIProviderManager` enforces one overall monotonic deadline across `initialize_provider()`, generation/streaming, retry backoff, fallback targets, and model discovery. Successful discovery marks removed models unavailable via `is_model_available()` without erasing metadata during failed discovery.
