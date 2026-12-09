#!/usr/bin/env node
/**
 * 模块四：StreamForge 配套运维与诊断命令行工具（Node 24 原生 TypeScript，零依赖 · Stage 2）。
 *
 * 子命令：
 *   - status     [--tenant <TENANT_ID>]
 *   - dlq replay [--tenant <TENANT_ID>]
 *   - verify     [--tenant <TENANT_ID>]（兼容 Stage 1 无 tenant_id 与 Stage 2 含 tenant_id 洁净记录）
 *   - diagnose   [--tenant <TENANT_ID>]
 *
 * 退出码规范：
 *   0 = 成功且健康/一致
 *   2 = 参数缺失、非法值或未知子命令
 *   3 = status 检测到 Hub degraded 或存在异常组件
 *   4 = 网络不可达 / HTTP 异常（含跨租户 403/404）
 *   5 = verify 检测到一致性校验失败
 */

import * as fs from "node:fs";
import * as readline from "node:readline";
import { Readable, Writable } from "node:stream";
import { performance } from "node:perf_hooks";

const EXIT_OK = 0;
const EXIT_BAD_ARGS = 2;
const EXIT_DEGRADED = 3;
const EXIT_NETWORK = 4;
const EXIT_INCONSISTENT = 5;

const TENANT_ID_RE = /^[A-Za-z0-9._-]{1,64}$/;

class CliError extends Error {
  exitCode: number;
  constructor(message: string, exitCode: number) {
    super(message);
    this.exitCode = exitCode;
  }
}

interface HealthResponse {
  status: string;
  components: Record<string, string>;
  uptime_sec?: number;
}

interface JobInfo {
  job_id: string;
  tenant_id?: string;
  status: string;
  total_frames?: number;
  control_frames?: number;
  corrupt_frames?: number;
  encoding_fallbacks?: number;
  total_records: number;
  valid_records: number;
  duplicate_records: number;
  dlq_records: number;
  degraded_cache?: boolean;
}

interface AggregateItem {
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
  tenant_id?: string;
  status: string;
  conservation: {
    total_records: number;
    valid_records: number;
    duplicate_records: number;
    dlq_records: number;
    balanced: boolean;
  };
  aggregates: Record<string, AggregateItem>;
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
  raw_payload?: string;
  replayed?: boolean;
  replay_attempts?: number;
}

interface DlqPageResponse {
  job_id: string;
  total: number;
  offset: number;
  limit: number;
  items: DlqItem[];
}

interface ParsedFlags {
  values: Map<string, string>;
  booleans: Set<string>;
}

function parseFlags(
  args: string[],
  valueFlags: Set<string>,
  boolFlags: Set<string>,
): ParsedFlags {
  const values = new Map<string, string>();
  const booleans = new Set<string>();

  for (let i = 0; i < args.length; i += 1) {
    const token = args[i];
    if (!token.startsWith("--")) {
      throw new CliError(`未知位置参数: ${token}`, EXIT_BAD_ARGS);
    }

    let flagName = token;
    let inlineVal: string | undefined;
    const eqIdx = token.indexOf("=");
    if (eqIdx !== -1) {
      flagName = token.slice(0, eqIdx);
      inlineVal = token.slice(eqIdx + 1);
    }

    if (boolFlags.has(flagName)) {
      if (inlineVal !== undefined) {
        if (inlineVal === "true") {
          booleans.add(flagName);
        } else if (inlineVal === "false") {
          booleans.delete(flagName);
        } else {
          throw new CliError(`布尔参数非法值: ${token}`, EXIT_BAD_ARGS);
        }
      } else {
        booleans.add(flagName);
      }
      continue;
    }

    if (valueFlags.has(flagName)) {
      if (inlineVal !== undefined) {
        values.set(flagName, inlineVal);
      } else {
        if (i + 1 >= args.length) {
          throw new CliError(`参数 ${flagName} 缺少取值`, EXIT_BAD_ARGS);
        }
        values.set(flagName, args[i + 1]);
        i += 1;
      }
      continue;
    }

    throw new CliError(`未知参数: ${flagName}`, EXIT_BAD_ARGS);
  }

  return { values, booleans };
}

function validateHttpUrl(raw: string | undefined, name: string): string {
  if (!raw || !raw.trim()) {
    throw new CliError(`缺少必填参数 ${name}`, EXIT_BAD_ARGS);
  }
  let parsed: URL;
  try {
    parsed = new URL(raw);
  } catch {
    throw new CliError(`参数 ${name} 不是合法 URL: ${raw}`, EXIT_BAD_ARGS);
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new CliError(`参数 ${name} 仅支持 http/https 协议: ${raw}`, EXIT_BAD_ARGS);
  }
  return raw.replace(/\/+$/, "");
}

function validateTenant(raw: string | undefined): string {
  if (raw === undefined) {
    return "default";
  }
  if (!TENANT_ID_RE.test(raw)) {
    throw new CliError(`--tenant 非法（须匹配 ^[A-Za-z0-9._-]{1,64}$）: ${raw}`, EXIT_BAD_ARGS);
  }
  return raw;
}

function encodeObjectPath(key: string): string {
  return key
    .split("/")
    .map((seg) => encodeURIComponent(seg))
    .join("/");
}

async function fetchJson<T>(
  url: string,
  options?: { method?: string; body?: unknown; headers?: Record<string, string>; timeoutMs?: number },
): Promise<T> {
  const controller = new AbortController();
  const timeoutMs = options?.timeoutMs ?? 15000;
  const timer = setTimeout(() => controller.abort(), timeoutMs);

  try {
    const headers: Record<string, string> = { ...(options?.headers ?? {}) };
    let bodyStr: string | undefined;
    if (options?.body !== undefined) {
      headers["Content-Type"] = "application/json";
      bodyStr = JSON.stringify(options.body);
    }

    const resp = await fetch(url, {
      method: options?.method ?? "GET",
      headers,
      body: bodyStr,
      signal: controller.signal,
    });

    const text = await resp.text();
    if (!resp.ok) {
      throw new CliError(`HTTP ${resp.status} (${url}): ${text.slice(0, 300)}`, EXIT_NETWORK);
    }
    if (!text.trim()) {
      return {} as T;
    }
    try {
      return JSON.parse(text) as T;
    } catch (err) {
      throw new CliError(`响应不是合法 JSON (${url}): ${(err as Error).message}`, EXIT_NETWORK);
    }
  } catch (err) {
    if (err instanceof CliError) {
      throw err;
    }
    throw new CliError(`请求失败 (${url}): ${(err as Error).message}`, EXIT_NETWORK);
  } finally {
    clearTimeout(timer);
  }
}

async function* iterCleanObjectKeys(
  objectStoreUrl: string,
  bucket: string,
  jobId: string,
): AsyncGenerator<string> {
  const prefix = `jobs/${jobId}/clean/`;
  const limit = 200;
  let offset = 0;

  while (true) {
    const url =
      `${objectStoreUrl}/buckets/${encodeURIComponent(bucket)}/objects` +
      `?prefix=${encodeURIComponent(prefix)}&limit=${limit}&offset=${offset}`;
    const page = await fetchJson<ObjectListResponse>(url);
    const items = Array.isArray(page.objects) ? page.objects : [];
    for (const obj of items) {
      if (obj && typeof obj.key === "string") {
        yield obj.key;
      }
    }
    offset += items.length;
    if (items.length === 0 || (typeof page.total === "number" && offset >= page.total) || items.length < limit) {
      break;
    }
  }
}

async function streamObjectLines(
  objectStoreUrl: string,
  bucket: string,
  key: string,
  onLine: (line: string) => boolean,
): Promise<void> {
  const url = `${objectStoreUrl}/buckets/${encodeURIComponent(bucket)}/objects/${encodeObjectPath(key)}`;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 30000);
  let abortedEarly = false;

  try {
    const resp = await fetch(url, { method: "GET", signal: controller.signal });
    if (!resp.ok) {
      throw new CliError(`读取对象失败 HTTP ${resp.status}: ${key}`, EXIT_NETWORK);
    }
    if (!resp.body) {
      return;
    }

    const nodeReadable = Readable.fromWeb(resp.body as unknown as import("node:stream/web").ReadableStream);
    const rl = readline.createInterface({ input: nodeReadable, crlfDelay: Infinity });

    try {
      for await (const line of rl) {
        const trimmed = line.trim();
        if (!trimmed) {
          continue;
        }
        const shouldContinue = onLine(trimmed);
        if (!shouldContinue) {
          abortedEarly = true;
          rl.close();
          controller.abort();
          nodeReadable.destroy();
          break;
        }
      }
    } catch (err) {
      if (!abortedEarly) {
        throw err;
      }
    } finally {
      rl.close();
    }
  } catch (err) {
    if (abortedEarly) {
      return;
    }
    if (err instanceof CliError) {
      throw err;
    }
    throw new CliError(`流式读取对象失败 (${key}): ${(err as Error).message}`, EXIT_NETWORK);
  } finally {
    clearTimeout(timer);
  }
}

async function writeStreamLine(stream: Writable, payload: unknown): Promise<void> {
  const line = JSON.stringify(payload) + "\n";
  if (!stream.write(line)) {
    await new Promise<void>((resolve, reject) => {
      const onDrain = () => {
        cleanup();
        resolve();
      };
      const onError = (err: Error) => {
        cleanup();
        reject(err);
      };
      const cleanup = () => {
        stream.off("drain", onDrain);
        stream.off("error", onError);
      };
      stream.on("drain", onDrain);
      stream.on("error", onError);
    });
  }
}

// --- 子命令 1：status ---

async function cmdStatus(args: string[]): Promise<number> {
  const parsed = parseFlags(args, new Set(["--hub", "--format", "--tenant"]), new Set());
  const hubUrl = validateHttpUrl(parsed.values.get("--hub"), "--hub");
  const tenant = validateTenant(parsed.values.get("--tenant"));
  const format = parsed.values.get("--format") ?? "text";
  if (format !== "json" && format !== "text") {
    throw new CliError(`--format 仅支持 json 或 text，收到: ${format}`, EXIT_BAD_ARGS);
  }

  const headers = { "X-Tenant-ID": tenant };
  const [health, metrics] = await Promise.all([
    fetchJson<HealthResponse>(`${hubUrl}/health`, { headers }),
    fetchJson<Record<string, unknown>>(`${hubUrl}/api/v1/metrics`, { headers }),
  ]);

  if (format === "json") {
    process.stdout.write(JSON.stringify({ health, metrics }, null, 2) + "\n");
  } else {
    const comps = health.components ?? {};
    const compLine = Object.entries(comps)
      .map(([k, v]) => `${k}=${v}`)
      .join(", ");
    process.stdout.write(
      `Hub Status : ${health.status}\n` +
        `Components : ${compLine}\n` +
        `Queue      : ${metrics.queue_depth ?? 0}/${metrics.queue_capacity ?? 0}\n` +
        `Jobs       : active=${metrics.active_jobs ?? 0}, completed=${metrics.completed_jobs ?? 0}, failed=${metrics.failed_jobs ?? 0}\n` +
        `Degraded   : ${Boolean(metrics.degraded_mode)}\n`,
    );
  }

  const anyComponentBad = Object.values(health.components ?? {}).some((s) => s !== "ok");
  if (health.status !== "ok" || anyComponentBad) {
    return EXIT_DEGRADED;
  }
  return EXIT_OK;
}

// --- 子命令 2：dlq replay ---

async function cmdDlqReplay(args: string[]): Promise<number> {
  const parsed = parseFlags(
    args,
    new Set(["--hub", "--job", "--tenant", "--error-code", "--stage", "--fix", "--format"]),
    new Set(["--dry-run"]),
  );

  const hubUrl = validateHttpUrl(parsed.values.get("--hub"), "--hub");
  const jobId = parsed.values.get("--job")?.trim();
  if (!jobId) {
    throw new CliError("缺少必填参数 --job", EXIT_BAD_ARGS);
  }
  const tenant = validateTenant(parsed.values.get("--tenant"));

  const format = parsed.values.get("--format") ?? "text";
  if (format !== "json" && format !== "text") {
    throw new CliError(`--format 仅支持 json 或 text，收到: ${format}`, EXIT_BAD_ARGS);
  }

  const stage = parsed.values.get("--stage");
  if (stage !== undefined && stage !== "parse" && stage !== "clean") {
    throw new CliError(`--stage 仅支持 parse 或 clean，收到: ${stage}`, EXIT_BAD_ARGS);
  }

  let overrideFixes: Record<string, unknown> | undefined;
  const fixRaw = parsed.values.get("--fix");
  if (fixRaw !== undefined) {
    let parsedFix: unknown;
    try {
      parsedFix = JSON.parse(fixRaw);
    } catch {
      throw new CliError("--fix 必须是合法 JSON 对象", EXIT_BAD_ARGS);
    }
    if (parsedFix === null || typeof parsedFix !== "object" || Array.isArray(parsedFix)) {
      throw new CliError("--fix 必须是 JSON 对象", EXIT_BAD_ARGS);
    }
    overrideFixes = parsedFix as Record<string, unknown>;
  }

  const payload: Record<string, unknown> = {
    dry_run: parsed.booleans.has("--dry-run"),
  };
  const errorCode = parsed.values.get("--error-code");
  if (errorCode) {
    payload.error_code = errorCode;
  }
  if (stage) {
    payload.stage = stage;
  }
  if (overrideFixes !== undefined) {
    payload.override_fixes = overrideFixes;
  }

  const result = await fetchJson<Record<string, unknown>>(
    `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq/replay`,
    { method: "POST", body: payload, headers: { "X-Tenant-ID": tenant } },
  );

  if (format === "json") {
    process.stdout.write(JSON.stringify(result, null, 2) + "\n");
  } else {
    process.stdout.write(
      `DLQ Replay (${jobId}, tenant=${tenant}): matched=${result.matched}, replayed=${result.replayed}, ` +
        `resolved=${result.resolved}, still_failed=${result.still_failed}, ` +
        `skipped=${result.skipped_already_replayed}, dry_run=${result.dry_run}\n`,
    );
  }
  return EXIT_OK;
}

// --- 子命令 3：verify ---

async function cmdVerify(args: string[]): Promise<number> {
  const parsed = parseFlags(
    args,
    new Set(["--hub", "--objectstore", "--job", "--tenant", "--bucket", "--sample", "--format"]),
    new Set(["--full"]),
  );

  const hubUrl = validateHttpUrl(parsed.values.get("--hub"), "--hub");
  const osUrl = validateHttpUrl(parsed.values.get("--objectstore"), "--objectstore");
  const jobId = parsed.values.get("--job")?.trim();
  if (!jobId) {
    throw new CliError("缺少必填参数 --job", EXIT_BAD_ARGS);
  }
  const tenant = validateTenant(parsed.values.get("--tenant"));
  const bucket = parsed.values.get("--bucket")?.trim() || "streamforge";
  const format = parsed.values.get("--format") ?? "text";
  if (format !== "json" && format !== "text") {
    throw new CliError(`--format 仅支持 json 或 text，收到: ${format}`, EXIT_BAD_ARGS);
  }

  const fullMode = parsed.booleans.has("--full");
  let sampleLimit: number | null = null;
  const sampleRaw = parsed.values.get("--sample");
  if (sampleRaw !== undefined) {
    if (!/^\d+$/.test(sampleRaw)) {
      throw new CliError(`--sample 必须是正整数，收到: ${sampleRaw}`, EXIT_BAD_ARGS);
    }
    sampleLimit = Number.parseInt(sampleRaw, 10);
    if (!Number.isSafeInteger(sampleLimit) || sampleLimit <= 0) {
      throw new CliError(`--sample 必须是正整数，收到: ${sampleRaw}`, EXIT_BAD_ARGS);
    }
  }

  const sampleMode = sampleLimit !== null && !fullMode;
  const hubHeaders = { "X-Tenant-ID": tenant };

  const [job, summary] = await Promise.all([
    fetchJson<JobInfo>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: hubHeaders }),
    fetchJson<SummaryResponse>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, { headers: hubHeaders }),
  ]);

  const issues: string[] = [];

  // 1) 账目守恒校验
  const expectedTotal = job.valid_records + job.duplicate_records + job.dlq_records;
  const conservationOk =
    job.total_records === expectedTotal &&
    summary.conservation?.balanced === true &&
    summary.conservation?.total_records === job.total_records &&
    summary.conservation?.valid_records === job.valid_records &&
    summary.conservation?.duplicate_records === job.duplicate_records &&
    summary.conservation?.dlq_records === job.dlq_records;

  if (!conservationOk) {
    issues.push(
      `conservation mismatch: total=${job.total_records}, valid=${job.valid_records}, ` +
        `dup=${job.duplicate_records}, dlq=${job.dlq_records}`,
    );
  }

  // 2) 流式读取对象存储洁净分片并核验（兼容 Stage 1 无 tenant_id 与 Stage 2 含 tenant_id）
  let objectsScanned = 0;
  let recordsScanned = 0;
  let duplicateInSink = 0;
  let corruptLines = 0;
  const seenEventIds = new Set<string>();
  const computedAggs = new Map<string, { count: number; sum: number }>();

  for await (const key of iterCleanObjectKeys(osUrl, bucket, jobId)) {
    if (sampleMode && sampleLimit !== null && recordsScanned >= sampleLimit) {
      break;
    }
    objectsScanned += 1;

    await streamObjectLines(osUrl, bucket, key, (line) => {
      if (sampleMode && sampleLimit !== null && recordsScanned >= sampleLimit) {
        return false;
      }
      recordsScanned += 1;

      let rec: Record<string, unknown>;
      try {
        rec = JSON.parse(line) as Record<string, unknown>;
      } catch {
        corruptLines += 1;
        if (issues.length < 50) {
          issues.push(`corrupt JSON line in ${key}`);
        }
        return !(sampleMode && sampleLimit !== null && recordsScanned >= sampleLimit);
      }

      if (
        !rec ||
        typeof rec !== "object" ||
        typeof rec.event_id !== "string" ||
        typeof rec.device_id !== "string" ||
        typeof rec.metric !== "string" ||
        typeof rec.value !== "number" ||
        (rec.tenant_id !== undefined && (typeof rec.tenant_id !== "string" || !TENANT_ID_RE.test(rec.tenant_id)))
      ) {
        corruptLines += 1;
        if (issues.length < 50) {
          issues.push(`missing or invalid required fields in ${key}`);
        }
        return !(sampleMode && sampleLimit !== null && recordsScanned >= sampleLimit);
      }

      if (seenEventIds.has(rec.event_id)) {
        duplicateInSink += 1;
        if (issues.length < 50) {
          issues.push(`duplicate event_id in sink: ${rec.event_id}`);
        }
      } else {
        seenEventIds.add(rec.event_id);
        if (fullMode) {
          const aggKey = `${rec.device_id}::${rec.metric}`;
          const prev = computedAggs.get(aggKey);
          if (prev) {
            prev.count += 1;
            prev.sum += rec.value;
          } else {
            computedAggs.set(aggKey, { count: 1, sum: rec.value });
          }
        }
      }

      return !(sampleMode && sampleLimit !== null && recordsScanned >= sampleLimit);
    });
  }

  if (corruptLines > 0 && !issues.some((i) => i.includes("corrupt") || i.includes("required fields"))) {
    issues.push(`found ${corruptLines} corrupt lines in clean objects`);
  }

  if (!sampleMode) {
    if (seenEventIds.size !== job.valid_records) {
      issues.push(`sink unique_event_ids (${seenEventIds.size}) != job valid_records (${job.valid_records})`);
    }
    if (job.valid_records > 0 && objectsScanned === 0) {
      issues.push("missing clean objects in objectstore");
    }
  }

  // 3) --full 模式下逐键比对聚合统计
  let aggregateOk = true;
  if (fullMode) {
    const expectedAggs = summary.aggregates ?? {};
    const expectedKeys = Object.keys(expectedAggs);
    if (expectedKeys.length !== computedAggs.size) {
      aggregateOk = false;
      issues.push(`aggregate key count mismatch: expected=${expectedKeys.length}, computed=${computedAggs.size}`);
    }
    for (const k of expectedKeys) {
      const exp = expectedAggs[k];
      const got = computedAggs.get(k);
      if (!got) {
        aggregateOk = false;
        issues.push(`missing aggregate key in sink: ${k}`);
        continue;
      }
      if (got.count !== exp.count) {
        aggregateOk = false;
        issues.push(`aggregate count mismatch for ${k}: expected=${exp.count}, computed=${got.count}`);
      }
      if (Math.abs(got.sum - exp.sum) > 1e-3) {
        aggregateOk = false;
        issues.push(`aggregate sum mismatch for ${k}: expected=${exp.sum}, computed=${got.sum.toFixed(4)}`);
      }
    }
    for (const k of computedAggs.keys()) {
      if (!(k in expectedAggs)) {
        aggregateOk = false;
        issues.push(`unexpected aggregate key in sink: ${k}`);
      }
    }
  }

  const consistent =
    conservationOk &&
    aggregateOk &&
    duplicateInSink === 0 &&
    corruptLines === 0 &&
    issues.length === 0;

  const report = {
    consistent,
    job_id: jobId,
    objects_scanned: objectsScanned,
    records_scanned: recordsScanned,
    unique_event_ids: seenEventIds.size,
    duplicate_in_sink: duplicateInSink,
    conservation_ok: conservationOk,
    aggregate_ok: aggregateOk,
    issues,
  };

  if (format === "json") {
    process.stdout.write(JSON.stringify(report, null, 2) + "\n");
  } else {
    process.stdout.write(
      `Verify (${jobId}, tenant=${tenant}): consistent=${consistent}, objects=${objectsScanned}, ` +
        `records=${recordsScanned}, unique=${seenEventIds.size}, dup_in_sink=${duplicateInSink}, ` +
        `conservation_ok=${conservationOk}, aggregate_ok=${aggregateOk}\n`,
    );
    for (const iss of issues) {
      process.stdout.write(`  - ${iss}\n`);
    }
  }

  return consistent ? EXIT_OK : EXIT_INCONSISTENT;
}

// --- 子命令 4：diagnose ---

async function cmdDiagnose(args: string[]): Promise<number> {
  const parsed = parseFlags(
    args,
    new Set(["--hub", "--objectstore", "--job", "--tenant", "--bucket", "--out", "--format"]),
    new Set(),
  );

  const hubUrl = validateHttpUrl(parsed.values.get("--hub"), "--hub");
  const osUrl = validateHttpUrl(parsed.values.get("--objectstore"), "--objectstore");
  const jobId = parsed.values.get("--job")?.trim();
  if (!jobId) {
    throw new CliError("缺少必填参数 --job", EXIT_BAD_ARGS);
  }
  const tenant = validateTenant(parsed.values.get("--tenant"));
  const outPath = parsed.values.get("--out")?.trim();
  if (!outPath) {
    throw new CliError("缺少必填参数 --out", EXIT_BAD_ARGS);
  }
  const bucket = parsed.values.get("--bucket")?.trim() || "streamforge";
  const format = parsed.values.get("--format") ?? "ndjson";
  if (format !== "ndjson") {
    throw new CliError(`--format 仅支持 ndjson，收到: ${format}`, EXIT_BAD_ARGS);
  }

  const startMs = performance.now();
  const hubHeaders = { "X-Tenant-ID": tenant };

  const [health, job, summary] = await Promise.all([
    fetchJson<HealthResponse>(`${hubUrl}/health`, { headers: hubHeaders }),
    fetchJson<JobInfo>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: hubHeaders }),
    fetchJson<SummaryResponse>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, { headers: hubHeaders }),
  ]);

  const toStdout = outPath === "-";
  const outStream: Writable = toStdout
    ? process.stdout
    : fs.createWriteStream(outPath, { encoding: "utf8" });

  let totalLines = 0;
  let dlqEmitted = 0;
  let consistent = true;

  try {
    // 1) Header
    await writeStreamLine(outStream, {
      type: "header",
      job_id: jobId,
      generated_at: new Date().toISOString(),
      job_status: job.status,
      hub_status: health.status,
    });
    totalLines += 1;

    // 2) Device summaries
    const aggs = summary.aggregates ?? {};
    for (const key of Object.keys(aggs).sort()) {
      const a = aggs[key];
      await writeStreamLine(outStream, {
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

    // 3) 分页流式输出 DLQ 记录
    const dlqLimit = 200;
    let dlqOffset = 0;
    while (true) {
      const page = await fetchJson<DlqPageResponse>(
        `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq?limit=${dlqLimit}&offset=${dlqOffset}`,
        { headers: hubHeaders },
      );
      const items = Array.isArray(page.items) ? page.items : [];
      for (const item of items) {
        await writeStreamLine(outStream, {
          type: "dlq_record",
          dlq_id: item.dlq_id,
          stage: item.stage,
          error_code: item.error_code,
          source_file: item.source_file,
          source_offset: item.source_offset,
        });
        totalLines += 1;
        dlqEmitted += 1;
      }
      dlqOffset += items.length;
      if (items.length === 0 || dlqOffset >= page.total || items.length < dlqLimit) {
        break;
      }
    }

    // 4) 流式扫描洁净分片并输出异常告警（anomaly）
    const expectedTotal = job.valid_records + job.duplicate_records + job.dlq_records;
    if (job.total_records !== expectedTotal || !summary.conservation?.balanced) {
      consistent = false;
      await writeStreamLine(outStream, {
        type: "anomaly",
        code: "CONSERVATION_MISMATCH",
        message: `total_records=${job.total_records} != valid(${job.valid_records}) + dup(${job.duplicate_records}) + dlq(${job.dlq_records})`,
      });
      totalLines += 1;
    }

    if ((job.corrupt_frames ?? 0) > 0) {
      await writeStreamLine(outStream, {
        type: "anomaly",
        code: "CORRUPT_FRAMES_DETECTED",
        message: `detected ${job.corrupt_frames} corrupt binary frames in source stream`,
      });
      totalLines += 1;
    }

    const seenIds = new Set<string>();
    let dupCount = 0;
    let corruptSinkLines = 0;

    for await (const key of iterCleanObjectKeys(osUrl, bucket, jobId)) {
      await streamObjectLines(osUrl, bucket, key, (line) => {
        try {
          const rec = JSON.parse(line) as Record<string, unknown>;
          if (typeof rec.event_id === "string") {
            if (seenIds.has(rec.event_id)) {
              dupCount += 1;
            } else {
              seenIds.add(rec.event_id);
            }
          } else {
            corruptSinkLines += 1;
          }
        } catch {
          corruptSinkLines += 1;
        }
        return true;
      });
    }

    if (dupCount > 0) {
      consistent = false;
      await writeStreamLine(outStream, {
        type: "anomaly",
        code: "DUPLICATE_IN_SINK",
        message: `found ${dupCount} duplicate event_id records in objectstore clean parts`,
      });
      totalLines += 1;
    }

    if (corruptSinkLines > 0) {
      consistent = false;
      await writeStreamLine(outStream, {
        type: "anomaly",
        code: "CORRUPT_SINK_LINES",
        message: `found ${corruptSinkLines} malformed JSON lines in objectstore clean parts`,
      });
      totalLines += 1;
    }

    if (seenIds.size !== job.valid_records) {
      consistent = false;
      await writeStreamLine(outStream, {
        type: "anomaly",
        code: "SINK_COUNT_MISMATCH",
        message: `unique event_ids in sink (${seenIds.size}) != job valid_records (${job.valid_records})`,
      });
      totalLines += 1;
    }

    // 5) Footer（total_lines 含 header 与 footer 本身）
    const durationMs = Math.round((performance.now() - startMs) * 100) / 100;
    await writeStreamLine(outStream, {
      type: "footer",
      total_lines: totalLines + 1,
      dlq_emitted: dlqEmitted,
      consistent,
      duration_ms: durationMs,
    });
    totalLines += 1;
  } finally {
    if (!toStdout) {
      await new Promise<void>((resolve, reject) => {
        (outStream as fs.WriteStream).end(() => resolve());
        outStream.on("error", reject);
      });
    }
  }

  return EXIT_OK;
}

async function main(): Promise<void> {
  const argv = process.argv.slice(2);
  if (argv.length === 0) {
    throw new CliError("缺少子命令（支持: status | dlq replay | verify | diagnose）", EXIT_BAD_ARGS);
  }

  const cmd = argv[0];
  let exitCode = EXIT_OK;

  if (cmd === "status") {
    exitCode = await cmdStatus(argv.slice(1));
  } else if (cmd === "dlq") {
    if (argv[1] !== "replay") {
      throw new CliError(`未知 dlq 子命令: ${argv[1] ?? "<空>"}（期望: dlq replay）`, EXIT_BAD_ARGS);
    }
    exitCode = await cmdDlqReplay(argv.slice(2));
  } else if (cmd === "verify") {
    exitCode = await cmdVerify(argv.slice(1));
  } else if (cmd === "diagnose") {
    exitCode = await cmdDiagnose(argv.slice(1));
  } else {
    throw new CliError(`未知子命令: ${cmd}`, EXIT_BAD_ARGS);
  }

  process.exitCode = exitCode;
}

main().catch((err: unknown) => {
  if (err instanceof CliError) {
    process.stderr.write(`Error: ${err.message}\n`);
    process.exitCode = err.exitCode;
  } else {
    process.stderr.write(`Unexpected error: ${(err as Error)?.message ?? String(err)}\n`);
    process.exitCode = EXIT_NETWORK;
  }
});
