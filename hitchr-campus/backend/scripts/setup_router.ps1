<#
.SYNOPSIS
  Build Hitchr's road data for anywhere in Delhi NCR + Dehradun: the GraphHopper graph and the road tiles.

.DESCRIPTION
  Idempotent: each step is skipped while its inputs are unchanged (stamp files), so re-running is cheap.
  Everything lives in ~/.hitchr-dev/router (never in the repo):

    osm\northern-zone-latest.osm.pbf (+ .md5)   Geofabrik India extracts (Delhi + Haryana are in the northern
    osm\central-zone-latest.osm.pbf  (+ .md5)   zone, Noida/Ghaziabad (UP) and Dehradun in the central zone)
    download\graphhopper-web-11.1.jar           GraphHopper 11.1 server (github.com/graphhopper/graphhopper releases)
    region.osm.pbf     1. the service area cut out of both extracts (scripts\cut_region.py)
    config.yml         2. GraphHopper config + custom_models\ (from scripts\router\)
    graph-cache\       3. GraphHopper import: car, two_wheeler, foot with speed mode (CH)
    tiles\tiles.sqlite 4. road tiles for pickups, lanes and places (scripts\build_tiles.py)

  Then: scripts\router.ps1 -Action start|stop|status, or scripts\field_test.ps1 (starts and stops it itself).
  To refresh the map data: download newer extracts (with their .md5) into osm\ and run this again.
  Road data (c) OpenStreetMap contributors, ODbL 1.0.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\setup_router.ps1
#>
param(
    [string]$RouterHome = (Join-Path $env:USERPROFILE ".hitchr-dev\router"),
    [string]$ImportHeap = "2500m",  # JVM heap for the import (CH preparation is the peak)
    [int]$Port = 8989,
    [switch]$Force  # rebuild every step
)

$ErrorActionPreference = "Stop"
$Backend = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Backend ".venv\Scripts\python.exe"
$Templates = Join-Path $PSScriptRoot "router"
$OsmDir = Join-Path $RouterHome "osm"
$Jar = Join-Path $RouterHome "download\graphhopper-web-11.1.jar"
$JarSha256 = "8462f758d9ea49edaded557cec5c687a0a24f004ec371cd4daaeb0534824ea33"
$Extracts = "northern-zone-latest.osm.pbf", "central-zone-latest.osm.pbf"
$GeofabrikBase = "https://download.geofabrik.de/asia/india"
$Region = Join-Path $RouterHome "region.osm.pbf"
$Config = Join-Path $RouterHome "config.yml"
$Models = Join-Path $RouterHome "custom_models"
$Graph = Join-Path $RouterHome "graph-cache"
$Tiles = Join-Path $RouterHome "tiles\tiles.sqlite"

function Get-Sha([string[]]$paths) {
    # One hash over several files (order matters).
    $text = ($paths | ForEach-Object { (Get-FileHash -Algorithm SHA256 -Path $_).Hash }) -join ","
    $bytes = [Text.Encoding]::UTF8.GetBytes($text)
    return ([BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($bytes)) -replace "-", "")
}

function Test-Stamp([string]$stamp, [string]$value, [string]$output) {
    return (-not $Force) -and (Test-Path $output) -and (Test-Path $stamp) -and ((Get-Content $stamp -TotalCount 1) -eq $value)
}

function Invoke-Measured([string]$exe, [string[]]$arguments, [string]$log, [string]$what) {
    # Runs a step with its output in a log file; reports time and peak memory (working set, sampled).
    Write-Host "$what ... (log: $log)"
    $t0 = Get-Date
    $p = Start-Process -FilePath $exe -PassThru -NoNewWindow -WorkingDirectory $Backend `
        -RedirectStandardOutput $log -RedirectStandardError "$log.err" -ArgumentList $arguments
    [void]$p.Handle
    $peak = 0
    while (-not $p.HasExited) {
        # The venv's python.exe is a launcher that runs the real interpreter as a child: count children too.
        try {
            $ws = (Get-CimInstance Win32_Process -Filter "ProcessId=$($p.Id) OR ParentProcessId=$($p.Id)" |
                Measure-Object -Sum WorkingSetSize).Sum
            if ($ws -gt $peak) { $peak = $ws }
        } catch {}
        Start-Sleep -Milliseconds 1000
    }
    $mins = ((Get-Date) - $t0).TotalMinutes
    if ($p.ExitCode -ne 0) {
        Get-Content -Path $log, "$log.err" -Tail 25 -ErrorAction SilentlyContinue | ForEach-Object { Write-Host "  $_" }
        throw "$what failed (exit $($p.ExitCode)). Logs: $log, $log.err"
    }
    Write-Host ("  done in {0:N1} min, peak memory {1:N0} MB" -f $mins, ($peak / 1MB))
}

New-Item -ItemType Directory -Force $RouterHome, $OsmDir, $Models, (Split-Path $Tiles) | Out-Null
if (-not (Test-Path $Python)) { throw "Python venv not found at $Python (see backend/README.md Setup)" }
& $Python -I -c "import osmium" 2>$null
if ($LASTEXITCODE -ne 0) { throw "pyosmium missing: $Python -m pip install -r requirements.txt (or: uv pip install osmium)" }

# ---------------------------------------------------------------- 0. inputs
$missing = @()
foreach ($x in $Extracts) {
    $pbf = Join-Path $OsmDir $x
    if (-not (Test-Path $pbf) -or -not (Test-Path "$pbf.md5")) { $missing += "$GeofabrikBase/$x and $x.md5  ->  $OsmDir"; continue }
    $want = ((Get-Content "$pbf.md5" -TotalCount 1) -split "\s+")[0].ToLower()
    $have = (Get-FileHash -Algorithm MD5 -Path $pbf).Hash.ToLower()
    if ($want -ne $have) { $missing += "$GeofabrikBase/$x (checksum mismatch: download it again)  ->  $OsmDir" }
}
if (-not (Test-Path $Jar)) {
    $missing += "https://github.com/graphhopper/graphhopper/releases/download/11.1/graphhopper-web-11.1.jar  ->  $(Split-Path $Jar)"
} elseif ((Get-FileHash -Algorithm SHA256 -Path $Jar).Hash.ToLower() -ne $JarSha256) {
    $missing += "graphhopper-web-11.1.jar has an unexpected SHA-256: download it again  ->  $(Split-Path $Jar)"
}
if ($missing.Count -gt 0) {
    Write-Host "Download these first (the founder's step; nothing else is downloaded by this script):" -ForegroundColor Yellow
    $missing | ForEach-Object { Write-Host "  $_" }
    throw "Missing inputs"
}
$inputs = $Extracts | ForEach-Object { Join-Path $OsmDir $_ }

# ---------------------------------------------------------------- 1. region cut
$cutCode = "scripts\cut_region.py", "app\engine\regions.py" | ForEach-Object { Join-Path $Backend $_ }
$cutStamp = Get-Sha (@($inputs) + @($cutCode))
if (Test-Stamp "$Region.stamp" $cutStamp $Region) {
    Write-Host "1. Region cut: up to date ($Region)"
} else {
    Invoke-Measured $Python (@("-I", "`"$(Join-Path $Backend 'scripts\cut_region.py')`"", "`"$Region`"") + ($inputs | ForEach-Object { "`"$_`"" })) `
        (Join-Path $RouterHome "cut.log") "1. Cutting the service area out of the extracts"
    Set-Content -Path "$Region.stamp" -Value $cutStamp -Encoding ascii
}

# ---------------------------------------------------------------- 2. GraphHopper config
$homeFwd = $RouterHome -replace "\\", "/"
$cfg = (Get-Content -Raw (Join-Path $Templates "graphhopper-config.yml")) -replace "@HOME@", $homeFwd `
    -replace "@PORT@", "$Port" -replace "@ADMIN_PORT@", "$($Port + 1)"
[IO.File]::WriteAllText($Config, $cfg)
Get-ChildItem -Path $Templates -Filter "*.json" | ForEach-Object { Copy-Item -Force $_.FullName (Join-Path $Models $_.Name) }
Write-Host "2. GraphHopper config: $Config"

# ---------------------------------------------------------------- 3. GraphHopper import
$ghInputs = @($Region, $Jar, $Config) + @(Get-ChildItem -Path $Models -Filter "*.json" | Sort-Object Name | ForEach-Object { $_.FullName })
$ghStamp = Get-Sha $ghInputs
if (Test-Stamp "$Graph.stamp" $ghStamp (Join-Path $Graph "properties")) {
    Write-Host "3. GraphHopper graph: up to date ($Graph)"
} else {
    & (Join-Path $PSScriptRoot "router.ps1") -Action stop -RouterHome $RouterHome | Out-Null
    if (Test-Path $Graph) { Remove-Item -Recurse -Force $Graph }
    $java = & {
        # Same lookup as router.ps1.
        if ($env:HITCHR_JAVA -and (Test-Path $env:HITCHR_JAVA)) { return $env:HITCHR_JAVA }
        if ($env:JAVA_HOME -and (Test-Path (Join-Path $env:JAVA_HOME "bin\java.exe"))) { return (Join-Path $env:JAVA_HOME "bin\java.exe") }
        $jdk = Get-ChildItem -Path (Join-Path $env:USERPROFILE "dev") -Directory -Filter "jdk-17*" -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending | Select-Object -First 1
        if ($jdk) { return (Join-Path $jdk.FullName "bin\java.exe") }
        $c = Get-Command java.exe -ErrorAction SilentlyContinue
        if ($c) { return $c.Source }
        throw "Java 17+ not found. Set HITCHR_JAVA to java.exe."
    }
    Invoke-Measured $java @("-Xmx$ImportHeap", "-XX:+UseParallelGC", "-Dfile.encoding=UTF-8", "-jar", "`"$Jar`"", "import", "`"$Config`"") `
        (Join-Path $RouterHome "import.log") "3. GraphHopper import (car, two_wheeler, foot; about 10-30 min)"
    Set-Content -Path "$Graph.stamp" -Value $ghStamp -Encoding ascii
}

# ---------------------------------------------------------------- 4. road tiles
$tileCode = "scripts\build_tiles.py", "scripts\osm_rules.py", "scripts\build_area_network.py", "app\engine\tiles.py",
            "app\engine\regions.py", "app\engine\geo.py", "app\engine\routing.py" | ForEach-Object { Join-Path $Backend $_ }
$tileStamp = Get-Sha (@($Region) + @($tileCode))
if (Test-Stamp "$Tiles.stamp" $tileStamp $Tiles) {
    Write-Host "4. Road tiles: up to date ($Tiles)"
} else {
    Invoke-Measured $Python @("-I", "`"$(Join-Path $Backend 'scripts\build_tiles.py')`"", "`"$Region`"", "`"$Tiles`"") `
        (Join-Path $RouterHome "tiles.log") "4. Building the road tiles"
    Set-Content -Path "$Tiles.stamp" -Value $tileStamp -Encoding ascii
}

Write-Host ""
Write-Host "Router ready. Road data (c) OpenStreetMap contributors (ODbL)."
Write-Host "  Start:  powershell -ExecutionPolicy Bypass -File scripts\router.ps1 -Action start"
Write-Host "  Stop:   powershell -ExecutionPolicy Bypass -File scripts\router.ps1 -Action stop"
Write-Host "  API:    `$env:HITCHR_ROUTER = 'hybrid'  (scripts\field_test.ps1 does both itself)"
