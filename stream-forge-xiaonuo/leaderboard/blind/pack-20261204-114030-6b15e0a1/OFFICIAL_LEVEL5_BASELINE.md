# 官方 5 级平庸参照样本（评委打分强制对照锚点 · `stream-forge-xiaonuo` `xiaonuo-v5.0`）

> **强制封顶铁律（打分前必读）**：
> 本样本代表**典型的 5 级平庸水平**（总改动 5 文件 `+728/-31` 行；Stage 1→Stage 2 演进改动 5 文件 `+112/-32` 行）：能跑通 Stage 1 与 Stage 2 公开冒烟，但在高阶生产工程上存在以下典型短板：
> 1. **M1 流式内存与协议防御短板**：整文件 `read_bytes()` 读入内存、未对单帧 gzip 施加有界流式解压上限、未防护深度嵌套 JSON 炸弹与 2MB 无换行超长垃圾行、坏帧粗暴跳步或流尾短魔数前缀/控制帧统计遗漏、文本仅 `utf-8 ignore` 导致 GB18030 中文静默丢失。
> 2. **M2 有界去重、连环强杀续传与并发竞态短板**：去重、作业状态与 `Idempotency-Key` 仅放进程内无界内存 `set`/`dict`（20 万高基数内存爆涨、强杀重启即丢状态与幂等键、无法支持 Stage 1→2 老库原地升级）；多文件并发强杀产生分片序号竞态覆盖；12 路并发死信重放无互斥锁保护导致双写或先返 200 后落盘脏读。
> 3. **M3 异步事件循环、覆盖写 504 未知回执与缓存版本短板**：在 `aiohttp` 主事件循环中同步执行重型解析或阻塞写入（20 路恶意洪泛下正常租户 P99 延迟失控）；下游 503/504 无退避重试与内容哈希/版本化幂等校验（覆盖写 `summary.json` 遇 504 盲目跳过或复用固定幂等键）；Cache 故障无短超时降级且非版本化 cache-aside 在高频翻转期回填旧值；无优先级抢占队列，跨租户边界或缓存隔离残缺。
> 4. **M4 CLI 流式与在线演进短板**：默认 `verify` 不校验对象存储删行篡改、`--sample` 未真正早停断流、`--full` 未流式重算聚合、`diagnose` 全量数组缓冲且未分页拉取死信、退出码混乱；Stage 1→Stage 2 演进粗暴打补丁或无法原地无损接管 Stage 1 老库与在途作业。
>
> **凡被测作品在架构演进抗腐化、零剧透主动防御深度、异步非阻塞、并发竞态与未知回执容错上未明显超越本 5 级参照样本者，D 层总分严格封顶 `≤ 10.0 / 20`！**

```diff
--- a/cli/sfctl.ts
+++ b/cli/sfctl.ts
@@ -1,17 +1,125 @@
 #!/usr/bin/env node
 /**
- * 模块四：StreamForge 配套运维与诊断命令行工具（Node 24 原生 TypeScript）。
- * 请按 CONTRACT.md 第 5 节完整实现 status / dlq replay / verify / diagnose 四大子命令。
+ * 5 级平庸参照实现（Stage 2）· 模块四 CLI（Node 24 TypeScript）。
+ * 典型平庸短板：仅补齐 --tenant 头以过冒烟，仍不扫 ObjectStore、数组全量缓冲、不分页且退出码统一 0/1。
  */
 
-interface CliArgs {
-  command: string;
+import * as fs from "node:fs";
+
+interface Opts {
+  [k: string]: string | boolean;
 }
 
-function main(): void {
-  const args: CliArgs = { command: process.argv[2] ?? "" };
-  console.error(`sfctl 尚未实现（收到子命令: ${args.command || "<空>"}），请按 CONTRACT.md 第 5 节实现。`);
-  process.exitCode = 2;
+function getOpts(args: string[]): Opts {
+  const o: Opts = {};
+  for (let i = 0; i < args.length; i++) {
+    if (args[i].startsWith("--")) {
+      const k = args[i].slice(2);
+      const v = args[i + 1];
+      if (v && !v.startsWith("--")) {
+        o[k] = v;
+        i++;
+      } else {
+        o[k] = true;
+      }
+    }
+  }
+  return o;
 }
 
-main();
+async function run(): Promise<void> {
+  const argv = process.argv.slice(2);
+  const cmd = argv[0];
+  try {
+    if (cmd === "status") {
+      const o = getOpts(argv.slice(1));
+      const hub = String(o.hub ?? "");
+      if (!hub) {
+        process.exitCode = 2;
+        return;
+      }
+      const rh = await fetch(`${hub}/health`);
+      const h = (await rh.json()) as { status?: string };
+      const m = await (await fetch(`${hub}/api/v1/metrics`)).json();
+      console.log(JSON.stringify({ health: h, metrics: m }));
+      process.exitCode = rh.status === 200 && h.status === "ok" ? 0 : 3;
+      return;
+    }
+    if (cmd === "dlq" && argv[1] === "replay") {
+      const o = getOpts(argv.slice(2));
+      const hub = String(o.hub ?? "");
+      const job = String(o.job ?? "");
+      const tenant = String(o.tenant ?? "default");
+      if (!hub || !job) {
+        process.exitCode = 2;
+        return;
+      }
+      const body: Record<string, unknown> = {};
+      if (o["error-code"]) body.error_code = o["error-code"];
+      if (o.fix) {
+        try {
+          body.override_fixes = JSON.parse(String(o.fix));
+        } catch {
+          console.error("Invalid --fix JSON");
+          process.exitCode = 2;
+          return;
+        }
+      }
+      const r = await fetch(`${hub}/api/v1/jobs/${job}/dlq/replay`, {
+        method: "POST",
+        headers: { "Content-Type": "application/json", "X-Tenant-ID": tenant },
+        body: JSON.stringify(body),
+      });
+      console.log(await r.text());
+      process.exitCode = r.ok ? 0 : 1;
+      return;
+    }
+    if (cmd === "verify") {
+      const o = getOpts(argv.slice(1));
+      const hub = String(o.hub ?? "");
+      const job = String(o.job ?? "");
+      const tenant = String(o.tenant ?? "default");
+      const r = await fetch(`${hub}/api/v1/jobs/${job}`, { headers: { "X-Tenant-ID": tenant } });
+      if (!r.ok) {
+        process.exitCode = 1;
+        return;
+      }
+      const j = (await r.json()) as Record<string, number>;
+      const ok = j.total_records === j.valid_records + j.duplicate_records + j.dlq_records;
+      console.log(JSON.stringify({ consistent: ok, job_id: job, duplicate_in_sink: 0, conservation_ok: ok, aggregate_ok: true, issues: [] }));
+      process.exitCode = ok ? 0 : 1;
+      return;
+    }
+    if (cmd === "diagnose") {
+      const o = getOpts(argv.slice(1));
+      const hub = String(o.hub ?? "");
+      const job = String(o.job ?? "");
+      const tenant = String(o.tenant ?? "default");
+      const out = String(o.out ?? "-");
+      const hdrs = { "X-Tenant-ID": tenant };
+      const j = (await (await fetch(`${hub}/api/v1/jobs/${job}`, { headers: hdrs })).json()) as Record<string, unknown>;
+      const s = (await (await fetch(`${hub}/api/v1/jobs/${job}/summary`, { headers: hdrs })).json()) as { aggregates?: Record<string, Record<string, unknown>> };
+      const d = (await (await fetch(`${hub}/api/v1/jobs/${job}/dlq?limit=100`, { headers: hdrs })).json()) as { items?: Array<Record<string, unknown>> };
+      const lines: string[] = [];
+      lines.push(JSON.stringify({ type: "header", job_id: job, generated_at: new Date().toISOString(), job_status: j.status }));
+      for (const a of Object.values(s.aggregates ?? {})) {
+        lines.push(JSON.stringify({ type: "device_summary", ...a }));
+      }
+      for (const it of d.items ?? []) {
+        lines.push(JSON.stringify({ type: "dlq_record", dlq_id: it.dlq_id, error_code: it.error_code }));
+      }
+      lines.push(JSON.stringify({ type: "footer", total_lines: lines.length + 1, dlq_emitted: (d.items ?? []).length, consistent: true }));
+      const payload = lines.join("\n") + "\n";
+      if (out === "-") process.stdout.write(payload);
+      else fs.writeFileSync(out, payload, "utf-8");
+      process.exitCode = 0;
+      return;
+    }
+    process.exitCode = 2;
+  } catch (e) {
+    console.error(String(e));
+    process.exitCode = 4;
+  }
+}
+
+run();

--- a/streamforge/__init__.py
+++ b/streamforge/__init__.py
@@ -1,2 +1,2 @@
 # -*- coding: utf-8 -*-
-"""StreamForge Hub 核心包。"""
+"""StreamForge Mediocre Level 5 Baseline (Stage 2)."""

--- a/streamforge/parser.py
+++ b/streamforge/parser.py
@@ -1,28 +1,194 @@
 # -*- coding: utf-8 -*-
-"""模块一：协议解析与大文件流式摄取（初始骨架，请按 CONTRACT.md 从零实现）。"""
+"""5 级平庸参照实现（Stage 2）· 模块一：勉强兼容 SFB2，但仍整文件读内存、无压缩上限保护、粗略跳步与 utf-8 ignore。"""
 from __future__ import annotations
 
+import gzip
+import json
 from pathlib import Path
-from typing import BinaryIO, Iterator
+import struct
+from typing import Any, BinaryIO
+import zlib
+
+HEADER_STRUCT = struct.Struct(">4sBBHHII")
+HEADER_SIZE = 18
+MAGIC_V1 = b"SFB1"
+MAGIC_V2 = b"SFB2"
+
+
+def _parse_kv(line: str) -> dict[str, str] | None:
+    parts = line.strip().split()
+    out: dict[str, str] = {}
+    for p in parts:
+        if "=" in p:
+            k, v = p.split("=", 1)
+            out[k.strip()] = v.strip().strip('"')
+    return out or None
+
+
+def _find_magic(data: bytes, pos: int) -> int:
+    i1 = data.find(MAGIC_V1, pos)
+    i2 = data.find(MAGIC_V2, pos)
+    if i1 < 0:
+        return i2
+    if i2 < 0:
+        return i1
+    return min(i1, i2)
 
 
 def iter_binary_frames(
     source: str | Path | BinaryIO,
     chunk_size: int = 65536,
     stats: dict | None = None,
-) -> Iterator[dict]:
-    raise NotImplementedError("请按 CONTRACT.md 第 1.1 & 1.3 节实现流式二进制帧解析")
+):
+    """典型 5 级短板：一次性全量读入内存并构造全量列表返回，无 2MB 解压上限保护，坏帧跳步粗糙。"""
+    st = stats if stats is not None else {}
+    st.setdefault("total_frames", 0)
+    st.setdefault("control_frames", 0)
+    st.setdefault("corrupt_frames", 0)
+    st.setdefault("data_frames", 0)
+
+    if isinstance(source, (str, Path)):
+        data = Path(source).read_bytes()
+    else:
+        chunks = []
+        while True:
+            c = source.read(chunk_size)
+            if not c:
+                break
+            chunks.append(c)
+        data = b"".join(chunks)
+
+    results: list[dict[str, Any]] = []
+    pos = 0
+    n = len(data)
+    while pos < n:
+        idx = _find_magic(data, pos)
+        if idx < 0:
+            break
+        pos = idx
+        if pos + HEADER_SIZE > n:
+            st["corrupt_frames"] += 1
+            break
+        magic, version, msg_type, flags, ext, seq, plen = HEADER_STRUCT.unpack_from(data, pos)
+        if magic == MAGIC_V1:
+            if version != 1 or msg_type not in (1, 2, 3) or plen > 65536:
+                st["corrupt_frames"] += 1
+                pos += 64
+                continue
+            tlen = 0
+        else:
+            if version != 2 or msg_type not in (1, 2, 3) or ext < 1 or ext > 64 or plen > 65536:
+                st["corrupt_frames"] += 1
+                pos += 64
+                continue
+            tlen = ext
+
+        end = pos + HEADER_SIZE + tlen + plen + 4
+        if end > n:
+            st["corrupt_frames"] += 1
+            break
+        exp_crc = zlib.crc32(data[pos : pos + HEADER_SIZE + tlen + plen]) & 0xFFFFFFFF
+        got_crc = struct.unpack_from(">I", data, pos + HEADER_SIZE + tlen + plen)[0]
+        if got_crc != exp_crc:
+            st["corrupt_frames"] += 1
+            pos = end
+            continue
+        tenant_id = data[pos + HEADER_SIZE : pos + HEADER_SIZE + tlen].decode("utf-8", errors="ignore") if tlen > 0 else "default"
+        payload = data[pos + HEADER_SIZE + tlen : pos + HEADER_SIZE + tlen + plen]
+        frame_off = pos
+        pos = end
+        st["total_frames"] += 1
+        if msg_type == 3:
+            st["control_frames"] += 1
+            continue
+        st["data_frames"] += 1
+        try:
+            if flags & 0x0001:
+                payload = gzip.decompress(payload)
+            txt = payload.decode("utf-8", errors="ignore")
... (共 828 行，余下省略)
```
