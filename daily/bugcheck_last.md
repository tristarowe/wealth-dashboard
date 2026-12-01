全站排查 2026-12-01：修复1项（严重）

> 用户反馈「每天没收到排查修复、持仓产品变成了 2 只」。排查确证 A18 严重 Bug 第三次复发：12-01 00:40 的建信小时级补抓 CI 把未解决的 Git 冲突标记写进 `assets/library.js` / `daily/library.json` 并推上远端，页面 JS 报 `Unexpected token '<<'`，产品库解析为空、持仓产品全部消失（表现为只剩 2 只）。已清除标记恢复页面，并从机制上修复 CI 写库流程防止复发。同时补跑云端排查并单独推送微信报告。

### 排查时间
2026-12-01 09:05–09:35 GMT+8

### 各项结果
- **CI 状态**：daily-fetch run#44（46543861600）success；nav-ccb run#167（46545100613）success；nav-rotate run#378（46533745247）success。三个抓取 workflow 最近一轮均成功，抓取链路本身正常。
- **标记守卫**：本地 check 通过（version 从 2026-11-30a09 bump 到 2026-12-01a01，已在 code_guard_marks.json 登记新标记「A18 防线」）。
- **收益口径自检**：check_ann 退出码 0，0 只持仓、页面自检 0 告警（公开仓库仅保留交易 id+pid，无真实持仓明细，**持仓数值校验未覆盖**）。
- **数据口径核验**：check_data 退出码 0，4 只产品 / 421 个万收恒等式校验点 / 0 FAIL / 0 WARN，结构真实性、万收-净值一致性、年化合理性全部通过。
- **数据新鲜度（含 fetchedAt）**：stats.json 与 data.js 的 asOf=2026-12-01、fetchedAt=2026-12-01 08:19 一致，无 A1「净值新、时间戳旧」特征；lagging 3 只为源端披露滞后，未伪造。
- **三视口冒烟**（1124×900 / 393×852 / 1080×520）：修复后 0 pageerror / 0 console error；三标签非空、图表 SVG 正常、竖屏无「图表加载中…」；新品卡片角标/筛选弹层/空泳道/T+1、数据色、closed 蓝框回归项全部通过；缓存戳统一 20261130i（NP_BUILD 与 __NP_LAYOUT_VERSION 一致）。
- **两站可达**：GitHub Pages 与 WorkBuddy 预览站均可达；修复推送后两站 library.js 冲突标记归零、data.js asOf 12-01。

### 历史 Bug 回归核对
- 回归清单 89 条（含本次新增 A18 机制根因说明），抽查 A17/A19/E21/E27/E42/E43/E44 关键点无复发；E20/E22 运行时样式、E15 WebKit、登录态相关项因公开仓库 0 持仓标注**未覆盖**。
- **A18 复发**：本次为 A18 第三次复发（首现 11-28～11-30、修复于 11-30、12-01 00:40 再次复发），已按原根因修复并追加机制性防线。

### 发现并修复的 Bug（修复前后）
**A18 复发——冲突标记致页面持仓/产品库归零（严重）**
- 修复前：`assets/library.js` 与 `daily/library.json` 各含 3 行冲突标记（`<<<<<<< HEAD` / `=======` / `>>>>>>> ...`），文件膨胀到 1.19MB；Playwright 报 `Unexpected token '<<'`，`PRODUCT_LIBRARY.items=0`、`DASHBOARD_HOLDINGS=0`，页面「覆盖产品」与持仓表全部消失——这就是「持仓产品变成 2 只」的直接原因。check_data FAIL 2 项。
- 修复后：保留净值较新侧（A 侧 11 项净值更新、B 侧 0 项），清除全部冲突标记；library.js/json 恢复 228 只产品、解析正常；页面 0 JS 错误、产品库与持仓恢复；check_data 0 FAIL。
- **机制性根因**：`daily/nav_official.py` 的 `commit()` 用 `pull --rebase --autostash` 且 `check=False` 静默吞错，rebase 冲突后未解决就 push，带标记文件被 workflow 补提交推上远端。已在 `commit()` 增加三道防线（add 前 / rebase 冲突后 / push 前均调用 `_strip_conflict_markers`，无法清理则 abort 放弃推送），并同步更新 BUG_REGRESSION A18。

### 数据滞后告警
- lagging 3 只：交银稳享日日开19号、信银安盈象14天165号、中邮鸿锦7天45号，均为源端披露滞后，未伪造净值。

### 每日排查推送问题说明
- 云端 `bugcheck-cloud.yml`（北京 09:00 cron）在 11-27/28/29/30 每天均执行且 conclusion=success，Server酱返回 code:0、pushid 有效（服务端已接受），但用户端仍未收到——属于 Server酱→微信推送链路末端问题（可能为当日额度/渠道限制），非站点 Bug。
- 今日 12-01 的定时轮次截至排查时（09:05）尚未触发。本次由本地全站排查补跑并单独推送微信报告，如实记录该情况。
- 本地 WorkBuddy automation（adae950f）此前已 PAUSED，排查已迁至 GitHub Actions 云端，不再依赖本地客户端。

### 是否发布
是。修复文件：assets/library.js、daily/library.json（数据）、daily/nav_official.py（机制修复）、tools/code_guard_marks.json（守卫登记）、tools/BUG_REGRESSION.md（A18 更新）、daily/bugcheck_last.md（本留痕）。预览站已同步并重发。

### 两站链接
- GitHub Pages：https://tristarowe.github.io/wealth-dashboard/index.html
- WorkBuddy 预览站：https://wbapp-t0zibstmicn6o6649v1k02.app.workbuddy.host/?sharecode=7ZRCM3XUN7

### 说明
- 本轮未发生 429 限流、未降级模型，主模型承载、排查项未压缩。
- 全程未 force push、未删分支、未覆盖他人提交；分叉按 merge 处理。
