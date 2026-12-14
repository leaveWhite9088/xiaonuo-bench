$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Push-Location $Root

try {
    Write-Host "== [1/7] Python 源码语法编译检查 (py_compile) ==" -ForegroundColor Cyan
    $pyFiles = Get-ChildItem -Recurse -Filter "*.py" -Path $Root | Where-Object { $_.FullName -notmatch "\\runs\\|\\__pycache__\\|\\\.venv\\" }
    foreach ($f in $pyFiles) {
        python -m py_compile $f.FullName
        if ($LASTEXITCODE -ne 0) { throw "Syntax check failed: $($f.FullName)" }
    }

    Write-Host "== [2/7] 初始沙盒公开业务冒烟自检 (smoke_check.py) ==" -ForegroundColor Cyan
    python "src/sandbox_template/smoke_check.py"
    if ($LASTEXITCODE -ne 0) { throw "Template smoke_check failed" }

    Write-Host "== [3/7] 计分公式、双区打包、会话脱敏、独立缓存与隔离单元测试 (test_scoring_units.py) ==" -ForegroundColor Cyan
    python "tests/test_scoring_units.py"
    if ($LASTEXITCODE -ne 0) { throw "Unit tests failed" }

    Write-Host "== [4/7] 仓库静态信任域隔离、双区包与客观缓存审计 (isolation_audit.py --strict) ==" -ForegroundColor Cyan
    python "tools/isolation_audit.py" --strict
    if ($LASTEXITCODE -ne 0) { throw "Repository isolation_audit failed" }

    Write-Host "== [5/7] 历史运行墙钟重叠审计 (timing_audit.py runs --strict) ==" -ForegroundColor Cyan
    python "tools/timing_audit.py" runs --strict
    if ($LASTEXITCODE -ne 0) { throw "Repository timing_audit failed" }

    Write-Host "== [6/7] 历史客观缓存命中预演校验 (leaderboard/finalize.py --dry-run) ==" -ForegroundColor Cyan
    python "leaderboard/finalize.py" --dry-run | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Repository finalize --dry-run failed" }

    Write-Host "== [7/7] 三基线端到端闭环、双区封存与离线凭包统分实测验证 (verify_three_baselines.py) ==" -ForegroundColor Cyan
    python "tests/verify_three_baselines.py"
    if ($LASTEXITCODE -ne 0) { throw "Three baselines verification failed" }

    Write-Host "`n[SMOKE SUCCESS] shield-turbo-xiaonuo 全部自检、双区匿名包、独立缓存与三基线梯度核验 100% 通过！" -ForegroundColor Green
}
finally {
    Pop-Location
}
