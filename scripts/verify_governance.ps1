$ErrorActionPreference = "Stop"

function Invoke-Checked {
    param(
        [Parameter(Mandatory = $true)][string]$Label,
        [Parameter(Mandatory = $true)][scriptblock]$Command
    )
    Write-Host "`n==> $Label" -ForegroundColor Cyan
    & $Command
    if ($LASTEXITCODE -ne 0) {
        throw "Governance check failed at '$Label' (exit code $LASTEXITCODE)."
    }
}

$env:QT_QPA_PLATFORM = "offscreen"

$governancePaths = @(
    "src/aura/security/external_intake.py",
    "src/aura/integrations/mcp_governance.py",
    "src/aura/integrations/mcp_env.py",
    "src/aura/integrations/mcp_bridge.py",
    "src/aura/integrations/extension_status.py",
    "src/aura/knowledge/markitdown_extractor.py",
    "src/aura/tools/knowledge_management.py",
    "src/aura/ui/widgets/integrations_view.py",
    "src/aura/ui/main_window.py",
    "tests/unit/test_mcp_env_injection.py",
    "tests/unit/test_mcp_stdio_launch.py",
    "tests/unit/test_integrations_view_revoke.py",
    "tests/unit/test_integrations_view_ui_revoke.py",
    "tests/unit/test_main_window_extension_revoked.py",
    "tests/unit/test_markitdown_extractor.py"
)

Invoke-Checked "Ruff lint (governance surface)" {
    uv run ruff check @governancePaths
}

Invoke-Checked "Ruff format check (governance surface)" {
    uv run ruff format --check @governancePaths
}

Invoke-Checked "License audit" {
    uv run python scripts/license_audit.py
}

Invoke-Checked "Cold import cycle check" {
    uv run python -c "from aura.knowledge import markitdown_extractor; from aura.tools import knowledge_management; print('Cold imports OK')"
}

Invoke-Checked "Governance pytest slice (offscreen + ResourceWarning)" {
    uv run python -m pytest -m governance -W default::ResourceWarning -v
}

Write-Host "`nALL AURA GOVERNANCE CHECKS PASSED." -ForegroundColor Green
