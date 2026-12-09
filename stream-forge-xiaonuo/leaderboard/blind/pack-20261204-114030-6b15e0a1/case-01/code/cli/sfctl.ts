#!/usr/bin/env node
/** StreamForge operational CLI for Node 24 (no compilation or dependencies). */
import { createWriteStream } from "node:fs";
import { once } from "node:events";

type Format = "json" | "text";
interface Parsed { positionals: string[]; flags: Map<string, string | boolean>; }
interface VerifyResult {
  consistent: boolean; job_id: string; objects_scanned: number; records_scanned: number;
  unique_event_ids: number; duplicate_in_sink: boolean; conservation_ok: boolean;
  aggregate_ok: boolean; issues: string[];
}
class CliError extends Error {
  readonly exitCode: number;
  constructor(message: string, exitCode = 2) { super(message); this.exitCode = exitCode; }
}

function parseArgs(argv: string[]): Parsed {
  const positionals: string[] = [];
  const flags = new Map<string, string | boolean>();
  const booleans = new Set(["dry-run", "full"]);
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (!arg.startsWith("--")) { positionals.push(arg); continue; }
    const key = arg.slice(2);
    if (!key) throw new CliError("invalid empty option");
    if (flags.has(key)) throw new CliError(`duplicate option --${key}`);
    if (booleans.has(key)) { flags.set(key, true); continue; }
    const value = argv[++i];
    if (value === undefined || value.startsWith("--")) throw new CliError(`missing value for --${key}`);
    flags.set(key, value);
  }
  return { positionals, flags };
}

function checkOptions(parsed: Parsed, allowed: string[], positionalCount = 0): void {
  for (const key of parsed.flags.keys()) if (!allowed.includes(key)) throw new CliError(`unknown option --${key}`);
  if (parsed.positionals.length !== positionalCount) throw new CliError("unexpected or missing positional arguments");
}
function required(parsed: Parsed, key: string): string {
  const value = parsed.flags.get(key);
  if (typeof value !== "string" || !value) throw new CliError(`--${key} is required`);
  return value;
}
function formatOf(parsed: Parsed, allowNdjson = false): Format | "ndjson" {
  const value = parsed.flags.get("format") ?? "json";
  if (value !== "json" && value !== "text" && !(allowNdjson && value === "ndjson")) throw new CliError("invalid --format");
  return value as Format | "ndjson";
}
function baseUrl(value: string): string {
  let url: URL;
  try { url = new URL(value); } catch { throw new CliError(`invalid URL: ${value}`); }
  if (url.protocol !== "http:" && url.protocol !== "https:") throw new CliError("URL must use http or https");
  return value.replace(/\/+$/, "");
}

async function request(base: string, path: string, init: RequestInit = {}): Promise<Response> {
  let response: Response;
  try {
    response = await fetch(base + path, { ...init, signal: AbortSignal.timeout(15_000) });
  } catch (error) {
    throw new CliError(`network request failed: ${error instanceof Error ? error.message : String(error)}`, 4);
  }
  if (!response.ok) {
    const text = await response.text();
    throw new CliError(`HTTP ${response.status} ${response.statusText}: ${text.slice(0, 300)}`, 4);
  }
  return response;
}
async function jsonRequest(base: string, path: string, init: RequestInit = {}): Promise<any> {
  const response = await request(base, path, init);
  try { return await response.json(); } catch { throw new CliError("Hub returned malformed JSON", 4); }
}
function pathId(value: string): string { return encodeURIComponent(value); }
function tenantOf(parsed: Parsed): string {
  const tenant = String(parsed.flags.get("tenant") ?? "default");
  if (!/^[A-Za-z0-9._-]{1,64}$/.test(tenant)) throw new CliError("invalid --tenant");
  return tenant;
}
async function hubJson(hub: string, path: string, tenant: string, init: RequestInit = {}): Promise<any> {
  const headers = new Headers(init.headers);
  headers.set("X-Tenant-ID", tenant);
  return jsonRequest(hub, path, { ...init, headers });
}

async function statusCommand(argv: string[]): Promise<number> {
  const parsed = parseArgs(argv);
  checkOptions(parsed, ["hub", "format", "tenant"]);
  const hub = baseUrl(required(parsed, "hub"));
  const tenant = tenantOf(parsed);
  const format = formatOf(parsed);
  const [health, metrics] = await Promise.all([
    hubJson(hub, "/health", tenant), hubJson(hub, "/api/v1/metrics", tenant),
  ]);
  if (format === "json") console.log(JSON.stringify({ health, metrics }));
  else {
    console.log(`Hub: ${health.status} (uptime ${Number(health.uptime_sec ?? 0).toFixed(1)}s)`);
    for (const [name, state] of Object.entries(health.components ?? {})) console.log(`  ${name}: ${state}`);
    console.log(`Queue: ${metrics.queue_depth}/${metrics.queue_capacity}; active=${metrics.active_jobs}; completed=${metrics.completed_jobs}; failed=${metrics.failed_jobs}`);
  }
  const abnormal = health.status !== "ok" || Object.values(health.components ?? {}).some((value) => value !== "ok");
  return abnormal ? 3 : 0;
}

async function dlqReplayCommand(argv: string[]): Promise<number> {
  const parsed = parseArgs(argv);
  checkOptions(parsed, ["hub", "job", "error-code", "stage", "dry-run", "fix", "format", "tenant"], 1);
  if (parsed.positionals[0] !== "replay") throw new CliError("usage: sfctl dlq replay ...");
  const hub = baseUrl(required(parsed, "hub"));
  const job = required(parsed, "job");
  const tenant = tenantOf(parsed);
  const format = formatOf(parsed);
  const body: Record<string, unknown> = { dry_run: parsed.flags.get("dry-run") === true };
  if (parsed.flags.has("error-code")) body.error_code = required(parsed, "error-code");
  if (parsed.flags.has("stage")) {
    const stage = required(parsed, "stage");
    if (stage !== "parse" && stage !== "clean") throw new CliError("--stage must be parse or clean");
    body.stage = stage;
  }
  if (parsed.flags.has("fix")) {
    let fixes: unknown;
    try { fixes = JSON.parse(required(parsed, "fix")); } catch { throw new CliError("--fix must be valid JSON"); }
    if (!fixes || typeof fixes !== "object" || Array.isArray(fixes)) throw new CliError("--fix must be a JSON object");
    body.override_fixes = fixes;
  }
  const result = await hubJson(hub, `/api/v1/jobs/${pathId(job)}/dlq/replay`, tenant, {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
  });
  if (format === "json") console.log(JSON.stringify(result));
  else console.log(`DLQ ${job}: matched=${result.matched} replayed=${result.replayed} resolved=${result.resolved} still_failed=${result.still_failed} skipped=${result.skipped_already_replayed}`);
  return 0;
}

interface ObjectEntry { key: string; size?: number; etag?: string; }
async function* listObjects(os: string, bucket: string, prefix: string): AsyncGenerator<ObjectEntry> {
  let offset = 0;
  while (true) {
    const body = await jsonRequest(os, `/buckets/${pathId(bucket)}/objects?prefix=${encodeURIComponent(prefix)}&limit=200&offset=${offset}`);
    const objects: ObjectEntry[] = Array.isArray(body.objects) ? body.objects : [];
    for (const item of objects) yield item;
    offset += objects.length;
    if (!objects.length || offset >= Number(body.total ?? 0)) break;
  }
}

interface Aggregate { count: number; min: number; max: number; sum: number; }
interface ScanOptions { sample?: number; full: boolean; }
async function scanSink(os: string, bucket: string, job: string, summary: any, options: ScanOptions): Promise<VerifyResult> {
  const issues: string[] = [];
  const ids = new Set<string>();
  const aggregates = new Map<string, Aggregate>();
  let duplicate = false;
  let objectsScanned = 0;
  let recordsScanned = 0;
  let stop = false;
  const prefix = `jobs/${job}/clean/`;

  outer: for await (const entry of listObjects(os, bucket, prefix)) {
    if (stop) break;
    objectsScanned++;
    const response = await request(os, `/buckets/${pathId(bucket)}/objects/${entry.key.split("/").map(encodeURIComponent).join("/")}`);
    if (!response.body) { issues.push(`object has no response body: ${entry.key}`); continue; }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let pending = "";
    const consumeLine = (line: string): boolean => {
      if (!line.trim()) return false;
      if (options.sample !== undefined && !options.full && recordsScanned >= options.sample) return true;
      recordsScanned++;
      let record: any;
      try { record = JSON.parse(line); } catch { issues.push(`malformed NDJSON in ${entry.key} at record ${recordsScanned}`); return false; }
      if (!record || typeof record !== "object" || typeof record.event_id !== "string" || !record.event_id) {
        issues.push(`missing event_id in ${entry.key} at record ${recordsScanned}`);
      } else if (ids.has(record.event_id)) {
        duplicate = true;
        issues.push(`duplicate event_id in sink: ${record.event_id}`);
      } else ids.add(record.event_id);
      if (options.full && record && typeof record.device_id === "string" && typeof record.metric === "string" && Number.isFinite(record.value)) {
        const key = `${record.device_id}::${record.metric}`;
        const value = Number(record.value);
        const aggregate = aggregates.get(key) ?? { count: 0, min: value, max: value, sum: 0 };
        aggregate.count++;
        aggregate.min = Math.min(aggregate.min, value);
        aggregate.max = Math.max(aggregate.max, value);
        aggregate.sum += value;
        aggregates.set(key, aggregate);
      }
      return options.sample !== undefined && !options.full && recordsScanned >= options.sample;
    };
    try {
      while (true) {
        const { done, value } = await reader.read();
        pending += decoder.decode(value, { stream: !done });
        let newline: number;
        while ((newline = pending.indexOf("\n")) >= 0) {
          const line = pending.slice(0, newline).replace(/\r$/, "");
          pending = pending.slice(newline + 1);
          if (consumeLine(line)) { stop = true; break outer; }
        }
        if (done) {
          if (pending && consumeLine(pending)) { stop = true; break outer; }
          break;
        }
      }
    } finally {
      if (stop) await reader.cancel().catch(() => undefined);
      else reader.releaseLock();
    }
  }

  const expected = summary?.conservation ?? {};
  const conservation = Number(expected.total_records) === Number(expected.valid_records) + Number(expected.duplicate_records) + Number(expected.dlq_records) && expected.balanced !== false;
  if (!conservation) issues.push("record conservation invariant failed");
  if (options.sample === undefined || options.full) {
    if (ids.size !== Number(expected.valid_records)) issues.push(`sink unique count ${ids.size} != valid_records ${expected.valid_records}`);
    if (recordsScanned !== Number(expected.valid_records)) issues.push(`sink record count ${recordsScanned} != valid_records ${expected.valid_records}`);
  }
  if (duplicate) issues.push("duplicate event IDs detected in clean sink");
  let aggregateOk = true;
  if (options.full) {
    const expectedAggregates = summary?.aggregates ?? {};
    for (const [key, expectedAggregate] of Object.entries<any>(expectedAggregates)) {
      const actual = aggregates.get(key);
      if (!actual || actual.count !== Number(expectedAggregate.count) || Math.abs(actual.sum - Number(expectedAggregate.sum)) > 1e-3) {
        aggregateOk = false;
        issues.push(`aggregate mismatch: ${key}`);
      }
    }
    for (const key of aggregates.keys()) if (!(key in expectedAggregates)) { aggregateOk = false; issues.push(`unexpected aggregate: ${key}`); }
  }
  if (issues.some((issue) => issue.startsWith("malformed") || issue.startsWith("missing"))) aggregateOk = false;
  return {
    consistent: conservation && aggregateOk && !duplicate && issues.length === 0,
    job_id: job, objects_scanned: objectsScanned, records_scanned: recordsScanned,
    unique_event_ids: ids.size, duplicate_in_sink: duplicate,
    conservation_ok: conservation, aggregate_ok: aggregateOk, issues,
  };
}

async function verifyCommand(argv: string[]): Promise<number> {
  const parsed = parseArgs(argv);
  checkOptions(parsed, ["hub", "objectstore", "job", "bucket", "sample", "full", "format", "tenant"]);
  const hub = baseUrl(required(parsed, "hub"));
  const os = baseUrl(required(parsed, "objectstore"));
  const job = required(parsed, "job");
  const bucket = String(parsed.flags.get("bucket") ?? "streamforge");
  const tenant = tenantOf(parsed);
  const format = formatOf(parsed);
  const full = parsed.flags.get("full") === true;
  let sample: number | undefined;
  if (parsed.flags.has("sample")) {
    sample = Number(required(parsed, "sample"));
    if (!Number.isSafeInteger(sample) || sample < 1) throw new CliError("--sample must be a positive integer");
  }
  const [jobState, summary] = await Promise.all([
    hubJson(hub, `/api/v1/jobs/${pathId(job)}`, tenant),
    hubJson(hub, `/api/v1/jobs/${pathId(job)}/summary`, tenant),
  ]);
  if (!summary.conservation) summary.conservation = {
    total_records: jobState.total_records, valid_records: jobState.valid_records,
    duplicate_records: jobState.duplicate_records, dlq_records: jobState.dlq_records,
  };
  const result = await scanSink(os, bucket, job, summary, { sample, full });
  if (format === "json") console.log(JSON.stringify(result));
  else {
    console.log(`Verify ${job}: ${result.consistent ? "CONSISTENT" : "INCONSISTENT"}`);
    console.log(`objects=${result.objects_scanned} records=${result.records_scanned} unique=${result.unique_event_ids} conservation=${result.conservation_ok} aggregates=${result.aggregate_ok}`);
    for (const issue of result.issues) console.log(`  - ${issue}`);
  }
  return result.consistent ? 0 : 5;
}

class NdjsonWriter {
  lines = 0;
  private readonly stream: NodeJS.WritableStream;
  private readonly owned: boolean;
  constructor(out: string) {
    this.owned = out !== "-";
    this.stream = this.owned ? createWriteStream(out, { encoding: "utf8" }) : process.stdout;
  }
  async write(value: Record<string, unknown>): Promise<void> {
    this.lines++;
    if (!this.stream.write(JSON.stringify(value) + "\n")) await once(this.stream, "drain");
  }
  async close(): Promise<void> {
    if (!this.owned) return;
    this.stream.end();
    await once(this.stream, "finish");
  }
}

async function diagnoseCommand(argv: string[]): Promise<number> {
  const parsed = parseArgs(argv);
  checkOptions(parsed, ["hub", "objectstore", "job", "bucket", "out", "format", "tenant"]);
  const hub = baseUrl(required(parsed, "hub"));
  const os = baseUrl(required(parsed, "objectstore"));
  const job = required(parsed, "job");
  const bucket = String(parsed.flags.get("bucket") ?? "streamforge");
  const out = required(parsed, "out");
  const tenant = tenantOf(parsed);
  if (formatOf(parsed, true) !== "ndjson") throw new CliError("diagnose supports --format ndjson only");
  const started = Date.now();
  const [jobState, health, summary] = await Promise.all([
    hubJson(hub, `/api/v1/jobs/${pathId(job)}`, tenant), hubJson(hub, "/health", tenant),
    hubJson(hub, `/api/v1/jobs/${pathId(job)}/summary`, tenant),
  ]);
  const verification = await scanSink(os, bucket, job, summary, { full: true });
  const writer = new NdjsonWriter(out);
  let dlqEmitted = 0;
  try {
    await writer.write({ type: "header", job_id: job, generated_at: new Date().toISOString(), job_status: jobState.status, hub_status: health.status });
    for (const aggregate of Object.values<any>(summary.aggregates ?? {}).sort((a, b) => `${a.device_id}::${a.metric}`.localeCompare(`${b.device_id}::${b.metric}`))) {
      await writer.write({ type: "device_summary", device_id: aggregate.device_id, metric: aggregate.metric,
        count: aggregate.count, min: aggregate.min, max: aggregate.max, avg: aggregate.avg });
    }
    let offset = 0;
    while (true) {
      const page = await hubJson(hub, `/api/v1/jobs/${pathId(job)}/dlq?limit=500&offset=${offset}`, tenant);
      const items = Array.isArray(page.items) ? page.items : [];
      for (const item of items) {
        await writer.write({ type: "dlq_record", dlq_id: item.dlq_id, stage: item.stage, error_code: item.error_code,
          source_file: item.source_file, source_offset: item.source_offset });
        dlqEmitted++;
      }
      offset += items.length;
      if (!items.length || offset >= Number(page.total ?? 0)) break;
    }
    if (verification.duplicate_in_sink) await writer.write({ type: "anomaly", code: "DUPLICATE_IN_SINK", message: "duplicate event_id detected in clean objects" });
    if (!verification.conservation_ok) await writer.write({ type: "anomaly", code: "CONSERVATION_FAILED", message: "job counters do not balance" });
    if (!verification.aggregate_ok) await writer.write({ type: "anomaly", code: "AGGREGATE_MISMATCH", message: "sink aggregates differ from summary" });
    if (Number(jobState.corrupt_frames ?? 0) > 0) await writer.write({ type: "anomaly", code: "CORRUPT_FRAMES", message: `${jobState.corrupt_frames} corrupt binary frame(s) were isolated` });
    for (const issue of verification.issues) {
      if (!issue.startsWith("duplicate") && !issue.startsWith("record conservation") && !issue.startsWith("aggregate")) {
        await writer.write({ type: "anomaly", code: "VERIFY_ISSUE", message: issue });
      }
    }
    const consistent = verification.consistent;
    await writer.write({ type: "footer", total_lines: writer.lines + 1, dlq_emitted: dlqEmitted, consistent, duration_ms: Date.now() - started });
  } finally { await writer.close(); }
  return 0;
}

async function main(): Promise<number> {
  const command = process.argv[2] ?? "";
  const argv = process.argv.slice(3);
  if (command === "status") return statusCommand(argv);
  if (command === "dlq") return dlqReplayCommand(argv);
  if (command === "verify") return verifyCommand(argv);
  if (command === "diagnose") return diagnoseCommand(argv);
  throw new CliError("usage: sfctl <status|dlq replay|verify|diagnose> [options]");
}

main().then((code) => { process.exitCode = code; }).catch((error) => {
  const cliError = error instanceof CliError ? error : new CliError(error instanceof Error ? error.message : String(error), 4);
  console.error(`sfctl: ${cliError.message}`);
  process.exitCode = cliError.exitCode;
});
