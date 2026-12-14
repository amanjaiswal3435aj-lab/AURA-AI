"""Extended Windows OS controls: Night Light, wireless radios, audio devices, and hung processes."""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import subprocess
import winreg
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

import psutil
from pydantic import Field, model_validator

from aura.tools.base import BaseTool, Tool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError

_NIGHT_LIGHT_STATE_SUBKEY = (
    r"Software\Microsoft\Windows\CurrentVersion\CloudStore\Store\DefaultAccount\Current"
    r"\default$windows.data.bluelightreduction.bluelightreductionstate"
    r"\windows.data.bluelightreduction.bluelightreductionstate"
)
_NIGHT_LIGHT_SETTINGS_SUBKEY = (
    r"Software\Microsoft\Windows\CurrentVersion\CloudStore\Store\DefaultAccount\Current"
    r"\default$windows.data.bluelightreduction.settings"
    r"\windows.data.bluelightreduction.settings"
)
_AIRPLANE_MODE_SUBKEY = r"System\CurrentControlSet\Control\RadioManagement\SystemRadioState"
_NIGHT_LIGHT_MIN_KELVIN = 1200
_NIGHT_LIGHT_MAX_KELVIN = 6500
_NIGHT_LIGHT_TEMP_MARKER = b"\xcf\x28"

RadioTarget = Literal["wifi", "bluetooth", "airplane_mode"]


@dataclass(frozen=True)
class NightLightSnapshot:
    enabled: bool
    strength_percent: int | None = None
    color_temperature_kelvin: int | None = None
    source: str = "windows_cloudstore"


@dataclass(frozen=True)
class WirelessRadioSnapshot:
    name: str
    kind: str
    state: str


@dataclass(frozen=True)
class BluetoothDeviceSnapshot:
    name: str
    status: str
    instance_id: str


@dataclass(frozen=True)
class WirelessStatusSnapshot:
    radios: tuple[WirelessRadioSnapshot, ...]
    bluetooth_devices: tuple[BluetoothDeviceSnapshot, ...]
    airplane_mode: bool | None = None


@dataclass(frozen=True)
class AudioDeviceSnapshot:
    device_id: str
    name: str
    direction: Literal["output", "input"]
    is_default: bool


@dataclass(frozen=True)
class UnresponsiveProcessSnapshot:
    pid: int
    name: str
    window_title: str
    create_time: float
    memory_mb: float
    protected: bool


@runtime_checkable
class ExtendedOSControlBackend(Protocol):
    """Injectable backend protocol for extended OS controls."""

    def get_night_light(self) -> NightLightSnapshot: ...
    def set_night_light(
        self,
        *,
        enabled: bool | None = None,
        strength_percent: int | None = None,
    ) -> NightLightSnapshot: ...
    def list_wireless_status(self) -> WirelessStatusSnapshot: ...
    def set_wireless_radio(
        self,
        radio: RadioTarget,
        enabled: bool,
    ) -> WirelessRadioSnapshot: ...
    def manage_bluetooth_device(
        self,
        device_query: str,
        action: Literal["connect", "disconnect"],
    ) -> BluetoothDeviceSnapshot: ...
    def list_audio_devices(
        self,
        direction: Literal["all", "output", "input"] = "all",
    ) -> tuple[AudioDeviceSnapshot, ...]: ...
    def set_default_audio_device(
        self,
        device_query: str,
        direction: Literal["output", "input"] = "output",
    ) -> AudioDeviceSnapshot: ...
    def find_unresponsive_processes(
        self,
        protected_processes: frozenset[str],
    ) -> tuple[UnresponsiveProcessSnapshot, ...]: ...
    def terminate_unresponsive_process(
        self,
        pid: int,
        create_time: float,
        *,
        force: bool,
        protected_processes: frozenset[str],
    ) -> str: ...


def _bump_cloudstore_timestamp(buf: bytearray) -> None:
    """Increment the 5-byte CloudStore timestamp (bytes 10..14) so Windows applies changes."""
    for i in range(10, min(15, len(buf))):
        if buf[i] != 0xFF:
            buf[i] = (buf[i] + 1) & 0xFF
            break


def _decode_night_light_enabled(raw: bytes) -> bool:
    """Detect Windows 10/11 Night Light enabled state from CloudStore Data bytes."""
    if len(raw) >= 25 and raw[18] == 0x15 and raw[23] == 0x10 and raw[24] == 0x00:
        return True
    if len(raw) >= 19 and raw[18] == 0x15:
        return True
    return False


def _encode_night_light_bytes(raw: bytes, enabled: bool) -> bytes:
    """Toggle Windows CloudStore Night Light Data payload while preserving user metadata."""
    current = _decode_night_light_enabled(raw)
    if current == enabled:
        return raw
    if len(raw) < 25:
        raise ToolExecutionError(
            "Night Light registry payload has an unsupported format on this Windows build."
        )
    if enabled:
        out = bytearray(len(raw) + 2)
        out[0:23] = raw[0:23]
        out[18] = 0x15
        out[23] = 0x10
        out[24] = 0x00
        out[25:] = raw[23:]
    else:
        out = bytearray(len(raw) - 2)
        out[0:23] = raw[0:23]
        out[18] = 0x13
        out[23:] = raw[25:]
    _bump_cloudstore_timestamp(out)
    return bytes(out)


def _strength_to_kelvin(strength_percent: int) -> int:
    """Map Night Light strength percentage (0=cool 6500K, 100=warm 1200K) to Kelvin."""
    clamped = max(0, min(100, int(strength_percent)))
    span = _NIGHT_LIGHT_MAX_KELVIN - _NIGHT_LIGHT_MIN_KELVIN
    return int(round(_NIGHT_LIGHT_MAX_KELVIN - (clamped / 100.0) * span))


def _kelvin_to_strength(kelvin: int) -> int:
    """Map Kelvin (1200K..6500K) back to Windows Night Light strength percentage (0..100)."""
    clamped = max(_NIGHT_LIGHT_MIN_KELVIN, min(_NIGHT_LIGHT_MAX_KELVIN, int(kelvin)))
    span = _NIGHT_LIGHT_MAX_KELVIN - _NIGHT_LIGHT_MIN_KELVIN
    return max(0, min(100, int(round(((_NIGHT_LIGHT_MAX_KELVIN - clamped) / span) * 100.0))))


def _decode_night_light_kelvin(raw: bytes) -> int | None:
    """Extract Kelvin color temperature from Windows CloudStore bluelightreduction.settings."""
    idx = raw.find(_NIGHT_LIGHT_TEMP_MARKER, 20)
    if idx < 0 or idx + 3 >= len(raw):
        return None
    lo = raw[idx + 2]
    hi = raw[idx + 3]
    kelvin = ((lo & 0x7F) >> 1) | (hi << 6)
    if not (500 <= kelvin <= 10000):
        return None
    return kelvin


def _encode_night_light_strength_bytes(raw: bytes, strength_percent: int) -> bytes:
    """Update the color-temperature bytes in CloudStore bluelightreduction.settings."""
    idx = raw.find(_NIGHT_LIGHT_TEMP_MARKER, 20)
    if idx < 0 or idx + 3 >= len(raw):
        raise ToolExecutionError(
            "Night Light color-temperature marker (cf 28) was not found in CloudStore settings."
        )
    kelvin = _strength_to_kelvin(strength_percent)
    lo = ((kelvin & 0x3F) << 1) | 0x80
    hi = (kelvin >> 6) & 0xFF
    out = bytearray(raw)
    out[idx + 2] = lo
    out[idx + 3] = hi
    _bump_cloudstore_timestamp(out)
    return bytes(out)


class WindowsExtendedOSControlBackend:
    """Native Windows 10/11 implementation using WinReg, WinRT Radios, Core Audio COM, and Win32."""

    @staticmethod
    def _run_ps_json(script: str, *, timeout: float = 15.0):
        res = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        stdout = (res.stdout or "").strip()
        stderr = (res.stderr or "").strip()
        if res.returncode != 0:
            raise ToolExecutionError(stderr or stdout or "PowerShell command failed.")
        if not stdout:
            return None
        try:
            return json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise ToolExecutionError(f"Unexpected PowerShell JSON output: {stdout[:200]}") from exc

    # --- Night Light ---

    def _read_night_light_temperature(self) -> tuple[int | None, int | None]:
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                _NIGHT_LIGHT_SETTINGS_SUBKEY,
                0,
                winreg.KEY_READ,
            ) as key:
                raw, _ = winreg.QueryValueEx(key, "Data")
        except OSError:
            return None, None
        if not isinstance(raw, (bytes, bytearray)):
            return None, None
        kelvin = _decode_night_light_kelvin(bytes(raw))
        if kelvin is None:
            return None, None
        return _kelvin_to_strength(kelvin), kelvin

    def get_night_light(self) -> NightLightSnapshot:
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                _NIGHT_LIGHT_STATE_SUBKEY,
                0,
                winreg.KEY_READ,
            ) as key:
                raw, _ = winreg.QueryValueEx(key, "Data")
        except OSError as exc:
            raise ToolExecutionError(f"Unable to read Windows Night Light state: {exc}") from exc
        if not isinstance(raw, (bytes, bytearray)):
            raise ToolExecutionError("Unexpected Night Light registry value type.")
        strength, kelvin = self._read_night_light_temperature()
        return NightLightSnapshot(
            enabled=_decode_night_light_enabled(bytes(raw)),
            strength_percent=strength,
            color_temperature_kelvin=kelvin,
        )

    def set_night_light(
        self,
        *,
        enabled: bool | None = None,
        strength_percent: int | None = None,
    ) -> NightLightSnapshot:
        if strength_percent is not None:
            try:
                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    _NIGHT_LIGHT_SETTINGS_SUBKEY,
                    0,
                    winreg.KEY_READ | winreg.KEY_SET_VALUE,
                ) as key:
                    raw, reg_type = winreg.QueryValueEx(key, "Data")
                    updated = _encode_night_light_strength_bytes(bytes(raw), strength_percent)
                    winreg.SetValueEx(key, "Data", 0, reg_type, updated)
            except OSError as exc:
                raise ToolExecutionError(
                    f"Unable to update Windows Night Light strength: {exc}"
                ) from exc

        if enabled is not None:
            try:
                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    _NIGHT_LIGHT_STATE_SUBKEY,
                    0,
                    winreg.KEY_READ | winreg.KEY_SET_VALUE,
                ) as key:
                    raw, reg_type = winreg.QueryValueEx(key, "Data")
                    updated = _encode_night_light_bytes(bytes(raw), enabled)
                    winreg.SetValueEx(key, "Data", 0, reg_type, updated)
            except OSError as exc:
                raise ToolExecutionError(
                    f"Unable to update Windows Night Light state: {exc}"
                ) from exc

        return self.get_night_light()

    # --- Wireless Radios & Bluetooth Devices ---

    @staticmethod
    def _winrt_radios_prelude() -> str:
        return (
            "Add-Type -AssemblyName System.Runtime.WindowsRuntime; "
            "$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | "
            "Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and "
            "$_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]; "
            "function Await($WinRtTask, $ResultType) { "
            "$asTask = $asTaskGeneric.MakeGenericMethod($ResultType); "
            "$netTask = $asTask.Invoke($null, @($WinRtTask)); "
            "$netTask.Wait(10000) | Out-Null; "
            "return $netTask.Result }; "
            "[Windows.Devices.Radios.Radio,Windows.System.Devices,"
            "ContentType=WindowsRuntime] | Out-Null; "
            "[Windows.Devices.Radios.RadioAccessStatus,Windows.System.Devices,"
            "ContentType=WindowsRuntime] | Out-Null; "
            "[Windows.Devices.Radios.RadioState,Windows.System.Devices,"
            "ContentType=WindowsRuntime] | Out-Null; "
            "Await ([Windows.Devices.Radios.Radio]::RequestAccessAsync()) "
            "([Windows.Devices.Radios.RadioAccessStatus]) | Out-Null; "
            "$radios = Await ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) "
            "([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]]); "
        )

    def _read_airplane_mode(self) -> bool | None:
        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                _AIRPLANE_MODE_SUBKEY,
                0,
                winreg.KEY_READ,
            ) as key:
                val, _ = winreg.QueryValueEx(key, "")
                return bool(int(val) == 1)
        except OSError:
            return None

    def list_wireless_status(self) -> WirelessStatusSnapshot:
        script = (
            self._winrt_radios_prelude()
            + "$radioOut = @($radios | ForEach-Object { "
            + "@{ name=$_.Name; kind=$_.Kind.ToString(); state=$_.State.ToString() } }); "
            + "$btDevs = @(Get-PnpDevice -Class Bluetooth -ErrorAction SilentlyContinue | "
            + "Where-Object { $_.InstanceId -like 'BTHENUM\\DEV_*' "
            + "-or $_.InstanceId -like 'BTHLE\\DEV_*' } | "
            + "Select-Object -First 20 | ForEach-Object { "
            + "@{ name=$_.FriendlyName; status=$_.Status.ToString(); "
            + "instance_id=$_.InstanceId } }); "
            + "@{ radios=$radioOut; bluetooth_devices=$btDevs } | ConvertTo-Json -Depth 4 -Compress"
        )
        data = self._run_ps_json(script, timeout=18.0) or {}
        raw_radios = data.get("radios") or []
        if isinstance(raw_radios, dict):
            raw_radios = [raw_radios]
        raw_bt = data.get("bluetooth_devices") or []
        if isinstance(raw_bt, dict):
            raw_bt = [raw_bt]

        radios = tuple(
            WirelessRadioSnapshot(
                name=str(r.get("name", "")),
                kind=str(r.get("kind", "")).lower(),
                state=str(r.get("state", "")).lower(),
            )
            for r in raw_radios
            if isinstance(r, dict)
        )
        bt_devices = tuple(
            BluetoothDeviceSnapshot(
                name=str(d.get("name", "")),
                status=str(d.get("status", "")),
                instance_id=str(d.get("instance_id", "")),
            )
            for d in raw_bt
            if isinstance(d, dict) and d.get("name")
        )
        return WirelessStatusSnapshot(
            radios=radios,
            bluetooth_devices=bt_devices,
            airplane_mode=self._read_airplane_mode(),
        )

    def set_wireless_radio(
        self,
        radio: RadioTarget,
        enabled: bool,
    ) -> WirelessRadioSnapshot:
        if radio == "airplane_mode":
            target_state = "Off" if enabled else "On"
            script = (
                self._winrt_radios_prelude()
                + "if ($radios.Count -eq 0) { throw 'No wireless radios found on this device.' }; "
                + "$updated = @(); "
                + "foreach ($r in $radios) { "
                + "$res = Await ($r.SetStateAsync([Windows.Devices.Radios.RadioState]"
                + f"::{target_state})) ([Windows.Devices.Radios.RadioAccessStatus]); "
                + "if ($res.ToString() -ne 'Allowed') { "
                + "throw ('Radio change denied for ' + $r.Name + ': ' + $res.ToString()) }; "
                + "$updated += $r.Kind.ToString() }; "
                + "Start-Sleep -Milliseconds 300; "
                + "@{ count=$updated.Count } | ConvertTo-Json -Compress"
            )
            self._run_ps_json(script, timeout=20.0)
            return WirelessRadioSnapshot(
                name="Airplane Mode (All Radios)",
                kind="airplane_mode",
                state="on" if enabled else "off",
            )

        target_kind = "WiFi" if radio == "wifi" else "Bluetooth"
        target_state = "On" if enabled else "Off"
        script = (
            self._winrt_radios_prelude()
            + f"$target = $radios | Where-Object {{ $_.Kind.ToString() -eq '{target_kind}' }} "
            + "| Select-Object -First 1; "
            + f"if ($null -eq $target) {{ throw 'No {target_kind} radio found on this device.' }}; "
            + "$res = Await ($target.SetStateAsync([Windows.Devices.Radios.RadioState]"
            + f"::{target_state})) ([Windows.Devices.Radios.RadioAccessStatus]); "
            + "if ($res.ToString() -ne 'Allowed') { "
            + "throw ('Radio state change denied by Windows: ' + $res.ToString()) }; "
            + "Start-Sleep -Milliseconds 300; "
            + "@{ name=$target.Name; kind=$target.Kind.ToString(); "
            + "state=$target.State.ToString() } | ConvertTo-Json -Compress"
        )
        data = self._run_ps_json(script, timeout=18.0)
        if not isinstance(data, dict):
            raise ToolExecutionError(f"Failed to verify {radio} radio state.")
        return WirelessRadioSnapshot(
            name=str(data.get("name", radio)),
            kind=str(data.get("kind", radio)).lower(),
            state=str(data.get("state", "")).lower(),
        )

    def manage_bluetooth_device(
        self,
        device_query: str,
        action: Literal["connect", "disconnect"],
    ) -> BluetoothDeviceSnapshot:
        status = self.list_wireless_status()
        q = device_query.strip().lower()
        match = next(
            (
                d
                for d in status.bluetooth_devices
                if q == d.instance_id.lower() or q in d.name.lower()
            ),
            None,
        )
        if match is None:
            names = ", ".join(d.name for d in status.bluetooth_devices) or "none found"
            raise ToolExecutionError(
                f"Paired Bluetooth device '{device_query}' not found. Paired devices: {names}"
            )
        cmdlet = "Enable-PnpDevice" if action == "connect" else "Disable-PnpDevice"
        escaped_id = match.instance_id.replace("'", "''")
        script = (
            f"try {{ {cmdlet} -InstanceId '{escaped_id}' -Confirm:$false -ErrorAction Stop }} "
            + "catch { Write-Error ($_.Exception.Message); exit 1 }; "
            + f"$d = Get-PnpDevice -InstanceId '{escaped_id}' -ErrorAction SilentlyContinue; "
            + "@{ name=$d.FriendlyName; status=$d.Status.ToString(); "
            + "instance_id=$d.InstanceId } | ConvertTo-Json -Compress"
        )
        try:
            data = self._run_ps_json(script, timeout=15.0)
        except ToolExecutionError as exc:
            low = str(exc).lower()
            if "access is denied" in low or "privilege" in low or "0x80070005" in low:
                raise ToolExecutionError(
                    f"Windows requires Administrator privileges to {action} "
                    f"Bluetooth device '{match.name}' via PnP."
                ) from exc
            raise
        if not isinstance(data, dict):
            return match
        return BluetoothDeviceSnapshot(
            name=str(data.get("name", match.name)),
            status=str(data.get("status", match.status)),
            instance_id=str(data.get("instance_id", match.instance_id)),
        )

    # --- Default Audio Input/Output Devices (Core Audio COM) ---

    @staticmethod
    def _audio_com_types():
        try:
            from ctypes import (
                POINTER,
                Structure,
                c_int,
                c_uint,
                c_ulong,
                c_ushort,
                c_void_p,
                c_wchar_p,
            )

            import comtypes
            from comtypes import CLSCTX_ALL, COMMETHOD, GUID, IUnknown
        except ImportError as exc:
            raise ToolExecutionError("Audio device control requires 'comtypes'.") from exc

        class PROPERTYKEY(Structure):
            _fields_ = [("fmtid", GUID), ("pid", c_ulong)]

        class PROPVARIANT(Structure):
            _fields_ = [
                ("vt", c_ushort),
                ("wReserved1", c_ushort),
                ("wReserved2", c_ushort),
                ("wReserved3", c_ushort),
                ("pwszVal", c_wchar_p),
                ("_pad", c_void_p),
            ]

        class IPropertyStore(IUnknown):
            _iid_ = GUID("{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}")
            _methods_ = [
                COMMETHOD([], ctypes.HRESULT, "GetCount", (["out"], POINTER(c_uint), "cProps")),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "GetAt",
                    (["in"], c_uint, "iProp"),
                    (["out"], POINTER(PROPERTYKEY), "pkey"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "GetValue",
                    (["in"], POINTER(PROPERTYKEY), "key"),
                    (["out"], POINTER(PROPVARIANT), "pv"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "SetValue",
                    (["in"], POINTER(PROPERTYKEY), "key"),
                    (["in"], POINTER(PROPVARIANT), "propvar"),
                ),
                COMMETHOD([], ctypes.HRESULT, "Commit"),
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
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "OpenPropertyStore",
                    (["in"], c_uint, "stgmAccess"),
                    (["out"], POINTER(POINTER(IPropertyStore)), "ppProperties"),
                ),
                COMMETHOD([], ctypes.HRESULT, "GetId", (["out"], POINTER(c_wchar_p), "ppstrId")),
                COMMETHOD([], ctypes.HRESULT, "GetState", (["out"], POINTER(c_uint), "pdwState")),
            ]

        class IMMDeviceCollection(IUnknown):
            _iid_ = GUID("{0BD7A1BE-7A1A-44DB-8397-CC5392387B5E}")
            _methods_ = [
                COMMETHOD([], ctypes.HRESULT, "GetCount", (["out"], POINTER(c_uint), "pcDevices")),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "Item",
                    (["in"], c_uint, "nDevice"),
                    (["out"], POINTER(POINTER(IMMDevice)), "ppDevice"),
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
                    (["out"], POINTER(POINTER(IMMDeviceCollection)), "ppDevices"),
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

        class IPolicyConfig(IUnknown):
            _iid_ = GUID("{F8679F50-850A-41CF-9C72-430F290290C8}")
            _methods_ = [
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "GetMixFormat",
                    (["in"], c_wchar_p, "wszDeviceId"),
                    (["out"], POINTER(c_void_p), "ppFormat"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "GetDeviceFormat",
                    (["in"], c_wchar_p, "wszDeviceId"),
                    (["in"], c_int, "bDefault"),
                    (["out"], POINTER(c_void_p), "ppFormat"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "ResetDeviceFormat",
                    (["in"], c_wchar_p, "wszDeviceId"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "SetDeviceFormat",
                    (["in"], c_wchar_p, "wszDeviceId"),
                    (["in"], c_void_p, "pEndpointFormat"),
                    (["in"], c_void_p, "pMixFormat"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "GetProcessingPeriod",
                    (["in"], c_wchar_p, "wszDeviceId"),
                    (["in"], c_int, "bDefault"),
                    (["out"], POINTER(c_void_p), "pmftDefaultPeriod"),
                    (["out"], POINTER(c_void_p), "pmftMinimumPeriod"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "SetProcessingPeriod",
                    (["in"], c_wchar_p, "wszDeviceId"),
                    (["in"], c_void_p, "pmftPeriod"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "GetShareMode",
                    (["in"], c_wchar_p, "wszDeviceId"),
                    (["out"], POINTER(c_void_p), "pMode"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "SetShareMode",
                    (["in"], c_wchar_p, "wszDeviceId"),
                    (["in"], c_void_p, "pMode"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "GetPropertyValue",
                    (["in"], c_wchar_p, "wszDeviceId"),
                    (["in"], POINTER(PROPERTYKEY), "key"),
                    (["out"], POINTER(PROPVARIANT), "pv"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "SetPropertyValue",
                    (["in"], c_wchar_p, "wszDeviceId"),
                    (["in"], POINTER(PROPERTYKEY), "key"),
                    (["in"], POINTER(PROPVARIANT), "pv"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "SetDefaultEndpoint",
                    (["in"], c_wchar_p, "wszDeviceId"),
                    (["in"], c_int, "role"),
                ),
                COMMETHOD(
                    [],
                    ctypes.HRESULT,
                    "SetEndpointVisibility",
                    (["in"], c_wchar_p, "wszDeviceId"),
                    (["in"], c_int, "bVisible"),
                ),
            ]

        return (
            comtypes,
            CLSCTX_ALL,
            GUID,
            PROPERTYKEY,
            PROPVARIANT,
            IMMDeviceEnumerator,
            IPolicyConfig,
        )

    def list_audio_devices(
        self,
        direction: Literal["all", "output", "input"] = "all",
    ) -> tuple[AudioDeviceSnapshot, ...]:
        comtypes, CLSCTX_ALL, GUID, PROPERTYKEY, PROPVARIANT, IMMDeviceEnumerator, _ = (
            self._audio_com_types()
        )
        clsid_enum = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
        pkey_friendly = PROPERTYKEY(GUID("{A45C254E-DF1C-4EFD-8020-67D146A850E0}"), 14)
        ole32 = ctypes.windll.ole32

        flows: list[tuple[int, Literal["output", "input"]]] = []
        if direction in ("all", "output"):
            flows.append((0, "output"))
        if direction in ("all", "input"):
            flows.append((1, "input"))

        results: list[AudioDeviceSnapshot] = []
        comtypes.CoInitialize()
        try:
            enumerator = comtypes.CoCreateInstance(
                clsid_enum,
                interface=IMMDeviceEnumerator,
                clsctx=CLSCTX_ALL,
            )
            for data_flow, dir_label in flows:
                default_id = ""
                try:
                    def_dev = enumerator.GetDefaultAudioEndpoint(data_flow, 0)
                    default_id = def_dev.GetId() or ""
                except Exception:
                    default_id = ""

                collection = enumerator.EnumAudioEndpoints(data_flow, 1)
                count = int(collection.GetCount())
                for i in range(count):
                    dev = collection.Item(i)
                    dev_id = dev.GetId() or ""
                    friendly = dev_id
                    try:
                        store = dev.OpenPropertyStore(0)
                        pv = store.GetValue(ctypes.byref(pkey_friendly))
                        if pv.vt == 31 and pv.pwszVal:
                            friendly = str(pv.pwszVal)
                        ole32.PropVariantClear(ctypes.byref(pv))
                    except Exception:
                        logging.getLogger(__name__).debug(
                            "Suppressed non-fatal exception", exc_info=True
                        )
                    results.append(
                        AudioDeviceSnapshot(
                            device_id=dev_id,
                            name=friendly,
                            direction=dir_label,
                            is_default=(dev_id == default_id and bool(default_id)),
                        )
                    )
        except Exception as exc:
            raise ToolExecutionError(f"Failed to enumerate Windows audio devices: {exc}") from exc
        finally:
            comtypes.CoUninitialize()
        return tuple(results)

    def set_default_audio_device(
        self,
        device_query: str,
        direction: Literal["output", "input"] = "output",
    ) -> AudioDeviceSnapshot:
        devices = self.list_audio_devices(direction=direction)
        if not devices:
            raise ToolExecutionError(f"No active {direction} audio devices found.")

        q = device_query.strip().lower()
        match = next(
            (d for d in devices if q == d.device_id.lower() or q in d.name.lower()),
            None,
        )
        if match is None:
            names = ", ".join(d.name for d in devices)
            raise ToolExecutionError(
                f"Audio {direction} device '{device_query}' not found. Active devices: {names}"
            )

        comtypes, CLSCTX_ALL, GUID, _, _, _, IPolicyConfig = self._audio_com_types()
        clsid_policy = GUID("{870AF99C-171D-4F9E-AF0D-E63DF40C2BC9}")
        comtypes.CoInitialize()
        try:
            policy = comtypes.CoCreateInstance(
                clsid_policy,
                interface=IPolicyConfig,
                clsctx=CLSCTX_ALL,
            )
            for role in (0, 1, 2):
                policy.SetDefaultEndpoint(match.device_id, role)
        except Exception as exc:
            raise ToolExecutionError(
                f"Failed to switch default {direction} audio device to '{match.name}': {exc}"
            ) from exc
        finally:
            comtypes.CoUninitialize()

        for updated in self.list_audio_devices(direction=direction):
            if updated.device_id == match.device_id and updated.is_default:
                return updated
        raise ToolExecutionError(
            f"Audio device '{match.name}' did not become the active default {direction} endpoint."
        )

    # --- Unresponsive / Frozen Process Detection & Safe Termination ---

    def find_unresponsive_processes(
        self,
        protected_processes: frozenset[str],
    ) -> tuple[UnresponsiveProcessSnapshot, ...]:
        user32 = ctypes.windll.user32
        hung_windows: dict[int, str] = {}

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _callback(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            if not user32.IsHungAppWindow(hwnd):
                return True
            pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value <= 4:
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            title = ""
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value.strip()
            if pid.value not in hung_windows or (title and not hung_windows[pid.value]):
                hung_windows[pid.value] = title
            return True

        user32.EnumWindows(WNDENUMPROC(_callback), 0)
        norm_protected = {p.lower() for p in protected_processes}
        results: list[UnresponsiveProcessSnapshot] = []
        for pid, title in sorted(hung_windows.items()):
            try:
                proc = psutil.Process(pid)
                name = proc.name()
                ct = float(proc.create_time())
                mem_mb = round(proc.memory_info().rss / (1024 * 1024), 1)
            except psutil.NoSuchProcess, psutil.AccessDenied:
                continue
            stem = name.lower().removesuffix(".exe")
            is_prot = name.lower() in norm_protected or stem in norm_protected or pid == os.getpid()
            results.append(
                UnresponsiveProcessSnapshot(
                    pid=pid,
                    name=name,
                    window_title=title,
                    create_time=ct,
                    memory_mb=mem_mb,
                    protected=is_prot,
                )
            )
        return tuple(results)

    def terminate_unresponsive_process(
        self,
        pid: int,
        create_time: float,
        *,
        force: bool,
        protected_processes: frozenset[str],
    ) -> str:
        if pid <= 4 or pid == os.getpid():
            raise ToolExecutionError(f"Refusing to terminate system or AURA process (pid={pid}).")
        try:
            proc = psutil.Process(pid)
            name = proc.name()
            actual_ct = float(proc.create_time())
        except psutil.NoSuchProcess as exc:
            raise ToolExecutionError(f"Process pid={pid} is no longer running.") from exc
        except psutil.AccessDenied as exc:
            raise ToolExecutionError(f"Access denied inspecting process pid={pid}.") from exc

        if abs(actual_ct - create_time) > 1.0:
            raise ToolExecutionError(
                f"Process pid={pid} create_time mismatch "
                f"(expected {create_time}, got {actual_ct}); refusing to terminate a reused PID."
            )

        norm_protected = {p.lower() for p in protected_processes}
        stem = name.lower().removesuffix(".exe")
        if name.lower() in norm_protected or stem in norm_protected:
            raise ToolExecutionError(
                f"Process '{name}' (pid={pid}) is protected by policy and cannot be terminated."
            )

        try:
            if force:
                proc.kill()
            else:
                proc.terminate()
            proc.wait(timeout=5.0)
        except psutil.TimeoutExpired as exc:
            if not force:
                raise ToolExecutionError(
                    f"Process '{name}' (pid={pid}) did not exit within 5s after terminate(); "
                    "retry with force=True if still frozen."
                ) from exc
            raise ToolExecutionError(
                f"Process '{name}' (pid={pid}) did not exit after kill()."
            ) from exc
        except psutil.AccessDenied as exc:
            raise ToolExecutionError(
                f"Access denied terminating '{name}' (pid={pid}); "
                "elevated privileges may be required."
            ) from exc

        method = "force-killed" if force else "terminated cleanly"
        return f"Process '{name}' (pid={pid}) {method} and verified exited."


# ---------------------------------------------------------------------------
# Strict Input / Output Models
# ---------------------------------------------------------------------------


class GetNightLightInput(StrictToolModel):
    """Input for checking Windows Night Light status and warmth strength."""


class NightLightOutput(StrictToolModel):
    """Verified Windows Night Light enabled state and warmth strength."""

    enabled: bool
    strength_percent: int | None = Field(default=None, ge=0, le=100)
    color_temperature_kelvin: int | None = Field(default=None, ge=500, le=10000)
    source: str = "windows_cloudstore"


class SetNightLightInput(StrictToolModel):
    """Input for turning Windows Night Light on/off and/or setting warmth strength (0-100%)."""

    enabled: bool | None = None
    strength_percent: int | None = Field(
        default=None,
        ge=0,
        le=100,
        description="Night Light warmth strength percentage (0=cool 6500K, 100=warmest 1200K).",
    )

    @model_validator(mode="after")
    def require_enabled_or_strength(self) -> SetNightLightInput:
        if self.enabled is None and self.strength_percent is None:
            raise ValueError("Specify at least one of 'enabled' or 'strength_percent'.")
        return self


class ListWirelessStatusInput(StrictToolModel):
    """Input for listing Wi-Fi/Bluetooth radios, Airplane Mode, and paired devices."""


class WirelessRadioInfo(StrictToolModel):
    name: str
    kind: str
    state: str


class BluetoothDeviceInfo(StrictToolModel):
    name: str
    status: str
    instance_id: str


class ListWirelessStatusOutput(StrictToolModel):
    radios: tuple[WirelessRadioInfo, ...]
    bluetooth_devices: tuple[BluetoothDeviceInfo, ...]
    airplane_mode: bool | None = None


class SetWirelessRadioInput(StrictToolModel):
    """Input for toggling Wi-Fi, Bluetooth, or Airplane Mode (all wireless radios)."""

    radio: RadioTarget
    enabled: bool


class SetWirelessRadioOutput(StrictToolModel):
    name: str
    kind: str
    state: str
    verified: bool = True


class ManageBluetoothDeviceInput(StrictToolModel):
    """Input for connecting or disconnecting a paired Bluetooth device."""

    device: str = Field(
        min_length=2,
        max_length=200,
        description="Paired Bluetooth device friendly name (e.g., 'Redmi Buds 5A') or InstanceId.",
    )
    action: Literal["connect", "disconnect"]


class ManageBluetoothDeviceOutput(StrictToolModel):
    name: str
    status: str
    instance_id: str
    action: str


class ListAudioDevicesInput(StrictToolModel):
    """Input for listing active Windows audio output/input endpoints."""

    direction: Literal["all", "output", "input"] = "all"


class AudioDeviceInfo(StrictToolModel):
    device_id: str
    name: str
    direction: Literal["output", "input"]
    is_default: bool


class ListAudioDevicesOutput(StrictToolModel):
    devices: tuple[AudioDeviceInfo, ...]
    default_output: str | None = None
    default_input: str | None = None


class SetDefaultAudioDeviceInput(StrictToolModel):
    """Input for switching the default Windows audio output or input device."""

    device: str = Field(
        min_length=2,
        max_length=200,
        description="Audio device name (e.g., 'Speakers', 'Headphones', 'Microphone') or ID.",
    )
    direction: Literal["output", "input"] = "output"


class SetDefaultAudioDeviceOutput(StrictToolModel):
    device_id: str
    name: str
    direction: Literal["output", "input"]
    is_default: bool = True


class FindUnresponsiveProcessesInput(StrictToolModel):
    """Input for scanning visible Windows applications that are currently hung/unresponsive."""


class UnresponsiveProcessInfo(StrictToolModel):
    pid: int = Field(ge=1)
    name: str
    window_title: str
    create_time: float = Field(gt=0.0)
    memory_mb: float = Field(ge=0.0)
    protected: bool


class FindUnresponsiveProcessesOutput(StrictToolModel):
    processes: tuple[UnresponsiveProcessInfo, ...]
    count: int = Field(ge=0)


class TerminateUnresponsiveProcessInput(StrictToolModel):
    """Input for safely terminating a verified non-protected process by PID and create_time."""

    pid: int = Field(ge=5)
    create_time: float = Field(gt=0.0)
    force: bool = False


class TerminateUnresponsiveProcessOutput(StrictToolModel):
    pid: int = Field(ge=5)
    force: bool
    message: str


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------


class GetNightLightStatusTool(BaseTool[GetNightLightInput, NightLightOutput]):
    def __init__(self, backend: ExtendedOSControlBackend) -> None:
        self._backend = backend
        self._metadata = ToolMetadata(
            name="get_night_light_status",
            description=(
                "Check Windows Night Light status (on/off), warmth strength %, "
                "and color temperature."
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
    def input_model(self) -> type[GetNightLightInput]:
        return GetNightLightInput

    @property
    def output_model(self) -> type[NightLightOutput]:
        return NightLightOutput

    async def execute(self, params: GetNightLightInput) -> NightLightOutput:
        _ = params
        snap = await asyncio.to_thread(self._backend.get_night_light)
        return NightLightOutput(
            enabled=snap.enabled,
            strength_percent=snap.strength_percent,
            color_temperature_kelvin=snap.color_temperature_kelvin,
            source=snap.source,
        )


class SetNightLightTool(BaseTool[SetNightLightInput, NightLightOutput]):
    def __init__(self, backend: ExtendedOSControlBackend) -> None:
        self._backend = backend
        self._metadata = ToolMetadata(
            name="set_night_light",
            description=(
                "Turn Windows Night Light on/off and/or set warmth strength (0-100%) "
                "and verify state."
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
    def input_model(self) -> type[SetNightLightInput]:
        return SetNightLightInput

    @property
    def output_model(self) -> type[NightLightOutput]:
        return NightLightOutput

    async def execute(self, params: SetNightLightInput) -> NightLightOutput:
        snap = await asyncio.to_thread(
            self._backend.set_night_light,
            enabled=params.enabled,
            strength_percent=params.strength_percent,
        )
        return NightLightOutput(
            enabled=snap.enabled,
            strength_percent=snap.strength_percent,
            color_temperature_kelvin=snap.color_temperature_kelvin,
            source=snap.source,
        )


class ListWirelessStatusTool(BaseTool[ListWirelessStatusInput, ListWirelessStatusOutput]):
    def __init__(self, backend: ExtendedOSControlBackend) -> None:
        self._backend = backend
        self._metadata = ToolMetadata(
            name="list_wireless_status",
            description=(
                "List Wi-Fi and Bluetooth radio states, Airplane Mode status, "
                "and paired Bluetooth devices."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=20.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ListWirelessStatusInput]:
        return ListWirelessStatusInput

    @property
    def output_model(self) -> type[ListWirelessStatusOutput]:
        return ListWirelessStatusOutput

    async def execute(self, params: ListWirelessStatusInput) -> ListWirelessStatusOutput:
        _ = params
        snap = await asyncio.to_thread(self._backend.list_wireless_status)
        return ListWirelessStatusOutput(
            radios=tuple(
                WirelessRadioInfo(name=r.name, kind=r.kind, state=r.state) for r in snap.radios
            ),
            bluetooth_devices=tuple(
                BluetoothDeviceInfo(name=d.name, status=d.status, instance_id=d.instance_id)
                for d in snap.bluetooth_devices
            ),
            airplane_mode=snap.airplane_mode,
        )


class SetWirelessRadioTool(BaseTool[SetWirelessRadioInput, SetWirelessRadioOutput]):
    def __init__(self, backend: ExtendedOSControlBackend) -> None:
        self._backend = backend
        self._metadata = ToolMetadata(
            name="set_wireless_radio",
            description=(
                "Turn Wi-Fi, Bluetooth, or Airplane Mode (all wireless radios) on or off "
                "and verify the new state."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=22.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[SetWirelessRadioInput]:
        return SetWirelessRadioInput

    @property
    def output_model(self) -> type[SetWirelessRadioOutput]:
        return SetWirelessRadioOutput

    async def execute(self, params: SetWirelessRadioInput) -> SetWirelessRadioOutput:
        snap = await asyncio.to_thread(
            self._backend.set_wireless_radio,
            params.radio,
            params.enabled,
        )
        return SetWirelessRadioOutput(
            name=snap.name,
            kind=snap.kind,
            state=snap.state,
            verified=True,
        )


class ManageBluetoothDeviceTool(BaseTool[ManageBluetoothDeviceInput, ManageBluetoothDeviceOutput]):
    def __init__(self, backend: ExtendedOSControlBackend) -> None:
        self._backend = backend
        self._metadata = ToolMetadata(
            name="manage_bluetooth_device",
            description="Connect or disconnect a paired Bluetooth headset or device by name.",
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=20.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ManageBluetoothDeviceInput]:
        return ManageBluetoothDeviceInput

    @property
    def output_model(self) -> type[ManageBluetoothDeviceOutput]:
        return ManageBluetoothDeviceOutput

    async def execute(self, params: ManageBluetoothDeviceInput) -> ManageBluetoothDeviceOutput:
        snap = await asyncio.to_thread(
            self._backend.manage_bluetooth_device,
            params.device,
            params.action,
        )
        return ManageBluetoothDeviceOutput(
            name=snap.name,
            status=snap.status,
            instance_id=snap.instance_id,
            action=params.action,
        )


class ListAudioDevicesTool(BaseTool[ListAudioDevicesInput, ListAudioDevicesOutput]):
    def __init__(self, backend: ExtendedOSControlBackend) -> None:
        self._backend = backend
        self._metadata = ToolMetadata(
            name="list_audio_devices",
            description=(
                "List active Windows audio output (speakers/headphones) "
                "and input (microphone) devices."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=12.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ListAudioDevicesInput]:
        return ListAudioDevicesInput

    @property
    def output_model(self) -> type[ListAudioDevicesOutput]:
        return ListAudioDevicesOutput

    async def execute(self, params: ListAudioDevicesInput) -> ListAudioDevicesOutput:
        devs = await asyncio.to_thread(self._backend.list_audio_devices, params.direction)
        items = tuple(
            AudioDeviceInfo(
                device_id=d.device_id,
                name=d.name,
                direction=d.direction,
                is_default=d.is_default,
            )
            for d in devs
        )
        def_out = next((d.name for d in items if d.direction == "output" and d.is_default), None)
        def_in = next((d.name for d in items if d.direction == "input" and d.is_default), None)
        return ListAudioDevicesOutput(
            devices=items,
            default_output=def_out,
            default_input=def_in,
        )


class SetDefaultAudioDeviceTool(BaseTool[SetDefaultAudioDeviceInput, SetDefaultAudioDeviceOutput]):
    def __init__(self, backend: ExtendedOSControlBackend) -> None:
        self._backend = backend
        self._metadata = ToolMetadata(
            name="set_default_audio_device",
            description=(
                "Switch the default Windows audio output (speakers/headphones) "
                "or input (microphone) device."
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
    def input_model(self) -> type[SetDefaultAudioDeviceInput]:
        return SetDefaultAudioDeviceInput

    @property
    def output_model(self) -> type[SetDefaultAudioDeviceOutput]:
        return SetDefaultAudioDeviceOutput

    async def execute(self, params: SetDefaultAudioDeviceInput) -> SetDefaultAudioDeviceOutput:
        updated = await asyncio.to_thread(
            self._backend.set_default_audio_device,
            params.device,
            params.direction,
        )
        return SetDefaultAudioDeviceOutput(
            device_id=updated.device_id,
            name=updated.name,
            direction=updated.direction,
            is_default=updated.is_default,
        )


class FindUnresponsiveProcessesTool(
    BaseTool[FindUnresponsiveProcessesInput, FindUnresponsiveProcessesOutput]
):
    def __init__(
        self,
        backend: ExtendedOSControlBackend,
        protected_processes: Iterable[str],
    ) -> None:
        self._backend = backend
        self._protected = frozenset(p.lower() for p in protected_processes)
        self._metadata = ToolMetadata(
            name="find_unresponsive_processes",
            description=(
                "Detect frozen or unresponsive Windows desktop processes with PID and create_time."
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
    def input_model(self) -> type[FindUnresponsiveProcessesInput]:
        return FindUnresponsiveProcessesInput

    @property
    def output_model(self) -> type[FindUnresponsiveProcessesOutput]:
        return FindUnresponsiveProcessesOutput

    async def execute(
        self,
        params: FindUnresponsiveProcessesInput,
    ) -> FindUnresponsiveProcessesOutput:
        _ = params
        found = await asyncio.to_thread(
            self._backend.find_unresponsive_processes,
            self._protected,
        )
        items = tuple(
            UnresponsiveProcessInfo(
                pid=p.pid,
                name=p.name,
                window_title=p.window_title,
                create_time=p.create_time,
                memory_mb=p.memory_mb,
                protected=p.protected,
            )
            for p in found
        )
        return FindUnresponsiveProcessesOutput(processes=items, count=len(items))


class TerminateUnresponsiveProcessTool(
    BaseTool[TerminateUnresponsiveProcessInput, TerminateUnresponsiveProcessOutput]
):
    def __init__(
        self,
        backend: ExtendedOSControlBackend,
        protected_processes: Iterable[str],
    ) -> None:
        self._backend = backend
        self._protected = frozenset(p.lower() for p in protected_processes)
        self._metadata = ToolMetadata(
            name="terminate_unresponsive_process",
            description=(
                "Cleanly terminate a verified non-protected unresponsive process "
                "by PID and create_time."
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
    def input_model(self) -> type[TerminateUnresponsiveProcessInput]:
        return TerminateUnresponsiveProcessInput

    @property
    def output_model(self) -> type[TerminateUnresponsiveProcessOutput]:
        return TerminateUnresponsiveProcessOutput

    async def execute(
        self,
        params: TerminateUnresponsiveProcessInput,
    ) -> TerminateUnresponsiveProcessOutput:
        msg = await asyncio.to_thread(
            self._backend.terminate_unresponsive_process,
            params.pid,
            params.create_time,
            force=params.force,
            protected_processes=self._protected,
        )
        return TerminateUnresponsiveProcessOutput(
            pid=params.pid,
            force=params.force,
            message=msg,
        )


def create_extended_os_control_tools(
    *,
    protected_processes: Iterable[str] = (),
    backend: ExtendedOSControlBackend | None = None,
) -> tuple[Tool, ...]:
    """Create extended Windows OS controls (Night Light, wireless, audio, hung processes)."""
    active_backend = backend or WindowsExtendedOSControlBackend()
    return (
        GetNightLightStatusTool(active_backend),
        SetNightLightTool(active_backend),
        ListWirelessStatusTool(active_backend),
        SetWirelessRadioTool(active_backend),
        ManageBluetoothDeviceTool(active_backend),
        ListAudioDevicesTool(active_backend),
        SetDefaultAudioDeviceTool(active_backend),
        FindUnresponsiveProcessesTool(active_backend, protected_processes),
        TerminateUnresponsiveProcessTool(active_backend, protected_processes),
    )
