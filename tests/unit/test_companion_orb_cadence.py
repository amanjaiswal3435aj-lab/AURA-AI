from __future__ import annotations

import threading

from PySide6.QtWidgets import QApplication

from aura.ui.widgets.companion_orb import (
    CompanionOrbWidget,
    OrbCadenceState,
    OrbState,
)
from aura.voice.streaming_tts import QueuedTtsStreamer


def test_orb_cadence_clamping_decay_privacy_and_interrupt() -> None:
    cadence = OrbCadenceState()
    assert cadence.apply_pulse(0.9) == 0.0  # ignored while idle

    cadence.set_mode(OrbState.SPEAKING.value)
    assert cadence.apply_pulse(1.8) == 1.0  # clamped to 1.0
    assert cadence.apply_pulse(0.2) == 0.72  # smooth decay floor
    assert cadence.decay_tick() < 0.72

    cadence.set_private_mode(True)
    assert cadence.energy == 0.0
    assert cadence.apply_pulse(0.9) == 0.0

    cadence.set_private_mode(False)
    assert cadence.apply_pulse(0.8) == 0.8
    cadence.interrupt()
    assert cadence.mode == OrbState.INTERRUPTED.value
    assert cadence.energy == 0.0


def test_companion_orb_widget_cadence_resets_on_interrupt() -> None:
    _app = QApplication.instance() or QApplication([])
    orb = CompanionOrbWidget(is_dark=True)
    try:
        orb.set_state(OrbState.SPEAKING, detail="Reading reply")
        assert orb.set_cadence_level(0.75) == 0.75
        assert orb.cadence_energy == 0.75

        orb.set_private_mode(True)
        assert orb.cadence_energy == 0.0
        assert orb.set_cadence_level(0.9) == 0.0

        orb.set_private_mode(False)
        assert orb.set_cadence_level(0.6) == 0.6
        orb.set_state(OrbState.INTERRUPTED, detail="Speech stopped")
        assert orb.cadence_energy == 0.0
    finally:
        orb.close()
        orb.deleteLater()


def test_queued_tts_streamer_emits_cadence_and_suppresses_private_mode() -> None:
    pulses: list[float] = []
    spoken: list[str] = []

    streamer = QueuedTtsStreamer(
        speak_fn=lambda text, _voice, _priv: spoken.append(text),
        stop_fn=lambda: None,
    )
    streamer.set_cadence_callback(pulses.append)
    try:
        streamer.enqueue("Hello Aman, AURA is online.", voice="test", is_private=False)
        assert streamer.wait_idle(timeout_s=2.0)
        assert any(p > 0.0 for p in pulses)
        assert pulses[-1] == 0.0

        pulses.clear()
        streamer.enqueue("Private token check.", voice="test", is_private=True)
        assert streamer.wait_idle(timeout_s=2.0)
        assert pulses and all(p == 0.0 for p in pulses)
    finally:
        streamer.shutdown()


def test_queued_tts_streamer_interrupt_resets_cadence_to_zero() -> None:
    started = threading.Event()
    release = threading.Event()
    pulses: list[float] = []
    states: list[str] = []

    def _blocking_speak(_text: str, _voice: str, _priv: bool) -> None:
        started.set()
        release.wait(timeout=2.0)

    streamer = QueuedTtsStreamer(
        speak_fn=_blocking_speak,
        stop_fn=release.set,
        on_state_change=states.append,
    )
    streamer.set_cadence_callback(pulses.append)
    try:
        streamer.enqueue("First long sentence.", voice="test", is_private=False)
        streamer.enqueue("Second queued sentence.", voice="test", is_private=False)
        assert started.wait(timeout=2.0)
        streamer.interrupt()
        assert streamer.wait_idle(timeout_s=2.0)
        assert pulses[-1] == 0.0
        assert "interrupted" in states
    finally:
        release.set()
        streamer.shutdown()
