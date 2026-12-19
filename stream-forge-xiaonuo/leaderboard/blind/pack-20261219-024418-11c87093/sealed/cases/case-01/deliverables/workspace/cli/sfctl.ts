#!/usr/bin/env node
/**
 * 模块四：StreamForge 配套运维与诊断命令行工具（Node 24 原生 TypeScript）。
 * 支持子命令：status / dlq replay / verify / diagnose。
 * 统一退出码：0 成功 | 2 参数错误 | 3 降级/组件异常 | 4 网络/HTTP 异常 | 5 校验不一致。
 */

import * as fs from "node:fs";
import type { Writable } from "node:stream";

const EXIT_OK = 0;
const EXIT_ARGS = 2;
const EXIT_DEGRADED = 3;
const EXIT_NETWORK = 4;
const EXIT_INCONSISTENT = 5;
const TENANT_ID_RE = /^[A-Za-z0-9._-]{1,64}$/;

interface ParsedFlags {
  values: Map<string, string>;
  booleans: Set<string>;
}

interface HttpResult {
  status: number;
  bodyText: string;
}

class CliError extends Error {
  exitCode: number;
  constructor(exitCode: number, message: string) {
    super(message);
    this.exitCode = exitCode;
  }
}

function encodeKeyPath(key: string): string {
  return key.split("/").map((seg) => encodeURIComponent(seg)).join("/");
}

function normalizeBaseUrl(raw: string): string {
  const trimmed = raw.trim().replace(/\/+$/, "");
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new CliError(EXIT_ARGS, `非法 URL: ${raw}`);
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new CliError(EXIT_ARGS, `不支持的协议: ${parsed.protocol}`);
  }
  return trimmed;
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
      throw new CliError(EXIT_ARGS, `未知位置参数: ${token}`);
    }
    const eqIdx = token.indexOf("=");
    let name: string;
    let inlineVal: string | undefined;
    if (eqIdx !== -1) {
      name = token.slice(0, eqIdx);
      inlineVal = token.slice(eqIdx + 1);
    } else {
      name = token;
    }

    if (boolFlags.has(name)) {
      if (inlineVal !== undefined) {
        if (inlineVal === "true") {
          booleans.add(name);
        } else if (inlineVal === "false") {
          booleans.delete(name);
        } else {
          throw new CliError(EXIT_ARGS, `布尔参数值非法: ${token}`);
        }
      } else {
        booleans.add(name);
      }
      continue;
    }

    if (valueFlags.has(name)) {
      let val: string;
      if (inlineVal !== undefined) {
        val = inlineVal;
      } else {
        if (i + 1 >= args.length) {
          throw new CliError(EXIT_ARGS, `参数缺少值: ${name}`);
        }
        i += 1;
        val = args[i];
      }
      values.set(name, val);
      continue;
    }

    throw new CliError(EXIT_ARGS, `未知参数: ${name}`);
  }

  return { values, booleans };
}

function requireFlag(flags: ParsedFlags, name: string): string {
  const v = flags.values.get(name);
  if (v === undefined || v.trim() === "") {
    throw new CliError(EXIT_ARGS, `缺少必填参数: ${name}`);
  }
  return v;
}

function parseFormat(flags: ParsedFlags, allowed: Set<string>, fallback: string): string {
  const fmt = (flags.values.get("--format") ?? fallback).trim().toLowerCase();
  if (!allowed.has(fmt)) {
    throw new CliError(EXIT_ARGS, `不支持的 --format 值: ${fmt}`);
  }
  return fmt;
}

function parseTenant(flags: ParsedFlags): string {
  const raw = flags.values.get("--tenant");
  if (raw === undefined) {
    return "default";
  }
  const trimmed = raw.trim();
  if (!TENANT_ID_RE.test(trimmed)) {
    throw new CliError(EXIT_ARGS, `非法 --tenant 值: ${raw}`);
  }
  return trimmed;
}

function hubHeaders(tenantId: string, extra: Record<string, string> = {}): Record<string, string> {
  return { "X-Tenant-ID": tenantId, ...extra };
}

async function httpRequest(
  url: string,
  init: RequestInit = {},
  timeoutMs: number = 10000,
): Promise<Response> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(url, { ...init, signal: controller.signal });
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    throw new CliError(EXIT_NETWORK, `网络请求失败 (${url}): ${msg}`);
  } finally {
    clearTimeout(timer);
  }
}

async function httpJson(
  url: string,
  init: RequestInit = {},
  timeoutMs: number = 10000,
): Promise<Record<string, unknown>> {
  const resp = await httpRequest(url, init, timeoutMs);
  let text: string;
  try {
    text = await resp.text();
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    throw new CliError(EXIT_NETWORK, `读取响应失败 (${url}): ${msg}`);
  }
  if (!resp.ok) {
    throw new CliError(EXIT_NETWORK, `HTTP ${resp.status} (${url}): ${text.slice(0, 300)}`);
  }
  if (!text.trim()) {
    return {};
  }
  try {
    const parsed = JSON.parse(text);
    if (parsed !== null && typeof parsed === "object" && !Array.isArray(parsed)) {
      return parsed as Record<string, unknown>;
    }
    throw new CliError(EXIT_NETWORK, `响应不是 JSON 对象 (${url})`);
  } catch (err) {
    if (err instanceof CliError) throw err;
    throw new CliError(EXIT_NETWORK, `响应 JSON 解析失败 (${url}): ${text.slice(0, 200)}`);
  }
}

async function checkObjectExists(osUrl: string, bucket: string, key: string): Promise<boolean> {
  const url = `${osUrl}/buckets/${encodeURIComponent(bucket)}/objects/${encodeKeyPath(key)}`;
  const resp = await httpRequest(url, { method: "HEAD" }, 10000);
  if (resp.status === 200) return true;
  if (resp.status === 404) return false;
  throw new CliError(EXIT_NETWORK, `HEAD 对象失败 (${url}): HTTP ${resp.status}`);
}

interface StreamScanResult {
  objectsScanned: number;
  recordsScanned: number;
  uniqueEventIds: number;
  duplicateInSink: number;
  corruptLines: number;
  aggregates: Map<string, { count: number; sum: number }>;
  issues: string[];
  hadAnyObject: boolean;
}

async function streamScanCleanObjects(
  osUrl: string,
  bucket: string,
  jobId: string,
  options: { sampleLimit: number | null; computeAggregates: boolean },
): Promise<StreamScanResult> {
  const prefix = `jobs/${jobId}/clean/`;
  const pageSize = 200;
  let offset = 0;
  let objectsScanned = 0;
  let recordsScanned = 0;
  let duplicateInSink = 0;
  let corruptLines = 0;
  let hadAnyObject = false;
  const seenIds = new Set<string>();
  const aggregates = new Map<string, { count: number; sum: number }>();
  const issues: string[] = [];

  const limit = options.sampleLimit;

  outer: while (true) {
    const listUrl =
      `${osUrl}/buckets/${encodeURIComponent(bucket)}/objects` +
      `?prefix=${encodeURIComponent(prefix)}&limit=${pageSize}&offset=${offset}`;
    const page = await httpJson(listUrl);
    const objects = Array.isArray(page.objects) ? page.objects : [];
    const total = typeof page.total === "number" ? page.total : objects.length;

    if (objects.length > 0) {
      hadAnyObject = true;
    }

    for (const obj of objects) {
      if (limit !== null && recordsScanned >= limit) {
        break outer;
      }
      const key =
        obj !== null && typeof obj === "object" && typeof (obj as Record<string, unknown>).key === "string"
          ? String((obj as Record<string, unknown>).key)
          : "";
      if (!key) continue;

      const objUrl = `${osUrl}/buckets/${encodeURIComponent(bucket)}/objects/${encodeKeyPath(key)}`;
      const resp = await httpRequest(objUrl, { method: "GET" }, 30000);
      if (!resp.ok) {
        throw new CliError(EXIT_NETWORK, `流式读取对象失败 (${objUrl}): HTTP ${resp.status}`);
      }
      objectsScanned += 1;

      if (!resp.body) {
        continue;
      }

      const reader = resp.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let remainder = "";
      let stoppedEarly = false;

      const processLine = (rawLine: string): boolean => {
        const line = rawLine.trim();
        if (!line) return true;
        if (limit !== null && recordsScanned >= limit) {
          return false;
        }
        recordsScanned += 1;
        let parsed: Record<string, unknown>;
        try {
          const v = JSON.parse(line);
          if (v === null || typeof v !== "object" || Array.isArray(v)) {
            throw new Error("not an object");
          }
          parsed = v as Record<string, unknown>;
        } catch {
          corruptLines += 1;
          if (issues.length < 20) {
            issues.push(`对象 ${key} 存在损坏 JSON 行`);
          }
          return limit === null || recordsScanned < limit;
        }

        const eventId = parsed.event_id;
        const deviceId = parsed.device_id;
        const metric = parsed.metric;
        const value = parsed.value;
        const tenantField = parsed.tenant_id;
        if (
          typeof eventId !== "string" ||
          !eventId ||
          typeof deviceId !== "string" ||
          typeof metric !== "string" ||
          typeof value !== "number" ||
          !Number.isFinite(value) ||
          (tenantField !== undefined && (typeof tenantField !== "string" || !tenantField))
        ) {
          corruptLines += 1;
          if (issues.length < 20) {
            issues.push(`对象 ${key} 存在字段缺失或非法记录`);
          }
          return limit === null || recordsScanned < limit;
        }

        if (seenIds.has(eventId)) {
          duplicateInSink += 1;
        } else {
          seenIds.add(eventId);
        }

        if (options.computeAggregates) {
          const aggKey = `${deviceId}::${metric}`;
          const cur = aggregates.get(aggKey);
          if (cur) {
            cur.count += 1;
            cur.sum += value;
          } else {
            aggregates.set(aggKey, { count: 1, sum: value });
          }
        }

        return limit === null || recordsScanned < limit;
      };

      try {
        while (true) {
          const { done, value } = await reader.read();
          if (done) {
            remainder += decoder.decode();
            if (remainder.trim()) {
              if (!processLine(remainder)) {
                stoppedEarly = true;
              }
            }
            break;
          }
          remainder += decoder.decode(value, { stream: true });
          let nlIdx = remainder.indexOf("\n");
          while (nlIdx !== -1) {
            const line = remainder.slice(0, nlIdx);
            remainder = remainder.slice(nlIdx + 1);
            if (!processLine(line)) {
              stoppedEarly = true;
              break;
            }
            nlIdx = remainder.indexOf("\n");
          }
          if (stoppedEarly) {
            await reader.cancel().catch(() => {});
            break;
          }
        }
      } finally {
        reader.releaseLock();
      }

      if (limit !== null && recordsScanned >= limit) {
        break outer;
      }
    }

    offset += objects.length;
    if (objects.length === 0 || offset >= total) {
      break;
    }
  }

  return {
    objectsScanned,
    recordsScanned,
    uniqueEventIds: seenIds.size,
    duplicateInSink,
    corruptLines,
    aggregates,
    issues,
    hadAnyObject,
  };
}

function getNumber(obj: Record<string, unknown>, key: string): number {
  const v = obj[key];
  return typeof v === "number" && Number.isFinite(v) ? v : 0;
}

async function cmdStatus(rest: string[]): Promise<number> {
  const flags = parseFlags(rest, new Set(["--hub", "--format", "--tenant"]), new Set());
  const hubUrl = normalizeBaseUrl(requireFlag(flags, "--hub"));
  const fmt = parseFormat(flags, new Set(["json", "text"]), "json");
  const tenant = parseTenant(flags);
  const hdrs = hubHeaders(tenant);

  const [health, metrics] = await Promise.all([
    httpJson(`${hubUrl}/health`, { headers: hdrs }),
    httpJson(`${hubUrl}/api/v1/metrics`, { headers: hdrs }),
  ]);

  let healthy = health.status === "ok";
  const hComps = health.components;
  if (hComps && typeof hComps === "object" && !Array.isArray(hComps)) {
    for (const v of Object.values(hComps as Record<string, unknown>)) {
      if (v !== "ok") healthy = false;
    }
  } else {
    healthy = false;
  }

  const mComps = metrics.components;
  if (mComps && typeof mComps === "object" && !Array.isArray(mComps)) {
    for (const v of Object.values(mComps as Record<string, unknown>)) {
      if (v && typeof v === "object" && !Array.isArray(v)) {
        const st = (v as Record<string, unknown>).status;
        if (st !== "ok") healthy = false;
      }
    }
  }

  if (fmt === "json") {
    process.stdout.write(JSON.stringify({ health, metrics }, null, 2) + "\n");
  } else {
    const lines = [
      `Hub Status: ${String(health.status ?? "unknown")}`,
      `Components: ${JSON.stringify(health.components ?? {})}`,
      `Queue: ${getNumber(metrics, "queue_depth")}/${getNumber(metrics, "queue_capacity")}`,
      `Jobs: active=${getNumber(metrics, "active_jobs")} completed=${getNumber(metrics, "completed_jobs")} failed=${getNumber(metrics, "failed_jobs")}`,
    ];
    process.stdout.write(lines.join("\n") + "\n");
  }

  return healthy ? EXIT_OK : EXIT_DEGRADED;
}

async function cmdDlqReplay(rest: string[]): Promise<number> {
  const flags = parseFlags(
    rest,
    new Set(["--hub", "--job", "--error-code", "--stage", "--fix", "--format", "--tenant"]),
    new Set(["--dry-run"]),
  );
  const hubUrl = normalizeBaseUrl(requireFlag(flags, "--hub"));
  const jobId = requireFlag(flags, "--job").trim();
  const fmt = parseFormat(flags, new Set(["json", "text"]), "json");
  const tenant = parseTenant(flags);

  const payload: Record<string, unknown> = {
    dry_run: flags.booleans.has("--dry-run"),
  };
  const errCode = flags.values.get("--error-code");
  if (errCode !== undefined) payload.error_code = errCode;
  const stage = flags.values.get("--stage");
  if (stage !== undefined) payload.stage = stage;

  const fixRaw = flags.values.get("--fix");
  if (fixRaw !== undefined) {
    let parsedFix: unknown;
    try {
      parsedFix = JSON.parse(fixRaw);
    } catch {
      throw new CliError(EXIT_ARGS, "--fix 不是合法的 JSON 对象");
    }
    if (parsedFix === null || typeof parsedFix !== "object" || Array.isArray(parsedFix)) {
      throw new CliError(EXIT_ARGS, "--fix 必须是 JSON 对象");
    }
    payload.override_fixes = parsedFix;
  }

  const result = await httpJson(
    `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq/replay`,
    {
      method: "POST",
      headers: hubHeaders(tenant, { "Content-Type": "application/json" }),
      body: JSON.stringify(payload),
    },
    30000,
  );

  if (fmt === "json") {
    process.stdout.write(JSON.stringify(result, null, 2) + "\n");
  } else {
    process.stdout.write(
      `DLQ Replay [${jobId}]: matched=${getNumber(result, "matched")} replayed=${getNumber(result, "replayed")} resolved=${getNumber(result, "resolved")} still_failed=${getNumber(result, "still_failed")} skipped=${getNumber(result, "skipped_already_replayed")} dry_run=${Boolean(result.dry_run)}\n`,
    );
  }
  return EXIT_OK;
}

async function cmdVerify(rest: string[]): Promise<number> {
  const flags = parseFlags(
    rest,
    new Set(["--hub", "--objectstore", "--job", "--bucket", "--sample", "--format", "--tenant"]),
    new Set(["--full"]),
  );
  const hubUrl = normalizeBaseUrl(requireFlag(flags, "--hub"));
  const osUrl = normalizeBaseUrl(requireFlag(flags, "--objectstore"));
  const jobId = requireFlag(flags, "--job").trim();
  const bucket = (flags.values.get("--bucket") ?? "streamforge").trim();
  const isFull = flags.booleans.has("--full");
  const fmt = parseFormat(flags, new Set(["json", "text"]), "json");
  const tenant = parseTenant(flags);
  const hdrs = hubHeaders(tenant);

  let sampleLimit: number | null = null;
  const sampleRaw = flags.values.get("--sample");
  if (sampleRaw !== undefined && !isFull) {
    if (!/^\d+$/.test(sampleRaw.trim())) {
      throw new CliError(EXIT_ARGS, `--sample 必须为正整数: ${sampleRaw}`);
    }
    const n = Number(sampleRaw.trim());
    if (!Number.isSafeInteger(n) || n <= 0) {
      throw new CliError(EXIT_ARGS, `--sample 必须为正整数: ${sampleRaw}`);
    }
    sampleLimit = n;
  }

  const [job, summary] = await Promise.all([
    httpJson(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: hdrs }),
    httpJson(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, { headers: hdrs }),
  ]);

  const totalRec = getNumber(job, "total_records");
  const validRec = getNumber(job, "valid_records");
  const dupRec = getNumber(job, "duplicate_records");
  const dlqRec = getNumber(job, "dlq_records");

  const issues: string[] = [];
  let conservationOk = totalRec === validRec + dupRec + dlqRec;
  if (!conservationOk) {
    issues.push(
      `记录数不守恒: total=${totalRec} != valid(${validRec}) + dup(${dupRec}) + dlq(${dlqRec})`,
    );
  }

  const sumCons = summary.conservation;
  if (sumCons && typeof sumCons === "object" && !Array.isArray(sumCons)) {
    const sc = sumCons as Record<string, unknown>;
    if (
      getNumber(sc, "total_records") !== totalRec ||
      getNumber(sc, "valid_records") !== validRec ||
      getNumber(sc, "duplicate_records") !== dupRec ||
      getNumber(sc, "dlq_records") !== dlqRec ||
      sc.balanced !== true
    ) {
      conservationOk = false;
      issues.push("summary.conservation 与作业状态不一致");
    }
  } else {
    conservationOk = false;
    issues.push("summary 缺少 conservation 字段");
  }

  const scan = await streamScanCleanObjects(osUrl, bucket, jobId, {
    sampleLimit,
    computeAggregates: isFull,
  });

  issues.push(...scan.issues);

  if (scan.duplicateInSink > 0) {
    issues.push(`对象存储洁净分片存在重复 event_id: ${scan.duplicateInSink}`);
  }
  if (scan.corruptLines > 0) {
    issues.push(`对象存储洁净分片存在损坏行: ${scan.corruptLines}`);
  }

  if (sampleLimit === null) {
    if (validRec > 0 && !scan.hadAnyObject) {
      issues.push("缺少洁净数据分片对象");
    }
    if (scan.uniqueEventIds !== validRec) {
      issues.push(
        `对象存储唯一记录数(${scan.uniqueEventIds})与 valid_records(${validRec})不一致`,
      );
    }
    if (job.status === "completed") {
      const hasSummaryObj = await checkObjectExists(osUrl, bucket, `jobs/${jobId}/summary.json`);
      if (!hasSummaryObj) {
        issues.push("对象存储缺少 summary.json");
      }
    }
  }

  let aggregateOk = true;
  if (isFull) {
    const expectedAggsRaw = summary.aggregates;
    const expectedAggs =
      expectedAggsRaw && typeof expectedAggsRaw === "object" && !Array.isArray(expectedAggsRaw)
        ? (expectedAggsRaw as Record<string, unknown>)
        : {};

    const expectedKeys = new Set(Object.keys(expectedAggs));
    for (const [k, actual] of scan.aggregates.entries()) {
      expectedKeys.delete(k);
      const exp = expectedAggs[k];
      if (!exp || typeof exp !== "object" || Array.isArray(exp)) {
        aggregateOk = false;
        if (issues.length < 30) issues.push(`summary 缺少聚合键: ${k}`);
        continue;
      }
      const expObj = exp as Record<string, unknown>;
      const expCount = getNumber(expObj, "count");
      const expSum = getNumber(expObj, "sum");
      if (actual.count !== expCount) {
        aggregateOk = false;
        if (issues.length < 30) issues.push(`聚合 count 偏差 (${k}): actual=${actual.count} expected=${expCount}`);
      }
      if (Math.abs(actual.sum - expSum) > 1e-3) {
        aggregateOk = false;
        if (issues.length < 30) issues.push(`聚合 sum 偏差 (${k}): actual=${actual.sum.toFixed(4)} expected=${expSum}`);
      }
    }
    for (const leftoverKey of expectedKeys) {
      aggregateOk = false;
      if (issues.length < 30) issues.push(`对象存储缺少聚合键: ${leftoverKey}`);
    }
  }

  const consistent =
    conservationOk &&
    aggregateOk &&
    scan.duplicateInSink === 0 &&
    scan.corruptLines === 0 &&
    issues.length === 0;

  const output = {
    consistent,
    job_id: jobId,
    objects_scanned: scan.objectsScanned,
    records_scanned: scan.recordsScanned,
    unique_event_ids: scan.uniqueEventIds,
    duplicate_in_sink: scan.duplicateInSink,
    conservation_ok: conservationOk,
    aggregate_ok: aggregateOk,
    issues,
  };

  if (fmt === "json") {
    process.stdout.write(JSON.stringify(output, null, 2) + "\n");
  } else {
    process.stdout.write(
      `Verify [${jobId}]: consistent=${consistent} objects=${scan.objectsScanned} records=${scan.recordsScanned} unique=${scan.uniqueEventIds} dup=${scan.duplicateInSink} conservation=${conservationOk} aggregate=${aggregateOk}\n` +
        (issues.length ? issues.map((x) => `  - ${x}`).join("\n") + "\n" : ""),
    );
  }

  return consistent ? EXIT_OK : EXIT_INCONSISTENT;
}

async function writeLine(stream: Writable, obj: Record<string, unknown>): Promise<void> {
  const line = JSON.stringify(obj) + "\n";
  if (!stream.write(line)) {
    await new Promise<void>((resolve, reject) => {
      const onDrain = () => {
        stream.off("error", onErr);
        resolve();
      };
      const onErr = (err: Error) => {
        stream.off("drain", onDrain);
        reject(err);
      };
      stream.once("drain", onDrain);
      stream.once("error", onErr);
    });
  }
}

async function cmdDiagnose(rest: string[]): Promise<number> {
  const started = Date.now();
  const flags = parseFlags(
    rest,
    new Set(["--hub", "--objectstore", "--job", "--bucket", "--out", "--format", "--tenant"]),
    new Set(),
  );
  const hubUrl = normalizeBaseUrl(requireFlag(flags, "--hub"));
  const osUrl = normalizeBaseUrl(requireFlag(flags, "--objectstore"));
  const jobId = requireFlag(flags, "--job").trim();
  const bucket = (flags.values.get("--bucket") ?? "streamforge").trim();
  const outTarget = requireFlag(flags, "--out").trim();
  const tenant = parseTenant(flags);
  const hdrs = hubHeaders(tenant);
  parseFormat(flags, new Set(["ndjson"]), "ndjson");

  const [health, job, summary] = await Promise.all([
    httpJson(`${hubUrl}/health`, { headers: hdrs }),
    httpJson(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: hdrs }),
    httpJson(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, { headers: hdrs }),
  ]);

  const isStdout = outTarget === "-";
  const stream: Writable = isStdout
    ? process.stdout
    : fs.createWriteStream(outTarget, { encoding: "utf-8" });

  let totalLines = 0;
  let dlqEmitted = 0;

  try {
    // 1. Header
    await writeLine(stream, {
      type: "header",
      job_id: jobId,
      generated_at: new Date().toISOString().replace(/\.\d{3}Z$/, "Z"),
      job_status: String(job.status ?? "unknown"),
      hub_status: String(health.status ?? "unknown"),
    });
    totalLines += 1;

    // 2. Device summaries
    const aggsRaw = summary.aggregates;
    if (aggsRaw && typeof aggsRaw === "object" && !Array.isArray(aggsRaw)) {
      const aggs = aggsRaw as Record<string, unknown>;
      for (const key of Object.keys(aggs).sort()) {
        const entry = aggs[key];
        if (!entry || typeof entry !== "object" || Array.isArray(entry)) continue;
        const e = entry as Record<string, unknown>;
        await writeLine(stream, {
          type: "device_summary",
          device_id: String(e.device_id ?? ""),
          metric: String(e.metric ?? ""),
          count: getNumber(e, "count"),
          min: getNumber(e, "min"),
          max: getNumber(e, "max"),
          avg: getNumber(e, "avg"),
        });
        totalLines += 1;
      }
    }

    // 3. Stream DLQ pages
    let offset = 0;
    const limit = 200;
    while (true) {
      const page = await httpJson(
        `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq?limit=${limit}&offset=${offset}`,
        { headers: hdrs },
      );
      const items = Array.isArray(page.items) ? page.items : [];
      const total = typeof page.total === "number" ? page.total : items.length;
      for (const item of items) {
        if (!item || typeof item !== "object" || Array.isArray(item)) continue;
        const r = item as Record<string, unknown>;
        await writeLine(stream, {
          type: "dlq_record",
          dlq_id: String(r.dlq_id ?? ""),
          stage: String(r.stage ?? ""),
          error_code: String(r.error_code ?? ""),
          source_file: String(r.source_file ?? ""),
          source_offset: getNumber(r, "source_offset"),
        });
        dlqEmitted += 1;
        totalLines += 1;
      }
      offset += items.length;
      if (items.length === 0 || offset >= total) {
        break;
      }
    }

    // 4. Anomalies (conservation, corrupt frames, streaming object store check)
    let consistent = true;
    const emitAnomaly = async (code: string, message: string): Promise<void> => {
      await writeLine(stream, { type: "anomaly", code, message });
      totalLines += 1;
    };

    const totalRec = getNumber(job, "total_records");
    const validRec = getNumber(job, "valid_records");
    const dupRec = getNumber(job, "duplicate_records");
    const dlqRec = getNumber(job, "dlq_records");
    if (totalRec !== validRec + dupRec + dlqRec) {
      consistent = false;
      await emitAnomaly(
        "CONSERVATION_MISMATCH",
        `total=${totalRec} != valid(${validRec}) + dup(${dupRec}) + dlq(${dlqRec})`,
      );
    }

    const corruptFrames = getNumber(job, "corrupt_frames");
    if (corruptFrames > 0) {
      await emitAnomaly("CORRUPT_FRAMES", `检测到 ${corruptFrames} 个损坏二进制帧`);
    }

    const scan = await streamScanCleanObjects(osUrl, bucket, jobId, {
      sampleLimit: null,
      computeAggregates: false,
    });
    if (scan.duplicateInSink > 0) {
      consistent = false;
      await emitAnomaly("DUPLICATE_IN_SINK", `洁净分片存在 ${scan.duplicateInSink} 条重复记录`);
    }
    if (scan.corruptLines > 0) {
      consistent = false;
      await emitAnomaly("CORRUPT_SINK_LINES", `洁净分片存在 ${scan.corruptLines} 条损坏行`);
    }
    if (validRec > 0 && !scan.hadAnyObject) {
      consistent = false;
      await emitAnomaly("MISSING_CLEAN_OBJECTS", "缺少洁净分片对象");
    }
    if (scan.uniqueEventIds !== validRec) {
      consistent = false;
      await emitAnomaly(
        "UNIQUE_COUNT_MISMATCH",
        `唯一落盘记录数 ${scan.uniqueEventIds} != valid_records ${validRec}`,
      );
    }
    if (job.status === "completed") {
      const hasSummary = await checkObjectExists(osUrl, bucket, `jobs/${jobId}/summary.json`);
      if (!hasSummary) {
        consistent = false;
        await emitAnomaly("MISSING_SUMMARY_OBJECT", "缺少 summary.json 对象");
      }
    }

    // 5. Footer
    const durationMs = Math.max(0, Date.now() - started);
    await writeLine(stream, {
      type: "footer",
      total_lines: totalLines + 1,
      dlq_emitted: dlqEmitted,
      consistent,
      duration_ms: durationMs,
    });
    totalLines += 1;

    if (!isStdout) {
      await new Promise<void>((resolve, reject) => {
        stream.once("error", reject);
        stream.end(() => resolve());
      });
    }
    return EXIT_OK;
  } catch (err) {
    if (!isStdout) {
      stream.destroy();
    }
    throw err;
  }
}

async function main(): Promise<void> {
  const argv = process.argv.slice(2);
  if (argv.length === 0) {
    throw new CliError(EXIT_ARGS, "缺少子命令（支持: status | dlq replay | verify | diagnose）");
  }
  const cmd = argv[0];
  if (cmd === "status") {
    process.exitCode = await cmdStatus(argv.slice(1));
  } else if (cmd === "dlq") {
    if (argv[1] !== "replay") {
      throw new CliError(EXIT_ARGS, `未知 dlq 子命令: ${argv[1] ?? "<空>"}`);
    }
    process.exitCode = await cmdDlqReplay(argv.slice(2));
  } else if (cmd === "verify") {
    process.exitCode = await cmdVerify(argv.slice(1));
  } else if (cmd === "diagnose") {
    process.exitCode = await cmdDiagnose(argv.slice(1));
  } else {
    throw new CliError(EXIT_ARGS, `未知子命令: ${cmd}`);
  }
}

main().catch((err: unknown) => {
  if (err instanceof CliError) {
    console.error(err.message);
    process.exitCode = err.exitCode;
  } else {
    const msg = err instanceof Error ? err.message : String(err);
    console.error(`内部错误: ${msg}`);
    process.exitCode = EXIT_NETWORK;
  }
});
