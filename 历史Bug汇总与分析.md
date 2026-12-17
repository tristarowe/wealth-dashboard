# 历史 Bug 汇总与分析（出现次数 · 根因 · 解决方案）

> **本文是什么**：把 2026-11-03 至 2026-12-16 全部历史 Bug 汇成一册，按「出现次数」排优先级，逐类给出根因、最终解决方案与「勿回退」护栏。与 `抓取规则.md`（新品+净值抓取规则统一入口）、`净值抓取路径与规则.md`（净值使用者详版）、`daily/NAV_RULES.md`（净值技术唯一源）并列，是面向使用者与每日排查的**分析版**。
>
> **维护规则（与抓取规则 md 一致，务必执行）**：
> 1. **每次修复任何 Bug 后，必须同步更新本文**——在「出现次数排行」对应主题 +1，在「本次修复登记」追加一行（日期 / E 编号 / 一句话根因 / 解决方案 / 是否已写给用户体验），并在结尾「版本戳」递增。
> 2. **更新后必须主动把本文发送给用户查阅**（present_files 打开预览 + 回复要点），不等用户索要。这一点与抓取规则 md 的交付方式相同。
> 3. 同时按既有约定更新 `tools/BUG_REGRESSION.md`（原始逐条日志，只追加不回退）、`daily/NAV_RULES.md`（涉及抓取时）、`tools/code_guard_marks.json`（守卫标记）与 `tools/test_nav_hardening.py`（回归断言）。
> 4. 只增不改：历史条目、E 编号、根因结论一旦登记不得删除或覆写；新增内容一律追加并标注日期。
> 5. **修复后自动推送远端，不再询问**（用户 2026-12-16 授权「自动推送，后期不在询问」）：完成本文更新 + 回归 + 守卫同步后，直接提交并 `git push origin main`，结尾只报告已推送与核验结论，不再问「是否推远端」。
> 6. **抓取规则同步（用户 2026-12-16 要求「新品和净值的抓取一起生成一个抓取规则 md，每次更新时需计入规则和更新 md」）**：每次更新任一抓取链路（调度/数据源/口径/查漏/看门狗/推送）或相关 Bug 修复，必须同步更新 `抓取规则.md`（新品+净值合并总览入口）——对应章节修订 + 第八节「变更记录」追加一行（日期/E编号/变更点/守卫与回归编号）。涉及净值另同步 `daily/NAV_RULES.md`。这一步与本文更新同等强制，且更新后随本文一起主动发用户查阅。
>
> 最后更新：**2026-12-17（E271：用户「今早没人按发送按钮→加外部闹钟」。早间排查邮件漏发三重失效（本地 automation + GitHub cron + watchdog 全空）。外部时钟 7→8 job，新增 CJC-BUGCHECK-DAILY 每日北京 06:00 dispatch `bugcheck-cloud.yml`（payload 仅 ref），新增 `--test-bugcheck`/`--check-bugcheck`、配置说明 `_E271.html`、SOP data-bjt=06:00，dispatch 实测 204。回归 148→155（E271 7 条）/ 守卫 a29→a30。详见 `抓取规则.md` v2026-12-17.4）**

> 历史：**2026-12-17（E270：用户要求把全天任务的时间点/时长/前后关系做成 SOP 图，且「但凡有改动需同步更新」。新增 `每日任务SOP时间轴.html`（北京时间长轴：每小时常驻/早间主链/新品三时段/晚轮/每周，标 trigger 来源、timeout、前后依赖、挂号≠落地、三重兜底）；新增 `tools/check_sop_sync.py` 从配置源码动态抽取所有 cron/外部 job/看门狗窗口时间点（UTC+8换算）核对图 data-bjt 标记，漏更即 FAIL，接入 pre-push + 每日 09:00 两道门禁，反向模拟改 cron 验证能抓出。回归 142→148（E270 6 条）/ 守卫 a28→a29。详见 `抓取规则.md` v2026-12-17.3）**

> 最后更新：**2026-12-17（E269：深挖 E268「静态自检/守卫全绿却仍出事」——三层失效：① 直接因=非法 queue 数字 3 致 workflow 解析 422、无 run；② 守卫同恶=E266 把清单 `queue: max` 标记一起改成 `queue: 3`，标记守卫信任被污染的清单故全绿；③ 自检盲区=只比对文本与清单标记、无语法取值域校验。修复=新增 `tools/check_workflow_config.py`（硬编码 GitHub 官方 single/max 为信任根、不读清单），接入 pre-push + cloud_bugcheck 每日排查两道独立门禁；清单被同恶也抓得出。回归 135→142（E269 7 条）/ 守卫 a27→a28。详见 `抓取规则.md` v2026-12-17.2）**

> 最后更新：**2026-12-17（E268：修复「早间抓取任务没完成、无微信推送，还收到外部闹钟两封失败邮件」。根因=E266 把三条工作流共用并发组的 `queue` 写成数字 3，而 GitHub `concurrency.queue` 只接受字符串 `single`/`max`，非法值使 daily-fetch/nav-ccb/nav-rotate 在工作流解析阶段即被拒（GitHub 原样 `422 Invalid Argument - Unexpected value '3'`）：cron-job.org 早间两次 dispatch（12-17 00:05、01:00 GMT）全 422 → 抓取未跑、无推送，小时看门狗同步失效。修复=三处回退为合法值 `queue: max` + `code_guard_marks.json` 三标记同步（version 26→27）+ 校正 `.sync_state.json` 三条过期基线（守卫 B）→ `api_push.py` 推 `99fc7c87`；自检 dispatch 三条工作流全部 204、远端确认 `queue: max`、daily-fetch 补跑 in_progress。详见 `抓取规则.md` v2026-12-17.1）**

> 历史：**2026-12-17（E267：网页无法登录、一直停留在登录界面。根因=登录 `postToken` 未设超时，移动端/微信弱网下 supabase 请求挂起不返回、按钮卡「登录中…」，前端与 auth 端点实测均正常。修复=`assets/auth.js` 加 12s 超时（AbortController）+ 网络类错误重试一次 + 英文报错中文化）**

> 历史：**2026-12-17（E266：wd 侧「限制 nav-data 队列堆积」改动，把并发组 `queue` 设为数字 3、顺带降 E228 超时至 5min。该数字值非法，是 E268 的直接根因，已在 E268 回退为 `max`）**

> 历史：**2026-12-16（E265：全量自检补齐 21:50 晚轮唯一单点。早间净值有 4 触发点+看门狗、新品三时段三层兜底，唯独晚轮只靠 GitHub 原生 cron、两看门狗窗口都不覆盖。`cloud_clock.py` 6→7 job，新增 CJC-EVENING（21:55，`skip_push=true` 静默只更数据），AI 网页 Clone 实建 job 9094067、刷新复核持久化、TEST RUN 204 通过。详见 `抓取规则.md` v2026-12-16.7）**

> 历史：**2026-12-16（E264：应要求排查夜间新品/净值频繁失败并全部修复。拉 run 日志确认外部时钟只解决「没触发」，这些是「触发了但脚本/提交失败」。三因：① `fetch_data.py` 内部调 promote 未传 `--no-self-commit` → 未推送提交 `051a1a1` → 每轮 rebase replay 撞 `newproducts.js` 冲突三次失败丢数；② `nav_official --lag` 夜间源端卡死耗满外层 600s 被 SIGTERM，`save/commit` 未跑数据全丢；③ 守卫戳 g 失配（E262 已修、非活问题）。①② 已改代码 + 6 条回归，`抓取规则.md` v2026-12-16.6）**

---

## 一、总量概览

| 口径 | 数量 | 说明 |
|---|---|---|
| 详细修复条目（E105–E271） | **138 条** | 有「## E 编号 + 标题 + 根因 + 修复 + 勿回退」的完整条目 |
| 汇总表行（A/B/C/D/E 类） | **165 行** | 顶部速查表：A 数据抓取 19、B 发布链路 6、C 隐私安全 4、D 收益口径 6、E 前端 UI 130 |
| 覆盖日期 | **17 个工作日** | 2026-11-03 ~ 2026-12-16，最密集 12-09（41 次提及）、12-03（37 次）、12-10（22 次） |
| 回归断言 | **155 条全过** | `tools/test_nav_hardening.py`，随每次修复递增（E271 +7） |

> 说明：127 条详细条目每条按其**主导主题**归入一类（一条可能横跨多主题，取主因归类），下表「出现次数」据此统计；一行 E 编号 = 一次真实修复事件，因此次数直接反映"反复踩坑"的频率。

---

## 二、出现次数排行（按主题）

| 排名 | 主题 | 出现次数 | 占比 | 代表 E 编号 | 严重度 |
|---:|---|---:|---:|---|---|
| 1 | **小红书图文版式 / 字号 / 配色 / 文案** | **36** | 28.8% | E144–E180、E206、E257、E258 | 中（体验反复返工） |
| 2 | **净值滞后 / 漏抓 / 查漏补缺** | **33** | 27.0% | E192–E216、E219、E222、E250 | **最高（数据正确性）** |
| 3 | **微信推送 / 裂图 / 额度 / 标记 / 缓存图** | **12** | 9.8% | E128、E129、E171、E221、E233–E237、E256 | 高（用户收到旧图/收不到） |
| 4 | **ECD / 唯一源 / 份额 / 编码映射** | **9** | 7.4% | E204、E220、E224、E227、E228、E236、E238/E242 | **最高（错配致漏抓）** |
| 5 | **新品抓取 / 预告 / 日期 / 持有期** | **7** | 5.7% | E106、E132、E142、E143、E176、E226 | 中 |
| 6 | **rebase / 并发 / push 冲突** | **6** | 4.8% | E131、E133、E136、E214、E215、E264 | 高（静默丢数据） |
| 7 | 前端 UI / 字号 / 颜色 / 对齐 / 筛选 / 登录 | 5 | 3.7% | E114、E115、E123、E139、E267 | 低 |
| 8 | 收益口径 / 年化 / 确认日 / 评分 | 4 | 3.2% | E138、E185、E186、E259 | 中 |
| 9 | 缓存戳 / CDN / 数据时间戳 | 2 | 1.6% | E191、E218 | 中（看到旧数据） |
| 10 | 定时 / 看门狗 / 调度 / 哨兵 | 10 | 7.3% | E107、E134（含 E135 修正）、E260、E261、E262、E263、E265、E266、E268、E271 | 高（任务不跑） |
| 11 | CI / 构建 / 环境 / 依赖 | 3 | 2.4% | E245、E251/E252、E254 | 中（流水线失败） |
| 12 | 其他（删除产品、全站美化、导出、认知纠正等） | 10 | 8.2% | E105、E109、E113、E130、E190、E218b、E225、E229 等 | 低 |

> **E254 归类说明（同日追加）**：本次补的三项检查横跨主题——待补推队列属第 3 类（推送/标记）、ECD 注册表属第 4 类（唯一源/映射）、CI aux workflow 属第 11 类（流水线）。为不扰动既有 122 条历史统计，此处只在第 11 类 +1 作归属锚点，三项明细见「本次修复登记」。

> **E266/E267/E268 归类说明（2026-12-17 追加）**：E266（wd「限制 nav-data 队列堆积」）与 E268（其非法数字队列值致三条工作流 422、早间抓取/微信推送全断）同属第 10 类「定时/调度」，故第 10 类 +2；E267（网页登录无超时、移动端卡「登录中」）属前端，并入第 7 类 +1。E269（workflow 配置硬校验防复发）属第 10/11 类（定时调度 + 流水线守卫），第 10 类再 +1。四项明细见「本次修复登记」。

> **E271 归类说明（2026-12-17 追加）**：E271（排查报告邮件漏发——本地 automation + GitHub cron + watchdog 三重失效致无人 dispatch；新增 cron-job.org 外部闹钟 CJC-BUGCHECK-DAILY 每日 06:00 dispatch bugcheck-cloud）属第 10 类「定时/看门狗/调度」，第 10 类 +1（9→10）。明细见「本次修复登记」。

**一句话结论**：**「小红书图文版式」与「净值滞后」两类合计占 54.9%**，是历史返工的重灾区；其中净值滞后/ECD 错配直接威胁数据正确性，是最高优先级；小红书版式则因"审美定案反复推翻"导致 34 次调整。

---

## 三、高频主题逐一分析（根因 → 解决方案 → 勿回退）

### 1️⃣ 小红书图文版式（36 次）— 返工之王
- **根因**：① 审美方案反复定案又推翻（A/B/C/F/Q 多版），② 卡片在 4/5 列时 R 角标溢出，③ 单列≥5 卡撑高致抢购攻略被 1440px 画布裁掉，④ 今日泳道被误剔除只剩一列，⑤ 名称下方固定两行高留空行，⑥ 早间/非早间泳道口径不一，⑦ E243 二分防溢出把定案字号降档（2 列 36px→28px），⑧ E257 防溢出把卡片**和攻略一起**压成紧凑，攻略 W1 舒展档被压扁（步骤25→20px、408→293px），出现「挤压感+留白」并存。
- **最终解决方案**：泳道按募集起始日分组、日期横向成列；字号严格按列数分档（1列43/2列36/3列33/4列26/5列22px，**E257 锁死不因溢出降档**）；防溢出先启用紧凑版式压缩间距、仅极端场景才二分降档兜底；**E258 卡片紧凑与攻略紧凑解耦，攻略默认保持 E180 W1 舒展档，水印区 flex:1 吸收卡片压缩省下的空间**；R 角标移到募集行右端；名称区 `min-height` 1.35×；今日泳道 18:00 前保留、之后剔除。
- **勿回退**：E171 早间必须保留今日泳道；E243 紧凑版式与二分搜索不可退回线性降档；E247 名称区不得回 2.3×；**E257 字号不得为防溢出降档（要先 force_compact 压缩间距），2 列必须 36px**；**E258 压卡片≠压攻略，`guide_cls` 必须走 `guide_tight`、`compact_guide` 仅极端场景才 True，攻略保持 W1（25px/1.44/间距9）**。
- **本次新增 E253**：非早间哨兵（11:30/15:00/18:00）推送的小红书图**强制剔除当日泳道**（当日新品 08:05 主轮已推），早间主轮行为不变。见 `xhs_note.py --drop-today` 与 `newprod_watch.py generate_xhs()`。

### 2️⃣ 净值滞后 / 漏抓（33 次）— 最高优先级
- **根因演进（六代）**：① 单一官网源失效（A3）→ ② 名称/后缀对不上（A5、E198、E200、E213）→ ③ NLC165 只展示子集、页大小被拒（E205、E211）→ ④ 唯一 ECD 多层来源漏接（E219、E227）→ ⑤ 查漏缺理财网兜底、取不到事实误判 SOURCE_LAG（E208、E209）→ ⑥ **护栏按现金口径误杀净值型**（E250）。
- **最终解决方案**：
  - 数据源按新鲜度排序：NLC164（ECD 单产品，主源）> NLC165（展示子集）> 理财子官网 adapter > 中国理财网（兜底）。
  - ECD 唯一源注册表 + 查漏补缺自动闭环 `nav_gap_autofix.py`（AUTO_FIXED / SOURCE_LAG / NEEDS_REVIEW 三分类）。
  - 源健康门禁 + 单页容错（失败跳过该页不丢整批）+ 终检自修复 + 推送前回归。
  - **E250 护栏按产品口径拆分**：现金型/低净值 ±5 万份，已积累净值型 ±10.5，放行正常债券波动、仍拦异常结转。
- **勿回退**：唯一源绑定优先级（registry > reg_alias > ccb_map > 名称核）；E208 理财网兜底不可删；E209「取不到事实≠源端滞后」；E250 现金型 ±5 不放宽、净值型不退回统一 ±5。

### 3️⃣ 微信推送 / 裂图 / 额度 / 标记 / 缓存图（12 次）
- **根因**：Server酱每日额度撞满、图片 PNG 被 git CRLF 转换破坏（E221 真凶）、图链 CDN 缓存、推送标记 rebase 丢失、微信端 emoji/分段渲染异常；**E256 新增**：同一天早间主轮与三个哨兵轮次共用唯一文件名 `xhs-YYYYMMDD-01.png` → 同一 CDN URL，微信按 URL 缓存，哨兵生成的剔除今日新图被早间旧图覆盖展示（生成对、展示旧）。
- **解决方案**：`.gitattributes` 对 PNG 设 `-text` 禁 CRLF 转换；图片上传图床拿直链 + 点开放大；额度用尽不写基线（下轮重试）；推送标记改 API 直写 `push_state.json`；排查报告改走邮件释放微信额度（E233–E235）；**E256**：哨兵 `generate_xhs()` 把当日图复制成带微秒轮次戳的唯一快照上传、用本轮唯一图链推送（失败兜底加 `?t=`）。
- **勿回退**：PNG 必须二进制入库；额度 40001 不得前移基线；早间与哨兵标题统一「建行新品」，不另造快讯；**哨兵每轮图链必须唯一，不得退回 meta 当日唯一 URL（E256）**。

### 4️⃣ ECD / 唯一源 / 份额 / 编码映射（9 次）
- **根因**：ECD 藏在说明书/公告标题未实时登记、多份额（专享/普通、A/E、D/I）选错、成立日与历史指纹缺失无法锁定份额。
- **解决方案**：公告标题 ECD 实时登记（E236）；成立日+历史指纹法绑份额（E228）；交银专享销售代码 5811226579 为官方 ECD 锁定不改（E250）；全库 272 只已绑 255、另 12 只有官网 adapter 直连。
- **勿回退**：登记编码锁定销售代码优先于 MIN_HITS 历史重叠（E250）；农银截图自有编码非建行 ECD，无需补。

### 5️⃣ rebase / 并发 / push 冲突（5 次）
- **根因**：多 workflow 并发写同一文件，`pull --rebase --autostash` 静默吞错，带冲突标记文件被推上远端；本地改动未 `git add -u` 致 rebase 失败。
- **解决方案**：统一 `concurrency.group=nav-data` + `queue:max` 串行化；`api_push.py` 读工作区字节直写；rebase 前 `git add -u`；冲突标记 `_strip_conflict_markers()` 三道防线；`check_data.py` 全文扫冲突标记。
- **勿回退**：三 workflow 的 nav-data 组不可拆；`api_push` 不得改回读 git HEAD。

---

## 四、反复出现（同一坑多次踩）专题

| 复发 Bug | 次数 | 跨越日期 | 最终根治 |
|---|---:|---|---|
| 净值停更 / 漏抓（T-2 反复） | 33 | 11-19 → 12-16 | E203 自动查漏闭环 + E207 源健康门禁 + E250 护栏拆分 |
| 小红书图版式返工 | 34 | 12-09 → 12-16 | E173 字号分档定案 + E243 紧凑二分 + E247 名称行高 |
| 微信裂图 | 3+ | 12-15 反复 | E221 PNG CRLF 根治（gitattributes -text） |
| 缓存戳漏 bump / 旧戳 | 4+ | 11-24 → 12-15 | E191 数据变更自动 bump + 发布抓包核验线上戳 |
| rebase 静默丢数据 | 5 | 11-24 → 12-15 | E131 API 直写 + E133/E214 add -u + nav-data 串行 |

---

## 五、本次修复登记（最后一条）

| 日期 | E 编号 | 主题 | 根因（一句话） | 解决方案 | 回归 |
|---|---|---|---|---|---|
| 2026-12-16 | **E253** | 小红书/推送 | 非早间哨兵推送沿用了早间口径，小红书图第一条泳道仍带当日新品（当日 08:05 已推过，重复展示） | `xhs_note.py` 新增 `--drop-today`，`newprod_watch.generate_xhs()` 强制传入；早间主轮 `daily-fetch.yml` 调用不带此参数、行为不变 | 111 条全过（新增 test_E253） |
| 2026-12-16 | **E254** | 排查/推送/ECD | 每日排查 11 项未读待补推队列（报告积压仍显示正常）、CI 只看 3 个 workflow（新品/看门狗掉档看不见）、ECD 注册表只在守卫清单查存在不查健康度 | `check_push_queue()` 读 push_pending 积压→WARN；`check_ci` 扩到 newprod-watch/fetch-watchdog（aux 宽松防误报）；`check_ecd_coverage()` 绑定数<120 或缺 ecd→WARN（阈值放宽） | 112 条全过（新增 test_E254） |
| 2026-12-16 | **E255** | ECD/新品推送/调度 | 5只无ECD产品（招睿增瑞11号+4贝淳）实为有码未绑（贝淳建行截图展示码比真实ECD少一位）；新品哨兵 0 运行的真因是首轮只建基线不推 + 与 daily-fetch 共用 nav-data 组被 100+ 分钟长任务饿死 + 挂号排队 35–45 分钟 | 5只按公告(ZY667723A00000000)/NLC165真ECD(BKBC00GS2611120xx)补全绑定，缺口归零（260绑/12官网覆盖/0真缺）；`newprod_watch` 首轮按早间已推口径(raiseStart<=today)建基线、未来泳道当增量即推；并发组拆出 `newprod-watch` 独立组；cron 挂号提前 30 分钟（北京 11:00/14:30/17:30） | 115 条全过（新增 test_E255×3） |
| 2026-12-16 | **E256** | 微信推送/缓存图 | 15:52 哨兵 `--drop-today` 已正确生成剔除今日的 6 只新图、CDN 现图也是对的，但 `generate_xhs()` 直用当日唯一文件名 `xhs-20261216-01.png` 的 CDN 直链——早间主轮与哨兵共用同一 URL，微信按 URL 缓存命中早间旧图（带今日泳道、无新增），呈现「代码对了、用户看到旧图」假失败 | `generate_xhs()` 生成后用 `shutil.copyfile` 复制成带微秒轮次戳的唯一快照 `xhs-YYYYMMDD-01-w<stamp>.png`，经 `img_host.upload_self()` 拿本轮唯一图链推送；上传异常兜底 `?t=<epoch>`。早间主轮文件名/产物不变。本轮不推送 | 116 条全过（新增 test_E256） |
| 2026-12-16 | **E257** | 小红书版式/字号 | 用户反馈「字体和之前调整的不一致」——E173 早已定案 2列36/3列33/4列26/5列22px 且 `scale_for_lanes()` 一直正确，但 E243 二分防溢出用「降字号」且紧凑版式只在单列≥5 触发；这张图 2列×4 卡片（未触发紧凑），定案 36px 普通版式溢出 167px 被降到 28px | 字号严格锁 `declared=scale_for_lanes(n_lanes)` 不降档；防溢出两步：①定案字号装不下先 `force_compact=True` 压缩间距（字号不变）；②仅紧凑版式+定案字号仍溢出才二分降档兜底（E243 保留）。实测 2列×4/6 卡片 36px+紧凑 bottom=1420 攻略完整。本轮不推送、已重出 6 只图发用户 | 117 条全过（新增 test_E257） |
| 2026-12-16 | **E258** | 小红书版式/攻略 | 用户反馈「抢购攻略没有按之前要求调整，有挤压感但空间大部分留空」——E257 的 `force_compact=True` 把卡片**和攻略一起**压成紧凑，攻略从 E180 W1 舒展档（步骤25px/行距1.44/408px）被压成 20px/1.3/293px；实测空间够：只压卡片（1007→731px）、水印区 flex:1 从 260→140px 吸收空间，攻略保持 W1 总高仍 1420 不溢出 | `render_html_page()` 加独立 `compact_guide=None` 参数，guide_cls/warn_cls 改用 `guide_tight` 与卡片解耦；main 防溢出改三级：①定案字号普通版式→②只压卡片+攻略舒展(`compact_guide=False`)→③极端才全紧凑→④才二分降档。实测攻略恢复 25px/36px行距/408px。本轮不推送、已重出 6 只图发用户 | 118 条全过（新增 test_E258） |
| 2026-12-16 | **E259** | 收益口径/详情图/年化 | 用户反馈交银稳享灵动慧利日开56号(14天持有期)详情页四张趋势图全空（截图仅持仓年化有空态文案、其余三图纯白）——根因 `hasData=!isNaN(v)` 漏判：`isNaN(Infinity)===false`，成立日短/净值几乎不变的新品年化或XIRR 产生 ±Infinity 被当有效值，ECharts 画不出折线只剩网格、且因判有数据不写空态 → 纯空白 | `assets/dashboard.js` hasData/nonNull 改用 `isFinite`，非有限值归一 null（connectNulls 正确断线）；新增 `pdDrawChartSafe` 逐图 try/catch + 渲染后 SVG 校验兜底（无图则降级空态文案，一张失败不影响其余）；ECharts 队列 flush 逐回调隔离、加载失败重置注入标记可重试 | 119 条全过（新增 test_E259） |
| 2026-12-16 | **E260** | 新品调度/看门狗 | 用户核查「新品抓取能否三轮准点」——发现 `newprod-watch.yml` 是新建 workflow（12-16 15:46 才推上 main），GitHub 对新建/刚改 cron 的 schedule 有首次启用延迟，11:00/14:30 挂号未生效，全天仅 1 次运行且是手动 dispatch；本机外部调度自动化全 PAUSED、GitHub 侧无兜底，新品哨兵完全依赖自身新 cron，一旦延迟/丢队即整段漏抓 | 沿用 `morning_watchdog.py` 成功模式：新增 `daily/newprod_watchdog.py`，挂到稳定活跃的 `nav-ccb`（每小时 :37）末尾 `if: always`；三个窗口（11:05–13:00 / 14:35–16:00 / 17:35–19:00，各跨 2 小时让 :37 轮覆盖两次）内查当天该时段有无 newprod-watch run，无则 API dispatch 补跑；哨兵指纹基线去重，重复不推送 | 120 条全过（新增 test_E260）；守卫 a20→a21、缓存戳 n→o |
| 2026-12-16 | **E261** | 定时/看门狗/调度（GitHub 全局 cron 丢事件） | 用户反馈「17:30 新品抓取到 18:09 没落地」——查云端：newprod-watch 全天仍只有 15:47 那 1 次手动 dispatch，**三个自动挂号 11:00/14:30/17:30 均未生成 run**；更关键：nav-ccb（每小时）、nav-rotate（每小时）、daily-fetch 从 14:48–16:08 起全无新 schedule run，而 `pages-build-deployment`（dynamic 事件）18:08 仍正常 → **GitHub Actions 本身可用，是 schedule 事件投递故障（全局丢事件）**；E260 watchdog 挂在 nav-ccb 上、其载体同样被丢，故 17:35–19:00 傍晚窗口无人执行、看门狗形同虚设。E260 代码 17:48 才推上 main，16:08 那轮还用的是旧版（步骤列表无新品看门狗） | 立即用 git 凭据 token `POST /actions/workflows/newprod-watch.yml/dispatches`（`ref=main`）手动补跑 17:30 这轮，HTTP 204 已接受、run #2 已 in_progress；把「GitHub 全局 cron 丢事件」根因与手动 dispatch 处置写入 `抓取规则.md` 故障速查 + 变更记录（v2026-12-16.2）并登记根治待办（cron-job.org 仅挂早间两 job、本机 external_dispatch 全 PAUSED，需扩展外部时钟覆盖三时段+小时 watchdog）。纯诊断+文档，无功能代码改动 | 回归 120 条全过（未新增断言）；纯文档更新 |
| 2026-12-16 | **E262** | 定时/看门狗/调度（外部时钟根治全局 cron 丢事件） | 用户授权「把外部时钟扩展到新品三时段和小时看门狗」——E261 根治项：cron-job.org 此前仅 2 个早间净值 job，GitHub schedule 全局停摆时新品三时段与看门狗均无人兜底（E260 watchdog 载体 nav-ccb 同被丢），缺一层不共用失效窗口的外部时钟 | `tools/cloud_clock.py` 从 2 job 扩到 6 job：新增 CJC-NEWPROD-1/2/3（11:10/14:40/17:40 dispatch `newprod-watch.yml`，payload 固定 init_baseline=false/dry_run=false）+ CJC-WATCHDOG-HOURLY（每小时 :35 dispatch `nav-ccb.yml`，触发末尾 morning/newprod watchdog，limit=26 轻量补抓）；时段设在 E260 watchdog 窗口起点之后使其识别去重、不重复 dispatch；修 check 用 /runs 不用 /dispatches 的真 bug；新增 `外部时钟扩展配置说明_E262.html`（6 job 填报字段+去重+验证）；config 打印 6 job、加 --check-newprod/--test-newprod/--test-watchdog。本地无 cron-job.org API 凭据，4 个新 job 需照说明在网页手建 | 回归 120→125（新增 test_E262 5 条）；守卫 a21→a22（+8 标记，修正布局戳 g→o）；缓存戳不变（无前端改动）；抓取规则.md v2026-12-16.3 |
| 2026-12-16 | **E262（落地复核）** | 外部时钟网页实建（运维） | 用户「你打开网页，自己操作」——此前 E262 只生成配置说明、4 个新 job 仍待人工手建，兜底层未真正生效；需在 cron-job.org 网页把 4 个 job 建好并逐项核验，否则 GitHub cron 全局停摆时仍无兜底 | AI 通过 WorkBuddy 内置浏览器登录 cron-job.org（沿用已登录态），以 **Clone 现有 CJC-MORNING-1** 方式继承 token/headers/时区/通知配置，再逐 job 改标题/URL/时间/body：CJC-NEWPROD-1(11:10)、-2(14:40)、-3(17:40) dispatch newprod-watch.yml + body `init_baseline=false/dry_run=false`；CJC-WATCHDOG-HOURLY(每小时:35) dispatch nav-ccb.yml + body `limit=26`；逐一打开 Enable，用 Export「Crontab + curl」核验每项配置正确，最后 jobs 列表确认 6 job 全绿、下次执行时间吻合（11:10/14:40/17:40/每小时:35）。**关键教训**：cron-job.org 是受控表单，普通 type 只改显示值不同步框架 state（保存回退），必须用逐字符键盘事件或 `dom_cua_type`；Save 按钮在滚动区底部，须先拖滚动条到底再点 | 纯运维落地（无代码改动，回归仍 125 / 守卫 a22 / 缓存戳 o）；网页 6 job 全绿；抓取规则.md v2026-12-16.4、Bug md v2026-12-16.11 |
| 2026-12-16 | **E263** | 定时/看门狗/调度（cron-job.org job body 保存回退） | 用户 19:35 收到邮件「Cronjob failed: CJC-WATCHDOG-HOURLY / Last status: Failed (422 Unprocessable Entity)」。对照实验坐实：本地按正确 payload `{"ref":"main","inputs":{"limit":"26"}}` dispatch nav-ccb.yml → **204 成功**，而 `{"init_baseline":"false","dry_run":"false"}` → **422 `Unexpected inputs provided`**；打开网页该 job 的 Advanced→Request body 发现实际保存的正是继承新品哨兵的错误 body——**E262 实建时 Export 显示正确、但保存回退了（受控表单坑二次踩）**，导致每小时 :35 看门狗全部失败、兜底层形同虚设 | 网页 Advanced→Request body：focus→Ctrl+A→`dom_cua_type` 填 `{"ref":"main","inputs":{"limit":"26"}}`→Save；**保存后刷新页面重新打开确认 body 持久化**（补 E262 缺失的终检步骤）；网页 TEST RUN 端到端实发一次 → **204 No Content / 1.16s，422 消除**。`抓取规则.md` 2.4.1 补两护栏（body 按目标 workflow input 填不可照抄 + 保存后刷新复核且 TEST RUN 204 才算生效）、故障速查加 422 条目、变更记录 v2026-12-16.5。**勿回退**：web 表单改值必须 `dom_cua_type`/逐字符键盘；Export 不能当保存前终检，必须保存后刷新复核 + TEST RUN 204 | 纯运维修复（无代码改动，回归仍 125 / 守卫 a22 / 缓存戳 o）；网页 TEST RUN 204 端到端通过 |
| 2026-12-16 | **E264** | rebase/并发 + 净值滞后（夜间抓取失败三因） | 用户问「夜间新品和净值抓取经常失败，闹钟能否解决」——拉 run 日志确认外部时钟只解决「没触发」（E261 那类），这些是**触发了但脚本/提交失败**：① daily-fetch 步骤13 `fetch_data.py` 内部调 `promote_newproducts.py` **未传 `--no-self-commit`**（与 workflow 步骤20 单一提交点设计矛盾，E136 重构漏改），promote 自行 commit+push→并发下 push 被拒（fetch first）留未推送提交 `051a1a1`，后续每轮脚本 `pull --rebase` replay 它时 `assets/newproducts.js` content 冲突、`-X theirs` 未用→abort，三次失败「提交数据」整轮丢；② `nav_official.py --lag` 夜间源端卡死，chart 30s×26 + NLC165 400页耗满外层 `timeout 600`→exit 124 SIGTERM，`save()/commit()` 未执行已抓数据全丢（00:58 run 现场）；③ 守卫戳 `20261216g` 失配（日志缺标记）经核查是历史中间态，E262「g→o」已修、当前 main 一致、非活问题 | ① `fetch_data.py` 调 promote 补 `--no-self-commit`，统一由 workflow「提交数据」一次落库；② `nav_official.commit()` 与 `promote.commit_in_ci()` 的 rebase 均改 `-X theirs` 兜住 content 冲突（promote 还补 fetch+rebase 再 push）；③ `nav_official.py` 加 `--budget 480`（外层 600 前 120s 余量）+ 循环内到点优雅收尾照常 save+commit + chart 超时自适应 8s + 预算过半跳过 NLC165 全量；两 workflow（daily-fetch/nav-ccb）显式传 `--budget 480`。故障速查加三条。**勿回退**：fetch_data 调 promote 必带 `--no-self-commit`；两处 rebase 必带 `-X theirs`；外层 timeout 必须 > 脚本 budget | 回归 125→131（新增 test_E264 6 条全过）；守卫 a22→a23（+6 标记）；缓存戳不变 o；抓取规则.md v2026-12-16.6 |
| 2026-12-16 | **E265** | 定时/看门狗/调度（晚轮单点补齐） | 全量自检发现 21:50 晚轮是全天唯一无外部兜底的任务——早间净值有 4 触发点 + morning_watchdog（07:30–12:00）、新品三时段有 cron + 外部时钟 + newprod_watchdog（11:05–19:00）三层，唯独晚轮只靠 GitHub 原生 cron、两个看门狗窗口都不覆盖它（与 E261 全局丢事件同风险面）。属配置缺口而非运行脚本失败 | `cloud_clock.py` 从 6→7 job，新增 CJC-EVENING（21:55 / `55 21 * * *`，dispatch `daily-fetch.yml`，payload `skip_push=true` 显式静默：长图/小红书图/微信推送/推送标记全跳过、只更数据，复刻晚轮语义双保险不误推），新增 `--test-evening`。AI 通过网页 Clone 早间 job 实建（job id 9094067），逐项改标题/时间/body、开启 Enable、刷新复核持久化、TEST RUN 实测 204 No Content / 1.19s。**勿回退**：晚轮兜底 payload 必须 `skip_push=true`（误设 false 会在夜间推微信）；保存后必须刷新复核 + TEST RUN 见 204 才算生效（E263 护栏） | 回归 131→135（新增 test_E265）；守卫 a23→a24；缓存戳不变 o；抓取规则.md v2026-12-16.7 |
| 2026-12-17 | **E267** | 前端/登录 | 网页无法登录、一直停留在登录界面（移动端/微信弱网）。根因=登录 `postToken` 未设超时，supabase 请求挂起不返回，按钮无限「登录中…」；前端与 auth 端点实测正常 | `assets/auth.js` 加 12s 超时（`fetchTimeout`/AbortController）+ 网络类错误重试一次 + `invalid_credentials`→「邮箱或密码不正确」等中文报错 | 未新增回归；缓存戳 20261217b |
| 2026-12-17 | **E268** | 定时/调度/CI（并发组 queue 非法致三条工作流 422） | 用户 12-17 反馈「早间抓取任务没完成、无微信推送，还收到外部闹钟两封失败邮件」。根因=E266 把三条工作流共用并发组 `queue` 改成数字 3，但 GitHub `concurrency.queue` 只接受 `single`/`max`，非法值使 daily-fetch/nav-ccb/nav-rotate 解析即 422，cron-job.org 两次早间 dispatch 全失败、抓取未跑/无推送、小时看门狗同步失效 | 三处 `queue: 3`→`queue: max`（注释改 E268）+ `code_guard_marks.json` 三标记同步（version 26→27）+ 校正 `.sync_state.json` 三条过期基线 + `api_push.py` 推 `99fc7c87`；自检 dispatch 三条工作流全 204、远端确认 `queue: max`、daily-fetch 补跑 in_progress | 未新增回归；守卫 a26→a27；缓存戳不变 |
| 2026-12-17 | **E269** | 定时/调度/CI（防复发·独立于清单的 workflow 配置硬校验） | 用户 12-17 追问「为什么状态都是好的，早上还是没按时抓取、也没有微信推送」。深挖三层失效：① E266 把 `concurrency.queue` 改成非法数字 3，GitHub 只接受 `single`/`max`，三条 workflow 解析即 422、根本不生成 run（cron 与外部时钟 dispatch 全失败）；② E266 把清单里的 `queue: max` 标记同步改成 `queue: 3`，守卫与源码同恶、标记守卫全绿失效；③ 静态自检只比对文本与清单、无语法取值域校验，且比对基准被改 | 新增 `tools/check_workflow_config.py`：硬编码 GitHub 官方合法值 single/max 作信任根（**不从清单读取**），解析四条 workflow 的 queue 实际值 + group + max/cancel:true 冲突 + 清单非法 queue 标记检测；接入两道独立强制门禁——`.githooks/pre_push_guard.py` 推送前 + `daily/cloud_bugcheck.py` 的 `check_workflow_config()` 每日 09:00。**勿回退**：queue 只能 single/max 严禁数字；信任根必须硬编码不得从清单读；两道门禁不得摘除；限 pending 用 timeout/去重不用非法 queue | 回归 135→142（新增 E269WorkflowConfigGuardTests 7 条）；守卫 a27→a28；缓存戳不变；抓取规则.md v2026-12-17.2 |
| 2026-12-17 | **E270** | 定时/调度/CI（SOP 图 + 改动必同步校验） | 用户要求「把一整天所有任务的时间点、时长、前后关系列一个 SOP 图，但凡有改动需同步更新这个图」 | 新增 `每日任务SOP时间轴.html`（手机端友好的北京时间长轴：每小时常驻 nav-rotate/nav-ccb/外部看门狗、早间主链 07:30 挂号→08:05 主投→约08:26–08:46推送→09:00加固+排查、新品三时段 11:00/14:30/17:30+11:10/14:40/17:40+看门狗窗口、晚轮 21:50/21:55只更数据、每周日03:00；标 trigger 来源/timeout 时长/前后依赖/挂号≠落地/三重兜底）。新增 `tools/check_sop_sync.py`：信任根取自配置源码（所有 workflow cron + cloud_clock JOBS bjt + watchdog 窗口），UTC→北京换算核对图 data-bjt，缺失即 FAIL；接入 pre-push + cloud_bugcheck 两道门禁，图加入受保护清单。**勿回退**：调度改动必须同步更新图并跑校验返回0；校验信任根必须取自配置源码不得只读图；两道门禁不得摘 | 回归 142→148（E270 6 条）；守卫 a28→a29；缓存戳不变；抓取规则.md v2026-12-17.3 |
| 2026-12-17 | **E271** | 定时/调度（排查邮件外部闹钟） | 用户「今早没人去按『发送』按钮 → 新增一个外部闹钟应对」 | 早间排查邮件漏发三重失效（本地 automation + GitHub cron + watchdog 全空）。外部时钟 7→8 job，新增 CJC-BUGCHECK-DAILY（每日北京 06:00，`0 6 * * *` dispatch `bugcheck-cloud.yml`，payload 仅 `{"ref":"main"}`），借外部时钟不丢事件准时唤起云端全站排查+邮件；新增 `--test-bugcheck`/`--check-bugcheck`、配置说明 `_E271.html`、SOP `data-bjt="06:00"`。**勿回退**：payload 只能 ref（多余 inputs 422）；只发邮件不碰微信；重复由 concurrency 串行 + push_once bugcheck 当日闸门去重；网页时区 Asia/Shanghai；job 时区/新增 job 必同步 SOP。dispatch 实测 204 | 回归 148→155（E271 7 条）；守卫 a29→a30；缓存戳不变；抓取规则.md v2026-12-17.4 |

> **15:00 新品任务核查结论（同日）**：newprod-watch workflow 状态 active、挂号 11:30/15:00/18:00，GitHub Actions 当前 0 次运行记录（首轮挂号 11:30 落在 workflow 创建 12:33 之前，15:00 挂号 UTC 07:00 尚在排队窗口内）；E255 已修正：首轮改为按早间已推口径建基线、未来泳道当增量即推；并发组拆独立、挂号提前 30 分钟。详见本次回复正文。

---

## 六、与现有文档的关系

| 文档 | 角色 | 何时更新 |
|---|---|---|
| **本文** `历史Bug汇总与分析.md` | 分析版：出现次数 / 根因 / 解决方案 / 复发专题 | **每次修复 Bug 必更 + 必发用户查阅** |
| `tools/BUG_REGRESSION.md` | 原始逐条日志（323KB，只追加） | 每次修复追加详细条目 |
| `daily/NAV_RULES.md` | 抓取规则唯一源 | 涉及抓取逻辑变更时 |
| `净值抓取路径与规则.md` | 抓取口径使用者梳理版 | 抓取路径/优先级变更时 |
| `tools/code_guard_marks.json` / `test_nav_hardening.py` | 守卫标记与回归断言 | 每次修复同步递增 |

---

<!-- 版本戳：v2026-12-17.4（E271 排查邮件外部闹钟 CJC-BUGCHECK-DAILY 06:00 dispatch bugcheck-cloud，回归 155 / 守卫 a30；历史 v2026-12-17.3=E270 SOP 时间轴+同步校验，回归 148 / 守卫 a29；v2026-12-17.2=E269 防复发：独立于清单的 workflow 配置硬校验 + pre-push/每日排查两道门禁，回归 142 / 守卫 a28；v2026-12-17.1=E267 登录超时 + E268 并发组 queue 非法值回退、守卫 a27）；每次更新递增并在第一节「最后更新」同步 -->
