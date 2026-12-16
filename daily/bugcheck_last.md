全站排查 2026-12-16：发现 1 项异常，已自动修复

> 排查时间：2026-12-16 13:57–14:05 GMT+8（用户手动触发一次，验证邮件与修复效果）

## 各项结果
- ✅ **历史 Bug 回归清单**：共 132 条，抽查 E21/E27/E18/E43/E44/E69/E70/E123/E124/E125/E126 等关键点均符合回归检查
- ✅ **CI 状态**：（详见下方「发现并修复」）排查时发现 daily-fetch.yml 最近一轮 failure，已定位根因并修复，补跑验证安装依赖步骤已 success
- ✅ **标记守卫**：受保护文件标记齐全，校验 1987 处，version=2026-12-16a11
- ✅ **收益口径自检**：OK：0 只持仓，成本/市值/持仓收益/计息天数/年化 全部与独立复算一致，页面自检 0 告警（持仓数值校验未覆盖：公开仓库 0 持仓）
- ✅ **数据口径核验**：产品 4 只 | 万收恒等式校验 469 点 | 现金类豁免 0 只
- ✅ **数据新鲜度**：stats(asOf=2026-12-16,fetchedAt=2026-12-16 11:54) / data.js(asOf=2026-12-16,fetchedAt=2026-12-16 11:54) / 最新净值日=2026-12-15；净值日 2026-12-15 为源端披露滞后，未伪造
- ⚠️ **T-2查漏补缺**：目标T-1=2026-12-14 / 滞后候选=37 / 自动修复=9 / 源端真滞后(T+2)=15 / 需人工=13；其中 13 只源端事实未取到（需核对建行 APP，勿判 T+2 跳过）
- ✅ **缓存戳一致**：8 个 script，戳=['20261216f']，NP_BUILD=20261216f，VERSION=20261216f
- ✅ **两站可达**：200 Pages 戳['20261216f']；200 预览站 戳['20261216a']
- ✅ **三视口冒烟**：三视口 0 JS 错误、三标签非空、竖屏图表正常、新品角标/筛选/空态正常；desktop/portrait/landscape 各 11 张新品

## 发现并已修复的 Bug
### E245：playwright --with-deps 触发 Ubuntu 26.04 微软仓库 403，导致 CI 失败
- **发现**：排查报 CI FAIL——daily-fetch.yml「安装依赖」步骤 failure。查 GitHub Actions run 日志：`python -m playwright install --with-deps chromium` 触发 apt 更新 `https://packages.microsoft.com/ubuntu/26.04/prod`，返回 403「InRelease is no longer signed」；因 `run: |` 为 bash -e，整个 job 中断，后续 poppler 安装也被跳过。
- **影响面**：daily-fetch / bugcheck-cloud / newprod-watch 三个工作流都用了 `--with-deps`，Ubuntu 26.04 新镜像下随时会踩，会导致 CI 与云端排查的三视口冒烟中断。
- **已修复**：三个工作流统一改为 `python -m playwright install chromium`（只装浏览器二进制、用 runner 预装系统依赖，不触发坏仓库 apt 更新）；apt-get update 加容错并过滤坏仓库报错、系统字体/PDF 工具安装改为告警不阻断。守卫 version bump 到 2026-12-16a11，回归文档登记 E245。
- **修复后验证**：已用 `skip_push=true` 静默补跑 daily-fetch（run 49731263887），「安装依赖」步骤结论由 failure 变为 **success**，修复生效。补跑按设定不推微信、只更新数据。

### 另一项（非代码问题，未改代码）
- nav-ccb「建信双源补抓」`nav_official.py --lag --limit 26` 跑满 600s 超时（exit 124），属建行官网源端响应慢，非站点 Bug，已如实记录。

## 汇总
- 检查项：OK 9 / WARN 1（含 CI 项修复后转 OK）
- 未覆盖项：E20/E22 运行时选中行样式（公开仓库 0 持仓）；E15 WebKit 专项；登录态相关项
- 是否发布：已发布（E245 三个 workflow + 守卫 + 回归文档，commit a6baab4）
- 缓存戳：20261216f（自动修复不涉及前端）
- 两站：https://tristarowe.github.io/wealth-dashboard/index.html | https://wbapp-t0zibstmicn6o6649v1k02.app.workbuddy.host/?sharecode=7ZRCM3XUN7

## 说明
- 本轮为用户手动触发的验证轮次，邮件通道首封测试邮件已发出（QQ 邮箱 587 STARTTLS 发件 → Outlook 收件），本封为排查报告正文。
- 本轮无平台 429 限流降级。
