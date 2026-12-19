"""Unit tests for post-execution app and file tracking in engine.py."""

from __future__ import annotations

from dataclasses import dataclass, field

from aura.agent import engine as engine_mod


@dataclass
class _FakeSessionContext:
    apps: list[tuple[str, object]] = field(default_factory=list)
    files: list[tuple[str, str]] = field(default_factory=list)

    def record_app_launch(self, app_name: str, hwnd: object = None) -> None:
        self.apps.append((app_name, hwnd))

    def record_file_touch(self, path: str, operation: str = "write") -> None:
        self.files.append((path, operation))


def test_records_app_launch_and_file_touch_with_fallback_kwargs() -> None:
    ctx = _FakeSessionContext()

    engine_mod._record_session_artifact_context(
        ctx,
        "launch_application",
        {"app_name": "code.exe", "hwnd": 4242},
    )
    engine_mod._record_session_artifact_context(
        ctx,
        "write_file",
        {"file_path": "D:/cloudlens-ai/scanner.py"},
    )

    assert ctx.apps == [("code.exe", 4242)]
    assert ctx.files == [("D:/cloudlens-ai/scanner.py", "write_file")]


def test_ignores_empty_or_missing_session_context() -> None:
    engine_mod._record_session_artifact_context(None, "write_file", {"path": "a.py"})
    ctx = _FakeSessionContext()
    engine_mod._record_session_artifact_context(ctx, "read_file", {})
    assert ctx.apps == []
    assert ctx.files == []
