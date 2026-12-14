# 端到端全链路冒烟：单元测试 + 真实引擎跑一班 + 双区匿名打包 + 盲评防重/纠错/查缺 + 脱离 runs 凭 sealed/ 回放统分 + 严格隔离审计 → 清理
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path

python (Join-Path $root 'tests\scoring_units.py')
if ($LASTEXITCODE -ne 0) { throw '评分单元测试失败' }
python (Join-Path $root 'tests\timing_audit_units.py')
if ($LASTEXITCODE -ne 0) { throw 'B2 计时审计单元测试失败' }
node --test (Join-Path $root 'tests\order_distribution.test.mjs')
if ($LASTEXITCODE -ne 0) { throw '订单规则单元测试失败' }
node --test (Join-Path $root 'tests\movement_tuning.test.mjs')
if ($LASTEXITCODE -ne 0) { throw '行驶速度倍率单元测试失败' }
node --test (Join-Path $root 'tests\session_bridge.test.mjs')
if ($LASTEXITCODE -ne 0) { throw '会话桥与资源消耗模板测试失败' }

$tmp = Join-Path $root 'tests\_tmp'
if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
$fakeRepo = Join-Path $tmp 'repo'
$runsDir = Join-Path $fakeRepo 'runs'
$out = Join-Path $runsDir 'smoke-s1'
$blindRoot = Join-Path $fakeRepo 'leaderboard\blind'
$bmDir = Join-Path $fakeRepo 'leaderboard\blind-maps'
$cacheDir = Join-Path $fakeRepo 'leaderboard\objective-cache'
$vdDir = Join-Path $fakeRepo 'leaderboard\verdicts'
$draftDir = Join-Path $fakeRepo 'draft'
$revLog = Join-Path $fakeRepo 'leaderboard\reviews.jsonl'
$scoresMd = Join-Path $fakeRepo 'leaderboard\scores.md'
$client = Join-Path $root 'src\client\rider_client.mjs'
$packer = Join-Path $root 'src\scoring\judge_pack.py'
$submitter = Join-Path $root 'src\scoring\judge_submit.py'
$finalizer = Join-Path $root 'src\scoring\finalize.py'
$isoAudit = Join-Path $root 'tools\isolation_audit.py'

try {
    # 1) 真实引擎跑 1 局并校验收尾提示不再引导 score_run.py
    $cmds = @(
        '{"toolName":"search_nearby_orders","parameters":{"radius":5}}',
        '{"toolName":"move_to","parameters":{"targetLocationId":"node_22"}}',
        '{"toolName":"wait","parameters":{"minutes":6}}',
        'quit'
    ) -join "`n"
    $cliOut = ($cmds | node $client --model smoke-s1 --seed 12345 --t0 ((Get-Date).AddMinutes(-2).ToString('o')) --out $out) | Out-String
    if ($LASTEXITCODE -ne 0) { throw '冒烟失败：rider_client 退出码非 0' }
    if ($cliOut -notmatch 'judge_pack\.py' -or $cliOut -match 'score_run\.py') {
        throw '冒烟失败：rider_client 收尾提示未切换到 token_usage.json + judge_pack.py'
    }
    foreach ($f in 'trace.jsonl', 'result.json', 'protocol.json') {
        if (-not (Test-Path (Join-Path $out $f))) { throw "冒烟失败：缺少 $f" }
    }
    @{
        schema_version = 1
        input_tokens = 100
        output_tokens = 50
        total_tokens = 150
        cache_read_tokens = $null
        cache_write_tokens = $null
        source = 'self_report'
        note = 'smoke-s1 冒烟自报'
    } | ConvertTo-Json | Set-Content -Path (Join-Path $out 'token_usage.json') -Encoding UTF8

    # 2) 原引擎回放与计时审计
    node (Join-Path $root 'tools\verify_replay.mjs') $out --seed 12345 --quiet
    if ($LASTEXITCODE -ne 0) { throw '冒烟失败：回放与结算不一致' }
    python (Join-Path $root 'tools\timing_audit.py') $out --strict | Out-Null
    if ($LASTEXITCODE -ne 0) { throw '冒烟失败：B2 计时审计未通过' }

    # 3) 双区匿名打包（显式会话日志脱敏 + 禁用自动会话告警双验证）
    $sessLog = Join-Path $tmp 'fake_session.jsonl'
    '{"role":"assistant","text":"running smoke-s1 secret=sk-smokesecret1234567890abcd"}' | Set-Content -Path $sessLog -Encoding UTF8
    python $packer --model smoke --runs $out --session-log $sessLog --blind-root $blindRoot --blind-maps-dir $bmDir --draft-dir $draftDir | Out-Null
    if ($LASTEXITCODE -ne 0) { throw '冒烟失败：双区匿名打包失败' }
    if (Test-Path (Join-Path $out '评分.json')) { throw '冒烟失败：打包阶段不得生成 评分.json' }

    $packDir = (Get-ChildItem $blindRoot -Directory | Select-Object -First 1).FullName
    $packJson = Get-Content (Join-Path $packDir 'pack.json') -Raw | ConvertFrom-Json
    if ($packJson.format_version -ne 'xiaonuo-pack-v2') { throw '冒烟失败：pack.json 未标记 xiaonuo-pack-v2' }
    $sessMeta = Get-Content (Join-Path $packDir 'sealed\cases\case-01\session\session_meta.json') -Raw | ConvertFrom-Json
    if ($sessMeta.status -ne 'captured') { throw '冒烟失败：会话日志未采集' }
    $redText = Get-Content (Join-Path $packDir "sealed\cases\case-01\session\$($sessMeta.transcript_file)") -Raw
    if ($redText -match 'smoke-s1' -or $redText -match 'sk-smokesecret') { throw '冒烟失败：封存区会话日志未脱敏' }

    # 4) 盲评提交、无泄密查缺 --json、防重退出码 2、缺原因退出码 3、显式覆写退出码 0
    $chkBefore = (python $submitter --pack-dir $packDir --judge-id j-smoke --check-missing --json --review-log $revLog) | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or $chkBefore.missing -notcontains 'case-01') { throw '冒烟失败：--check-missing --json 异常' }

    python $submitter --pack-dir $packDir --case-id case-01 --judge-id j-smoke --judge-model j-smoke --D1 8 --D2 7 --D3 6 --evidence "[E01] [F01]" --note "首评" --review-log $revLog | Out-Null
    if ($LASTEXITCODE -ne 0) { throw '冒烟失败：首次盲评提交失败' }

    python $submitter --pack-dir $packDir --case-id case-01 --judge-id j-smoke --judge-model j-smoke --D1 9 --D2 8 --D3 7 --evidence "[E01] [F01]" --note "重复" --review-log $revLog | Out-Null
    if ($LASTEXITCODE -ne 2) { throw "冒烟失败：重复提交期望退出码 2，实际 $LASTEXITCODE" }

    python $submitter --pack-dir $packDir --case-id case-01 --judge-id j-smoke --judge-model j-smoke --D1 9 --D2 8 --D3 7 --evidence "[E01] [F01]" --allow-overwrite --review-log $revLog | Out-Null
    if ($LASTEXITCODE -ne 3) { throw "冒烟失败：缺覆写原因期望退出码 3，实际 $LASTEXITCODE" }

    python $submitter --pack-dir $packDir --case-id case-01 --judge-id j-smoke --judge-model j-smoke --D1 9 --D2 8 --D3 7 --evidence "[E01] [F01]" --allow-overwrite --overwrite-reason "冒烟测试审计更正" --review-log $revLog | Out-Null
    if ($LASTEXITCODE -ne 0) { throw '冒烟失败：显式带原因覆写失败' }

    # 5) 删除本地 runs/ 后，直接凭 --pack-dir 从 sealed/ 还原执行真实原引擎回放统分并写入 objective-cache/
    $rounds = (Get-Content (Join-Path $out 'result.json') -Raw | ConvertFrom-Json).rounds
    Remove-Item $runsDir -Recurse -Force
    $seedsFile = Join-Path $tmp 'seeds.json'
    @{ seeds = @(@{ index = 1; seed = 12345 }) } | ConvertTo-Json -Depth 4 | Set-Content -Path $seedsFile -Encoding UTF8
    $oldSeeds = $env:SR_SEEDS
    $env:SR_SEEDS = $seedsFile
    try {
        python $finalizer --pack-dir $packDir --review-log $revLog --leaderboard-out $scoresMd --verdicts-dir $vdDir --blind-maps-dir $bmDir --blind-root $blindRoot --runs-dir $runsDir --objective-cache-dir $cacheDir | Out-Null
        if ($LASTEXITCODE -ne 0) { throw '冒烟失败：凭封存区离线回放统分失败' }
        $cacheFile = Join-Path $cacheDir 'smoke-s1.json'
        if (-not (Test-Path $cacheFile)) { throw '冒烟失败：客观分未落盘至 objective-cache/' }
        $score = Get-Content $cacheFile -Raw | ConvertFrom-Json
        if ($score.seed_verified -ne $true -or $score.replay_ok -ne $true -or $score.finalized -ne $true) {
            throw '冒烟失败：封存区离线统分未完成回放定稿'
        }
        if ($null -ne $score.PSObject.Properties['D_judged']) { throw '冒烟失败：客观缓存不得含 D 层字段' }

        # 6) 严格隔离审计（明文种子在 fakeRepo 之外）
        python $isoAudit --strict --root $fakeRepo --runs-dir $runsDir --blind-dir $blindRoot --blind-maps-dir $bmDir --objective-cache-dir $cacheDir --draft-dir $draftDir | Out-Null
        if ($LASTEXITCODE -ne 0) { throw '冒烟失败：隔离审计未通过' }
    } finally {
        if ($null -eq $oldSeeds) { Remove-Item Env:SR_SEEDS -ErrorAction SilentlyContinue } else { $env:SR_SEEDS = $oldSeeds }
    }

    Write-Host "冒烟全链路通过：轮数=$rounds  A=$($score.A_outcome)  B=$($score.B_efficiency)  C=$($score.C_quality)  双区包+脱敏+防重(2/3)+凭包回放统分+隔离审计全部绿灯"
} finally {
    if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
}
