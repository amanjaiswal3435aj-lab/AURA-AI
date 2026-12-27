"""Tiered local reflex router and latency-masking micro-cue selector."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from aura.core.config import DEFAULT_ROUTER_LOCAL_MODEL
from aura.routing.hybrid_router import RouteTarget

DEFAULT_REFLEX_LOCAL_MODEL = "gemma3:4b"
DEFAULT_CODER_LOCAL_MODEL = "qwen2.5-coder:7b"
DEFAULT_VISION_LOCAL_MODEL = "qwen3-vl:8b-instruct"


class ReflexTier(StrEnum):
    """Execution tier balancing sub-second latency against reasoning depth."""

    REFLEX = "reflex"
    CODER = "coder"
    VISION = "vision"
    CLOUD = "cloud"


@dataclass(frozen=True, slots=True)
class ReflexRouteResult:
    """Resolved model tier, backend target, privacy posture, and spoken micro-cue."""

    tier: ReflexTier
    target: RouteTarget
    model: str
    reason: str
    escalated: bool
    is_private: bool
    needs_tools: bool
    acknowledgment: str


_PRIVACY_KEYWORDS: tuple[str, ...] = (
    "password",
    "secret",
    "token",
    "api_key",
    "api key",
    "private key",
    "medical",
    "salary",
    "bank",
    "ssn",
    "otp",
    "aadhaar",
    "pan card",
)

_VISION_KEYWORDS: tuple[str, ...] = (
    "screenshot",
    "screen",
    "what's on my",
    "on my display",
    "image",
    "photo",
    "diagram",
    "chart",
    "ocr",
    "visual",
    "look at this",
)

_CODER_KEYWORDS: tuple[str, ...] = (
    "python",
    "pytest",
    "ruff",
    "traceback",
    "exception",
    "stack trace",
    "refactor",
    "debug",
    "function",
    "class ",
    "def ",
    "```",
    "git ",
    "sql",
    "regex",
    "algorithm",
    "powershell",
    "compile",
)

_COMPLEXITY_KEYWORDS: tuple[str, ...] = (
    "architect",
    "architecture",
    "distributed",
    "multi-file",
    "proof",
    "derive",
    "optimize",
    "benchmark",
    "compare in detail",
)

_TOOL_KEYWORDS: tuple[str, ...] = (
    "open ",
    "launch ",
    "search ",
    "find file",
    "check ",
    "run ",
    "list files",
    "email",
    "battery",
    "cpu",
    "ram",
    "volume",
    "brightness",
    "browser",
    "screenshot",
    "चेक",
    "बैटरी",
    "खोलो",
    "चलाओ",
)

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_HINGLISH_MARKERS: frozenset[str] = frozenset(
    {
        "kya",
        "kaise",
        "karo",
        "batao",
        "mera",
        "meri",
        "bhai",
        "nahi",
        "haan",
        "abhi",
        "kholo",
        "dikhao",
        "chalao",
        "samjhao",
        "madad",
        "thik",
        "theek",
        "aur",
        "yeh",
        "woh",
        "hai",
        "hain",
    }
)


def detect_prompt_script(text: str) -> str:
    """Detect whether text is Devanagari Hindi ('hi'), Roman Hinglish ('hinglish'), or 'en'."""
    if _DEVANAGARI_RE.search(text):
        return "hi"
    lowered = text.lower()
    words = set(re.findall(r"[a-z]+", lowered))
    hits = len(words & _HINGLISH_MARKERS)
    if hits >= 2 or "karo" in words or "batao" in words or "kholo" in words:
        return "hinglish"
    return "en"


def is_privacy_sensitive_prompt(prompt: str) -> bool:
    """Return True when the prompt references credentials or sensitive personal domains."""
    lowered = prompt.lower()
    return any(term in lowered for term in _PRIVACY_KEYWORDS)


def choose_acknowledgment(
    prompt: str,
    *,
    tier: ReflexTier,
    needs_tools: bool,
) -> str:
    """Return a concise, natural spoken micro-cue matching the prompt's language and script."""
    script = detect_prompt_script(prompt)
    if script == "hi":
        if needs_tools:
            return "अभी देख रहा हूँ।"
        if tier is ReflexTier.VISION:
            return "स्क्रीन देख रहा हूँ।"
        if tier is ReflexTier.CODER:
            return "कोड चेक कर रहा हूँ।"
        return "एक सेकंड, देखता हूँ।"
    if script == "hinglish":
        if needs_tools:
            return "Abhi check kar raha hoon."
        if tier is ReflexTier.VISION:
            return "Screen dekh raha hoon."
        if tier is ReflexTier.CODER:
            return "Code dekh raha hoon."
        return "Ek second, dekhta hoon."
    if needs_tools:
        return "On it—checking now."
    if tier is ReflexTier.VISION:
        return "Taking a look at that."
    if tier is ReflexTier.CODER:
        return "Checking the code now."
    return "One moment."


def select_available_model(desired: str, available_models: Sequence[str]) -> str:
    """Pick desired model if available, otherwise fall back gracefully among installed tags."""
    if not available_models:
        return desired
    avail_set = {m.strip(): m.strip() for m in available_models if m.strip()}
    if desired in avail_set:
        return avail_set[desired]
    desired_base = desired.split(":", 1)[0].lower()
    for name in avail_set:
        if name.lower().startswith(desired_base):
            return name
    for preferred in (
        DEFAULT_REFLEX_LOCAL_MODEL,
        DEFAULT_ROUTER_LOCAL_MODEL,
        DEFAULT_CODER_LOCAL_MODEL,
        DEFAULT_VISION_LOCAL_MODEL,
    ):
        if preferred in avail_set:
            return avail_set[preferred]
    return next(iter(avail_set.values()))


class ReflexRouter:
    """Fast local-first tiered model router (Reflex / Coder / Vision / Cloud)."""

    def __init__(
        self,
        *,
        reflex_model: str = DEFAULT_REFLEX_LOCAL_MODEL,
        coder_model: str = DEFAULT_CODER_LOCAL_MODEL,
        vision_model: str = DEFAULT_VISION_LOCAL_MODEL,
        cloud_model: str = "gpt-4o",
        cloud_enabled: bool = True,
        reflex_char_threshold: int = 120,
        complexity_char_threshold: int = 280,
    ) -> None:
        self.reflex_model = reflex_model
        self.coder_model = coder_model
        self.vision_model = vision_model
        self.cloud_model = cloud_model
        self.cloud_enabled = cloud_enabled
        self.reflex_char_threshold = max(30, reflex_char_threshold)
        self.complexity_char_threshold = max(80, complexity_char_threshold)

    def decide(
        self,
        prompt: str,
        *,
        is_online: bool = False,
        require_local_only: bool = False,
        has_image: bool = False,
        available_local_models: Sequence[str] = (),
    ) -> ReflexRouteResult:
        """Classify a prompt in sub-millisecond time without making any network calls."""
        cleaned = (prompt or "").strip()
        lowered = cleaned.lower()
        is_private = require_local_only or is_privacy_sensitive_prompt(cleaned)
        needs_tools = any(term in lowered for term in _TOOL_KEYWORDS)
        wants_vision = has_image or any(term in lowered for term in _VISION_KEYWORDS)
        wants_coder = any(term in lowered for term in _CODER_KEYWORDS)
        is_complex = any(term in lowered for term in _COMPLEXITY_KEYWORDS) or (
            len(cleaned) >= self.complexity_char_threshold
        )

        if wants_vision:
            tier = ReflexTier.VISION
            model = select_available_model(self.vision_model, available_local_models)
            return ReflexRouteResult(
                tier=tier,
                target=RouteTarget.LOCAL_OLLAMA,
                model=model,
                reason="vision_task_local_vl",
                escalated=False,
                is_private=is_private,
                needs_tools=needs_tools,
                acknowledgment=choose_acknowledgment(cleaned, tier=tier, needs_tools=needs_tools),
            )

        if is_private:
            tier = ReflexTier.CODER if wants_coder else ReflexTier.REFLEX
            desired = self.coder_model if wants_coder else self.reflex_model
            model = select_available_model(desired, available_local_models)
            return ReflexRouteResult(
                tier=tier,
                target=RouteTarget.LOCAL_OLLAMA,
                model=model,
                reason="privacy_gate_local_only",
                escalated=False,
                is_private=True,
                needs_tools=needs_tools,
                acknowledgment=choose_acknowledgment(cleaned, tier=tier, needs_tools=needs_tools),
            )

        if is_complex and is_online and self.cloud_enabled:
            tier = ReflexTier.CLOUD
            return ReflexRouteResult(
                tier=tier,
                target=RouteTarget.CLOUD,
                model=self.cloud_model,
                reason="complex_online_escalation",
                escalated=True,
                is_private=False,
                needs_tools=needs_tools,
                acknowledgment=choose_acknowledgment(cleaned, tier=tier, needs_tools=needs_tools),
            )

        if wants_coder:
            tier = ReflexTier.CODER
            model = select_available_model(self.coder_model, available_local_models)
            return ReflexRouteResult(
                tier=tier,
                target=RouteTarget.LOCAL_OLLAMA,
                model=model,
                reason="local_coder_specialization",
                escalated=False,
                is_private=False,
                needs_tools=needs_tools,
                acknowledgment=choose_acknowledgment(cleaned, tier=tier, needs_tools=needs_tools),
            )

        if len(cleaned) <= self.reflex_char_threshold and not is_complex:
            reason = "fast_local_reflex"
        else:
            reason = "local_default_offline_or_cloud_disabled"
        tier = ReflexTier.REFLEX
        model = select_available_model(self.reflex_model, available_local_models)
        return ReflexRouteResult(
            tier=tier,
            target=RouteTarget.LOCAL_OLLAMA,
            model=model,
            reason=reason,
            escalated=False,
            is_private=False,
            needs_tools=needs_tools,
            acknowledgment=choose_acknowledgment(cleaned, tier=tier, needs_tools=needs_tools),
        )


def unload_ollama_model(
    model: str,
    base_url: str = "http://127.0.0.1:11434",
    timeout: float = 5.0,
) -> bool:
    """Ask Ollama to immediately evict a model from RAM/VRAM (keep_alive=0)."""
    import json
    import urllib.request

    if not model:
        return False
    payload = json.dumps({"model": model, "keep_alive": 0}).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/generate",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            return True
    except Exception:
        return False


def list_loaded_ollama_models(
    base_url: str = "http://127.0.0.1:11434",
    timeout: float = 3.0,
) -> list[str]:
    """Return model names currently loaded in Ollama RAM/VRAM via /api/ps."""
    import json
    import urllib.request

    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/ps",
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return []
    models = data.get("models", []) if isinstance(data, dict) else []
    names: list[str] = []
    for entry in models:
        if isinstance(entry, dict):
            name = entry.get("name") or entry.get("model")
            if isinstance(name, str) and name:
                names.append(name)
    return names


def switch_ollama_model(
    current_model: str | None,
    target_model: str,
    base_url: str = "http://127.0.0.1:11434",
) -> str:
    """Evict every loaded model except target_model using /api/ps truth."""
    to_evict: set[str] = set(list_loaded_ollama_models(base_url=base_url))
    if current_model:
        to_evict.add(current_model)
    for loaded in sorted(to_evict):
        if loaded != target_model:
            unload_ollama_model(loaded, base_url=base_url)
    return target_model


def unload_all_ollama_models(
    base_url: str = "http://127.0.0.1:11434",
    timeout: float = 2.0,
) -> list[str]:
    """Evict every model currently loaded in Ollama RAM/VRAM via /api/ps."""
    unloaded: list[str] = []
    for name in list_loaded_ollama_models(base_url=base_url, timeout=timeout):
        if unload_ollama_model(name, base_url=base_url, timeout=timeout):
            unloaded.append(name)
    return unloaded


def wait_for_ollama_eviction(
    excluded_model: str = "",
    base_url: str = "http://127.0.0.1:11434",
    *,
    timeout: float = 5.0,
    poll_interval: float = 0.1,
) -> bool:
    """Poll /api/ps until no model other than excluded_model remains resident."""
    import time

    deadline = time.monotonic() + max(0.0, timeout)
    probe_timeout = min(3.0, max(0.5, timeout if timeout > 0 else 1.0))
    while True:
        loaded = list_loaded_ollama_models(base_url=base_url, timeout=probe_timeout)
        remaining = [name for name in loaded if name != excluded_model]
        if not remaining:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(max(0.02, poll_interval))


def load_ollama_model(
    model: str,
    base_url: str = "http://127.0.0.1:11434",
    *,
    keep_alive: int | str = -1,
    timeout: float = 120.0,
    num_ctx: int | None = None,
) -> bool:
    """Preload a local Ollama model into RAM/VRAM with keep_alive=-1 (Forever)."""
    import json
    import logging
    import urllib.request

    log = logging.getLogger(__name__)
    cleaned = model.strip()
    if not cleaned:
        return False

    body: dict[str, object] = {
        "model": cleaned,
        "prompt": "",
        "stream": False,
        "keep_alive": keep_alive,
    }
    if num_ctx is not None:
        body["options"] = {"num_ctx": int(num_ctx)}

    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/generate",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            log.info("Preloaded Ollama model %s (keep_alive=%s)", cleaned, keep_alive)
            return True
    except Exception as exc:
        log.warning(
            "Failed to preload Ollama model %s at %s: %s",
            cleaned,
            base_url,
            exc,
        )
        return False
