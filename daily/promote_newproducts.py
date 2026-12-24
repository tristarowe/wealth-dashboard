"""新品并入产品库（幂等）。

规则（2026-11-24 改为募集起始日 T+1 口径；2026-11-27 修正为北京时间）：
- 「今天」一律用北京时间 CN：GitHub runner 为 UTC，早间北京 07:xx 时 UTC 仍是前一日，
  用 datetime.now() 会把 T+1 生效日算晚一天，导致当日该入库的新品被跳过。
- 来源：daily/newproducts.json 的 items + established（已成立清单）
- 触发：募集起始日 + 1 天 <= 今天（T+1 即可入库，无需等成立日），且登记编码不在
        daily/library.json 中；无募集起始日的老数据回退用成立日 + 1 天。
        这样再版说明书/成立日滞后的产品也能及时入库，不再卡在「等成立」。
- 净值（E284）：官方源优先——理财子官网直连（nav_sites 7 家）→ 建信 chart（ECD）
        → 中银官网 → 建行代销官方源（ccb adapter，ECD 已绑定）；不再调用中国理财网。
        官源暂无数据返回 [] 占位入库，成立日 1.0 由 apply_inception_seeds 打底
- 输出：daily/library.json 与 assets/library.js（结构与 build_library 一致）
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CN = timezone(timedelta(hours=8))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import sources  # noqa: E402
import exclusive_tag as ET  # noqa: E402 (E347 专享简称后缀唯一源)

LIB_START = "2026-08-01"


def _org_short(issuer):
    s = issuer.replace("有限责任公司", "").replace("股份有限公司", "").replace("有限公司", "")
    return s or issuer

NP_JSON = os.path.join(HERE, "newproducts.json")
LIB_JSON = os.path.join(HERE, "library.json")
LIB_JS = os.path.join(ROOT, "assets", "library.js")
# 2026-12-03 E113：用户手工删除的产品登记编码唯一来源。save() 是产品库唯一写出口
# （promote_newproducts / build_library 都经此），在这里统一剔除，避免日更/周更再塞回来。
EXCLUDE_JSON = os.path.join(HERE, "excluded_products.json")


def excluded_regs():
    return {str(x).strip() for x in (load_json(EXCLUDE_JSON, {}).get("regCodes") or []) if str(x).strip()}


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f) or default


_BOC_INDEX = None


def _rows_from_sites(x):
    """E284：按 orgShort 走理财子官网直连（农银/信银/兴银/民生/中邮/浦银/交银）。"""
    try:
        import nav_sites
        org = str(x.get("orgShort") or x.get("org") or "")
        site = next((s for s in nav_sites.SITES if org.startswith(s[0].rstrip("理财"))), None)
        if not site:
            return []
        cands, _nraw = site[1](x)
        rows, _src, _note = nav_sites.pick_share(x, cands)
        return [r for r in (rows or []) if r.get("date") and r.get("nav")]
    except Exception as exc:
        print("  ! 官网直连抓取失败：%s" % str(exc)[:110], flush=True)
        return []


def _rows_from_ccb_chart(x):
    """E284：建信官网 chart（按已绑定 ECD 取历史序列）。"""
    try:
        import nav_holdings_t1 as nh
        import nav_official
        reg = str(x.get("regCode") or "")
        ecd = nh.load_ecd_registry().get(reg) or (nh.load_ecd_bindings().get(reg) or {}).get("ecd") or ""
        if not ecd:
            return []
        rows = nav_official.chart_rows(ecd, timeout=20)
        return [r for r in rows if r.get("date") and r.get("nav")]
    except Exception as exc:
        print("  ! 建信官网 chart 抓取失败：%s" % str(exc)[:110], flush=True)
        return []


def _rows_from_boc(x):
    """E284：中银官网（按登记编码校验份额）。"""
    global _BOC_INDEX
    try:
        import nav_boc
        if _BOC_INDEX is None:
            _BOC_INDEX = nav_boc.fetch_index()
        share, raw = nav_boc.resolve(x, _BOC_INDEX, 0.5)
        if not share or not raw:
            return []
        return nav_boc.to_rows(raw)
    except Exception as exc:
        print("  ! 中银官网抓取失败：%s" % str(exc)[:110], flush=True)
        return []


def _rows_from_ccb_ecd(reg, product=None):
    """E284：ECD 已绑定时走建行代销官方源（ccb adapter）。"""
    try:
        import nav_holdings_t1 as nh
        bindings = nh.load_ecd_bindings()
        b = bindings.get(reg) or {}
        ecd = b.get("ecd") or nh.load_ecd_registry().get(reg) or ""
        if not ecd:
            return []
        mkt, sale = nh.resolve_mkt_sale(reg, product, bindings, ecd=ecd)
        rows = sources.fetch("ccb", {"ecd": ecd, "mkt": mkt, "sale": sale},
                             "2000-01-01", "2100-01-01")
        return [r for r in rows if r.get("date") and r.get("nav")]
    except Exception as exc:
        print("  ! 建行 ECD 源抓取失败：%s" % str(exc)[:110], flush=True)
        return []


def fetch_nav(reg, tries=3, product=None):
    """E284：官方源优先抓净值，不再调用中国理财网 / nav_bulk。

    顺序：理财子官网直连（nav_sites 7 家）→ 建信 chart（ECD）→ 中银官网 →
    ECD 已绑定时建行代销官方源（ccb adapter）。官源暂无数据返回 [] 占位入库，
    成立日 1.0 打底由 apply_inception_seeds 完成；后续 #22/#10 绑定 ECD 后再补。
    """
    reg = str(reg or "").strip()
    x = dict(product or {})
    if not x.get("regCode"):
        x["regCode"] = reg
    if not x.get("orgShort"):
        x["orgShort"] = _org_short(x.get("issuer") or x.get("org") or "")
    if not x.get("orgShort"):
        # 无上下文时从产品库找同名条目补机构信息
        try:
            lib = load_json(LIB_JSON, {"items": []})
            hit = next((it for it in (lib.get("items") or [])
                        if str(it.get("regCode") or "") == reg), None)
            if hit:
                x.update({k: hit.get(k) for k in
                          ("orgShort", "org", "name", "short", "dates", "nav", "per10k", "latestNav")})
        except Exception:
            pass
    org = str(x.get("orgShort") or x.get("org") or "")
    rows = _rows_from_sites(x)
    if rows:
        return rows
    if "建信" in org:
        rows = _rows_from_ccb_chart(x)
        if rows:
            return rows
    if "中银" in org:
        rows = _rows_from_boc(x)
        if rows:
            return rows
    rows = _rows_from_ccb_ecd(reg, x)
    return rows or []


def meta_risk(reg):
    """E284：风险等级缺失留空（不再依赖中国理财网元数据）。"""
    return ""


def to_item(p, rows):
    # E298（2026-12-21）：rows 可能来自降序源（建行 NLC164 部分 ECD 返回新→旧），
    # 必须先按日期升序再生成序列——否则 latestDate=dates[-1] 取到最旧点、万份收益
    # 全算成负数。这是新品并入链路的写入归一化，不依赖上游是否已排序。
    rows = sorted(rows, key=lambda r: r["date"])
    dates = [r["date"] for r in rows]
    nav = [round(float(r["nav"]), 6) for r in rows]
    per10k = [None]
    for k in range(1, len(nav)):
        per10k.append(round((nav[k] - nav[k - 1]) * 10000, 2))
    issuer = p.get("issuer") or p.get("org") or ""
    return {
        "id": "L" + p["regCode"],
        "name": p.get("name") or "",
        # E347：专享标签作为简称后缀，随新品并入产品库保持一致
        "short": ET.normalize_short(p.get("short") or p.get("name") or "",
                                    p.get("exclusiveTag") or "")[0],
        "exclusiveTag": p.get("exclusiveTag") or "",
        # E302：公告标题携带持有期（如「…（90天最低持有）」「…（最低持有120天）」），
        # 部分产品持有期只写在公告标题、全称没有——前端 termOf 需读它才能正确显示持有期。
        "noticeTitle": p.get("noticeTitle") or p.get("title") or "",
        "org": issuer,
        "orgShort": p.get("orgShort") or _org_short(issuer),
        "regCode": p["regCode"],
        "risk": (p.get("risk") or "").upper() or meta_risk(p["regCode"]),
        "saleChannel": p.get("saleChannel") or "",
        "inception": p.get("establish") or p.get("inception") or "",
        "raiseStart": p.get("raiseStart") or "",
        "raiseEnd": p.get("raiseEnd") or "",
        "dates": dates,
        "nav": nav,
        "per10k": per10k,
        "latestDate": dates[-1] if dates else "",
        "latestNav": nav[-1] if nav else None,
    }


def save(items):
    excl = excluded_regs()
    if excl:
        items = [x for x in items if str(x.get("regCode") or "") not in excl]
    items.sort(key=lambda x: x.get("inception") or "", reverse=True)
    asof = max((x.get("latestDate") or "") for x in items) or datetime.now(CN).strftime("%Y-%m-%d")
    payload = {
        "asOf": asof,
        "fetchedAt": datetime.now(CN).strftime("%Y-%m-%d %H:%M"),
        "source": "建行新品公告·销售文件要素表 + 中国理财网净值",
        "window": {"start": LIB_START, "end": asof},
        "items": items,
    }
    with open(LIB_JSON, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    with open(LIB_JS, "w", encoding="utf-8") as f:
        f.write("window.PRODUCT_LIBRARY = " + json.dumps(payload, ensure_ascii=False) + ";\n")


# E304（2026-12-21）：并发覆盖根治——rebase 冲突时 -X theirs 会整文件保留本地
# （旧 checkout）的 library.js/json，把并发轮次刚补进的产品/净值点覆盖掉（10:59
# 线上丢失续补 10 只即此因）。提交/推送前先按 regCode 语义合并 origin/main 的
# 远端产品库，再让 rebase 以本地（已是远端超集）为准，杜绝整文件覆盖丢数据。


def _series_map(it):
    ds = it.get("dates") or []
    ns = it.get("nav") or []
    ps = it.get("per10k") or []
    out = {}
    for i, d in enumerate(ds):
        if not d:
            continue
        out[str(d)] = (ns[i] if i < len(ns) else None,
                       ps[i] if i < len(ps) else None)
    return out


def _merge_one_item(remote, local):
    out = dict(remote)
    for k, v in local.items():
        if k in ("dates", "nav", "per10k", "latestDate", "latestNav"):
            continue
        if k not in out or out[k] in (None, "", [], {}):
            out[k] = v
    rmap, lmap = _series_map(remote), _series_map(local)
    r_latest = str(remote.get("latestDate") or "")
    l_latest = str(local.get("latestDate") or "")
    # 同日取值：latestDate 较新一侧优先；相同则本地优先（本轮刚抓）。
    prefer_local = l_latest >= r_latest
    dates = sorted(set(rmap) | set(lmap))
    navs, pers = [], []
    for d in dates:
        first, second = (lmap, rmap) if prefer_local else (rmap, lmap)
        nav, per = first.get(d, (None, None))
        if nav is None:
            nav, per = second.get(d, (None, None))
        navs.append(nav)
        pers.append(per)
    out["dates"] = dates
    out["nav"] = navs
    out["per10k"] = pers
    if dates:
        out["latestDate"] = dates[-1]
        out["latestNav"] = navs[-1]
    else:
        out["latestDate"] = l_latest or r_latest
        ln = local.get("latestNav")
        out["latestNav"] = ln if ln is not None else remote.get("latestNav")
    return out


def merge_library_items(remote_items, local_items):
    """E304：按 regCode 合并远端与本地产品库（纯函数，可单测）。

    - 产品并集：远端独有（并发轮次新增/续补）保留，本地独有保留；
    - 同一产品净值序列按日期并集；同日取值优先 latestDate 较新一侧，
      相同则本地优先；latestDate/latestNav 重算；
    - 元数据以远端为底（远端可能更新），本地仅补空值。
    """
    def _key(it):
        return str(it.get("regCode") or it.get("id") or "")

    merged, order = {}, []
    for it in remote_items or []:
        k = _key(it)
        if not k:
            continue
        if k not in merged:
            merged[k] = dict(it)
            order.append(k)
        else:
            merged[k] = _merge_one_item(merged[k], dict(it))
    for it in local_items or []:
        k = _key(it)
        if not k:
            continue
        if k not in merged:
            merged[k] = dict(it)
            order.append(k)
        else:
            merged[k] = _merge_one_item(merged[k], dict(it))
    return [merged[k] for k in order]


def load_library_from_git(ref="origin/main"):
    """E304：读取 git 引用上的远端 daily/library.json；无 git/无 ref 返回 None。"""
    try:
        r = subprocess.run(["git", "show", "%s:daily/library.json" % ref],
                           cwd=ROOT, capture_output=True, text=True, timeout=60)
        if r.returncode != 0 or not (r.stdout or "").strip():
            return None
        return json.loads(r.stdout)
    except Exception:
        return None


def merge_with_remote_library(ref="origin/main", log=True):
    """E304：把 ref 上的远端产品库按产品合并进本地 library.json 并重建 library.js。

    返回 (合并后只数, 远端独有只数, 是否有变更)。语义无变化时不写盘（避免
    fetchedAt 变化制造空提交）；非 git 环境/远端无产品时 no-op。
    """
    remote = load_library_from_git(ref)
    if not remote:
        return 0, 0, False
    r_items = remote.get("items") or []
    local = load_json(LIB_JSON, {"items": []})
    l_items = local.get("items") or []
    if not r_items:
        return len(l_items), 0, False
    l_keys = {str(x.get("regCode") or x.get("id") or "") for x in l_items}
    added = sum(1 for x in r_items
                if str(x.get("regCode") or x.get("id") or "") not in l_keys)
    merged = merge_library_items(r_items, l_items)

    def _norm(items):
        return {str(x.get("regCode") or x.get("id") or ""): x for x in items}

    changed = _norm(merged) != _norm(l_items)
    if changed:
        save(merged)
        if log:
            print("E304 并发合并远端产品库：远端 %d + 本地 %d → %d 只（保留远端独有 %d 只）" % (
                len(r_items), len(l_items), len(merged), added), flush=True)
    return len(merged), added, changed


def commit_in_ci():
    """GitHub Actions 中自动提交产品库变更（工作流只提交净值文件，这里补齐）。"""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    files = [LIB_JS, LIB_JSON, NP_JSON, os.path.join(ROOT, "assets", "newproducts.js")]
    try:
        subprocess.run(["git", "add"] + files, check=False, timeout=120)
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"], check=False)
        if diff.returncode == 0:
            return
        ident = ["git", "-c", "user.name=github-actions[bot]",
                 "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com"]
        subprocess.run(ident + ["commit", "-m", "data: 新品成立后并入产品库"],
                       check=False, timeout=120)
        # E264：push 前先 rebase -X theirs 到 origin/main，避免并发轮次下 push 被拒
        # 后留下未推送本地提交，后续 replay 撞 assets/newproducts.js 冲突。
        # E304（2026-12-21）：rebase 前先按 regCode 合并 origin/main 产品库并 amend 进
        # 本轮提交，避免 -X theirs 用旧 checkout 的 library 整文件覆盖并发补进的数据。
        for _ in range(3):
            subprocess.run(ident + ["fetch", "origin", "main"], check=False, timeout=120)
            _, _, changed = merge_with_remote_library("origin/main")
            if changed:
                subprocess.run(["git", "add"] + files, check=False, timeout=120)
                if subprocess.run(["git", "diff", "--cached", "--quiet"],
                                  check=False).returncode != 0:
                    subprocess.run(ident + ["commit", "--amend", "--no-edit"],
                                   check=False, timeout=120)
            rb = subprocess.run(ident + ["rebase", "-X", "theirs", "origin/main"],
                                check=False, timeout=120)
            if rb.returncode != 0:
                subprocess.run(ident + ["rebase", "--abort"], check=False, timeout=60)
                print("CI rebase 失败，放弃推送交主提交步骤处理", flush=True)
                return
            if subprocess.run(ident + ["push", "origin", "HEAD:main"],
                              check=False, timeout=180).returncode == 0:
                print("已在 CI 中提交产品库变更", flush=True)
                return
            time.sleep(5)
    except Exception as exc:
        print("CI 提交产品库变更失败：%s" % exc, flush=True)


def main():
    ap = argparse.ArgumentParser(description="新品成立后并入产品库")
    # 守门：GitHub Actions runner 是 UTC，早间北京 07:42 时 UTC 仍是前一日，
    # 用 datetime.now() 会把募集起始日 T+1 的生效日算晚一天（2026-11-27 六只新品漏并入）。
    # 默认日期必须按北京时间（CN），与新品抓取和用户可见日期同口径。
    ap.add_argument("--today", default=datetime.now(CN).strftime("%Y-%m-%d"))
    ap.add_argument("--no-nav", action="store_true", help="只入库不抓净值")
    ap.add_argument("--gap", type=float, default=1.2)
    ap.add_argument("--max-new", type=int, default=20, help="单次最多并入条数")
    ap.add_argument("--max-pending", type=int, default=30, help="单次最多补净值的占位产品数")
    # 2026-11-24：workflow 以 --no-self-commit 传入，避免本脚本与「提交数据」步骤双重 push 竞态；
    # 原脚本未定义该参数，导致 daily-fetch 的并入步骤每天必报 unrecognized arguments。
    ap.add_argument("--no-self-commit", action="store_true",
                    help="跳过脚本内自动提交，交由调用方 workflow 统一提交")
    a = ap.parse_args()

    np = load_json(NP_JSON, {})
    lib = load_json(LIB_JSON, {"items": []})
    items = lib.get("items") or []

    have = {str(x.get("regCode") or "") for x in items}
    excl = excluded_regs()
    pool = list(np.get("items") or []) + list(np.get("established") or [])

    def eligible_day(p):
        """入库锚点：募集起始日 + 1 天（T+1），无募集日则回退成立日 + 1 天。"""
        base = p.get("raiseStart") or p.get("establish") or ""
        if not base:
            return ""
        try:
            return (datetime.strptime(base, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        except ValueError:
            return ""

    cand, seen = [], set()
    for p in pool:
        reg = str(p.get("regCode") or "").strip()
        day = eligible_day(p)  # T+1 生效日
        if not reg or reg in have or reg in seen or reg in excl:
            continue
        if not day or day > a.today or (p.get("raiseStart") or p.get("establish") or "") < LIB_START:
            continue
        seen.add(reg)
        cand.append(p)
    cand.sort(key=lambda p: eligible_day(p))
    cand = cand[: a.max_new]
    print("待并入产品库 %d 只（募集起始日 T+1 <= %s）" % (len(cand), a.today), flush=True)

    added = 0
    for i, p in enumerate(cand, 1):
        print("[%d/%d] %s %s" % (i, len(cand), p["regCode"], (p.get("short") or "")[:24]), flush=True)
        rows = [] if a.no_nav else fetch_nav(p["regCode"], product=p)
        items.append(to_item(p, rows))
        added += 1
        print("  %s" % ("净值 %d 条" % len(rows) if rows else "暂无净值，先占位入库"), flush=True)
        save(items)
        if not a.no_nav:
            time.sleep(a.gap)

    # 2026-12-10 E181：成立日净值「入库即打底」，根治时序错位。
    # 原打底只在 nav_holdings_t1 净值攻坚步骤（早于本步骤）跑一次，当天成立当天入库的
    # 新品（如交银灵动慧利日开56号 14 天 Z7000926002227）入库时打底早已跑完，只能等
    # 次日才补 1.0。这里在并入后立即复用同一打底函数（同源幂等、已有序列一律跳过），
    # 让当天成立的新品入库即有成立日 1.0，源端真实首点仍由两段式覆盖机制接续修正。
    try:
        from nav_holdings_t1 import apply_inception_seeds
        seeded = apply_inception_seeds(items, a.today)
        if seeded:
            save(items)
            print("  成立日打底 %d 只（入库即打底，无需等次日攻坚）" % seeded, flush=True)
    except Exception as exc:
        print("  成立日打底跳过：%s" % str(exc)[:120], flush=True)

    # 为已入库但净值不足 2 条的占位产品补抓；同时轮换刷新净值日期落后的产品
    asof = max((x.get("latestDate") or "") for x in items) if items else ""
    try:
        cutoff = (datetime.strptime(asof, "%Y-%m-%d") - timedelta(days=3)).strftime("%Y-%m-%d")
    except ValueError:
        cutoff = asof
    pending = [x for x in items if len(x.get("nav") or []) < 2]
    stale = [x for x in items if len(x.get("nav") or []) >= 2 and (x.get("latestDate") or "") < cutoff]
    stale.sort(key=lambda x: x.get("latestDate") or "")
    queue = []
    while (pending or stale) and len(queue) < a.max_pending:
        if pending:
            queue.append(pending.pop(0))
        if stale and len(queue) < a.max_pending:
            queue.append(stale.pop(0))
    pending = queue
    if pending and not a.no_nav:
        print("待补/待刷新净值 %d 只" % len(pending), flush=True)
        for i, x in enumerate(pending, 1):
            print("[%d/%d] 补净值 %s" % (i, len(pending), x["regCode"]), flush=True)
            rows = fetch_nav(x["regCode"], product=x)
            # 2026-12-02：放宽为「≥1 条真实披露即可入账」——新品首发往往只有成立日 1 个点，
            # 旧的 ≥2 门槛会把真实首点挡在门外。过滤早于成立日的募集期 1.0 占位后再判断。
            inc = str(x.get("inception") or "")
            if inc:
                rows = [r for r in rows if str(r.get("date") or "") >= inc]
            cur_date = x.get("latestDate") or ""
            cur_nav = x.get("latestNav")
            newer = bool(rows) and (rows[-1]["date"] > cur_date
                                    or len(rows) > len(x.get("nav") or [])
                                    or (rows[-1]["date"] == cur_date and cur_nav
                                        and abs(float(rows[-1]["nav"]) - float(cur_nav)) > 1e-9))
            if newer:
                fresh = to_item(x, rows)
                x.update({k: fresh[k] for k in ("dates", "nav", "per10k", "latestDate", "latestNav")})
                x.pop("seedBase", None)  # 已换成真实披露序列，撤掉成立日打底标记
                if not x.get("risk") and fresh.get("risk"):
                    x["risk"] = fresh["risk"]
                save(items)
                print("  OK %d 条" % len(rows), flush=True)
            else:
                print("  仍无净值，下次再试", flush=True)
            time.sleep(a.gap)

    if not added and not pending:
        print("无需并入：新品预告中没有已成立且未入库的产品", flush=True)
        return 0
    print("完成：本次新并入 %d 只，产品库共 %d 只" % (added, len(items)), flush=True)
    if not getattr(a, "no_self_commit", False):
        commit_in_ci()
    return 0


if __name__ == "__main__":
    sys.exit(main())
