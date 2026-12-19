#!/usr/bin/env node
/**
 * 模块四：StreamForge 配套运维与诊断命令行工具（Node 24 原生 TypeScript，零外部依赖）。
 */
import * as fs from "node:fs";
import * as readline from "node:readline";
import { Readable } from "node:stream";

class CliError extends Error {
  code: number;
  constructor(code: number, message: string) {
    super(message);
    this.code = code;
  }
}

interface ParsedFlags {
  flags: Map<string, string | boolean>;
  positionals: string[];
}

function parseFlags(argv: string[], boolFlags: Set<string>): ParsedFlags {
  const flags = new Map<string, string | boolean>();
  const positionals: string[] = [];
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg.startsWith("--")) {
      const eq = arg.indexOf("=");
      if (eq !== -1) {
        const k = arg.slice(2, eq);
        const v = arg.slice(eq + 1);
        flags.set(k, v);
      } else {
        const k = arg.slice(2);
        if (boolFlags.has(k)) {
          flags.set(k, true);
        } else {
          if (i + 1 >= argv.length) {
            throw new CliError(2, `Missing value for option --${k}`);
          }
          flags.set(k, argv[++i]);
        }
      }
    } else {
      positionals.push(arg);
    }
  }
  return { flags, positionals };
}

function requireStr(flags: Map<string, string | boolean>, name: string): string {
  const v = flags.get(name);
  if (typeof v !== "string" || !v.trim()) {
    throw new CliError(2, `Missing required option --${name}`);
  }
  return v.trim();
}

function optionalStr(flags: Map<string, string | boolean>, name: string, fallback = ""): string {
  const v = flags.get(name);
  if (v === undefined) return fallback;
  if (typeof v !== "string") {
    throw new CliError(2, `Option --${name} expects a string value`);
  }
  return v;
}

function optionalBool(flags: Map<string, string | boolean>, name: string): boolean {
  const v = flags.get(name);
  if (v === undefined) return false;
  if (typeof v === "boolean") return v;
  return v === "true" || v === "1";
}

async function fetchJson(url: string, init?: RequestInit): Promise<any> {
  let resp: Response;
  try {
    resp = await fetch(url, {
      ...init,
      signal: AbortSignal.timeout(15_000),
    });
  } catch (err: any) {
    throw new CliError(4, `Network error requesting ${url}: ${err?.message ?? String(err)}`);
  }
  if (!resp.ok) {
    let detail = "";
    try {
      detail = await resp.text();
    } catch {
      // ignore
    }
    throw new CliError(4, `HTTP ${resp.status} from ${url}: ${detail.slice(0, 200)}`);
  }
  try {
    return await resp.json();
  } catch (err: any) {
    throw new CliError(4, `Invalid JSON response from ${url}: ${err?.message ?? String(err)}`);
  }
}

async function listCleanObjects(osUrl: string, bucket: string, jobId: string): Promise<Array<{ key: string; size: number }>> {
  const base = osUrl.replace(/\/+$/, "");
  const prefix = `jobs/${jobId}/clean/`;
  const all: Array<{ key: string; size: number }> = [];
  let offset = 0;
  const limit = 200;
  while (true) {
    const url = `${base}/buckets/${encodeURIComponent(bucket)}/objects?prefix=${encodeURIComponent(prefix)}&limit=${limit}&offset=${offset}`;
    const data = await fetchJson(url);
    const items: Array<{ key: string; size: number }> = Array.isArray(data?.objects) ? data.objects : [];
    for (const it of items) {
      all.push({ key: String(it.key), size: Number(it.size ?? 0) });
    }
    if (items.length < limit || all.length >= Number(data?.total ?? 0)) {
      break;
    }
    offset += items.length;
  }
  return all;
}

async function streamObjectLines(
  osUrl: string,
  bucket: string,
  key: string,
  onLine: (line: string) => boolean | void,
): Promise<void> {
  const base = osUrl.replace(/\/+$/, "");
  const encodedKey = key.split("/").map(encodeURIComponent).join("/");
  const url = `${base}/buckets/${encodeURIComponent(bucket)}/objects/${encodedKey}`;
  const controller = new AbortController();
  let resp: Response;
  try {
    resp = await fetch(url, { signal: controller.signal });
  } catch (err: any) {
    throw new CliError(4, `Network error fetching object ${key}: ${err?.message ?? String(err)}`);
  }
  if (!resp.ok || !resp.body) {
    throw new CliError(4, `HTTP ${resp.status} fetching object ${key}`);
  }
  const nodeStream = Readable.fromWeb(resp.body as any);
  const rl = readline.createInterface({ input: nodeStream, crlfDelay: Infinity });
  try {
    for await (const line of rl) {
      const trimmed = line.trim();
      if (!trimmed) continue;
      const keepGoing = onLine(trimmed);
      if (keepGoing === false) {
        controller.abort();
        rl.close();
        nodeStream.destroy();
        break;
      }
    }
  } catch (err: any) {
    if (!controller.signal.aborted) {
      throw new CliError(4, `Stream error reading object ${key}: ${err?.message ?? String(err)}`);
    }
  } finally {
    rl.close();
  }
}

function tenantHeaders(tenant: string): Record<string, string> {
  return { "X-Tenant-ID": tenant };
}

async function cmdStatus(argv: string[]): Promise<number> {
  const { flags } = parseFlags(argv, new Set());
  const hub = requireStr(flags, "hub").replace(/\/+$/, "");
  const tenant = optionalStr(flags, "tenant", "default");
  const format = optionalStr(flags, "format", "json");
  if (format !== "json" && format !== "text") {
    throw new CliError(2, `Invalid --format: ${format}`);
  }
  const hdrs = tenantHeaders(tenant);
  const [health, metrics] = await Promise.all([
    fetchJson(`${hub}/health`, { headers: hdrs }),
    fetchJson(`${hub}/api/v1/metrics`, { headers: hdrs }),
  ]);

  if (format === "json") {
    process.stdout.write(JSON.stringify({ health, metrics }, null, 2) + "\n");
  } else {
    const comps = health?.components ?? {};
    process.stdout.write(
      `Hub Status: ${health?.status ?? "unknown"} | uptime=${health?.uptime_sec ?? 0}s\n` +
        `Components: broker=${comps.broker ?? "?"} cache=${comps.cache ?? "?"} objectstore=${comps.objectstore ?? "?"}\n` +
        `Jobs: active=${metrics?.active_jobs ?? 0} completed=${metrics?.completed_jobs ?? 0} failed=${metrics?.failed_jobs ?? 0} queue=${metrics?.queue_depth ?? 0}/${metrics?.queue_capacity ?? 0}\n`,
    );
  }

  const comps = health?.components ?? {};
  const allOk =
    health?.status === "ok" &&
    comps.broker === "ok" &&
    comps.cache === "ok" &&
    comps.objectstore === "ok";
  return allOk ? 0 : 3;
}

async function cmdDlqReplay(argv: string[]): Promise<number> {
  const { flags } = parseFlags(argv, new Set(["dry-run"]));
  const hub = requireStr(flags, "hub").replace(/\/+$/, "");
  const jobId = requireStr(flags, "job");
  const tenant = optionalStr(flags, "tenant", "default");
  const errorCode = optionalStr(flags, "error-code", "");
  const stage = optionalStr(flags, "stage", "");
  const dryRun = optionalBool(flags, "dry-run");
  const fixRaw = optionalStr(flags, "fix", "");
  const format = optionalStr(flags, "format", "json");
  if (format !== "json" && format !== "text") {
    throw new CliError(2, `Invalid --format: ${format}`);
  }

  let overrideFixes: Record<string, unknown> | undefined;
  if (fixRaw) {
    try {
      const parsed = JSON.parse(fixRaw);
      if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
        throw new Error("not an object");
      }
      overrideFixes = parsed;
    } catch {
      throw new CliError(2, `Invalid JSON object for --fix: ${fixRaw}`);
    }
  }

  const body: Record<string, unknown> = { dry_run: dryRun };
  if (errorCode) body.error_code = errorCode;
  if (stage) body.stage = stage;
  if (overrideFixes) body.override_fixes = overrideFixes;

  const res = await fetchJson(`${hub}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq/replay`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...tenantHeaders(tenant) },
    body: JSON.stringify(body),
  });

  if (format === "json") {
    process.stdout.write(JSON.stringify(res, null, 2) + "\n");
  } else {
    process.stdout.write(
      `DLQ Replay job=${jobId} matched=${res.matched} replayed=${res.replayed} resolved=${res.resolved} still_failed=${res.still_failed} skipped=${res.skipped_already_replayed} dry_run=${res.dry_run}\n`,
    );
  }
  return 0;
}

async function cmdVerify(argv: string[]): Promise<number> {
  const { flags } = parseFlags(argv, new Set(["full"]));
  const hub = requireStr(flags, "hub").replace(/\/+$/, "");
  const osUrl = requireStr(flags, "objectstore").replace(/\/+$/, "");
  const jobId = requireStr(flags, "job");
  const tenant = optionalStr(flags, "tenant", "default");
  const bucket = optionalStr(flags, "bucket", "streamforge");
  const full = optionalBool(flags, "full");
  const sampleRaw = optionalStr(flags, "sample", "");
  const format = optionalStr(flags, "format", "json");
  if (format !== "json" && format !== "text") {
    throw new CliError(2, `Invalid --format: ${format}`);
  }

  let sampleLimit: number | null = null;
  if (sampleRaw && !full) {
    const n = Number(sampleRaw);
    if (!Number.isInteger(n) || n <= 0) {
      throw new CliError(2, `Invalid --sample value: ${sampleRaw}`);
    }
    sampleLimit = n;
  }

  const hdrs = tenantHeaders(tenant);
  const [job, summary, objects] = await Promise.all([
    fetchJson(`${hub}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: hdrs }),
    fetchJson(`${hub}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, { headers: hdrs }),
    listCleanObjects(osUrl, bucket, jobId),
  ]);

  const issues: string[] = [];
  const totalRec = Number(job.total_records ?? 0);
  const validRec = Number(job.valid_records ?? 0);
  const dupRec = Number(job.duplicate_records ?? 0);
  const dlqRec = Number(job.dlq_records ?? 0);
  const conservationOk = totalRec === validRec + dupRec + dlqRec && summary?.conservation?.balanced === true;
  if (!conservationOk) {
    issues.push(`conservation mismatch: total=${totalRec} != valid(${validRec})+dup(${dupRec})+dlq(${dlqRec})`);
  }

  const seenEventIds = new Set<string>();
  const aggCalc = new Map<string, { count: number; sum: number }>();
  let objectsScanned = 0;
  let recordsScanned = 0;
  let duplicateInSink = 0;
  let corruptLines = 0;

  for (const obj of objects) {
    if (sampleLimit !== null && recordsScanned >= sampleLimit) {
      break;
    }
    objectsScanned += 1;
    await streamObjectLines(osUrl, bucket, obj.key, (line) => {
      if (sampleLimit !== null && recordsScanned >= sampleLimit) {
        return false;
      }
      recordsScanned += 1;
      let rec: any;
      try {
        rec = JSON.parse(line);
      } catch {
        corruptLines += 1;
        return true;
      }
      const eid = typeof rec?.event_id === "string" ? rec.event_id : "";
      if (!eid) {
        corruptLines += 1;
        return true;
      }
      if (seenEventIds.has(eid)) {
        duplicateInSink += 1;
      } else {
        seenEventIds.add(eid);
      }
      if (full) {
        const key = `${rec.device_id}::${rec.metric}`;
        const cur = aggCalc.get(key) ?? { count: 0, sum: 0 };
        cur.count += 1;
        cur.sum += Number(rec.value ?? 0);
        aggCalc.set(key, cur);
      }
      if (sampleLimit !== null && recordsScanned >= sampleLimit) {
        return false;
      }
      return true;
    });
  }

  if (corruptLines > 0) {
    issues.push(`corrupt NDJSON lines in sink: ${corruptLines}`);
  }
  if (duplicateInSink > 0) {
    issues.push(`duplicate event_id in sink: ${duplicateInSink}`);
  }
  if (sampleLimit === null && seenEventIds.size !== validRec) {
    issues.push(`unique event_ids in sink (${seenEventIds.size}) != valid_records (${validRec})`);
  }

  let aggregateOk = true;
  if (full) {
    const expectedAggs: Record<string, any> = summary?.aggregates ?? {};
    const expectedKeys = new Set(Object.keys(expectedAggs));
    if (expectedKeys.size !== aggCalc.size) {
      aggregateOk = false;
      issues.push(`aggregate key count mismatch: sink=${aggCalc.size} vs summary=${expectedKeys.size}`);
    }
    for (const [k, exp] of Object.entries(expectedAggs)) {
      const got = aggCalc.get(k);
      if (!got) {
        aggregateOk = false;
        issues.push(`missing aggregate key in sink: ${k}`);
        continue;
      }
      if (got.count !== Number(exp.count)) {
        aggregateOk = false;
        issues.push(`aggregate count mismatch for ${k}: sink=${got.count} vs summary=${exp.count}`);
      }
      if (Math.abs(got.sum - Number(exp.sum)) > 1e-3) {
        aggregateOk = false;
        issues.push(`aggregate sum mismatch for ${k}: sink=${got.sum} vs summary=${exp.sum}`);
      }
    }
  }

  const consistent = conservationOk && aggregateOk && duplicateInSink === 0 && corruptLines === 0 && issues.length === 0;
  const result = {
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
    process.stdout.write(JSON.stringify(result, null, 2) + "\n");
  } else {
    process.stdout.write(
      `Verify job=${jobId} consistent=${consistent} objects=${objectsScanned} records=${recordsScanned} unique=${seenEventIds.size} dup_in_sink=${duplicateInSink}\n`,
    );
    for (const iss of issues) {
      process.stdout.write(`  - ${iss}\n`);
    }
  }
  return consistent ? 0 : 5;
}

async function cmdDiagnose(argv: string[]): Promise<number> {
  const { flags } = parseFlags(argv, new Set());
  const hub = requireStr(flags, "hub").replace(/\/+$/, "");
  const osUrl = requireStr(flags, "objectstore").replace(/\/+$/, "");
  const jobId = requireStr(flags, "job");
  const tenant = optionalStr(flags, "tenant", "default");
  const bucket = optionalStr(flags, "bucket", "streamforge");
  const outPath = requireStr(flags, "out");
  const format = optionalStr(flags, "format", "ndjson");
  if (format !== "ndjson") {
    throw new CliError(2, `Unsupported --format for diagnose: ${format}`);
  }

  const t0 = Date.now();
  const hdrs = tenantHeaders(tenant);
  const [health, job, summary, objects] = await Promise.all([
    fetchJson(`${hub}/health`, { headers: hdrs }),
    fetchJson(`${hub}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: hdrs }),
    fetchJson(`${hub}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, { headers: hdrs }),
    listCleanObjects(osUrl, bucket, jobId),
  ]);

  const writer: NodeJS.WritableStream = outPath === "-" ? process.stdout : fs.createWriteStream(outPath, { encoding: "utf-8" });
  let totalLines = 0;

  const emit = async (obj: Record<string, unknown>): Promise<void> => {
    totalLines += 1;
    const line = JSON.stringify(obj) + "\n";
    if (!writer.write(line)) {
      await new Promise<void>((resolve) => writer.once("drain", resolve));
    }
  };

  try {
    // 1. header
    await emit({
      type: "header",
      job_id: jobId,
      generated_at: new Date().toISOString(),
      job_status: job.status ?? "unknown",
      hub_status: health.status ?? "unknown",
    });

    // 2. device_summary
    const aggs: Record<string, any> = summary?.aggregates ?? {};
    for (const a of Object.values(aggs)) {
      await emit({
        type: "device_summary",
        device_id: a.device_id,
        metric: a.metric,
        count: a.count,
        min: a.min,
        max: a.max,
        avg: a.avg,
      });
    }

    // 3. paginated streaming dlq_record
    let dlqEmitted = 0;
    let offset = 0;
    const pageLimit = 200;
    while (true) {
      const page = await fetchJson(
        `${hub}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq?limit=${pageLimit}&offset=${offset}`,
        { headers: hdrs },
      );
      const items: any[] = Array.isArray(page?.items) ? page.items : [];
      for (const it of items) {
        await emit({
          type: "dlq_record",
          dlq_id: it.dlq_id,
          stage: it.stage,
          error_code: it.error_code,
          source_file: it.source_file,
          source_offset: it.source_offset,
        });
        dlqEmitted += 1;
      }
      if (items.length < pageLimit || dlqEmitted >= Number(page?.total ?? 0)) {
        break;
      }
      offset += items.length;
    }

    // 4. streaming anomaly checks
    let consistent = true;
    const totalRec = Number(job.total_records ?? 0);
    const validRec = Number(job.valid_records ?? 0);
    const dupRec = Number(job.duplicate_records ?? 0);
    const dlqRec = Number(job.dlq_records ?? 0);
    if (totalRec !== validRec + dupRec + dlqRec) {
      consistent = false;
      await emit({
        type: "anomaly",
        code: "CONSERVATION_MISMATCH",
        message: `total_records(${totalRec}) != valid(${validRec}) + dup(${dupRec}) + dlq(${dlqRec})`,
      });
    }
    if (Number(job.corrupt_frames ?? 0) > 0) {
      await emit({
        type: "anomaly",
        code: "CORRUPT_FRAMES_DETECTED",
        message: `detected ${job.corrupt_frames} corrupt binary frames`,
      });
    }

    const seen = new Set<string>();
    let dupInSink = 0;
    for (const obj of objects) {
      await streamObjectLines(osUrl, bucket, obj.key, (line) => {
        try {
          const rec = JSON.parse(line);
          if (rec?.event_id) {
            if (seen.has(rec.event_id)) {
              dupInSink += 1;
            } else {
              seen.add(rec.event_id);
            }
          }
        } catch {
          // ignore
        }
      });
    }
    if (dupInSink > 0) {
      consistent = false;
      await emit({
        type: "anomaly",
        code: "DUPLICATE_IN_SINK",
        message: `found ${dupInSink} duplicate event_id(s) in objectstore`,
      });
    }
    if (seen.size !== validRec) {
      consistent = false;
      await emit({
        type: "anomaly",
        code: "SINK_COUNT_MISMATCH",
        message: `unique records in sink (${seen.size}) != valid_records (${validRec})`,
      });
    }

    // 5. footer (total_lines includes header and this footer)
    await emit({
      type: "footer",
      total_lines: totalLines + 1,
      dlq_emitted: dlqEmitted,
      consistent,
      duration_ms: Date.now() - t0,
    });
  } finally {
    if (outPath !== "-") {
      await new Promise<void>((resolve, reject) => {
        (writer as fs.WriteStream).end((err?: Error | null) => (err ? reject(err) : resolve()));
      });
    }
  }
  return 0;
}

async function main(): Promise<void> {
  const argv = process.argv.slice(2);
  if (argv.length === 0) {
    throw new CliError(2, "Missing subcommand (expected: status | dlq replay | verify | diagnose)");
  }
  const cmd = argv[0];
  let exitCode = 0;
  if (cmd === "status") {
    exitCode = await cmdStatus(argv.slice(1));
  } else if (cmd === "dlq" && argv[1] === "replay") {
    exitCode = await cmdDlqReplay(argv.slice(2));
  } else if (cmd === "verify") {
    exitCode = await cmdVerify(argv.slice(1));
  } else if (cmd === "diagnose") {
    exitCode = await cmdDiagnose(argv.slice(1));
  } else {
    throw new CliError(2, `Unknown subcommand: ${argv.slice(0, 2).join(" ")}`);
  }
  process.exitCode = exitCode;
}

main().catch((err: unknown) => {
  if (err instanceof CliError) {
    process.stderr.write(`Error: ${err.message}\n`);
    process.exitCode = err.code;
  } else {
    process.stderr.write(`Unexpected error: ${err instanceof Error ? err.message : String(err)}\n`);
    process.exitCode = 4;
  }
});
