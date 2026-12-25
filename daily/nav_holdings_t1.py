"""持仓产品 T-1 净值攻坚（持仓优先 + 多路径兜底）。

背景：盈亏汇总里的持仓产品（交易记录中所有 pid）净值一度停在 T-5，
根因是旧轮换脚本只走中国理财网（T+N 时滞）且只认 data.js 的 4 只持仓。
本脚本按「真实持仓清单优先」实时抓取，能用多路径取到 T-1 就取：

  路径 1a 建行官网 NLC165 精确渠道代码 ECD（IvsmPd_ECD）——最可靠，
         凭 reg_alias.json「登记编码 -> ECD」映射，跨渠道改名/加前后缀仍能精确命中；
         解决「南极星/（代销）/（数字人民币专享）」等名称写法不一致导致的匹配失败；
  路径 1b 建行官网 NLC165 产品全名归一匹配（含 contains 兜底）——覆盖大多数持仓；
  路径 1c 建行官网 NLC165 身份核匹配（identity_key）——解决机构名前后缀/份额字母/
         渠道专享写法不一致导致的"名称对不上"（贝莱德机构名后缀、光大 D/I 份额等）；
  路径 2  中邮理财官网列表（psbc-wm.com，返回 Z7 登记编码 + 最新净值 + 日期）——
         按需（--psbc-pages）补 NLC165 未命中的中邮产品；
  路径 3  建信理财官网 chart（wealthccb.com，凭 ccb_map.json 的 ecd）——
         补建信系产品历史净值序列；全库扩展另含交银官网按 fundcode 单点兜底
         （BOCOM_FUNDCODES，补 NLC165 未收录的灵动慧利132/133号等）；
  路径 4  中国理财网主源（nav_bulk，按 Z7 登记编码）——最后兜底，
         仅当上面官网渠道都取不到 T-1 时才用（默认关闭 --cw，限频防人机验证）。

匹配优先级：ECD 精确 > 名称归一 > 其他官网 > 理财网兜底。绝不伪造净值；
若某产品所有官方渠道都未披露 T-1（如部分中邮产品披露时滞长），则取全网最新可得点，
并在末尾 T-1 覆盖汇总中如实标记为「滞后」，前端显示真实披露日。

只写「比现有更新」的净值点：不回退、不重复、不覆盖历史序列，不碰隔离数据。
净值追加到该产品的 dates/nav/per10k 末尾，并刷新 latestDate/latestNav。
数据源自包含（urllib + 标准库 + legacy TLS 兼容），不依赖技能目录，可在 CI 跑。

用法：
  python daily/nav_holdings_t1.py            # 抓全部持仓并写回
  python daily/nav_holdings_t1.py --dry-run  # 只打印将更新什么，不写文件
  python daily/nav_holdings_t1.py --gap 0.15 # 分页间隔秒
"""
import argparse
import json
import math
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA_JS = os.path.join(ROOT, "assets", "data.js")
LIB_JS = os.path.join(ROOT, "assets", "library.js")
LIB_JSON = os.path.join(HERE, "library.json")
TX_JS = os.path.join(ROOT, "assets", "transactions.js")
CCB_MAP = os.path.join(HERE, "ccb_map.json")
REG_ALIAS = os.path.join(HERE, "reg_alias.json")
# 2026-12-11 E199：唯一源注册表（登记编码 -> 建行代销ECD）。名称写法多变不可靠，
# ECD 才是产品唯一标识，作为抓取第一优先级；绑定前须用库内历史净值逐点核对防串份额。
ECD_REGISTRY = os.path.join(HERE, "ecd_registry.json")
# 2026-12-14 E210：官方截图人工核实净值覆盖表。程序化源取不到、但用户能看到
# 建行APP历史净值时，按「登记编码+唯一ECD」双锁登记真实点；后续每日 autofix
# 自动应用，不再反复报人工。禁止猜测净值，禁止脱离 ECD 注册表单独绑定。
MANUAL_NAV_OVERRIDES = os.path.join(HERE, "manual_nav_overrides.json")
# 2026-12-14 E207：抓取源行为画像（页大小/翻页上限）。E205 说明官方接口会悄悄改
# 页大小限制，固定常量会「抓 0 条但脚本退出 0」。画像由 nav_selfheal.py 自动维护，
# 本脚本每次读取；探测失败时按 fallback_sizes 自动降级重试。
SOURCE_PROFILE = os.path.join(HERE, "source_profile.json")
SOURCE_HEALTH_JSON = os.path.join(HERE, "nav_source_health.json")
# 2026-12-17 E280：NLC165 全量索引共享缓存（267 页≈3-4min/次）。同一轮 daily-fetch 内
# #10/#11/#12/#14/#22/#23 六步都要索引，原先各拉一遍重复耗 10min+；改为首次健康抓取
# 落盘，60 分钟内、当日且 healthy 的后续调用直接复用，过期/跨日/不健康自动回源重拉。
NLC165_CACHE = os.path.join(HERE, ".nlc165_cache.json")
# E283：60min→120min。基准轮全链路可能跨 60min，原 TTL 会让后段步骤（#14/#22/#23）
# 缓存失效重拉 267 页；延长到 2h 保证同一轮共享索引始终命中。
NLC165_CACHE_TTL = 7200
CN = timezone(timedelta(hours=8))

DESKTOP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


# ---------------- 通用 HTTP（含旧式 TLS 重协商兼容） ----------------
def _legacy_ctx():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ctx.options |= ssl.OP_LEGACY_SERVER_CONNECT
    except AttributeError:
        ctx.options |= 0x4
    return ctx


def http_get(url, referer="", timeout=25, legacy=False):
    headers = {"User-Agent": DESKTOP_UA, "Accept": "application/json, text/plain, */*",
               "Accept-Language": "zh-CN,zh;q=0.9"}
    if referer:
        headers["Referer"] = referer
    try:
        req = urllib.request.Request(url, headers=headers)
        kw = {"timeout": timeout}
        if legacy:
            kw["context"] = _legacy_ctx()
        with urllib.request.urlopen(req, **kw) as r:
            raw = r.read()
            ctype = r.headers.get("Content-Type", "")
            m = re.search(r"charset=([\w-]+)", ctype, re.I)
            return r.status, raw.decode(m.group(1) if m else "utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        return 0, ""


def norm_date(s):
    s = str(s or "").strip()
    if len(s) == 8 and s.isdigit():
        return "%s-%s-%s" % (s[:4], s[4:6], s[6:])
    m = re.match(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", s)
    if m:
        return "%s-%02d-%02d" % (m.group(1), int(m.group(2)), int(m.group(3)))
    return ""


def fnum(v):
    try:
        f = float(v)
        return f if f == f and abs(f) != float("inf") else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# E207：源行为画像 + 健康自检。目标是把「主源悄悄失效」从静默事故变成可判定、
# 可自修复的状态：任何一次抓取都留下结构化健康报告，异常时脚本非零退出。
# ---------------------------------------------------------------------------
DEFAULT_SOURCE_PROFILE = {
    "page_size": 30,
    "max_pages": 400,
    "fallback_sizes": [30, 20, 10, 5],
    "last_good_at": "",
}


def load_source_profile():
    """读取并消毒源画像；非法值一律回退到 E205 验证过的 30/400。"""
    out = dict(DEFAULT_SOURCE_PROFILE)
    out["fallback_sizes"] = list(DEFAULT_SOURCE_PROFILE["fallback_sizes"])
    try:
        with open(SOURCE_PROFILE, encoding="utf-8") as f:
            obj = json.load(f)
        cfg = obj.get("nlc165") or {}
        size = int(cfg.get("page_size") or 30)
        if size in (5, 10, 20, 30):
            out["page_size"] = size
        mp = int(cfg.get("max_pages") or 400)
        if 300 <= mp <= 2000:
            out["max_pages"] = mp
        fb = cfg.get("fallback_sizes") or []
        clean = []
        for s in fb:
            try:
                s = int(s)
            except (TypeError, ValueError):
                continue
            if s in (5, 10, 20, 30) and s not in clean:
                clean.append(s)
        if clean:
            out["fallback_sizes"] = clean
        out["last_good_at"] = str(cfg.get("last_good_at") or "")
    except Exception:
        pass
    return out


def save_source_profile(profile):
    """由 nav_selfheal.py 调用；只写允许的键，保留 _doc。"""
    cfg = profile.get("nlc165") or profile
    obj = {
        "_doc": "E207 抓取源行为画像。由 daily/nav_selfheal.py 自动维护，"
                "nav_holdings_t1.py 读取；不要手工把 page_size 改回大值。",
        "updated": datetime.now(CN).strftime("%Y-%m-%d %H:%M"),
        "nlc165": {
            "page_size": int(cfg.get("page_size") or 30),
            "max_pages": int(cfg.get("max_pages") or 400),
            "fallback_sizes": list(cfg.get("fallback_sizes") or [30, 20, 10, 5]),
            "last_good_at": str(cfg.get("last_good_at") or ""),
            "_note": "E205 实测 REC_IN_PAGE>=40 返回交易失败；E207 起主源按画像自适应，"
                     "失败时自动降级到更小页大小。",
        },
    }
    with open(SOURCE_PROFILE, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")


def page_size_candidates(current, fallbacks=None):
    """按「当前画像 → 备用档位 → 保守基线」去重；E207 自修复会用到。"""
    out = []
    for s in [current] + list(fallbacks or []) + [30, 20, 10, 5]:
        try:
            s = int(s)
        except (TypeError, ValueError):
            continue
        if s in (5, 10, 20, 30) and s not in out:
            out.append(s)
    return out


def looks_like_ccb_error(text):
    """HTTP 200 但正文是错误页——E205 静默抓 0 条的真正形式。"""
    head = str(text or "")[:1200]
    return ("交易失败" in head or "YDCA03216043" in head
            or "未能处理您的请求" in head)


def write_source_health(health):
    obj = dict(health)
    obj["checkedAt"] = datetime.now(CN).strftime("%Y-%m-%d %H:%M:%S")
    with open(SOURCE_HEALTH_JSON, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")


_DROP = set(" \t\r\n（）()·•-—、`[]【】")

# 建行代销网对部分产品会加"代销冠名前缀"（如 南极星稳富7天持有期7号 = 中银稳富7天持有期7号）。
# 这些前缀不含数字编号，用它拼出候选全名再做"完整 key 命中"，可安全救回被前缀挡住的产品，
# 不会像裸 contains 那样把"7号"错配到"27号"。仅用于 --all 全库扫描的兜底。
NLC_SAFE_PREFIXES = ("南极星", "中银理财", "建信理财", "交银理财", "光大理财",
                     "民生理财", "中邮理财", "农银理财", "信银理财", "兴银理财")


def name_key(s):
    """产品名归一：去标点/空格/代销字样，用于精确匹配。"""
    out = "".join(ch for ch in str(s or "") if ch not in _DROP)
    return out.replace("代销", "")


# E292（2026-12-18）：私行份额判定由「按 B 字母」改为「按产品名真私行字样 + 私行 ECD 名单」。
# E288/E289 把份额字母 B 一律当私行剔除，属以偏概全——实测建行全库：信银 230 个 B 份额
# 0 个标私行（私行的是 D 份额）、招银 28 个 B 也 0 个；而华夏/建信私行精选的 B 才真是私行。
# 份额字母是机构自定义的类别码，全国统一无意义，不能作为私行判据。
_PRIVATE_WORDS = ("私行", "私享", "私人银行", "高净值")
_PRIVATE_ECD_LIST = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "private_ecd_list.json")
_PRIVATE_ECD_CACHE = None


def _load_private_ecd_set():
    """加载 daily/private_ecd_list.json 的私行 ECD 集合（进程内缓存一次）。"""
    global _PRIVATE_ECD_CACHE
    if _PRIVATE_ECD_CACHE is None:
        s = set()
        try:
            with open(_PRIVATE_ECD_LIST, encoding="utf-8") as f:
                obj = json.load(f)
            s = {str(x).strip().upper() for x in (obj.get("ecds") or []) if x}
        except Exception:
            s = set()
        _PRIVATE_ECD_CACHE = s
    return _PRIVATE_ECD_CACHE


def is_private_share_name(name):
    """E292：产品名含真私行字样（私行/私享/私人银行/高净值）即判私行。

    不匹配「房贷专享/代工优享/医护优享/机构专享/尊享」等渠道专享字样——
    那些是销售渠道标识，不等于私人银行专属。
    """
    s = str(name or "")
    return any(w in s for w in _PRIVATE_WORDS)


def is_private_share_ecd(ecd, name=None):
    """E292（2026-12-18 用户定案）：私行份额判定从「按 B 字母」改为
    「私行 ECD 名单 + 产品名真私行字样」。

    判据（满足任一即为私行、应剔除）：
      1) ecd 在 daily/private_ecd_list.json 名单里（源端名含私行字样的 ECD 固化）；
      2) 传入 name 且含真私行字样（私行/私享/私人银行/高净值）——用于 merge_page
         实时抓到新增私行份额时兜底。

    不再按份额字母 B 判定：公开 B 份额（如信银 11 只名称=…理财产品的 B）必须保留。
    兼容旧调用（只传 ecd）：此时仅靠名单判定。
    """
    e = str(ecd or "").strip().upper()
    if not e:
        return False
    if e in _load_private_ecd_set():
        return True
    if name is not None and is_private_share_name(name):
        return True
    return False


# ---------------------------------------------------------------------------
# 身份核归一（2026-11-23）：解决"名称对不上导致抓不到最新净值"。
# 建行代销网 NLC165 的产品名写法与产品库名存在系统性差异：
#   - 机构名位置不同：库内"贝莱德建信理财贝淳金元100天…"，代销"贝淳金元100天…贝莱德建信理财"（后缀）
#   - 份额字母后缀：代销"光大理财阳光金乐盈日开31号…D/I"（尾部单字母），库内无
#   - 渠道专享后缀：代销"…21天最低持有D房贷专享"，库内无
#   - 代销冠名前缀：代销"南极星稳富7天…"（旧规则已处理）
# 身份核 = 剥离机构名(前/后) + 渠道专享字样 + 尾部份额字母后的稳定核心标识。
# 用身份核做"精确等值"匹配（不是裸 contains，避免"7号"错配"27号"），
# 命中后仍须通过原有 现金类占位/量级±5%/万份收益±5 校验，宁可滞后不串份额。
# ---------------------------------------------------------------------------
# 机构名 token：按长度降序，确保"贝莱德建信理财"先于"建信理财"被剥离，
# 避免长机构名被短 token 截断后残留导致身份核不一致。
ORG_TOKENS = tuple(sorted([
    "贝莱德建信理财", "中银理财", "建信理财", "交银理财", "光大理财", "光银理财",
    "中邮理财", "邮银理财", "农银理财", "信银理财", "兴银理财", "民生理财",
    "浦银理财", "工银理财", "华夏理财", "招银理财", "平安理财", "南银理财",
    "苏银理财", "北银理财", "上银理财", "徽银理财", "杭银理财", "宁银理财",
    "青银理财", "南极星", "中银", "建信", "交银", "光大", "中邮", "农银",
    "信银", "兴银", "民生", "浦银", "工银", "华夏", "招银", "平安",
    "固定收益类", "理财产品", "理财", "股份", "有限公司", "责任", "银行",
], key=len, reverse=True))
# 渠道专享后缀：这类字样代销网有、产品库名没有，归一前统一剥离。
CHANNEL_SUFFIX = ("数字人民币专享", "房贷专享", "私行专享", "代销", "专属", "尊享")
# 尾部份额字母正则：代销网用单个大写字母标识份额（A/B/D/I/E…），库内名不带。
_SHARE_TAIL_RE = re.compile(r"[A-Z]$")
# 2026-12-02：建行代销网还有「…A份额 / …代工优享」这类写法（招银全系列），
# 旧正则只剥尾部单个字母，剥不掉「A份额」「代工优享」，导致身份核对不上、
# 新品（添利日开30号/增鑫30天4号/鑫鼎14天10号）首点一直补不进来。
# 这里按「整段后缀」剥离，仍只匹配结尾、不做 contains，避免串到别的编号。
_SHARE_WORD_TAIL_RE = re.compile(r"(?:[A-Z]份额|代工优享|[A-Z]类份额)$")
# E350：建行 NLC165 对「贝淳27/28期」等每日开放产品会在名称尾部追加运作模式词
# （如「贝淳固定收益类理财产品27期每日开放」），而官网产品库名不带该词，导致
# identity_key 精确等值失配、唯一 ECD 找不到。只剥**结尾**的开放模式词，
# 不做 contains、不剥「最低持有N天」等持有期区分词（E199 防串份额红线）。
_OPEN_MODE_TAIL_RE = re.compile(r"(?:每日开放|按日开放)$")


def identity_key(s):
    """身份核：机构名(前/后)/渠道专享/尾部份额字母/开放模式词剥离后的稳定核心标识。"""
    k = name_key(s)
    if not k:
        return ""
    for tok in ORG_TOKENS:
        tk = name_key(tok)
        if not tk:
            continue
        # 反复剥离，覆盖"机构名+机构名"叠加写法；保留至少 4 字核心避免清空
        while len(k) > len(tk) + 3 and k.startswith(tk):
            k = k[len(tk):]
        while len(k) > len(tk) + 3 and k.endswith(tk):
            k = k[:-len(tk)]
    for suf in CHANNEL_SUFFIX:
        sk = name_key(suf)
        if sk and len(k) > len(sk) + 3:
            k = k.replace(sk, "")
    k = _SHARE_WORD_TAIL_RE.sub("", k)
    k = _SHARE_TAIL_RE.sub("", k)
    k = _OPEN_MODE_TAIL_RE.sub("", k)
    return k


def build_identity_index(by_name):
    """从 NLC 名称索引派生身份核索引：{身份核: [(date, nav, 代销全名), ...]}。

    保留同身份核的所有候选（多份额/多写法），供 pick_identity 按净值连续性择优。
    """
    idx = {}
    for nm, (d, v) in by_name.items():
        ik = identity_key(nm)
        if ik:
            idx.setdefault(ik, []).append((d, v, nm))
    return idx


# ---------------------------------------------------------------------------
# 2026-12-11 E193：宽松身份核（loose identity）——解决"持有期写法差异"。
# 产品库名来自建行新品公告/销售文件（如"浦银理财月月鑫最短持有期177号理财产品"），
# 建行代销网 NLC165 写成"浦银理财月月鑫最短持有30天177A"。两者机构名/份额字母
# 已被 identity_key 归一，但"最短持有期177号" vs "最短持有30天177A"仍在身份核里
# 留下"持有期"/"持有30天"和"号"的差异，精确身份核匹配失败 —— 浦银177号因此
# 长期停在 T-2，而建行 App 已披露 T-1。
# 宽松身份核在 identity_key 基础上再剥掉两类持有期写法与"号"字，**编号始终保留**，
# 因此不会跨产品串号（月月鑫177 只会匹配月月鑫177，不会命中 175/223）。
# 由于是近似匹配，用它取到的候选必须过更严的万份收益 ±5 校验（见 pick_loose_identity）。
# ---------------------------------------------------------------------------
_HOLD_PERIOD_RE = re.compile(r"(?:最短|最低)?持有期")
_HOLD_DAYS_RE = re.compile(r"(?:最短|最低)?持有\d+(?:天|个月|周|日)")


def loose_identity_key(s):
    """宽松身份核：剥离持有期写法差异与"号"，保留系列名+编号。"""
    k = identity_key(s)
    if not k:
        return ""
    k = _HOLD_PERIOD_RE.sub("", k)
    k = _HOLD_DAYS_RE.sub("", k)
    return k.replace("号", "")


def build_loose_identity_index(by_name):
    """从 NLC 名称索引派生宽松身份核索引。"""
    idx = {}
    for nm, (d, v) in by_name.items():
        lk = loose_identity_key(nm)
        if lk:
            idx.setdefault(lk, []).append((d, v, nm))
    return idx


def pick_identity(identity_idx, name, cur_date="", cur_nav=None):
    """按身份核精确匹配 NLC 产品，多候选时安全择优。

    返回 (date, nav, 代销全名) 或 None。安全策略：
      1. 身份核精确等值命中（非 contains）；
      2. 只在日期比库内更新时才考虑推进；
      3. 多候选先按隐含万份收益 (nav-cur_nav)*10000 ∈ [-5,5] 过滤错配份额，
         再取日期最新、净值与库内最接近的一条；
      4. 若同日候选彼此净值差异 >0.5%（疑似不同份额/产品线），整只放弃。
    """
    ik = identity_key(name)
    if not ik:
        return None
    cands = list(identity_idx.get(ik) or [])
    if not cands:
        return None
    cands = [c for c in cands if c[1] and c[1] > 0 and (not cur_date or c[0] > cur_date)]
    if not cands:
        return None
    if cur_nav:
        # 2026-12-11 E194：身份核"精确等值命中且唯一候选"时，身份已锁定、无份额分歧，
        # 串份额风险为零，不应再套用单日 ±5 万份阈值。否则源端一次推进多日的正常累积
        # 收益（如贝淳添元30天2期 12-08 1.0027 → 12-10 1.0036，跨2日 +9 万份/日均 4.5）
        # 会被误拦，产品长期停在 T-2。全库层另有 ±5% 量级校验兜底，安全性可控。
        # 2026-12-11 E192：最新日多份额候选净值完全一致时同理跳过阈值。
        # 仅当"多候选且净值有分歧"时才保留 ±5 防串（真正的错配份额场景）。
        max_day = max(c[0] for c in cands)
        newest = [c for c in cands if c[0] == max_day]
        unified = (len(cands) == 1 or
                   (len(newest) > 1 and
                    (max(c[1] for c in newest) - min(c[1] for c in newest)) < 1e-9))
        if not unified:
            ok = [c for c in cands if -5 <= (c[1] - cur_nav) * 10000 <= 5]
            if not ok:
                return None
            cands = ok
    max_date = max(c[0] for c in cands)
    same_day = [c for c in cands if c[0] == max_date]
    # 同日多候选净值差异过大 → 疑似串到不同份额/产品线，放弃
    if len(same_day) > 1:
        vals = [c[1] for c in same_day]
        if (max(vals) - min(vals)) / max(min(vals), 1e-9) > 0.005:
            return None
    if cur_nav:
        return min(same_day, key=lambda c: abs(c[1] - cur_nav))
    return min(same_day, key=lambda c: c[1])


def pick_loose_identity(loose_idx, name, cur_date="", cur_nav=None):
    """宽松身份核兜底：近似匹配串号风险更高，多候选分歧时过万份收益 ±5 校验。

    沿用 E192/E194 口径：宽松 key（剥离持有期写法与"号"，保留系列名+编号）
    在源端只有【唯一候选】或【同日多候选净值完全一致】时，身份已被编号锁定、
    不存在份额分歧，单日 ±5 阈值会把跨多日的正常累积收益误判为串份额
    （贝淳系同类问题），此时跳过；仅在【多候选且净值有分歧】时保留 ±5 防串。
    全库层另有 ±5% 量级校验兜底，安全性可控。
    用于产品库名与代销名持有期写法不同的新品（浦银月月鑫177 等），
    严格身份核/名称/ECD 均未命中时才走到这里。
    """
    lk = loose_identity_key(name)
    if not lk:
        return None
    cands = [c for c in loose_idx.get(lk) or []
             if c[1] and c[1] > 0 and (not cur_date or c[0] > cur_date)]
    if not cands:
        return None
    max_day = max(c[0] for c in cands)
    newest = [c for c in cands if c[0] == max_day]
    unified = (len(cands) == 1 or
               (len(newest) > 1 and
                (max(c[1] for c in newest) - min(c[1] for c in newest)) < 1e-9))
    if cur_nav and not unified:
        ok = [c for c in cands if -5 <= (c[1] - cur_nav) * 10000 <= 5]
        if not ok:
            print("    [宽松身份核] %s -> %s 万份收益越界，放弃（防串份额）" %
                  (lk, max_day), flush=True)
            return None
        cands = ok
    max_date = max(c[0] for c in cands)
    same_day = [c for c in cands if c[0] == max_date]
    if len(same_day) > 1:
        vals = [c[1] for c in same_day]
        if (max(vals) - min(vals)) / max(min(vals), 1e-9) > 0.005:
            return None
    if cur_nav:
        return min(same_day, key=lambda c: abs(c[1] - cur_nav))
    return min(same_day, key=lambda c: c[1])


def lookup_nlc(nlc, name):
    """在 NLC165 索引里查产品：先精确，再包含匹配。

    包含匹配要求网页全名 key 完整出现在官网名里（防止"2号"错配"27号"）；
    多份额（A/B/D/I 类）会命中多条，取日期最新的；同日多条取净值最小值
    （通常是主/基准份额），确保至少把时滞推进到最新披露日。
    """
    key = name_key(name)
    if key in nlc:
        return nlc[key]
    if not key:
        return None
    hits = [v for k, v in nlc.items() if key in k and v]
    if not hits:
        return None
    max_date = max(h[0] for h in hits)
    same_day = [h for h in hits if h[0] == max_date]
    return (max_date, min(h[1] for h in same_day))


# ---------------- 读取网页数据 ----------------
def load_js_var(path, var):
    txt = open(path, encoding="utf-8").read()
    m = re.search(r"window\.%s\s*=\s*(\{.*\})\s*;?\s*$" % re.escape(var), txt, re.S)
    if not m:
        raise SystemExit("无法解析 %s 的 window.%s" % (path, var))
    return json.loads(m.group(1)), txt


def load_ecd_registry():
    """加载唯一源注册表：{regCode: ecd}。名称多变，ECD 才是跨改名不变的唯一标识。"""
    if not os.path.exists(ECD_REGISTRY):
        return {}
    try:
        obj = json.load(open(ECD_REGISTRY, encoding="utf-8"))
        return {str(k): str(v.get("ecd") or "") for k, v in
                (obj.get("bindings") or {}).items() if v.get("ecd")}
    except Exception:
        return {}


def load_manual_nav_overrides(registry=None):
    """E210：加载并消毒「官方截图人工核实」净值覆盖表。

    返回 {regCode: {"ecd":..., "points":[(date,nav),...], "evidence":..., "verifiedAt":...}}。
    消毒纪律（任一不满足整条丢弃，绝不猜补）：
      ① regCode 必须与唯一源注册表绑定的 ECD 一致（双锁防串份额）；
      ② 每个点必须有 date(YYYY-MM-DD) 与有限正数 nav，日期去重并升序；
      ③ 无点的条目直接丢弃——截图核实也必须给出明确数值。
    """
    if not os.path.exists(MANUAL_NAV_OVERRIDES):
        return {}
    try:
        obj = json.load(open(MANUAL_NAV_OVERRIDES, encoding="utf-8"))
    except Exception:
        return {}
    reg_ecds = registry if registry is not None else load_ecd_registry()
    out = {}
    for reg, cfg in (obj.get("overrides") or {}).items():
        reg = str(reg)
        if not isinstance(cfg, dict):
            continue
        ecd = str(cfg.get("ecd") or "")
        if not ecd or ecd != reg_ecds.get(reg):
            continue
        pts = {}
        conflict = set()
        for p in (cfg.get("points") or []):
            if not isinstance(p, dict):
                continue
            d = str(p.get("date") or "")
            nav = p.get("nav")
            valid_nav = (isinstance(nav, (int, float)) and not isinstance(nav, bool)
                         and math.isfinite(nav) and nav > 0)
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) or not valid_nav:
                continue
            if d in pts and abs(pts[d] - float(nav)) > 1e-9:
                conflict.add(d)  # 同日两个不同净值：无法证明哪个对，整日丢弃
            else:
                pts[d] = float(nav)
        for d in conflict:
            pts.pop(d, None)
        if not pts:
            continue
        out[reg] = {
            "ecd": ecd,
            "points": sorted(pts.items()),
            "evidence": str(cfg.get("evidence") or ""),
            "verifiedAt": str(cfg.get("verifiedAt") or ""),
        }
    return out


def apply_manual_override(product, reg, overrides, registry=None):
    """E210：把人工核实点追加到产品序列；返回 (是否更新, 已追加[(date,nav)])。

    只追加比库内 latestDate 更新的点（复用 apply_point 的等长/口径校验），
    不回退、不覆盖历史。写入后 source 标注截图证据，便于详情页追溯。
    """
    cfg = (overrides or {}).get(reg)
    if not cfg:
        return False, []
    reg_ecds = registry if registry is not None else load_ecd_registry()
    if reg_ecds.get(reg) != cfg["ecd"]:  # 双锁二次校验，防调用方传入脏 state
        return False, []
    done = []
    for d, nav in cfg["points"]:
        if apply_point(product, d, nav):
            done.append((d, nav))
    if done:
        ev = cfg.get("evidence") or "官方截图人工核实"
        product["source"] = "建行APP截图人工核实（E210）：" + ev
        product.pop("seedBase", None)
    return bool(done), done


def load_ecd_bindings():
    """E211：加载唯一源注册表的完整 bindings（含 ecd/mkt/sale），供 NLC164 兜底解析参数。"""
    if not os.path.exists(ECD_REGISTRY):
        return {}
    try:
        obj = json.load(open(ECD_REGISTRY, encoding="utf-8"))
        return {str(k): v for k, v in (obj.get("bindings") or {}).items() if isinstance(v, dict)}
    except Exception:
        return {}


def resolve_mkt_sale(reg, product=None, bindings=None, ecd=None):
    """E211：解析 NLC164 所需的 Txn_Mkt_ID / FndCo_Agnc_Sale_InsID。

    优先级：bindings[reg].mkt 显式配置 > 同 ECD 在 NLC165 记录的 Txn_Mkt_ID >
    同机构在 NLC165 的众数市场代码 > 兜底 066。sale 默认 005（NLC165 全量 7951
    行均为 005）。返回 (mkt, sale)。
    """
    b = (bindings or {}).get(reg) or {}
    sale = str(b.get("sale") or "005").strip() or "005"
    mkt = str(b.get("mkt") or "").strip()
    if mkt:
        return mkt, sale
    e = str(ecd or b.get("ecd") or "").strip()
    if e and NLC165_MKT_BY_ECD.get(e):
        return NLC165_MKT_BY_ECD[e], sale
    org = str((product or {}).get("orgShort") or (product or {}).get("org") or "")
    # 长名优先：避免「贝莱德建信理财」先命中「建信理财」而错用 0JH
    for name in sorted(NLC165_MKT_BY_INST, key=len, reverse=True):
        if name and name in org:
            return NLC165_MKT_BY_INST[name], sale
    return "066", sale


def load_ecd_excluded():
    """加载唯一源注册表的故意排除清单（现金类占位等，源端恒1.0不可绑定）。"""
    if not os.path.exists(ECD_REGISTRY):
        return set()
    try:
        obj = json.load(open(ECD_REGISTRY, encoding="utf-8"))
        return {str(k) for k in (obj.get("excluded") or {})}
    except Exception:
        return set()


# E250/E282/E345：单日万份护栏按产品口径分层。
#   - 现金管理类（cash_nav 在册，单位净值恒 1.0）：日收益天然 1~2 万份，沿用 ±5；
#   - 其余净值型产品（含低净值/新成立产品）：E345 起不设单日万份阈值（None），
#     只要来源真实有效、通过上游 ±5% 量级 + 唯一源/历史重叠校验即采信；收益集中
#     结转（如 7 天持有期一次结转 +11~+38 万份）属真实净值，不得再按万收误杀。
# E282（2026-12-17）：旧版把「单位净值 ≤ 1.005」误当现金类用 ±5，导致中银稳富
# 7天9号/7天7号/14天25号（净值 1.001~1.005，推算单日万份 +6.14/+6.11/+5.38）
# 被拒收停在 T-2。低净值 ≠ 现金类，现金类只认 cash_nav 注册表。
# E345（2026-12-23，用户定案）：真实有效净值型不再用万收阈值拦；防串份额由唯一
# ECD 源、±5% 量级、历史重叠一致承担，E197/E250 的 ±5/±10.5 万收阈值对净值型作废。
CASH_IMPLIED_TOL = 5.0
NETVALUE_IMPLIED_HARD = None


def implied_jump_limit(curnav, product=None):
    """E345：按产品口径返回单日万份允许阈值（仅 cash_nav 在册现金类 ±5，净值型 None=不设限）。"""
    reg = str((product or {}).get("regCode") or "")
    if reg and reg in load_cash_nav_registry():
        return CASH_IMPLIED_TOL
    return NETVALUE_IMPLIED_HARD


def implied_jump_ok(product, curnav, nav, tol=CASH_IMPLIED_TOL):
    """E345：单日万份收益护栏分流，返回 (是否通过, 隐含万份)。

    现金类（cash_nav 在册）沿用 ±5；其余净值型不设万收阈值，恒放行（由量级/唯一源防串）。
    """
    if not curnav or nav is None:
        return True, 0.0
    implied = (float(nav) - float(curnav)) * 10000
    limit = implied_jump_limit(curnav, product)
    if limit is None:
        return True, implied
    return (-limit <= implied <= limit), implied


def load_cash_nav_registry():
    """E202：加载现金管理类专用路径配置 {regCode: {ecd, mkt, sale, short}}。

    现金类单位净值恒为 1.0（真实值，非占位），不能走通用 ECD 匹配（通用路径会把
    nav=1.0 当占位跳过）。这类产品由 cash_nav 专用路径处理：NLC164 单位净值推进
    日期 + NLC165 Each_TenThsnd_Pft_Amt 写真实万份收益。
    """
    if not os.path.exists(ECD_REGISTRY):
        return {}
    try:
        obj = json.load(open(ECD_REGISTRY, encoding="utf-8"))
        out = {}
        for k, v in (obj.get("cash_nav") or {}).items():
            if v.get("ecd"):
                out[str(k)] = {
                    "ecd": str(v["ecd"]),
                    "mkt": str(v.get("mkt") or "0Y3"),
                    "sale": str(v.get("sale") or "005"),
                    "short": str(v.get("short") or ""),
                }
        return out
    except Exception:
        return {}


# ---------------- E202：现金类 NLC164 单位净值专用路径 ----------------
def pull_ccb_history_nav(ecd, mkt, sale, start, end):
    """建行 NLC164 历史单位净值（Exp_YldRto），返回按日期升序的 [(date, nav)]。

    NLC164 必须先做 NHY000 会话初始化，否则返回「交易失败」页；直连 urllib 无会话
    会失败，故复用 sources/ccb.py 的会话客户端（含失效自动重初始化 + 重试）。
    现金类单位净值恒 1.0；仅保留 (date, nav)。
    """
    try:
        sys.path.insert(0, HERE)
        from sources import ccb
        rows = ccb.fetch({"ecd": ecd, "mkt": mkt, "sale": sale}, start, end)
        return sorted((r["date"], r["nav"]) for r in rows if r.get("date") and r.get("nav"))
    except Exception as exc:
        print("  [现金类NLC164] 抓取失败 %s：%s" % (ecd, str(exc)[:120]), flush=True)
        return []


def pull_nlc164_latest(ecd, mkt, sale, start, end):
    """E211：按 ECD 查 NLC164 单产品历史净值，返回最新 (date, nav) 或 None。

    与现金类 pull_ccb_history_nav 同源，区别：这里只取最新一点，供
    「NLC165 列表缺失」的通用兜底使用（非现金类也适用）。接口返回降序，
    必须按日期取 max，不能取首行。
    """
    try:
        sys.path.insert(0, HERE)
        from sources import ccb
        rows = ccb.fetch({"ecd": ecd, "mkt": mkt, "sale": sale}, start, end)
    except Exception as exc:
        print("  [NLC164兜底] %s(%s/%s) 失败：%s" %
              (ecd, mkt, sale, str(exc)[:100]), flush=True)
        return None
    rows = [r for r in rows if r.get("date") and r.get("nav")]
    if not rows:
        return None
    r = max(rows, key=lambda z: z["date"])
    return (r["date"], float(r["nav"]))


def nlc164_fallback(product, reg, bindings=None, start=None, end=None, ecd=None):
    """E211：NLC165 列表缺失 / 常规源落空时，用 NLC164 单产品接口兜底。

    返回 ((date, nav), src) 或 (None, 原因)。校验与主链路一致：只接受比库内
    更新的点、量级 ±5%、单日万份 ±5、跳过募集期 1.0 占位，防串份额。

    E219（2026-12-15）：唯一源 ECD 可能来自 reg_alias/ccb_map（不止 bindings）。
    find_source 已按「ecd_registry > reg_alias > ccb_map」算出有效 ecd 并显式传入；
    这里优先用传入的 ecd，避免只读 bindings 把 52 只 ccb_map 命中的产品误判
    「无唯一源ECD」（曾导致大量产品停在 12-11）。
    """
    all_bindings = bindings if bindings is not None else load_ecd_bindings()
    b = all_bindings.get(reg) or {}
    ecd = str(ecd or "").strip() or str(b.get("ecd") or "").strip()
    if not ecd:
        return None, "无唯一源ECD"
    cur = product.get("latestDate") or ""
    curnav = product.get("latestNav")
    mkt, sale = resolve_mkt_sale(reg, product, all_bindings, ecd)
    end = end or datetime.now(CN).strftime("%Y-%m-%d")
    start = start or cur or product.get("inception") or "2026-01-01"
    hit = pull_nlc164_latest(ecd, mkt, sale, start, end)
    if not hit:
        return None, "NLC164无记录(%s/%s)" % (mkt, sale)
    d, nav = hit
    if not d or d <= cur:
        return None, "NLC164无更新"
    if nav is None or nav <= 0:
        return None, "NLC164净值无效"
    if is_pre_inception_placeholder(product, d, nav):
        return None, "募集期1.0占位"
    if curnav and (nav < curnav * 0.95 or nav > curnav * 1.05):
        return None, "量级异常%.4f vs %.4f" % (nav, curnav)
    # E345：单日万份 ±5 只对 cash_nav 在册现金类生效；净值型（含收益集中结转 +11~+38 万份）
    # 不设万收阈值，真实有效即采信，由上方 ±5% 量级与唯一 ECD 防串。
    ok, implied = implied_jump_ok(product, curnav, nav)
    if not ok:
        return None, "单日万份异常%+.2f" % implied
    return (d, nav), "建行NLC164单价(%s/%s)" % (mkt, sale)


# E294（2026-12-18）：NLC164 单产品兜底并发预取。
# 净值攻坚每轮要对「不在 NLC165 展示子集但已绑唯一源 ECD」的产品逐个调 NLC164：
# 12-18 实测 138 次（全库 123 + 持仓 10 + 现金类 5），全部串行 HTTP，是耗时从
# 8.0min 涨到 13.7min 的主因。改为先并发预取（线程本地 Session），结果按
# (reg, ecd) 缓存给持仓/全库两个循环复用，不改变任何校验口径。
def nlc164_prefetch_workers():
    try:
        n = int(os.environ.get("NLC164_WORKERS", "6") or 6)
    except ValueError:
        n = 6
    return max(1, min(8, n))


def prefetch_nlc164_fallbacks(jobs, bindings=None, workers=None):
    """E294：并发预取 NLC164 兜底。

    jobs: [(key, product, reg, ecd)]；返回 {key: (hit, src)}。
    单条异常只影响该条（记为未命中），不影响其它并发任务。
    """
    out = {}
    if not jobs:
        return out
    if workers is None:
        workers = nlc164_prefetch_workers()

    def _run(job):
        key, product, reg, ecd = job
        try:
            return key, nlc164_fallback(product, str(reg), bindings, ecd=ecd)
        except Exception as exc:
            return key, (None, "NLC164预取异常:%s" % str(exc)[:80])

    if workers <= 1 or len(jobs) <= 1:
        for job in jobs:
            k, r = _run(job)
            out[k] = r
        return out
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(workers, len(jobs))) as ex:
        for k, r in ex.map(_run, jobs):
            out[k] = r
    return out


def holding_regcodes():
    """交易记录里所有出现过的 pid → regCode（去重）"""
    tx, _ = load_js_var(TX_JS, "TRANSACTIONS")
    pids = sorted(set(it["pid"] for it in tx.get("items", [])))
    lib, _ = load_js_var(LIB_JS, "PRODUCT_LIBRARY")
    data, _ = load_js_var(DATA_JS, "REPORT_DATA")
    byid = {x["id"]: x for x in lib.get("items", [])}
    byid.update({x["id"]: x for x in data.get("products", [])})
    out = []
    for pid in pids:
        x = byid.get(pid)
        if x and x.get("regCode"):
            out.append((pid, x["regCode"], x))
    return out


# ---------------- 路径 1：建行官网 NLC165 全量 ----------------
# E205（2026-12-14）：建行接口对 NLC165 单次返回条数加了硬限制——REC_IN_PAGE>=40
# 一律返回「交易失败 参考代码YDCA03216043 未能处理您的请求」，原值 1000 导致主源
# 抓 0 条、全库净值停更（autofix 复用本函数同样失效）。实测 <=30 稳定成功、
# >=40 稳定失败。E207 基线 REC_IN_PAGE=30；实际值改由 daily/source_profile.json
# 动态覆盖，失败时按 [30,20,10,5] 自动降级，绝不再让主源静默失效。
NLC165 = ("https://wealth3.ccb.com/tran/WCCMainPlatV5?CCB_IBSVersion=V5"
          "&SERVLET_NAME=WCCMainPlatV5&TXCODE=NLC165&Rs_MtdCd=1"
          "&REC_IN_PAGE={size}&PAGE_JUMP={page}")
NLC165_REF = "https://wealth3.ccb.com/cn/finance/products/net_value/list.html"
# E207：低于此行数视为「主源失效」，不为 0 条也照样报错。
MIN_NLC165_ROWS = 500
# E211（2026-12-14）：NLC165 只是官网「净值列表」的展示子集，不是全量产品库。
# 实测全量 398 页 / 7951 行 / 6692 个 ECD，浦银月月鑫177号、周周鑫286号等
# 根本不在列表里，但 NLC164（按 ECD 查单产品历史净值）能取到完整序列
# （177号 12-11=1.000200，与用户建行APP截图逐位一致）。此前把 NLC164 只用于
# 现金类，导致「列表缺失」被误判成「源端取不到」。以下是 NLC164 兜底所需的
# 市场代码解析表：机构 -> Txn_Mkt_ID（由 NLC165 全量记录统计得出）。
NLC165_MKT_BY_INST = {
    "浦银理财": "066",
    "中银理财": "0Y3",
    "建信理财": "0JH",
    "民生理财": "0MS",
    "招银理财": "0ZY1",
    "交银理财": "0Y88",
    "中邮理财": "0PWM",
    "光大理财": "0EW",
    "信银理财": "0YZX",
    "贝莱德建信": "0BK",
}
# pull_nlc165 顺带填充：ECD -> 市场代码 / 机构名，供 NLC164 兜底精确解析参数。
NLC165_MKT_BY_ECD = {}
NLC165_INST_BY_ECD = {}


# E202：NLC165 抓取时顺带记录每个 ECD 最新日的每万份收益（现金类专用）。
# 用模块级索引避免改 pull_nlc165 返回签名（backfill_byname/nav_official 也调用它）。
NLC_PER10K_BY_ECD = {}
# E298：中银官网每万份收益进程内缓存（boc_share -> {date: 万收}），5 只现金类各取一次。
_boc_pk_cache = {}
# E207：每次抓取的健康画像；任何调用方都可据此判断主源是否真的抓到了数据。
NLC165_HEALTH = {
    "source": "NLC165", "healthy": False, "page_size": 30, "pages": 0,
    "rows": 0, "records": 0, "attempts": [], "reason": "尚未抓取",
}
# E207：自绑定唯一源用的索引（name_key/身份核 -> 该名下出现过的 ECD 集合）。
NLC_ECD_BY_NAMEKEY = {}
NLC_ECD_BY_IDENTITY = {}


def nlc165_url(page, size):
    return NLC165.format(page=page, size=size)


def fetch_nlc165_page(page, size, tries=3):
    """E216 单页级容错：单页偶发抖动重试到成功，返回 (j, reason)。

    reason 非空表示这一页确实取不到（已重试耗尽）；由调用方跳过该页继续，
    绝不再因一页抖动丢弃整批已抓数据。提升为模块级函数以便回归测试。
    """
    last = ""
    for attempt in range(tries):
        code, text = http_get(nlc165_url(page, size), referer=NLC165_REF,
                              timeout=30, legacy=True)
        if code == 200 and text and not looks_like_ccb_error(text):
            try:
                j = json.loads(text)
            except json.JSONDecodeError:
                j = None
            if j is not None and str(j.get("SUCCESS")).lower() == "true":
                return j, ""
            last = "SUCCESS/非JSON（页 %s 次 %s）" % (page, attempt + 1)
        else:
            if code == 200 and text and looks_like_ccb_error(text):
                last = "交易失败页（页 %s 次 %s）" % (page, attempt + 1)
            else:
                last = "HTTP %s 空响应（页 %s 次 %s）" % (code, page, attempt + 1)
        if attempt + 1 < tries:
            time.sleep(0.3 * (attempt + 1))
    return None, last


# E306（2026-12-21）：NLC165 全量翻页列表只是展示子集，但同一接口支持
# &IvsmPd_ECD=<ecd> 精确查询单产品最新一条（实测 6 只列表缺失产品全部命中）。
# 用于「ECD 不在主列表」时先向官网核实：有更新点就补，确认最新=库内就归 SOURCE_LAG。
NLC165_ECD_LOOKUP_CACHE = {}


def query_nlc165_by_ecd(ecd, tries=2, timeout=30):
    """E306：NLC165 按 ECD 精确查询单产品最新净值，返回 (date, nav) 或 None。

    与全量列表同源同字段，不依赖 NLC164 的 NHY000 会话。只缓存成功结果，
    失败/未命中不缓存，避免一次网络抖动被长期记住。
    """
    ecd = str(ecd or "").strip()
    if not ecd:
        return None
    if ecd in NLC165_ECD_LOOKUP_CACHE:
        return NLC165_ECD_LOOKUP_CACHE[ecd]
    url = nlc165_url(1, 30) + "&IvsmPd_ECD=" + urllib.parse.quote(ecd, safe="")
    for attempt in range(tries):
        code, text = http_get(url, referer=NLC165_REF, timeout=timeout, legacy=True)
        if code == 200 and text and not looks_like_ccb_error(text):
            try:
                j = json.loads(text)
            except json.JSONDecodeError:
                j = None
            if j is not None and str(j.get("SUCCESS")).lower() == "true":
                for row in (j.get("PROD_MARKET_LIST") or []):
                    if str(row.get("IvsmPd_ECD") or "").strip() != ecd:
                        continue
                    nd = norm_date(row.get("Valt_Dt"))
                    nav = fnum(row.get("Unit_Ast_NetVal"))
                    if nd and nav is not None and nav > 0:
                        NLC165_ECD_LOOKUP_CACHE[ecd] = (nd, nav)
                        return NLC165_ECD_LOOKUP_CACHE[ecd]
                return None
        if attempt + 1 < tries:
            time.sleep(0.3 * (attempt + 1))
    return None


def _nlc165_cache_read():
    """E280：读取 NLC165 共享索引缓存；过期/跨日/不健康/损坏一律返回 None。"""
    try:
        age = time.time() - os.path.getmtime(NLC165_CACHE)
        if age < 0 or age > NLC165_CACHE_TTL:
            return None
        with open(NLC165_CACHE, encoding="utf-8") as f:
            obj = json.load(f)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    if obj.get("date") != datetime.now(CN).strftime("%Y-%m-%d"):
        return None
    h = obj.get("health") or {}
    if not h.get("healthy") or int(h.get("rows") or 0) < MIN_NLC165_ROWS:
        return None
    obj["_age"] = age
    return obj


def _nlc165_cache_apply(obj):
    """E280：把缓存对象还原成 (by_name, by_ecd) 并填充模块级索引全局。"""
    global NLC_PER10K_BY_ECD, NLC165_HEALTH, NLC_ECD_BY_NAMEKEY, NLC_ECD_BY_IDENTITY
    global NLC165_MKT_BY_ECD, NLC165_INST_BY_ECD
    by_name = {k: tuple(v) for k, v in (obj.get("by_name") or {}).items()}
    # E288：旧缓存可能含招银 B 份额，读取时同样自动剔除
    by_ecd = {k: tuple(v) for k, v in (obj.get("by_ecd") or {}).items()
              if not is_private_share_ecd(k)}
    NLC_PER10K_BY_ECD = {k: tuple(v) for k, v in (obj.get("per10k") or {}).items()
                         if not is_private_share_ecd(k)}
    NLC165_MKT_BY_ECD = dict(obj.get("mkt_by_ecd") or {})
    NLC165_INST_BY_ECD = dict(obj.get("inst_by_ecd") or {})
    NLC_ECD_BY_NAMEKEY = {k: {z for z in v if not is_private_share_ecd(z)}
                          for k, v in (obj.get("ecd_by_name") or {}).items()}
    NLC_ECD_BY_IDENTITY = {k: {z for z in v if not is_private_share_ecd(z)}
                           for k, v in (obj.get("ecd_by_ident") or {}).items()}
    NLC165_HEALTH = dict(obj.get("health") or {})
    return by_name, by_ecd


def _nlc165_cache_write(health, by_name, by_ecd, ecd_by_name, ecd_by_ident):
    """E280：健康抓取成功后落盘共享索引缓存；写入失败静默不影响主流程。"""
    try:
        obj = {
            "date": datetime.now(CN).strftime("%Y-%m-%d"),
            "savedAt": datetime.now(CN).strftime("%Y-%m-%d %H:%M:%S"),
            "health": health,
            "by_name": {k: list(v) for k, v in by_name.items()},
            "by_ecd": {k: list(v) for k, v in by_ecd.items()},
            "per10k": {k: list(v) for k, v in NLC_PER10K_BY_ECD.items()},
            "mkt_by_ecd": NLC165_MKT_BY_ECD,
            "inst_by_ecd": NLC165_INST_BY_ECD,
            "ecd_by_name": {k: sorted(v) for k, v in ecd_by_name.items()},
            "ecd_by_ident": {k: sorted(v) for k, v in ecd_by_ident.items()},
        }
        tmp = NLC165_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, NLC165_CACHE)
    except Exception as exc:
        print("  NLC165 索引缓存写入失败（忽略）：%s" % str(exc)[:120], flush=True)


def pull_nlc165(gap, use_cache=True):
    """返回 (by_name, by_ecd) 两个索引，只保留有效净值点。

    by_name: {name_key: (date, nav)}   —— 名称匹配兜底
    by_ecd:  {IvsmPd_ECD: (date, nav)} —— 渠道精确代码，跨渠道改名时最可靠
    副作用：填充 NLC_PER10K_BY_ECD（E202 现金类万收）、NLC_ECD_BY_NAMEKEY /
    NLC_ECD_BY_IDENTITY（E207 自动绑定）、NLC165_HEALTH + 健康报告文件（E207）。

    E207：页大小来自 source_profile.json；任何页返回错误页/SUCCESS=false/非 JSON/
    空首 Page 都判失败并换更小页大小重试，全档失败时 healthy=False，调用方必须非零退出。
    E280：默认优先读当日健康的共享缓存（NLC165_CACHE），未命中再全量抓取并回写；
    NLC165_CACHE=0 可禁用缓存（测试/排障）。
    """
    global NLC_PER10K_BY_ECD, NLC165_HEALTH, NLC_ECD_BY_NAMEKEY, NLC_ECD_BY_IDENTITY
    global NLC165_MKT_BY_ECD, NLC165_INST_BY_ECD
    if use_cache and os.environ.get("NLC165_CACHE", "1") != "0":
        cached = _nlc165_cache_read()
        if cached is not None:
            by_name, by_ecd = _nlc165_cache_apply(cached)
            print("  NLC165 索引缓存命中（%.1f 分钟前写入，%d 条 ECD），跳过全量抓取"
                  % (cached.get("_age", 0) / 60.0, len(by_ecd)), flush=True)
            write_source_health(NLC165_HEALTH)
            return by_name, by_ecd
    NLC_PER10K_BY_ECD = {}
    NLC_ECD_BY_NAMEKEY = {}
    NLC_ECD_BY_IDENTITY = {}
    NLC165_MKT_BY_ECD = {}
    NLC165_INST_BY_ECD = {}
    mkt_by_ecd, inst_by_ecd = {}, {}
    prof = load_source_profile()
    sizes = page_size_candidates(prof["page_size"], prof["fallback_sizes"])
    today = datetime.now(CN).strftime("%Y-%m-%d")
    health = {
        "source": "NLC165", "healthy": False, "page_size": prof["page_size"],
        "pages": 0, "rows": 0, "records": 0, "attempts": [], "reason": "",
    }
    final_by_name, final_by_ecd = {}, {}
    final_ecd_name, final_ecd_ident = {}, {}

    for size in sizes:
        by_name, by_ecd = {}, {}
        ecd_by_name, ecd_by_ident, per10k = {}, {}, {}
        records, pages, reason = 0, 0, ""
        skipped_pages, skipped_detail = 0, []
        max_pages = min(400, prof["max_pages"])

        def merge_page(arr):
            nonlocal records
            for x in arr:
                nd = norm_date(x.get("Valt_Dt"))
                nav = fnum(x.get("Unit_Ast_NetVal"))
                nm = name_key(x.get("Fnd_Nm"))
                ecd = str(x.get("IvsmPd_ECD") or "").strip()
                if ecd and is_private_share_ecd(ecd, x.get("Fnd_Nm")):
                    # E292：私行专属（私行 ECD 名单 或 源端名含私行字样）整条剔除，
                    # 含名称索引，避免误绑。公开 B 份额不再被误删。
                    continue
                if not nd or nav is None or nav <= 0 or nd > today:
                    continue
                records += 1
                if nm:
                    prev = by_name.get(nm)
                    if prev is None or nd > prev[0]:
                        by_name[nm] = (nd, nav)
                    if ecd:
                        ecd_by_name.setdefault(nm, set()).add(ecd)
                    ik = identity_key(x.get("Fnd_Nm"))
                    if ik and ecd:
                        ecd_by_ident.setdefault(ik, set()).add(ecd)
                if ecd:
                    prev = by_ecd.get(ecd)
                    if prev is None or nd > prev[0]:
                        by_ecd[ecd] = (nd, nav)
                    # E211：记录 ECD 的市场代码/机构名，供 NLC164 兜底精确解析参数
                    _mkt = str(x.get("Txn_Mkt_ID") or "").strip()
                    _inst = str(x.get("Inst_Nm") or "").strip()
                    if _mkt:
                        mkt_by_ecd[ecd] = _mkt
                    if _inst:
                        inst_by_ecd[ecd] = _inst
                    # E202：每万份收益（现金类单位净值恒1.0，万收取自此字段）
                    pk = fnum(x.get("Each_TenThsnd_Pft_Amt"))
                    if pk is not None:
                        pp = per10k.get(ecd)
                        if pp is None or nd > pp[0]:
                            per10k[ecd] = (nd, pk)

        # E284（2026-12-18）：先抓 page1 拿 TOTAL_PAGE，剩余页用线程池并发抓取
        # （默认 4 workers，环境变量 NLC165_WORKERS 可调，=1 回退串行）；按页序合并，
        # 单页重试（fetch_nlc165_page）、skipped_pages 健康阈值与缓存写入口径不变。
        # 267 页串行约 2–3min → 4 并发约 40–60s。
        j1, perr1 = fetch_nlc165_page(1, size, tries=3)
        if perr1:
            reason = "首Page取不到（%s）" % perr1
        else:
            arr1 = j1.get("PROD_MARKET_LIST") or []
            if not arr1:
                reason = "首Page无数据（页大小 %s）" % size
            else:
                merge_page(arr1)
                pages = 1
                total_page = int(j1.get("TOTAL_PAGE") or 1)
                last_page = min(total_page, max_pages, 400)
                try:
                    workers = int(os.environ.get("NLC165_WORKERS", "4") or 4)
                except ValueError:
                    workers = 4
                workers = max(1, min(8, workers))
                rest = list(range(2, last_page + 1))
                if rest and workers <= 1:
                    for p in rest:
                        jp, perr = fetch_nlc165_page(p, size, tries=3)
                        if perr:
                            skipped_pages += 1
                            if len(skipped_detail) < 12:
                                skipped_detail.append("p%s:%s" % (p, perr.split("（")[0]))
                        else:
                            merge_page(jp.get("PROD_MARKET_LIST") or [])
                        pages += 1
                        if gap:
                            time.sleep(gap)
                elif rest:
                    from concurrent.futures import ThreadPoolExecutor
                    with ThreadPoolExecutor(max_workers=workers) as ex:
                        futs = []
                        for p in rest:
                            futs.append((p, ex.submit(fetch_nlc165_page, p, size, 3)))
                            if gap:
                                time.sleep(gap)
                        for p, fut in futs:
                            try:
                                jp, perr = fut.result()
                            except Exception as exc:  # noqa: BLE001
                                jp, perr = None, str(exc)[:80]
                            if perr or jp is None:
                                skipped_pages += 1
                                if len(skipped_detail) < 12:
                                    skipped_detail.append(
                                        "p%s:%s" % (p, (perr or "error").split("（")[0]))
                            else:
                                merge_page(jp.get("PROD_MARKET_LIST") or [])
                            pages += 1
        # E216：跳过页占比 <=15% 视为可接受抖动；>15% 说明源端整体不稳，换档重试。
        skip_ratio = (skipped_pages / pages) if pages else 1.0
        enough = (not reason) and len(by_ecd) >= MIN_NLC165_ROWS and skip_ratio <= 0.15
        health["attempts"].append({
            "size": size, "pages": pages, "records": records,
            "rows": len(by_ecd), "reason": reason,
            "skipped_pages": skipped_pages, "skip_ratio": round(skip_ratio, 3),
            "skipped_detail": skipped_detail,
        })
        if enough:
            final_by_name, final_by_ecd = by_name, by_ecd
            final_ecd_name, final_ecd_ident = ecd_by_name, ecd_by_ident
            NLC_PER10K_BY_ECD = per10k
            NLC165_MKT_BY_ECD, NLC165_INST_BY_ECD = mkt_by_ecd, inst_by_ecd
            note = ("（跳过 %d/%d 页，占比 %.1f%%）" % (skipped_pages, pages, skip_ratio * 100)
                    if skipped_pages else "")
            health.update({"healthy": True, "page_size": size, "pages": pages,
                           "rows": len(by_ecd), "records": records, "reason": "",
                           "skipped_pages": skipped_pages, "note": note})
            if skipped_pages:
                print("E216 单页容错：%s 档跳过 %d/%d 页（%.1f%%）仍判健康%s" %
                      (size, skipped_pages, pages, skip_ratio * 100,
                       "：" + ",".join(skipped_detail) if skipped_detail else ""), flush=True)
            if size != prof["page_size"] or not prof.get("last_good_at"):
                prof["page_size"] = size
                prof["last_good_at"] = datetime.now(CN).strftime("%Y-%m-%d %H:%M")
                save_source_profile(prof)
            break
        if not reason:
            if len(by_ecd) < MIN_NLC165_ROWS:
                reason = "有效索引仅 %d 条，低于下限 %d" % (len(by_ecd), MIN_NLC165_ROWS)
            else:
                reason = "跳过页过多 %d/%d（%.1f%%>15%%）" % (
                    skipped_pages, pages, skip_ratio * 100)
            health["attempts"][-1]["reason"] = reason
    if not health["healthy"]:
        health["reason"] = (health["attempts"][-1]["reason"]
                            if health["attempts"] else "无可用页大小")
        # 保留最后一次的部分索引供诊断；主流程会因 healthy=False 非零退出。
        final_by_name, final_by_ecd = by_name, by_ecd
        final_ecd_name, final_ecd_ident = ecd_by_name, ecd_by_ident
        NLC_PER10K_BY_ECD = per10k
        NLC165_MKT_BY_ECD, NLC165_INST_BY_ECD = mkt_by_ecd, inst_by_ecd
    NLC_ECD_BY_NAMEKEY = final_ecd_name
    NLC_ECD_BY_IDENTITY = final_ecd_ident
    NLC165_HEALTH = health
    write_source_health(health)
    if health.get("healthy"):
        _nlc165_cache_write(health, final_by_name, final_by_ecd,
                            final_ecd_name, final_ecd_ident)
    return final_by_name, final_by_ecd


# ---------------- 路径 2：中邮理财官网列表 ----------------
PSBC_LIST = "https://www.psbc-wm.com/pswm-api/product/search?pageNum={page}"


def pull_psbc(gap, max_pages=0):
    """返回 {regCode: (date, nav)}。max_pages=0 表示不抓。

    中邮官网列表按登记编码升序、每页固定 10 条、共 ~440 页，2026 新品集中在
    尾部（380~440 页）。故 max_pages=N 抓「最后 N 页」而非前 N 页——否则 N=60
    只能覆盖 2020 年老产品，新品永远抓不到（2026-12-02 实测前 15 页仅老编码）。
    """
    idx = {}
    if not max_pages:
        return idx

    def absorb(data):
        for x in data.get("list") or []:
            reg = str(x.get("wp_registration_code") or "").strip()
            nd = norm_date(x.get("update_date"))
            nav = fnum(x.get("nav"))
            today = datetime.now(CN).strftime("%Y-%m-%d")
            if not reg or not nd or nav is None or nav <= 0 or nd > today:
                continue
            prev = idx.get(reg)
            if prev is None or nd > prev[0]:
                idx[reg] = (nd, nav)

    # 先探首页拿 totalPage（服务端固定 pageSize=10，pageSize 参数无效）
    try:
        code, text = http_get(PSBC_LIST.format(page=1),
                              referer="https://www.psbc-wm.com/", timeout=25, legacy=True)
    except Exception:
        return idx
    if code != 200 or not text:
        return idx
    try:
        first = json.loads(text).get("data") or {}
    except json.JSONDecodeError:
        return idx
    absorb(first)
    total = int(first.get("totalPage") or 1)
    start = max(2, total - max_pages + 1)  # 首页已抓，从第 2 页起补尾部区间
    for page in range(start, total + 1):
        try:
            code, text = http_get(PSBC_LIST.format(page=page),
                                  referer="https://www.psbc-wm.com/", timeout=25, legacy=True)
        except Exception:
            continue
        if code != 200 or not text:
            break
        try:
            data = json.loads(text).get("data") or {}
        except json.JSONDecodeError:
            break
        absorb(data)
        if gap:
            time.sleep(gap)
    return idx


# ---------------- 路径 2b：交银理财官网单点兜底 ----------------
# 交银产品官网（bocommwm）常先于建行代销 NLC165 披露 T-1，或 NLC165 根本未收录；
# 用官网 fundcode 精确抓最新点补上。fundcode 由登记编码映射、按库内净值量级消歧，
# 避免按名称匹配串到同名多持有期份额（如日开114号有 7/90 天两版、13号有三版）。
# 2026-12-02 从 3 只扩到 16 只：官网关键词按简称检索 + 净值±5万份消歧逐只核验。
BOCOM_FUNDCODES = {
    # E229（2026-12-15）全库ECD审计补：按产品全名+建行代销+官网净值逐位核锁定，官网已到 T-1
    "Z7000926002551": "5811226898",  # 稳享慧选日开45号（90天持有期），建行代销，1.0009；排除5811226423(180天/光大)
    "Z7000926002150": "5811226799",  # 稳享固收精选日日开19号，建行代销，官网12-14=1.0041
    # E360（2026-12-25，用户定案取代 E288）：非持仓产品一律默认普通份额，
    # 133/127/78 号改回交银官网普通份额代码；持仓产品按实际持有份额锁定不受影响。
    "Z7000926001562": "5811226658",  # 稳享灵动慧利日开133号（7天持有期，普通份额）
    "Z7000926002487": "5811226901",  # 稳享灵动慧利日开127号（90天持有期，普通份额）
    "Z7000926002784": "5811226965",  # 稳享灵动慧利日开78号（180天持有期，普通份额，12-30成立）
    "Z7000926001560": "5811226608",  # 稳享灵动慧利日开132号（7天持有期）
    "Z7000926001674": "5811226578",  # 稳享固收精选日日开12号（E360 普通份额）
    "Z7000926002184": "5811226809",  # 稳享慧选日开49号（180天持有期）
    "Z7000926002345": "5811226812",  # 稳享灵动慧利日开80号（14天持有期）
    "Z7000926002133": "5811226811",  # 稳享灵动慧利日开69号（14天持有期）
    "Z7000926002157": "5811226777",  # 稳享慧选日开41号（90天持有期）
    "Z7000926001950": "5811226688",  # 稳享灵动慧利日开114号（90天持有期，nav=1.0064）
    "Z7000926001800": "5811226687",  # 稳享灵动慧利日开79号（14天持有期）
    "Z7000926001926": "5811226680",  # 稳享慧选日开19号（180天持有期）
    "Z7000926001927": "5811226663",  # 稳享慧选日开39号（90天持有期）
    "Z7000926001471": "5811226656",  # 稳享慧选日开36号（90天持有期）
    "Z7000926001549": "5811226634",  # 稳享慧选日开5号（180天持有期）
    "Z7000926001548": "5811226623",  # 稳享慧选日开13号（90天持有期，nav=1.0087）
    "Z7000926001561": "5811226587",  # 稳享灵动慧利日开93号（30天持有期）
}
BOCOM_BASE = "https://www.bocommwm.com"
BOCOM_LIST = "/SITE/queryJylcProductInfo.do"
BOCOM_REF = (BOCOM_BASE + "/BankCommSite/shtml/jylc/cn/2503327/2503412/list.shtml"
             "?channelId=2503327")


def _bocom_post(path, body):
    """交银官网 REQ_MESSAGE 包裹协议（需 legacy TLS + 绕代理）。"""
    msg = json.dumps({"REQ_HEAD": {"TRAN_PROCESS": "", "TRAN_ID": ""},
                      "REQ_BODY": body}, ensure_ascii=False, separators=(",", ":"))
    import urllib.parse
    data = urllib.parse.urlencode({"REQ_MESSAGE": msg}).encode()
    req = urllib.request.Request(BOCOM_BASE + path, data=data, headers={
        "User-Agent": DESKTOP_UA,
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "X-Requested-With": "XMLHttpRequest", "Origin": BOCOM_BASE,
        "Referer": BOCOM_REF, "Accept": "application/json, text/javascript, */*; q=0.01"})
    ctx = _legacy_ctx()
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ctx), urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=25) as r:
        payload = json.loads(r.read().decode("utf-8"))
    head = payload.get("RSP_HEAD") or {}
    if head.get("TRAN_SUCCESS") != "1":
        return []
    result = (payload.get("RSP_BODY") or {}).get("result") or []
    return result if isinstance(result, list) else []


def pull_bocom_index(fundcodes):
    """按 fundcode 批量取交银官网最新点：{fundcode: (date, nav)}。

    全量列表只拉一次（keyWord 按所需产品名逐个查更慢且 name 易变），
    用 fundcode 精确匹配，避免同名多期串数据。
    """
    out = {}
    want = set(fundcodes)
    if not want:
        return out
    # 一次拉全量（pageStart/pageEnd 是行号，这里取足够多覆盖交银全系）
    try:
        rows = _bocom_post(BOCOM_LIST, {
            "pageStart": 1, "pageEnd": 400, "product": "personal", "keyWord": ""})
    except Exception:
        rows = []
    for it in rows:
        fc = str(it.get("c_fundcode") or "").strip()
        if fc in want:
            d = norm_date(it.get("d_cdate"))
            nav = fnum(it.get("f_netvalue"))
            if d and nav and nav > 0:
                out[fc] = (d, nav)
    # 全量未覆盖的，按 fundcode 精确查一次（官网列表支持代码检索）
    for fc in want - set(out):
        try:
            hits = _bocom_post(BOCOM_LIST, {
                "pageStart": 1, "pageEnd": 15, "product": "personal", "keyWord": fc})
            for it in hits:
                if str(it.get("c_fundcode") or "").strip() == fc:
                    d = norm_date(it.get("d_cdate"))
                    nav = fnum(it.get("f_netvalue"))
                    if d and nav and nav > 0:
                        out[fc] = (d, nav)
                        break
        except Exception:
            continue
    return out


# ---------------- 路径 3：建信官网 chart ----------------
CCB_CHART = "https://www.wealthccb.com/website/v1/api/product/chart?id={ecd}"


def pull_ccb_chart(ecd):
    """返回按日期升序的 [(date, nav)]。"""
    code, text = http_get(CCB_CHART.format(ecd=ecd), referer="https://www.wealthccb.com/", timeout=25)
    if code != 200 or not text:
        return []
    try:
        j = json.loads(text)
    except json.JSONDecodeError:
        return []
    rows = []
    for it in (j.get("data") or []):
        nd = norm_date(it.get("drivDt"))
        nav = fnum(it.get("netVal"))
        if nd and nav is not None:
            rows.append((nd, nav))
    rows.sort()
    return rows


# ---------------- 净值序列更新（只追加更新的点） ----------------

# 成立日确认净值（用户核验的凭据，不是推算）：
# 募集期官网/代销页展示的 nav=1.000000 只是占位（未成立、未起息、无份额），不得入账；
# 成立日/起息日按份额确认的 1.000000 是真实初始单位净值，可作为首个披露点入账。
#
# 2026-12-02 起改为「自动打底 + 源端覆盖」两段式，不再依赖逐只人工登记：
#   1) 打底：凡库内「已有成立日 && 成立日<=今天 && 尚无任何净值序列」的产品（新品占位
#      入库的普遍情形），一律按成立日写入 1.0 首点，打 seedBase 标记；新品的持仓收益
#      当天即可显示，不必等用户截图核验再手工加字典。
#   2) 覆盖：源端随后披露的成立日真实首点若 != 1.0（如 1.0001），用真实值替换打底点。
#      seedBase 只在首点仍是打底值时生效，一旦被真实源覆盖即清除，绝不污染后续真实序列。
# 本字典降级为「成立日初始净值经核验 != 1.0」的特例登记（键=登记编码，值=(确认日,净值,来源)），
# 无特例的新品走默认 1.0 打底；保留它也让已核验产品有据可查。
INCEPTION_NAV_CONFIRMED = {
    "Z7001626001126": (
        "2026-11-27", 1.0,
        "建行App持仓明细·起息日份额按1.000000确认（用户截图核验 2026-11-27）",
    ),
}


def is_pre_inception_placeholder(product, date, nav):
    """募集期 nav=1.0 占位过滤：日期早于成立日的一律不认；
    成立日当日及之后的 1.0 是份额按 1 确认的真实初始净值，允许入账。"""
    if nav is None:
        return True
    try:
        if abs(float(nav) - 1.0) > 1e-9:
            return False
    except (TypeError, ValueError):
        return True
    inc = str(product.get("inception") or "")
    return bool(inc) and str(date) < inc


def apply_inception_seeds(lib_items, today=None):
    """为库内「已成立 && 尚无任何净值序列」的产品写入成立日 1.0 打底首点。

    新品占位入库后普遍要等 T+1~T+2 源端才披露首点，期间持仓收益为空。改为成立当天
    即按份额确认惯例打底 1.0，并把首点日期记入 seedBase，供源端真实首点覆盖修正。
    已核验为「初始净值 != 1.0」的特例走 INCEPTION_NAV_CONFIRMED 精确取值。
    有任意真实披露序列的产品一律跳过，绝不覆盖。返回写入数量。
    """
    today = today or datetime.now(CN).strftime("%Y-%m-%d")
    n = 0
    for x in lib_items:
        if x.get("dates") or x.get("latestDate"):
            continue  # 已有真实披露序列，不用初始点覆盖
        inc = str(x.get("inception") or "")
        if not inc or inc > today:
            continue  # 无成立日或未到成立日（仍在募集期），不打底
        seed = INCEPTION_NAV_CONFIRMED.get(str(x.get("regCode") or ""))
        if seed:
            date, nav, src = seed
            if date < inc:
                continue
        else:
            date, nav = inc, 1.0
            src = "成立日份额按1.000000确认（自动打底，待源端真实首点覆盖）"
        if not apply_point(x, date, nav):
            continue
        x["source"] = src
        x["navTried"] = date  # 当天不再重复尝试，避免募集期占位被写回
        x["seedBase"] = date  # 标记打底首点：仅当首点仍为此点时才允许源端覆盖
        n += 1
        print("  成立日打底净值 %-18s %s nav=%.6f [%s]" %
              (str(x.get("regCode"))[-8:], date, nav, src), flush=True)
    return n


def override_seed_base(product, date, nav, src=""):
    """源端披露成立日真实首点（可能 != 1.0）时覆盖打底点，返回是否真的覆盖。

    仅当产品带有 seedBase 标记、且首个净值点正是打底点（日期==seedBase）时生效；
    一旦首点已被真实序列替代（无标记）或打底点已不是首点，一律拒绝，绝不改写真实披露。
    """
    base = str(product.get("seedBase") or "")
    if not base or str(date) != base:
        return False
    dates = list(product.get("dates") or [])
    navs = list(product.get("nav") or [])
    if not dates or dates[0] != base or len(navs) != len(dates):
        return False
    # 首点已非打底 1.0（被别的路径写成真实净值）说明已被覆盖过，撤标记并拒绝二次改写。
    if abs(float(navs[0]) - 1.0) > 1e-9:
        product.pop("seedBase", None)
        return False
    if nav is None:
        return False
    try:
        newnav = round(float(nav), 6)
    except (TypeError, ValueError):
        return False
    if abs(newnav - float(navs[0])) < 1e-9:
        return False  # 源端与打底一致（1.0），无需改写；保留标记以备日后真实差异修正
    navs[0] = newnav
    per = list(product.get("per10k") or [])
    while len(per) < len(navs) - 1:
        per.append(None)
    # 首点变化会影响第 2 点的万份收益，重算后全部对齐
    per = [None] + [round((navs[k] - navs[k - 1]) * 10000, 2) for k in range(1, len(navs))]
    product["nav"] = navs
    product["per10k"] = per
    product["latestNav"] = navs[-1]
    product["source"] = src or ("源端披露真实成立日首点（覆盖打底 1.0）")
    product.pop("seedBase", None)
    print("  源端覆盖打底 %-18s %s 1.000000 -> %.6f [%s]" %
          (str(product.get("regCode"))[-8:], date, newnav, product["source"]), flush=True)
    return True


def _normalize_series_by_date(product, cash=False):
    """E298（2026-12-21）：把可能倒序的 dates/nav/per10k 三数组按日期升序归一。

    历史倒序残留（建行 NLC164 部分 ECD 返回新→旧，早期 to_item 未排序直接落库）会让
    apply_point 的判重 date<=dates[-1] 把新点当旧点拒绝、latestDate 停在旧点。追加前
    统一归一，保证判重与 latest 都基于「末位=最新」。

    普通产品 per10k 是相邻净值差，排序后必须重算；现金类 per10k 是官网披露的真实万收、
    与日期一一对应，排序时跟随日期整体移动，不可从净值差重算（恒1.0差恒为0）。
    """
    dates = list(product.get("dates") or [])
    if len(dates) < 2 or dates == sorted(dates):
        return False
    navs = list(product.get("nav") or [])
    per = list(product.get("per10k") or [])
    if cash:
        triples = sorted(zip(dates, navs, per), key=lambda t: t[0])
        dates = [t[0] for t in triples]
        navs = [t[1] for t in triples]
        per = [t[2] for t in triples]
    else:
        pairs = sorted(zip(dates, navs), key=lambda t: t[0])
        dates = [t[0] for t in pairs]
        navs = [t[1] for t in pairs]
        per = [None] + [round((navs[k] - navs[k - 1]) * 10000, 2) if navs[k - 1] else None
                        for k in range(1, len(navs))]
    product["dates"] = dates
    product["nav"] = navs
    product["per10k"] = per
    product["latestDate"] = dates[-1]
    product["latestNav"] = navs[-1]
    return True


def apply_point(product, date, nav):
    """把单个净值点追加到产品序列，返回是否真的更新。"""
    _normalize_series_by_date(product, cash=False)  # E298：先归一历史倒序序列
    dates = list(product.get("dates") or [])
    navs = list(product.get("nav") or [])
    per = list(product.get("per10k") or [])
    if dates and date <= dates[-1]:
        return False
    if dates and navs and len(navs) != len(dates):
        return False  # 结构异常，跳过避免污染
    dates.append(date)
    navs.append(round(nav, 6))
    # 占位产品初始化时 per10k 可能是 [None]（nav 为空）。追加首点时必须把数组
    # 收敛到与 nav 等长，否则 check_data 的结构校验会报长度不等。
    while len(per) > len(navs) - 1:
        per.pop()
    while len(per) < len(navs) - 1:
        per.append(None)
    if len(navs) >= 2 and navs[-2]:
        per.append(round((navs[-1] - navs[-2]) * 10000, 2))
    else:
        per.append(None)
    product["dates"] = dates
    product["nav"] = navs
    product["per10k"] = per
    product["latestDate"] = date
    product["latestNav"] = round(nav, 6)
    return True


def apply_cash_point(product, date, nav, per10k):
    """E202 现金类净值点追加：nav 用 NLC164 单位净值（恒 1.0），
    per10k 直接写 NLC165 官网披露的真实每万份收益（保留 4 位小数），
    不从净值差折算——单位净值恒 1.0 时差恒为 0，折算会丢失真实万收。
    中间日源端未披露万收时 per10k=None（前端今日万收会按披露值/净值差兜底）。"""
    _normalize_series_by_date(product, cash=True)  # E298：先归一历史倒序序列
    dates = list(product.get("dates") or [])
    navs = list(product.get("nav") or [])
    per = list(product.get("per10k") or [])
    if dates and date <= dates[-1]:
        return False
    if dates and navs and len(navs) != len(dates):
        return False
    dates.append(date)
    navs.append(round(nav, 6))
    while len(per) > len(navs) - 1:
        per.pop()
    while len(per) < len(navs) - 1:
        per.append(None)
    per.append(None if per10k is None else round(float(per10k), 4))
    product["dates"] = dates
    product["nav"] = navs
    product["per10k"] = per
    product["latestDate"] = date
    product["latestNav"] = round(nav, 6)
    return True


def refresh_cash_nav(product, cfg, pk_info, boc_pk=None):
    """E202/E299：现金类产品日期推进 + 真实万份收益写入；返回 [(date, nav, per10k)]。

    E202：单位净值恒 1.0 是现金类真实值（非占位），用 NLC164 校验。
    E299（2026-12-21）按用户原则修正 E298 的「日期锚定万收日」：
    日期与收益是两条独立事实，不再互相牵制。
      - 日期：**忠实反映建行 NLC164 披露的净值日**——披露到哪就写到哪（含周末），
        是什么时候就是什么时候，不因万收未披露而回退、也不凭恒1.0 空推。
      - 万收：走中银官网 eachTenThousandProfit（boc_pk，NLC165 pk_info 兜底），
        当天有真实万收就写入，没有（周末/未披露）则写 None，由前端标「待披露」。
    这样 latestDate 始终是官方真实披露的净值日，收益缺失如实标注而不篡改日期。
    """
    cur = product.get("latestDate") or ""
    start = (datetime.now(CN) - timedelta(days=30)).strftime("%Y-%m-%d")
    end = datetime.now(CN).strftime("%Y-%m-%d")
    hist = pull_ccb_history_nav(cfg["ecd"], cfg["mkt"], cfg["sale"], start, end)
    if not hist:
        return []
    # 真实万收：中银官网（boc_pk）优先，NLC165（pk_info）兜底；只作收益值，不决定日期
    pk_map = dict(boc_pk or {})
    pk_date, pk_val = pk_info if pk_info else ("", None)
    if pk_date and pk_val is not None and pk_date not in pk_map:
        pk_map[pk_date] = pk_val
    out = []
    for d, nav in hist:                        # 日期以建行披露的净值日为准，是什么时候就是什么时候
        if d <= cur or abs(nav - 1.0) > 1e-6:   # 只推进更新的、恒1.0 的现金类净值日
            continue
        perval = pk_map.get(d)                  # 有真实万收就写，没有就 None（前端标待披露）
        out.append((d, nav, perval))
    return out


def save(data, lib, data_changed=False, lib_changed=False):
    """只写确实有净值更新的文件；asOf/fetchedAt 只前进一步，不回退快照日。"""
    now = datetime.now(CN).strftime("%Y-%m-%d %H:%M")
    if data_changed:
        data["fetchedAt"] = now
        # asOf 只升不降：产品最大净值日不应把"数据截至快照日"改小
        calc = max([p.get("latestDate", "") for p in data.get("products", [])] or [""])
        if calc > data.get("asOf", ""):
            data["asOf"] = calc
        with open(DATA_JS, "w", encoding="utf-8") as f:
            f.write("window.REPORT_DATA = " + json.dumps(data, ensure_ascii=False, indent=2) + ";\n")
    if lib_changed:
        items = lib.get("items", [])
        items.sort(key=lambda x: x.get("inception") or "", reverse=True)
        calc = max([x.get("latestDate", "") for x in items] or [""])
        if calc > lib.get("asOf", ""):
            lib["asOf"] = calc
        lib["fetchedAt"] = now
        with open(LIB_JSON, "w", encoding="utf-8") as f:
            json.dump(lib, f, ensure_ascii=False, indent=2)
        with open(LIB_JS, "w", encoding="utf-8") as f:
            f.write("window.PRODUCT_LIBRARY = " + json.dumps(lib, ensure_ascii=False) + ";\n")


def main():
    ap = argparse.ArgumentParser(description="持仓产品 T-1 净值攻坚")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不写文件")
    ap.add_argument("--all", action="store_true",
                    help="扩展到全库非持仓产品：用已抓取的 NLC165 索引补滞后净值。"
                         "接受精确名称/ECD 命中 + 安全代销前缀(南极星等)命中 + 身份核命中"
                         "(机构名前后缀/份额字母/渠道专享归一) + 交银官网单点兜底 + 真实净值"
                         "（跳过募集期 nav=1.0 占位与现金类等量级占位；成立日当日及之后的 1.0 "
                         "按份额确认的真实初始净值入账，前缀/身份核命中另过万份收益与净值差校验）；"
                         "默认关闭，仅处理持仓")
    ap.add_argument("--gap", type=float, default=0.15, help="分页间隔秒")
    ap.add_argument("--cw", action="store_true",
                    help="启用中国理财网兜底（限频、慢，默认关闭；常规由 nav_rotate.py 轮换补）")
    ap.add_argument("--psbc-pages", type=int, default=0,
                    help="中邮官网列表抓取页数（默认 0=跳过；全量 435 页很慢，一般靠中国理财网兜底即可）")
    ap.add_argument("--cw-gap", type=float, default=16.0,
                    help="中国理财网兜底调用间隔秒（平台限频默认 15s，避免触发人机验证）")
    ap.add_argument("--cw-max", type=int, default=6,
                    help="中国理财网兜底最多处理几只（避免 CI 超时）")
    ap.add_argument("--audit-source", action="store_true",
                    help="唯一源审计（E199）：扫描全库，列出库内滞后但名称/身份核命中源端更新"
                         "、却未绑定唯一源ECD的产品（名称漏抓风险），输出建议绑定的清单。只读不写。")
    a = ap.parse_args()
    # 目标 T-1：今天往前一个自然日（周末无净值，用最近的目标做阈值即可）
    t1 = (datetime.now(CN) - timedelta(days=1)).strftime("%Y-%m-%d")

    holds = holding_regcodes()
    print("真实持仓 %d 只（按交易记录）" % len(holds), flush=True)
    data, _ = load_js_var(DATA_JS, "REPORT_DATA")
    lib, _ = load_js_var(LIB_JS, "PRODUCT_LIBRARY")
    lib_items = lib.get("items", [])
    byid = {x["id"]: x for x in lib_items}
    byid.update({x["id"]: x for x in data.get("products", [])})
    cmap = {}
    if os.path.exists(CCB_MAP):
        try:
            cmap = json.load(open(CCB_MAP, encoding="utf-8"))
        except Exception:
            cmap = {}

    # 先对「已成立 && 无净值」的新品按成立日打底 1.0（北京时间口径，避免 UTC 差一天），
    # 必须早于 before/candidates 计算，否则同日的建行募集期 1.0 占位可能先把首点写成成立日之前。
    today_cn = datetime.now(CN).strftime("%Y-%m-%d")
    seeded = 0 if a.dry_run else apply_inception_seeds(lib_items, today_cn)
    changed = seeded
    changed_data = False
    changed_lib = seeded > 0
    if seeded:
        print("成立日 1.0 打底已补入 %d 只（仅库内已成立无净值者）" % seeded, flush=True)

    before = {pid: (byid[pid].get("latestDate") or "") for pid, _, _ in holds}
    data_pids = set(x["id"] for x in data.get("products", []))  # 区分写回哪个文件

    # 精确渠道代码映射：登记编码 -> {ecd,...}，跨渠道改名时仍可精确命中
    alias = {}
    if os.path.exists(REG_ALIAS):
        try:
            alias = json.load(open(REG_ALIAS, encoding="utf-8")).get("aliases", {})
        except Exception:
            alias = {}
    # E199：唯一源注册表优先于名称/身份核/别名。ECD 是产品唯一标识，
    # 对名称写法不一致的产品（贝淳23/24、贝嘉睿选灵动等）这是唯一可靠匹配路径。
    ecd_reg = load_ecd_registry()
    ecd_bindings = load_ecd_bindings()  # E211：NLC164 兜底解析 mkt/sale
    if ecd_reg:
        print("唯一源注册表 %d 条（登记编码->ECD，最高优先级）" % len(ecd_reg), flush=True)
    # E202：现金管理类专用路径配置（单位净值恒1.0，NLC164推进 + NLC165万份收益）
    cash_nav = load_cash_nav_registry()
    if cash_nav:
        print("现金类单位净值路径 %d 只（NLC164单位净值 + NLC165万份收益）" % len(cash_nav), flush=True)

    # E283：唯一源审计空候选秒过——先筛「已成立 + 有登记编码 + 未绑唯一源 ECD + 未在排除表」
    # 的候选；无候选直接结束，不拉 NLC165 全量索引（实测审计 6-7.5min 几乎全耗在拉 267 页索引，
    # 真正扫描 <1s，且多数轮次结果就是 0 只建议补绑）。有候选时照旧拉索引（优先复用 E280 缓存）。
    audit_cands = None
    if a.audit_source:
        ecd_excluded_pre = load_ecd_excluded()
        today_pre = datetime.now(CN).strftime("%Y-%m-%d")
        audit_cands = [
            x for x in lib_items
            if str(x.get("regCode") or "")
            and str(x.get("regCode") or "") not in ecd_reg
            and str(x.get("regCode") or "") not in ecd_excluded_pre
            and (x.get("inception") or "") and (x.get("inception") or "") <= today_pre
        ]
        if not audit_cands:
            print("\n=== 唯一源审计（E199）：以下产品靠名称命中但未绑唯一源ECD ===", flush=True)
            print("=== 审计结束：0 只建议补绑唯一源（E283：无未绑定候选，跳过 NLC165 索引拉取）===",
                  flush=True)
            return 0
        print("唯一源审计候选 %d 只（未绑定且已成立），开始审计..." % len(audit_cands), flush=True)

    print("抓取建行官网 NLC165 全量...", flush=True)
    _t_phase = time.time()
    nlc_by_name, nlc_by_ecd = pull_nlc165(a.gap)
    print("  [E294 计时] NLC165 全量 %.1fs" % (time.time() - _t_phase), flush=True)
    # E207 硬门禁：错误页/页大小变更/索引过少都必须非零退出，绝不允许「抓 0 条但退出 0」
    # 让 CI 误判成功、数据静默停在 T-2（E205 事故模式）。
    if not NLC165_HEALTH.get("healthy"):
        print("::error::E207 主源 NLC165 不健康：%s" %
              NLC165_HEALTH.get("reason", "未知原因"), flush=True)
        print("  尝试记录：%s" % json.dumps(NLC165_HEALTH.get("attempts", []),
                                         ensure_ascii=False), flush=True)
        print("  健康报告已写入 %s；本轮不写任何净值。" % SOURCE_HEALTH_JSON, flush=True)
        return 2
    # 身份核索引：解决机构名前后缀/份额字母/渠道专享写法不一致导致的名称对不上
    nlc_identity = build_identity_index(nlc_by_name)
    # E193 宽松身份核索引：再剥持有期写法差异与"号"，兜底新品名与代销名写法不同
    nlc_loose = build_loose_identity_index(nlc_by_name)
    print("  NLC165 有效净值 %d 只（名称 %d / ECD %d / 身份核 %d / 宽松身份核 %d）" %
          (len(nlc_by_name), len(nlc_by_name), len(nlc_by_ecd), len(nlc_identity),
           len(nlc_loose)), flush=True)

    # ---- 唯一源审计（E199）：找出「名称能命中源端更新、但未绑唯一源 ECD」的产品 ----
    # 这类产品靠名称/身份核侥幸抓到，一旦渠道改名（括号后缀/份额/持有期写法）就会漏抓。
    # 审计把它们列出来，人工核对净值后在 ecd_registry.json 绑定 ECD，从根上消除名称依赖。
    if a.audit_source:
        print("\n=== 唯一源审计（E199）：以下产品靠名称命中但未绑唯一源ECD ===", flush=True)
        print("（建议：核对库内历史与源端逐点一致后，在 ecd_registry.json 登记 ecd）", flush=True)
        ecd_excluded = load_ecd_excluded()
        audit_rows = []
        for x in (audit_cands or []):
            reg = str(x.get("regCode") or "")
            if not reg or reg in ecd_reg or reg in ecd_excluded:
                continue  # 已绑定唯一源 / 刻意排除（现金类占位）
            cur = x.get("latestDate") or ""
            curnav = x.get("latestNav")
            nm = x.get("name")
            # 只审已成立产品（未成立的源端 1.0 是募集期占位，无需绑定）
            inc = x.get("inception") or ""
            if not inc or inc > datetime.now(CN).strftime("%Y-%m-%d"):
                continue
            hit = None; via = ""
            h1 = lookup_nlc(nlc_by_name, nm)
            if h1 and h1[0] > cur:
                hit = h1; via = "名称"
            if not hit:
                idn = pick_identity(nlc_identity, nm, cur, curnav)
                if idn and idn[0] > cur:
                    hit = (idn[0], idn[1]); via = "身份核"
            if not hit:
                lz = pick_loose_identity(nlc_loose, nm, cur, curnav)
                if lz and lz[0] > cur:
                    hit = (lz[0], lz[1]); via = "宽松核"
            if hit:
                audit_rows.append((x.get("short") or nm or "", reg, cur, hit[0], hit[1], via))
        audit_rows.sort(key=lambda r: (r[3], r[0]), reverse=True)
        if not audit_rows:
            print("  全部已绑定唯一源或源端无更新，无遗漏。", flush=True)
        for short, reg, cur, hd, hv, via in audit_rows:
            print("  !! %-24s %s 库[%s] 源[%s=%.6f] 命中路径=%s" %
                  (short[:24], reg, cur or "-", hd, hv, via), flush=True)
        print("=== 审计结束：%d 只建议补绑唯一源 ===" % len(audit_rows), flush=True)
        return 0

    psbc = {}
    if a.psbc_pages:
        print("抓取中邮理财官网列表（%d 页）..." % a.psbc_pages, flush=True)
        _t_phase = time.time()
        psbc = pull_psbc(a.gap, a.psbc_pages)
        print("  中邮列表有效净值 %d 只（[E294 计时] %.1fs）" %
              (len(psbc), time.time() - _t_phase), flush=True)

    # E294：先并发预取 NLC164 兜底（持仓 + 全库），把百余次串行 HTTP 压成并发；
    # 两个循环里优先用预取结果，未覆盖到的键回落原串行调用（校验口径完全不变）。
    _t_phase = time.time()
    fb_jobs = []
    fb_seen = set()
    for pid, reg, _prod in holds:
        prod = byid.get(pid)
        if prod is None:
            continue
        ecd = ecd_reg.get(str(reg)) or (alias.get(str(reg)) or {}).get("ecd") or cmap.get(str(reg))
        if not ecd:
            continue
        h_ecd = nlc_by_ecd.get(ecd)
        h_nm = lookup_nlc(nlc_by_name, prod.get("name"))
        if (h_ecd and h_ecd[0] >= (t1 or "9999")) or (h_nm and h_nm[0] >= (t1 or "9999")):
            continue  # NLC165 已给到 T-1，无需兜底
        key = (str(reg), str(ecd))
        if key not in fb_seen:
            fb_seen.add(key)
            fb_jobs.append((key, prod, str(reg), str(ecd)))
    if a.all:
        hold_pids_pre = set(pid for pid, _, _ in holds)
        for x in lib_items:
            pid = x.get("id")
            if not pid or pid in hold_pids_pre or pid in data_pids:
                continue
            reg = str(x.get("regCode") or "")
            if reg in cash_nav:
                continue
            ecd = ecd_reg.get(reg) or (alias.get(reg) or {}).get("ecd") or cmap.get(reg)
            if not ecd:
                continue
            cur = str(x.get("latestDate") or "")
            h165 = nlc_by_ecd.get(ecd)
            # E297（2026-12-21）：NLC165 命中但停在旧点（h165[0] <= cur）时也必须预取
            # NLC164——展示列表更新常滞后于单产品接口（建行 APP 同源），12-21 早轮
            # 浦银 24 只的 12-18 新点即因「命中 NLC165 就跳过兜底」被漏抓。
            if cur >= (t1 or "9999"):
                continue  # 库内已达 T-1，无需兜底
            if h165 and h165[0] > cur:
                continue  # NLC165 已比库内新，主循环会直接用，无需兜底
            key = (reg, str(ecd))
            if key not in fb_seen:
                fb_seen.add(key)
                fb_jobs.append((key, x, reg, str(ecd)))
    nlc164_prefetched = prefetch_nlc164_fallbacks(fb_jobs, ecd_bindings)
    print("  [E294 计时] NLC164 兜底并发预取 %d 只（workers=%d）%.1fs" %
          (len(fb_jobs), nlc164_prefetch_workers(), time.time() - _t_phase), flush=True)

    # 中国理财网兜底：按需加载（延迟 import，避免在 dry-run/无依赖环境失败）
    nav_bulk = None
    cw_used = 0

    # E193：seeded（成立日打底）的计数与写盘标记必须保留，不能在这里重置为 0/False，
    # 否则只有打底、没有其他净值更新时 save() 不会被调用，打底首点根本写不进文件，
    # 次日又重复打底。changed_data 上面已初始化为 False，这里只初始化汇总表。
    t1_report = []  # (pid, short, best_date, reached, src) 供末尾汇总
    _t_phase = time.time()
    for pid, reg, _prod in holds:
        # 关键：必须取自主函数 load 的 byid，apply_point 的修改才会被 save 写回
        prod = byid.get(pid)
        if prod is None:
            continue
        candidates = []  # (date, nav, source)
        # 路径 1a（最可靠）：唯一源 ECD —— 注册表 > 别名表 > ccb_map（建信自用）
        # E199：注册表是权威唯一源，命中后即便名称对不上也能精确取到净值。
        ecd = ecd_reg.get(str(reg)) or (alias.get(str(reg)) or {}).get("ecd") or cmap.get(str(reg))
        if ecd and ecd in nlc_by_ecd:
            h = nlc_by_ecd[ecd]
            candidates.append((h[0], h[1], "建行官网ECD"))
        # 路径 1b：名称归一匹配（含 contains 兜底）
        hit = lookup_nlc(nlc_by_name, prod.get("name"))
        if hit:
            candidates.append((hit[0], hit[1], "建行官网"))
        # 路径 1c：身份核匹配（机构名前后缀/份额字母/渠道专享写法不一致时兜底）
        ident = pick_identity(nlc_identity, prod.get("name"), before.get(pid, ""),
                              prod.get("latestNav"))
        if ident and not (hit and ident[0] <= hit[0]):
            candidates.append((ident[0], ident[1], "建行官网身份核"))
        # E193 宽松身份核：名称/ECD/严格身份核都没命中时兜底持有期写法差异的新品
        if not ident and not hit and not (ecd and ecd in nlc_by_ecd):
            loose = pick_loose_identity(nlc_loose, prod.get("name"), before.get(pid, ""),
                                        prod.get("latestNav"))
            if loose:
                candidates.append((loose[0], loose[1], "建行官网宽松身份核"))
        if reg in psbc:
            candidates.append((psbc[reg][0], psbc[reg][1], "中邮官网"))
        # 建信官网 chart（ccb_map 的 ecd，通常是 JX/JXJXB 前缀）
        chart_ecd = cmap.get(str(reg))
        if chart_ecd and chart_ecd != ecd:
            rows = pull_ccb_chart(chart_ecd)
            if rows:
                candidates.append((rows[-1][0], rows[-1][1], "建信官网"))
        # E220（2026-12-15）：NLC164 单产品接口兜底（持仓循环此前缺失此路径）。
        # 中银稳富/悦享天添等整条不在 NLC165 展示子集、唯一源 ECD 在册时，
        # 建行 APP（NLC164）已披露 T-1；E219 只在 --all 全库循环接了 fallback，
        # 持仓循环漏接导致这批产品仍停 12-11。此处补齐，官网优先于理财网。
        if ecd and not any(c[0] >= (t1 or "9999") for c in candidates):
            fb, fsrc = nlc164_prefetched.get((str(reg), str(ecd))) or nlc164_fallback(
                prod, str(reg), ecd_bindings, ecd=ecd)
            if fb:
                candidates.append((fb[0], fb[1], fsrc))
        # 路径 4：上面没取到 T-1 就补中国理财网主源（官网优先，理财网仅兜底）
        best_so_far = max([c[0] for c in candidates], default="")
        if a.cw and best_so_far < t1 and cw_used < a.cw_max:
            cw_used += 1
            try:
                if nav_bulk is None:
                    import nav_bulk as _nb
                    nav_bulk = _nb
                elif a.cw_gap:
                    time.sleep(a.cw_gap)  # 限频：两次中国理财网调用之间拉开间隔
                cw_rows, _meta = nav_bulk.fetch(reg)
                if cw_rows:
                    r = cw_rows[-1]
                    candidates.append((r["date"], r["nav"], "中国理财网"))
            except Exception as exc:
                if "验证" in str(exc):
                    print("  中国理财网触发人机验证，跳过该产品", flush=True)
                # 其它异常静默跳过，不影响其它路径
        short = (prod.get("short") or prod.get("name", ""))[:26]
        if not candidates:
            best = before[pid]
            t1_report.append((pid, short, best, best >= t1, "-"))
            print("  %-18s %-28s 无新源命中（保持 %s）" % (pid, short, best), flush=True)
            continue
        candidates.sort(key=lambda x: x[0], reverse=True)
        date, nav, src = candidates[0]
        t1_report.append((pid, short, date, date >= t1, src))
        if is_pre_inception_placeholder(prod, date, nav):
            print("  %-18s %-28s 跳过：%s 的 nav=1.0 是募集期占位（成立日 %s）" %
                  (pid, short, date, prod.get("inception") or "-"), flush=True)
            continue
        # 首点打底覆盖：源端披露成立日真实首点（含 1.0001 这类非整数）时替换打底 1.0。
        # 必须早于 date<=before 判断——打底后 before 已等于成立日，同日真实点会被误判为"不更新"。
        if str(prod.get("seedBase") or "") == str(date):
            if not a.dry_run and override_seed_base(prod, date, nav, src):
                changed += 1
                if pid in data_pids:
                    changed_data = True
                else:
                    changed_lib = True
            continue
        if date <= before[pid]:
            print("  %-18s %-28s 最优源 %s=%s 不比现有新（%s）" %
                  (pid, short, src, date, before[pid]), flush=True)
            continue
        if not a.dry_run:
            if not apply_point(prod, date, nav):
                print("  %-18s 序列异常，跳过" % pid, flush=True)
                continue
        changed += 1
        if pid in data_pids:
            changed_data = True
        else:
            changed_lib = True
        print("  %-18s %-28s %s -> %s  nav=%s  [%s]" %
              (pid, short, before[pid] or "-", date, nav, src), flush=True)

    print("  [E294 计时] 持仓循环 %d 只 %.1fs" % (len(holds), time.time() - _t_phase), flush=True)
    # ---- 全库扩展（--all）：用同一份 NLC165 索引补非持仓产品的滞后净值 ----
    # 防护比持仓更严：只接受精确名称/ECD 命中（不用 contains 兜底，防"7号"错配"27号"），
    # 只接受真实且同量级的净值（NLC165 对现金类给 nav=1.0 占位，直接写入会污染 per10k）。
    all_changed = 0
    if a.all:
        print("\n=== 全库扩展扫描（--all）：非持仓产品 NLC165 精确匹配 ===", flush=True)
        _t_phase = time.time()
        hold_pids = set(pid for pid, _, _ in holds)
        # 交银官网兜底：NLC165 未收录/持平的产品（如灵动慧利132/133号）官网已披露更新
        bocom_idx = pull_bocom_index(BOCOM_FUNDCODES.values())
        if bocom_idx:
            print("  交银官网兜底可用 %d 只" % len(bocom_idx), flush=True)
        for x in lib_items:
            pid = x.get("id")
            if not pid or pid in hold_pids or pid in data_pids:
                continue  # 持仓已在上面处理；data.js 产品由 sync_nav_data 回填
            reg = str(x.get("regCode") or "")
            cur = x.get("latestDate") or ""
            curnav = x.get("latestNav")
            # ---- E202 现金类专用路径：单位净值恒1.0，走 NLC164 + NLC165，不走通用占位跳过 ----
            # 现金类单位净值是真实值（非占位），通用路径见 nav=1.0 会跳过，故必须单独处理。
            if reg in cash_nav:
                cfg = cash_nav[reg]
                pk = NLC_PER10K_BY_ECD.get(cfg["ecd"])  # (date, 每万份收益) NLC165 兜底
                # E298：中银现金产品真实万收走中银官网 eachTenThousandProfit（NLC165
                # 展示列表不含中银现金产品）。进程内缓存，5 只共享索引、份额各取一次。
                boc_pk = {}
                if cfg.get("boc_share"):
                    _bk = (cfg["boc_share"],)
                    if _bk not in _boc_pk_cache:
                        try:
                            import nav_boc
                            _boc_pk_cache[_bk] = nav_boc.fetch_per10k(cfg["boc_share"])
                        except Exception:
                            _boc_pk_cache[_bk] = {}
                    boc_pk = _boc_pk_cache[_bk]
                pts = refresh_cash_nav(x, cfg, pk, boc_pk=boc_pk)
                if pts:
                    for d, nav, perval in pts:
                        if not a.dry_run:
                            apply_cash_point(x, d, nav, perval)
                    if not a.dry_run:
                        x["source"] = ("现金管理类（E299：中银官网每万份收益 + "
                                       "建行NLC164披露净值日照实推进；无万收标待披露）")
                    all_changed += 1
                    changed_lib = True
                    print("  %-18s %-22s %s -> %s  nav=1.0  万收=%s  [现金类NLC164单位净值]" %
                          (pid, (x.get("short") or "")[:22], cur or "-", pts[-1][0],
                           pts[-1][2] if pts[-1][2] is not None else "待披露"), flush=True)
                else:
                    print("  %-18s %-22s 现金类源端最新 %s，库内 %s，无新单位净值日" %
                          (pid, (x.get("short") or "")[:22],
                           pk[0] if pk else "-", cur or "-"), flush=True)
                continue
            hit = None
            src = ""
            # 精确 ECD 优先：注册表（唯一源）> 别名表 > ccb_map
            ecd = ecd_reg.get(reg) or (alias.get(reg) or {}).get("ecd") or cmap.get(reg)
            if ecd and ecd in nlc_by_ecd:
                hit = nlc_by_ecd[ecd]
                src = "建行官网ECD"
            # 精确名称（不 contains）
            if hit is None:
                key = name_key(x.get("name") or x.get("short") or "")
                if key and key in nlc_by_name:
                    hit = nlc_by_name[key]
                    src = "建行官网"
            # 安全前缀兜底：建行代销对部分产品加冠名前缀（如"南极星"+产品名），
            # 精确匹配会漏掉。用"前缀+简称/全名"的完整 key 命中，不做裸 contains，
            # 避免"7号"错配"27号"。命中后仍须通过下方净值量级 + 万份收益校验。
            if hit is None:
                sk = name_key(x.get("short") or "")
                nk = name_key(x.get("name") or "")
                cands = []
                for _pfx in NLC_SAFE_PREFIXES:
                    pk = name_key(_pfx)
                    for _base, _label in ((sk, "简称"), (nk, "全名")):
                        if _base and (pk + _base) in nlc_by_name:
                            cands.append((nlc_by_name[pk + _base], _pfx, _label))
                if cands:
                    _best = max(cands, key=lambda c: c[0][0])
                    hit = _best[0]
                    src = "建行官网前缀(%s/%s)" % (_best[1], _best[2])
            # 身份核兜底：机构名后缀(贝莱德建信理财)/份额字母(光大 D/I)/渠道专享
            # 等写法差异，精确名和固定前缀都覆盖不到时用身份核精确等值匹配。
            # pick_identity 已内置"隐含万份收益±5 + 同日多候选净值差>0.5%放弃"防串校验。
            if hit is None:
                ident = pick_identity(nlc_identity, x.get("name"), cur, curnav)
                if ident:
                    hit = (ident[0], ident[1])
                    src = "建行官网身份核"
            # E193 宽松身份核：持有期写法差异（"最短持有期177号" vs "最短持有30天177A"）
            # 是新品漏抓的高频根因。仅在前面所有精确路径都没命中时才走，并且必须过
            # pick_loose_identity 的万份收益 ±5 校验，防近似名串到别的份额/编号。
            if hit is None:
                loose = pick_loose_identity(nlc_loose, x.get("name"), cur, curnav)
                if loose:
                    hit = (loose[0], loose[1])
                    src = "建行官网宽松身份核"
            # 交银官网单点兜底：按登记编码(reg)精确锁定 fundcode，官网已披露更新时采用。
            # BOCOM_FUNDCODES 键统一用 Z7 登记编码（与 cmap/alias 同源），不用 LZ7 的 pid。
            # 必须过隐含万份收益 ±5 校验，防 fundcode 映射错配串份额。
            if hit is None and reg in BOCOM_FUNDCODES:
                bp = bocom_idx.get(BOCOM_FUNDCODES[reg])
                # E250/E345：交银12号专享份额(5811226579)官方销售代码即ECD（截图证实），
                # 净值型不再按万收阈值拦截，现金类在册仍走 ±5；登记编码精确锁销售代码防串。
                if bp:
                    jump_ok, _ = implied_jump_ok(x, curnav, bp[1])
                    if jump_ok:
                        hit = bp
                        src = "交银理财官网"
            # 中邮官网兜底（全库）：NLC165 未命中时按登记编码精确取中邮官网最新点。
            # 与持仓循环同源（psbc 由 --psbc-pages 抓取）；下方净值量级/占位校验照常生效。
            if hit is None and reg in psbc:
                hit = psbc[reg]
                src = "中邮理财官网"
            # E211：NLC165 展示列表缺失（但唯一源 ECD 在册）时，用 NLC164 单产品
            # 接口兜底。177号/286号等不在 NLC165 列表，但 NLC164 能取到完整序列；
            # 此前只把它用于现金类，导致这类产品被误判「源端取不到」。
            # E297（2026-12-21）：不只在 hit is None 时兜底——NLC165 命中但未达 T-1
            # （含 hit[0] <= cur 停在旧点）时也要用 NLC164 回查并取较新点；NLC165 展示
            # 列表常滞后于 NLC164（建行 APP 同源），否则 hit[0] <= cur 会直接跳过新点。
            if ecd and cur < (t1 or "9999") and (hit is None or hit[0] <= cur):
                fb, fsrc = nlc164_prefetched.get((str(reg), str(ecd))) or nlc164_fallback(
                    x, reg, ecd_bindings, ecd=ecd)
                if fb and (hit is None or fb[0] > hit[0]):
                    hit = fb
                    src = fsrc
            # 首点打底覆盖（全库）：源端披露成立日真实首点时替换打底 1.0。
            # 必须早于 hit[0]<=cur——打底后 cur 已等于成立日，同日真实点会被误判"不更新"。
            if hit and str(x.get("seedBase") or "") == str(hit[0]):
                if not a.dry_run and override_seed_base(x, hit[0], hit[1], src):
                    all_changed += 1
                    changed_lib = True
                continue
            if not hit or hit[0] <= cur:
                continue
            # 真实净值校验：NLC165 对现金管理类给 1.0 占位（库内是 1.00x 折算净值），
            # 直接写入会把 per10k 算成大负数 -> 跳过 nav=1.0 且与库内不同量级的项
            nnav = hit[1]
            if nnav is None or nnav <= 0:
                continue
            # 募集期的 1.0 是占位；成立日当日及之后的 1.0 才是真实初始净值。
            if is_pre_inception_placeholder(x, hit[0], nnav):
                print("  %-18s %-22s 跳过：%s 的 nav=1.0 是募集期占位（成立日 %s）" %
                      (pid, (x.get("short") or "")[:22], hit[0],
                       x.get("inception") or "-"), flush=True)
                continue
            if nnav == 1.0 and curnav and abs(curnav - 1.0) > 1e-6:
                print("  %-18s %-22s 跳过：现金类 nav=1.0 占位" %
                      (pid, (x.get("short") or "")[:22]), flush=True)
                continue
            if curnav and (nnav < curnav * 0.95 or nnav > curnav * 1.05):
                print("  %-18s %-22s 跳过：净值量级异常 %s vs %s" %
                      (pid, (x.get("short") or "")[:22], nnav, curnav), flush=True)
                continue
            # 前缀兜底命中额外校验：隐含万份收益 (新nav-旧nav)*10000 须在 ±5 内。
            # 正常日收益远小于此；若错配到别的份额/产品线，这里会拦截（宁可滞后不串份额）。
            if "前缀" in src and curnav:
                implied = (nnav - curnav) * 10000
                if implied < -5 or implied > 5:
                    print("  %-18s %-22s 跳过：前缀匹配万份收益异常 %.2f（疑似错配）" %
                          (pid, (x.get("short") or "")[:22], implied), flush=True)
                    continue
            if not a.dry_run:
                if not apply_point(x, hit[0], nnav):
                    continue
            all_changed += 1
            changed_lib = True
            print("  %-18s %-22s %s -> %s  nav=%s  [%s]" %
                  (pid, (x.get("short") or "")[:22], cur or "-", hit[0], nnav, src),
                  flush=True)
        print("全库扩展：将更新 %d 只非持仓产品（[E294 计时] %.1fs）" %
              (all_changed, time.time() - _t_phase), flush=True)
        changed += all_changed
    else:
        print("\n（未启用 --all，跳过全库非持仓产品；加 --all 扩展）", flush=True)

    # T-1 覆盖汇总：让"是否取到 T-1"一目了然
    reached = [r for r in t1_report if r[3]]
    lagging = [r for r in t1_report if not r[3]]
    print("\n=== T-1(%s) 覆盖：%d/%d 已达标 ===" % (t1, len(reached), len(t1_report)), flush=True)
    for pid, short, date, ok, src in sorted(t1_report, key=lambda r: (r[3], r[2])):
        print("  [%s] %-18s %-28s %s  %s" %
              ("OK" if ok else "滞后", pid, short, date, src), flush=True)
    if lagging:
        print("  说明：滞后产品为各官方渠道均未披露 T-1，已取全网最新可得点（不伪造净值）。", flush=True)

    if a.dry_run:
        print("DRY-RUN：将更新 %d 只，未写文件" % changed, flush=True)
        return 0
    if changed:
        save(data, lib, changed_data, changed_lib)
        print("已写回：更新 %d 只持仓净值（data.js=%s library.js=%s）" %
              (changed, changed_data, changed_lib), flush=True)
    else:
        print("无持仓净值需要更新", flush=True)
    # 按 regCode 把 library 较新净值同步回填 data.js，避免双源不同步
    # （本脚本按交易 pid 写回，data.js 里同 regCode 的 p-id 可能没被直接命中）
    try:
        import sync_nav_data
        sc, sd = sync_nav_data.sync_files(write=True)
        if sc:
            print("已按登记编码回填 data.js：%d 只 %s" % (sc, sd), flush=True)
    except Exception as exc:
        print("data.js 净值同步跳过：%s" % str(exc)[:120], flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
