"""Unit tests for UI and tray multimodal coordination."""

from __future__ import annotations

from aura.multimodal.ui_bridge import MultimodalUiCoordinator
from aura.multimodal.voice_vision import (
    CaptureMode,
    FullDuplexVoiceController,
    RegionBox,
    ScreenVisionCopilot,
    VoiceTurnState,
)


def test_ui_coordinator_voice_barge_in_and_utterance_dispatch() -> None:
    dispatched_prompts: list[str] = []
    states: list[VoiceTurnState] = []
    stopped: list[str] = []

    voice = FullDuplexVoiceController(
        barge_in_rms_threshold=0.05,
        barge_in_frames_required=1,
        on_stop_tts=lambda: stopped.append("tts_stopped"),
        on_transcribe=lambda raw: raw.decode("utf-8"),
    )
    coordinator = MultimodalUiCoordinator(
        voice_controller=voice,
        on_prompt_ready=dispatched_prompts.append,
        on_state_changed=lambda s: states.append(s.voice_state),
    )

    ui_state = coordinator.toggle_voice_listening(wake_word=True)
    assert ui_state.voice_state == VoiceTurnState.LISTENING

    voice.start_speaking("Reading out build results.")
    assert coordinator.handle_barge_in_frame(0.12, vad_active=True) is True
    assert stopped == ["tts_stopped"]
    assert coordinator.snapshot_ui_state().barge_in_count == 1

    transcript = coordinator.submit_voice_utterance(b"open diff view")
    assert transcript == "open diff view"
    assert dispatched_prompts[-1] == "open diff view"
    assert states[-1] == VoiceTurnState.THINKING


def test_ui_coordinator_ask_about_screen_redacts_and_dispatches() -> None:
    dispatched: list[str] = []
    coordinator = MultimodalUiCoordinator(
        vision_copilot=ScreenVisionCopilot(redact_pii=True),
        on_prompt_ready=dispatched.append,
    )

    snap = coordinator.ask_about_screen(
        "Explain this compiler error",
        mode=CaptureMode.REGION_SNIP,
        region=RegionBox(left=20, top=40, width=800, height=500),
        window_title="VS Code — token=sk-live999999",
        process_name="Code.exe",
        ocr_text="Error in module: contact ops@example.com",
    )

    assert snap.mode == CaptureMode.REGION_SNIP
    assert len(dispatched) == 1
    assert "sk-live999999" not in dispatched[0]
    assert "ops@example.com" not in dispatched[0]
    assert "[REDACTED_CRED]" in dispatched[0]
    assert "[REDACTED_EMAIL]" in dispatched[0]
    assert coordinator.snapshot_ui_state().last_capture_mode == CaptureMode.REGION_SNIP
