param(
    [switch]$Console,
    [switch]$CleanDist
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RepoRoot

$DistDir = Join-Path $RepoRoot "dist\AURA-AI"
$ExePath = Join-Path $DistDir "AURA-AI.exe"

if ($CleanDist -and (Test-Path -LiteralPath $DistDir)) {
    Write-Host "Cleaning previous bundle directory: $DistDir" -ForegroundColor Yellow
    Remove-Item -LiteralPath $DistDir -Recurse -Force
}

$BuildStart = Get-Date
$env:PYTHONPATH = $RepoRoot
$env:AURA_BUILD_CONSOLE = if ($Console) { "1" } else { "0" }

$GitHead = "(unknown)"
if (Get-Command git -ErrorAction SilentlyContinue) {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $rev = (& git -C $RepoRoot rev-parse --short HEAD 2>$null | Out-String).Trim()
    $ErrorActionPreference = $prev
    if ($rev) { $GitHead = $rev }
}

Write-Host "Building AURA AI Windows bundle (Console=$($env:AURA_BUILD_CONSOLE), HEAD=$GitHead)..." -ForegroundColor Cyan
uv run --with pyinstaller python -m PyInstaller --noconfirm --clean packaging/aura_ai.spec
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed with exit code $LASTEXITCODE"
}

if (-not (Test-Path -LiteralPath $ExePath -PathType Leaf)) {
    throw "Expected executable was not produced: $ExePath"
}

$ExeItem = Get-Item -LiteralPath $ExePath
if ($ExeItem.LastWriteTime -lt $BuildStart.AddSeconds(-2)) {
    throw "Stale executable detected ($ExePath LastWriteTime=$($ExeItem.LastWriteTime) < BuildStart=$BuildStart)."
}

$RequiredAssets = @(
    "aura\prompting\templates\master_v1.0.0.md",
    "aura\ui\assets\aura_login_reference.png",
    "aura\ui\assets\aura_static_login_reference.png"
)
$MissingAssets = @()
foreach ($RelAsset in $RequiredAssets) {
    $InternalPath = Join-Path $DistDir (Join-Path "_internal" $RelAsset)
    $RootPath = Join-Path $DistDir $RelAsset
    if (-not ((Test-Path -LiteralPath $InternalPath -PathType Leaf) -or (Test-Path -LiteralPath $RootPath -PathType Leaf))) {
        $MissingAssets += $RelAsset
    }
}
if ($MissingAssets.Count -gt 0) {
    throw "Required bundled asset(s) missing from ${DistDir}: $($MissingAssets -join ', ')"
}

$SizeMb = [Math]::Round($ExeItem.Length / 1MB, 2)
$Sha256 = (Get-FileHash -LiteralPath $ExePath -Algorithm SHA256).Hash
Write-Host "Build succeeded: $ExePath ($SizeMb MB)" -ForegroundColor Green
Write-Host "  Git HEAD : $GitHead" -ForegroundColor Cyan
Write-Host "  SHA-256  : $Sha256" -ForegroundColor Cyan
