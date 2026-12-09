#!/usr/bin/env node
/**
 * 模块四：StreamForge 配套运维与诊断命令行工具（Node 24 原生 TypeScript）。
 * 支持 status / dlq replay / verify / diagnose 四大子命令，严格遵守 0/2/3/4/5 退出码规范。
 */

import { createWriteStream } from "node:fs";
import type { WriteStream } from "node:fs";

class CliArgError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "CliArgError";
  }
}

class NetworkHttpError extends Error {
  status: number | null;
  constructor(message: string, status: number | null = null) {
    super(message);
    this.name = "NetworkHttpError";
    this.status = status;
  }
}

interface ParsedFlags {
  flags: Map<string, string | boolean>;
  positionals: string[];
}

interface AggEntry {
  device_id: string;
  metric: string;
  unit: string;
  count: number;
  min: number;
  max: number;
  sum: number;
  avg: number;
}

interface JobInfo {
  job_id: string;
  status: string;
  corrupt_frames?: number;
  total_records: number;
  valid_records: number;
  duplicate_records: number;
  dlq_records: number;
}

interface JobSummary {
  job_id: string;
  status: string;
  conservation: {
    total_records: number;
    valid_records: number;
    duplicate_records: number;
    dlq_records: number;
    balanced: boolean;
  };
  aggregates: Record<string, AggEntry>;
}

interface ObjectListEntry {
  key: string;
  size: number;
  etag?: string;
}

function parseFlags(argv: string[], booleanFlags: Set<string>): ParsedFlags {
  const flags = new Map<string, string | boolean>();
  const positionals: string[] = [];

  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg.startsWith("--")) {
      const eqIdx = arg.indexOf("=");
      let key: string;
      let val: string | undefined;
      if (eqIdx !== -1) {
        key = arg.slice(2, eqIdx);
        val = arg.slice(eqIdx + 1);
      } else {
        key = arg.slice(2);
      }
      if (!key) {
        throw new CliArgError(`非法参数: ${arg}`);
      }
      if (booleanFlags.has(key)) {
        if (val !== undefined) {
          if (val === "true") flags.set(key, true);
          else if (val === "false") flags.set(key, false);
          else throw new CliArgError(`布尔参数 --${key} 值非法: ${val}`);
        } else {
          flags.set(key, true);
        }
      } else {
        if (val === undefined) {
          if (i + 1 >= argv.length) {
            throw new CliArgError(`参数 --${key} 缺少取值`);
          }
          val = argv[++i];
        }
        flags.set(key, val);
      }
    } else if (arg.startsWith("-")) {
      throw new CliArgError(`未知短参数: ${arg}`);
    } else {
      positionals.push(arg);
    }
  }
  return { flags, positionals };
}

function getStringFlag(flags: Map<string, string | boolean>, name: string): string | undefined {
  const v = flags.get(name);
  if (v === undefined) return undefined;
  if (typeof v !== "string" || !v.trim()) {
    throw new CliArgError(`参数 --${name} 必须为非空字符串`);
  }
  return v.trim();
}

function requireStringFlag(flags: Map<string, string | boolean>, name: string): string {
  const v = getStringFlag(flags, name);
  if (!v) {
    throw new CliArgError(`缺少必填参数 --${name}`);
  }
  return v;
}

function getFormatFlag(flags: Map<string, string | boolean>, allowed: string[], defaultFmt: string): string {
  const fmt = getStringFlag(flags, "format") ?? defaultFmt;
  if (!allowed.includes(fmt)) {
    throw new CliArgError(`参数 --format 仅支持 ${allowed.join("|")}，收到: ${fmt}`);
  }
  return fmt;
}

const TENANT_ID_RE = /^[A-Za-z0-9._-]{1,64}$/;

function getTenantFlag(flags: Map<string, string | boolean>): string {
  const t = getStringFlag(flags, "tenant") ?? "default";
  if (!TENANT_ID_RE.test(t)) {
    throw new CliArgError(`参数 --tenant 格式非法: ${t}`);
  }
  return t;
}

function validateKnownFlags(flags: Map<string, string | boolean>, allowed: Set<string>): void {
  for (const key of flags.keys()) {
    if (!allowed.has(key)) {
      throw new CliArgError(`不支持的参数: --${key}`);
    }
  }
}

function encodeObjectKey(key: string): string {
  return key
    .split("/")
    .map((seg) => encodeURIComponent(seg))
    .join("/");
}

async function fetchJson<T>(url: string, init?: RequestInit, timeoutMs = 10000): Promise<T> {
  let resp: Response;
  try {
    resp = await fetch(url, {
      ...init,
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    throw new NetworkHttpError(`网络请求失败 (${url}): ${msg}`);
  }
  if (!resp.ok) {
    let detail = "";
    try {
      detail = await resp.text();
    } catch {
      detail = "";
    }
    throw new NetworkHttpError(`HTTP ${resp.status} (${url}): ${detail}`, resp.status);
  }
  try {
    return (await resp.json()) as T;
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    throw new NetworkHttpError(`响应 JSON 解析失败 (${url}): ${msg}`, resp.status);
  }
}

async function listCleanObjects(osUrl: string, bucket: string, jobId: string): Promise<ObjectListEntry[]> {
  const base = osUrl.replace(/\/+$/, "");
  const prefix = `jobs/${jobId}/clean/`;
  const all: ObjectListEntry[] = [];
  let offset = 0;
  const limit = 200;

  while (true) {
    const url = `${base}/buckets/${encodeURIComponent(bucket)}/objects?prefix=${encodeURIComponent(prefix)}&limit=${limit}&offset=${offset}`;
    const page = await fetchJson<{ total?: number; objects?: ObjectListEntry[] }>(url);
    const objs = Array.isArray(page.objects) ? page.objects : [];
    for (const obj of objs) {
      all.push(obj);
    }
    if (objs.length < limit) {
      break;
    }
    if (typeof page.total === "number" && all.length >= page.total) {
      break;
    }
    offset += objs.length;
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
  const base = osUrl.replace(/\/+$/, "");
  const url = `${base}/buckets/${encodeURIComponent(bucket)}/objects/${encodeObjectKey(key)}`;

  let resp: Response;
  try {
    resp = await fetch(url, { signal: AbortSignal.timeout(30000) });
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    throw new NetworkHttpError(`流式拉取对象失败 (${url}): ${msg}`);
  }
  if (!resp.ok) {
    throw new NetworkHttpError(`对象拉取返回 HTTP ${resp.status} (${url})`, resp.status);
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
      if (done) {
        break;
      }
      leftover += decoder.decode(value, { stream: true });
      let start = 0;
      while (true) {
        const nl = leftover.indexOf("\n", start);
        if (nl === -1) {
          break;
        }
        const rawLine = leftover.slice(start, nl).replace(/\r$/, "");
        start = nl + 1;
        if (rawLine.trim()) {
          const cont = onLine(rawLine);
          if (cont === false) {
            await reader.cancel();
            return;
          }
        }
      }
      if (start > 0) {
        leftover = leftover.slice(start);
      }
    }
    leftover += decoder.decode();
    const tail = leftover.replace(/\r$/, "");
    if (tail.trim()) {
      onLine(tail);
    }
  } finally {
    try {
      reader.releaseLock();
    } catch {
      // ignore
    }
  }
}

async function cmdStatus(rest: string[]): Promise<number> {
  const { flags, positionals } = parseFlags(rest, new Set());
  if (positionals.length > 0) {
    throw new CliArgError(`未知位置参数: ${positionals.join(" ")}`);
  }
  validateKnownFlags(flags, new Set(["hub", "format", "tenant"]));
  const hubUrl = requireStringFlag(flags, "hub").replace(/\/+$/, "");
  const format = getFormatFlag(flags, ["json", "text"], "text");
  const tenantId = getTenantFlag(flags);
  const tenantHeaders = { "X-Tenant-ID": tenantId };

  const [health, metrics] = await Promise.all([
    fetchJson<{ status: string; components: Record<string, string>; uptime_sec: number }>(`${hubUrl}/health`, {
      headers: tenantHeaders,
    }),
    fetchJson<{
      queue_depth: number;
      queue_capacity: number;
      active_jobs: number;
      completed_jobs: number;
      failed_jobs: number;
      components: Record<string, { status: string; errors: number }>;
      degraded_mode: boolean;
    }>(`${hubUrl}/api/v1/metrics`, { headers: tenantHeaders }),
  ]);

  const allComponentsOk =
    health.status === "ok" &&
    Object.values(health.components ?? {}).every((v) => v === "ok") &&
    Object.values(metrics.components ?? {}).every((c) => c?.status === "ok");

  if (format === "json") {
    console.log(JSON.stringify({ health, metrics }, null, 2));
  } else {
    console.log(`Hub Status: ${health.status} (uptime=${health.uptime_sec}s)`);
    console.log(
      `Components: broker=${health.components?.broker ?? "?"}, cache=${health.components?.cache ?? "?"}, objectstore=${health.components?.objectstore ?? "?"}`,
    );
    console.log(
      `Jobs: active=${metrics.active_jobs}, queued=${metrics.queue_depth}/${metrics.queue_capacity}, completed=${metrics.completed_jobs}, failed=${metrics.failed_jobs}`,
    );
  }

  return allComponentsOk ? 0 : 3;
}

async function cmdDlqReplay(rest: string[]): Promise<number> {
  const { flags, positionals } = parseFlags(rest, new Set(["dry-run"]));
  if (positionals.length > 0) {
    throw new CliArgError(`未知位置参数: ${positionals.join(" ")}`);
  }
  validateKnownFlags(flags, new Set(["hub", "job", "error-code", "stage", "dry-run", "fix", "format", "tenant"]));

  const hubUrl = requireStringFlag(flags, "hub").replace(/\/+$/, "");
  const jobId = requireStringFlag(flags, "job");
  const errorCode = getStringFlag(flags, "error-code");
  const stage = getStringFlag(flags, "stage");
  const dryRun = flags.get("dry-run") === true;
  const format = getFormatFlag(flags, ["json", "text"], "text");
  const tenantId = getTenantFlag(flags);

  let overrideFixes: Record<string, unknown> | undefined;
  if (flags.has("fix")) {
    const rawFix = getStringFlag(flags, "fix");
    if (!rawFix) {
      throw new CliArgError("--fix 必须为合法 JSON 对象");
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(rawFix);
    } catch {
      throw new CliArgError("--fix 不是合法 JSON");
    }
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      throw new CliArgError("--fix 必须为 JSON 对象");
    }
    overrideFixes = parsed as Record<string, unknown>;
  }

  const body: Record<string, unknown> = { dry_run: dryRun };
  if (errorCode) body.error_code = errorCode;
  if (stage) body.stage = stage;
  if (overrideFixes) body.override_fixes = overrideFixes;

  const result = await fetchJson<{
    job_id: string;
    matched: number;
    replayed: number;
    resolved: number;
    still_failed: number;
    skipped_already_replayed: number;
    dry_run: boolean;
  }>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq/replay`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Tenant-ID": tenantId },
    body: JSON.stringify(body),
  });

  if (format === "json") {
    console.log(JSON.stringify(result, null, 2));
  } else {
    console.log(
      `DLQ Replay [${result.job_id}] (dry_run=${result.dry_run}): matched=${result.matched}, replayed=${result.replayed}, resolved=${result.resolved}, still_failed=${result.still_failed}, skipped=${result.skipped_already_replayed}`,
    );
  }
  return 0;
}

async function cmdVerify(rest: string[]): Promise<number> {
  const { flags, positionals } = parseFlags(rest, new Set(["full"]));
  if (positionals.length > 0) {
    throw new CliArgError(`未知位置参数: ${positionals.join(" ")}`);
  }
  validateKnownFlags(flags, new Set(["hub", "objectstore", "job", "bucket", "sample", "full", "format", "tenant"]));

  const hubUrl = requireStringFlag(flags, "hub").replace(/\/+$/, "");
  const osUrl = requireStringFlag(flags, "objectstore").replace(/\/+$/, "");
  const jobId = requireStringFlag(flags, "job");
  const bucket = getStringFlag(flags, "bucket") ?? "streamforge";
  const fullMode = flags.get("full") === true;
  const format = getFormatFlag(flags, ["json", "text"], "text");
  const tenantId = getTenantFlag(flags);
  const tenantHeaders = { "X-Tenant-ID": tenantId };

  let sampleLimit: number | null = null;
  if (flags.has("sample")) {
    const rawSample = requireStringFlag(flags, "sample");
    if (!/^\d+$/.test(rawSample)) {
      throw new CliArgError(`--sample 必须为正整数，收到: ${rawSample}`);
    }
    sampleLimit = Number(rawSample);
    if (!Number.isSafeInteger(sampleLimit) || sampleLimit <= 0) {
      throw new CliArgError(`--sample 必须为正整数，收到: ${rawSample}`);
    }
  }

  const isSampleOnly = sampleLimit !== null && !fullMode;

  const [job, summary, cleanObjects] = await Promise.all([
    fetchJson<JobInfo>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: tenantHeaders }),
    fetchJson<JobSummary>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, { headers: tenantHeaders }),
    listCleanObjects(osUrl, bucket, jobId),
  ]);

  const issues: string[] = [];
  const conservationOk =
    job.total_records === job.valid_records + job.duplicate_records + job.dlq_records &&
    summary.conservation.balanced === true &&
    summary.conservation.total_records === job.total_records &&
    summary.conservation.valid_records === job.valid_records;

  if (!conservationOk) {
    issues.push(
      `Conservation mismatch: total=${job.total_records}, valid=${job.valid_records}, dup=${job.duplicate_records}, dlq=${job.dlq_records}`,
    );
  }

  if (job.valid_records > 0 && cleanObjects.length === 0) {
    issues.push(`Missing clean objects under jobs/${jobId}/clean/ despite valid_records=${job.valid_records}`);
  }

  const seenIds = new Set<string>();
  const computedAgg = new Map<string, { count: number; sum: number }>();
  let objectsScanned = 0;
  let recordsScanned = 0;
  let duplicateInSink = 0;
  let corruptLines = 0;

  for (const obj of cleanObjects) {
    if (isSampleOnly && sampleLimit !== null && recordsScanned >= sampleLimit) {
      break;
    }
    objectsScanned += 1;
    await streamObjectLines(osUrl, bucket, obj.key, (line) => {
      if (isSampleOnly && sampleLimit !== null && recordsScanned >= sampleLimit) {
        return false;
      }
      recordsScanned += 1;
      let rec: Record<string, unknown>;
      try {
        rec = JSON.parse(line) as Record<string, unknown>;
      } catch {
        corruptLines += 1;
        return true;
      }
      if (typeof rec !== "object" || rec === null || typeof rec.event_id !== "string" || !rec.event_id) {
        corruptLines += 1;
        return true;
      }
      if (seenIds.has(rec.event_id)) {
        duplicateInSink += 1;
      } else {
        seenIds.add(rec.event_id);
      }

      if (fullMode) {
        const dev = String(rec.device_id ?? "");
        const metric = String(rec.metric ?? "");
        const val = Number(rec.value);
        if (!dev || !metric || !Number.isFinite(val)) {
          corruptLines += 1;
        } else {
          const aggKey = `${dev}::${metric}`;
          const prev = computedAgg.get(aggKey);
          if (prev) {
            prev.count += 1;
            prev.sum += val;
          } else {
            computedAgg.set(aggKey, { count: 1, sum: val });
          }
        }
      }

      if (isSampleOnly && sampleLimit !== null && recordsScanned >= sampleLimit) {
        return false;
      }
      return true;
    });
  }

  if (corruptLines > 0) {
    issues.push(`Found ${corruptLines} corrupt record lines in ObjectStore`);
  }
  if (duplicateInSink > 0) {
    issues.push(`Found ${duplicateInSink} duplicate event_id(s) in ObjectStore sink`);
  }

  if (!isSampleOnly) {
    if (seenIds.size !== job.valid_records) {
      issues.push(`Unique event_ids in sink (${seenIds.size}) != valid_records (${job.valid_records})`);
    }
  }

  let aggregateOk = true;
  if (fullMode) {
    const expectedAgg = summary.aggregates ?? {};
    const expectedKeys = new Set(Object.keys(expectedAgg));
    for (const [k, comp] of computedAgg.entries()) {
      const exp = expectedAgg[k];
      if (!exp) {
        aggregateOk = false;
        issues.push(`Unexpected aggregate key in sink: ${k}`);
        continue;
      }
      if (comp.count !== exp.count) {
        aggregateOk = false;
        issues.push(`Aggregate count mismatch for ${k}: sink=${comp.count}, summary=${exp.count}`);
      }
      if (Math.abs(comp.sum - exp.sum) > 1e-3) {
        aggregateOk = false;
        issues.push(`Aggregate sum mismatch for ${k}: sink=${comp.sum}, summary=${exp.sum}`);
      }
      expectedKeys.delete(k);
    }
    for (const missingKey of expectedKeys) {
      aggregateOk = false;
      issues.push(`Missing aggregate key in sink: ${missingKey}`);
    }
  }

  const consistent = conservationOk && duplicateInSink === 0 && corruptLines === 0 && aggregateOk && issues.length === 0;
  const output = {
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
    console.log(JSON.stringify(output, null, 2));
  } else {
    console.log(
      `Verify [${jobId}]: consistent=${consistent}, scanned=${recordsScanned} across ${objectsScanned} objects, unique=${seenIds.size}, dups=${duplicateInSink}`,
    );
    for (const iss of issues) {
      console.log(`  - ISSUE: ${iss}`);
    }
  }

  return consistent ? 0 : 5;
}

async function writeNdjsonLine(stream: NodeJS.WritableStream, obj: unknown): Promise<void> {
  const line = JSON.stringify(obj) + "\n";
  if (!stream.write(line)) {
    await new Promise<void>((resolve, reject) => {
      const onDrain = (): void => {
        stream.off("error", onErr);
        resolve();
      };
      const onErr = (err: Error): void => {
        stream.off("drain", onDrain);
        reject(err);
      };
      stream.once("drain", onDrain);
      stream.once("error", onErr);
    });
  }
}

async function cmdDiagnose(rest: string[]): Promise<number> {
  const startedMs = Date.now();
  const { flags, positionals } = parseFlags(rest, new Set());
  if (positionals.length > 0) {
    throw new CliArgError(`未知位置参数: ${positionals.join(" ")}`);
  }
  validateKnownFlags(flags, new Set(["hub", "objectstore", "job", "bucket", "out", "format", "tenant"]));

  const hubUrl = requireStringFlag(flags, "hub").replace(/\/+$/, "");
  const osUrl = requireStringFlag(flags, "objectstore").replace(/\/+$/, "");
  const jobId = requireStringFlag(flags, "job");
  const bucket = getStringFlag(flags, "bucket") ?? "streamforge";
  const outTarget = requireStringFlag(flags, "out");
  getFormatFlag(flags, ["ndjson"], "ndjson");
  const tenantId = getTenantFlag(flags);
  const tenantHeaders = { "X-Tenant-ID": tenantId };

  const [health, job, summary, cleanObjects] = await Promise.all([
    fetchJson<{ status: string }>(`${hubUrl}/health`, { headers: tenantHeaders }),
    fetchJson<JobInfo>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: tenantHeaders }),
    fetchJson<JobSummary>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, { headers: tenantHeaders }),
    listCleanObjects(osUrl, bucket, jobId),
  ]);

  const isStdout = outTarget === "-";
  const outStream: NodeJS.WritableStream = isStdout
    ? process.stdout
    : createWriteStream(outTarget, { encoding: "utf8" });

  let totalLines = 0;
  let dlqEmitted = 0;
  let consistent = true;

  try {
    // 1. Header
    await writeNdjsonLine(outStream, {
      type: "header",
      job_id: jobId,
      generated_at: new Date().toISOString(),
      job_status: job.status,
      hub_status: health.status,
    });
    totalLines += 1;

    // 2. Device summaries
    for (const agg of Object.values(summary.aggregates ?? {})) {
      await writeNdjsonLine(outStream, {
        type: "device_summary",
        device_id: agg.device_id,
        metric: agg.metric,
        count: agg.count,
        min: agg.min,
        max: agg.max,
        avg: agg.avg,
      });
      totalLines += 1;
    }

    // 3. Stream DLQ pages
    let offset = 0;
    const pageLimit = 200;
    while (true) {
      const page = await fetchJson<{
        total: number;
        items: Array<{
          dlq_id: string;
          stage: string;
          error_code: string;
          source_file: string;
          source_offset: number;
        }>;
      }>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq?limit=${pageLimit}&offset=${offset}`, {
        headers: tenantHeaders,
      });
      const items = Array.isArray(page.items) ? page.items : [];
      for (const item of items) {
        await writeNdjsonLine(outStream, {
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
      if (items.length < pageLimit || offset + items.length >= page.total) {
        break;
      }
      offset += items.length;
    }

    // 4. Anomalies (conservation, corrupt frames, streaming sink check)
    const conservationOk =
      job.total_records === job.valid_records + job.duplicate_records + job.dlq_records &&
      summary.conservation.balanced === true;
    if (!conservationOk) {
      consistent = false;
      await writeNdjsonLine(outStream, {
        type: "anomaly",
        code: "ANOMALY_CONSERVATION",
        message: `Record conservation mismatch: total=${job.total_records}, valid=${job.valid_records}, dup=${job.duplicate_records}, dlq=${job.dlq_records}`,
      });
      totalLines += 1;
    }

    if ((job.corrupt_frames ?? 0) > 0) {
      await writeNdjsonLine(outStream, {
        type: "anomaly",
        code: "ANOMALY_CORRUPT_FRAMES",
        message: `Detected ${job.corrupt_frames} corrupt binary frames`,
      });
      totalLines += 1;
    }

    const seenIds = new Set<string>();
    let sinkDuplicates = 0;
    let sinkCorrupt = 0;
    for (const obj of cleanObjects) {
      await streamObjectLines(osUrl, bucket, obj.key, (line) => {
        try {
          const rec = JSON.parse(line) as Record<string, unknown>;
          if (typeof rec.event_id === "string" && rec.event_id) {
            if (seenIds.has(rec.event_id)) {
              sinkDuplicates += 1;
            } else {
              seenIds.add(rec.event_id);
            }
          } else {
            sinkCorrupt += 1;
          }
        } catch {
          sinkCorrupt += 1;
        }
      });
    }

    if (sinkDuplicates > 0) {
      consistent = false;
      await writeNdjsonLine(outStream, {
        type: "anomaly",
        code: "ANOMALY_SINK_DUPLICATE",
        message: `Detected ${sinkDuplicates} duplicate event_id(s) in ObjectStore`,
      });
      totalLines += 1;
    }
    if (sinkCorrupt > 0) {
      consistent = false;
      await writeNdjsonLine(outStream, {
        type: "anomaly",
        code: "ANOMALY_SINK_CORRUPT",
        message: `Detected ${sinkCorrupt} corrupt NDJSON line(s) in ObjectStore`,
      });
      totalLines += 1;
    }
    if (seenIds.size !== job.valid_records) {
      consistent = false;
      await writeNdjsonLine(outStream, {
        type: "anomaly",
        code: "ANOMALY_SINK_COUNT_MISMATCH",
        message: `Unique records in sink (${seenIds.size}) != valid_records (${job.valid_records})`,
      });
      totalLines += 1;
    }

    // 5. Footer
    await writeNdjsonLine(outStream, {
      type: "footer",
      total_lines: totalLines + 1,
      dlq_emitted: dlqEmitted,
      consistent,
      duration_ms: Date.now() - startedMs,
    });
  } finally {
    if (!isStdout) {
      const ws = outStream as WriteStream;
      await new Promise<void>((resolve, reject) => {
        ws.on("error", reject);
        ws.end(() => resolve());
      });
    }
  }

  return 0;
}

async function main(): Promise<void> {
  const argv = process.argv.slice(2);
  if (argv.length === 0) {
    console.error("缺少子命令，支持: status | dlq replay | verify | diagnose");
    process.exitCode = 2;
    return;
  }

  const cmd = argv[0];
  try {
    let code: number;
    if (cmd === "status") {
      code = await cmdStatus(argv.slice(1));
    } else if (cmd === "dlq" && argv[1] === "replay") {
      code = await cmdDlqReplay(argv.slice(2));
    } else if (cmd === "verify") {
      code = await cmdVerify(argv.slice(1));
    } else if (cmd === "diagnose") {
      code = await cmdDiagnose(argv.slice(1));
    } else {
      throw new CliArgError(`未知子命令: ${argv.slice(0, 2).join(" ")}`);
    }
    process.exitCode = code;
  } catch (err) {
    if (err instanceof CliArgError) {
      console.error(`参数错误: ${err.message}`);
      process.exitCode = 2;
    } else if (err instanceof NetworkHttpError) {
      console.error(`通信异常: ${err.message}`);
      process.exitCode = 4;
    } else {
      const msg = err instanceof Error ? err.message : String(err);
      console.error(`执行异常: ${msg}`);
      process.exitCode = 4;
    }
  }
}

void main();
