"""Windows OS control tools: master volume, display brightness, power plans, and power state."""

from __future__ import annotations

import asyncio
import ctypes
import re
import subprocess
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from pydantic import Field, model_validator

from aura.tools.base import BaseTool, Tool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError

_POWER_SCHEME_RE = re.compile(r"Power Scheme GUID:\s*([0-9a-fA-F-]{36})\s*\((.+?)\)\s*(\*?)\s*$")
_KNOWN_POWER_ALIASES: dict[str, str] = {
    "balanced": "381b4222-f694-41f0-9685-ff5bb260df2e",
    "power_saver": "a1841308-3541-4fab-bc81-f71556f20b4a",
    "power saver": "a1841308-3541-4fab-bc81-f71556f20b4a",
    "saver": "a1841308-3541-4fab-bc81-f71556f20b4a",
    "high_performance": "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c",
    "high performance": "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c",
    "performance": "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c",
}


@dataclass(frozen=True)
class VolumeSnapshot:
    """Verified Windows Core Audio endpoint volume state."""

    volume_percent: int
    muted: bool


@dataclass(frozen=True)
class PowerPlanSnapshot:
    """One Windows power scheme reported by powercfg."""

    guid: str
    name: str
    active: bool


@runtime_checkable
class OSControlBackend(Protocol):
    """Injectable OS backend protocol so unit tests never mutate live hardware."""

    def get_volume(self) -> VolumeSnapshot: ...
    def set_volume(
        self,
        *,
        volume_percent: int | None = None,
        muted: bool | None = None,
    ) -> VolumeSnapshot: ...
    def get_brightness(self) -> int: ...
    def set_brightness(self, brightness_percent: int) -> int: ...
    def list_power_plans(self) -> tuple[PowerPlanSnapshot, ...]: ...
    def set_power_plan(self, plan_query: str) -> PowerPlanSnapshot: ...
    def power_action(
        self,
        action: Literal["lock", "sleep", "hibernate", "restart", "shutdown", "cancel_shutdown"],
        *,
        delay_seconds: int = 0,
        force: bool = False,
    ) -> str: ...


class WindowsOSControlBackend:
    """Native Windows backend using comtypes Core Audio, WMI brightness, and powercfg."""

    @staticmethod
    def _with_endpoint_volume(callback):
        """Invoke callback(IAudioEndpointVolume) inside an initialized COM apartment."""
        try:
            from ctypes import POINTER, c_float, c_int, c_uint, c_void_p, c_wchar_p

            import comtypes
            from comtypes import CLSCTX_ALL, COMMETHOD, GUID, IUnknown
        except ImportError as exc:
            raise ToolExecutionError("Windows Core Audio control requires 'comtypes'.") from exc

        class IAudioEndpointVolume(IUnknown):
            _iid_ = GUID("{5CDF2C82-841E-4546-9722-0CF74078229A}")
            _methods_ = [
                COMMETHOD(
                    [], ctypes.HRESULT, "RegisterControlChangeNotify", (["in"], c_void_p, "pNotify")
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "UnregisterControlChangeNotify",
                    (["in"], c_void_p, "pNotify"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "GetChannelCount",
                    (["out"], POINTER(c_uint), "pnChannelCount"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "SetMasterVolumeLevel",
                    (["in"], c_float, "fLevelDB"),
                    (["in"], c_void_p, "pguidEventContext"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "SetMasterVolumeLevelScalar",
                    (["in"], c_float, "fLevel"),
                    (["in"], c_void_p, "pguidEventContext"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "GetMasterVolumeLevel",
                    (["out"], POINTER(c_float), "pfLevelDB"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "GetMasterVolumeLevelScalar",
                    (["out"], POINTER(c_float), "pfLevel"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "SetChannelVolumeLevel",
                    (["in"], c_uint, "nChannel"),
                    (["in"], c_float, "fLevelDB"),
                    (["in"], c_void_p, "pguidEventContext"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "SetChannelVolumeLevelScalar",
                    (["in"], c_uint, "nChannel"),
                    (["in"], c_float, "fLevel"),
                    (["in"], c_void_p, "pguidEventContext"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "GetChannelVolumeLevel",
                    (["in"], c_uint, "nChannel"),
                    (["out"], POINTER(c_float), "pfLevelDB"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "GetChannelVolumeLevelScalar",
                    (["in"], c_uint, "nChannel"),
                    (["out"], POINTER(c_float), "pfLevel"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "SetMute",
                    (["in"], c_int, "bMute"),
                    (["in"], c_void_p, "pguidEventContext"),
                ),
                COMMETHOD([], ctypes.HRESULT, "GetMute", (["out"], POINTER(c_int), "pbMute")),
            ]

        class IMMDevice(IUnknown):
            _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
            _methods_ = [
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "Activate",
                    (["in"], POINTER(GUID), "iid"),
                    (["in"], c_uint, "dwClsCtx"),
                    (["in"], c_void_p, "pActivationParams"),
                    (["out"], POINTER(POINTER(IUnknown)), "ppInterface"),
                ),
            ]

        class IMMDeviceEnumerator(IUnknown):
            _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
            _methods_ = [
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "EnumAudioEndpoints",
                    (["in"], c_int, "dataFlow"),
                    (["in"], c_uint, "dwStateMask"),
                    (["out"], POINTER(c_void_p), "ppDevices"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "GetDefaultAudioEndpoint",
                    (["in"], c_int, "dataFlow"),
                    (["in"], c_int, "role"),
                    (["out"], POINTER(POINTER(IMMDevice)), "ppEndpoint"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "GetDevice",
                    (["in"], c_wchar_p, "pwstrId"),
                    (["out"], POINTER(POINTER(IMMDevice)), "ppDevice"),
                ),
            ]

        clsid_enumerator = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
        com_init = False
        try:
            comtypes.CoInitialize()
            com_init = True
        except OSError:
            com_init = False
        try:
            enumerator = comtypes.CoCreateInstance(
                clsid_enumerator,
                interface=IMMDeviceEnumerator,
                clsctx=CLSCTX_ALL,
            )
            # eRender=0, eConsole=0
            device = enumerator.GetDefaultAudioEndpoint(0, 0)
            interface = device.Activate(
                ctypes.byref(IAudioEndpointVolume._iid_),
                CLSCTX_ALL,
                None,
            )
            endpoint = interface.QueryInterface(IAudioEndpointVolume)
            return callback(endpoint)
        except Exception as exc:
            raise ToolExecutionError(f"Failed to access Windows audio endpoint: {exc}") from exc
        finally:
            if com_init:
                comtypes.CoUninitialize()

    def get_volume(self) -> VolumeSnapshot:
        def _read(endpoint) -> VolumeSnapshot:
            scalar = float(endpoint.GetMasterVolumeLevelScalar())
            muted = bool(endpoint.GetMute())
            percent = max(0, min(100, int(round(scalar * 100.0))))
            return VolumeSnapshot(volume_percent=percent, muted=muted)

        return self._with_endpoint_volume(_read)

    def set_volume(
        self,
        *,
        volume_percent: int | None = None,
        muted: bool | None = None,
    ) -> VolumeSnapshot:
        def _write_and_verify(endpoint) -> VolumeSnapshot:
            if volume_percent is not None:
                scalar = max(0.0, min(1.0, float(volume_percent) / 100.0))
                endpoint.SetMasterVolumeLevelScalar(scalar, None)
            if muted is not None:
                endpoint.SetMute(1 if muted else 0, None)
            actual_scalar = float(endpoint.GetMasterVolumeLevelScalar())
            actual_muted = bool(endpoint.GetMute())
            actual_percent = max(0, min(100, int(round(actual_scalar * 100.0))))
            return VolumeSnapshot(volume_percent=actual_percent, muted=actual_muted)

        return self._with_endpoint_volume(_write_and_verify)

    def _get_brightness_com(self) -> int | None:
        """Read laptop screen brightness via native COM WMI (avoids ~2.5s PowerShell startup)."""
        try:
            import comtypes
            import comtypes.client
        except Exception:
            return None

        com_init = False
        try:
            comtypes.CoInitialize()
            com_init = True
        except OSError:
            com_init = False
        try:
            locator = comtypes.client.CreateObject("WbemScripting.SWbemLocator")
            svc = locator.ConnectServer(".", r"root\WMI")
            items = svc.ExecQuery("SELECT CurrentBrightness FROM WmiMonitorBrightness")
            for item in items:
                val = item.Properties_("CurrentBrightness").Value
                if val is not None:
                    return max(0, min(100, int(val)))
            return None
        except Exception:
            return None
        finally:
            if com_init:
                comtypes.CoUninitialize()

    def _set_brightness_com(self, level: int) -> int | None:
        """Update laptop screen brightness via native COM WMI without PowerShell overhead."""
        try:
            import comtypes
            import comtypes.client
        except Exception:
            return None

        comtypes.CoInitialize()
        try:
            locator = comtypes.client.CreateObject("WbemScripting.SWbemLocator")
            svc = locator.ConnectServer(".", r"root\WMI")
            methods = svc.ExecQuery("SELECT * FROM WmiMonitorBrightnessMethods")
            updated = False
            for item in methods:
                item.WmiSetBrightness(1, int(level))
                updated = True
                break
            if not updated:
                return None
            items = svc.ExecQuery("SELECT CurrentBrightness FROM WmiMonitorBrightness")
            for item in items:
                val = item.Properties_("CurrentBrightness").Value
                if val is not None:
                    return max(0, min(100, int(val)))
            return int(level)
        except Exception:
            return None
        finally:
            comtypes.CoUninitialize()

    def get_brightness(self) -> int:
        fast_level = self._get_brightness_com()
        if fast_level is not None:
            return fast_level

        res = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                (
                    "(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness "
                    "| Select-Object -First 1 CurrentBrightness).CurrentBrightness"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        raw = (res.stdout or "").strip()
        if res.returncode != 0 or not raw.isdigit():
            detail = (res.stderr or raw or "WMI monitor brightness unavailable").strip()
            raise ToolExecutionError(f"Unable to read screen brightness: {detail}")
        return max(0, min(100, int(raw)))

    def set_brightness(self, brightness_percent: int) -> int:
        level = max(0, min(100, int(brightness_percent)))
        fast_level = self._set_brightness_com(level)
        if fast_level is not None:
            return fast_level

        cmd = (
            "$m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods "
            "| Select-Object -First 1; "
            "if ($null -eq $m) { throw 'No WMI-controllable display found.' }; "
            "Invoke-CimMethod -InputObject $m -MethodName WmiSetBrightness "
            f"-Arguments @{{Timeout=1; Brightness={level}}} | Out-Null; "
            "(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness "
            "| Select-Object -First 1 CurrentBrightness).CurrentBrightness"
        )
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", cmd],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        raw = (res.stdout or "").strip()
        if res.returncode != 0 or not raw.isdigit():
            detail = (res.stderr or raw or "WMI brightness update failed").strip()
            raise ToolExecutionError(f"Unable to set screen brightness: {detail}")
        return max(0, min(100, int(raw)))

    def list_power_plans(self) -> tuple[PowerPlanSnapshot, ...]:
        res = subprocess.run(
            ["powercfg", "/list"],
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
        if res.returncode != 0:
            raise ToolExecutionError(f"powercfg /list failed: {(res.stderr or res.stdout).strip()}")
        plans: list[PowerPlanSnapshot] = []
        for line in res.stdout.splitlines():
            match = _POWER_SCHEME_RE.search(line.strip())
            if match:
                plans.append(
                    PowerPlanSnapshot(
                        guid=match.group(1).lower(),
                        name=match.group(2).strip(),
                        active=bool(match.group(3)),
                    )
                )
        return tuple(plans)

    def set_power_plan(self, plan_query: str) -> PowerPlanSnapshot:
        plans = self.list_power_plans()
        if not plans:
            raise ToolExecutionError("No Windows power plans were reported by powercfg.")

        normalized = plan_query.strip().lower()
        target_guid = _KNOWN_POWER_ALIASES.get(normalized)
        matched: PowerPlanSnapshot | None = None

        for plan in plans:
            if plan.guid == normalized or (target_guid and plan.guid == target_guid):
                matched = plan
                break
        if matched is None:
            for plan in plans:
                if normalized in plan.name.lower():
                    matched = plan
                    break

        if matched is None:
            available = ", ".join(f"{p.name} ({p.guid})" for p in plans)
            raise ToolExecutionError(
                f"Power plan '{plan_query}' is not available on this device. "
                f"Available plans: {available}"
            )

        res = subprocess.run(
            ["powercfg", "/setactive", matched.guid],
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
        if res.returncode != 0:
            raise ToolExecutionError(
                f"powercfg /setactive failed: {(res.stderr or res.stdout).strip()}"
            )

        # Post-action verification
        for updated in self.list_power_plans():
            if updated.guid == matched.guid and updated.active:
                return updated
        raise ToolExecutionError(
            f"Requested power plan '{matched.name}' did not become active "
            "after powercfg /setactive."
        )

    def power_action(
        self,
        action: Literal["lock", "sleep", "hibernate", "restart", "shutdown", "cancel_shutdown"],
        *,
        delay_seconds: int = 0,
        force: bool = False,
    ) -> str:
        if action == "lock":
            ok = bool(ctypes.windll.user32.LockWorkStation())
            if not ok:
                raise ToolExecutionError("Windows LockWorkStation() failed.")
            return "Workstation locked."

        if action == "sleep":
            ok = bool(ctypes.windll.powrprof.SetSuspendState(0, 1 if force else 0, 0))
            if not ok:
                raise ToolExecutionError("Windows sleep request failed.")
            return "System sleep initiated."

        if action == "hibernate":
            res = subprocess.run(
                ["shutdown", "/h"],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if res.returncode != 0:
                raise ToolExecutionError(f"Hibernate failed: {(res.stderr or res.stdout).strip()}")
            return "System hibernate initiated."

        if action == "cancel_shutdown":
            res = subprocess.run(
                ["shutdown", "/a"],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if res.returncode != 0:
                raise ToolExecutionError(
                    f"Cancel shutdown failed: {(res.stderr or res.stdout).strip()}"
                )
            return "Scheduled shutdown/restart cancelled."

        flag = "/r" if action == "restart" else "/s"
        cmd = ["shutdown", flag, "/t", str(max(0, int(delay_seconds)))]
        if force:
            cmd.append("/f")
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=8, check=False)
        if res.returncode != 0:
            raise ToolExecutionError(
                f"System {action} command failed: {(res.stderr or res.stdout).strip()}"
            )
        return f"System {action} scheduled (delay={delay_seconds}s, force={force})."


# ---------------------------------------------------------------------------
# Strict Input / Output Models
# ---------------------------------------------------------------------------


class GetSystemVolumeInput(StrictToolModel):
    """Input for reading master audio volume and mute state."""


class GetSystemVolumeOutput(StrictToolModel):
    """Current Windows master volume percentage and mute state."""

    volume_percent: int = Field(ge=0, le=100)
    muted: bool


class SetSystemVolumeInput(StrictToolModel):
    """Input for updating system master volume and/or mute state."""

    volume_percent: int | None = Field(default=None, ge=0, le=100)
    muted: bool | None = None

    @model_validator(mode="after")
    def require_at_least_one_field(self) -> SetSystemVolumeInput:
        if self.volume_percent is None and self.muted is None:
            raise ValueError("Specify at least one of 'volume_percent' or 'muted'.")
        return self


class SetSystemVolumeOutput(StrictToolModel):
    """Verified master volume and mute state after applying the update."""

    volume_percent: int = Field(ge=0, le=100)
    muted: bool
    verified: bool = True


class GetScreenBrightnessInput(StrictToolModel):
    """Input for reading current display brightness."""


class GetScreenBrightnessOutput(StrictToolModel):
    """Current display brightness percentage."""

    brightness_percent: int = Field(ge=0, le=100)


class SetScreenBrightnessInput(StrictToolModel):
    """Input for setting display brightness percentage."""

    brightness_percent: int = Field(ge=0, le=100)


class SetScreenBrightnessOutput(StrictToolModel):
    """Verified display brightness percentage after applying the change."""

    brightness_percent: int = Field(ge=0, le=100)
    verified: bool = True


class PowerPlanInfo(StrictToolModel):
    """Serialized Windows power scheme entry."""

    guid: str
    name: str
    active: bool


class ListPowerPlansInput(StrictToolModel):
    """Input for listing available Windows power plans."""


class ListPowerPlansOutput(StrictToolModel):
    """Available Windows power plans and the currently active scheme."""

    plans: tuple[PowerPlanInfo, ...]
    active_plan_name: str | None = None
    active_plan_guid: str | None = None


class SetPowerPlanInput(StrictToolModel):
    """Input for activating a Windows power plan by name or GUID."""

    plan: str = Field(
        min_length=2,
        max_length=120,
        description=(
            "Power plan name (e.g., 'Balanced', 'Power Saver', 'High Performance') or GUID."
        ),
    )


class SetPowerPlanOutput(StrictToolModel):
    """Verified active power plan after switching."""

    guid: str
    name: str
    active: bool = True


class SystemPowerActionInput(StrictToolModel):
    """Input for lock, sleep, hibernate, restart, shutdown, or cancel_shutdown."""

    action: Literal["lock", "sleep", "hibernate", "restart", "shutdown", "cancel_shutdown"]
    delay_seconds: int = Field(default=0, ge=0, le=86400)
    force: bool = False


class SystemPowerActionOutput(StrictToolModel):
    """Result summary for an executed OS power action."""

    action: str
    delay_seconds: int = Field(ge=0)
    message: str


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------


class GetSystemVolumeTool(BaseTool[GetSystemVolumeInput, GetSystemVolumeOutput]):
    """Read current Windows master volume and mute state."""

    def __init__(self, backend: OSControlBackend) -> None:
        self._backend = backend
        self._metadata = ToolMetadata(
            name="get_system_volume",
            description=(
                "Read current Windows master audio volume percentage (0-100) and mute state."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[GetSystemVolumeInput]:
        return GetSystemVolumeInput

    @property
    def output_model(self) -> type[GetSystemVolumeOutput]:
        return GetSystemVolumeOutput

    async def execute(self, params: GetSystemVolumeInput) -> GetSystemVolumeOutput:
        _ = params
        snap = await asyncio.to_thread(self._backend.get_volume)
        return GetSystemVolumeOutput(volume_percent=snap.volume_percent, muted=snap.muted)


class SetSystemVolumeTool(BaseTool[SetSystemVolumeInput, SetSystemVolumeOutput]):
    """Set Windows master volume percentage and/or mute state with verification."""

    def __init__(self, backend: OSControlBackend) -> None:
        self._backend = backend
        self._metadata = ToolMetadata(
            name="set_system_volume",
            description=(
                "Set Windows master audio volume (0-100) and/or mute/unmute state and verify."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[SetSystemVolumeInput]:
        return SetSystemVolumeInput

    @property
    def output_model(self) -> type[SetSystemVolumeOutput]:
        return SetSystemVolumeOutput

    async def execute(self, params: SetSystemVolumeInput) -> SetSystemVolumeOutput:
        snap = await asyncio.to_thread(
            self._backend.set_volume,
            volume_percent=params.volume_percent,
            muted=params.muted,
        )
        return SetSystemVolumeOutput(
            volume_percent=snap.volume_percent,
            muted=snap.muted,
            verified=True,
        )


class GetScreenBrightnessTool(BaseTool[GetScreenBrightnessInput, GetScreenBrightnessOutput]):
    """Read current laptop display brightness percentage via WMI."""

    def __init__(self, backend: OSControlBackend) -> None:
        self._backend = backend
        self._metadata = ToolMetadata(
            name="get_screen_brightness",
            description="Read the current display screen brightness percentage (0-100).",
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[GetScreenBrightnessInput]:
        return GetScreenBrightnessInput

    @property
    def output_model(self) -> type[GetScreenBrightnessOutput]:
        return GetScreenBrightnessOutput

    async def execute(self, params: GetScreenBrightnessInput) -> GetScreenBrightnessOutput:
        _ = params
        level = await asyncio.to_thread(self._backend.get_brightness)
        return GetScreenBrightnessOutput(brightness_percent=level)


class SetScreenBrightnessTool(BaseTool[SetScreenBrightnessInput, SetScreenBrightnessOutput]):
    """Set laptop display brightness percentage via WMI and verify."""

    def __init__(self, backend: OSControlBackend) -> None:
        self._backend = backend
        self._metadata = ToolMetadata(
            name="set_screen_brightness",
            description=(
                "Set display screen brightness percentage (0-100) and verify post-action level."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=12.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[SetScreenBrightnessInput]:
        return SetScreenBrightnessInput

    @property
    def output_model(self) -> type[SetScreenBrightnessOutput]:
        return SetScreenBrightnessOutput

    async def execute(self, params: SetScreenBrightnessInput) -> SetScreenBrightnessOutput:
        actual = await asyncio.to_thread(self._backend.set_brightness, params.brightness_percent)
        return SetScreenBrightnessOutput(brightness_percent=actual, verified=True)


class ListPowerPlansTool(BaseTool[ListPowerPlansInput, ListPowerPlansOutput]):
    """List available Windows power plans and identify the active scheme."""

    def __init__(self, backend: OSControlBackend) -> None:
        self._backend = backend
        self._metadata = ToolMetadata(
            name="list_power_plans",
            description="List available Windows power plans and show which power scheme is active.",
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ListPowerPlansInput]:
        return ListPowerPlansInput

    @property
    def output_model(self) -> type[ListPowerPlansOutput]:
        return ListPowerPlansOutput

    async def execute(self, params: ListPowerPlansInput) -> ListPowerPlansOutput:
        _ = params
        plans = await asyncio.to_thread(self._backend.list_power_plans)
        serialized = tuple(PowerPlanInfo(guid=p.guid, name=p.name, active=p.active) for p in plans)
        active = next((p for p in serialized if p.active), None)
        return ListPowerPlansOutput(
            plans=serialized,
            active_plan_name=active.name if active else None,
            active_plan_guid=active.guid if active else None,
        )


class SetPowerPlanTool(BaseTool[SetPowerPlanInput, SetPowerPlanOutput]):
    """Switch active Windows power plan and verify activation."""

    def __init__(self, backend: OSControlBackend) -> None:
        self._backend = backend
        self._metadata = ToolMetadata(
            name="set_power_plan",
            description=(
                "Switch the active Windows power plan "
                "(e.g., Balanced, Power Saver, High Performance)."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[SetPowerPlanInput]:
        return SetPowerPlanInput

    @property
    def output_model(self) -> type[SetPowerPlanOutput]:
        return SetPowerPlanOutput

    async def execute(self, params: SetPowerPlanInput) -> SetPowerPlanOutput:
        updated = await asyncio.to_thread(self._backend.set_power_plan, params.plan)
        return SetPowerPlanOutput(guid=updated.guid, name=updated.name, active=updated.active)


class SystemPowerActionTool(BaseTool[SystemPowerActionInput, SystemPowerActionOutput]):
    """Lock, sleep, hibernate, restart, or shut down the PC under explicit approval."""

    def __init__(self, backend: OSControlBackend) -> None:
        self._backend = backend
        self._metadata = ToolMetadata(
            name="system_power_action",
            description=(
                "Lock, sleep, hibernate, restart, shut down, or cancel a scheduled shutdown "
                "on this Windows PC (approval-gated)."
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
    def input_model(self) -> type[SystemPowerActionInput]:
        return SystemPowerActionInput

    @property
    def output_model(self) -> type[SystemPowerActionOutput]:
        return SystemPowerActionOutput

    async def execute(self, params: SystemPowerActionInput) -> SystemPowerActionOutput:
        message = await asyncio.to_thread(
            self._backend.power_action,
            params.action,
            delay_seconds=params.delay_seconds,
            force=params.force,
        )
        return SystemPowerActionOutput(
            action=params.action,
            delay_seconds=params.delay_seconds,
            message=message,
        )


def create_os_control_tools(backend: OSControlBackend | None = None) -> tuple[Tool, ...]:
    """Create the Windows OS control tool suite."""
    active_backend = backend or WindowsOSControlBackend()
    return (
        GetSystemVolumeTool(active_backend),
        SetSystemVolumeTool(active_backend),
        GetScreenBrightnessTool(active_backend),
        SetScreenBrightnessTool(active_backend),
        ListPowerPlansTool(active_backend),
        SetPowerPlanTool(active_backend),
        SystemPowerActionTool(active_backend),
    )
