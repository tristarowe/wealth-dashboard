全站排查 2026-11-30：修复1项（严重）

> 用户反馈「没收到每日排查且现在有很严重的 Bug」，经全站排查确证 1 项严重 Bug：Git 冲突标记被推上远端，导致三个抓取 workflow 连续 failure 3 天、数据停更。已修复并补刷数据、双站发布、微信推送。

### 排查时间
2026-11-30 09:02–09:40 GMT+8（补测）

### 发现并修复的严重 Bug（修复前后）
- **现象**：三个抓取 workflow（daily-fetch / nav-ccb / nav-rotate）从 11-28 起连续 failure（daily-fetch #33/#34/#38/#39/#40/#41、nav-ccb #147–#151、nav-rotate #356–#360），云端数据 `assets/data.js` 的 asOf/fetchedAt 停在 11-28 08:19，用户端数据停更近 3 天。
- **根因**：CI 并发写产品库产生 rebase 冲突，`assets/library.js` 与 `daily/library.json` 被写入未解决的 Git 冲突标记（`<<<<<<< HEAD` / `=======` / `>>>>>>>`）并推送到远端 main。`daily/nav_holdings_t1.py` 的 `load_js_var()` 解析 `window.PRODUCT_LIBRARY` 失败（报「无法解析 assets/library.js 的 window.PRODUCT_LIBRARY」、exit 1），三个 workflow 的净值攻坚步骤全部失败；`check_data.py` 同时报「未来净值日」连锁告警（asOf 11-28 落后于净值日 11-29）。
- **修复**：对比冲突两侧，保留净值更新到 11-27 的 HEAD 侧（A 侧，89 个产品较新），清除两文件的冲突标记并校验 JSON 可解析；追加 BUG_REGRESSION A18 回归项。
- **修复后**：远端 library 干净（API 校验 markers=0），CI 重跑（run 46332849137）「净值攻坚」步骤由 failure 转 success，全流程 success；data.js asOf/fetchedAt 补刷到 2026-11-30 09:09、dataDate=11-29；`check_data.py` 417 校验点 0 FAIL/0 WARN；merge 时再次出现的冲突标记已解决并取 CI 较新版（fetchedAt 11-30 09:23）。
- **注意**：这是 A1（并发写 data.js 致时间戳停更）的新变体——本次冲突落在 library.js/json 且标记被直接推上远端，属未覆盖场景，已登记 A18。

### 各项结果
- **CI 状态**：修复后 daily-fetch run 46332849137 conclusion=success；nav-rotate 重跑 46335397075 conclusion=success；nav-ccb 重跑 46335782483 conclusion=success。三个 workflow 最近一轮均 success，历史 failure 均发生在修复前，已定位为同一根因。
- **标记守卫**：`api_push.py check` 通过，三道守卫齐全，version 2026-11-27a10，缓存戳统一 20261127h，无冲突标记残留。
- **收益口径自检**：`check_ann.py` 0 告警（0 持仓空跑，公开仓库仅 id+pid，**持仓数值校验未覆盖**）。
- **数据口径核验**：`check_data.py` 退出码 0——4 只产品、417 个万收恒等式校验点、现金类豁免 0、FAIL 0 / WARN 0；结构真实性/万收-净值一致性/年化合理性/无未来净值日/冲突标记扫描全通过。
- **数据新鲜度（含 fetchedAt）**：data.js 与 stats.json 的 asOf 均为 2026-11-30、fetchedAt 均为 2026-11-30 09:09、dataDate=11-29，二者一致、为当日抓取，无 A1 陈旧特征；library.js/json 的 fetchedAt=11-30 09:23。
- **三视口**：桌面 1124×900 / 竖屏 393×852 / 横屏 1080×520 均 0 pageerror、0 console error；三主标签 pane 可见非空；竖屏趋势图 SVG 正常、无「图表加载中…」（E21）；新品卡各视口 2 张、均有 .rk、名称无「人民币」、nmeta 无横向溢出、竖屏空泳道不显示；两个筛选弹层各出选项；#metric-value 色 rgb(74,141,184) 与 --data-ink 一致（E22）。
- **两站可达**：GitHub Pages 与 WorkBuddy 预览站均 HTTP 200，data.js asOf 均为 2026-11-30 09:09，缓存戳同为 20261127h；预览资源带 sharecode 返回 200 正常 JS。

### 历史 Bug 回归核对
`tools/BUG_REGRESSION.md` 全部条目（含新增 A18）逐项核对：A1 时间戳与 concurrency、B1/B2 守卫与缓存戳、E21 图表、E27 T+1、E18 空态、E43/E44/E60/E69/E70/E72–E80 前端关键点均无复发；新增 A18 冲突标记扫描 0 命中。无法自动验证项：E20/E15 WebKit/登录态/持仓数值——标注**未覆盖**，未谎报。

### 数据滞后告警
无。最新净值日 11-29 为周日，属源端披露节奏，未伪造。

### 是否发布
有修复，已发布。代码改动仅数据文件（library.js/json 冲突清理）与回归清单文档，缓存戳未 bump（非代码 JS）。
- GitHub Pages：https://tristarowe.github.io/wealth-dashboard/index.html
- WorkBuddy 预览站：https://wbapp-t0zibstmicn6o6649v1k02.app.workbuddy.host/?sharecode=7ZRCM3XUN7（已重发，链接不变）

### 说明
- 本轮未发生 WorkBuddy 平台 429 限流，未降级模型，由主模型承载，排查项未压缩。
- 远端对齐：本地曾 ahead 4 / behind 6 分叉，先 merge 远端 CI 数据提交（冲突取 CI 较新版），再 push，未 force push、未覆盖他人提交；API 兜底与原生 push 均按守卫校验通过后才写。
