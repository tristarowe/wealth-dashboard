#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E207 净值链路终检 + 自修复（把「等用户发现」改成机器自证）。

背景：E191–E206 的反复模式是——源端悄悄变了（页大小/错误页/名称写法/份额后缀/
现金类口径）→ 脚本静默抓空或跳过 → CI 退出 0 → 用户先发现 → 人工排查绑定。
本脚本是抓取链路的「最后一道自我排查与修复」：

  check（默认，只读）：
    1. 源画像合法性：page_size 必须 <=30，max_pages>=300；
    2. 源健康报告：必须 healthy=True 且索引行数达下限；
    3. 唯一源注册表：ECD 不得重复绑定；E227 全库审计要求产品库已成立产品都应有
       有效 ECD（注册表>别名>ccb_map 任一命中即视为已绑）。对「名称/身份核唯一 ECD
       + NLC164 严格重叠核」的产品给出可安全自动绑定候选；多份额/分歧一律只告警不自动绑；
    4. 数据口径：复用 tools/check_data.py（结构/万收恒等式/年化/冲突标记）；
    5. 缓存戳：index.html 的 v=YYYYMMDD? 不得早于 data.js 的 asOf；
    6. T-1 收口：排除 nav_gap_report.json 已定性 SOURCE_LAG / NEEDS_REVIEW 的产品后，
       仍停在 T-2 及更早的产品列为 TAIL_LAG 告警。

  repair（--repair）：在 check 基础上只做**可证明**的修复：
    - 非法源画像 → 重置 30/400；
    - 主源不健康 → 用保守页大小重抓；仍失败则把下次页大小降到 5；
    - 唯一 ECD + 名称/身份核一致 + 净值量级连续 → 自动写 ecd_registry.json；
    - TAIL_LAG → 重跑一次 nav_gap_autofix.py（二次查漏补缺）。
    不改历史净值、不回退、不猜份额；无法证明的一律留告警给人工。

输出 daily/nav_selfheal_report.json；fatal 未清则退出 2（CI 阻断提交，不推旧数据）。

用法：
  python daily/nav_selfheal.py                 # 只读体检
  python daily/nav_selfheal.py --repair        # 体检 + 安全自修复（会联网重抓 NLC165）
  python daily/nav_selfheal.py --repair --no-network  # 本地沙箱/测试用，不联网
"""
import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TOOLS = os.path.join(ROOT, "tools")
for p in (HERE, TOOLS):
    if p not in sys.path:
        sys.path.insert(0, p)

import nav_holdings_t1 as nh  # noqa: E402

CN = nh.CN
REGISTRY = nh.ECD_REGISTRY
HEALTH_JSON = nh.SOURCE_HEALTH_JSON
GAP_REPORT = os.path.join(HERE, "nav_gap_report.json")
SELFHEAL_REPORT = os.path.join(HERE, "nav_selfheal_report.json")
INDEX_HTML = os.path.join(ROOT, "index.html")
DATA_JS = nh.DATA_JS
CHECK_DATA = os.path.join(TOOLS, "check_data.py")
AUTOFIX = os.path.join(HERE, "nav_gap_autofix.py")


# ---------------- 基础工具 ----------------
def now_str():
    return datetime.now(CN).strftime("%Y-%m-%d %H:%M:%S")


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def dump_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")


def prev_workday(d):
    d = d - timedelta(days=1)
    while d.weekday() >= 5:
        d = d - timedelta(days=1)
    return d


def target_info(now=None):
    now = now or datetime.now(CN)
    d = now.date()
    t1 = prev_workday(d)
    return d.isoformat(), t1.isoformat(), prev_workday(t1).isoformat()


def problem(code, level, detail, **extra):
    out = {"code": code, "level": level, "detail": detail}
    out.update(extra)
    return out


# ---------------- 1. 源画像 ----------------
def check_profile():
    prof = nh.load_source_profile()
    problems = []
    # 注意：load_source_profile 会把非法值消毒成安全值，所以体检必须直接读原始画像，
    # 否则「画像已被写成 1000」这类改动会被消毒掩盖，自修复永远看不到问题（E207 测试）。
    raw = load_json(nh.SOURCE_PROFILE, {})
    cfg = raw.get("nlc165") or {}
    raw_size = cfg.get("page_size")
    raw_pages = cfg.get("max_pages")
    if raw_size not in (5, 10, 20, 30) or int(raw_size or 0) > 30:
        problems.append(problem(
            "PROFILE_PAGE_SIZE", "fatal",
            "NLC165 page_size=%s 不在安全档位[5/10/20/30]（E205：>=40 会被拒）"
            % raw_size))
    if raw_size is not None and (raw_pages is None or int(raw_pages or 0) < 300):
        problems.append(problem(
            "PROFILE_MAX_PAGES", "fatal",
            "NLC165 max_pages=%s <300（30/页时总页数约266）" % raw_pages))
    return problems, prof


def repair_profile(problems, prof):
    if not problems:
        return []
    prof["page_size"] = 30
    prof["max_pages"] = 400
    prof["fallback_sizes"] = [30, 20, 10, 5]
    nh.save_source_profile(prof)
    return ["E207 源画像重置为 page_size=30 / max_pages=400 / fallback=[30,20,10,5]"]


# ---------------- 2. 源健康 ----------------
def check_health():
    h = load_json(HEALTH_JSON, {})
    if not h:
        return [problem("SOURCE_HEALTH_MISSING", "fatal",
                        "缺少 nav_source_health.json，无法证明主源已抓到数据")]
    if not h.get("healthy"):
        return [problem("SOURCE_UNHEALTHY", "fatal",
                        "NLC165 主源不健康：%s" % str(h.get("reason") or "未知"),
                        attempts=h.get("attempts") or [])]
    if int(h.get("rows") or 0) < nh.MIN_NLC165_ROWS:
        return [problem("SOURCE_ROWS_LOW", "fatal",
                        "NLC165 有效索引 %s 条 < 下限 %s，疑似静默抓空"
                        % (h.get("rows"), nh.MIN_NLC165_ROWS))]
    return []


def repair_health(problems):
    if not problems:
        return []
    # --repair 模式已在入口重抓过；这里只做保守兜底，避免同一轮再打一次网络。
    h = getattr(nh, "NLC165_HEALTH", None) or load_json(HEALTH_JSON, {})
    if h.get("healthy"):
        return []
    prof = nh.load_source_profile()
    prof["page_size"] = 5
    nh.save_source_profile(prof)
    return ["E207 主源仍不健康：已把下一轮页大小降到最小档 5，并保留健康报告供排查"]


# ---------------- 3. 唯一源注册表 / 自动绑定 ----------------
def _effective_bound(bindings):
    """E227：注册表>reg_alias>ccb_map 任一命中都算已绑，不重复生成候选。"""
    out = {}
    for reg, meta in bindings.items():
        ecd = str((meta or {}).get("ecd") or "")
        if ecd:
            out[str(reg)] = ecd
    alias = load_json(os.path.join(HERE, "reg_alias.json"), {}).get("aliases") or {}
    for reg, meta in alias.items():
        ecd = str((meta or {}).get("ecd") or "")
        if ecd and str(reg) not in out:
            out[str(reg)] = ecd
    for reg, ecd in (load_json(os.path.join(HERE, "ccb_map.json"), {}) or {}).items():
        ecd = str(ecd or "")
        if ecd and str(reg) not in out:
            out[str(reg)] = ecd
    return out


def _strict_overlap(x, ecd, mkt, sale, start, end):
    """E227：NLC164 历史与库内逐点严格重叠（>=2 点、一致率>=80%）。"""
    try:
        from sources import ccb
        rows = ccb.fetch({"ecd": ecd, "mkt": mkt, "sale": sale}, start, end)
    except Exception:
        return 0, 0
    src = {str(r.get("date")): r.get("nav") for r in rows if r.get("date") and r.get("nav")}
    dates = [str(d) for d in (x.get("dates") or [])]
    navs = x.get("nav") or []
    checked = same = 0
    for d, v in zip(dates, navs):
        if d not in src or v is None:
            continue
        checked += 1
        try:
            if abs(float(v) - float(src[d])) < 5e-5:
                same += 1
        except (TypeError, ValueError):
            pass
    if same >= 2 and same >= checked * 0.8:
        return same, checked
    return 0, checked


def check_bindings(by_name=None, by_ecd=None, ecd_by_name=None, ecd_by_ident=None):
    """检查重复绑定；E227 全库审计未绑定产品，并给出可安全自动绑定候选。

    自动绑定四条硬条件（缺一不可）：
      ① 名称或身份核在该名下只有 1 个 ECD（多份额绝不自动绑）；
      ② 该 ECD 尚未绑定给别的 regCode；
      ③ NLC164 历史与库内重叠 >=2 点逐点一致（差<5e-5），一致率>=80%；
      ④ 非募集期占位、非现金类单位净值占位。
    E227：源端日期已经 <= 库内末点也照样审绑定（只绑定，不改净值），
    避免「已到 T-1 的产品永远没人检查 ECD」。
    """
    by_name = by_name or {}
    by_ecd = by_ecd or {}
    ecd_by_name = ecd_by_name or {}
    ecd_by_ident = ecd_by_ident or {}
    problems = []
    obj = load_json(REGISTRY, {})
    bindings = obj.get("bindings") or {}
    seen = {}
    for reg, meta in bindings.items():
        ecd = str((meta or {}).get("ecd") or "")
        if not ecd:
            continue
        if ecd in seen and seen[ecd] != str(reg):
            problems.append(problem(
                "DUPLICATE_ECD", "fatal",
                "唯一源 ECD %s 同时绑定 %s 与 %s（必串份额）"
                % (ecd, seen[ecd], reg)))
        seen[ecd] = str(reg)

    if not by_ecd:
        return problems, []  # 只读体检没有源索引，绑定候选留给 --repair

    excluded = nh.load_ecd_excluded()
    cash = nh.load_cash_nav_registry()
    effective = _effective_bound(bindings)
    for reg, ecd in cash.items():
        ecd = str((ecd or {}).get("ecd") or "") if isinstance(ecd, dict) else str(ecd or "")
        if ecd:
            effective[str(reg)] = ecd
            seen[ecd] = str(reg)
    for reg, ecd in effective.items():
        seen.setdefault(ecd, str(reg))
    lib, _ = nh.load_js_var(nh.LIB_JS, "PRODUCT_LIBRARY")
    today, _, _ = target_info()
    start = (datetime.now(CN) - timedelta(days=200)).strftime("%Y-%m-%d")
    end = datetime.now(CN).strftime("%Y-%m-%d")
    candidates = []
    missing = []
    for x in lib.get("items", []):
        reg = str(x.get("regCode") or "")
        pid = str(x.get("id") or "")
        if not reg or reg in effective or reg in excluded:
            continue
        inc = str(x.get("inception") or "")
        if not inc or inc > today:
            continue
        cur = str(x.get("latestDate") or "")
        curnav = x.get("latestNav")
        short = str(x.get("short") or x.get("name") or "")[:24]

        key = nh.name_key(x.get("name") or x.get("short") or "")
        ecds = set(ecd_by_name.get(key) or ())
        via = "名称"
        if len(ecds) != 1:
            ik = nh.identity_key(x.get("name") or x.get("short") or "")
            ecds = set(ecd_by_ident.get(ik) or ())
            via = "身份核"
        if len(ecds) != 1:
            missing.append({"id": pid, "regCode": reg, "short": short,
                            "reason": "NLC165名称/身份核无唯一ECD"})
            continue
        ecd = next(iter(ecds))
        if ecd in seen:
            missing.append({"id": pid, "regCode": reg, "short": short,
                            "reason": "ECD %s 已占用" % ecd})
            continue
        hit = by_ecd.get(ecd)
        if not hit:
            missing.append({"id": pid, "regCode": reg, "short": short,
                            "reason": "NLC165索引无此ECD"})
            continue
        date, nav = hit
        if nh.is_pre_inception_placeholder(x, date, nav):
            missing.append({"id": pid, "regCode": reg, "short": short,
                            "reason": "募集期占位"})
            continue
        if nav == 1.0 and curnav and abs(float(curnav) - 1.0) > 1e-6:
            missing.append({"id": pid, "regCode": reg, "short": short,
                            "reason": "现金类单位净值占位，须走cash_nav"})
            continue
        mkt, sale = nh.resolve_mkt_sale(reg, x, bindings, ecd=ecd)
        same, checked = _strict_overlap(x, ecd, mkt, sale, start, end)
        if same < 2:
            missing.append({"id": pid, "regCode": reg, "short": short,
                            "reason": "NLC164严格重叠核 %d/%d 不过" % (same, checked),
                            "ecd": ecd})
            continue
        item = {"id": pid, "regCode": reg, "short": short, "ecd": ecd,
                "via": via, "from": cur, "to": date, "nav": nav,
                "mkt": mkt, "sale": sale, "overlap": same, "checked": checked}
        candidates.append(item)
        problems.append(problem(
            "BIND_CANDIDATE", "warn",
            "%s %s 可安全绑定唯一 ECD %s（%s命中，NLC164重叠%d/%d，源末点%s→%s）"
            % (pid, short, ecd, via, same, checked, cur or "-", date), **item))
        seen[ecd] = reg
    if missing:
        problems.append(problem(
            "BIND_MISSING", "warn",
            "E227 全库ECD审计：%d只已成立产品仍无有效ECD（详见items；不可用名称猜测补绑）"
            % len(missing), items=missing, count=len(missing)))
    return problems, candidates


def repair_bindings(candidates):
    if not candidates:
        return []
    obj = load_json(REGISTRY, {})
    bindings = obj.setdefault("bindings", {})
    done = []
    for c in candidates:
        reg = str(c["regCode"])
        if reg in bindings:
            continue  # 并发下已被别人绑走，跳过不覆盖
        ecd = str(c["ecd"])
        if any(str((m or {}).get("ecd") or "") == ecd for m in bindings.values()):
            continue
        overlap = c.get("overlap") or 0
        checked = c.get("checked") or 0
        why = ("E227全库ECD审计：唯一ECD+%s命中+NLC164严格重叠核%d/%d一致（源末点%s，%.6f）"
               % (c["via"], overlap, checked, c.get("to") or "-", c.get("nav") or 0))
        entry = {
            "ecd": ecd,
            "short": c["short"],
            "why": why,
            "overlap": overlap,
            "checked": checked,
            "discoveredAt": now_str(),
        }
        if c.get("mkt"):
            entry["mkt"] = c["mkt"]
        if c.get("sale"):
            entry["sale"] = c["sale"]
        bindings[reg] = entry
        done.append("%s(%s)" % (c["short"], reg[-8:]))
    if not done:
        return []
    obj["updated"] = now_str()
    dump_json(REGISTRY, obj)
    return ["E207 自动绑定唯一源 %d 只：%s" % (len(done), "、".join(done))]


# ---------------- 4/5. 数据口径与缓存戳 ----------------
def check_data_sanity():
    try:
        r = subprocess.run([sys.executable, CHECK_DATA, "--quiet"], cwd=ROOT,
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=120)
    except Exception as exc:
        return [problem("DATA_CHECK_ERROR", "fatal", "check_data 执行失败：%s" % repr(exc)[:120])]
    if r.returncode != 0:
        tail = (r.stdout or "")[-600:] + (r.stderr or "")[-400:]
        return [problem("DATA_CHECK_FAIL", "fatal", "check_data 未通过：%s" % tail.strip()[:800])]
    return []


def check_stamp():
    try:
        html = open(INDEX_HTML, encoding="utf-8").read()
    except Exception:
        return [problem("STAMP_READ_FAIL", "warn", "无法读取 index.html 检查缓存戳")]
    stamps = re.findall(r"[?&]v=(\d{8})[a-z]?", html)
    if not stamps:
        return [problem("STAMP_MISSING", "warn", "index.html 未找到 v=YYYYMMDDx 缓存戳")]
    stamp_date = max(stamps)
    try:
        data, _ = nh.load_js_var(DATA_JS, "REPORT_DATA")
        asof = str(data.get("asOf") or "")[:10].replace("-", "")
    except Exception:
        return []
    if asof and stamp_date < asof:
        return [problem("STAMP_STALE", "warn",
                        "缓存戳 %s 早于数据 asOf %s（CDN 可能仍给旧副本；提交步骤会自动 bump）"
                        % (stamp_date, asof))]
    return []


# ---------------- 6. T-1 收口 ----------------
def check_coverage():
    today, t1, _ = target_info()
    gap = load_json(GAP_REPORT, {})
    known = set()
    for key in ("sourceLag", "needsReview"):
        for x in (gap.get(key) or []):
            if isinstance(x, dict) and x.get("id"):
                known.add(str(x["id"]))
    excluded = nh.load_ecd_excluded()
    cash = nh.load_cash_nav_registry()
    try:
        lib, _ = nh.load_js_var(nh.LIB_JS, "PRODUCT_LIBRARY")
    except Exception:
        return []
    tails = []
    for x in lib.get("items", []):
        pid = str(x.get("id") or "")
        reg = str(x.get("regCode") or "")
        inc = str(x.get("inception") or "")
        if not pid or not inc or inc > today:
            continue
        if reg in excluded or reg in cash or pid in known:
            continue
        cur = str(x.get("latestDate") or "")
        if cur and cur >= t1:
            continue
        tails.append({"id": pid, "regCode": reg,
                      "short": str(x.get("short") or x.get("name") or "")[:24],
                      "latestDate": cur})
    if not tails:
        return []
    return [problem(
        "TAIL_LAG", "warn",
        "目标T-1=%s，仍有 %d 只产品无源端定性且未达 T-1（详见 items）" % (t1, len(tails)),
        items=tails[:12], count=len(tails))]


def repair_coverage():
    try:
        r = subprocess.run(
            [sys.executable, AUTOFIX, "--gap", "0.15", "--psbc-pages", "0", "--bocom"],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=900)
    except Exception as exc:
        return ["E207 二次查漏补缺执行失败：%s" % repr(exc)[:120]]
    if r.returncode == 0:
        return ["E207 二次查漏补缺已重跑（nav_gap_autofix.py 退出 0）"]
    tail = ((r.stdout or "") + (r.stderr or ""))[-400:].strip()
    return ["E207 二次查漏补缺未成功（exit %s）：%s" % (r.returncode, tail[:300])]


# ---------------- 编排 ----------------
def run(repair=False, skip_network=False, skip_coverage_repair=False):
    problems, repairs = [], []
    index = ({}, {}, {}, {})
    if repair and not skip_network:
        print("E207 自修复：重抓 NLC165 刷新源画像与唯一源索引...", flush=True)
        by_name, by_ecd = nh.pull_nlc165(0.05)
        index = (by_name, by_ecd, getattr(nh, "NLC_ECD_BY_NAMEKEY", {}),
                 getattr(nh, "NLC_ECD_BY_IDENTITY", {}))

    p, prof = check_profile()
    problems += p
    problems += check_health()
    p, candidates = check_bindings(*index)
    problems += p
    problems += check_data_sanity()
    problems += check_stamp()
    problems += check_coverage()

    if repair:
        repairs += repair_profile([x for x in problems
                                   if x["code"] in ("PROFILE_PAGE_SIZE", "PROFILE_MAX_PAGES")], prof)
        repairs += repair_health([x for x in problems
                                  if x["code"] in ("SOURCE_HEALTH_MISSING", "SOURCE_UNHEALTHY",
                                                   "SOURCE_ROWS_LOW")])
        repairs += repair_bindings(candidates)
        if any(x["code"] == "TAIL_LAG" for x in problems):
            if skip_coverage_repair:
                repairs.append("E207 二次查漏在极速推送模式跳过（留待 09:00 加固轮/晚轮执行，避免阻塞推送）")
            else:
                repairs += repair_coverage()
        # 修复后复检（不再联网），确认 fatal 是否真的清掉
        problems = []
        problems += check_profile()[0]
        problems += check_health()
        p, _ = check_bindings(*index)  # E227：修复后仍要暴露未绑ECD产品，不能被“OK”掩盖
        problems += p
        problems += check_data_sanity()
        problems += check_stamp()
        problems += check_coverage()

    fatal = [x for x in problems if x["level"] == "fatal"]
    warn = [x for x in problems if x["level"] == "warn"]
    verdict = "FAIL" if fatal else ("WARN" if warn else "OK")
    today, t1, t2 = target_info()
    report = {
        "generatedAt": now_str(), "today": today, "target": t1, "lagThreshold": t2,
        "mode": "repair" if repair else "check", "verdict": verdict,
        "problems": problems, "repairs": repairs,
        "summary": {"fatal": len(fatal), "warn": len(warn),
                    "autoBound": len([r for r in repairs if "自动绑定唯一源" in r]),
                    "repaired": len(repairs)},
    }
    dump_json(SELFHEAL_REPORT, report)

    print("=== E207 净值链路终检：%s（fatal %d / warn %d / 已修复 %d）===" %
          (verdict, len(fatal), len(warn), len(repairs)), flush=True)
    for x in problems[:12]:
        print("  [%s] %s：%s" % (x["level"].upper(), x["code"], x["detail"][:160]), flush=True)
    for r in repairs:
        print("  [FIXED] %s" % r, flush=True)
    print("报告：%s" % SELFHEAL_REPORT, flush=True)
    return 2 if fatal else 0


def main():
    ap = argparse.ArgumentParser(description="E207 净值链路终检与自修复")
    ap.add_argument("--repair", action="store_true", help="执行安全自修复（默认只读体检）")
    ap.add_argument("--check", action="store_true", help="只读体检（默认）")
    ap.add_argument("--no-network", action="store_true", help="沙箱/测试用：--repair 时不联网重抓")
    ap.add_argument("--skip-coverage-repair", action="store_true",
                    help="E231 极速推送模式：跳过 TAIL_LAG 触发的 900s 二次查漏，避免阻塞当日收益推送；加固留待后续轮次")
    a = ap.parse_args()
    return run(repair=bool(a.repair and not a.check), skip_network=a.no_network,
               skip_coverage_repair=a.skip_coverage_repair)


if __name__ == "__main__":
    sys.exit(main())
