<#
.SYNOPSIS
    Compile installer\aura_ai.iss using Inno Setup Compiler (ISCC.exe)
    after verifying the frozen PyInstaller bundle exists.
#>
[CmdletBinding()]
param(
    [string]$ProjectRoot = "D:\AURA AI (Autonomous Utility and Reasoning Assistant)",
    [string]$IssPath = "installer\aura_ai.iss",
    [string]$BundleDir = "dist\pyinstaller\aura-ai"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

Set-Location -Path $ProjectRoot

$resolvedBundle = Join-Path $ProjectRoot $BundleDir
if (-not (Test-Path (Join-Path $resolvedBundle "aura-gui.exe"))) {
    throw "Frozen bundle missing aura-gui.exe at '$resolvedBundle'. Run scripts\build_windows_exe.ps1 first."
}
if (-not (Test-Path (Join-Path $resolvedBundle "aura.exe"))) {
    throw "Frozen bundle missing aura.exe at '$resolvedBundle'. Run scripts\build_windows_exe.ps1 first."
}

$pf86 = [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::ProgramFilesX86)
$pf64 = [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::ProgramFiles)
$localAppData = [System.Environment]::GetFolderPath([System.Environment+SpecialFolder]::LocalApplicationData)

$cmdMatch = Get-Command "ISCC.exe" -ErrorAction SilentlyContinue
$candidatePaths = @(
    if ($cmdMatch) { $cmdMatch.Source }
    if ($pf86) { Join-Path $pf86 "Inno Setup 6\ISCC.exe" }
    if ($pf64) { Join-Path $pf64 "Inno Setup 6\ISCC.exe" }
    if ($localAppData) { Join-Path $localAppData "Programs\Inno Setup 6\ISCC.exe" }
)

$isccExe = $candidatePaths | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1

if (-not $isccExe) {
    throw "ISCC.exe not found. Install Inno Setup 6 (e.g. 'winget install JRSoftware.InnoSetup') and re-run."
}

& $isccExe (Join-Path $ProjectRoot $IssPath)
if ($LASTEXITCODE -ne 0) {
    throw "ISCC.exe failed with exit code $LASTEXITCODE"
}

Get-ChildItem -Path (Join-Path $ProjectRoot "dist\installer") -Filter "*.exe" | Select-Object Name, Length, LastWriteTime
