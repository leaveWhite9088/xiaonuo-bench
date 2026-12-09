#!/usr/bin/env node
/**
 * 模块四：StreamForge 配套运维与诊断命令行工具（Node 24 原生 TypeScript · Stage 2 多租户扩展版）。
 * 支持子命令：status | dlq replay | verify | diagnose（均支持 --tenant <TENANT_ID>）
 * 退出码规范：
 *   0 = 成功且健康/一致
 *   2 = 参数缺失、非法值或未知子命令
 *   3 = status 检测到 Hub degraded 或组件异常
 *   4 = 网络不可达或 HTTP 异常（含 403/404 跨租户越权拦截）
 *   5 = verify 检测到落盘一致性核验失败
 */
import * as fs from "node:fs";
import * as path from "node:path";
import { performance } from "node:perf_hooks";

const EXIT_OK = 0;
const EXIT_ARG_ERROR = 2;
const EXIT_DEGRADED = 3;
const EXIT_NET_ERROR = 4;
const EXIT_VERIFY_FAIL = 5;

const TENANT_ID_REGEX = /^[A-Za-z0-9._-]{1,64}$/;

class CliUsageError extends Error {
  readonly exitCode = EXIT_ARG_ERROR;
}

class CliNetworkError extends Error {
  readonly exitCode = EXIT_NET_ERROR;
}

interface ParsedFlags {
  positionals: string[];
  flags: Map<string, string | boolean>;
}

const BOOLEAN_FLAGS = new Set(["--dry-run", "--full", "--help", "-h"]);
const VALUE_FLAGS = new Set([
  "--hub",
  "--objectstore",
  "--job",
  "--bucket",
  "--sample",
  "--format",
  "--error-code",
  "--stage",
  "--fix",
  "--out",
  "--tenant",
]);

function parseCliArgs(argv: string[]): ParsedFlags {
  const positionals: string[] = [];
  const flags = new Map<string, string | boolean>();

  let i = 0;
  while (i < argv.length) {
    const tok = argv[i];
    if (tok.startsWith("--")) {
      const eqIdx = tok.indexOf("=");
      if (eqIdx > 0) {
        const k = tok.slice(0, eqIdx);
        const v = tok.slice(eqIdx + 1);
        if (BOOLEAN_FLAGS.has(k)) {
          if (v !== "true" && v !== "false") {
            throw new CliUsageError(`Invalid boolean value for ${k}: ${v}`);
          }
          flags.set(k, v === "true");
        } else if (VALUE_FLAGS.has(k)) {
          flags.set(k, v);
        } else {
          throw new CliUsageError(`Unknown option: ${k}`);
        }
        i += 1;
        continue;
      }

      if (BOOLEAN_FLAGS.has(tok)) {
        flags.set(tok, true);
        i += 1;
        continue;
      }
      if (VALUE_FLAGS.has(tok)) {
        if (i + 1 >= argv.length) {
          throw new CliUsageError(`Missing value for option: ${tok}`);
        }
        const nextVal = argv[i + 1];
        if (nextVal.startsWith("--") && nextVal !== "-") {
          throw new CliUsageError(`Missing value for option: ${tok}`);
        }
        flags.set(tok, nextVal);
        i += 2;
        continue;
      }
      throw new CliUsageError(`Unknown option: ${tok}`);
    } else if (tok === "-h") {
      flags.set("--help", true);
      i += 1;
    } else {
      positionals.push(tok);
      i += 1;
    }
  }
  return { positionals, flags };
}

function requireStringFlag(flags: Map<string, string | boolean>, name: string): string {
  const val = flags.get(name);
  if (typeof val !== "string" || val.trim() === "") {
    throw new CliUsageError(`Required option ${name} is missing or empty`);
  }
  return val.trim();
}

function optionalStringFlag(flags: Map<string, string | boolean>, name: string): string | undefined {
  const val = flags.get(name);
  if (val === undefined) return undefined;
  if (typeof val !== "string" || val.trim() === "") {
    throw new CliUsageError(`Option ${name} must be a non-empty string`);
  }
  return val.trim();
}

function resolveTenantFlag(flags: Map<string, string | boolean>): string {
  const raw = flags.get("--tenant");
  if (raw === undefined) {
    return "default";
  }
  if (typeof raw !== "string" || !TENANT_ID_REGEX.test(raw)) {
    throw new CliUsageError(`Invalid --tenant value (must match ^[A-Za-z0-9._-]{1,64}$): ${String(raw)}`);
  }
  return raw;
}

function validateUrlBase(raw: string, flagName: string): string {
  try {
    const u = new URL(raw);
    if (u.protocol !== "http:" && u.protocol !== "https:") {
      throw new CliUsageError(`${flagName} must use http or https`);
    }
    return raw.replace(/\/+$/, "");
  } catch (err) {
    if (err instanceof CliUsageError) throw err;
    throw new CliUsageError(`Invalid URL for ${flagName}: ${raw}`);
  }
}

async function httpJson<T = Record<string, unknown>>(
  method: string,
  url: string,
  body?: unknown,
  headers?: Record<string, string>,
  timeoutMs = 10000,
): Promise<T> {
  const hdrs: Record<string, string> = { ...(headers ?? {}) };
  let payload: string | undefined;
  if (body !== undefined) {
    hdrs["Content-Type"] = "application/json";
    payload = JSON.stringify(body);
  }

  let resp: Response;
  try {
    resp = await fetch(url, {
      method,
      headers: hdrs,
      body: payload,
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch (err) {
    throw new CliNetworkError(`Network request failed for ${method} ${url}: ${String(err)}`);
  }

  const text = await resp.text();
  if (!resp.ok) {
    throw new CliNetworkError(`HTTP ${resp.status} from ${method} ${url}: ${text.slice(0, 240)}`);
  }

  try {
    return (text.trim() ? JSON.parse(text) : {}) as T;
  } catch (err) {
    throw new CliNetworkError(`Invalid JSON response from ${url}: ${String(err)}`);
  }
}

async function listAllObjects(
  osBaseUrl: string,
  bucket: string,
  prefix: string,
): Promise<Array<{ key: string; size: number; etag?: string }>> {
  const all: Array<{ key: string; size: number; etag?: string }> = [];
  let offset = 0;
  const limit = 200;

  while (true) {
    const q = new URLSearchParams({
      prefix,
      limit: String(limit),
      offset: String(offset),
    });
    const url = `${osBaseUrl}/buckets/${encodeURIComponent(bucket)}/objects?${q.toString()}`;
    const page = await httpJson<{
      total: number;
      objects: Array<{ key: string; size: number; etag?: string }>;
    }>("GET", url);

    const objs = Array.isArray(page.objects) ? page.objects : [];
    for (const o of objs) {
      all.push(o);
    }
    offset += objs.length;
    if (objs.length === 0 || offset >= (page.total ?? 0)) {
      break;
    }
  }

  all.sort((a, b) => a.key.localeCompare(b.key));
  return all;
}

async function streamObjectLines(
  osBaseUrl: string,
  bucket: string,
  key: string,
  onLine: (line: string) => boolean,
): Promise<void> {
  const encodedKey = key
    .split("/")
    .map((seg) => encodeURIComponent(seg))
    .join("/");
  const url = `${osBaseUrl}/buckets/${encodeURIComponent(bucket)}/objects/${encodedKey}`;

  let resp: Response;
  try {
    resp = await fetch(url, {
      method: "GET",
      signal: AbortSignal.timeout(30000),
    });
  } catch (err) {
    throw new CliNetworkError(`Failed to stream object ${key}: ${String(err)}`);
  }

  if (!resp.ok) {
    throw new CliNetworkError(`ObjectStore GET ${key} returned HTTP ${resp.status}`);
  }
  if (!resp.body) {
    return;
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let leftover = "";

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      leftover += decoder.decode(value, { stream: true });
      let nlIdx = leftover.indexOf("\n");
      while (nlIdx >= 0) {
        const rawLine = leftover.slice(0, nlIdx).replace(/\r$/, "");
        leftover = leftover.slice(nlIdx + 1);
        if (rawLine.trim().length > 0) {
          const keepGoing = onLine(rawLine);
          if (!keepGoing) {
            await reader.cancel();
            return;
          }
        }
        nlIdx = leftover.indexOf("\n");
      }
    }
    leftover += decoder.decode();
    const finalLine = leftover.replace(/\r$/, "");
    if (finalLine.trim().length > 0) {
      onLine(finalLine);
    }
  } finally {
    try {
      reader.releaseLock();
    } catch {
      // ignore
    }
  }
}

// -------------------- 1. status --------------------

async function cmdStatus(flags: Map<string, string | boolean>): Promise<number> {
  const hubUrl = validateUrlBase(requireStringFlag(flags, "--hub"), "--hub");
  const tenantId = resolveTenantFlag(flags);
  const format = optionalStringFlag(flags, "--format") ?? "json";
  if (format !== "json" && format !== "text") {
    throw new CliUsageError(`Invalid --format for status: ${format}`);
  }

  const tenantHeaders = { "X-Tenant-ID": tenantId };
  const [health, metrics] = await Promise.all([
    httpJson<{
      status: string;
      components?: Record<string, string>;
      uptime_sec?: number;
    }>("GET", `${hubUrl}/health`, undefined, tenantHeaders),
    httpJson<{
      queue_depth: number;
      queue_capacity: number;
      active_jobs: number;
      completed_jobs: number;
      failed_jobs: number;
      components?: Record<string, { status: string; errors: number }>;
      degraded_mode?: boolean;
    }>("GET", `${hubUrl}/api/v1/metrics`, undefined, tenantHeaders),
  ]);

  if (format === "json") {
    process.stdout.write(JSON.stringify({ health, metrics }, null, 2) + "\n");
  } else {
    const comps = health.components ?? {};
    const compSummary = Object.entries(comps)
      .map(([k, v]) => `${k}=${v}`)
      .join(", ");
    process.stdout.write(
      [
        `Hub Status   : ${health.status} (uptime: ${health.uptime_sec ?? 0}s)`,
        `Components   : ${compSummary}`,
        `Queue        : ${metrics.queue_depth}/${metrics.queue_capacity} (active=${metrics.active_jobs}, completed=${metrics.completed_jobs}, failed=${metrics.failed_jobs})`,
      ].join("\n") + "\n",
    );
  }

  const healthCompsOk = Object.values(health.components ?? {}).every((st) => st === "ok");
  const metricCompsOk = Object.values(metrics.components ?? {}).every((c) => c.status === "ok");
  if (health.status !== "ok" || !healthCompsOk || !metricCompsOk || metrics.degraded_mode === true) {
    return EXIT_DEGRADED;
  }
  return EXIT_OK;
}

// -------------------- 2. dlq replay --------------------

async function cmdDlqReplay(flags: Map<string, string | boolean>): Promise<number> {
  const hubUrl = validateUrlBase(requireStringFlag(flags, "--hub"), "--hub");
  const jobId = requireStringFlag(flags, "--job");
  const tenantId = resolveTenantFlag(flags);
  const errorCode = optionalStringFlag(flags, "--error-code");
  const stage = optionalStringFlag(flags, "--stage");
  const dryRun = Boolean(flags.get("--dry-run") ?? false);
  const fixRaw = optionalStringFlag(flags, "--fix");
  const format = optionalStringFlag(flags, "--format") ?? "json";
  if (format !== "json" && format !== "text") {
    throw new CliUsageError(`Invalid --format for dlq replay: ${format}`);
  }

  let overrideFixes: Record<string, unknown> | undefined;
  if (fixRaw !== undefined) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(fixRaw);
    } catch {
      throw new CliUsageError(`--fix must be a valid JSON object`);
    }
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      throw new CliUsageError(`--fix must be a JSON object, not array or primitive`);
    }
    overrideFixes = parsed as Record<string, unknown>;
  }

  const reqBody: Record<string, unknown> = { dry_run: dryRun };
  if (errorCode !== undefined) reqBody.error_code = errorCode;
  if (stage !== undefined) reqBody.stage = stage;
  if (overrideFixes !== undefined) reqBody.override_fixes = overrideFixes;

  const res = await httpJson<Record<string, unknown>>(
    "POST",
    `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq/replay`,
    reqBody,
    { "X-Tenant-ID": tenantId },
  );

  if (format === "json") {
    process.stdout.write(JSON.stringify(res, null, 2) + "\n");
  } else {
    process.stdout.write(
      `DLQ Replay [${jobId}] (tenant=${tenantId}): matched=${res.matched}, replayed=${res.replayed}, resolved=${res.resolved}, still_failed=${res.still_failed}, skipped=${res.skipped_already_replayed}, dry_run=${res.dry_run}\n`,
    );
  }
  return EXIT_OK;
}

// -------------------- 3. verify --------------------

interface JobInfo {
  job_id: string;
  tenant_id?: string;
  status: string;
  corrupt_frames: number;
  total_records: number;
  valid_records: number;
  duplicate_records: number;
  dlq_records: number;
}

interface SummaryInfo {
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
  aggregates: Record<
    string,
    {
      device_id: string;
      metric: string;
      unit: string;
      count: number;
      min: number;
      max: number;
      sum: number;
      avg: number;
    }
  >;
}

const REQUIRED_CLEAN_FIELDS = [
  "event_id",
  "device_id",
  "ts",
  "metric",
  "value",
  "unit",
  "level",
  "region",
] as const;

async function cmdVerify(flags: Map<string, string | boolean>): Promise<number> {
  const hubUrl = validateUrlBase(requireStringFlag(flags, "--hub"), "--hub");
  const osUrl = validateUrlBase(requireStringFlag(flags, "--objectstore"), "--objectstore");
  const jobId = requireStringFlag(flags, "--job");
  const tenantId = resolveTenantFlag(flags);
  const bucket = optionalStringFlag(flags, "--bucket") ?? "streamforge";
  const isFull = Boolean(flags.get("--full") ?? false);
  const sampleRaw = optionalStringFlag(flags, "--sample");
  const format = optionalStringFlag(flags, "--format") ?? "json";

  if (format !== "json" && format !== "text") {
    throw new CliUsageError(`Invalid --format for verify: ${format}`);
  }

  let sampleLimit: number | undefined;
  if (sampleRaw !== undefined) {
    if (!/^\d+$/.test(sampleRaw)) {
      throw new CliUsageError(`--sample must be a positive integer: ${sampleRaw}`);
    }
    sampleLimit = Number.parseInt(sampleRaw, 10);
    if (!Number.isSafeInteger(sampleLimit) || sampleLimit < 1) {
      throw new CliUsageError(`--sample must be >= 1`);
    }
  }

  const tenantHeaders = { "X-Tenant-ID": tenantId };
  const [job, summary] = await Promise.all([
    httpJson<JobInfo>("GET", `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, undefined, tenantHeaders),
    httpJson<SummaryInfo>(
      "GET",
      `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`,
      undefined,
      tenantHeaders,
    ),
  ]);

  const issues: string[] = [];

  const expectedSum = job.valid_records + job.duplicate_records + job.dlq_records;
  const conservationOk =
    job.total_records === expectedSum &&
    summary.conservation?.balanced === true &&
    summary.conservation.total_records === job.total_records &&
    summary.conservation.valid_records === job.valid_records &&
    summary.conservation.duplicate_records === job.duplicate_records &&
    summary.conservation.dlq_records === job.dlq_records;

  if (!conservationOk) {
    issues.push(
      `Conservation mismatch: total=${job.total_records}, valid=${job.valid_records}, dup=${job.duplicate_records}, dlq=${job.dlq_records}`,
    );
  }

  const cleanPrefix = `jobs/${jobId}/clean/`;
  const objects = await listAllObjects(osUrl, bucket, cleanPrefix);

  if (job.valid_records > 0 && objects.length === 0) {
    issues.push(`Expected ${job.valid_records} valid records, but no clean objects found under ${cleanPrefix}`);
  }

  const isSampleMode = sampleLimit !== undefined && !isFull;
  const seenIds = new Set<string>();
  const recomputedAgg = new Map<
    string,
    { count: number; sum: number; min: number; max: number }
  >();

  let objectsScanned = 0;
  let recordsScanned = 0;
  let duplicateInSink = 0;

  for (const obj of objects) {
    if (isSampleMode && recordsScanned >= (sampleLimit as number)) {
      break;
    }
    objectsScanned += 1;
    await streamObjectLines(osUrl, bucket, obj.key, (line) => {
      recordsScanned += 1;
      let parsed: Record<string, unknown>;
      try {
        parsed = JSON.parse(line) as Record<string, unknown>;
      } catch {
        issues.push(`Corrupt JSON line in ${obj.key}`);
        return !(isSampleMode && recordsScanned >= (sampleLimit as number));
      }

      if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
        issues.push(`Non-object JSON record in ${obj.key}`);
        return !(isSampleMode && recordsScanned >= (sampleLimit as number));
      }

      for (const reqKey of REQUIRED_CLEAN_FIELDS) {
        if (!(reqKey in parsed)) {
          issues.push(`Missing required field '${reqKey}' in ${obj.key}`);
          break;
        }
      }

      // 兼容检验不含 tenant_id 的 Stage 1 历史洁净记录与含 tenant_id 的 Stage 2 洁净记录
      if ("tenant_id" in parsed && parsed.tenant_id !== undefined) {
        if (typeof parsed.tenant_id !== "string" || !TENANT_ID_REGEX.test(parsed.tenant_id)) {
          issues.push(`Invalid tenant_id field in ${obj.key}: ${String(parsed.tenant_id)}`);
        }
      }

      const evId = String(parsed.event_id ?? "");
      if (!evId) {
        issues.push(`Empty event_id in ${obj.key}`);
      } else if (seenIds.has(evId)) {
        duplicateInSink += 1;
      } else {
        seenIds.add(evId);
      }

      if (isFull) {
        const dev = String(parsed.device_id ?? "");
        const met = String(parsed.metric ?? "");
        const val = Number(parsed.value);
        if (!Number.isFinite(val)) {
          issues.push(`Non-finite numeric value in ${obj.key} for event ${evId}`);
        } else {
          const akey = `${dev}::${met}`;
          const cur = recomputedAgg.get(akey);
          if (!cur) {
            recomputedAgg.set(akey, { count: 1, sum: val, min: val, max: val });
          } else {
            cur.count += 1;
            cur.sum += val;
            if (val < cur.min) cur.min = val;
            if (val > cur.max) cur.max = val;
          }
        }
      }

      if (isSampleMode && recordsScanned >= (sampleLimit as number)) {
        return false;
      }
      return true;
    });
  }

  if (duplicateInSink > 0) {
    issues.push(`Detected ${duplicateInSink} duplicate event_id(s) in clean sink objects`);
  }

  if (isSampleMode) {
    const expectedSampled = Math.min(sampleLimit as number, job.valid_records);
    if (recordsScanned !== expectedSampled) {
      issues.push(`Sample scan expected ${expectedSampled} records, got ${recordsScanned}`);
    }
  } else {
    if (seenIds.size !== job.valid_records || recordsScanned !== job.valid_records) {
      issues.push(
        `Clean sink record count mismatch: valid_records=${job.valid_records}, scanned=${recordsScanned}, unique=${seenIds.size}`,
      );
    }
  }

  let aggregateOk = true;
  if (isFull) {
    const summaryAgg = summary.aggregates ?? {};
    const summaryKeys = Object.keys(summaryAgg).sort();
    const actualKeys = Array.from(recomputedAgg.keys()).sort();

    if (summaryKeys.length !== actualKeys.length) {
      aggregateOk = false;
      issues.push(`Aggregate group count mismatch: summary=${summaryKeys.length}, sink=${actualKeys.length}`);
    }

    for (const k of summaryKeys) {
      const exp = summaryAgg[k];
      const act = recomputedAgg.get(k);
      if (!act) {
        aggregateOk = false;
        issues.push(`Missing aggregate group in sink: ${k}`);
        continue;
      }
      if (act.count !== exp.count) {
        aggregateOk = false;
        issues.push(`Aggregate count mismatch for ${k}: summary=${exp.count}, sink=${act.count}`);
      }
      if (Math.abs(act.sum - exp.sum) > 1e-3) {
        aggregateOk = false;
        issues.push(`Aggregate sum mismatch for ${k}: summary=${exp.sum}, sink=${act.sum}`);
      }
      if (Math.abs(act.min - exp.min) > 1e-3 || Math.abs(act.max - exp.max) > 1e-3) {
        aggregateOk = false;
        issues.push(`Aggregate min/max mismatch for ${k}`);
      }
    }
  }

  const consistent =
    conservationOk && aggregateOk && duplicateInSink === 0 && issues.length === 0;

  const report = {
    consistent,
    job_id: jobId,
    tenant_id: tenantId,
    objects_scanned: objectsScanned,
    records_scanned: recordsScanned,
    unique_event_ids: seenIds.size,
    duplicate_in_sink: duplicateInSink,
    conservation_ok: conservationOk,
    aggregate_ok: aggregateOk,
    issues,
  };

  if (format === "json") {
    process.stdout.write(JSON.stringify(report, null, 2) + "\n");
  } else {
    process.stdout.write(
      [
        `Verify [${jobId}] (tenant=${tenantId}): consistent=${consistent}`,
        `  Objects Scanned : ${objectsScanned}`,
        `  Records Scanned : ${recordsScanned} (unique=${seenIds.size}, dup=${duplicateInSink})`,
        `  Conservation OK : ${conservationOk}`,
        `  Aggregate OK    : ${aggregateOk}`,
        ...(issues.length > 0 ? [`  Issues          : ${issues.join("; ")}`] : []),
      ].join("\n") + "\n",
    );
  }

  return consistent ? EXIT_OK : EXIT_VERIFY_FAIL;
}

// -------------------- 4. diagnose --------------------

class NdjsonStreamWriter {
  private stream: fs.WriteStream | null = null;
  private isStdout: boolean;

  constructor(outTarget: string) {
    if (outTarget === "-") {
      this.isStdout = true;
    } else {
      this.isStdout = false;
      const parent = path.dirname(path.resolve(outTarget));
      fs.mkdirSync(parent, { recursive: true });
      this.stream = fs.createWriteStream(outTarget, { encoding: "utf-8" });
    }
  }

  async writeRecord(obj: Record<string, unknown>): Promise<void> {
    const line = JSON.stringify(obj) + "\n";
    if (this.isStdout) {
      if (!process.stdout.write(line)) {
        await new Promise<void>((resolve) => process.stdout.once("drain", resolve));
      }
      return;
    }
    const ws = this.stream!;
    if (!ws.write(line)) {
      await new Promise<void>((resolve, reject) => {
        ws.once("drain", resolve);
        ws.once("error", reject);
      });
    }
  }

  async close(): Promise<void> {
    if (this.stream) {
      const ws = this.stream;
      await new Promise<void>((resolve, reject) => {
        ws.end(() => resolve());
        ws.once("error", reject);
      });
    }
  }
}

async function cmdDiagnose(flags: Map<string, string | boolean>): Promise<number> {
  const t0 = performance.now();
  const hubUrl = validateUrlBase(requireStringFlag(flags, "--hub"), "--hub");
  const osUrl = validateUrlBase(requireStringFlag(flags, "--objectstore"), "--objectstore");
  const jobId = requireStringFlag(flags, "--job");
  const tenantId = resolveTenantFlag(flags);
  const bucket = optionalStringFlag(flags, "--bucket") ?? "streamforge";
  const outTarget = requireStringFlag(flags, "--out");
  const format = optionalStringFlag(flags, "--format") ?? "ndjson";

  if (format !== "ndjson") {
    throw new CliUsageError(`diagnose only supports --format ndjson, got: ${format}`);
  }

  const tenantHeaders = { "X-Tenant-ID": tenantId };
  const [health, job, summary] = await Promise.all([
    httpJson<{ status: string }>("GET", `${hubUrl}/health`, undefined, tenantHeaders),
    httpJson<JobInfo>("GET", `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, undefined, tenantHeaders),
    httpJson<SummaryInfo>(
      "GET",
      `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`,
      undefined,
      tenantHeaders,
    ),
  ]);

  const cleanPrefix = `jobs/${jobId}/clean/`;
  const objects = await listAllObjects(osUrl, bucket, cleanPrefix);

  const writer = new NdjsonStreamWriter(outTarget);
  let totalLines = 0;
  let dlqEmitted = 0;

  try {
    // 1) header
    await writer.writeRecord({
      type: "header",
      job_id: jobId,
      tenant_id: tenantId,
      generated_at: new Date().toISOString(),
      job_status: job.status,
      hub_status: health.status,
    });
    totalLines += 1;

    // 2) device_summary
    const aggMap = summary.aggregates ?? {};
    const sortedKeys = Object.keys(aggMap).sort();
    for (const k of sortedKeys) {
      const a = aggMap[k];
      await writer.writeRecord({
        type: "device_summary",
        device_id: a.device_id,
        metric: a.metric,
        count: a.count,
        min: a.min,
        max: a.max,
        avg: a.avg,
      });
      totalLines += 1;
    }

    // 3) 分页流式拉取并写出 dlq_record
    let dlqOffset = 0;
    const dlqLimit = 200;
    while (true) {
      const q = new URLSearchParams({
        limit: String(dlqLimit),
        offset: String(dlqOffset),
      });
      const page = await httpJson<{
        total: number;
        items: Array<{
          dlq_id: string;
          stage: string;
          error_code: string;
          source_file: string;
          source_offset: number;
        }>;
      }>(
        "GET",
        `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq?${q.toString()}`,
        undefined,
        tenantHeaders,
      );

      const items = Array.isArray(page.items) ? page.items : [];
      for (const d of items) {
        await writer.writeRecord({
          type: "dlq_record",
          dlq_id: d.dlq_id,
          stage: d.stage,
          error_code: d.error_code,
          source_file: d.source_file,
          source_offset: d.source_offset,
        });
        dlqEmitted += 1;
        totalLines += 1;
      }
      dlqOffset += items.length;
      if (items.length === 0 || dlqOffset >= (page.total ?? 0)) {
        break;
      }
    }

    // 4) 流式扫描洁净分片检测一致性与异常告警
    const anomalies: Array<{ code: string; message: string }> = [];
    let consistent = true;

    const expectedTotal = job.valid_records + job.duplicate_records + job.dlq_records;
    if (job.total_records !== expectedTotal || summary.conservation?.balanced !== true) {
      consistent = false;
      anomalies.push({
        code: "ANOMALY_CONSERVATION_MISMATCH",
        message: `Record conservation violated: total=${job.total_records}, sum=${expectedTotal}`,
      });
    }

    if ((job.corrupt_frames ?? 0) > 0) {
      anomalies.push({
        code: "WARN_CORRUPT_FRAMES",
        message: `Detected ${job.corrupt_frames} corrupt binary frame(s) skipped during ingestion`,
      });
    }

    const seenIds = new Set<string>();
    let sinkRecords = 0;
    let sinkDups = 0;
    for (const obj of objects) {
      await streamObjectLines(osUrl, bucket, obj.key, (line) => {
        sinkRecords += 1;
        try {
          const parsed = JSON.parse(line) as Record<string, unknown>;
          const evId = String(parsed.event_id ?? "");
          if (seenIds.has(evId)) {
            sinkDups += 1;
          } else if (evId) {
            seenIds.add(evId);
          }
        } catch {
          consistent = false;
          anomalies.push({
            code: "ANOMALY_CORRUPT_SINK_LINE",
            message: `Corrupt JSON line in clean shard ${obj.key}`,
          });
        }
        return true;
      });
    }

    if (sinkDups > 0) {
      consistent = false;
      anomalies.push({
        code: "ANOMALY_DUPLICATE_IN_SINK",
        message: `Found ${sinkDups} duplicate event_id(s) in ObjectStore clean shards`,
      });
    }

    if (seenIds.size !== job.valid_records || sinkRecords !== job.valid_records) {
      consistent = false;
      anomalies.push({
        code: "ANOMALY_SINK_COUNT_MISMATCH",
        message: `Expected ${job.valid_records} clean records in ObjectStore, found ${sinkRecords} (unique=${seenIds.size})`,
      });
    }

    for (const anom of anomalies) {
      await writer.writeRecord({
        type: "anomaly",
        code: anom.code,
        message: anom.message,
      });
      totalLines += 1;
    }

    // 5) footer
    totalLines += 1;
    const durationMs = Math.round((performance.now() - t0) * 100) / 100;
    await writer.writeRecord({
      type: "footer",
      total_lines: totalLines,
      dlq_emitted: dlqEmitted,
      consistent,
      duration_ms: durationMs,
    });
  } finally {
    await writer.close();
  }

  return EXIT_OK;
}

// -------------------- Main Dispatch --------------------

async function run(): Promise<number> {
  const rawArgs = process.argv.slice(2);
  if (rawArgs.length === 0) {
    throw new CliUsageError("Missing subcommand (expected: status | dlq replay | verify | diagnose)");
  }

  const parsed = parseCliArgs(rawArgs);
  const pos = parsed.positionals;

  if (pos.length === 0) {
    throw new CliUsageError("Missing subcommand");
  }

  if (pos[0] === "status" && pos.length === 1) {
    return await cmdStatus(parsed.flags);
  }
  if (pos[0] === "dlq" && pos[1] === "replay" && pos.length === 2) {
    return await cmdDlqReplay(parsed.flags);
  }
  if (pos[0] === "verify" && pos.length === 1) {
    return await cmdVerify(parsed.flags);
  }
  if (pos[0] === "diagnose" && pos.length === 1) {
    return await cmdDiagnose(parsed.flags);
  }

  throw new CliUsageError(`Unknown subcommand: ${pos.join(" ")}`);
}

run()
  .then((code) => {
    process.exitCode = code;
  })
  .catch((err: unknown) => {
    if (err instanceof CliUsageError) {
      process.stderr.write(`Error: ${err.message}\n`);
      process.exitCode = EXIT_ARG_ERROR;
    } else if (err instanceof CliNetworkError) {
      process.stderr.write(`Network/HTTP Error: ${err.message}\n`);
      process.exitCode = EXIT_NET_ERROR;
    } else {
      process.stderr.write(`Unexpected Error: ${err instanceof Error ? err.message : String(err)}\n`);
      process.exitCode = EXIT_NET_ERROR;
    }
  });
