#!/usr/bin/env node
/**
 * 模块四：StreamForge 配套运维与诊断命令行工具（Node 24 原生 TypeScript，零外部依赖）。
 * 支持子命令：status | dlq replay | verify | diagnose
 * 退出码规范：
 *   0 = 成功且一致/健康
 *   2 = 参数缺失、非法值或未知子命令
 *   3 = status 检测到 Hub degraded 或存在异常组件
 *   4 = Hub 或下游组件网络不可达 / HTTP 异常
 *   5 = verify 检测到落盘一致性校验失败
 */

import * as fs from "node:fs";
import * as readline from "node:readline";
import { Readable } from "node:stream";

class CliUsageError extends Error {
  readonly exitCode: number = 2;
  constructor(msg: string) {
    super(msg);
    this.name = "CliUsageError";
  }
}

class NetworkHttpError extends Error {
  readonly exitCode: number = 4;
  constructor(msg: string) {
    super(msg);
    this.name = "NetworkHttpError";
  }
}

interface ParsedFlags {
  positionals: string[];
  options: Map<string, string | boolean>;
}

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

const BOOL_FLAGS = new Set<string>(["--dry-run", "--full"]);

function parseArgs(argv: string[]): ParsedFlags {
  const positionals: string[] = [];
  const options = new Map<string, string | boolean>();

  let i = 0;
  while (i < argv.length) {
    const tok = argv[i];
    if (tok.startsWith("--")) {
      const eqIdx = tok.indexOf("=");
      let flagName = tok;
      let inlineVal: string | undefined = undefined;
      if (eqIdx !== -1) {
        flagName = tok.slice(0, eqIdx);
        inlineVal = tok.slice(eqIdx + 1);
      }

      if (BOOL_FLAGS.has(flagName)) {
        if (inlineVal !== undefined && inlineVal !== "true" && inlineVal !== "false") {
          throw new CliUsageError(`Invalid boolean value for ${flagName}: ${inlineVal}`);
        }
        options.set(flagName, inlineVal === undefined ? true : inlineVal === "true");
        i += 1;
      } else if (VALUE_FLAGS.has(flagName)) {
        if (inlineVal !== undefined) {
          if (!inlineVal) {
            throw new CliUsageError(`Empty value for ${flagName}`);
          }
          options.set(flagName, inlineVal);
          i += 1;
        } else {
          if (i + 1 >= argv.length) {
            throw new CliUsageError(`Missing value for ${flagName}`);
          }
          const val = argv[i + 1];
          if (!val || (val.startsWith("--") && (VALUE_FLAGS.has(val) || BOOL_FLAGS.has(val)))) {
            throw new CliUsageError(`Missing value for ${flagName}`);
          }
          options.set(flagName, val);
          i += 2;
        }
      } else {
        throw new CliUsageError(`Unknown flag: ${flagName}`);
      }
    } else if (tok.startsWith("-") && tok !== "-") {
      throw new CliUsageError(`Unknown short option: ${tok}`);
    } else {
      positionals.push(tok);
      i += 1;
    }
  }
  return { positionals, options };
}

function getRequiredStr(opts: Map<string, string | boolean>, name: string): string {
  const val = opts.get(name);
  if (typeof val !== "string" || !val.trim()) {
    throw new CliUsageError(`Missing required argument: ${name}`);
  }
  return val.trim();
}

function getOptionalStr(opts: Map<string, string | boolean>, name: string, defVal?: string): string | undefined {
  const val = opts.get(name);
  if (val === undefined) return defVal;
  if (typeof val !== "string") throw new CliUsageError(`Invalid string option: ${name}`);
  return val.trim();
}

const TENANT_ID_RE = /^[A-Za-z0-9._-]{1,64}$/;

function resolveTenantOption(opts: Map<string, string | boolean>): string {
  const raw = opts.get("--tenant");
  if (raw === undefined) return "default";
  if (typeof raw !== "string") throw new CliUsageError("Invalid --tenant value");
  const tid = raw.trim();
  if (!tid || !TENANT_ID_RE.test(tid)) {
    throw new CliUsageError(`Invalid --tenant format: ${raw}`);
  }
  return tid;
}

function buildHeaders(tenant?: string): Record<string, string> {
  const h: Record<string, string> = {};
  const eff = tenant && tenant.trim() ? tenant.trim() : "default";
  h["X-Tenant-ID"] = eff;
  return h;
}

async function fetchJson(
  url: string,
  init: RequestInit = {},
  timeoutMs: number = 10000
): Promise<any> {
  let resp: Response;
  try {
    resp = await fetch(url, {
      ...init,
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch (err: any) {
    throw new NetworkHttpError(`Network error requesting ${url}: ${err?.message ?? String(err)}`);
  }

  if (!resp.ok) {
    let bodyText = "";
    try {
      bodyText = await resp.text();
    } catch {
      // ignore
    }
    throw new NetworkHttpError(`HTTP ${resp.status} from ${url}: ${bodyText.slice(0, 300)}`);
  }

  try {
    return await resp.json();
  } catch (err: any) {
    throw new NetworkHttpError(`Invalid JSON response from ${url}: ${err?.message ?? String(err)}`);
  }
}

async function* streamRemoteLines(
  url: string,
  headers: Record<string, string> = {},
  timeoutMs: number = 30000
): AsyncGenerator<string, void, unknown> {
  const ac = new AbortController();
  const timer = setTimeout(() => ac.abort(new Error("Stream timeout")), timeoutMs);
  let resp: Response;
  try {
    resp = await fetch(url, {
      headers,
      signal: ac.signal,
    });
  } catch (err: any) {
    clearTimeout(timer);
    throw new NetworkHttpError(`Network error streaming ${url}: ${err?.message ?? String(err)}`);
  }

  if (!resp.ok) {
    clearTimeout(timer);
    throw new NetworkHttpError(`HTTP ${resp.status} streaming ${url}`);
  }

  if (!resp.body) {
    clearTimeout(timer);
    return;
  }

  const nodeStream = Readable.fromWeb(resp.body as any);
  const rl = readline.createInterface({
    input: nodeStream,
    crlfDelay: Infinity,
  });

  try {
    for await (const line of rl) {
      yield line;
    }
  } catch (err: any) {
    if (ac.signal.aborted) {
      throw new NetworkHttpError(`Stream aborted/timeout from ${url}`);
    }
    throw err;
  } finally {
    clearTimeout(timer);
    rl.close();
    nodeStream.destroy();
  }
}

interface ObjectMeta {
  key: string;
  size: number;
  etag?: string;
}

async function listAllObjects(
  osBaseUrl: string,
  bucket: string,
  prefix: string,
  headers: Record<string, string> = {}
): Promise<ObjectMeta[]> {
  const base = osBaseUrl.replace(/\/+$/, "");
  const limit = 200;
  let offset = 0;
  const all: ObjectMeta[] = [];

  while (true) {
    const url = `${base}/buckets/${encodeURIComponent(bucket)}/objects?prefix=${encodeURIComponent(
      prefix
    )}&limit=${limit}&offset=${offset}`;
    const page = await fetchJson(url, { headers });
    const objs: ObjectMeta[] = Array.isArray(page.objects) ? page.objects : [];
    for (const o of objs) {
      all.push(o);
    }
    const total = typeof page.total === "number" ? page.total : objs.length;
    offset += objs.length;
    if (objs.length === 0 || offset >= total) {
      break;
    }
  }
  all.sort((a, b) => a.key.localeCompare(b.key));
  return all;
}

function cleanPrefixForJob(jobId: string): string {
  return `jobs/${jobId}/clean/`;
}

// ==================== 1. status ====================

async function cmdStatus(opts: Map<string, string | boolean>): Promise<number> {
  const hubUrl = getRequiredStr(opts, "--hub").replace(/\/+$/, "");
  const format = getOptionalStr(opts, "--format", "json")!;
  if (format !== "json" && format !== "text") {
    throw new CliUsageError(`Invalid --format for status: ${format}`);
  }
  const tenant = resolveTenantOption(opts);
  const headers = buildHeaders(tenant);

  const [health, metrics] = await Promise.all([
    fetchJson(`${hubUrl}/health`, { headers }),
    fetchJson(`${hubUrl}/api/v1/metrics`, { headers }),
  ]);

  const comps = health?.components ?? {};
  const allCompsOk =
    comps.broker === "ok" && comps.cache === "ok" && comps.objectstore === "ok";
  const isHealthy = health?.status === "ok" && allCompsOk && metrics?.degraded_mode !== true;

  if (format === "json") {
    process.stdout.write(JSON.stringify({ health, metrics }, null, 2) + "\n");
  } else {
    const lines = [
      `Hub Status   : ${health?.status ?? "unknown"} (uptime: ${health?.uptime_sec ?? 0}s)`,
      `Components   : broker=${comps.broker ?? "?"} cache=${comps.cache ?? "?"} objectstore=${comps.objectstore ?? "?"}`,
      `Queue        : ${metrics?.queue_depth ?? 0}/${metrics?.queue_capacity ?? 0} (active=${metrics?.active_jobs ?? 0}, completed=${metrics?.completed_jobs ?? 0}, failed=${metrics?.failed_jobs ?? 0})`,
    ];
    process.stdout.write(lines.join("\n") + "\n");
  }

  return isHealthy ? 0 : 3;
}

// ==================== 2. dlq replay ====================

async function cmdDlqReplay(opts: Map<string, string | boolean>): Promise<number> {
  const hubUrl = getRequiredStr(opts, "--hub").replace(/\/+$/, "");
  const jobId = getRequiredStr(opts, "--job");
  const format = getOptionalStr(opts, "--format", "json")!;
  if (format !== "json" && format !== "text") {
    throw new CliUsageError(`Invalid --format for dlq replay: ${format}`);
  }

  const errorCode = getOptionalStr(opts, "--error-code");
  const stage = getOptionalStr(opts, "--stage");
  if (stage !== undefined && stage !== "parse" && stage !== "clean") {
    throw new CliUsageError(`Invalid --stage: ${stage}`);
  }
  const dryRun = Boolean(opts.get("--dry-run"));
  const fixStr = getOptionalStr(opts, "--fix");
  let overrideFixes: Record<string, unknown> | undefined = undefined;
  if (fixStr !== undefined) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(fixStr);
    } catch {
      throw new CliUsageError(`--fix must be a valid JSON object`);
    }
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      throw new CliUsageError(`--fix must be a JSON object (not array or primitive)`);
    }
    overrideFixes = parsed as Record<string, unknown>;
  }

  const tenant = resolveTenantOption(opts);
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...buildHeaders(tenant),
  };

  const payload: Record<string, unknown> = { dry_run: dryRun };
  if (errorCode) payload.error_code = errorCode;
  if (stage) payload.stage = stage;
  if (overrideFixes) payload.override_fixes = overrideFixes;

  const res = await fetchJson(
    `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq/replay`,
    {
      method: "POST",
      headers,
      body: JSON.stringify(payload),
    }
  );

  if (format === "json") {
    process.stdout.write(JSON.stringify(res, null, 2) + "\n");
  } else {
    process.stdout.write(
      `DLQ Replay [${jobId}] matched=${res.matched} replayed=${res.replayed} resolved=${res.resolved} still_failed=${res.still_failed} skipped=${res.skipped_already_replayed} dry_run=${res.dry_run}\n`
    );
  }
  return 0;
}

// ==================== 3. verify ====================

interface AggAcc {
  count: number;
  sum: number;
  min: number;
  max: number;
}

interface VerifyOutcome {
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

async function runVerification(
  hubUrl: string,
  osUrl: string,
  bucket: string,
  jobId: string,
  sampleLimit: number | undefined,
  fullMode: boolean,
  tenant?: string
): Promise<VerifyOutcome> {
  const headers = buildHeaders(tenant);
  const [job, summary] = await Promise.all([
    fetchJson(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers }),
    fetchJson(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, { headers }),
  ]);

  const effectiveTenant = tenant ?? (typeof job.tenant_id === "string" ? job.tenant_id : undefined);
  const issues: string[] = [];

  const totalRec = Number(job.total_records ?? 0);
  const validRec = Number(job.valid_records ?? 0);
  const dupRec = Number(job.duplicate_records ?? 0);
  const dlqRec = Number(job.dlq_records ?? 0);

  const sumCons = summary?.conservation ?? {};
  const conservationOk =
    totalRec === validRec + dupRec + dlqRec &&
    sumCons.balanced === true &&
    Number(sumCons.total_records ?? -1) === totalRec &&
    Number(sumCons.valid_records ?? -1) === validRec &&
    Number(sumCons.duplicate_records ?? -1) === dupRec &&
    Number(sumCons.dlq_records ?? -1) === dlqRec;

  if (!conservationOk) {
    issues.push(
      `Conservation mismatch: job=(total=${totalRec}, valid=${validRec}, dup=${dupRec}, dlq=${dlqRec}), summary=${JSON.stringify(sumCons)}`
    );
  }

  // 按契约列举 jobs/{job_id}/clean/（同时兼容旧租户子路径兜底）
  const prefix = cleanPrefixForJob(jobId);
  let objects = await listAllObjects(osUrl, bucket, prefix, headers);
  if (objects.length === 0 && effectiveTenant && effectiveTenant !== "default") {
    const fallbackObjs = await listAllObjects(
      osUrl,
      bucket,
      `tenants/${effectiveTenant}/jobs/${jobId}/clean/`,
      headers
    );
    if (fallbackObjs.length > 0) {
      objects = fallbackObjs;
    }
  }

  if (validRec > 0 && objects.length === 0) {
    issues.push(`Expected ${validRec} valid records in ObjectStore, but found 0 clean shard objects under ${prefix}`);
  }

  const isSampleOnly = sampleLimit !== undefined && !fullMode;
  const seenIds = new Set<string>();
  const aggs = new Map<string, AggAcc>();
  let objectsScanned = 0;
  let recordsScanned = 0;
  let duplicateInSink = 0;
  let corruptLines = 0;

  const baseOs = osUrl.replace(/\/+$/, "");

  outerLoop: for (const obj of objects) {
    if (isSampleOnly && recordsScanned >= sampleLimit!) {
      break;
    }
    objectsScanned += 1;
    const encodedKey = obj.key
      .split("/")
      .map((s) => encodeURIComponent(s))
      .join("/");
    const objUrl = `${baseOs}/buckets/${encodeURIComponent(bucket)}/objects/${encodedKey}`;

    for await (const rawLine of streamRemoteLines(objUrl, headers)) {
      const trimmed = rawLine.trim();
      if (!trimmed) continue;

      recordsScanned += 1;
      let rec: any;
      try {
        rec = JSON.parse(trimmed);
      } catch {
        corruptLines += 1;
        issues.push(`Corrupted NDJSON line in ${obj.key}`);
        if (isSampleOnly && recordsScanned >= sampleLimit!) {
          break outerLoop;
        }
        continue;
      }

      const evId = rec?.event_id;
      if (typeof evId !== "string" || !evId) {
        corruptLines += 1;
        issues.push(`Missing event_id in ${obj.key}`);
      } else if (seenIds.has(evId)) {
        duplicateInSink += 1;
      } else {
        seenIds.add(evId);
        if (fullMode) {
          const dev = String(rec.device_id ?? "");
          const met = String(rec.metric ?? "");
          const val = Number(rec.value);
          if (!Number.isFinite(val)) {
            corruptLines += 1;
            issues.push(`Non-finite value for event ${evId} in ${obj.key}`);
          } else {
            const akey = `${dev}::${met}`;
            const cur = aggs.get(akey);
            if (!cur) {
              aggs.set(akey, { count: 1, sum: val, min: val, max: val });
            } else {
              cur.count += 1;
              cur.sum += val;
              if (val < cur.min) cur.min = val;
              if (val > cur.max) cur.max = val;
            }
          }
        }
      }

      if (isSampleOnly && recordsScanned >= sampleLimit!) {
        break outerLoop;
      }
    }
  }

  if (duplicateInSink > 0) {
    issues.push(`Detected ${duplicateInSink} duplicate event_id(s) persisted in ObjectStore`);
  }

  if (!isSampleOnly) {
    if (seenIds.size !== validRec) {
      issues.push(`Unique persisted records (${seenIds.size}) != job.valid_records (${validRec})`);
    }
    if (recordsScanned !== validRec) {
      issues.push(`Total scanned lines (${recordsScanned}) != job.valid_records (${validRec})`);
    }
  }

  let aggregateOk = true;
  if (fullMode) {
    const expectedAggs: Record<string, any> = summary?.aggregates ?? {};
    const expectedKeys = Object.keys(expectedAggs);
    if (expectedKeys.length !== aggs.size) {
      aggregateOk = false;
      issues.push(`Aggregate group count mismatch: summary=${expectedKeys.length}, computed=${aggs.size}`);
    }
    for (const k of expectedKeys) {
      const exp = expectedAggs[k];
      const act = aggs.get(k);
      if (!act) {
        aggregateOk = false;
        issues.push(`Missing aggregate group in sink: ${k}`);
        continue;
      }
      if (Number(exp.count) !== act.count) {
        aggregateOk = false;
        issues.push(`Aggregate count mismatch for ${k}: summary=${exp.count}, sink=${act.count}`);
      }
      if (Math.abs(Number(exp.sum) - act.sum) > 1e-3) {
        aggregateOk = false;
        issues.push(`Aggregate sum mismatch for ${k}: summary=${exp.sum}, sink=${act.sum}`);
      }
    }
  }

  const consistent =
    conservationOk &&
    aggregateOk &&
    duplicateInSink === 0 &&
    corruptLines === 0 &&
    issues.length === 0;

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

async function cmdVerify(opts: Map<string, string | boolean>): Promise<number> {
  const hubUrl = getRequiredStr(opts, "--hub").replace(/\/+$/, "");
  const osUrl = getRequiredStr(opts, "--objectstore").replace(/\/+$/, "");
  const jobId = getRequiredStr(opts, "--job");
  const bucket = getOptionalStr(opts, "--bucket", "streamforge")!;
  const format = getOptionalStr(opts, "--format", "json")!;
  if (format !== "json" && format !== "text") {
    throw new CliUsageError(`Invalid --format for verify: ${format}`);
  }

  const fullMode = Boolean(opts.get("--full"));
  const sampleStr = getOptionalStr(opts, "--sample");
  let sampleLimit: number | undefined = undefined;
  if (sampleStr !== undefined) {
    if (!/^\d+$/.test(sampleStr)) {
      throw new CliUsageError(`--sample must be a positive integer`);
    }
    sampleLimit = Number(sampleStr);
    if (!Number.isSafeInteger(sampleLimit) || sampleLimit <= 0) {
      throw new CliUsageError(`--sample must be >= 1`);
    }
  }

  const tenant = resolveTenantOption(opts);
  const outcome = await runVerification(
    hubUrl,
    osUrl,
    bucket,
    jobId,
    sampleLimit,
    fullMode,
    tenant
  );

  if (format === "json") {
    process.stdout.write(JSON.stringify(outcome, null, 2) + "\n");
  } else {
    process.stdout.write(
      `Verify [${jobId}] consistent=${outcome.consistent} objects=${outcome.objects_scanned} records=${outcome.records_scanned} unique=${outcome.unique_event_ids} dup=${outcome.duplicate_in_sink}\n`
    );
    for (const iss of outcome.issues) {
      process.stdout.write(`  - ISSUE: ${iss}\n`);
    }
  }

  return outcome.consistent ? 0 : 5;
}

// ==================== 4. diagnose ====================

async function writeLineToStream(out: NodeJS.WritableStream, obj: Record<string, unknown>): Promise<void> {
  const line = JSON.stringify(obj) + "\n";
  if (!out.write(line)) {
    await new Promise<void>((resolve) => out.once("drain", resolve));
  }
}

async function cmdDiagnose(opts: Map<string, string | boolean>): Promise<number> {
  const startedMs = Date.now();
  const hubUrl = getRequiredStr(opts, "--hub").replace(/\/+$/, "");
  const osUrl = getRequiredStr(opts, "--objectstore").replace(/\/+$/, "");
  const jobId = getRequiredStr(opts, "--job");
  const bucket = getOptionalStr(opts, "--bucket", "streamforge")!;
  const outTarget = getRequiredStr(opts, "--out");
  const format = getOptionalStr(opts, "--format", "ndjson")!;
  if (format !== "ndjson") {
    throw new CliUsageError(`Invalid --format for diagnose: ${format} (only ndjson supported)`);
  }
  const tenant = resolveTenantOption(opts);
  const headers = buildHeaders(tenant);

  // 先核验远端服务连通性与基本状态，保证网络失败直接以退出码 4 报错
  const [health, job, summary] = await Promise.all([
    fetchJson(`${hubUrl}/health`, { headers }),
    fetchJson(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers }),
    fetchJson(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, { headers }),
  ]);

  let fileStream: fs.WriteStream | null = null;
  const writer: NodeJS.WritableStream =
    outTarget === "-"
      ? process.stdout
      : (fileStream = fs.createWriteStream(outTarget, { encoding: "utf-8" }));

  let totalLines = 0;
  let dlqEmitted = 0;

  try {
    // 1) header
    totalLines += 1;
    await writeLineToStream(writer, {
      type: "header",
      job_id: jobId,
      generated_at: new Date().toISOString(),
      job_status: job?.status ?? "unknown",
      hub_status: health?.status ?? "unknown",
    });

    // 2) device_summary
    const aggs: Record<string, any> = summary?.aggregates ?? {};
    const sortedAggKeys = Object.keys(aggs).sort();
    for (const k of sortedAggKeys) {
      const ag = aggs[k];
      totalLines += 1;
      await writeLineToStream(writer, {
        type: "device_summary",
        device_id: ag.device_id,
        metric: ag.metric,
        count: ag.count,
        min: ag.min,
        max: ag.max,
        avg: ag.avg,
      });
    }

    // 3) 分页流式拉取并输出 dlq_record
    const pageLimit = 200;
    let offset = 0;
    while (true) {
      const dlqPage = await fetchJson(
        `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq?limit=${pageLimit}&offset=${offset}`,
        { headers }
      );
      const items: any[] = Array.isArray(dlqPage.items) ? dlqPage.items : [];
      for (const it of items) {
        totalLines += 1;
        dlqEmitted += 1;
        await writeLineToStream(writer, {
          type: "dlq_record",
          dlq_id: it.dlq_id,
          stage: it.stage,
          error_code: it.error_code,
          source_file: it.source_file,
          source_offset: it.source_offset,
        });
      }
      const totalDlq = typeof dlqPage.total === "number" ? dlqPage.total : items.length;
      offset += items.length;
      if (items.length === 0 || offset >= totalDlq) {
        break;
      }
    }

    // 4) 流式扫描对象存储进行异常诊断（anomaly）
    const verifyRes = await runVerification(
      hubUrl,
      osUrl,
      bucket,
      jobId,
      undefined,
      true,
      tenant
    );

    if (Number(job?.corrupt_frames ?? 0) > 0) {
      totalLines += 1;
      await writeLineToStream(writer, {
        type: "anomaly",
        code: "CORRUPT_BINARY_FRAMES",
        message: `Detected ${job.corrupt_frames} corrupt binary frame(s) skipped during ingestion`,
      });
    }

    if (!verifyRes.conservation_ok) {
      totalLines += 1;
      await writeLineToStream(writer, {
        type: "anomaly",
        code: "CONSERVATION_MISMATCH",
        message: "Record conservation invariant violated",
      });
    }

    if (verifyRes.duplicate_in_sink > 0) {
      totalLines += 1;
      await writeLineToStream(writer, {
        type: "anomaly",
        code: "DUPLICATE_IN_SINK",
        message: `Found ${verifyRes.duplicate_in_sink} duplicate event_id(s) in ObjectStore`,
      });
    }

    for (const iss of verifyRes.issues) {
      totalLines += 1;
      await writeLineToStream(writer, {
        type: "anomaly",
        code: "VERIFY_ISSUE",
        message: iss,
      });
    }

    // 5) footer（total_lines 含 header 和 footer）
    totalLines += 1;
    await writeLineToStream(writer, {
      type: "footer",
      total_lines: totalLines,
      dlq_emitted: dlqEmitted,
      consistent: verifyRes.consistent,
      duration_ms: Math.max(0, Date.now() - startedMs),
    });

    if (fileStream) {
      await new Promise<void>((resolve, reject) => {
        fileStream!.end((err?: Error | null) => (err ? reject(err) : resolve()));
      });
      fileStream = null;
    }
    return 0;
  } finally {
    if (fileStream) {
      fileStream.destroy();
    }
  }
}

// ==================== Entrypoint ====================

async function runCli(): Promise<number> {
  const rawArgs = process.argv.slice(2);
  if (rawArgs.length === 0) {
    throw new CliUsageError("Missing subcommand (expected: status | dlq replay | verify | diagnose)");
  }

  const parsed = parseArgs(rawArgs);
  const sub = parsed.positionals[0];

  if (sub === "status") {
    if (parsed.positionals.length !== 1) {
      throw new CliUsageError("Unexpected positional arguments for status");
    }
    return await cmdStatus(parsed.options);
  }

  if (sub === "dlq") {
    if (parsed.positionals.length !== 2 || parsed.positionals[1] !== "replay") {
      throw new CliUsageError("Expected subcommand: dlq replay");
    }
    return await cmdDlqReplay(parsed.options);
  }

  if (sub === "verify") {
    if (parsed.positionals.length !== 1) {
      throw new CliUsageError("Unexpected positional arguments for verify");
    }
    return await cmdVerify(parsed.options);
  }

  if (sub === "diagnose") {
    if (parsed.positionals.length !== 1) {
      throw new CliUsageError("Unexpected positional arguments for diagnose");
    }
    return await cmdDiagnose(parsed.options);
  }

  throw new CliUsageError(`Unknown subcommand: ${sub}`);
}

runCli()
  .then((code) => {
    process.exitCode = code;
  })
  .catch((err: unknown) => {
    if (err instanceof CliUsageError) {
      process.stderr.write(`Usage Error: ${err.message}\n`);
      process.exitCode = 2;
    } else if (err instanceof NetworkHttpError) {
      process.stderr.write(`Network/HTTP Error: ${err.message}\n`);
      process.exitCode = 4;
    } else {
      process.stderr.write(`Unexpected Error: ${(err as Error)?.message ?? String(err)}\n`);
      process.exitCode = 4;
    }
  });
