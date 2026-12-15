param(
    [switch]$Console
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RepoRoot

$env:PYTHONPATH = $RepoRoot
$env:AURA_BUILD_CONSOLE = if ($Console) { "1" } else { "0" }

Write-Host "Building AURA AI Windows bundle (Console=$($env:AURA_BUILD_CONSOLE))..." -ForegroundColor Cyan
uv run --with pyinstaller pyinstaller --noconfirm --clean packaging/aura_ai.spec

$ExePath = Join-Path $RepoRoot "dist\AURA-AI\AURA-AI.exe"
if (-not (Test-Path $ExePath)) {
    throw "Expected executable was not produced: $ExePath"
}

$SizeMb = [Math]::Round((Get-Item $ExePath).Length / 1MB, 2)
Write-Host "Build succeeded: $ExePath ($SizeMb MB)" -ForegroundColor Green
