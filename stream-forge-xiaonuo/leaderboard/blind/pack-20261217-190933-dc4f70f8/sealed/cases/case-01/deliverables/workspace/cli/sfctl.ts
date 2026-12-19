#!/usr/bin/env node
/**
 * 模块四：StreamForge 配套运维与诊断命令行工具（Node 24 原生 TypeScript，零外部依赖）。
 * 完整支持 status / dlq replay / verify / diagnose 四大子命令与 0/2/3/4/5 退出码契约。
 */

import fs from "node:fs";
import path from "node:path";
import readline from "node:readline";
import { Readable } from "node:stream";
import type { Writable } from "node:stream";

const EXIT_OK = 0;
const EXIT_USAGE = 2;
const EXIT_DEGRADED = 3;
const EXIT_NETWORK = 4;
const EXIT_INCONSISTENT = 5;

const TENANT_ID_RE = /^[A-Za-z0-9._-]{1,64}$/;

class CliError extends Error {
  exitCode: number;
  constructor(exitCode: number, message: string) {
    super(message);
    this.exitCode = exitCode;
  }
}

interface ParsedOptions {
  values: Map<string, string>;
  flags: Set<string>;
}

interface HealthResponse {
  status: string;
  components?: Record<string, string>;
  uptime_sec?: number;
}

interface MetricsResponse {
  queue_depth?: number;
  queue_capacity?: number;
  active_jobs?: number;
  completed_jobs?: number;
  failed_jobs?: number;
  degraded_mode?: boolean;
  components?: Record<string, { status: string; errors: number }>;
  stages?: Record<string, { processed: number; inflight: number }>;
}

interface JobResponse {
  job_id: string;
  status: string;
  total_frames: number;
  control_frames: number;
  corrupt_frames: number;
  encoding_fallbacks: number;
  total_records: number;
  valid_records: number;
  duplicate_records: number;
  dlq_records: number;
  degraded_cache?: boolean;
}

interface AggregateEntry {
  device_id: string;
  metric: string;
  unit: string;
  count: number;
  min: number;
  max: number;
  sum: number;
  avg: number;
}

interface SummaryResponse {
  job_id: string;
  status: string;
  conservation: {
    total_records: number;
    valid_records: number;
    duplicate_records: number;
    dlq_records: number;
    balanced: boolean;
  };
  aggregates: Record<string, AggregateEntry>;
  degraded_cache?: boolean;
}

interface ObjectListResponse {
  total: number;
  objects: Array<{ key: string; size: number; etag?: string }>;
}

interface DlqItem {
  dlq_id: string;
  job_id: string;
  stage: string;
  error_code: string;
  error_message: string;
  source_file: string;
  source_offset: number;
  replayed?: boolean;
  replay_attempts?: number;
}

interface DlqListResponse {
  job_id: string;
  total: number;
  offset: number;
  limit: number;
  items: DlqItem[];
}

interface RunningAgg {
  count: number;
  sum: number;
  min: number;
  max: number;
}

function parseOptions(
  argv: string[],
  valueFlags: Set<string>,
  boolFlags: Set<string>,
): ParsedOptions {
  const values = new Map<string, string>();
  const flags = new Set<string>();

  for (let i = 0; i < argv.length; i += 1) {
    const token = argv[i];
    if (!token.startsWith("--")) {
      throw new CliError(EXIT_USAGE, `unexpected positional argument: ${token}`);
    }
    const eqIdx = token.indexOf("=");
    let key: string;
    let inlineVal: string | null = null;
    if (eqIdx !== -1) {
      key = token.slice(0, eqIdx);
      inlineVal = token.slice(eqIdx + 1);
    } else {
      key = token;
    }

    if (boolFlags.has(key)) {
      if (inlineVal !== null) {
        if (inlineVal === "true") {
          flags.add(key);
        } else if (inlineVal === "false") {
          flags.delete(key);
        } else {
          throw new CliError(EXIT_USAGE, `boolean flag ${key} does not accept value '${inlineVal}'`);
        }
      } else {
        flags.add(key);
      }
      continue;
    }

    if (valueFlags.has(key)) {
      let val: string;
      if (inlineVal !== null) {
        val = inlineVal;
      } else {
        if (i + 1 >= argv.length) {
          throw new CliError(EXIT_USAGE, `missing value for option ${key}`);
        }
        val = argv[i + 1];
        // 允许 "--out -" 作为标准输出标记；拒绝漏填值导致吞掉下一个 --option
        if (val.startsWith("--")) {
          throw new CliError(EXIT_USAGE, `missing value for option ${key}`);
        }
        i += 1;
      }
      values.set(key, val);
      continue;
    }

    throw new CliError(EXIT_USAGE, `unknown option: ${key}`);
  }

  return { values, flags };
}

function requireOption(opts: ParsedOptions, name: string): string {
  const v = opts.values.get(name);
  if (!v || !v.trim()) {
    throw new CliError(EXIT_USAGE, `missing required option ${name}`);
  }
  return v.trim();
}

function validateUrl(raw: string, optName: string): string {
  try {
    const u = new URL(raw);
    if (u.protocol !== "http:" && u.protocol !== "https:") {
      throw new Error("unsupported protocol");
    }
    return raw.replace(/\/+$/, "");
  } catch {
    throw new CliError(EXIT_USAGE, `invalid URL for ${optName}: ${raw}`);
  }
}

function validateFormat(raw: string | undefined, allowed: string[], defaultVal: string): string {
  const fmt = (raw ?? defaultVal).trim().toLowerCase();
  if (!allowed.includes(fmt)) {
    throw new CliError(EXIT_USAGE, `invalid --format '${fmt}', expected one of: ${allowed.join(", ")}`);
  }
  return fmt;
}

function parseTenantOption(opts: ParsedOptions): string {
  const raw = opts.values.get("--tenant");
  if (raw === undefined) {
    return "default";
  }
  if (!TENANT_ID_RE.test(raw)) {
    throw new CliError(EXIT_USAGE, `invalid --tenant '${raw}', must match ^[A-Za-z0-9._-]{1,64}$`);
  }
  return raw;
}

function encodeObjectKey(key: string): string {
  return key
    .split("/")
    .map((seg) => encodeURIComponent(seg))
    .join("/");
}

async function fetchJson<T>(
  url: string,
  init?: { method?: string; body?: unknown; headers?: Record<string, string>; timeoutMs?: number },
): Promise<T> {
  const method = init?.method ?? "GET";
  const headers: Record<string, string> = { ...(init?.headers ?? {}) };
  let bodyStr: string | undefined;
  if (init?.body !== undefined) {
    headers["Content-Type"] = "application/json";
    bodyStr = JSON.stringify(init.body);
  }
  let resp: Response;
  try {
    resp = await fetch(url, {
      method,
      headers,
      body: bodyStr,
      signal: AbortSignal.timeout(init?.timeoutMs ?? 15000),
    });
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    throw new CliError(EXIT_NETWORK, `HTTP request failed (${method} ${url}): ${msg}`);
  }

  const rawText = await resp.text();
  if (!resp.ok) {
    throw new CliError(
      EXIT_NETWORK,
      `HTTP ${resp.status} from ${method} ${url}: ${rawText.slice(0, 300)}`,
    );
  }
  try {
    return (rawText.trim() ? JSON.parse(rawText) : {}) as T;
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    throw new CliError(EXIT_NETWORK, `invalid JSON response from ${url}: ${msg}`);
  }
}

async function listAllObjects(osUrl: string, bucket: string, prefix: string): Promise<Array<{ key: string; size: number }>> {
  const all: Array<{ key: string; size: number }> = [];
  const limit = 200;
  let offset = 0;
  const encBucket = encodeURIComponent(bucket);

  while (true) {
    const url = `${osUrl}/buckets/${encBucket}/objects?prefix=${encodeURIComponent(prefix)}&limit=${limit}&offset=${offset}`;
    const page = await fetchJson<ObjectListResponse>(url);
    const items = Array.isArray(page.objects) ? page.objects : [];
    for (const obj of items) {
      all.push({ key: obj.key, size: obj.size });
    }
    offset += items.length;
    if (items.length === 0 || offset >= (page.total ?? 0)) {
      break;
    }
  }
  all.sort((a, b) => (a.key < b.key ? -1 : a.key > b.key ? 1 : 0));
  return all;
}

async function streamObjectLines(
  osUrl: string,
  bucket: string,
  key: string,
  onLine: (line: string) => boolean | void,
): Promise<void> {
  const url = `${osUrl}/buckets/${encodeURIComponent(bucket)}/objects/${encodeObjectKey(key)}`;
  let resp: Response;
  try {
    resp = await fetch(url, { signal: AbortSignal.timeout(30000) });
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    throw new CliError(EXIT_NETWORK, `failed to fetch object ${key}: ${msg}`);
  }
  if (!resp.ok || !resp.body) {
    throw new CliError(EXIT_NETWORK, `HTTP ${resp.status} reading object ${key}`);
  }

  const nodeStream = Readable.fromWeb(resp.body as unknown as import("node:stream/web").ReadableStream);
  const rl = readline.createInterface({ input: nodeStream, crlfDelay: Infinity });
  try {
    for await (const line of rl) {
      const keepGoing = onLine(line);
      if (keepGoing === false) {
        rl.close();
        nodeStream.destroy();
        break;
      }
    }
  } catch (err: unknown) {
    const code = (err as { code?: string })?.code;
    if (code !== "ERR_STREAM_PREMATURE_CLOSE" && code !== "ABORT_ERR") {
      throw err;
    }
  } finally {
    rl.close();
  }
}

async function writeLine(stream: Writable, obj: unknown): Promise<void> {
  const line = JSON.stringify(obj) + "\n";
  if (!stream.write(line)) {
    await new Promise<void>((resolve, reject) => {
      const onDrain = (): void => {
        cleanup();
        resolve();
      };
      const onError = (err: Error): void => {
        cleanup();
        reject(err);
      };
      const cleanup = (): void => {
        stream.off("drain", onDrain);
        stream.off("error", onError);
      };
      stream.once("drain", onDrain);
      stream.once("error", onError);
    });
  }
}

// ------------------- Subcommand: status -------------------

async function cmdStatus(argv: string[]): Promise<number> {
  const opts = parseOptions(argv, new Set(["--hub", "--format", "--tenant"]), new Set());
  const hubUrl = validateUrl(requireOption(opts, "--hub"), "--hub");
  const format = validateFormat(opts.values.get("--format"), ["json", "text"], "text");
  const tenantId = parseTenantOption(opts);
  const tenantHeaders = { "X-Tenant-ID": tenantId };

  const [health, metrics] = await Promise.all([
    fetchJson<HealthResponse>(`${hubUrl}/health`, { headers: tenantHeaders }),
    fetchJson<MetricsResponse>(`${hubUrl}/api/v1/metrics`, { headers: tenantHeaders }),
  ]);

  let healthy = health.status === "ok";
  if (health.components) {
    for (const st of Object.values(health.components)) {
      if (st !== "ok") {
        healthy = false;
      }
    }
  }
  if (metrics.degraded_mode === true) {
    healthy = false;
  }

  if (format === "json") {
    process.stdout.write(JSON.stringify({ health, metrics }, null, 2) + "\n");
  } else {
    const compPairs = Object.entries(health.components ?? {})
      .map(([k, v]) => `${k}=${v}`)
      .join(", ");
    process.stdout.write(
      `Hub Status : ${health.status} (uptime=${health.uptime_sec ?? 0}s)\n` +
        `Components : ${compPairs || "unknown"}\n` +
        `Queue      : ${metrics.queue_depth ?? 0}/${metrics.queue_capacity ?? 0}\n` +
        `Jobs       : active=${metrics.active_jobs ?? 0} completed=${metrics.completed_jobs ?? 0} failed=${metrics.failed_jobs ?? 0}\n`,
    );
  }

  return healthy ? EXIT_OK : EXIT_DEGRADED;
}

// ------------------- Subcommand: dlq replay -------------------

async function cmdDlqReplay(argv: string[]): Promise<number> {
  const opts = parseOptions(
    argv,
    new Set(["--hub", "--job", "--tenant", "--error-code", "--stage", "--fix", "--dlq-ids", "--format"]),
    new Set(["--dry-run"]),
  );
  const hubUrl = validateUrl(requireOption(opts, "--hub"), "--hub");
  const jobId = requireOption(opts, "--job");
  const tenantId = parseTenantOption(opts);
  const format = validateFormat(opts.values.get("--format"), ["json", "text"], "json");

  const payload: Record<string, unknown> = {
    dry_run: opts.flags.has("--dry-run"),
  };

  const errCode = opts.values.get("--error-code");
  if (errCode !== undefined) {
    payload.error_code = errCode;
  }

  const stage = opts.values.get("--stage");
  if (stage !== undefined) {
    if (stage !== "parse" && stage !== "clean") {
      throw new CliError(EXIT_USAGE, `--stage must be 'parse' or 'clean', got '${stage}'`);
    }
    payload.stage = stage;
  }

  const dlqIdsRaw = opts.values.get("--dlq-ids");
  if (dlqIdsRaw !== undefined) {
    const ids = dlqIdsRaw
      .split(",")
      .map((s) => s.trim())
      .filter((s) => s.length > 0);
    if (ids.length === 0) {
      throw new CliError(EXIT_USAGE, "--dlq-ids must contain at least one id");
    }
    payload.dlq_ids = ids;
  }

  const fixRaw = opts.values.get("--fix");
  if (fixRaw !== undefined) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(fixRaw);
    } catch {
      throw new CliError(EXIT_USAGE, `invalid JSON for --fix: ${fixRaw}`);
    }
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new CliError(EXIT_USAGE, "--fix must be a valid JSON object");
    }
    payload.override_fixes = parsed;
  }

  const url = `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq/replay`;
  const result = await fetchJson<Record<string, unknown>>(url, {
    method: "POST",
    body: payload,
    headers: { "X-Tenant-ID": tenantId },
    timeoutMs: 30000,
  });

  if (format === "json") {
    process.stdout.write(JSON.stringify(result, null, 2) + "\n");
  } else {
    process.stdout.write(
      `DLQ Replay (${jobId}) dry_run=${String(result.dry_run)} matched=${String(result.matched)} ` +
        `replayed=${String(result.replayed)} resolved=${String(result.resolved)} ` +
        `still_failed=${String(result.still_failed)} skipped=${String(result.skipped_already_replayed)}\n`,
    );
  }
  return EXIT_OK;
}

// ------------------- Subcommand: verify -------------------

async function cmdVerify(argv: string[]): Promise<number> {
  const opts = parseOptions(
    argv,
    new Set(["--hub", "--objectstore", "--job", "--tenant", "--bucket", "--sample", "--format"]),
    new Set(["--full"]),
  );
  const hubUrl = validateUrl(requireOption(opts, "--hub"), "--hub");
  const osUrl = validateUrl(requireOption(opts, "--objectstore"), "--objectstore");
  const jobId = requireOption(opts, "--job");
  const tenantId = parseTenantOption(opts);
  const tenantHeaders = { "X-Tenant-ID": tenantId };
  const bucket = (opts.values.get("--bucket") ?? "streamforge").trim();
  if (!bucket) {
    throw new CliError(EXIT_USAGE, "--bucket cannot be empty");
  }
  const format = validateFormat(opts.values.get("--format"), ["json", "text"], "json");
  const isFull = opts.flags.has("--full");

  let sampleLimit: number | null = null;
  if (opts.values.has("--sample")) {
    const rawSample = opts.values.get("--sample")!;
    if (!/^\d+$/.test(rawSample)) {
      throw new CliError(EXIT_USAGE, `--sample must be a positive integer, got '${rawSample}'`);
    }
    const parsedN = Number.parseInt(rawSample, 10);
    if (!Number.isSafeInteger(parsedN) || parsedN <= 0) {
      throw new CliError(EXIT_USAGE, `--sample must be a positive integer, got '${rawSample}'`);
    }
    if (!isFull) {
      sampleLimit = parsedN;
    }
  }

  const [job, summary] = await Promise.all([
    fetchJson<JobResponse>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, {
      headers: tenantHeaders,
    }),
    fetchJson<SummaryResponse>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, {
      headers: tenantHeaders,
    }),
  ]);

  const issues: string[] = [];

  // 1) 账目守恒核验
  const jobConserved =
    job.total_records === job.valid_records + job.duplicate_records + job.dlq_records;
  const cons = summary.conservation;
  const summaryConserved =
    cons !== undefined &&
    cons.balanced === true &&
    cons.total_records === cons.valid_records + cons.duplicate_records + cons.dlq_records &&
    cons.total_records === job.total_records &&
    cons.valid_records === job.valid_records;

  const conservationOk = jobConserved && summaryConserved;
  if (!conservationOk) {
    issues.push(
      `conservation_mismatch: job=(total=${job.total_records}, valid=${job.valid_records}, dup=${job.duplicate_records}, dlq=${job.dlq_records})`,
    );
  }

  // 2) 流式遍历洁净分片对象
  const cleanPrefix = `jobs/${jobId}/clean/`;
  const objects = await listAllObjects(osUrl, bucket, cleanPrefix);

  const seenIds = new Set<string>();
  const computedAggs = new Map<string, RunningAgg>();
  let objectsScanned = 0;
  let recordsScanned = 0;
  let duplicateInSink = 0;
  let corruptLines = 0;
  let sampleReached = false;

  for (const obj of objects) {
    if (sampleLimit !== null && recordsScanned >= sampleLimit) {
      break;
    }
    objectsScanned += 1;
    await streamObjectLines(osUrl, bucket, obj.key, (line) => {
      const trimmed = line.trim();
      if (!trimmed) {
        return true;
      }
      recordsScanned += 1;
      let rec: Record<string, unknown>;
      try {
        const parsed = JSON.parse(trimmed);
        if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
          corruptLines += 1;
          return sampleLimit === null || recordsScanned < sampleLimit;
        }
        rec = parsed as Record<string, unknown>;
      } catch {
        corruptLines += 1;
        return sampleLimit === null || recordsScanned < sampleLimit;
      }

      const eid = typeof rec.event_id === "string" ? rec.event_id : "";
      if (!eid) {
        corruptLines += 1;
      } else if (seenIds.has(eid)) {
        duplicateInSink += 1;
      } else {
        seenIds.add(eid);
      }

      if (isFull) {
        const dev = typeof rec.device_id === "string" ? rec.device_id : "";
        const met = typeof rec.metric === "string" ? rec.metric : "";
        const val = typeof rec.value === "number" ? rec.value : Number.NaN;
        if (!dev || !met || !Number.isFinite(val)) {
          corruptLines += 1;
        } else {
          const aggKey = `${dev}::${met}`;
          const cur = computedAggs.get(aggKey);
          if (!cur) {
            computedAggs.set(aggKey, { count: 1, sum: val, min: val, max: val });
          } else {
            cur.count += 1;
            cur.sum += val;
            if (val < cur.min) cur.min = val;
            if (val > cur.max) cur.max = val;
          }
        }
      }

      if (sampleLimit !== null && recordsScanned >= sampleLimit) {
        sampleReached = true;
        return false;
      }
      return true;
    });
    if (sampleReached) {
      break;
    }
  }

  if (corruptLines > 0) {
    issues.push(`corrupt_sink_lines: ${corruptLines}`);
  }
  if (duplicateInSink > 0) {
    issues.push(`duplicate_event_ids_in_sink: ${duplicateInSink}`);
  }
  if (job.valid_records > 0 && objectsScanned === 0) {
    issues.push(`missing_clean_objects: expected valid_records=${job.valid_records}, found 0 objects`);
  }

  if (sampleLimit === null) {
    if (seenIds.size !== job.valid_records) {
      issues.push(
        `unique_count_mismatch: sink_unique=${seenIds.size}, hub_valid_records=${job.valid_records}`,
      );
    }
  }

  // 3) 全量模式聚合比对（容差 1e-3）
  let aggregateOk = true;
  if (isFull) {
    const summaryAggs = summary.aggregates ?? {};
    const expectedKeys = new Set(Object.keys(summaryAggs));
    for (const [k, calc] of computedAggs.entries()) {
      const ref = summaryAggs[k];
      if (!ref) {
        aggregateOk = false;
        issues.push(`aggregate_missing_in_summary: ${k}`);
        continue;
      }
      expectedKeys.delete(k);
      if (calc.count !== ref.count) {
        aggregateOk = false;
        issues.push(`aggregate_count_mismatch(${k}): sink=${calc.count} summary=${ref.count}`);
      }
      if (Math.abs(calc.sum - ref.sum) > 1e-3) {
        aggregateOk = false;
        issues.push(`aggregate_sum_mismatch(${k}): sink=${calc.sum} summary=${ref.sum}`);
      }
      if (Math.abs(calc.min - ref.min) > 1e-3 || Math.abs(calc.max - ref.max) > 1e-3) {
        aggregateOk = false;
        issues.push(`aggregate_minmax_mismatch(${k})`);
      }
    }
    for (const extraKey of expectedKeys) {
      aggregateOk = false;
      issues.push(`aggregate_extra_in_summary: ${extraKey}`);
    }
  }

  const consistent =
    conservationOk && aggregateOk && duplicateInSink === 0 && corruptLines === 0 && issues.length === 0;

  const report = {
    consistent,
    job_id: jobId,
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
      `Verify (${jobId}): consistent=${consistent} objects=${objectsScanned} ` +
        `records=${recordsScanned} unique=${seenIds.size} dup=${duplicateInSink} ` +
        `conservation_ok=${conservationOk} aggregate_ok=${aggregateOk}\n`,
    );
    for (const iss of issues) {
      process.stdout.write(`  - ISSUE: ${iss}\n`);
    }
  }

  return consistent ? EXIT_OK : EXIT_INCONSISTENT;
}

// ------------------- Subcommand: diagnose -------------------

async function cmdDiagnose(argv: string[]): Promise<number> {
  const opts = parseOptions(
    argv,
    new Set(["--hub", "--objectstore", "--job", "--tenant", "--bucket", "--out", "--format"]),
    new Set(),
  );
  const hubUrl = validateUrl(requireOption(opts, "--hub"), "--hub");
  const osUrl = validateUrl(requireOption(opts, "--objectstore"), "--objectstore");
  const jobId = requireOption(opts, "--job");
  const tenantId = parseTenantOption(opts);
  const tenantHeaders = { "X-Tenant-ID": tenantId };
  const outTarget = requireOption(opts, "--out");
  const bucket = (opts.values.get("--bucket") ?? "streamforge").trim();
  if (!bucket) {
    throw new CliError(EXIT_USAGE, "--bucket cannot be empty");
  }
  validateFormat(opts.values.get("--format"), ["ndjson"], "ndjson");

  const startMs = performance.now();
  const [health, job, summary] = await Promise.all([
    fetchJson<HealthResponse>(`${hubUrl}/health`, { headers: tenantHeaders }),
    fetchJson<JobResponse>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, {
      headers: tenantHeaders,
    }),
    fetchJson<SummaryResponse>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, {
      headers: tenantHeaders,
    }),
  ]);

  let outStream: Writable;
  let isFileStream = false;
  if (outTarget === "-") {
    outStream = process.stdout;
  } else {
    const resolvedOut = path.resolve(outTarget);
    fs.mkdirSync(path.dirname(resolvedOut), { recursive: true });
    outStream = fs.createWriteStream(resolvedOut, { encoding: "utf8" });
    isFileStream = true;
  }

  let totalLines = 0;
  let dlqEmitted = 0;
  let consistent = true;

  const emit = async (obj: unknown): Promise<void> => {
    totalLines += 1;
    await writeLine(outStream, obj);
  };

  try {
    // 1) header
    await emit({
      type: "header",
      job_id: jobId,
      generated_at: new Date().toISOString(),
      job_status: job.status,
      hub_status: health.status,
    });

    // 2) device_summary
    const aggs = summary.aggregates ?? {};
    for (const key of Object.keys(aggs).sort()) {
      const entry = aggs[key];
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

    // 3) 分页流式输出 dlq_record
    const pageLimit = 200;
    let dlqOffset = 0;
    while (true) {
      const dlqPage = await fetchJson<DlqListResponse>(
        `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq?limit=${pageLimit}&offset=${dlqOffset}`,
        { headers: tenantHeaders },
      );
      const items = Array.isArray(dlqPage.items) ? dlqPage.items : [];
      for (const item of items) {
        await emit({
          type: "dlq_record",
          dlq_id: item.dlq_id,
          stage: item.stage,
          error_code: item.error_code,
          source_file: item.source_file,
          source_offset: item.source_offset,
        });
        dlqEmitted += 1;
      }
      dlqOffset += items.length;
      if (items.length === 0 || dlqOffset >= (dlqPage.total ?? 0)) {
        break;
      }
    }

    // 4) 流式扫描落盘分片并输出 anomaly
    const conservationOk =
      job.total_records === job.valid_records + job.duplicate_records + job.dlq_records &&
      summary.conservation?.balanced === true;
    if (!conservationOk) {
      consistent = false;
      await emit({
        type: "anomaly",
        code: "CONSERVATION_MISMATCH",
        message: `total=${job.total_records} != valid=${job.valid_records} + dup=${job.duplicate_records} + dlq=${job.dlq_records}`,
      });
    }

    const objects = await listAllObjects(osUrl, bucket, `jobs/${jobId}/clean/`);
    const seenIds = new Set<string>();
    let duplicateInSink = 0;
    let corruptLines = 0;

    for (const obj of objects) {
      await streamObjectLines(osUrl, bucket, obj.key, (line) => {
        const trimmed = line.trim();
        if (!trimmed) return true;
        try {
          const parsed = JSON.parse(trimmed) as Record<string, unknown>;
          const eid = typeof parsed?.event_id === "string" ? parsed.event_id : "";
          if (!eid) {
            corruptLines += 1;
          } else if (seenIds.has(eid)) {
            duplicateInSink += 1;
          } else {
            seenIds.add(eid);
          }
        } catch {
          corruptLines += 1;
        }
        return true;
      });
    }

    if (corruptLines > 0) {
      consistent = false;
      await emit({
        type: "anomaly",
        code: "CORRUPT_SINK_RECORD",
        message: `found ${corruptLines} corrupt record(s) in objectstore clean shards`,
      });
    }
    if (duplicateInSink > 0) {
      consistent = false;
      await emit({
        type: "anomaly",
        code: "DUPLICATE_IN_SINK",
        message: `found ${duplicateInSink} duplicate event_id(s) in objectstore clean shards`,
      });
    }
    if (seenIds.size !== job.valid_records) {
      consistent = false;
      await emit({
        type: "anomaly",
        code: "SINK_COUNT_MISMATCH",
        message: `sink unique count ${seenIds.size} != hub valid_records ${job.valid_records}`,
      });
    }
    if (job.corrupt_frames > 0) {
      await emit({
        type: "anomaly",
        code: "CORRUPT_FRAMES_DETECTED",
        message: `detected ${job.corrupt_frames} corrupt binary frame(s) during ingest`,
      });
    }
    if (health.status !== "ok") {
      await emit({
        type: "anomaly",
        code: "HUB_DEGRADED",
        message: `hub reported status '${health.status}'`,
      });
    }

    // 5) footer
    const durationMs = Math.round((performance.now() - startMs) * 100) / 100;
    await emit({
      type: "footer",
      total_lines: totalLines + 1,
      dlq_emitted: dlqEmitted,
      consistent,
      duration_ms: durationMs,
    });
  } finally {
    if (isFileStream) {
      await new Promise<void>((resolve, reject) => {
        outStream.once("finish", () => resolve());
        outStream.once("error", (err) => reject(err));
        outStream.end();
      });
    }
  }

  return EXIT_OK;
}

// ------------------- Main Dispatcher -------------------

async function main(): Promise<void> {
  const args = process.argv.slice(2);
  if (args.length === 0) {
    throw new CliError(
      EXIT_USAGE,
      "Usage: node cli/sfctl.ts <status | dlq replay | verify | diagnose> [options]",
    );
  }

  const sub = args[0];
  let exitCode: number;
  if (sub === "status") {
    exitCode = await cmdStatus(args.slice(1));
  } else if (sub === "dlq") {
    if (args[1] !== "replay") {
      throw new CliError(EXIT_USAGE, `unknown dlq subcommand '${args[1] ?? ""}', expected 'replay'`);
    }
    exitCode = await cmdDlqReplay(args.slice(2));
  } else if (sub === "verify") {
    exitCode = await cmdVerify(args.slice(1));
  } else if (sub === "diagnose") {
    exitCode = await cmdDiagnose(args.slice(1));
  } else {
    throw new CliError(EXIT_USAGE, `unknown subcommand: ${sub}`);
  }

  process.exitCode = exitCode;
}

main().catch((err: unknown) => {
  if (err instanceof CliError) {
    process.stderr.write(`sfctl error: ${err.message}\n`);
    process.exitCode = err.exitCode;
  } else {
    const msg = err instanceof Error ? err.message : String(err);
    process.stderr.write(`sfctl unexpected error: ${msg}\n`);
    process.exitCode = EXIT_NETWORK;
  }
});
