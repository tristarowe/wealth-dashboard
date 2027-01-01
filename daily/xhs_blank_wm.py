# -*- coding: utf-8 -*-
"""E411（2026-12-31，用户定案）：所有小红书图片空白区域加淡淡水印「@美美FIRE了」。

统一口径：
  - 文案固定 "@美美FIRE了"；颜色走品牌深蓝 rgba(14,74,114,.085)（PIL 端 alpha=22/255），
    倾斜 -15°（PIL 端逆时针 +15°），淡淡一层但手机端可辨认；
  - 字号按空白区域自适应（空白越大字号越大）：旋转后的外接框宽 ≤ 空白区宽 84%、
    高 ≤ 空白区高 60%，取两者都能容纳的最大字号；
    · PIL 端（收益矩阵）：fit_size(region_w, region_h) 直接算逻辑像素字号；
    · HTML 端（新品预告图 / 万收全榜分页）：用 CSS 容器查询单位 cqw/cqh 按容器实际
      宽高自动换算（.bwm 容器内 span 字号 = min(FILL_W*100/aw cqw, FILL_H*100/ah cqh)）；
  - 空白区域 = 表格无数据的空白格、泳道下方空位、分页底部剩余空间；只画在空白区，不压正文。
  - 极小空白（容器高 < 90px 或算得字号 < 9px）不出水印，避免糊成一团。
"""
import math

BLANK_WM_TEXT = "@美美FIRE了"
BLANK_WM_ANGLE = 15                    # 逆时针角度（对应 CSS rotate(-15deg)）
BLANK_WM_RGBA = (14, 74, 114, 22)      # PIL 端 RGBA（约 .086 透明度）
BLANK_WM_CSS_COLOR = "rgba(14,74,114,.085)"
# 微软雅黑 Bold 实测：字号 100px 时 "@美美FIRE了" 宽 619.5、墨迹高 97.5
_W100 = 619.5
_H100 = 97.5
FILL_W = 0.84                          # 旋转外接框宽上限 / 空白区宽
FILL_H = 0.60                          # 旋转外接框高上限 / 空白区高


def _rot_basis(angle=BLANK_WM_ANGLE):
    """返回 (AW, AH)：字号 1px 时旋转后的外接框宽/高（像素）。"""
    rad = math.radians(angle)
    c, s = math.cos(rad), math.sin(rad)
    return (_W100 * c + _H100 * s) / 100.0, (_W100 * s + _H100 * c) / 100.0


def fit_size(region_w, region_h, min_size=9.0, max_size=160.0):
    """按空白区域宽高算能完整容纳水印的最大字号（逻辑像素）；过小返回 0（不出水印）。"""
    aw, ah = _rot_basis()
    if region_w <= 0 or region_h <= 0:
        return 0.0
    size = min(FILL_W * region_w / aw, FILL_H * region_h / ah)
    if size < min_size:
        return 0.0
    return min(size, max_size)


def cq_font_size_css():
    """HTML 端字号：容器宽=100cqw、高=100cqh，字号随容器实际大小自动缩放。"""
    aw, ah = _rot_basis()
    cw = FILL_W * 100.0 / aw
    ch = FILL_H * 100.0 / ah
    return "clamp(9px,min(%.2fcqw,%.2fcqh),160px)" % (cw, ch)


# HTML 端通用样式：.bwm 为空白区域容器（container-type:size），span 自动按空白大小定字号
BLANK_WM_CSS = (
    ".bwm{display:flex;align-items:center;justify-content:center;min-width:0;min-height:0;"
    "overflow:hidden;pointer-events:none;user-select:none;container-type:size;position:relative}\n"
    ".bwm>span{display:block;white-space:nowrap;line-height:1;font-weight:900;letter-spacing:.02em;"
    "font-family:inherit;color:" + BLANK_WM_CSS_COLOR + ";transform:rotate(-15deg);"
    "font-size:" + cq_font_size_css() + "}\n"
    "@container (max-height:90px){.bwm>span{display:none}}\n"
)


def html_div(extra_style="", extra_class=""):
    """生成空白区域水印 HTML 片段（extra_style 用于 grid-area / flex 等定位）。"""
    st = (' style="%s"' % extra_style) if extra_style else ""
    cls = ("bwm " + extra_class).strip()
    return '<div class="%s" aria-hidden="true"%s><span>%s</span></div>' % (
        cls, st, BLANK_WM_TEXT)


def blank_rects(occ):
    """把网格空白格（occ[r][c] is False）拆成互不重叠的全空白矩形 [(r0,r1,c0,c1)]（含端点）。

    每轮取面积最大的全空白矩形（直方图栈法），先大后小——大块空白得到大字号水印，
    零散小空白得到小字号水印，正好对应「大小按空白区域调整」。
    """
    if not occ or not occ[0]:
        return []
    R, C = len(occ), len(occ[0])
    used = [[bool(occ[r][c]) for c in range(C)] for r in range(R)]
    rects = []
    while True:
        best = None  # (area, r0, r1, c0, c1)
        heights = [0] * C
        for r in range(R):
            for c in range(C):
                heights[c] = 0 if used[r][c] else heights[c] + 1
            stack = []  # (start_col, height)
            for c in range(C + 1):
                h = heights[c] if c < C else 0
                start = c
                while stack and stack[-1][1] >= h:
                    sc, sh = stack.pop()
                    area = sh * (c - sc)
                    if area > 0 and (best is None or area > best[0]):
                        best = (area, r - sh + 1, r, sc, c - 1)
                    start = sc
                stack.append((start, h))
        if not best:
            break
        _area, r0, r1, c0, c1 = best
        rects.append((r0, r1, c0, c1))
        for r in range(r0, r1 + 1):
            for c in range(c0, c1 + 1):
                used[r][c] = True
    return rects
