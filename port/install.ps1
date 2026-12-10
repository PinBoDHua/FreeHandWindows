# Install Freehand on Windows with uv, which also provides the Python it runs on.
#
#   powershell -ExecutionPolicy Bypass -File .\install.ps1
#
# Freehand runs natively on Windows. Its one tool runs POSIX commands through Git for Windows' bash when Git is
# installed; without it, commands fall back to PowerShell (and the model is told so). The installer offers to install
# Git for Windows with winget when it is missing.
#
# Freehand is built from this checkout. FREEHAND_INSTALL_SPEC or -InstallSpec selects another source.
[CmdletBinding()]
param(
    [string]$InstallSpec = $env:FREEHAND_INSTALL_SPEC,
    [switch]$NoGit
)
$ErrorActionPreference = "Stop"

if (-not $InstallSpec) { $InstallSpec = $PSScriptRoot }

function Find-GitBash {
    $candidates = @()
    if ($env:FREEHAND_BASH) { $candidates += $env:FREEHAND_BASH }
    foreach ($hive in @('HKLM:', 'HKCU:')) {
        $registry = Get-ItemProperty -LiteralPath "$hive\SOFTWARE\GitForWindows" -ErrorAction SilentlyContinue
        if ($registry.InstallPath) { $candidates += Join-Path $registry.InstallPath 'bin\bash.exe' }
    }
    foreach ($git in @(Get-Command git.exe -CommandType Application -All -ErrorAction SilentlyContinue)) {
        $dir = Split-Path -Parent $git.Source
        if ((Split-Path -Leaf $dir) -in @('cmd', 'bin')) {
            $candidates += Join-Path (Split-Path -Parent $dir) 'bin\bash.exe'
        }
    }
    $localPrograms = if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA "Programs" }
    foreach ($root in @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $localPrograms)) {
        if ($root) {
            $candidates += (Join-Path $root "Git\bin\bash.exe")
            $candidates += (Join-Path $root "Git\usr\bin\bash.exe")
        }
    }
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) { return $candidate }
    }
    $onPath = Get-Command bash -ErrorAction SilentlyContinue
    if ($onPath -and $onPath.Source -notmatch "System32|WindowsApps") { return $onPath.Source }
    foreach ($drive in [IO.DriveInfo]::GetDrives()) {
        if ($drive.DriveType -ne [IO.DriveType]::Fixed) { continue }
        $candidate = Join-Path $drive.Name 'Git\bin\bash.exe'
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    }
    return $null
}

Write-Host "Freehand for Windows" -ForegroundColor Cyan
$bash = Find-GitBash
if (-not $bash -and -not $NoGit) {
    Write-Host "Git for Windows was not found. It provides the POSIX bash Freehand's tool uses."
    $winget = Get-Command winget -ErrorAction SilentlyContinue
    if ($winget) {
        $answer = Read-Host "Install Git for Windows now with winget? [Y/n]"
        if ($answer -eq "" -or $answer -match "^[Yy]") {
            try {
                & winget install --id Git.Git -e --source winget --accept-package-agreements --accept-source-agreements
                $bash = Find-GitBash
            } catch {
                Write-Warning "Git for Windows could not be installed: $_"
            }
        }
    } else {
        Write-Warning "Install Git for Windows from https://git-scm.com/download/win for bash commands."
    }
}
if ($bash) {
    Write-Host "bash: $bash" -ForegroundColor DarkGray
} else {
    Write-Warning "No bash found: Freehand will run commands in PowerShell. Install Git for Windows for POSIX commands."
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "Installing uv (https://docs.astral.sh/uv/), which manages Freehand's Python environment..."
    powershell -NoProfile -ExecutionPolicy ByPass -Command "irm https://astral.sh/uv/install.ps1 | iex"
    $env:Path = "$env:USERPROFILE\.local\bin;$env:LOCALAPPDATA\Microsoft\WinGet\Links;$env:Path"
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    throw "uv is not on PATH. Open a new terminal, or install it from https://docs.astral.sh/uv/getting-started/installation/"
}

# uv must replace freehand.exe, and Windows cannot replace a running image: say that plainly before uv fails halfway.
$toolBinLines = & uv tool dir --bin 2>$null
$toolBin = if ($LASTEXITCODE -eq 0 -and $toolBinLines) { @($toolBinLines)[0].Trim() } else { $null }
if ($toolBin) {
    $toolExe = Join-Path $toolBin "freehand.exe"
    $running = @(Get-Process -Name freehand -ErrorAction SilentlyContinue | Where-Object {
        $_.Path -and $_.Path.Equals($toolExe, [System.StringComparison]::OrdinalIgnoreCase) })
    if ($running.Count -gt 0) {
        Write-Host "Freehand is running from $toolBin (PID $($running[0].Id))." -ForegroundColor Yellow
        Write-Host "Quit Freehand, close its integrated terminals, and stop its background service, then run this installer again."
        exit 1
    }
}

Write-Host "Installing Freehand (Python 3.12) from $InstallSpec ..."
& uv tool install --upgrade --reinstall-package freehand-ai --python 3.12 $InstallSpec
if ($LASTEXITCODE -ne 0) { throw "uv tool install failed with exit code $LASTEXITCODE" }

$binLines = & uv tool dir --bin 2>$null
$binDir = if ($LASTEXITCODE -eq 0 -and $binLines) { @($binLines)[0].Trim() } else { $null }
if (-not $binDir) { throw "uv could not report the directory for installed tools." }
$freehand = Join-Path $binDir "freehand.exe"
if (-not (Test-Path -LiteralPath $freehand -PathType Leaf)) { throw "Freehand was not found at $freehand." }
& $freehand --version
if ($LASTEXITCODE -ne 0) { throw "Freehand failed to start from $freehand (exit code $LASTEXITCODE)." }

$pathDirs = $env:Path -split ';' | ForEach-Object { $_.Trim().Trim('"').TrimEnd('\', '/') }
if ($pathDirs -notcontains $binDir.TrimEnd('\', '/')) {
    $env:Path = "$binDir;$env:Path"
    Write-Host "Added $binDir to this window's PATH."
    try {
        & uv tool update-shell | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "uv tool update-shell failed." }
    } catch {
        Write-Warning "Add $binDir to your user PATH for new terminals. $_"
    }
}

Write-Host ""
Write-Host "Freehand is installed. Next:" -ForegroundColor Green
Write-Host "  freehand login      # Continue with ChatGPT (or an API key: freehand login openai | anthropic)"
Write-Host "  cd your\project"
Write-Host "  freehand"
Write-Host ""
Write-Host "Check the installation any time with: freehand doctor"
