"""Phase 14 multimodal intelligence package."""

from aura.multimodal.contracts import (
    DetectedErrorFinding,
    DetectedUiElement,
    ImageInputRecord,
    ImagePrivacyLevel,
    ImageSourceKind,
    MultimodalAuditEntry,
    MultimodalConfig,
    ProposedFixAction,
    ProviderLocality,
    VisionAnalysisRequest,
    VisionAnalysisResult,
    VisionProviderSpec,
    VisualTaskKind,
)
from aura.multimodal.engine import MultimodalEngine
from aura.multimodal.pdf_vision import analyze_pdf_page_file, extract_pdf_page_images
from aura.multimodal.privacy import (
    MultimodalInputError,
    MultimodalPrivacyError,
    classify_image_privacy,
    detect_mime_and_dimensions,
    is_locality_allowed_for_image,
    load_approved_image_file,
    validate_image_bytes,
)
from aura.multimodal.providers import (
    MultimodalProviderError,
    OllamaVisionProvider,
    OpenAICompatibleVisionProvider,
    validate_cloud_vision_url,
    validate_local_ollama_url,
)
from aura.multimodal.router import (
    LocalHeuristicVisionProvider,
    MultimodalProviderRouter,
    VisionProvider,
    VisionProviderResponse,
)

__all__ = [
    "DetectedErrorFinding",
    "DetectedUiElement",
    "ImageInputRecord",
    "ImagePrivacyLevel",
    "ImageSourceKind",
    "LocalHeuristicVisionProvider",
    "MultimodalAuditEntry",
    "MultimodalConfig",
    "MultimodalEngine",
    "MultimodalInputError",
    "MultimodalPrivacyError",
    "MultimodalProviderError",
    "MultimodalProviderRouter",
    "OllamaVisionProvider",
    "OpenAICompatibleVisionProvider",
    "ProposedFixAction",
    "ProviderLocality",
    "VisionAnalysisRequest",
    "VisionAnalysisResult",
    "VisionProvider",
    "VisionProviderResponse",
    "VisionProviderSpec",
    "VisualTaskKind",
    "analyze_pdf_page_file",
    "classify_image_privacy",
    "detect_mime_and_dimensions",
    "extract_pdf_page_images",
    "is_locality_allowed_for_image",
    "load_approved_image_file",
    "validate_cloud_vision_url",
    "validate_image_bytes",
    "validate_local_ollama_url",
]
