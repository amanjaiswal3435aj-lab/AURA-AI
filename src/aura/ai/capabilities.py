"""Provider and model capability metadata."""

from pydantic import BaseModel, ConfigDict, Field


class ProviderCapabilities(BaseModel):
    """Explicit feature support advertised by an AI provider."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text_generation: bool = True
    streaming: bool = False
    structured_output: bool = False
    model_listing: bool = False
    model_unloading: bool = False


class ModelMetadata(BaseModel):
    """Provider-neutral descriptive metadata for one model."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    provider_id: str = Field(min_length=1, max_length=100)
    model_id: str = Field(min_length=1, max_length=200)
    display_name: str | None = Field(default=None, max_length=200)
    context_window: int | None = Field(default=None, gt=0)
    max_output_tokens: int | None = Field(default=None, gt=0)
    capabilities: ProviderCapabilities = Field(default_factory=ProviderCapabilities)
