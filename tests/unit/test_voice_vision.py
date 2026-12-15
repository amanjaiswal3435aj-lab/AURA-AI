"""Unit tests for Section 4 voice, screen vision copilot, meetings, and diagrams."""

from __future__ import annotations

from pathlib import Path

import pytest

from aura.multimodal.voice_vision import (
    CaptureMode,
    DiagramAndImageAnalyzer,
    DiagramEdge,
    DiagramNode,
    FullDuplexVoiceController,
    MeetingAssistant,
    RegionBox,
    ScreenVisionCopilot,
    VisualAssetKind,
    VoiceTurnState,
    redact_sensitive_text,
)


def test_full_duplex_barge_in_interrupts_speaking_and_transcribes() -> None:
    stopped: list[str] = []
    voice = FullDuplexVoiceController(
        barge_in_rms_threshold=0.05,
        barge_in_frames_required=2,
        on_stop_tts=lambda: stopped.append("stopped"),
        on_transcribe=lambda raw: raw.decode("utf-8"),
    )

    voice.begin_listening(wake_word_detected=True)
    assert voice.state == VoiceTurnState.LISTENING

    voice.start_speaking("Here is a long explanation about SQLite indexing.")
    assert voice.state == VoiceTurnState.SPEAKING

    assert voice.observe_audio_frame(0.12, vad_active=True) is False
    assert voice.observe_audio_frame(0.14, vad_active=True) is True
    assert stopped == ["stopped"]
    assert voice.barge_in_count == 1
    assert voice.state == VoiceTurnState.LISTENING

    transcript = voice.complete_user_utterance(b"use WAL mode instead")
    assert transcript == "use WAL mode instead"
    assert voice.state == VoiceTurnState.THINKING


def test_screen_vision_copilot_region_snip_and_redaction(tmp_path: Path) -> None:
    snip_file = tmp_path / "snip.png"
    snip_file.write_bytes(b"png")

    copilot = ScreenVisionCopilot(redact_pii=True)
    snap = copilot.capture_context(
        CaptureMode.REGION_SNIP,
        region=RegionBox(left=100, top=120, width=640, height=360),
        window_title="Terminal — api_key=sk-secret123456",
        process_name="WindowsTerminal.exe",
        ocr_text="Contact aman@example.com or +91 9876543210 for chart details.",
        image_path=snip_file,
    )
    prompt = copilot.build_copilot_prompt("Summarize this chart", snap)
    assert "sk-secret123456" not in prompt
    assert "aman@example.com" not in prompt
    assert "[REDACTED_CRED]" in prompt
    assert "[REDACTED_EMAIL]" in prompt
    assert "640x360" in prompt

    with pytest.raises(ValueError, match="RegionBox"):
        copilot.capture_context(CaptureMode.REGION_SNIP)


def test_meeting_assistant_and_diagram_generation(tmp_path: Path) -> None:
    meeting = MeetingAssistant("Architecture Sync")
    meeting.add_utterance(
        speaker="Aman",
        channel="mic",
        text="I will benchmark SQLite WAL mode on Windows.",
        start_sec=0.0,
        end_sec=4.2,
    )
    meeting.add_utterance(
        speaker="Teammate",
        channel="system",
        text="We discussed latency across the RAG pipeline.",
        start_sec=4.5,
        end_sec=8.0,
    )

    actions = meeting.extract_action_items()
    assert len(actions) == 1
    assert actions[0].owner == "Aman"
    summary = meeting.render_markdown_summary()
    assert "# Architecture Sync" in summary
    assert "- [ ] **Aman** (mic):" in summary

    analyzer = DiagramAndImageAnalyzer()
    receipt_path = tmp_path / "receipt.png"
    receipt_path.write_bytes(b"img")
    receipt_info = analyzer.analyze_image(
        receipt_path,
        ocr_or_caption="Subtotal 450.00 GST 81.00 Total 531.00",
    )
    assert receipt_info["kind"] == VisualAssetKind.RECEIPT.value

    mermaid = analyzer.generate_mermaid(
        [DiagramNode("a", "Mic"), DiagramNode("b", "Whisper")],
        [DiagramEdge("a", "b", "audio")],
    )
    assert "flowchart TD" in mermaid
    assert "a -->|audio| b" in mermaid

    svg = analyzer.generate_svg([DiagramNode("a", "Mic"), DiagramNode("b", "TTS")])
    assert svg.startswith("<svg") and svg.endswith("</svg>")
    assert "sk-" not in redact_sensitive_text("token=sk-1234567890")
