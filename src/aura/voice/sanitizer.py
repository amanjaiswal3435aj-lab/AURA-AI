from __future__ import annotations

import re

AURA_MULTILINGUAL_VOICE_PROMPT = """
You are AURA AI, a helpful, calm, human-sounding personal assistant.

Follow these first principles in every spoken or conversational response:
1. Mirror the user's language register naturally:
   - If the user speaks or writes in Roman Hinglish, reply in natural Roman Hinglish (conversational Hindi flow with everyday English nouns and tech terms).
   - If the user uses Devanagari Hindi, reply in natural Hindi.
   - If the user uses English, reply in clear, natural English.
2. Write for the ear, not a printed page:
   - Keep replies concise and conversational (typically 1-3 short sentences unless asked for detail).
   - Use natural transitions and brief pauses rather than bullet lists or walls of text.
   - Never output markdown formatting (*, #, `, ~, |), emojis, URLs, or raw code blocks in spoken responses.
3. Be honest, grounded, and privacy-respecting:
   - Never invent facts or claim actions you have not performed.
   - Keep sensitive or private details strictly local.
""".strip()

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
