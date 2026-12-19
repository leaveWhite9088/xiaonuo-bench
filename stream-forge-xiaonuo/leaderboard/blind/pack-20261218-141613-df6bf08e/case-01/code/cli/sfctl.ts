#!/usr/bin/env node
/**
 * 模块四：StreamForge Hub 配套运维与诊断命令行工具（Node 24 原生 TypeScript，零编译零依赖）。
 *
 * 子命令：status / dlq replay / verify / diagnose
 * 退出码：0 成功且一致 · 2 参数非法 · 3 检测到降级 · 4 网络/HTTP 异常 · 5 核验不一致
 */
import { createWriteStream, WriteStream } from "node:fs";
import { once } from "node:events";

const EXIT_OK = 0;
const EXIT_USAGE = 2;
const EXIT_DEGRADED = 3;
const EXIT_NETWORK = 4;
const EXIT_INCONSISTENT = 5;

type Dict = Record<string, any>;

class UsageError extends Error {}
class NetworkError extends Error {}

interface ParsedArgs {
  command: string;
  sub?: string;
  flags: Dict;
  positional: string[];
}

const KNOWN_FLAGS = new Set([
  "hub",
  "objectstore",
  "job",
  "bucket",
  "format",
  "sample",
  "full",
  "out",
  "error-code",
  "stage",
  "dry-run",
  "fix",
  "tenant",
  "help",
]);

function parseArgs(argv: string[]): ParsedArgs {
  const [command = "", second] = argv;
  let sub: string | undefined;
  let rest = argv.slice(1);
  if (command === "dlq") {
    sub = second;
    rest = argv.slice(2);
  }
  const flags: Dict = {};
  const positional: string[] = [];
  for (let i = 0; i < rest.length; i++) {
    const tok = rest[i];
    if (tok.startsWith("--")) {
      const name = tok.slice(2);
      if (!KNOWN_FLAGS.has(name)) {
        throw new UsageError(`未知参数: ${tok}`);
      }
      if (name === "full" || name === "dry-run" || name === "help") {
        flags[name] = true;
        continue;
      }
      const value = rest[i + 1];
      if (value === undefined || value.startsWith("--")) {
        throw new UsageError(`参数 ${tok} 缺少取值`);
      }
      flags[name] = value;
      i++;
    } else {
      positional.push(tok);
    }
  }
  return { command, sub, flags, positional };
}

function requireFlag(args: ParsedArgs, name: string): string {
  const value = args.flags[name];
  if (typeof value !== "string" || !value.trim()) {
    throw new UsageError(`缺少必填参数 --${name}`);
  }
  return value.trim();
}

function optionalFlag(args: ParsedArgs, name: string): string | undefined {
  const value = args.flags[name];
  return typeof value === "string" && value.trim() ? value.trim() : undefined;
}

function parseFormat(args: ParsedArgs): "json" | "text" {
  const fmt = optionalFlag(args, "format") ?? "text";
  if (fmt !== "json" && fmt !== "text" && fmt !== "ndjson") {
    throw new UsageError(`非法 --format: ${fmt}`);
  }
  if (fmt === "ndjson") return "text";
  return fmt;
}

function normalizeBase(url: string): string {
  return url.replace(/\/+$/, "");
}

function tenantHeaders(args: ParsedArgs, extra: Dict = {}): Dict {
  const tenant = optionalFlag(args, "tenant") ?? "default";
  if (!/^[A-Za-z0-9._-]{1,64}$/.test(tenant)) {
    throw new UsageError(`非法 --tenant: ${tenant}`);
  }
  return { "X-Tenant-ID": tenant, ...extra };
}

async function httpJson(
  method: string,
  url: string,
  body?: unknown,
  timeoutMs = 15000,
  headers: Dict = {},
): Promise<{ status: number; data: Dict }> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const hdrs: Dict = { ...headers };
    if (body !== undefined) hdrs["Content-Type"] = "application/json";
    const resp = await fetch(url, {
      method,
      headers: hdrs,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal,
    });
    const text = await resp.text();
    let data: Dict = {};
    if (text.trim()) {
      try {
        data = JSON.parse(text);
      } catch {
        data = { raw: text };
      }
    }
    return { status: resp.status, data };
  } catch (err) {
    throw new NetworkError(`${method} ${url} 失败: ${(err as Error).message}`);
  } finally {
    clearTimeout(timer);
  }
}

/** 流式逐行读取 NDJSON 对象（避免大对象整块缓冲）。 */
async function* streamLines(url: string, timeoutMs = 60000): AsyncGenerator<string> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(url, { signal: controller.signal });
    if (resp.status !== 200) {
      throw new NetworkError(`GET ${url} 返回 HTTP ${resp.status}`);
    }
    if (!resp.body) return;
    const decoder = new TextDecoder("utf-8");
    let pending = "";
    for await (const chunk of resp.body as unknown as AsyncIterable<Uint8Array>) {
      pending += decoder.decode(chunk, { stream: true });
      let idx = pending.indexOf("\n");
      while (idx >= 0) {
        const line = pending.slice(0, idx);
        pending = pending.slice(idx + 1);
        if (line.trim()) yield line;
        idx = pending.indexOf("\n");
      }
    }
    pending += decoder.decode();
    if (pending.trim()) yield pending;
  } catch (err) {
    if (err instanceof NetworkError) throw err;
    throw new NetworkError(`流式读取失败: ${(err as Error).message}`);
  } finally {
    clearTimeout(timer);
  }
}

async function listCleanObjects(osUrl: string, bucket: string, jobId: string): Promise<Dict[]> {
  const prefix = `jobs/${jobId}/clean/`;
  const objects: Dict[] = [];
  let offset = 0;
  const limit = 1000;
  for (;;) {
    const url = `${osUrl}/buckets/${encodeURIComponent(bucket)}/objects?prefix=${encodeURIComponent(prefix)}&limit=${limit}&offset=${offset}`;
    const { status, data } = await httpJson("GET", url);
    if (status !== 200) throw new NetworkError(`列举对象失败 HTTP ${status}`);
    const items: Dict[] = Array.isArray(data.objects) ? data.objects : [];
    objects.push(...items);
    offset += items.length;
    if (items.length < limit || offset >= Number(data.total ?? 0)) break;
  }
  objects.sort((a, b) => String(a.key).localeCompare(String(b.key)));
  return objects;
}

// ------------------------------ status ------------------------------
async function cmdStatus(args: ParsedArgs): Promise<number> {
  const hub = normalizeBase(requireFlag(args, "hub"));
  const format = parseFormat(args);
  const health = await httpJson("GET", `${hub}/health`, undefined, 8000, tenantHeaders(args));
  if (health.status >= 500) throw new NetworkError(`Hub /health 返回 HTTP ${health.status}`);
  const metrics = await httpJson("GET", `${hub}/api/v1/metrics`, undefined, 8000, tenantHeaders(args));
  if (metrics.status !== 200) throw new NetworkError(`Hub /api/v1/metrics 返回 HTTP ${metrics.status}`);

  const h = health.data;
  const components: Dict = h.components ?? {};
  const abnormal = Object.entries(components).filter(([, v]) => v !== "ok");
  const degraded = h.status !== "ok" || abnormal.length > 0;

  if (format === "json") {
    process.stdout.write(JSON.stringify({ health: h, metrics: metrics.data }, null, 2) + "\n");
  } else {
    const lines = [
      `Hub 状态     : ${h.status}`,
      `运行时长     : ${Number(h.uptime_sec ?? 0).toFixed(1)}s`,
      `组件         : ${Object.entries(components).map(([k, v]) => `${k}=${v}`).join(", ") || "-"}`,
      `队列深度     : ${metrics.data.queue_depth ?? "-"} / ${metrics.data.queue_capacity ?? "-"}`,
      `活动作业     : ${metrics.data.active_jobs ?? "-"}  完成: ${metrics.data.completed_jobs ?? "-"}  失败: ${metrics.data.failed_jobs ?? "-"}`,
      `降级模式     : ${metrics.data.degraded_mode ? "是" : "否"}`,
    ];
    for (const [name, stage] of Object.entries((metrics.data.stages ?? {}) as Dict)) {
      lines.push(`  阶段 ${name.padEnd(14)} processed=${(stage as Dict).processed} inflight=${(stage as Dict).inflight}`);
    }
    process.stdout.write(lines.join("\n") + "\n");
  }
  return degraded ? EXIT_DEGRADED : EXIT_OK;
}

// --------------------------- dlq replay ---------------------------
async function cmdDlqReplay(args: ParsedArgs): Promise<number> {
  if (args.sub !== "replay") {
    throw new UsageError("dlq 子命令仅支持 replay");
  }
  const hub = normalizeBase(requireFlag(args, "hub"));
  const job = requireFlag(args, "job");
  const format = parseFormat(args);
  const body: Dict = {};
  const errorCode = optionalFlag(args, "error-code");
  const stage = optionalFlag(args, "stage");
  if (errorCode) body.error_code = errorCode;
  if (stage) body.stage = stage;
  if (args.flags["dry-run"]) body.dry_run = true;
  const fixRaw = optionalFlag(args, "fix");
  if (fixRaw !== undefined) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(fixRaw);
    } catch {
      throw new UsageError("--fix 不是合法 JSON");
    }
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new UsageError("--fix 必须是 JSON 对象");
    }
    body.override_fixes = parsed;
  }
  const { status, data } = await httpJson(
    "POST",
    `${hub}/api/v1/jobs/${encodeURIComponent(job)}/dlq/replay`,
    body,
    60000,
    tenantHeaders(args),
  );
  if (status >= 500) throw new NetworkError(`重放接口返回 HTTP ${status}`);
  if (status >= 400) {
    throw new NetworkError(`重放被拒绝 HTTP ${status}: ${JSON.stringify(data.error ?? data)}`);
  }
  if (format === "json") {
    process.stdout.write(JSON.stringify(data, null, 2) + "\n");
  } else {
    process.stdout.write(
      [
        `作业 ${job} 死信重放${body.dry_run ? "（演练）" : ""}`,
        `  匹配=${data.matched} 重放=${data.replayed} 已解决=${data.resolved} 仍失败=${data.still_failed} 跳过已重放=${data.skipped_already_replayed}`,
      ].join("\n") + "\n",
    );
  }
  return EXIT_OK;
}

// ------------------------------ verify ------------------------------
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

async function cmdVerify(args: ParsedArgs): Promise<number> {
  const hub = normalizeBase(requireFlag(args, "hub"));
  const osUrl = normalizeBase(requireFlag(args, "objectstore"));
  const job = requireFlag(args, "job");
  const bucket = optionalFlag(args, "bucket") ?? "streamforge";
  const format = parseFormat(args);
  const full = Boolean(args.flags["full"]);
  const sampleRaw = optionalFlag(args, "sample");
  let sample = Number.POSITIVE_INFINITY;
  if (sampleRaw !== undefined) {
    const n = Number(sampleRaw);
    if (!Number.isInteger(n) || n <= 0) throw new UsageError(`非法 --sample: ${sampleRaw}`);
    if (!full) sample = n;
  }

  const issues: string[] = [];
  const stateResp = await httpJson("GET", `${hub}/api/v1/jobs/${encodeURIComponent(job)}`, undefined, 15000, tenantHeaders(args));
  if (stateResp.status !== 200) throw new NetworkError(`作业状态查询失败 HTTP ${stateResp.status}`);
  const summaryResp = await httpJson("GET", `${hub}/api/v1/jobs/${encodeURIComponent(job)}/summary`, undefined, 15000, tenantHeaders(args));
  if (summaryResp.status !== 200) throw new NetworkError(`作业汇总查询失败 HTTP ${summaryResp.status}`);

  const state = stateResp.data;
  const summary = summaryResp.data;
  const cons: Dict = summary.conservation ?? {};
  const total = Number(cons.total_records ?? 0);
  const valid = Number(cons.valid_records ?? 0);
  const duplicate = Number(cons.duplicate_records ?? 0);
  const dlq = Number(cons.dlq_records ?? 0);
  const conservationOk = total === valid + duplicate + dlq;
  if (!conservationOk) {
    issues.push(`账目不守恒: total=${total} valid=${valid} dup=${duplicate} dlq=${dlq}`);
  }

  const objects = await listCleanObjects(osUrl, bucket, job);
  const seen = new Set<string>();
  let records = 0;
  let duplicates = 0;
  let damaged = 0;
  let objectsScanned = 0;
  const agg = new Map<string, { count: number; sum: number }>();
  const exhausted = () => records >= sample;

  outer: for (const obj of objects) {
    if (exhausted()) break;
    objectsScanned++;
    const url = `${osUrl}/buckets/${encodeURIComponent(bucket)}/objects/${String(obj.key).split("/").map(encodeURIComponent).join("/")}`;
    for await (const line of streamLines(url)) {
      if (exhausted()) break outer;
      let rec: Dict;
      try {
        rec = JSON.parse(line);
      } catch {
        damaged++;
        continue;
      }
      if (!rec || typeof rec !== "object" || typeof rec.event_id !== "string") {
        damaged++;
        continue;
      }
      records++;
      if (seen.has(rec.event_id)) {
        duplicates++;
        issues.push(`落盘重复 event_id: ${rec.event_id} (${obj.key})`);
      } else {
        seen.add(rec.event_id);
      }
      if (full) {
        const key = `${String(rec.device_id)}::${String(rec.metric)}`;
        const cur = agg.get(key) ?? { count: 0, sum: 0 };
        cur.count += 1;
        cur.sum += Number(rec.value ?? 0);
        agg.set(key, cur);
      }
    }
  }
  if (damaged > 0) issues.push(`落盘存在损坏行: ${damaged}`);

  const uniqueIds = seen.size;
  let uniqueOk = true;
  if (records === valid || Number.isFinite(sample) === false) {
    if (uniqueIds !== valid) {
      uniqueOk = false;
      issues.push(`唯一记录数不匹配: sink=${uniqueIds} valid_records=${valid}`);
    }
  } else if (Number.isFinite(sample)) {
    if (uniqueIds > valid) {
      uniqueOk = false;
      issues.push(`抽样唯一记录数超出 valid_records: sink=${uniqueIds} valid_records=${valid}`);
    }
  }

  let aggregateOk = true;
  if (full) {
    const aggSummary: Dict = summary.aggregates ?? {};
    for (const [key, got] of agg.entries()) {
      const expected = aggSummary[key];
      if (!expected) {
        aggregateOk = false;
        issues.push(`聚合分组缺失于 summary: ${key}`);
        continue;
      }
      if (Number(expected.count) !== got.count || Math.abs(Number(expected.sum) - got.sum) > 1e-3) {
        aggregateOk = false;
        issues.push(`聚合偏差 ${key}: count=${got.count}/${expected.count} sum=${got.sum}/${expected.sum}`);
      }
    }
    for (const key of Object.keys(aggSummary)) {
      if (!agg.has(key)) {
        aggregateOk = false;
        issues.push(`summary 中存在未落盘的聚合分组: ${key}`);
      }
    }
  }

  const objectsOk = objects.length > 0 || valid === 0;
  if (!objectsOk) issues.push("对象存储中缺少洁净分片对象");

  const consistent =
    conservationOk && duplicates === 0 && damaged === 0 && uniqueOk && aggregateOk && objectsOk;

  const result: VerifyResult = {
    consistent,
    job_id: job,
    objects_scanned: objectsScanned,
    records_scanned: records,
    unique_event_ids: uniqueIds,
    duplicate_in_sink: duplicates,
    conservation_ok: conservationOk,
    aggregate_ok: aggregateOk,
    issues,
  };

  if (format === "json") {
    process.stdout.write(JSON.stringify(result, null, 2) + "\n");
  } else {
    process.stdout.write(
      [
        `核验作业 ${job}（状态 ${state.status}）`,
        `  一致性      : ${consistent ? "通过" : "失败"}`,
        `  扫描对象/记录: ${objectsScanned} / ${records}`,
        `  唯一事件 ID : ${uniqueIds}（valid_records=${valid}）`,
        `  落盘重复     : ${duplicates}`,
        `  账目守恒     : ${conservationOk ? "是" : "否"}`,
        `  聚合比对     : ${full ? (aggregateOk ? "一致" : "偏差") : "跳过"}`,
        ...(issues.length ? ["  问题:", ...issues.map((i) => `    - ${i}`)] : []),
      ].join("\n") + "\n",
    );
  }
  return consistent ? EXIT_OK : EXIT_INCONSISTENT;
}

// ----------------------------- diagnose -----------------------------
async function cmdDiagnose(args: ParsedArgs): Promise<number> {
  const hub = normalizeBase(requireFlag(args, "hub"));
  const osUrl = normalizeBase(requireFlag(args, "objectstore"));
  const job = requireFlag(args, "job");
  const bucket = optionalFlag(args, "bucket") ?? "streamforge";
  const out = requireFlag(args, "out");
  const format = optionalFlag(args, "format") ?? "ndjson";
  if (format !== "ndjson") throw new UsageError("diagnose 仅支持 --format ndjson");
  const started = Date.now();

  const stateResp = await httpJson("GET", `${hub}/api/v1/jobs/${encodeURIComponent(job)}`, undefined, 15000, tenantHeaders(args));
  if (stateResp.status !== 200) throw new NetworkError(`作业状态查询失败 HTTP ${stateResp.status}`);
  const summaryResp = await httpJson("GET", `${hub}/api/v1/jobs/${encodeURIComponent(job)}/summary`, undefined, 15000, tenantHeaders(args));
  if (summaryResp.status !== 200) throw new NetworkError(`作业汇总查询失败 HTTP ${summaryResp.status}`);
  const healthResp = await httpJson("GET", `${hub}/health`, undefined, 8000, tenantHeaders(args));

  const state = stateResp.data;
  const summary = summaryResp.data;
  const cons: Dict = summary.conservation ?? {};
  const anomalies: Dict[] = [];
  const total = Number(cons.total_records ?? 0);
  const valid = Number(cons.valid_records ?? 0);
  const duplicate = Number(cons.duplicate_records ?? 0);
  const dlq = Number(cons.dlq_records ?? 0);
  const balanced = cons.balanced === true && total === valid + duplicate + dlq;
  if (!balanced) {
    anomalies.push({ code: "CONSERVATION_BREACH", message: `账目不守恒 total=${total} valid=${valid} dup=${duplicate} dlq=${dlq}` });
  }
  if (Number(state.corrupt_frames ?? 0) > 0) {
    anomalies.push({ code: "CORRUPT_FRAMES", message: `检测到损坏帧 ${state.corrupt_frames} 个，已重同步跳过` });
  }
  if (Number(state.encoding_fallbacks ?? 0) > 0) {
    anomalies.push({ code: "ENCODING_FALLBACK", message: `存在 ${state.encoding_fallbacks} 行非 UTF-8 编码回退解码` });
  }

  const objects = await listCleanObjects(osUrl, bucket, job);
  const seen = new Set<string>();
  let duplicates = 0;
  let records = 0;
  let damaged = 0;
  const agg = new Map<string, { count: number; sum: number; min: number; max: number }>();
  for (const obj of objects) {
    const url = `${osUrl}/buckets/${encodeURIComponent(bucket)}/objects/${String(obj.key).split("/").map(encodeURIComponent).join("/")}`;
    for await (const line of streamLines(url)) {
      let rec: Dict;
      try {
        rec = JSON.parse(line);
      } catch {
        damaged++;
        continue;
      }
      if (!rec || typeof rec !== "object" || typeof rec.event_id !== "string") {
        damaged++;
        continue;
      }
      records++;
      if (seen.has(rec.event_id)) duplicates++;
      else seen.add(rec.event_id);
      const value = Number(rec.value ?? 0);
      const key = `${String(rec.device_id)}::${String(rec.metric)}`;
      const cur = agg.get(key) ?? { count: 0, sum: 0, min: value, max: value };
      cur.count += 1;
      cur.sum += value;
      if (value < cur.min) cur.min = value;
      if (value > cur.max) cur.max = value;
      agg.set(key, cur);
    }
  }
  if (duplicates > 0) anomalies.push({ code: "SINK_DUPLICATE", message: `洁净落盘出现 ${duplicates} 条重复 event_id` });
  if (damaged > 0) anomalies.push({ code: "SINK_DAMAGED_LINE", message: `洁净落盘存在 ${damaged} 条损坏行` });
  if (seen.size !== valid) {
    anomalies.push({ code: "SINK_COUNT_MISMATCH", message: `落盘唯一记录 ${seen.size} 条与 valid_records=${valid} 不一致` });
  }

  const consistent = balanced && duplicates === 0 && damaged === 0 && seen.size === valid;

  let sink: WriteStream | null = null;
  const write = (obj: Dict): void => {
    const line = JSON.stringify(obj) + "\n";
    if (sink) sink.write(line);
    else process.stdout.write(line);
  };
  if (out !== "-") {
    sink = createWriteStream(out, { encoding: "utf-8" });
  }
  let totalLines = 0;
  let dlqEmitted = 0;
  try {
    write({
      type: "header",
      job_id: job,
      generated_at: new Date().toISOString(),
      job_status: state.status,
      hub_status: healthResp.data.status ?? "unknown",
    });
    totalLines++;
    for (const [key, item] of [...agg.entries()].sort((a, b) => a[0].localeCompare(b[0]))) {
      const [deviceId, metric] = key.split("::");
      write({
        type: "device_summary",
        device_id: deviceId,
        metric,
        count: item.count,
        min: item.min,
        max: item.max,
        avg: item.count ? Number((item.sum / item.count).toFixed(6)) : 0,
      });
      totalLines++;
    }
    // 分页流式拉取死信
    let offset = 0;
    const pageLimit = 200;
    for (;;) {
      const url = `${hub}/api/v1/jobs/${encodeURIComponent(job)}/dlq?limit=${pageLimit}&offset=${offset}`;
      const { status, data } = await httpJson("GET", url, undefined, 15000, tenantHeaders(args));
      if (status !== 200) throw new NetworkError(`死信分页查询失败 HTTP ${status}`);
      const items: Dict[] = Array.isArray(data.items) ? data.items : [];
      for (const item of items) {
        write({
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
      if (items.length < pageLimit || offset >= Number(data.total ?? 0)) break;
    }
    for (const anomaly of anomalies) {
      write({ type: "anomaly", ...anomaly });
      totalLines++;
    }
    totalLines++; // footer 自身
    write({
      type: "footer",
      total_lines: totalLines,
      dlq_emitted: dlqEmitted,
      consistent,
      duration_ms: Date.now() - started,
    });
  } finally {
    if (sink) {
      sink.end();
      await once(sink, "finish");
    }
  }
  return EXIT_OK;
}

// ------------------------------- main -------------------------------
async function main(): Promise<number> {
  let args: ParsedArgs;
  try {
    args = parseArgs(process.argv.slice(2));
  } catch (err) {
    process.stderr.write(`${(err as Error).message}\n`);
    return EXIT_USAGE;
  }
  if (!args.command || args.flags["help"]) {
    process.stderr.write(
      [
        "用法: node cli/sfctl.ts <status|dlq replay|verify|diagnose> [参数]",
        "  status    --hub URL [--format json|text]",
        "  dlq replay --hub URL --job ID [--error-code C] [--stage S] [--dry-run] [--fix JSON] [--format json|text]",
        "  verify    --hub URL --objectstore URL --job ID [--bucket B] [--tenant T] [--sample N] [--full] [--format json|text]",
        "  diagnose  --hub URL --objectstore URL --job ID [--bucket B] --out FILE|- [--format ndjson]",
      ].join("\n") + "\n",
    );
    return args.flags["help"] ? EXIT_OK : EXIT_USAGE;
  }
  try {
    switch (args.command) {
      case "status":
        return await cmdStatus(args);
      case "dlq":
        return await cmdDlqReplay(args);
      case "verify":
        return await cmdVerify(args);
      case "diagnose":
        return await cmdDiagnose(args);
      default:
        process.stderr.write(`未知子命令: ${args.command}\n`);
        return EXIT_USAGE;
    }
  } catch (err) {
    if (err instanceof UsageError) {
      process.stderr.write(`${err.message}\n`);
      return EXIT_USAGE;
    }
    if (err instanceof NetworkError) {
      process.stderr.write(`${err.message}\n`);
      return EXIT_NETWORK;
    }
    process.stderr.write(`执行失败: ${(err as Error).message}\n`);
    return EXIT_NETWORK;
  }
}

main().then((code) => {
  process.exitCode = code;
});
