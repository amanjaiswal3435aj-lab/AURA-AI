"""PCM energy Voice Activity Detection (VAD) and opt-in Wake-Word gating."""

import array
import math
import re
import sys
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class VadDecision:
    """Result of evaluating one PCM16 audio chunk through VoiceActivityDetector."""

    is_speech: bool
    speech_started: bool
    speech_ended: bool
    rms_energy: float


class VoiceActivityDetector:
    """Deterministic RMS energy VAD for 16-bit little-endian signed PCM audio."""

    def __init__(
        self,
        *,
        energy_threshold: float = 500.0,
        min_speech_chunks: int = 1,
        silence_chunks_to_end: int = 3,
    ) -> None:
        if energy_threshold <= 0:
            raise ValueError("energy_threshold must be positive.")
        if min_speech_chunks < 1:
            raise ValueError("min_speech_chunks must be at least 1.")
        if silence_chunks_to_end < 1:
            raise ValueError("silence_chunks_to_end must be at least 1.")
        self._threshold = float(energy_threshold)
        self._min_speech_chunks = min_speech_chunks
        self._silence_chunks_to_end = silence_chunks_to_end
        self._in_speech = False
        self._speech_streak = 0
        self._silence_streak = 0

    @property
    def in_speech(self) -> bool:
        """Return whether the detector is currently inside an active utterance."""
        return self._in_speech

    @staticmethod
    def compute_pcm16_rms(pcm_bytes: bytes) -> float:
        """Compute root-mean-square energy of 16-bit signed little-endian PCM bytes."""
        usable_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
        if usable_len <= 0:
            return 0.0
        samples = array.array("h")
        samples.frombytes(pcm_bytes[:usable_len])
        if sys.byteorder != "little":
            samples.byteswap()
        if not samples:
            return 0.0
        mean_square = sum(sample * sample for sample in samples) / len(samples)
        return math.sqrt(mean_square)

    def reset(self) -> None:
        """Reset utterance tracking state to idle."""
        self._in_speech = False
        self._speech_streak = 0
        self._silence_streak = 0

    def process_chunk(self, pcm_bytes: bytes) -> VadDecision:
        """Evaluate a PCM16 chunk and report speech onset or trailing silence completion."""
        rms = self.compute_pcm16_rms(pcm_bytes)
        is_speech = rms >= self._threshold
        speech_started = False
        speech_ended = False

        if is_speech:
            self._silence_streak = 0
            self._speech_streak += 1
            if not self._in_speech and self._speech_streak >= self._min_speech_chunks:
                self._in_speech = True
                speech_started = True
        else:
            self._speech_streak = 0
            if self._in_speech:
                self._silence_streak += 1
                if self._silence_streak >= self._silence_chunks_to_end:
                    self._in_speech = False
                    self._silence_streak = 0
                    speech_ended = True

        return VadDecision(
            is_speech=is_speech,
            speech_started=speech_started,
            speech_ended=speech_ended,
            rms_energy=rms,
        )


@dataclass(frozen=True, slots=True)
class WakeWordMatch:
    """Result of checking a transcript against the opt-in wake-word gate."""

    triggered: bool
    wake_word: str
    command_text: str


class WakeWordDetector:
    """Explicit opt-in wake-word gate; disabled by default unless enabled by the user."""

    def __init__(self, wake_word: str = "hey aura", *, enabled: bool = False) -> None:
        cleaned = " ".join(wake_word.strip().lower().split())
        if not cleaned:
            raise ValueError("wake_word must not be empty.")
        self._wake_word = cleaned
        self._enabled = bool(enabled)

    @property
    def enabled(self) -> bool:
        """Return whether wake-word detection is explicitly enabled."""
        return self._enabled

    @property
    def wake_word(self) -> str:
        """Return normalized wake-word phrase."""
        return self._wake_word

    def set_enabled(self, enabled: bool) -> None:
        """Enable or disable wake-word detection."""
        self._enabled = bool(enabled)

    def set_wake_word(self, wake_word: str) -> None:
        """Update normalized wake-word phrase."""
        cleaned = " ".join(wake_word.strip().lower().split())
        if not cleaned:
            raise ValueError("wake_word must not be empty.")
        self._wake_word = cleaned

    def check_transcript(self, transcript: str) -> WakeWordMatch:
        """Match the wake phrase only when explicitly enabled and return remainder command."""
        if not self._enabled:
            return WakeWordMatch(triggered=False, wake_word=self._wake_word, command_text="")
        text = transcript.strip()
        if not text:
            return WakeWordMatch(triggered=False, wake_word=self._wake_word, command_text="")

        tokens = re.escape(self._wake_word).replace(r"\ ", r"\s+")
        pattern = re.compile(rf"^(?:[^\w]*){tokens}\b[,:;!?\s-]*", re.IGNORECASE)
        match = pattern.match(text)
        if match is None:
            return WakeWordMatch(triggered=False, wake_word=self._wake_word, command_text="")
        remainder = text[match.end() :].strip()
        return WakeWordMatch(
            triggered=True,
            wake_word=self._wake_word,
            command_text=remainder,
        )
