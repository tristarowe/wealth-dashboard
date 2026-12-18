# 手工补录产品：融入产品库与全面更新规则（E246，2026-12-16）

> 目标：用户手工补录的产品，**一次录入、此后全自动**——自动补全官方全称、自动抓净值、自动融入产品库、自动按全站口径展示。任何环节都不需要人工修复。本规则是唯一执行依据，与 `NAV_RULES.md`（净值抓取）、`DATA_SOURCES.md`（数据源）配套。
>
> **E287 定位（2026-12-18）**：手工添加产品已正式纳入抓取规则（`抓取规则.md` §3.7 / `NAV_RULES.md` §51），属于 `daily-fetch.yml` → `fetch_data.py` 每日主链路，不是离线/临时工具；任何手工产品异常必须修通用链路，**禁止针对单只手工产品人工改数据**。

---

## 1. 术语与字段契约

手工产品存于 Supabase `newproducts` 表，row 的 `key = manual:<id>`，`data.kind = manual`。`data` 为 JSONB，**新增字段无需改表结构**。

| 字段 | 含义 | 谁写 | 用途 |
|---|---|---|---|
| `id` | 手工产品唯一 id | 用户录入时生成（`M` 前缀） | 去重主键 |
| `name` | 用户手填名称（多为简称，如「民生富竹14天17号」） | 用户录入 | 表格简称 `short`、搜索 |
| `fullName` | **官方全称**（如「民生理财富竹固收14天持有期17号理财产品」） | 抓取端自动回填（E246） | 悬浮 title、详情页「产品全称」栏 |
| `regCode` | 建行 ECD 或 Z7 登记编码（**唯一源钥匙**） | 用户录入 / 名称反查回填 | 决定抓取路径 |
| `org` | 发行机构 | 用户录入 | 机构简称显示 |
| `risk` / `saleChannel` / `link` | 风险等级 / 代销渠道 / 产品链接 | 用户录入 | 展示与跳转 |
| `inception` | **真实成立日**（`YYYY-MM-DD`，如民生富竹14天17号 `2026-04-02`） | 抓取端自动回填（E285） | 成立日期、成立天数、收益区间起点 |
| `nav` / `navDate` | 最新净值 / 净值日 | 抓取端每日写回 | 看板与收益计算 |
| `history` | 净值序列 `[{date, nav}]`（**成立日起完整历史**，不截断） | 抓取端每日写回（E285） | 区间收益、万收、年化 |
| `autoFetchedAt` | 最近一次自动抓取时间 | 抓取端写回 | 审计 |

---

## 2. 添加产品（用户侧，一次性）

1. 用户在「添加产品」弹窗录入。可填建行 **ECD**（如 `FBAE32217A0000000`）或 **Z7 登记编码**，也可只填名称+净值。
2. `store.js:addProduct()` 把整条 `data`（kind=manual）以 `manual:<id>` 写入云端，并记一条 `manualhist` 历史。
3. 未填编码并由用户补录的场景，`fetch_manual.resolve_reg_by_name()` 首次抓取时按名称到中国理财网精确反查 `prodRegCode`，**写回 regCode**，以后不再查。

---

## 3. 编码识别：ECD 与 Z7 分流（唯一源纪律，E242）

抓取路径由 `regCode` 形态唯一决定，**不得靠名称猜测份额**：

- `ECD_RE`（`FB/FBAE/FABE/ZY` 开头 + 字母数字）匹配 → 建行 **NLC164**。民生系列 `mkt=0MS/sale=005`；抓不到再按 `0Y3→0Y1` 逐一尝试，不写死单一市场。
- 否则按 **Z7 登记编码** → 中国理财网（`sources.chinawealth`）。
- 抓不到源端事实 ≠ 源端滞后；不得据此编造净值或放宽名称匹配。

---

## 4. 官方全称自动补全（E246，本次新增）

**问题**：用户手填 `name` 多为简称，却被详情页「产品全称」栏和悬浮 title 当成全称显示。

**规则**：`fetch_manual.fetch_full_name(reg, is_ecd)` 在每日抓取时，仅当 `data.fullName` 为空才抓一次官方全称并写回云端：

- **ECD 产品** → 建行 `NLCZST` 说明书接口：先按 `IvsmPd_ECD + mkt + sale + 40 + 09` 调 `NLCZST` 得到 `result=y`，再取 `https://wealth.ccb.com/newsinfo/finance/<拼接串>.txt` 的 **`Fnd_Nm`** 字段。
  - 实测：`FBAE32217A0000000` → `民生理财富竹固收14天持有期17号理财产品`。
- **Z7 产品** → 中国理财网 `get_detail(reg).prodBasicInfoVo.prodName`。
- 抓不到返回空串，**绝不编造**；下次抓取会再试。

**前端消费**（`dashboard.js:manualToProduct`）：
- `name = fullName || name` → 悬浮 title、详情页「产品全称」栏显示**官方全称**；
- `short = 用户手填 name` → 产品库表格显示**简称**；
- 搜索同时匹配 `short + name`，手填简称与官方全称都能搜到。

---

## 5. 每日自动抓取（无需人工）

- 早间主链路 `daily-fetch.yml` → `fetch_data.py` → `fetch_manual.update_manual_products()`（E233）遍历云端全部 `kind=manual`。
- 读取用 **service_role key**（`read_key()` 优先），因为 `newproducts` 表受 RLS 保护；anon key 裸读返回 0 行是**静默失败**。
- **E285 成立日自动回填**：`fetch_inception(reg, is_ecd, full_name)` 在抓取前解析真实成立日并写回 `data.inception`：
  - Z7 登记编码 → 中国理财网 `get_detail(reg).prodBasicInfoVo.prodSdate`（`2026/04/02` → `2026-04-02`）；
  - 建行 ECD → 用官方全称（NLCZST `Fnd_Nm`）在理财网反查 Z7，再取 `prodSdate`（实测 `FBAE32217A0000000` → `Z7007926000132` → `2026-04-02`）；
  - 中国理财网 `get_detail` 带 3 次重试（`_cw_detail_retry`）；抓不到返回空串、下次重试，**绝不编造**。
- **E285 成立日起完整历史**：`fetch_series` / `fetch_series_ecd` 按成立日 `inception` 过滤掉成立日前占位点（如建行 NLC164 募集期 1.0000 占位），**不再截断最近 320 点**、不再用固定 460 天窗口；写回 `nav/navDate/history/inception/autoFetchedAt/fullName`。
- 单只失败只跳过、不影响整条流水线；日志格式「手工产品抓取完成：N/M」。
- 新增产品**当天录入、次日早间**即随主链路自动更新；无需手动补抓。

**补抓入口（仅用于即时验证，非常规流程）**：`inspect-manual.yml --fetch=true`（依赖 `daily/requirements.txt` 全量，含 pycryptodome，否则中银产品报「缺少依赖：Crypto」）。

---

## 6. 融入产品库（自动去重与联动）

`dashboard.js:mergeManualProducts()`：

1. 每次以云端手工产品为准**整体重建**手工条目——新增/修改/删除都自动同步。
2. 按 `id` 去重；若正式产品库已按 `regCode` 收录同款（正式数据更全），**不重复显示手工条目**。
3. 把手工 id 记入 `PID_ALIAS` 别名表，让引用旧手工 id 的历史交易仍能联动到正式产品（`REG_CANONICAL` 归一化）。
4. **E285**：手工产品 `inception` 由抓取端回填后，前端 `manualToProduct` 映射 `inception: m.inception`，`computeLibrary` 不再清空、`listingDaysOf` 不再排除 `p.manual` → 产品库/详情页正常展示成立日期与成立天数（与正式产品同口径）；未取到成立日时仍回退首净值日，不展示为空。

---

## 7. 收益计算口径（自动，E244）

- `manualToProduct` 由 `history` 按后端同款口径补算每万份收益：`per10k[0]=null`，`per10k[k]=(nav[k]-nav[k-1])*10000`。
- 只有 1 个净值点（成立日占位）时保留 null，避免凭空造收益。
- 这样「今日收益/今日万收」不再因 `incomePending(lastPer=null)` 恒显「—」；有净值即出数。
- 持仓收益/年化/持仓天数在刚建仓、确认日≈最新净值日时为 0 或「—」属正常时点现象，过两个净值日自然出数。

---

## 8. 展示口径（全站一致）

| 场景 | 显示 | 依据 |
|---|---|---|
| 产品库表格名称 | 简称（`prodDispName(short)`） | 全站简称规则 |
| 悬浮 title / 详情「产品全称」 | 官方全称 `fullName` | E246 |
| 手工标识 | 「手工」灰标 | `p.manual` |
| 小红书新品图 | 仅展示 `raiseStart<=今日` 的**新品泳道**；手工持仓产品不进图 | `xhs_note.load_products` |

---

## 9. 禁止回退清单（勿回退）

1. `fetch_manual` 不能只读 anon key；抓取步骤必须注入 service_role。
2. ECD 必须走 NLC164，不可传理财网；抓不到按 `0MS→0Y3→0Y1` 逐一试。
3. 官方全称抓不到时留空并下次重试，**不得用简称冒充全称**。
4. 前端 `short` 不可覆盖为官方全称（否则表格名称被撑长、破坏全站简称规则）；搜索必须同时匹配 `short + name`。
5. `per10k` 不可退回全 null（否则收益恒「—」）。
6. `inspect-manual.yml` 必须用 `pip install -r daily/requirements.txt`，不可退回 `pip install requests`。
7. 手工产品不可退回「不抓成立日 / 截断 history / 前端清空 inception / 排除 p.manual 成立天数」；`history` 必须自成立日起完整保留（E285）。
8. 手工产品必须保留在每日主链路自动抓取，不得标回「离线/仅手动」；不得针对单只手工产品人工改数据/补数据，问题一律修通用链路（E287）。

---

## 10. 验收自检（每次相关改动后）

1. 手工产品列表日志「N/M」全部成功，无「云端暂无手工产品」。
2. 官方全称：民生富竹14天17号悬浮/详情页显示「民生理财富竹固收14天持有期17号理财产品」，表格仍显示「民生富竹14天17号」。
3. 收益列：有 ≥2 净值点的手工产品「今日收益/今日万收」出数、非「—」。
4. 成立日/成立天数：民生富竹14天17号详情页显示成立日 `2026-04-02`、成立天数正常出数；`history` 自 `2026-04-02` 起完整（含 12-17 净值）。
5. 回归：`python tools/test_nav_hardening.py` 全通过；守卫标记含 E246/E285。
6. 正式站缓存戳已 bump，`dashboard.js` 含 E246/E285 逻辑。
