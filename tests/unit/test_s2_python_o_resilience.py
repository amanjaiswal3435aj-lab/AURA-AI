"""Section 2.6 hardening tests: zero-assert AST guard & python -O resilience."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC_AURA = _REPO_ROOT / "src" / "aura"


def test_s2_6_zero_assert_statements_in_src_aura() -> None:
    violations: list[str] = []
    for py_file in sorted(_SRC_AURA.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assert):
                rel = py_file.relative_to(_REPO_ROOT)
                violations.append(f"{rel}:{node.lineno}")
    assert not violations, f"Found assert statements in src/aura/: {violations}"


def test_s2_6_security_and_redaction_suites_pass_under_python_o() -> None:
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    cmd = [
        sys.executable,
        "-O",
        "-W",
        "default::ResourceWarning",
        "-m",
        "pytest",
        "tests/unit/test_s2_vault_hardening.py",
        "tests/unit/test_s2_redaction_hardening.py",
        "tests/unit/test_s2_audit_and_approval_hardening.py",
        "tests/unit/test_s2_cloud_disclosure_hardening.py",
        "-q",
    ]
    proc = subprocess.run(
        cmd,
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"python -O pytest failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
