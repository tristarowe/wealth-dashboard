"""生成小红书待发布图文（E144，半自动：生成图+文案，人工在小红书 App 发布）。

2026-12-09 用户需求：新品预告抓取完成后，自动生成适合小红书的竖版 3:4 图 + 配套文案，
存入待发布目录，人工复制发布。不做账号自动化（小红书无官方发布 API，模拟登录有封号与
合规风险，2026-03 平台公告禁止全自动无人值守发布，2026-09 多渠道分发新规要求人工终审）。

设计要点：
- 输入：daily/newproducts.json（原始库 items，未成立新品）或 assets/newproducts.js 兜底；
  与 notify.py 的 fallback_groups 同源，只保留未成立（establish >= 今天）的产品。
- 图片：Playwright 渲染内嵌 HTML，视口 1080×1440（3:4），中文字体走系统栈；
  产品多时自动分页，每页固定 3:4，生成 01/02… 多张；首图为封面（标题+日期+数量+提示）。
  2026-12-09 E145：内容页改「泳道模式」——按募集起始日分泳道，只列有新品的日子（剔除空日期），
  产品名一律用官网全称（name 字段），与看板新品泳道口径一致。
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
    out = []
    for p in items:
        if (p.get("establish") or "") < today:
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
    s = re.sub(r"[\u4e00-\u9fa5]{2,6}[·•\-－—]", "", s)
    s = re.sub(r"最短持有期|最低持有期|最短持有|最低持有|持有期|固定收益类|固收类|增强型|增强类|理财产品|理财计划", "", s)
    s = re.sub(r"固收稳利|增利稳健|固收增利|固收增强|固收精选|固收添益|固收", "", s)
    s = re.sub(r"产品(?=第\d+期|$)", "", s)
    s = re.sub(r"按日开放式|按日开放", "日开", s)
    s = re.sub(r"现金管理类产品|现金管理类", "现金管理", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    org = org_short(p.get("issuer"))
    if org and not s.startswith(org):
        s = org + s
    m = re.search(r"(\d+)\s*天\s*(?:持有期|最低持有|持有)|(?:最短持有|最低持有)\s*(\d+)\s*天", str(p.get("name") or ""))
    term = (m.group(1) or m.group(2)) if m else None
    if term and not re.search(r"\d+\s*天", s):
        s += term + "天"
    return s or "—"


def short_label(p):
    """卡片上的产品名：prod_name 去掉机构前缀（机构已用彩色标签单独展示）。"""
    s = prod_name(p)
    org = org_short(p.get("issuer"))
    if org and s.startswith(org):
        s = s[len(org):]
    return s or "—"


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
    """泳道日期标题：12.07 周日。解析失败只回退原文。"""
    try:
        d = datetime.strptime(day, "%Y-%m-%d")
        return f"{d.month:02d}.{d.day:02d} 周{WD[d.weekday()]}"
    except (ValueError, TypeError):
        return day or "日期待定"


def group_lanes(products):
    """E145 泳道模式：按募集起始日分泳道，剔除无新品的日期。
    返回 [(day, [product,...]), ...]，按日期升序；产品保持入参顺序（已按名称排序）。"""
    groups = {}
    for p in products:
        day = p.get("raiseStart") or "日期待定"
        groups.setdefault(day, []).append(p)
    return sorted(groups.items(), key=lambda kv: (kv[0] == "日期待定", kv[0]))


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
*{box-sizing:border-box;margin:0;padding:0}
html,body{width:1080px;height:1440px;overflow:hidden}
body{font-family:"PingFang SC","Microsoft YaHei","Noto Sans CJK SC","Noto Sans CJK JP",sans-serif;
  background:linear-gradient(160deg,#f2f7fa 0%,#e7f0f5 55%,#dfeaf1 100%);color:#1f2933;padding:64px 72px;position:relative}
.brand{position:absolute;right:72px;top:66px;font-size:20px;letter-spacing:2px;color:#7b96a8;font-weight:600}
.cover .kicker{font-size:26px;letter-spacing:6px;color:#2878af;font-weight:700;margin-bottom:26px}
.cover h1{font-size:92px;line-height:1.14;font-weight:800;color:#16394f;letter-spacing:2px}
.cover h1 em{font-style:normal;color:#2878af}
.cover .date{font-size:34px;color:#3d5a6b;margin-top:34px;font-weight:600}
.cover .stats{display:flex;gap:20px;margin-top:56px}
.cover .stat{flex:1;background:#fff;border:2px solid #cfe0ea;border-radius:22px;padding:30px 26px;text-align:center}
.cover .stat .n{font-size:74px;font-weight:800;color:#2878af;line-height:1}
.cover .stat .l{font-size:24px;color:#6b8595;margin-top:16px}
.cover .tip{margin-top:64px;background:#fff8ea;border:2px solid #f0dcae;border-radius:18px;padding:28px 32px;font-size:26px;color:#8a6a20;line-height:1.6}
.cover .foot{position:absolute;left:72px;bottom:70px;font-size:22px;color:#93a9b6}
.pagehead{display:flex;align-items:baseline;justify-content:space-between;border-bottom:3px solid #2878af;padding-bottom:18px;margin-bottom:26px}
.pagehead h2{font-size:48px;font-weight:800;color:#16394f}
.pagehead .date{font-size:26px;color:#6b8595}
.lane{margin-bottom:22px}
.lane-hd{display:flex;align-items:center;gap:16px;margin:0 0 14px;padding:0 4px}
.lane-hd .dt{font-size:26px;font-weight:800;color:#16394f;background:#dcebf3;border-left:9px solid #2878af;
  border-radius:10px;padding:8px 18px;letter-spacing:1px}
.lane-hd .cnt{font-size:19px;color:#5d7c8c;font-weight:600}
.card{background:#fff;border:2px solid #d6e4ec;border-left:10px solid var(--c,#2878af);border-radius:16px;
  padding:15px 22px;margin-bottom:13px;min-height:116px;display:flex;flex-direction:column;justify-content:center}
.card .top{display:flex;align-items:flex-start;gap:12px}
.card .nm{font-size:24px;font-weight:700;color:#1f2933;line-height:1.32;flex:1;overflow:hidden}
.card .rk{font-family:ui-monospace,Menlo,monospace;font-size:20px;font-weight:700;color:#41606f;background:#eef4f7;border-radius:6px;padding:2px 10px;flex:none}
.card .meta{display:flex;gap:26px;margin-top:10px;font-size:20px;color:#627d8d}
.card .meta b{color:#2878af;font-weight:700}
.pagefoot{position:absolute;left:72px;right:72px;bottom:56px;display:flex;justify-content:space-between;font-size:20px;color:#93a9b6;border-top:2px solid #cfe0ea;padding-top:14px}
.warn{position:absolute;left:72px;right:72px;bottom:118px;font-size:20px;color:#a2701f;text-align:center}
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


def render_html_page(lane_rows, page_no, total_pages, date_cn):
    """E145 泳道页：lane_rows = [(日期标题, [产品...]), ...]，产品名用官网全称。"""
    colors = ["#2878af", "#1f7a4d", "#9a6700", "#6b5bb5", "#b0453a", "#2e7d7d", "#8a5a2b"]
    lane_html = []
    ci = 0
    for day_label, items in lane_rows:
        cards = []
        for p in items:
            color = colors[ci % len(colors)]
            ci += 1
            # 用户要求：产品名用全称（官网 name 字段），不再用精简展示名
            nm = html.escape(p.get("name") or p.get("short") or "—")
            rk = html.escape(p.get("risk") or "")
            quota = quota_text(p)
            raise_md = md_day(p.get("raiseStart"))
            est_md = md_day(p.get("establish"))
            metas = [f"募集 <b>{raise_md}</b>"]
            if est_md and est_md != "—":
                metas.append(f"成立 <b>{est_md}</b>")
            if quota:
                metas.append(f"额度 <b>{quota}</b>")
            cards.append(
                f'<div class="card" style="--c:{color}">'
                f'<div class="top">'
                f'<span class="nm">{nm}</span>'
                f'{"<span class=rk>" + rk + "</span>" if rk else ""}</div>'
                f'<div class="meta">{"".join("<span>" + m + "</span>" for m in metas)}</div>'
                f'</div>'
            )
        lane_html.append(
            f'<div class="lane"><div class="lane-hd"><span class="dt">{html.escape(day_label)}</span>'
            f'<span class="cnt">{len(items)} 只</span></div>'
            + "".join(cards) + '</div>'
        )
    body = (
        f'<div class="pagehead"><h2>新品预告 · 第 {page_no} 页</h2>'
        f'<span class="date">{html.escape(date_cn)} · 共 {total_pages} 页</span></div>'
        + "".join(lane_html)
        + '<div class="warn">理财非存款 · 投资须谨慎 · 以产品说明书为准</div>'
        + f'<div class="pagefoot"><span>银行理财每日收益看板</span><span>{page_no} / {total_pages}</span></div>'
    )
    return f"<!doctype html><html><head><meta charset=utf-8><style>{CSS}</style></head><body><div class='brand'>WEALTH DASHBOARD</div>{body}</body></html>"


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
    title = f"{date_cn}银行理财新品速览｜{len(products)}只在售"
    lines = [
        f"# {title}",
        "",
        "近一周银行理财新品整理，按募集起始日排序，数据来自各行官网公告与销售文件要素表。",
        "",
    ]
    shown = products[:BODY_ITEM_LIMIT]
    for p in shown:
        org = org_short(p["issuer"])
        # E145：图文与文案统一用官网全称
        bits = [f"【{org}】{p.get('name') or p.get('short') or '—'}"]
        if p.get("risk"):
            bits.append(p["risk"])
        q = quota_text(p)
        if q:
            bits.append(f"额度{q}")
        if p.get("raiseStart"):
            bits.append(f"募集{md_day(p['raiseStart'])}起")
        lines.append(" · ".join(bits))
    if len(products) > BODY_ITEM_LIMIT:
        lines.append(f"…… 另有 {len(products) - BODY_ITEM_LIMIT} 只见图片")
    lines += [
        "",
        "💡 理财非存款，投资须谨慎。风险等级、募集额度以产品说明书为准；本清单仅作信息汇总，不构成投资建议。",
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
    pages = build_pages(products)
    total_pages = len(pages) + 1  # 含封面

    def expected_names():
        return [f"xhs-{date_compact}-{i:02d}.png" for i in range(1, total_pages + 1)]

    if not args.force and already_done(date_compact, expected_names()):
        print(f"当日 {date_compact} 小红书图文已生成，跳过（--force 强制）", file=sys.stderr)
        return 0

    date_cn = datetime.strptime(base_date, "%Y-%m-%d").strftime("%Y年%m月%d日")
    starts = [p["raiseStart"] for p in products if p["raiseStart"]]
    day_range = f"{md_day(min(starts))}–{md_day(max(starts))}" if starts else date_cn
    org_count = len({p["issuer"] for p in products if p["issuer"]})

    docs = [render_html_cover(date_cn, len(products), org_count, day_range)]
    for i, page_items in enumerate(pages, 1):
        docs.append(render_html_page(page_items, i + 1, total_pages, date_cn))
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
        "orgCount": org_count,
        "pages": total_pages,
        "images": [str(p.relative_to(ROOT)) for p in made],
        "imageUrls": urls,
    }
    META.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print("done:", title, "|", len(products), "products |", total_pages, "pages", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
