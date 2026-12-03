<#
.SYNOPSIS
  Run the Hitchr backend for a two-phone field test and expose it over HTTPS (Cloudflare quick tunnel).

.DESCRIPTION
  1. Starts MongoDB on 127.0.0.1:27018 if nothing is listening there.
  2. Starts the local GraphHopper router (scripts\router.ps1) and selects routing anywhere in Delhi NCR and
     Dehradun (HITCHR_ROUTER=hybrid). Without the road data (scripts\setup_router.ps1 not run) it warns and
     serves only the curated networks (UPES, Gurugram Sector 43). -NoRouter skips this step.
  3. Starts the API (uvicorn) on 127.0.0.1:<Port> with dev OTP, the field client (/field) and the access key.
  4. If cloudflared.exe is present, opens a public https URL. Open <url>/field on both phones in Chrome.
  Ctrl+C stops everything this script started (GraphHopper too, unless it was already running).

  The API writes its output to ~/.hitchr-dev/api-field.out.log and api-field.err.log (the previous run's are kept as *.prev.log),
  not to this console: Windows pauses any process writing to a console while text is selected in it (QuickEdit),
  which froze the API for minutes in a field test. QuickEdit is also switched off for this window while the
  script runs, and the PC is kept awake (closing the lid can still put it to sleep).

  Process environment variables override backend/.env (python-dotenv runs with override=False).
  Because the tunnel is public, the legacy (unauthenticated) and dev endpoints and Firebase login are switched
  off, logins last 2 days, and a random JWT secret kept outside the repo (~/.hitchr-dev/field_jwt_secret.txt)
  is used instead of the public dev one.

  The access key lets its holder sign in as any phone number; share it only with the testers.
  Without -AccessKey a random key is generated and printed. -RotateSecret replaces the JWT secret, which signs
  out every existing session (use it if a phone or the key reached the wrong person).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\field_test.ps1
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\field_test.ps1 -AccessKey "pick-a-long-key" -RotateSecret
#>
param(
    [string]$AccessKey = "",
    [int]$Port = 8001,
    [string]$DbName = "hitchr_field",
    [switch]$RotateSecret,  # new JWT secret: every existing login stops working
    [switch]$NoTunnel,     # local dry run: no public URL
    [switch]$NoRouter      # curated networks only (UPES, Gurugram Sector 43): no GraphHopper, no road tiles
)

$ErrorActionPreference = "Stop"
$Backend = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Backend ".venv\Scripts\python.exe"
$DevHome = Join-Path $env:USERPROFILE ".hitchr-dev"
$Mongod = Join-Path $DevHome "mongodb-win32-x86_64-windows-7.0.14\bin\mongod.exe"
$MongoData = Join-Path $DevHome "data"
$Cloudflared = Join-Path $DevHome "cloudflared.exe"
$ApiOutLog = Join-Path $DevHome "api-field.out.log"  # uvicorn access log (stdout)
$ApiErrLog = Join-Path $DevHome "api-field.err.log"  # uvicorn startup messages and errors (stderr)
$MongoPort = 27018
$RouterScript = Join-Path $PSScriptRoot "router.ps1"
$RouterHome = Join-Path $DevHome "router"
$RouterTiles = Join-Path $RouterHome "tiles\tiles.sqlite"
$RouterPort = 8989
# Console mode flags (SetConsoleMode on the input handle): QuickEdit lets a mouse selection pause the console.
$StdInputHandle = -10
$EnableQuickEditMode = 0x40
$EnableExtendedFlags = 0x80
# SetThreadExecutionState flags (decimal: 0x80000000 does not fit an int in PowerShell 5.1).
$EsContinuous = [uint32]2147483648
$EsSystemRequired = [uint32]1

Add-Type -Namespace HitchrField -Name Win32 -MemberDefinition @"
[DllImport("kernel32.dll", SetLastError = true)] public static extern IntPtr GetStdHandle(int nStdHandle);
[DllImport("kernel32.dll", SetLastError = true)] public static extern bool GetConsoleMode(IntPtr h, out uint mode);
[DllImport("kernel32.dll", SetLastError = true)] public static extern bool SetConsoleMode(IntPtr h, uint mode);
[DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint esFlags);
"@

function Test-Port([int]$p) {
    $c = New-Object System.Net.Sockets.TcpClient
    try {
        $ar = $c.BeginConnect("127.0.0.1", $p, $null, $null)
        if ($ar.AsyncWaitHandle.WaitOne(500)) { $c.EndConnect($ar); return $true }
        return $false
    } catch { return $false } finally { $c.Close() }
}

function Wait-Until([scriptblock]$cond, [int]$seconds, [string]$what) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        if (& $cond) { return }
        Start-Sleep -Milliseconds 500
    }
    throw "Timed out after $seconds s waiting for $what"
}

function Write-LogTail([string]$path, [int]$lines = 30) {
    if (-not (Test-Path $path)) { Write-Warning "No log at $path"; return }
    Write-Host "---- last $lines lines of $path ----" -ForegroundColor Yellow
    Get-Content -Path $path -Tail $lines | ForEach-Object { Write-Host "  $_" }
    Write-Host "----"
}

function New-RandomText([int]$length, [string]$alphabet) {
    # Rejection sampling over crypto-random bytes (no modulo bias).
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $limit = 256 - (256 % $alphabet.Length)
    $buf = New-Object byte[] 1
    $out = New-Object System.Text.StringBuilder
    while ($out.Length -lt $length) {
        $rng.GetBytes($buf)
        if ($buf[0] -lt $limit) { [void]$out.Append($alphabet[$buf[0] % $alphabet.Length]) }
    }
    return $out.ToString()
}

$MinKeyLength = 12
$AccessKey = $AccessKey.Trim()
$generatedKey = $false
if (-not $AccessKey) {
    # Lowercase letters and digits without look-alikes (no i, l, o, 0, 1): easy to type on a phone.
    $AccessKey = New-RandomText 16 "abcdefghjkmnpqrstuvwxyz23456789"
    $generatedKey = $true
} elseif ($AccessKey.Length -lt $MinKeyLength) {
    throw "The access key must be at least $MinKeyLength characters (it lets its holder sign in as any phone number). Leave out -AccessKey to get a random one."
}
if (-not (Test-Path $Python)) { throw "Python venv not found at $Python (see backend/README.md Setup)" }
if (Test-Port $Port) { throw "Port $Port is already in use. Stop the other server or pass -Port 8002." }

$started = @()
$cf = $null
$publicUrl = $null
$envNames = "ENV", "OTP_PROVIDER", "ENABLE_FIELD_CLIENT", "FIELD_ACCESS_KEY", "MONGO_URL", "DB_NAME",
            "ENABLE_DEV_ENDPOINTS", "ENABLE_LEGACY_API", "JWT_SECRET", "JWT_TTL_DAYS", "FIREBASE_PROJECT_ID",
            "PYTHONUNBUFFERED", "HITCHR_ROUTER", "GRAPHHOPPER_URL"
$routerStarted = $false
$savedEnv = @{}
foreach ($n in $envNames) { $savedEnv[$n] = [Environment]::GetEnvironmentVariable($n, "Process") }
$consoleIn = [IntPtr]::Zero
$savedConsoleMode = $null

try {
    # ---------------------------------------------------------------- console and power
    # QuickEdit off: a click in this window must not pause anything. Restored in finally.
    try {
        $consoleIn = [HitchrField.Win32]::GetStdHandle($StdInputHandle)
        $mode = [uint32]0
        if (-not [HitchrField.Win32]::GetConsoleMode($consoleIn, [ref]$mode)) { throw "no console input (GetConsoleMode failed)" }
        $newMode = ($mode -band (-bnot $EnableQuickEditMode)) -bor $EnableExtendedFlags
        if (-not [HitchrField.Win32]::SetConsoleMode($consoleIn, [uint32]$newMode)) { throw "SetConsoleMode failed" }
        $savedConsoleMode = $mode
    } catch { Write-Warning "Could not turn QuickEdit off ($_). Don't select text in this window while testing." }
    # Keep the PC awake while this thread (the wait loop below) runs. Reset in finally.
    if ([HitchrField.Win32]::SetThreadExecutionState($EsContinuous -bor $EsSystemRequired) -eq 0) {
        Write-Warning "Could not keep the PC awake: set sleep to Never in Windows power settings."
    }

    # ---------------------------------------------------------------- MongoDB
    if (Test-Port $MongoPort) {
        Write-Host "MongoDB already listening on $MongoPort."
    } else {
        if (-not (Test-Path $Mongod)) { throw "mongod not found at $Mongod" }
        New-Item -ItemType Directory -Force $MongoData | Out-Null
        Write-Host "Starting MongoDB on $MongoPort ..."
        $mongoLog = Join-Path $DevHome "mongod-field.log"
        $p = Start-Process -FilePath $Mongod -PassThru -WindowStyle Hidden -ArgumentList @(
            "--dbpath", "`"$MongoData`"", "--port", "$MongoPort", "--bind_ip", "127.0.0.1", "--logpath", "`"$mongoLog`"")
        $started += $p
        Wait-Until { Test-Port $MongoPort } 30 "MongoDB"
        Write-Host "MongoDB up (pid $($p.Id))."
    }

    # ---------------------------------------------------------------- router (anywhere in NCR + Dehradun)
    $env:HITCHR_ROUTER = "corridor"
    if ($NoRouter) {
        Write-Host "-NoRouter: curated networks only (UPES, Gurugram Sector 43)."
    } elseif (-not (Test-Path $RouterTiles)) {
        Write-Warning "No road data at $RouterHome (run scripts\setup_router.ps1): only the curated networks (UPES, Gurugram Sector 43) work."
    } else {
        $env:HITCHR_ROUTER = "hybrid"
        $env:GRAPHHOPPER_URL = "http://127.0.0.1:$RouterPort"
        # Set before starting: if router.ps1 launches java and then fails (health timeout), finally still stops it.
        $routerStarted = -not (Test-Port $RouterPort)
        try {
            & $RouterScript -Action start -RouterHome $RouterHome -Port $RouterPort
        } catch {
            # Hybrid still works without GraphHopper: Python routing on the road tiles (slower).
            Write-Warning "GraphHopper did not start ($_). Routing on the road tiles only (slower). Logs: $RouterHome\graphhopper.out.log"
        }
    }

    # ---------------------------------------------------------------- API
    $secretFile = Join-Path $DevHome "field_jwt_secret.txt"
    if ($RotateSecret -or -not (Test-Path $secretFile)) {
        if ($RotateSecret) { Write-Host "Rotating the JWT secret: every existing login is signed out." }
        New-Item -ItemType Directory -Force $DevHome | Out-Null
        $bytes = New-Object byte[] 48
        [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
        [IO.File]::WriteAllText($secretFile, [Convert]::ToBase64String($bytes))
    }
    $env:JWT_SECRET = ([IO.File]::ReadAllText($secretFile)).Trim()
    $env:JWT_TTL_DAYS = "2"
    # Firebase login would bypass the access key (backend/.env may set FIREBASE_PROJECT_ID). The API also
    # refuses /auth/firebase while FIELD_ACCESS_KEY is set. A single space, not "": in Windows PowerShell
    # assigning "" deletes the variable and python-dotenv would then load the .env value; config strips it.
    $env:FIREBASE_PROJECT_ID = " "
    $env:ENV = "dev"
    $env:OTP_PROVIDER = "dev"
    $env:ENABLE_FIELD_CLIENT = "1"
    $env:FIELD_ACCESS_KEY = $AccessKey
    $env:MONGO_URL = "mongodb://127.0.0.1:$MongoPort"
    $env:DB_NAME = $DbName
    $env:ENABLE_DEV_ENDPOINTS = "0"
    $env:ENABLE_LEGACY_API = "0"

    $env:PYTHONUNBUFFERED = "1"  # log lines reach the files at once

    Write-Host "Starting the API on http://127.0.0.1:$Port (database $DbName) ..."
    # Output goes to files, never to this console (a console selection would pause the API).
    # -NoNewWindow keeps it attached to this console, so closing the window also stops it.
    New-Item -ItemType Directory -Force $DevHome | Out-Null
    # Keep the previous run's logs: after a freeze or crash the first move is usually to restart.
    foreach ($log in $ApiOutLog, $ApiErrLog) {
        if (Test-Path $log) { Move-Item -Force $log ($log -replace '\.log$', '.prev.log') }
    }
    $api = Start-Process -FilePath $Python -PassThru -NoNewWindow -WorkingDirectory $Backend `
        -RedirectStandardOutput $ApiOutLog -RedirectStandardError $ApiErrLog -ArgumentList @(
        "-m", "uvicorn", "server:app", "--host", "127.0.0.1", "--port", "$Port")
    [void]$api.Handle  # keep the handle so ExitCode is still readable after the process exits
    $started += $api
    try {
        Wait-Until {
            if ($api.HasExited) { throw "The API exited (code $($api.ExitCode))." }
            try { (Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 "http://127.0.0.1:$Port/api/health").StatusCode -eq 200 } catch { $false }
        } 60 "the API"
    } catch {
        Write-LogTail $ApiErrLog
        throw
    }
    $field = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "http://127.0.0.1:$Port/field"
    if ($field.StatusCode -ne 200) { throw "/field is not being served" }
    Write-Host "API up. Local test page: http://127.0.0.1:$Port/field"

    # ---------------------------------------------------------------- tunnel
    if ($NoTunnel) {
        Write-Host "-NoTunnel: skipping the public URL."
    } elseif (Test-Path $Cloudflared) {
        $cfLog = Join-Path $DevHome "cloudflared-field.log"
        if (Test-Path $cfLog) { Remove-Item $cfLog -Force }
        Write-Host "Opening the HTTPS tunnel ..."
        $cf = Start-Process -FilePath $Cloudflared -PassThru -WindowStyle Hidden -RedirectStandardError $cfLog `
            -ArgumentList @("tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:$Port")
        $started += $cf
        try {
            Wait-Until {
                if ($cf.HasExited) { throw "cloudflared exited (code $($cf.ExitCode)). Log: $cfLog" }
                if (Test-Path $cfLog) {
                    $m = Select-String -Path $cfLog -Pattern "https://[a-z0-9-]+\.trycloudflare\.com" -AllMatches |
                        Select-Object -First 1
                    if ($m) { $script:publicUrl = $m.Matches[0].Value; return $true }
                }
                $false
            } 45 "the tunnel URL"
        } catch { Write-Warning "$_" }
        $publicUrl = $script:publicUrl
    } else {
        Write-Warning "cloudflared.exe not found at $Cloudflared - no public URL. Phones need HTTPS for GPS."
    }

    Write-Host ""
    Write-Host "==============================================================="
    if ($publicUrl) {
        Write-Host "  Open this on BOTH phones in Chrome:"
        Write-Host ""
        Write-Host "      $publicUrl/field" -ForegroundColor Green
        Write-Host ""
        Write-Host "  (The URL changes every time this script starts.)"
    } else {
        Write-Host "  No public URL. Local page: http://127.0.0.1:$Port/field"
    }
    Write-Host ""
    if ($generatedKey) {
        Write-Host "  Access key (generated):  $AccessKey" -ForegroundColor Yellow
    } else {
        Write-Host "  Access key: the one you passed with -AccessKey"
    }
    Write-Host "  It lets its holder sign in as any phone number; share it only with the testers."
    Write-Host "  Logins last 2 days. To sign everyone out: restart with -RotateSecret."
    Write-Host "  Runbook: hitchr-campus/docs/field_tests/RUNBOOK.md"

    # This window can't be selected (QuickEdit is off so a click can't freeze the API), so hand the link
    # over another way: clipboard + a Notepad window you can copy from.
    $pageUrl = if ($publicUrl) { "$publicUrl/field" } else { "http://127.0.0.1:$Port/field" }
    $keyLine = if ($generatedKey) { $AccessKey } else { "(the one you passed with -AccessKey)" }
    $linkFile = Join-Path $DevHome "field-link.txt"
    @(
        "Hitchr field test - started $(Get-Date -Format 'yyyy-MM-dd HH:mm')",
        "",
        "Link (open on BOTH phones in Chrome):",
        $pageUrl,
        "",
        "Access key:",
        $keyLine,
        "",
        "The link changes every time field_test.ps1 starts. Share the key only with testers."
    ) | Set-Content -Path $linkFile -Encoding UTF8
    try { Set-Clipboard -Value $pageUrl; Write-Host "  Link copied to the clipboard." -ForegroundColor Green } catch { }
    try { Start-Process notepad.exe -ArgumentList "`"$linkFile`"" } catch { }
    Write-Host "  Link and key also opened in Notepad (saved at $linkFile) - copy from there."
    if ($env:HITCHR_ROUTER -eq "hybrid") {
        $how = if (Test-Port $RouterPort) { "GraphHopper" } else { "road tiles only, slower: GraphHopper is down" }
        Write-Host "  Routing: anywhere in Delhi NCR + Dehradun ($how)"
    } else {
        Write-Host "  Routing: curated networks only (UPES, Gurugram Sector 43)"
    }
    Write-Host "  API logs: $ApiErrLog"
    Write-Host "            $ApiOutLog (requests)"
    Write-Host "  The PC stays awake while this runs. Keep the lid open and the charger in."
    Write-Host "  Press Ctrl+C to stop everything."
    Write-Host "==============================================================="

    while ($true) {
        Start-Sleep -Seconds 2
        if ($api.HasExited) { Write-Warning "The API stopped (code $($api.ExitCode))."; Write-LogTail $ApiErrLog; break }
        if ($cf -and $cf.HasExited) { Write-Warning "The tunnel stopped. Restart this script for a new URL."; break }
    }
} finally {
    Write-Host "Stopping ..."
    [array]::Reverse($started)
    foreach ($p in $started) {
        try { if (-not $p.HasExited) { Stop-Process -Id $p.Id -Force -ErrorAction Stop; Write-Host "  stopped pid $($p.Id)" } } catch {}
    }
    if ($routerStarted) {
        try { & $RouterScript -Action stop -RouterHome $RouterHome } catch { Write-Warning "Could not stop GraphHopper: $_" }
    }
    foreach ($n in $envNames) { [Environment]::SetEnvironmentVariable($n, $savedEnv[$n], "Process") }
    [void][HitchrField.Win32]::SetThreadExecutionState($EsContinuous)
    if ($null -ne $savedConsoleMode) { [void][HitchrField.Win32]::SetConsoleMode($consoleIn, [uint32]$savedConsoleMode) }
}
