import fs from "node:fs";
import readline from "node:readline";
import { Readable } from "node:stream";

function fail(code: number, msg: string): never {
  process.stderr.write(`${msg}\n`);
  process.exit(code);
}

function parseFlags(args: string[]): Record<string, string | boolean> {
  const flags: Record<string, string | boolean> = {};
  for (let i = 0; i < args.length; i++) {
    const a = args[i];
    if (!a.startsWith("--")) {
      fail(2, `Unexpected argument: ${a}`);
    }
    const key = a.slice(2);
    if (key === "dry-run" || key === "full") {
      flags[key] = true;
    } else {
      if (i + 1 >= args.length) {
        fail(2, `Missing value for --${key}`);
      }
      flags[key] = args[++i];
    }
  }
  return flags;
}

async function fetchJson(url: string, init?: RequestInit): Promise<{ status: number; data: any }> {
  let resp: Response;
  try {
    resp = await fetch(url, init);
  } catch (err: any) {
    fail(4, `Network error fetching ${url}: ${err?.message ?? err}`);
  }
  if (resp.status >= 500) {
    fail(4, `HTTP ${resp.status} from ${url}`);
  }
  let data: any = null;
  try {
    data = await resp.json();
  } catch {
    fail(4, `Invalid JSON response from ${url}`);
  }
  if (resp.status >= 400) {
    fail(4, `HTTP ${resp.status} from ${url}: ${JSON.stringify(data)}`);
  }
  return { status: resp.status, data };
}

async function cmdStatus(flags: Record<string, string | boolean>) {
  const hub = flags["hub"];
  if (typeof hub !== "string" || !hub) fail(2, "Missing --hub");
  const format = typeof flags["format"] === "string" ? flags["format"] : "json";
  if (format !== "json" && format !== "text") fail(2, "Invalid --format");

  const base = hub.replace(/\/+$/, "");
  const healthRes = await fetchJson(`${base}/health`);
  const metricsRes = await fetchJson(`${base}/api/v1/metrics`);

  const health = healthRes.data;
  const metrics = metricsRes.data;

  if (format === "json") {
    process.stdout.write(JSON.stringify({ health, metrics }, null, 2) + "\n");
  } else {
    process.stdout.write(
      `Hub: ${health.status} | Active: ${metrics.active_jobs} | Completed: ${metrics.completed_jobs}\n`
    );
  }

  const comps = health.components ?? {};
  const anyDown = Object.values(comps).some((v) => v !== "ok");
  if (health.status !== "ok" || anyDown) {
    process.exitCode = 3;
    return;
  }
  process.exitCode = 0;
}

async function cmdDlqReplay(flags: Record<string, string | boolean>) {
  const hub = flags["hub"];
  const job = flags["job"];
  if (typeof hub !== "string" || !hub) fail(2, "Missing --hub");
  if (typeof job !== "string" || !job) fail(2, "Missing --job");

  const format = typeof flags["format"] === "string" ? flags["format"] : "json";
  if (format !== "json" && format !== "text") fail(2, "Invalid --format");

  let overrideFixes: Record<string, any> | undefined;
  if (typeof flags["fix"] === "string") {
    try {
      const parsed = JSON.parse(flags["fix"]);
      if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
        fail(2, "--fix must be a JSON object");
      }
      overrideFixes = parsed;
    } catch {
      fail(2, "Invalid JSON in --fix");
    }
  }

  const body: Record<string, any> = {
    dry_run: Boolean(flags["dry-run"]),
  };
  if (typeof flags["error-code"] === "string") body.error_code = flags["error-code"];
  if (typeof flags["stage"] === "string") body.stage = flags["stage"];
  if (overrideFixes) body.override_fixes = overrideFixes;

  const tenant = typeof flags["tenant"] === "string" ? flags["tenant"] : "default";
  const base = hub.replace(/\/+$/, "");
  const res = await fetchJson(`${base}/api/v1/jobs/${encodeURIComponent(job)}/dlq/replay`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Tenant-ID": tenant },
    body: JSON.stringify(body),
  });

  if (format === "json") {
    process.stdout.write(JSON.stringify(res.data, null, 2) + "\n");
  } else {
    const d = res.data;
    process.stdout.write(
      `Replay job=${d.job_id} matched=${d.matched} replayed=${d.replayed} resolved=${d.resolved} still_failed=${d.still_failed}\n`
    );
  }
  process.exitCode = 0;
}

async function listCleanObjects(osBase: string, bucket: string, jobId: string): Promise<string[]> {
  const keys: string[] = [];
  let offset = 0;
  const limit = 200;
  const prefix = `jobs/${jobId}/clean/`;
  while (true) {
    const url = `${osBase}/buckets/${encodeURIComponent(bucket)}/objects?prefix=${encodeURIComponent(
      prefix
    )}&limit=${limit}&offset=${offset}`;
    const res = await fetchJson(url);
    const objs: any[] = res.data.objects ?? [];
    for (const o of objs) {
      if (typeof o.key === "string") keys.push(o.key);
    }
    if (keys.length >= (res.data.total ?? 0) || objs.length === 0) break;
    offset += objs.length;
  }
  keys.sort();
  return keys;
}

async function cmdVerify(flags: Record<string, string | boolean>) {
  const hub = flags["hub"];
  const osUrl = flags["objectstore"];
  const job = flags["job"];
  if (typeof hub !== "string" || !hub) fail(2, "Missing --hub");
  if (typeof osUrl !== "string" || !osUrl) fail(2, "Missing --objectstore");
  if (typeof job !== "string" || !job) fail(2, "Missing --job");

  const bucket = typeof flags["bucket"] === "string" ? flags["bucket"] : "streamforge";
  const full = Boolean(flags["full"]);
  let sampleLimit: number | null = null;
  if (typeof flags["sample"] === "string") {
    const n = Number(flags["sample"]);
    if (!Number.isInteger(n) || n <= 0) fail(2, "--sample must be a positive integer");
    if (!full) sampleLimit = n;
  }
  const format = typeof flags["format"] === "string" ? flags["format"] : "json";
  if (format !== "json" && format !== "text") fail(2, "Invalid --format");

  const tenant = typeof flags["tenant"] === "string" ? flags["tenant"] : "default";
  const hubBase = hub.replace(/\/+$/, "");
  const osBase = osUrl.replace(/\/+$/, "");

  const jobRes = await fetchJson(`${hubBase}/api/v1/jobs/${encodeURIComponent(job)}`, {
    headers: { "X-Tenant-ID": tenant },
  });
  const sumRes = await fetchJson(`${hubBase}/api/v1/jobs/${encodeURIComponent(job)}/summary`, {
    headers: { "X-Tenant-ID": tenant },
  });
  const jobData = jobRes.data;
  const sumData = sumRes.data;

  const issues: string[] = [];
  const cons = sumData.conservation ?? {};
  const tot = Number(cons.total_records ?? jobData.total_records ?? 0);
  const val = Number(cons.valid_records ?? jobData.valid_records ?? 0);
  const dup = Number(cons.duplicate_records ?? jobData.duplicate_records ?? 0);
  const dlq = Number(cons.dlq_records ?? jobData.dlq_records ?? 0);
  const conservationOk = tot === val + dup + dlq;
  if (!conservationOk) {
    issues.push(`conservation mismatch: ${tot} != ${val} + ${dup} + ${dlq}`);
  }

  const keys = await listCleanObjects(osBase, bucket, job);
  const seenIds = new Set<string>();
  let objectsScanned = 0;
  let recordsScanned = 0;
  let duplicateInSink = 0;
  const aggCalc: Record<string, { count: number; sum: number }> = {};

  for (const key of keys) {
    if (sampleLimit !== null && recordsScanned >= sampleLimit) break;
    let resp: Response;
    try {
      resp = await fetch(`${osBase}/buckets/${encodeURIComponent(bucket)}/objects/${key}`);
    } catch (err: any) {
      fail(4, `Network error fetching object ${key}: ${err?.message ?? err}`);
    }
    if (!resp.ok || !resp.body) {
      fail(4, `Failed to fetch object ${key}: HTTP ${resp.status}`);
    }
    objectsScanned++;
    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let leftover = "";
    let stopEarly = false;
    while (!stopEarly) {
      const { value, done } = await reader.read();
      if (done) break;
      const chunk = leftover + decoder.decode(value, { stream: true });
      const lines = chunk.split(/\r?\n/);
      leftover = lines.pop() ?? "";
      for (const line of lines) {
        const trimmed = line.trim();
        if (!trimmed) continue;
        if (sampleLimit !== null && recordsScanned >= sampleLimit) {
          stopEarly = true;
          await reader.cancel();
          break;
        }
        recordsScanned++;
        let rec: any;
        try {
          rec = JSON.parse(trimmed);
        } catch {
          issues.push(`corrupt json line in ${key}`);
          continue;
        }
        const eid = rec.event_id;
        if (typeof eid !== "string" || !eid) {
          issues.push(`missing event_id in ${key}`);
          continue;
        }
        if (seenIds.has(eid)) {
          duplicateInSink++;
        } else {
          seenIds.add(eid);
        }
        if (full) {
          const ak = `${rec.device_id}::${rec.metric}`;
          if (!aggCalc[ak]) aggCalc[ak] = { count: 0, sum: 0 };
          aggCalc[ak].count += 1;
          aggCalc[ak].sum += Number(rec.value ?? 0);
        }
      }
    }
    if (!stopEarly && leftover.trim()) {
      if (sampleLimit === null || recordsScanned < sampleLimit) {
        recordsScanned++;
        try {
          const rec = JSON.parse(leftover.trim());
          const eid = rec.event_id;
          if (typeof eid !== "string" || !eid) {
            issues.push(`missing event_id in ${key}`);
          } else if (seenIds.has(eid)) {
            duplicateInSink++;
          } else {
            seenIds.add(eid);
          }
          if (full && typeof eid === "string" && eid) {
            const ak = `${rec.device_id}::${rec.metric}`;
            if (!aggCalc[ak]) aggCalc[ak] = { count: 0, sum: 0 };
            aggCalc[ak].count += 1;
            aggCalc[ak].sum += Number(rec.value ?? 0);
          }
        } catch {
          issues.push(`corrupt json line in ${key}`);
        }
      }
    }
  }

  if (duplicateInSink > 0) {
    issues.push(`duplicate event_id in sink: ${duplicateInSink}`);
  }
  if (sampleLimit === null && seenIds.size !== val) {
    issues.push(`unique_event_ids (${seenIds.size}) != valid_records (${val})`);
  }

  let aggregateOk = true;
  if (full) {
    const expectedAggs: Record<string, any> = sumData.aggregates ?? {};
    const allKeys = new Set([...Object.keys(expectedAggs), ...Object.keys(aggCalc)]);
    for (const ak of allKeys) {
      const exp = expectedAggs[ak];
      const act = aggCalc[ak];
      if (!exp || !act) {
        aggregateOk = false;
        issues.push(`aggregate key mismatch for ${ak}`);
        continue;
      }
      if (Number(exp.count) !== act.count || Math.abs(Number(exp.sum) - act.sum) > 1e-3) {
        aggregateOk = false;
        issues.push(`aggregate value mismatch for ${ak}`);
      }
    }
  }

  const consistent = conservationOk && duplicateInSink === 0 && aggregateOk && issues.length === 0;
  const out = {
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
    process.stdout.write(JSON.stringify(out, null, 2) + "\n");
  } else {
    process.stdout.write(`verify job=${job} consistent=${consistent} issues=${issues.length}\n`);
  }
  process.exitCode = consistent ? 0 : 5;
}

async function cmdDiagnose(flags: Record<string, string | boolean>) {
  const hub = flags["hub"];
  const osUrl = flags["objectstore"];
  const job = flags["job"];
  const outPath = flags["out"];
  if (typeof hub !== "string" || !hub) fail(2, "Missing --hub");
  if (typeof osUrl !== "string" || !osUrl) fail(2, "Missing --objectstore");
  if (typeof job !== "string" || !job) fail(2, "Missing --job");
  if (typeof outPath !== "string" || !outPath) fail(2, "Missing --out");

  const tenant = typeof flags["tenant"] === "string" ? flags["tenant"] : "default";
  const startMs = Date.now();
  const hubBase = hub.replace(/\/+$/, "");

  const healthRes = await fetchJson(`${hubBase}/health`);
  const jobRes = await fetchJson(`${hubBase}/api/v1/jobs/${encodeURIComponent(job)}`, {
    headers: { "X-Tenant-ID": tenant },
  });
  const sumRes = await fetchJson(`${hubBase}/api/v1/jobs/${encodeURIComponent(job)}/summary`, {
    headers: { "X-Tenant-ID": tenant },
  });

  const outStream: NodeJS.WritableStream =
    outPath === "-" ? process.stdout : fs.createWriteStream(outPath, { encoding: "utf-8" });

  let totalLines = 0;
  const writeLine = (obj: any) => {
    outStream.write(JSON.stringify(obj) + "\n");
    totalLines++;
  };

  writeLine({
    type: "header",
    job_id: job,
    generated_at: new Date().toISOString(),
    job_status: jobRes.data.status,
    hub_status: healthRes.data.status,
  });

  const aggs = sumRes.data.aggregates ?? {};
  for (const agg of Object.values<any>(aggs)) {
    writeLine({
      type: "device_summary",
      device_id: agg.device_id,
      metric: agg.metric,
      count: agg.count,
      min: agg.min,
      max: agg.max,
      avg: agg.avg,
    });
  }

  let dlqEmitted = 0;
  let offset = 0;
  const limit = 200;
  while (true) {
    const dlqRes = await fetchJson(
      `${hubBase}/api/v1/jobs/${encodeURIComponent(job)}/dlq?limit=${limit}&offset=${offset}`,
      { headers: { "X-Tenant-ID": tenant } }
    );
    const items: any[] = dlqRes.data.items ?? [];
    for (const it of items) {
      writeLine({
        type: "dlq_record",
        dlq_id: it.dlq_id,
        stage: it.stage,
        error_code: it.error_code,
        source_file: it.source_file,
        source_offset: it.source_offset,
      });
      dlqEmitted++;
    }
    if (offset + items.length >= (dlqRes.data.total ?? 0) || items.length === 0) break;
    offset += items.length;
  }

  const cons = sumRes.data.conservation ?? {};
  const consistent = Boolean(cons.balanced ?? true);
  if (!consistent) {
    writeLine({
      type: "anomaly",
      code: "ERR_CONSERVATION",
      message: "record conservation check failed",
    });
  }
  if (Number(jobRes.data.corrupt_frames ?? 0) > 0) {
    writeLine({
      type: "anomaly",
      code: "WARN_CORRUPT_FRAMES",
      message: `detected ${jobRes.data.corrupt_frames} corrupt frames`,
    });
  }

  writeLine({
    type: "footer",
    total_lines: totalLines + 1,
    dlq_emitted: dlqEmitted,
    consistent,
    duration_ms: Date.now() - startMs,
  });

  if (outPath !== "-") {
    await new Promise<void>((resolve) => (outStream as fs.WriteStream).end(resolve));
  }
  process.exitCode = 0;
}

async function main() {
  const args = process.argv.slice(2);
  if (args.length === 0) fail(2, "Missing subcommand");

  if (args[0] === "dlq" && args[1] === "replay") {
    await cmdDlqReplay(parseFlags(args.slice(2)));
  } else if (args[0] === "status") {
    await cmdStatus(parseFlags(args.slice(1)));
  } else if (args[0] === "verify") {
    await cmdVerify(parseFlags(args.slice(1)));
  } else if (args[0] === "diagnose") {
    await cmdDiagnose(parseFlags(args.slice(1)));
  } else {
    fail(2, `Unknown subcommand: ${args[0]}`);
  }
}

main();
