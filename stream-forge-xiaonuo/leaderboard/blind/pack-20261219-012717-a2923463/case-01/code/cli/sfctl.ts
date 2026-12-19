#!/usr/bin/env node
/**
 * 模块四：StreamForge Hub 配套运维与诊断命令行工具（Node 24 原生 TypeScript）。
 * 仅使用可擦除 TypeScript 语法，零 npm 依赖，零编译步骤。
 */
import { createWriteStream } from "node:fs";
import { once } from "node:events";
import { Writable } from "node:stream";

interface HealthResponse {
  status: string;
  components?: Record<string, string>;
  uptime_sec?: number;
}

interface JobResponse {
  job_id: string;
  status: string;
  total_frames?: number;
  control_frames?: number;
  corrupt_frames?: number;
  encoding_fallbacks?: number;
  total_records: number;
  valid_records: number;
  duplicate_records: number;
  dlq_records: number;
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
  conservation?: {
    total_records: number;
    valid_records: number;
    duplicate_records: number;
    dlq_records: number;
    balanced: boolean;
  };
  aggregates?: Record<string, AggregateEntry>;
  degraded_cache?: boolean;
}

interface ObjectListResponse {
  total: number;
  objects: Array<{ key: string; size?: number; etag?: string }>;
}

interface DlqItem {
  dlq_id: string;
  stage: string;
  error_code: string;
  source_file: string;
  source_offset: number;
}

interface DlqListResponse {
  job_id: string;
  total: number;
  offset: number;
  limit: number;
  items: DlqItem[];
}

class CliError extends Error {
  exitCode: number;
  constructor(message: string, exitCode: number) {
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

function trimSlash(url: string): string {
  return url.replace(/\/+$/, "");
}

function parseFlags(
  args: string[],
  valueFlags: Set<string>,
  boolFlags: Set<string>,
): { values: Map<string, string>; bools: Set<string> } {
  const values = new Map<string, string>();
  const bools = new Set<string>();
  let i = 0;
  while (i < args.length) {
    const token = args[i];
    if (!token.startsWith("--")) {
      throw new CliError(`未知位置参数: ${token}`, 2);
    }
    const eqIdx = token.indexOf("=");
    if (eqIdx !== -1) {
      const name = token.slice(0, eqIdx);
      const val = token.slice(eqIdx + 1);
      if (!valueFlags.has(name)) {
        throw new CliError(`未知或不支持赋值的参数: ${name}`, 2);
      }
      values.set(name, val);
      i += 1;
      continue;
    }
    if (boolFlags.has(token)) {
      bools.add(token);
      i += 1;
      continue;
    }
    if (valueFlags.has(token)) {
      if (i + 1 >= args.length) {
        throw new CliError(`参数 ${token} 缺少取值`, 2);
      }
      values.set(token, args[i + 1]);
      i += 2;
      continue;
    }
    throw new CliError(`未知参数: ${token}`, 2);
  }
  return { values, bools };
}

const TENANT_ID_RE = /^[A-Za-z0-9._-]{1,64}$/;

function resolveTenant(values: Map<string, string>): string {
  const raw = values.get("--tenant");
  if (raw === undefined) {
    return "default";
  }
  const tid = raw.trim();
  if (!TENANT_ID_RE.test(tid)) {
    throw new CliError(`--tenant 非法（须匹配 ^[A-Za-z0-9._-]{1,64}$）: ${raw}`, 2);
  }
  return tid;
}

function tenantHeaders(tenantId: string, extra?: Record<string, string>): Record<string, string> {
  return {
    ...(extra ?? {}),
    "X-Tenant-ID": tenantId,
  };
}

function requireFlag(values: Map<string, string>, name: string): string {
  const v = values.get(name);
  if (v === undefined || v.trim() === "") {
    throw new CliError(`缺少必填参数: ${name}`, 2);
  }
  return v.trim();
}

async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  let resp: Response;
  try {
    resp = await fetch(url, init);
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    throw new CliError(`网络请求失败 (${url}): ${msg}`, 4);
  }
  if (!resp.ok) {
    let detail = "";
    try {
      detail = (await resp.text()).slice(0, 300);
    } catch {
      // ignore
    }
    throw new CliError(`HTTP ${resp.status} (${url}): ${detail}`, 4);
  }
  try {
    return (await resp.json()) as T;
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    throw new CliError(`响应 JSON 解析失败 (${url}): ${msg}`, 4);
  }
}

async function* streamResponseLines(resp: Response): AsyncGenerator<string> {
  if (!resp.body) {
    return;
  }
  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let remainder = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) {
        break;
      }
      remainder += decoder.decode(value, { stream: true });
      let idx = remainder.indexOf("\n");
      while (idx !== -1) {
        const line = remainder.slice(0, idx).replace(/\r$/, "");
        remainder = remainder.slice(idx + 1);
        yield line;
        idx = remainder.indexOf("\n");
      }
    }
    remainder += decoder.decode();
    if (remainder.length > 0) {
      yield remainder.replace(/\r$/, "");
    }
  } finally {
    try {
      await reader.cancel();
    } catch {
      // ignore
    }
  }
}

async function listAllObjects(osUrl: string, bucket: string, prefix: string): Promise<Array<{ key: string; size?: number }>> {
  const result: Array<{ key: string; size?: number }> = [];
  const limit = 200;
  let offset = 0;
  while (true) {
    const url = `${osUrl}/buckets/${encodeURIComponent(bucket)}/objects?prefix=${encodeURIComponent(prefix)}&limit=${limit}&offset=${offset}`;
    const page = await fetchJson<ObjectListResponse>(url);
    const items = Array.isArray(page.objects) ? page.objects : [];
    for (const item of items) {
      if (item && typeof item.key === "string") {
        result.push(item);
      }
    }
    if (items.length < limit || (typeof page.total === "number" && result.length >= page.total)) {
      break;
    }
    offset += items.length;
  }
  return result;
}

async function headObjectExists(osUrl: string, bucket: string, key: string): Promise<boolean> {
  const url = `${osUrl}/buckets/${encodeURIComponent(bucket)}/objects/${encodeObjectKey(key)}`;
  try {
    const resp = await fetch(url, { method: "HEAD" });
    return resp.status === 200;
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    throw new CliError(`ObjectStore HEAD 请求失败 (${url}): ${msg}`, 4);
  }
}

async function writeLine(stream: Writable, line: string): Promise<void> {
  const ok = stream.write(line + "\n");
  if (!ok) {
    await once(stream, "drain");
  }
}

async function cmdStatus(args: string[]): Promise<number> {
  const { values } = parseFlags(args, new Set(["--hub", "--tenant", "--format"]), new Set());
  const hubUrl = trimSlash(requireFlag(values, "--hub"));
  const tenantId = resolveTenant(values);
  const fmt = (values.get("--format") ?? "text").trim();
  if (fmt !== "json" && fmt !== "text") {
    throw new CliError(`--format 仅支持 json 或 text，收到: ${fmt}`, 2);
  }

  const hdrs = tenantHeaders(tenantId);
  const health = await fetchJson<HealthResponse>(`${hubUrl}/health`, { headers: hdrs });
  const metrics = await fetchJson<Record<string, unknown>>(`${hubUrl}/api/v1/metrics`, { headers: hdrs });

  const components = health.components ?? {};
  const allComponentsOk = Object.values(components).every((v) => v === "ok");
  const isHealthy = health.status === "ok" && allComponentsOk;

  if (fmt === "json") {
    process.stdout.write(JSON.stringify({ health, metrics }, null, 2) + "\n");
  } else {
    const compSummary = Object.entries(components)
      .map(([k, v]) => `${k}=${v}`)
      .join(", ");
    process.stdout.write(`Hub Status: ${health.status} (${compSummary || "no-components"})\n`);
    process.stdout.write(`Uptime: ${health.uptime_sec ?? 0}s | Queue: ${String(metrics.queue_depth ?? 0)}/${String(metrics.queue_capacity ?? 0)} | Active: ${String(metrics.active_jobs ?? 0)}\n`);
  }

  return isHealthy ? 0 : 3;
}

async function cmdDlqReplay(args: string[]): Promise<number> {
  const { values, bools } = parseFlags(
    args,
    new Set(["--hub", "--job", "--tenant", "--error-code", "--stage", "--fix", "--format"]),
    new Set(["--dry-run"]),
  );
  const hubUrl = trimSlash(requireFlag(values, "--hub"));
  const jobId = requireFlag(values, "--job");
  const tenantId = resolveTenant(values);
  const fmt = (values.get("--format") ?? "json").trim();
  if (fmt !== "json" && fmt !== "text") {
    throw new CliError(`--format 仅支持 json 或 text，收到: ${fmt}`, 2);
  }

  const body: Record<string, unknown> = {
    dry_run: bools.has("--dry-run"),
  };
  const errCode = values.get("--error-code");
  if (errCode !== undefined) {
    body.error_code = errCode;
  }
  const stage = values.get("--stage");
  if (stage !== undefined) {
    body.stage = stage;
  }
  const fixRaw = values.get("--fix");
  if (fixRaw !== undefined) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(fixRaw);
    } catch {
      throw new CliError("--fix 必须是合法 JSON 对象", 2);
    }
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new CliError("--fix 必须是合法 JSON 对象（不能为数组或基本类型）", 2);
    }
    body.override_fixes = parsed;
  }

  const res = await fetchJson<Record<string, unknown>>(
    `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq/replay`,
    {
      method: "POST",
      headers: tenantHeaders(tenantId, { "Content-Type": "application/json" }),
      body: JSON.stringify(body),
    },
  );

  if (fmt === "json") {
    process.stdout.write(JSON.stringify(res, null, 2) + "\n");
  } else {
    process.stdout.write(
      `DLQ Replay [${jobId}]: matched=${String(res.matched)} replayed=${String(res.replayed)} resolved=${String(res.resolved)} still_failed=${String(res.still_failed)} skipped=${String(res.skipped_already_replayed)} dry_run=${String(res.dry_run)}\n`,
    );
  }
  return 0;
}

async function cmdVerify(args: string[]): Promise<number> {
  const { values, bools } = parseFlags(
    args,
    new Set(["--hub", "--objectstore", "--job", "--tenant", "--bucket", "--sample", "--format"]),
    new Set(["--full"]),
  );
  const hubUrl = trimSlash(requireFlag(values, "--hub"));
  const osUrl = trimSlash(requireFlag(values, "--objectstore"));
  const jobId = requireFlag(values, "--job");
  const tenantId = resolveTenant(values);
  const bucket = (values.get("--bucket") ?? "streamforge").trim();
  const isFull = bools.has("--full");
  const fmt = (values.get("--format") ?? "json").trim();
  if (fmt !== "json" && fmt !== "text") {
    throw new CliError(`--format 仅支持 json 或 text，收到: ${fmt}`, 2);
  }

  let sampleLimit: number | null = null;
  const sampleRaw = values.get("--sample");
  if (sampleRaw !== undefined) {
    const parsed = Number(sampleRaw);
    if (!Number.isInteger(parsed) || parsed < 1) {
      throw new CliError(`--sample 必须为正整数，收到: ${sampleRaw}`, 2);
    }
    sampleLimit = parsed;
  }

  const hdrs = tenantHeaders(tenantId);
  const job = await fetchJson<JobResponse>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: hdrs });
  const summary = await fetchJson<SummaryResponse>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, { headers: hdrs });

  const issues: string[] = [];
  const totalRec = Number(job.total_records ?? 0);
  const validRec = Number(job.valid_records ?? 0);
  const dupRec = Number(job.duplicate_records ?? 0);
  const dlqRec = Number(job.dlq_records ?? 0);

  let conservationOk = totalRec === validRec + dupRec + dlqRec;
  if (!conservationOk) {
    issues.push(`账目不守恒: total=${totalRec} != valid(${validRec})+dup(${dupRec})+dlq(${dlqRec})`);
  }
  if (summary.conservation) {
    if (summary.conservation.balanced === false) {
      conservationOk = false;
      issues.push("summary.conservation.balanced 为 false");
    }
    if (
      summary.conservation.total_records !== totalRec ||
      summary.conservation.valid_records !== validRec ||
      summary.conservation.duplicate_records !== dupRec ||
      summary.conservation.dlq_records !== dlqRec
    ) {
      conservationOk = false;
      issues.push("summary 与 job 计数不一致");
    }
  }

  if (job.status === "completed") {
    const hasSummaryObj = await headObjectExists(osUrl, bucket, `jobs/${jobId}/summary.json`);
    if (!hasSummaryObj) {
      issues.push(`缺少汇总对象: jobs/${jobId}/summary.json`);
    }
  }

  const prefix = `jobs/${jobId}/clean/`;
  const objects = await listAllObjects(osUrl, bucket, prefix);
  objects.sort((a, b) => a.key.localeCompare(b.key));

  let objectsScanned = 0;
  let recordsScanned = 0;
  let duplicateInSink = 0;
  const seenEventIds = new Set<string>();
  const recomputedAgg = new Map<string, { count: number; sum: number }>();

  const useSampleMode = sampleLimit !== null && !isFull;

  for (const obj of objects) {
    if (useSampleMode && sampleLimit !== null && recordsScanned >= sampleLimit) {
      break;
    }
    const objUrl = `${osUrl}/buckets/${encodeURIComponent(bucket)}/objects/${encodeObjectKey(obj.key)}`;
    let resp: Response;
    try {
      resp = await fetch(objUrl);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      throw new CliError(`读取对象失败 (${obj.key}): ${msg}`, 4);
    }
    if (!resp.ok) {
      issues.push(`对象读取返回 HTTP ${resp.status}: ${obj.key}`);
      continue;
    }

    objectsScanned += 1;
    for await (const line of streamResponseLines(resp)) {
      const trimmed = line.trim();
      if (!trimmed) {
        continue;
      }
      let rec: Record<string, unknown>;
      try {
        const parsed = JSON.parse(trimmed);
        if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
          issues.push(`对象 ${obj.key} 含非对象 JSON 行`);
          continue;
        }
        rec = parsed as Record<string, unknown>;
      } catch {
        issues.push(`对象 ${obj.key} 含损坏 JSON 行`);
        continue;
      }

      recordsScanned += 1;
      const eid = typeof rec.event_id === "string" ? rec.event_id : "";
      if (!eid) {
        issues.push(`对象 ${obj.key} 含缺失 event_id 的洁净记录`);
      } else if (seenEventIds.has(eid)) {
        duplicateInSink += 1;
      } else {
        seenEventIds.add(eid);
      }

      if (isFull) {
        const dev = String(rec.device_id ?? "");
        const metric = String(rec.metric ?? "");
        const val = Number(rec.value);
        if (Number.isFinite(val)) {
          const k = `${dev}::${metric}`;
          const prev = recomputedAgg.get(k);
          if (prev) {
            prev.count += 1;
            prev.sum += val;
          } else {
            recomputedAgg.set(k, { count: 1, sum: val });
          }
        } else {
          issues.push(`对象 ${obj.key} 含非数值 value (event_id=${eid})`);
        }
      }

      if (useSampleMode && sampleLimit !== null && recordsScanned >= sampleLimit) {
        break;
      }
    }
  }

  if (duplicateInSink > 0) {
    issues.push(`对象存储洁净分片存在重复 event_id: ${duplicateInSink}`);
  }

  if (!useSampleMode && seenEventIds.size !== validRec) {
    issues.push(`对象存储唯一记录数 (${seenEventIds.size}) != valid_records (${validRec})`);
  }

  let aggregateOk = true;
  if (isFull) {
    const expectedAgg = summary.aggregates ?? {};
    const allKeys = new Set<string>([...Object.keys(expectedAgg), ...recomputedAgg.keys()]);
    for (const k of allKeys) {
      const exp = expectedAgg[k];
      const act = recomputedAgg.get(k);
      if (!exp || !act) {
        aggregateOk = false;
        issues.push(`聚合键不一致: ${k} (expected=${Boolean(exp)}, actual=${Boolean(act)})`);
        continue;
      }
      if (exp.count !== act.count) {
        aggregateOk = false;
        issues.push(`聚合 count 偏差 [${k}]: expected=${exp.count} actual=${act.count}`);
      }
      if (Math.abs(exp.sum - act.sum) > 1e-3) {
        aggregateOk = false;
        issues.push(`聚合 sum 偏差 [${k}]: expected=${exp.sum} actual=${act.sum}`);
      }
    }
  }

  const consistent = issues.length === 0 && conservationOk && aggregateOk && duplicateInSink === 0;
  const output = {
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

  if (fmt === "json") {
    process.stdout.write(JSON.stringify(output, null, 2) + "\n");
  } else {
    process.stdout.write(
      `Verify [${jobId}]: consistent=${consistent} objects=${objectsScanned} records=${recordsScanned} unique=${seenEventIds.size} dup_in_sink=${duplicateInSink}\n`,
    );
    for (const issue of issues) {
      process.stdout.write(`  - ${issue}\n`);
    }
  }

  return consistent ? 0 : 5;
}

async function cmdDiagnose(args: string[]): Promise<number> {
  const startedAt = performance.now();
  const { values } = parseFlags(
    args,
    new Set(["--hub", "--objectstore", "--job", "--tenant", "--bucket", "--out", "--format"]),
    new Set(),
  );
  const hubUrl = trimSlash(requireFlag(values, "--hub"));
  const osUrl = trimSlash(requireFlag(values, "--objectstore"));
  const jobId = requireFlag(values, "--job");
  const tenantId = resolveTenant(values);
  const bucket = (values.get("--bucket") ?? "streamforge").trim();
  const outPath = requireFlag(values, "--out");
  const fmt = (values.get("--format") ?? "ndjson").trim();
  if (fmt !== "ndjson") {
    throw new CliError(`diagnose --format 仅支持 ndjson，收到: ${fmt}`, 2);
  }

  const hdrs = tenantHeaders(tenantId);
  const health = await fetchJson<HealthResponse>(`${hubUrl}/health`, { headers: hdrs });
  const job = await fetchJson<JobResponse>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}`, { headers: hdrs });
  const summary = await fetchJson<SummaryResponse>(`${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/summary`, { headers: hdrs });

  const useStdout = outPath === "-";
  const outStream: Writable = useStdout ? process.stdout : createWriteStream(outPath, { encoding: "utf8" });

  let totalLines = 0;
  let dlqEmitted = 0;
  let consistent = true;

  try {
    // 1. header
    await writeLine(
      outStream,
      JSON.stringify({
        type: "header",
        job_id: jobId,
        generated_at: new Date().toISOString(),
        job_status: job.status,
        hub_status: health.status,
      }),
    );
    totalLines += 1;

    // 2. device_summary
    const aggs = summary.aggregates ?? {};
    const aggKeys = Object.keys(aggs).sort();
    for (const k of aggKeys) {
      const a = aggs[k];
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
        }),
      );
      totalLines += 1;
    }

    // 3. 分页流式输出 dlq_record
    const pageLimit = 200;
    let offset = 0;
    while (true) {
      const dlqPage = await fetchJson<DlqListResponse>(
        `${hubUrl}/api/v1/jobs/${encodeURIComponent(jobId)}/dlq?limit=${pageLimit}&offset=${offset}`,
        { headers: hdrs },
      );
      const items = Array.isArray(dlqPage.items) ? dlqPage.items : [];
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
          }),
        );
        totalLines += 1;
        dlqEmitted += 1;
      }
      if (items.length < pageLimit || offset + items.length >= dlqPage.total) {
        break;
      }
      offset += items.length;
    }

    // 4. anomaly 检测与输出
    const totalRec = Number(job.total_records ?? 0);
    const validRec = Number(job.valid_records ?? 0);
    const dupRec = Number(job.duplicate_records ?? 0);
    const dlqRec = Number(job.dlq_records ?? 0);
    if (totalRec !== validRec + dupRec + dlqRec) {
      consistent = false;
      await writeLine(
        outStream,
        JSON.stringify({
          type: "anomaly",
          code: "CONSERVATION_MISMATCH",
          message: `total=${totalRec} != valid(${validRec})+dup(${dupRec})+dlq(${dlqRec})`,
        }),
      );
      totalLines += 1;
    }
    if ((job.corrupt_frames ?? 0) > 0) {
      await writeLine(
        outStream,
        JSON.stringify({
          type: "anomaly",
          code: "CORRUPT_FRAMES_DETECTED",
          message: `检测到 ${job.corrupt_frames} 个损坏二进制帧`,
        }),
      );
      totalLines += 1;
    }
    if (job.degraded_cache) {
      await writeLine(
        outStream,
        JSON.stringify({
          type: "anomaly",
          code: "CACHE_DEGRADED",
          message: "Cache 组件处于降级状态",
        }),
      );
      totalLines += 1;
    }
    if (job.status === "completed") {
      const hasSummary = await headObjectExists(osUrl, bucket, `jobs/${jobId}/summary.json`);
      if (!hasSummary) {
        consistent = false;
        await writeLine(
          outStream,
          JSON.stringify({
            type: "anomaly",
            code: "MISSING_SUMMARY_OBJECT",
            message: `缺少对象 jobs/${jobId}/summary.json`,
          }),
        );
        totalLines += 1;
      }
    }

    // 5. footer（total_lines 含 header 与 footer）
    const durationMs = Math.round((performance.now() - startedAt) * 100) / 100;
    await writeLine(
      outStream,
      JSON.stringify({
        type: "footer",
        total_lines: totalLines + 1,
        dlq_emitted: dlqEmitted,
        consistent,
        duration_ms: durationMs,
      }),
    );

    if (!useStdout) {
      outStream.end();
      await once(outStream, "finish");
    }
  } catch (err) {
    if (!useStdout) {
      outStream.destroy();
    }
    throw err;
  }

  return 0;
}

async function main(): Promise<void> {
  const argv = process.argv.slice(2);
  if (argv.length === 0) {
    throw new CliError("缺少子命令，支持: status | dlq replay | verify | diagnose", 2);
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
    throw new CliError(`未知子命令: ${argv.slice(0, 2).join(" ")}`, 2);
  }

  process.exitCode = exitCode;
}

main().catch((err: unknown) => {
  if (err instanceof CliError) {
    process.stderr.write(`错误: ${err.message}\n`);
    process.exitCode = err.exitCode;
  } else {
    const msg = err instanceof Error ? err.message : String(err);
    process.stderr.write(`未预期错误: ${msg}\n`);
    process.exitCode = 4;
  }
});
