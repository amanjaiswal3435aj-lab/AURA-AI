"""Unit tests for extended Windows OS controls (Night Light, wireless, audio, hung processes)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from aura.agent.policy import PolicyDecisionKind, PolicyEngine
from aura.tools.exceptions import ToolExecutionError
from aura.tools.os_controls_extended import (
    AudioDeviceSnapshot,
    BluetoothDeviceSnapshot,
    NightLightSnapshot,
    SetNightLightInput,
    UnresponsiveProcessSnapshot,
    WirelessRadioSnapshot,
    WirelessStatusSnapshot,
    _decode_night_light_enabled,
    _decode_night_light_kelvin,
    _encode_night_light_bytes,
    _encode_night_light_strength_bytes,
    _kelvin_to_strength,
    _strength_to_kelvin,
    create_extended_os_control_tools,
)


class FakeExtendedOSControlBackend:
    def __init__(self) -> None:
        self.night_light_enabled = False
        self.night_light_strength = 48
        self.radios = {
            "wifi": WirelessRadioSnapshot(name="Wi-Fi", kind="wifi", state="on"),
            "bluetooth": WirelessRadioSnapshot(name="Bluetooth", kind="bluetooth", state="on"),
        }
        self.bt_devices = [
            BluetoothDeviceSnapshot(
                name="Redmi Buds 5A",
                status="OK",
                instance_id="BTHENUM\\DEV_4873CBB0A118",
            )
        ]
        self.audio_devices = [
            AudioDeviceSnapshot("out-1", "Speakers (Realtek)", "output", True),
            AudioDeviceSnapshot("out-2", "Headphones (Redmi Buds 5A)", "output", False),
            AudioDeviceSnapshot("in-1", "Microphone Array (Realtek)", "input", True),
        ]
        self.terminated: list[tuple[int, float, bool]] = []

    def get_night_light(self) -> NightLightSnapshot:
        return NightLightSnapshot(
            enabled=self.night_light_enabled,
            strength_percent=self.night_light_strength,
            color_temperature_kelvin=_strength_to_kelvin(self.night_light_strength),
        )

    def set_night_light(
        self,
        *,
        enabled: bool | None = None,
        strength_percent: int | None = None,
    ) -> NightLightSnapshot:
        if enabled is not None:
            self.night_light_enabled = enabled
        if strength_percent is not None:
            self.night_light_strength = strength_percent
        return self.get_night_light()

    def list_wireless_status(self) -> WirelessStatusSnapshot:
        return WirelessStatusSnapshot(
            radios=tuple(self.radios.values()),
            bluetooth_devices=tuple(self.bt_devices),
            airplane_mode=False,
        )

    def set_wireless_radio(self, radio: str, enabled: bool) -> WirelessRadioSnapshot:
        if radio == "airplane_mode":
            radio_state = "off" if enabled else "on"
            for key in list(self.radios):
                old = self.radios[key]
                self.radios[key] = WirelessRadioSnapshot(old.name, old.kind, radio_state)
            return WirelessRadioSnapshot(
                name="Airplane Mode (All Radios)",
                kind="airplane_mode",
                state="on" if enabled else "off",
            )
        snap = WirelessRadioSnapshot(
            name="Wi-Fi" if radio == "wifi" else "Bluetooth",
            kind=radio,
            state="on" if enabled else "off",
        )
        self.radios[radio] = snap
        return snap

    def manage_bluetooth_device(self, device_query: str, action: str) -> BluetoothDeviceSnapshot:
        target = next((d for d in self.bt_devices if device_query.lower() in d.name.lower()), None)
        if target is None:
            raise ToolExecutionError("Device not found")
        return BluetoothDeviceSnapshot(
            name=target.name,
            status="OK" if action == "connect" else "Error",
            instance_id=target.instance_id,
        )

    def list_audio_devices(self, direction: str = "all") -> tuple[AudioDeviceSnapshot, ...]:
        if direction == "all":
            return tuple(self.audio_devices)
        return tuple(d for d in self.audio_devices if d.direction == direction)

    def set_default_audio_device(
        self,
        device_query: str,
        direction: str = "output",
    ) -> AudioDeviceSnapshot:
        target = next(
            (
                d
                for d in self.audio_devices
                if d.direction == direction and device_query.lower() in d.name.lower()
            ),
            None,
        )
        if target is None:
            raise ToolExecutionError("Audio device not found")
        self.audio_devices = [
            AudioDeviceSnapshot(
                d.device_id,
                d.name,
                d.direction,
                (d.device_id == target.device_id) if d.direction == direction else d.is_default,
            )
            for d in self.audio_devices
        ]
        return next(d for d in self.audio_devices if d.device_id == target.device_id)

    def find_unresponsive_processes(
        self,
        protected_processes: frozenset[str],
    ) -> tuple[UnresponsiveProcessSnapshot, ...]:
        return (
            UnresponsiveProcessSnapshot(
                pid=4321,
                name="notepad.exe",
                window_title="Untitled - Notepad",
                create_time=1700000000.0,
                memory_mb=24.5,
                protected=("notepad.exe" in protected_processes),
            ),
        )

    def terminate_unresponsive_process(
        self,
        pid: int,
        create_time: float,
        *,
        force: bool,
        protected_processes: frozenset[str],
    ) -> str:
        _ = protected_processes
        self.terminated.append((pid, create_time, force))
        return f"Process pid={pid} terminated cleanly."


def test_night_light_binary_codec_roundtrip() -> None:
    off_blob = bytearray(41)
    off_blob[18] = 0x13
    assert _decode_night_light_enabled(bytes(off_blob)) is False

    on_blob = _encode_night_light_bytes(bytes(off_blob), True)
    assert len(on_blob) == 43
    assert _decode_night_light_enabled(on_blob) is True

    back_off = _encode_night_light_bytes(on_blob, False)
    assert len(back_off) == 41
    assert _decode_night_light_enabled(back_off) is False

    # Real Windows 11 settings blob containing marker cf 28 c8 65 (6500K / 0% strength)
    settings_blob = bytes.fromhex(
        "434201000a0201002a06adf389d6062a2b0e2143420100ca140e1500"
        "ca1e0e0700cf28c865ca320e122e2d00ca3c0e052e3b0000000000"
    )
    assert _decode_night_light_kelvin(settings_blob) == 6500
    assert _kelvin_to_strength(6500) == 0

    warm_blob = _encode_night_light_strength_bytes(settings_blob, 50)
    warm_kelvin = _decode_night_light_kelvin(warm_blob)
    assert warm_kelvin == 3850
    assert _kelvin_to_strength(warm_kelvin) == 50


@pytest.mark.asyncio
async def test_extended_os_controls_and_policy_tiers() -> None:
    backend = FakeExtendedOSControlBackend()
    tools = {
        t.metadata.name: t
        for t in create_extended_os_control_tools(
            protected_processes=("csrss.exe", "explorer.exe"),
            backend=backend,
        )
    }
    assert len(tools) == 9

    # Night Light status, toggle, and warmth strength
    get_nl = tools["get_night_light_status"]
    set_nl = tools["set_night_light"]
    nl_before = await get_nl.execute(get_nl.input_model())
    assert nl_before.enabled is False and nl_before.strength_percent == 48
    nl_after = await set_nl.execute(set_nl.input_model(enabled=True, strength_percent=70))
    assert nl_after.enabled is True and nl_after.strength_percent == 70
    assert nl_after.color_temperature_kelvin == _strength_to_kelvin(70)

    with pytest.raises(ValidationError):
        SetNightLightInput()

    # Wireless, Bluetooth, and Airplane Mode
    ws = await tools["list_wireless_status"].execute(tools["list_wireless_status"].input_model())
    assert len(ws.radios) == 2 and ws.bluetooth_devices[0].name == "Redmi Buds 5A"
    radio_res = await tools["set_wireless_radio"].execute(
        tools["set_wireless_radio"].input_model(radio="bluetooth", enabled=False)
    )
    assert radio_res.state == "off"
    ap_res = await tools["set_wireless_radio"].execute(
        tools["set_wireless_radio"].input_model(radio="airplane_mode", enabled=True)
    )
    assert ap_res.kind == "airplane_mode" and ap_res.state == "on"
    assert backend.radios["wifi"].state == "off"

    bt_res = await tools["manage_bluetooth_device"].execute(
        tools["manage_bluetooth_device"].input_model(device="Redmi Buds", action="connect")
    )
    assert bt_res.name == "Redmi Buds 5A"

    # Audio devices
    aud = await tools["list_audio_devices"].execute(tools["list_audio_devices"].input_model())
    assert aud.default_output == "Speakers (Realtek)"
    switched = await tools["set_default_audio_device"].execute(
        tools["set_default_audio_device"].input_model(device="Redmi Buds", direction="output")
    )
    assert switched.is_default is True and "Redmi Buds" in switched.name

    # Unresponsive process scan & terminate
    hung = await tools["find_unresponsive_processes"].execute(
        tools["find_unresponsive_processes"].input_model()
    )
    assert hung.count == 1 and hung.processes[0].protected is False
    term = await tools["terminate_unresponsive_process"].execute(
        tools["terminate_unresponsive_process"].input_model(pid=4321, create_time=1700000000.0)
    )
    assert term.pid == 4321 and backend.terminated == [(4321, 1700000000.0, False)]

    # Policy tiers: READ_ONLY allowed, SYSTEM_ACTION requires approval
    policy = PolicyEngine()
    read_only_names = (
        "get_night_light_status",
        "list_wireless_status",
        "list_audio_devices",
        "find_unresponsive_processes",
    )
    for ro in read_only_names:
        assert policy.evaluate(tools[ro].metadata).decision is PolicyDecisionKind.ALLOW

    system_actions = (
        ("set_night_light", {"enabled": True, "strength_percent": 60}),
        ("set_wireless_radio", {"radio": "airplane_mode", "enabled": True}),
        ("manage_bluetooth_device", {"device": "Redmi Buds", "action": "connect"}),
        ("set_default_audio_device", {"device": "Speakers", "direction": "output"}),
        ("terminate_unresponsive_process", {"pid": 4321, "create_time": 1700000000.0}),
    )
    for sa, args in system_actions:
        decision = policy.evaluate(tools[sa].metadata, args).decision
        assert decision is PolicyDecisionKind.REQUIRE_APPROVAL
