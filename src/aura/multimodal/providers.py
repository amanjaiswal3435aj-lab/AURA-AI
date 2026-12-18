"""Official-API local and cloud multimodal vision provider adapters for Phase 14B."""

from __future__ import annotations

import base64
import json
from typing import Any
from urllib.parse import urlparse

import httpx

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
        ui_items = tuple(
            DetectedUiElement.model_validate(item)
            for item in parsed.get("ui_elements", ())
            if isinstance(item, dict)
        )
        err_items = tuple(
            DetectedErrorFinding.model_validate(item)
            for item in parsed.get("error_findings", ())
            if isinstance(item, dict)
        )
        fix_items = tuple(
            ProposedFixAction.model_validate(
                {
                    **item,
                    "action_id": item.get("action_id") or f"fix-{request.request_id}",
                    "requires_approval": True,
                    "approved": False,
                    "executed": False,
                }
            )
            for item in parsed.get("proposed_fixes", ())
            if isinstance(item, dict)
        )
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
        async with httpx.AsyncClient(
            timeout=self._timeout,
            follow_redirects=False,
            transport=self._transport,
        ) as client:
            resp = await client.post(f"{self._base_url}/api/chat", json=payload)
            resp.raise_for_status()
            data = resp.json()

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
            resp.raise_for_status()
            data = resp.json()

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
