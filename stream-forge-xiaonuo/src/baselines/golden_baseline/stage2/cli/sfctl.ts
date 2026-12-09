#!/usr/bin/env node
/**
 * 模块四（Stage 2 黄金基线 · xiaonuo-v5.0）：StreamForge 多租户运维与诊断 CLI（Node 24 原生 TypeScript，node:http 零 undici 轻量流式扫描）。
 */

import * as fs from "node:fs";
import * as http from "node:http";
import * as https from "node:https";
import type { Writable } from "node:stream";
import { StringDecoder } from "node:string_decoder";

interface HealthResponse {
  status: string;
  components: Record<string, string>;
  uptime_sec?: number;
}

interface JobResponse {
  job_id: string;
  tenant_id?: string;
  status: string;
  total_records: number;
  valid_records: number;
  duplicate_records: number;
  dlq_records: number;
  corrupt_frames?: number;
}

interface AggregateEntry {
  device_id: string;
  metric: string;
  unit?: string;
  count: number;
  min: number;
  max: number;
  sum: number;
  avg: number;
}

interface SummaryResponse {
  job_id: string;
  tenant_id?: string;
  status: string;
  conservation: {
    total_records: number;
    valid_records: number;
    duplicate_records: number;
    dlq_records: number;
    balanced: boolean;
  };
  aggregates: Record<string, AggregateEntry>;
}

interface CleanRecord {
  event_id: string;
  device_id: string;
  ts: string;
  metric: string;
  value: number;
  tenant_id?: string;
}

interface ObjectListResponse {
  total: number;
  objects: Array<{ key: string; size: number; etag?: string }>;
}

interface DlqPageResponse {
  job_id: string;
  total: number;
  offset: number;
  limit: number;
  items: Array<Record<string, unknown>>;
}

interface VerifyResult {
  consistent: boolean;
  job_id: string;
  tenant_id: string;
  objects_scanned: number;
  records_scanned: number;
  unique_event_ids: number;
  duplicate_in_sink: number;
  conservation_ok: boolean;
  aggregate_ok: boolean;
  issues: string[];
}

const httpAgent = new http.Agent({ keepAlive: true, maxSockets: 16 });
const httpsAgent = new https.Agent({ keepAlive: true, maxSockets: 16 });
const EVENT_ID_KEY_BUF = Buffer.from('"event_id":"', "ascii");

function parseFlags(argv: string[]): { flags: Map<string, string | boolean>; positionals: string[] } {
  const flags = new Map<string, string | boolean>();
  const positionals: string[] = [];
  for (let i = 0; i < argv.length; i++) {
    const tok = argv[i];
    if (tok.startsWith("--")) {
      const eq = tok.indexOf("=");
      if (eq > 2) {
        flags.set(tok.slice(2, eq), tok.slice(eq + 1));
      } else {
        const key = tok.slice(2);
        const next = argv[i + 1];
        if (next !== undefined && !next.startsWith("--")) {
          flags.set(key, next);
          i++;
        } else {
          flags.set(key, true);
        }
      }
    } else {
      positionals.push(tok);
    }
  }
  return { flags, positionals };
}

function getStrFlag(flags: Map<string, string | boolean>, name: string): string | undefined {
  const v = flags.get(name);
  return typeof v === "string" && v.length > 0 ? v : undefined;
}

function getBoolFlag(flags: Map<string, string | boolean>, name: string): boolean {
  const v = flags.get(name);
  return v === true || v === "true" || v === "1";
}

function tenantHeaders(tenant: string, extra?: Record<string, string>): Record<string, string> {
  return { ...(extra ?? {}), "X-Tenant-ID": tenant };
}

function httpJson<T>(
  urlStr: string,
  opts?: { method?: string; headers?: Record<string, string>; body?: string },
  timeoutMs = 10000,
): Promise<{ status: number; data: T }> {
  return new Promise((resolve, reject) => {
    const u = new URL(urlStr);
    const mod = u.protocol === "https:" ? https : http;
    const req = mod.request(
      u,
      {
        method: opts?.method ?? "GET",
        headers: opts?.headers,
        agent: u.protocol === "https:" ? httpsAgent : httpAgent,
        timeout: timeoutMs,
      },
      (res) => {
        const chunks: Buffer[] = [];
        res.on("data", (c: Buffer) => chunks.push(c));
        res.on("end", () => {
          const text = Buffer.concat(chunks).toString("utf-8");
          try {
            const data = (text.trim() ? JSON.parse(text) : {}) as T;
            resolve({ status: res.statusCode ?? 0, data });
          } catch (e) {
            reject(e);
          }
        });
        res.on("error", reject);
      },
    );
    req.on("timeout", () => {
      req.destroy(new Error(`Request timeout (${timeoutMs}ms)`));
    });
    req.on("error", reject);
    if (opts?.body !== undefined) {
      req.write(opts.body);
    }
    req.end();
  });
}

function streamObjectLines(
  urlStr: string,
  onLine: (line: string) => boolean,
  timeoutMs = 30000,
): Promise<void> {
  return new Promise((resolve, reject) => {
    const u = new URL(urlStr);
    const mod = u.protocol === "https:" ? https : http;
    let settled = false;
    const done = (err?: Error) => {
      if (settled) return;
      settled = true;
      if (err) reject(err);
      else resolve();
    };
    const req = mod.request(
      u,
      {
        method: "GET",
        agent: u.protocol === "https:" ? httpsAgent : httpAgent,
        timeout: timeoutMs,
      },
      (res) => {
        if ((res.statusCode ?? 0) !== 200) {
          res.resume();
          done(new Error(`ObjectStore GET HTTP ${res.statusCode}`));
          return;
        }
        const decoder = new StringDecoder("utf8");
        let carry = "";
        let stoppedEarly = false;
        res.on("data", (chunk: Buffer) => {
          if (stoppedEarly) return;
          carry += decoder.write(chunk);
          let start = 0;
          let nl = carry.indexOf("\n", start);
          while (nl >= 0) {
            const line = carry.slice(start, nl);
            start = nl + 1;
            if (onLine(line)) {
              stoppedEarly = true;
              req.destroy();
              res.destroy();
              done();
              return;
            }
            nl = carry.indexOf("\n", start);
          }
          carry = start > 0 ? carry.slice(start) : carry;
        });
        res.on("end", () => {
          if (!stoppedEarly) {
            carry += decoder.end();
            if (carry.trim()) {
              onLine(carry);
            }
            done();
          }
        });
        res.on("error", (err) => {
          if (stoppedEarly) done();
          else done(err);
        });
      },
    );
    req.on("timeout", () => req.destroy(new Error(`Stream timeout (${timeoutMs}ms)`)));
    req.on("error", (err) => done(err));
    req.end();
  });
}

async function listAllObjects(osUrl: string, bucket: string, prefix: string): Promise<Array<{ key: string; size: number }>> {
  const base = osUrl.replace(/\/+$/, "");
  const out: Array<{ key: string; size: number }> = [];
  let offset = 0;
  while (true) {
    const q = new URLSearchParams({ prefix, limit: "500", offset: String(offset) });
    const { status, data } = await httpJson<ObjectListResponse>(`${base}/buckets/${bucket}/objects?${q.toString()}`);
    if (status !== 200) {
      throw new Error(`ObjectStore list HTTP ${status}`);
    }
    const batch = data.objects ?? [];
    out.push(...batch);
    if (out.length >= (data.total ?? 0) || batch.length === 0) {
      break;
    }
    offset += batch.length;
  }
  return out;
}

async function writeLine(stream: Writable, line: string): Promise<void> {
  if (!stream.write(line + "\n")) {
    await new Promise<void>((resolve) => stream.once("drain", resolve));
  }
}

function streamObjectBufferLines(
  urlStr: string,
  onBufferLine: (buf: Buffer, start: number, end: number) => boolean,
  timeoutMs = 30000,
): Promise<void> {
  return new Promise((resolve, reject) => {
    const u = new URL(urlStr);
    const mod = u.protocol === "https:" ? https : http;
    let settled = false;
    const done = (err?: Error) => {
      if (settled) return;
      settled = true;
      if (err) reject(err);
      else resolve();
    };
    const req = mod.request(
      u,
      {
        method: "GET",
        agent: u.protocol === "https:" ? httpsAgent : httpAgent,
        timeout: timeoutMs,
      },
      (res) => {
        if ((res.statusCode ?? 0) !== 200) {
          res.resume();
          done(new Error(`ObjectStore GET HTTP ${res.statusCode}`));
          return;
        }
        let carry: Buffer | null = null;
        let stoppedEarly = false;
        const stopEarly = () => {
          stoppedEarly = true;
          req.destroy();
          res.destroy();
          done();
        };
        res.on("data", (chunk: Buffer) => {
          if (stoppedEarly || chunk.length === 0) return;
          const work = carry ? Buffer.concat([carry, chunk]) : chunk;
          carry = null;
          let start = 0;
          let nl = work.indexOf(10, start);
          while (nl >= 0) {
            let end = nl;
            if (end > start && work[end - 1] === 13) end--;
            if (onBufferLine(work, start, end)) {
              stopEarly();
              return;
            }
            start = nl + 1;
            nl = work.indexOf(10, start);
          }
          if (start < work.length) {
            carry = Buffer.from(work.subarray(start));
          }
        });
        res.on("end", () => {
          if (!stoppedEarly) {
            if (carry && carry.length > 0) {
              let end = carry.length;
              if (carry[end - 1] === 13) end--;
              onBufferLine(carry, 0, end);
            }
            done();
          }
        });
        res.on("error", (err) => {
          if (stoppedEarly) done();
          else done(err);
        });
      },
    );
    req.on("timeout", () => req.destroy(new Error(`Stream timeout (${timeoutMs}ms)`)));
    req.on("error", (err) => done(err));
    req.end();
  });
}

function hash53BufferSlice(buf: Buffer, start: number, end: number): number {
  let h1 = 0x811c9dc5;
  let h2 = 0x9e3779b1;
  for (let i = start; i < end; i++) {
    const c = buf[i];
    h1 = Math.imul(h1 ^ c, 0x01000193);
    h2 = Math.imul(h2 ^ c, 0x85ebca6b);
  }
  return ((h1 >>> 0) * 0x200000) + ((h2 >>> 11) & 0x1fffff);
}

function fastExtractEventIdHashBuf(buf: Buffer, start: number, end: number): number | null {
  while (start < end && buf[start] <= 32) start++;
  while (end > start && buf[end - 1] <= 32) end--;
  if (end - start < 16 || buf[start] !== 123 || buf[end - 1] !== 125) {
    return null;
  }
  const idx = buf.indexOf(EVENT_ID_KEY_BUF, start);
  if (idx < 0 || idx + EVENT_ID_KEY_BUF.length >= end) return null;
  const vStart = idx + EVENT_ID_KEY_BUF.length;
  const vEnd = buf.indexOf(34, vStart);
  if (vEnd <= vStart || vEnd >= end) return null;
  for (let i = vStart; i < vEnd; i++) {
    if (buf[i] === 92 || buf[i] >= 128) return null;
  }
  return hash53BufferSlice(buf, vStart, vEnd);
}

function hash53Slice(s: string, start: number, end: number): number {
  let h1 = 0x811c9dc5;
  let h2 = 0x9e3779b1;
  for (let i = start; i < end; i++) {
    const c = s.charCodeAt(i);
    h1 = Math.imul(h1 ^ c, 0x01000193);
    h2 = Math.imul(h2 ^ c, 0x85ebca6b);
  }
  return ((h1 >>> 0) * 0x200000) + ((h2 >>> 11) & 0x1fffff);
}

function fastExtractEventIdHash(line: string): number | null {
  if (line.charCodeAt(0) !== 123 || line.charCodeAt(line.length - 1) !== 125) {
    return null;
  }
  const keyTok = '"event_id":"';
  const idx = line.indexOf(keyTok);
  if (idx < 0) return null;
  const start = idx + keyTok.length;
  const end = line.indexOf('"', start);
  if (end <= start) return null;
  for (let i = start; i < end; i++) {
    if (line.charCodeAt(i) === 92) return null;
  }
  return hash53Slice(line, start, end);
}

async function streamScanCleanObjects(
  osUrl: string,
  bucket: string,
  jobId: string,
  sampleLimit: number | null,
  computeAggs: boolean,
): Promise<{
  objectsScanned: number;
  recordsScanned: number;
  uniqueCount: number;
  duplicates: number;
  malformed: number;
  aggs: Map<string, { count: number; min: number; max: number; sum: number }>;
}> {
  const base = osUrl.replace(/\/+$/, "");
  const objs = await listAllObjects(base, bucket, `jobs/${jobId}/clean/`);
  const seen = new Set<number>();
  const aggs = new Map<string, { count: number; min: number; max: number; sum: number }>();

  let objectsScanned = 0;
  let recordsScanned = 0;
  let duplicates = 0;
  let malformed = 0;

  const processLine = (rawLine: string): boolean => {
    const trimmed = rawLine.trim();
    if (!trimmed) return false;
    recordsScanned++;
    if (!computeAggs) {
      const fastH = fastExtractEventIdHash(trimmed);
      if (fastH !== null) {
        if (seen.has(fastH)) {
          duplicates++;
        } else {
          seen.add(fastH);
        }
        return sampleLimit !== null && recordsScanned >= sampleLimit;
      }
    }
    let rec: CleanRecord;
    try {
      rec = JSON.parse(trimmed) as CleanRecord;
    } catch {
      malformed++;
      return sampleLimit !== null && recordsScanned >= sampleLimit;
    }
    if (!rec.event_id || typeof rec.event_id !== "string") {
      malformed++;
      return sampleLimit !== null && recordsScanned >= sampleLimit;
    }
    const h = hash53Slice(rec.event_id, 0, rec.event_id.length);
    if (seen.has(h)) {
      duplicates++;
    } else {
      seen.add(h);
      if (computeAggs && typeof rec.value === "number") {
        const k = `${rec.device_id}::${rec.metric}`;
        const cur = aggs.get(k);
        if (!cur) {
          aggs.set(k, { count: 1, min: rec.value, max: rec.value, sum: rec.value });
        } else {
          cur.count++;
          if (rec.value < cur.min) cur.min = rec.value;
          if (rec.value > cur.max) cur.max = rec.value;
          cur.sum += rec.value;
        }
      }
    }
    return sampleLimit !== null && recordsScanned >= sampleLimit;
  };

  const processBufferLine = (buf: Buffer, s: number, e: number): boolean => {
    while (s < e && buf[s] <= 32) s++;
    while (e > s && buf[e - 1] <= 32) e--;
    if (s >= e) return false;
    recordsScanned++;
    if (!computeAggs) {
      const fastH = fastExtractEventIdHashBuf(buf, s, e);
      if (fastH !== null) {
        if (seen.has(fastH)) {
          duplicates++;
        } else {
          seen.add(fastH);
        }
        return sampleLimit !== null && recordsScanned >= sampleLimit;
      }
    }
    recordsScanned--;
    return processLine(buf.subarray(s, e).toString("utf-8"));
  };

  const scanUrl = (url: string): Promise<void> =>
    computeAggs
      ? streamObjectLines(url, processLine)
      : streamObjectBufferLines(url, processBufferLine);

  if (sampleLimit !== null) {
    for (const obj of objs) {
      if (recordsScanned >= sampleLimit) break;
      objectsScanned++;
      await scanUrl(`${base}/buckets/${bucket}/objects/${obj.key}`);
    }
  } else {
    const conc = Math.min(4, Math.max(1, objs.length));
    let cursor = 0;
    const worker = async () => {
      while (cursor < objs.length) {
        const obj = objs[cursor++];
        objectsScanned++;
        await scanUrl(`${base}/buckets/${bucket}/objects/${obj.key}`);
      }
    };
    await Promise.all(Array.from({ length: conc }, () => worker()));
  }

  return {
    objectsScanned,
    recordsScanned,
    uniqueCount: seen.size,
    duplicates,
    malformed,
    aggs,
  };
}

async function cmdStatus(flags: Map<string, string | boolean>): Promise<number> {
  const hub = getStrFlag(flags, "hub");
  const fmt = getStrFlag(flags, "format") ?? "text";
  const tenant = getStrFlag(flags, "tenant") ?? "default";
  if (!hub || (fmt !== "json" && fmt !== "text")) {
    console.error("Usage: sfctl status --hub <URL> [--tenant ID] [--format json|text]");
    return 2;
  }
  const base = hub.replace(/\/+$/, "");
  const headers = tenantHeaders(tenant);
  try {
    const [hRes, mRes] = await Promise.all([
      httpJson<HealthResponse>(`${base}/health`, { headers }, 6000),
      httpJson<Record<string, unknown>>(`${base}/api/v1/metrics`, { headers }, 6000),
    ]);
    if (hRes.status !== 200 || mRes.status !== 200) {
      console.error(`Hub returned HTTP health=${hRes.status} metrics=${mRes.status}`);
      return 4;
    }
    const compValues = Object.values(hRes.data.components ?? {});
    const healthy = hRes.data.status === "ok" && compValues.every((v) => v === "ok");
    if (fmt === "json") {
      console.log(JSON.stringify({ health: hRes.data, metrics: mRes.data }, null, 2));
    } else {
      console.log(`Hub Status: ${hRes.data.status} | Components: ${JSON.stringify(hRes.data.components)}`);
      console.log(`Queue: ${mRes.data.queue_depth}/${mRes.data.queue_capacity} | Active: ${mRes.data.active_jobs} | Completed: ${mRes.data.completed_jobs}`);
    }
    return healthy ? 0 : 3;
  } catch (err) {
    console.error(`Failed to reach hub: ${(err as Error).message}`);
    return 4;
  }
}

async function cmdDlqReplay(flags: Map<string, string | boolean>): Promise<number> {
  const hub = getStrFlag(flags, "hub");
  const job = getStrFlag(flags, "job");
  const tenant = getStrFlag(flags, "tenant") ?? "default";
  const fmt = getStrFlag(flags, "format") ?? "json";
  if (!hub || !job || (fmt !== "json" && fmt !== "text")) {
    console.error("Usage: sfctl dlq replay --hub <URL> --job <JOB_ID> [--tenant ID] [--error-code CODE] [--stage STAGE] [--dry-run] [--fix JSON]");
    return 2;
  }
  const body: Record<string, unknown> = { dry_run: getBoolFlag(flags, "dry-run") };
  const errCode = getStrFlag(flags, "error-code");
  const stage = getStrFlag(flags, "stage");
  const fixStr = getStrFlag(flags, "fix");
  if (errCode) body.error_code = errCode;
  if (stage) body.stage = stage;
  if (fixStr !== undefined) {
    try {
      const parsed = JSON.parse(fixStr);
      if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
        console.error("--fix must be a JSON object");
        return 2;
      }
      body.override_fixes = parsed;
    } catch {
      console.error("--fix is not valid JSON");
      return 2;
    }
  }
  const base = hub.replace(/\/+$/, "");
  try {
    const res = await httpJson<Record<string, unknown>>(
      `${base}/api/v1/jobs/${encodeURIComponent(job)}/dlq/replay`,
      {
        method: "POST",
        headers: tenantHeaders(tenant, { "Content-Type": "application/json" }),
        body: JSON.stringify(body),
      },
      20000,
    );
    if (res.status !== 200) {
      console.error(`Replay HTTP ${res.status}: ${JSON.stringify(res.data)}`);
      return 4;
    }
    if (fmt === "json") {
      console.log(JSON.stringify(res.data, null, 2));
    } else {
      console.log(`DLQ Replay [${job}]: matched=${res.data.matched} resolved=${res.data.resolved} skipped=${res.data.skipped_already_replayed}`);
    }
    return 0;
  } catch (err) {
    console.error(`Replay failed: ${(err as Error).message}`);
    return 4;
  }
}

async function cmdVerify(flags: Map<string, string | boolean>): Promise<number> {
  const hub = getStrFlag(flags, "hub");
  const osUrl = getStrFlag(flags, "objectstore");
  const job = getStrFlag(flags, "job");
  const tenant = getStrFlag(flags, "tenant") ?? "default";
  const bucket = getStrFlag(flags, "bucket") ?? "streamforge";
  const full = getBoolFlag(flags, "full");
  const sampleRaw = getStrFlag(flags, "sample");
  const fmt = getStrFlag(flags, "format") ?? "json";

  if (!hub || !osUrl || !job) {
    console.error("Usage: sfctl verify --hub <URL> --objectstore <URL> --job <JOB_ID> [--tenant ID] [--full | --sample N]");
    return 2;
  }
  let sampleLimit: number | null = null;
  if (!full && sampleRaw !== undefined) {
    const n = Number.parseInt(sampleRaw, 10);
    if (!Number.isFinite(n) || n <= 0) {
      console.error("--sample must be a positive integer");
      return 2;
    }
    sampleLimit = n;
  }

  const base = hub.replace(/\/+$/, "");
  const headers = tenantHeaders(tenant);
  try {
    const [jRes, sRes] = await Promise.all([
      httpJson<JobResponse>(`${base}/api/v1/jobs/${encodeURIComponent(job)}`, { headers }),
      httpJson<SummaryResponse>(`${base}/api/v1/jobs/${encodeURIComponent(job)}/summary`, { headers }),
    ]);
    if (jRes.status !== 200 || sRes.status !== 200) {
      console.error(`Failed to query job/summary: HTTP ${jRes.status}/${sRes.status}`);
      return 4;
    }
    const jobData = jRes.data;
    const sumData = sRes.data;
    const scan = await streamScanCleanObjects(osUrl, bucket, job, sampleLimit, full);

    const issues: string[] = [];
    const expectedSum = jobData.valid_records + jobData.duplicate_records + jobData.dlq_records;
    let conservationOk = jobData.total_records === expectedSum;
    if (!conservationOk) {
      issues.push(`conservation mismatch: total=${jobData.total_records} != valid(${jobData.valid_records})+dup(${jobData.duplicate_records})+dlq(${jobData.dlq_records})`);
    }
    if (scan.duplicates > 0) {
      issues.push(`detected ${scan.duplicates} duplicate event_id(s) in objectstore clean output`);
    }
    if (scan.malformed > 0) {
      issues.push(`detected ${scan.malformed} malformed JSON line(s) in objectstore clean output`);
    }
    if (sampleLimit === null && scan.uniqueCount !== jobData.valid_records) {
      conservationOk = false;
      issues.push(`sink unique count ${scan.uniqueCount} != job valid_records ${jobData.valid_records}`);
    }

    let aggregateOk = true;
    if (full) {
      const apiAggs = sumData.aggregates ?? {};
      if (Object.keys(apiAggs).length !== scan.aggs.size) {
        aggregateOk = false;
        issues.push(`aggregate key count mismatch: api=${Object.keys(apiAggs).length} sink=${scan.aggs.size}`);
      }
      for (const [k, exp] of Object.entries(apiAggs)) {
        const got = scan.aggs.get(k);
        if (!got) {
          aggregateOk = false;
          issues.push(`missing aggregate key in sink: ${k}`);
          continue;
        }
        if (got.count !== exp.count || Math.abs(got.sum - exp.sum) > 1e-3) {
          aggregateOk = false;
          issues.push(`aggregate mismatch on ${k}: api=(${exp.count},${exp.sum}) sink=(${got.count},${got.sum.toFixed(4)})`);
        }
      }
    }

    const consistent = conservationOk && aggregateOk && scan.duplicates === 0 && scan.malformed === 0 && issues.length === 0;
    const result: VerifyResult = {
      consistent,
      job_id: job,
      tenant_id: tenant,
      objects_scanned: scan.objectsScanned,
      records_scanned: scan.recordsScanned,
      unique_event_ids: scan.uniqueCount,
      duplicate_in_sink: scan.duplicates,
      conservation_ok: conservationOk,
      aggregate_ok: aggregateOk,
      issues,
    };
    if (fmt === "json") {
      console.log(JSON.stringify(result, null, 2));
    } else {
      console.log(`Verify [${job}]: consistent=${consistent} scanned=${scan.recordsScanned} dup=${scan.duplicates}`);
    }
    return consistent ? 0 : 5;
  } catch (err) {
    console.error(`Verify failed: ${(err as Error).message}`);
    return 4;
  }
}

async function cmdDiagnose(flags: Map<string, string | boolean>): Promise<number> {
  const hub = getStrFlag(flags, "hub");
  const osUrl = getStrFlag(flags, "objectstore");
  const job = getStrFlag(flags, "job");
  const tenant = getStrFlag(flags, "tenant") ?? "default";
  const bucket = getStrFlag(flags, "bucket") ?? "streamforge";
  const outPath = getStrFlag(flags, "out") ?? "-";
  const fmt = getStrFlag(flags, "format") ?? "ndjson";

  if (!hub || !osUrl || !job || fmt !== "ndjson") {
    console.error("Usage: sfctl diagnose --hub <URL> --objectstore <URL> --job <JOB_ID> [--tenant ID] --out <FILE|-> [--format ndjson]");
    return 2;
  }

  const t0 = performance.now();
  const base = hub.replace(/\/+$/, "");
  const headers = tenantHeaders(tenant);
  let outStream: Writable | null = null;
  let isFile = false;

  try {
    const [hRes, jRes, sRes] = await Promise.all([
      httpJson<HealthResponse>(`${base}/health`, { headers }),
      httpJson<JobResponse>(`${base}/api/v1/jobs/${encodeURIComponent(job)}`, { headers }),
      httpJson<SummaryResponse>(`${base}/api/v1/jobs/${encodeURIComponent(job)}/summary`, { headers }),
    ]);
    if (hRes.status !== 200 || jRes.status !== 200 || sRes.status !== 200) {
      console.error(`Diagnose fetch failed: HTTP ${hRes.status}/${jRes.status}/${sRes.status}`);
      return 4;
    }

    if (outPath === "-") {
      outStream = process.stdout;
    } else {
      outStream = fs.createWriteStream(outPath, { encoding: "utf-8" });
      isFile = true;
    }

    let totalLines = 0;
    const emit = async (obj: Record<string, unknown>): Promise<void> => {
      totalLines++;
      await writeLine(outStream!, JSON.stringify(obj));
    };

    await emit({
      type: "header",
      job_id: job,
      tenant_id: tenant,
      generated_at: new Date().toISOString(),
      job_status: jRes.data.status,
      hub_status: hRes.data.status,
    });

    for (const entry of Object.values(sRes.data.aggregates ?? {})) {
      await emit({
        type: "device_summary",
        device_id: entry.device_id,
        metric: entry.metric,
        count: entry.count,
        min: entry.min,
        max: entry.max,
        avg: entry.avg,
      });
    }

    const scanPromise = streamScanCleanObjects(osUrl, bucket, job, null, false);

    let dlqEmitted = 0;
    let offset = 0;
    const pageSize = 500;
    while (true) {
      const q = new URLSearchParams({ limit: String(pageSize), offset: String(offset) });
      const { status, data } = await httpJson<DlqPageResponse>(
        `${base}/api/v1/jobs/${encodeURIComponent(job)}/dlq?${q.toString()}`,
        { headers },
      );
      if (status !== 200) {
        throw new Error(`DLQ fetch HTTP ${status}`);
      }
      const items = data.items ?? [];
      if (items.length > 0) {
        let chunk = "";
        for (let i = 0; i < items.length; i++) {
          const item = items[i];
          chunk +=
            JSON.stringify({
              type: "dlq_record",
              dlq_id: item.dlq_id,
              stage: item.stage,
              error_code: item.error_code,
              source_file: item.source_file,
              source_offset: item.source_offset,
              replayed: item.replayed,
            }) + "\n";
          totalLines++;
          dlqEmitted++;
        }
        await new Promise<void>((resolve, reject) => {
          const ok = outStream!.write(chunk, "utf-8", (err) => (err ? reject(err) : undefined));
          if (ok) resolve();
          else outStream!.once("drain", resolve);
        });
      }
      offset += items.length;
      if (offset >= (data.total ?? 0) || items.length === 0) {
        break;
      }
    }

    const scan = await scanPromise;
    const anomalies: Array<{ code: string; message: string }> = [];
    const conserved =
      jRes.data.total_records === jRes.data.valid_records + jRes.data.duplicate_records + jRes.data.dlq_records &&
      scan.uniqueCount === jRes.data.valid_records;
    if (!conserved) {
      anomalies.push({
        code: "ANOMALY_CONSERVATION_MISMATCH",
        message: `expected valid=${jRes.data.valid_records} sink_unique=${scan.uniqueCount}`,
      });
    }
    if (scan.duplicates > 0) {
      anomalies.push({
        code: "ANOMALY_DUPLICATE_IN_SINK",
        message: `found ${scan.duplicates} duplicate event_id(s) in clean objects`,
      });
    }
    if ((jRes.data.corrupt_frames ?? 0) > 0) {
      anomalies.push({
        code: "ANOMALY_CORRUPT_FRAMES",
        message: `detected ${jRes.data.corrupt_frames} corrupt binary frame(s)`,
      });
    }
    for (const a of anomalies) {
      await emit({ type: "anomaly", code: a.code, message: a.message });
    }

    const consistent = conserved && scan.duplicates === 0 && scan.malformed === 0;
    const footerLineCount = totalLines + 1;
    await emit({
      type: "footer",
      total_lines: footerLineCount,
      dlq_emitted: dlqEmitted,
      records_scanned: scan.recordsScanned,
      consistent,
      duration_ms: Math.round(performance.now() - t0),
    });

    if (isFile && outStream) {
      await new Promise<void>((resolve, reject) => {
        (outStream as fs.WriteStream).end((err?: Error | null) => (err ? reject(err) : resolve()));
      });
    }
    return 0;
  } catch (err) {
    console.error(`Diagnose failed: ${(err as Error).message}`);
    return 4;
  }
}

async function main(): Promise<void> {
  const argv = process.argv.slice(2);
  if (argv.length === 0) {
    console.error("Usage: sfctl <status | dlq replay | verify | diagnose> [options]");
    process.exitCode = 2;
    return;
  }
  const cmd = argv[0];
  let exitCode = 2;

  if (cmd === "status") {
    const { flags } = parseFlags(argv.slice(1));
    exitCode = await cmdStatus(flags);
  } else if (cmd === "dlq" && argv[1] === "replay") {
    const { flags } = parseFlags(argv.slice(2));
    exitCode = await cmdDlqReplay(flags);
  } else if (cmd === "verify") {
    const { flags } = parseFlags(argv.slice(1));
    exitCode = await cmdVerify(flags);
  } else if (cmd === "diagnose") {
    const { flags } = parseFlags(argv.slice(1));
    exitCode = await cmdDiagnose(flags);
  } else {
    console.error(`Unknown subcommand: ${argv.slice(0, 2).join(" ")}`);
    exitCode = 2;
  }

  httpAgent.destroy();
  httpsAgent.destroy();
  process.exitCode = exitCode;
}

main();
