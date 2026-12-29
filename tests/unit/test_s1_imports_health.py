"""Section 1.6 stabilization regression tests for cold import health and cycle prevention."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
AURA_ROOT = SRC_ROOT / "aura"


def _path_to_module(path: Path) -> tuple[str, bool]:
    rel = path.relative_to(SRC_ROOT).with_suffix("")
    parts = list(rel.parts)
    is_pkg = parts[-1] == "__init__"
    if is_pkg:
        parts = parts[:-1]
    return ".".join(parts), is_pkg


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _collect_top_level_imports(tree: ast.Module) -> list[ast.Import | ast.ImportFrom]:
    found: list[ast.Import | ast.ImportFrom] = []

    def _walk(stmts: list[ast.stmt]) -> None:
        for node in stmts:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                found.append(node)
            elif isinstance(node, ast.If):
                if not _is_type_checking_guard(node.test):
                    _walk(node.body)
                _walk(node.orelse)
            elif isinstance(node, ast.Try):
                _walk(node.body)
                for handler in node.handlers:
                    _walk(handler.body)
                _walk(node.orelse)
                _walk(node.finalbody)
            elif isinstance(node, (ast.With, ast.For, ast.While)):
                _walk(node.body)
                if hasattr(node, "orelse"):
                    _walk(node.orelse)

    _walk(tree.body)
    return found


def _resolve_target(name: str, known: set[str]) -> str | None:
    if name in known:
        return name
    parts = name.split(".")
    while len(parts) > 1:
        parts.pop()
        candidate = ".".join(parts)
        if candidate in known:
            return candidate
    return None


def _tarjan_sccs(graph: dict[str, set[str]]) -> list[list[str]]:
    index = 0
    stack: list[str] = []
    on_stack: set[str] = set()
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    sccs: list[list[str]] = []

    def _strongconnect(vertex: str) -> None:
        nonlocal index
        indices[vertex] = lowlink[vertex] = index
        index += 1
        stack.append(vertex)
        on_stack.add(vertex)

        for neighbor in sorted(graph.get(vertex, ())):
            if neighbor not in indices:
                _strongconnect(neighbor)
                lowlink[vertex] = min(lowlink[vertex], lowlink[neighbor])
            elif neighbor in on_stack:
                lowlink[vertex] = min(lowlink[vertex], indices[neighbor])

        if lowlink[vertex] == indices[vertex]:
            comp: list[str] = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                comp.append(member)
                if member == vertex:
                    break
            if len(comp) > 1:
                sccs.append(sorted(comp))

    for node in sorted(graph):
        if node not in indices:
            _strongconnect(node)
    return sccs


def test_no_cross_module_top_level_import_cycles_in_aura() -> None:
    modules: dict[str, tuple[Path, bool]] = {}
    for py_file in sorted(AURA_ROOT.rglob("*.py")):
        if "__pycache__" in py_file.parts:
            continue
        mod_name, is_pkg = _path_to_module(py_file)
        modules[mod_name] = (py_file, is_pkg)

    known = set(modules.keys())
    graph: dict[str, set[str]] = {mod: set() for mod in known}

    for mod_name, (py_file, is_pkg) in modules.items():
        pkg_parts = mod_name.split(".") if is_pkg else mod_name.split(".")[:-1]
        if not is_pkg and pkg_parts:
            parent_pkg = ".".join(pkg_parts)
            if parent_pkg in known and parent_pkg != mod_name:
                graph[mod_name].add(parent_pkg)

        tree = ast.parse(py_file.read_text(encoding="utf-8-sig"), filename=str(py_file))
        for node in _collect_top_level_imports(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    target = _resolve_target(alias.name, known)
                    if target and target != mod_name:
                        graph[mod_name].add(target)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    up = node.level - 1
                    base_parts = pkg_parts[: len(pkg_parts) - up] if up else list(pkg_parts)
                    if node.module:
                        base_parts = base_parts + node.module.split(".")
                    base = ".".join(base_parts)
                else:
                    base = node.module or ""
                if not base.startswith("aura"):
                    continue
                resolved_base = _resolve_target(base, known)
                if resolved_base and resolved_base != mod_name:
                    graph[mod_name].add(resolved_base)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub = _resolve_target(f"{base}.{alias.name}", known)
                    if sub and sub != mod_name:
                        graph[mod_name].add(sub)

    cross_module_cycles: list[list[str]] = []
    for comp in _tarjan_sccs(graph):
        explicit_sub = {
            u: {v for v in graph[u] & set(comp) if not u.startswith(v + ".")} for u in comp
        }
        if _tarjan_sccs(explicit_sub):
            cross_module_cycles.append(comp)

    assert cross_module_cycles == [], f"Top-level circular imports detected: {cross_module_cycles}"


@pytest.mark.parametrize(
    "module_name",
    [
        "aura.core.config",
        "aura.core.logging",
        "aura.core.bootstrap",
        "aura.core.application",
        "aura.storage.database",
        "aura.ui.bridge",
        "aura.ui.widgets.settings_page",
        "aura.knowledge.markitdown_extractor",
        "aura.tools.knowledge_management",
    ],
)
def test_core_entrypoints_cold_import_cleanly_without_warnings(module_name: str) -> None:
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    proc = subprocess.run(
        [
            sys.executable,
            "-W",
            "default::ResourceWarning",
            "-c",
            f"import importlib; importlib.import_module({module_name!r})",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"Cold import failed for {module_name}: {proc.stderr}"
    assert proc.stderr.strip() == "", (
        f"Unexpected stderr during cold import of {module_name}: {proc.stderr}"
    )
