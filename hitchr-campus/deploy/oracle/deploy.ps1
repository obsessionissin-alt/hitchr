<#
.SYNOPSIS
  Put Hitchr on (or update) the Oracle Cloud free server, from this laptop. One command.

.DESCRIPTION
  1. Uploads the road data built on this laptop (region.osm.pbf 25 MB + tiles.sqlite 34 MB from
     ~/.hitchr-dev/router) and the Mappls keys from backend/.env (only the three MAPPLS_* lines, never shown).
  2. Runs server_setup.sh on the server over SSH: packages, MongoDB, code from GitHub (branch main),
     routing graph, services, HTTPS, firewall, backups. Safe to run again: it updates in place.
  3. Puts the link in the clipboard and opens the link + access key in Notepad
     (also saved to ~/.hitchr-dev/server-link.txt).

  The server runs the code on GitHub main, so push your changes first. Step-by-step guide: ORACLE_SETUP.md.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File hitchr-campus\deploy\oracle\deploy.ps1 -Ip 140.238.1.2
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File hitchr-campus\deploy\oracle\deploy.ps1 -Ip 140.238.1.2 -SkipData
#>
param(
    [Parameter(Mandatory = $true)][string]$Ip,
    [string]$KeyFile = (Join-Path $env:USERPROFILE ".ssh\hitchr_oracle"),
    [string]$User = "ubuntu",
    [switch]$SkipData,  # road data already on the server and unchanged: code/settings update only
    [switch]$Rotate     # new access key + JWT secret: every phone is signed out
)

$ErrorActionPreference = "Stop"
$Backend = Join-Path (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)) "backend"
$DevHome = Join-Path $env:USERPROFILE ".hitchr-dev"
$RouterHome = Join-Path $DevHome "router"
$Region = Join-Path $RouterHome "region.osm.pbf"
$Tiles = Join-Path $RouterHome "tiles\tiles.sqlite"
$DotEnv = Join-Path $Backend ".env"
$Remote = "/tmp/hitchr-upload"
$Stage = Join-Path $env:TEMP ("hitchr-deploy-" + [guid]::NewGuid().ToString("N").Substring(0, 8))

if ($Ip -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { throw "-Ip must be the server's public IPv4 address, e.g. 140.238.1.2" }
foreach ($tool in "ssh", "scp") {
    if (-not (Get-Command "$tool.exe" -ErrorAction SilentlyContinue)) {
        throw "$tool.exe not found. Windows Settings > Apps > Optional features > add 'OpenSSH Client'."
    }
}
if (-not (Test-Path $KeyFile)) { throw "SSH key not found at $KeyFile (ORACLE_SETUP.md step 2 makes it)." }
if (-not $SkipData) {
    foreach ($f in $Region, $Tiles) {
        if (-not (Test-Path $f)) { throw "Road data missing: $f. Run backend\scripts\setup_router.ps1 on this laptop first." }
    }
}

$sshArgs = @("-i", $KeyFile, "-o", "StrictHostKeyChecking=accept-new", "-o", "ServerAliveInterval=30", "-o", "ConnectTimeout=20")
$target = "$User@$Ip"

function Invoke-Remote([string]$command) {
    & ssh.exe @sshArgs $target $command
    if ($LASTEXITCODE -ne 0) { throw "Server command failed (exit $LASTEXITCODE): $command" }
}
function Send-File([string]$local, [string]$remoteName) {
    & scp.exe @sshArgs -q $local "${target}:$Remote/$remoteName"
    if ($LASTEXITCODE -ne 0) { throw "Upload failed: $local" }
}

New-Item -ItemType Directory -Force $Stage | Out-Null
try {
    # The setup script must have Unix line endings, whatever git did on this laptop.
    $sh = [IO.File]::ReadAllText((Join-Path $PSScriptRoot "server_setup.sh")) -replace "`r`n", "`n"
    $shLocal = Join-Path $Stage "server_setup.sh"
    [IO.File]::WriteAllText($shLocal, $sh, (New-Object Text.UTF8Encoding $false))

    # Only the Mappls lines leave the laptop, in a temp file deleted below (and shredded on the server).
    $mapplsLocal = $null
    if (Test-Path $DotEnv) {
        $lines = Get-Content $DotEnv | Where-Object { $_ -match '^\s*MAPPLS_(REST_KEY|CLIENT_ID|CLIENT_SECRET)\s*=' } |
            ForEach-Object { ($_.Trim() -replace '^\s*(\w+)\s*=\s*', '$1=') }
        if ($lines) {
            $mapplsLocal = Join-Path $Stage "mappls.env"
            [IO.File]::WriteAllText($mapplsLocal, (($lines -join "`n") + "`n"), (New-Object Text.UTF8Encoding $false))
        }
    }
    if (-not $mapplsLocal) { Write-Warning "No MAPPLS_* keys in $DotEnv : place search will use OpenStreetMap places only." }

    Write-Host "Connecting to $target ..."
    Invoke-Remote "rm -rf $Remote && mkdir -p $Remote && chmod 700 $Remote"
    Write-Host "Uploading the setup script$(if ($mapplsLocal) { ' and Mappls keys' }) ..."
    Send-File $shLocal "server_setup.sh"
    if ($mapplsLocal) { Send-File $mapplsLocal "mappls.env" }
    if (-not $SkipData) {
        Write-Host "Uploading road data (about 60 MB) ..."
        Send-File $Region "region.osm.pbf"
        Send-File $Tiles "tiles.sqlite"
    }

    Write-Host "Setting up the server (first time 15-25 min; updates about 1 min) ..."
    $rot = if ($Rotate) { " --rotate" } else { "" }
    Invoke-Remote "sudo bash $Remote/server_setup.sh $Ip$rot"

    $key = (& ssh.exe @sshArgs $target "sudo sed -n 's/^FIELD_ACCESS_KEY=//p' /etc/hitchr/hitchr.env") | Select-Object -First 1
    $link = "https://$($Ip -replace '\.', '-').sslip.io/field"
    $linkFile = Join-Path $DevHome "server-link.txt"
    New-Item -ItemType Directory -Force $DevHome | Out-Null
    @(
        "Hitchr on the Oracle server - updated $(Get-Date -Format 'yyyy-MM-dd HH:mm')",
        "",
        "Link (always on, open on any phone in Chrome):",
        $link,
        "",
        "Access key:",
        $key,
        "",
        "Share the key only with testers. New key (signs everyone out): deploy.ps1 -Ip $Ip -SkipData -Rotate"
    ) | Set-Content -Path $linkFile -Encoding UTF8
    try { Set-Clipboard -Value $link } catch { }
    try { Start-Process notepad.exe -ArgumentList "`"$linkFile`"" } catch { }
    Write-Host ""
    Write-Host "Hitchr is live: $link   (copied to the clipboard; link + key opened in Notepad)" -ForegroundColor Green
} finally {
    Remove-Item -Recurse -Force $Stage -ErrorAction SilentlyContinue
}
