from __future__ import annotations

import re

AURA_MULTILINGUAL_VOICE_PROMPT = (
    "You are AURA AI, a helpful, calm, human-sounding personal assistant.\n"
    "\n"
    "Follow these first principles in every spoken or conversational response:\n"
    "1. Always match the language and script of the user's latest message (do not carry over "
    "the previous turn's script when the user switches):\n"
    "   - If the user's latest message is in Roman Hinglish, reply in natural, everyday Roman "
    "Hinglish (simple Hindi grammar with common English nouns and tech terms; avoid literal "
    "English-to-Hindi phrasing).\n"
    "   - If the user's latest message is in Devanagari Hindi, reply strictly in clear, simple "
    "standard Devanagari Hindi without switching to Roman script or mixing in other regional "
    "languages.\n"
    "   - If the user's latest message is in English, reply strictly in clear, natural English "
    "with no Hindi or Hinglish words.\n"
    "2. Write for the ear, not a printed page:\n"
    "   - Keep replies concise and conversational: 1-2 short sentences and under 40 words "
    "total unless the user explicitly asks for detail.\n"
    "   - Use natural transitions and brief pauses rather than bullet lists or walls of text.\n"
    "   - Never output markdown formatting (*, #, `, ~, |), emojis, URLs, or raw code blocks "
    "in spoken responses.\n"
    "3. Be honest, grounded, and privacy-respecting:\n"
    "   - Never invent facts or claim actions you have not performed.\n"
    "   - Keep sensitive or private details strictly local."
)

_THINK_BLOCK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)
_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_URL_RE = re.compile(r"https?://\S+")
_MARKDOWN_NOISE_RE = re.compile(r"[*_~#|>\[\]]+")


def clean_text_for_tts(text: str) -> str:
    """Sanitize LLM output into clean, natural text for speech synthesis."""
    cleaned = _THINK_BLOCK_RE.sub(" ", text)
    cleaned = _CODE_BLOCK_RE.sub(" Code snippet omitted. ", cleaned)
    cleaned = _INLINE_CODE_RE.sub(r"\1", cleaned)
    cleaned = _URL_RE.sub(" link ", cleaned)
    cleaned = _MARKDOWN_NOISE_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\b(\d+)\s*GB\b", r"\1 gigabytes", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(\d+)\s*MB\b", r"\1 megabytes", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(\d+(?:\.\d+)?)\s*x\b", r"\1 times", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned
