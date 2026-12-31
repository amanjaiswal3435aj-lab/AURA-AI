"""Official-API local and cloud multimodal vision provider adapters for Phase 14B."""

from __future__ import annotations

import base64
import json
import logging
from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic import ValidationError

from aura.multimodal.contracts import (
    DetectedErrorFinding,
    DetectedUiElement,
    ProposedFixAction,
    ProviderLocality,
    VisionAnalysisRequest,
    VisionProviderSpec,
)
from aura.multimodal.router import VisionProviderResponse

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class MultimodalProviderError(RuntimeError):
    """Raised when a vision provider is unreachable, misconfigured, or missing its model."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        model_missing: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.model_missing = model_missing


def _extract_http_error_detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                return str(err.get("message") or err)[:240]
            if err:
                return str(err)[:240]
    except ValueError:
        logging.getLogger(__name__).debug("Failed to parse JSON error body", exc_info=True)
    return (resp.text or resp.reason_phrase or f"HTTP {resp.status_code}").strip()[:240]


def validate_local_ollama_url(base_url: str) -> str:
    """Enforce plain HTTP loopback-only URL for local Ollama vision inference."""
    cleaned = base_url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme != "http" or not parsed.hostname:
        raise ValueError(f"Local Ollama vision URL must use http loopback: {base_url}")
    if parsed.hostname.lower() not in _LOOPBACK_HOSTS:
        raise ValueError(f"Local Ollama vision URL must target loopback host: {base_url}")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Credentials, query, or fragment are forbidden in Ollama URL.")
    return cleaned


def validate_cloud_vision_url(base_url: str) -> str:
    """Enforce strict HTTPS URL without embedded credentials for cloud vision APIs."""
    cleaned = base_url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"Cloud vision endpoint must use HTTPS: {base_url}")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Credentials, query, or fragment are forbidden in cloud vision URL.")
    return cleaned


def _parse_structured_vision_text(
    raw_text: str,
    request: VisionAnalysisRequest,
    *,
    metadata: dict[str, Any],
) -> VisionProviderResponse:
    """Parse optional JSON vision output into structured UI/error/fix models safely."""
    text = raw_text.strip()
    candidate = text
    if candidate.startswith("```"):
        lines = candidate.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            candidate = "\n".join(lines[1:-1]).strip()

    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        parsed = None

    if isinstance(parsed, dict) and isinstance(parsed.get("answer"), str):
        ui_list: list[DetectedUiElement] = []
        raw_ui = parsed.get("ui_elements")
        if isinstance(raw_ui, list):
            for item in raw_ui:
                if isinstance(item, dict):
                    try:
                        ui_list.append(DetectedUiElement.model_validate(item))
                    except ValidationError:
                        continue

        err_list: list[DetectedErrorFinding] = []
        raw_errs = parsed.get("error_findings")
        if isinstance(raw_errs, list):
            for item in raw_errs:
                if isinstance(item, dict):
                    try:
                        err_list.append(DetectedErrorFinding.model_validate(item))
                    except ValidationError:
                        continue

        fix_list: list[ProposedFixAction] = []
        raw_fixes = parsed.get("proposed_fixes")
        if isinstance(raw_fixes, list):
            for item in raw_fixes:
                if isinstance(item, dict):
                    try:
                        fix_list.append(
                            ProposedFixAction.model_validate(
                                {
                                    **item,
                                    "action_id": (
                                        item.get("action_id") or f"fix-{request.request_id}"
                                    ),
                                    "requires_approval": True,
                                    "approved": False,
                                    "executed": False,
                                }
                            )
                        )
                    except ValidationError:
                        continue

        ui_items = tuple(ui_list)
        err_items = tuple(err_list)
        fix_items = tuple(fix_list)
        spoken = parsed.get("spoken_summary")
        return VisionProviderResponse(
            answer=parsed["answer"],
            spoken_summary=spoken if isinstance(spoken, str) else parsed["answer"][:240],
            ui_elements=ui_items,
            error_findings=err_items,
            proposed_fixes=fix_items,
            metadata=metadata,
        )

    return VisionProviderResponse(
        answer=text or "No visual analysis text returned.",
        spoken_summary=(text or "No visual analysis text returned.")[:240],
        metadata=metadata,
    )


class OllamaVisionProvider:
    """Local Ollama multimodal adapter sending base64 images strictly to loopback."""

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:11434",
        model_name: str = "qwen3-vl:8b-instruct",
        provider_id: str = "ollama_local_vision",
        priority: int = 10,
        timeout_seconds: float = 180.0,
        num_ctx: int | None = 4096,
        think: bool | None = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = validate_local_ollama_url(base_url)
        self._timeout = timeout_seconds
        self._num_ctx = num_ctx
        self._think = think
        self._transport = transport
        self._spec = VisionProviderSpec(
            provider_id=provider_id,
            model_name=model_name,
            locality=ProviderLocality.LOCAL,
            priority=priority,
        )

    @property
    def spec(self) -> VisionProviderSpec:
        return self._spec

    async def analyze(
        self,
        request: VisionAnalysisRequest,
        image_bytes: bytes,
    ) -> VisionProviderResponse:
        if len(image_bytes) > self._spec.max_image_bytes:
            raise MultimodalProviderError(
                f"Image size {len(image_bytes)} bytes exceeds Ollama vision limit "
                f"({self._spec.max_image_bytes} bytes)."
            )
        img_b64 = base64.b64encode(image_bytes).decode("ascii")
        payload = {
            "model": self._spec.model_name,
            "stream": False,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Analyze the provided visual input accurately. "
                        "Never assume unobserved UI elements or execute actions."
                    ),
                },
                {
                    "role": "user",
                    "content": request.prompt,
                    "images": [img_b64],
                },
            ],
        }
        if self._num_ctx is not None:
            payload["options"] = {"num_ctx": self._num_ctx}
        if self._think is not None:
            payload["think"] = self._think
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout,
                follow_redirects=False,
                transport=self._transport,
            ) as client:
                resp = await client.post(f"{self._base_url}/api/chat", json=payload)
                if resp.status_code >= 400:
                    detail = _extract_http_error_detail(resp)
                    is_missing = resp.status_code == 404 or "not found" in detail.lower()
                    if is_missing:
                        raise MultimodalProviderError(
                            f"Local Ollama vision model '{self._spec.model_name}' is not "
                            f"installed ({detail}). Run 'ollama pull {self._spec.model_name}' "
                            "or configure an installed vision model.",
                            status_code=resp.status_code,
                            model_missing=True,
                        )
                    raise MultimodalProviderError(
                        f"Local Ollama vision failed (HTTP {resp.status_code}): {detail}",
                        status_code=resp.status_code,
                    )
                try:
                    data = resp.json()
                except ValueError as exc:
                    raise MultimodalProviderError(
                        "Local Ollama vision returned invalid JSON."
                    ) from exc
        except MultimodalProviderError:
            raise
        except httpx.TimeoutException as exc:
            raise MultimodalProviderError(
                f"Local Ollama vision timed out for model '{self._spec.model_name}'."
            ) from exc
        except httpx.RequestError as exc:
            raise MultimodalProviderError(
                f"Local Ollama vision service at {self._base_url} is unreachable: {exc}"
            ) from exc

        msg = data.get("message") if isinstance(data, dict) else None
        content = msg.get("content", "") if isinstance(msg, dict) else ""
        return _parse_structured_vision_text(
            str(content),
            request,
            metadata={"backend": "ollama", "endpoint": f"{self._base_url}/api/chat"},
        )


class OpenAICompatibleVisionProvider:
    """Opt-in HTTPS cloud multimodal adapter using OpenAI-compatible chat/completions."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model_name: str,
        provider_id: str = "cloud_openai_vision",
        priority: int = 20,
        timeout_seconds: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("Cloud vision api_key must not be blank.")
        self._base_url = validate_cloud_vision_url(base_url)
        self._api_key = api_key.strip()
        self._timeout = timeout_seconds
        self._transport = transport
        self._spec = VisionProviderSpec(
            provider_id=provider_id,
            model_name=model_name,
            locality=ProviderLocality.CLOUD,
            priority=priority,
        )

    @property
    def spec(self) -> VisionProviderSpec:
        return self._spec

    async def analyze(
        self,
        request: VisionAnalysisRequest,
        image_bytes: bytes,
    ) -> VisionProviderResponse:
        img_b64 = base64.b64encode(image_bytes).decode("ascii")
        data_uri = f"data:{request.image.mime_type};base64,{img_b64}"
        payload = {
            "model": self._spec.model_name,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": request.prompt},
                        {"type": "image_url", "image_url": {"url": data_uri}},
                    ],
                }
            ],
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "application/json",
        }
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout,
                follow_redirects=False,
                transport=self._transport,
            ) as client:
                resp = await client.post(
                    f"{self._base_url}/chat/completions",
                    json=payload,
                    headers=headers,
                )
                if resp.status_code >= 400:
                    detail = _extract_http_error_detail(resp)
                    raise MultimodalProviderError(
                        f"Cloud vision request failed (HTTP {resp.status_code}): {detail}",
                        status_code=resp.status_code,
                        model_missing=resp.status_code == 404,
                    )
                try:
                    data = resp.json()
                except ValueError as exc:
                    raise MultimodalProviderError("Cloud vision returned invalid JSON.") from exc
        except MultimodalProviderError:
            raise
        except httpx.TimeoutException as exc:
            raise MultimodalProviderError(
                f"Cloud vision timed out for model '{self._spec.model_name}'."
            ) from exc
        except httpx.RequestError as exc:
            raise MultimodalProviderError(f"Cloud vision endpoint is unreachable: {exc}") from exc

        choices = data.get("choices", []) if isinstance(data, dict) else []
        content = ""
        if choices and isinstance(choices[0], dict):
            message = choices[0].get("message")
            if isinstance(message, dict):
                content = str(message.get("content", ""))

        return _parse_structured_vision_text(
            content,
            request,
            metadata={"backend": "openai_compatible_cloud", "model": self._spec.model_name},
        )


async def close_multimodal_providers(router: object) -> None:
    """Close pooled HTTP clients across multimodal providers if present."""
    for attr in ("_providers", "_provider_map", "providers"):
        collection = getattr(router, attr, None)
        if isinstance(collection, dict):
            items = collection.values()
        elif isinstance(collection, (list, tuple, set)):
            items = collection
        else:
            continue
        for item in items:
            aclose = getattr(item, "aclose", None)
            if callable(aclose):
                await aclose()
