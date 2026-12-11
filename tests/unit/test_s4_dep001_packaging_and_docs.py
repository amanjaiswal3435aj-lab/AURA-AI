"""Stage 4 (DEP-001 & DOC-001) packaging, Alembic discovery, CI, and documentation tests."""

from __future__ import annotations

import tomllib
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_dep001_alembic_packages_and_all_7_migrations_are_explicit() -> None:
    alembic_dir = _REPO_ROOT / "src" / "aura" / "storage" / "alembic"
    versions_dir = alembic_dir / "versions"
    assert (alembic_dir / "__init__.py").is_file()
    assert (alembic_dir / "env.py").is_file()
    assert (versions_dir / "__init__.py").is_file()
    for fname in (
        "0001_initial_conversations.py",
        "0002_audit_records.py",
        "0003_knowledge_index.py",
        "0004_advanced_memory.py",
        "0005_agentic_workflows.py",
        "0006_proactive_assistant.py",
        "0007_external_integrations.py",
    ):
        assert (versions_dir / fname).is_file()


def test_dep001_pyproject_scripts_and_ci_workflow_present() -> None:
    pyproject = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["scripts"]["aura"] == "aura.core.application:main"
    assert pyproject["project"]["scripts"]["aura-gui"] == "aura.ui.runner:main"
    ci_text = (_REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "windows-latest" in ci_text and "ruff check" in ci_text and "uv build" in ci_text


def test_doc001_proactive_doc_and_stabilization_report_are_current() -> None:
    p_text = (_REPO_ROOT / "docs" / "proactive-assistant.md").read_text(encoding="utf-8")
    assert "0006_proactive_assistant" in p_text and "proactive_schedule_task" in p_text
    report = (_REPO_ROOT / "docs" / "STABILIZATION_ACCEPTANCE_REPORT.md").read_text(
        encoding="utf-8"
    )
    for m in (
        "SEC-001",
        "SEC-002",
        "SEC-003",
        "SEC-005",
        "BUG-001",
        "BUG-002",
        "BUG-004",
        "REL-001",
        "TEST-001",
        "PERF-001",
        "0007_external_integrations",
    ):
        assert m in report
    readme = (_REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "Phase 15" in readme and "72" in readme and "0007_external_integrations" in readme


def test_ci001_ci_workflow_scripts_exist_and_docs_updated() -> None:
    import re

    ci_text = (_REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    refs = re.findall(r"scripts/[A-Za-z0-9_.-]+\.py", ci_text)
    assert refs
    for rel in refs:
        assert (_REPO_ROOT / rel).is_file(), f"Missing CI script: {rel}"
    assert "Setup & Verification" in (_REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "[0.2.0-stabilized]" in (_REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
