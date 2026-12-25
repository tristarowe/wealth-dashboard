# -*- coding: utf-8 -*-
"""E362：生成「建行近3个月新品万收全榜」长图 + 小红书标题与文案（随早间收益看板同条推送）。

口径与唯一源：
- 样本 = daily/library.json 成立日 [asof-3个月, asof] 的产品，剔除现金管理类（xhs_heatmap.is_cash，E332 同源）。
- 展示名 = xhs_note.prod_name() = assets/dashboard.js:prodDispName()（E141/E275/E276/E347/E348/E361 同源）。
- 排序 = 今日万收降序 → 产品名称升序 → 持有期升序 → 期号升序 → 成立天数降序（复用 xhs_note 解析）。
- 今日万收 = 当日万份收益 ÷ 前一日净值；窗口列为日均万收（元/万元/日）；评分与看板同源。
- 输出：snapshots/xhs/xhs-3m-rank-YYYYMMDD.png（2x 原生 2160px 宽）、
  daily/xhs_3m_rank_note.md（小红书标题+文案）、daily/xhs_3m_rank_meta.json（推送元数据）。

用法：python daily/xhs_3m_rank.py [--asof YYYY-MM-DD] [--no-upload] [--out-dir DIR]
"""
import argparse
import html
import json
import math
import re
import statistics
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

DAILY = Path(__file__).resolve().parent
ROOT = DAILY.parent
sys.path.insert(0, str(DAILY))
import xhs_note as XN          # noqa: E402  展示名/持有期/期号唯一源
import xhs_heatmap as XH       # noqa: E402  现金管理类剔除唯一源 + months_before
sys.path.insert(0, str(ROOT / "tools"))
import exclusive_tag as ET     # noqa: E402  专享份额判定唯一源（E347/E360）

LIB = DAILY / "library.json"
META = DAILY / "xhs_3m_rank_meta.json"
NOTE = DAILY / "xhs_3m_rank_note.md"
OUT_DIR = ROOT / "snapshots" / "xhs"
BJ_TZ = timezone(timedelta(hours=8))
TAGS = ("#建行理财 #银行理财 #理财收益 #稳健理财 #理财日记 #新品测评 "
        "#银行理财测评 #低波理财 #理财攻略 #存款平替")


def parse(d):
    return date.fromisoformat(d)


def clamp(x, a, b):
    return max(a, min(b, x))


def fmt(v, d=2):
    if v is None:
        return "—"
    return ("+" if v > 0 else "") + f"{v:.{d}f}"


# E364：榜图里的专享/代工后缀适当减写（只影响本图展示名，不改全站展示名/权威标签）。
_TAG_TAIL_RE = re.compile(r"(?:专享|优享|专属|尊享|专项)$")
_TAG_PAREN_RE = re.compile(r"（([^（）]{1,16}?)）$")
_SHORT_TAGS = {
    "代工优享": "代工", "代工专享": "代工", "代工专项": "代工",
    "房贷专享": "房贷", "房贷专项": "房贷",
    "喜财优享": "喜财", "低波优享": "低波", "打新专享": "打新",
    "数字人民币专享": "数币", "手机银行专享": "手机银行",
    "私行专享": "私行", "机构专享": "机构", "医护优享": "医护",
    "区域优享": "区域", "新春优享": "新春", "银发优享": "银发",
}


def short_tag(tag):
    """专享/优享/专项后缀减写：代工优享/代工专项→代工，数字人民币专享→数币。"""
    t = str(tag or "").strip()
    if not t:
        return ""
    if t in _SHORT_TAGS:
        return _SHORT_TAGS[t]
    base = _TAG_TAIL_RE.sub("", t).strip()
    return base or t


def short_name(name):
    """把展示名末尾括号里的专享/优享/专项标签减写；非专享括号原样保留。"""
    s = str(name or "")
    m = _TAG_PAREN_RE.search(s)
    if not m:
        return s
    tag = m.group(1)
    if not _TAG_TAIL_RE.search(tag):
        return s
    return "%s（%s）" % (s[:m.start()], short_tag(tag))


def base_name(name):
    """剥离末尾专享/优享/专项括号后缀，用于判断是否有同款普通份额可替换。"""
    s = str(name or "")
    m = _TAG_PAREN_RE.search(s)
    if m and _TAG_TAIL_RE.search(m.group(1)):
        return s[:m.start()]
    return s


def num_html(v, d=2, sign=True):
    """小数点对齐：整数/符号右对齐定宽 + 小数左对齐定宽。"""
    if v is None:
        return '<span class="num"><span class="ni dim">—</span><span class="nd"></span></span>'
    s = fmt(v, d) if sign else f"{v:.{d}f}"
    i, dec = s.split(".", 1) if "." in s else (s, "")
    return f'<span class="num"><span class="ni">{html.escape(i)}</span><span class="nd">.{html.escape(dec)}</span></span>'


def heat(v):
    if v is None:
        return ("#f4f7f9", "#b2c0ca")
    if v < 0:
        return ("#fdebe1", "#d4673a")
    if v >= 4:
        return ("#4b9fd4", "#ffffff")
    if v >= 3:
        return ("#74b9e2", "#ffffff")
    if v >= 2:
        return ("#a2d2ee", "#0d4a72")
    if v >= 1:
        return ("#c8e4f5", "#0d4a72")
    if v >= 0.5:
        return ("#e2eff8", "#125782")
    return ("#eef5fa", "#3a6d8f")


def heat_text(v):
    return "#d4673a" if v is not None and v < 0 else "#0e5a8a"


def fmt_score(s):
    return f"{s:.1f}" if s is not None else "—"


def score_style(s):
    if s is None:
        return ("#eff3f6", "#8fa0ab")
    if s >= 8:
        return ("#fdf3d6", "#b07d00")
    if s >= 6:
        return ("#fdebdc", "#c25e14")
    if s >= 4:
        return ("#f6ece3", "#93623a")
    if s >= 2:
        return ("#ebe6e2", "#5c4a3d")
    return ("#dcf5ec", "#00845e")


def spark(vals, w=72, h=24, color=None):
    """近14日万份收益迷你折线：相对走势，零轴虚线。"""
    pts = [v for v in vals if v is not None]
    if len(pts) < 2:
        return (f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}">'
                f'<line x1="2" y1="{h/2}" x2="{w-2}" y2="{h/2}" stroke="#d8e3ea" stroke-width="1.2"/></svg>')
    lo, hi = min(pts + [0]), max(pts + [0])
    if hi - lo < 1e-6:
        hi = lo + 1
    pad = 3

    def xy(i, v):
        x = pad + (w - 2 * pad) * i / (len(pts) - 1)
        y = h - pad - (v - lo) / (hi - lo) * (h - 2 * pad)
        return x, y

    cs = color or ("#d4673a" if pts[-1] < 0 else "#2878af")
    poly = " ".join(f"{xy(i, v)[0]:.1f},{xy(i, v)[1]:.1f}" for i, v in enumerate(pts))
    area = f"{pad},{h-pad} " + poly + f" {w-pad},{h-pad}"
    zy = h - pad - (0 - lo) / (hi - lo) * (h - 2 * pad)
    return (f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}">'
            f'<polygon points="{area}" fill="{cs}" opacity="0.10"/>'
            f'<line x1="2" y1="{zy:.1f}" x2="{w-2}" y2="{zy:.1f}" stroke="#c9d7e0" stroke-width="1" stroke-dasharray="2 2"/>'
            f'<polyline points="{poly}" fill="none" stroke="{cs}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>'
            f'<circle cx="{xy(len(pts)-1, pts[-1])[0]:.1f}" cy="{xy(len(pts)-1, pts[-1])[1]:.1f}" r="2.6" fill="{cs}"/></svg>')


def book_icon(size=24):
    """E344 收益矩阵同款纯矢量书本（禁 emoji）。"""
    w = round(size * 0.78, 2)
    pad, page_h = 1.6, 2.8
    return (f'<svg width="{w}" height="{size}" viewBox="0 0 {w} {size}" fill="none">'
            f'<rect x="0" y="0" width="{w}" height="{size}" rx="2" fill="#261a1a"/>'
            f'<rect x="{pad}" y="{pad}" width="{round(w-2*pad,2)}" height="{round(size-2*pad-page_h,2)}" fill="#e02026"/>'
            f'<rect x="{pad}" y="{round(size-pad-page_h,2)}" width="{round(w-2*pad,2)}" height="{page_h}" fill="#ffffff"/>'
            f'</svg>')


def calc(p):
    dates, nav, per10k = p.get("dates") or [], p.get("nav") or [], p.get("per10k") or []
    n = len(dates)
    if n < 2:
        return None
    latest, incep = parse(dates[-1]), parse(dates[0])
    days = (latest - incep).days
    if days <= 0 or not nav[0]:
        return None
    since_ann = (nav[-1] / nav[0] - 1) * 365 / days * 100
    prev_nav = nav[-2]
    last_per = per10k[-1] if len(per10k) == n else None
    today_per = (last_per / prev_nav if last_per is not None
                 else (nav[-1] - prev_nav) / prev_nav * 10000) if prev_nav and prev_nav > 0 else None
    windows = []
    for w in (7, 14, 30, 60, 90):
        target = latest.toordinal() - w
        idx = -1
        for i, d in enumerate(dates):
            if parse(d).toordinal() <= target:
                idx = i
        if idx < 0:
            windows.append(None)
            continue
        span = (latest - parse(dates[idx])).days
        ret = nav[-1] / nav[idx] - 1
        windows.append({"per": ret * 10000 / span, "ann": ret * 365 / span * 100})
    return {"latestDate": dates[-1], "sinceAnn": since_ann, "todayPer": today_per, "windows": windows}


def blended_ann(m):
    s, wsum = 0, 0
    for w, i in ((0.4, 0), (0.35, 1), (0.25, 2)):
        a = m["windows"][i]["ann"] if m and i < len(m["windows"]) and m["windows"][i] else None
        if a is None:
            continue
        s += a * w
        wsum += w
    return s / wsum if wsum > 0 else None


def score_for(m, p, peer_avg):
    a_perf = blended_ann(m)
    if a_perf is None:
        return None
    market = clamp((a_perf - 1.5) / (4.0 - 1.5) * 10, 0, 10)
    peer = clamp(((a_perf - peer_avg) + 1) / 2 * 10, 0, 10)
    nav = p.get("nav") or []
    rets = [(nav[i] / nav[i - 1] - 1) * 100 for i in range(max(1, len(nav) - 30), len(nav))
            if nav[i - 1] > 0 and nav[i] > 0]
    stab = clamp((1 - statistics.pstdev(rets) / 0.10) * 10, 0, 10) if len(rets) >= 10 else 5
    recent = [v for v in (p.get("per10k") or [])[-30:] if v is not None]
    if len(recent) >= 10:
        h = len(recent) // 2
        trend = clamp(5 + (statistics.mean(recent[-h:]) - statistics.mean(recent[:h])) * 2.5, 0, 10)
    else:
        trend = 5
    return round(clamp(market * 0.5 + peer * 0.2 + stab * 0.2 + trend * 0.1, 1, 10), 1)


def collect(asof):
    lib = json.loads(LIB.read_text(encoding="utf-8"))
    lo = XH.months_before(asof, 3).isoformat()
    hi = asof.isoformat()
    all_blend = []
    for p in lib.get("items") or []:
        m = calc(p)
        if m:
            b = blended_ann(m)
            if b is not None:
                all_blend.append(b)
    peer_avg = statistics.mean(all_blend) if all_blend else 2.0

    # E364：先收集窗口内有普通份额（非专享/代工）的产品主体名，供「是否已有普通份额替换」判断。
    normal_bases = set()
    for p in lib.get("items") or []:
        inc = p.get("inception") or ""
        if not (lo <= inc <= hi) or XH.is_cash(p):
            continue
        if ET.exclusive_tag_of(p):
            continue
        normal_bases.add(base_name(XN.prod_name(p)))

    rows, n_total, n_cash, n_excl, n_incl = [], 0, 0, 0, 0
    for p in lib.get("items") or []:
        inc = p.get("inception") or ""
        if not (lo <= inc <= hi):
            continue
        n_total += 1
        if XH.is_cash(p):
            n_cash += 1
            continue
        disp = XN.prod_name(p)
        # E363（已被 E364 覆盖）：原来对专享份额整只剔除，现废止。
        # E364：有同款普通份额可替换时才剔除专享样本；没有普通份额替换就保留，
        # 并在本图展示名里把「代工优享/代工专项」等后缀减写（代工/房贷/低波…）。
        if ET.exclusive_tag_of(p):
            if base_name(disp) in normal_bases:
                n_excl += 1
                continue
            n_incl += 1
            disp = short_name(disp)
        m = calc(p)
        if not m:
            continue
        notice = p.get("noticeTitle") or ""
        days = (asof - parse(inc)).days
        rows.append({
            "name": disp,
            "days": days,
            "holdDays": XN.hold_period_days({"name": disp, "noticeTitle": notice}),
            "issueNo": XN.issue_number({"name": disp}),
            "todayPer": m["todayPer"],
            "w": [None if x is None else x["per"] for x in m["windows"]],
            "sincePer": m["sinceAnn"] / 3.65 if m["sinceAnn"] is not None else None,
            "score": score_for(m, p, peer_avg),
            "spark": [v for v in (p.get("per10k") or [])[-14:] if v is not None],
            "regCode": p.get("regCode") or "",
        })

    def sort_key(r):
        tp = r["todayPer"] if r["todayPer"] is not None else -999
        h = r["holdDays"]
        return (-tp, r["name"], h is None, h if h is not None else 0, r["issueNo"], -r["days"])

    rows.sort(key=sort_key)
    for i, r in enumerate(rows, 1):
        r["no"] = i
    return {
        "asOf": hi, "peerAvg": peer_avg, "totalInWindow": n_total, "cashExcluded": n_cash,
        "exclusiveExcluded": n_excl, "exclusiveIncluded": n_incl,
        "sample": n_total - n_cash - n_excl,
        "ranked": len(rows), "pending": n_total - n_cash - n_excl - len(rows),
        "rows": rows,
    }


CSS = """
:root{--ink:#172530;--sub:#5d6b76;--blue:#2878af;--deep:#0e4a72;--line:#dfe8ee;--bg:#f6f9fb;--card:#fff}
*{box-sizing:border-box}
body{margin:0;background:#e9eff3;color:var(--ink);font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
.sheet{width:1080px;margin:0 auto 28px;background:var(--bg);position:relative;overflow:hidden}
.wm-big{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%) rotate(-20deg);font-size:200px;font-weight:900;letter-spacing:2px;line-height:1;color:rgba(14,74,114,.045);white-space:nowrap;pointer-events:none;user-select:none;z-index:50}
.hd{padding:34px 36px 20px;background:linear-gradient(180deg,#eef6fb 0%,#f6f9fb 100%)}
.from{position:absolute;right:36px;top:32px;font-size:17px;color:#9aa9b4;letter-spacing:.4px}
h1{margin:0;font-size:44px;line-height:1.22;color:var(--deep);letter-spacing:-.5px}
h1 em{font-style:normal;color:var(--blue)}
.sub{font-size:20px;color:var(--sub);margin-top:10px}
.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;padding:0 36px 18px}
.kpi{background:#fff;border:1px solid var(--line);border-radius:14px;padding:14px 16px}
.kpi .k{font-size:16px;color:var(--sub)}
.kpi .v{font-size:34px;font-weight:800;color:var(--blue);font-variant-numeric:tabular-nums;line-height:1.25}
.kpi .v small{font-size:16px;font-weight:500;color:var(--sub);margin-left:3px}
.sec{margin:6px 36px 18px;font-size:22px;font-weight:800;color:var(--deep);display:flex;align-items:center;gap:10px}
.sec::before{content:"";width:5px;height:22px;border-radius:3px;background:var(--blue)}
.sec span{font-size:16px;font-weight:500;color:var(--sub)}
.wm{display:flex;align-items:center;justify-content:center;gap:8px;padding:8px 0 12px;font-size:20px;font-weight:700;color:#5b6c78}
.wm svg{vertical-align:middle}
.foot{text-align:center;font-size:16px;color:#97a6b0;padding:4px 0 24px;letter-spacing:.4px}
.tnum{font-variant-numeric:tabular-nums}
.num{display:inline-flex;align-items:baseline;font-variant-numeric:tabular-nums;white-space:nowrap}
.num .ni{display:inline-block;text-align:right;width:2.1em}
.num .nd{display:inline-block;text-align:left;width:1.3em}
.sc{display:inline-block;min-width:44px;text-align:center;padding:2px 6px;border-radius:8px;font-size:16px;font-weight:800;font-variant-numeric:tabular-nums}
.sc .num .ni{width:1.1em}.sc .num .nd{width:1.15em}
.a-hd{display:flex;align-items:flex-start;justify-content:space-between;gap:20px}
.a-hd .from{position:static;flex:none;padding-top:6px;white-space:nowrap}
.a-hd h1{font-size:40px;white-space:nowrap}
.a-legend{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin:0 36px 14px;font-size:15px;color:var(--sub)}
.a-legend .sw{width:22px;height:13px}
.sw{display:inline-block;width:26px;height:14px;border-radius:4px;vertical-align:middle;margin-right:4px}
.negsw{background:#ffe6e3;border:1px solid #f3b7b1}
.podium{display:grid;grid-template-columns:repeat(3,1fr);margin:0 36px 14px;background:#fff;border:1px solid var(--line);border-radius:16px;overflow:hidden}
.podium .col{padding:12px 16px 12px;border-right:1px solid #e5eef3;display:flex;flex-direction:column;min-width:0}
.podium .col:last-child{border-right:none}
.podium .col.top1{background:linear-gradient(180deg,#edf7fd,#fff 46%)}
.podium .r1{display:flex;align-items:center;justify-content:space-between;height:26px}
.podium .rank{font-size:15px;font-weight:900;color:#fff;background:#2878af;padding:3px 11px;border-radius:8px;letter-spacing:.6px}
.podium .col.top1 .rank{background:#0e5a8a}
.podium .main{display:block;min-height:0}
.podium .nm{font-size:20px;font-weight:800;line-height:1.3;height:27px;overflow:hidden;color:var(--deep);white-space:nowrap;text-overflow:ellipsis}
.podium .row2{display:flex;align-items:flex-end;justify-content:space-between;gap:8px;margin-top:4px;min-height:44px}
.podium .left{flex:1;min-width:0;padding-bottom:5px}
.podium .age{font-size:13px;color:var(--sub);white-space:nowrap}
.podium .right{flex:none;text-align:right;min-width:124px}
.podium .big{font-size:34px;font-weight:900;line-height:1.06;font-variant-numeric:tabular-nums;white-space:nowrap}
.podium .big .ni{width:2.1em}.podium .big .nd{width:1.35em}
.podium .big small{display:block;font-size:13px;font-weight:500;color:var(--sub);margin-top:3px}
.podium .mini{display:grid;grid-template-columns:repeat(3,1fr) 1.15fr;gap:4px;margin-top:8px;padding-top:8px;border-top:1px solid #e8eff3}
.podium .mini div{text-align:center;font-size:13px;color:var(--sub);white-space:nowrap}
.podium .mini div b{display:block;font-size:16px;color:#25475c;font-weight:600;margin-top:2px;font-variant-numeric:tabular-nums}
.podium .mini div b.neg{color:#d9221a;font-weight:400}
.podium .mini .num .ni{width:1.5em}.podium .mini .num .nd{width:1.25em}
.podium .mini .sp{display:block;line-height:0;margin-top:4px}
.hist{display:flex;align-items:stretch;gap:18px;height:118px;background:#fff;border:1px solid var(--line);border-radius:14px;padding:14px 22px;margin:0 36px 14px}
.hcol{flex:1;display:flex;flex-direction:column;align-items:center;height:100%}
.hbarwrap{flex:1;min-height:0;width:100%;display:flex;align-items:flex-end;justify-content:center;border-bottom:1px solid #dfe8ee}
.hbar{width:100%;max-width:120px;border-radius:6px 6px 2px 2px;background:#a2d2ee}
.hbar.b4{background:#4b9fd4}.hbar.b3{background:#74b9e2}.hbar.b2{background:#a2d2ee}.hbar.b1{background:#d8ebf7}
.hnum{font-size:19px;font-weight:800;color:var(--deep);margin-bottom:4px}
.hlab{font-size:15px;color:var(--sub);margin-top:6px}
table{width:calc(100% - 72px);margin:0 36px;border-collapse:collapse;table-layout:fixed;background:#fff;border:1px solid var(--line);border-radius:14px;overflow:hidden}
thead th{background:#e8f3fa;color:var(--deep);font-size:17px;font-weight:800;padding:10px 4px;text-align:center;white-space:nowrap}
tbody td{padding:0 3px;border-top:1px solid #edf2f5;font-size:18px;height:48px;text-align:center;font-variant-numeric:tabular-nums;white-space:nowrap}
tbody tr:nth-child(even) td{background:#fbfdfe}
td.no{color:#9aa9b4;font-size:16px;font-weight:700}
td.nm{text-align:left;white-space:normal;font-size:16px;font-weight:600;padding-left:10px;color:#1e3442;display:flex;align-items:center;justify-content:space-between;gap:6px;position:relative}
td.nm .pn{flex:1;min-width:0;line-height:1.26}
td.nm .nmeta{flex:none;white-space:nowrap;text-align:right;align-self:center}
td.nm .age{font-size:13px;font-weight:500;color:#93a3ae}
td.nm i.new{position:absolute;top:1px;right:2px;font-style:normal;font-size:11px;font-weight:800;line-height:1.1;color:#fff;background:#d9221a;border-radius:3px;padding:1px 4px;white-space:nowrap}
.podium .meta i.new{font-style:normal;font-size:11px;font-weight:800;color:#fff;background:#d9221a;border-radius:3px;padding:1px 4px;margin-left:5px;white-space:nowrap}
td.tp{font-weight:800;font-size:19px;border-radius:6px}
td.tp .num .ni{width:1.45em}td.tp .num .nd{width:1.15em}
td.dim{color:#9fb0bc}
td.sp{line-height:0}
td.tp.neg{background:#ffe6e3 !important;color:#d9221a !important;font-weight:800}
td.neg{color:#d9221a !important;font-weight:400;background:transparent}
.pend{margin:12px 36px 12px;padding:9px 16px;background:#fff;border:1px dashed #c8d7e1;border-radius:12px;font-size:15px;color:var(--sub)}
.rule2{display:grid;grid-template-columns:1fr 1.6fr;gap:10px 18px;margin:0 36px 14px;background:#e9f4fb;border:1px solid #cbe3f1;border-radius:14px;padding:13px 18px;font-size:14px;line-height:1.62;color:#3f5868}
.rule2 b{color:var(--deep)}
.rule2 .full{grid-column:1/-1}
.rule2 .guide{font-size:13px;line-height:1.7;background:#fff;border:1px solid #d7e8f2;border-radius:8px;padding:8px 11px}
"""


def render_html(model):
    rows = model["rows"]
    asof = parse(model["asOf"])
    mmdd = asof.strftime("%m.%d")
    start = XH.months_before(asof, 3).strftime("%m-%d")
    n_all, n_cash, n_excl = model["totalInWindow"], model["cashExcluded"], model["exclusiveExcluded"]
    n_incl = model.get("exclusiveIncluded", 0)
    n_sample, n_rank, n_pending = model["sample"], model["ranked"], model["pending"]
    esc = html.escape

    p = ['<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
         '<title>建行近3个月新品排行榜</title><style>', CSS, '</style></head><body><div class="sheet">',
         '<div class="wm-big" aria-hidden="true">美美FIRE了</div>']
    p.append(f"<div class='hd a-hd'><div><h1>{mmdd}【今日万收】建行近3个月新品排行榜</h1>"
             f'<div class="sub">按今日万收降序 ｜ 含专享/代工份额（后缀简写） ｜ 已披露 {n_rank} 只</div></div>'
             '<div class="from">From 美美FIRE了</div></div>')
    p.append('<div class="kpis">'
             f'<div class="kpi"><div class="k">有效样本</div><div class="v">{n_sample}<small>只</small></div></div>'
             f'<div class="kpi"><div class="k">参与排名</div><div class="v">{n_rank}<small>只</small></div></div>'
             f'<div class="kpi"><div class="k">榜首今日万收</div><div class="v">{fmt(rows[0]["todayPer"])}<small>元</small></div></div>'
             f'<div class="kpi"><div class="k">待披露</div><div class="v">{n_pending}<small>只</small></div></div>'
             '</div>')
    p.append('<div class="a-legend"><span>色阶：</span>'
             + ''.join(f'<span><i class="sw" style="background:{heat(v)[0]}"></i>{lab}</span>' for lab, v in
                       [("＜0.5", 0.2), ("0.5–1", 0.7), ("1–2", 1.5), ("2–3", 2.5), ("≥3", 3.5)])
             + '<span><i class="sw negsw"></i>今日负值红底</span><span>窗口负值红字</span><span>折线＝近14日走势</span></div>')
    bins = [("＜0.5", sum(1 for r in rows if r["todayPer"] < 0.5), "b1"),
            ("0.5–1", sum(1 for r in rows if 0.5 <= r["todayPer"] < 1), "b2"),
            ("1–2", sum(1 for r in rows if 1 <= r["todayPer"] < 2), "b3"),
            ("≥2.0", sum(1 for r in rows if r["todayPer"] >= 2), "b4")]
    mx = max(b[1] for b in bins) or 1
    p.append('<div class="sec">今日万收分布</div>')
    p.append('<div class="hist">' + ''.join(
        f'<div class="hcol"><div class="hnum">{n} 只</div><div class="hbarwrap">'
        f'<div class="hbar {c}" style="height:{max(6, int(n / mx * 40))}px"></div></div>'
        f'<div class="hlab">{lab}</div></div>'
        for lab, n, c in bins) + '</div>')
    p.append('<div class="sec">今日万收 TOP 3</div><div class="podium">')
    for i, r in enumerate(rows[:3], 1):
        sbg, sfg = score_style(r["score"])
        col = "col top1" if i == 1 else "col"
        neg = " neg" if r["todayPer"] < 0 else ""
        big_style = "" if r["todayPer"] < 0 else ' style="color:%s"' % heat_text(r["todayPer"])
        badge = '<i class="new">新</i>' if r["days"] <= 7 else ""
        mini = ''.join(
            f'<div>{lab}<b class="{"neg" if v is not None and v < 0 else ""}">{num_html(v)}</b></div>'
            for lab, v in [("7日", r["w"][0]), ("30日", r["w"][2]), ("成立至今", r["sincePer"])])
        mini += '<div>近14日<span class="sp">%s</span></div>' % spark(
            r["spark"], 66, 20, "#d9221a" if r["todayPer"] < 0 else None)
        nm_fs = 21 if len(r["name"]) <= 10 else (19 if len(r["name"]) <= 13 else 17)
        p.append(f'<div class="{col}"><div class="r1"><span class="rank">TOP {i}</span>'
                 f'<span class="sc" style="background:{sbg};color:{sfg}">评分 {num_html(r["score"], 1, False)}</span></div>'
                 f'<div class="main"><div class="nm" style="font-size:{nm_fs}px">{esc(r["name"])}</div>'
                 f'<div class="row2"><div class="left"><div class="age">成立 {r["days"]} 天{badge}</div></div>'
                 f'<div class="right"><div class="big{neg}"{big_style}>{num_html(r["todayPer"])}<small>元/万</small></div></div></div></div>'
                 f'<div class="mini">{mini}</div></div>')
    p.append('</div>')
    p.append(f'<div class="sec">全量明细 4–{n_rank} 名</div>')
    p.append('<table><colgroup>'
             '<col style="width:48px"><col style="width:290px"><col style="width:82px">'
             '<col style="width:74px"><col style="width:74px"><col style="width:74px">'
             '<col style="width:74px"><col style="width:74px"><col style="width:82px">'
             '<col style="width:76px"><col style="width:60px"></colgroup>'
             '<thead><tr><th>序号</th><th style="text-align:left;padding-left:10px">产品名称</th><th>今日<br>万收</th>'
             '<th>7日</th><th>14日</th><th>30日</th><th>60日</th><th>90日</th><th>成立<br>至今</th>'
             '<th>近14日<br>走势</th><th>评分</th></tr></thead><tbody>')
    for r in rows[3:]:
        bg, fg = heat(r["todayPer"])
        sbg, sfg = score_style(r["score"])
        tp_cls = "tp neg" if r["todayPer"] < 0 else "tp"
        tp_style = ' style="background:#ffe6e3;color:#d9221a"' if r["todayPer"] < 0 else f' style="background:{bg};color:{fg}"'
        cells = ''.join(f'<td class="{"neg" if v is not None and v < 0 else ("dim" if v is None else "")}">{num_html(v)}</td>'
                        for v in r["w"])
        since_cls = "neg" if r["sincePer"] is not None and r["sincePer"] < 0 else ("dim" if r["sincePer"] is None else "")
        badge = '<i class="new">新</i>' if r["days"] <= 7 else ""
        p.append(f'<tr><td class="no">{r["no"]}</td>'
                 f'<td class="nm"><span class="pn">{esc(r["name"])}</span>'
                 f'<span class="nmeta"><span class="age">成立{r["days"]}天</span>{badge}</span></td>'
                 f'<td class="{tp_cls}"{tp_style}>{num_html(r["todayPer"])}</td>'
                 f'{cells}<td class="{since_cls}">{num_html(r["sincePer"])}</td>'
                 f'<td class="sp">{spark(r["spark"], 72, 24, "#d9221a" if r["todayPer"] < 0 else None)}</td>'
                 f'<td><span class="sc" style="background:{sbg};color:{sfg}">{num_html(r["score"], 1, False)}</span></td></tr>')
    p.append('</tbody></table>')
    p.append(f'<div class="pend">另 {n_pending} 只刚成立，仅有成立日 1.0 打底点或已披露数据不足，无当日万收与评分，不参与排名。</div>')
    excl_txt = (f'剔除 {n_excl} 只已有普通份额替换的专享份额；' if n_excl else '')
    p.append('<div class="rule2">'
             f'<div class="full"><b>口径：</b>成立 {start}～{asof.strftime("%m-%d")} 共 {n_all} 只，剔除 {n_cash} 只现金管理类后 '
             f'{n_sample} 只（含 {n_incl} 只无普通份额替换的专享/代工样本，名称后缀已简写）；{excl_txt}'
             f'{n_rank} 只已披露参与排名，{n_pending} 只待披露；7/14/30/60/90日与成立至今均为日均万收（元/万元/日）。'
             '“—”表示成立或净值记录不足该窗口：新品成立或净值记录不足 7 天时五列窗口均为“—”，但成立至今仍按成立以来净值计算。</div>'
             '<div><b>评分规则：</b>满分 10 分，赚钱能力占 50%，再结合同类比较、波动稳健与万收趋势，'
             '抑制单日冲高。<b>仅供参考，不构成投资建议。</b></div>'
             '<div class="guide"><b>评分怎么看（文字版）：</b><br>'
             '① 赚钱能力（50%）：近 7 / 14 / 30 日年化收益近端优先加权，越会赚分越高；<br>'
             '② 同类比较（20%）：比全部样本平均收益高得越多，分越高；<br>'
             '③ 波动稳健（20%）：近 30 天净值起伏越小，分越高（数据不足按中等分）；<br>'
             '④ 万收趋势（10%）：近 30 天万收后半段比前半段越高，分越高。<br>'
             '四项加权后限定在 1～10 分，单日冲高很难把总分拉高。</div></div>')
    p.append('<div class="wm">' + book_icon(24) + ' meimeifire</div>'
             '<div class="foot">理财非存款 · 投资须谨慎 · 以产品说明书为准</div>'
             '</div></body></html>')
    return "\n".join(p)


def shoot(doc, out_png):
    """2x 原生输出（E341），宽度 2160px，避免长图放大发糊。"""
    from playwright.sync_api import sync_playwright
    out_png.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel=None)
        ctx = browser.new_context(viewport={"width": 1080, "height": 1440}, device_scale_factor=2)
        pg = ctx.new_page()
        pg.set_content(doc, wait_until="load")
        pg.locator(".sheet").screenshot(path=str(out_png))
        ctx.close()
        browser.close()
    return out_png


def rank_note(model):
    """E362：自动生成该图的小红书标题 + 文案（数字全部来自当轮榜单）。"""
    rows = model["rows"]
    mmdd = parse(model["asOf"]).strftime("%m.%d")
    title = "%s【今日万收】建行近3个月新品排行榜" % mmdd
    body = [
        "📊 %s 建行近3个月成立新品，剔除现金管理类后 %d 只（含 %d 只无普通份额替换的专享/代工样本，后缀已简写）、已披露 %d 只，按今日万收排好了。" % (
            mmdd, model["sample"], model.get("exclusiveIncluded", 0), model["ranked"]),
        "",
        "🔥 今日万收 TOP 3",
    ]
    for i, r in enumerate(rows[:3], 1):
        body.append("· %d. %s：%s 元/万（成立 %d 天，评分 %s）" % (
            i, r["name"], fmt(r["todayPer"]), r["days"], fmt_score(r["score"])))
    neg = sum(1 for r in rows if r["todayPer"] < 0)
    body += [
        "",
        "💡 看榜重点：今日万收＝当日万份收益÷前一日净值，7/14/30日等列为日均万收，同量纲好比较；",
        "成立或净值记录不足 7 天的新品五列窗口会显示“—”，但成立至今仍按成立以来净值计算。",
        "评分按四项加权：赚钱能力占50%、同类比较20%、波动稳健20%、万收趋势10%，赚钱能力最重要，也能压住单日冲高。",
        "样本含 %d 只当日负值、%d 只刚成立待披露；仅作数据记录，理财非存款，仅供参考，不构成投资建议。" % (
            neg, model["pending"]),
        TAGS,
    ]
    return {"title": title, "body": "\n".join(body)}


def generate(asof=None, upload=True, out_dir=None):
    # 用北京时间当天而非 library.json:asOf：库内个别占位产品可能把 asOf 顶到未来日（如 12-28），
    # 会导致标题日期、成立天数与窗口起点整体偏移；且与 notify.rank_today() 的当天校验一致。
    asof_d = date.fromisoformat(asof) if asof else datetime.now(BJ_TZ).date()
    model = collect(asof_d)
    doc = render_html(model)
    out = Path(out_dir) if out_dir else OUT_DIR
    out.mkdir(parents=True, exist_ok=True)
    png = out / f"xhs-3m-rank-{asof_d.strftime('%Y%m%d')}.png"
    html_path = out / f"xhs-3m-rank-{asof_d.strftime('%Y%m%d')}.html"
    html_path.write_text(doc, encoding="utf-8")
    shoot(doc, png)
    note = rank_note(model)
    url = ""
    if upload:
        try:
            from img_host import upload_self
            url = upload_self(png) or ""
        except Exception as exc:  # noqa: BLE001
            print("E362 万收全榜上传异常（图仍落本地）：%s" % str(exc)[:160], file=sys.stderr)
    meta = {
        "asOf": asof_d.strftime("%Y%m%d"),
        "generatedAt": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "image": str(png.relative_to(ROOT)).replace("\\", "/"),
        "imageUrl": url,
        "sample": model["sample"],
        "ranked": model["ranked"],
        "cashExcluded": model["cashExcluded"],
        "exclusiveExcluded": model["exclusiveExcluded"],
        "exclusiveIncluded": model.get("exclusiveIncluded", 0),
        "pending": model["pending"],
        "note": note,
    }
    META.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    NOTE.write_text("标题：%s\n\n%s\n" % (note["title"], note["body"]), encoding="utf-8")
    return meta


def rank_today():
    """notify.py 取当日万收全榜 (imageUrl, note)；直链缺失时现传本地图兜底。"""
    if not META.exists():
        return None
    try:
        meta = json.loads(META.read_text(encoding="utf-8"))
    except ValueError:
        return None
    if (meta.get("asOf") or "") != datetime.now(BJ_TZ).strftime("%Y%m%d"):
        return None
    url = (meta.get("imageUrl") or "").strip()
    if not url and meta.get("image"):
        p = ROOT / str(meta["image"]).replace("\\", "/")
        if p.exists():
            try:
                from img_host import upload_self
                url = upload_self(p) or ""
            except Exception as exc:  # noqa: BLE001
                print("E362 万收全榜补传异常：%s" % str(exc)[:120], file=sys.stderr)
    return (url, meta.get("note") or {}) if url else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--asof", default="", help="基准日期 YYYY-MM-DD（默认取 library.json 的 asOf）")
    ap.add_argument("--no-upload", action="store_true", help="只落本地，不上传图床")
    ap.add_argument("--out-dir", default="", help="输出目录（默认 snapshots/xhs）")
    args = ap.parse_args()
    meta = generate(asof=args.asof or None, upload=not args.no_upload, out_dir=args.out_dir or None)
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
