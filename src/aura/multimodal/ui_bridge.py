"""UI and system-tray integration coordinator for Section 4 multimodal features."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from aura.multimodal.voice_vision import (
    CaptureMode,
    FullDuplexVoiceController,
    RegionBox,
    ScreenContextSnapshot,
    ScreenVisionCopilot,
    VoiceTurnState,
)


@dataclass(frozen=True, slots=True)
class MultimodalUiState:
    """Immutable status snapshot rendered by the desktop UI and tray menu."""

    voice_state: VoiceTurnState
    barge_in_count: int
    last_transcript: str
    last_copilot_prompt: str
    last_capture_mode: CaptureMode | None = None


class MultimodalUiCoordinator:
    """Connects FullDuplexVoiceController and ScreenVisionCopilot to UI/tray actions."""

    def __init__(
        self,
        *,
        voice_controller: FullDuplexVoiceController | None = None,
        vision_copilot: ScreenVisionCopilot | None = None,
        on_prompt_ready: Callable[[str], None] | None = None,
        on_state_changed: Callable[[MultimodalUiState], None] | None = None,
    ) -> None:
        self.voice = voice_controller or FullDuplexVoiceController()
        self.vision = vision_copilot or ScreenVisionCopilot(redact_pii=True)
        self._on_prompt_ready = on_prompt_ready
        self._on_state_changed = on_state_changed
        self._last_copilot_prompt: str = ""
        self._last_capture_mode: CaptureMode | None = None

    def snapshot_ui_state(self) -> MultimodalUiState:
        """Return a current UI status snapshot without mutating state."""
        return MultimodalUiState(
            voice_state=self.voice.state,
            barge_in_count=self.voice.barge_in_count,
            last_transcript=self.voice.last_transcript,
            last_copilot_prompt=self._last_copilot_prompt,
            last_capture_mode=self._last_capture_mode,
        )

    def _emit_state(self) -> MultimodalUiState:
        state = self.snapshot_ui_state()
        if self._on_state_changed is not None:
            self._on_state_changed(state)
        return state

    def toggle_voice_listening(self, *, wake_word: bool = False) -> MultimodalUiState:
        """Start hands-free listening from UI mic button, tray action, or wake word."""
        self.voice.begin_listening(wake_word_detected=wake_word)
        return self._emit_state()

    def handle_barge_in_frame(self, rms_energy: float, *, vad_active: bool = True) -> bool:
        """Forward live mic RMS/VAD frame to interrupt TTS on barge-in."""
        interrupted = self.voice.observe_audio_frame(rms_energy, vad_active=vad_active)
        if interrupted:
            self._emit_state()
        return interrupted

    def submit_voice_utterance(
        self,
        audio_bytes: bytes = b"",
        *,
        fallback_text: str = "",
    ) -> str:
        """Finalize speech input, transition to thinking, and notify UI listeners."""
        transcript = self.voice.complete_user_utterance(
            audio_bytes,
            fallback_text=fallback_text,
        )
        self._emit_state()
        if transcript and self._on_prompt_ready is not None:
            self._on_prompt_ready(transcript)
        return transcript

    def ask_about_screen(
        self,
        question: str,
        *,
        mode: CaptureMode = CaptureMode.FULL_SCREEN,
        region: RegionBox | None = None,
        window_title: str = "Desktop",
        process_name: str = "explorer.exe",
        ocr_text: str = "",
        image_path: str | None = None,
    ) -> ScreenContextSnapshot:
        """Capture screen or region-snip context, build a redacted prompt, and notify UI."""
        snap = self.vision.capture_context(
            mode,
            region=region,
            window_title=window_title,
            process_name=process_name,
            ocr_text=ocr_text,
            image_path=image_path,
        )
        prompt = self.vision.build_copilot_prompt(question, snap)
        self._last_copilot_prompt = prompt
        self._last_capture_mode = mode
        self._emit_state()
        if self._on_prompt_ready is not None:
            self._on_prompt_ready(prompt)
        return snap
