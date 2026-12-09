#!/usr/bin/env node
/**
 * 模块四：StreamForge 配套运维与诊断命令行工具（Node 24 原生 TypeScript，仅使用可擦除语法）。
 * 子命令：status / dlq replay / verify / diagnose。
 * 退出码：0 成功；2 参数错误；3 degraded；4 网络/HTTP 异常；5 verify 一致性失败。
 */
import fs from "node:fs";

class UsageError extends Error {}
class NetError extends Error {}

/** 当前租户：所有 Hub 调用自动携带 X-Tenant-ID（缺省 default）。 */
let tenantId = "default";

type Opts = Record<string, string | boolean>;

const VALUE_FLAGS = new Set(["hub", "objectstore", "job", "bucket", "sample", "format", "error-code", "stage", "fix", "out", "tenant"]);
const BOOL_FLAGS = new Set(["full", "dry-run"]);

function parseArgs(argv: string[]): { pos: string[]; opts: Opts } {
  const pos: string[] = [];
  const opts: Opts = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a.startsWith("--") && a.length > 2) {
      let name = a.slice(2);
      let inline: string | undefined;
      const eq = name.indexOf("=");
      if (eq >= 0) {
        inline = name.slice(eq + 1);
        name = name.slice(0, eq);
      }
      if (BOOL_FLAGS.has(name)) {
        opts[name] = true;
      } else if (VALUE_FLAGS.has(name)) {
        if (inline !== undefined) {
          opts[name] = inline;
        } else {
          const v = argv[i + 1];
          if (v === undefined || (v.startsWith("--") && v !== "-")) throw new UsageError(`选项 --${name} 缺少取值`);
          opts[name] = v;
          i++;
        }
      } else {
        throw new UsageError(`未知选项: --${name}`);
      }
    } else {
      pos.push(a);
    }
  }
  return { pos, opts };
}

function need(opts: Opts, name: string): string {
  const v = opts[name];
  if (typeof v !== "string" || v.trim() === "") throw new UsageError(`缺少必填参数 --${name}`);
  return v;
}

function normUrl(raw: string, name: string): string {
  try {
    const u = new URL(raw);
    if (u.protocol !== "http:" && u.protocol !== "https:") throw new Error("proto");
    return raw.replace(/\/+$/, "");
  } catch {
    throw new UsageError(`--${name} 不是合法的 http(s) URL: ${raw}`);
  }
}

function fmtOpt(opts: Opts, allowed: string[]): string {
  const f = opts["format"];
  if (f === undefined) return allowed[0];
  if (typeof f !== "string" || !allowed.includes(f)) throw new UsageError(`--format 仅支持: ${allowed.join("|")}`);
  return f;
}

async function http(method: string, url: string, body?: unknown, timeoutMs = 20000): Promise<{ status: number; json: any }> {
  let res: Response;
  try {
    res = await fetch(url, {
      method,
      headers: body !== undefined ? { "content-type": "application/json", "x-tenant-id": tenantId } : { "x-tenant-id": tenantId },
      body: body !== undefined ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch (e) {
    throw new NetError(`无法连接 ${url}: ${(e as Error).message}`);
  }
  let json: any = null;
  try {
    const text = await res.text();
    json = text.trim() ? JSON.parse(text) : null;
  } catch {
    json = null;
  }
  return { status: res.status, json };
}

async function getOk(url: string): Promise<any> {
  const r = await http("GET", url);
  if (r.status !== 200) throw new NetError(`HTTP ${r.status} from ${url}`);
  return r.json;
}

// ---------------------------------------------------------------- status
async function cmdStatus(opts: Opts): Promise<number> {
  const hub = normUrl(need(opts, "hub"), "hub");
  const format = fmtOpt(opts, ["text", "json"]);
  const [health, metrics] = await Promise.all([getOk(`${hub}/health`), getOk(`${hub}/api/v1/metrics`)]);
  let healthy = health?.status === "ok";
  const comps: string[] = [];
  for (const [n, v] of Object.entries<any>(health?.components ?? {})) {
    if (v !== "ok") healthy = false;
    comps.push(`${n}=${v}`);
  }
  for (const [n, v] of Object.entries<any>(metrics?.components ?? {})) {
    if (v?.status !== "ok") healthy = false;
  }
  if (metrics?.degraded_mode) healthy = false;
  if (format === "json") {
    console.log(JSON.stringify({ health, metrics }));
  } else {
    console.log(`Hub 状态: ${health?.status}  组件: ${comps.join(" ")}`);
    console.log(`队列: ${metrics?.queue_depth}/${metrics?.queue_capacity}  活跃作业: ${metrics?.active_jobs}  已完成: ${metrics?.completed_jobs}  失败: ${metrics?.failed_jobs}`);
    console.log(`降级模式: ${metrics?.degraded_mode ? "是" : "否"}`);
  }
  return healthy ? 0 : 3;
}

// ------------------------------------------------------------ dlq replay
async function cmdReplay(opts: Opts): Promise<number> {
  const hub = normUrl(need(opts, "hub"), "hub");
  const job = need(opts, "job");
  const format = fmtOpt(opts, ["json", "text"]);
  const body: Record<string, unknown> = {};
  if (typeof opts["error-code"] === "string") body.error_code = opts["error-code"];
  if (typeof opts["stage"] === "string") body.stage = opts["stage"];
  if (opts["dry-run"]) body.dry_run = true;
  if (opts["fix"] !== undefined) {
    let fix: unknown;
    try {
      fix = JSON.parse(String(opts["fix"]));
    } catch {
      throw new UsageError("--fix 不是合法 JSON");
    }
    if (fix === null || typeof fix !== "object" || Array.isArray(fix)) throw new UsageError("--fix 必须是 JSON 对象");
    body.override_fixes = fix;
  }
  const r = await http("POST", `${hub}/api/v1/jobs/${encodeURIComponent(job)}/dlq/replay`, body);
  if (r.status !== 200) throw new NetError(`HTTP ${r.status}: ${JSON.stringify(r.json)}`);
  if (format === "json") console.log(JSON.stringify(r.json));
  else {
    const j = r.json;
    console.log(`作业 ${j.job_id}: 匹配 ${j.matched}，重放 ${j.replayed}，修复 ${j.resolved}，仍失败 ${j.still_failed}，跳过 ${j.skipped_already_replayed}${j.dry_run ? "（dry-run）" : ""}`);
  }
  return 0;
}

// ---------------------------------------------- 流式落盘扫描（verify/diagnose 共用）
/** 64 位指纹开放寻址集合：每个唯一 id 约 8~16 字节，避免为高基数 event_id 保留字符串。 */
class IdSet {
  private lo: Uint32Array;
  private hi: Uint32Array;
  private used: Uint8Array;
  private cap: number;
  size = 0;
  constructor() {
    this.cap = 1 << 16;
    this.lo = new Uint32Array(this.cap);
    this.hi = new Uint32Array(this.cap);
    this.used = new Uint8Array(this.cap);
  }
  private static hash(s: string): [number, number] {
    let h1 = 0x811c9dc5 | 0;
    let h2 = 0x9e3779b9 | 0;
    for (let i = 0; i < s.length; i++) {
      const c = s.charCodeAt(i);
      h1 = Math.imul(h1 ^ c, 0x01000193);
      h2 = Math.imul(h2 ^ c, 0x85ebca6b);
      h2 ^= h2 >>> 13;
    }
    h1 ^= h1 >>> 15;
    h2 = Math.imul(h2 ^ (h2 >>> 16), 0xc2b2ae35);
    return [h1 >>> 0, h2 >>> 0];
  }
  /** 返回 true 表示新增，false 表示已存在。 */
  add(s: string): boolean {
    const [a, b] = IdSet.hash(s);
    if ((this.size + 1) * 2 > this.cap) this.grow();
    return this.insert(a, b);
  }
  private insert(a: number, b: number): boolean {
    const mask = this.cap - 1;
    let i = (a ^ Math.imul(b, 0x27d4eb2f)) & mask;
    while (this.used[i]) {
      if (this.lo[i] === a && this.hi[i] === b) return false;
      i = (i + 1) & mask;
    }
    this.used[i] = 1;
    this.lo[i] = a;
    this.hi[i] = b;
    this.size++;
    return true;
  }
  private grow(): void {
    const ol = this.lo, oh = this.hi, ou = this.used, oc = this.cap;
    this.cap = oc * 2;
    this.lo = new Uint32Array(this.cap);
    this.hi = new Uint32Array(this.cap);
    this.used = new Uint8Array(this.cap);
    this.size = 0;
    for (let i = 0; i < oc; i++) if (ou[i]) this.insert(ol[i], oh[i]);
  }
}

interface ScanResult {
  objects_scanned: number;
  records_scanned: number;
  unique_event_ids: number;
  duplicate_in_sink: number;
  bad_lines: number;
  missing_objects: string[];
  aggregates: Map<string, { count: number; sum: number }>;
  truncated: boolean;
}

const REQUIRED = ["event_id", "device_id", "ts", "metric", "value", "unit", "level", "region"];

async function listCleanObjects(os: string, bucket: string, job: string): Promise<{ key: string }[]> {
  const out: { key: string }[] = [];
  let offset = 0;
  const prefix = `jobs/${job}/clean/`;
  for (;;) {
    const u = `${os}/buckets/${encodeURIComponent(bucket)}/objects?prefix=${encodeURIComponent(prefix)}&limit=200&offset=${offset}`;
    const j = await getOk(u);
    const objs: { key: string }[] = j?.objects ?? [];
    out.push(...objs);
    offset += objs.length;
    if (objs.length === 0 || offset >= (j?.total ?? 0)) break;
  }
  out.sort((a, b) => (a.key < b.key ? -1 : a.key > b.key ? 1 : 0));
  return out;
}

async function scanSink(os: string, bucket: string, job: string, limit: number | null, withAgg: boolean): Promise<ScanResult> {
  const objs = await listCleanObjects(os, bucket, job);
  const ids = new IdSet();
  const res: ScanResult = {
    objects_scanned: 0, records_scanned: 0, unique_event_ids: 0, duplicate_in_sink: 0, bad_lines: 0,
    missing_objects: [], aggregates: new Map(), truncated: false,
  };
  const handle = (line: string): void => {
    if (!line.trim()) return;
    let rec: any;
    try {
      rec = JSON.parse(line);
    } catch {
      res.bad_lines++;
      return;
    }
    if (rec === null || typeof rec !== "object" || REQUIRED.some((k) => !(k in rec)) || typeof rec.event_id !== "string") {
      res.bad_lines++;
      return;
    }
    res.records_scanned++;
    if (!ids.add(rec.event_id)) res.duplicate_in_sink++;
    if (withAgg && typeof rec.value === "number") {
      const k = `${rec.device_id}::${rec.metric}`;
      const a = res.aggregates.get(k);
      if (a) {
        a.count++;
        a.sum += rec.value;
      } else res.aggregates.set(k, { count: 1, sum: rec.value });
    }
  };
  for (const o of objs) {
    if (limit !== null && res.records_scanned >= limit) {
      res.truncated = true;
      break;
    }
    let r: Response;
    try {
      r = await fetch(`${os}/buckets/${encodeURIComponent(bucket)}/objects/${o.key.split("/").map(encodeURIComponent).join("/")}`, {
        signal: AbortSignal.timeout(60000),
      });
    } catch (e) {
      throw new NetError(`读取对象失败 ${o.key}: ${(e as Error).message}`);
    }
    if (r.status === 404) {
      res.missing_objects.push(o.key);
      continue;
    }
    if (r.status !== 200 || !r.body) throw new NetError(`HTTP ${r.status} 读取对象 ${o.key}`);
    res.objects_scanned++;
    const dec = new TextDecoder("utf-8");
    let tail = "";
    let stop = false;
    const reader = r.body.getReader();
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        tail += dec.decode(value, { stream: true });
        let nl: number;
        let start = 0;
        while ((nl = tail.indexOf("\n", start)) >= 0) {
          handle(tail.slice(start, nl));
          start = nl + 1;
          if (limit !== null && res.records_scanned >= limit) {
            stop = true;
            break;
          }
        }
        tail = tail.slice(start);
        if (stop) break;
      }
      if (!stop) {
        tail += dec.decode();
        if (tail) handle(tail);
      }
    } catch (e) {
      throw new NetError(`流读取中断 ${o.key}: ${(e as Error).message}`);
    } finally {
      if (stop) await reader.cancel().catch(() => undefined);
    }
    if (stop) {
      res.truncated = true;
      break;
    }
  }
  res.unique_event_ids = ids.size;
  return res;
}

function checkAggregates(scan: ScanResult, summary: any, issues: string[]): boolean {
  let ok = true;
  const sAgg: Record<string, any> = summary?.aggregates ?? {};
  for (const [k, a] of scan.aggregates) {
    const s = sAgg[k];
    if (!s) {
      ok = false;
      issues.push(`聚合缺失: ${k}`);
      continue;
    }
    if (s.count !== a.count) {
      ok = false;
      issues.push(`聚合 count 偏差 ${k}: summary=${s.count} sink=${a.count}`);
    }
    if (Math.abs(Number(s.sum) - a.sum) > 1e-3) {
      ok = false;
      issues.push(`聚合 sum 偏差 ${k}: summary=${s.sum} sink=${a.sum}`);
    }
  }
  for (const k of Object.keys(sAgg)) {
    if (!scan.aggregates.has(k)) {
      ok = false;
      issues.push(`summary 中存在落盘数据缺失的聚合: ${k}`);
    }
  }
  return ok;
}

function conservation(job: any, summary: any): { ok: boolean; issues: string[] } {
  const issues: string[] = [];
  const c = summary?.conservation ?? {};
  const total = Number(job.total_records), v = Number(job.valid_records), d = Number(job.duplicate_records), q = Number(job.dlq_records);
  let ok = true;
  if (total !== v + d + q) {
    ok = false;
    issues.push(`账目不守恒: total=${total} valid=${v} duplicate=${d} dlq=${q}`);
  }
  if (c.balanced === false) {
    ok = false;
    issues.push("summary.conservation.balanced=false");
  }
  if (c.total_records !== undefined && (c.total_records !== total || c.valid_records !== v || c.duplicate_records !== d || c.dlq_records !== q)) {
    ok = false;
    issues.push("job 与 summary 的账目计数不一致");
  }
  return { ok, issues };
}

// ----------------------------------------------------------------- verify
async function cmdVerify(opts: Opts): Promise<number> {
  const hub = normUrl(need(opts, "hub"), "hub");
  const os = normUrl(need(opts, "objectstore"), "objectstore");
  const job = need(opts, "job");
  const bucket = typeof opts["bucket"] === "string" ? (opts["bucket"] as string) : "streamforge";
  const format = fmtOpt(opts, ["json", "text"]);
  const full = opts["full"] === true;
  let sample: number | null = null;
  if (opts["sample"] !== undefined) {
    const s = String(opts["sample"]);
    if (!/^\d+$/.test(s) || Number(s) < 1) throw new UsageError("--sample 必须是正整数");
    sample = Number(s);
  }
  const sampling = sample !== null && !full;
  const jobInfo = await getOk(`${hub}/api/v1/jobs/${encodeURIComponent(job)}`);
  const summary = await getOk(`${hub}/api/v1/jobs/${encodeURIComponent(job)}/summary`);
  const issues: string[] = [];
  if (jobInfo.status !== "completed") issues.push(`作业未完成: status=${jobInfo.status}`);
  const cons = conservation(jobInfo, summary);
  issues.push(...cons.issues);
  const scan = await scanSink(os, bucket, job, sampling ? sample : null, full);
  if (scan.duplicate_in_sink > 0) issues.push(`落盘存在重复 event_id: ${scan.duplicate_in_sink} 条`);
  if (scan.bad_lines > 0) issues.push(`落盘存在损坏行: ${scan.bad_lines} 行`);
  for (const m of scan.missing_objects) issues.push(`对象缺失: ${m}`);
  if (!sampling) {
    if (scan.unique_event_ids !== Number(jobInfo.valid_records)) {
      issues.push(`落盘唯一记录数 ${scan.unique_event_ids} != valid_records ${jobInfo.valid_records}`);
    }
  }
  let aggOk = true;
  if (full) aggOk = checkAggregates(scan, summary, issues);
  const consistent = issues.length === 0;
  const out = {
    consistent, job_id: job, objects_scanned: scan.objects_scanned, records_scanned: scan.records_scanned,
    unique_event_ids: scan.unique_event_ids, duplicate_in_sink: scan.duplicate_in_sink,
    conservation_ok: cons.ok, aggregate_ok: aggOk, issues,
  };
  if (format === "json") console.log(JSON.stringify(out));
  else {
    console.log(`verify ${job}: ${consistent ? "一致" : "不一致"}  对象 ${out.objects_scanned}  记录 ${out.records_scanned}  唯一 ${out.unique_event_ids}  重复 ${out.duplicate_in_sink}`);
    for (const i of issues) console.log(` - ${i}`);
  }
  return consistent ? 0 : 5;
}

// --------------------------------------------------------------- diagnose
async function cmdDiagnose(opts: Opts): Promise<number> {
  const hub = normUrl(need(opts, "hub"), "hub");
  const os = normUrl(need(opts, "objectstore"), "objectstore");
  const job = need(opts, "job");
  const bucket = typeof opts["bucket"] === "string" ? (opts["bucket"] as string) : "streamforge";
  const outPath = need(opts, "out");
  fmtOpt(opts, ["ndjson"]);
  const t0 = Date.now();

  const toStdout = outPath === "-";
  let ws: fs.WriteStream | null = null;
  if (!toStdout) {
    try {
      ws = fs.createWriteStream(outPath, { encoding: "utf-8" });
      await new Promise<void>((res, rej) => {
        ws!.once("open", () => res());
        ws!.once("error", rej);
      });
    } catch (e) {
      throw new UsageError(`无法写入输出文件 ${outPath}: ${(e as Error).message}`);
    }
  }
  let lines = 0;
  const emit = async (obj: unknown): Promise<void> => {
    const s = JSON.stringify(obj) + "\n";
    lines++;
    const stream: NodeJS.WritableStream = toStdout ? process.stdout : ws!;
    if (!stream.write(s)) await new Promise<void>((res) => stream.once("drain", () => res()));
  };

  const jobInfo = await getOk(`${hub}/api/v1/jobs/${encodeURIComponent(job)}`);
  const summary = await getOk(`${hub}/api/v1/jobs/${encodeURIComponent(job)}/summary`);
  const health = await getOk(`${hub}/health`);
  await emit({ type: "header", job_id: job, generated_at: new Date().toISOString(), job_status: jobInfo.status, hub_status: health?.status });
  for (const a of Object.values<any>(summary?.aggregates ?? {})) {
    await emit({ type: "device_summary", device_id: a.device_id, metric: a.metric, count: a.count, min: a.min, max: a.max, avg: a.avg });
  }
  let dlqEmitted = 0;
  for (let offset = 0; ; ) {
    const page = await getOk(`${hub}/api/v1/jobs/${encodeURIComponent(job)}/dlq?limit=500&offset=${offset}`);
    const items: any[] = page?.items ?? [];
    for (const d of items) {
      await emit({ type: "dlq_record", dlq_id: d.dlq_id, stage: d.stage, error_code: d.error_code, source_file: d.source_file, source_offset: d.source_offset });
      dlqEmitted++;
    }
    offset += items.length;
    if (items.length === 0 || offset >= Number(page?.total ?? 0)) break;
  }
  const anomalies: { code: string; message: string }[] = [];
  const cons = conservation(jobInfo, summary);
  for (const i of cons.issues) anomalies.push({ code: "CONSERVATION_MISMATCH", message: i });
  if (jobInfo.status !== "completed") anomalies.push({ code: "JOB_NOT_COMPLETED", message: `status=${jobInfo.status}` });
  if (Number(jobInfo.corrupt_frames) > 0) anomalies.push({ code: "CORRUPT_FRAMES", message: `检测到 ${jobInfo.corrupt_frames} 个损坏帧` });
  const scan = await scanSink(os, bucket, job, null, true);
  if (scan.duplicate_in_sink > 0) anomalies.push({ code: "SINK_DUPLICATE", message: `落盘存在 ${scan.duplicate_in_sink} 条重复 event_id` });
  if (scan.bad_lines > 0) anomalies.push({ code: "SINK_BAD_LINES", message: `落盘存在 ${scan.bad_lines} 行损坏记录` });
  for (const m of scan.missing_objects) anomalies.push({ code: "OBJECT_MISSING", message: m });
  if (scan.duplicate_in_sink === 0 && scan.unique_event_ids !== Number(jobInfo.valid_records)) {
    anomalies.push({ code: "RECORD_COUNT_MISMATCH", message: `落盘唯一记录 ${scan.unique_event_ids} != valid_records ${jobInfo.valid_records}` });
  }
  const aggIssues: string[] = [];
  if (!checkAggregates(scan, summary, aggIssues)) for (const i of aggIssues.slice(0, 50)) anomalies.push({ code: "AGGREGATE_MISMATCH", message: i });
  for (const a of anomalies) await emit({ type: "anomaly", code: a.code, message: a.message });
  const consistent = anomalies.every((a) => a.code === "CORRUPT_FRAMES");
  await emit({ type: "footer", total_lines: lines + 1, dlq_emitted: dlqEmitted, consistent, duration_ms: Date.now() - t0 });
  if (ws) {
    await new Promise<void>((res, rej) => {
      ws!.once("error", rej);
      ws!.end(() => res());
    });
  }
  return 0;
}

// ------------------------------------------------------------------ main
async function main(): Promise<number> {
  const argv = process.argv.slice(2);
  try {
    if (argv.length === 0) throw new UsageError("缺少子命令（status | dlq replay | verify | diagnose）");
    const cmd = argv[0];
    let rest = argv.slice(1);
    let name = cmd;
    if (cmd === "dlq") {
      if (rest[0] !== "replay") throw new UsageError("未知子命令: dlq " + (rest[0] ?? ""));
      name = "dlq replay";
      rest = rest.slice(1);
    }
    if (!["status", "dlq replay", "verify", "diagnose"].includes(name)) throw new UsageError(`未知子命令: ${cmd}`);
    const { pos, opts } = parseArgs(rest);
    if (pos.length > 0) throw new UsageError(`多余的位置参数: ${pos.join(" ")}`);
    if (opts["tenant"] !== undefined) {
      const t = String(opts["tenant"]);
      if (!/^[A-Za-z0-9._-]{1,64}$/.test(t)) throw new UsageError("--tenant 必须匹配 ^[A-Za-z0-9._-]{1,64}$");
      tenantId = t;
    }
    switch (name) {
      case "status": return await cmdStatus(opts);
      case "dlq replay": return await cmdReplay(opts);
      case "verify": return await cmdVerify(opts);
      default: return await cmdDiagnose(opts);
    }
  } catch (e) {
    if (e instanceof UsageError) {
      console.error(`参数错误: ${e.message}`);
      return 2;
    }
    if (e instanceof NetError) {
      console.error(`网络/HTTP 异常: ${e.message}`);
      return 4;
    }
    console.error(`未预期错误: ${(e as Error).message}`);
    return 4;
  }
}

process.exitCode = await main();
