#!/usr/bin/env node
/**
 * 模块四：StreamForge 配套运维与诊断命令行工具（Node 24 原生 TypeScript）。
 * 支持 status / dlq replay / verify / diagnose 四大子命令。
 */
import * as fs from "node:fs";
import { parseArgs } from "node:util";

class CliError extends Error {
  exitCode: number;
  constructor(exitCode: number, message: string) {
    super(message);
    this.exitCode = exitCode;
  }
}

interface CleanRecord {
  event_id: string;
  device_id: string;
  ts: string;
  metric: string;
  value: number;
  unit: string;
  level: string;
  region: string;
}

interface AggAccum {
  device_id: string;
  metric: string;
  count: number;
  sum: number;
}

function trimSlash(u: string): string {
  return u.replace(/\/+$/, "");
}

async function fetchJson(url: string, init?: RequestInit): Promise<{ status: number; data: any }> {
  let resp: Response;
  try {
    resp = await fetch(url, init);
  } catch (err: any) {
    throw new CliError(4, `网络请求失败 (${url}): ${err?.message ?? String(err)}`);
  }
  const text = await resp.text();
  let data: any = {};
  if (text.trim()) {
    try {
      data = JSON.parse(text);
    } catch {
      data = { raw: text };
    }
  }
  if (resp.status >= 500 || resp.status === 403 || resp.status === 404) {
    throw new CliError(4, `HTTP ${resp.status} (${url}): ${text}`);
  }
  return { status: resp.status, data };
}

async function* streamNdjsonLines(url: string): AsyncGenerator<string> {
  let resp: Response;
  try {
    resp = await fetch(url);
  } catch (err: any) {
    throw new CliError(4, `网络请求失败 (${url}): ${err?.message ?? String(err)}`);
  }
  if (!resp.ok || !resp.body) {
    throw new CliError(4, `流式读取对象失败 HTTP ${resp.status} (${url})`);
  }
  const reader = resp.body.pipeThrough(new TextDecoderStream("utf-8")).getReader();
  let buf = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += value;
      let idx = buf.indexOf("\n");
      while (idx !== -1) {
        const line = buf.slice(0, idx).trim();
        buf = buf.slice(idx + 1);
        if (line) yield line;
        idx = buf.indexOf("\n");
      }
    }
    const tail = buf.trim();
    if (tail) yield tail;
  } finally {
    try {
      await reader.cancel();
    } catch {
      // ignore cancel errors
    }
  }
}

async function listCleanObjects(osUrl: string, bucket: string, jobId: string): Promise<string[]> {
  const prefix = `jobs/${jobId}/clean/`;
  const keys: string[] = [];
  let offset = 0;
  const limit = 200;
  while (true) {
    const url = `${trimSlash(osUrl)}/buckets/${encodeURIComponent(bucket)}/objects?prefix=${encodeURIComponent(prefix)}&limit=${limit}&offset=${offset}`;
    const { status, data } = await fetchJson(url);
    if (status !== 200) {
      throw new CliError(4, `列出对象失败 HTTP ${status}`);
    }
    const objs: Array<{ key: string }> = Array.isArray(data.objects) ? data.objects : [];
    for (const o of objs) {
      if (typeof o.key === "string" && o.key.endsWith(".ndjson")) {
        keys.push(o.key);
      }
    }
    const total = typeof data.total === "number" ? data.total : keys.length;
    offset += objs.length;
    if (objs.length === 0 || offset >= total) break;
  }
  keys.sort();
  return keys;
}

async function cmdStatus(argv: string[]): Promise<number> {
  let parsed: ReturnType<typeof parseArgs>;
  try {
    parsed = parseArgs({
      args: argv,
      options: {
        hub: { type: "string" },
        tenant: { type: "string", default: "default" },
        format: { type: "string", default: "text" },
      },
      strict: true,
    });
  } catch (e: any) {
    throw new CliError(2, `参数错误: ${e.message}`);
  }
  const hub = parsed.values.hub as string | undefined;
  const tenant = (parsed.values.tenant as string | undefined) ?? "default";
  const format = (parsed.values.format as string | undefined) ?? "text";
  if (!hub) throw new CliError(2, "缺少必填参数 --hub");
  if (format !== "json" && format !== "text") {
    throw new CliError(2, `--format 仅支持 json 或 text，收到: ${format}`);
  }

  const base = trimSlash(hub);
  const headers = { "X-Tenant-ID": tenant };
  const [hRes, mRes] = await Promise.all([
    fetchJson(`${base}/health`, { headers }),
    fetchJson(`${base}/api/v1/metrics`, { headers }),
  ]);
  if (hRes.status !== 200 || mRes.status !== 200) {
    throw new CliError(4, `Hub 接口返回异常状态: health=${hRes.status}, metrics=${mRes.status}`);
  }

  const health = hRes.data;
  const metrics = mRes.data;
  const comps = health?.components ?? {};
  const allCompOk =
    health?.status === "ok" &&
    comps.broker === "ok" &&
    comps.cache === "ok" &&
    comps.objectstore === "ok";

  if (format === "json") {
    process.stdout.write(JSON.stringify({ health, metrics }, null, 2) + "\n");
  } else {
    process.stdout.write(
      `Hub Status: ${health.status} (uptime=${health.uptime_sec}s)\n` +
        `Components: broker=${comps.broker}, cache=${comps.cache}, objectstore=${comps.objectstore}\n` +
        `Queue: ${metrics.queue_depth}/${metrics.queue_capacity}, active=${metrics.active_jobs}, completed=${metrics.completed_jobs}, failed=${metrics.failed_jobs}\n`,
    );
  }
  return allCompOk ? 0 : 3;
}

async function cmdDlqReplay(argv: string[]): Promise<number> {
  let parsed: ReturnType<typeof parseArgs>;
  try {
    parsed = parseArgs({
      args: argv,
      options: {
        hub: { type: "string" },
        job: { type: "string" },
        tenant: { type: "string", default: "default" },
        "error-code": { type: "string" },
        stage: { type: "string" },
        "dry-run": { type: "boolean", default: false },
        fix: { type: "string" },
        format: { type: "string", default: "json" },
      },
      strict: true,
    });
  } catch (e: any) {
    throw new CliError(2, `参数错误: ${e.message}`);
  }

  const hub = parsed.values.hub as string | undefined;
  const job = parsed.values.job as string | undefined;
  const tenant = (parsed.values.tenant as string | undefined) ?? "default";
  const format = (parsed.values.format as string | undefined) ?? "json";
  const fixStr = parsed.values.fix as string | undefined;
  if (!hub || !job) throw new CliError(2, "缺少必填参数 --hub 或 --job");
  if (format !== "json" && format !== "text") {
    throw new CliError(2, `--format 仅支持 json 或 text`);
  }

  let overrideFixes: Record<string, any> | undefined;
  if (fixStr !== undefined) {
    try {
      const obj = JSON.parse(fixStr);
      if (obj === null || typeof obj !== "object" || Array.isArray(obj)) {
        throw new Error("not object");
      }
      overrideFixes = obj;
    } catch {
      throw new CliError(2, `--fix 必须是合法 JSON 对象`);
    }
  }

  const body: Record<string, any> = {
    dry_run: Boolean(parsed.values["dry-run"]),
  };
  if (parsed.values["error-code"]) body.error_code = parsed.values["error-code"];
  if (parsed.values.stage) body.stage = parsed.values.stage;
  if (overrideFixes) body.override_fixes = overrideFixes;

  const url = `${trimSlash(hub)}/api/v1/jobs/${encodeURIComponent(job)}/dlq/replay`;
  const { status, data } = await fetchJson(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Tenant-ID": tenant },
    body: JSON.stringify(body),
  });
  if (status !== 200) {
    throw new CliError(4, `dlq replay 失败 HTTP ${status}: ${JSON.stringify(data)}`);
  }

  if (format === "json") {
    process.stdout.write(JSON.stringify(data, null, 2) + "\n");
  } else {
    process.stdout.write(
      `DLQ Replay [${job}]: matched=${data.matched}, replayed=${data.replayed}, resolved=${data.resolved}, still_failed=${data.still_failed}, skipped=${data.skipped_already_replayed}\n`,
    );
  }
  return 0;
}

async function cmdVerify(argv: string[]): Promise<number> {
  let parsed: ReturnType<typeof parseArgs>;
  try {
    parsed = parseArgs({
      args: argv,
      options: {
        hub: { type: "string" },
        objectstore: { type: "string" },
        job: { type: "string" },
        tenant: { type: "string", default: "default" },
        bucket: { type: "string", default: "streamforge" },
        sample: { type: "string" },
        full: { type: "boolean", default: false },
        format: { type: "string", default: "json" },
      },
      strict: true,
    });
  } catch (e: any) {
    throw new CliError(2, `参数错误: ${e.message}`);
  }

  const hub = parsed.values.hub as string | undefined;
  const osUrl = parsed.values.objectstore as string | undefined;
  const job = parsed.values.job as string | undefined;
  const tenant = (parsed.values.tenant as string | undefined) ?? "default";
  const bucket = (parsed.values.bucket as string | undefined) ?? "streamforge";
  const isFull = Boolean(parsed.values.full);
  const sampleRaw = parsed.values.sample as string | undefined;
  const format = (parsed.values.format as string | undefined) ?? "json";

  if (!hub || !osUrl || !job) {
    throw new CliError(2, "缺少必填参数 --hub, --objectstore 或 --job");
  }
  if (format !== "json" && format !== "text") {
    throw new CliError(2, `--format 仅支持 json 或 text`);
  }

  let sampleLimit: number | null = null;
  if (sampleRaw !== undefined && !isFull) {
    const n = Number(sampleRaw);
    if (!Number.isInteger(n) || n <= 0) {
      throw new CliError(2, `--sample 必须为正整数`);
    }
    sampleLimit = n;
  }

  const hubBase = trimSlash(hub);
  const osBase = trimSlash(osUrl);
  const hubHeaders = { "X-Tenant-ID": tenant };

  const [jobRes, sumRes] = await Promise.all([
    fetchJson(`${hubBase}/api/v1/jobs/${encodeURIComponent(job)}`, { headers: hubHeaders }),
    fetchJson(`${hubBase}/api/v1/jobs/${encodeURIComponent(job)}/summary`, { headers: hubHeaders }),
  ]);
  if (jobRes.status !== 200 || sumRes.status !== 200) {
    throw new CliError(4, `查询作业或汇总失败: job=${jobRes.status}, summary=${sumRes.status}`);
  }

  const jobInfo = jobRes.data;
  const summary = sumRes.data;
  const issues: string[] = [];

  const totalRec = Number(jobInfo.total_records ?? 0);
  const validRec = Number(jobInfo.valid_records ?? 0);
  const dupRec = Number(jobInfo.duplicate_records ?? 0);
  const dlqRec = Number(jobInfo.dlq_records ?? 0);
  const conservationOk =
    totalRec === validRec + dupRec + dlqRec && summary?.conservation?.balanced === true;
  if (!conservationOk) {
    issues.push(
      `账目不守恒: total=${totalRec}, valid=${validRec}, dup=${dupRec}, dlq=${dlqRec}`,
    );
  }

  const objectKeys = await listCleanObjects(osBase, bucket, job);
  if (validRec > 0 && objectKeys.length === 0) {
    issues.push(`对象存储缺失洁净分片: valid_records=${validRec} 但未找到 clean/*.ndjson`);
  }

  const seenIds = new Set<string>();
  const aggMap = new Map<string, AggAccum>();
  let objectsScanned = 0;
  let recordsScanned = 0;
  let duplicateInSink = 0;
  let corruptLines = 0;

  for (const key of objectKeys) {
    if (sampleLimit !== null && recordsScanned >= sampleLimit) {
      break;
    }
    objectsScanned += 1;
    const encodedKey = key.split("/").map(encodeURIComponent).join("/");
    const objUrl = `${osBase}/buckets/${encodeURIComponent(bucket)}/objects/${encodedKey}`;

    for await (const line of streamNdjsonLines(objUrl)) {
      recordsScanned += 1;
      let rec: CleanRecord;
      try {
        rec = JSON.parse(line);
      } catch {
        corruptLines += 1;
        issues.push(`对象 ${key} 存在损坏 JSON 行`);
        if (sampleLimit !== null && recordsScanned >= sampleLimit) break;
        continue;
      }

      if (!rec || typeof rec.event_id !== "string" || !rec.event_id) {
        corruptLines += 1;
        issues.push(`对象 ${key} 存在缺少 event_id 的记录`);
      } else if (seenIds.has(rec.event_id)) {
        duplicateInSink += 1;
      } else {
        seenIds.add(rec.event_id);
      }

      if (isFull && typeof rec.device_id === "string" && typeof rec.metric === "string" && typeof rec.value === "number") {
        const ak = `${rec.device_id}::${rec.metric}`;
        const cur = aggMap.get(ak);
        if (!cur) {
          aggMap.set(ak, { device_id: rec.device_id, metric: rec.metric, count: 1, sum: rec.value });
        } else {
          cur.count += 1;
          cur.sum += rec.value;
        }
      }

      if (sampleLimit !== null && recordsScanned >= sampleLimit) {
        break;
      }
    }
  }

  if (duplicateInSink > 0) {
    issues.push(`对象存储中发现重复 event_id: ${duplicateInSink}`);
  }

  if (sampleLimit === null && seenIds.size !== validRec) {
    issues.push(`对象存储唯一记录数(${seenIds.size}) 与 valid_records(${validRec}) 不一致`);
  }

  let aggregateOk = true;
  if (isFull) {
    const expectedAggs: Record<string, any> = summary?.aggregates ?? {};
    const expectedKeys = Object.keys(expectedAggs);
    if (expectedKeys.length !== aggMap.size) {
      aggregateOk = false;
      issues.push(`聚合分组数不一致: summary=${expectedKeys.length}, sink=${aggMap.size}`);
    }
    for (const k of expectedKeys) {
      const exp = expectedAggs[k];
      const act = aggMap.get(k);
      if (!act) {
        aggregateOk = false;
        issues.push(`对象存储缺少聚合分组: ${k}`);
        continue;
      }
      if (act.count !== exp.count || Math.abs(act.sum - Number(exp.sum)) > 1e-3) {
        aggregateOk = false;
        issues.push(
          `聚合偏差(${k}): expected(count=${exp.count}, sum=${exp.sum}), actual(count=${act.count}, sum=${act.sum})`,
        );
      }
    }
  }

  const consistent =
    conservationOk &&
    duplicateInSink === 0 &&
    corruptLines === 0 &&
    aggregateOk &&
    issues.length === 0;

  const result = {
    consistent,
    job_id: job,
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
      `Verify [${job}]: consistent=${consistent}, scanned=${recordsScanned}, unique=${seenIds.size}, issues=${issues.length}\n`,
    );
  }
  return consistent ? 0 : 5;
}

async function cmdDiagnose(argv: string[]): Promise<number> {
  const startMs = Date.now();
  let parsed: ReturnType<typeof parseArgs>;
  try {
    parsed = parseArgs({
      args: argv,
      options: {
        hub: { type: "string" },
        objectstore: { type: "string" },
        job: { type: "string" },
        tenant: { type: "string", default: "default" },
        bucket: { type: "string", default: "streamforge" },
        out: { type: "string" },
        format: { type: "string", default: "ndjson" },
      },
      strict: true,
    });
  } catch (e: any) {
    throw new CliError(2, `参数错误: ${e.message}`);
  }

  const hub = parsed.values.hub as string | undefined;
  const osUrl = parsed.values.objectstore as string | undefined;
  const job = parsed.values.job as string | undefined;
  const tenant = (parsed.values.tenant as string | undefined) ?? "default";
  const bucket = (parsed.values.bucket as string | undefined) ?? "streamforge";
  const outPath = parsed.values.out as string | undefined;
  const format = (parsed.values.format as string | undefined) ?? "ndjson";

  if (!hub || !osUrl || !job || !outPath) {
    throw new CliError(2, "缺少必填参数 --hub, --objectstore, --job 或 --out");
  }
  if (format !== "ndjson") {
    throw new CliError(2, `--format 仅支持 ndjson`);
  }

  const hubBase = trimSlash(hub);
  const osBase = trimSlash(osUrl);
  const hubHeaders = { "X-Tenant-ID": tenant };

  const [healthRes, jobRes, sumRes] = await Promise.all([
    fetchJson(`${hubBase}/health`, { headers: hubHeaders }),
    fetchJson(`${hubBase}/api/v1/jobs/${encodeURIComponent(job)}`, { headers: hubHeaders }),
    fetchJson(`${hubBase}/api/v1/jobs/${encodeURIComponent(job)}/summary`, { headers: hubHeaders }),
  ]);
  if (healthRes.status !== 200 || jobRes.status !== 200 || sumRes.status !== 200) {
    throw new CliError(4, `获取诊断基础信息失败`);
  }

  const health = healthRes.data;
  const jobInfo = jobRes.data;
  const summary = sumRes.data;

  const isStdout = outPath === "-";
  const outStream: NodeJS.WritableStream = isStdout
    ? process.stdout
    : fs.createWriteStream(outPath, { encoding: "utf-8" });

  let totalLines = 0;
  const writeLine = (obj: Record<string, any>): void => {
    totalLines += 1;
    outStream.write(JSON.stringify(obj) + "\n");
  };

  try {
    // 1. header
    writeLine({
      type: "header",
      job_id: job,
      generated_at: new Date().toISOString(),
      job_status: jobInfo.status,
      hub_status: health.status,
    });

    // 2. device_summary
    const aggs: Record<string, any> = summary?.aggregates ?? {};
    for (const k of Object.keys(aggs).sort()) {
      const a = aggs[k];
      writeLine({
        type: "device_summary",
        device_id: a.device_id,
        metric: a.metric,
        count: a.count,
        min: a.min,
        max: a.max,
        avg: a.avg,
      });
    }

    // 3. dlq_record (分页流式拉取)
    let dlqEmitted = 0;
    let offset = 0;
    const limit = 200;
    while (true) {
      const dlqRes = await fetchJson(
        `${hubBase}/api/v1/jobs/${encodeURIComponent(job)}/dlq?limit=${limit}&offset=${offset}`,
        { headers: hubHeaders },
      );
      if (dlqRes.status !== 200) {
        throw new CliError(4, `拉取 DLQ 失败 HTTP ${dlqRes.status}`);
      }
      const items: any[] = Array.isArray(dlqRes.data.items) ? dlqRes.data.items : [];
      for (const item of items) {
        dlqEmitted += 1;
        writeLine({
          type: "dlq_record",
          dlq_id: item.dlq_id,
          stage: item.stage,
          error_code: item.error_code,
          source_file: item.source_file,
          source_offset: item.source_offset,
        });
      }
      const total = Number(dlqRes.data.total ?? dlqEmitted);
      offset += items.length;
      if (items.length === 0 || offset >= total) break;
    }

    // 4. anomaly 检查
    let consistent = summary?.conservation?.balanced === true;
    if (!consistent) {
      writeLine({
        type: "anomaly",
        code: "ERR_CONSERVATION_MISMATCH",
        message: "job conservation check failed",
      });
    }
    if (Number(jobInfo.corrupt_frames ?? 0) > 0) {
      writeLine({
        type: "anomaly",
        code: "WARN_CORRUPT_FRAMES",
        message: `detected ${jobInfo.corrupt_frames} corrupt binary frames`,
      });
    }
    const cleanObjs = await listCleanObjects(osBase, bucket, job);
    if (Number(jobInfo.valid_records ?? 0) > 0 && cleanObjs.length === 0) {
      consistent = false;
      writeLine({
        type: "anomaly",
        code: "ERR_MISSING_CLEAN_OBJECTS",
        message: "valid_records > 0 but no clean objects found in objectstore",
      });
    }

    // 5. footer
    writeLine({
      type: "footer",
      total_lines: totalLines + 1,
      dlq_emitted: dlqEmitted,
      consistent,
      duration_ms: Date.now() - startMs,
    });
  } finally {
    if (!isStdout) {
      await new Promise<void>((resolve, reject) => {
        (outStream as fs.WriteStream).end(() => resolve());
        outStream.on("error", reject);
      });
    }
  }

  return 0;
}

async function main(): Promise<void> {
  const args = process.argv.slice(2);
  if (args.length === 0) {
    console.error("用法: sfctl <status|dlq replay|verify|diagnose> [选项]");
    process.exitCode = 2;
    return;
  }

  const sub = args[0];
  try {
    if (sub === "status") {
      process.exitCode = await cmdStatus(args.slice(1));
    } else if (sub === "dlq" && args[1] === "replay") {
      process.exitCode = await cmdDlqReplay(args.slice(2));
    } else if (sub === "verify") {
      process.exitCode = await cmdVerify(args.slice(1));
    } else if (sub === "diagnose") {
      process.exitCode = await cmdDiagnose(args.slice(1));
    } else {
      console.error(`未知子命令: ${args.slice(0, 2).join(" ")}`);
      process.exitCode = 2;
    }
  } catch (err: any) {
    if (err instanceof CliError) {
      console.error(err.message);
      process.exitCode = err.exitCode;
    } else {
      console.error(err?.message ?? String(err));
      process.exitCode = 4;
    }
  }
}

await main();
