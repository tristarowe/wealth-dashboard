"""生成小红书待发布图文（E144，半自动：生成图+文案，人工在小红书 App 发布）。

2026-12-09 用户需求：新品预告抓取完成后，自动生成适合小红书的竖版 3:4 图 + 配套文案，
存入待发布目录，人工复制发布。不做账号自动化（小红书无官方发布 API，模拟登录有封号与
合规风险，2026-03 平台公告禁止全自动无人值守发布，2026-09 多渠道分发新规要求人工终审）。

设计要点：
- 输入：daily/newproducts.json（原始库 items，未成立新品）或 assets/newproducts.js 兜底；
  与 notify.py 的 fallback_groups 同源，只保留未成立（establish >= 今天）的产品。
- 图片：Playwright 渲染内嵌 HTML，视口 1080×1440（3:4），中文字体走系统栈；
  产品多时自动分页，每页固定 3:4，生成 01/02… 多张；首图为封面（标题+日期+数量+提示）。
  2026-12-09 E145：内容页改「泳道模式」——按募集起始日分泳道，只列有新品的日子（剔除空日期）。
  2026-12-09 E146：去掉封面页；泳道页标题「建行新品」；产品名用简称（prodDispName 口径）；
  文案标题「X月X日建行理财新品速览｜N只在售」，正文按募集起始日分段、删去来源说明句。
  2026-12-09 E147：简称与网页新品卡片 npShortName() 完全一致（保留机构前缀、去「人民币」）；
  泳道改为日期横向成列、列内卡片竖排（对齐网页新品预告）；16 只新品压进一张图、去掉右上角品牌水印。
  2026-12-09 E148：今日募集日泳道高亮并标「今日」；下半段新增 9:00 抢购建议流程图（盘前准备/9:00 抢购两列），
  文案同步精简版流程（含仅当日可搜、9点前无效、余额只留购买金额、资金冻结确认、持仓页撤销）。
  2026-12-09 E150：攻略文案按截图逐词修正（搜索关键字 / 进入产品页购买 / 全部买入→连点确定→资金冻结），
  整体改莫兰迪浅色系；E151：与网页预告窗口（add_workdays(today,6)）同源过滤，去掉窗口外产品。
  2026-12-09 E152：提高配色对比度消除灰蒙蒙；泳道铺满上半屏、抢购攻略收拢贴底无留白。
  2026-12-09 E153：卡片曾改统一网格行高；E154 作废该口径——按线上新品预告模块重建：7 个工作日列按募集起始日（含空列「无新品」），卡片紧凑自适应内容并同时显示募集区间与成立日。
- 文案：daily/xhs_note.md（标题 + 正文 + 话题标签 + 图片直链），手机复制即用。
- 图床：复用 img_host.upload_self 上传到 snapshots/xhs/（GitHub CDN/Pages），拿直链写进文案；
  上传失败不阻断，图仍落本地 snapshots/xhs/ 供人工取用。
- 幂等：同一 asOf 已有 xhs_note.md 且图齐全则跳过（除非 --force）。
- 触发：由 daily-fetch.yml 在「生成看板长图」后调用，仅早间轮次（夜间由 is_night 判定跳过），
  有新品才生成。

用法：
  python daily/xhs_note.py [--force] [--no-upload]
"""
import argparse
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DAILY = Path(__file__).resolve().parent
NP_JSON = DAILY / "newproducts.json"
NP_JS = ROOT / "assets" / "newproducts.js"
OUT_DIR = ROOT / "snapshots" / "xhs"
NOTE = DAILY / "xhs_note.md"
META = DAILY / "xhs_note_meta.json"
BJ_TZ = timezone(timedelta(hours=8))

# E145 泳道模式：内容页按募集起始日分泳道，泳道内产品用官网全称（较长），
# 因此每页容量按「泳道条数 + 产品条数」双重约束，避免全称换行挤压重叠。
LANES_PER_PAGE = 4      # 每页最多泳道数（每条泳道含日期标题 + 卡片）
ITEMS_PER_PAGE = 8      # 每页最多产品卡片数（全称单行 + meta，1080×1440 下 8 条仍留白充足）
# 小红书笔记正文上限 1000 字，正文列表最多列 20 条，其余引导看图
BODY_ITEM_LIMIT = 20
WD = ['一', '二', '三', '四', '五', '六', '日']


def is_night_run():
    force = os.environ.get("NP_FORCE_NEWPROD", "").strip()
    if force == "1":
        return False
    if force == "0":
        return True
    hour = datetime.now(BJ_TZ).hour
    return hour >= 20 or hour < 6


def today_str():
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d")


def load_products(today):
    """返回 [{name, issuer, short, raiseStart, establish, risk, quotaWan, riskRaw, mode}]，只保留未成立新品。
    today 为基准日（YYYY-MM-DD）：正常取当天；--asof 供本地验证/补跑用指定日期。"""
    payload = None
    if NP_JSON.exists():
        try:
            payload = json.loads(NP_JSON.read_text(encoding="utf-8"))
        except ValueError:
            payload = None
    if not payload or not payload.get("items"):
        # 兜底：前端底稿
        if NP_JS.exists():
            text = NP_JS.read_text(encoding="utf-8")
            try:
                payload = json.loads(text[text.index("=") + 1:].strip().rstrip(";"))
            except ValueError:
                payload = None
    items = (payload or {}).get("items") or []
    # E151：与网页新品预告窗口同源，窗口外产品（如 12-09 混入的 12-21 募集三只）不进图文。
    # 底稿 window.end 由 fetch_newproducts.add_workdays(today, 6) 生成。
    window_end = ((payload or {}).get("window") or {}).get("end") or ""
    out = []
    for p in items:
        # E149：只保留募集起始日 >= T 日的产品，剔除 T-1 及更早
        if (p.get("raiseStart") or "") < today:
            continue
        anchor = p.get("raiseStart") or p.get("establish") or ""
        if window_end and anchor > window_end:
            continue
        out.append({
            "name": p.get("name") or "",
            "short": p.get("short") or p.get("name") or "",
            "issuer": p.get("issuer") or "",
            "raiseStart": p.get("raiseStart") or "",
            "raiseEnd": p.get("raiseEnd") or "",
            "establish": p.get("establish") or "",
            "risk": p.get("risk") or "",
            "riskRaw": p.get("riskRaw") or "",
            "mode": p.get("mode") or "",
            "quotaWan": p.get("quotaWan"),
        })
    # 按募集起始日、名称排序，保证每天顺序稳定
    out.sort(key=lambda x: (x["raiseStart"] or "9999", x["name"]))
    return out


def org_short(issuer):
    """发行机构简称：去掉有限公司等后缀与「理财」。"""
    s = (issuer or "").replace("有限责任公司", "").replace("股份有限公司", "").replace("有限公司", "").replace("公司", "")
    s = s.replace("理财", "")
    return s.strip() or (issuer or "")[:6]


def prod_name(p):
    """与前端 prodDispName()（E141/E142/E143）同一口径的展示名。

    数据层 short 常带「（稳利）/最短持有期/持有期」等冗余；小红书图文与看板必须一致，
    否则同一产品两处显示不同名。规则逐条对齐 assets/dashboard.js，改动需同步两处。
    """
    s = str(p.get("short") or p.get("name") or "—")
    s = re.sub(r"[（(][^）)]*[）)]", "", s)
    # E147：网页 prodDispName 的系列前缀正则无 g 标志，只替换首次；这里 count=1 对齐
    s = re.sub(r"[\u4e00-\u9fa5]{2,6}[·•\-－—]", "", s, count=1)
    s = re.sub(r"最短持有期|最低持有期|最短持有|最低持有|持有期|固定收益类|固收类|增强型|增强类|理财产品|理财计划", "", s)
    s = re.sub(r"固收稳利|增利稳健|固收增利|固收增强|固收精选|固收添益|固收", "", s)
    s = re.sub(r"产品(?=第\d+期|$)", "", s)
    s = re.sub(r"按日开放式|按日开放", "日开", s)
    s = re.sub(r"现金管理类产品|现金管理类", "现金管理", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    # E147：对齐网页 orgShort || org || issuer 的兜底顺序
    org = org_short(p.get("orgShort") or p.get("org") or p.get("issuer"))
    if org and not s.startswith(org):
        s = org + s
    m = re.search(r"(\d+)\s*天\s*(?:持有期|最低持有|持有)|(?:最短持有|最低持有)\s*(\d+)\s*天", str(p.get("name") or ""))
    term = (m.group(1) or m.group(2)) if m else None
    if term and not re.search(r"\d+\s*天", s):
        s += term + "天"
    return s or "—"


def short_label(p):
    """E147：与网页新品卡片 npShortName() 完全一致 = prodDispName() 去「人民币」。
    网页保留机构前缀（如「中邮鸿运14天9号」「交银稳享灵动慧利日开127号90天」）。"""
    return prod_name(p).replace("人民币", "").strip() or "—"


def quota_text(p):
    q = p.get("quotaWan")
    if q:
        try:
            return f"{q:g}万"
        except (TypeError, ValueError):
            return ""
    return ""


def md_day(s):
    if len(s) == 10:
        return s[5:].replace("-", ".")
    return s or "—"


def lane_day_label(day):
    """泳道日期标题（E154 对齐线上新品预告模块：募集起始日）：12.07 周日。解析失败只回退原文。"""
    try:
        d = datetime.strptime(day, "%Y-%m-%d")
        return f"{d.month:02d}.{d.day:02d} 周{WD[d.weekday()]}"
    except (ValueError, TypeError):
        return day or "日期待定"


def group_lanes(products):
    """E154 泳道按「募集起始日」分组，与线上新品预告模块时间轴一致，剔除无新品的日期。
    返回 [(day, [product,...]), ...]，按日期升序，产品保持入参顺序。"""
    groups = {}
    for p in products:
        day = p.get("raiseStart") or p.get("establish") or "日期待定"
        groups.setdefault(day, []).append(p)
    return sorted(groups.items(), key=lambda kv: (kv[0] == "日期待定", kv[0]))


def full_window_lanes(products, base_date):
    """E154：按底稿 window（含今天 7 个工作日）生成完整泳道，空日期保留「无新品」占位，
    与线上新品预告模块逐列对齐。"""
    payload = {}
    if NP_JSON.exists():
        try:
            payload = json.loads(NP_JSON.read_text(encoding="utf-8"))
        except ValueError:
            payload = {}
    win = payload.get("window") or {}
    start_s, end_s = win.get("start") or base_date, win.get("end") or base_date
    try:
        cur = datetime.strptime(start_s, "%Y-%m-%d")
        end = datetime.strptime(end_s, "%Y-%m-%d")
    except (ValueError, TypeError):
        cur = end = datetime.strptime(base_date, "%Y-%m-%d")
    buckets = dict(group_lanes(products))
    days = []
    while cur <= end and len(days) < 7:
        if cur.weekday() < 5:  # 窗口内跳过周末（与前端 isMarketClosed 同源）
            key = cur.strftime("%Y-%m-%d")
            days.append((key, buckets.get(key, [])))
        cur += timedelta(days=1)
    return days or [(base_date, buckets.get(base_date, []))]


def build_pages(products):
    """E145 按泳道分页：返回 [[(day_label, [product,...]), ...], ...]，每页受泳道数与产品数双约束。
    单条泳道产品超过 ITEMS_PER_PAGE 时拆到下一页（泳道标题重复），保证全称换行不挤压。"""
    lanes = group_lanes(products)
    if not lanes:
        return []
    pages = []
    cur, cur_items = [], 0
    for day, items in lanes:
        # 单泳道超容量：先切出 ITEMS_PER_PAGE 一块，剩余作为新泳道续页
        chunks = [items[i:i + ITEMS_PER_PAGE] for i in range(0, len(items), ITEMS_PER_PAGE)]
        for ci, chunk in enumerate(chunks):
            label = lane_day_label(day) + ("（续）" if ci else "")
            if cur and (len(cur) >= LANES_PER_PAGE or cur_items + len(chunk) > ITEMS_PER_PAGE):
                pages.append(cur)
                cur, cur_items = [], 0
            cur.append((label, chunk))
            cur_items += len(chunk)
    if cur:
        pages.append(cur)
    return pages


CSS = """
:root{
  /* E152：提亮底色、加深文字与强调色，消除灰蒙蒙（保留低饱和但提高对比） */
  --paper:#FFFFFF;--paper-2:#F7F9F9;--paper-3:#EFF3F3;--paper-4:#E3E9E9;
  --ink:#26343C;--ink-strong:#1B2B33;--ink-soft:#4C606A;--muted:#6E828C;
  --line:#CCD9DE;--accent:#4E7F94;--accent-deep:#3C6B81;--accent-soft:#E3EFF3;
  --tag:#D6A56A;--tag-ink:#4A3517;--notice:#FFF5E6;--notice-line:#EAD3B1;--notice-ink:#7A5D33;
  --warm:#B5786C;--warm-deep:#9A5D53;
}
*{box-sizing:border-box;margin:0;padding:0}
html,body{width:1080px;height:1440px;overflow:hidden}
body{font-family:"PingFang SC","Microsoft YaHei","Noto Sans CJK SC","Noto Sans CJK JP",sans-serif;
  background:linear-gradient(160deg,#FDFCF9 0%,#F6F8F7 60%,#EFF3F2 100%);color:var(--ink);padding:50px 40px 44px;position:relative;
  display:flex;flex-direction:column;-webkit-font-smoothing:antialiased}
.cover .kicker{font-size:26px;letter-spacing:6px;color:var(--accent-deep);font-weight:700;margin-bottom:26px}
.cover h1{font-size:92px;line-height:1.14;font-weight:800;color:var(--ink-strong);letter-spacing:2px}
.cover h1 em{font-style:normal;color:var(--accent-deep)}
.cover .date{font-size:34px;color:var(--ink-soft);margin-top:34px;font-weight:600}
.cover .stats{display:flex;gap:20px;margin-top:56px}
.cover .stat{flex:1;background:var(--paper);border:2px solid var(--line);border-radius:22px;padding:30px 26px;text-align:center}
.cover .stat .n{font-size:74px;font-weight:800;color:var(--accent-deep);line-height:1}
.cover .stat .l{font-size:24px;color:var(--muted);margin-top:16px}
.cover .tip{margin-top:64px;background:var(--notice);border:2px solid var(--notice-line);border-radius:18px;padding:28px 32px;font-size:26px;color:var(--notice-ink);line-height:1.6}
.cover .foot{position:absolute;left:56px;bottom:70px;font-size:22px;color:var(--muted)}
.pagehead{flex:none;display:flex;align-items:baseline;justify-content:space-between;border-bottom:3px solid var(--accent-deep);padding-bottom:14px;margin-bottom:18px}
.pagehead h2{font-size:48px;font-weight:800;color:var(--ink-strong);letter-spacing:1px}
.pagehead .date{font-size:24px;color:var(--muted)}
/* E154 对齐线上新品预告模块：7 个工作日列，卡片紧凑自适应内容 */
.lanes{flex:1;min-height:0;display:grid;
  grid-template-columns:repeat(var(--cols),minmax(0,1fr));
  grid-template-rows:52px repeat(var(--rows),auto);
  gap:8px;align-content:center;align-items:start}
.lane-hd{min-width:0;font-size:15px;font-weight:800;color:var(--ink-strong);background:var(--accent-soft);border-radius:8px 8px 0 0;
  border-top:5px solid var(--accent);padding:6px 2px;text-align:center;letter-spacing:0;display:flex;flex-direction:column;justify-content:center}
.lane-hd .hd-top{display:flex;align-items:center;justify-content:center;gap:3px;white-space:nowrap;line-height:1.2}
.lane-hd .cnt{display:block;font-size:12px;color:var(--ink-soft);font-weight:600;margin-top:2px;line-height:1.2}
.lane-hd.today{background:var(--accent-deep);color:var(--paper);border-top-color:#2F596C}
.lane-hd.today .cnt{color:#E8F1F4}
.lane-hd .today-tag{display:inline-block;background:var(--tag);color:var(--tag-ink);font-size:11px;font-weight:800;
  border-radius:4px;padding:0 4px;letter-spacing:0}
.card{min-width:0;background:var(--paper);border:1.5px solid var(--line);border-radius:9px;padding:9px 7px;
  border-left:5px solid var(--c,var(--accent));display:flex;flex-direction:column;gap:5px}
.card .top{display:flex;align-items:flex-start;gap:4px}
.card .nm{flex:1;min-width:0;font-size:15px;font-weight:700;color:var(--ink-strong);line-height:1.32;overflow-wrap:break-word;word-break:normal}
.card .rk{flex:none;font-family:ui-monospace,Menlo,monospace;font-size:11px;font-weight:700;color:var(--accent-deep);background:var(--paper-2);border-radius:4px;padding:0 4px;white-space:nowrap}
.card .meta{font-size:12px;color:var(--ink-soft);line-height:1.35;display:flex;gap:3px;white-space:nowrap}
.card .meta .k{color:var(--muted);flex:none}
.card .meta .v{color:var(--ink-strong);font-weight:700;overflow:hidden;text-overflow:ellipsis}
.card-empty{background:transparent}
.card-none{min-width:0;border:1.5px dashed var(--line);border-radius:9px;background:var(--paper-2);align-self:stretch;
  display:flex;align-items:center;justify-content:center;color:var(--muted);font-size:12px;min-height:64px}
/* E152 下半段：攻略收拢贴底、内部无空白 */
.guide{flex:none;background:var(--paper);border:2px solid var(--line);border-radius:16px;
  margin-top:18px;padding:18px 24px 16px;display:flex;flex-direction:column;gap:10px}
.guide h3{font-size:32px;font-weight:800;color:var(--ink-strong);display:flex;align-items:center;gap:12px;flex:none}
.guide h3 .tag{font-size:15px;font-weight:700;color:var(--paper);background:var(--accent-deep);border-radius:6px;padding:4px 10px;letter-spacing:1px}
.guide .notice{flex:none;background:var(--notice);border:2px solid var(--notice-line);border-radius:10px;padding:10px 14px;
  font-size:19px;color:var(--notice-ink);line-height:1.45}
.guide .cols{flex:none;display:flex;gap:16px}
.guide .col{flex:1;min-width:0;background:var(--paper-2);border-radius:12px;padding:14px 18px;display:flex;flex-direction:column}
.guide .col.buy{flex:1.25}
.guide .col h4{font-size:24px;font-weight:800;color:var(--accent-deep);margin-bottom:10px;display:flex;align-items:center;gap:8px}
.guide .col h4:before{content:"";width:6px;height:22px;background:var(--accent);border-radius:3px}
.guide .step{display:flex;align-items:flex-start;gap:10px;font-size:19px;color:var(--ink);line-height:1.4;margin-bottom:10px}
.guide .step .n{flex:none;width:27px;height:27px;border-radius:50%;background:var(--accent-deep);color:var(--paper);
  font-size:15px;font-weight:800;display:flex;align-items:center;justify-content:center}
.guide .step b{color:var(--ink-strong)}
.guide .col.buy h4{color:var(--warm-deep)}
.guide .col.buy h4:before{background:var(--warm)}
.guide .col.buy .step .n{background:var(--warm-deep)}
.guide .col.buy .step{margin-bottom:9px}
.warn{flex:none;text-align:center;font-size:18px;color:var(--muted);margin-top:10px}
"""


def render_html_cover(date_cn, count, org_count, day_range):
    cards = (
        f'<div class="kicker">银行理财 · 新品速览</div>'
        f'<h1>本周<em>新品</em><br>预告清单</h1>'
        f'<div class="date">{html.escape(date_cn)} · {html.escape(day_range)}</div>'
        f'<div class="stats">'
        f'<div class="stat"><div class="n">{count}</div><div class="l">只在售新品</div></div>'
        f'<div class="stat"><div class="n">{org_count}</div><div class="l">发行机构</div></div>'
        f'<div class="stat"><div class="n">3:4</div><div class="l">竖版·手机友好</div></div>'
        f'</div>'
        f'<div class="tip">数据来自各银行官网公告与销售文件要素表，仅作信息汇总；'
        f'理财非存款，投资须谨慎，请以产品说明书为准。</div>'
        f'<div class="foot">翻页查看全部新品 →</div>'
    )
    return f"<!doctype html><html><head><meta charset=utf-8><style>{CSS}</style></head><body class='cover'><div class='brand'>WEALTH DASHBOARD</div>{cards}</body></html>"


def render_html_page(lane_rows, date_cn, total_count, today=""):
    """E154 横向泳道页：lane_rows = [(募集起始日, [产品...]), ...]，含空日期列。
    逐列对齐线上「新品预告」模块：列头=募集日，卡片显示募集区间与成立日，卡片高度随内容自适应；
    今日列头加亮标「今日」；下半段为抢购建议流程图。"""
    # E150 莫兰迪低饱和色：雾蓝/灰绿/灰粉/灰紫/暖褐/青灰/燕麦
    colors = ["var(--accent)", "#9BAF9B", "#C2A79A", "#A79BB0", "#B49C8E", "#8FA9A6", "#C0B49A"]
    max_rows = max((len(items) for _, items in lane_rows), default=0)
    header_html = []
    for col, (day, items) in enumerate(lane_rows, 1):
        day_label = lane_day_label(day)
        is_today = bool(today) and day == today
        badge = '<span class="today-tag">今日</span>' if is_today else ""
        header_html.append(
            f'<div class="lane-hd{" today" if is_today else ""}" style="grid-column:{col};grid-row:1">'
            f'<div class="hd-top">{html.escape(day_label)}{badge}</div></div>'
        )
    cell_html = []
    ci = 0
    for row in range(max_rows):
        for col, (_, items) in enumerate(lane_rows, 1):
            if not items:
                # E154：空列只画一个贯通全列的「无新品」占位，不重复画多行
                if row == 0:
                    cell_html.append(
                        f'<div class="card-none" style="grid-column:{col};grid-row:2 / span {max_rows}">无新品</div>'
                    )
                continue
            if row >= len(items):
                continue
            p = items[row]
            color = colors[ci % len(colors)]
            ci += 1
            nm = html.escape(short_label(p))  # E147：与网页新品卡片简称完全一致
            rk = html.escape(p.get("risk") or "")
            s = p.get("raiseStart") or ""
            e = p.get("raiseEnd") or ""
            span = "—"
            if s:
                span = md_day(s) + (f"→{md_day(e)}" if e and e != s else "")
            est = md_day(p["establish"]) if p.get("establish") else "—"
            cell_html.append(
                f'<div class="card" style="--c:{color};grid-column:{col};grid-row:{row + 2}">'
                f'<div class="top"><span class="nm">{nm}</span>'
                f'{"<span class=rk>" + rk + "</span>" if rk else ""}</div>'
                f'<div class="meta"><span class="k">募集</span><span class="v">{html.escape(span)}</span></div>'
                f'<div class="meta"><span class="k">成立</span><span class="v">{html.escape(est)}</span></div>'
                f'</div>'
            )
    guide = (
        '<div class="guide">'
        '<h3>抢购攻略</h3>'
        '<div class="notice">⚠ 仅当日新品可搜 · 9点前买入无效 · 余额只留购买金额（余款可暂存龙钱宝）</div>'
        '<div class="cols">'
        '<div class="col"><h4>抢前准备</h4>'
        '<div class="step"><span class="n">1</span><div>建行APP理财产品→<b>搜索关键字</b></div></div>'
        '<div class="step"><span class="n">2</span><div>收益率按<b>降序</b>排列</div></div>'
        '<div class="step"><span class="n">3</span><div>选中产品 → <b>加入关注</b></div></div>'
        '<div class="step"><span class="n">4</span><div>临近9点，打开<b>悬浮闹钟</b></div></div>'
        '</div>'
        '<div class="col buy"><h4>9:00 抢购</h4>'
        '<div class="step"><span class="n">5</span><div>打开「我的关注」，闹钟跳 9:00 <b>进入产品页购买</b></div></div>'
        '<div class="step"><span class="n">6</span><div><b>全部买入</b>→连点确定→【<b>资金冻结</b>】即成功</div></div>'
        '<div class="step"><span class="n">7</span><div>想取消交易：回<b>持仓页</b>撤销</div></div>'
        '</div></div></div>'
    )
    body = (
        f'<div class="pagehead"><h2>建行新品 · {total_count} 只在售</h2></div>'
        f'<div class="lanes" style="--cols:{len(lane_rows)};--rows:{max_rows}">'
        + "".join(header_html) + "".join(cell_html) + '</div>'
        + guide
        + '<div class="warn">理财非存款 · 投资须谨慎 · 以产品说明书为准</div>'
    )
    return f"<!doctype html><html><head><meta charset=utf-8><style>{CSS}</style></head><body>{body}</body></html>"


def shoot(pages_html, out_dir, date_compact):
    """Playwright 逐页渲染并截图为 1080×1440 PNG，返回生成的文件列表。"""
    from playwright.sync_api import sync_playwright

    out_dir.mkdir(parents=True, exist_ok=True)
    made = []
    with sync_playwright() as p:
        channel = os.environ.get("PW_CHANNEL", "").strip()
        browser = p.chromium.launch(channel=channel) if channel else p.chromium.launch()
        page = browser.new_page(viewport={"width": 1080, "height": 1440}, device_scale_factor=1)
        for i, doc in enumerate(pages_html):
            page.set_content(doc, wait_until="load")
            page.wait_for_timeout(250)
            name = f"xhs-{date_compact}-{i+1:02d}.png"
            path = out_dir / name
            page.screenshot(path=str(path), full_page=False)
            made.append(path)
            print("saved", path, path.stat().st_size, "bytes", flush=True)
        browser.close()
    return made


def compose_note(products, image_urls, base_date):
    date_cn = datetime.strptime(base_date, "%Y-%m-%d").strftime("%m月%d日")
    # E146：标题改「建行理财新品速览」
    title = f"{date_cn}建行理财新品速览｜{len(products)}只在售"
    lines = [
        f"# {title}",
        "",
    ]
    # E154：正文按募集起始日分段（非空段，与图片泳道一致），段内用简称
    shown = products[:BODY_ITEM_LIMIT]
    seg_count = 0
    for day, day_items in group_lanes(shown):
        if seg_count:
            lines.append("")
        lines.append(f"【{lane_day_label(day)}】")
        seg_count += 1
        for p in day_items:
            # E147：简称已带机构前缀（与网页一致），不再额外加【机构】标签
            bits = [short_label(p)]
            if p.get("risk"):
                bits.append(p["risk"])
            q = quota_text(p)
            if q:
                bits.append(f"额度{q}")
            lines.append(" · ".join(bits))
    if len(products) > BODY_ITEM_LIMIT:
        lines.append(f"…… 另有 {len(products) - BODY_ITEM_LIMIT} 只见图片")
    lines += [
        "",
        "【抢购攻略】",
        "⚠ 仅当日新品可搜 · 9点前买入无效 · 余额只留购买金额（余款可暂存龙钱宝）",
        "抢前准备：",
        "1 建行APP理财产品→搜索关键字",
        "2 收益率降序排列",
        "3 选中产品→加入关注",
        "4 临近9点打开悬浮闹钟",
        "9:00 抢购：",
        "5 打开「我的关注」，9:00 进入产品页购买",
        "6 全部买入→连点确定→【资金冻结】即成功",
        "7 撤销：回持仓页操作",
        "",
        "💡 理财非存款，投资须谨慎；以产品说明书为准，不构成投资建议。",
        "",
        "#银行理财 #理财新品 #新品预告 #稳健理财 #低风险理财 #存钱打卡 #理财日记",
        "",
    ]
    if image_urls:
        lines.append("竖版配图（保存后随笔记发布）：")
        for i, u in enumerate(image_urls, 1):
            lines.append(f"{i}. {u}")
    return title, "\n".join(lines)


def already_done(date_compact, expected):
    if not NOTE.exists() or not META.exists():
        return False
    try:
        meta = json.loads(META.read_text(encoding="utf-8"))
    except ValueError:
        return False
    if meta.get("asOf") != date_compact:
        return False
    return all((OUT_DIR / n).exists() for n in expected)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="忽略当日幂等，强制重新生成")
    ap.add_argument("--no-upload", action="store_true", help="只落本地，不上传图床")
    ap.add_argument("--asof", default="", help="基准日期 YYYY-MM-DD（本地验证/补跑用；默认北京时间当天）")
    args = ap.parse_args()

    if is_night_run():
        print("夜间轮次：跳过小红书图文生成（早间轮次执行）", file=sys.stderr)
        return 0

    base_date = args.asof or today_str()
    products = load_products(base_date)
    if not products:
        print("无未成立新品，跳过小红书图文生成", file=sys.stderr)
        return 0

    date_compact = base_date.replace("-", "")
    # E154：图片泳道逐列对齐线上新品预告模块（含空日期列）；文案仍只分段非空的募集日
    lane_rows = full_window_lanes(products, base_date)
    total_pages = 1

    def expected_names():
        return [f"xhs-{date_compact}-01.png"]

    if not args.force and already_done(date_compact, expected_names()):
        print(f"当日 {date_compact} 小红书图文已生成，跳过（--force 强制）", file=sys.stderr)
        return 0

    date_cn = datetime.strptime(base_date, "%Y-%m-%d").strftime("%Y年%m月%d日")

    docs = [render_html_page(lane_rows, date_cn, len(products), today=base_date)]
    made = shoot(docs, OUT_DIR, date_compact)

    # 图床上传（失败不阻断）：只上传图片，拿直链
    urls = []
    if not args.no_upload:
        try:
            sys.path.insert(0, str(DAILY))
            from img_host import upload_self
            for p in made:
                u = upload_self(p)
                if u:
                    urls.append(u)
        except Exception as exc:  # noqa: BLE001
            print("图床上传异常（图仍落本地）：", exc, file=sys.stderr)

    title, body = compose_note(products, urls, base_date)
    NOTE.write_text(body, encoding="utf-8")
    print("saved", NOTE, len(body), "chars", flush=True)

    meta = {
        "asOf": date_compact,
        "generatedAt": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "title": title,
        "count": len(products),
        "orgCount": len({p["issuer"] for p in products if p["issuer"]}),
        "pages": total_pages,
        "images": [str(p.relative_to(ROOT)) for p in made],
        "imageUrls": urls,
    }
    META.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print("done:", title, "|", len(products), "products |", total_pages, "pages", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
