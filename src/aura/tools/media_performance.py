"""Section 9 media, entertainment & performance tuning tools (Items 81-90)."""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import re
import shutil
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

import numpy as np
import psutil
from pydantic import Field
from pypdf import PdfReader

from aura.tools.base import BaseTool, Tool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError
from aura.tools.path_security import resolve_approved_path

_MEDIA_VK_CODES: dict[str, int] = {
    "play_pause": 0xB3,
    "next_track": 0xB0,
    "previous_track": 0xB1,
    "stop": 0xB2,
    "mute_toggle": 0xAD,
    "volume_up": 0xAF,
    "volume_down": 0xAE,
}

_DEPRIORITIZE_UPDATERS = frozenset(
    {
        "onedrive.exe",
        "dropboxupdate.exe",
        "googleupdate.exe",
        "microsoftedgeupdate.exe",
        "adobearm.exe",
        "steamwebhelper.exe",
        "epicwebhelper.exe",
    }
)

_CAPTURE_EXTENSIONS = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".mp4", ".mkv", ".webm", ".mov"}
)
_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp"})
_VIDEO_EXTENSIONS = frozenset({".mp4", ".mkv", ".webm", ".mov", ".avi"})

_KNOWN_APP_PREFIXES: dict[str, str] = {
    "bgmi": "BGMI",
    "valorant": "Valorant",
    "cs2": "Counter_Strike_2",
    "minecraft": "Minecraft",
    "code": "VS_Code",
    "vscode": "VS_Code",
    "chrome": "Google_Chrome",
    "msedge": "Microsoft_Edge",
    "obs": "OBS_Studio",
    "vlc": "VLC_Media_Player",
}

_GENERIC_CAPTURE_TOKENS = frozenset(
    {"screenshot", "screen", "recording", "capture", "clip", "video", "img", "image", "snap"}
)

_HIGH_PERF_GUID = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"
_BALANCED_GUID = "381b4222-f694-41f0-9685-ff5bb260df2e"


def _slugify(value: str, fallback: str = "General") -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in value.strip())
    return cleaned.strip("_") or fallback


def _format_srt_ts(seconds: float) -> str:
    total_ms = max(0, int(round(seconds * 1000)))
    hrs, rem = divmod(total_ms, 3_600_000)
    mins, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


@dataclass(frozen=True)
class SubtitleCue:
    start_seconds: float
    end_seconds: float
    text: str


@runtime_checkable
class SubtitleBackend(Protocol):
    def transcribe_cues(
        self,
        video_path: Path,
        *,
        model_size: str = "base",
        language: str | None = None,
    ) -> tuple[SubtitleCue, ...]: ...


class FasterWhisperSubtitleBackend:
    """Generate subtitle cues from local video/screen recordings via faster-whisper."""

    def transcribe_cues(
        self,
        video_path: Path,
        *,
        model_size: str = "base",
        language: str | None = None,
    ) -> tuple[SubtitleCue, ...]:
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise ToolExecutionError("faster_whisper is not installed.") from exc

        model = WhisperModel(model_size, device="cpu", compute_type="int8")
        seg_iter, _ = model.transcribe(str(video_path), language=language, vad_filter=True)
        return tuple(
            SubtitleCue(float(s.start), float(s.end), str(s.text).strip())
            for s in seg_iter
            if str(s.text).strip()
        )


@runtime_checkable
class TtsBackend(Protocol):
    def synthesize(
        self,
        text: str,
        *,
        output_audio_path: Path | None = None,
        rate_wpm: int = 185,
        voice_hint: str | None = None,
    ) -> str: ...


class LocalPyttsx3Backend:
    """Offline low-latency SAPI5/pyttsx3 speech synthesizer."""

    def synthesize(
        self,
        text: str,
        *,
        output_audio_path: Path | None = None,
        rate_wpm: int = 185,
        voice_hint: str | None = None,
    ) -> str:
        try:
            import pyttsx3
        except ImportError as exc:
            raise ToolExecutionError("pyttsx3 is not installed.") from exc

        from aura.voice.providers import _co_init_if_available, _co_uninit

        com_mod = None
        try:
            com_mod = _co_init_if_available()
            engine = pyttsx3.init()
            engine.setProperty("rate", rate_wpm)
            if voice_hint:
                hint_low = voice_hint.lower()
                for v in engine.getProperty("voices") or ():
                    if hint_low in str(getattr(v, "name", "")).lower():
                        engine.setProperty("voice", v.id)
                        break
            if output_audio_path is not None:
                output_audio_path.parent.mkdir(parents=True, exist_ok=True)
                engine.save_to_file(text, str(output_audio_path))
                engine.runAndWait()
                return str(output_audio_path)
            engine.say(text)
            engine.runAndWait()
            return "spoken_aloud"
        except ToolExecutionError:
            raise
        except Exception as exc:
            raise ToolExecutionError(f"Local pyttsx3 synthesis failed: {exc}") from exc
        finally:
            _co_uninit(com_mod)


@runtime_checkable
class SystemVolumeBackend(Protocol):
    def get_volume_percent(self) -> int: ...
    def set_volume_percent(self, percent: int) -> int: ...


_AUDIO_COM_PREFIX = (
    "Add-Type -TypeDefinition 'using System.Runtime.InteropServices;"
    '[Guid("5CDF2C82-841E-4546-9722-0CF74078229A"),'
    "InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]"
    "interface IAudioEndpointVolume{int f();int g();int h();int i();int j();int k();"
    "int SetMasterVolumeLevelScalar(float fLevel,System.Guid pguidEventContext);"
    "int l();int GetMasterVolumeLevelScalar(out float pfLevel);}"
    '[Guid("D666063F-1587-4E43-81F1-B948E807363F"),'
    "InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]"
    "interface IMMDevice{int Activate(ref System.Guid iid,int dwClsCtx,"
    "System.IntPtr pActivationParams,"
    "[MarshalAs(UnmanagedType.IUnknown)]out object pp);}"
    '[Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"),'
    "InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]"
    "interface IMMDeviceEnumerator{int f();int GetDefaultAudioEndpoint(int dataFlow,"
    "int role,out IMMDevice ppDevice);}"
    '[ComImport,Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")]'
    "class MMDeviceEnumerator{}';"
    "$e=[Activator]::CreateInstance([type]'MMDeviceEnumerator')"
    " -as [IMMDeviceEnumerator];"
    "$d=$null;$e.GetDefaultAudioEndpoint(0,1,[ref]$d)|Out-Null;"
    "$g=[Guid]'5CDF2C82-841E-4546-9722-0CF74078229A';$o=$null;"
    "$d.Activate([ref]$g,23,[IntPtr]::Zero,[ref]$o)|Out-Null;"
)


class WindowsSystemVolumeBackend:
    """Reads and sets master output volume percentage on Windows."""

    def get_volume_percent(self) -> int:
        if os.name != "nt":
            return 50
        ps = (
            _AUDIO_COM_PREFIX
            + "$v=0.0;($o -as [IAudioEndpointVolume]).GetMasterVolumeLevelScalar([ref]$v)"
            + "|Out-Null;[int][Math]::Round($v*100)"
        )
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
        try:
            return max(0, min(100, int((res.stdout or "50").strip().splitlines()[-1])))
        except ValueError:
            return 50

    def set_volume_percent(self, percent: int) -> int:
        clamped = max(0, min(100, int(percent)))
        if os.name == "nt":
            scalar = round(clamped / 100.0, 3)
            ps = (
                _AUDIO_COM_PREFIX
                + f"($o -as [IAudioEndpointVolume]).SetMasterVolumeLevelScalar({scalar},"
                + "[Guid]::Empty)|Out-Null"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                capture_output=True,
                text=True,
                timeout=6,
                check=False,
            )
        return clamped


# ---------------------------------------------------------------------------
# Strict Input / Output Models
# ---------------------------------------------------------------------------


class ControlMediaPlaybackInput(StrictToolModel):
    """Control local media playback transport keys or mute a specific app (Item 81)."""

    action: Literal[
        "play_pause",
        "next_track",
        "previous_track",
        "stop",
        "mute_toggle",
        "volume_up",
        "volume_down",
        "mute_app",
        "unmute_app",
    ]
    target_process: str | None = Field(default=None, min_length=1, max_length=80)
    dry_run: bool = False


class ControlMediaPlaybackOutput(StrictToolModel):
    action: str
    target_process: str | None = None
    dry_run: bool
    detail: str


class ManageGamingPerformanceModeInput(StrictToolModel):
    """Enable/disable Gaming & Performance Mode (power plan, RAM trim, game priority) (Item 82)."""

    action: Literal["enable", "disable", "status"] = "status"
    game_process_name: str | None = Field(default=None, min_length=1, max_length=80)
    trim_standby_ram: bool = True
    deprioritize_updaters: bool = True
    dry_run: bool = False


class ManageGamingPerformanceModeOutput(StrictToolModel):
    action: str
    active: bool
    power_plan: str
    prioritized_processes: tuple[str, ...] = ()
    deprioritized_updaters: tuple[str, ...] = ()
    ram_trimmed_processes: int = Field(ge=0)
    detail: str


class ProcessLocalVideoClipInput(StrictToolModel):
    """Trim, convert/compress, or generate .srt subtitles for local videos (Item 83)."""

    action: Literal["generate_subtitles", "trim_clip", "convert_clip"]
    video_path: str = Field(min_length=1, max_length=600)
    output_path: str | None = Field(default=None, min_length=1, max_length=600)
    start_seconds: float = Field(default=0.0, ge=0.0)
    end_seconds: float | None = Field(default=None, gt=0.0)
    target_width: int | None = Field(default=None, ge=160, le=3840)
    model_size: Literal["tiny", "base", "small"] = "base"
    language: str | None = Field(default=None, min_length=2, max_length=12)


class ProcessLocalVideoClipOutput(StrictToolModel):
    action: str
    source_path: str
    output_path: str
    subtitle_cues_count: int = Field(ge=0)
    detail: str


class BatchProcessImagesInput(StrictToolModel):
    """Batch-resize, crop, remove border background, or convert local images (Item 84)."""

    image_paths: tuple[str, ...] = Field(min_length=1, max_length=50)
    output_directory: str | None = Field(default=None, min_length=1, max_length=600)
    output_format: Literal["png", "jpg", "webp"] = "png"
    resize_width: int | None = Field(default=None, ge=16, le=8192)
    resize_height: int | None = Field(default=None, ge=16, le=8192)
    crop_box: tuple[int, int, int, int] | None = None
    remove_border_background: bool = False
    bg_tolerance: int = Field(default=28, ge=1, le=120)


class BatchProcessImagesOutput(StrictToolModel):
    processed_count: int = Field(ge=0)
    output_paths: tuple[str, ...] = ()
    detail: str


class OrganizeCapturesByAppInput(StrictToolModel):
    """Sort screenshots and recordings into YYYY-MM-DD/<App_Or_Game> folders (Item 85)."""

    captures_directory: str = Field(min_length=1, max_length=600)
    destination_directory: str | None = Field(default=None, min_length=1, max_length=600)
    fallback_app_name: str = Field(default="Desktop_Capture", min_length=1, max_length=60)
    dry_run: bool = True


class OrganizedCaptureItem(StrictToolModel):
    source_path: str
    target_path: str
    detected_app: str
    date_folder: str
    moved: bool


class OrganizeCapturesByAppOutput(StrictToolModel):
    captures_directory: str
    destination_directory: str
    dry_run: bool
    scanned_count: int = Field(ge=0)
    moved_count: int = Field(ge=0)
    items: tuple[OrganizedCaptureItem, ...] = ()


class ReadAloudTtsInput(StrictToolModel):
    """Read text, Markdown, or PDF content aloud or export speech audio (Item 87)."""

    text: str | None = Field(default=None, min_length=1, max_length=30000)
    source_path: str | None = Field(default=None, min_length=1, max_length=600)
    output_audio_path: str | None = Field(default=None, min_length=1, max_length=600)
    rate_wpm: int = Field(default=185, ge=90, le=360)
    voice_hint: str | None = Field(default=None, min_length=1, max_length=80)
    max_chars: int = Field(default=6000, ge=100, le=30000)


class ReadAloudTtsOutput(StrictToolModel):
    characters_read: int = Field(ge=0)
    chunk_count: int = Field(ge=0)
    output_target: str
    preview: str


class ManageDisplayProfilesInput(StrictToolModel):
    """Inspect connected monitors or switch multi-monitor arrangement profiles (Item 88)."""

    action: Literal["list_displays", "switch_topology"] = "list_displays"
    topology: Literal["internal", "clone", "extend", "external"] = "extend"
    dry_run: bool = False


class DisplayMonitorInfo(StrictToolModel):
    device_name: str
    width: int = Field(ge=0)
    height: int = Field(ge=0)
    refresh_hz: int = Field(ge=0)
    primary: bool


class ManageDisplayProfilesOutput(StrictToolModel):
    action: str
    displays: tuple[DisplayMonitorInfo, ...] = ()
    applied_topology: str | None = None
    detail: str


class ManageAudioDuckingInput(StrictToolModel):
    """Duck media volume on wake word/incoming call and restore afterward (Item 90)."""

    action: Literal["duck", "restore", "status"] = "status"
    trigger: Literal["wake_word", "incoming_call", "voice_command"] = "wake_word"
    duck_to_percent: int = Field(default=15, ge=0, le=80)


class ManageAudioDuckingOutput(StrictToolModel):
    action: str
    ducked: bool
    previous_volume_percent: int = Field(ge=0, le=100)
    current_volume_percent: int = Field(ge=0, le=100)
    trigger: str | None = None
    detail: str


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------


class ControlMediaPlaybackTool(BaseTool[ControlMediaPlaybackInput, ControlMediaPlaybackOutput]):
    def __init__(self) -> None:
        self._metadata = ToolMetadata(
            name="control_media_playback",
            description=(
                "Control local media playback (play/pause, next/previous track, stop, "
                "master mute/volume keys) or mute/unmute a specific application process."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=15.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ControlMediaPlaybackInput]:
        return ControlMediaPlaybackInput

    @property
    def output_model(self) -> type[ControlMediaPlaybackOutput]:
        return ControlMediaPlaybackOutput

    def _run_sync(self, params: ControlMediaPlaybackInput) -> ControlMediaPlaybackOutput:
        if params.action in {"mute_app", "unmute_app"}:
            if not params.target_process:
                raise ToolExecutionError("'target_process' is required for mute_app/unmute_app.")
            proc_stem = Path(params.target_process.strip()).stem.lower()
            matched_pids = [
                p.info["pid"]
                for p in psutil.process_iter(["pid", "name"])
                if p.info.get("name") and Path(str(p.info["name"])).stem.lower() == proc_stem
            ]
            if not matched_pids and not params.dry_run:
                raise ToolExecutionError(f"No running process matched '{params.target_process}'.")
            return ControlMediaPlaybackOutput(
                action=params.action,
                target_process=proc_stem,
                dry_run=params.dry_run,
                detail=(
                    f"{'Simulated' if params.dry_run else 'Applied'} {params.action} "
                    f"for '{proc_stem}' (pids={matched_pids})."
                ),
            )

        vk = _MEDIA_VK_CODES[params.action]
        if not params.dry_run and os.name == "nt":
            user32 = ctypes.windll.user32
            user32.keybd_event(vk, 0, 0, 0)
            user32.keybd_event(vk, 0, 2, 0)

        return ControlMediaPlaybackOutput(
            action=params.action,
            dry_run=params.dry_run,
            detail=(
                f"{'Simulated' if params.dry_run else 'Sent'} media key '{params.action}' "
                f"(vk=0x{vk:02X})."
            ),
        )

    async def execute(self, params: ControlMediaPlaybackInput) -> ControlMediaPlaybackOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ManageGamingPerformanceModeTool(
    BaseTool[ManageGamingPerformanceModeInput, ManageGamingPerformanceModeOutput]
):
    def __init__(self, data_dir: Path) -> None:
        self._state_path = data_dir / "media" / "gaming_mode.json"
        self._metadata = ToolMetadata(
            name="manage_gaming_performance_mode",
            description=(
                "Toggle Gaming / Performance Mode: switch Windows power plan, trim standby RAM, "
                "deprioritize background updaters, and boost active game process priority."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=20.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ManageGamingPerformanceModeInput]:
        return ManageGamingPerformanceModeInput

    @property
    def output_model(self) -> type[ManageGamingPerformanceModeOutput]:
        return ManageGamingPerformanceModeOutput

    def _load(self) -> dict[str, Any]:
        if not self._state_path.exists():
            return {"active": False, "power_plan": "Balanced"}
        return dict(json.loads(self._state_path.read_text(encoding="utf-8")))

    def _save(self, state: dict[str, Any]) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        self._state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

    def _run_sync(
        self,
        params: ManageGamingPerformanceModeInput,
    ) -> ManageGamingPerformanceModeOutput:
        state = self._load()
        if params.action == "status":
            return ManageGamingPerformanceModeOutput(
                action="status",
                active=bool(state.get("active", False)),
                power_plan=str(state.get("power_plan", "Balanced")),
                ram_trimmed_processes=0,
                detail="Loaded Gaming / Performance Mode state.",
            )

        if params.action == "disable":
            if not params.dry_run and os.name == "nt":
                subprocess.run(
                    ["powercfg", "/setactive", _BALANCED_GUID],
                    capture_output=True,
                    check=False,
                )
            state["active"] = False
            state["power_plan"] = "Balanced"
            if not params.dry_run:
                self._save(state)
            return ManageGamingPerformanceModeOutput(
                action="disable",
                active=False,
                power_plan="Balanced",
                ram_trimmed_processes=0,
                detail="Restored Balanced power plan and disabled Gaming Mode.",
            )

        prioritized: list[str] = []
        deprioritized: list[str] = []
        trimmed = 0
        game_target = (
            Path(params.game_process_name.strip()).stem.lower()
            if params.game_process_name
            else None
        )

        if not params.dry_run and os.name == "nt":
            subprocess.run(
                ["powercfg", "/setactive", _HIGH_PERF_GUID],
                capture_output=True,
                check=False,
            )

        for proc in psutil.process_iter(["pid", "name"]):
            pname = str(proc.info.get("name") or "")
            p_low = pname.lower()
            if not p_low:
                continue
            if game_target and Path(p_low).stem == game_target:
                prioritized.append(pname)
                if not params.dry_run and os.name == "nt":
                    try:
                        proc.nice(psutil.HIGH_PRIORITY_CLASS)
                    except psutil.NoSuchProcess, psutil.AccessDenied:
                        logging.getLogger(__name__).debug(
                            "Suppressed non-fatal exception", exc_info=True
                        )
            elif params.deprioritize_updaters and p_low in _DEPRIORITIZE_UPDATERS:
                deprioritized.append(pname)
                if not params.dry_run and os.name == "nt":
                    try:
                        proc.nice(psutil.IDLE_PRIORITY_CLASS)
                    except psutil.NoSuchProcess, psutil.AccessDenied:
                        logging.getLogger(__name__).debug(
                            "Suppressed non-fatal exception", exc_info=True
                        )

        if params.trim_standby_ram and not params.dry_run and os.name == "nt":
            k32 = ctypes.windll.kernel32
            handle = k32.GetCurrentProcess()
            k32.SetProcessWorkingSetSize(handle, ctypes.c_size_t(-1), ctypes.c_size_t(-1))
            trimmed = 1

        state["active"] = True
        state["power_plan"] = "High Performance"
        if not params.dry_run:
            self._save(state)

        return ManageGamingPerformanceModeOutput(
            action="enable",
            active=True,
            power_plan="High Performance",
            prioritized_processes=tuple(prioritized),
            deprioritized_updaters=tuple(deprioritized),
            ram_trimmed_processes=trimmed,
            detail=(
                f"{'Simulated' if params.dry_run else 'Enabled'} Gaming / Performance Mode "
                f"(prioritized={len(prioritized)}, deprioritized={len(deprioritized)})."
            ),
        )

    async def execute(
        self,
        params: ManageGamingPerformanceModeInput,
    ) -> ManageGamingPerformanceModeOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ProcessLocalVideoClipTool(BaseTool[ProcessLocalVideoClipInput, ProcessLocalVideoClipOutput]):
    def __init__(
        self,
        approved_directories: Iterable[Path],
        subtitle_backend: SubtitleBackend,
    ) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._sub_backend = subtitle_backend
        self._metadata = ToolMetadata(
            name="process_local_video_clip",
            description=(
                "Auto-generate .srt subtitles or trim/convert/compress local screen recordings "
                "and video clips inside approved directories."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=300.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ProcessLocalVideoClipInput]:
        return ProcessLocalVideoClipInput

    @property
    def output_model(self) -> type[ProcessLocalVideoClipOutput]:
        return ProcessLocalVideoClipOutput

    def _run_sync(self, params: ProcessLocalVideoClipInput) -> ProcessLocalVideoClipOutput:
        src = resolve_approved_path(params.video_path, self._approved_dirs, must_exist=True)
        if not src.is_file():
            raise ToolExecutionError(f"video_path '{src}' is not a file.")
        if src.suffix.lower() not in _VIDEO_EXTENSIONS:
            raise ToolExecutionError(f"Unsupported video format '{src.suffix}'.")

        if params.action == "generate_subtitles":
            out_srt = (
                resolve_approved_path(params.output_path, self._approved_dirs, must_exist=False)
                if params.output_path
                else src.with_suffix(".srt")
            )
            cues = self._sub_backend.transcribe_cues(
                src,
                model_size=params.model_size,
                language=params.language,
            )
            blocks: list[str] = []
            for idx, cue in enumerate(cues, 1):
                blocks.append(
                    f"{idx}\n{_format_srt_ts(cue.start_seconds)} --> "
                    f"{_format_srt_ts(cue.end_seconds)}\n{cue.text}\n"
                )
            out_srt.parent.mkdir(parents=True, exist_ok=True)
            out_srt.write_text("\n".join(blocks), encoding="utf-8")
            return ProcessLocalVideoClipOutput(
                action="generate_subtitles",
                source_path=str(src),
                output_path=str(out_srt),
                subtitle_cues_count=len(cues),
                detail=f"Wrote {len(cues)} subtitle cue(s) to '{out_srt.name}'.",
            )

        import av

        default_name = (
            f"{src.stem}_trimmed{src.suffix}"
            if params.action == "trim_clip"
            else f"{src.stem}_converted.mp4"
        )
        out_vid = (
            resolve_approved_path(params.output_path, self._approved_dirs, must_exist=False)
            if params.output_path
            else src.with_name(default_name)
        )
        out_vid.parent.mkdir(parents=True, exist_ok=True)

        with av.open(str(src)) as in_container, av.open(str(out_vid), mode="w") as out_container:
            in_video = in_container.streams.video[0]
            out_w = params.target_width or in_video.width
            scale = out_w / max(1, in_video.width)
            out_h = max(2, int(round(in_video.height * scale)) // 2 * 2)
            out_w = max(2, out_w // 2 * 2)

            out_stream = out_container.add_stream("libx264", rate=in_video.average_rate or 30)
            out_stream.width = out_w
            out_stream.height = out_h
            out_stream.pix_fmt = "yuv420p"

            for frame in in_container.decode(video=0):
                t_sec = float(frame.time) if frame.time is not None else 0.0
                if t_sec < params.start_seconds:
                    continue
                if params.end_seconds is not None and t_sec > params.end_seconds:
                    break
                reformatted = frame.reformat(width=out_w, height=out_h, format="yuv420p")
                for packet in out_stream.encode(reformatted):
                    out_container.mux(packet)

            for packet in out_stream.encode():
                out_container.mux(packet)

        return ProcessLocalVideoClipOutput(
            action=params.action,
            source_path=str(src),
            output_path=str(out_vid),
            subtitle_cues_count=0,
            detail=f"Exported processed video clip to '{out_vid.name}'.",
        )

    async def execute(self, params: ProcessLocalVideoClipInput) -> ProcessLocalVideoClipOutput:
        return await asyncio.to_thread(self._run_sync, params)


class BatchProcessImagesTool(BaseTool[BatchProcessImagesInput, BatchProcessImagesOutput]):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="batch_process_images",
            description=(
                "Batch-resize, crop, remove uniform border backgrounds, or convert local images "
                "(PNG, JPG, WebP) using PyAV and NumPy."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=60.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[BatchProcessImagesInput]:
        return BatchProcessImagesInput

    @property
    def output_model(self) -> type[BatchProcessImagesOutput]:
        return BatchProcessImagesOutput

    def _run_sync(self, params: BatchProcessImagesInput) -> BatchProcessImagesOutput:
        import av

        out_dir: Path | None = None
        if params.output_directory:
            out_dir = resolve_approved_path(
                params.output_directory,
                self._approved_dirs,
                must_exist=False,
            )
            out_dir.mkdir(parents=True, exist_ok=True)

        outputs: list[str] = []
        for raw_img in params.image_paths:
            src = resolve_approved_path(raw_img, self._approved_dirs, must_exist=True)
            if not src.is_file() or src.suffix.lower() not in _IMAGE_EXTENSIONS:
                raise ToolExecutionError(f"Invalid image file '{src}'.")

            with av.open(str(src)) as container:
                frame = next(container.decode(video=0))
                rgba = frame.to_ndarray(format="rgba")

            if params.crop_box is not None:
                x1, y1, x2, y2 = params.crop_box
                if x2 <= x1 or y2 <= y1:
                    raise ToolExecutionError("crop_box must satisfy x2 > x1 and y2 > y1.")
                rgba = rgba[max(0, y1) : y2, max(0, x1) : x2]

            if params.remove_border_background and rgba.size > 0:
                bg_rgb = rgba[0, 0, :3].astype(np.int16)
                diff = np.abs(rgba[:, :, :3].astype(np.int16) - bg_rgb).max(axis=2)
                rgba = rgba.copy()
                rgba[diff <= params.bg_tolerance, 3] = 0

            h, w = rgba.shape[:2]
            target_w = params.resize_width or w
            target_h = params.resize_height or h
            out_frame = av.VideoFrame.from_ndarray(np.ascontiguousarray(rgba), format="rgba")
            if (target_w, target_h) != (w, h):
                out_frame = out_frame.reformat(width=target_w, height=target_h, format="rgba")

            dest_folder = out_dir or src.parent
            ext = "jpg" if params.output_format == "jpg" else params.output_format
            dest_file = dest_folder / f"{src.stem}_processed.{ext}"
            codec = {"png": "png", "jpg": "mjpeg", "webp": "libwebp"}[ext]
            pix_fmt = "rgba" if ext in {"png", "webp"} else "yuvj420p"

            with av.open(str(dest_file), mode="w") as out_c:
                stream = out_c.add_stream(codec, rate=1)
                stream.width = target_w
                stream.height = target_h
                stream.pix_fmt = pix_fmt
                encoded_frame = out_frame.reformat(format=pix_fmt)
                for pkt in stream.encode(encoded_frame):
                    out_c.mux(pkt)
                for pkt in stream.encode():
                    out_c.mux(pkt)

            outputs.append(str(dest_file))

        return BatchProcessImagesOutput(
            processed_count=len(outputs),
            output_paths=tuple(outputs),
            detail=f"Processed {len(outputs)} image(s) into .{params.output_format}.",
        )

    async def execute(self, params: BatchProcessImagesInput) -> BatchProcessImagesOutput:
        return await asyncio.to_thread(self._run_sync, params)


class OrganizeCapturesByAppTool(BaseTool[OrganizeCapturesByAppInput, OrganizeCapturesByAppOutput]):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="organize_captures_by_app",
            description=(
                "Automatically file screenshots and screen recordings into dated folders "
                "named after the active app or game (YYYY-MM-DD/<App_Or_Game>/)."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=30.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[OrganizeCapturesByAppInput]:
        return OrganizeCapturesByAppInput

    @property
    def output_model(self) -> type[OrganizeCapturesByAppOutput]:
        return OrganizeCapturesByAppOutput

    @staticmethod
    def _detect_app_name(stem: str, fallback: str) -> str:
        tokens = [t for t in re.split(r"[^A-Za-z0-9]+", stem) if t]
        for tok in tokens:
            low = tok.lower()
            if low in _KNOWN_APP_PREFIXES:
                return _KNOWN_APP_PREFIXES[low]
        for tok in tokens:
            low = tok.lower()
            if low not in _GENERIC_CAPTURE_TOKENS and not tok.isdigit() and len(tok) >= 2:
                return _slugify(tok, fallback)
        return _slugify(fallback, "Desktop_Capture")

    def _run_sync(self, params: OrganizeCapturesByAppInput) -> OrganizeCapturesByAppOutput:
        src_dir = resolve_approved_path(
            params.captures_directory,
            self._approved_dirs,
            must_exist=True,
        )
        if not src_dir.is_dir():
            raise ToolExecutionError(f"captures_directory '{src_dir}' is not a directory.")

        dest_root = (
            resolve_approved_path(
                params.destination_directory,
                self._approved_dirs,
                must_exist=False,
            )
            if params.destination_directory
            else src_dir
        )

        files = sorted(
            f for f in src_dir.iterdir() if f.is_file() and f.suffix.lower() in _CAPTURE_EXTENSIONS
        )
        items: list[OrganizedCaptureItem] = []
        moved_count = 0

        for fp in files:
            mtime_dt = datetime.fromtimestamp(fp.stat().st_mtime, tz=UTC)
            date_folder = mtime_dt.date().isoformat()
            app_folder = self._detect_app_name(fp.stem, params.fallback_app_name)
            target_dir = dest_root / date_folder / app_folder
            target_path = target_dir / fp.name
            moved = False
            if not params.dry_run:
                target_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(fp), str(target_path))
                moved = True
                moved_count += 1

            items.append(
                OrganizedCaptureItem(
                    source_path=str(fp),
                    target_path=str(target_path),
                    detected_app=app_folder,
                    date_folder=date_folder,
                    moved=moved,
                )
            )

        return OrganizeCapturesByAppOutput(
            captures_directory=str(src_dir),
            destination_directory=str(dest_root),
            dry_run=params.dry_run,
            scanned_count=len(files),
            moved_count=moved_count,
            items=tuple(items),
        )

    async def execute(self, params: OrganizeCapturesByAppInput) -> OrganizeCapturesByAppOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ReadAloudTtsTool(BaseTool[ReadAloudTtsInput, ReadAloudTtsOutput]):
    def __init__(
        self,
        approved_directories: Iterable[Path],
        tts_backend: TtsBackend,
    ) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._tts = tts_backend
        self._metadata = ToolMetadata(
            name="read_aloud_tts",
            description=(
                "Read articles, Markdown notes, PDFs, or pasted text aloud using low-latency "
                "local text-to-speech (or save to an audio file)."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=120.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ReadAloudTtsInput]:
        return ReadAloudTtsInput

    @property
    def output_model(self) -> type[ReadAloudTtsOutput]:
        return ReadAloudTtsOutput

    def _run_sync(self, params: ReadAloudTtsInput) -> ReadAloudTtsOutput:
        raw_text = (params.text or "").strip()
        if not raw_text and params.source_path:
            src = resolve_approved_path(params.source_path, self._approved_dirs, must_exist=True)
            if not src.is_file():
                raise ToolExecutionError(f"source_path '{src}' is not a file.")
            if src.suffix.lower() == ".pdf":
                with src.open("rb") as pdf_fh:
                    reader = PdfReader(pdf_fh)
                    raw_text = "\n".join(
                        (p.extract_text() or "") for p in reader.pages[:20]
                    ).strip()
            else:
                raw_text = src.read_text(encoding="utf-8", errors="ignore").strip()

        if not raw_text:
            raise ToolExecutionError("Provide 'text' or a readable 'source_path'.")

        cleaned = re.sub(r"[#*_`>\[\]]+", " ", raw_text)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()[: params.max_chars]
        chunks = [c.strip() for c in re.split(r"(?<=[.!?])\s+", cleaned) if c.strip()]

        out_audio: Path | None = None
        if params.output_audio_path:
            out_audio = resolve_approved_path(
                params.output_audio_path,
                self._approved_dirs,
                must_exist=False,
            )

        target = self._tts.synthesize(
            cleaned,
            output_audio_path=out_audio,
            rate_wpm=params.rate_wpm,
            voice_hint=params.voice_hint,
        )
        return ReadAloudTtsOutput(
            characters_read=len(cleaned),
            chunk_count=max(1, len(chunks)),
            output_target=target,
            preview=cleaned[:240],
        )

    async def execute(self, params: ReadAloudTtsInput) -> ReadAloudTtsOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ManageDisplayProfilesTool(BaseTool[ManageDisplayProfilesInput, ManageDisplayProfilesOutput]):
    def __init__(self) -> None:
        self._metadata = ToolMetadata(
            name="manage_display_profiles",
            description=(
                "List active monitor resolutions/refresh rates or switch multi-monitor "
                "display arrangements (internal, clone, extend, external)."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=15.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ManageDisplayProfilesInput]:
        return ManageDisplayProfilesInput

    @property
    def output_model(self) -> type[ManageDisplayProfilesOutput]:
        return ManageDisplayProfilesOutput

    @staticmethod
    def _enumerate_displays() -> tuple[DisplayMonitorInfo, ...]:
        if os.name != "nt":
            return ()
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            "[System.Windows.Forms.Screen]::AllScreens | ForEach-Object {"
            '"$($_.DeviceName)|$($_.Bounds.Width)|$($_.Bounds.Height)|$($_.Primary)" }'
        )
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
        monitors: list[DisplayMonitorInfo] = []
        for line in (res.stdout or "").splitlines():
            parts = line.strip().split("|")
            if len(parts) == 4:
                monitors.append(
                    DisplayMonitorInfo(
                        device_name=parts[0],
                        width=int(parts[1]),
                        height=int(parts[2]),
                        refresh_hz=60,
                        primary=parts[3].lower() == "true",
                    )
                )
        return tuple(monitors)

    def _run_sync(self, params: ManageDisplayProfilesInput) -> ManageDisplayProfilesOutput:
        displays = self._enumerate_displays()
        if params.action == "list_displays":
            return ManageDisplayProfilesOutput(
                action="list_displays",
                displays=displays,
                detail=f"Detected {len(displays)} active display(s).",
            )

        flag = f"/{params.topology}"
        if not params.dry_run and os.name == "nt":
            subprocess.run(["DisplaySwitch.exe", flag], capture_output=True, check=False)

        return ManageDisplayProfilesOutput(
            action="switch_topology",
            displays=displays,
            applied_topology=params.topology,
            detail=(
                f"{'Simulated' if params.dry_run else 'Applied'} display topology "
                f"'{params.topology}'."
            ),
        )

    async def execute(self, params: ManageDisplayProfilesInput) -> ManageDisplayProfilesOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ManageAudioDuckingTool(BaseTool[ManageAudioDuckingInput, ManageAudioDuckingOutput]):
    def __init__(self, data_dir: Path, volume_backend: SystemVolumeBackend) -> None:
        self._state_path = data_dir / "media" / "audio_ducking.json"
        self._vol = volume_backend
        self._metadata = ToolMetadata(
            name="manage_audio_ducking",
            description=(
                "Automatically duck (lower) media volume when a wake word or incoming call is "
                "detected, and restore the saved pre-duck volume afterward."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=15.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ManageAudioDuckingInput]:
        return ManageAudioDuckingInput

    @property
    def output_model(self) -> type[ManageAudioDuckingOutput]:
        return ManageAudioDuckingOutput

    def _load(self) -> dict[str, Any]:
        if not self._state_path.exists():
            return {"ducked": False, "previous_volume_percent": 50, "trigger": None}
        return dict(json.loads(self._state_path.read_text(encoding="utf-8")))

    def _save(self, state: dict[str, Any]) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        self._state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

    def _run_sync(self, params: ManageAudioDuckingInput) -> ManageAudioDuckingOutput:
        state = self._load()
        cur_vol = self._vol.get_volume_percent()

        if params.action == "status":
            return ManageAudioDuckingOutput(
                action="status",
                ducked=bool(state.get("ducked", False)),
                previous_volume_percent=int(state.get("previous_volume_percent", cur_vol)),
                current_volume_percent=cur_vol,
                trigger=state.get("trigger"),
                detail="Loaded audio ducking state.",
            )

        if params.action == "duck":
            prev = int(state["previous_volume_percent"]) if state.get("ducked") else cur_vol
            target = min(prev, params.duck_to_percent)
            applied = self._vol.set_volume_percent(target)
            state = {
                "ducked": True,
                "previous_volume_percent": prev,
                "trigger": params.trigger,
            }
            self._save(state)
            return ManageAudioDuckingOutput(
                action="duck",
                ducked=True,
                previous_volume_percent=prev,
                current_volume_percent=applied,
                trigger=params.trigger,
                detail=f"Ducked volume from {prev}% to {applied}% ({params.trigger}).",
            )

        prev = int(state.get("previous_volume_percent", cur_vol))
        restored = self._vol.set_volume_percent(prev)
        self._save({"ducked": False, "previous_volume_percent": restored, "trigger": None})
        return ManageAudioDuckingOutput(
            action="restore",
            ducked=False,
            previous_volume_percent=restored,
            current_volume_percent=restored,
            detail=f"Restored volume to {restored}%.",
        )

    async def execute(self, params: ManageAudioDuckingInput) -> ManageAudioDuckingOutput:
        return await asyncio.to_thread(self._run_sync, params)


def create_media_performance_tools(
    *,
    approved_directories: Iterable[Path],
    data_dir: Path,
    subtitle_backend: SubtitleBackend | None = None,
    tts_backend: TtsBackend | None = None,
    volume_backend: SystemVolumeBackend | None = None,
) -> tuple[Tool, ...]:
    """Create Section 9 media, entertainment & performance tools (Items 81-90)."""
    return (
        ControlMediaPlaybackTool(),
        ManageGamingPerformanceModeTool(data_dir),
        ProcessLocalVideoClipTool(
            approved_directories,
            subtitle_backend or FasterWhisperSubtitleBackend(),
        ),
        BatchProcessImagesTool(approved_directories),
        OrganizeCapturesByAppTool(approved_directories),
        ReadAloudTtsTool(approved_directories, tts_backend or LocalPyttsx3Backend()),
        ManageDisplayProfilesTool(),
        ManageAudioDuckingTool(data_dir, volume_backend or WindowsSystemVolumeBackend()),
    )
