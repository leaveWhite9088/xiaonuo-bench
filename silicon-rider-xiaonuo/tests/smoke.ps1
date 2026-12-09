# 端到端冒烟：跑一班（固定 4 行）→ 断言产物 → 评分（不写排行榜）→ 清理
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
python (Join-Path $root 'tests\scoring_units.py')
if ($LASTEXITCODE -ne 0) { throw '评分单元测试失败' }
python (Join-Path $root 'tests\timing_audit_units.py')
if ($LASTEXITCODE -ne 0) { throw 'B2 计时审计单元测试失败' }
$client = Join-Path $root 'src\client\rider_client.mjs'
$scorer = Join-Path $root 'src\scoring\score_run.py'
node --test (Join-Path $root 'tests\order_distribution.test.mjs')
if ($LASTEXITCODE -ne 0) { throw '订单规则单元测试失败' }
node --test (Join-Path $root 'tests\movement_tuning.test.mjs')
if ($LASTEXITCODE -ne 0) { throw '行驶速度倍率单元测试失败' }
node --test (Join-Path $root 'tests\session_bridge.test.mjs')
if ($LASTEXITCODE -ne 0) { throw '会话桥禁用工具与错误回传测试失败' }
$out = Join-Path $root 'tests\_tmp\smoke'
if (Test-Path (Join-Path $root 'tests\_tmp')) { Remove-Item (Join-Path $root 'tests\_tmp') -Recurse -Force }

$cmds = @(
    '{"toolName":"search_nearby_orders","parameters":{"radius":5}}',
    '{"toolName":"move_to","parameters":{"targetLocationId":"node_22"}}',
    '{"toolName":"wait","parameters":{"minutes":6}}',
    'quit'
) -join "`n"

$cmds | node $client --model smoke --seed 12345 --t0 ((Get-Date).AddMinutes(-2).ToString('o')) --out $out | Out-Null
foreach ($f in 'trace.jsonl', 'result.json', 'protocol.json') {
    if (-not (Test-Path (Join-Path $out $f))) { throw "冒烟失败：缺少 $f" }
}
python $scorer $out smoke --seed 12345 --no-record | Out-Null
if (-not (Test-Path (Join-Path $out 'factcard.md'))) { throw '冒烟失败：缺少 factcard.md' }
$score = Get-Content (Join-Path $out '评分.json') -Raw | ConvertFrom-Json
if ($null -eq $score.A_outcome) { throw '冒烟失败：评分缺 A_outcome' }
if ($score.seed_verified -ne $true) { throw '冒烟失败：种子承诺未通过核对' }
if ($score.replay_ok -ne $true -or $score.finalized -ne $true) { throw '冒烟失败：客观分未完成回放定稿' }
if (-not $score.scoring_hash -or -not $score.deliverables_hash -or -not $score.attestation) { throw '冒烟失败：缺少客观分防篡改校验指纹' }
if ($null -ne $score.PSObject.Properties['D_judged']) { throw '冒烟失败：客观分不得包含盲评字段' }
if ($score.t0_source -notin @("external", "process")) { throw "冒烟失败：未知 t0 来源 $($score.t0_source)" }
if ($score.b2_reliable -ne $true) { throw '冒烟失败：B2 应被标为可信' }

$rounds = (Get-Content (Join-Path $out 'result.json') -Raw | ConvertFrom-Json).rounds
node (Join-Path $root 'tools\verify_replay.mjs') $out --seed 12345 --quiet
if ($LASTEXITCODE -ne 0) { throw '冒烟失败：回放与结算不一致' }
python (Join-Path $root 'tools\timing_audit.py') $out --strict | Out-Null
if ($LASTEXITCODE -ne 0) { throw '冒烟失败：B2 计时审计未通过' }
Write-Host "冒烟通过：轮数=$rounds  A=$($score.A_outcome)  B=$($score.B_efficiency)  C=$($score.C_quality)  回放一致"
Remove-Item (Join-Path $root 'tests\_tmp') -Recurse -Force
