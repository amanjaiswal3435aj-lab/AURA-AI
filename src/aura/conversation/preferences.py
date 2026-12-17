"""Configurable user response preferences compiled into system instructions."""

from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


class ResponseVerbosity(StrEnum):
    """Preferred answer length and detail level."""

    CONCISE = "concise"
    BALANCED = "balanced"
    DETAILED = "detailed"


class ResponseTone(StrEnum):
    """Preferred conversational tone."""

    NEUTRAL = "neutral"
    DIRECT = "direct"
    FRIENDLY = "friendly"
    TECHNICAL = "technical"


class ResponseFormat(StrEnum):
    """Preferred output structure."""

    PROSE = "prose"
    BULLETS = "bullets"
    STEP_BY_STEP = "step_by_step"
    MARKDOWN = "markdown"


OptionalNote = (
    Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)] | None
)


class ResponsePreferences(BaseModel):
    """Immutable, user-configurable response formatting and style preferences."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        str_strip_whitespace=True,
        validate_default=True,
    )

    verbosity: ResponseVerbosity = ResponseVerbosity.BALANCED
    tone: ResponseTone = ResponseTone.DIRECT
    output_format: ResponseFormat = ResponseFormat.MARKDOWN
    language: str = Field(default="English", min_length=2, max_length=60)
    include_code_examples: bool = False
    ask_clarifying_questions_when_ambiguous: bool = True
    custom_instructions: OptionalNote = None

    def to_system_instructions(self, *, spoken: bool = False) -> str:
        """Compile preferences into concise, deterministic prompt guidance."""
        verbosity_rules = {
            ResponseVerbosity.CONCISE: "Keep responses brief and to the point.",
            ResponseVerbosity.BALANCED: "Balance clarity and completeness without fluff.",
            ResponseVerbosity.DETAILED: "Provide thorough explanations with key details.",
        }
        tone_rules = {
            ResponseTone.NEUTRAL: "Use an objective, neutral tone.",
            ResponseTone.DIRECT: "Use a direct, practical peer tone.",
            ResponseTone.FRIENDLY: "Use a warm, supportive tone.",
            ResponseTone.TECHNICAL: "Use precise technical terminology.",
        }
        format_rules = {
            ResponseFormat.PROSE: "Respond in clear paragraphs.",
            ResponseFormat.BULLETS: "Organize key points as concise bullet lists.",
            ResponseFormat.STEP_BY_STEP: "Present procedures as numbered steps.",
            ResponseFormat.MARKDOWN: "Use clean Markdown formatting when helpful.",
        }

        if spoken:
            lines = [
                "Response preferences (spoken voice turn):",
                f"- Tone: {tone_rules[self.tone]}",
            ]
            if self.language.strip().lower() != "english":
                lines.append(f"- Language override: Respond in {self.language}.")
        else:
            lines = [
                "Response preferences:",
                f"- Language: Respond in {self.language}.",
                f"- Verbosity: {verbosity_rules[self.verbosity]}",
                f"- Tone: {tone_rules[self.tone]}",
                f"- Format: {format_rules[self.output_format]}",
            ]
            if self.include_code_examples:
                lines.append("- Examples: Include runnable code examples when relevant.")
        if self.ask_clarifying_questions_when_ambiguous:
            lines.append(
                "- Clarification: If a request is ambiguous or missing critical details, "
                "ask one brief clarifying question before guessing."
            )
        if self.custom_instructions:
            lines.append(f"- Additional user preference: {self.custom_instructions}")
        return "\n".join(lines)
