"""Unit tests for Section 9 media_performance tools (Items 81-90)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from aura.tools.media_performance import (
    SubtitleCue,
    create_media_performance_tools,
)

av = pytest.importorskip("av")


class FakeSubtitleBackend:
    def transcribe_cues(
        self,
        video_path: Path,
        *,
        model_size: str = "base",
        language: str | None = None,
    ) -> tuple[SubtitleCue, ...]:
        _ = (video_path, model_size, language)
        return (
            SubtitleCue(0.0, 2.5, "Testing AURA recording subtitles."),
            SubtitleCue(2.5, 5.0, "Second subtitle line."),
        )


class FakeTtsBackend:
    def synthesize(
        self,
        text: str,
        *,
        output_audio_path: Path | None = None,
        rate_wpm: int = 185,
        voice_hint: str | None = None,
    ) -> str:
        _ = (text, rate_wpm, voice_hint)
        if output_audio_path is not None:
            output_audio_path.write_bytes(b"RIFFWAVE")
            return str(output_audio_path)
        return "spoken_aloud"


class FakeVolumeBackend:
    def __init__(self, initial: int = 72) -> None:
        self.volume = initial

    def get_volume_percent(self) -> int:
        return self.volume

    def set_volume_percent(self, percent: int) -> int:
        self.volume = max(0, min(100, percent))
        return self.volume


def _create_sample_png(path: Path) -> None:
    arr = np.full((32, 32, 4), [255, 255, 255, 255], dtype=np.uint8)
    arr[8:24, 8:24] = [30, 120, 220, 255]
    frame = av.VideoFrame.from_ndarray(arr, format="rgba")
    with av.open(str(path), mode="w") as container:
        stream = container.add_stream("png", rate=1)
        stream.width = 32
        stream.height = 32
        stream.pix_fmt = "rgba"
        for pkt in stream.encode(frame):
            container.mux(pkt)
        for pkt in stream.encode():
            container.mux(pkt)


@pytest.mark.asyncio
async def test_section9_media_performance_tools(tmp_path: Path) -> None:
    vol_backend = FakeVolumeBackend(initial=72)
    tools = {
        t.metadata.name: t
        for t in create_media_performance_tools(
            approved_directories=(tmp_path,),
            data_dir=tmp_path / "data",
            subtitle_backend=FakeSubtitleBackend(),
            tts_backend=FakeTtsBackend(),
            volume_backend=vol_backend,
        )
    }
    assert len(tools) == 8

    # Item 81: Media playback control (dry_run)
    media_ctrl = tools["control_media_playback"]
    m_res = await media_ctrl.execute(media_ctrl.input_model(action="play_pause", dry_run=True))
    assert m_res.dry_run is True and "0xB3" in m_res.detail

    # Item 82: Gaming / Performance Mode (dry_run)
    gm = tools["manage_gaming_performance_mode"]
    g_res = await gm.execute(
        gm.input_model(action="enable", game_process_name="bgmi.exe", dry_run=True)
    )
    assert g_res.active is True and g_res.power_plan == "High Performance"

    # Item 83: Auto-generate .srt subtitles for local video clip
    vid = tmp_path / "gameplay_clip.mp4"
    vid.write_bytes(b"fake-mp4")
    v_tool = tools["process_local_video_clip"]
    s_res = await v_tool.execute(
        v_tool.input_model(action="generate_subtitles", video_path=str(vid))
    )
    assert s_res.subtitle_cues_count == 2
    srt_text = Path(s_res.output_path).read_text(encoding="utf-8")
    assert "00:00:00,000 --> 00:00:02,500" in srt_text

    # Item 84: Batch resize + border background removal + format conversion
    img_path = tmp_path / "thumb_raw.png"
    _create_sample_png(img_path)
    img_tool = tools["batch_process_images"]
    i_res = await img_tool.execute(
        img_tool.input_model(
            image_paths=(str(img_path),),
            resize_width=16,
            resize_height=16,
            remove_border_background=True,
            output_format="png",
        )
    )
    assert i_res.processed_count == 1
    assert Path(i_res.output_paths[0]).exists()

    # Item 85: Auto-file screenshots/recordings into dated app/game folders
    cap_dir = tmp_path / "captures"
    cap_dir.mkdir()
    (cap_dir / "BGMI_clutch_01.mp4").write_bytes(b"mp4")
    (cap_dir / "VSCode_debug.png").write_bytes(b"png")
    org = tools["organize_captures_by_app"]
    o_res = await org.execute(org.input_model(captures_directory=str(cap_dir), dry_run=False))
    assert o_res.moved_count == 2
    detected = {it.detected_app for it in o_res.items}
    assert detected == {"BGMI", "VS_Code"}

    # Item 87: Read long articles/Markdown aloud via TTS
    doc = tmp_path / "article.md"
    doc.write_text("# Heading\nFirst sentence here. Second sentence here.\n", encoding="utf-8")
    tts_tool = tools["read_aloud_tts"]
    t_res = await tts_tool.execute(tts_tool.input_model(source_path=str(doc)))
    assert t_res.chunk_count == 2 and t_res.output_target == "spoken_aloud"

    # Item 88: Switch multi-monitor display profile (dry_run)
    disp = tools["manage_display_profiles"]
    d_res = await disp.execute(
        disp.input_model(action="switch_topology", topology="extend", dry_run=True)
    )
    assert d_res.applied_topology == "extend"

    # Item 90: Automatic audio ducking on wake word and clean restore
    duck = tools["manage_audio_ducking"]
    ducked = await duck.execute(
        duck.input_model(action="duck", trigger="wake_word", duck_to_percent=15)
    )
    assert ducked.ducked is True
    assert ducked.previous_volume_percent == 72
    assert ducked.current_volume_percent == 15

    restored = await duck.execute(duck.input_model(action="restore"))
    assert restored.ducked is False
    assert restored.current_volume_percent == 72
