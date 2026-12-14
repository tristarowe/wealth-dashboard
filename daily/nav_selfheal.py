#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E207 净值链路终检 + 自修复（把「等用户发现」改成机器自证）。

背景：E191–E206 的反复模式是——源端悄悄变了（页大小/错误页/名称写法/份额后缀/
现金类口径）→ 脚本静默抓空或跳过 → CI 退出 0 → 用户先发现 → 人工排查绑定。
本脚本是抓取链路的「最后一道自我排查与修复」：

  check（默认，只读）：
    1. 源画像合法性：page_size 必须 <=30，max_pages>=300；
    2. 源健康报告：必须 healthy=True 且索引行数达下限；
    3. 唯一源注册表：ECD 不得重复绑定；对「名称/身份核唯一 ECD 且历史量级连续」
       的产品给出可安全自动绑定的候选；多份额/分歧一律只告警不自动绑；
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
def check_bindings(by_name=None, by_ecd=None, ecd_by_name=None, ecd_by_ident=None):
    """检查重复绑定；有源索引时给出可安全自动绑定的候选。

    自动绑定三条硬条件（缺一不可）：
      ① 名称或身份核在该名下只有 1 个 ECD（多份额绝不自动绑）；
      ② 该 ECD 尚未绑定给别的 regCode；
      ③ 源端更新的净值与库内末点同量级（±5%）且单日万份收益在 ±5 内。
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
    lib, _ = nh.load_js_var(nh.LIB_JS, "PRODUCT_LIBRARY")
    today, _, _ = target_info()
    candidates = []
    for x in lib.get("items", []):
        reg = str(x.get("regCode") or "")
        pid = str(x.get("id") or "")
        if not reg or reg in bindings or reg in excluded or reg in cash:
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
            continue  # 0 个或同名的多份额：不猜、不绑
        ecd = next(iter(ecds))
        if ecd in seen:
            continue
        hit = by_ecd.get(ecd)
        if not hit or hit[0] <= cur:
            continue
        date, nav = hit
        if nh.is_pre_inception_placeholder(x, date, nav):
            continue
        if nav == 1.0 and curnav and abs(float(curnav) - 1.0) > 1e-6:
            continue
        if curnav:
            try:
                curnav = float(curnav)
            except (TypeError, ValueError):
                continue
            if nav < curnav * 0.95 or nav > curnav * 1.05:
                continue
            if abs(nav - curnav) * 10000 > 5:
                continue
        item = {"id": pid, "regCode": reg, "short": short, "ecd": ecd,
                "via": via, "from": cur, "to": date, "nav": nav}
        candidates.append(item)
        problems.append(problem(
            "BIND_CANDIDATE", "warn",
            "%s %s 可安全绑定唯一 ECD %s（%s命中，%s→%s=%.6f）"
            % (pid, short, ecd, via, cur or "-", date, nav), **item))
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
        bindings[reg] = {
            "ecd": ecd,
            "short": c["short"],
            "why": ("E207自动绑定：唯一ECD+%s命中+净值量级连续（%s→%s，%.6f）"
                    % (c["via"], c["from"] or "-", c["to"], c["nav"])),
        }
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
def run(repair=False, skip_network=False):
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
            repairs += repair_coverage()
        # 修复后复检（不再联网），确认 fatal 是否真的清掉
        problems = []
        problems += check_profile()[0]
        problems += check_health()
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
    a = ap.parse_args()
    return run(repair=bool(a.repair and not a.check), skip_network=a.no_network)


if __name__ == "__main__":
    sys.exit(main())
