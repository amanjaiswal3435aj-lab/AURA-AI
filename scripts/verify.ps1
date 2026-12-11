$ErrorActionPreference = "Stop"

Set-StrictMode -Version Latest

function Invoke-CheckedCommand {
    param(
        [Parameter(Mandatory)]
        [string]$Label,

        [Parameter(Mandatory)]
        [scriptblock]$Command
    )

    Write-Host "`n========== $Label ==========" -ForegroundColor Cyan

    $global:LASTEXITCODE = 0

    & $Command

    $ExitCode = $LASTEXITCODE

    if ($ExitCode -ne 0) {
        throw "$Label failed with exit code $ExitCode."
    }

    Write-Host "$Label : PASSED" -ForegroundColor Green
}

Write-Host "========== AURA AI VERIFICATION =========="

Invoke-CheckedCommand "UV VERSION" {
    uv --version
}

Invoke-CheckedCommand "PYTHON VERSION" {
    uv run python -c "import sys; assert sys.version_info[:3] == (3, 14, 10), sys.version; print(sys.version)"
}

Invoke-CheckedCommand "LOCKFILE VALIDATION" {
    uv lock --check
}

Invoke-CheckedCommand "APPLICATION BOOTSTRAP" {
    uv run python -m aura
}

Invoke-CheckedCommand "AUTOMATED TESTS" {
    uv run python -m pytest -v
}

Invoke-CheckedCommand "RUFF LINT" {
    uv run ruff check src tests scripts/verify_wheel.py
}

Invoke-CheckedCommand "RUFF FORMAT" {
    uv run ruff format --check src tests scripts/verify_wheel.py
}

Invoke-CheckedCommand "DEPENDENCY CONSISTENCY" {
    uv pip check --python .\.venv\Scripts\python.exe
}

Write-Host "`n==========================================" -ForegroundColor Green
Write-Host "ALL AURA VERIFICATION CHECKS PASSED" -ForegroundColor Green
Write-Host "=========================================="
