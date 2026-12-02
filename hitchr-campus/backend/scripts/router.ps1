<#
.SYNOPSIS
  Start, stop or check the local GraphHopper routing server (Hitchr routing anywhere in Delhi NCR + Dehradun).

.DESCRIPTION
  The graph is built once by scripts\setup_router.ps1 into ~/.hitchr-dev/router. This script runs
  GraphHopper in a hidden window on http://127.0.0.1:8989 (this machine only), logs to
  ~/.hitchr-dev/router/graphhopper.out.log / .err.log (the previous run's kept as *.prev.log) and remembers
  its process in graphhopper.pid, so -Action stop works from any window.
  scripts\field_test.ps1 calls this itself; use it directly for development:
    $env:HITCHR_ROUTER = "hybrid"   # then start the API: the engine routes anywhere in the region

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\router.ps1 -Action start
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\router.ps1 -Action stop
#>
param(
    [ValidateSet("start", "stop", "status")]
    [string]$Action = "status",
    [string]$RouterHome = (Join-Path $env:USERPROFILE ".hitchr-dev\router"),
    [string]$Heap = "1200m",  # JVM heap while serving (measured: see docs/ROUTING_ANYWHERE.md)
    [int]$Port = 8989,
    [int]$WaitSeconds = 180
)

$ErrorActionPreference = "Stop"
$Jar = Join-Path $RouterHome "download\graphhopper-web-11.1.jar"
$Config = Join-Path $RouterHome "config.yml"
$Graph = Join-Path $RouterHome "graph-cache"
$PidFile = Join-Path $RouterHome "graphhopper.pid"
$OutLog = Join-Path $RouterHome "graphhopper.out.log"
$ErrLog = Join-Path $RouterHome "graphhopper.err.log"
$HealthUrl = "http://127.0.0.1:$Port/health"

function Find-Java {
    $cands = @()
    if ($env:HITCHR_JAVA) { $cands += $env:HITCHR_JAVA }
    if ($env:JAVA_HOME) { $cands += (Join-Path $env:JAVA_HOME "bin\java.exe") }
    $dev = Join-Path $env:USERPROFILE "dev"
    if (Test-Path $dev) {
        $cands += Get-ChildItem -Path $dev -Directory -Filter "jdk-17*" -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending | ForEach-Object { Join-Path $_.FullName "bin\java.exe" }
    }
    $onPath = Get-Command java.exe -ErrorAction SilentlyContinue
    if ($onPath) { $cands += $onPath.Source }
    foreach ($c in $cands) { if ($c -and (Test-Path $c)) { return $c } }
    throw "Java 17+ not found. Set HITCHR_JAVA to java.exe (e.g. C:\Users\<you>\dev\jdk-17...\bin\java.exe)."
}

function Test-Health {
    try { return (Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 $HealthUrl).StatusCode -eq 200 } catch { return $false }
}

function Get-RouterProcess {
    # The process in the pid file, if it is still that java process (pids get reused).
    if (-not (Test-Path $PidFile)) { return $null }
    $parts = (Get-Content -Path $PidFile -TotalCount 1) -split "\|"
    try { $p = Get-Process -Id ([int]$parts[0]) -ErrorAction Stop } catch { return $null }
    if ($p.ProcessName -notlike "java*") { return $null }
    if ($parts.Count -gt 1 -and $p.StartTime.ToString("o") -ne $parts[1]) { return $null }
    return $p
}

if ($Action -eq "status") {
    $p = Get-RouterProcess
    if (Test-Health) { Write-Host "GraphHopper is up on $HealthUrl" } else { Write-Host "GraphHopper is not answering on $HealthUrl" }
    if ($p) { Write-Host ("  pid {0}, {1:N0} MB in memory" -f $p.Id, ($p.WorkingSet64 / 1MB)) }
    exit 0
}

if ($Action -eq "stop") {
    $p = Get-RouterProcess
    if ($p) {
        Stop-Process -Id $p.Id -Force
        Write-Host "Stopped GraphHopper (pid $($p.Id))."
    } else {
        Write-Host "GraphHopper was not running (started by this script)."
    }
    if (Test-Path $PidFile) { Remove-Item -Force $PidFile }
    exit 0
}

# ---------------------------------------------------------------- start
if (Test-Health) { Write-Host "GraphHopper is already up on $HealthUrl."; exit 0 }
foreach ($f in $Jar, $Config) {
    if (-not (Test-Path $f)) { throw "Missing $f. Run scripts\setup_router.ps1 first." }
}
if (-not (Test-Path (Join-Path $Graph "properties"))) { throw "No GraphHopper graph in $Graph. Run scripts\setup_router.ps1 first." }
$old = Get-RouterProcess
if ($old) { Write-Host "Stopping a GraphHopper that is not answering (pid $($old.Id)) ..."; Stop-Process -Id $old.Id -Force }

$java = Find-Java
foreach ($log in $OutLog, $ErrLog) {
    if (Test-Path $log) { Move-Item -Force $log ($log -replace '\.log$', '.prev.log') }
}
Write-Host "Starting GraphHopper on $HealthUrl (heap $Heap) ..."
$p = Start-Process -FilePath $java -PassThru -WindowStyle Hidden -WorkingDirectory $RouterHome `
    -RedirectStandardOutput $OutLog -RedirectStandardError $ErrLog -ArgumentList @(
    "-Xmx$Heap", "-XX:+UseParallelGC", "-Dfile.encoding=UTF-8", "-jar", "`"$Jar`"", "server", "`"$Config`"")
[void]$p.Handle
Set-Content -Path $PidFile -Value ("{0}|{1}" -f $p.Id, $p.StartTime.ToString("o")) -Encoding ascii
$deadline = (Get-Date).AddSeconds($WaitSeconds)
while ((Get-Date) -lt $deadline) {
    if ($p.HasExited) {
        if (Test-Path $OutLog) { Get-Content -Path $OutLog -Tail 20 | ForEach-Object { Write-Host "  $_" } }
        throw "GraphHopper exited (code $($p.ExitCode)). Logs: $OutLog"
    }
    if (Test-Health) {
        $p.Refresh()
        Write-Host ("GraphHopper up (pid {0}, {1:N0} MB)." -f $p.Id, ($p.WorkingSet64 / 1MB))
        exit 0
    }
    Start-Sleep -Milliseconds 500
}
throw "GraphHopper did not answer within $WaitSeconds s. Logs: $OutLog"
