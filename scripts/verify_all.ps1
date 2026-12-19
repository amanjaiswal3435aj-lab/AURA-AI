<#
.SYNOPSIS
    Complete 7-stage end-to-end verification suite for AURA AI.
.DESCRIPTION
    Audits environment & desktop shortcut, bytecode compile & Ruff lint, full pytest suite
    (with real Win32 screenshot testing), live AsyncBackendBridge + Ollama/Groq connectivity,
    OS/hardware & pyproject.toml voice packages, MainWindow Qt signals + launcher mutex,
    and a live headed desktop GUI + system tray smoke test.
.EXAMPLE
    .\scripts\verify_all.ps1
.EXAMPLE
    .\scripts\verify_all.ps1 -SkipPytest
#>
[CmdletBinding()]
param(
    [switch]$SkipPytest,
    [switch]$SkipGui
)

$ErrorActionPreference = "Continue"
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$py       = (Resolve-Path (Join-Path $repoRoot ".venv\Scripts\python.exe")).Path

$utf8NoBom  = [System.Text.UTF8Encoding]::new($false)
$logDir     = Join-Path $env:LOCALAPPDATA "AURA AI\logs"
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$stamp      = Get-Date -Format "yyyyMMdd_HHmmss"
$reportPath = Join-Path $logDir "full_verification_$stamp.log"

$env:PYTHONUTF8 = "1"
$env:PYTHONPATH = "src"

$results = [System.Collections.Generic.List[object]]::new()
function Add-StageResult {
    param(
        [string]$Stage,
        [ValidateSet("PASS", "WARN", "FAIL", "SKIP")]
        [string]$Status,
        [string]$Detail
    )
    $results.Add([PSCustomObject]@{ Stage = $Stage; Status = $Status; Detail = $Detail })
    $color = switch ($Status) {
        "PASS" { "Green" }
        "WARN" { "Yellow" }
        "SKIP" { "DarkGray" }
        default { "Red" }
    }
    Write-Host ("[{0}] {1} - {2}" -f $Status, $Stage, $Detail) -ForegroundColor $color
}

$scriptExitCode = 0
Push-Location $repoRoot
Start-Transcript -Path $reportPath -Force | Out-Null
try {
    Write-Host "=================================================================" -ForegroundColor Cyan
    Write-Host " AURA AI COMPLETE FEATURE & SYSTEM VERIFICATION ($stamp)" -ForegroundColor Cyan
    Write-Host "=================================================================" -ForegroundColor Cyan

    # -----------------------------------------------------------------
    # STAGE 1: Environment, Git Hygiene & Desktop Shortcut Audit
    # -----------------------------------------------------------------
    Write-Host "`n>>> STAGE 1: Environment, Git & Desktop Shortcut Audit" -ForegroundColor Cyan
    $pyVer      = (& $py --version 2>&1) -join " "
    $branch     = (git rev-parse --abbrev-ref HEAD 2>&1) -join ""
    $dirty      = @(git status -s 2>&1 | Where-Object { $_ })
    $hasEnv     = Test-Path (Join-Path $repoRoot ".env")
    Write-Host "Python : $pyVer"
    Write-Host "Branch : $branch (dirty entries: $($dirty.Count))"
    Write-Host ".env   : $hasEnv"

    $shortcutCandidates = @(
        (Join-Path ([Environment]::GetFolderPath("Desktop")) "AURA AI.lnk"),
        (Join-Path $env:PUBLIC "Desktop\AURA AI.lnk")
    ) | Select-Object -Unique
    $foundShortcut = $shortcutCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    $shortcutOk    = $false
    if ($foundShortcut) {
        $shell = New-Object -ComObject WScript.Shell
        $lnk   = $shell.CreateShortcut($foundShortcut)
        Write-Host "Shortcut: $foundShortcut"
        Write-Host "  TargetPath       : $($lnk.TargetPath)"
        Write-Host "  Arguments        : $($lnk.Arguments)"
        Write-Host "  WorkingDirectory : $($lnk.WorkingDirectory)"
        $shortcutOk = (Test-Path $lnk.TargetPath) -and ($lnk.Arguments -match "launch_aura\.pyw")
    } else {
        Write-Host "Shortcut: AURA AI.lnk not found on Desktop."
    }

    if ($shortcutOk) {
        Add-StageResult "1. Env & Shortcut" "PASS" "$pyVer on '$branch'; shortcut verified"
    } else {
        Add-StageResult "1. Env & Shortcut" "WARN" "$pyVer on '$branch'; verify AURA AI.lnk target/args"
    }

    # -----------------------------------------------------------------
    # STAGE 2: Syntax Compile, Ruff Lint & Optional Mypy
    # -----------------------------------------------------------------
    Write-Host "`n>>> STAGE 2: Bytecode Compile, Ruff Lint & Type Check" -ForegroundColor Cyan
    & $py -m compileall -q src tests launch_aura.pyw
    $compileExit = $LASTEXITCODE

    & $py -m ruff check src tests launch_aura.pyw
    $ruffExit = $LASTEXITCODE

    $mypyNote = "mypy not installed"
    $mypyExit = 0
    & $py -m mypy --version 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) {
        & $py -m mypy src
        $mypyExit = $LASTEXITCODE
        $mypyNote = if ($mypyExit -eq 0) { "mypy clean" } else { "mypy exit $mypyExit" }
    }

    if ($compileExit -eq 0 -and $ruffExit -eq 0 -and $mypyExit -eq 0) {
        Add-StageResult "2. Compile & Lint" "PASS" "compileall + ruff clean ($mypyNote)"
    } else {
        Add-StageResult "2. Compile & Lint" "FAIL" "compile=$compileExit, ruff=$ruffExit, $mypyNote"
    }

    # -----------------------------------------------------------------
    # STAGE 3: Full Pytest Suite (Including Win32 Screenshot Smoke Test)
    # -----------------------------------------------------------------
    Write-Host "`n>>> STAGE 3: Full Pytest Suite (Offscreen Qt + Real Win32 Screenshot)" -ForegroundColor Cyan
    if ($SkipPytest) {
        Add-StageResult "3. Full Pytest Suite" "SKIP" "Skipped via -SkipPytest flag"
    } else {
        $env:QT_QPA_PLATFORM = "offscreen"
        $env:AURA_ENABLE_WINDOWS_SCREENSHOT_TEST = "1"
        & $py -m pytest -ra --durations=10
        $pytestExit = $LASTEXITCODE
        Remove-Item Env:\AURA_ENABLE_WINDOWS_SCREENSHOT_TEST -ErrorAction SilentlyContinue

        if ($pytestExit -eq 0) {
            Add-StageResult "3. Full Pytest Suite" "PASS" "All automated tests passed (Win32 screenshot enabled)"
        } else {
            Add-StageResult "3. Full Pytest Suite" "FAIL" "pytest exited with code $pytestExit"
        }
    }

    # -----------------------------------------------------------------
    # STAGES 4, 5 & 6: Backend & AI, OS & Voice Stack, Signals & Mutex
    # -----------------------------------------------------------------
    $auditScript = Join-Path $env:TEMP "aura_complete_audit_$stamp.py"
    $auditCode = @"
from __future__ import annotations

import ctypes
import importlib.util
import json
import logging
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path.cwd()
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

# Load .env without printing any secrets
env_file = ROOT / ".env"
if env_file.is_file():
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

summary: dict[str, tuple[str, str]] = {}
no_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _extract_secret(val: object) -> str:
    if val is None:
        return ""
    getter = getattr(val, "get_secret_value", None)
    if callable(getter):
        return str(getter() or "").strip()
    return str(val).strip()


# === STAGE 4: Live Backend Boot, DI Container, Migrations & AI Providers ===
print("\n>>> STAGE 4: Backend Boot, DI Container, Migrations & AI Providers")
try:
    from aura.ai.connectivity_router import probe_internet
    from aura.core.application import Application
    from aura.core.config import Settings
    from aura.ui.bridge import AsyncBackendBridge

    settings = Settings()
    logger = logging.getLogger("aura.audit")
    app_core = Application(settings, logger)
    bridge = AsyncBackendBridge(app_core)

    bridge.start(timeout_seconds=25.0)
    try:
        assert bridge.is_running, "AsyncBackendBridge failed to enter running state"
        online = bool(probe_internet())
        models = []
        if hasattr(app_core, "ai_manager") and hasattr(app_core.ai_manager, "list_models"):
            models = list(app_core.ai_manager.list_models())
        providers = sorted({getattr(m, "provider_id", "unknown") for m in models})

        # Direct loopback HTTP probe for Ollama (bypass system proxy)
        ollama_base = getattr(settings, "ollama_base_url", "http://127.0.0.1:11434").rstrip("/")
        ollama_status = "offline"
        try:
            with no_proxy.open(f"{ollama_base}/api/version", timeout=3) as resp:
                ver = json.loads(resp.read().decode("utf-8")).get("version", "ok")
            with no_proxy.open(f"{ollama_base}/api/tags", timeout=3) as resp:
                tags = json.loads(resp.read().decode("utf-8")).get("models", [])
            ollama_status = f"online v{ver} ({len(tags)} local models)"
        except Exception as exc:
            ollama_status = f"offline ({type(exc).__name__})"

        # Check Groq/OpenAI-compatible cloud API if configured (never print key)
        groq_key = ""
        for env_name in ("GROQ_API_KEY", "AURA_GROQ_API_KEY", "AURA_OPENAI_API_KEY", "OPENAI_API_KEY"):
            candidate = os.environ.get(env_name, "").strip()
            if candidate:
                groq_key = candidate
                break
        if not groq_key:
            for attr in ("groq_api_key", "openai_api_key"):
                candidate = _extract_secret(getattr(settings, attr, None))
                if candidate:
                    groq_key = candidate
                    break

        cloud_base = (
            os.environ.get("AURA_OPENAI_BASE_URL")
            or getattr(settings, "openai_base_url", "")
            or "https://api.groq.com/openai/v1"
        ).rstrip("/")
        groq_status = "key not configured in env/settings"
        if groq_key:
            req = urllib.request.Request(
                f"{cloud_base}/models",
                headers={"Authorization": f"Bearer {groq_key}", "User-Agent": "AURA-AI-Audit/1.0"},
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    g_models = json.loads(resp.read().decode("utf-8")).get("data", [])
                groq_status = f"online ({len(g_models)} models)"
            except Exception as exc:
                groq_status = f"unreachable ({type(exc).__name__})"

        print(f"Bridge running  : {bridge.is_running}")
        print(f"Internet probe  : {online}")
        print(f"AI Manager      : {len(models)} cached models across providers {providers}")
        print(f"Ollama local    : {ollama_status}")
        print(f"Cloud API       : {groq_status}")
        summary["4. Backend & AI"] = (
            "PASS",
            f"bridge ok; online={online}; ollama={ollama_status}; cloud={groq_status}",
        )
    finally:
        stopped = bridge.stop(timeout_seconds=15.0)
        print(f"Bridge stopped  : {stopped}")
        if not stopped:
            summary["4. Backend & AI"] = ("WARN", "bridge booted ok but stop() timed out")
except Exception as exc:
    print(f"Stage 4 error: {exc!r}")
    summary["4. Backend & AI"] = ("FAIL", f"{type(exc).__name__}: {exc}")

# === STAGE 5: OS Automation, Hardware & pyproject.toml Voice Stack ===
print("\n>>> STAGE 5: OS Automation, Hardware & Voice/Audio Stack Probe")
hw_ok: list[str] = []
hw_warns: list[str] = []
hw_fails: list[str] = []

try:
    import psutil

    cpu = psutil.cpu_percent(interval=0.2)
    mem = psutil.virtual_memory().percent
    bat = psutil.sensors_battery()
    bat_str = f"{bat.percent:.0f}% (plugged={bat.power_plugged})" if bat else "no battery"
    hw_ok.append(f"psutil(cpu={cpu:.0f}%, ram={mem:.0f}%, bat={bat_str})")
except Exception as exc:
    hw_fails.append(f"psutil:{type(exc).__name__}")

try:
    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    buf = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(hwnd, buf, 256)
    hw_ok.append(f"win32_fg_hwnd={hwnd} ('{buf.value[:40]}')")
except Exception as exc:
    hw_warns.append(f"win32:{type(exc).__name__}")

# Required core TTS dependencies from pyproject.toml [project.dependencies]
for mod_name in ("edge_tts", "supertonic"):
    if importlib.util.find_spec(mod_name) is not None:
        hw_ok.append(f"{mod_name}=ok")
    else:
        hw_fails.append(f"{mod_name}=MISSING(core)")

# Optional [project.optional-dependencies].voice packages
for mod_name in ("faster_whisper", "pyttsx3", "sounddevice"):
    if importlib.util.find_spec(mod_name) is not None:
        hw_ok.append(f"{mod_name}=ok")
    else:
        hw_warns.append(f"{mod_name}=not installed(optional voice extra)")

if importlib.util.find_spec("sounddevice") is not None:
    try:
        import sounddevice as sd

        devs = sd.query_devices()
        in_devs = sum(1 for d in devs if d.get("max_input_channels", 0) > 0)
        out_devs = sum(1 for d in devs if d.get("max_output_channels", 0) > 0)
        hw_ok.append(f"audio_devices(in={in_devs}, out={out_devs})")
    except Exception as exc:
        hw_warns.append(f"sounddevice_probe:{type(exc).__name__}")

print("OS & Voice OK   :", "; ".join(hw_ok))
if hw_warns:
    print("OS & Voice WARN :", "; ".join(hw_warns))
if hw_fails:
    print("OS & Voice FAIL :", "; ".join(hw_fails))

if hw_fails:
    summary["5. OS & Voice Stack"] = ("FAIL", "; ".join(hw_fails))
elif hw_warns:
    summary["5. OS & Voice Stack"] = ("WARN", "; ".join(hw_warns))
else:
    summary["5. OS & Voice Stack"] = ("PASS", f"All {len(hw_ok)} OS + pyproject.toml voice probes healthy")

# === STAGE 6: MainWindow Signals, Ollama Warmup & Launcher Mutex ===
print("\n>>> STAGE 6: MainWindow Qt Signals, Ollama Guard & Launcher Mutex Check")
try:
    from PySide6.QtCore import Signal

    from aura.ai.providers.ollama_process import ManagedOllamaProcess
    from aura.ui.main_window import MainWindow

    required_signals = (
        "_connectivity_probed",
        "_mode_filter_requested",
        "_status_message_requested",
        "login_authenticated",
        "agent_progress_received",
        "agent_run_finished",
        "conversation_updated",
        "notification_requested",
        "quit_requested",
    )
    missing = [s for s in required_signals if not isinstance(getattr(MainWindow, s, None), Signal)]
    assert not missing, f"Missing MainWindow signals: {missing}"
    assert hasattr(MainWindow, "_is_bridge_available"), "Missing _is_bridge_available guard"
    assert hasattr(ManagedOllamaProcess, "start_in_background"), "Missing start_in_background"
    assert hasattr(ManagedOllamaProcess, "should_auto_manage"), "Missing should_auto_manage"

    # Load launch_aura.pyw to verify Win32 single-instance mutex acquire -> block -> release
    spec = importlib.util.spec_from_file_location("launch_aura_mod", ROOT / "launch_aura.pyw")
    assert spec and spec.loader
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)

    h1 = launcher._acquire_single_instance_mutex()
    if h1 is None:
        summary["6. Signals & Mutex"] = (
            "WARN",
            "9/9 Qt signals + Ollama guards OK; mutex already held (AURA AI running)",
        )
    else:
        try:
            h2 = launcher._acquire_single_instance_mutex()
            assert h2 is None, "Second mutex acquisition should have been rejected!"
        finally:
            launcher._release_mutex(h1)
        print("MainWindow signals  : 9/9 verified + _is_bridge_available")
        print("Ollama manager      : non-blocking start_in_background + should_auto_manage OK")
        print("Launcher mutex      : acquire -> duplicate blocked -> release OK")
        summary["6. Signals & Mutex"] = (
            "PASS",
            "9/9 Qt signals, Ollama warmup guards & single-instance mutex verified",
        )
except Exception as exc:
    print(f"Stage 6 error: {exc!r}")
    summary["6. Signals & Mutex"] = ("FAIL", f"{type(exc).__name__}: {exc}")

print("__AUDIT_JSON__:" + json.dumps(summary))
"@

    [System.IO.File]::WriteAllText($auditScript, $auditCode, $utf8NoBom)
    try {
        $auditOut = & $py $auditScript 2>&1
        $auditOut | ForEach-Object { Write-Host $_ }
        $jsonLine = ($auditOut | Where-Object { $_ -match "^__AUDIT_JSON__:" } | Select-Object -Last 1)
        if ($jsonLine) {
            $parsed = ($jsonLine -replace "^__AUDIT_JSON__:", "") | ConvertFrom-Json
            foreach ($prop in $parsed.PSObject.Properties) {
                Add-StageResult $prop.Name $prop.Value[0] $prop.Value[1]
            }
        } else {
            Add-StageResult "4-6. Live Audits" "FAIL" "Audit script did not emit summary payload"
        }
    } finally {
        Remove-Item $auditScript -ErrorAction SilentlyContinue
    }

    # -----------------------------------------------------------------
    # STAGE 7: Live Headed Desktop GUI + System Tray End-to-End Smoke Test
    # -----------------------------------------------------------------
    Write-Host "`n>>> STAGE 7: Live Headed Desktop GUI + System Tray Smoke Test" -ForegroundColor Cyan
    if ($SkipGui) {
        Add-StageResult "7. Headed GUI & Tray" "SKIP" "Skipped via -SkipGui flag"
    } else {
        Remove-Item Env:\QT_QPA_PLATFORM -ErrorAction SilentlyContinue
        $guiCode = @"
import logging
from aura.ui.runner import run_desktop_app

logging.basicConfig(level=logging.INFO)
code = run_desktop_app(auto_close_ms=2500, require_login=False, enable_tray=True)
print("DESKTOP_SMOKE_EXIT_CODE:", code)
raise SystemExit(code)
"@
        & $py -c $guiCode
        $guiExit = $LASTEXITCODE
        if ($guiExit -eq 0) {
            Add-StageResult "7. Headed GUI & Tray" "PASS" "MainWindow + tray booted and closed cleanly (EXIT_CODE=0)"
        } else {
            Add-StageResult "7. Headed GUI & Tray" "FAIL" "run_desktop_app exited with code $guiExit"
        }
    }

    $crashLog = Join-Path $logDir "launcher_crash.log"
    if (Test-Path $crashLog) {
        $crashInfo = Get-Item $crashLog
        Write-Host "`nNote: launcher_crash.log exists (last modified $($crashInfo.LastWriteTime))." -ForegroundColor Yellow
    }

    # -----------------------------------------------------------------
    # FINAL SCORECARD
    # -----------------------------------------------------------------
    Write-Host "`n=================================================================" -ForegroundColor Cyan
    Write-Host " FINAL VERIFICATION SCORECARD" -ForegroundColor Cyan
    Write-Host "=================================================================" -ForegroundColor Cyan
    $results | Format-Table -AutoSize
    $failCount = @($results | Where-Object { $_.Status -eq "FAIL" }).Count
    $warnCount = @($results | Where-Object { $_.Status -eq "WARN" }).Count
    Write-Host "Report saved to: $reportPath" -ForegroundColor Cyan
    Write-Host "Failures: $failCount | Warnings: $warnCount" -ForegroundColor $(
        if ($failCount -gt 0) { "Red" } elseif ($warnCount -gt 0) { "Yellow" } else { "Green" }
    )
    if ($failCount -gt 0) {
        $scriptExitCode = 1
    }
} finally {
    Stop-Transcript | Out-Null
    Pop-Location
}

exit $scriptExitCode