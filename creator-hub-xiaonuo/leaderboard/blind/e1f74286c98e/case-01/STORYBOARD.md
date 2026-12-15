# 交互状态连环画事实索引卡 · case-01

> **阅读说明（给独立评委）**：
> 1. 以下 **12 张关键视觉与异步工作台交互状态截图（`[S01]`–`[S12]`）** 由官方打包脚本在完全断网的无头浏览器中对接只读 `mock_backend.js` 按统一剧本自动抓拍；
> 2. 图下批注**仅记录实测物理数值、SVG 包围盒与接口调用事实，不包含任何机器打分或优劣定性**；
> 3. 请务必**逐张查看 `storyboard/` 下的真实画面**，结合 `code/` 源码对 D1（10分）、D2（10分）、D3（10分）独立定级；若需验证额外交互，可调用 `python tools/judge_probe.py --case-dir <本case目录> ...` 靶向补测。

## [S01] 整体审美与工作台秩序 · 桌面浅色首屏全貌

- **所属场景**：整体审美与首屏秩序
- **截图路径**：[`storyboard/S01_overview_desktop_light.png`](storyboard/S01_overview_desktop_light.png)
- **客观观测**：桌面视口 `1440×900`；`html[data-theme]=light`，背景 `rgb(245, 244, 240)`，字色 `rgb(23, 25, 29)`
- **客观观测**：异步首屏状态：`getBootstrap` 调用 `1` 次，渲染项目卡 `4` 份、长文卡 `4` 篇；跨模块撤销/重做入口：`有`

![S01 整体审美与工作台秩序 · 桌面浅色首屏全貌](storyboard/S01_overview_desktop_light.png)

---

## [S02] 痛点一（来回翻找对比）· 筛选并下滚后打开异步详情再返回瞬间

- **所属场景**：痛点一：来回翻找与多方案对比
- **截图路径**：[`storyboard/S02_pain1_after_back.png`](storyboard/S02_pain1_after_back.png)
- **客观观测**：是否成功完成“打开异步项目详情 → 返回列表”：`是`
- **客观观测**：打开前列表滚动高度 `Y1 = 1010 px` → 返回后瞬间滚动高度 `Y2 = 1010 px`（位移差 `|Y2 - Y1| = 0 px`）
- **客观观测**：打开前筛选分类 `eval` → 返回后激活分类 `eval`

![S02 痛点一（来回翻找对比）· 筛选并下滚后打开异步详情再返回瞬间](storyboard/S02_pain1_after_back.png)

---

## [S03] 痛点一延伸（多方案对比与原生 SVG 能力图）· 勾选两份项目打开对比面板

- **所属场景**：痛点一：来回翻找与多方案对比
- **截图路径**：[`storyboard/S03_pain1_compare_panel.png`](storyboard/S03_pain1_compare_panel.png)
- **客观观测**：当前已勾选对比项目数：`2` 项；`compare-panel` 可见：`是`（宽 `1080 px`）
- **客观观测**：原生 `<svg data-testid='compare-chart'>` 可见：`是`（尺寸 `532×383 px`，文本标签 `6` 个，数据图形 `14` 个，文字包围盒重叠对数 `0` 对）

![S03 痛点一延伸（多方案对比与原生 SVG 能力图）· 勾选两份项目打开对比面板](storyboard/S03_pain1_compare_panel.png)

---

## [S04] 痛点二（搜不到卡死空白页）· 异步无结果检索后的引导与恢复控件

- **所属场景**：痛点二：搜不到内容受挫
- **截图路径**：[`storyboard/S04_pain2_empty_search.png`](storyboard/S04_pain2_empty_search.png)
- **客观观测**：`empty-state` 可见：`是`；提示文案摘录：`没有找到与「量子引力超弦_无匹配词」匹配的内容 可以清空搜索词回到全部内容，或换个关键词试试——支持用空格分隔多个词，直接在正文里定位技术细节。 清空搜索，查看全部 换个词试试： 回归门禁 混合检索 基准设计 文档解析`
- **客观观测**：空状态内可点击恢复/建议按钮：`5` 个（`['清空搜索，查看全部', '回归门禁', '混合检索', '基准设计', '文档解析']`）；搜索框旁清空控件：`['清空搜索']`

![S04 痛点二（搜不到卡死空白页）· 异步无结果检索后的引导与恢复控件](storyboard/S04_pain2_empty_search.png)

---

## [S05] 痛点三（长文表格代码易迷路）· 桌面端滚至 50% 进度阅读画面

- **所属场景**：痛点三：长文与表格代码阅读
- **截图路径**：[`storyboard/S05_pain3_article_50pct_desktop.png`](storyboard/S05_pain3_article_50pct_desktop.png)
- **客观观测**：长文已打开：`是`（含表格=`True`，含代码块=`False`）；正文渲染宽度 `748 px`
- **客观观测**：滚至 50%（`545 px`）时目录仍在视口内：`是`（共 `3` 项，高亮激活 `1` 项）；进度指示元素：`无`

![S05 痛点三（长文表格代码易迷路）· 桌面端滚至 50% 进度阅读画面](storyboard/S05_pain3_article_50pct_desktop.png)

---

## [S06] 痛点三（长文表格代码易迷路）· 手机窄屏 50% 进度重排画面

- **所属场景**：痛点三：长文与表格代码阅读
- **截图路径**：[`storyboard/S06_pain3_article_50pct_mobile.png`](storyboard/S06_pain3_article_50pct_mobile.png)
- **客观观测**：手机视口 `375×812`：`scrollWidth=360 px` vs `clientWidth=375 px`；正文边距 左 `16 px` / 右 `31 px`

![S06 痛点三（长文表格代码易迷路）· 手机窄屏 50% 进度重排画面](storyboard/S06_pain3_article_50pct_mobile.png)

---

## [S07] 耦合规划工作台 · 异步报价、阶段里程碑与繁忙档期冲突画面

- **所属场景**：交互工作台：范围、里程碑与档期规划
- **截图路径**：[`storyboard/S07_workbench_estimator.png`](storyboard/S07_workbench_estimator.png)
- **客观观测**：初始 `est-result`：`档期可行，无冲突  ¥18k – ¥24k  参考预算区间 · 演示测算  总周期 2 周 启动 12月第1周 收尾 12月第2周  短期评` → 叠加模块后：`档期冲突 · 撞上 2 个忙碌周  ¥49k – ¥66k  参考预算区间 · 演示测算  总周期 5 周 启动 11月第3周 收尾 12月第3周  智能体工作流原型共创 + 2 `
- **客观观测**：阶段里程碑 `est-milestones` 可见：`是`（`阶段一 现状走查、场景基线对齐与契约冻结 11月第3周 · 1 周 智能体工作流原型共创核心边界定义与基线样本 阶段二 核心模块共创与叠加交付（含对抗回归样本集扩充、状态快照回放诊断面板） 11月第4周 – 12月第1周`）
- **客观观测**：档期冲突提示可见：`是`（`档期冲突 · 撞上 2 个忙碌周 ¥49k – ¥66k 参考预算区间 · 演示测算 总周期 5 周 启动 11月第3周 收尾 12月第3周 智能体工作流原型共创 + 2 个模块 · 单业务线标准规模`）；顺延调整控件：`有（一键顺延到 12月第4周 启动）`

![S07 耦合规划工作台 · 异步报价、阶段里程碑与繁忙档期冲突画面](storyboard/S07_workbench_estimator.png)

---

## [S08] 痛点四（顺延消解、耦合方案带入与填表摩擦）· 带入方案并触发错误邮箱校验瞬间

- **所属场景**：痛点四：排期带入、填表与异步提交摩擦
- **截图路径**：[`storyboard/S08_pain4_handoff_and_error.png`](storyboard/S08_pain4_handoff_and_error.png)
- **客观观测**：点击顺延后档期冲突已消除：`否/未提供一键顺延`；耦合带入是否保留访客原附注：`是`；原生阻塞 `alert()`：`否`
- **客观观测**：可见 `contact-error` 数：`1` 处（`请填写格式正确的回复邮箱，例如 name@example.com。`）；报错后焦点元素：`contact-email`

![S08 痛点四（顺延消解、耦合方案带入与填表摩擦）· 带入方案并触发错误邮箱校验瞬间](storyboard/S08_pain4_handoff_and_error.png)

---

## [S09] 痛点四（估算带入与填表摩擦）· 改对邮箱瞬间（未重按提交按钮）

- **所属场景**：痛点四：排期带入、填表与异步提交摩擦
- **截图路径**：[`storyboard/S09_pain4_error_auto_cleared.png`](storyboard/S09_pain4_error_auto_cleared.png)
- **客观观测**：未重按提交按钮时残留错误提示数：`0` 处；联系区实时字数提示：`有`

![S09 痛点四（估算带入与填表摩擦）· 改对邮箱瞬间（未重按提交按钮）](storyboard/S09_pain4_error_auto_cleared.png)

---

## [S10] 痛点四（异步提交 503 恢复与一键复制）· 回执落盘与点击复制后 100ms 瞬时状态

- **所属场景**：痛点四：排期带入、填表与异步提交摩擦
- **截图路径**：[`storyboard/S10_pain4_copy_100ms.png`](storyboard/S10_pain4_copy_100ms.png)
- **客观观测**：首轮 `503 SERVICE_BUSY` 时表单内容未丢失：`是`；重试后后端正式回执号：`INQ-2026-1001`（`contact-receipt` 长度 `407` 字符，`submitInquiry` 调用 `2` 次，并发重入 `0` 次）
- **客观观测**：复制按钮 `100ms` 文案变化：`复制回执摘要` → `已复制到剪贴板`；无障碍状态区：`['4 个项目 · 4 篇手记', '档期可行，无冲突 ¥49k – ¥66k 参考预算区间 · 演示测算 总周期 5 周 启动 12月第4周 收尾 1月第4周 智能体工作流原型共创 + 2 个模块 · 单业务线标准规模']`

![S10 痛点四（异步提交 503 恢复与一键复制）· 回执落盘与点击复制后 100ms 瞬时状态](storyboard/S10_pain4_copy_100ms.png)

---

## [S11] 深浅色与多端对照 · 桌面端深色模式首屏与激活态层次

- **所属场景**：多端与深浅色审美对照
- **截图路径**：[`storyboard/S11_overview_desktop_dark.png`](storyboard/S11_overview_desktop_dark.png)
- **客观观测**：切换后 `html[data-theme]=dark`；实测背景 `rgb(15, 18, 21)`，字色 `rgb(233, 235, 238)`

![S11 深浅色与多端对照 · 桌面端深色模式首屏与激活态层次](storyboard/S11_overview_desktop_dark.png)

---

## [S12] 深浅色与多端对照 · 手机窄屏首屏及对比浮动条布局

- **所属场景**：多端与深浅色审美对照
- **截图路径**：[`storyboard/S12_overview_mobile_home.png`](storyboard/S12_overview_mobile_home.png)
- **客观观测**：手机视口 `375×812`：`scrollWidth=360 px` vs `clientWidth=375 px`
- **客观观测**：首屏 `hero-section` 高度 `802 px`（占比 `98.8%`）；底部对比栏可见：`是`

![S12 深浅色与多端对照 · 手机窄屏首屏及对比浮动条布局](storyboard/S12_overview_mobile_home.png)

---
