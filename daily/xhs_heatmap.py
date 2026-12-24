# -*- coding: utf-8 -*-
"""E332（2026-12-22，用户要求）：机构×持有期「近一月典型收益矩阵」竖版图（随每次新品推送一起推）。

- 数据：daily/library.json（与看板同一份产品库）；样本 = 全部持有期、成立满 1 个月且不超过 4 个月、
  剔除现金管理类（净值恒 1.0000 按万份收益计）、近一月净值可算；分组按产品名称解析持有期。
- 口径：近一月收益 =（最新净值 ÷ 30天前净值 − 1）× 100%；30天前净值 = 最新净值日往前 30 天当日
  或之前最近一个净值日。图上只展示该公式与样本口径，不展示来源说明。
- 视觉：沿用新品小红书图的天蓝配色与版式（设计稿 1080×1440 竖版 3:4；横版 1440×1080 4:3 供预览），
  Pillow 2× 超采样绘制；E341 起不再缩回 1x，直接输出 2x 原生分辨率
  （竖版 2160×2880 / 横版 2880×2160），小红书放大查看文字边缘保持锐利。
- 比色：每个格子的深浅 = 列内相对位置（同持有期跨机构）与行内相对位置（同机构跨持有期）各占一半；
  正收益蓝色（越深越高），负收益橙色。
- 上传：复用 img_host.upload_self（GitHub CDN/Pages），返回直链写进 xhs_note_meta.json。
- 幂等/兜底：生成失败不阻断新品图文；xhs_note.py 调用并写 meta，notify.py / newprod_watch.py 推送附带。

用法：
  python daily/xhs_heatmap.py [--asof YYYY-MM-DD] [--no-upload] [--out-dir DIR]
                              [--variant portrait|landscape|both]
"""
import argparse
import calendar
import io
import json
import os
import os
import re
import statistics as st
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
DAILY = Path(__file__).resolve().parent
LIB = DAILY / "library.json"
OUT_DIR = ROOT / "snapshots" / "xhs"
BJ_TZ = timezone(timedelta(hours=8))

# 与 daily/xhs_note.py 一致的天蓝配色
ORG_COLOR = {
    "建信理财": "#2B7AC7", "中银理财": "#C9754F", "贝莱德建信理财": "#1F5F9E", "交银理财": "#6AA9DA",
    "浦银理财": "#1E7FB0", "光大理财": "#B5613F", "中邮理财": "#8FC2E8", "信银理财": "#2B9BD0",
    "招银理财": "#A9D2EE", "民生理财": "#7A93A5", "农银理财": "#4A90C9",
}
# E342：字体按平台自适应——Windows 用微软雅黑（开发环境），Linux（GitHub Actions CI /
# 本地沙箱）fallback 到 fonts-noto-cjk（workflow 每轮 apt 安装，路径固定）。此前硬编码
# Windows 路径且 get_font 无 fallback，E332-E341 在 Windows 验证全过、CI（Ubuntu）上
# 必然 FileNotFoundError，E207 全量自检将挂 → 次日所有抓取轮必失败。Linux 上无 emoji
# 字体时 📕 降级为豆腐块渲染（出图不崩优先，Windows 行为不变）。
# E344：水印书本图标已改为 Canvas.book_icon() 纯矢量绘制，不再走 emoji 字体，
# CI 上不再出现红叉方框（此前被用户误认为「图片裂了」）；get_font 的降级仍保留保 E207。
def _pick_font(*cands):
    for p in cands:
        if p and os.path.exists(p):
            return p
    return cands[0]


def _font_index(path):
    """E355（2026-12-24）：NotoSansCJK-*.ttc 是多变体集合（0=JP / 1=KR / 2=SC /
    3=TC / 4=HK），Pillow 不指定 index 默认取第 0 个**日文变体**——灰/家/值/新/收/
    数/构/框/窗 等 30 个常用字被渲染成日式字形，用户看到「错别字、字体奇怪」。
    Linux/CI 必须显式取第 2 个简体中文（SC）变体；Windows 单字体文件与 emoji ttf
    用 index=0。加载失败（异常变体布局）回退 index=0，不中断出图。"""
    if "NotoSansCJK" in path:
        return 2
    return 0


def _load_ttf(path, size):
    try:
        return ImageFont.truetype(path, size, index=_font_index(path))
    except Exception:
        return ImageFont.truetype(path, size)

FONT_REG = _pick_font(r"C:\Windows\Fonts\msyh.ttc",
                      "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc")
FONT_BOLD = _pick_font(r"C:\Windows\Fonts\msyhbd.ttc",
                       "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc")
FONT_EMOJI = _pick_font(r"C:\Windows\Fonts\seguiemj.ttf",
                        "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf")

BG = (244, 247, 250)
WHITE = (255, 255, 255)
INK = (43, 64, 81)
INK_STRONG = (23, 59, 87)
INK_SOFT = (70, 101, 124)
MUTED = (122, 147, 165)
ACCENT = (43, 122, 199)
ACCENT_DEEP = (31, 95, 158)
HEAD_BG = (210, 233, 247)
HEAD_BD = (175, 216, 238)
CARD_BD = (230, 237, 244)
COL_BG = (242, 247, 252)
TERRA = (201, 117, 79)
TERRA_DARK = (155, 74, 44)
SIGN_COLOR = (168, 185, 197)
SHADOW = (226, 234, 243)
FORMULA_BG = (236, 245, 252)
FORMULA_BD = (175, 216, 238)

FORMULA_MAIN = "近一月收益 =（最新净值 ÷ 30天前净值 − 1）× 100%"
# E336：口径说明模块改为「标签 + 内容」逐行对齐的定义列表，统一格式、整洁美观、无分隔符
# E337：补中位数偶数样本取法说明（n=2/4 等偶数时取中间两数的平均）
NOTE_MEDIAN = "中位数（同格各产品近一月收益，按收益从小到大排序取中间值；偶数样本取中间两数的平均），代表「典型产品」水平、不被极端值拉偏"
NOTE_WIN = "同格产品跑赢同持有期全部产品中位数的比例，≥75% 且 n≥3 标★"
NOTE_FLAG = "灰框＝n≤2 仅供参考；—＝无满月产品"
DISCLAIMER = "理财非存款 · 投资须谨慎 · 以产品说明书为准"
SIGN_TEXT = "From 美美FIRE了"


def hex2rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def blend(c1, c2, a):
    return tuple(int(round(c1[i] * (1 - a) + c2[i] * a)) for i in range(3))


def months_before(d, n):
    """日期往前推 n 个自然月（月末自动收敛到当月最后一天）。"""
    y, m = d.year, d.month - n
    while m <= 0:
        m += 12
        y -= 1
    day = min(d.day, calendar.monthrange(y, m)[1])
    return date(y, m, day)


def hold_days(name):
    """从产品名称解析持有期天数；0=日开/每日开放/天天类。"""
    s = name or ""
    m = re.search(r"(?:最短)?持有\s*(\d+)\s*天", s)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d+)\s*天", s)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d+)\s*个月", s)
    if m:
        return int(m.group(1)) * 30
    if "一个月" in s:
        return 30
    if "三个月" in s:
        return 90
    if "六个月" in s:
        return 180
    if "七天" in s:
        return 7
    if "十四天" in s:
        return 14
    if "双周" in s:
        return 14
    if "周周" in s:
        return 7
    if "月月" in s:
        return 30
    if "季季" in s:
        return 90
    if "半年" in s:
        return 180
    if "日开" in s:
        return 0
    if any(k in s for k in ("天天", "现金宝", "龙宝", "灵动", "天添", "每日开放")):
        return 0
    return None


def is_cash(it):
    """现金管理类判定：名称含 现金管理/现金宝，或中银「乐享天天」（净值恒 1.0000）。
    光大「乐享天天购」是固收日开/持有期产品，不算。"""
    s = (it.get("short") or "") + (it.get("name") or "")
    if "现金管理" in s or "现金宝" in s:
        return True
    if it.get("orgShort") == "中银理财" and "乐享天天" in s:
        return True
    return False


def calc_one_month(it, asof):
    """E332 口径：最新净值日 vs 往前 30 天当日或之前最近净值日。"""
    ds = it.get("dates") or []
    nav = it.get("nav") or []
    pairs = [(date.fromisoformat(d), float(v)) for d, v in zip(ds, nav)
             if v is not None and d <= asof.isoformat()]
    if not pairs:
        return None
    pairs.sort()
    end_d, end_nav = pairs[-1]
    starts = [(d, v) for d, v in pairs if d <= end_d - timedelta(days=30)]
    if not starts:
        return None
    start_d, start_nav = starts[-1]
    if start_nav <= 0:
        return None
    return {
        "start": start_d.isoformat(),
        "end": end_d.isoformat(),
        "ret": round((end_nav / start_nav - 1) * 100, 4),
    }


def collect_rows(lib, asof):
    """筛样本：成立 1~4 个月（months_before(asof,4) ~ months_before(asof,1)）、全部持有期、剔现金类。"""
    lo, hi = months_before(asof, 4).isoformat(), months_before(asof, 1).isoformat()
    rows = []
    for it in (lib.get("items") or []):
        nm = it.get("short") or it.get("name")
        inc = it.get("inception") or ""
        if not (lo <= inc <= hi):
            continue
        if is_cash(it):
            continue
        hd = hold_days(nm)
        r = calc_one_month(it, asof)
        if hd is None or r is None:
            continue
        r.update({"short": nm, "org": it.get("orgShort") or it.get("org") or "", "hold": hd,
                  "risk": it.get("risk") or ""})
        rows.append(r)
    return rows


def build_model(rows):
    """按持有期分组 -> 机构中位数/胜率 -> 列内/行内相对位置 -> 单元格颜色。

    E334 口径（用户确认）：格子主数值 = 中位数（典型收益，回答「买这家这个持有期的
    典型产品大概什么水平」）；胜率 = 该格产品跑赢「同持有期全样本中位数」的比例，
    ≥0.75 标 ★；n≤2 为不可靠样本，降饱和 + 灰框，避免单只产品冒充机构实力。
    颜色深浅同样按中位数排名。"""
    org_totals = Counter(r["org"] for r in rows)
    orgs = [o for o, _ in org_totals.most_common()]
    holds = sorted(set(r["hold"] for r in rows))
    by_group = {}
    for d in holds:
        gr = [r for r in rows if r["hold"] == d]
        base = st.median([r["ret"] for r in gr])
        by_org = defaultdict(list)
        for r in gr:
            by_org[r["org"]].append(r["ret"])
        stats = {}
        for o, v in by_org.items():
            stats[o] = {
                "median": st.median(v),
                "mean": sum(v) / len(v),
                "win": sum(1 for x in v if x > base) / len(v),
                "n": len(v),
            }
        by_group[d] = {"n": len(gr), "median": base, "stats": stats}
    col_bounds = {d: (min(s["median"] for s in by_group[d]["stats"].values()),
                      max(s["median"] for s in by_group[d]["stats"].values())) for d in holds}
    cells = {}
    for o in orgs:
        row_vals = [by_group[d]["stats"][o]["median"] for d in holds if o in by_group[d]["stats"]]
        rmin, rmax = (min(row_vals), max(row_vals)) if row_vals else (0.0, 0.0)
        cells[o] = {}
        for d in holds:
            if o not in by_group[d]["stats"]:
                continue
            s = by_group[d]["stats"][o]
            v = s["median"]
            cmin, cmax = col_bounds[d]
            col_rank = 0.5 if cmax <= cmin else (v - cmin) / (cmax - cmin)
            row_rank = 0.5 if rmax <= rmin else (v - rmin) / (rmax - rmin)
            score = 0.5 * col_rank + 0.5 * row_rank
            if v < 0:
                alpha = 0.30 + 0.35 * score
                bg = blend(WHITE, TERRA, alpha)
                fg = WHITE if alpha > 0.55 else TERRA_DARK
            else:
                alpha = 0.10 + 0.80 * score
                bg = blend(WHITE, ACCENT, alpha)
                fg = WHITE if alpha > 0.52 else INK_STRONG
            reliable = s["n"] >= 3
            if not reliable:
                # E334：样本≤2 降饱和 + 灰框，明示「个别产品表现」不等于机构实力
                alpha *= 0.55
                bg = blend(WHITE, TERRA if v < 0 else ACCENT, alpha)
                fg = WHITE if alpha > 0.52 else (TERRA_DARK if v < 0 else INK_STRONG)
            cells[o][d] = {"v": v, "mean": s["mean"], "win": s["win"], "n": s["n"],
                           "reliable": reliable, "bg": bg, "fg": fg, "alpha": alpha}
    return {"rows": rows, "orgs": orgs, "org_totals": org_totals, "holds": holds,
            "by_group": by_group, "cells": cells}


def window_text(rows):
    """近一月窗口文案：多数起点/终点，起点相邻两天时合并显示为 11-20/21。"""
    if not rows:
        return ""
    sc = Counter(r["start"] for r in rows)
    ec = Counter(r["end"] for r in rows)
    top_s = [d for d, _ in sc.most_common()]
    top_e = ec.most_common(1)[0][0]
    s0 = top_s[0]
    if len(top_s) > 1:
        d0 = date.fromisoformat(s0)
        d1 = date.fromisoformat(top_s[1])
        if abs((d0 - d1).days) == 1 and sc[top_s[1]] >= max(2, sc[s0] * 0.2):
            a, b = sorted([s0[5:], top_s[1][5:]])
            s0 = f"{a}/{b.split('-')[1]}"
        else:
            s0 = s0[5:]
    else:
        s0 = s0[5:]
    return f"{s0} → {top_e[5:]}"


# E338：收益矩阵图的小红书文案（随新品推送附带，可整段复制发布）
HEAT_TOP_N = 7          # 「可靠样本里的领先组合」最多列几行
# E340（2026-12-22，用户定案）：标题改为「MM.DD【收益对比】建行理财近1个月谁更强」（22 字符），
# 原「N家机构谁更强」模板废止；上限相应放宽到 24（小红书实际可显示 22+ 字符，标题以用户定案为准）。
HEAT_TITLE_MAX = 24
HEAT_TAGS = ("#建行理财 #银行理财 #理财收益 #稳健理财 #理财日记 #收益矩阵 "
             "#理财新品 #低风险理财 #金融理财 #小白理财")


def hold_label(d):
    """持有期列名：0=日开，其余为 N天。"""
    return "日开" if d == 0 else "%d天" % d


def heat_note(model):
    """E338：由矩阵数据自动生成小红书标题 + 文案（随新品推送附带）。
    E340（2026-12-22，用户定案）：标题 = MM.DD【收益对比】建行理财近1个月谁更强；
    正文精简为「🔥 可靠样本里的领先组合（n≥3）」列表 + 风险提示 + 话题标签，
    结论行（样本/机构/窗口）与「📖 图怎么看」说明段按用户要求删掉（其他内容不必赘述）。"""
    rows, orgs, holds = model["rows"], model["orgs"], model["holds"]
    cells = model["cells"]
    mmdd = ""
    try:
        mmdd = date.fromisoformat(model.get("asof") or "").strftime("%m.%d")
    except ValueError:
        mmdd = ""
    title = "%s【收益对比】建行理财近1个月谁更强" % mmdd
    if len(title) > HEAT_TITLE_MAX:
        title = "%s【收益对比】机构×持有期实测" % mmdd
    idx = {o: i for i, o in enumerate(orgs)}
    lines = []
    # 可靠样本（n≥3）里的领先组合
    rel = []
    for o in orgs:
        for d in holds:
            c = cells[o].get(d)
            if c and c["reliable"]:
                rel.append((round(c["v"], 4), idx[o], d, o, c))
    rel.sort(key=lambda t: (-t[0], t[1], t[2]))
    if rel:
        lines.append("🔥 可靠样本里的领先组合（n≥3）")
        for v, _, d, o, c in rel[:HEAT_TOP_N]:
            star = " ★" if c["win"] >= 0.75 else ""
            lines.append("· %s %s %+.2f%%（n=%d，胜率%.0f%%%s）" % (
                o, hold_label(d), c["v"], c["n"], c["win"] * 100, star))
    lines.append("")
    lines.append("💡 理财非存款，投资须谨慎；以产品说明书为准，不构成投资建议。")
    lines.append(HEAT_TAGS)
    return {"title": title, "body": "\n".join(lines)}


# ---------- 2x 超采样画布 ----------
_fc = {}


def get_font(size, bold=False, emoji=False):
    key = (round(size * 2), bold, emoji)
    if key not in _fc:
        path = FONT_EMOJI if emoji else (FONT_BOLD if bold else FONT_REG)
        # E342：emoji 字体缺失或加载失败（如 Linux/CI 的 NotoColorEmoji.ttf 是位图字体、
        # 仅支持固定字号，按任意字号加载抛 OSError: invalid pixel size）一律降级用粗体
        # 渲染（📕 成豆腐块但不崩，保 E207 自检）；emoji 加载失败不得中断抓取轮。
        if emoji:
            try:
                _fc[key] = _load_ttf(path, round(size * 2))
                return _fc[key]
            except Exception:
                path = FONT_BOLD
        _fc[key] = _load_ttf(path, round(size * 2))
    return _fc[key]


class Canvas:
    S = 2
    BOOK_W_RATIO = 0.78  # E344：矢量书本宽高比

    def __init__(self, W, H, bg=BG):
        self.W, self.H = W, H
        self.img = Image.new("RGB", (W * self.S, H * self.S), bg)
        self.d = ImageDraw.Draw(self.img)

    def rr(self, box, r, fill=None, outline=None, width=1):
        s = self.S
        self.d.rounded_rectangle([round(v * s) for v in box], radius=round(r * s), fill=fill,
                                 outline=outline, width=max(1, round(width * s)))

    def rect(self, box, fill):
        s = self.S
        self.d.rectangle([round(v * s) for v in box], fill=fill)

    def ellipse(self, box, fill):
        s = self.S
        self.d.ellipse([round(v * s) for v in box], fill=fill)

    def text(self, x, y, s, size, fill, bold=False, anchor="la", emoji=False):
        f = get_font(size, bold, emoji)
        kw = {"embedded_color": True} if emoji else {}
        self.d.text((round(x * self.S), round(y * self.S)), s, font=f, fill=fill, anchor=anchor, **kw)

    def tw(self, s, size, bold=False, emoji=False):
        f = get_font(size, bold, emoji)
        b = self.d.textbbox((0, 0), s, font=f)
        return (b[2] - b[0]) / self.S

    def fit(self, s, max_w, size, bold=False, emoji=False, min_size=8):
        while size > min_size and self.tw(s, size, bold, emoji) > max_w:
            size -= 0.5
        return size

    def book_icon(self, x, cy, size=22):
        """E344：纯矢量红色书本图标，替代水印里的 📕 emoji。

        跨平台零字体依赖：Windows 与 Linux/CI 像素完全一致，彻底消除 CI 上
        emoji 字体缺失/位图降级导致的「红叉方框」（用户误认为图片裂开）。
        视觉复刻 Segoe UI Emoji 的 📕：深色圆角书脊 + 红色封面 + 底部白色书页。
        返回图标宽度（设计稿 1x 单位），供水印胶囊排版使用。
        """
        s = self.S
        w = size * self.BOOK_W_RATIO
        x0, y0 = round(x * s), round((cy - size / 2) * s)
        x1, y1 = round((x + w) * s), round((cy + size / 2) * s)
        self.d.rounded_rectangle([x0, y0, x1, y1], radius=round(2 * s),
                                 fill=(38, 26, 26), outline=(38, 26, 26), width=max(1, round(s)))
        pad = round(1.6 * s)
        page_h = round(2.8 * s)
        self.d.rectangle([x0 + pad, y0 + pad, x1 - pad, y1 - pad - page_h], fill=(224, 32, 38))
        self.d.rectangle([x0 + pad, y1 - pad - page_h, x1 - pad, y1 - pad], fill=(255, 255, 255))
        return w

    def save(self, path):
        # E341（2026-12-22，用户反馈「小红书图片放大看模糊」）：不再把 2x 画布缩回 1x，
        # 直接输出 2x 原生分辨率（竖版 2160×2880 / 横版 2880×2160）。
        # 布局坐标不受影响（内部本来就按 2x 绘制），小红书上传二次压缩后
        # 放大查看仍比 1x 源图清晰得多；PNG 无损 + optimize。
        self.img.save(path, optimize=True)


def gradient_line(c, x0, x1, y, color, max_a, h=2):
    w = x1 - x0
    steps = 120
    for i in range(steps):
        t = i / (steps - 1)
        a = max_a * (1 - abs(2 * t - 1))
        if a <= 0.005:
            continue
        col = blend(BG, color, a)
        c.rect([x0 + w * i / steps, y, x0 + w * (i + 1) / steps + 0.5, y + h], col)


def render(model, W, H, portrait, out_path):
    """渲染一张收益矩阵图（设计稿 portrait=True 1080×1440，False 1440×1080；E341 输出 2x：2160×2880 / 2880×2160）。"""
    rows, orgs, holds = model["rows"], model["orgs"], model["holds"]
    by_group, cells = model["by_group"], model["cells"]
    c = Canvas(W, H)
    pad_x = 22
    x0, x1 = pad_x, W - pad_x
    tw = x1 - x0

    # 右上角署名（同新品图）
    c.text(x1 - 2, 30, SIGN_TEXT, 22, SIGN_COLOR, bold=True, anchor="rt")

    if portrait:
        # E337：标题顶部与右上角署名（y=30）顶对齐
        ty0, t_size, sub_size = 30, 46, 19
        label_w, header_h, row_h = 124, 52, 78
        v_size, n_size = 16, 10
        org_size = 14.5
        head_size, head_n_size, corner_size = 13.5, 10.5, 13.5
        formula_h, formula_main, formula_note = 96, 17, 13.5
        legend_gap, note_size, note_lh = 14, 16, 29
    else:
        ty0, t_size, sub_size = 30, 44, 18
        label_w, header_h, row_h = 144, 50, 59
        v_size, n_size = 18, 11
        org_size = 16
        head_size, head_n_size, corner_size = 16, 11.5, 15
        formula_h, formula_main, formula_note = 84, 16, 13
        legend_gap, note_size, note_lh = 14, 15.5, 28

    # 标题（墨蓝 + 亮蓝强调）
    tx = x0
    for seg, col in [("机构 × 持有期 · ", INK_STRONG), ("近一月", ACCENT), ("典型收益矩阵", INK_STRONG)]:
        c.text(tx, ty0, seg, t_size, col, bold=True, anchor="lt")
        tx += c.tw(seg, t_size, bold=True)
    y = ty0 + round(t_size * 1.42)
    # E337：窗口期移到标题下方，取代原来的截至日期文案
    win = window_text(rows)
    sub = f"同持有期横向比 + 同机构纵向比 · 窗口 {win}" if win else "同持有期横向比 + 同机构纵向比"
    c.text(x0, y, sub, sub_size, INK_SOFT, bold=True, anchor="lt")
    y += round(sub_size * 1.6) + 6
    gradient_line(c, x0, x1, y, ACCENT, 0.22, h=2)
    y += 16

    # E333：收益口径统一放底部（原表格上方公式框移至下方，与样本口径集中呈现）

    # 表格
    ncols = len(holds)
    gap, right_inset = 4, 6
    col_start = x0 + label_w + gap
    col_w = (x0 + tw - col_start - right_inset) / ncols
    th = header_h + row_h * len(orgs)
    c.rr([x0, y + 4, x0 + tw, y + th + 4], 18, fill=SHADOW)
    c.rr([x0, y, x0 + tw, y + th], 18, fill=WHITE, outline=CARD_BD, width=2)

    c.text(x0 + 14, y + header_h / 2, "机构 \\ 持有期", corner_size, INK_SOFT, anchor="lm")
    for j, hd in enumerate(holds):
        px0 = col_start + j * col_w
        px1 = px0 + col_w - gap
        c.rr([px0, y + 5, px1, y + header_h - 3], 16, fill=HEAD_BG, outline=HEAD_BD, width=2)
        cx = (px0 + px1) / 2
        lab = "日开" if hd == 0 else f"{hd}天"
        hs = c.fit(lab, (px1 - px0) - 8, head_size, bold=True)
        c.text(cx, y + header_h * 0.355, lab, hs, INK_STRONG, bold=True, anchor="mm")
        c.text(cx, y + header_h * 0.705, f"n={by_group[hd]['n']}", head_n_size, INK_SOFT, bold=True, anchor="mm")

    ty = y + header_h
    for i, o in enumerate(orgs):
        ry = ty + i * row_h
        cy = ry + row_h / 2
        c.rr([x0 + 6, ry + 4, x0 + label_w - 2, ry + row_h - 4], 10, fill=COL_BG)
        # E337：圆点垂直对齐机构名文字（首行），不再对齐整行中线
        name_y = cy - row_h * 0.17
        c.ellipse([x0 + 14, name_y - 5, x0 + 24, name_y + 5], fill=hex2rgb(ORG_COLOR.get(o, "#7A93A5")))
        # E334：机构名下方标注该机构样本产品数（org_totals）；E335：统一 n= 格式
        osz = c.fit(o, label_w - 38, org_size, bold=True)
        c.text(x0 + 30, name_y, o, osz, INK_STRONG, bold=True, anchor="lm")
        cnt = "n=%d" % model["org_totals"].get(o, 0)
        c.text(x0 + 30, cy + row_h * 0.22, cnt, org_size - 2.5, INK_SOFT, bold=True, anchor="lm")
        for j, hd in enumerate(holds):
            cx0 = col_start + j * col_w
            cx1 = cx0 + col_w - gap
            cy0, cy1 = ry + 4, ry + row_h - 4
            cell = cells[o].get(hd)
            if cell is None:
                c.rr([cx0, cy0, cx1, cy1], 9, fill=BG)
                c.text((cx0 + cx1) / 2, cy, "—", v_size - 2, (185, 201, 214), anchor="mm")
                continue
            c.rr([cx0, cy0, cx1, cy1], 9, fill=cell["bg"],
                 outline=(188, 202, 216) if not cell["reliable"] else None, width=1)
            cx = (cx0 + cx1) / 2
            val = f"{cell['v']:+.2f}%"
            vs = c.fit(val, (cx1 - cx0) - 5, v_size, bold=True)
            c.text(cx, cy - row_h * 0.135, val, vs, cell["fg"], bold=True, anchor="mm")
            # E334：n 行附胜率星标（≥75% 且样本≥3 才标 ★）；不可靠样本 n 灰字
            ntxt = f"n={cell['n']}" + (" ★" if cell["reliable"] and cell["win"] >= 0.75 else "")
            ncol = (236, 243, 250) if cell["fg"] == WHITE else (INK_SOFT if cell["reliable"] else MUTED)
            c.text(cx, cy + row_h * 0.19, ntxt, n_size, ncol, bold=True, anchor="mm")
    y += th

    # 图例
    y += legend_gap
    lf = 14 if portrait else 13.5
    c.text(x0 + 4, y + 11, "综合偏低", lf, INK_SOFT, bold=True, anchor="lm")
    lx = x0 + 4 + c.tw("综合偏低", lf, bold=True) + 10
    for a in (0.10, 0.30, 0.55, 0.85):
        c.rr([lx, y + 4, lx + 30, y + 18], 4, fill=blend(WHITE, ACCENT, a), outline=CARD_BD, width=1)
        lx += 34
    c.text(lx + 4, y + 11, "综合偏高", lf, INK_SOFT, bold=True, anchor="lm")
    lx += 4 + c.tw("综合偏高", lf, bold=True) + 20
    c.rr([lx, y + 4, lx + 30, y + 18], 4, fill=blend(WHITE, TERRA, 0.55), outline=CARD_BD, width=1)
    c.text(lx + 36, y + 11, "橙色=下跌", lf, INK_SOFT, bold=True, anchor="lm")
    y += 22

    # E337：水印胶囊+分割线移到口径说明上方，作为表格区与口径区的视觉分隔（横版无胶囊只留分割线）
    y += legend_gap + 2
    if portrait:
        wtxt = "meimeifire"
        ww = c.tw(wtxt, 22, bold=True)
        # E344：水印书本图标改纯矢量绘制，零 emoji 字体依赖（CI 上不再出红叉方框）
        em_w = 22 * c.BOOK_W_RATIO
        cap_w = ww + em_w + 42
        cap_h = 42
        wy = y + cap_h / 2
        cap_x0 = W / 2 - cap_w / 2
        c.rr([cap_x0, wy - cap_h / 2, cap_x0 + cap_w, wy + cap_h / 2], 18,
             fill=(250, 252, 254), outline=blend(BG, ACCENT, 0.18), width=2)
        c.book_icon(cap_x0 + 14, wy, 22)
        c.text(cap_x0 + 14 + em_w + 6, wy, wtxt, 22, blend(BG, ACCENT_DEEP, 0.42), bold=True, anchor="lm")
        gradient_line(c, x0 + 10, cap_x0 - 20, wy, ACCENT, 0.12, h=1)
        gradient_line(c, cap_x0 + cap_w + 20, x1 - 10, wy, ACCENT, 0.12, h=1)
        y += cap_h + 14
    else:
        gradient_line(c, x0, x1, y + 10, ACCENT, 0.12, h=1)
        y += 24

    # E336：口径说明模块——标签列对齐的定义列表，统一格式、无分隔符、整洁清晰
    # E337：样本行提前到第一行；「收益公式」标签去掉「公式」二字
    rows_info = [
        ("样本", "成立满 1 个月且不超过 4 个月，剔除现金管理类，共 %d 只 / %d 家机构" % (
            len(rows), len(orgs))),
        ("格子值", NOTE_MEDIAN),
        ("收益", FORMULA_MAIN),
        ("胜率", NOTE_WIN),
        ("标记", NOTE_FLAG),
    ]
    lab_w = 74
    row_lh = 21 if portrait else 19
    pad = 11 if portrait else 10
    box_h = pad * 2 + row_lh * len(rows_info)
    c.rr([x0, y, x1, y + box_h], 14, fill=FORMULA_BG, outline=FORMULA_BD, width=2)
    val_x = x0 + 18 + lab_w
    ry = y + pad
    for lab, val in rows_info:
        c.text(x0 + 18, ry, lab, formula_note, ACCENT, bold=True, anchor="lt")
        ns = c.fit(val, x1 - 14 - val_x, formula_note)
        c.text(val_x, ry, val, ns, INK_SOFT, bold=True, anchor="lt")
        ry += row_lh
    y += box_h + (10 if portrait else 8)

    # 底部免责声明（只留这一行，不展示来源说明）
    c.text(W / 2, H - 32, DISCLAIMER, 19 if portrait else 17, MUTED, bold=True, anchor="mm")

    c.save(out_path)
    return {"layout_end_y": y, "H": H, "path": str(out_path)}


def generate(asof=None, upload=True, out_dir=None, variant="portrait"):
    """生成收益矩阵图（默认竖版）。返回 dict：images / imageUrls / portrait / portraitUrl / count 等。
    variant: portrait | landscape | both。生成失败抛异常，由调用方兜底不阻断主流程。"""
    lib = json.loads(LIB.read_text(encoding="utf-8"))
    if asof:
        asof_d = date.fromisoformat(asof) if isinstance(asof, str) else asof
    else:
        raw = (lib.get("asOf") or "").strip()
        asof_d = date.fromisoformat(raw) if raw else datetime.now(BJ_TZ).date()
    rows = collect_rows(lib, asof_d)
    if not rows:
        raise RuntimeError("E332 收益矩阵无可用样本（成立 1~4 个月、剔除现金类、净值满一个月）")
    model = build_model(rows)
    model["asof"] = asof_d.isoformat()
    # E338：小红书标题 + 文案（随新品推送附带，可整段复制发布）
    note = heat_note(model)
    out = Path(out_dir) if out_dir else OUT_DIR
    out.mkdir(parents=True, exist_ok=True)
    date_compact = asof_d.strftime("%Y%m%d")
    made = []
    if variant in ("portrait", "both"):
        p = out / f"xhs-heatmap-{date_compact}-01.png"
        render(model, 1080, 1440, True, p)
        made.append(("portrait", p))
    if variant in ("landscape", "both"):
        p = out / f"xhs-heatmap-{date_compact}-landscape.png"
        render(model, 1440, 1080, False, p)
        made.append(("landscape", p))
    urls = {}
    if upload:
        try:
            sys.path.insert(0, str(DAILY))
            from img_host import upload_self
            for kind, p in made:
                u = upload_self(p)
                if u:
                    urls[kind] = u
        except Exception as exc:  # noqa: BLE001
            print("E332 收益矩阵图上传异常（图仍落本地）：%s" % str(exc)[:160], file=sys.stderr)
    res = {
        "asof": asof_d.isoformat(),
        "images": [str(p) for _, p in made],
        "imageUrls": [urls.get(k, "") for k, _ in made if urls.get(k)],
        "portrait": str(made[0][1]) if made else "",
        "portraitUrl": urls.get("portrait", ""),
        "count": len(rows),
        "orgs": len(model["orgs"]),
        "groups": len(model["holds"]),
        "window": window_text(rows),
        "formula": FORMULA_MAIN,
        # E338：小红书标题 + 文案
        "note": note,
    }
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--asof", default="", help="基准日期 YYYY-MM-DD（默认取 library.json 的 asOf）")
    ap.add_argument("--no-upload", action="store_true", help="只落本地，不上传图床")
    ap.add_argument("--out-dir", default="", help="输出目录（默认 snapshots/xhs）")
    ap.add_argument("--variant", choices=("portrait", "landscape", "both"), default="portrait")
    args = ap.parse_args()
    res = generate(asof=args.asof or None, upload=not args.no_upload,
                   out_dir=args.out_dir or None, variant=args.variant)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
