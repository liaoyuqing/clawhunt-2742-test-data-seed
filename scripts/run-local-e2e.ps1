# One-command local rehearsal of every acceptance check (PowerShell 5.1 safe).
#
# Starts the reference stub backend on a loopback port, then runs the real CLI
# entry points exactly as CI would: baseline seed, baseline re-seed, the four
# loop scenarios plus sales, the production guard, the dependency-protected
# cleanup of baseline, and the full teardown. Every command writes its sanitised
# log into docs/evidence so the artefacts can be attached to a delivery record.

param(
    [int]$Port = 18321,
    [string]$Token = "e2e-stub-token",
    [switch]$KeepDatabase
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$evidence = Join-Path $root "docs\evidence"
New-Item -ItemType Directory -Force -Path $evidence | Out-Null
$db = Join-Path ([System.IO.Path]::GetTempPath()) ("e2e-stub-{0}.sqlite" -f ([guid]::NewGuid().ToString("N")))
$apiBase = "http://127.0.0.1:$Port"

function Save-Evidence([string]$name, [string]$text) {
    $path = Join-Path $evidence $name
    $clean = $text -replace "127\.0\.0\.1", "loopback" -replace "localhost", "loopback"
    $clean | Set-Content -Path $path -Encoding UTF8
    return $path
}

function Invoke-Seed([string]$scenario, [string]$logName) {
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    $output = & python -m e2e.tools.seed --scenario $scenario --api-base $apiBase --token $Token 2>&1 | Out-String
    $code = $LASTEXITCODE
    $watch.Stop()
    $header = "# python -m e2e.tools.seed --scenario $scenario" + [Environment]::NewLine +
              "# exit=$code elapsed=$([math]::Round($watch.Elapsed.TotalSeconds, 1))s" + [Environment]::NewLine
    Save-Evidence $logName ($header + $output) | Out-Null
    return $code
}

function Invoke-Cleanup([string]$scenario, [string]$logName) {
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    $output = & python -m e2e.tools.cleanup --scenario $scenario --api-base $apiBase --token $Token 2>&1 | Out-String
    $code = $LASTEXITCODE
    $watch.Stop()
    $header = "# python -m e2e.tools.cleanup --scenario $scenario" + [Environment]::NewLine +
              "# exit=$code elapsed=$([math]::Round($watch.Elapsed.TotalSeconds, 1))s" + [Environment]::NewLine
    Save-Evidence $logName ($header + $output) | Out-Null
    return $code
}

function Get-Stats([string]$runId) {
    $uri = if ($runId) { "$apiBase/api/v1/_test/stats?run_id=$runId" } else { "$apiBase/api/v1/_test/stats" }
    return Invoke-RestMethod -Uri $uri -Headers @{ Authorization = "Bearer $Token" }
}

Push-Location $root
try {
    if (Test-Path $db) { Remove-Item $db -Force }
    $server = Start-Process -FilePath "python" -ArgumentList @(
        "-m", "e2e.mock", "--db", $db, "--port", $Port, "--token", $Token
    ) -WorkingDirectory $root -PassThru -WindowStyle Hidden

    $ready = $false
    for ($i = 0; $i -lt 100; $i++) {
        Start-Sleep -Milliseconds 150
        try {
            Invoke-RestMethod -Uri "$apiBase/api/v1/_test/health" -Headers @{ Authorization = "Bearer $Token" } | Out-Null
            $ready = $true
            break
        } catch {
            if ($server.HasExited) { throw "stub backend exited while starting" }
        }
    }
    if (-not $ready) { throw "stub backend did not become ready" }

    $failures = @()

    $code = Invoke-Seed "baseline" "01-baseline-seed.log"
    if ($code -ne 0) { $failures += "baseline seed exited $code" }

    $code = Invoke-Seed "baseline" "02-baseline-reseed.log"
    if ($code -ne 0) { $failures += "baseline re-seed exited $code" }

    foreach ($scenario in @("loop1", "loop2", "loop3", "loop4", "sales")) {
        $code = Invoke-Seed $scenario ("03-seed-{0}.log" -f $scenario)
        if ($code -ne 0) { $failures += "$scenario seed exited $code" }
    }

    $live = Get-Stats $null
    Save-Evidence "04-stats-after-seed.log" ($live | ConvertTo-Json -Depth 6) | Out-Null

    # the production guard must refuse before opening a connection
    $guardStart = Get-Stats $null
    $previous = $env:E2E_ENV
    $env:E2E_ENV = "prod"
    $guardOut = & python -m e2e.tools.seed --scenario baseline --api-base $apiBase --token $Token 2>&1 | Out-String
    $guardCode = $LASTEXITCODE
    $env:E2E_ENV = $previous
    $guardEnd = Get-Stats $null
    $guardLog = "# E2E_ENV=prod python -m e2e.tools.seed --scenario baseline" + [Environment]::NewLine +
                "# exit=$guardCode (expected: non-zero)" + [Environment]::NewLine + $guardOut
    Save-Evidence "05-prod-guard.log" $guardLog | Out-Null
    if ($guardCode -eq 0) { $failures += "the production guard exited 0" }
    if (($guardStart.counts | ConvertTo-Json) -ne ($guardEnd.counts | ConvertTo-Json)) {
        $failures += "the production guard still changed data"
    }

    # dependency protection: baseline is still referenced by the loop scenarios
    $blockedCode = Invoke-Cleanup "baseline" "06-baseline-cleanup-blocked.log"
    if ($blockedCode -eq 0) { $failures += "baseline cleanup succeeded while loop data referenced it" }

    foreach ($scenario in @("sales", "loop4", "loop3", "loop2", "loop1")) {
        $code = Invoke-Cleanup $scenario ("07-cleanup-{0}.log" -f $scenario)
        if ($code -ne 0) { $failures += "$scenario cleanup exited $code" }
    }

    $code = Invoke-Cleanup "baseline" "08-baseline-cleanup.log"
    if ($code -ne 0) { $failures += "baseline cleanup exited $code" }

    $final = Get-Stats $null
    Save-Evidence "09-stats-after-cleanup.log" ($final | ConvertTo-Json -Depth 6) | Out-Null
    if ([int]$final.total -ne 0) {
        $failures += "$($final.total) objects survived the teardown"
    }

    if ($failures.Count -gt 0) {
        Write-Host "local rehearsal FAILED" -ForegroundColor Red
        $failures | ForEach-Object { Write-Host " - $_" -ForegroundColor Red }
        exit 1
    }
    Write-Host "local rehearsal PASS: evidence in docs\evidence" -ForegroundColor Green
    exit 0
}
finally {
    if ($server -and -not $server.HasExited) { Stop-Process -Id $server.Id -Force }
    Pop-Location
    if (-not $KeepDatabase -and (Test-Path $db)) { Remove-Item $db -Force -ErrorAction SilentlyContinue }
}
