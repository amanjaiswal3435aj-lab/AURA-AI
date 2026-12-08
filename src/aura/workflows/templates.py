"""Reusable workflow templates and natural-language multi-step planner."""

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from aura.workflows.contracts import (
    PostconditionKind,
    PostconditionSpec,
    WorkflowDefinition,
    WorkflowFailurePolicy,
    WorkflowStepSpec,
)
from aura.workflows.exceptions import WorkflowNotFoundError

TemplateBuilder = Callable[[dict[str, Any]], WorkflowDefinition]


def _slugify_project_name(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", raw.strip().lower()).strip("_")
    return cleaned or "aura_project"


def _package_name(slug: str) -> str:
    pkg = re.sub(r"[^a-z0-9_]+", "_", slug.replace("-", "_")).strip("_")
    if not pkg or pkg[0].isdigit():
        pkg = f"app_{pkg}"
    return pkg


def build_python_project_workflow(params: dict[str, Any]) -> WorkflowDefinition:
    """Build the reusable end-to-end Python project scaffolding, test, and docs workflow."""
    root_dir = str(params.get("root_dir", ".")).strip() or "."
    raw_name = str(params.get("project_name", "expense_tracker")).strip() or "expense_tracker"
    project_slug = _slugify_project_name(raw_name)
    pkg = _package_name(project_slug)
    description_text = str(
        params.get(
            "project_description",
            f"Initial Python application for {raw_name}.",
        )
    ).strip()

    base = Path(root_dir) / project_slug
    base_str = base.as_posix()
    src_dir = f"{base_str}/src/{pkg}"
    tests_dir = f"{base_str}/tests"
    pyproject_path = f"{base_str}/pyproject.toml"
    config_path = f"{src_dir}/config.py"
    app_path = f"{src_dir}/tracker.py"
    init_path = f"{src_dir}/__init__.py"
    test_path = f"{tests_dir}/test_tracker.py"
    readme_path = f"{base_str}/README.md"

    pyproject_content = (
        "[project]\n"
        f'name = "{project_slug}"\n'
        'version = "0.1.0"\n'
        f'description = "{description_text}"\n'
        'requires-python = ">=3.12"\n'
        "dependencies = []\n"
    )
    config_content = (
        '"""Application configuration defaults."""\n\n'
        "from dataclasses import dataclass\n\n\n"
        "@dataclass(frozen=True)\n"
        "class AppConfig:\n"
        f'    app_name: str = "{project_slug}"\n'
        '    currency: str = "INR"\n'
    )
    tracker_content = (
        '"""Initial core module."""\n\n'
        "from dataclasses import dataclass\n\n\n"
        "@dataclass(frozen=True)\n"
        "class Entry:\n"
        "    title: str\n"
        "    amount: float\n"
        '    category: str = "general"\n\n\n'
        "class Ledger:\n"
        "    def __init__(self) -> None:\n"
        "        self._items: list[Entry] = []\n\n"
        '    def add(self, title: str, amount: float, category: str = "general") -> Entry:\n'
        "        item = Entry(title=title, amount=float(amount), category=category)\n"
        "        self._items.append(item)\n"
        "        return item\n\n"
        "    def total(self) -> float:\n"
        "        return round(sum(i.amount for i in self._items), 2)\n"
    )
    test_content = (
        '"""Unit tests for initial ledger implementation."""\n\n'
        f"from {pkg}.tracker import Ledger\n\n\n"
        "def test_ledger_add_and_total() -> None:\n"
        "    ledger = Ledger()\n"
        '    ledger.add("Books", 450.0, category="study")\n'
        '    ledger.add("Coffee", 120.0, category="food")\n'
        "    assert ledger.total() == 570.0\n"
    )
    readme_content = (
        f"# {project_slug}\n\n"
        f"{description_text}\n\n"
        "## Structure\n"
        f"- `src/{pkg}/config.py`: Configuration defaults\n"
        f"- `src/{pkg}/tracker.py`: Core domain logic\n"
        "- `tests/test_tracker.py`: Automated verification tests\n"
    )

    steps = (
        WorkflowStepSpec(
            step_id="create_project_dir",
            title="Create project directory",
            tool_name="create_directory",
            arguments={"path": base_str, "parents": True, "exist_ok": True},
            idempotent=True,
        ),
        WorkflowStepSpec(
            step_id="create_src_dir",
            title="Create package source directory",
            tool_name="create_directory",
            arguments={"path": src_dir, "parents": True, "exist_ok": True},
            depends_on=("create_project_dir",),
            idempotent=True,
        ),
        WorkflowStepSpec(
            step_id="create_tests_dir",
            title="Create tests directory",
            tool_name="create_directory",
            arguments={"path": tests_dir, "parents": True, "exist_ok": True},
            depends_on=("create_project_dir",),
            idempotent=True,
        ),
        WorkflowStepSpec(
            step_id="write_pyproject",
            title="Create pyproject.toml project file",
            tool_name="write_text_file",
            arguments={
                "path": pyproject_path,
                "content": pyproject_content,
                "overwrite": True,
                "create_parents": True,
            },
            depends_on=("create_project_dir",),
            idempotent=True,
        ),
        WorkflowStepSpec(
            step_id="configure_environment",
            title="Configure application environment defaults",
            tool_name="write_text_file",
            arguments={
                "path": config_path,
                "content": config_content,
                "overwrite": True,
                "create_parents": True,
            },
            depends_on=("create_src_dir", "write_pyproject"),
            idempotent=True,
        ),
        WorkflowStepSpec(
            step_id="implement_application",
            title="Implement initial application module",
            tool_name="write_text_file",
            arguments={
                "path": app_path,
                "content": tracker_content,
                "overwrite": True,
                "create_parents": True,
            },
            depends_on=("configure_environment",),
            idempotent=True,
        ),
        WorkflowStepSpec(
            step_id="write_package_init",
            title="Create package __init__.py",
            tool_name="write_text_file",
            arguments={
                "path": init_path,
                "content": f'"""Package {pkg}."""\n',
                "overwrite": True,
                "create_parents": True,
            },
            depends_on=("create_src_dir",),
            idempotent=True,
        ),
        WorkflowStepSpec(
            step_id="create_unit_tests",
            title="Create automated unit test suite",
            tool_name="write_text_file",
            arguments={
                "path": test_path,
                "content": test_content,
                "overwrite": True,
                "create_parents": True,
            },
            depends_on=("create_tests_dir", "implement_application"),
            idempotent=True,
        ),
        WorkflowStepSpec(
            step_id="inspect_generated_files",
            title="Inspect generated source and test files",
            tool_name="search_files",
            arguments={
                "query": ".py",
                "directory": base_str,
                "max_results": 20,
                "include_content_matches": False,
            },
            depends_on=("implement_application", "create_unit_tests"),
            idempotent=True,
        ),
        WorkflowStepSpec(
            step_id="generate_documentation",
            title="Generate project README documentation",
            tool_name="write_text_file",
            arguments={
                "path": readme_path,
                "content": readme_content,
                "overwrite": True,
                "create_parents": True,
            },
            depends_on=("inspect_generated_files",),
            idempotent=True,
        ),
    )

    postconditions = (
        PostconditionSpec(
            check_id="pc_pyproject_exists",
            kind=PostconditionKind.FILE_NON_EMPTY,
            description="pyproject.toml exists and is non-empty",
            step_id="write_pyproject",
            target_path=pyproject_path,
        ),
        PostconditionSpec(
            check_id="pc_app_exists",
            kind=PostconditionKind.FILE_NON_EMPTY,
            description="Initial application module exists and is non-empty",
            step_id="implement_application",
            target_path=app_path,
        ),
        PostconditionSpec(
            check_id="pc_tests_exist",
            kind=PostconditionKind.FILE_NON_EMPTY,
            description="Unit test file exists and is non-empty",
            step_id="create_unit_tests",
            target_path=test_path,
        ),
        PostconditionSpec(
            check_id="pc_readme_exists",
            kind=PostconditionKind.FILE_NON_EMPTY,
            description="README.md documentation exists and is non-empty",
            step_id="generate_documentation",
            target_path=readme_path,
        ),
    )

    return WorkflowDefinition(
        workflow_id=f"tpl-python-project-{project_slug}",
        name=f"Python Project Workflow: {project_slug}",
        description=(
            f"Create {project_slug} directory, configure environment, implement initial "
            "application, create unit tests, inspect files, and generate documentation."
        ),
        steps=steps,
        postconditions=postconditions,
        failure_policy=WorkflowFailurePolicy.SKIP_DEPENDENTS,
        require_plan_approval=True,
        tags=("python", "scaffold", "reusable"),
    )


def build_workspace_audit_workflow(params: dict[str, Any]) -> WorkflowDefinition:
    """Build a read-only multi-step workspace inspection and organization preview workflow."""
    directory = str(params.get("directory", ".")).strip() or "."
    query = str(params.get("query", ".py")).strip() or ".py"
    steps = (
        WorkflowStepSpec(
            step_id="discover_files",
            title="Search matching files in approved directory",
            tool_name="search_files",
            arguments={
                "query": query,
                "directory": directory,
                "max_results": 25,
                "include_content_matches": False,
            },
            idempotent=True,
        ),
        WorkflowStepSpec(
            step_id="preview_organization",
            title="Preview folder organization without mutating files",
            tool_name="preview_organize_folder",
            arguments={"directory": directory, "max_moves": 50},
            depends_on=("discover_files",),
            idempotent=True,
        ),
    )
    return WorkflowDefinition(
        workflow_id="tpl-workspace-audit",
        name="Workspace Discovery & Organization Preview",
        description="Read-only search and folder organization preview.",
        steps=steps,
        postconditions=(
            PostconditionSpec(
                check_id="pc_discover_ok",
                kind=PostconditionKind.STEP_SUCCEEDED,
                description="Discovery step completed",
                step_id="discover_files",
            ),
        ),
        failure_policy=WorkflowFailurePolicy.FAIL_FAST,
        require_plan_approval=False,
        tags=("audit", "read_only", "reusable"),
    )


class WorkflowTemplateRegistry:
    """Registry of reusable parameterized workflow templates."""

    def __init__(self) -> None:
        self._builders: dict[str, tuple[str, TemplateBuilder]] = {}

    def register(
        self,
        template_id: str,
        description: str,
        builder: TemplateBuilder,
    ) -> None:
        key = template_id.strip().lower()
        if not key:
            raise ValueError("template_id cannot be blank.")
        self._builders[key] = (description.strip(), builder)

    def list_templates(self) -> tuple[tuple[str, str], ...]:
        return tuple((k, desc) for k, (desc, _) in sorted(self._builders.items()))

    def instantiate(
        self,
        template_id: str,
        parameters: dict[str, Any] | None = None,
    ) -> WorkflowDefinition:
        key = template_id.strip().lower()
        if key not in self._builders:
            raise WorkflowNotFoundError(f"Unknown workflow template '{template_id}'.")
        _, builder = self._builders[key]
        return builder(dict(parameters or {}))


def build_builtin_template_registry() -> WorkflowTemplateRegistry:
    """Create a WorkflowTemplateRegistry populated with built-in reusable workflows."""
    reg = WorkflowTemplateRegistry()
    reg.register(
        "python_project_scaffold",
        "Create a Python project directory, config, initial app, tests, and README docs.",
        build_python_project_workflow,
    )
    reg.register(
        "workspace_audit",
        "Discover matching files and preview safe folder organization (read-only).",
        build_workspace_audit_workflow,
    )
    return reg


def plan_workflow_from_request(
    request_text: str,
    *,
    root_dir: str = ".",
    registry: WorkflowTemplateRegistry | None = None,
) -> WorkflowDefinition:
    """Deterministically plan a multi-step WorkflowDefinition from a user request."""
    clean = " ".join(request_text.split()).strip()
    if not clean:
        raise ValueError("Workflow planning request cannot be empty.")

    reg = registry or build_builtin_template_registry()
    lower = clean.lower()

    if "python" in lower and any(
        w in lower for w in ("project", "create", "scaffold", "app", "application", "tracker")
    ):
        match = re.search(
            r"python\s+([a-zA-Z0-9_-]+(?:\s+[a-zA-Z0-9_-]+)?)\s+project",
            lower,
        )
        proj_name = match.group(1).strip() if match else "python_app"
        return reg.instantiate(
            "python_project_scaffold",
            {
                "root_dir": root_dir,
                "project_name": proj_name,
                "project_description": clean,
            },
        )

    return reg.instantiate(
        "workspace_audit",
        {
            "directory": root_dir,
            "query": ".py" if "python" in lower else ".",
        },
    )
