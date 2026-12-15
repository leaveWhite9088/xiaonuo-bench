#!/usr/bin/env node
/**
 * 模块四：StreamForge 配套运维与诊断命令行工具（Node 24 原生 TypeScript）。
 *
 * 子命令：status / dlq replay / verify / diagnose
 * 退出码：0 成功；2 参数缺失/非法/未知子命令；3 status 检测到降级；
 *        4 网络不可达或 HTTP 异常；5 verify 落盘一致性校验失败。
 * 全部网络数据流式读取，大批量对象/死信不整体缓冲。
 */

// ---------------------------------------------------------------- utilities

interface Result {
  status: number;
  json: any;
}

// Windows 下 process.exit() 强退会在多连接场景触发 libuv 断言（uv_async），
// 统一改为设置 exitCode 后自然退出。
class SfctlError extends Error {
  code: number;
  constructor(code: number, message: string) {
    super(message);
    this.code = code;
  }
}

function die(code: number, message: string): never {
  console.error(`sfctl: ${message}`);
  process.exitCode = code;
  throw new SfctlError(code, message);
}

async function jfetch(url: string, init: RequestInit | undefined, timeoutMs: number): Promise<Result> {
  let resp: Response;
  try {
    resp = await fetch(url, { ...init, signal: AbortSignal.timeout(timeoutMs) });
  } catch (e: any) {
    die(4, `网络不可达: ${url} (${e?.message ?? e})`);
  }
  let json: any = {};
  const text = await resp.text();
  if (text.trim()) {
    try {
      json = JSON.parse(text);
    } catch {
      json = { raw: text.slice(0, 2000) };
    }
  }
  return { status: resp.status, json };
}

function need(o: Record<string, string | undefined>, key: string, cmd: string): string {
  const v = o[key];
  if (v === undefined || v === "") die(2, `缺少必填参数 --${key}（${cmd}）`);
  return v as string;
}

// 流式按行读取响应体；onLine 返回 false 时提前终止
async function streamLines(resp: Response, onLine: (line: string) => boolean | void): Promise<void> {
  const body = resp.body;
  if (!body) return;
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx: number;
      while ((idx = buf.indexOf("\n")) >= 0) {
        let line = buf.slice(0, idx);
        buf = buf.slice(idx + 1);
        if (line.endsWith("\r")) line = line.slice(0, -1);
        if (!line) continue;
        if (onLine(line) === false) {
          try {
            await reader.cancel();
          } catch {
            /* ignore */
          }
          return;
        }
      }
    }
    if (buf.trim()) onLine(buf.trim());
  } catch (e: any) {
    die(4, `流式读取失败: ${e?.message ?? e}`);
  }
}

// ---------------------------------------------------------------- options

interface Opts {
  cmd: string;
  sub?: string;
  hub?: string;
  tenant: string;
  job?: string;
  objectstore?: string;
  bucket: string;
  format: string;
  errorCode?: string;
  stage?: string;
  dryRun: boolean;
  fix?: string;
  sample?: number;
  full: boolean;
  out?: string;
}

function parseArgs(argv: string[]): Opts {
  const cmd = argv[0] ?? "";
  const known = ["status", "dlq", "verify", "diagnose"];
  if (!known.includes(cmd)) die(2, `未知子命令: ${cmd || "<空>"}（可选: ${known.join(" / ")}）`);
  if (cmd === "dlq") {
    if (argv[1] !== "replay") die(2, "dlq 子命令仅支持 replay");
  }
  const o: Opts = {
    cmd,
    sub: cmd === "dlq" ? argv[1] : undefined,
    hub: undefined,
    tenant: "default",
    bucket: "streamforge",
    format: "text",
    dryRun: false,
    full: false,
  };
  const rest = cmd === "dlq" ? argv.slice(2) : argv.slice(1);
  for (let i = 0; i < rest.length; i++) {
    let a = rest[i];
    let inline = "";
    const eq = a.indexOf("=");
    if (a.startsWith("--") && eq > 0) {
      inline = a.slice(eq + 1);
      a = a.slice(0, eq);
    }
    const take = (): string => {
      if (inline) return inline;
      if (i + 1 >= rest.length) die(2, `参数 ${a} 缺少值`);
      return rest[++i];
    };
    switch (a) {
      case "--hub": o.hub = take(); break;
      case "--tenant":
        o.tenant = take();
        if (!/^[A-Za-z0-9._-]{1,64}$/.test(o.tenant)) die(2, `--tenant 非法: ${o.tenant}`);
        break;
      case "--job": o.job = take(); break;
      case "--objectstore": o.objectstore = take(); break;
      case "--bucket": o.bucket = take(); break;
      case "--format": o.format = take(); break;
      case "--error-code": o.errorCode = take(); break;
      case "--stage": o.stage = take(); break;
      case "--dry-run": o.dryRun = true; break;
      case "--fix": o.fix = take(); break;
      case "--sample": {
        const v = take();
        const n = Number(v);
        if (!Number.isInteger(n) || n <= 0) die(2, `--sample 必须是正整数: ${v}`);
        o.sample = n;
        break;
      }
      case "--full": o.full = true; break;
      case "--out": o.out = take(); break;
      default: die(2, `未知参数: ${a}`);
    }
  }
  if (o.format !== "json" && o.format !== "text" && o.format !== "ndjson") {
    die(2, `--format 非法: ${o.format}`);
  }
  return o;
}

// ---------------------------------------------------------------- status

async function cmdStatus(o: Opts): Promise<number> {
  const hub = need({ hub: o.hub }, "hub", "status");
  const th = { "X-Tenant-ID": o.tenant };
  const health = await jfetch(`${hub}/health`, { method: "GET" }, 8000);
  if (health.status >= 400) die(4, `/health HTTP ${health.status}`);
  const metrics = await jfetch(`${hub}/api/v1/metrics`, { method: "GET", headers: th }, 8000);
  if (metrics.status >= 400) die(4, `/api/v1/metrics HTTP ${metrics.status}`);

  if (o.format === "json") {
    console.log(JSON.stringify({ health: health.json, metrics: metrics.json }));
  } else {
    const h = health.json;
    const comps = h.components ?? {};
    const m = metrics.json;
    console.log(`hub:      ${hub}  status=${h.status}  uptime=${h.uptime_sec}s`);
    console.log(
      `components: broker=${comps.broker ?? "?"} cache=${comps.cache ?? "?"} objectstore=${comps.objectstore ?? "?"}`,
    );
    console.log(
      `jobs:     active=${m.active_jobs} completed=${m.completed_jobs} failed=${m.failed_jobs} ` +
        `queue=${m.queue_depth}/${m.queue_capacity}`,
    );
    console.log(`degraded: ${m.degraded_mode}`);
  }
  const comps = health.json.components ?? {};
  const degraded = health.json.status !== "ok" || Object.values(comps).some((v) => v !== "ok");
  return degraded ? 3 : 0;
}

// ---------------------------------------------------------------- dlq replay

async function cmdReplay(o: Opts): Promise<number> {
  const hub = need({ hub: o.hub }, "hub", "dlq replay");
  const job = need({ job: o.job }, "job", "dlq replay");
  let overrideFixes: Record<string, unknown> | undefined;
  if (o.fix !== undefined) {
    try {
      overrideFixes = JSON.parse(o.fix);
    } catch {
      die(2, `--fix 不是合法 JSON: ${o.fix}`);
    }
    if (typeof overrideFixes !== "object" || overrideFixes === null || Array.isArray(overrideFixes)) {
      die(2, "--fix 必须是 JSON 对象");
    }
  }
  const body: Record<string, unknown> = { dry_run: o.dryRun };
  if (o.errorCode !== undefined) body.error_code = o.errorCode;
  if (o.stage !== undefined) body.stage = o.stage;
  if (overrideFixes !== undefined) body.override_fixes = overrideFixes;

  const r = await jfetch(`${hub}/api/v1/jobs/${encodeURIComponent(job)}/dlq/replay`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Tenant-ID": o.tenant },
    body: JSON.stringify(body),
  }, 30000);
  if (r.status >= 400) {
    const msg = r.json?.error?.message ?? `HTTP ${r.status}`;
    die(4, `重放请求失败: ${msg}`);
  }
  if (o.format === "json") {
    console.log(JSON.stringify(r.json));
  } else {
    const j = r.json;
    console.log(
      `replay job=${j.job_id} matched=${j.matched} replayed=${j.replayed} resolved=${j.resolved} ` +
        `still_failed=${j.still_failed} skipped=${j.skipped_already_replayed} dry_run=${j.dry_run}`,
    );
  }
  return 0;
}

// ---------------------------------------------------------------- verify

interface AggState {
  count: number;
  sum: number;
}

interface VerifyState {
  records: number;
  unique: Set<string>;
  dupInSink: number;
  brokenLines: number;
  aggs: Map<string, AggState>;
  objects: number;
}

async function fetchJobAndSummary(
  hub: string,
  job: string,
  tenant: string,
): Promise<{ job: any; summary: any }> {
  const th = { "X-Tenant-ID": tenant };
  const r1 = await jfetch(`${hub}/api/v1/jobs/${encodeURIComponent(job)}`, { method: "GET", headers: th }, 8000);
  if (r1.status === 404) die(4, `作业不存在: ${job}`);
  if (r1.status >= 400) die(4, `查询作业失败 HTTP ${r1.status}`);
  const r2 = await jfetch(`${hub}/api/v1/jobs/${encodeURIComponent(job)}/summary`, { method: "GET", headers: th }, 8000);
  if (r2.status >= 400) die(4, `查询汇总失败 HTTP ${r2.status}`);
  return { job: r1.json, summary: r2.json };
}

async function listCleanObjects(osUrl: string, bucket: string, job: string): Promise<Array<{ key: string; size: number }>> {
  const objects: Array<{ key: string; size: number }> = [];
  const prefix = `jobs/${encodeURIComponent(job)}/clean/`;
  let offset = 0;
  for (;;) {
    const r = await jfetch(
      `${osUrl}/buckets/${encodeURIComponent(bucket)}/objects?prefix=${prefix}&limit=200&offset=${offset}`,
      { method: "GET" },
      15000,
    );
    if (r.status >= 400) die(4, `列举对象失败 HTTP ${r.status}`);
    const list = r.json.objects ?? [];
    for (const it of list) objects.push({ key: it.key, size: it.size ?? 0 });
    const total = Number(r.json.total ?? objects.length);
    offset += list.length;
    if (objects.length >= total || list.length === 0) break;
  }
  return objects;
}

function aggKey(deviceId: string, metric: string): string {
  return `${deviceId}::${metric}`;
}

async function scanObject(
  osUrl: string,
  bucket: string,
  key: string,
  st: VerifyState,
  limitRecords: number | null,
  withAgg: boolean,
): Promise<void> {
  const url = `${osUrl}/buckets/${encodeURIComponent(bucket)}/objects/${key.split("/").map(encodeURIComponent).join("/")}`;
  let resp: Response;
  try {
    resp = await fetch(url, { signal: AbortSignal.timeout(60000) });
  } catch (e: any) {
    die(4, `对象读取失败: ${url} (${e?.message ?? e})`);
  }
  if (resp.status >= 400) die(4, `对象读取失败 HTTP ${resp.status}: ${key}`);
  await streamLines(resp, (line) => {
    let rec: any;
    try {
      rec = JSON.parse(line);
    } catch {
      st.brokenLines += 1;
      return true;
    }
    const eid = rec?.event_id;
    if (typeof eid !== "string" || !eid) {
      st.brokenLines += 1;
      return true;
    }
    if (st.unique.has(eid)) st.dupInSink += 1;
    else st.unique.add(eid);
    st.records += 1;
    if (withAgg && rec.device_id && rec.metric) {
      const k = aggKey(String(rec.device_id), String(rec.metric));
      let a = st.aggs.get(k);
      if (!a) {
        a = { count: 0, sum: 0 };
        st.aggs.set(k, a);
      }
      a.count += 1;
      a.sum += Number(rec.value ?? 0);
    }
    if (limitRecords !== null && st.records >= limitRecords) return false;
    return true;
  });
}

async function cmdVerify(o: Opts): Promise<number> {
  const hub = need({ hub: o.hub }, "hub", "verify");
  const osUrl = need({ objectstore: o.objectstore }, "objectstore", "verify");
  const job = need({ job: o.job }, "job", "verify");
  const withAgg = o.full;
  const limit = o.sample ?? null;

  const { job: jobState, summary } = await fetchJobAndSummary(hub, job, o.tenant);
  const objects = await listCleanObjects(osUrl, o.bucket, job);

  const st: VerifyState = {
    records: 0,
    unique: new Set<string>(),
    dupInSink: 0,
    brokenLines: 0,
    aggs: new Map<string, AggState>(),
    objects: 0,
  };
  for (const obj of objects) {
    if (limit !== null && st.records >= limit) break;
    st.objects += 1;
    await scanObject(osUrl, o.bucket, obj.key, st, limit, withAgg);
  }

  const issues: string[] = [];
  const cons = summary.conservation ?? {};
  const total = Number(cons.total_records ?? jobState.total_records ?? 0);
  const valid = Number(cons.valid_records ?? jobState.valid_records ?? 0);
  const dup = Number(cons.duplicate_records ?? jobState.duplicate_records ?? 0);
  const dlq = Number(cons.dlq_records ?? jobState.dlq_records ?? 0);
  const conservationOk = total === valid + dup + dlq;
  if (!conservationOk) issues.push(`conservation: total=${total} != valid+dup+dlq=${valid + dup + dlq}`);

  let aggregateOk = true;
  if (withAgg) {
    const summaryAggs = summary.aggregates ?? {};
    const keys = new Set<string>([...st.aggs.keys(), ...Object.keys(summaryAggs)]);
    for (const k of keys) {
      const mine = st.aggs.get(k);
      const theirs = summaryAggs[k];
      const myCount = mine?.count ?? 0;
      const theirCount = Number(theirs?.count ?? 0);
      const mySum = mine ? mine.sum : 0;
      const theirSum = Number(theirs?.sum ?? 0);
      if (myCount !== theirCount || Math.abs(mySum - theirSum) > 1e-3) {
        aggregateOk = false;
        issues.push(`aggregate mismatch ${k}: count ${myCount}!=${theirCount} or sum |${mySum}-${theirSum}|>1e-3`);
      }
    }
  }

  let countOk = true;
  if (limit === null) {
    if (st.records !== valid) {
      countOk = false;
      issues.push(`sink record count ${st.records} != valid_records ${valid}`);
    }
    if (st.unique.size !== valid) {
      countOk = false;
      issues.push(`unique event_ids ${st.unique.size} != valid_records ${valid}`);
    }
  }
  if (st.dupInSink > 0) issues.push(`duplicate_in_sink=${st.dupInSink}`);
  if (st.brokenLines > 0) issues.push(`broken_or_missing_event_id_lines=${st.brokenLines}`);

  const consistent = conservationOk && aggregateOk && countOk && st.dupInSink === 0 && st.brokenLines === 0;
  const out = {
    consistent,
    job_id: job,
    objects_scanned: st.objects,
    records_scanned: st.records,
    unique_event_ids: st.unique.size,
    duplicate_in_sink: st.dupInSink,
    conservation_ok: conservationOk,
    aggregate_ok: aggregateOk,
    issues,
  };
  if (o.format === "json") {
    console.log(JSON.stringify(out));
  } else {
    console.log(`verify job=${job} consistent=${consistent}`);
    for (const l of [
      `objects_scanned=${st.objects}`,
      `records_scanned=${st.records}`,
      `unique_event_ids=${st.unique.size}`,
      `duplicate_in_sink=${st.dupInSink}`,
      `conservation_ok=${conservationOk}`,
      `aggregate_ok=${aggregateOk}`,
    ]) console.log(`  ${l}`);
    for (const i of issues) console.log(`  issue: ${i}`);
  }
  return consistent ? 0 : 5;
}

// ---------------------------------------------------------------- diagnose

class LineWriter {
  private fh: any = null;
  private buf = "";
  private target: string;
  lines = 0;
  constructor(target: string) {
    this.target = target;
  }
  async open(): Promise<void> {
    if (this.target === "-") return;
    const fs = await import("node:fs");
    this.fh = fs.createWriteStream(this.target, { encoding: "utf-8" });
  }
  async write(obj: unknown): Promise<void> {
    this.lines += 1;
    const text = JSON.stringify(obj) + "\n";
    if (this.fh === null) {
      process.stdout.write(text);
      return;
    }
    this.buf += text;
    if (this.buf.length >= 8192) {
      if (!this.fh.write(this.buf)) {
        await new Promise<void>((res) => this.fh.once("drain", res));
      }
      this.buf = "";
    }
  }
  async close(): Promise<void> {
    if (this.fh !== null) {
      if (this.buf) this.fh.write(this.buf);
      await new Promise<void>((res) => this.fh.end(res));
    }
  }
}

async function cmdDiagnose(o: Opts): Promise<number> {
  const hub = need({ hub: o.hub }, "hub", "diagnose");
  const osUrl = need({ objectstore: o.objectstore }, "objectstore", "diagnose");
  const job = need({ job: o.job }, "job", "diagnose");
  if (o.out === undefined) die(2, "diagnose 缺少必填参数 --out");
  const started = Date.now();

  const health = await jfetch(`${hub}/health`, { method: "GET" }, 8000);
  if (health.status >= 400) die(4, `/health HTTP ${health.status}`);
  const { job: jobState, summary } = await fetchJobAndSummary(hub, job, o.tenant);

  const w = new LineWriter(o.out!);
  await w.open();
  await w.write({
    type: "header",
    job_id: job,
    generated_at: new Date().toISOString(),
    job_status: jobState.status,
    hub_status: health.json.status,
  });

  const aggregates = summary.aggregates ?? {};
  for (const [k, a] of Object.entries<any>(aggregates)) {
    await w.write({
      type: "device_summary",
      device_id: a.device_id ?? k.split("::")[0] ?? "",
      metric: a.metric ?? k.split("::")[1] ?? "",
      count: Number(a.count ?? 0),
      min: Number(a.min ?? 0),
      max: Number(a.max ?? 0),
      avg: Number(a.avg ?? 0),
    });
  }

  // 分页流式拉取死信
  let dlqEmitted = 0;
  let offset = 0;
  for (;;) {
    const r = await jfetch(
      `${hub}/api/v1/jobs/${encodeURIComponent(job)}/dlq?limit=500&offset=${offset}`,
      { method: "GET", headers: { "X-Tenant-ID": o.tenant } },
      15000,
    );
    if (r.status >= 400) die(4, `拉取死信失败 HTTP ${r.status}`);
    const items = r.json.items ?? [];
    for (const it of items) {
      await w.write({
        type: "dlq_record",
        dlq_id: it.dlq_id,
        stage: it.stage,
        error_code: it.error_code,
        source_file: it.source_file,
        source_offset: it.source_offset,
      });
      dlqEmitted += 1;
    }
    const total = Number(r.json.total ?? items.length);
    offset += items.length;
    if (offset >= total || items.length === 0) break;
  }

  // 流式扫描洁净对象找异常
  const anomalies: string[] = [];
  const objects = await listCleanObjects(osUrl, o.bucket, job);
  const st: VerifyState = {
    records: 0,
    unique: new Set<string>(),
    dupInSink: 0,
    brokenLines: 0,
    aggs: new Map<string, AggState>(),
    objects: 0,
  };
  for (const obj of objects) {
    st.objects += 1;
    await scanObject(osUrl, o.bucket, obj.key, st, null, false);
  }
  const cons = summary.conservation ?? {};
  const total = Number(cons.total_records ?? 0);
  const valid = Number(cons.valid_records ?? 0);
  const dup = Number(cons.duplicate_records ?? 0);
  const dlq = Number(cons.dlq_records ?? 0);
  if (total !== valid + dup + dlq) {
    anomalies.push(`CONSERVATION_BROKEN: total=${total} valid+dup+dlq=${valid + dup + dlq}`);
  }
  if (st.dupInSink > 0) anomalies.push(`DUP_IN_SINK: ${st.dupInSink} 条重复 event_id 落盘`);
  if (st.brokenLines > 0) anomalies.push(`BROKEN_LINES: ${st.brokenLines} 行损坏或缺 event_id`);
  if (st.records !== valid) anomalies.push(`SINK_COUNT_MISMATCH: sink=${st.records} valid_records=${valid}`);
  if (Number(jobState.corrupt_frames ?? 0) > 0) {
    anomalies.push(`CORRUPT_FRAMES: ${jobState.corrupt_frames} 个损坏二进制帧`);
  }
  for (const a of anomalies) {
    const [code, ...rest] = a.split(": ");
    await w.write({ type: "anomaly", code, message: rest.join(": ") });
  }

  const durationMs = Date.now() - started;
  await w.write({
    type: "footer",
    total_lines: w.lines + 1,
    dlq_emitted: dlqEmitted,
    consistent: anomalies.length === 0,
    duration_ms: durationMs,
  });
  await w.close();
  return 0;
}

// ---------------------------------------------------------------- main

async function main(): Promise<void> {
  const o = parseArgs(process.argv.slice(2));
  let code: number;
  try {
    if (o.cmd === "status") code = await cmdStatus(o);
    else if (o.cmd === "dlq") code = await cmdReplay(o);
    else if (o.cmd === "verify") code = await cmdVerify(o);
    else code = await cmdDiagnose(o);
  } catch (e: any) {
    if (e instanceof SfctlError) {
      process.exitCode = e.code;
      return;
    }
    console.error(`sfctl: 未捕获异常: ${e?.message ?? e}`);
    process.exitCode = 4;
    return;
  }
  process.exitCode = code;
}

main();
