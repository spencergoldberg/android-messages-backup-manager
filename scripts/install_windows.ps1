<#
.SYNOPSIS
    One-command Windows installer for android-messages-backup-manager.
.EXAMPLE
    .\scripts\install_windows.ps1
    .\scripts\install_windows.ps1 -Profile ai
#>
param(
    [ValidateSet("core", "media", "ai", "dev")]
    [string]$Profile = "media"
)

$ErrorActionPreference = "Stop"
$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
Set-Location $RepoRoot

$PythonCmd = $null
if (Get-Command py -ErrorAction SilentlyContinue) {
    $PythonCmd = @("py", "-3")
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $PythonCmd = @("python")
} else {
    Write-Error "Python 3.10+ is required. Download it from https://www.python.org/downloads/ and check 'Add Python to PATH'."
    exit 1
}

function Invoke-Py {
    param([string[]]$PyArgs)
    if ($PythonCmd.Length -eq 2) {
        & $PythonCmd[0] $PythonCmd[1] @PyArgs
    } else {
        & $PythonCmd[0] @PyArgs
    }
}

$PyOk = Invoke-Py @("-c", "import sys; print(int(sys.version_info >= (3, 10)))")
if ($PyOk.Trim() -ne "1") {
    Write-Error "Python 3.10 or newer is required."
    exit 1
}

$SubmoduleCheck = Join-Path $RepoRoot "vendor\SMS-backup-and-restore-extractor\src\mms_media_extractor.py"
if ((Test-Path (Join-Path $RepoRoot ".gitmodules")) -and -not (Test-Path $SubmoduleCheck)) {
    if (Get-Command git -ErrorAction SilentlyContinue) {
        Write-Host "Initializing upstream SMS-backup-and-restore-extractor submodule..."
        git submodule update --init --recursive
    }
}

$VenvDir = Join-Path $RepoRoot ".venv"
Write-Host "Creating virtual environment in $VenvDir ..."
Invoke-Py @("-m", "venv", $VenvDir)

$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
& $VenvPython -m pip install --upgrade pip

$InstallSpec = if ($Profile -eq "core") { "." } elseif ($Profile -eq "dev") { ".[media,dev]" } else { ".[$Profile]" }
Write-Host "Installing android-messages-backup-manager ($InstallSpec)..."
& $VenvPython -m pip install -e $InstallSpec

if (-not (Get-Command exiftool -ErrorAction SilentlyContinue)) {
    Write-Host ""
    Write-Host "Optional tip: Install ExifTool for HEIC/PNG/MP4 EXIF date stamping:"
    Write-Host "  winget install OliverBetz.ExifTool"
}

Write-Host ""
Write-Host "Installation complete!" -ForegroundColor Green
Write-Host "Activate the environment in PowerShell with:"
Write-Host "  .\.venv\Scripts\Activate.ps1"
Write-Host ""
Write-Host "Quick test with fake synthetic data:"
Write-Host "  ambm generate-sample -o `$env:TEMP\sample-sms.xml"
Write-Host "  ambm pipeline -i `$env:TEMP\sample-sms.xml -o `$env:TEMP\sample-out --skip-ai --view --overwrite"
