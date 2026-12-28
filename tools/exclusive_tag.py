#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E347：专享产品简称后缀统一规则（唯一源，纯标准库）。

背景
----
同一款理财的「专享/优享」标识常只存在于建行代销端展示名（NLC165 Fnd_Nm）、
公告标题或 APP 销售页，而产品库官方全称不带；此前简称链路把这些括号修饰全剥掉，
导致房贷专享/喜财优享/代工优享等产品与普通份额混在一起看不出来。

本模块提供：
  - tag_from_text()      从一段文本抽取规范专享标签（具体优先、否定语境排除）
  - exclusive_tag_of()   按权威来源优先级判定单个产品的专享标签
  - apply_suffix()       把标签规范为简称末尾全角括号后缀
  - strip_suffix()       提取并剥离简称末尾的专享后缀（供展示层对齐）
  - short_tag()          E386：展示层专享后缀简写（代工专享→代工、房贷专享→房贷）
  - shorten_suffix()     E386：就地缩写展示名末尾括号里的专享后缀

勿回退：
  - 专享后缀只作为「展示标签」，不参与净值抓取身份核（CHANNEL_SUFFIX 仍须剥离），
    也不改变 E292 私行判定（房贷专享/代工优享等渠道专享不算私行）。
  - 权威 exclusiveTag 与库内 short 保留规范全称（E347/E348 身份源不动）；
    展示层 assets/dashboard.js:prodDispName()、daily/xhs_note.py:prod_name()、
    daily/newprod_watch.py:short_of()、daily/xhs_3m_rank.py 统一经 short_tag() 缩写，
    去掉「专享/优享/专属/尊享/专项/私享」等套话，仅保留代工/房贷等重点信息。
  - 展示层必须先取 exclusiveTag/末尾括号标签、剥括号清洗后再把缩写后缀追回末尾，
    assets/dashboard.js 与 daily/xhs_note.py 两处逐字一致。
"""
from __future__ import annotations

import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OVERRIDE_FILE = os.path.join(HERE, "exclusive_tags_override.json")

# 规范标签：(规范名, 正则)。按「具体 → 泛化」排列，先命中者胜。
TAG_PATTERNS = [
    ("房贷专享", r"房贷(?:客户)?专享"),
    ("数字人民币专享", r"数字人民币专享"),
    ("私行专享", r"(?:私行|私享|私人银行|高净值)(?:专享|专属)?"),
    ("机构专享", r"机构专享"),
    ("代工优享", r"代工(?:优享|专享)"),
    ("医护优享", r"医护(?:优享|专享)"),
    ("喜财优享", r"喜财优享"),
    ("低波优享", r"低波优享"),
    ("打新专享", r"打新专享"),
    ("军人专享", r"(?:现役|退役)?军人(?:专享|优享)"),
    ("区域优享", r"区域(?:优享|专享)"),
    ("手机银行专享", r"手机银行专享"),
    ("新春优享", r"新春优享"),
    ("银发优享", r"银发(?:客群)?优享"),
    ("和享", r"和享"),
    ("专属", r"专属"),
    ("尊享", r"尊享"),
    ("专享", r"专享"),
    ("优享", r"优享"),
]
_COMPILED = [(tag, re.compile(pat)) for tag, pat in TAG_PATTERNS]

# 否定语境：说明「剔除某专享份额、改选普通份额」时，该专享词不是本产品标签。
_NEGATIVE = re.compile(r"剔除|不选|非本产品|原绑|误绑|改用|替换为|自动排除|不算私行|不是私行")

# 简称中已有的括号专享段（如「（房贷专享）」「（低波优享）」「(代工优享)」）
_PAREN_TAG = re.compile(r"[（(][^）)]{1,24}?" +
                        r"(?:专享|优享|专属|尊享|私享)" +
                        r"[^）)]{0,8}[）)]")


def tag_from_text(text):
    """从文本抽取规范专享标签，无则返回空串。"""
    s = str(text or "")
    if not s or _NEGATIVE.search(s):
        return ""
    for tag, rx in _COMPILED:
        if rx.search(s):
            return tag
    return ""


def load_overrides(path=OVERRIDE_FILE):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def exclusive_tag_of(item, registry=None, source_names=None, overrides=None):
    """按优先级判定单个产品的专享标签。

    优先级：人工确认表 > 产品自身 exclusiveTag > 全称/简称/公告标题 >
    唯一源注册表 sourceName > NLC165 源端展示名。
    刻意不解析注册表的 why（解释文本），避免把「剔除私行份额」误当成本产品标签。
    """
    item = item or {}
    ov = overrides if overrides is not None else load_overrides()
    reg = str(item.get("regCode") or "")
    if not reg:
        _id = str(item.get("id") or "")
        reg = _id[1:] if _id.startswith("L") else _id
    if reg and reg in ov:
        return ov[reg] or ""
    for key in ("exclusiveTag", "name", "short", "noticeTitle"):
        t = tag_from_text(item.get(key))
        if t:
            return t
    regcode = str(item.get("regCode") or "")
    if registry and regcode:
        b = (registry.get("bindings") or {}).get(regcode) or {}
        for k in ("sourceName", "short"):
            t = tag_from_text(b.get(k))
            if t:
                return t
    for nm in (source_names or []):
        t = tag_from_text(nm)
        if t:
            return t
    return ""


def strip_suffix(short):
    """剥离简称中的括号专享段，返回 (主体, 标签)。"""
    s = str(short or "").strip()
    tag = ""
    m = _PAREN_TAG.search(s)
    if m:
        seg = m.group(0)
        tag = tag_from_text(seg) or ""
        s = (s[:m.start()] + s[m.end():]).strip()
    return s, tag


def apply_suffix(short, tag):
    """将专享标签统一放到简称末尾（全角括号），已存在则不重复。"""
    s = str(short or "").strip()
    tag = str(tag or "").strip()
    if not tag:
        return s
    base, old = strip_suffix(s)
    # 已有相同后缀且无其它专享括号段 → 原样保留（护已有规范简称）
    if old == tag and s.endswith("（%s）" % tag):
        return s
    return "%s（%s）" % (base, tag)


def normalize_short(short, tag=None):
    """按标签规范简称后缀；tag 为空时沿用简称中已有的专享标签。"""
    base, old = strip_suffix(short)
    t = tag or old
    if not t:
        return str(short or "").strip(), ""
    return apply_suffix(base, t), t


# ---------------- E386 展示层后缀简写（唯一源） ----------------
# 权威 exclusiveTag 保持规范全称供身份/绑定判定，只有展示层缩写。
# 该表须与 assets/dashboard.js:_SHORT_EXCL_TAGS 逐项一致（E386Tests 校验）。
SHORT_TAGS = {
    "代工优享": "代工", "代工专享": "代工", "代工专项": "代工",
    "房贷专享": "房贷", "房贷客户专享": "房贷", "房贷专项": "房贷",
    "喜财优享": "喜财", "低波优享": "低波", "打新专享": "打新",
    "数字人民币专享": "数币", "手机银行专享": "手机银行",
    "私行专享": "私行", "机构专享": "机构", "医护优享": "医护",
    "区域优享": "区域", "新春优享": "新春", "银发优享": "银发",
    "军人专享": "军人", "军人优享": "军人", "银发客群优享": "银发",
}

_DISPLAY_SUFFIX_WORDS = r"(?:客户)?(?:专享|优享|专属|尊享|专项|私享)"
_BARE_TAG_RE = re.compile(r"^(?:专享|优享|专属|尊享|专项|私享)$")
_TAG_TAIL_RE = re.compile(_DISPLAY_SUFFIX_WORDS + r"$")
_PAREN_TAIL_RE = re.compile(r"[（(]([^（）()]{1,24})[）)]\s*$")


def short_tag(tag):
    """E386：展示层专享标签缩写；仅剩套话（如「专享」「优享」）时返回空串，不加后缀。"""
    t = str(tag or "").strip()
    if not t:
        return ""
    if t in SHORT_TAGS:
        return SHORT_TAGS[t]
    if _BARE_TAG_RE.fullmatch(t):
        return ""
    s = _TAG_TAIL_RE.sub("", t).strip("（()） ")
    return s or ""


def shorten_suffix(text):
    """E386：就地缩写展示名末尾括号专享后缀；非专享括号原样保留。"""
    s = str(text or "")
    m = _PAREN_TAIL_RE.search(s)
    if not m:
        return s
    tag = m.group(1).strip()
    if not _TAG_TAIL_RE.search(tag):
        return s
    short = short_tag(tag)
    head = s[:m.start()].rstrip() if not short else s[:m.start()]
    return head + ("（%s）" % short if short else "")


# ---------------- E360 份额绑定优先级（唯一源） ----------------
# 用户 2026-12-25 定案：以后默认绑定普通份额，没有普通份额再考虑代工，
# 最后才考虑其他专享份额；私行份额绝不绑定（持仓产品按用户实际持有份额锁定，不在此列）。
_PRIVATE_WORDS = ("私行", "私享", "私人银行", "高净值")
_TAIL_SHARE_B = re.compile(r"(?:[（(]?B[)）]?|B类份额)\s*$")

SHARE_PRIORITY = {
    "NORMAL": 0,       # 普通份额（无专享/代工/私行标识）
    "AGENCY": 1,       # 代工优享/代工专享
    "EXCLUSIVE": 2,    # 房贷专享/喜财优享/低波优享/打新专享/数字人民币专享等
    "PRIVATE": 99,     # 私行或名称尾 B 份额：禁绑
}


def share_priority(ecd="", *texts, private_ecds=None):
    """返回份额绑定优先级数值：0 普通 < 1 代工 < 2 其他专享 < 99 私行禁绑。

    判据（任一命中即截断，按私行 → B 尾 → 代工 → 专享 → 普通顺序）：
      1) ecd 在 E292 私行 ECD 名单，或任一文本含真私行字样（私行/私享/私人银行/高净值）；
      2) 任一文本以 B / B类份额 /（B）结尾——建行代销 A/B 成对产品的 B 份额
         在 APP 侧常标私行专属，按用户口径一律禁绑，避免误绑私行；
         注意这与「ECD 编码内份额位为 B」不同：信银 AF266977B00000000 的源端名
         「慧盈象固收增利六个月持有期165号理财产品」无 B 后缀，234/244 信银 ECD
         均为编码内 B（公开份额），私行名单中仅 1 个 B，故不按字母位判私行（E292）。
      3) 任一文本含「代工」→ 1；
      4) tag_from_text 命中任一专享标签 → 2；
      5) 其余 → 0（普通份额）。

    private_ecds 由调用方传入 E292 权威名单（daily/nav_holdings_t1.py:_load_private_ecd_set）；
    不传时只读文本判据，不额外读文件，保持本模块纯标准库无副作用。
    """
    e = str(ecd or "").strip().upper()
    if private_ecds and e and e in private_ecds:
        return SHARE_PRIORITY["PRIVATE"]
    parts = [str(t or "") for t in texts if t]
    joined = " ".join(parts)
    if any(w in joined for w in _PRIVATE_WORDS):
        return SHARE_PRIORITY["PRIVATE"]
    if any(_TAIL_SHARE_B.search(t.strip()) for t in parts):
        return SHARE_PRIORITY["PRIVATE"]
    if "代工" in joined:
        return SHARE_PRIORITY["AGENCY"]
    if any(tag_from_text(t) for t in parts):
        return SHARE_PRIORITY["EXCLUSIVE"]
    return SHARE_PRIORITY["NORMAL"]
