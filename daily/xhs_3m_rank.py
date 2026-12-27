# -*- coding: utf-8 -*-
"""E362/E384：生成「建行近3个月新品万收全榜」长图 + 小红书标题与文案。

口径与唯一源：
- 样本 = daily/library.json 成立天数 1~90 天（含 1 天与 90 天，E385 收紧下界；E384 改按天数而非日历三个月区间）的产品，
  剔除现金管理类（xhs_heatmap.is_cash，E332 同源）。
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
import xhs_heatmap as XH       # noqa: E402  现金管理类剔除唯一源（E332 同源）
sys.path.insert(0, str(ROOT / "tools"))
import exclusive_tag as ET     # noqa: E402  专享份额判定唯一源（E347/E360）

LIB = DAILY / "library.json"
META = DAILY / "xhs_3m_rank_meta.json"
NOTE = DAILY / "xhs_3m_rank_note.md"
OUT_DIR = ROOT / "snapshots" / "xhs"
BJ_TZ = timezone(timedelta(hours=8))
TAGS = ("#建行理财 #建行新品 #理财新品 #银行理财 #高净值理财 #存钱理财 "
        "#稳健理财 #理财收益 #我的理财日记 #美美fire了")
# E369：长图保持 2x（2160 宽，超长截图内存可控）；3:4 封面与分页用 3x 原生渲染（3240×4320），
# 避免小红书对超长图整体降采样+压缩后放大发糊。
LONG_SCALE = 2
HD_SCALE = 3
PAGE_H = 1440
# E379：按真实渲染尺寸排页——明细行 47px、机构组头 34px；单页正文可用约 1318px，
# 预算取 1310px（留 8px 安全余量），单机构容量 = (1310-34)//47 = 27 行，贝莱德建信 27 行可整组同页。
PAGE_BUDGET = 1310
PAGE_ROW_H = 47
PAGE_GRP_H = 34
# E373：微信推送与快速下载用轻量 JPG（1242 宽；页面/封面 1242×1656；JPEG q82 4:4:4），
# 体积约为 3x PNG 的 1/4，微信内加载更快、ZIP 从 ~9.9MB 降到 ~3MB。
WEB_W = 1242
WEB_PAGE_H = 1656
WEB_QUALITY = 82
# E384：样本按成立天数窗口取，不再按日历三个月起止日期卡窗。
# E385：下界收紧为 1 天（成立当天不纳入），上界仍为 90 天，含两端。
MIN_AGE_DAYS = 1
MAX_AGE_DAYS = 90


def parse(d):
    return date.fromisoformat(d)


def inception_days(inc, asof):
    """E384：成立天数 = 基准日 − 成立日；成立日缺失/非法返回 None。"""
    try:
        return (asof - parse(str(inc or "")[:10])).days
    except ValueError:
        return None


def in_age_window(inc, asof):
    """E385：成立天数在 [MIN_AGE_DAYS, MAX_AGE_DAYS] = [1, 90] 内；0 天/未来/无成立日剔除。"""
    d = inception_days(inc, asof)
    return d is not None and MIN_AGE_DAYS <= d <= MAX_AGE_DAYS


def clamp(x, a, b):
    return max(a, min(b, x))


def make_cover(png, cover_png):
    """E368：从长图顶部裁出 3:4 封面（信息流缩略图不再居中截断）。"""
    from PIL import Image
    im = Image.open(png)
    cw, ch = im.size
    im.crop((0, 0, cw, min(ch, int(round(cw * 4 / 3))))).save(cover_png)
    return cover_png


def fmt(v, d=2):
    if v is None:
        return "—"
    return ("+" if v > 0 else "") + f"{v:.{d}f}"


def shown(v):
    """按展示精度（两位小数）取值：显示相等的万收，排名、色阶与分布口径保持一致。"""
    return None if v is None else float(f"{v:.2f}")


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
    rv = shown(v)
    if rv < 0:
        # E367：负数仍保持色阶底（最低档浅底）+ 亮红字体，不填红底
        return ("#eef5fa", "#f5222d")
    if rv >= 4:
        return ("#4b9fd4", "#ffffff")
    if rv >= 3:
        return ("#74b9e2", "#ffffff")
    if rv >= 2:
        return ("#a2d2ee", "#0d4a72")
    if rv >= 1:
        return ("#c8e4f5", "#0d4a72")
    if rv >= 0.5:
        return ("#e2eff8", "#125782")
    return ("#eef5fa", "#3a6d8f")


def heat_text(v):
    return "#f5222d" if v is not None and v < 0 else "#0e5a8a"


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

    cs = color or ("#f5222d" if pts[-1] < 0 else "#2878af")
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
    # E366：近3个月新品几乎不可能满 90 天，90日列长期为空（全榜仅 1 只有值）→ 剔除，宽度让给产品名称
    for w in (7, 14, 30, 60):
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
        if not in_age_window(p.get("inception") or "", asof) or XH.is_cash(p):
            continue
        if ET.exclusive_tag_of(p):
            continue
        normal_bases.add(base_name(XN.prod_name(p)))

    rows, n_total, n_cash, n_excl, n_incl = [], 0, 0, 0, 0
    for p in lib.get("items") or []:
        inc = p.get("inception") or ""
        days = inception_days(inc, asof)
        if days is None or not (MIN_AGE_DAYS <= days <= MAX_AGE_DAYS):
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
        rows.append({
            "name": disp,
            "days": days,
            "holdDays": XN.hold_period_days({"name": disp, "noticeTitle": notice}),
            "issueNo": XN.issue_number({"name": disp}),
            "todayPer": m["todayPer"],
            "navDate": m.get("latestDate") or "",
            "w": [None if x is None else x["per"] for x in m["windows"]],
            "sincePer": m["sinceAnn"] / 3.65 if m["sinceAnn"] is not None else None,
            "score": score_for(m, p, peer_avg),
            "spark": [v for v in (p.get("per10k") or [])[-14:] if v is not None],
            "regCode": p.get("regCode") or "",
            "org": p.get("orgShort") or p.get("org") or "其他",
        })

    def sort_key(r):
        # E366：按展示精度（两位小数）的今日万收降序 → 持有期升序 → 期号升序 → 成立天数升序（名称兜底）
        tp = shown(r["todayPer"]) if r["todayPer"] is not None else -999
        h = r["holdDays"]
        return (-tp, h is None, h if h is not None else 0, r["issueNo"], r["days"], r["name"])

    rows.sort(key=sort_key)
    for i, r in enumerate(rows, 1):
        r["no"] = i
    return {
        "asOf": asof.isoformat(), "minAgeDays": MIN_AGE_DAYS, "maxAgeDays": MAX_AGE_DAYS, "peerAvg": peer_avg,
        "totalInWindow": n_total, "cashExcluded": n_cash,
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
.wm-big{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%) rotate(-18deg);font-size:200px;font-weight:900;letter-spacing:4px;line-height:1;color:rgba(14,74,114,.045);-webkit-text-stroke:2px rgba(14,74,114,.05);paint-order:stroke fill;white-space:nowrap;pointer-events:none;user-select:none;z-index:50}
.hd{padding:28px 36px 14px;background:linear-gradient(180deg,#eef6fb 0%,#f6f9fb 100%)}
.from{position:absolute;right:36px;top:30px;font-size:17px;color:#9aa9b4;letter-spacing:.4px}
h1{margin:0;font-size:44px;line-height:1.22;color:var(--deep);letter-spacing:-.5px}
h1 em{font-style:normal;color:var(--blue)}
.hdiv{height:3px;border-radius:2px;margin:14px 0 10px;background:linear-gradient(90deg,#2878af 0%,#9ccbe8 58%,rgba(156,203,232,0) 100%)}
.hsub{font-size:16px;line-height:1.5;color:var(--sub);letter-spacing:.2px}
.hsub b{color:var(--deep);font-weight:700}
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
.podium{display:grid;grid-template-columns:repeat(3,1fr);margin:0 36px 14px;background:#fff;border:1px solid var(--line);border-radius:16px;overflow:hidden}
.podium .col{padding:12px 14px 12px;border-right:1px solid #e5eef3;display:flex;flex-direction:column;min-width:0}
.podium .col:last-child{border-right:none}
.podium .col.top1{background:linear-gradient(180deg,#edf7fd,#fff 48%)}
.podium .r1{display:flex;align-items:center;justify-content:space-between;height:26px}
.podium .rank{font-size:15px;font-weight:900;color:#fff;background:#2878af;padding:3px 11px;border-radius:8px;letter-spacing:.6px}
.podium .col.top1 .rank{background:#0e5a8a}
.podium .nmrow{display:flex;align-items:center;gap:4px;margin-top:8px;height:27px}
.podium .bigwrap{display:flex;flex-direction:column;align-items:flex-end;flex:none}
.podium .ndate{height:15px;font-size:12px;line-height:15px;color:#93a3ae;white-space:nowrap;font-variant-numeric:tabular-nums;margin-bottom:1px}
.podium .nm{flex:0 1 auto;min-width:0;font-size:20px;font-weight:800;line-height:1.3;overflow:hidden;color:var(--deep);white-space:nowrap;text-overflow:ellipsis}
.podium .nmrow i.new{flex:none;font-style:normal;font-size:11px;font-weight:800;line-height:1.1;color:#fff;background:#d9221a;border-radius:3px;padding:1px 4px;white-space:nowrap}
.podium .valrow{display:flex;align-items:flex-end;justify-content:space-between;gap:6px;margin-top:3px;height:48px}
.podium .age{font-size:13px;color:var(--sub);white-space:nowrap;padding-bottom:4px}
.podium .big{flex:none;font-size:32px;font-weight:900;line-height:1;font-variant-numeric:tabular-nums;white-space:nowrap}
.podium .big .ni{width:2.1em}.podium .big .nd{width:1.35em}
.podium .mini{display:grid;grid-template-columns:repeat(3,1fr) 1.15fr;gap:2px;margin-top:9px;padding-top:8px;border-top:1px solid #e8eff3}
.podium .mini div{text-align:center;font-size:13px;color:var(--sub);white-space:nowrap}
.podium .mini div b{display:block;font-size:16px;color:#25475c;font-weight:600;margin-top:2px;font-variant-numeric:tabular-nums}
.podium .mini div b.neg{color:#f5222d;font-weight:400}
.podium .big.neg{color:#f5222d}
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
thead th{background:#c3e0f2;color:var(--deep);font-size:17px;font-weight:800;padding:10px 4px;text-align:center;white-space:nowrap}
tbody td{padding:0 3px;border-top:1px solid #edf2f5;font-size:18px;height:48px;text-align:center;font-variant-numeric:tabular-nums;white-space:nowrap}
tbody tr:nth-child(even) td{background:#fbfdfe}
td.no{color:#9aa9b4;font-size:16px;font-weight:700}
td.dt{font-size:13px;font-weight:500;color:#5d6b76}
td.dy{font-size:13px;font-weight:500;color:#5d6b76}
td.nm{text-align:left;white-space:normal;font-size:16px;font-weight:600;padding-left:10px;color:#1e3442;display:flex;align-items:center;justify-content:space-between;gap:6px;position:relative}
td.nm .pn{flex:1;min-width:0;line-height:1.26}
td.nm .nmeta{flex:none;white-space:nowrap;text-align:right;align-self:center}
td.nm .age{font-size:13px;font-weight:500;color:#93a3ae}
td.nm i.new{display:inline-block;vertical-align:middle;font-style:normal;font-size:11px;font-weight:800;line-height:1.1;color:#fff;background:#d9221a;border-radius:3px;padding:1px 4px;margin-left:4px;white-space:nowrap}
td.tp{font-weight:800;font-size:19px;border-radius:6px}
td.tp .num .ni{width:1.45em}td.tp .num .nd{width:1.15em}
td.dim{color:#9fb0bc}
td.sp{line-height:0}
td.tp.neg{color:#f5222d !important;font-weight:800}
td.neg{color:#f5222d !important;font-weight:400;background:transparent}
tbody tr.grp td{background:#eaf4fb;color:var(--deep);font-size:15px;font-weight:800;text-align:left;height:34px;padding:0 12px;border-top:1px solid #cfe4f2;letter-spacing:.2px}
tbody tr.grp td .gname{display:inline-block}
tbody tr.grp td .gcnt{font-size:13px;font-weight:500;color:var(--sub);margin-left:8px}
tbody tr.grp:first-child td{border-top:none}
.rule2{margin:12px 36px 14px;background:#e9f4fb;border:1px solid #cbe3f1;border-radius:14px;padding:13px 18px;font-size:14px;line-height:1.62;color:#3f5868}
.rule2 b{color:var(--deep)}
.rule2 div+div{margin-top:7px}
"""

# E369：3:4 高清分页专用样式（独立追加，不改动长图 CSS，长图渲染保持原样）。
# E375：分页去掉顶部标题与标题小字（顶部标题块整块移除），省出的 112px 让给明细行，同机构更易整组同页。
# E378：分页页脚只保留「仅供参考，不构成投资建议。」+ 页码，单行居中，去掉口径公式与「理财非存款」文案。
# E379：分页明细行高 48→47px，把单页容量从 25 行提到 27 行，27 行的机构不再被拆成「25+2（续）」。
PAGE_CSS = """
.sheet.page{width:1080px;height:1440px;margin:0;display:flex;flex-direction:column;overflow:hidden}
.pg-tb{flex:none;margin-top:14px}
.pg-tb tbody td{height:47px}
.pg-foot{margin-top:auto;flex:none;padding:10px 36px 12px;text-align:center;font-size:13px;line-height:1.45;color:#8fa0ac;letter-spacing:.2px;white-space:nowrap;border-top:1px solid #e3ecf2}
"""


def _nav_mmdd(r):
    """E380：逐产品最新净值日期（MM-DD），缺失显示 —。"""
    d = r.get("navDate") or ""
    return d[5:10] if len(d) >= 10 else "—"


def render_html(model):
    rows = model["rows"]
    asof = parse(model["asOf"])
    mmdd = asof.strftime("%m.%d")
    min_days = model.get("minAgeDays", MIN_AGE_DAYS)
    max_days = model.get("maxAgeDays", MAX_AGE_DAYS)
    n_all, n_cash, n_excl = model["totalInWindow"], model["cashExcluded"], model["exclusiveExcluded"]
    n_incl = model.get("exclusiveIncluded", 0)
    n_sample, n_rank, n_pending = model["sample"], model["ranked"], model["pending"]
    esc = html.escape

    p = ['<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
         '<title>建行近3个月新品排行榜</title><style>', CSS, '</style></head><body><div class="sheet">',
         '<div class="wm-big" aria-hidden="true">美美FIRE了</div>']
    p.append(f"<div class='hd a-hd'><div><h1>{mmdd}【今日万收】建行近3个月新品排行榜</h1>"
             f'<div class="hdiv"></div>'
             f'<div class="hsub">成立天数 <b>{min_days}~{max_days}天（含）</b> 共 <b>{n_all}</b> 只 ｜ '
             f'剔现金管理类 {n_cash} 只后有效样本 <b>{n_sample}</b> 只 ｜ 待披露 <b>{n_pending}</b> 只 ｜ '
             f'参与排名 <b>{n_rank}</b> 只</div></div>'
             '<div class="from">From 美美FIRE了</div></div>')
    bins = [("＜0", sum(1 for r in rows if shown(r["todayPer"]) < 0), "b1"),
            ("＝0", sum(1 for r in rows if shown(r["todayPer"]) == 0), "b2"),
            ("0–1", sum(1 for r in rows if 0 < shown(r["todayPer"]) < 1), "b3"),
            ("≥1", sum(1 for r in rows if shown(r["todayPer"]) >= 1), "b4")]
    mx = max(b[1] for b in bins) or 1
    p.append('<div class="sec">今日万收分布</div>')
    p.append('<div class="hist">' + ''.join(
        f'<div class="hcol"><div class="hnum">{n} 只</div><div class="hbarwrap">'
        f'<div class="hbar {c}" style="height:{max(6, int(n / mx * 40))}px"></div></div>'
        f'<div class="hlab">{lab}</div></div>'
        for lab, n, c in bins) + '</div>')
    # E366：恢复三列卡片式 TOP3（协调行高与对齐）；E365 三行领奖台废止。
    p.append('<div class="sec">今日万收 TOP 3</div><div class="podium">')
    for i, r in enumerate(rows[:3], 1):
        sbg, sfg = score_style(r["score"])
        col = "col top1" if i == 1 else "col"
        neg = " neg" if r["todayPer"] < 0 else ""
        big_style = "" if r["todayPer"] < 0 else ' style="color:%s"' % heat_text(r["todayPer"])
        badge = '<i class="new">新</i>' if r["days"] <= 7 else ""
        nm_fs = 20 if len(r["name"]) <= 12 else (18 if len(r["name"]) <= 15 else 16)
        mini = ''.join(
            f'<div>{lab}<b class="{"neg" if v is not None and v < 0 else ""}">{num_html(v)}</b></div>'
            for lab, v in [("7日", r["w"][0]), ("30日", r["w"][2]), ("成立至今", r["sincePer"])])
        mini += '<div>近14日<span class="sp">%s</span></div>' % spark(
            r["spark"], 64, 20, "#f5222d" if r["todayPer"] < 0 else None)
        p.append(f'<div class="{col}"><div class="r1"><span class="rank">TOP {i}</span>'
                 f'<span class="sc" style="background:{sbg};color:{sfg}">评分 {num_html(r["score"], 1, False)}</span></div>'
                 f'<div class="nmrow"><div class="nm" style="font-size:{nm_fs}px">{esc(r["name"])}</div>{badge}</div>'
                 # E381/E382：TOP3 净值日期改放万收数值上方，灰色小字、仅显示 MM-DD
                 f'<div class="valrow"><div class="age">成立 {r["days"]} 天</div>'
                 f'<div class="bigwrap"><div class="ndate">{_nav_mmdd(r)}</div>'
                 f'<div class="big{neg}"{big_style}>{num_html(r["todayPer"])}</div></div></div>'
                 f'<div class="mini">{mini}</div></div>')
    p.append('</div>')
    p.append(f'<div class="sec">全量明细 1–{n_rank} 名 <span>按发行机构数量降序</span></div>')
    p.append('<table><colgroup>'
             '<col style="width:44px"><col style="width:290px"><col style="width:46px"><col style="width:56px"><col style="width:78px">'
             '<col style="width:72px"><col style="width:72px"><col style="width:72px"><col style="width:72px">'
             '<col style="width:78px"><col style="width:76px"><col style="width:52px"></colgroup>'
             '<thead><tr><th>排名</th><th style="text-align:left;padding-left:10px">产品名称</th><th>成立<br>天数</th><th>净值<br>日期</th>'
             '<th>今日<br>万收</th>'
             '<th>7日</th><th>14日</th><th>30日</th><th>60日</th><th>成立<br>至今</th>'
             '<th>近14日<br>走势</th><th>评分</th></tr></thead><tbody>')
    groups, order = {}, []
    for r in rows:
        org = r.get("org") or "其他"
        if org not in groups:
            groups[org] = []
            order.append(org)
        groups[org].append(r)
    order.sort(key=lambda o: -len(groups[o]))
    for org in order:
        g = groups[org]
        p.append(f'<tr class="grp"><td colspan="12"><span class="gname">{esc(org)}</span>'
                 f'<span class="gcnt">共 {len(g)} 只</span></td></tr>')
        for r in g:
            bg, fg = heat(r["todayPer"])
            sbg, sfg = score_style(r["score"])
            tp_cls = "tp neg" if r["todayPer"] < 0 else "tp"
            tp_style = f' style="background:{bg};color:{fg}"'
            cells = ''.join(f'<td class="{"neg" if v is not None and v < 0 else ("dim" if v is None else "")}">{num_html(v)}</td>'
                            for v in r["w"])
            since_cls = "neg" if r["sincePer"] is not None and r["sincePer"] < 0 else ("dim" if r["sincePer"] is None else "")
            badge = '<i class="new">新</i>' if r["days"] <= 7 else ""
            # E383：全量明细去掉行内「成立」字样，改设独立「成立天数」窄列
            p.append(f'<tr><td class="no">{r["no"]}</td>'
                     f'<td class="nm"><span class="pn">{esc(r["name"])}{badge}</span></td>'
                     f'<td class="dy">{r["days"]}天</td>'
                     f'<td class="dt">{_nav_mmdd(r)}</td>'
                     f'<td class="{tp_cls}"{tp_style}>{num_html(r["todayPer"])}</td>'
                     f'{cells}<td class="{since_cls}">{num_html(r["sincePer"])}</td>'
                     f'<td class="sp">{spark(r["spark"], 72, 24, "#f5222d" if r["todayPer"] < 0 else None)}</td>'
                     f'<td><span class="sc" style="background:{sbg};color:{sfg}">{num_html(r["score"], 1, False)}</span></td></tr>')
    p.append('</tbody></table>')
    p.append('<div class="rule2">'
             '<div><b>万收口径：</b>今日万收＝当日每万份收益 ÷ 前一日单位净值；'
             '7/14/30/60 日与成立至今＝区间净值涨幅 × 10000 ÷ 区间天数。</div>'
             '<div><b>评分规则：</b>满分 10 分＝赚钱能力 50% ＋ 同类比较 20% ＋ 波动稳健 20% ＋ 万收趋势 10%，'
             '加权后限定 1～10 分。<b>仅供参考，不构成投资建议。</b></div></div>')
    p.append('<div class="wm">' + book_icon(24) + ' meimeifire</div>'
             '<div class="foot">理财非存款 · 投资须谨慎 · 以产品说明书为准</div>'
             '</div></body></html>')
    return "\n".join(p)


def _detail_row(r):
    """E369：分页明细行，与长图全量明细同一套标记/色阶/展示精度。"""
    bg, fg = heat(r["todayPer"])
    sbg, sfg = score_style(r["score"])
    tp_cls = "tp neg" if r["todayPer"] < 0 else "tp"
    tp_style = f' style="background:{bg};color:{fg}"'
    cells = ''.join(f'<td class="{"neg" if v is not None and v < 0 else ("dim" if v is None else "")}">{num_html(v)}</td>'
                    for v in r["w"])
    since_cls = "neg" if r["sincePer"] is not None and r["sincePer"] < 0 else ("dim" if r["sincePer"] is None else "")
    badge = '<i class="new">新</i>' if r["days"] <= 7 else ""
    return (f'<tr><td class="no">{r["no"]}</td>'
            f'<td class="nm"><span class="pn">{html.escape(r["name"])}{badge}</span></td>'
            f'<td class="dy">{r["days"]}天</td>'
            f'<td class="dt">{_nav_mmdd(r)}</td>'
            f'<td class="{tp_cls}"{tp_style}>{num_html(r["todayPer"])}</td>'
            f'{cells}<td class="{since_cls}">{num_html(r["sincePer"])}</td>'
            f'<td class="sp">{spark(r["spark"], 72, 24, "#f5222d" if r["todayPer"] < 0 else None)}</td>'
            f'<td><span class="sc" style="background:{sbg};color:{sfg}">{num_html(r["score"], 1, False)}</span></td></tr>')


def render_pages(model):
    """E369/E375：把全量明细拆成 1080×1440（3:4）高清分页，配合 3x 渲染供小红书多图发布。

    E375：分页不再画顶部标题与标题小字（省出的高度给明细）；按发行机构整组同页排页，
    能放下的机构整组落在同一页，只有单个机构行数超过整页容量时才拆开并标「（续）」。
    """
    rows = model["rows"]
    esc = html.escape
    groups, order = {}, []
    for r in rows:
        org = r.get("org") or "其他"
        if org not in groups:
            groups[org] = []
            order.append(org)
        groups[org].append(r)
    order.sort(key=lambda o: -len(groups[o]))

    pages_bodies = []
    body, count, used = [], 0, 0
    seen_orgs = set()

    def close_page():
        nonlocal body, count, used
        if body:
            pages_bodies.append({"body": body, "count": count})
        body, count, used = [], 0, 0

    def emit_chunk(org, total, chunk, cont):
        nonlocal count, used
        c = "（续）" if cont else ""
        body.append(f'<tr class="grp"><td colspan="12"><span class="gname">{esc(org)}{c}</span>'
                    f'<span class="gcnt">共 {total} 只</span></td></tr>')
        seen_orgs.add(org)
        used += PAGE_GRP_H
        for r in chunk:
            body.append(_detail_row(r))
            count += 1
            used += PAGE_ROW_H

    # E375：整组同页优先——当前页剩余空间放不下整组时，只要整组本身能装进一整页就换页再放，
    # 避免为填补空白把同一机构拆到两页；仅当单机构超过整页容量（如 27 行）时按整页容量切分并标「（续）」。
    for org in order:
        g = groups[org]
        total = len(g)
        idx = 0
        while idx < total:
            rem = total - idx
            whole_need = rem * PAGE_ROW_H + PAGE_GRP_H
            room = (PAGE_BUDGET - used) if count > 0 else PAGE_BUDGET
            cont = org in seen_orgs or idx > 0
            if whole_need <= room:
                emit_chunk(org, total, g[idx:], cont)
                idx = total
                continue
            if count > 0:
                if whole_need <= PAGE_BUDGET:
                    close_page()
                    continue
                # 单机构本身超一整页容量：先尽量填满当前页，余下续到下一页
                take = min(rem, max(0, (room - PAGE_GRP_H) // PAGE_ROW_H))
                if take > 0:
                    emit_chunk(org, total, g[idx:idx + take], cont)
                    idx += take
                close_page()
                continue
            take = min(rem, max(1, (PAGE_BUDGET - PAGE_GRP_H) // PAGE_ROW_H))
            emit_chunk(org, total, g[idx:idx + take], cont)
            idx += take
            if idx < total:
                close_page()
    close_page()

    n_pages = len(pages_bodies)
    colgroup = ('<colgroup>'
                '<col style="width:44px"><col style="width:290px"><col style="width:46px"><col style="width:56px"><col style="width:78px">'
                '<col style="width:72px"><col style="width:72px"><col style="width:72px"><col style="width:72px">'
                '<col style="width:78px"><col style="width:76px"><col style="width:52px"></colgroup>')
    thead = ('<thead><tr><th>排名</th><th style="text-align:left;padding-left:10px">产品名称</th><th>成立<br>天数</th><th>净值<br>日期</th>'
             '<th>今日<br>万收</th>'
             '<th>7日</th><th>14日</th><th>30日</th><th>60日</th><th>成立<br>至今</th>'
             '<th>近14日<br>走势</th><th>评分</th></tr></thead>')
    docs = []
    for i, pg in enumerate(pages_bodies, 1):
        doc = "\n".join([
            '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
            '<title>建行近3个月新品排行榜·分页</title><style>', CSS, PAGE_CSS, '</style></head><body>',
            '<div class="sheet page">',
            '<div class="wm-big" aria-hidden="true">美美FIRE了</div>',
            f'<table class="pg-tb">{colgroup}{thead}<tbody>',
            *pg["body"],
            '</tbody></table>',
            # E378：页脚只保留免责声明 + 页码，整行居中
            f'<div class="pg-foot">仅供参考，不构成投资建议。　第 <b>{i}</b>/<b>{n_pages}</b> 页</div>',
            '</div></body></html>',
        ])
        docs.append({"page": i, "count": pg["count"], "html": doc})
    return docs


def shoot(doc, out_png, scale=LONG_SCALE, clip=None):
    """原生高倍渲染：长图默认 2x（2160 宽，E341）；E369 起 3:4 封面/分页用 3x（3240×4320）。"""
    from playwright.sync_api import sync_playwright
    out_png.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel=None)
        ctx = browser.new_context(viewport={"width": 1080, "height": 1440}, device_scale_factor=scale)
        pg = ctx.new_page()
        pg.set_content(doc, wait_until="load")
        if clip:
            pg.screenshot(path=str(out_png), clip=clip)
        else:
            pg.locator(".sheet").screenshot(path=str(out_png))
        ctx.close()
        browser.close()
    return out_png


def rank_note(model):
    """E362/E368：自动生成该图的小红书标题 + 文案（数字全部来自当轮榜单）。"""
    rows = model["rows"]
    mmdd = parse(model["asOf"]).strftime("%m.%d")
    title = "%s【今日万收】建行近3个月新品排行榜" % mmdd
    body = [
        "📊 %s 建行近3个月新品万收榜｜成立%d~%d天（含），有效样本 %d 只，已披露 %d 只" % (
            mmdd, model.get("minAgeDays", MIN_AGE_DAYS), model.get("maxAgeDays", MAX_AGE_DAYS),
            model["sample"], model["ranked"]),
        "已剔除现金管理类，按今日万收从高到低排；含 %d 只无普通份额替换的专享/代工样本，后缀已简写。另有 %d 只刚成立待披露。" % (
            model.get("exclusiveIncluded", 0), model["pending"]),
        "",
        "🔥 今日万收 TOP3",
    ]
    for i, r in enumerate(rows[:3], 1):
        body.append("· %d. %s：%s 元/万（成立 %d 天，评分 %s）" % (
            i, r["name"], fmt(r["todayPer"]), r["days"], fmt_score(r["score"])))
    neg = sum(1 for r in rows if r["todayPer"] < 0)
    body += [
        "",
        "💡 看榜重点",
        "· 今日万收＝当日每万份收益 ÷ 前一日单位净值；7/14/30/60 日为区间日均万收，同量纲好比较。",
        "· 成立或净值记录不足 7 天的窗口显示“—”，成立至今仍按成立以来净值计算。",
        "· 评分按四项加权：赚钱能力占50%、同类比较20%、波动稳健20%、万收趋势10%（满分10分），赚钱能力最重要，也能压住单日冲高。",
        "· 今日 %d 只当日负值、%d 只刚成立待披露；仅作数据记录，理财非存款，仅供参考，不构成投资建议。" % (
            neg, model["pending"]),
        TAGS,
    ]
    return {"title": title, "body": "\n".join(body)}


def make_web_jpgs(png, cover_png, page_pngs, out_dir, tag):
    """E373：从 3x/2x 高清 PNG 生成微信推送/快速下载用轻量 JPG。
    长图缩到 1242 宽、封面与分页 1242×1656（3:4）、JPEG q82 4:4:4，文件约缩小 4 倍。"""
    from PIL import Image
    out = Path(out_dir)
    long_web = out / f"xhs-3m-rank-{tag}-web-long.jpg"
    im = Image.open(png).convert("RGB")
    w, h = im.size
    im.resize((WEB_W, max(1, round(h * WEB_W / w))), Image.LANCZOS).save(
        long_web, "JPEG", quality=WEB_QUALITY, optimize=True, progressive=True, subsampling=0)
    cover_web = None
    if cover_png and Path(cover_png).exists():
        cover_web = out / f"xhs-3m-rank-{tag}-web-cover.jpg"
        Image.open(cover_png).convert("RGB").resize((WEB_W, WEB_PAGE_H), Image.LANCZOS).save(
            cover_web, "JPEG", quality=WEB_QUALITY, optimize=True, progressive=True, subsampling=0)
    pages_web = []
    for i, pp in enumerate(page_pngs or [], 1):
        if not pp or not Path(pp).exists():
            continue
        wp = out / f"xhs-3m-rank-{tag}-web-p{i}.jpg"
        Image.open(pp).convert("RGB").resize((WEB_W, WEB_PAGE_H), Image.LANCZOS).save(
            wp, "JPEG", quality=WEB_QUALITY, optimize=True, progressive=True, subsampling=0)
        pages_web.append((i, wp))
    return long_web, cover_web, pages_web


def make_zip(png, cover_png, page_pngs, note, zip_path, jpg=False):
    """E372/E373：把长图、顶部封面、全部分页与小红书文案打成一个 ZIP，供微信里「一键下载全部图片」。
    jpg=True 时使用 E373 轻量 JPG 命名（体积更小、下载更快）。"""
    import zipfile
    entries = []
    if png and Path(png).exists():
        entries.append(("01_长图_1242宽.jpg" if jpg else "01_长图_2160宽.png", Path(png)))
    if cover_png and Path(cover_png).exists():
        entries.append(("02_顶部封面_3比4.jpg" if jpg else "02_顶部封面_3比4_高清.png", Path(cover_png)))
    for i, pp in enumerate(page_pngs or [], 1):
        if pp and Path(pp).exists():
            name = f"{i + 2:02d}_分页{i}.jpg" if jpg else f"{i + 2:02d}_分页{i}_高清.png"
            entries.append((name, Path(pp)))
    note = note or {}
    txt = ("标题：%s\n\n%s\n" % (note.get("title") or "", note.get("body") or "")).encode("utf-8")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, p in entries:
            zf.write(p, arcname=name)
        zf.writestr("小红书文案.txt", txt)
    return zip_path


def generate(asof=None, upload=True, out_dir=None):
    # 用北京时间当天而非 library.json:asOf：库内个别占位产品可能把 asOf 顶到未来日（如 12-28），
    # 会导致标题日期、成立天数与窗口起点整体偏移；且与 notify.rank_today() 的当天校验一致。
    asof_d = date.fromisoformat(asof) if asof else datetime.now(BJ_TZ).date()
    tag = asof_d.strftime("%Y%m%d")
    model = collect(asof_d)
    doc = render_html(model)
    out = Path(out_dir) if out_dir else OUT_DIR
    out.mkdir(parents=True, exist_ok=True)
    png = out / f"xhs-3m-rank-{tag}.png"
    html_path = out / f"xhs-3m-rank-{tag}.html"
    html_path.write_text(doc, encoding="utf-8")
    shoot(doc, png, scale=LONG_SCALE)
    # E368：长图信息流会被居中裁切，额外落一张 3:4 顶部封面（发小红书时放首图即显示顶部）
    # E369：封面改用 3x 原生渲染顶部 1080×1440（3240×4320），平台压缩后放大仍清晰
    cover_png = out / f"xhs-3m-rank-{tag}-cover.png"
    cover_ok = False
    try:
        shoot(doc, cover_png, scale=HD_SCALE, clip={"x": 0, "y": 0, "width": 1080, "height": PAGE_H})
        cover_ok = True
    except Exception as exc:  # noqa: BLE001
        print("E369 封面 3x 渲染异常，回退长图顶部裁切：%s" % str(exc)[:160], file=sys.stderr)
    if not cover_ok:
        try:
            make_cover(png, cover_png)
        except Exception as exc:  # noqa: BLE001
            print("E368 封面裁切异常（长图不受影响）：%s" % str(exc)[:160], file=sys.stderr)
            cover_png = None
    # E369：全量明细再拆成 3:4 高清分页（3x 原生 3240×4320），小红书多图发布避免超长图降采样发糊
    page_pngs = []
    try:
        for old in out.glob(f"xhs-3m-rank-{tag}-p*.png"):
            old.unlink()
        for item in render_pages(model):
            pp = out / f"xhs-3m-rank-{tag}-p{item['page']}.png"
            shoot(item["html"], pp, scale=HD_SCALE)
            page_pngs.append((item["page"], item["count"], pp))
    except Exception as exc:  # noqa: BLE001
        print("E369 分页渲染异常（长图/封面不受影响）：%s" % str(exc)[:160], file=sys.stderr)
        page_pngs = []
    note = rank_note(model)
    # E373：PNG 保留本地高清；另出轻量 JPG（1242 宽）上传并用于微信推送/快速 ZIP，加载与下载更快
    web_long, web_cover, web_pages = None, None, []
    try:
        for old in out.glob(f"xhs-3m-rank-{tag}-web-*.jpg"):
            old.unlink()
        web_long, web_cover, web_pages = make_web_jpgs(
            png, cover_png, [pp for _, _, pp in page_pngs], out, tag)
    except Exception as exc:  # noqa: BLE001
        print("E373 轻量 JPG 生成异常（回退高清 PNG 推送）：%s" % str(exc)[:160], file=sys.stderr)
        web_long, web_cover, web_pages = None, None, []
    web_map = {i: wp for i, wp in web_pages}
    use_web = bool(web_long and web_long.exists())
    long_deliver = web_long if use_web else png
    cover_deliver = (web_cover if (use_web and web_cover and web_cover.exists()) else cover_png)
    page_deliver = []
    for no, cnt, pp in page_pngs:
        wp = web_map.get(no)
        page_deliver.append((no, cnt, wp if (use_web and wp and wp.exists()) else pp))

    def rel_path(p):
        return str(Path(p).relative_to(ROOT)).replace("\\", "/")

    # E372/E373：轻量 ZIP（长图+封面+分页+文案，约 3MB），供微信里「一键下载全部图片」
    zip_path = out / f"xhs-3m-rank-{tag}-all.zip"
    try:
        make_zip(long_deliver, cover_deliver, [p for _, _, p in page_deliver], note, zip_path,
                 jpg=use_web)
    except Exception as exc:  # noqa: BLE001
        print("E372 打包异常（长图/封面/分页不受影响）：%s" % str(exc)[:160], file=sys.stderr)
        zip_path = None
    # E376：另保留 3x PNG 原始画质高清包（不压缩画质，体积约 9.9MB，供需要原图时下载）
    hd_zip_path = out / f"xhs-3m-rank-{tag}-hd.zip"
    try:
        make_zip(png, cover_png, [pp for _, _, pp in page_pngs], note, hd_zip_path, jpg=False)
    except Exception as exc:  # noqa: BLE001
        print("E376 高清原图包异常（轻量包/推送不受影响）：%s" % str(exc)[:160], file=sys.stderr)
        hd_zip_path = None
    url = ""
    cover_url = ""
    zip_url = ""
    hd_zip_url = ""
    if upload:
        def _up(p, label):
            try:
                from img_host import upload_self
                return upload_self(p) or ""
            except Exception as exc:  # noqa: BLE001
                print("E362 %s上传异常（图仍落本地）：%s" % (label, str(exc)[:120]), file=sys.stderr)
                return ""
        url = _up(long_deliver, "万收全榜")
        if cover_deliver and Path(cover_deliver).exists():
            cover_url = _up(cover_deliver, "封面图")
        if zip_path and zip_path.exists():
            zip_url = _up(zip_path, "ZIP")
        if hd_zip_path and hd_zip_path.exists():
            hd_zip_url = _up(hd_zip_path, "高清ZIP")
    page_meta = []
    for no, cnt, pdel in page_deliver:
        purl = ""
        if upload:
            try:
                from img_host import upload_self
                purl = upload_self(pdel) or ""
            except Exception as exc:  # noqa: BLE001
                print("E369 分页 %d 上传异常（图仍落本地）：%s" % (no, str(exc)[:120]), file=sys.stderr)
        page_meta.append({
            "page": no,
            "count": cnt,
            "image": rel_path(pdel),
            "imageUrl": purl,
        })
    meta = {
        "asOf": tag,
        "generatedAt": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "image": rel_path(long_deliver),
        "imageUrl": url,
        "cover": rel_path(cover_deliver) if cover_deliver else "",
        "coverImageUrl": cover_url,
        "allZip": rel_path(zip_path) if zip_path else "",
        "allZipUrl": zip_url,
        # E376：3x PNG 原始画质高清包路径与上传直链
        "hdZip": rel_path(hd_zip_path) if hd_zip_path else "",
        "hdZipUrl": hd_zip_url,
        "pages": page_meta,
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


def rank_bundle_today(allow_stale=False):
    """E370：读取当天万收全榜全套（长图 + 3:4 分页 + 顶部封面 + 文案），供独立微信推送。
    任一图直链缺失时按 meta 相对路径现传本地图兜底；长图缺失/非当天返回 None。
    E374：allow_stale=True 仅供人工预览跨午夜复核最新 meta，生产推送仍严格当天。"""
    if not META.exists():
        return None
    try:
        meta = json.loads(META.read_text(encoding="utf-8"))
    except ValueError:
        return None
    if not allow_stale and (meta.get("asOf") or "") != datetime.now(BJ_TZ).strftime("%Y%m%d"):
        return None

    def pick_url(rel, key, tag):
        u = (meta.get(key) or "").strip()
        if not u and rel:
            p = ROOT / str(rel).replace("\\", "/")
            if p.exists():
                try:
                    from img_host import upload_self
                    u = upload_self(p) or ""
                except Exception as exc:  # noqa: BLE001
                    print("E370 %s补传异常：%s" % (tag, str(exc)[:120]), file=sys.stderr)
        return u

    long_url = pick_url(meta.get("image"), "imageUrl", "长图")
    if not long_url:
        return None
    cover_url = pick_url(meta.get("cover"), "coverImageUrl", "封面")
    pages = []
    for item in meta.get("pages") or []:
        pu = (item.get("imageUrl") or "").strip()
        if not pu and item.get("image"):
            p = ROOT / str(item["image"]).replace("\\", "/")
            if p.exists():
                try:
                    from img_host import upload_self
                    pu = upload_self(p) or ""
                except Exception as exc:  # noqa: BLE001
                    print("E370 分页补传异常：%s" % str(exc)[:120], file=sys.stderr)
        if pu:
            pages.append({"page": item.get("page"), "url": pu})
    # E372：一键下载全部图片 ZIP（主链 + 另一域名的备用链，防某一个域名在微信里打不开）
    def mirror_for(url, rel):
        if not url or not rel:
            return ""
        name = Path(str(rel).replace("\\", "/")).name
        site = "https://tristarowe.github.io/wealth-dashboard/snapshots/" + name
        cdn = "https://cdn.jsdelivr.net/gh/tristarowe/wealth-dashboard@main/snapshots/" + name
        if "cdn.jsdelivr.net" in url:
            return site
        if "tristarowe.github.io" in url:
            return cdn
        return ""

    zip_url = pick_url(meta.get("allZip"), "allZipUrl", "打包")
    zip_mirror = mirror_for(zip_url, meta.get("allZip"))
    # E376：3x PNG 原始画质高清包（不压缩画质）
    hd_url = pick_url(meta.get("hdZip"), "hdZipUrl", "高清打包")
    hd_mirror = mirror_for(hd_url, meta.get("hdZip"))
    return {
        "asOf": meta.get("asOf") or "",
        "long": long_url,
        "cover": cover_url,
        "pages": pages,
        "zip": zip_url,
        "zipMirror": zip_mirror,
        "hdZip": hd_url,
        "hdZipMirror": hd_mirror,
        "note": meta.get("note") or {},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--asof", default="", help="基准日期 YYYY-MM-DD（默认北京时间当天）")
    ap.add_argument("--no-upload", action="store_true", help="只落本地，不上传图床")
    ap.add_argument("--out-dir", default="", help="输出目录（默认 snapshots/xhs）")
    args = ap.parse_args()
    meta = generate(asof=args.asof or None, upload=not args.no_upload, out_dir=args.out_dir or None)
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
