#!/usr/bin/env node
/**
 * 模块四：StreamForge 配套运维与诊断命令行工具（Node 24 原生 TypeScript · Stage 2）。
 * 支持子命令：status / dlq replay / verify / diagnose（全面支持 --tenant 多租户隔离）
 * 统一退出码：0=成功一致, 2=参数错误, 3=组件降级/不健康, 4=网络或HTTP异常(含403/404越权), 5=数据一致性核验失败
 */

import * as fs from "node:fs";
import * as readline from "node:readline";
import { Readable } from "node:stream";

class CliArgError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "CliArgError";
  }
}

class HttpTransportError extends Error {
  status: number;
  constructor(message: string, status: number = 0) {
    super(message);
    this.name = "HttpTransportError";
    this.status = status;
  }
}

interface ParsedOptions {
  positionals: string[];
  flags: Map<string, string | boolean>;
}

const TENANT_ID_RE = /^[A-Za-z0-9._-]{1,64}$/;

const BOOLEAN_FLAGS = new Set<string>(["--dry-run", "--full", "--help", "-h"]);
const VALUE_FLAGS = new Set<string>([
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

function parseArgv(argv: string[]): ParsedOptions {
  const positionals: string[] = [];
  const flags = new Map<string, string | boolean>();

  let i = 0;
  while (i < argv.length) {
    const token = argv[i];
    if (token.startsWith("--")) {
      const eqIdx = token.indexOf("=");
      if (eqIdx !== -1) {
        const key = token.slice(0, eqIdx);
        const val = token.slice(eqIdx + 1);
        if (BOOLEAN_FLAGS.has(key)) {
          if (val !== "true" && val !== "false") {
            throw new CliArgError(`Invalid boolean value for ${key}: ${val}`);
          }
          flags.set(key, val === "true");
        } else if (VALUE_FLAGS.has(key)) {
          if (!val) {
            throw new CliArgError(`Missing value for ${key}`);
          }
          flags.set(key, val);
        } else {
          throw new CliArgError(`Unknown option: ${key}`);
        }
        i += 1;
      } else if (BOOLEAN_FLAGS.has(token)) {
        flags.set(token, true);
        i += 1;
      } else if (VALUE_FLAGS.has(token)) {
        if (i + 1 >= argv.length) {
          throw new CliArgError(`Missing value for ${token}`);
        }
        const nextVal = argv[i + 1];
        if (nextVal.startsWith("--") && nextVal !== "-") {
          throw new CliArgError(`Missing value for ${token}`);
        }
        flags.set(token, nextVal);
        i += 2;
      } else {
        throw new CliArgError(`Unknown option: ${token}`);
      }
    } else if (token === "-h") {
      flags.set("--help", true);
      i += 1;
    } else if (token.startsWith("-") && token !== "-") {
      throw new CliArgError(`Unknown flag: ${token}`);
    } else {
      positionals.push(token);
      i += 1;
    }
  }

  return { positionals, flags };
}

function getRequiredString(flags: Map<string, string | boolean>, name: string): string {
  const v = flags.get(name);
  if (typeof v !== "string" || !v.trim()) {
    throw new CliArgError(`Missing required argument: ${name}`);
  }
  return v.trim();
}

function getOptionalString(flags: Map<string, string | boolean>, name: string): string | undefined {
  const v = flags.get(name);
  if (v === undefined) {
    return undefined;
  }
  if (typeof v !== "string") {
    throw new CliArgError(`Expected string for ${name}`);
  }
  return v.trim();
}

function getTenantId(flags: Map<string, string | boolean>): string {
  const raw = getOptionalString(flags, "--tenant") ?? "default";
  if (!TENANT_ID_RE.test(raw)) {
    throw new CliArgError(`Invalid --tenant '${raw}': must match ^[A-Za-z0-9._-]{1,64}$`);
  }
  return raw;
}

async function fetchJson(
  url: string,
  init?: RequestInit,
  timeoutMs: number = 15000
): Promise<any> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(url, {
      ...init,
      signal: controller.signal,
    });
    if (!resp.ok) {
      let detail = "";
      try {
        detail = await resp.text();
      } catch {
        // ignore
      }
      throw new HttpTransportError(
        `HTTP ${resp.status} from ${url}${detail ? `: ${detail.slice(0, 200)}` : ""}`,
        resp.status
      );
    }
    const text = await resp.text();
    return text.trim() ? JSON.parse(text) : {};
  } catch (err: any) {
    if (err instanceof HttpTransportError) {
      throw err;
    }
    throw new HttpTransportError(`Network error requesting ${url}: ${err?.message ?? String(err)}`);
  } finally {
    clearTimeout(timer);
  }
}

async function fetchStream(url: string, timeoutMs: number = 30000): Promise<Response> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(url, { method: "GET", signal: controller.signal });
    clearTimeout(timer);
    if (!resp.ok || !resp.body) {
      throw new HttpTransportError(`HTTP ${resp.status} streaming ${url}`, resp.status);
    }
    return resp;
  } catch (err: any) {
    clearTimeout(timer);
    if (err instanceof HttpTransportError) {
      throw err;
    }
    throw new HttpTransportError(`Stream connection failed for ${url}: ${err?.message ?? String(err)}`);
  }
}

function encodeObjectKey(key: string): string {
  return key
    .split("/")
    .map((seg) => encodeURIComponent(seg))
    .join("/");
}

async function listAllCleanObjects(
  objectstoreUrl: string,
  bucket: string,
  prefix: string
): Promise<Array<{ key: string; size: number; etag?: string }>> {
  const base = objectstoreUrl.replace(/\/+$/, "");
  const all: Array<{ key: string; size: number; etag?: string }> = [];
  let offset = 0;
  const limit = 200;

  while (true) {
    const url = `${base}/buckets/${encodeURIComponent(bucket)}/objects?prefix=${encodeURIComponent(
      prefix
    )}&limit=${limit}&offset=${offset}`;
    const page = await fetchJson(url);
    const objs = Array.isArray(page?.objects) ? page.objects : [];
    for (const o of objs) {
      if (o && typeof o.key === "string") {
        all.push({ key: o.key, size: Number(o.size ?? 0), etag: o.etag });
      }
    }
    const total = typeof page?.total === "number" ? page.total : all.length;
    offset += objs.length;
    if (objs.length === 0 || offset >= total) {
      break;
    }
  }

  all.sort((a, b) => a.key.localeCompare(b.key));
  return all;
}

// ------------------------------------------------------------------
// 1. status
// ------------------------------------------------------------------

async function cmdStatus(flags: Map<string, string | boolean>): Promise<number> {
  const hubUrl = getRequiredString(flags, "--hub").replace(/\/+$/, "");
  const tenantId = getTenantId(flags);
  const format = getOptionalString(flags, "--format") ?? "json";
  if (format !== "json" && format !== "text") {
    throw new CliArgError(`Invalid --format for status: ${format} (expected json or text)`);
  }

  const tenantHeaders = { "X-Tenant-ID": tenantId };
  const [health, metrics] = await Promise.all([
    fetchJson(`${hubUrl}/health`, { headers: tenantHeaders }),
    fetchJson(`${hubUrl}/api/v1/metrics`, { headers: tenantHeaders }),
  ]);

  const comps = (health?.components ?? {}) as Record<string, string>;
  const allComponentsOk =
    Object.keys(comps).length > 0 && Object.values(comps).every((st) => st === "ok");
  const isHealthy = health?.status === "ok" && allComponentsOk && metrics?.degraded_mode !== true;

  if (format === "json") {
    process.stdout.write(JSON.stringify({ health, metrics }, null, 2) + "\n");
  } else {
    const lines = [
      `Hub Status   : ${health?.status ?? "unknown"} (uptime: ${health?.uptime_sec ?? 0}s)`,
      `Components   : broker=${comps.broker ?? "?"}, cache=${comps.cache ?? "?"}, objectstore=${comps.objectstore ?? "?"}`,
      `Queue        : ${metrics?.queue_depth ?? 0}/${metrics?.queue_capacity ?? 0} (active=${metrics?.active_jobs ?? 0}, completed=${metrics?.completed_jobs ?? 0}, failed=${metrics?.failed_jobs ?? 0})`,
      `Degraded Mode: ${Boolean(metrics?.degraded_mode)}`,
    ];
    process.stdout.write(lines.join("\n") + "\n");
  }

  return isHealthy ? 0 : 3;
}

// ------------------------------------------------------------------
// 2. dlq replay
// ------------------------------------------------------------------

async function cmdDlqReplay(flags: Map<string, string | boolean>): Promise<number> {
  const hubUrl = getRequiredString(flags, "--hub").replace(/\/+$/, "");
  const jobId = getRequiredString(flags, "--job");
  const tenantId = getTenantId(flags);
  const errorCode = getOptionalString(flags, "--error-code");
  const stage = getOptionalString(flags, "--stage");
  const dryRun = Boolean(flags.get("--dry-run"));
  const fixRaw = getOptionalString(flags, "--fix");
  const format = getOptionalString(flags, "--format") ?? "json";

  if (format !== "json" && format !== "text") {
    throw new CliArgError(`Invalid --format for dlq replay: ${format}`);
  }

  let overrideFixes: Record<string, unknown> | undefined;
  if (fixRaw !== undefined) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(fixRaw);
    } catch {
      throw new CliArgError(`--fix is not valid JSON: ${fixRaw}`);
    }
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      throw new CliArgError(`--fix must be a JSON object`);
    }
    overrideFixes = parsed as Record<string, unknown>;
  }

  const payload: Record<string, unknown> = { dry_run: dryRun };
  if (errorCode !== undefined) payload.error_code = errorCode;
  if (stage !== undefined) payload.stage = stage;
  if (overrideFixes !== undefined) payload.override_fixes = overrideFixes;

  const res = await fetchJson(
    `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq/replay`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Tenant-ID": tenantId,
      },
      body: JSON.stringify(payload),
    }
  );

  if (format === "json") {
    process.stdout.write(JSON.stringify(res, null, 2) + "\n");
  } else {
    process.stdout.write(
      `DLQ Replay [${jobId}] (tenant=${tenantId}, dry_run=${Boolean(res.dry_run)}): matched=${res.matched}, replayed=${res.replayed}, resolved=${res.resolved}, still_failed=${res.still_failed}, skipped=${res.skipped_already_replayed}\n`
    );
  }
  return 0;
}

// ------------------------------------------------------------------
// 3. verify
// ------------------------------------------------------------------

interface AggAcc {
  count: number;
  sum: number;
}

async function cmdVerify(flags: Map<string, string | boolean>): Promise<number> {
  const hubUrl = getRequiredString(flags, "--hub").replace(/\/+$/, "");
  const osUrl = getRequiredString(flags, "--objectstore").replace(/\/+$/, "");
  const jobId = getRequiredString(flags, "--job");
  const tenantId = getTenantId(flags);
  const bucket = getOptionalString(flags, "--bucket") ?? "streamforge";
  const fullMode = Boolean(flags.get("--full"));
  const sampleRaw = getOptionalString(flags, "--sample");
  const format = getOptionalString(flags, "--format") ?? "json";

  if (format !== "json" && format !== "text") {
    throw new CliArgError(`Invalid --format for verify: ${format}`);
  }

  let sampleLimit: number | undefined;
  if (sampleRaw !== undefined) {
    const n = Number(sampleRaw);
    if (!Number.isInteger(n) || n <= 0) {
      throw new CliArgError(`--sample must be a positive integer, got: ${sampleRaw}`);
    }
    sampleLimit = n;
  }

  const isSamplingOnly = sampleLimit !== undefined && !fullMode;
  const tenantHeaders = { "X-Tenant-ID": tenantId };

  const [job, summary] = await Promise.all([
    fetchJson(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: tenantHeaders }),
    fetchJson(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, {
      headers: tenantHeaders,
    }),
  ]);

  const issues: string[] = [];

  const totalRec = Number(job?.total_records ?? 0);
  const validRec = Number(job?.valid_records ?? 0);
  const dupRec = Number(job?.duplicate_records ?? 0);
  const dlqRec = Number(job?.dlq_records ?? 0);
  const cons = summary?.conservation ?? {};

  const conservationOk =
    totalRec === validRec + dupRec + dlqRec &&
    cons.balanced === true &&
    Number(cons.total_records ?? -1) === totalRec &&
    Number(cons.valid_records ?? -1) === validRec &&
    Number(cons.duplicate_records ?? -1) === dupRec &&
    Number(cons.dlq_records ?? -1) === dlqRec;

  if (!conservationOk) {
    issues.push(
      `Conservation mismatch: total=${totalRec}, valid=${validRec}, dup=${dupRec}, dlq=${dlqRec}`
    );
  }

  const prefix = `jobs/${jobId}/clean/`;
  const cleanObjects = await listAllCleanObjects(osUrl, bucket, prefix);

  let objectsScanned = 0;
  let recordsScanned = 0;
  let duplicateInSink = 0;
  const seenIds = new Set<string>();
  const aggMap = new Map<string, AggAcc>();

  for (const obj of cleanObjects) {
    if (isSamplingOnly && sampleLimit !== undefined && recordsScanned >= sampleLimit) {
      break;
    }

    const objUrl = `${osUrl}/buckets/${encodeURIComponent(bucket)}/objects/${encodeObjectKey(obj.key)}`;
    const resp = await fetchStream(objUrl);
    objectsScanned += 1;

    const nodeStream = Readable.fromWeb(resp.body as any);
    const rl = readline.createInterface({
      input: nodeStream,
      crlfDelay: Infinity,
    });

    let stoppedEarly = false;
    try {
      for await (const line of rl) {
        const trimmed = line.trim();
        if (!trimmed) {
          continue;
        }
        recordsScanned += 1;

        let rec: any;
        try {
          rec = JSON.parse(trimmed);
        } catch {
          issues.push(`Corrupt JSON line in ${obj.key}`);
          if (isSamplingOnly && sampleLimit !== undefined && recordsScanned >= sampleLimit) {
            stoppedEarly = true;
            break;
          }
          continue;
        }

        if (!rec || typeof rec !== "object" || typeof rec.event_id !== "string" || !rec.event_id) {
          issues.push(`Missing event_id in ${obj.key}`);
        } else {
          // 兼容检验不含 tenant_id 的 Stage 1 历史记录与含 tenant_id 的 Stage 2 记录
          if (rec.tenant_id !== undefined && (typeof rec.tenant_id !== "string" || !TENANT_ID_RE.test(rec.tenant_id))) {
            issues.push(`Invalid tenant_id in ${obj.key}: ${String(rec.tenant_id)}`);
          }
          if (seenIds.has(rec.event_id)) {
            duplicateInSink += 1;
            if (duplicateInSink <= 5) {
              issues.push(`Duplicate event_id in sink: ${rec.event_id}`);
            }
          } else {
            seenIds.add(rec.event_id);
            if (fullMode) {
              const dev = String(rec.device_id ?? "");
              const met = String(rec.metric ?? "");
              const val = Number(rec.value);
              if (!Number.isFinite(val)) {
                issues.push(`Invalid numeric value in sink for event_id=${rec.event_id}`);
              } else {
                const aKey = `${dev}::${met}`;
                const cur = aggMap.get(aKey);
                if (cur) {
                  cur.count += 1;
                  cur.sum += val;
                } else {
                  aggMap.set(aKey, { count: 1, sum: val });
                }
              }
            }
          }
        }

        if (isSamplingOnly && sampleLimit !== undefined && recordsScanned >= sampleLimit) {
          stoppedEarly = true;
          break;
        }
      }
    } finally {
      rl.close();
      if (stoppedEarly) {
        nodeStream.destroy();
      }
    }

    if (stoppedEarly) {
      break;
    }
  }

  if (!isSamplingOnly) {
    if (validRec > 0 && cleanObjects.length === 0) {
      issues.push(`Expected ${validRec} valid records, but no clean shard objects found under ${prefix}`);
    }
    if (seenIds.size !== validRec) {
      issues.push(
        `Unique event_ids in ObjectStore (${seenIds.size}) != job valid_records (${validRec})`
      );
    }
    if (recordsScanned !== validRec) {
      issues.push(
        `Scanned clean records (${recordsScanned}) != job valid_records (${validRec})`
      );
    }
  }

  let aggregateOk = true;
  if (fullMode) {
    const expectedAggs = (summary?.aggregates ?? {}) as Record<string, any>;
    const expectedKeys = Object.keys(expectedAggs);
    if (expectedKeys.length !== aggMap.size) {
      aggregateOk = false;
      issues.push(
        `Aggregate group count mismatch: summary=${expectedKeys.length}, sink=${aggMap.size}`
      );
    }
    for (const [k, exp] of Object.entries(expectedAggs)) {
      const act = aggMap.get(k);
      if (!act) {
        aggregateOk = false;
        issues.push(`Missing aggregate group in sink: ${k}`);
        continue;
      }
      const expCount = Number(exp?.count ?? -1);
      const expSum = Number(exp?.sum ?? NaN);
      if (act.count !== expCount) {
        aggregateOk = false;
        issues.push(`Aggregate count mismatch for ${k}: summary=${expCount}, sink=${act.count}`);
      }
      if (!Number.isFinite(expSum) || Math.abs(act.sum - expSum) > 1e-3) {
        aggregateOk = false;
        issues.push(
          `Aggregate sum mismatch for ${k}: summary=${expSum}, sink=${act.sum.toFixed(4)}`
        );
      }
    }
  }

  const consistent =
    conservationOk && duplicateInSink === 0 && aggregateOk && issues.length === 0;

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
      `Verify [${jobId}] (tenant=${tenantId}): consistent=${consistent}, objects=${objectsScanned}, records=${recordsScanned}, unique=${seenIds.size}, dup_in_sink=${duplicateInSink}, conservation_ok=${conservationOk}, aggregate_ok=${aggregateOk}\n` +
        (issues.length > 0 ? `Issue<REDACTED_PATH>  - ${issues.join("\n  - ")}\n` : "")
    );
  }

  return consistent ? 0 : 5;
}

// ------------------------------------------------------------------
// 4. diagnose
// ------------------------------------------------------------------

async function writeNdjsonLine(
  writer: fs.WriteStream | NodeJS.WriteStream,
  obj: Record<string, unknown>
): Promise<void> {
  const line = JSON.stringify(obj) + "\n";
  if (!writer.write(line)) {
    await new Promise<void>((resolve, reject) => {
      const onDrain = () => {
        writer.off("error", onError);
        resolve();
      };
      const onError = (err: Error) => {
        writer.off("drain", onDrain);
        reject(err);
      };
      writer.once("drain", onDrain);
      writer.once("error", onError);
    });
  }
}

async function cmdDiagnose(flags: Map<string, string | boolean>): Promise<number> {
  const startMs = Date.now();
  const hubUrl = getRequiredString(flags, "--hub").replace(/\/+$/, "");
  const osUrl = getRequiredString(flags, "--objectstore").replace(/\/+$/, "");
  const jobId = getRequiredString(flags, "--job");
  const tenantId = getTenantId(flags);
  const bucket = getOptionalString(flags, "--bucket") ?? "streamforge";
  const outTarget = getRequiredString(flags, "--out");
  const format = getOptionalString(flags, "--format") ?? "ndjson";

  if (format !== "ndjson") {
    throw new CliArgError(`Invalid --format for diagnose: ${format} (expected ndjson)`);
  }

  const tenantHeaders = { "X-Tenant-ID": tenantId };
  const [health, job, summary] = await Promise.all([
    fetchJson(`${hubUrl}/health`, { headers: tenantHeaders }),
    fetchJson(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: tenantHeaders }),
    fetchJson(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, {
      headers: tenantHeaders,
    }),
  ]);

  const useStdout = outTarget === "-";
  const outStream: fs.WriteStream | NodeJS.WriteStream = useStdout
    ? process.stdout
    : fs.createWriteStream(outTarget, { encoding: "utf8" });

  let totalLines = 0;
  let dlqEmitted = 0;

  try {
    // 1. header
    await writeNdjsonLine(outStream, {
      type: "header",
      job_id: jobId,
      tenant_id: tenantId,
      generated_at: new Date().toISOString(),
      job_status: job?.status ?? "unknown",
      hub_status: health?.status ?? "unknown",
    });
    totalLines += 1;

    // 2. device_summary
    const aggs = (summary?.aggregates ?? {}) as Record<string, any>;
    const sortedAggKeys = Object.keys(aggs).sort();
    for (const k of sortedAggKeys) {
      const item = aggs[k];
      await writeNdjsonLine(outStream, {
        type: "device_summary",
        device_id: item.device_id,
        metric: item.metric,
        count: item.count,
        min: item.min,
        max: item.max,
        avg: item.avg,
      });
      totalLines += 1;
    }

    // 3. 分页流式拉取 dlq_record
    let dlqOffset = 0;
    const dlqLimit = 200;
    while (true) {
      const page = await fetchJson(
        `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq?limit=${dlqLimit}&offset=${dlqOffset}`,
        { headers: tenantHeaders }
      );
      const items = Array.isArray(page?.items) ? page.items : [];
      for (const d of items) {
        await writeNdjsonLine(outStream, {
          type: "dlq_record",
          dlq_id: d.dlq_id,
          stage: d.stage,
          error_code: d.error_code,
          source_file: d.source_file,
          source_offset: d.source_offset,
        });
        totalLines += 1;
        dlqEmitted += 1;
      }
      const totalDlq = typeof page?.total === "number" ? page.total : dlqEmitted;
      dlqOffset += items.length;
      if (items.length === 0 || dlqOffset >= totalDlq) {
        break;
      }
    }

    // 4. 流式核查异常并输出 anomaly
    let consistent = true;
    const totalRec = Number(job?.total_records ?? 0);
    const validRec = Number(job?.valid_records ?? 0);
    const dupRec = Number(job?.duplicate_records ?? 0);
    const dlqRec = Number(job?.dlq_records ?? 0);
    if (totalRec !== validRec + dupRec + dlqRec || summary?.conservation?.balanced !== true) {
      consistent = false;
      await writeNdjsonLine(outStream, {
        type: "anomaly",
        code: "ANOMALY_CONSERVATION_IMBALANCE",
        message: `Conservation failed: total=${totalRec}, valid=${validRec}, dup=${dupRec}, dlq=${dlqRec}`,
      });
      totalLines += 1;
    }

    const corruptFrames = Number(job?.corrupt_frames ?? 0);
    if (corruptFrames > 0) {
      await writeNdjsonLine(outStream, {
        type: "anomaly",
        code: "WARN_CORRUPT_FRAMES",
        message: `Detected ${corruptFrames} corrupt binary frames skipped during ingestion`,
      });
      totalLines += 1;
    }

    const cleanObjects = await listAllCleanObjects(osUrl, bucket, `jobs/${jobId}/clean/`);
    const seenIds = new Set<string>();
    let sinkCount = 0;
    let sinkDupCount = 0;

    for (const obj of cleanObjects) {
      const objUrl = `${osUrl}/buckets/${encodeURIComponent(bucket)}/objects/${encodeObjectKey(obj.key)}`;
      const resp = await fetchStream(objUrl);
      const nodeStream = Readable.fromWeb(resp.body as any);
      const rl = readline.createInterface({ input: nodeStream, crlfDelay: Infinity });
      try {
        for await (const line of rl) {
          const trimmed = line.trim();
          if (!trimmed) continue;
          sinkCount += 1;
          try {
            const parsed = JSON.parse(trimmed);
            const eid = parsed?.event_id;
            if (typeof eid === "string" && eid) {
              if (seenIds.has(eid)) {
                sinkDupCount += 1;
              } else {
                seenIds.add(eid);
              }
            } else {
              consistent = false;
            }
          } catch {
            consistent = false;
            await writeNdjsonLine(outStream, {
              type: "anomaly",
              code: "ANOMALY_CORRUPT_SINK_LINE",
              message: `Invalid JSON line found in ${obj.key}`,
            });
            totalLines += 1;
          }
        }
      } finally {
        rl.close();
      }
    }

    if (sinkDupCount > 0) {
      consistent = false;
      await writeNdjsonLine(outStream, {
        type: "anomaly",
        code: "ANOMALY_DUPLICATE_IN_SINK",
        message: `Detected ${sinkDupCount} duplicate event_id records in ObjectStore clean shards`,
      });
      totalLines += 1;
    }

    if (seenIds.size !== validRec || sinkCount !== validRec) {
      consistent = false;
      await writeNdjsonLine(outStream, {
        type: "anomaly",
        code: "ANOMALY_SINK_COUNT_MISMATCH",
        message: `ObjectStore unique=${seenIds.size} (lines=${sinkCount}) != valid_records=${validRec}`,
      });
      totalLines += 1;
    }

    // 5. footer
    const durationMs = Date.now() - startMs;
    await writeNdjsonLine(outStream, {
      type: "footer",
      total_lines: totalLines + 1,
      dlq_emitted: dlqEmitted,
      consistent,
      duration_ms: durationMs,
    });
    totalLines += 1;
  } finally {
    if (!useStdout) {
      await new Promise<void>((resolve, reject) => {
        (outStream as fs.WriteStream).end((err?: Error | null) => {
          if (err) reject(err);
          else resolve();
        });
      });
    }
  }

  return 0;
}

async function run(): Promise<number> {
  const rawArgs = process.argv.slice(2);
  if (rawArgs.length === 0) {
    process.stderr.write("Usage: sfctl <status | dlq replay | verify | diagnose> [options]\n");
    return 2;
  }

  const { positionals, flags } = parseArgv(rawArgs);
  if (flags.get("--help")) {
    process.stdout.write("Usage: sfctl <status | dlq replay | verify | diagnose> [options]\n");
    return 0;
  }

  const cmd = positionals[0] ?? "";
  if (cmd === "status") {
    if (positionals.length !== 1) throw new CliArgError("Unexpected positional arguments for status");
    return await cmdStatus(flags);
  }
  if (cmd === "dlq") {
    if (positionals[1] !== "replay" || positionals.length !== 2) {
      throw new CliArgError("Expected subcommand: dlq replay");
    }
    return await cmdDlqReplay(flags);
  }
  if (cmd === "verify") {
    if (positionals.length !== 1) throw new CliArgError("Unexpected positional arguments for verify");
    return await cmdVerify(flags);
  }
  if (cmd === "diagnose") {
    if (positionals.length !== 1) throw new CliArgError("Unexpected positional arguments for diagnose");
    return await cmdDiagnose(flags);
  }

  throw new CliArgError(`Unknown subcommand: ${positionals.join(" ")}`);
}

run()
  .then((code) => {
    process.exitCode = code;
  })
  .catch((err: unknown) => {
    if (err instanceof CliArgError) {
      process.stderr.write(`Argument error: ${err.message}\n`);
      process.exitCode = 2;
    } else if (err instanceof HttpTransportError) {
      process.stderr.write(`Transport error: ${err.message}\n`);
      process.exitCode = 4;
    } else {
      process.stderr.write(`Unexpected error: ${(err as Error)?.message ?? String(err)}\n`);
      process.exitCode = 4;
    }
  });
