<#
.SYNOPSIS
    Build Zero.exe with PyInstaller and, when Inno Setup is available,
    the per-user installer Zero-<version>-setup.exe.

.DESCRIPTION
    Run from anywhere; paths are resolved relative to the repository root
    (the parent of this script's folder). Fails with a clear, actionable
    error when Python, PyInstaller, or a required file is missing.
    Inno Setup is optional: without ISCC.exe the script still produces
    dist\Zero.exe and explains how to install Inno Setup, unless
    -RequireInstaller is passed.

    Code signing is not performed here (no certificate yet). See
    "Code signing" in packaging\README.md for the signtool commands to
    run on dist\Zero.exe and the installer once a certificate exists;
    sign Zero.exe BEFORE packaging it into the installer.

.EXAMPLE
    .\packaging\build_installer.ps1 -Version 1.5.0

.EXAMPLE
    .\packaging\build_installer.ps1 -Version 1.5.0 -SkipPyInstaller
    # Re-package an existing dist\Zero.exe into the installer only.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?$')]
    [string]$Version,

    [switch]$SkipPyInstaller,
    [switch]$RequireInstaller
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$RepoRoot = Split-Path -Parent $PSScriptRoot
$DistDir = Join-Path $RepoRoot 'dist'
$ExePath = Join-Path $DistDir 'Zero.exe'
$IssPath = Join-Path $PSScriptRoot 'zero.iss'

function Fail([string]$Message) {
    Write-Host "ERROR: $Message" -ForegroundColor Red
    exit 1
}

foreach ($required in @('run.pyw', 'requirements.txt', 'assets\zero.ico')) {
    if (-not (Test-Path (Join-Path $RepoRoot $required))) {
        Fail "required file '$required' not found under $RepoRoot - run this from a full checkout of tasirm/zero."
    }
}
if (-not (Test-Path $IssPath)) { Fail "installer script not found: $IssPath" }

Push-Location $RepoRoot
try {
    if (-not $SkipPyInstaller) {
        $python = Get-Command python -ErrorAction SilentlyContinue
        if (-not $python) {
            Fail "python not found on PATH. Install Python 3.12 from https://www.python.org/downloads/ (tick 'Add python.exe to PATH'), then re-run."
        }
        Write-Host "Installing dependencies + PyInstaller..." -ForegroundColor Cyan
        & python -m pip install --upgrade pip
        if ($LASTEXITCODE -ne 0) { Fail "pip upgrade failed (exit $LASTEXITCODE)." }
        & python -m pip install -r requirements.txt pyinstaller
        if ($LASTEXITCODE -ne 0) { Fail "dependency install failed (exit $LASTEXITCODE). Check your network connection and requirements.txt." }

        Write-Host "Building dist\Zero.exe with PyInstaller (entrypoint: run.pyw)..." -ForegroundColor Cyan
        # Keep this flag list in sync with .github/workflows/release.yml.
        # Lazy imports (sounddevice, keyring, uiautomation, win32com,
        # edge_tts) must be named explicitly; torch/silero_vad stay out.
        & python -m PyInstaller --noconfirm --clean --onefile --windowed `
            --name Zero `
            --icon assets/zero.ico `
            --add-data "assets;assets" `
            --collect-submodules zero_app `
            --hidden-import zero_app.updater `
            --hidden-import zero_app.first_run `
            --hidden-import zero_app.crash_diagnostics `
            --hidden-import sounddevice `
            --hidden-import keyring `
            --hidden-import keyring.backends.Windows `
            --hidden-import uiautomation `
            --hidden-import pythoncom `
            --hidden-import win32com.client `
            --hidden-import win32clipboard `
            --hidden-import win32con `
            --hidden-import mss `
            --hidden-import PIL.Image `
            --hidden-import websockets `
            --hidden-import httpx `
            --hidden-import edge_tts `
            run.pyw
        if ($LASTEXITCODE -ne 0) { Fail "PyInstaller failed (exit $LASTEXITCODE). See the output above; a missing hidden import is the usual cause." }
    }

    if (-not (Test-Path $ExePath)) {
        Fail "dist\Zero.exe does not exist. Run without -SkipPyInstaller to build it first."
    }
    $hash = (Get-FileHash $ExePath -Algorithm SHA256).Hash.ToLowerInvariant()
    Write-Host "dist\Zero.exe  SHA256=$hash" -ForegroundColor Green

    # Locate Inno Setup's compiler: PATH first, then the usual install dirs.
    $iscc = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if (-not $iscc) {
        foreach ($candidate in @(
            "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
            "$env:ProgramFiles\Inno Setup 6\ISCC.exe",
            "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
        )) {
            if ($candidate -and (Test-Path $candidate)) { $iscc = Get-Item $candidate; break }
        }
    }

    if (-not $iscc) {
        $message = "Inno Setup (ISCC.exe) not found, so no installer was built. " +
            "Install it with 'winget install JRSoftware.InnoSetup' or from https://jrsoftware.org/isinfo.php, then re-run this script (add -SkipPyInstaller to reuse dist\Zero.exe)."
        if ($RequireInstaller) { Fail $message }
        Write-Warning $message
        Write-Host "Portable build ready: $ExePath" -ForegroundColor Green
        exit 0
    }

    Write-Host "Building installer with Inno Setup ($($iscc.Source))..." -ForegroundColor Cyan
    & $iscc.Source "/DMyAppVersion=$Version" $IssPath
    if ($LASTEXITCODE -ne 0) { Fail "Inno Setup failed (exit $LASTEXITCODE). See the ISCC output above." }

    $installer = Join-Path $DistDir "Zero-$Version-setup.exe"
    if (-not (Test-Path $installer)) { Fail "Inno Setup reported success but $installer was not produced." }
    $installerHash = (Get-FileHash $installer -Algorithm SHA256).Hash.ToLowerInvariant()
    "$installerHash  Zero-$Version-setup.exe" |
        Out-File -FilePath "$installer.sha256" -Encoding ascii -NoNewline
    Write-Host "Installer ready: $installer" -ForegroundColor Green
    Write-Host "SHA256=$installerHash (also written to $installer.sha256)" -ForegroundColor Green
    Write-Host "Reminder: sign Zero.exe and the installer before publishing - see packaging\README.md (Code signing)." -ForegroundColor Yellow
}
finally {
    Pop-Location
}
