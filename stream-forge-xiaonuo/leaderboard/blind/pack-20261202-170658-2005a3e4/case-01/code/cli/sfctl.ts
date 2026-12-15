#!/usr/bin/env node
/**
 * 模块四：StreamForge 配套运维与诊断命令行工具（Node 24 原生 TypeScript，零外部依赖）。
 * 支持子命令：status / dlq replay / verify / diagnose。
 */
import * as fs from "node:fs";
import type { Writable } from "node:stream";

class CliError extends Error {
  exitCode: number;
  constructor(message: string, exitCode: number) {
    super(message);
    this.exitCode = exitCode;
  }
}

interface ParsedFlags {
  values: Map<string, string>;
  booleans: Set<string>;
}

function parseFlags(argv: string[], boolFlags: Set<string>, valueFlags: Set<string>): ParsedFlags {
  const values = new Map<string, string>();
  const booleans = new Set<string>();

  for (let i = 0; i < argv.length; i++) {
    const token = argv[i];
    if (!token.startsWith("--")) {
      throw new CliError(`Unexpected positional argument: ${token}`, 2);
    }
    const eqIdx = token.indexOf("=");
    let flagName: string;
    let inlineVal: string | undefined;
    if (eqIdx !== -1) {
      flagName = token.slice(0, eqIdx);
      inlineVal = token.slice(eqIdx + 1);
    } else {
      flagName = token;
    }

    if (boolFlags.has(flagName)) {
      if (inlineVal !== undefined) {
        if (inlineVal === "true" || inlineVal === "1") {
          booleans.add(flagName);
        } else if (inlineVal === "false" || inlineVal === "0") {
          booleans.delete(flagName);
        } else {
          throw new CliError(`Invalid boolean value for ${flagName}: ${inlineVal}`, 2);
        }
      } else {
        booleans.add(flagName);
      }
      continue;
    }

    if (valueFlags.has(flagName)) {
      let val: string;
      if (inlineVal !== undefined) {
        val = inlineVal;
      } else {
        if (i + 1 >= argv.length) {
          throw new CliError(`Missing value for flag ${flagName}`, 2);
        }
        val = argv[++i];
      }
      values.set(flagName, val);
      continue;
    }

    throw new CliError(`Unknown option: ${flagName}`, 2);
  }

  return { values, booleans };
}

function requireFlag(flags: ParsedFlags, name: string): string {
  const v = flags.values.get(name);
  if (!v || !v.trim()) {
    throw new CliError(`Missing required option: ${name}`, 2);
  }
  return v.trim();
}

function stripTrailingSlash(url: string): string {
  return url.replace(/\/+$/, "");
}

async function fetchJson(
  url: string,
  options?: RequestInit & { timeoutMs?: number }
): Promise<any> {
  const timeoutMs = options?.timeoutMs ?? 15000;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(url, {
      ...options,
      signal: controller.signal,
    });
    const text = await resp.text();
    if (!resp.ok) {
      throw new CliError(`HTTP ${resp.status} from ${url}: ${text.slice(0, 300)}`, 4);
    }
    if (!text.trim()) {
      return {};
    }
    try {
      return JSON.parse(text);
    } catch {
      throw new CliError(`Invalid JSON response from ${url}`, 4);
    }
  } catch (err) {
    if (err instanceof CliError) {
      throw err;
    }
    throw new CliError(`Network error calling ${url}: ${(err as Error).message}`, 4);
  } finally {
    clearTimeout(timer);
  }
}

async function listAllObjects(
  osUrl: string,
  bucket: string,
  prefix: string
): Promise<Array<{ key: string; size: number; etag?: string }>> {
  const base = stripTrailingSlash(osUrl);
  const all: Array<{ key: string; size: number; etag?: string }> = [];
  const limit = 200;
  let offset = 0;

  while (true) {
    const url = `${base}/buckets/${encodeURIComponent(bucket)}/objects?prefix=${encodeURIComponent(prefix)}&limit=${limit}&offset=${offset}`;
    const data = await fetchJson(url);
    const items = Array.isArray(data.objects) ? data.objects : [];
    for (const obj of items) {
      if (obj && typeof obj.key === "string") {
        all.push({ key: obj.key, size: Number(obj.size ?? 0), etag: obj.etag });
      }
    }
    const total = typeof data.total === "number" ? data.total : all.length;
    offset += items.length;
    if (items.length === 0 || offset >= total) {
      break;
    }
  }
  return all;
}

function encodeObjectKeyPath(key: string): string {
  return key
    .split("/")
    .map((seg) => encodeURIComponent(seg))
    .join("/");
}

async function* streamObjectLines(
  osUrl: string,
  bucket: string,
  key: string
): AsyncGenerator<string, void, void> {
  const base = stripTrailingSlash(osUrl);
  const url = `${base}/buckets/${encodeURIComponent(bucket)}/objects/${encodeObjectKeyPath(key)}`;
  let resp: Response;
  try {
    resp = await fetch(url);
  } catch (err) {
    throw new CliError(`Network error fetching object ${key}: ${(err as Error).message}`, 4);
  }
  if (!resp.ok) {
    throw new CliError(`HTTP ${resp.status} fetching object ${key}`, 4);
  }
  if (!resp.body) {
    return;
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let pending = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) {
        break;
      }
      pending += decoder.decode(value, { stream: true });
      let nl = pending.indexOf("\n");
      while (nl !== -1) {
        const line = pending.slice(0, nl).replace(/\r$/, "");
        pending = pending.slice(nl + 1);
        if (line.trim()) {
          yield line;
        }
        nl = pending.indexOf("\n");
      }
    }
    pending += decoder.decode();
    if (pending.trim()) {
      yield pending.replace(/\r$/, "");
    }
  } finally {
    try {
      await reader.cancel();
    } catch {
      // ignore cancel errors
    }
  }
}

async function writeLine(stream: Writable, line: string): Promise<void> {
  if (!stream.write(line + "\n")) {
    await new Promise<void>((resolve, reject) => {
      stream.once("drain", resolve);
      stream.once("error", reject);
    });
  }
}

// ---------------------- Subcommand: status ----------------------

function getTenantFlag(flags: ParsedFlags): string {
  const t = flags.values.get("--tenant");
  if (t === undefined) {
    return "default";
  }
  const trimmed = t.trim();
  if (!trimmed || !/^[A-Za-z0-9._-]{1,64}$/.test(trimmed)) {
    throw new CliError(`Invalid --tenant value: ${t}`, 2);
  }
  return trimmed;
}

async function cmdStatus(argv: string[]): Promise<number> {
  const flags = parseFlags(argv, new Set(), new Set(["--hub", "--format", "--tenant"]));
  const hub = stripTrailingSlash(requireFlag(flags, "--hub"));
  const fmt = flags.values.get("--format") ?? "text";
  const tenant = getTenantFlag(flags);
  if (fmt !== "json" && fmt !== "text") {
    throw new CliError(`Invalid --format: ${fmt} (expected json|text)`, 2);
  }

  const headers = { "X-Tenant-ID": tenant };
  const [health, metrics] = await Promise.all([
    fetchJson(`${hub}/health`, { headers }),
    fetchJson(`${hub}/api/v1/metrics`, { headers }),
  ]);

  const comps = (health.components && typeof health.components === "object") ? health.components : {};
  const allComponentsOk =
    health.status === "ok" &&
    Object.values(comps).every((v) => v === "ok");

  if (fmt === "json") {
    process.stdout.write(JSON.stringify({ health, metrics }, null, 2) + "\n");
  } else {
    const lines = [
      `Hub Status : ${health.status ?? "unknown"}`,
      `Components : broker=${comps.broker ?? "?"} cache=${comps.cache ?? "?"} objectstore=${comps.objectstore ?? "?"}`,
      `Queue      : ${metrics.queue_depth ?? 0}/${metrics.queue_capacity ?? 0} (active=${metrics.active_jobs ?? 0}, completed=${metrics.completed_jobs ?? 0}, failed=${metrics.failed_jobs ?? 0})`,
      `Degraded   : ${Boolean(metrics.degraded_mode)}`,
    ];
    process.stdout.write(lines.join("\n") + "\n");
  }

  return allComponentsOk ? 0 : 3;
}

// ---------------------- Subcommand: dlq replay ----------------------

async function cmdDlqReplay(argv: string[]): Promise<number> {
  const flags = parseFlags(
    argv,
    new Set(["--dry-run"]),
    new Set(["--hub", "--job", "--tenant", "--error-code", "--stage", "--fix", "--format"])
  );
  const hub = stripTrailingSlash(requireFlag(flags, "--hub"));
  const jobId = requireFlag(flags, "--job");
  const tenant = getTenantFlag(flags);
  const fmt = flags.values.get("--format") ?? "json";
  if (fmt !== "json" && fmt !== "text") {
    throw new CliError(`Invalid --format: ${fmt} (expected json|text)`, 2);
  }

  const payload: Record<string, any> = {
    dry_run: flags.booleans.has("--dry-run"),
  };
  const errCode = flags.values.get("--error-code");
  if (errCode) payload.error_code = errCode;
  const stage = flags.values.get("--stage");
  if (stage) payload.stage = stage;

  const fixRaw = flags.values.get("--fix");
  if (fixRaw !== undefined) {
    let parsed: any;
    try {
      parsed = JSON.parse(fixRaw);
    } catch {
      throw new CliError("--fix must be a valid JSON object", 2);
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new CliError("--fix must be a JSON object", 2);
    }
    payload.override_fixes = parsed;
  }

  const result = await fetchJson(`${hub}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq/replay`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Tenant-ID": tenant },
    body: JSON.stringify(payload),
  });

  if (fmt === "json") {
    process.stdout.write(JSON.stringify(result, null, 2) + "\n");
  } else {
    process.stdout.write(
      `DLQ Replay (${jobId}): matched=${result.matched} replayed=${result.replayed} resolved=${result.resolved} still_failed=${result.still_failed} skipped=${result.skipped_already_replayed} dry_run=${result.dry_run}\n`
    );
  }
  return 0;
}

// ---------------------- Subcommand: verify ----------------------

interface VerifyResult {
  consistent: boolean;
  job_id: string;
  objects_scanned: number;
  records_scanned: number;
  unique_event_ids: number;
  duplicate_in_sink: number;
  conservation_ok: boolean;
  aggregate_ok: boolean;
  issues: string[];
}

async function runVerify(opts: {
  hub: string;
  objectstore: string;
  jobId: string;
  tenant: string;
  bucket: string;
  sample: number | null;
  full: boolean;
}): Promise<VerifyResult> {
  const { hub, objectstore, jobId, tenant, bucket, sample, full } = opts;
  const hubHeaders = { "X-Tenant-ID": tenant };
  const [job, summary] = await Promise.all([
    fetchJson(`${hub}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: hubHeaders }),
    fetchJson(`${hub}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, { headers: hubHeaders }),
  ]);

  const issues: string[] = [];

  const totalRec = Number(job.total_records ?? 0);
  const validRec = Number(job.valid_records ?? 0);
  const dupRec = Number(job.duplicate_records ?? 0);
  const dlqRec = Number(job.dlq_records ?? 0);
  const conservationOk =
    totalRec === validRec + dupRec + dlqRec &&
    Boolean(summary?.conservation?.balanced);
  if (!conservationOk) {
    issues.push(
      `conservation mismatch: total=${totalRec} != valid(${validRec}) + dup(${dupRec}) + dlq(${dlqRec})`
    );
  }

  const prefix = `jobs/${jobId}/clean/`;
  const objects = await listAllObjects(objectstore, bucket, prefix);
  objects.sort((a, b) => a.key.localeCompare(b.key));

  const useSample = !full && sample !== null;
  const maxRecords = useSample ? sample : Infinity;

  const seenIds = new Set<string>();
  const aggMap = new Map<string, { count: number; sum: number }>();
  let objectsScanned = 0;
  let recordsScanned = 0;
  let duplicateInSink = 0;
  let malformedLines = 0;

  for (const obj of objects) {
    if (recordsScanned >= maxRecords) {
      break;
    }
    objectsScanned += 1;
    for await (const line of streamObjectLines(objectstore, bucket, obj.key)) {
      if (recordsScanned >= maxRecords) {
        break;
      }
      recordsScanned += 1;
      let rec: any;
      try {
        rec = JSON.parse(line);
      } catch {
        malformedLines += 1;
        issues.push(`malformed JSON line in ${obj.key}`);
        continue;
      }
      const eid = typeof rec?.event_id === "string" ? rec.event_id : "";
      if (!eid) {
        malformedLines += 1;
        issues.push(`missing event_id in ${obj.key}`);
        continue;
      }
      if (seenIds.has(eid)) {
        duplicateInSink += 1;
      } else {
        seenIds.add(eid);
        if (full) {
          const aggKey = `${rec.device_id}::${rec.metric}`;
          const val = Number(rec.value);
          const cur = aggMap.get(aggKey);
          if (cur) {
            cur.count += 1;
            cur.sum += val;
          } else {
            aggMap.set(aggKey, { count: 1, sum: val });
          }
        }
      }
    }
  }

  if (duplicateInSink > 0) {
    issues.push(`found ${duplicateInSink} duplicate event_id(s) in sink objects`);
  }
  if (malformedLines > 0) {
    issues.push(`found ${malformedLines} malformed record(s) in sink objects`);
  }

  if (!useSample) {
    if (seenIds.size !== validRec) {
      issues.push(
        `sink unique_event_ids (${seenIds.size}) != job valid_records (${validRec})`
      );
    }
  }

  let aggregateOk = true;
  if (full) {
    const expectedAggs: Record<string, any> = summary?.aggregates ?? {};
    const expectedKeys = new Set(Object.keys(expectedAggs));
    const actualKeys = new Set(aggMap.keys());

    for (const k of expectedKeys) {
      if (!actualKeys.has(k)) {
        aggregateOk = false;
        issues.push(`missing aggregate key in sink: ${k}`);
        continue;
      }
      const exp = expectedAggs[k];
      const act = aggMap.get(k)!;
      if (Number(exp.count) !== act.count) {
        aggregateOk = false;
        issues.push(`aggregate count mismatch for ${k}: summary=${exp.count}, sink=${act.count}`);
      }
      if (Math.abs(Number(exp.sum) - act.sum) > 1e-3) {
        aggregateOk = false;
        issues.push(`aggregate sum mismatch for ${k}: summary=${exp.sum}, sink=${act.sum.toFixed(4)}`);
      }
    }
    for (const k of actualKeys) {
      if (!expectedKeys.has(k)) {
        aggregateOk = false;
        issues.push(`unexpected aggregate key in sink: ${k}`);
      }
    }
  }

  const consistent =
    conservationOk &&
    aggregateOk &&
    duplicateInSink === 0 &&
    malformedLines === 0 &&
    (useSample || seenIds.size === validRec);

  return {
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
}

async function cmdVerify(argv: string[]): Promise<number> {
  const flags = parseFlags(
    argv,
    new Set(["--full"]),
    new Set(["--hub", "--objectstore", "--job", "--tenant", "--bucket", "--sample", "--format"])
  );
  const hub = stripTrailingSlash(requireFlag(flags, "--hub"));
  const objectstore = stripTrailingSlash(requireFlag(flags, "--objectstore"));
  const jobId = requireFlag(flags, "--job");
  const tenant = getTenantFlag(flags);
  const bucket = flags.values.get("--bucket") ?? "streamforge";
  const fmt = flags.values.get("--format") ?? "json";
  if (fmt !== "json" && fmt !== "text") {
    throw new CliError(`Invalid --format: ${fmt} (expected json|text)`, 2);
  }

  let sample: number | null = null;
  const sampleRaw = flags.values.get("--sample");
  if (sampleRaw !== undefined) {
    const n = Number(sampleRaw);
    if (!Number.isInteger(n) || n <= 0) {
      throw new CliError(`Invalid --sample value: ${sampleRaw} (must be positive integer)`, 2);
    }
    sample = n;
  }

  const full = flags.booleans.has("--full");
  const result = await runVerify({ hub, objectstore, jobId, tenant, bucket, sample, full });

  if (fmt === "json") {
    process.stdout.write(JSON.stringify(result, null, 2) + "\n");
  } else {
    process.stdout.write(
      `Verify (${jobId}): consistent=${result.consistent} scanned_objects=${result.objects_scanned} scanned_records=${result.records_scanned} unique=${result.unique_event_ids} dups=${result.duplicate_in_sink}\n`
    );
    for (const iss of result.issues) {
      process.stdout.write(`  - ${iss}\n`);
    }
  }
  return result.consistent ? 0 : 5;
}

// ---------------------- Subcommand: diagnose ----------------------

async function cmdDiagnose(argv: string[]): Promise<number> {
  const flags = parseFlags(
    argv,
    new Set(),
    new Set(["--hub", "--objectstore", "--job", "--tenant", "--bucket", "--out", "--format"])
  );
  const hub = stripTrailingSlash(requireFlag(flags, "--hub"));
  const objectstore = stripTrailingSlash(requireFlag(flags, "--objectstore"));
  const jobId = requireFlag(flags, "--job");
  const tenant = getTenantFlag(flags);
  const bucket = flags.values.get("--bucket") ?? "streamforge";
  const outTarget = requireFlag(flags, "--out");
  const fmt = flags.values.get("--format") ?? "ndjson";
  if (fmt !== "ndjson") {
    throw new CliError(`Invalid --format for diagnose: ${fmt} (expected ndjson)`, 2);
  }

  const startMs = Date.now();
  const hubHeaders = { "X-Tenant-ID": tenant };
  const [health, job, summary] = await Promise.all([
    fetchJson(`${hub}/health`, { headers: hubHeaders }),
    fetchJson(`${hub}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: hubHeaders }),
    fetchJson(`${hub}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, { headers: hubHeaders }),
  ]);

  const isStdout = outTarget === "-";
  const outStream: Writable = isStdout
    ? process.stdout
    : fs.createWriteStream(outTarget, { encoding: "utf-8" });

  let totalLines = 0;
  let dlqEmitted = 0;

  try {
    // 1. header
    await writeLine(
      outStream,
      JSON.stringify({
        type: "header",
        job_id: jobId,
        generated_at: new Date().toISOString(),
        job_status: job.status ?? "unknown",
        hub_status: health.status ?? "unknown",
      })
    );
    totalLines += 1;

    // 2. device_summary
    const aggs: Record<string, any> = summary?.aggregates ?? {};
    for (const key of Object.keys(aggs).sort()) {
      const a = aggs[key];
      await writeLine(
        outStream,
        JSON.stringify({
          type: "device_summary",
          device_id: a.device_id,
          metric: a.metric,
          count: a.count,
          min: a.min,
          max: a.max,
          avg: a.avg,
        })
      );
      totalLines += 1;
    }

    // 3. dlq_record (分页流式拉取，不一次性全量缓冲)
    const pageSize = 200;
    let dlqOffset = 0;
    while (true) {
      const page = await fetchJson(
        `${hub}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq?limit=${pageSize}&offset=${dlqOffset}`,
        { headers: hubHeaders }
      );
      const items = Array.isArray(page.items) ? page.items : [];
      for (const item of items) {
        await writeLine(
          outStream,
          JSON.stringify({
            type: "dlq_record",
            dlq_id: item.dlq_id,
            stage: item.stage,
            error_code: item.error_code,
            source_file: item.source_file,
            source_offset: item.source_offset,
          })
        );
        totalLines += 1;
        dlqEmitted += 1;
      }
      const total = typeof page.total === "number" ? page.total : dlqEmitted;
      dlqOffset += items.length;
      if (items.length === 0 || dlqOffset >= total) {
        break;
      }
    }

    // 4. 流式核验落盘对象并输出 anomaly
    const anomalies: Array<{ code: string; message: string }> = [];
    const totalRec = Number(job.total_records ?? 0);
    const validRec = Number(job.valid_records ?? 0);
    const dupRec = Number(job.duplicate_records ?? 0);
    const dlqRec = Number(job.dlq_records ?? 0);
    const conservationOk = totalRec === validRec + dupRec + dlqRec;
    if (!conservationOk) {
      anomalies.push({
        code: "CONSERVATION_MISMATCH",
        message: `total_records(${totalRec}) != valid(${validRec}) + dup(${dupRec}) + dlq(${dlqRec})`,
      });
    }
    if (Number(job.corrupt_frames ?? 0) > 0) {
      anomalies.push({
        code: "CORRUPT_FRAMES_DETECTED",
        message: `detected ${job.corrupt_frames} corrupt binary frame(s)`,
      });
    }

    const prefix = `jobs/${jobId}/clean/`;
    const objects = await listAllObjects(objectstore, bucket, prefix);
    const seenIds = new Set<string>();
    let dupInSink = 0;
    let malformed = 0;
    for (const obj of objects) {
      for await (const line of streamObjectLines(objectstore, bucket, obj.key)) {
        try {
          const rec = JSON.parse(line);
          const eid = typeof rec?.event_id === "string" ? rec.event_id : "";
          if (!eid) {
            malformed += 1;
          } else if (seenIds.has(eid)) {
            dupInSink += 1;
          } else {
            seenIds.add(eid);
          }
        } catch {
          malformed += 1;
        }
      }
    }

    if (dupInSink > 0) {
      anomalies.push({
        code: "SINK_DUPLICATE_EVENT_ID",
        message: `detected ${dupInSink} duplicate event_id(s) in objectstore`,
      });
    }
    if (malformed > 0) {
      anomalies.push({
        code: "SINK_MALFORMED_LINE",
        message: `detected ${malformed} malformed line(s) in objectstore`,
      });
    }
    if (seenIds.size !== validRec) {
      anomalies.push({
        code: "SINK_COUNT_MISMATCH",
        message: `sink unique count (${seenIds.size}) != job valid_records (${validRec})`,
      });
    }

    for (const anom of anomalies) {
      await writeLine(
        outStream,
        JSON.stringify({
          type: "anomaly",
          code: anom.code,
          message: anom.message,
        })
      );
      totalLines += 1;
    }

    const consistent =
      conservationOk && dupInSink === 0 && malformed === 0 && seenIds.size === validRec;

    // 5. footer（total_lines 含 header 和 footer）
    totalLines += 1;
    await writeLine(
      outStream,
      JSON.stringify({
        type: "footer",
        total_lines: totalLines,
        dlq_emitted: dlqEmitted,
        consistent,
        duration_ms: Date.now() - startMs,
      })
    );
  } finally {
    if (!isStdout) {
      await new Promise<void>((resolve, reject) => {
        outStream.end(() => resolve());
        outStream.once("error", reject);
      });
    }
  }

  return 0;
}

// ---------------------- Main ----------------------

async function main(): Promise<void> {
  const args = process.argv.slice(2);
  if (args.length === 0) {
    throw new CliError("Usage: sfctl <status|dlq replay|verify|diagnose> [options]", 2);
  }

  const cmd = args[0];
  let code: number;
  if (cmd === "status") {
    code = await cmdStatus(args.slice(1));
  } else if (cmd === "dlq" && args[1] === "replay") {
    code = await cmdDlqReplay(args.slice(2));
  } else if (cmd === "verify") {
    code = await cmdVerify(args.slice(1));
  } else if (cmd === "diagnose") {
    code = await cmdDiagnose(args.slice(1));
  } else {
    throw new CliError(`Unknown command: ${args.slice(0, 2).join(" ")}`, 2);
  }
  process.exitCode = code;
}

main().catch((err: unknown) => {
  if (err instanceof CliError) {
    process.stderr.write(`Error: ${err.message}\n`);
    process.exitCode = err.exitCode;
  } else {
    process.stderr.write(`Error: ${(err as Error)?.message ?? String(err)}\n`);
    process.exitCode = 4;
  }
});
