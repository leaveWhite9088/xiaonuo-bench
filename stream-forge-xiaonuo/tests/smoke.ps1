# One-click maintainer smoke verification for stream-forge-xiaonuo
$ErrorActionPreference = "Stop"
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    Write-Host "[1/4] Python bytecode syntax check..." -ForegroundColor Cyan
    python -m compileall -q src tools leaderboard tests
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "[2/4] Unit tests (services, scoring, barrel-cap, cache, audit)..." -ForegroundColor Cyan
    python tests/test_unit.py
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "[3/4] Three-baseline end-to-end gradient & probe verification..." -ForegroundColor Cyan
    python tests/verify_baselines.py
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "[4/4] Strict workspace isolation & services integrity audit..." -ForegroundColor Cyan
    python tools/isolation_audit.py --strict
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "ALL CHECKS PASSED!" -ForegroundColor Green
} finally {
    Pop-Location
}
