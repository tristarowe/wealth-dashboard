#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E203 全库 T-2 滞后自动查漏补缺（抓取后自动执行，不再靠人工发现）。

背景（2026-12-11 E191-E202）：此前每次净值停在 T-2 都是用户先发现、人工截图/反馈，
再人工排查（名称写法变体 / 单日阈值 / 现金类口径 / 市场代码）并绑定 ECD 补抓。
抓取链路缺少「抓完后自动检测滞后 -> 用源端事实定性 -> 安全自修复 -> 列精确待办」闭环。

本脚本在 nav_holdings_t1.py --all 之后运行，对全库每只 latestDate 停在工作日 T-2
及更早的产品，用同一套源端索引 + 唯一源 / 身份核逻辑逐个定性，三分类写入报告：

  AUTO_FIXED   源端有更新的真实净值点，且唯一源/ECD/精确名/身份核命中 + 量级校验通过
               -> 脚本自动补入（apply_point / 现金类 apply_cash_point），无需人工。
  SOURCE_LAG   所有官方源均无更新（典型为交银/光大/中银/贵竹系 T+2 披露节奏）
               -> 属正常披露时滞，不补、不报人工，前端显示真实披露日。

E208（2026-12-14）：原 find_source 只查建行 NLC165 + 交银/中邮单点，没有中国理财网
兜底。招银/浦银等大量非建行代销产品根本不在 NLC165 列表里，即使理财网已披露 T-1，
也被误判 SOURCE_LAG 跳过（本次 9 只持仓停在 12-10，其中招睿添利日开25/30号、丰和
41号理财网实有 12-11）。修复：常规源未命中时对有登记编码的产品补查中国理财网，
受总额度与连续人机验证保护；这条路径与 nav_rotate 互补（后者只轮换空/最旧净值，
覆盖不到"有净值但停 T-2"的持仓）。
  NEEDS_REVIEW 源端有疑似更新但无唯一源、多份额分歧、异常跳升等无法自证同产品
               -> 写精确待办（产品/库内末点/源端候选/ECD 建议），供人工按官方截图确认。

E210（2026-12-14）：用户提供官方截图时，按「登记编码+唯一ECD」双锁登记到
manual_nav_overrides.json。查漏时这类点优先应用并标记 manualVerified，作为
程序化源全失败时的最后兜底。禁止猜测净值——没有明确数值就不登记。

E211（2026-12-14）：NLC165 只是官网「净值列表」展示子集（7951行/6692 ECD），
浦银177/286号等不在其中，但 NLC164 按 ECD 能取到完整历史（177号12-11=1.000200，
与APP截图逐位一致）。find_source 在 ECD 在册但列表缺失时先走 NLC164 单产品兜底，
取不到才写 unverified diag。这才是「源端取不到」的正确解法，截图覆盖退为最后兜底。

E225（2026-12-15）：T-1 规则写进 nav_sites 官网直连脚本，但查漏补缺的 find_source
只认建行 NLC165/NLC164、交银/中邮单点和理财网，没有调用农银/信银/兴银/民生/中邮
理财子官网 adapter。12-15 后台重检三只农银停在 12-11，日志写「未发现ECD待重试」，
而农银官网当日实际已挂 12-14；早间 nav_sites 跑在官网发布前，晚间重检又不走官网，
于是 T-1 规则在这些机构上形成空档。修复：find_source 对有官网 adapter 的机构按同一
「历史重叠点精确一致」口径调用 adapter，纳入 E222 新鲜度级联；官网到 T-1 即收口，
未到则继续找下一个源，全源无 T-1 落地可得最新点。禁止只凭名称取数，禁止回退到
「取不到 ECD 就判滞后」。

安全纪律（与 NAV_RULES.md 一致）：唯一源优先；只追加比库内更新的点、不回退、不覆盖历史；
量级 ±5% / 万份收益 ±5 / 现金类 1.0 占位 / 募集期占位校验照常；不能证明是同产品的宁可
归 SOURCE_LAG/NEEDS_REVIEW 也不猜补串份额。--dry-run 只报告不写盘。

用法：
  python daily/nav_gap_autofix.py --dry-run              # 只诊断不写
  python daily/nav_gap_autofix.py --gap 0.15 --psbc-pages 60
"""
import argparse
import json
import os
import sys
import time
from datetime import date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import nav_holdings_t1 as nh  # noqa: E402  （复用底层函数/常量，模块级无网络副作用）

CN = nh.CN
REPORT_JSON = os.path.join(HERE, "nav_gap_report.json")
# E311（2026-12-21）：41 只 T+2 基线接入自动自检——sourceLag 超出基线即写 HTML 核查报告。
BASELINE_JSON = os.path.join(HERE, "nav_source_lag_baseline.json")
BASELINE_REPORT_HTML = os.path.join(HERE, "nav_source_lag_new_report.html")


# ---------------- 工作日目标日 ----------------
def _prev_workday(d):
    d = d - timedelta(days=1)
    while d.weekday() >= 5:  # 6=周日 5=周六
        d = d - timedelta(days=1)
    return d


def target_info(now=None):
    """返回 (today, t1目标工作日, t2滞后线工作日)。滞后候选 = latestDate < t1。"""
    now = now or datetime.now(CN)
    d = now.date()
    t1 = _prev_workday(d)      # 应达成的最近工作日（T-1）
    t2 = _prev_workday(t1)     # T-2（停止在此即视为滞后候选）
    return d.isoformat(), t1.isoformat(), t2.isoformat()


def workday_gap(latest, today_s):
    """E282：最新净值日距今天的工作日数（用于前端 +N 披露节奏角标）。

    例：latest=2026-12-15、today=2026-12-17 → 12-16、12-17 两个工作日 → 2（T+2）。
    解析失败/未落后返回 0。
    """
    try:
        d0 = date.fromisoformat(str(latest)[:10])
        d1 = date.fromisoformat(str(today_s)[:10])
    except (TypeError, ValueError):
        return 0
    if d1 <= d0:
        return 0
    n = 0
    cur = d0
    while cur < d1:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            n += 1
    return n


def load_json_map(path, key="aliases"):
    if not os.path.exists(path):
        return {}
    try:
        obj = json.load(open(path, encoding="utf-8"))
        return obj.get(key, {}) if key else obj
    except Exception:
        return {}


def baseline_new_items(report, baseline=None):
    """E311：对比 41 只 T+2 基线，返回超出基线的 sourceLag 条目（跳过 cwPending 未查完的）。"""
    if baseline is None:
        try:
            baseline = json.load(open(BASELINE_JSON, encoding="utf-8"))
        except Exception:
            baseline = {}
    known = {str(it.get("regCode") or "") for it in (baseline.get("items") or [])
             if isinstance(it, dict)}
    known.discard("")
    new = []
    for item in report.get("sourceLag") or []:
        if not isinstance(item, dict) or item.get("cwPending"):
            continue
        reg = str(item.get("regCode") or "")
        if reg and reg not in known:
            new.append(item)
    return new


def write_baseline_new_report(new_items, report, path=None):
    """E311：超出基线的 sourceLag 写 HTML 核查报告，提示逐只核实原因。"""
    import html as _h
    path = path or BASELINE_REPORT_HTML
    rows = []
    for it in new_items:
        rows.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
            _h.escape(str(it.get("id") or "")),
            _h.escape(str(it.get("short") or "")),
            _h.escape(str(it.get("regCode") or "")),
            _h.escape(str(it.get("latestDate") or "")),
            _h.escape(str(it.get("note") or "")),
        ))
    doc = ("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
           "<title>新增 T+2/滞后核查报告 %s</title>"
           "<style>body{font-family:system-ui,sans-serif;padding:24px}"
           "table{border-collapse:collapse;width:100%%}"
           "th,td{border:1px solid #ccc;padding:6px 8px;text-align:left;font-size:13px}"
           "th{background:#f3f4f6}</style></head><body>"
           "<h1>新增 T+2/滞后核查报告（E311）</h1>"
           "<p>日期：%s ｜ 目标日：%s ｜ 滞后线：%s ｜ 超出基线 %d 只</p>"
           "<p>以下产品不在 41 只 T+2 基线内，请逐只核查原因（官网披露节奏 / 渠道滞后 / 漏抓），确认后再更新基线或补抓。</p>"
           "<table><thead><tr><th>产品ID</th><th>简称</th><th>登记编码</th><th>库内最新日</th><th>结论</th></tr></thead>"
           "<tbody>%s</tbody></table></body></html>\n") % (
        _h.escape(str(report.get("today") or "")),
        _h.escape(str(report.get("today") or "")),
        _h.escape(str(report.get("target") or "")),
        _h.escape(str(report.get("lagThreshold") or "")),
        len(new_items),
        "".join(rows),
    )
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(doc)
        os.replace(tmp, path)
    except Exception as exc:
        print("  ! E311 新增滞后 HTML 报告写入失败（不阻断）：%s" % str(exc)[:120], flush=True)
    return path


# ---------------- 源端候选校验（与 --all 同口径） ----------------
def validate_hit(x, cur, curnav, date, nav, src):
    """通过返回 (True, '')；不通过返回 (False, 原因)。

    E203 比主抓取脚本 --all 更保守：autofix 是「抓取后二次补漏」，宁可把异常跳升
    送人工复核，也不让大额结转/疑似串份额通过 ECD 路径自动写入（E197 定案）。
    --all 对 ECD/精确名命中只做 ±5% 量级、不做单日万份±5（E192 为放行跨日累积）；
    这里额外保留单日万份±5 护栏——跨日累积的真实产品 --all 已补过，autofix 不重复遇
    到；真正会走到这里的异常跳升（稳富14天7号 +11.78 万份）必须拦进 NEEDS_REVIEW。
    """
    if not date or date <= cur:
        return False, "无更新点"
    if nav is None or nav <= 0:
        return False, "无效净值"
    if nh.is_pre_inception_placeholder(x, date, nav):
        return False, "募集期1.0占位"
    if nav == 1.0 and curnav and abs(curnav - 1.0) > 1e-6:
        return False, "现金类1.0占位"
    if curnav and (nav < curnav * 0.95 or nav > curnav * 1.05):
        return False, "净值量级异常%.4f vs %.4f" % (nav, curnav)
    # E250：单日隐含万份收益护栏按产品口径分流（与 nlc164_fallback 同源）。
    # 现金型/低净值产品沿用 ±5；已积累净值的净值型放宽到 ±10.5——0.05%~0.1%
    # 日波动属债券理财正常，按现金标定会系统性误杀。E197 异常结转（+11.78）
    # 仍是低净值产品，继续拦进 NEEDS_REVIEW；串份额由 ±5% 量级 + 历史重叠拦。
    if curnav:
        ok, implied = nh.implied_jump_ok(x, curnav, nav)
        if not ok:
            limit = nh.implied_jump_limit(curnav, x)
            return False, "单日万份收益异常%+.2f（超±%s，需人工核验）" % (implied, limit)
    return True, ""


def manual_override_points(x, reg, state):
    """E210：官方截图人工核实点优先于所有程序化源，返回 (points, src, evidence)。

    必须 regCode + 唯一ECD 双锁（ECD 与 ecd_registry 绑定一致），且只返回比库内
    latestDate 更新的点。它解决的是「程序化源全取不到、但建行APP有真实历史净值」
    场景（浦银177号），避免每次都报人工、更避免误判 SOURCE_LAG。
    """
    cfg = (state.get("manual") or {}).get(reg)
    if not cfg or state.get("ecd_reg", {}).get(reg) != cfg.get("ecd"):
        return [], None, ""
    cur = x.get("latestDate") or ""
    pts = [(d, nav) for d, nav in cfg.get("points", []) if d > cur]
    if not pts:
        return [], None, ""
    return pts, "建行APP截图人工核实(E210)", cfg.get("evidence", "")


# E225：有官网 adapter 的理财子公司机构前缀，与 nav_sites.SITES 保持一致。
# E250（2026-12-16）：补入 E248 已接入的浦银/交银——此前只登记进 nav_sites.SITES
# 未同步本白名单，site_source_hit 直接跳过，adapter「写了不生效」。
SITE_ORG_PREFIXES = ("农银", "信银", "兴银", "民生", "中邮", "浦银", "交银")

# E279（2026-12-17）：早间极速轮对「次日上午才披露 T-1」的机构跳过中国理财网兜底。
# 这些机构（中银/交银/中邮/光大/民生）在 08:0x 早间窗口必然还没挂出 T-1，而中国
# 理财网是 T+1 报送、T+2 展示更慢；逐级降级走到理财网只会白撞一次并触发人机验证
# 限流（12-17 早间 41 只兜底即此故）。晚轮（FAST_PUSH 非 true）与 09:00 之后的
# 外部 dispatch 仍照常查理财网，覆盖面不受影响。
EARLY_SKIP_CW_ORGS = ("中银", "交银", "中邮", "光大", "民生")


def early_skip_cw(x, state):
    """E279：早间极速轮且机构属披露滞后组时，跳过中国理财网兜底（True=跳过）。

    state 无 early_session 键（回归测试 / 非早间轮）时返回 False，行为与既有一致。
    """
    if not state.get("early_session"):
        return False
    org = str(x.get("orgShort") or "")
    return any(org.startswith(w) for w in EARLY_SKIP_CW_ORGS)


def site_source_hit(x, cur, curnav, state=None):
    """E225：从理财子官网 adapter 取最新点，返回 ((date,nav), 来源标签)。

    - state['site_fetch'] 可注入假实现供回归测试，签名 (x,cur,curnav)->((d,nav),label)；
    - 生产路径 lazy import nav_sites，按 orgShort 选 adapter，只用 pick_share 的
      「历史重叠点精确一致」结果，绝不按名称 contains 猜份额；
    - 只返回比库内更新的点；取不到返回 (None, 原因)，绝不抛异常中断整轮查漏；
    - E305：官网成功命中并返回有效日期但未超过库内（d <= cur）视为已核实源端
      无更新，返回 (None, "") 不写 diag；只有未采纳/多份额无法判定等不确定情况
      才返回原因，避免把真实 T+2 产品误推进 needsReview。
    """
    state = state or {}
    if state.get("site_fetch"):
        try:
            return state["site_fetch"](x, cur, curnav)
        except Exception as exc:
            return None, "官网源异常：%s" % str(exc)[:60]
    org = str(x.get("orgShort") or "")
    if not any(org.startswith(w) for w in SITE_ORG_PREFIXES):
        return None, ""
    try:
        import nav_sites
        site = next((s for s in nav_sites.SITES
                     if org.startswith(s[0].rstrip("理财"))), None)
        if not site:
            return None, ""
        cands, nraw = site[1](x)
        rows, src, note = nav_sites.pick_share(x, cands)
        if not rows:
            return None, "%s官网未采纳（搜索命中%d，%s）" % (site[0], nraw, note)
        r = rows[-1]
        d = str(r.get("date") or "")
        nav = r.get("nav")
        if not d or nav is None:
            return None, "%s官网最新 %s 未超过库内 %s" % (site[0], d or "-", cur or "-")
        if d <= cur:
            # E305：已命中有效最新点且未超过库内=官网确认无更新，不写 diag
            return None, ""
        return (d, float(nav)), "%s官网(%s｜%s)" % (site[0], src or "直连", note)
    except Exception as exc:
        return None, "官网源异常：%s" % str(exc)[:60]


def find_source(x, cur, curnav, reg, state):
    """按数据源新鲜度排序逐级抓取；返回 (hit, src, diag)。

    hit=(date,nav)；src=来源标识；diag=诊断信息（供 NEEDS_REVIEW 展示）。

    E222（2026-12-15）「抓不到 T-1 就换下一个源，直到抓到」：
      state 带 target=T-1 且 collect_best=True 时，不再是「首个源命中即返回」，
      而是每个源命中后：若日期已 >= target 立即返回（最快源已到 T-1）；否则把
      候选记入 best，继续尝试下一个源；所有源遍历完取日期最大的候选落地。
      这修复了「第一个源只到 12-13 就返回、没继续找理财网 12-14」的漏抓。
      回归测试的 state 无 collect_best 键 → 保持原「首个命中即返回」行为不变。
    """
    diag = []
    target = state.get("target") or ""
    collect_best = bool(state.get("collect_best"))
    best = [None, None, ""]  # [hit, src, src_label]，仅 collect_best 模式使用

    def accept(hit, src):
        """命中候选后决定是否立即返回。返回 (hit,src) 表示收口，否则 None。

        collect_best 模式：到 T-1 立即返回；否则记住最佳候选、继续找更好的源。
        非 collect_best（回归/旧行为）：首个命中即返回。
        """
        if not collect_best:
            return (hit, src)
        if target and hit[0] >= target:
            return (hit, src)  # 已到 T-1，最快源命中即收口
        # 未到 T-1：记住更优候选，继续尝试后续数据源
        if not best[0] or hit[0] > best[0][0]:
            best[0], best[1] = hit, src
        return None

    ecd_reg, alias, cmap = state["ecd_reg"], state["alias"], state["cmap"]
    by_name, by_ecd = state["by_name"], state["by_ecd"]
    ident_idx, loose_idx = state["ident_idx"], state["loose_idx"]
    bocom, psbc = state["bocom"], state["psbc"]

    ecd = ecd_reg.get(reg) or (alias.get(reg) or {}).get("ecd") or cmap.get(reg)

    def consider(hit, src):
        if not hit or hit[0] <= cur:
            return None
        ok, why = validate_hit(x, cur, curnav, hit[0], hit[1], src)
        if ok:
            return (hit, src)
        diag.append({"src": src, "date": hit[0], "nav": hit[1], "reject": why})
        return None

    # 1) ECD 唯一源（最高可信）
    if ecd and ecd in by_ecd:
        r = consider(by_ecd[ecd], "建行官网ECD(%s)" % ecd)
        if r:
            got = accept(r[0], r[1])
            if got:
                return got[0], got[1], diag
    # E209（2026-12-14）：ECD 已绑唯一源，却在 NLC165 主源里整条找不到——
    # 这是「产品不在官网展示列表」的强信号，绝不能静默跳过、更不能据此断定
    # 「源端无更新」。写入 diag 让它进 NEEDS_REVIEW，而不是误判 SOURCE_LAG。
    ecd_absent_in_main = bool(ecd and by_ecd and ecd not in by_ecd)
    # E297（2026-12-21）：NLC165 展示列表里已有该 ECD、但净值日停在旧点
    # （by_ecd[ecd][0] <= cur）时也不能就此收口——NLC165 列表更新常滞后于
    # NLC164 单产品接口（建行 APP 同源）。12-21 早轮浦银 24 只即因此被误判
    # needsReview：08:00 NLC165 停在 12-17，NLC164 随后已到 12-18。
    ecd_stale_in_main = bool(ecd and by_ecd and ecd in by_ecd and by_ecd[ecd][0] <= cur)
    # E306（2026-12-21）：NLC165 全量列表是展示子集，但同一接口支持
    # &IvsmPd_ECD=<ecd> 精确查询。6 只 needsReview 实测均不在列表、按 ECD
    # 却能查到 12-17 同点（招银1376/建信2821/光大2623/光大2197/交银1471/1549）。
    # ECD 不在主列表时先按 ECD 精确核实：有更新点即补；确认最新=库内则归
    # SOURCE_LAG，不再一律当「疑似下架」报人工。私行 ECD 仍按 E292 跳过。
    # E308（2026-12-21）：stale（列表里有但停在旧点）也先走 NLC165 按 ECD 精确查，
    # 与 absent 统一成一条通道：精确查有更新点即采纳；<=cur 再继续 NLC164 回查。
    # 只改本函数，不动主抓取；精确查失败时行为与原来一致。
    ecd_absent_verified = False
    if (ecd_absent_in_main or ecd_stale_in_main) and not nh.is_private_share_ecd(ecd):
        q = nh.query_nlc165_by_ecd(ecd)
        if q:
            r = consider(q, "建行官网ECD精确查询(%s)" % ecd)
            if r:
                got = accept(r[0], r[1])
                if got:
                    return got[0], got[1], diag
            elif q[0] <= cur and ecd_absent_in_main:
                ecd_absent_verified = True
    # E211（2026-12-14）：NLC165 只是展示子集，NLC164 才是按 ECD 取单产品历史
    # 净值的完整通道。ECD 在册但列表缺失/停在旧点时，先走 NLC164 兜底真正取数；
    # 取不到才写 unverified diag 报人工。177号 12-11=1.000200 即由此通道取得。
    if ecd_absent_in_main or ecd_stale_in_main:
        # E343：优先取并发预取缓存（key=reg），未命中再直调——口径与直调完全一致。
        _pf = (state.get("nlc164_prefetch") or {}).get(reg)
        if _pf is not None:
            fb, fsrc = _pf
        else:
            # E219（2026-12-15）：必须把已按 ecd_registry>reg_alias>ccb_map 算出的有效
            # ecd 传入兜底，否则只读 bindings 会把 ccb_map 命中的产品误报「无唯一源ECD」。
            fb, fsrc = nh.nlc164_fallback(x, reg, state.get("bindings"), ecd=ecd)
        if fb:
            # E229：nlc164_fallback 返回 ((date,nav), src)，解包后 fb=(date,nav)。
            # 必须整体传 fb，不能传 fb[0]（那只是日期字符串，导致 main 解包崩溃）。
            got = accept(fb, fsrc)
            if got:
                return got[0], got[1], diag
        if ecd_absent_in_main:
            if not ecd_absent_verified:
                diag.append({"src": "建行NLC164单价", "date": "", "nav": None,
                             "reject": "NLC164兜底未取到更新点：%s" % fsrc})
            elif not fb and not str(fsrc).startswith((
                    "NLC164无更新", "NLC164无记录", "无唯一源ECD", "募集期1.0占位")):
                # E306：ECD 精确查询已确认产品存在，但 NLC164 取到更新点被校验拒绝，
                # 保留 diag 进 NEEDS_REVIEW，不能当「源端无更新」。
                diag.append({"src": "建行NLC164单价", "date": "", "nav": None,
                             "reject": "NLC164兜底取到更新点但未采纳：%s" % fsrc})
        elif not fb and not str(fsrc).startswith((
                "NLC164无更新", "NLC164无记录", "无唯一源ECD", "募集期1.0占位")):
            # E297：stale-present 时 NLC164 取到更新点但被校验拒绝（量级/万份异常等），
            # 必须保留 diag 进 NEEDS_REVIEW，不能被末尾「已核实无更新」抑制成 sourceLag。
            diag.append({"src": "建行NLC164单价", "date": "", "nav": None,
                         "reject": "NLC164兜底取到更新点但未采纳：%s" % fsrc})
    # 1.5) E225 理财子官网 adapter：农银/信银/兴银/民生/中邮有直连通道时必须查。
    # 12-15 事故：农银 3 只停在 12-11，官网已挂 12-14，但 find_source 只走
    # ECD 发现失败 -> 判待重试，官网通道留空。纳入同一新鲜度级联后，到 T-1 即收口，
    # 未到 T-1 记 best 继续找；不因「没 ECD」漏掉官网已披露的净值。
    site_hit, site_note = site_source_hit(x, cur, curnav, state)
    if site_hit:
        r = consider(site_hit, site_note)
        if r:
            got = accept(r[0], r[1])
            if got:
                return got[0], got[1], diag
    elif site_note:
        diag.append({"src": "理财子官网", "date": "", "nav": None,
                     "reject": site_note})
    # 2) 精确名称
    key = nh.name_key(x.get("name") or x.get("short") or "")
    if key and key in by_name:
        r = consider(by_name[key], "建行官网精确名")
        if r:
            got = accept(r[0], r[1])
            if got:
                return got[0], got[1], diag
    # 3) 安全前缀
    sk = nh.name_key(x.get("short") or "")
    nk = nh.name_key(x.get("name") or "")
    pfx_cands = []
    for pfx in nh.NLC_SAFE_PREFIXES:
        pk = nh.name_key(pfx)
        for base, label in ((sk, "简称"), (nk, "全名")):
            if base and (pk + base) in by_name:
                pfx_cands.append((by_name[pk + base], "建行官网前缀(%s/%s)" % (pfx, label)))
    if pfx_cands:
        pfx_best = max(pfx_cands, key=lambda c: c[0][0])
        r = consider(pfx_best[0], pfx_best[1])
        if r:
            got = accept(r[0], r[1])
            if got:
                return got[0], got[1], diag
    # 4) 严格身份核 / 5) 宽松身份核（内部已含单日±5防串）
    for label, fn, idx in (("身份核", nh.pick_identity, ident_idx),
                           ("宽松身份核", nh.pick_loose_identity, loose_idx)):
        ident = fn(idx, x.get("name"), cur, curnav)
        if ident:
            r = consider((ident[0], ident[1]), "建行官网%s" % label)
            if r:
                got = accept(r[0], r[1])
                if got:
                    return got[0], got[1], diag
    # 6) 交银官网单点 / 7) 中邮官网（按登记编码精确）
    if reg in nh.BOCOM_FUNDCODES:
        bp = bocom.get(nh.BOCOM_FUNDCODES[reg])
        if bp:
            r = consider(bp, "交银理财官网")
            if r:
                got = accept(r[0], r[1])
                if got:
                    return got[0], got[1], diag
    if reg in psbc:
        r = consider(psbc[reg], "中邮理财官网")
        if r:
            got = accept(r[0], r[1])
            if got:
                return got[0], got[1], diag

    # 8) E208：中国理财网兜底（按登记编码精确查询）。
    #    招银/浦银/光大等非建行代销产品不在 NLC165 列表里，常规源全部落空时
    #    必须查理财网，否则会把「理财网已披露 T-1」误判成 SOURCE_LAG。
    #    受 state 的额度/连续验证失败计数保护（见 main 的 --cw-max）。
    if (reg and state.get("cw_budget", 0) > 0 and not state.get("cw_stop")
            and not early_skip_cw(x, state)):
        try:
            cw = state.get("cw_fetch")
            if cw is None:
                import nav_bulk as _nb
                cw = _nb.fetch
                state["cw_fetch"] = cw
            if state.get("cw_calls"):
                time.sleep(state.get("cw_gap", 3.0))
            state["cw_calls"] = state.get("cw_calls", 0) + 1
            state["cw_budget"] -= 1
            rows, _meta = cw(reg)
            if rows:
                r = rows[-1]
                cgot = consider((r["date"], r["nav"]), "中国理财网")
                if cgot:
                    got = accept(cgot[0], cgot[1])
                    if got:
                        return got[0], got[1], diag
        except Exception as exc:
            msg = str(exc)
            if "验证" in msg:
                state["cw_blocked"] = state.get("cw_blocked", 0) + 1
                if state["cw_blocked"] >= 2:
                    state["cw_stop"] = True
            # E208：理财网查询失败（限频/人机验证/网络）不能当「源端没更新」据此断定无更新，
            # 但也不必报人工——限频是暂时的，下一轮查漏会重试。打 state 标记，
            # 让该产品在报告 sourceLag 条目里带 cwPending=true，可追溯、不误报 WARN。
            state["cw_pending"] = state.get("cw_pending", 0) + 1
            state.setdefault("cw_pending_regs", set()).add(reg)
    elif reg and state.get("cw_stop"):
        # E216（勿回退）：理财网已因连续人机验证全局停查。后续产品根本没查理财网，
        # 绝不能判 SOURCE_LAG「源端无更新」——这是「取不到事实≠源端滞后」的残余漏洞
        # （12-15 添利30号源端有 12-14 却被判 sourceLag 即此）。标记 pending 待下轮重试。
        state.setdefault("cw_pending_regs", set()).add(reg)

    # E209：区分「源端确实没更新」与「本轮没拿到任何源端事实」。
    # 后者包括：① 绑了唯一ECD但主源无此条（产品下架/编码变更）；② 理财网限频未查成。
    # 这两种都不足以断定「源端最新=库内」，必须进 NEEDS_REVIEW 提示人工核对官方
    # 历史净值（建行APP），绝不能当 SOURCE_LAG 正常不补——这正是浦银177号被误判的根因。
    if ecd_absent_in_main and not ecd_absent_verified:
        diag.append({"src": "建行官网ECD(%s)" % ecd, "date": "", "nav": None,
                     "reject": "唯一ECD已绑定但NLC165主源无此产品（疑似下架/编码变更），"
                               "本轮无法核实源端，勿当源端无更新；请核对建行APP历史净值"})
    pending = reg in state.get("cw_pending_regs", set())
    if pending:
        diag.append({"src": "中国理财网", "date": "", "nav": None,
                     "reject": "理财网本轮查询未完成（限频/验证），待下轮重试，勿据此断言源端无更新"})

    # E222：collect_best 模式下所有源都未到 T-1，落地能抓到的最新候选
    # （「全网没抓到 T-1 就按能抓到的最新落地」，不伪造、不空手而归）。
    if best[0]:
        return best[0], best[1], diag

    # E297（2026-12-21）：主源 NLC165 有该 ECD 且停在旧日期，NLC164 也已回查无更新
    # （且无 NLC164/ECD 校验拦截）→ 建行通道最新点=库内，属已核实源端未更新
    # （SOURCE_LAG），不因官网 adapter「搜索未命中/多份额无法判定」等不确定备注
    # 误判成 NEEDS_REVIEW。
    if ecd_stale_in_main and not any(
            ("NLC164" in str(d.get("src")) or "建行官网ECD" in str(d.get("src")))
            for d in diag):
        return None, None, []

    # E306（2026-12-21）：ECD 不在主列表，但 NLC165 按 ECD 精确查询确认产品存在
    # 且最新点=库内（<=cur），NLC164 回查也无更新（无校验拦截）→ 已核实源端未更新，
    # 归 SOURCE_LAG；官网 adapter 的「未命中/多份额」不确定备注不再压成 needsReview。
    if ecd_absent_verified and not any(
            ("NLC164" in str(d.get("src")) or "建行官网ECD" in str(d.get("src")))
            for d in diag):
        return None, None, []

    # 无可采纳候选：判断是「源端也没更新」还是「有疑似更新但被拦截」
    if diag:
        return None, None, diag
    return None, None, []


def main():
    ap = argparse.ArgumentParser(description="E203 全库 T-2 滞后自动查漏补缺")
    ap.add_argument("--dry-run", action="store_true", help="只诊断不写盘")
    ap.add_argument("--gap", type=float, default=0.15, help="NLC165 分页间隔秒")
    ap.add_argument("--psbc-pages", type=int, default=0, help="中邮官网抓取页数（0=跳过）")
    ap.add_argument("--bocom", action="store_true", help="启用交银官网单点兜底")
    ap.add_argument("--cw-max", type=int, default=0,
                    help="E284：中国理财网兜底默认关闭（默认0；>0 才补查，仅手动应急）")
    ap.add_argument("--cw-gap", type=float, default=5.0,
                    help="E208 理财网两次查询间隔秒（默认5，避免触发人机验证）")
    ap.add_argument("--no-discover-ecd", action="store_true",
                    help="E212 关闭 NLC164 编码段反查发现唯一ECD（默认开启）")
    ap.add_argument("--discover-products", type=int, default=3,
                    help="E212 每轮最多为几只未绑定产品发现ECD（默认3，0=不限；已扫编码段会缓存）")
    a = ap.parse_args()

    today, t1, t2 = target_info()
    print("E203 T-2 自动查漏补缺：今天 %s，目标 T-1=%s，滞后线 T-2=%s" %
          (today, t1, t2), flush=True)
    if a.cw_max <= 0:
        print("E284：中国理财网兜底默认关闭（--cw-max >0 可手动开启应急）", flush=True)

    data, _ = nh.load_js_var(nh.DATA_JS, "REPORT_DATA")
    lib, _ = nh.load_js_var(nh.LIB_JS, "PRODUCT_LIBRARY")
    lib_items = lib.get("items", [])
    data_byid = {x["id"]: x for x in data.get("products", [])}

    ecd_reg = nh.load_ecd_registry()
    state = {
        "ecd_reg": ecd_reg,
        # E211：NLC164 兜底需要的 mkt/sale 显式配置（其余按机构推断）
        "bindings": nh.load_ecd_bindings(),
        # E210：人工核实覆盖表按同一份唯一源注册表消毒，双锁不一致的点整条丢弃
        "manual": nh.load_manual_nav_overrides(ecd_reg),
        "alias": load_json_map(nh.REG_ALIAS),
        "cmap": load_json_map(nh.CCB_MAP, key=None),
        "cash_nav": nh.load_cash_nav_registry(),
        "excluded": nh.load_ecd_excluded(),
        "bocom": {}, "psbc": {},
        # E208：中国理财网兜底（常规源未命中才用，限频+连续验证失败保护）
        "cw_budget": a.cw_max, "cw_gap": a.cw_gap, "cw_calls": 0,
        "cw_blocked": 0, "cw_stop": False, "cw_fetch": None,
        # E222：按数据源新鲜度逐级抓取——到 T-1 立即收口，未到则继续找下一个源，
        # 全源遍历完取能抓到的最新候选落地。回归测试的 state 无这两键，行为不变。
        "target": t1, "collect_best": True,
        # E279（2026-12-17）：早间极速轮（FAST_PUSH=true，08:00-08:59 窗口）标记。
        # 对披露滞后机构跳过中国理财网兜底，避免白撞触发人机验证限流。
        # 回归测试的 state 无此键 -> .get() 取 None（falsy），行为不变。
        "early_session": (os.environ.get("FAST_PUSH") or "").strip().lower() == "true",
    }
    print("唯一源注册表 %d 条 / 现金类专用 %d 条 / 排除 %d 条" %
          (len(state["ecd_reg"]), len(state["cash_nav"]), len(state["excluded"])), flush=True)

    # E212（2026-12-14）：NLC165 是展示子集，未绑定 ECD 的产品不能因「列表没有」
    # 被判源端滞后。先用 NLC164 编码段反查发现唯一 ECD（已扫前缀缓存，不会天天重扫），
    # 再重新加载注册表进入后续匹配/兜底。
    if not a.no_discover_ecd:
        try:
            import ecd_discover
            # E227：每轮只做有界发现。GDEW 段曾单只扫 855s 拖死整轮，必须限时候选数。
            got = ecd_discover.discover(limit_products=a.discover_products,
                                        workers=16, dry_run=bool(a.dry_run),
                                        start="2026-09-01", budget_seconds=45,
                                        max_candidates=120)
            if got:
                ecd_reg = nh.load_ecd_registry()
                state["ecd_reg"] = ecd_reg
                state["bindings"] = nh.load_ecd_bindings()
                print("E212 新增唯一源绑定 %d 条，已并入本轮查漏" % len(got), flush=True)
        except Exception as e:
            print("  E212 ECD 自动发现不可用：%s（继续用现有注册表，不中断查漏）" % e, flush=True)
    # E220（2026-12-15）：中银官网份额代码 → 建行 ECD → NLC164 快路径发现。
    # 中银产品整条不在 NLC165 展示列表、官网又只到 T-2 时，建行 APP（NLC164）
    # 常已披露 T-1；用官网份额构造 ECD + 严格重叠核发现唯一源，补 E212 暴力枚举盲区。
    if not a.no_discover_ecd:
        try:
            import boc_ecd
            bidx = boc_ecd.get_index()
            blib, _ = nh.load_js_var(nh.LIB_JS, "PRODUCT_LIBRARY")
            got_boc = 0
            for bx in (blib.get("items") or []):
                if "中银" not in str(bx.get("orgShort") or bx.get("org") or ""):
                    continue
                breg = str(bx.get("regCode") or "")
                if breg in ecd_reg or breg in state.get("alias", {}) or breg in state.get("cmap", {}):
                    continue
                # 只发现落后于库内最新基准的产品（T-1 已到位的无需重复请求）
                if (bx.get("latestDate") or "") >= (t1 or ""):
                    continue
                bhit = boc_ecd.discover_for_product(bx, idx=bidx)
                if bhit and not a.dry_run and boc_ecd.save_binding(breg, bx, bhit):
                    got_boc += 1
            if got_boc:
                ecd_reg = nh.load_ecd_registry()
                state["ecd_reg"] = ecd_reg
                state["bindings"] = nh.load_ecd_bindings()
                print("E220 中银官网→建行ECD 新增 %d 条，已并入本轮查漏" % got_boc, flush=True)
        except Exception as e:
            print("  E220 中银ECD发现不可用：%s（继续用现有注册表，不中断查漏）" % e, flush=True)

    # E222（2026-12-15）：中国理财网份额码 → 建行 ECD → NLC164 唯一源发现。
    # 招银/浦银/光大等产品整条不在 NLC165 展示列表、注册表无 ECD、理财网限频时，
    # 用理财网产品主档的份额代码构造 ECD（ZY+share）+ 严格重叠核发现唯一源，
    # 走不限频的 NLC164 取 T-1，根治「待下轮重试从未执行」导致的天天漏抓。
    # 受 --no-discover-ecd 控制；--discover-products 限制本轮发现数量（理财网限频）。
    if not a.no_discover_ecd and a.discover_products != 0:
        try:
            import cw_ecd
            clib, _ = nh.load_js_var(nh.LIB_JS, "PRODUCT_LIBRARY")
            got_cw = 0
            for cx in (clib.get("items") or []):
                if got_cw >= a.discover_products:
                    break
                creg = str(cx.get("regCode") or "")
                if creg in ecd_reg or creg in state.get("alias", {}) or creg in state.get("cmap", {}):
                    continue
                if not cw_ecd.mkt_for(cx):
                    continue
                if (cx.get("latestDate") or "") >= (t1 or ""):
                    continue
                chit = cw_ecd.discover_for_product(cx)
                if chit and not a.dry_run and cw_ecd.save_binding(creg, cx, chit):
                    got_cw += 1
            if got_cw:
                ecd_reg = nh.load_ecd_registry()
                state["ecd_reg"] = ecd_reg
                state["bindings"] = nh.load_ecd_bindings()
                print("E222 理财网份额→建行ECD 新增 %d 条，已并入本轮查漏" % got_cw, flush=True)
        except Exception as e:
            print("  E222 理财网ECD发现不可用：%s（继续用现有注册表，不中断查漏）" % e, flush=True)

    print("抓取建行官网 NLC165 全量索引...", flush=True)
    state["by_name"], state["by_ecd"] = nh.pull_nlc165(a.gap)
    # E207：主源不健康时不能拿残缺索引做查漏，否则会把「全库滞后」误判为源端真滞后。
    # 写一份带 sourceUnhealthy 标记的短报告，让排查门禁能看到真实原因，然后非零退出。
    if not nh.NLC165_HEALTH.get("healthy"):
        emergency = {
            "generatedAt": datetime.now(CN).strftime("%Y-%m-%d %H:%M"),
            "today": today, "target": t1, "lagThreshold": t2,
            "sourceUnhealthy": True,
            "sourceReason": nh.NLC165_HEALTH.get("reason", "未知原因"),
            "attempts": nh.NLC165_HEALTH.get("attempts", []),
            "autoFixed": [], "sourceLag": [], "needsReview": [], "manualVerified": [],
            "summary": {"lagCandidates": 0, "autoFixed": 0, "sourceLag": 0,
                        "needsReview": 0, "manualVerified": 0, "sourceUnhealthy": True,
                        "dryRun": bool(a.dry_run)},
        }
        with open(REPORT_JSON, "w", encoding="utf-8") as f:
            json.dump(emergency, f, ensure_ascii=False, indent=2)
        print("::error::E207 NLC165 主源不健康，跳过自动查漏：%s" %
              emergency["sourceReason"], flush=True)
        return 2
    state["ident_idx"] = nh.build_identity_index(state["by_name"])
    state["loose_idx"] = nh.build_loose_identity_index(state["by_name"])
    if a.bocom:
        try:
            state["bocom"] = nh.pull_bocom_index(nh.BOCOM_FUNDCODES.values())
        except Exception as e:
            print("  交银官网兜底不可用：%s" % e, flush=True)
    if a.psbc_pages:
        try:
            state["psbc"] = nh.pull_psbc(a.gap, a.psbc_pages)
        except Exception as e:
            print("  中邮官网兜底不可用：%s" % e, flush=True)

    report = {
        "generatedAt": datetime.now(CN).strftime("%Y-%m-%d %H:%M"),
        "today": today, "target": t1, "lagThreshold": t2,
        "autoFixed": [], "sourceLag": [], "needsReview": [], "manualVerified": [],
    }
    changed_lib = False
    changed_data = False
    lag_cnt = 0

    # E343（2026-12-23）：滞后候选先并发预取 NLC164 兜底（复用 E294 机制）。
    # 根因：E203 对每个滞后候选在 find_source 里串行调 nlc164_fallback（单次
    # HTTP 最长 30s + 会话重试），凌晨/晚轮源端未披露时候选多（实测 43 只），
    # 累计超过步骤 timeout 360s → 进程被 SIGTERM 杀死 → NAV_GAP_AUTOFIX_FAILED=1
    # （12-21 22:14 / 12-23 00:48 / 04:25 三次）。预取不改变任何校验口径：
    # 调的就是同一个 nlc164_fallback，find_source 命中缓存直取、无缓存再直调。
    _pf_jobs = []
    for _x in lib_items:
        _reg = str(_x.get("regCode") or "")
        _cur = _x.get("latestDate") or ""
        if not _x.get("id") or not _reg or _reg in state["cash_nav"]:
            continue
        if not _cur or _cur >= t1:
            continue
        if (_x.get("inception") or "") > today:
            continue
        _ecd = (state["ecd_reg"].get(_reg)
                or (state["alias"].get(_reg) or {}).get("ecd")
                or state["cmap"].get(_reg))
        if _ecd and not nh.is_private_share_ecd(_ecd):
            _pf_jobs.append((_reg, _x, _reg, _ecd))
    if _pf_jobs:
        _t0 = time.time()
        state["nlc164_prefetch"] = nh.prefetch_nlc164_fallbacks(
            _pf_jobs, bindings=state.get("bindings"))
        print("E343：NLC164 并发预取 %d 只，耗时 %.1fs（E294 机制复用）" %
              (len(_pf_jobs), time.time() - _t0), flush=True)

    for x in lib_items:
        pid = x.get("id")
        if not pid:
            continue
        reg = str(x.get("regCode") or "")
        cur = x.get("latestDate") or ""
        curnav = x.get("latestNav")
        inc = x.get("inception") or ""
        short = x.get("short") or x.get("name") or ""
        # 未成立新品（成立日晚于今天）：无净值是正常，跳过
        if inc and inc > today:
            continue
        # 现金管理类：走 E202 专用路径（唯一源 ECD 单位净值恒 1.0）
        if reg in state["cash_nav"]:
            cfg = state["cash_nav"][reg]
            pk = nh.NLC_PER10K_BY_ECD.get(cfg["ecd"])
            pts = nh.refresh_cash_nav(x, cfg, pk)
            if pts and cur < t1:
                lag_cnt += 1
                for d, nav, perval in pts:
                    if not a.dry_run:
                        nh.apply_cash_point(x, d, nav, perval)
                if not a.dry_run:
                    x["source"] = ("现金管理类·建行单位净值口径（E203自动查漏补缺）")
                    changed_lib = True
                report["autoFixed"].append({
                    "id": pid, "short": short, "regCode": reg,
                    "from": cur, "to": pts[-1][0], "nav": 1.0,
                    "per10k": pts[-1][2], "src": "现金类NLC164单位净值",
                })
            continue
        # 非滞后：跳过
        if not cur or cur >= t1:
            continue
        lag_cnt += 1

        # E210：已由官方截图人工核实的真实净值点优先应用——它比「程序化源本轮
        # 没取到事实」更可信，且已按登记编码+唯一ECD双锁防串份额。应用后不再
        # 进入 NEEDS_REVIEW / SOURCE_LAG，避免同一只产品每天反复报人工。
        manual_pts, manual_src, manual_ev = manual_override_points(x, reg, state)
        if manual_pts:
            targets = [x] + ([data_byid[pid]] if pid in data_byid and data_byid[pid] is not x else [])
            did = False
            for t in targets:
                t_changed = False
                for d, nav in manual_pts:
                    if (t.get("latestDate") or "") < d and not a.dry_run:
                        if nh.apply_point(t, d, nav):
                            t_changed = True
                            did = True
                if t_changed:
                    t["source"] = "建行APP截图人工核实（E210）：" + (manual_ev or "真实历史净值")
                    t.pop("seedBase", None)
            if did:
                changed_lib = True
                if any(t is data_byid.get(pid) for t in targets):
                    changed_data = True
            last_d, last_nav = manual_pts[-1]
            report["autoFixed"].append({
                "id": pid, "short": short, "regCode": reg,
                "from": cur, "to": last_d, "nav": last_nav, "src": manual_src,
            })
            report["manualVerified"].append({
                "id": pid, "short": short, "regCode": reg,
                "ecd": (state["ecd_reg"].get(reg) or ""),
                "points": [{"date": d, "nav": nav} for d, nav in manual_pts],
                "evidence": manual_ev,
            })
            print("  [MANUAL] %-18s %-24s %s -> %s  nav=%s  [E210截图人工核实]" %
                  (pid, short[:24], cur, last_d, last_nav), flush=True)
            continue

        hit, src, diag = find_source(x, cur, curnav, reg, state)
        if hit:
            date, nav = hit
            # 同时更新 lib 与 data（若该 pid 也在持仓底稿里）
            targets = [x]
            if pid in data_byid and data_byid[pid] is not x:
                targets.append(data_byid[pid])
            did = False
            for t in targets:
                if (t.get("latestDate") or "") < date and not a.dry_run:
                    if nh.apply_point(t, date, nav):
                        did = True
                        # E211：补入点必须留可追溯来源，否则详情页看不出是
                        # NLC164 兜底还是打底/截图，事后无法判断数据成色。
                        t["source"] = "E203自动查漏补缺·%s" % src
                        t.pop("seedBase", None)
            if not a.dry_run and did:
                if t is x or x in targets:
                    changed_lib = True
                if any(t is data_byid.get(pid) for t in targets):
                    changed_data = True
            elif not a.dry_run and targets[0] is x:
                changed_lib = True
            report["autoFixed"].append({
                "id": pid, "short": short, "regCode": reg,
                "from": cur, "to": date, "nav": nav, "src": src,
            })
            print("  [AUTO_FIX] %-18s %-24s %s -> %s  nav=%s  [%s]" %
                  (pid, short[:24], cur, date, nav, src), flush=True)
        elif diag:
            # 两类需人工：① 源端有疑似净值但被安全校验拦下；② E209 本轮未拿到任何
            # 源端事实（ECD主源缺失/理财网限频）。后者无具体净值，不能编造，提示核对建行APP。
            ecd_sug = state["ecd_reg"].get(reg) or (state["alias"].get(reg) or {}).get("ecd") or ""
            has_nav = any(c.get("nav") is not None for c in diag)
            if has_nav:
                reason = "源端疑似更新但无法安全锁定为同产品（防串份额）"
                action = "核对官方历史净值逐点一致后，在 ecd_registry.json 绑定唯一ECD并人工补入"
            else:
                reason = "本轮所有官方源均未取到可核实的净值事实（ECD主源缺失或理财网限频），" \
                         "不能断定源端无更新，需人工核对建行APP历史净值"
                action = "以建行APP该产品历史净值为准，核对截图后人工补入；勿按SOURCE_LAG跳过"
            report["needsReview"].append({
                "id": pid, "short": short, "regCode": reg,
                "latestDate": cur, "reason": reason,
                "candidates": diag[:5], "suggestBindEcd": ecd_sug,
                "action": action,
                "unverified": not has_nav,
            })
            cand = ",".join(
                ("%s=%.6f(%s)" % (c["date"], c["nav"], c["reject"]))
                if c.get("nav") is not None else ("%s(%s)" % (c["src"], c["reject"][:24]))
                for c in diag[:3])
            print("  [REVIEW]  %-18s %-24s 停 %s，%s" %
                  (pid, short[:24], cur, cand), flush=True)
        else:
            # E208：若本轮理财网查询未完成（限频/验证），标记 cwPending，
            # 供排查报告提示「待下轮重试」，不当作已确认的源端真滞后、也不报人工。
            pending = reg in state.get("cw_pending_regs", set())
            item = {
                "id": pid, "short": short, "regCode": reg, "latestDate": cur,
                "note": ("中国理财网本轮查询未完成（限频），待下轮重试；常规源无更新"
                         if pending else
                         "所有官方源最新点未超过库内（T+2披露节奏或渠道真滞后），正常不补"),
            }
            if pending:
                item["cwPending"] = True
            report["sourceLag"].append(item)

    # E282（2026-12-17）：把「全渠道已核验仍无更新」的 SOURCE_LAG 结论写入产品字段
    # disclosureLag（= 最新净值日距今天的工作日数，>=2 才标），供前端恢复 T+2/+N 红色角标。
    # 只认后端核验通过的 sourceLag（跳过 cwPending 未查完的）；已补到 T-1 或已修复的产品
    # 自动清除该字段，漏抓/未核验的产品不会被误标。
    lag_by_pid = {}
    for item in report["sourceLag"]:
        if item.get("cwPending"):
            continue
        gap = workday_gap(item.get("latestDate"), today)
        if gap >= 2:
            lag_by_pid[item["id"]] = gap
    for x in lib_items:
        pid = x.get("id")
        if not pid:
            continue
        want = lag_by_pid.get(pid)
        targets = [x] + ([data_byid[pid]] if pid in data_byid and data_byid[pid] is not x else [])
        for t in targets:
            if want:
                if t.get("disclosureLag") != want:
                    if not a.dry_run:
                        t["disclosureLag"] = want
                        if t is x:
                            changed_lib = True
                        if t is data_byid.get(pid):
                            changed_data = True
            elif "disclosureLag" in t:
                if not a.dry_run:
                    t.pop("disclosureLag", None)
                    if t is x:
                        changed_lib = True
                    if t is data_byid.get(pid):
                        changed_data = True

    # E311（2026-12-21）：sourceLag 超出 41 只 T+2 基线 → 写 HTML 核查报告 + 报告标 baselineNew。
    new_lag = baseline_new_items(report)
    report["baselineNew"] = new_lag
    if new_lag:
        rp = write_baseline_new_report(new_lag, report)
        print("::warning::E311 sourceLag 超出 T+2 基线 %d 只，已写核查报告 %s"
              % (len(new_lag), rp), flush=True)

    report["summary"] = {
        "lagCandidates": lag_cnt,
        "autoFixed": len(report["autoFixed"]),
        "sourceLag": len(report["sourceLag"]),
        "needsReview": len(report["needsReview"]),
        "manualVerified": len(report["manualVerified"]),
        "baselineNew": len(new_lag),
        "cwPending": state.get("cw_pending", 0),
        "cwCalls": state.get("cw_calls", 0),
        "dryRun": bool(a.dry_run),
    }

    if not a.dry_run and (changed_lib or changed_data):
        nh.save(data, lib, data_changed=changed_data, lib_changed=changed_lib)

    with open(REPORT_JSON, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    s = report["summary"]
    print("\n=== E203 查漏补缺汇总：滞后候选 %d | 自动修复 %d（其中截图人工核实 %d） | 源端真滞后(T+2) %d | 需人工复核 %d ===" %
          (s["lagCandidates"], s["autoFixed"], s["manualVerified"], s["sourceLag"], s["needsReview"]), flush=True)
    print("报告已写入 %s（dry-run=%s）" % (REPORT_JSON, s["dryRun"]), flush=True)
    if s["needsReview"]:
        print("需人工复核清单（源端有更新但无唯一源/多份额分歧，勿猜补）：", flush=True)
        for r in report["needsReview"]:
            print("  - %s %s 停%s 建议ECD=%s" %
                  (r["id"], r["short"], r["latestDate"], r["suggestBindEcd"] or "待查"), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
