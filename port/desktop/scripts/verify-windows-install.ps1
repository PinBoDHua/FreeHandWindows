param(
    [Parameter(Mandatory)][ValidateSet('x64', 'arm64')][string]$Architecture,
    [Parameter(Mandatory)][string]$Version,
    [string]$DistDirectory = 'dist',
    [string]$BaselineInstaller,
    [switch]$RequireSignature
)

$ErrorActionPreference = 'Stop'
$desktop = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$dist = if ([IO.Path]::IsPathRooted($DistDirectory)) { $DistDirectory } else { Join-Path $desktop $DistDirectory }
$installer = Join-Path $dist "Freehand-$Version-$Architecture.exe"
$portable = Join-Path $dist "Freehand-$Version-$Architecture-portable.exe"
$root = Join-Path ([IO.Path]::GetTempPath()) ('freehand-acceptance-' + [guid]::NewGuid().ToString('N'))
$target = Join-Path $root 'installed'
$uninstaller = Join-Path $target 'Uninstall Freehand.exe'
$previousHome = $env:FREEHAND_HOME
$cliRelative = 'resources/freehand/freehand.exe'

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

function Invoke-ServiceRequest([uri]$Address, [string]$Route, [hashtable]$Body) {
    $origin = $Address.GetLeftPart([UriPartial]::Authority)
    $match = [regex]::Match($Address.Query, '(?:^\?|&)token=([A-Za-z0-9_-]+)')
    if ($Address.Scheme -ne 'http' -or $Address.Host -ne '127.0.0.1' -or -not $match.Success) {
        throw 'Expected an authenticated local service'
    }
    $parameters = @{
        Uri = $origin + $Route
        Headers = @{ Authorization = 'Bearer ' + $match.Groups[1].Value; Origin = $origin }
        TimeoutSec = 10
    }
    if ($null -ne $Body) {
        $parameters.Method = 'Post'
        $parameters.ContentType = 'application/json'
        $parameters.Body = $Body | ConvertTo-Json -Depth 8 -Compress
    }
    Invoke-RestMethod @parameters
}

function Test-SavedData([string]$Cli, [string]$Session) {
    $result = & $Cli web --background
    if ($LASTEXITCODE -ne 0) { throw 'Installed CLI could not start its background service' }
    try { $address = [uri](($result | ConvertFrom-Json).url) }
    catch { throw 'Installed CLI returned an invalid service address' }
    $health = Invoke-ServiceRequest $address '/api/workbench/health'
    try {
        $title = 'Windows upgrade acceptance conversation'
        $draft = 'Unsent draft from the preceding installation'
        if (-not $Session) {
            $created = Invoke-ServiceRequest $address '/api/sessions' @{ project = $null }
            $Session = $created.id
            if (-not $Session) { throw 'Could not create the upgrade fixture conversation' }
            $null = Invoke-ServiceRequest $address "/api/sessions/$Session/title" @{ title = $title }
            $drafts = @{ $Session = $draft }
            $patch = @{ changes = @{ 'freehand.drafts' = $drafts } }
            $null = Invoke-ServiceRequest $address '/api/workbench/state' $patch
        } else {
            $record = Invoke-ServiceRequest $address "/api/sessions/$Session"
            $state = Invoke-ServiceRequest $address '/api/workbench/state'
            $drafts = $state.'freehand.drafts' | ConvertFrom-Json
            if ($record.state.title -ne $title -or $drafts.$Session -ne $draft) {
                throw 'The installation did not preserve the saved conversation and draft'
            }
        }
        return $Session
    } finally {
        $null = Invoke-ServiceRequest $address '/api/shutdown' @{}
        $running = Get-Process -Id $health.pid -ErrorAction SilentlyContinue
        if ($running -and -not $running.WaitForExit(10000)) { throw 'Acceptance service did not stop' }
    }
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
    $env:FREEHAND_HOME = Join-Path $root 'state'
    $old = if ($BaselineInstaller) { (Resolve-Path -LiteralPath $BaselineInstaller).Path } else { $installer }
    Invoke-Package $old "/S /D=$target"
    npm run smoke -- (Join-Path $target 'Freehand.exe')
    if ($LASTEXITCODE -ne 0) { throw 'Initial installed app did not start' }
    $saved = Test-SavedData (Join-Path $target $cliRelative)
    Invoke-Package $installer "/S /D=$target"
    $app = Join-Path $target 'Freehand.exe'
    $cli = Join-Path $target 'resources\freehand\freehand.exe'
    if ($RequireSignature -and ((Get-TrustedSigner $app) -ne $publisher -or
        (Get-TrustedSigner $cli) -ne $publisher)) { throw 'An installed executable has the wrong signing identity' }
    $actual = & $cli --version
    if ($LASTEXITCODE -ne 0 -or $actual -ne "freehand $Version") { throw "Unexpected installed CLI version: $actual" }
    npm run smoke -- $app
    if ($LASTEXITCODE -ne 0) { throw 'Reinstalled desktop app did not start' }
    $null = Test-SavedData $cli $saved
    Write-Host 'Saved conversation and draft verified after installation.'
    Invoke-Package $uninstaller '/S'
    # NSIS runs the uninstaller from a temporary copy after the initial process exits.
    $deadline = [DateTime]::UtcNow.AddSeconds(15)
    while ((Test-Path -LiteralPath $app) -and [DateTime]::UtcNow -lt $deadline) {
        Start-Sleep -Milliseconds 100
    }
    if (Test-Path -LiteralPath $app) { throw 'Uninstall left the desktop executable in place' }
    npm run smoke -- $portable
    if ($LASTEXITCODE -ne 0) { throw 'Portable app did not start' }
} finally {
    $env:FREEHAND_HOME = $previousHome
    try {
        if (Test-Path -LiteralPath $uninstaller) { Invoke-Package $uninstaller '/S' }
    } finally {
        Pop-Location
    }
}
