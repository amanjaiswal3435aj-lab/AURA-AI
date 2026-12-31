param(
    [string]$Version = "",
    [switch]$RebuildBinary,
    [switch]$CleanDist,
    [string]$IsccPath = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RepoRoot

if (-not $Version) {
    $PyProjectPath = Join-Path $RepoRoot "pyproject.toml"
    if (Test-Path $PyProjectPath) {
        $PyProjectText = Get-Content -Path $PyProjectPath -Raw -Encoding utf8
        if ($PyProjectText -match '(?m)^\s*version\s*=\s*"([^"]+)"') {
            $Version = $Matches[1].Trim()
        }
    }
    if (-not $Version) {
        $Version = "1.0.0"
    }
}

$DistDir = Join-Path $RepoRoot "dist\AURA-AI"
$DistExe = Join-Path $DistDir "AURA-AI.exe"
$EffectiveCleanDist = if ($PSBoundParameters.ContainsKey("CleanDist")) { [bool]$CleanDist } else { $true }
if (-not $EffectiveCleanDist) {
    throw "Refusing to package stale dist\AURA-AI bundle when -CleanDist is explicitly disabled."
}
if ($RebuildBinary -or -not (Test-Path $DistExe)) {
    Write-Host "Building PyInstaller bundle via scripts\build_windows.ps1 -CleanDist..." -ForegroundColor Cyan
    & (Join-Path $RepoRoot "scripts\build_windows.ps1") -CleanDist
} elseif (Test-Path $DistDir) {
    Write-Host "Enforcing -CleanDist on existing bundle directory: $DistDir" -ForegroundColor Cyan
    Remove-Item -Recurse -Force -LiteralPath $DistDir
    Write-Host "Rebuilding fresh PyInstaller bundle via scripts\build_windows.ps1 -CleanDist..." -ForegroundColor Cyan
    & (Join-Path $RepoRoot "scripts\build_windows.ps1") -CleanDist
}

if (-not (Test-Path $DistExe)) {
    throw "PyInstaller bundle executable not found: $DistExe"
}

function Resolve-IsccExecutable {
    param([string]$ExplicitPath)

    if ($ExplicitPath) {
        if (Test-Path $ExplicitPath) {
            return (Resolve-Path $ExplicitPath).Path
        }
        throw "Specified ISCC.exe not found: $ExplicitPath"
    }

    $OnPath = Get-Command iscc -ErrorAction SilentlyContinue
    if ($OnPath) {
        return $OnPath.Source
    }

    $Candidates = @(
        (Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe"),
        (Join-Path $env:ProgramFiles "Inno Setup 6\ISCC.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe")
    )
    foreach ($Candidate in $Candidates) {
        if ($Candidate -and (Test-Path $Candidate)) {
            return $Candidate
        }
    }

    throw (
        "Inno Setup 6 compiler (ISCC.exe) was not found. " +
        "Install it with: winget install --id JRSoftware.InnoSetup -e " +
        "or pass -IsccPath <path-to-ISCC.exe>."
    )
}

$ResolvedIscc = Resolve-IsccExecutable -ExplicitPath $IsccPath
$IssPath = Join-Path $RepoRoot "packaging\aura_ai.iss"
$OutputDir = Join-Path $RepoRoot "dist\installer"
New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null

Write-Host "Compiling AURA AI installer v$Version using $ResolvedIscc..." -ForegroundColor Cyan
& $ResolvedIscc `
    "/DMyAppVersion=$Version" `
    "/DMyAppPublisher=Aman Jaiswal" `
    "/DSourceDir=$DistDir" `
    "/DOutputDir=$OutputDir" `
    $IssPath

if ($LASTEXITCODE -ne 0) {
    throw "ISCC.exe failed with exit code $LASTEXITCODE"
}

$InstallerPath = Join-Path $OutputDir "AURA-AI-Setup-$Version.exe"
if (-not (Test-Path $InstallerPath)) {
    throw "Expected installer executable was not produced: $InstallerPath"
}

$SizeMb = [Math]::Round((Get-Item $InstallerPath).Length / 1MB, 2)
$Sha256 = (Get-FileHash -LiteralPath $InstallerPath -Algorithm SHA256).Hash
Write-Host "Installer built successfully: $InstallerPath ($SizeMb MB)" -ForegroundColor Green
Write-Host "  SHA-256: $Sha256" -ForegroundColor Cyan
