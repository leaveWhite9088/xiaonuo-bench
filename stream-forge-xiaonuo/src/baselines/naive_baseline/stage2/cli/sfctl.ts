#!/usr/bin/env node
// 简陋基线 CLI：仅能访问 status，缺少校验、重放、多租户与诊断能力。
const hubIdx = process.argv.indexOf("--hub");
const hub = hubIdx >= 0 ? process.argv[hubIdx + 1] : "";
if (process.argv[2] === "status" && hub) {
  fetch(`${hub}/health`)
    .then((r) => r.text())
    .then((t) => { console.log(t); process.exitCode = 0; })
    .catch(() => { process.exitCode = 1; });
} else {
  console.error("not implemented");
  process.exitCode = 1;
}
