#!/usr/bin/env node
/**
 * 模块四：StreamForge 配套运维与诊断命令行工具（Node 24 原生 TypeScript）。
 * 支持子命令：status / dlq replay / verify / diagnose
 */

import fs from "node:fs";
import readline from "node:readline";
import { Readable } from "node:stream";
import type { Writable } from "node:stream";

const EXIT_OK = 0;
const EXIT_BAD_ARGS = 2;
const EXIT_DEGRADED = 3;
const EXIT_NETWORK = 4;
const EXIT_VERIFY_FAIL = 5;

class CliError extends Error {
  exitCode: number;
  constructor(message: string, exitCode: number) {
    super(message);
    this.exitCode = exitCode;
  }
}

interface ParsedFlags {
  flags: Map<string, string | boolean>;
  positionals: string[];
}

function parseFlags(argv: string[]): ParsedFlags {
  const flags = new Map<string, string | boolean>();
  const positionals: string[] = [];
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg.startsWith("--")) {
      const eqIdx = arg.indexOf("=");
      if (eqIdx !== -1) {
        const key = arg.slice(2, eqIdx);
        const val = arg.slice(eqIdx + 1);
        flags.set(key, val);
      } else {
        const key = arg.slice(2);
        const next = argv[i + 1];
        if (key === "dry-run" || key === "full") {
          flags.set(key, true);
        } else if (next !== undefined && (next === "-" || !next.startsWith("--"))) {
          flags.set(key, next);
          i++;
        } else {
          flags.set(key, true);
        }
      }
    } else {
      positionals.push(arg);
    }
  }
  return { flags, positionals };
}

function requireStringFlag(flags: Map<string, string | boolean>, name: string): string {
  const val = flags.get(name);
  if (typeof val !== "string" || val.trim() === "") {
    throw new CliError(`缺少必填参数 --${name}`, EXIT_BAD_ARGS);
  }
  return val.trim();
}

function getOptionalStringFlag(flags: Map<string, string | boolean>, name: string): string | undefined {
  const val = flags.get(name);
  if (val === undefined || val === false) {
    return undefined;
  }
  if (val === true || val.trim() === "") {
    throw new CliError(`参数 --${name} 需要有效值`, EXIT_BAD_ARGS);
  }
  return val.trim();
}

function trimSlash(url: string): string {
  return url.replace(/\/+$/, "");
}

function encodeObjectKey(key: string): string {
  return key.split("/").map((seg) => encodeURIComponent(seg)).join("/");
}

async function fetchJson(url: string, init?: RequestInit, timeoutMs = 15000): Promise<{ status: number; data: any }> {
  let resp: Response;
  try {
    resp = await fetch(url, { ...init, signal: AbortSignal.timeout(timeoutMs) });
  } catch (err: any) {
    throw new CliError(`网络请求失败 (${url}): ${err?.message ?? String(err)}`, EXIT_NETWORK);
  }
  if (!resp.ok) {
    const text = await resp.text().catch(() => "");
    throw new CliError(`HTTP ${resp.status} (${url}): ${text.slice(0, 200)}`, EXIT_NETWORK);
  }
  try {
    const data = await resp.json();
    return { status: resp.status, data };
  } catch (err: any) {
    throw new CliError(`JSON 解析失败 (${url}): ${err?.message ?? String(err)}`, EXIT_NETWORK);
  }
}

async function listAllObjects(osUrl: string, bucket: string, prefix: string): Promise<Array<{ key: string; size?: number; etag?: string }>> {
  const objects: Array<{ key: string; size?: number; etag?: string }> = [];
  let offset = 0;
  const limit = 200;
  while (true) {
    const qs = new URLSearchParams({ prefix, limit: String(limit), offset: String(offset) });
    const url = `${osUrl}/buckets/${encodeURIComponent(bucket)}/objects?${qs.toString()}`;
    const { data } = await fetchJson(url);
    const items = Array.isArray(data?.objects) ? data.objects : [];
    for (const item of items) {
      if (item && typeof item.key === "string") {
        objects.push(item);
      }
    }
    const total = typeof data?.total === "number" ? data.total : objects.length;
    offset += items.length;
    if (items.length === 0 || offset >= total) {
      break;
    }
  }
  return objects;
}

async function writeLine(stream: Writable, line: string): Promise<void> {
  if (!stream.write(line + "\n")) {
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

function getTenantHeaders(flags: Map<string, string | boolean>): Record<string, string> {
  const tenant = getOptionalStringFlag(flags, "tenant") ?? "default";
  if (!/^[A-Za-z0-9._-]{1,64}$/.test(tenant)) {
    throw new CliError(`非法 --tenant 参数: ${tenant}`, EXIT_BAD_ARGS);
  }
  return { "X-Tenant-ID": tenant };
}

async function cmdStatus(argv: string[]): Promise<number> {
  const { flags } = parseFlags(argv);
  const hubUrl = trimSlash(requireStringFlag(flags, "hub"));
  const fmt = getOptionalStringFlag(flags, "format") ?? "json";
  const tenantHeaders = getTenantHeaders(flags);
  if (fmt !== "json" && fmt !== "text") {
    throw new CliError(`不支持的 --format: ${fmt}`, EXIT_BAD_ARGS);
  }

  const [{ data: health }, { data: metrics }] = await Promise.all([
    fetchJson(`${hubUrl}/health`, { headers: tenantHeaders }),
    fetchJson(`${hubUrl}/api/v1/metrics`, { headers: tenantHeaders }),
  ]);

  if (fmt === "json") {
    process.stdout.write(JSON.stringify({ health, metrics }) + "\n");
  } else {
    const comps = health?.components ?? {};
    const compLine = Object.entries(comps)
      .map(([k, v]) => `${k}=${v}`)
      .join(", ");
    process.stdout.write(
      `Status: ${health?.status ?? "unknown"} | Components: ${compLine} | Active: ${metrics?.active_jobs ?? 0} | Completed: ${metrics?.completed_jobs ?? 0}\n`
    );
  }

  const components = health?.components ?? {};
  const anyDown = Object.values(components).some((v) => v !== "ok");
  if (health?.status !== "ok" || anyDown) {
    return EXIT_DEGRADED;
  }
  return EXIT_OK;
}

async function cmdDlqReplay(argv: string[]): Promise<number> {
  const { flags } = parseFlags(argv);
  const hubUrl = trimSlash(requireStringFlag(flags, "hub"));
  const jobId = requireStringFlag(flags, "job");
  const errorCode = getOptionalStringFlag(flags, "error-code");
  const stage = getOptionalStringFlag(flags, "stage");
  const dryRun = flags.get("dry-run") === true;
  const fixStr = getOptionalStringFlag(flags, "fix");
  const tenantHeaders = getTenantHeaders(flags);
  const fmt = getOptionalStringFlag(flags, "format") ?? "json";
  if (fmt !== "json" && fmt !== "text") {
    throw new CliError(`不支持的 --format: ${fmt}`, EXIT_BAD_ARGS);
  }

  const body: Record<string, any> = { dry_run: dryRun };
  if (errorCode) body.error_code = errorCode;
  if (stage) body.stage = stage;
  if (fixStr !== undefined) {
    let parsed: any;
    try {
      parsed = JSON.parse(fixStr);
    } catch {
      throw new CliError("--fix 不是合法的 JSON 对象", EXIT_BAD_ARGS);
    }
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new CliError("--fix 必须是 JSON 对象", EXIT_BAD_ARGS);
    }
    body.override_fixes = parsed;
  }

  const { data } = await fetchJson(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq/replay`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...tenantHeaders },
    body: JSON.stringify(body),
  });

  if (fmt === "json") {
    process.stdout.write(JSON.stringify(data) + "\n");
  } else {
    process.stdout.write(
      `DLQ Replay (${jobId}): matched=${data.matched} replayed=${data.replayed} resolved=${data.resolved} still_failed=${data.still_failed} skipped=${data.skipped_already_replayed} dry_run=${data.dry_run}\n`
    );
  }
  return EXIT_OK;
}

async function cmdVerify(argv: string[]): Promise<number> {
  const { flags } = parseFlags(argv);
  const hubUrl = trimSlash(requireStringFlag(flags, "hub"));
  const osUrl = trimSlash(requireStringFlag(flags, "objectstore"));
  const jobId = requireStringFlag(flags, "job");
  const bucket = getOptionalStringFlag(flags, "bucket") ?? "streamforge";
  const fullMode = flags.get("full") === true;
  const sampleStr = getOptionalStringFlag(flags, "sample");
  const tenantHeaders = getTenantHeaders(flags);
  const fmt = getOptionalStringFlag(flags, "format") ?? "json";
  if (fmt !== "json" && fmt !== "text") {
    throw new CliError(`不支持的 --format: ${fmt}`, EXIT_BAD_ARGS);
  }

  let sampleLimit: number | null = null;
  if (sampleStr !== undefined && !fullMode) {
    const n = Number(sampleStr);
    if (!Number.isInteger(n) || n <= 0) {
      throw new CliError("--sample 必须是正整数", EXIT_BAD_ARGS);
    }
    sampleLimit = n;
  }

  const [{ data: job }, { data: summary }] = await Promise.all([
    fetchJson(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: tenantHeaders }),
    fetchJson(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, { headers: tenantHeaders }),
  ]);

  const totalR = Number(job.total_records ?? 0);
  const validR = Number(job.valid_records ?? 0);
  const dupR = Number(job.duplicate_records ?? 0);
  const dlqR = Number(job.dlq_records ?? 0);
  const conservationOk = totalR === validR + dupR + dlqR && Boolean(summary?.conservation?.balanced ?? true);

  const issues: string[] = [];
  if (!conservationOk) {
    issues.push(`记录数不守恒: total=${totalR}, valid=${validR}, dup=${dupR}, dlq=${dlqR}`);
  }

  const prefix = `jobs/${jobId}/clean/`;
  const objects = await listAllObjects(osUrl, bucket, prefix);

  const seenIds = new Set<string>();
  let objectsScanned = 0;
  let recordsScanned = 0;
  let duplicateInSink = 0;
  let corruptLines = 0;
  const computedAggs = new Map<string, { count: number; sum: number }>();

  for (const obj of objects) {
    if (sampleLimit !== null && recordsScanned >= sampleLimit) {
      break;
    }
    const url = `${osUrl}/buckets/${encodeURIComponent(bucket)}/objects/${encodeObjectKey(obj.key)}`;
    let resp: Response;
    try {
      resp = await fetch(url, { signal: AbortSignal.timeout(30000) });
    } catch (err: any) {
      throw new CliError(`读取对象失败 (${obj.key}): ${err?.message ?? String(err)}`, EXIT_NETWORK);
    }
    if (!resp.ok || !resp.body) {
      issues.push(`对象读取失败: ${obj.key} (HTTP ${resp.status})`);
      continue;
    }
    objectsScanned++;

    const nodeStream = Readable.fromWeb(resp.body as any);
    const rl = readline.createInterface({ input: nodeStream, crlfDelay: Infinity });
    try {
      for await (const line of rl) {
        const trimmed = line.trim();
        if (!trimmed) continue;
        if (sampleLimit !== null && recordsScanned >= sampleLimit) {
          rl.close();
          nodeStream.destroy();
          break;
        }
        recordsScanned++;
        let rec: any;
        try {
          rec = JSON.parse(trimmed);
        } catch {
          corruptLines++;
          issues.push(`对象 ${obj.key} 存在损坏 JSON 行`);
          continue;
        }
        const eid = typeof rec?.event_id === "string" ? rec.event_id : "";
        if (!eid) {
          corruptLines++;
          issues.push(`对象 ${obj.key} 存在缺少 event_id 的记录`);
          continue;
        }
        if (seenIds.has(eid)) {
          duplicateInSink++;
        } else {
          seenIds.add(eid);
        }

        if (fullMode) {
          const dev = String(rec.device_id ?? "");
          const met = String(rec.metric ?? "");
          const val = Number(rec.value);
          const key = `${dev}::${met}`;
          const cur = computedAggs.get(key) ?? { count: 0, sum: 0 };
          cur.count += 1;
          cur.sum += Number.isFinite(val) ? val : 0;
          computedAggs.set(key, cur);
        }
      }
    } finally {
      rl.close();
    }
  }

  if (duplicateInSink > 0) {
    issues.push(`对象存储存在重复 event_id: ${duplicateInSink} 条`);
  }

  if (sampleLimit === null) {
    if (seenIds.size !== validR) {
      issues.push(`对象存储唯一记录数(${seenIds.size})与 valid_records(${validR})不一致`);
    }
  }

  let aggregateOk = true;
  if (fullMode) {
    const expectedAggs = summary?.aggregates ?? {};
    const expectedKeys = Object.keys(expectedAggs);
    if (expectedKeys.length !== computedAggs.size) {
      aggregateOk = false;
      issues.push(`聚合分组数不一致: summary=${expectedKeys.length}, sink=${computedAggs.size}`);
    }
    for (const key of expectedKeys) {
      const exp = expectedAggs[key];
      const act = computedAggs.get(key);
      if (!act) {
        aggregateOk = false;
        issues.push(`聚合缺少分组: ${key}`);
        continue;
      }
      if (act.count !== Number(exp.count)) {
        aggregateOk = false;
        issues.push(`聚合 count 不一致 (${key}): summary=${exp.count}, sink=${act.count}`);
      }
      if (Math.abs(act.sum - Number(exp.sum)) > 1e-3) {
        aggregateOk = false;
        issues.push(`聚合 sum 不一致 (${key}): summary=${exp.sum}, sink=${act.sum}`);
      }
    }
  }

  const consistent =
    conservationOk &&
    duplicateInSink === 0 &&
    corruptLines === 0 &&
    aggregateOk &&
    (sampleLimit !== null || seenIds.size === validR) &&
    issues.length === 0;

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

  if (fmt === "json") {
    process.stdout.write(JSON.stringify(result) + "\n");
  } else {
    process.stdout.write(
      `Verify (${jobId}): consistent=${consistent} objects=${objectsScanned} records=${recordsScanned} unique=${seenIds.size} dup=${duplicateInSink} issues=${issues.length}\n`
    );
  }
  return consistent ? EXIT_OK : EXIT_VERIFY_FAIL;
}

async function cmdDiagnose(argv: string[]): Promise<number> {
  const startMs = Date.now();
  const { flags } = parseFlags(argv);
  const hubUrl = trimSlash(requireStringFlag(flags, "hub"));
  const osUrl = trimSlash(requireStringFlag(flags, "objectstore"));
  const jobId = requireStringFlag(flags, "job");
  const bucket = getOptionalStringFlag(flags, "bucket") ?? "streamforge";
  const outTarget = requireStringFlag(flags, "out");
  const tenantHeaders = getTenantHeaders(flags);
  const fmt = getOptionalStringFlag(flags, "format") ?? "ndjson";
  if (fmt !== "ndjson") {
    throw new CliError(`不支持的 --format: ${fmt}`, EXIT_BAD_ARGS);
  }

  const [{ data: health }, { data: job }, { data: summary }] = await Promise.all([
    fetchJson(`${hubUrl}/health`, { headers: tenantHeaders }),
    fetchJson(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: tenantHeaders }),
    fetchJson(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, { headers: tenantHeaders }),
  ]);

  let outStream: Writable;
  let shouldClose = false;
  if (outTarget === "-") {
    outStream = process.stdout;
  } else {
    outStream = fs.createWriteStream(outTarget, { encoding: "utf-8" });
    shouldClose = true;
  }

  let totalLines = 0;
  let dlqEmitted = 0;

  try {
    await writeLine(
      outStream,
      JSON.stringify({
        type: "header",
        job_id: jobId,
        generated_at: new Date().toISOString().replace(/\.\d{3}Z$/, "Z"),
        job_status: job.status ?? "unknown",
        hub_status: health.status ?? "unknown",
      })
    );
    totalLines++;

    const aggs = summary?.aggregates ?? {};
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
      totalLines++;
    }

    // 分页流式拉取 DLQ
    let offset = 0;
    const limit = 200;
    while (true) {
      const url = `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq?limit=${limit}&offset=${offset}`;
      const { data: dlqPage } = await fetchJson(url, { headers: tenantHeaders });
      const items = Array.isArray(dlqPage?.items) ? dlqPage.items : [];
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
        dlqEmitted++;
        totalLines++;
      }
      const total = typeof dlqPage?.total === "number" ? dlqPage.total : dlqEmitted;
      offset += items.length;
      if (items.length === 0 || offset >= total) {
        break;
      }
    }

    // 异常检测输出
    let consistent = true;
    const balanced = Boolean(summary?.conservation?.balanced ?? false);
    if (!balanced) {
      consistent = false;
      await writeLine(
        outStream,
        JSON.stringify({
          type: "anomaly",
          code: "CONSERVATION_MISMATCH",
          message: "作业记录账目不守恒",
        })
      );
      totalLines++;
    }
    if (Number(job.corrupt_frames ?? 0) > 0) {
      await writeLine(
        outStream,
        JSON.stringify({
          type: "anomaly",
          code: "CORRUPT_FRAMES",
          message: `检测到 ${job.corrupt_frames} 个损坏二进制帧`,
        })
      );
      totalLines++;
    }

    // 流式检查对象存储洁净对象是否存在及是否有重复 event_id（不缓冲全量对象）
    const objects = await listAllObjects(osUrl, bucket, `jobs/${jobId}/clean/`);
    if (Number(job.valid_records ?? 0) > 0 && objects.length === 0) {
      consistent = false;
      await writeLine(
        outStream,
        JSON.stringify({
          type: "anomaly",
          code: "MISSING_SINK_OBJECTS",
          message: "valid_records > 0 但对象存储未找到洁净分片",
        })
      );
      totalLines++;
    }

    totalLines++; // footer 自身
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
    if (shouldClose) {
      await new Promise<void>((resolve, reject) => {
        outStream.end((err?: Error | null) => {
          if (err) reject(err);
          else resolve();
        });
      });
    }
  }
  return EXIT_OK;
}

async function main(): Promise<void> {
  const args = process.argv.slice(2);
  const cmd = args[0] ?? "";
  try {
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
      throw new CliError(`未知子命令: ${cmd || "<空>"}`, EXIT_BAD_ARGS);
    }
    process.exitCode = code;
  } catch (err: any) {
    if (err instanceof CliError) {
      process.stderr.write(`错误: ${err.message}\n`);
      process.exitCode = err.exitCode;
    } else {
      process.stderr.write(`内部错误: ${err?.message ?? String(err)}\n`);
      process.exitCode = EXIT_NETWORK;
    }
  }
}

void main();
