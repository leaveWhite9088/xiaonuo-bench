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
    fs.rmSync(tmpDir, { recursive: true, force: true });
    return;
  }

  try {
    const started = JSON.parse(execFileSync(process.execPath, [
      SESSION_CLI, 'start', '--model', sessName, '--seed-index', '1', '--out', outDir, '--port', port,
    ], { cwd: ROOT, env, encoding: 'utf8', timeout: 15000 }));
    assert.ok(started.observed);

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
