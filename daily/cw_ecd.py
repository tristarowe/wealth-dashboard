#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E222（2026-12-15）：（仅手动/离线，不进每日热路径；E284）中国理财网份额码 → 建行 ECD → NLC164 唯一源发现。

根因（2026-12-15 用户反馈「招银招睿添利日开30号/25号建行APP已14号却取不到」）：
    招银等理财子的产品整条不在建行 NLC165「净值列表」展示子集里，注册表没绑 ECD；
    查漏脚本走中国理财网兜底时又被限频（cwPending），标记「待下轮重试」但从未真正
    重试 → 每天停在 12-11。用户判断正确：建行 APP（NLC164）其实已披露 T-1。

关键规律（E222 实测）：
    中国理财网产品主档返回份额代码（如招银 30 号 share=132173A、25 号 share=132152A），
    建行代销 ECD = "ZY" + 份额代码 + 补零至 17 位（与 E220 中银规律同构）：
        132173A → ZY132173A00000000（招睿添利日开30号，NLC164 12-14=1.0013）
        132152A → ZY132152A00000000（招睿添利日开25号，NLC164 12-14=1.0115）
    份额字母必须锁定：25号B份额 ZY132152B00000000 历史 81 点不符，A 份额 92 点全一致。

与 E220 的分工：
    - E220 boc_ecd：份额来自【中银官网】nav_boc.fetch_index()
    - E222 cw_ecd ：份额来自【中国理财网】nav_bulk.product_meta().share
    - 两者产出同构 ECD，都走 NLC164 取净值，都用严格重叠核防串份额。

安全纪律（与 E212/E219/E220 一致，绝不猜数）：
    - 候选 ECD 只从理财网份额代码构造（<=9 个），不暴力枚举；
    - 必须用 NLC164 取回历史，与库内既有净值在重叠日期逐点一致（>=2 点）才认同；
    - 多份额命中一律拒绝（除非仅一个份额重叠核通过）；ECD 已绑其它产品一律拒绝；
    - 理财网份额查询失败（限频/验证）只标记待重试，绝不据此断言源端无更新。

用法（模块）：
    from cw_ecd import discover_for_product
    hit = discover_for_product(x)   # x 含 regCode/name/orgShort/dates/nav/latestDate
    # hit = {"ecd","mkt","sale","sourceName","overlap","date","nav","share"} 或 None
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (HERE, ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import nav_holdings_t1 as nh  # noqa: E402
from sources import ccb  # noqa: E402

CN = timezone(timedelta(hours=8))
ECD_LEN = 17
# 机构 → 建行 Txn_Mkt_ID（NLC164 市场代码）。招银 0ZY1，其余按机构众数/注册表推断。
MKT_BY_ORG = {
    "招银理财": "0ZY1",
    "中银理财": "0Y3",
    "浦银理财": "066",
    "光大理财": "0EW",
    "信银理财": "0YZX",
    "建信理财": "0JH",
    "交银理财": "0Y88",
    "中邮理财": "0PWM",
    "农银理财": "0AB",
    "兴银理财": "0CZ",
    "民生理财": "0MS",
}
SALE = "005"
# 进程内缓存：regCode -> share（理财网主档），避免一轮内重复查询触发限频
_SHARE_CACHE = {}


def _log(msg):
    print(msg, flush=True)


def mkt_for(x):
    org = str(x.get("orgShort") or x.get("org") or "")
    for k, v in MKT_BY_ORG.items():
        if k in org:
            return v
    return ""


def share_for(reg, delay=0):
    """从中国理财网产品主档取份额代码。失败返回 ''（只标记，不断言源端无更新）。"""
    if reg in _SHARE_CACHE:
        return _SHARE_CACHE[reg]
    share = ""
    try:
        import nav_bulk
        _meta = nav_bulk.product_meta(reg)
        share = str((_meta or {}).get("share") or "").strip()
    except Exception as exc:
        _log("  [理财网ECD] %s 份额查询失败：%s（待重试，不判源端滞后）" %
             (reg, str(exc)[:80]))
    _SHARE_CACHE[reg] = share
    if delay:
        time.sleep(delay)
    return share


def ecd_candidates(share):
    """ZY + 份额代码 + 补零到 17 位；含不补零（份额已够长）情形。"""
    if not share:
        return []
    base = "ZY" + share.strip().upper()
    out = []
    for pads in range(0, 10):
        e = base + "0" * pads
        # E289：不限发行机构，所有发行机构 B 份额私行专属自动剔除
        if len(e) == ECD_LEN and e not in out and not nh.is_private_share_ecd(e):
            out.append(e)
    if len(base) == ECD_LEN and base not in out and not nh.is_private_share_ecd(base):
        out.append(base)
    return out


def _overlap(x, rows):
    """库内与 NLC164 历史在重叠日期逐点一致数；出现不一致立即 0。"""
    src = dict(rows)
    same = checked = 0
    for d, v in zip(x.get("dates") or [], x.get("nav") or []):
        if d not in src:
            continue
        checked += 1
        try:
            if abs(float(v) - float(src[d])) < 5e-5:
                same += 1
            else:
                return 0
        except (TypeError, ValueError):
            return 0
    return same if same >= 2 and checked >= 2 else 0


def discover_for_product(x, share=None, mkt=None, verbose=False,
                         start="2026-07-01", end=None):
    """为一只产品发现建行 ECD（份额来自理财网主档）。

    返回 {"ecd","mkt","sale","sourceName","overlap","date","nav","share"} 或 None。
    """
    reg = str(x.get("regCode") or "")
    if not reg:
        return None
    # 已有净值点太少，无法做重叠核，跳过（防串份额）
    if len([v for v in (x.get("nav") or []) if v is not None]) < 2:
        return None
    sh = share or share_for(reg)
    if not sh:
        return None
    mk = mkt or mkt_for(x)
    if not mk:
        return None
    end = end or datetime.now(CN).strftime("%Y-%m-%d")
    hits = {}
    for ecd in ecd_candidates(sh):
        try:
            rows = ccb.fetch({"ecd": ecd, "mkt": mk, "sale": SALE}, start, end)
        except Exception:
            continue
        rows = [(r["date"], float(r["nav"])) for r in rows
                if r.get("date") and r.get("nav")]
        if not rows:
            continue
        ov = _overlap(x, rows)
        if not ov:
            continue
        latest = max(rows)
        hits[ecd] = {"ecd": ecd, "mkt": mk, "sale": SALE,
                     "sourceName": "建行NLC164·%s" % sh, "overlap": ov,
                     "date": latest[0], "nav": dict(rows)[latest[0]], "share": sh}
        if verbose:
            _log("  [理财网ECD] %s share=%s -> %s 重叠%d 最新%s" %
                 ((x.get("short") or "")[:16], sh, ecd, ov, latest[0]))
        break  # 该份额找到即止（同一 share 的补零候选只会有一个命中）
    if len(hits) != 1:
        if verbose and len(hits) > 1:
            _log("  [理财网ECD] 多命中 %s，拒绝" % list(hits))
        return None
    return next(iter(hits.values()))


def save_binding(reg, x, hit):
    """把发现的 ECD 写入 ecd_registry.json（唯一命中 + 未占用才写）。"""
    path = os.path.join(HERE, "ecd_registry.json")
    obj = json.load(open(path, encoding="utf-8"))
    bindings = obj.setdefault("bindings", {})
    ecd = hit["ecd"]
    used = {str(v.get("ecd") or "") for k, v in bindings.items() if k != reg}
    if ecd in used:
        return False
    why = ("E222：中国理财网份额码(%s)→建行ECD(ZY+share)推导 + NLC164 严格重叠核(%d点全一致)；"
           "%s 已披露 T-1" % (hit.get("share", ""), hit["overlap"], hit["date"]))
    bindings[reg] = {
        "ecd": ecd, "short": x.get("short"), "why": why,
        "mkt": hit["mkt"], "sale": hit["sale"],
        "sourceName": hit.get("sourceName", ""), "overlap": hit["overlap"],
        "discoveredAt": datetime.now(CN).strftime("%Y-%m-%d %H:%M"),
    }
    obj["updated"] = datetime.now(CN).strftime("%Y-%m-%d")
    tmp = path + ".tmp"
    json.dump(obj, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return True


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="E222 理财网份额→建行ECD发现")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0, help="最多处理几只（0=不限）")
    ap.add_argument("--delay", type=float, default=1.2, help="理财网份额查询间隔秒")
    ap.add_argument("--org", default="", help="只处理机构名含该字号的产品")
    a = ap.parse_args()
    lib = nh.load_js_var(os.path.join(ROOT, "assets", "library.js"), "PRODUCT_LIBRARY")[0]
    reg = json.load(open(os.path.join(HERE, "ecd_registry.json"), encoding="utf-8"))
    bound = reg.get("bindings", {})
    todo = [x for x in lib.get("items", [])
            if x.get("regCode") not in bound
            and (x.get("latestDate") or "") < "2026-12-14"
            and mkt_for(x)
            and len([v for v in (x.get("nav") or []) if v is not None]) >= 2]
    if a.org:
        todo = [x for x in todo if a.org in str(x.get("orgShort") or x.get("org") or "")]
    if a.limit:
        todo = todo[:a.limit]
    print("E222 待发现 %d 只（机构过滤=%s）" % (len(todo), a.org or "全部"), flush=True)
    n = 0
    for x in todo:
        sh = share_for(x["regCode"], delay=a.delay)
        hit = discover_for_product(x, share=sh, verbose=True)
        if hit:
            n += 1
            if not a.dry_run:
                save_binding(x["regCode"], x, hit)
                print("  [绑定] %s -> %s" % (x["regCode"], hit["ecd"]), flush=True)
    print("E222 发现 %d 只%s" % (n, "（dry-run 未写盘）" if a.dry_run else ""), flush=True)
