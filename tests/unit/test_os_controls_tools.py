"""Unit tests for Windows OS control tools (volume, brightness, power plans, power actions)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from aura.agent.policy import PolicyDecisionKind, PolicyEngine
from aura.tools.exceptions import ToolExecutionError
from aura.tools.os_controls import (
    PowerPlanSnapshot,
    SetSystemVolumeInput,
    VolumeSnapshot,
    create_os_control_tools,
)


class FakeOSControlBackend:
    def __init__(self) -> None:
        self.volume_percent = 45
        self.muted = False
        self.brightness_percent = 60
        self.plans = [
            PowerPlanSnapshot(
                guid="381b4222-f694-41f0-9685-ff5bb260df2e",
                name="Balanced",
                active=True,
            ),
            PowerPlanSnapshot(
                guid="8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c",
                name="High performance",
                active=False,
            ),
        ]
        self.last_power_action: tuple[str, int, bool] | None = None

    def get_volume(self) -> VolumeSnapshot:
        return VolumeSnapshot(volume_percent=self.volume_percent, muted=self.muted)

    def set_volume(
        self,
        *,
        volume_percent: int | None = None,
        muted: bool | None = None,
    ) -> VolumeSnapshot:
        if volume_percent is not None:
            self.volume_percent = volume_percent
        if muted is not None:
            self.muted = muted
        return VolumeSnapshot(volume_percent=self.volume_percent, muted=self.muted)

    def get_brightness(self) -> int:
        return self.brightness_percent

    def set_brightness(self, brightness_percent: int) -> int:
        self.brightness_percent = brightness_percent
        return self.brightness_percent

    def list_power_plans(self) -> tuple[PowerPlanSnapshot, ...]:
        return tuple(self.plans)

    def set_power_plan(self, plan_query: str) -> PowerPlanSnapshot:
        q = plan_query.strip().lower()
        target = next((p for p in self.plans if q in p.name.lower() or q == p.guid), None)
        if target is None:
            raise ToolExecutionError(f"Unknown power plan: {plan_query}")
        self.plans = [
            PowerPlanSnapshot(guid=p.guid, name=p.name, active=(p.guid == target.guid))
            for p in self.plans
        ]
        return next(p for p in self.plans if p.active)

    def power_action(self, action: str, *, delay_seconds: int = 0, force: bool = False) -> str:
        self.last_power_action = (action, delay_seconds, force)
        return f"Executed {action} (delay={delay_seconds}, force={force})"


@pytest.mark.asyncio
async def test_os_controls_volume_brightness_power_and_policy() -> None:
    backend = FakeOSControlBackend()
    tools = {t.metadata.name: t for t in create_os_control_tools(backend)}
    assert len(tools) == 7

    # Read-only tools
    vol = await tools["get_system_volume"].execute(tools["get_system_volume"].input_model())
    assert vol.volume_percent == 45 and vol.muted is False

    bri = await tools["get_screen_brightness"].execute(tools["get_screen_brightness"].input_model())
    assert bri.brightness_percent == 60

    plans = await tools["list_power_plans"].execute(tools["list_power_plans"].input_model())
    assert plans.active_plan_name == "Balanced"
    assert len(plans.plans) == 2

    # Mutating tools verify post-action state
    vol_set = await tools["set_system_volume"].execute(
        tools["set_system_volume"].input_model(volume_percent=70, muted=True)
    )
    assert vol_set.volume_percent == 70 and vol_set.muted is True and vol_set.verified is True

    bri_set = await tools["set_screen_brightness"].execute(
        tools["set_screen_brightness"].input_model(brightness_percent=85)
    )
    assert bri_set.brightness_percent == 85 and bri_set.verified is True

    plan_set = await tools["set_power_plan"].execute(
        tools["set_power_plan"].input_model(plan="high performance")
    )
    assert plan_set.name == "High performance" and plan_set.active is True

    pwr = await tools["system_power_action"].execute(
        tools["system_power_action"].input_model(action="lock")
    )
    assert pwr.action == "lock"
    assert backend.last_power_action == ("lock", 0, False)

    # Validation rejects empty volume update
    with pytest.raises(ValidationError):
        SetSystemVolumeInput()

    # PolicyEngine allows READ_ONLY automatically and gates SYSTEM_ACTION behind approval
    policy = PolicyEngine()
    assert policy.evaluate(tools["get_system_volume"].metadata).decision is PolicyDecisionKind.ALLOW
    assert (
        policy.evaluate(tools["get_screen_brightness"].metadata).decision
        is PolicyDecisionKind.ALLOW
    )
    assert policy.evaluate(tools["list_power_plans"].metadata).decision is PolicyDecisionKind.ALLOW
    assert (
        policy.evaluate(tools["set_system_volume"].metadata, {"volume_percent": 50}).decision
        is PolicyDecisionKind.REQUIRE_APPROVAL
    )
    assert (
        policy.evaluate(tools["system_power_action"].metadata, {"action": "shutdown"}).decision
        is PolicyDecisionKind.REQUIRE_APPROVAL
    )
