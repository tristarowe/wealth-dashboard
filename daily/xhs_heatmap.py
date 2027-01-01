# -*- coding: utf-8 -*-
"""E404（2026-12-31，用户定案）：机构 × 持有期「收益矩阵 2.0」——两张竖版图随每次新品推送一起推。

历史：E332 首版单张「近一月典型收益矩阵」（成立 1~4 个月混在一个样本里）；
用户指出成立 1~29 天的新品近一月收益机械偏低、会拉偏中位数，故 E404 拆成两张各自口径的矩阵：
  ① 满月产品 · 近一个月收益矩阵
     样本 = 成立满 30 天 ~ 4 个月（成立日范围 = T-1 往前推 4 个月 ~ T-1）；
     指标 = 近一个月收益率（以该产品最新净值日为基点往前 30 天当日或之前最近净值日）；
     文件 xhs-heatmap-YYYYMMDD-01.png。
  ② 未满月新品 · 日均万收矩阵
     样本 = 成立 1 ~ 29 天（须至少有一天净值历史）；
     指标 = 成立以来日均万收 = 成立以来每日万份收益的算术平均（元/万元/日）；
     文件 xhs-heatmap-short-YYYYMMDD-01.png。

两张图各自输出一份小红书文案（标题 + 领先组合 + 风险提示 + 标签），互不复用：
  - 满月：MM.DD【收益对比】建行理财近1个月谁更强
  - 未满月：MM.DD【收益对比】未满月新品日均万收谁更强

视觉（沿用用户定稿图稿 1080×1440 逻辑像素，Canvas 2x 原生输出 2160×2880）：
  - 列 = 日开/7/14/30/60/90/180/365天（未满月图默认 7 列，去掉空的 365 天）；
  - 持有期分桶：0→日开；≤10→7；≤20→14；≤45→30；≤75→60；≤135→90；≤210→180；其余→365；
  - 格子 = 中位数 + n=X；可靠样本（n≥3）且胜率≥75% 追加金色放大 ★；n≤2 降饱和 + 灰框；
  - 表头持有期下方 n=X；机构行左侧彩色圆点（ORG_COLOR）、机构名去「理财」、下方 n=X 合计；
  - 底部「全市场中位」行按各列中位数横向色阶着色（不带 n）；
  - 比色：列内相对位置与行内相对位置各占一半；不再放任何图例（颜色渐变条也取消），
    口径两行直接承接表格底部：note1 说明样本口径，note2 含「中位数不易被极端值拉偏」
    「★=胜率≥75%且n≥3」「灰框 n≤2 仅供参考」「历史业绩不代表未来」；
  - 标题下方梯度分割线 + 日期/成立日范围/样本数副标题；底部口径两行 + 📕meimeifire 水印 + 免责声明。

保留的历史能力：E332 单张矩阵基础框架、E333/E334 格子主数值改中位数（不被极端值拉偏）、
胜率★与 n≤2 灰框、E335/E336/E337 口径说明模块与版式锚点、E341 输出 2x 原生分辨率、
E342 字体跨平台自适应与 emoji 降级、E344 纯矢量书本图标、E355 Linux NotoSansCJK 取简中(SC)变体。
"""
import argparse
import calendar
import json
import os
import re
import statistics as st
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
DAILY = Path(__file__).resolve().parent
LIB = DAILY / "library.json"
OUT_DIR = ROOT / "snapshots" / "xhs"
if str(DAILY) not in sys.path:
    sys.path.insert(0, str(DAILY))
import xhs_blank_wm as BWM  # noqa: E402  (E411 空白区域水印)
BJ_TZ = timezone(timedelta(hours=8))

# 与 daily/xhs_note.py 一致的天蓝配色
ORG_COLOR = {
    "建信理财": "#2B7AC7", "中银理财": "#C9754F", "贝莱德建信理财": "#1F5F9E", "交银理财": "#6AA9DA",
    "浦银理财": "#1E7FB0", "光大理财": "#B5613F", "中邮理财": "#8FC2E8", "信银理财": "#2B9BD0",
    "招银理财": "#A9D2EE", "民生理财": "#7A93A5", "农银理财": "#4A90C9",
}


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


# E342：字体按平台自适应——Windows 用微软雅黑（开发环境），Linux（GitHub Actions CI /
# 本地沙箱）fallback 到 fonts-noto-cjk（workflow 每轮 apt 安装，路径固定）。
# E344：水印书本图标走 Canvas.book_icon() 纯矢量绘制，不再依赖 emoji 字体。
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
STAR_COLOR = (232, 148, 24)
SHADOW = (226, 234, 243)
FORMULA_BG = (236, 245, 252)
FORMULA_BD = (175, 216, 238)

FORMULA_MAIN = "近一月收益 =（最新净值 ÷ 30天前净值 − 1）× 100%"
DISCLAIMER = "理财非存款 · 投资须谨慎 · 以产品说明书为准 · 不构成投资建议"
SIGN_TEXT = "From 美美FIRE了"

# 两张矩阵的固定持有期列（未满月图默认去掉空的 365 天，见 short_holds）
HOLD_BUCKETS = (0, 7, 14, 30, 60, 90, 180, 365)
SHORT_HOLD_BASE = (0, 7, 14, 30, 60, 90, 180)
# 现金管理/活期类补充名单：R1、净值恒 1.0、按万份收益计，不纳入收益矩阵（E404 实测补齐）
CASH_LIKE_NAMES = ("阳光碧乐活", "邮鸿宝")

# 两张图的推送/文案标签（notify.py、newprod_watch.py 复用）
HEAT_LABEL = "机构×持有期·满月产品近一个月收益矩阵"
HEAT_SHORT_LABEL = "机构×持有期·未满月新品日均万收矩阵"

# E338：小红书文案（随新品推送附带，可整段复制发布）
HEAT_TOP_N = 7          # 「可靠样本里的领先组合」最多列几行
# E340（2026-12-22，用户定案）：标题上限 24 字符（小红书实际可显示 22+ 字符，标题以用户定案为准）。
HEAT_TITLE_MAX = 24
HEAT_TAGS = ("#建行理财 #银行理财 #理财收益 #稳健理财 #理财日记 #收益矩阵 "
             "#理财新品 #低风险理财 #金融理财 #小白理财")

# E404：两张矩阵的版式/文案配置（满月=近一个月收益率；未满月=成立以来日均万收）
MATRIX_KINDS = {
    "main": {
        "file": "xhs-heatmap-{compact}-01.png",
        "label": HEAT_LABEL,
        "title_parts": [("满月产品", ACCENT), ("近一个月收益矩阵", INK_STRONG)],
        "unit": "pct",
        "row_h": 90,
        "note1": "口径：样本成立满30天~4个月，取近一个月收益率",
        "note2": "格子=同机构×持有期中位收益率（中位数不易被极端值拉偏）；★=胜率≥75%且n≥3；灰框 n≤2 仅供参考；历史业绩不代表未来",
        "note_prefix": "%s【收益对比】建行理财近1个月谁更强",
        "note_head": "🔥 可靠样本里的领先组合（n≥3）",
        "note_top": "📊 %s 满月产品 · 近1个月收益矩阵",
    },
    "short": {
        "file": "xhs-heatmap-short-{compact}-01.png",
        "label": HEAT_SHORT_LABEL,
        "title_parts": [("未满月新品", ACCENT), ("日均万收矩阵", INK_STRONG)],
        "unit": "num",
        "row_h": 106,
        "note1": "口径：成立以来日均万收 = 成立以来每日万份收益的算术平均（元/万元/日）",
        "note2": "格子=同机构×持有期中位日均万收（中位数不易被极端值拉偏）；★=胜率≥75%且n≥3；灰框 n≤2 仅供参考；历史业绩不代表未来",
        "note_prefix": "%s【收益对比】未满月新品日均万收谁更强",
        "note_head": "🔥 成立以来日均万收领先组合（n≥3，元/万元/日）",
        "note_top": "📊 %s 未满月新品 · 成立以来日均万收矩阵（元/万元/日）",
    },
}

# E404：小红书正文 emoji 序号（手机端排版清晰、整段可直接复制发布）
NOTE_KEYCAPS = ("1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟")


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


def hold_label(d):
    """持有期列名：0=日开，其余为 N天。"""
    return "日开" if d == 0 else "%d天" % d


def is_cash(it):
    """现金管理类判定：名称含 现金管理/现金宝，或中银「乐享天天」（净值恒 1.0000）。
    光大「乐享天天购」是固收日开/持有期产品，不算。"""
    s = (it.get("short") or "") + (it.get("name") or "")
    if "现金管理" in s or "现金宝" in s:
        return True
    if it.get("orgShort") == "中银理财" and "乐享天天" in s:
        return True
    return False


def is_cash_like(it):
    """E404：现金管理类 + R1 活期类（阳光碧乐活 / 邮鸿宝，净值恒 1.0 按万份收益计）统一剔除。"""
    if is_cash(it):
        return True
    s = (it.get("short") or "") + (it.get("name") or "")
    return any(k in s for k in CASH_LIKE_NAMES)


def parse_hold(it):
    """E404：持有期解析链——简称/全名 → 公告标题（如「（每日开放）」「（最低持有120天）」）→
    贝淳系列同系列规则（14-22 期及 27-29 期均为每日开放，无标题的 23-26 期按日开）。"""
    nm = it.get("short") or it.get("name") or ""
    hd = hold_days(nm)
    if hd is None:
        hd = hold_days(it.get("noticeTitle") or "")
    if hd is None and nm.startswith("贝淳") and nm.endswith("期"):
        hd = 0
    return hd


def bucket_hold(hd):
    """E404：持有期归入 8 个归档列。"""
    if hd == 0:
        return 0
    if hd <= 10:
        return 7
    if hd <= 20:
        return 14
    if hd <= 45:
        return 30
    if hd <= 75:
        return 60
    if hd <= 135:
        return 90
    if hd <= 210:
        return 180
    return 365


def short_holds(rows):
    """E404：未满月矩阵列 = 日开~180天共 7 列；若真有 365 天新品落入样本才补该列，防数据丢失。"""
    base = list(SHORT_HOLD_BASE)
    if any(r["hold"] == 365 for r in rows):
        base.append(365)
    return base


def calc_one_month(it, asof):
    """近一个月收益率：最新净值日 vs 往前 30 天当日或之前最近净值日（基点=产品自己的最新净值日）。"""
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


def collect_matrices(lib, asof):
    """E404：一次扫描产出两张矩阵的样本（均为 product dict，含 org/hold/val/inc/age）。

    - 候选池：成立日 ∈ [T-1 往前推 4 个月, T-1]（T 为基准日 asof，T-1 为其前一天）；
    - 剔除现金管理类/活期类；持有期必须可解析；至少有一天净值历史（最新净值日 − 成立日 ≥ 1 天）；
    - 满月：成立天数（最新净值日 − 成立日）≥ 30 且近一个月收益率可算（val = ret %）；
    - 未满月：成立天数 1~29；val = 成立以来每日万份收益 per10k 的算术平均（元/万元/日）。
    """
    anchor = asof - timedelta(days=1)
    lo4 = months_before(anchor, 4).isoformat()
    hi4 = anchor.isoformat()
    main_rows, short_rows = [], []
    for it in lib.get("items") or []:
        inc = it.get("inception") or ""
        if not (lo4 <= inc <= hi4):
            continue
        if is_cash_like(it):
            continue
        hd = parse_hold(it)
        if hd is None:
            continue
        ds = it.get("dates") or []
        nav = it.get("nav") or []
        p10 = it.get("per10k") or []
        pairs = []
        for i, d in enumerate(ds):
            v = nav[i] if i < len(nav) else None
            if v is None or d > anchor.isoformat():
                continue
            pairs.append((date.fromisoformat(d), float(v), p10[i] if i < len(p10) else None))
        if not pairs:
            continue
        pairs.sort(key=lambda x: x[0])
        inc_d = date.fromisoformat(inc) if inc else pairs[0][0]
        age = (pairs[-1][0] - inc_d).days
        if age < 1:
            continue
        base = {"org": it.get("orgShort") or it.get("org") or "", "hold": bucket_hold(hd),
                "inc": inc_d.isoformat(), "age": age,
                "short": it.get("short") or it.get("name") or ""}
        if age >= 30:
            r1 = calc_one_month(it, anchor)
            if r1:
                main_rows.append(dict(base, val=r1["ret"]))
        else:
            vals = [float(p) for d, _v, p in pairs if p is not None and d >= inc_d]
            if vals:
                short_rows.append(dict(base, val=round(sum(vals) / len(vals), 4)))
    return {"main": main_rows, "short": short_rows, "lo": lo4, "hi": hi4}


def collect_rows(lib, asof):
    """兼容旧调用：返回满月矩阵样本（附加 ret=近一个月收益率）。"""
    return [dict(r, ret=r["val"]) for r in collect_matrices(lib, asof)["main"]]


def build_model(rows, holds=None):
    """按持有期分组 -> 机构中位数/胜率 -> 列内/行内相对位置 -> 单元格颜色。

    格子主数值 = 中位数（典型水平）；胜率 = 该格产品跑赢「同持有期全样本中位数」的比例，
    ≥0.75 且 n≥3 标 ★；n≤2 为不可靠样本，降饱和 + 灰框，避免个别产品冒充机构实力。
    holds 缺省时取样本中出现的持有期（旧单测依赖此行为）；出图时显式传入固定列。
    """
    rows = list(rows or [])
    org_totals = Counter(r["org"] for r in rows)
    orgs = [o for o, _ in org_totals.most_common()]
    if holds is None:
        holds = sorted(set(r["hold"] for r in rows))
    holds = list(holds)
    by_group = {}
    for h in holds:
        vals = [r["val"] for r in rows if r["hold"] == h]
        by_group[h] = {"n": len(vals), "median": st.median(vals) if vals else None}
    col_bounds, row_bounds, med_cache = {}, {}, {}
    for h in holds:
        meds = []
        for o in orgs:
            vals = [r["val"] for r in rows if r["org"] == o and r["hold"] == h]
            if vals:
                med_cache[(o, h)] = st.median(vals)
                meds.append(med_cache[(o, h)])
        col_bounds[h] = (min(meds), max(meds)) if meds else (0.0, 0.0)
    for o in orgs:
        meds = [med_cache[(o, h)] for h in holds if (o, h) in med_cache]
        row_bounds[o] = (min(meds), max(meds)) if meds else (0.0, 0.0)
    cells = {}
    for o in orgs:
        cells[o] = {}
        for h in holds:
            vals = [r["val"] for r in rows if r["org"] == o and r["hold"] == h]
            if not vals:
                continue
            v = med_cache[(o, h)]
            base = by_group[h]["median"]
            win = (sum(1 for x in vals if x > base) / len(vals)) if base is not None else 0.0
            cmin, cmax = col_bounds[h]
            rmin, rmax = row_bounds[o]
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
            reliable = len(vals) >= 3
            if not reliable:
                # 样本≤2 降饱和 + 灰框，明示「个别产品表现」不等于机构实力
                alpha *= 0.55
                bg = blend(WHITE, TERRA if v < 0 else ACCENT, alpha)
                fg = WHITE if alpha > 0.52 else (TERRA_DARK if v < 0 else INK_STRONG)
            cells[o][h] = {"v": v, "win": win, "n": len(vals), "reliable": reliable,
                           "bg": bg, "fg": fg, "alpha": alpha}
    return {"rows": rows, "orgs": orgs, "org_totals": org_totals, "holds": holds,
            "by_group": by_group, "cells": cells}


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

    def ink_h(self, s, size, bold=False):
        f = get_font(size, bold)
        b = self.d.textbbox((0, 0), s, font=f, anchor="mm")
        return (b[3] - b[1]) / self.S

    def ctext(self, cx, cy, s, size, fill, bold=False, emoji=False):
        """E406（用户定案）：按墨迹边界把文字精确居中到 (cx, cy)，方框内上下左右都居中。"""
        f = get_font(size, bold, emoji)
        kw = {"embedded_color": True} if emoji else {}
        b = self.d.textbbox((0, 0), s, font=f, anchor="mm", **kw)
        ox, oy = (b[0] + b[2]) / 2 / self.S, (b[1] + b[3]) / 2 / self.S
        self.text(cx - ox, cy - oy, s, size, fill, bold=bold, anchor="mm", emoji=emoji)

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

    def blank_wm(self, cx, cy, size, text=None, angle=None, rgba=None):
        """E411：在空白区域中心 (cx, cy) 画淡淡倾斜水印「@美美FIRE了」（PIL 2x 抗锯齿旋转）。"""
        text = BWM.BLANK_WM_TEXT if text is None else text
        angle = BWM.BLANK_WM_ANGLE if angle is None else angle
        rgba = BWM.BLANK_WM_RGBA if rgba is None else rgba
        s = self.S
        f = get_font(size, True)
        b = self.d.textbbox((0, 0), text, font=f)
        w, h = b[2] - b[0], b[3] - b[1]
        pad = 10 * s
        layer = Image.new("RGBA", (w + 2 * pad, h + 2 * pad), (0, 0, 0, 0))
        ImageDraw.Draw(layer).text((pad - b[0], pad - b[1]), text, font=f, fill=rgba)
        layer = layer.rotate(angle, expand=True, resample=Image.BICUBIC)
        x = round(cx * s - layer.width / 2)
        y = round(cy * s - layer.height / 2)
        self.img.paste(layer, (x, y), layer)

    def save(self, path):
        # E341（2026-12-22，用户反馈「小红书图片放大看模糊」）：不再把 2x 画布缩回 1x，
        # 直接输出 2x 原生分辨率（2160×2880）；PNG 无损 + optimize。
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


def _inception_range(rows):
    ds = sorted(r["inc"] for r in rows if r.get("inc"))
    if not ds:
        return "", ""
    return ds[0][5:].replace("-", "."), ds[-1][5:].replace("-", ".")


def render(model, kind, out_path):
    """E404：渲染一张收益矩阵（逻辑 1080×1440，Canvas 2x 原生输出 2160×2880）。"""
    rows, orgs, holds = model["rows"], model["orgs"], model["holds"]
    cells, by_group = model["cells"], model["by_group"]
    cfg = MATRIX_KINDS[kind]
    unit = cfg["unit"]
    W, Hh = 1080, 1440
    c = Canvas(W, Hh, BG)

    # 标题：机构 × 持有期 · {满月产品}{近一个月收益矩阵}
    c.text(28, 24, "机构 × 持有期 · ", 38, INK_STRONG, bold=True)
    tx = 28 + c.tw("机构 × 持有期 · ", 38, True)
    for seg, seg_col in cfg["title_parts"]:
        c.text(tx, 24, seg, 38, seg_col, bold=True)
        tx += c.tw(seg, 38, True)
    try:
        mmdd = date.fromisoformat(model.get("asof") or "").strftime("%m.%d")
    except ValueError:
        mmdd = ""
    lo_mm, hi_mm = _inception_range(rows)
    if kind == "main":
        sub = "%s · 成立 %s~%s · 共 %d 只 / %d 家机构" % (mmdd, lo_mm, hi_mm, len(rows), len(orgs))
    else:
        sub = "%s · 成立 %s~%s · 1~29天 · 单位：元/万元/日 · 共 %d 只 / %d 家机构" % (
            mmdd, lo_mm, hi_mm, len(rows), len(orgs))
    # E409（用户定案）：整体字号统一放大，手机端不放大也能看清
    c.text(28, 78, sub, 18, INK_SOFT, bold=True)
    gradient_line(c, 28, W - 28, 105, ACCENT, 0.16, h=1)
    c.text(W - 28, 32, SIGN_TEXT, 20, SIGN_COLOR, bold=True, anchor="rt")

    # E409：机构名放大到 22 后最长「贝莱德建信」(110px) 需更宽的标签列，126→144
    gx0, label_w = 20, 144
    col_w = (W - gx0 - 20 - label_w) / len(holds)
    hdr_y, hdr_h = 116, 64
    base_row_h = cfg["row_h"]
    # 11 行以内用定稿行高；机构更多时等比压缩，保证底部说明/水印不被挤出
    avail_h = 1272 - (hdr_y + hdr_h + 6)
    row_h = min(base_row_h, int(avail_h / max(len(orgs) + 1, 1)))
    cell_h = row_h - 4

    c.ctext(gx0 + label_w / 2, hdr_y + hdr_h / 2, "机构 \\ 持有期", 16, INK_SOFT, bold=True)
    for j, h in enumerate(holds):
        cx = gx0 + label_w + j * col_w
        c.rr([cx + 2, hdr_y, cx + col_w - 2, hdr_y + hdr_h], 10, fill=HEAD_BG, outline=HEAD_BD, width=1.2)
        # E406：表头方框内「持有期 + n=X」整组上下左右居中；E409：持有期 22、n=X 全图统一 16
        hlbl, hntxt = hold_label(h), "n=%d" % by_group[h]["n"]
        h1, h2, hgap = c.ink_h(hlbl, 22, True), c.ink_h(hntxt, 16, True), 6
        htop = hdr_y + (hdr_h - (h1 + hgap + h2)) / 2
        c.ctext(cx + col_w / 2, htop + h1 / 2, hlbl, 22, INK_STRONG, bold=True)
        c.ctext(cx + col_w / 2, htop + h1 + hgap + h2 / 2, hntxt, 16, INK_SOFT, bold=True)

    y = hdr_y + hdr_h + 6
    y_rows0 = y  # E411：空白格水印按行高定位
    blank_occ = []  # E411：True=有数据格，False=空白格
    for o in orgs:
        blank_occ.append([cells[o].get(h) is not None for h in holds])
        disp = o[:-2] if o.endswith("理财") else o
        dot_x, dot_y = gx0 + 13, y + row_h / 2
        c.ellipse([dot_x - 5, dot_y - 5, dot_x + 5, dot_y + 5], fill=hex2rgb(ORG_COLOR.get(o, "#7A93A5")))
        name_x = gx0 + 22 + (label_w - 22) / 2
        # E406：机构名 + n=X 整组在行内上下居中；E409：机构名 18→22、n=X 14→16
        dsz = c.fit(disp, label_w - 28, 22, True)
        d_ntxt = "n=%d" % model["org_totals"].get(o, 0)
        d1, d2, dgap = c.ink_h(disp, dsz, True), c.ink_h(d_ntxt, 16, True), 6
        dtop = y + (row_h - (d1 + dgap + d2)) / 2
        c.ctext(name_x, dtop + d1 / 2, disp, dsz, INK_STRONG, bold=True)
        c.ctext(name_x, dtop + d1 + dgap + d2 / 2, d_ntxt, 16, MUTED, bold=True)
        for j, h in enumerate(holds):
            cx = gx0 + label_w + j * col_w + 2
            cw = col_w - 4
            cc = cells[o].get(h)
            if cc is None:
                c.rr([cx, y, cx + cw, y + cell_h], 8, fill=(249, 251, 253))
                continue
            outline = blend(WHITE, INK_SOFT, 0.42) if not cc["reliable"] else None
            c.rr([cx, y, cx + cw, y + cell_h], 8, fill=cc["bg"], outline=outline, width=1.2)
            if unit == "pct":
                txt = ("+" if cc["v"] > 0 else "") + "%.2f%%" % cc["v"]
                vs = 24
            else:
                txt = ("-" if cc["v"] < 0 else "") + "%.2f" % abs(cc["v"])
                vs = 26
            vs = c.fit(txt, cw - 8, vs, True)
            # E406（用户定案）：数值 + n=X(+★) 整组在方框内上下左右都居中
            n_txt = "n=%d" % cc["n"]
            # E407（用户定案）：n=X 全图统一放大到 16（满月/未满月一致），★ 同步放大到 19
            ns = 16
            star_on = cc["reliable"] and cc["win"] >= 0.75
            vh = c.ink_h(txt, vs, True)
            nh = max(c.ink_h(n_txt, ns, True), c.ink_h("★", 19, True) if star_on else 0)
            vgap = 6
            vtop = y + (cell_h - (vh + vgap + nh)) / 2
            vcy, ncy = vtop + vh / 2, vtop + vh + vgap + nh / 2
            c.ctext(cx + cw / 2, vcy, txt, vs, cc["fg"], bold=True)
            if star_on:
                # ★ 单独用金色放大绘制：用户反馈缩小后容易漏看（万收矩阵只有 1 格达标）
                w_n, w_s = c.tw(n_txt, ns, True), c.tw("★", 19, True)
                nx0 = cx + cw / 2 - (w_n + 3 + w_s) / 2
                c.ctext(nx0 + w_n / 2, ncy, n_txt, ns, cc["fg"], bold=True)
                c.ctext(nx0 + w_n + 3 + w_s / 2, ncy, "★", 19, STAR_COLOR, bold=True)
            else:
                c.ctext(cx + cw / 2, ncy, n_txt, ns, cc["fg"], bold=True)
        y += row_h

    # E411（用户定案）：空白格按连通矩形补淡淡倾斜水印「@美美FIRE了」，字号随空白区大小自适应
    for r0, r1, c0, c1 in BWM.blank_rects(blank_occ):
        rx0 = gx0 + label_w + c0 * col_w + 2
        rx1 = gx0 + label_w + (c1 + 1) * col_w - 2
        ry0 = y_rows0 + r0 * row_h
        ry1 = y_rows0 + r1 * row_h + cell_h
        size = BWM.fit_size(rx1 - rx0, ry1 - ry0)
        if size:
            c.blank_wm((rx0 + rx1) / 2, (ry0 + ry1) / 2, size)

    # 全市场中位行（横向色阶，不带 n）
    y += 2
    c.rect([gx0, y - 1, W - 20, y + 1], fill=blend(WHITE, INK_SOFT, 0.25))
    # E406：全市场中位两行与右侧方框整组上下左右居中
    m_mid = y + 6 + cell_h / 2
    # E407：全市场中位标签放大；中位数值与同单位格子主数值同字号（24/26），不再缩小
    msz = 24 if unit == "pct" else 26
    # E409：中位项目名与机构名同字号 22，副标签 12→14
    ml1, ml2, mlgap = c.ink_h("全市场中位", 22, True), c.ink_h("各持有期基准", 14, True), 6
    mtop = m_mid - (ml1 + mlgap + ml2) / 2
    c.ctext(gx0 + label_w / 2, mtop + ml1 / 2, "全市场中位", 22, ACCENT_DEEP, bold=True)
    c.ctext(gx0 + label_w / 2, mtop + ml1 + mlgap + ml2 / 2, "各持有期基准", 14, MUTED, bold=True)
    mvals = [by_group[h]["median"] for h in holds if by_group[h]["median"] is not None]
    mmin, mmax = (min(mvals), max(mvals)) if mvals else (0, 0)
    for j, h in enumerate(holds):
        cx = gx0 + label_w + j * col_w + 2
        cw = col_w - 4
        mv = by_group[h]["median"]
        if mv is None:
            c.rr([cx, y + 6, cx + cw, y + 6 + cell_h], 8, fill=blend(WHITE, HEAD_BG, 0.55),
                 outline=HEAD_BD, width=1)
            continue
        rank = 0.5 if mmax <= mmin else (mv - mmin) / (mmax - mmin)
        if mv < 0:
            ma = 0.30 + 0.35 * rank
            mfg = WHITE if ma > 0.55 else TERRA_DARK
            mb = TERRA
        else:
            ma = 0.10 + 0.80 * rank
            mfg = WHITE if ma > 0.52 else ACCENT_DEEP
            mb = ACCENT
        c.rr([cx, y + 6, cx + cw, y + 6 + cell_h], 8, fill=blend(WHITE, mb, ma),
             outline=HEAD_BD, width=1)
        if unit == "pct":
            mt = ("+" if mv > 0 else "") + "%.2f%%" % mv
        else:
            mt = ("-" if mv < 0 else "") + "%.2f" % abs(mv)
        c.ctext(cx + cw / 2, m_mid, mt, c.fit(mt, cw - 8, msz, True), mfg, bold=True)

    # E405（用户定案）：整行图例取消（含颜色渐变条与灰框图例）；口径说明直接承接表格底部，
    # 「灰框 n≤2 仅供参考」并入 note2 句子中；下方仅保留 meimeifire 水印胶囊
    # E409：口径两行 12.2→15，行距 27，紧贴中位行底部且不压水印胶囊
    note_y = y + 6 + cell_h + 24
    c.text(gx0, note_y, cfg["note1"], 15, INK_SOFT, bold=True)
    c.text(gx0, note_y + 27, cfg["note2"], 15, MUTED, bold=True)

    # 📕meimeifire 水印胶囊（纯矢量书本，避免跨平台 emoji 字体缺失）
    wtxt, wfont = "meimeifire", 16
    tw_ = c.tw(wtxt, wfont, True)
    em_w = wfont * c.BOOK_W_RATIO
    cap_w, cap_h = tw_ + em_w + 26, 28
    cap_x0 = W / 2 - cap_w / 2
    cap_cy = 1374
    c.rr([cap_x0, cap_cy - cap_h / 2, cap_x0 + cap_w, cap_cy + cap_h / 2], 14,
         fill=(250, 252, 254), outline=blend(BG, ACCENT, 0.18), width=1.5)
    c.book_icon(cap_x0 + 8, cap_cy, wfont)
    c.text(cap_x0 + 8 + em_w + 4, cap_cy, wtxt, wfont, blend(BG, ACCENT_DEEP, 0.42),
           bold=True, anchor="lm")
    c.text(W // 2, Hh - 26, DISCLAIMER, 15, MUTED, bold=True, anchor="mt")
    c.save(out_path)
    return {"layout_end_y": y, "H": Hh, "path": str(out_path)}


def heat_note(model, kind="main"):
    """E338/E404：由矩阵数据自动生成该图专属的小红书标题 + 文案（两张图各一份，数字与格子同源）。
    E340（用户定案）精简结构；E404 起注重手机端排版、可直接整段复制发布：
    📊 日期+图名 → 🔥 领先组合（n≥3，emoji 序号逐行）→ 分割线 → 💡 风险提示 → 两行话题标签。"""
    cfg = MATRIX_KINDS.get(kind, MATRIX_KINDS["main"])
    orgs, holds = model.get("orgs") or [], model.get("holds") or []
    cells = model.get("cells") or {}
    try:
        mmdd = date.fromisoformat(model.get("asof") or "").strftime("%m.%d")
    except ValueError:
        mmdd = ""
    title = cfg["note_prefix"] % mmdd
    if len(title) > HEAT_TITLE_MAX:
        title = "%s【收益对比】机构×持有期实测" % mmdd
    idx = {o: i for i, o in enumerate(orgs)}
    rel = []
    for o in orgs:
        for d in holds:
            cc = cells.get(o, {}).get(d)
            if cc and cc["reliable"]:
                rel.append((round(cc["v"], 4), idx[o], d, o, cc))
    rel.sort(key=lambda t: (-t[0], t[1], t[2]))
    lines = [cfg["note_top"] % mmdd]
    if rel:
        lines += ["", cfg["note_head"]]
        for i, (_v, _i, d, o, cc) in enumerate(rel[:HEAT_TOP_N]):
            star = " ★" if cc["win"] >= 0.75 else ""
            no = NOTE_KEYCAPS[i] if i < len(NOTE_KEYCAPS) else "·"
            if cfg["unit"] == "pct":
                lines.append("%s %s｜%s｜%+.2f%%（n=%d · 胜率%.0f%%%s）" % (
                    no, o, hold_label(d), cc["v"], cc["n"], cc["win"] * 100, star))
            else:
                lines.append("%s %s｜%s｜%.2f（n=%d · 胜率%.0f%%%s）" % (
                    no, o, hold_label(d), cc["v"], cc["n"], cc["win"] * 100, star))
    lines += ["", "——————————",
              "💡 理财非存款，投资须谨慎；以产品说明书为准，不构成投资建议。", ""]
    tags = HEAT_TAGS.split()
    half = (len(tags) + 1) // 2
    lines.append(" ".join(tags[:half]))
    lines.append(" ".join(tags[half:]))
    return {"title": title, "body": "\n".join(lines)}


def generate(asof=None, upload=True, out_dir=None, variant="portrait"):
    """E404：生成当日两张收益矩阵（满月/未满月）与各自小红书文案。
    返回 dict：images/imageUrls（两张顺序：满月、未满月）、portrait/portraitUrl（满月）、
    shortPortrait/shortPortraitUrl（未满月）、note/shortNote、counts 等。
    生成失败抛异常，由调用方兜底不阻断主流程。variant 保留参数兼容，两张图均为竖版。"""
    lib = json.loads(LIB.read_text(encoding="utf-8"))
    if asof:
        asof_d = date.fromisoformat(asof) if isinstance(asof, str) else asof
    else:
        raw = (lib.get("asOf") or "").strip()
        asof_d = date.fromisoformat(raw) if raw else datetime.now(BJ_TZ).date()
    data = collect_matrices(lib, asof_d)
    main_rows, short_rows = data["main"], data["short"]
    if not main_rows and not short_rows:
        raise RuntimeError("E404 收益矩阵无可用样本（成立 1~120 天、剔除现金类、净值/万收可算）")
    out = Path(out_dir) if out_dir else OUT_DIR
    out.mkdir(parents=True, exist_ok=True)
    compact = asof_d.strftime("%Y%m%d")
    made, charts = [], {}
    for kind, rows, holds in (("main", main_rows, list(HOLD_BUCKETS)),
                              ("short", short_rows, short_holds(short_rows))):
        if not rows:
            continue
        model = build_model(rows, holds)
        model["asof"] = asof_d.isoformat()
        p = out / MATRIX_KINDS[kind]["file"].format(compact=compact)
        render(model, kind, p)
        charts[kind] = {"model": model, "path": str(p), "note": heat_note(model, kind),
                        "count": len(rows), "orgs": len(model["orgs"]), "groups": len(holds)}
        made.append((kind, p))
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
            print("E404 收益矩阵图上传异常（图仍落本地）：%s" % str(exc)[:160], file=sys.stderr)
    main_c, short_c = charts.get("main") or {}, charts.get("short") or {}
    return {
        "asof": asof_d.isoformat(),
        "images": [str(p) for _, p in made],
        "imageUrls": [urls[k] for k, _ in made if urls.get(k)],
        "portrait": main_c.get("path", ""),
        "portraitUrl": urls.get("main", ""),
        "shortPortrait": short_c.get("path", ""),
        "shortPortraitUrl": urls.get("short", ""),
        "count": main_c.get("count", 0),
        "orgs": main_c.get("orgs", 0),
        "groups": main_c.get("groups", 0),
        "shortCount": short_c.get("count", 0),
        "shortOrgs": short_c.get("orgs", 0),
        "counts": {"main": main_c.get("count", 0), "short": short_c.get("count", 0)},
        "formula": FORMULA_MAIN,
        "note": main_c.get("note", {}),
        "shortNote": short_c.get("note", {}),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--asof", default="", help="基准日期 YYYY-MM-DD（默认取 library.json 的 asOf）")
    ap.add_argument("--no-upload", action="store_true", help="只落本地，不上传图床")
    ap.add_argument("--out-dir", default="", help="输出目录（默认 snapshots/xhs）")
    ap.add_argument("--variant", default="portrait", help="兼容保留参数（两张图均为竖版）")
    args = ap.parse_args()
    res = generate(asof=args.asof or None, upload=not args.no_upload,
                   out_dir=args.out_dir or None, variant=args.variant)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
