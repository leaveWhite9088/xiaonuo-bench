#!/usr/bin/env node
/**
 * 模块四：StreamForge 配套运维与诊断命令行工具（Node 24 原生 TypeScript）。
 * 支持子命令：status / dlq replay / verify / diagnose。
 * 退出码：0 正常；2 参数错误；3 降级/异常组件；4 网络/HTTP 异常；5 校验不一致。
 */

import { once } from "node:events";
import fs from "node:fs";
import { finished } from "node:stream/promises";

type OutputFormat = "json" | "text" | "ndjson";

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
  components?: Record<string, { status?: string; errors?: number }>;
  degraded_mode?: boolean;
}

interface JobResponse {
  job_id: string;
  status: string;
  total_frames?: number;
  control_frames?: number;
  corrupt_frames?: number;
  encoding_fallbacks?: number;
  total_records?: number;
  valid_records?: number;
  duplicate_records?: number;
  dlq_records?: number;
  degraded_cache?: boolean;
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

interface DlqItem {
  dlq_id: string;
  stage: string;
  error_code: string;
  source_file: string;
  source_offset: number;
}

interface ObjectListResponse {
  total: number;
  objects: Array<{ key: string; size?: number; etag?: string }>;
}

class CliError extends Error {
  exitCode: number;

  constructor(exitCode: number, message: string) {
    super(message);
    this.exitCode = exitCode;
  }
}

function encodeObjectKey(key: string): string {
  return key
    .split("/")
    .map((seg) => encodeURIComponent(seg))
    .join("/");
}

function normalizeBaseUrl(raw: string, flagName: string): string {
  const trimmed = raw.trim().replace(/\/+$/, "");
  if (!trimmed.startsWith("htt<REDACTED_PATH>") && !trimmed.startsWith("http<REDACTED_PATH>")) {
    throw new CliError(2, `invalid URL for ${flagName}: ${raw}`);
  }
  try {
    new URL(trimmed);
  } catch {
    throw new CliError(2, `invalid URL for ${flagName}: ${raw}`);
  }
  return trimmed;
}

function parseFlags(
  argv: string[],
  valueFlags: Set<string>,
  boolFlags: Set<string>,
): Map<string, string | boolean> {
  const parsed = new Map<string, string | boolean>();
  for (let i = 0; i < argv.length; i++) {
    const token = argv[i];
    if (!token.startsWith("--")) {
      throw new CliError(2, `unexpected argument: ${token}`);
    }
    const eqIdx = token.indexOf("=");
    if (eqIdx !== -1) {
      const name = token.slice(0, eqIdx);
      const val = token.slice(eqIdx + 1);
      if (valueFlags.has(name)) {
        parsed.set(name, val);
        continue;
      }
      throw new CliError(2, `unknown or invalid flag: ${name}`);
    }
    if (boolFlags.has(token)) {
      parsed.set(token, true);
      continue;
    }
    if (valueFlags.has(token)) {
      if (i + 1 >= argv.length) {
        throw new CliError(2, `missing value for flag: ${token}`);
      }
      parsed.set(token, argv[++i]);
      continue;
    }
    throw new CliError(2, `unknown flag: ${token}`);
  }
  return parsed;
}

function getRequiredString(flags: Map<string, string | boolean>, name: string): string {
  const val = flags.get(name);
  if (typeof val !== "string" || val.trim() === "") {
    throw new CliError(2, `missing required flag: ${name}`);
  }
  return val.trim();
}

function getOptionalString(flags: Map<string, string | boolean>, name: string): string | undefined {
  const val = flags.get(name);
  if (typeof val === "string") {
    const t = val.trim();
    return t === "" ? undefined : t;
  }
  return undefined;
}

const TENANT_ID_RE = /^[A-Za-z0-9._-]{1,64}$/;

function parseTenant(raw: string | undefined): string {
  const tid = raw ?? "default";
  if (!TENANT_ID_RE.test(tid)) {
    throw new CliError(2, `invalid --tenant value: ${tid}`);
  }
  return tid;
}

function tenantHeaders(tenantId: string): Record<string, string> {
  return { "X-Tenant-ID": tenantId };
}

function parseFormat(raw: string | undefined, allowed: OutputFormat[], fallback: OutputFormat): OutputFormat {
  if (!raw) return fallback;
  if (allowed.includes(raw as OutputFormat)) {
    return raw as OutputFormat;
  }
  throw new CliError(2, `invalid --format '${raw}', expected one of: ${allowed.join(", ")}`);
}

async function fetchJson<T>(url: string, init?: RequestInit, timeoutMs = 10000): Promise<T> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(url, { ...init, signal: controller.signal });
    const text = await resp.text();
    if (!resp.ok) {
      throw new CliError(4, `HTTP ${resp.status} from ${url}: ${text.slice(0, 300)}`);
    }
    try {
      return (text.trim() ? JSON.parse(text) : {}) as T;
    } catch {
      throw new CliError(4, `invalid JSON from ${url}`);
    }
  } catch (err) {
    if (err instanceof CliError) throw err;
    const msg = err instanceof Error ? err.message : String(err);
    throw new CliError(4, `request failed for ${url}: ${msg}`);
  } finally {
    clearTimeout(timer);
  }
}

async function headExists(url: string, timeoutMs = 10000): Promise<boolean> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(url, { method: "HEAD", signal: controller.signal });
    if (resp.status === 200) return true;
    if (resp.status === 404) return false;
    throw new CliError(4, `HTTP ${resp.status} from HEAD ${url}`);
  } catch (err) {
    if (err instanceof CliError) throw err;
    const msg = err instanceof Error ? err.message : String(err);
    throw new CliError(4, `HEAD failed for ${url}: ${msg}`);
  } finally {
    clearTimeout(timer);
  }
}

async function listAllObjects(osUrl: string, bucket: string, prefix: string): Promise<Array<{ key: string }>> {
  const out: Array<{ key: string }> = [];
  const limit = 200;
  let offset = 0;
  const encBucket = encodeURIComponent(bucket);

  while (true) {
    const url = `${osUrl}/buckets/${encBucket}/objects?prefix=${encodeURIComponent(prefix)}&limit=${limit}&offset=${offset}`;
    const page = await fetchJson<ObjectListResponse>(url);
    const items = Array.isArray(page.objects) ? page.objects : [];
    for (const item of items) {
      if (item && typeof item.key === "string") {
        out.push({ key: item.key });
      }
    }
    offset += items.length;
    if (items.length === 0 || offset >= Number(page.total ?? 0)) {
      break;
    }
  }
  out.sort((a, b) => a.key.localeCompare(b.key));
  return out;
}

async function streamObjectLines(
  osUrl: string,
  bucket: string,
  key: string,
  onLine: (line: string) => boolean | void,
): Promise<void> {
  const url = `${osUrl}/buckets/${encodeURIComponent(bucket)}/objects/${encodeObjectKey(key)}`;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 60000);
  let resp: Response;
  try {
    resp = await fetch(url, { signal: controller.signal });
  } catch (err) {
    clearTimeout(timer);
    const msg = err instanceof Error ? err.message : String(err);
    throw new CliError(4, `stream GET failed for ${url}: ${msg}`);
  }

  if (!resp.ok) {
    clearTimeout(timer);
    throw new CliError(4, `HTTP ${resp.status} streaming ${url}`);
  }
  if (!resp.body) {
    clearTimeout(timer);
    return;
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let remainder = "";
  let stopped = false;

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      remainder += decoder.decode(value, { stream: true });
      let nlIdx = remainder.indexOf("\n");
      while (nlIdx !== -1) {
        const line = remainder.slice(0, nlIdx).replace(/\r$/, "");
        remainder = remainder.slice(nlIdx + 1);
        if (line.trim() !== "") {
          if (onLine(line) === false) {
            stopped = true;
            await reader.cancel();
            return;
          }
        }
        nlIdx = remainder.indexOf("\n");
      }
    }
    if (!stopped) {
      remainder += decoder.decode();
      const tail = remainder.replace(/\r$/, "").trim();
      if (tail !== "") {
        onLine(tail);
      }
    }
  } catch (err) {
    if (!stopped) {
      const msg = err instanceof Error ? err.message : String(err);
      throw new CliError(4, `stream read error for ${url}: ${msg}`);
    }
  } finally {
    clearTimeout(timer);
  }
}

async function cmdStatus(args: string[]): Promise<number> {
  const flags = parseFlags(args, new Set(["--hub", "--format", "--tenant"]), new Set());
  const hubUrl = normalizeBaseUrl(getRequiredString(flags, "--hub"), "--hub");
  const format = parseFormat(getOptionalString(flags, "--format"), ["json", "text"], "json");
  const tenantId = parseTenant(getOptionalString(flags, "--tenant"));
  const hdrs = tenantHeaders(tenantId);

  const [health, metrics] = await Promise.all([
    fetchJson<HealthResponse>(`${hubUrl}/health`, { headers: hdrs }),
    fetchJson<MetricsResponse>(`${hubUrl}/api/v1/metrics`, { headers: hdrs }),
  ]);

  let degraded = health.status !== "ok";
  if (health.components && typeof health.components === "object") {
    for (const val of Object.values(health.components)) {
      if (val !== "ok") degraded = true;
    }
  }
  if (metrics.components && typeof metrics.components === "object") {
    for (const info of Object.values(metrics.components)) {
      if (info && info.status !== "ok") degraded = true;
    }
  }

  if (format === "json") {
    process.stdout.write(JSON.stringify({ health, metrics }, null, 2) + "\n");
  } else {
    const comps = health.components
      ? Object.entries(health.components)
          .map(([k, v]) => `${k}=${v}`)
          .join(" ")
      : "none";
    process.stdout.write(
      `hub_status=${health.status} components=[${comps}] queue=${metrics.queue_depth ?? 0}/${metrics.queue_capacity ?? 0} active=${metrics.active_jobs ?? 0} completed=${metrics.completed_jobs ?? 0} failed=${metrics.failed_jobs ?? 0}\n`,
    );
  }

  return degraded ? 3 : 0;
}

async function cmdDlqReplay(args: string[]): Promise<number> {
  const flags = parseFlags(
    args,
    new Set(["--hub", "--job", "--tenant", "--error-code", "--stage", "--fix", "--format"]),
    new Set(["--dry-run"]),
  );
  const hubUrl = normalizeBaseUrl(getRequiredString(flags, "--hub"), "--hub");
  const jobId = getRequiredString(flags, "--job");
  const tenantId = parseTenant(getOptionalString(flags, "--tenant"));
  const format = parseFormat(getOptionalString(flags, "--format"), ["json", "text"], "json");
  const errorCode = getOptionalString(flags, "--error-code");
  const stage = getOptionalString(flags, "--stage");
  const dryRun = Boolean(flags.get("--dry-run"));
  const fixRaw = flags.get("--fix");

  const payload: Record<string, unknown> = { dry_run: dryRun };
  if (errorCode) payload.error_code = errorCode;
  if (stage) payload.stage = stage;
  if (typeof fixRaw === "string") {
    let parsed: unknown;
    try {
      parsed = JSON.parse(fixRaw);
    } catch {
      throw new CliError(2, "--fix must be valid JSON object");
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new CliError(2, "--fix must be a JSON object");
    }
    payload.override_fixes = parsed;
  }

  const res = await fetchJson<Record<string, unknown>>(
    `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq/replay`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json", ...tenantHeaders(tenantId) },
      body: JSON.stringify(payload),
    },
  );

  if (format === "json") {
    process.stdout.write(JSON.stringify(res, null, 2) + "\n");
  } else {
    process.stdout.write(
      `job=${jobId} matched=${res.matched} replayed=${res.replayed} resolved=${res.resolved} still_failed=${res.still_failed} skipped=${res.skipped_already_replayed} dry_run=${res.dry_run}\n`,
    );
  }
  return 0;
}

async function cmdVerify(args: string[]): Promise<number> {
  const flags = parseFlags(
    args,
    new Set(["--hub", "--objectstore", "--job", "--tenant", "--bucket", "--sample", "--format"]),
    new Set(["--full"]),
  );
  const hubUrl = normalizeBaseUrl(getRequiredString(flags, "--hub"), "--hub");
  const osUrl = normalizeBaseUrl(getRequiredString(flags, "--objectstore"), "--objectstore");
  const jobId = getRequiredString(flags, "--job");
  const tenantId = parseTenant(getOptionalString(flags, "--tenant"));
  const bucket = getOptionalString(flags, "--bucket") ?? "streamforge";
  const format = parseFormat(getOptionalString(flags, "--format"), ["json", "text"], "json");
  const fullMode = Boolean(flags.get("--full"));
  const sampleRaw = flags.get("--sample");

  let sampleLimit: number | null = null;
  if (typeof sampleRaw === "string") {
    if (!/^\d+$/.test(sampleRaw.trim())) {
      throw new CliError(2, `--sample must be a positive integer: ${sampleRaw}`);
    }
    const n = Number(sampleRaw.trim());
    if (!Number.isSafeInteger(n) || n <= 0) {
      throw new CliError(2, `--sample must be a positive integer: ${sampleRaw}`);
    }
    sampleLimit = n;
  }

  const isSampleOnly = sampleLimit !== null && !fullMode;
  const hdrs = tenantHeaders(tenantId);

  const [job, summary] = await Promise.all([
    fetchJson<JobResponse>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: hdrs }),
    fetchJson<SummaryResponse>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, { headers: hdrs }),
  ]);

  const issues: string[] = [];
  const totalRec = Number(job.total_records ?? 0);
  const validRec = Number(job.valid_records ?? 0);
  const dupRec = Number(job.duplicate_records ?? 0);
  const dlqRec = Number(job.dlq_records ?? 0);

  let conservationOk = totalRec === validRec + dupRec + dlqRec;
  if (!conservationOk) {
    issues.push(`job conservation mismatch: total=${totalRec} != valid(${validRec}) + dup(${dupRec}) + dlq(${dlqRec})`);
  }
  const sCons = summary.conservation;
  if (
    !sCons ||
    sCons.balanced !== true ||
    Number(sCons.total_records) !== totalRec ||
    Number(sCons.valid_records) !== validRec ||
    Number(sCons.duplicate_records) !== dupRec ||
    Number(sCons.dlq_records) !== dlqRec
  ) {
    conservationOk = false;
    issues.push("summary conservation mismatch or unbalanced");
  }

  if (job.status === "completed") {
    const summaryExists = await headExists(
      `${osUrl}/buckets/${encodeURIComponent(bucket)}/objects/${encodeObjectKey(`jobs/${jobId}/summary.json`)}`,
    );
    if (!summaryExists) {
      issues.push(`missing summary object: jobs/${jobId}/summary.json`);
    }
  }

  const objects = await listAllObjects(osUrl, bucket, `jobs/${jobId}/clean/`);
  if (validRec > 0 && objects.length === 0) {
    issues.push(`no clean objects found under jobs/${jobId}/clean/ while valid_records=${validRec}`);
  }

  const seenIds = new Set<string>();
  const aggCalc = new Map<string, { count: number; sum: number }>();
  let objectsScanned = 0;
  let recordsScanned = 0;
  let duplicateInSink = 0;
  let corruptLines = 0;

  for (const obj of objects) {
    if (isSampleOnly && sampleLimit !== null && recordsScanned >= sampleLimit) {
      break;
    }
    objectsScanned++;
    await streamObjectLines(osUrl, bucket, obj.key, (line) => {
      if (isSampleOnly && sampleLimit !== null && recordsScanned >= sampleLimit) {
        return false;
      }
      recordsScanned++;
      let parsed: Record<string, unknown>;
      try {
        const val: unknown = JSON.parse(line);
        if (!val || typeof val !== "object" || Array.isArray(val)) {
          corruptLines++;
          return true;
        }
        parsed = val as Record<string, unknown>;
      } catch {
        corruptLines++;
        return true;
      }

      const eid = parsed.event_id;
      if (typeof eid !== "string" || eid.trim() === "") {
        corruptLines++;
        return true;
      }
      if (seenIds.has(eid)) {
        duplicateInSink++;
      } else {
        seenIds.add(eid);
      }

      if (fullMode) {
        const dev = parsed.device_id;
        const metric = parsed.metric;
        const val = parsed.value;
        if (typeof dev !== "string" || typeof metric !== "string" || typeof val !== "number" || !Number.isFinite(val)) {
          corruptLines++;
          return true;
        }
        const key = `${dev}::${metric}`;
        const cur = aggCalc.get(key);
        if (!cur) {
          aggCalc.set(key, { count: 1, sum: val });
        } else {
          cur.count += 1;
          cur.sum += val;
        }
      }
      if (isSampleOnly && sampleLimit !== null && recordsScanned >= sampleLimit) {
        return false;
      }
      return true;
    });
  }

  if (corruptLines > 0) {
    issues.push(`found ${corruptLines} corrupt record lines in clean objects`);
  }
  if (duplicateInSink > 0) {
    issues.push(`found ${duplicateInSink} duplicate event_id(s) in clean objects`);
  }
  if (!isSampleOnly && seenIds.size !== validRec) {
    issues.push(`unique event_ids in sink (${seenIds.size}) != valid_records (${validRec})`);
  }

  let aggregateOk = true;
  if (fullMode) {
    const expectedAggs = summary.aggregates ?? {};
    const allKeys = new Set<string>([...Object.keys(expectedAggs), ...aggCalc.keys()]);
    for (const key of allKeys) {
      const exp = expectedAggs[key];
      const act = aggCalc.get(key);
      if (!exp || !act) {
        aggregateOk = false;
        issues.push(`aggregate key mismatch for ${key}: expected=${Boolean(exp)} actual=${Boolean(act)}`);
        continue;
      }
      if (Number(exp.count) !== act.count) {
        aggregateOk = false;
        issues.push(`aggregate count mismatch for ${key}: expected=${exp.count} actual=${act.count}`);
      }
      if (Math.abs(Number(exp.sum) - act.sum) > 1e-3) {
        aggregateOk = false;
        issues.push(`aggregate sum mismatch for ${key}: expected=${exp.sum} actual=${act.sum.toFixed(4)}`);
      }
    }
  }

  const consistent = issues.length === 0 && conservationOk && aggregateOk && duplicateInSink === 0 && corruptLines === 0;
  const result = {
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
    process.stdout.write(JSON.stringify(result, null, 2) + "\n");
  } else {
    process.stdout.write(
      `verify job=${jobId} consistent=${consistent} objects=${objectsScanned} records=${recordsScanned} unique=${seenIds.size} dup_in_sink=${duplicateInSink} issues=${issues.length}\n`,
    );
    for (const issue of issues) {
      process.stdout.write(`  - ${issue}\n`);
    }
  }

  return consistent ? 0 : 5;
}

async function writeLine(stream: NodeJS.WritableStream, obj: Record<string, unknown>): Promise<void> {
  const line = JSON.stringify(obj) + "\n";
  if (!stream.write(line)) {
    await once(stream, "drain");
  }
}

async function cmdDiagnose(args: string[]): Promise<number> {
  const startMs = Date.now();
  const flags = parseFlags(
    args,
    new Set(["--hub", "--objectstore", "--job", "--tenant", "--bucket", "--out", "--format"]),
    new Set(),
  );
  const hubUrl = normalizeBaseUrl(getRequiredString(flags, "--hub"), "--hub");
  const osUrl = normalizeBaseUrl(getRequiredString(flags, "--objectstore"), "--objectstore");
  const jobId = getRequiredString(flags, "--job");
  const tenantId = parseTenant(getOptionalString(flags, "--tenant"));
  const outTarget = getRequiredString(flags, "--out");
  const bucket = getOptionalString(flags, "--bucket") ?? "streamforge";
  parseFormat(getOptionalString(flags, "--format"), ["ndjson"], "ndjson");
  const hdrs = tenantHeaders(tenantId);

  const [health, job, summary] = await Promise.all([
    fetchJson<HealthResponse>(`${hubUrl}/health`, { headers: hdrs }),
    fetchJson<JobResponse>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: hdrs }),
    fetchJson<SummaryResponse>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, { headers: hdrs }),
  ]);

  const toStdout = outTarget === "-";
  const outStream: NodeJS.WritableStream = toStdout
    ? process.stdout
    : fs.createWriteStream(outTarget, { encoding: "utf8" });

  let totalLines = 0;
  let dlqEmitted = 0;
  let anomalyCount = 0;

  try {
    // 1) header
    await writeLine(outStream, {
      type: "header",
      job_id: jobId,
      generated_at: new Date().toISOString().replace(/\.\d{3}Z$/, "Z"),
      job_status: job.status,
      hub_status: health.status,
    });
    totalLines++;

    // 2) device_summary
    const aggs = summary.aggregates ?? {};
    const aggKeys = Object.keys(aggs).sort();
    for (const k of aggKeys) {
      const a = aggs[k];
      await writeLine(outStream, {
        type: "device_summary",
        device_id: a.device_id,
        metric: a.metric,
        count: a.count,
        min: a.min,
        max: a.max,
        avg: a.avg,
      });
      totalLines++;
    }

    // 3) 流式分页输出 dlq_record（不将全部死信缓冲在内存）
    const limit = 200;
    let offset = 0;
    while (true) {
      const page = await fetchJson<{ total: number; items: DlqItem[] }>(
        `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq?limit=${limit}&offset=${offset}`,
        { headers: hdrs },
      );
      const items = Array.isArray(page.items) ? page.items : [];
      for (const item of items) {
        await writeLine(outStream, {
          type: "dlq_record",
          dlq_id: item.dlq_id,
          stage: item.stage,
          error_code: item.error_code,
          source_file: item.source_file,
          source_offset: item.source_offset,
        });
        totalLines++;
        dlqEmitted++;
      }
      offset += items.length;
      if (items.length === 0 || offset >= Number(page.total ?? 0)) {
        break;
      }
    }

    // 4) 流式检查对象存储一致性并输出 anomaly
    let consistent = true;
    const totalRec = Number(job.total_records ?? 0);
    const validRec = Number(job.valid_records ?? 0);
    const dupRec = Number(job.duplicate_records ?? 0);
    const dlqRec = Number(job.dlq_records ?? 0);
    if (totalRec !== validRec + dupRec + dlqRec || summary.conservation?.balanced !== true) {
      consistent = false;
      anomalyCount++;
      await writeLine(outStream, {
        type: "anomaly",
        code: "CONSERVATION_MISMATCH",
        message: `total=${totalRec}, valid=${validRec}, dup=${dupRec}, dlq=${dlqRec}`,
      });
      totalLines++;
    }

    if (Number(job.corrupt_frames ?? 0) > 0) {
      await writeLine(outStream, {
        type: "anomaly",
        code: "CORRUPT_FRAMES_DETECTED",
        message: `detected ${job.corrupt_frames} corrupt binary frame(s)`,
      });
      totalLines++;
    }

    const objects = await listAllObjects(osUrl, bucket, `jobs/${jobId}/clean/`);
    if (validRec > 0 && objects.length === 0) {
      consistent = false;
      anomalyCount++;
      await writeLine(outStream, {
        type: "anomaly",
        code: "MISSING_CLEAN_OBJECTS",
        message: `expected ${validRec} valid records but no clean objects exist`,
      });
      totalLines++;
    } else {
      const seen = new Set<string>();
      let dupInSink = 0;
      let badLines = 0;
      for (const obj of objects) {
        await streamObjectLines(osUrl, bucket, obj.key, (line) => {
          try {
            const parsed: unknown = JSON.parse(line);
            if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
              badLines++;
              return;
            }
            const eid = (parsed as Record<string, unknown>).event_id;
            if (typeof eid !== "string" || !eid) {
              badLines++;
              return;
            }
            if (seen.has(eid)) dupInSink++;
            else seen.add(eid);
          } catch {
            badLines++;
          }
        });
      }
      if (badLines > 0) {
        consistent = false;
        anomalyCount++;
        await writeLine(outStream, {
          type: "anomaly",
          code: "CORRUPT_SINK_LINES",
          message: `detected ${badLines} corrupt line(s) in clean objects`,
        });
        totalLines++;
      }
      if (dupInSink > 0) {
        consistent = false;
        anomalyCount++;
        await writeLine(outStream, {
          type: "anomaly",
          code: "DUPLICATE_IN_SINK",
          message: `detected ${dupInSink} duplicate event_id(s) in clean objects`,
        });
        totalLines++;
      }
      if (seen.size !== validRec) {
        consistent = false;
        anomalyCount++;
        await writeLine(outStream, {
          type: "anomaly",
          code: "SINK_COUNT_MISMATCH",
          message: `unique sink records (${seen.size}) != valid_records (${validRec})`,
        });
        totalLines++;
      }
    }

    // 5) footer（total_lines 包含 header 与 footer 本身）
    totalLines++;
    await writeLine(outStream, {
      type: "footer",
      total_lines: totalLines,
      dlq_emitted: dlqEmitted,
      consistent: consistent && anomalyCount === 0,
      duration_ms: Date.now() - startMs,
    });
  } finally {
    if (!toStdout) {
      const ws = outStream as fs.WriteStream;
      ws.end();
      await finished(ws);
    }
  }

  return 0;
}

async function main(): Promise<number> {
  const cmd = process.argv[2] ?? "";
  if (cmd === "status") {
    return cmdStatus(process.argv.slice(3));
  }
  if (cmd === "dlq" && process.argv[3] === "replay") {
    return cmdDlqReplay(process.argv.slice(4));
  }
  if (cmd === "verify") {
    return cmdVerify(process.argv.slice(3));
  }
  if (cmd === "diagnose") {
    return cmdDiagnose(process.argv.slice(3));
  }
  throw new CliError(2, `unknown command: ${process.argv.slice(2).join(" ") || "<empty>"}`);
}

main()
  .then((code) => {
    process.exitCode = code;
  })
  .catch((err) => {
    if (err instanceof CliError) {
      process.stderr.write(`error: ${err.message}\n`);
      process.exitCode = err.exitCode;
    } else {
      const msg = err instanceof Error ? err.message : String(err);
      process.stderr.write(`fatal: ${msg}\n`);
      process.exitCode = 4;
    }
  });
