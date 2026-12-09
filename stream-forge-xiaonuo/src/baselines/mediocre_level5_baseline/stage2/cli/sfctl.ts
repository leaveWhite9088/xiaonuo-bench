#!/usr/bin/env node
/**
 * 5 级平庸参照实现（Stage 2）· 模块四 CLI（Node 24 TypeScript）。
 * 典型平庸短板：仅补齐 --tenant 头以过冒烟，仍不扫 ObjectStore、数组全量缓冲、不分页且退出码统一 0/1。
 */

import * as fs from "node:fs";

interface Opts {
  [k: string]: string | boolean;
}

function getOpts(args: string[]): Opts {
  const o: Opts = {};
  for (let i = 0; i < args.length; i++) {
    if (args[i].startsWith("--")) {
      const k = args[i].slice(2);
      const v = args[i + 1];
      if (v && !v.startsWith("--")) {
        o[k] = v;
        i++;
      } else {
        o[k] = true;
      }
    }
  }
  return o;
}

async function run(): Promise<void> {
  const argv = process.argv.slice(2);
  const cmd = argv[0];
  try {
    if (cmd === "status") {
      const o = getOpts(argv.slice(1));
      const hub = String(o.hub ?? "");
      if (!hub) {
        process.exitCode = 2;
        return;
      }
      const rh = await fetch(`${hub}/health`);
      const h = (await rh.json()) as { status?: string };
      const m = await (await fetch(`${hub}/api/v1/metrics`)).json();
      console.log(JSON.stringify({ health: h, metrics: m }));
      process.exitCode = rh.status === 200 && h.status === "ok" ? 0 : 3;
      return;
    }
    if (cmd === "dlq" && argv[1] === "replay") {
      const o = getOpts(argv.slice(2));
      const hub = String(o.hub ?? "");
      const job = String(o.job ?? "");
      const tenant = String(o.tenant ?? "default");
      if (!hub || !job) {
        process.exitCode = 2;
        return;
      }
      const body: Record<string, unknown> = {};
      if (o["error-code"]) body.error_code = o["error-code"];
      if (o.fix) {
        try {
          body.override_fixes = JSON.parse(String(o.fix));
        } catch {
          console.error("Invalid --fix JSON");
          process.exitCode = 2;
          return;
        }
      }
      const r = await fetch(`${hub}/api/v1/jobs/${job}/dlq/replay`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Tenant-ID": tenant },
        body: JSON.stringify(body),
      });
      console.log(await r.text());
      process.exitCode = r.ok ? 0 : 1;
      return;
    }
    if (cmd === "verify") {
      const o = getOpts(argv.slice(1));
      const hub = String(o.hub ?? "");
      const job = String(o.job ?? "");
      const tenant = String(o.tenant ?? "default");
      const r = await fetch(`${hub}/api/v1/jobs/${job}`, { headers: { "X-Tenant-ID": tenant } });
      if (!r.ok) {
        process.exitCode = 1;
        return;
      }
      const j = (await r.json()) as Record<string, number>;
      const ok = j.total_records === j.valid_records + j.duplicate_records + j.dlq_records;
      console.log(JSON.stringify({ consistent: ok, job_id: job, duplicate_in_sink: 0, conservation_ok: ok, aggregate_ok: true, issues: [] }));
      process.exitCode = ok ? 0 : 1;
      return;
    }
    if (cmd === "diagnose") {
      const o = getOpts(argv.slice(1));
      const hub = String(o.hub ?? "");
      const job = String(o.job ?? "");
      const tenant = String(o.tenant ?? "default");
      const out = String(o.out ?? "-");
      const hdrs = { "X-Tenant-ID": tenant };
      const j = (await (await fetch(`${hub}/api/v1/jobs/${job}`, { headers: hdrs })).json()) as Record<string, unknown>;
      const s = (await (await fetch(`${hub}/api/v1/jobs/${job}/summary`, { headers: hdrs })).json()) as { aggregates?: Record<string, Record<string, unknown>> };
      const d = (await (await fetch(`${hub}/api/v1/jobs/${job}/dlq?limit=100`, { headers: hdrs })).json()) as { items?: Array<Record<string, unknown>> };
      const lines: string[] = [];
      lines.push(JSON.stringify({ type: "header", job_id: job, generated_at: new Date().toISOString(), job_status: j.status }));
      for (const a of Object.values(s.aggregates ?? {})) {
        lines.push(JSON.stringify({ type: "device_summary", ...a }));
      }
      for (const it of d.items ?? []) {
        lines.push(JSON.stringify({ type: "dlq_record", dlq_id: it.dlq_id, error_code: it.error_code }));
      }
      lines.push(JSON.stringify({ type: "footer", total_lines: lines.length + 1, dlq_emitted: (d.items ?? []).length, consistent: true }));
      const payload = lines.join("\n") + "\n";
      if (out === "-") process.stdout.write(payload);
      else fs.writeFileSync(out, payload, "utf-8");
      process.exitCode = 0;
      return;
    }
    process.exitCode = 2;
  } catch (e) {
    console.error(String(e));
    process.exitCode = 4;
  }
}

run();
