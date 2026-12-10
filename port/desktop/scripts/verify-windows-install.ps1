param(
    [Parameter(Mandatory)][ValidateSet('x64', 'arm64')][string]$Architecture,
    [Parameter(Mandatory)][string]$Version,
    [string]$DistDirectory = 'dist',
    [string]$BaselineInstaller,
    [switch]$RequireSignature
)

$ErrorActionPreference = 'Stop'
$desktop = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$dist = Join-Path $desktop $DistDirectory
$installer = Join-Path $dist "Freehand-$Version-$Architecture.exe"
$portable = Join-Path $dist "Freehand-$Version-$Architecture-portable.exe"
$root = Join-Path ([IO.Path]::GetTempPath()) ('freehand-acceptance-' + [guid]::NewGuid().ToString('N'))
$target = Join-Path $root 'installed'
$uninstaller = Join-Path $target 'Uninstall Freehand.exe'

function Invoke-Package([string]$Path, [string]$Arguments) {
    $process = Start-Process -FilePath $Path -ArgumentList $Arguments -WindowStyle Hidden -PassThru
    if (-not $process.WaitForExit(120000)) { throw "Timed out waiting for $Path" }
    if ($process.ExitCode -ne 0) { throw "Package returned exit code $($process.ExitCode): $Path" }
}

function Get-TrustedSigner([string]$Path) {
    $signature = Get-AuthenticodeSignature -LiteralPath $Path
    if ($signature.Status -ne 'Valid' -or -not $signature.TimeStamperCertificate) {
        throw "Authenticode signature or timestamp failed validation: $Path ($($signature.Status))"
    }
    return $signature.SignerCertificate.Subject
}

Push-Location -LiteralPath $desktop
try {
    if ($RequireSignature) {
        $publisher = Get-TrustedSigner $installer
        if ((Get-TrustedSigner $portable) -ne $publisher) { throw 'Portable signer differs from the NSIS signer' }
        if ($BaselineInstaller -and (Get-TrustedSigner $BaselineInstaller) -ne $publisher) {
            throw 'Baseline signer differs from the new release signer'
        }
    }
    New-Item -ItemType Directory -Path $root | Out-Null
    $old = if ($BaselineInstaller) { (Resolve-Path -LiteralPath $BaselineInstaller).Path } else { $installer }
    Invoke-Package $old "/S /D=$target"
    npm run smoke -- (Join-Path $target 'Freehand.exe')
    if ($LASTEXITCODE -ne 0) { throw 'Initial installed app did not start' }
    Invoke-Package $installer "/S /D=$target"
    $app = Join-Path $target 'Freehand.exe'
    $cli = Join-Path $target 'resources\freehand\freehand.exe'
    if ($RequireSignature -and ((Get-TrustedSigner $app) -ne $publisher -or
        (Get-TrustedSigner $cli) -ne $publisher)) { throw 'An installed executable has the wrong signing identity' }
    $actual = & $cli --version
    if ($LASTEXITCODE -ne 0 -or $actual -ne "freehand $Version") { throw "Unexpected installed CLI version: $actual" }
    npm run smoke -- $app
    if ($LASTEXITCODE -ne 0) { throw 'Reinstalled desktop app did not start' }
    Invoke-Package $uninstaller '/S'
    if (Test-Path -LiteralPath $app) { throw 'Uninstall left the desktop executable in place' }
    npm run smoke -- $portable
    if ($LASTEXITCODE -ne 0) { throw 'Portable app did not start' }
} finally {
    if (Test-Path -LiteralPath $uninstaller) { Invoke-Package $uninstaller '/S' }
    Pop-Location
}
