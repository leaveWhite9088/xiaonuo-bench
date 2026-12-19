#!/usr/bin/env node
/**
 * StreamForge 运维与诊断 CLI（Node 24 原生 TypeScript，零依赖）。
 * 子命令：status / dlq replay / verify / diagnose
 * 退出码：0 成功 | 2 参数错误 | 3 degraded | 4 网络或 HTTP 异常 | 5 核验不一致
 */
import { createWriteStream } from "node:fs";
import type { WriteStream } from "node:fs";

type Flags = Record<string, string | boolean>;

class CliError extends Error {
  code: number;
  constructor(code: number, message: string) {
    super(message);
    this.code = code;
  }
}

let TENANT = "default";

const BOOL_FLAGS = new Set(["dry-run", "full", "help"]);

function parseArgs(argv: string[]): { positional: string[]; flags: Flags } {
  const positional: string[] = [];
  const flags: Flags = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a.startsWith("--") && a.length > 2) {
      let name = a.slice(2);
      const eq = name.indexOf("=");
      if (eq >= 0) {
        flags[name.slice(0, eq)] = name.slice(eq + 1);
        continue;
      }
      if (BOOL_FLAGS.has(name)) {
        flags[name] = true;
        continue;
      }
      const next = argv[i + 1];
      if (next === undefined || (next.startsWith("--") && next.length > 2)) {
        throw new CliError(2, `参数 --${name} 缺少取值`);
      }
      flags[name] = next;
      i++;
    } else {
      positional.push(a);
    }
  }
  return { positional, flags };
}

function reqStr(flags: Flags, name: string): string {
  const v = flags[name];
  if (typeof v !== "string" || v.trim() === "") throw new CliError(2, `缺少必填参数 --${name}`);
  return v;
}

function optStr(flags: Flags, name: string, def: string): string {
  const v = flags[name];
  if (v === undefined) return def;
  if (typeof v !== "string") throw new CliError(2, `参数 --${name} 需要取值`);
  return v;
}

function fmtOf(flags: Flags, def: string, allowed: string[]): string {
  const f = optStr(flags, "format", def);
  if (!allowed.includes(f)) throw new CliError(2, `--format 仅支持 ${allowed.join("|")}`);
  return f;
}

function baseUrl(raw: string, name: string): string {
  let u: URL;
  try {
    u = new URL(raw);
  } catch {
    throw new CliError(2, `--${name} 不是合法 URL: ${raw}`);
  }
  if (u.protocol !== "http:" && u.protocol !== "https:") throw new CliError(2, `--${name} 必须是 http(s) URL`);
  return raw.replace(/\/+$/, "");
}

async function http(method: string, url: string, body?: unknown, timeoutMs = 30000): Promise<Response> {
  try {
    return await fetch(url, {
      method,
      headers: body !== undefined
        ? { "content-type": "application/json", "x-tenant-id": TENANT }
        : { "x-tenant-id": TENANT },
      body: body !== undefined ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch (e) {
    throw new CliError(4, `网络不可达: ${method} ${url}: ${(e as Error).message}`);
  }
}

async function getJson(url: string, expect404 = false): Promise<any> {
  const r = await http("GET", url);
  if (!r.ok) {
    const t = await r.text().catch(() => "");
    throw new CliError(4, `HTTP ${r.status}: GET ${url} ${t.slice(0, 200)}`);
  }
  try {
    return await r.json();
  } catch {
    throw new CliError(4, `响应不是合法 JSON: GET ${url}`);
  }
}

/** 流式按行读取响应体，仅缓冲一行。 */
async function* readLines(r: Response, url: string): AsyncGenerator<string> {
  if (!r.body) return;
  const dec = new TextDecoder("utf-8");
  let carry = "";
  try {
    for await (const chunk of r.body as unknown as AsyncIterable<Uint8Array>) {
      carry += dec.decode(chunk, { stream: true });
      let idx: number;
      while ((idx = carry.indexOf("\n")) >= 0) {
        const line = carry.slice(0, idx);
        carry = carry.slice(idx + 1);
        yield line;
      }
    }
    carry += dec.decode();
    if (carry.length > 0) yield carry;
  } catch (e) {
    throw new CliError(4, `读取对象流失败: ${url}: ${(e as Error).message}`);
  }
}

function encKey(key: string): string {
  return key.split("/").map(encodeURIComponent).join("/");
}

/** 64-bit 近似指纹的开放寻址集合，内存约 16B/元素（避免保存大量字符串）。 */
class HashSet64 {
  private slots: Float64Array;
  private mask: number;
  size = 0;
  constructor() {
    this.slots = new Float64Array(1 << 16);
    this.mask = (1 << 16) - 1;
  }
  private static hash(s: string): number {
    let h1 = 0xdeadbeef;
    let h2 = 0x41c6ce57;
    for (let i = 0; i < s.length; i++) {
      const ch = s.charCodeAt(i);
      h1 = Math.imul(h1 ^ ch, 2654435761);
      h2 = Math.imul(h2 ^ ch, 1597334677);
    }
    h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507) ^ Math.imul(h2 ^ (h2 >>> 13), 3266489909);
    h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507) ^ Math.imul(h1 ^ (h1 >>> 13), 3266489909);
    const v = 4294967296 * (2097151 & h2) + (h1 >>> 0);
    return v === 0 ? 1 : v;
  }
  /** 返回 true 表示新增，false 表示已存在。 */
  add(s: string): boolean {
    if ((this.size + 1) * 2 > this.slots.length) this.grow();
    const h = HashSet64.hash(s);
    let i = Number(h % (this.mask + 1));
    for (;;) {
      const cur = this.slots[i];
      if (cur === 0) {
        this.slots[i] = h;
        this.size++;
        return true;
      }
      if (cur === h) return false;
      i = (i + 1) & this.mask;
    }
  }
  private grow(): void {
    const old = this.slots;
    this.slots = new Float64Array(old.length * 2);
    this.mask = this.slots.length - 1;
    for (let k = 0; k < old.length; k++) {
      const h = old[k];
      if (h === 0) continue;
      let i = Number(h % (this.mask + 1));
      while (this.slots[i] !== 0) i = (i + 1) & this.mask;
      this.slots[i] = h;
    }
  }
}

interface ScanResult {
  objects_scanned: number;
  records_scanned: number;
  unique_event_ids: number;
  duplicate_in_sink: number;
  corrupt_lines: number;
  aggs: Map<string, { count: number; sum: number; min: number; max: number }>;
  stopped_early: boolean;
}

async function scanSink(
  os: string,
  bucket: string,
  jobId: string,
  limitRecords: number | null,
  wantAggs: boolean,
): Promise<ScanResult> {
  const prefix = `jobs/${jobId}/clean/`;
  const res: ScanResult = {
    objects_scanned: 0, records_scanned: 0, unique_event_ids: 0, duplicate_in_sink: 0,
    corrupt_lines: 0, aggs: new Map(), stopped_early: false,
  };
  const ids = new HashSet64();
  const keys: string[] = [];
  let offset = 0;
  for (;;) {
    const page = await getJson(
      `${os}/buckets/${encodeURIComponent(bucket)}/objects?prefix=${encodeURIComponent(prefix)}&limit=200&offset=${offset}`,
    );
    const objs: any[] = Array.isArray(page.objects) ? page.objects : [];
    for (const o of objs) if (typeof o.key === "string" && o.key.startsWith(prefix)) keys.push(o.key);
    offset += objs.length;
    if (objs.length === 0 || offset >= (page.total ?? 0)) break;
  }
  keys.sort();
  outer: for (const key of keys) {
    const url = `${os}/buckets/${encodeURIComponent(bucket)}/objects/${encKey(key)}`;
    const r = await http("GET", url, undefined, 120000);
    if (!r.ok) {
      res.objects_scanned++;
      throw new CliError(4, `HTTP ${r.status}: GET ${url}`);
    }
    res.objects_scanned++;
    for await (const line of readLines(r, url)) {
      if (line.trim() === "") continue;
      let rec: any;
      try {
        rec = JSON.parse(line);
      } catch {
        res.corrupt_lines++;
        res.records_scanned++;
        continue;
      }
      res.records_scanned++;
      const eid = rec && typeof rec.event_id === "string" ? rec.event_id : null;
      if (eid === null) {
        res.corrupt_lines++;
      } else if (ids.add(eid)) {
        res.unique_event_ids++;
      } else {
        res.duplicate_in_sink++;
      }
      if (wantAggs && rec && typeof rec.value === "number") {
        const k = `${rec.device_id}::${rec.metric}`;
        const a = res.aggs.get(k);
        if (a === undefined) res.aggs.set(k, { count: 1, sum: rec.value, min: rec.value, max: rec.value });
        else {
          a.count++;
          a.sum += rec.value;
          if (rec.value < a.min) a.min = rec.value;
          if (rec.value > a.max) a.max = rec.value;
        }
      }
      if (limitRecords !== null && res.records_scanned >= limitRecords) {
        res.stopped_early = true;
        try {
          await r.body?.cancel();
        } catch {
          /* ignore */
        }
        break outer;
      }
    }
  }
  return res;
}

function out(obj: unknown): void {
  process.stdout.write(JSON.stringify(obj) + "\n");
}

// ----------------------------------------------------------------- status
async function cmdStatus(flags: Flags): Promise<number> {
  const hub = baseUrl(reqStr(flags, "hub"), "hub");
  const format = fmtOf(flags, "json", ["json", "text"]);
  const health = await getJson(`${hub}/health`);
  const metrics = await getJson(`${hub}/api/v1/metrics`);
  const bad: string[] = [];
  if (health?.status !== "ok") bad.push(`health.status=${health?.status}`);
  for (const [k, v] of Object.entries(health?.components ?? {})) if (v !== "ok") bad.push(`health.${k}=${String(v)}`);
  for (const [k, v] of Object.entries<any>(metrics?.components ?? {})) {
    if (v?.status !== "ok") bad.push(`metrics.${k}=${String(v?.status)}`);
  }
  if (format === "json") {
    out({ health, metrics });
  } else {
    const lines = [
      `Hub 状态: ${health?.status}  运行 ${health?.uptime_sec}s`,
      `组件: ${Object.entries(health?.components ?? {}).map(([k, v]) => `${k}=${v}`).join(" ")}`,
      `队列: ${metrics?.queue_depth}/${metrics?.queue_capacity}  活跃作业: ${metrics?.active_jobs}  完成: ${metrics?.completed_jobs}  失败: ${metrics?.failed_jobs}`,
      `降级模式: ${metrics?.degraded_mode}`,
    ];
    if (bad.length) lines.push(`异常: ${bad.join(", ")}`);
    process.stdout.write(lines.join("\n") + "\n");
  }
  return bad.length ? 3 : 0;
}

// ----------------------------------------------------------------- dlq replay
async function cmdReplay(flags: Flags): Promise<number> {
  const hub = baseUrl(reqStr(flags, "hub"), "hub");
  const job = reqStr(flags, "job");
  const format = fmtOf(flags, "json", ["json", "text"]);
  const body: Record<string, unknown> = {};
  if (flags["error-code"] !== undefined) body.error_code = optStr(flags, "error-code", "");
  if (flags["stage"] !== undefined) body.stage = optStr(flags, "stage", "");
  if (flags["dry-run"] === true) body.dry_run = true;
  if (flags["fix"] !== undefined) {
    let fx: unknown;
    try {
      fx = JSON.parse(optStr(flags, "fix", ""));
    } catch {
      throw new CliError(2, "--fix 不是合法 JSON");
    }
    if (fx === null || typeof fx !== "object" || Array.isArray(fx)) throw new CliError(2, "--fix 必须是 JSON 对象");
    body.override_fixes = fx;
  }
  const r = await http("POST", `${hub}/api/v1/jobs/${encodeURIComponent(job)}/dlq/replay`, body);
  const txt = await r.text();
  if (!r.ok) throw new CliError(4, `HTTP ${r.status}: ${txt.slice(0, 300)}`);
  let res: any;
  try {
    res = JSON.parse(txt);
  } catch {
    throw new CliError(4, "重放响应不是合法 JSON");
  }
  if (format === "json") out(res);
  else {
    process.stdout.write(
      `作业 ${res.job_id}: 匹配 ${res.matched}, 重放 ${res.replayed}, 修复 ${res.resolved}, 仍失败 ${res.still_failed}, ` +
        `已重放跳过 ${res.skipped_already_replayed}${res.dry_run ? " (dry-run)" : ""}\n`,
    );
  }
  return 0;
}

// ----------------------------------------------------------------- verify
async function cmdVerify(flags: Flags): Promise<number> {
  const hub = baseUrl(reqStr(flags, "hub"), "hub");
  const os = baseUrl(reqStr(flags, "objectstore"), "objectstore");
  const job = reqStr(flags, "job");
  const bucket = optStr(flags, "bucket", "streamforge");
  const format = fmtOf(flags, "json", ["json", "text"]);
  const full = flags["full"] === true;
  let sample: number | null = null;
  if (flags["sample"] !== undefined) {
    const s = optStr(flags, "sample", "");
    if (!/^[0-9]+$/.test(s) || Number(s) < 1) throw new CliError(2, "--sample 必须是正整数");
    sample = Number(s);
  }
  const j = await getJson(`${hub}/api/v1/jobs/${encodeURIComponent(job)}`);
  const sm = await getJson(`${hub}/api/v1/jobs/${encodeURIComponent(job)}/summary`);
  const issues: string[] = [];
  if (j.status !== "completed") issues.push(`作业状态为 ${j.status}，非 completed`);
  const conservationOk =
    j.total_records === j.valid_records + j.duplicate_records + j.dlq_records &&
    sm?.conservation?.balanced !== false &&
    sm?.conservation?.total_records === j.total_records &&
    sm?.conservation?.valid_records === j.valid_records;
  if (!conservationOk) {
    issues.push(
      `账目不守恒: total=${j.total_records} valid=${j.valid_records} dup=${j.duplicate_records} dlq=${j.dlq_records}`,
    );
  }
  const partial = sample !== null && !full;
  const scan = await scanSink(os, bucket, job, partial ? sample : null, full && !partial);
  if (scan.duplicate_in_sink > 0) issues.push(`对象存储中存在 ${scan.duplicate_in_sink} 条重复 event_id`);
  if (scan.corrupt_lines > 0) issues.push(`存在 ${scan.corrupt_lines} 条损坏或缺少 event_id 的行`);
  if (scan.objects_scanned === 0 && j.valid_records > 0) issues.push("未找到任何洁净分片对象");
  if (!partial && scan.unique_event_ids !== j.valid_records) {
    issues.push(`唯一记录数 ${scan.unique_event_ids} != valid_records ${j.valid_records}`);
  }
  let aggregateOk = true;
  if (full && !partial) {
    const expect: Record<string, any> = sm?.aggregates ?? {};
    const keys = new Set<string>([...Object.keys(expect), ...scan.aggs.keys()]);
    for (const k of keys) {
      const e = expect[k];
      const a = scan.aggs.get(k);
      if (!e || !a) {
        aggregateOk = false;
        issues.push(`聚合键 ${k} 在 summary 与对象存储间不一致`);
        continue;
      }
      const tol = Math.max(1e-3, Math.abs(a.sum) * 1e-9);
      if (e.count !== a.count || Math.abs(Number(e.sum) - a.sum) > tol) {
        aggregateOk = false;
        issues.push(`聚合偏差 ${k}: summary count=${e.count} sum=${e.sum}, 实际 count=${a.count} sum=${a.sum}`);
      }
    }
  }
  const consistent = issues.length === 0;
  const result = {
    consistent,
    job_id: job,
    objects_scanned: scan.objects_scanned,
    records_scanned: scan.records_scanned,
    unique_event_ids: scan.unique_event_ids,
    duplicate_in_sink: scan.duplicate_in_sink,
    conservation_ok: conservationOk,
    aggregate_ok: aggregateOk,
    issues,
  };
  if (format === "json") out(result);
  else {
    process.stdout.write(
      `核验 ${job}: ${consistent ? "一致" : "不一致"}\n` +
        `对象 ${scan.objects_scanned}, 记录 ${scan.records_scanned}, 唯一 ${scan.unique_event_ids}, 重复 ${scan.duplicate_in_sink}\n` +
        `守恒 ${conservationOk}, 聚合 ${aggregateOk}\n` +
        (issues.length ? issues.map((i) => ` - ${i}`).join("\n") + "\n" : ""),
    );
  }
  return consistent ? 0 : 5;
}

// ----------------------------------------------------------------- diagnose
class LineWriter {
  private ws: WriteStream | null;
  lines = 0;
  constructor(target: string) {
    this.ws = target === "-" ? null : createWriteStream(target, { encoding: "utf-8" });
  }
  async write(obj: unknown): Promise<void> {
    const s = JSON.stringify(obj) + "\n";
    this.lines++;
    if (this.ws === null) {
      if (!process.stdout.write(s)) await new Promise<void>((res) => process.stdout.once("drain", () => res()));
    } else if (!this.ws.write(s)) {
      await new Promise<void>((res) => this.ws!.once("drain", () => res()));
    }
  }
  async close(): Promise<void> {
    if (this.ws === null) return;
    const ws = this.ws;
    await new Promise<void>((res, rej) => {
      ws.once("error", rej);
      ws.end(() => res());
    });
  }
}

async function cmdDiagnose(flags: Flags): Promise<number> {
  const hub = baseUrl(reqStr(flags, "hub"), "hub");
  const os = baseUrl(reqStr(flags, "objectstore"), "objectstore");
  const job = reqStr(flags, "job");
  const bucket = optStr(flags, "bucket", "streamforge");
  const target = reqStr(flags, "out");
  fmtOf(flags, "ndjson", ["ndjson"]);
  const t0 = Date.now();
  const health = await getJson(`${hub}/health`);
  const j = await getJson(`${hub}/api/v1/jobs/${encodeURIComponent(job)}`);
  const sm = await getJson(`${hub}/api/v1/jobs/${encodeURIComponent(job)}/summary`);
  const w = new LineWriter(target);
  try {
    await w.write({
      type: "header", job_id: job, generated_at: new Date().toISOString(),
      job_status: j.status, hub_status: health?.status,
    });
    const aggs: Record<string, any> = sm?.aggregates ?? {};
    for (const k of Object.keys(aggs).sort()) {
      const a = aggs[k];
      await w.write({
        type: "device_summary", device_id: a.device_id, metric: a.metric,
        count: a.count, min: a.min, max: a.max, avg: a.avg,
      });
    }
    let dlqEmitted = 0;
    let offset = 0;
    for (;;) {
      const page = await getJson(
        `${hub}/api/v1/jobs/${encodeURIComponent(job)}/dlq?limit=500&offset=${offset}`,
      );
      const items: any[] = Array.isArray(page.items) ? page.items : [];
      for (const d of items) {
        await w.write({
          type: "dlq_record", dlq_id: d.dlq_id, stage: d.stage, error_code: d.error_code,
          source_file: d.source_file, source_offset: d.source_offset,
        });
        dlqEmitted++;
      }
      offset += items.length;
      if (items.length === 0 || offset >= (page.total ?? 0)) break;
    }
    const anomalies: Array<{ code: string; message: string }> = [];
    const scan = await scanSink(os, bucket, job, null, false);
    if (scan.duplicate_in_sink > 0) {
      anomalies.push({ code: "SINK_DUPLICATE", message: `对象存储中存在 ${scan.duplicate_in_sink} 条重复 event_id` });
    }
    if (scan.corrupt_lines > 0) {
      anomalies.push({ code: "SINK_CORRUPT_LINE", message: `对象存储中存在 ${scan.corrupt_lines} 条损坏行` });
    }
    if (scan.unique_event_ids !== j.valid_records) {
      anomalies.push({
        code: "SINK_COUNT_MISMATCH",
        message: `落盘唯一记录 ${scan.unique_event_ids} != valid_records ${j.valid_records}`,
      });
    }
    if (j.total_records !== j.valid_records + j.duplicate_records + j.dlq_records) {
      anomalies.push({ code: "CONSERVATION_IMBALANCE", message: "total_records != valid + duplicate + dlq" });
    }
    if (dlqEmitted !== j.dlq_records) {
      anomalies.push({ code: "DLQ_COUNT_MISMATCH", message: `死信列表 ${dlqEmitted} 条 != dlq_records ${j.dlq_records}` });
    }
    if (j.status !== "completed") {
      anomalies.push({ code: "JOB_NOT_COMPLETED", message: `作业状态为 ${j.status}` });
    }
    const consistent = anomalies.length === 0;
    if ((j.corrupt_frames ?? 0) > 0) {
      anomalies.push({ code: "CORRUPT_FRAMES", message: `输入中检测到 ${j.corrupt_frames} 个损坏帧（已重同步跳过）` });
    }
    for (const a of anomalies) await w.write({ type: "anomaly", code: a.code, message: a.message });
    await w.write({
      type: "footer", total_lines: w.lines + 1, dlq_emitted: dlqEmitted, consistent,
      duration_ms: Date.now() - t0,
    });
  } finally {
    await w.close();
  }
  return 0;
}

async function main(): Promise<number> {
  const { positional, flags } = parseArgs(process.argv.slice(2));
  const cmd = positional[0];
  if (flags["tenant"] !== undefined) {
    const t = flags["tenant"];
    if (typeof t !== "string" || !/^[A-Za-z0-9._-]{1,64}$/.test(t)) throw new CliError(2, "--tenant 非法（需匹配 [A-Za-z0-9._-]{1,64}）");
    TENANT = t;
  }
  if (cmd === undefined) throw new CliError(2, "缺少子命令: status | dlq replay | verify | diagnose");
  switch (cmd) {
    case "status":
      return cmdStatus(flags);
    case "dlq":
      if (positional[1] !== "replay") throw new CliError(2, `未知 dlq 子命令: ${positional[1] ?? "<空>"}`);
      return cmdReplay(flags);
    case "verify":
      return cmdVerify(flags);
    case "diagnose":
      return cmdDiagnose(flags);
    default:
      throw new CliError(2, `未知子命令: ${cmd}`);
  }
}

main().then(
  (code) => {
    process.exitCode = code;
  },
  (e) => {
    if (e instanceof CliError) {
      process.stderr.write(`sfctl: ${e.message}\n`);
      process.exitCode = e.code;
    } else {
      process.stderr.write(`sfctl: 未预期错误: ${(e as Error).stack ?? e}\n`);
      process.exitCode = 4;
    }
  },
);
