import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..');
const SESSION_CLI = path.join(ROOT, 'tools', 'session.mjs');

test('session bridge returns immediately with error payload on disabled tool and exposes help', () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'sr-bridge-test-'));
  const seedsPath = path.join(tmpDir, 'seeds.json');
  const outDir = path.join(tmpDir, 'run');
  const sessName = `bridge-test-${process.pid}-${Date.now()}`;
  const port = String(7950 + (process.pid % 40));

  fs.writeFileSync(seedsPath, JSON.stringify({ seeds: [{ index: 1, seed: 12345 }] }), 'utf8');
  // Avoid failing commit check in temporary seed test by only using real seeds if available, else verify with direct rider_client
  const realSeeds = process.env.SR_SEEDS || path.join(ROOT, '..', '.sr-seeds', 'seeds.json');
  const hasRealSeeds = fs.existsSync(realSeeds);

  const env = { ...process.env, SR_SEEDS: hasRealSeeds ? realSeeds : seedsPath };
  if (!hasRealSeeds) {
    // If external seeds file is absent, test rider_client directly without commit check
    const raw = execFileSync(process.execPath, [
      path.join(ROOT, 'src', 'client', 'rider_client.mjs'),
      '--model', sessName, '--seed', '12345', '--out', outDir,
    ], {
      cwd: ROOT,
      input: [
        '{"toolName":"search_nearby_orders","parameters":{"radius":5}}',
        '{"toolName":"help","parameters":{}}',
        'quit',
      ].join('\n') + '\n',
      encoding: 'utf8',
      timeout: 15000,
    });
    assert.match(raw, /\[result\] \{.*"code":"TOOL_DISABLED"/);
    assert.match(raw, /见 help/);
    assert.match(raw, /get_map/);
    assert.match(raw, /token_usage\.json/);
    assert.match(raw, /judge_pack\.py/);
    assert.doesNotMatch(raw, /score_run\.py/);
    fs.rmSync(tmpDir, { recursive: true, force: true });
    return;
  }

  try {
    const started = JSON.parse(execFileSync(process.execPath, [
      SESSION_CLI, 'start', '--model', sessName, '--seed-index', '1', '--out', outDir, '--port', port,
    ], { cwd: ROOT, env, encoding: 'utf8', timeout: 15000 }));
    assert.ok(started.observed);

    // 0) start 必须自动生成标准 8 字段 token_usage.json 模板
    const tuPath = path.join(outDir, 'token_usage.json');
    assert.equal(fs.existsSync(tuPath), true, 'start 应自动生成 token_usage.json 模板');
    const tu = JSON.parse(fs.readFileSync(tuPath, 'utf8'));
    for (const k of ['schema_version', 'input_tokens', 'output_tokens', 'total_tokens', 'cache_read_tokens', 'cache_write_tokens', 'source', 'note']) {
      assert.ok(Object.prototype.hasOwnProperty.call(tu, k), `token_usage.json 缺少字段 ${k}`);
    }
    assert.equal(tu.schema_version, 1);
    assert.equal(tu.source, 'self_report');

    // 1) Disabled tool must NOT hang 180s; must return quickly with TOOL_DISABLED & help hint
    const t0 = Date.now();
    const dis = JSON.parse(execFileSync(process.execPath, [
      SESSION_CLI, 'act', '--session', sessName, '{"toolName":"search_nearby_orders","parameters":{"radius":5}}',
    ], { cwd: ROOT, env, encoding: 'utf8', timeout: 10000 }));
    const elapsedMs = Date.now() - t0;
    assert.equal(dis.ok, true);
    assert.ok(elapsedMs < 5000, `disabled tool took too long: ${elapsedMs}ms`);
    assert.equal(dis.result?.success, false);
    assert.equal(dis.result?.error?.code, 'TOOL_DISABLED');
    assert.match(dis.result?.error?.message || '', /help/);

    // 2) Calling help returns full 13-tool guide including get_map / calculate_distance / estimate_time
    const helpRes = JSON.parse(execFileSync(process.execPath, [
      SESSION_CLI, 'act', '--session', sessName, '{"toolName":"help","parameters":{}}',
    ], { cwd: ROOT, env, encoding: 'utf8', timeout: 10000 }));
    assert.equal(helpRes.ok, true);
    assert.match(helpRes.result?.help || '', /get_map/);
    assert.match(helpRes.result?.help || '', /calculate_distance/);
    assert.match(helpRes.result?.help || '', /estimate_time/);

    // 3) Failing valid tool must return current failure error, not stale previous help result
    const failRes = JSON.parse(execFileSync(process.execPath, [
      SESSION_CLI, 'act', '--session', sessName, '{"toolName":"swap_battery","parameters":{}}',
    ], { cwd: ROOT, env, encoding: 'utf8', timeout: 10000 }));
    assert.equal(failRes.ok, true);
    assert.equal(failRes.result?.success, false);
    assert.equal(failRes.result?.help, undefined);
  } finally {
    try {
      execFileSync(process.execPath, [SESSION_CLI, 'stop', '--session', sessName], {
        cwd: ROOT, env, encoding: 'utf8', timeout: 5000,
      });
    } catch { }
    try { fs.rmSync(path.join(ROOT, '.sessions', `${sessName}.log`), { force: true }); } catch { }
    try { fs.rmSync(path.join(ROOT, '.sessions', `${sessName}.json`), { force: true }); } catch { }
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('session start does not overwrite pre-existing token_usage.json', () => {
  const realSeeds = process.env.SR_SEEDS || path.join(ROOT, '..', '.sr-seeds', 'seeds.json');
  if (!fs.existsSync(realSeeds)) return;
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'sr-tu-keep-'));
  const outDir = path.join(tmpDir, 'run');
  const sessName = `tu-keep-${process.pid}-${Date.now()}`;
  const port = String(7920 + (process.pid % 25));
  const env = { ...process.env, SR_SEEDS: realSeeds };
  fs.mkdirSync(outDir, { recursive: true });
  const customTu = { schema_version: 1, input_tokens: 42, output_tokens: 18, total_tokens: 60, cache_read_tokens: null, cache_write_tokens: null, source: 'self_report', note: 'keep-me' };
  fs.writeFileSync(path.join(outDir, 'token_usage.json'), JSON.stringify(customTu, null, 2), 'utf8');
  try {
    const started = JSON.parse(execFileSync(process.execPath, [
      SESSION_CLI, 'start', '--model', sessName, '--seed-index', '1', '--out', outDir, '--port', port,
    ], { cwd: ROOT, env, encoding: 'utf8', timeout: 15000 }));
    assert.ok(started.observed);
    const afterTu = JSON.parse(fs.readFileSync(path.join(outDir, 'token_usage.json'), 'utf8'));
    assert.equal(afterTu.total_tokens, 60);
    assert.equal(afterTu.note, 'keep-me');
  } finally {
    try {
      execFileSync(process.execPath, [SESSION_CLI, 'stop', '--session', sessName], {
        cwd: ROOT, env, encoding: 'utf8', timeout: 5000,
      });
    } catch { }
    try { fs.rmSync(path.join(ROOT, '.sessions', `${sessName}.log`), { force: true }); } catch { }
    try { fs.rmSync(path.join(ROOT, '.sessions', `${sessName}.json`), { force: true }); } catch { }
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
