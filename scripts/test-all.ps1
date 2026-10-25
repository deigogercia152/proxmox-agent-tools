# Runs the test suite of every service and prints one summary line per service.
# Usage (from the repo root):  .\scripts\test-all.ps1
# Extra arguments go to pytest, e.g.  .\scripts\test-all.ps1 -k enroll
# --system-certs makes uv trust the Windows certificate store (needed behind a TLS-inspecting proxy).
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
$services = @("runner", "tools-server", "openwebui", "tool-sync", "mcp-actions")
$results = @()

foreach ($service in $services) {
    Write-Host "`n=== $service ===" -ForegroundColor Cyan
    Push-Location (Join-Path $root $service)
    uv run --system-certs pytest -q @args
    $code = $LASTEXITCODE
    Pop-Location
    $results += [pscustomobject]@{ Service = $service; Result = $(if ($code -eq 0) { "OK" } else { "FAILED ($code)" }) }
}

Write-Host "`n=== Summary ===" -ForegroundColor Cyan
$results | Format-Table -AutoSize
if ($results.Result -ne "OK") { exit 1 }
