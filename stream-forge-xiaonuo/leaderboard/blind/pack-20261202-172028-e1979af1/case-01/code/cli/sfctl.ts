#!/usr/bin/env node
/**
 * 模块四：StreamForge 配套运维与诊断命令行工具（Node 24 原生 TypeScript）。
 *
 * 直接运行： node cli/sfctl.ts <子命令> [参数]
 * 子命令： status / dlq replay / verify / diagnose
 * 退出码： 0 成功且一致；2 参数错误；3 status 降级；4 网络/HTTP 异常；5 verify 不一致
 *
 * 仅使用 Node 24 内置模块（全局 fetch / fs / streams / TextDecoder），无外部依赖。
 * 避免需要类型转换的 TS 语法（无 enum / namespace / 参数属性 / 装饰器）。
 */

import { createWriteStream } from "node:fs";

// ---------------------------------------------------------------------------
// 错误类型与通用工具
// ---------------------------------------------------------------------------

class CliError extends Error {
  exitCode: number;
  constructor(message: string, exitCode: number) {
    super(message);
    this.exitCode = exitCode;
  }
}

function usageError(message: string): CliError {
  return new CliError(message, 2);
}

function netError(message: string): CliError {
  return new CliError(message, 4);
}

function trimBase(url: string): string {
  return url.replace(/\/+$/, "");
}

function enc(s: string): string {
  return encodeURIComponent(s);
}

function asNumber(v: any): number {
  const n = typeof v === "number" ? v : Number(v);
  return Number.isFinite(n) ? n : NaN;
}

function usage(): string {
  return [
    "sfctl - StreamForge Hub 运维诊断 CLI (Node 24)",
    "",
    "用法:",
    "  node cli/sfctl.ts status   --hub <HUB_URL> [--tenant <ID>] [--format json|text]",
    "  node cli/sfctl.ts dlq replay --hub <HUB_URL> --job <JOB_ID> [--tenant <ID>] [--error-code <CODE>] " +
      "[--stage <STAGE>] [--dry-run] [--fix '<JSON>'] [--format json|text]",
    "  node cli/sfctl.ts verify   --hub <HUB_URL> --objectstore <OS_URL> --job <JOB_ID> [--tenant <ID>] " +
      "[--bucket streamforge] [--sample <N>] [--full] [--format json|text]",
    "  node cli/sfctl.ts diagnose --hub <HUB_URL> --objectstore <OS_URL> --job <JOB_ID> [--tenant <ID>] " +
      "[--bucket streamforge] --out <FILE|-> [--format ndjson]",
    "",
    "退出码: 0 成功/一致  2 参数错误  3 status 降级  4 网络/HTTP 异常  5 verify 不一致",
  ].join("\n");
}

// ---------------------------------------------------------------------------
// 参数解析
// ---------------------------------------------------------------------------

interface ParsedFlags {
  flags: Map<string, string | true>;
  positionals: string[];
}

function parseFlags(tokens: string[], boolFlags: string[], allowed: string[]): ParsedFlags {
  const flags = new Map<string, string | true>();
  const positionals: string[] = [];
  for (let i = 0; i < tokens.length; i++) {
    const token = tokens[i];
    if (!token.startsWith("--")) {
      positionals.push(token);
      continue;
    }
    let name = token.slice(2);
    let value: string | undefined;
    const eq = name.indexOf("=");
    if (eq >= 0) {
      value = name.slice(eq + 1);
      name = name.slice(0, eq);
    }
    if (name === "") {
      throw usageError(`非法参数: ${token}`);
    }
    if (!allowed.includes(name)) {
      throw usageError(`未知参数: --${name}`);
    }
    if (boolFlags.includes(name)) {
      if (value !== undefined) {
        throw usageError(`参数 --${name} 不接受取值`);
      }
      flags.set(name, true);
    } else {
      if (value === undefined) {
        const next = tokens[i + 1];
        if (next === undefined || next.startsWith("--")) {
          throw usageError(`参数 --${name} 缺少取值`);
        }
        value = next;
        i++;
      }
      flags.set(name, value);
    }
  }
  return { flags, positionals };
}

function getString(flags: Map<string, string | true>, name: string): string | undefined {
  const v = flags.get(name);
  if (v === undefined) return undefined;
  if (v === true) throw usageError(`参数 --${name} 需要取值`);
  return v;
}

function requireString(flags: Map<string, string | true>, name: string): string {
  const v = getString(flags, name);
  if (v === undefined || v === "") {
    throw usageError(`缺少必填参数 --${name}`);
  }
  return v;
}

function parseFormat(
  flags: Map<string, string | true>,
  allowedFormats: string[],
  def: string,
): string {
  const raw = getString(flags, "format");
  if (raw === undefined) return def;
  if (!allowedFormats.includes(raw)) {
    throw usageError(`--format 非法值: ${raw} (允许: ${allowedFormats.join("|")})`);
  }
  return raw;
}

function parsePositiveInt(raw: string | undefined, name: string): number | null {
  if (raw === undefined) return null;
  if (!/^\d+$/.test(raw)) {
    throw usageError(`--${name} 需要正整数，收到: ${raw}`);
  }
  const n = Number(raw);
  if (!Number.isSafeInteger(n) || n <= 0) {
    throw usageError(`--${name} 需要正整数，收到: ${raw}`);
  }
  return n;
}

function tenantHeaders(flags: Map<string, string | true>): Record<string, string> {
  const t = getString(flags, "tenant");
  return t ? { "X-Tenant-ID": t } : {};
}

// ---------------------------------------------------------------------------
// HTTP 工具
// ---------------------------------------------------------------------------

async function fetchJson(
  url: string,
  init?: RequestInit,
  timeoutMs = 10000,
): Promise<any> {
  let res: Response;
  try {
    res = await fetch(url, { ...(init || {}), signal: AbortSignal.timeout(timeoutMs) });
  } catch (e: any) {
    throw netError(`请求失败 ${url}: ${e?.message || e}`);
  }
  const text = await res.text().catch(() => "");
  if (!res.ok) {
    let detail = text.trim();
    try {
      const parsed = JSON.parse(text);
      if (parsed && parsed.error) {
        detail = `${parsed.error.code || res.status}: ${parsed.error.message || ""}`.trim();
      }
    } catch {
      /* keep raw text */
    }
    throw netError(`HTTP ${res.status} ${url}${detail ? " - " + detail : ""}`);
  }
  if (!text.trim()) return {};
  try {
    return JSON.parse(text);
  } catch {
    throw netError(`响应不是合法 JSON: ${url}`);
  }
}

/**
 * 拉取对象内容响应。404 返回 null（供 verify 判定 missing object），
 * 其他非 2xx 或网络异常抛出 exit 4。
 */
async function fetchObject(url: string, timeoutMs = 120000): Promise<Response | null> {
  let res: Response;
  try {
    res = await fetch(url, { signal: AbortSignal.timeout(timeoutMs) });
  } catch (e: any) {
    throw netError(`对象存储请求失败 ${url}: ${e?.message || e}`);
  }
  if (res.status === 404) {
    try {
      await res.arrayBuffer();
    } catch {
      /* ignore */
    }
    return null;
  }
  if (!res.ok) {
    const t = await res.text().catch(() => "");
    throw netError(`对象读取 HTTP ${res.status} ${url}${t ? " - " + t.trim() : ""}`);
  }
  return res;
}

function objectUrl(os: string, bucket: string, key: string): string {
  const encKey = key.split("/").map(enc).join("/");
  return `${os}/buckets/${enc(bucket)}/objects/${encKey}`;
}

/** 将响应体按行增量切分（UTF-8 跨块安全）。 */
async function* readLines(res: Response): AsyncGenerator<string> {
  const body = res.body as any;
  const decoder = new TextDecoder("utf-8");
  if (!body) {
    const text = await res.text();
    for (const line of text.split(/\r?\n/)) yield line;
    return;
  }
  let buffer = "";
  for await (const chunk of body) {
    buffer += decoder.decode(chunk as Uint8Array, { stream: true });
    let idx = buffer.indexOf("\n");
    while (idx >= 0) {
      let line = buffer.slice(0, idx);
      if (line.endsWith("\r")) line = line.slice(0, -1);
      yield line;
      buffer = buffer.slice(idx + 1);
      idx = buffer.indexOf("\n");
    }
  }
  buffer += decoder.decode();
  if (buffer.length > 0) {
    if (buffer.endsWith("\r")) buffer = buffer.slice(0, -1);
    yield buffer;
  }
}

// ---------------------------------------------------------------------------
// 洁净对象扫描（verify / diagnose 共用）
// ---------------------------------------------------------------------------

interface AggregateEntry {
  count: number;
  sum: number;
}

interface ScanOptions {
  os: string;
  bucket: string;
  job: string;
  sampleLimit: number | null;
  wantAggregates: boolean;
}

interface ScanResult {
  objects_scanned: number;
  records_scanned: number;
  unique_event_ids: number;
  duplicate_count: number;
  corrupt_lines: number;
  missing_objects: number;
  aggregates: Map<string, AggregateEntry>;
  issues: string[];
}

async function scanCleanObjects(opts: ScanOptions): Promise<ScanResult> {
  const prefix = `jobs/${opts.job}/clean/`;
  const pageLimit = 200;
  const seen = new Set<string>();
  const aggregates = new Map<string, AggregateEntry>();
  const issues: string[] = [];
  let objects_scanned = 0;
  let records_scanned = 0;
  let duplicate_count = 0;
  let corrupt_lines = 0;
  let missing_objects = 0;
  let offset = 0;
  let done = false;
  const sampleLimit = opts.sampleLimit;

  while (!done) {
    const listUrl =
      `${opts.os}/buckets/${enc(opts.bucket)}/objects` +
      `?prefix=${enc(prefix)}&limit=${pageLimit}&offset=${offset}`;
    const page = await fetchJson(listUrl);
    const objects: any[] = Array.isArray(page.objects)
      ? page.objects
      : Array.isArray(page.items)
        ? page.items
        : [];
    const total = typeof page.total === "number" ? page.total : objects.length;

    for (const obj of objects) {
      if (done) break;
      const key = String(obj && obj.key !== undefined ? obj.key : "");
      if (!key) continue;
      if (!key.startsWith(prefix)) continue;
      const res = await fetchObject(objectUrl(opts.os, opts.bucket, key));
      objects_scanned++;
      if (res === null) {
        missing_objects++;
        issues.push(`missing object: ${key}`);
        continue;
      }
      for await (const rawLine of readLines(res)) {
        const line = rawLine.trim();
        if (!line) continue;
        let rec: any;
        try {
          rec = JSON.parse(line);
        } catch {
          corrupt_lines++;
          issues.push(`corrupt line in ${key}`);
          continue;
        }
        if (rec === null || typeof rec !== "object" || Array.isArray(rec)) {
          corrupt_lines++;
          issues.push(`corrupt record (not object) in ${key}`);
          continue;
        }
        records_scanned++;
        const eid = rec.event_id;
        if (typeof eid === "string" && eid.trim().length > 0) {
          if (seen.has(eid)) {
            duplicate_count++;
          } else {
            seen.add(eid);
          }
        } else {
          issues.push(`record missing event_id in ${key}`);
        }
        if (opts.wantAggregates) {
          const dev = rec.device_id === undefined ? "" : String(rec.device_id);
          const metric = rec.metric === undefined ? "" : String(rec.metric);
          const aggKey = `${dev}::${metric}`;
          const val = asNumber(rec.value);
          let entry = aggregates.get(aggKey);
          if (!entry) {
            entry = { count: 0, sum: 0 };
            aggregates.set(aggKey, entry);
          }
          entry.count += 1;
          if (Number.isFinite(val)) entry.sum += val;
        }
        if (sampleLimit !== null && records_scanned >= sampleLimit) {
          done = true;
          break;
        }
      }
      if (sampleLimit !== null && records_scanned >= sampleLimit) {
        done = true;
      }
    }

    if (done) break;
    offset += pageLimit;
    if (objects.length < pageLimit) break;
    if (offset >= total) break;
    if (objects.length === 0) break;
  }

  return {
    objects_scanned,
    records_scanned,
    unique_event_ids: seen.size,
    duplicate_count,
    corrupt_lines,
    missing_objects,
    aggregates,
    issues,
  };
}

function readConservation(
  summary: any,
  job: any,
): { total: number; valid: number; duplicate: number; dlq: number; ok: boolean } {
  const cons = (summary && summary.conservation) || {};
  const total = asNumber(cons.total_records !== undefined ? cons.total_records : job?.total_records);
  const valid = asNumber(cons.valid_records !== undefined ? cons.valid_records : job?.valid_records);
  const duplicate = asNumber(
    cons.duplicate_records !== undefined ? cons.duplicate_records : job?.duplicate_records,
  );
  const dlq = asNumber(cons.dlq_records !== undefined ? cons.dlq_records : job?.dlq_records);
  const balancedFlag = cons.balanced;
  const equation = total === valid + duplicate + dlq;
  const ok = Number.isFinite(total) && Number.isFinite(valid) && equation && balancedFlag !== false;
  return { total, valid, duplicate, dlq, ok };
}

function compareAggregates(
  summary: any,
  computed: Map<string, AggregateEntry>,
): { ok: boolean; issues: string[] } {
  const issues: string[] = [];
  const summaryAgg = (summary && summary.aggregates) || {};
  const keys = new Set<string>([...Object.keys(summaryAgg), ...computed.keys()]);
  let ok = true;
  for (const key of keys) {
    const s = summaryAgg[key];
    const c = computed.get(key);
    if (!s) {
      ok = false;
      issues.push(`aggregate present in sink but missing in /summary: ${key}`);
      continue;
    }
    if (!c) {
      ok = false;
      issues.push(`aggregate present in /summary but missing in sink: ${key}`);
      continue;
    }
    const sc = asNumber(s.count);
    const ss = asNumber(s.sum);
    if (sc !== c.count) {
      ok = false;
      issues.push(`aggregate count mismatch ${key}: summary=${sc} actual=${c.count}`);
    }
    if (!(Math.abs(ss - c.sum) <= 1e-3)) {
      ok = false;
      issues.push(`aggregate sum mismatch ${key}: summary=${ss} actual=${c.sum}`);
    }
  }
  return { ok, issues };
}

// ---------------------------------------------------------------------------
// status
// ---------------------------------------------------------------------------

function componentOk(v: any): boolean {
  if (typeof v === "string") return v === "ok";
  if (v && typeof v === "object") return v.status === "ok";
  return false;
}

async function runStatus(tokens: string[]): Promise<number> {
  const { flags } = parseFlags(tokens, ["help"], ["hub", "format", "tenant", "help"]);
  if (flags.has("help")) {
    process.stdout.write(usage() + "\n");
    return 0;
  }
  const hub = trimBase(requireString(flags, "hub"));
  const format = parseFormat(flags, ["json", "text"], "text");

  const health = await fetchJson(`${hub}/health`, { headers: tenantHeaders(flags) });
  const metrics = await fetchJson(`${hub}/api/v1/metrics`, { headers: tenantHeaders(flags) });

  let degraded = false;
  if (!health || health.status !== "ok") degraded = true;
  const components = (health && health.components) || {};
  for (const name of Object.keys(components)) {
    if (!componentOk(components[name])) degraded = true;
  }

  if (format === "json") {
    process.stdout.write(JSON.stringify({ health, metrics }, null, 2) + "\n");
  } else {
    const lines: string[] = [];
    lines.push(`Hub 健康状态: ${health?.status ?? "unknown"}`);
    if (typeof health?.uptime_sec === "number") {
      lines.push(`运行时长: ${health.uptime_sec.toFixed(1)} s`);
    }
    const compStr = Object.keys(components)
      .map((k) => `${k}=${typeof components[k] === "string" ? components[k] : components[k]?.status}`)
      .join(" ");
    lines.push(`组件状态: ${compStr || "(无)"}`);
    lines.push(
      `作业指标: queue_depth=${metrics?.queue_depth ?? "?"}/${metrics?.queue_capacity ?? "?"} ` +
        `active=${metrics?.active_jobs ?? "?"} completed=${metrics?.completed_jobs ?? "?"} ` +
        `failed=${metrics?.failed_jobs ?? "?"}`,
    );
    if (degraded) lines.push("=> 状态: DEGRADED / 存在异常组件");
    else lines.push("=> 状态: HEALTHY");
    process.stdout.write(lines.join("\n") + "\n");
  }

  return degraded ? 3 : 0;
}

// ---------------------------------------------------------------------------
// dlq replay
// ---------------------------------------------------------------------------

function parseFix(raw: string): Record<string, any> {
  let parsed: any;
  try {
    parsed = JSON.parse(raw);
  } catch (e: any) {
    throw usageError(`--fix 不是合法 JSON: ${e?.message || e}`);
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw usageError("--fix 必须是 JSON 对象");
  }
  return parsed as Record<string, any>;
}

async function runDlqReplay(tokens: string[]): Promise<number> {
  const { flags } = parseFlags(
    tokens,
    ["dry-run", "help"],
    ["hub", "job", "error-code", "stage", "dry-run", "fix", "format", "tenant", "help"],
  );
  if (flags.has("help")) {
    process.stdout.write(usage() + "\n");
    return 0;
  }
  const hub = trimBase(requireString(flags, "hub"));
  const job = requireString(flags, "job");
  const format = parseFormat(flags, ["json", "text"], "json");

  const errorCode = getString(flags, "error-code");
  const stage = getString(flags, "stage");
  const dryRun = flags.get("dry-run") === true;
  const fixRaw = getString(flags, "fix");

  const body: Record<string, any> = {};
  if (errorCode !== undefined) body.error_code = errorCode;
  if (stage !== undefined) body.stage = stage;
  if (dryRun) body.dry_run = true;
  if (fixRaw !== undefined) body.override_fixes = parseFix(fixRaw);

  const result = await fetchJson(`${hub}/api/v1/jobs/${enc(job)}/dlq/replay`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...tenantHeaders(flags) },
    body: JSON.stringify(body),
  });

  if (format === "json") {
    process.stdout.write(JSON.stringify(result, null, 2) + "\n");
  } else {
    process.stdout.write(
      [
        `DLQ 重放结果 (job=${job}):`,
        `  matched=${result?.matched ?? 0} replayed=${result?.replayed ?? 0}`,
        `  resolved=${result?.resolved ?? 0} still_failed=${result?.still_failed ?? 0}`,
        `  skipped_already_replayed=${result?.skipped_already_replayed ?? 0}`,
        `  dry_run=${result?.dry_run ?? dryRun}`,
      ].join("\n") + "\n",
    );
  }
  return 0;
}

// ---------------------------------------------------------------------------
// verify
// ---------------------------------------------------------------------------

async function runVerify(tokens: string[]): Promise<number> {
  const { flags } = parseFlags(
    tokens,
    ["full", "help"],
    ["hub", "objectstore", "job", "bucket", "sample", "full", "format", "tenant", "help"],
  );
  if (flags.has("help")) {
    process.stdout.write(usage() + "\n");
    return 0;
  }
  const hub = trimBase(requireString(flags, "hub"));
  const os = trimBase(requireString(flags, "objectstore"));
  const job = requireString(flags, "job");
  const bucket = getString(flags, "bucket") ?? "streamforge";
  const full = flags.get("full") === true;
  const format = parseFormat(flags, ["json", "text"], "json");
  const sampleRaw = getString(flags, "sample");
  const sample = parsePositiveInt(sampleRaw, "sample");

  // 注意：--sample N 且未指定 --full => 抽样模式；否则为全量核验模式。
  const sampleMode = sample !== null && !full;

  const jobStatus = await fetchJson(`${hub}/api/v1/jobs/${enc(job)}`, { headers: tenantHeaders(flags) });
  const summary = await fetchJson(`${hub}/api/v1/jobs/${enc(job)}/summary`, { headers: tenantHeaders(flags) });

  const cons = readConservation(summary, jobStatus);
  const conservation_ok = cons.ok;

  const scan = await scanCleanObjects({
    os,
    bucket,
    job,
    sampleLimit: sampleMode ? sample : null,
    wantAggregates: full && !sampleMode,
  });

  const issues = [...scan.issues];
  let aggregate_ok = true;

  let countMatches = true;
  if (!sampleMode) {
    countMatches = scan.unique_event_ids === cons.valid && Number.isFinite(cons.valid);
    if (!countMatches) {
      issues.push(
        `unique record count mismatch: objectstore=${scan.unique_event_ids} valid_records=${cons.valid}`,
      );
    }
  }

  if (full && !sampleMode) {
    const cmp = compareAggregates(summary, scan.aggregates);
    aggregate_ok = cmp.ok;
    for (const i of cmp.issues) issues.push(i);
  }

  if (!conservation_ok) {
    issues.push(
      `conservation broken: total=${cons.total} valid=${cons.valid} ` +
        `duplicate=${cons.duplicate} dlq=${cons.dlq}`,
    );
  }
  if (scan.duplicate_count > 0) {
    issues.push(`duplicate event_id in sink: ${scan.duplicate_count}`);
  }

  const duplicate_in_sink = scan.duplicate_count > 0;
  let consistent =
    conservation_ok &&
    scan.duplicate_count === 0 &&
    scan.corrupt_lines === 0 &&
    scan.missing_objects === 0 &&
    countMatches &&
    aggregate_ok;

  const output = {
    consistent,
    job_id: job,
    objects_scanned: scan.objects_scanned,
    records_scanned: scan.records_scanned,
    unique_event_ids: scan.unique_event_ids,
    duplicate_in_sink,
    duplicate_event_id_count: scan.duplicate_count,
    conservation_ok,
    aggregate_ok,
    issues,
  };

  if (format === "json") {
    process.stdout.write(JSON.stringify(output, null, 2) + "\n");
  } else {
    const lines = [
      `Verify 结果 (job=${job})`,
      `  一致性: ${consistent ? "PASS" : "FAIL"}`,
      `  对象数/记录数: ${scan.objects_scanned} / ${scan.records_scanned}`,
      `  唯一 event_id: ${scan.unique_event_ids}  重复: ${scan.duplicate_count}`,
      `  账目守恒: ${conservation_ok ? "ok" : "broken"}  聚合: ${aggregate_ok ? "ok" : "deviation"}`,
    ];
    if (issues.length) {
      lines.push("  issues:");
      for (const i of issues) lines.push(`    - ${i}`);
    }
    process.stdout.write(lines.join("\n") + "\n");
  }

  return consistent ? 0 : 5;
}

// ---------------------------------------------------------------------------
// diagnose
// ---------------------------------------------------------------------------

interface LineSink {
  write(line: string): Promise<void>;
  end(): Promise<void>;
}

function makeLineSink(target: string): LineSink {
  if (target === "-") {
    return {
      async write(line: string): Promise<void> {
        await new Promise<void>((resolve, reject) => {
          const ok = process.stdout.write(line, (err) => {
            if (err) reject(err);
          });
          if (ok) resolve();
          else process.stdout.once("drain", () => resolve());
        });
      },
      async end(): Promise<void> {
        /* stdout 由进程自然刷新 */
      },
    };
  }
  const stream = createWriteStream(target, { encoding: "utf8" });
  return {
    async write(line: string): Promise<void> {
      await new Promise<void>((resolve, reject) => {
        const ok = stream.write(line, (err) => {
          if (err) reject(err);
        });
        if (ok) resolve();
        else stream.once("drain", () => resolve());
      });
    },
    async end(): Promise<void> {
      await new Promise<void>((resolve, reject) => {
        stream.once("error", reject);
        stream.end(() => resolve());
      });
    },
  };
}

async function runDiagnose(tokens: string[]): Promise<number> {
  const started = Date.now();
  const { flags } = parseFlags(
    tokens,
    ["help"],
    ["hub", "objectstore", "job", "bucket", "out", "format", "tenant", "help"],
  );
  if (flags.has("help")) {
    process.stdout.write(usage() + "\n");
    return 0;
  }
  const hub = trimBase(requireString(flags, "hub"));
  const os = trimBase(requireString(flags, "objectstore"));
  const job = requireString(flags, "job");
  const bucket = getString(flags, "bucket") ?? "streamforge";
  const out = requireString(flags, "out");
  parseFormat(flags, ["ndjson"], "ndjson");

  const sink = makeLineSink(out);
  let lineCount = 0;
  let dlqEmitted = 0;
  const emit = async (obj: any): Promise<void> => {
    await sink.write(JSON.stringify(obj) + "\n");
    lineCount++;
  };

  try {
    const jobStatus = await fetchJson(`${hub}/api/v1/jobs/${enc(job)}`, { headers: tenantHeaders(flags) });
    const summary = await fetchJson(`${hub}/api/v1/jobs/${enc(job)}/summary`, { headers: tenantHeaders(flags) });

    let hubStatus = jobStatus?.status ?? "unknown";
    try {
      const health = await fetchJson(`${hub}/health`, { headers: tenantHeaders(flags) });
      if (health && typeof health.status === "string") hubStatus = health.status;
    } catch {
      /* health 查询失败不致命，保留 job 状态 */
    }

    // 1) header
    await emit({
      type: "header",
      job_id: job,
      generated_at: new Date().toISOString(),
      job_status: jobStatus?.status ?? "unknown",
      hub_status: hubStatus,
    });

    // 2) device_summary (from /summary aggregates)
    const aggregates = (summary && summary.aggregates) || {};
    for (const key of Object.keys(aggregates)) {
      const a = aggregates[key] || {};
      await emit({
        type: "device_summary",
        device_id: a.device_id ?? (typeof key === "string" ? key.split("::")[0] : ""),
        metric: a.metric ?? (typeof key === "string" ? key.split("::")[1] : ""),
        count: asNumber(a.count),
        min: asNumber(a.min),
        max: asNumber(a.max),
        avg: asNumber(a.avg),
      });
    }

    // 3) dlq_record（分页直到取完）
    const dlqLimit = 200;
    let dlqOffset = 0;
    while (true) {
      const page = await fetchJson(
        `${hub}/api/v1/jobs/${enc(job)}/dlq?limit=${dlqLimit}&offset=${dlqOffset}`,
        { headers: tenantHeaders(flags) },
      );
      const items: any[] = Array.isArray(page.items)
        ? page.items
        : Array.isArray(page.dlq)
          ? page.dlq
          : [];
      const total = typeof page.total === "number" ? page.total : dlqOffset + items.length;
      for (const item of items) {
        await emit({
          type: "dlq_record",
          dlq_id: item.dlq_id,
          stage: item.stage,
          error_code: item.error_code,
          source_file: item.source_file,
          source_offset: item.source_offset,
        });
        dlqEmitted++;
      }
      dlqOffset += dlqLimit;
      if (items.length === 0) break;
      if (items.length < dlqLimit) break;
      if (dlqOffset >= total) break;
    }

    // 4) anomaly —— 扫描洁净对象以发现落盘重复/损坏行，并结合 summary 守恒与 job 损坏帧
    const scan = await scanCleanObjects({
      os,
      bucket,
      job,
      sampleLimit: null,
      wantAggregates: false,
    });
    const cons = readConservation(summary, jobStatus);

    if (!cons.ok) {
      await emit({
        type: "anomaly",
        code: "CONSERVATION_BROKEN",
        message: `账目不守恒: total=${cons.total} valid=${cons.valid} duplicate=${cons.duplicate} dlq=${cons.dlq}`,
      });
    }
    if (scan.duplicate_count > 0) {
      await emit({
        type: "anomaly",
        code: "SINK_DUPLICATES",
        message: `洁净落盘发现 ${scan.duplicate_count} 条重复 event_id`,
      });
    }
    if (scan.corrupt_lines > 0) {
      await emit({
        type: "anomaly",
        code: "CORRUPT_LINES",
        message: `洁净落盘发现 ${scan.corrupt_lines} 条损坏 NDJSON 行`,
      });
    }
    if (scan.missing_objects > 0) {
      await emit({
        type: "anomaly",
        code: "MISSING_OBJECTS",
        message: `列表中存在 ${scan.missing_objects} 个缺失对象`,
      });
    }
    const corruptFrames = asNumber(jobStatus?.corrupt_frames);
    if (Number.isFinite(corruptFrames) && corruptFrames > 0) {
      await emit({
        type: "anomaly",
        code: "CORRUPT_FRAMES",
        message: `输入解析发现 ${corruptFrames} 个损坏帧`,
      });
    }
    if (Number.isFinite(cons.valid) && scan.unique_event_ids !== cons.valid) {
      await emit({
        type: "anomaly",
        code: "COUNT_MISMATCH",
        message: `对象存储唯一记录数 ${scan.unique_event_ids} 与 valid_records ${cons.valid} 不一致`,
      });
    }

    // 5) footer
    const consistent =
      cons.ok &&
      scan.duplicate_count === 0 &&
      scan.corrupt_lines === 0 &&
      scan.missing_objects === 0 &&
      (!Number.isFinite(cons.valid) || scan.unique_event_ids === cons.valid);

    await emit({
      type: "footer",
      total_lines: lineCount + 1,
      dlq_emitted: dlqEmitted,
      consistent,
      duration_ms: Date.now() - started,
    });
  } finally {
    await sink.end();
  }

  return 0;
}

// ---------------------------------------------------------------------------
// 入口
// ---------------------------------------------------------------------------

async function main(argv: string[]): Promise<number> {
  if (argv.length === 0) {
    process.stderr.write(usage() + "\n");
    return 2;
  }
  const command = argv[0];
  if (command === "--help" || command === "-h" || command === "help") {
    process.stdout.write(usage() + "\n");
    return 0;
  }
  if (command === "status") {
    return runStatus(argv.slice(1));
  }
  if (command === "dlq") {
    const sub = argv[1];
    if (sub !== "replay") {
      throw usageError(`未知 dlq 子命令: ${sub ?? "<空>"} (仅支持 replay)`);
    }
    return runDlqReplay(argv.slice(2));
  }
  if (command === "verify") {
    return runVerify(argv.slice(1));
  }
  if (command === "diagnose") {
    return runDiagnose(argv.slice(1));
  }
  throw usageError(`未知子命令: ${command}`);
}

main(process.argv.slice(2))
  .then((code) => {
    process.exitCode = code;
  })
  .catch((err: any) => {
    const code = err instanceof CliError ? err.exitCode : 1;
    const msg = err && err.message ? err.message : String(err);
    process.stderr.write(`sfctl: ${msg}\n`);
    if (code === 2) {
      process.stderr.write(usage() + "\n");
    }
    process.exitCode = code;
  });
