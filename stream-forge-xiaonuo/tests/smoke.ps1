# One-click maintainer smoke verification for stream-forge-xiaonuo
$ErrorActionPreference = "Stop"
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    Write-Host "[1/6] Python bytecode syntax check..." -ForegroundColor Cyan
    python -m compileall -q src tools leaderboard tests
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "[2/6] Unit tests (services, scoring, barrel-cap, cache, dual-zone pack, submit, audit)..." -ForegroundColor Cyan
    python tests/test_unit.py
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "[3/6] Three-baseline end-to-end gradient, dual-zone pack & offline pack-dir scoring verification..." -ForegroundColor Cyan
    python tests/verify_baselines.py
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "[4/6] Strict workspace isolation & services integrity audit..." -ForegroundColor Cyan
    python tools/isolation_audit.py --strict
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "[5/6] Strict wall-clock timing overlap audit..." -ForegroundColor Cyan
    python tools/timing_audit.py runs --strict
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "[6/6] Dry-run leaderboard finalization (100% cache hit check)..." -ForegroundColor Cyan
    python leaderboard/finalize.py --dry-run
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "ALL CHECKS PASSED!" -ForegroundColor Green
} finally {
    Pop-Location
}
