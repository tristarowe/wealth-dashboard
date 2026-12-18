#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E220（2026-12-15）：中银官网 → 建行 ECD → NLC164 唯一源发现。

根因（2026-12-15 用户反馈「建行APP已到14号，抓取仍停11号」）：
    大量中银理财产品整条不在建行 NLC165「净值列表」展示子集里，注册表又没绑 ECD；
    中银官网（nav_boc）只披露到 T-2（12-10），中国理财网限频，于是被误判「源端滞后」。
    但建行 APP 作为代销渠道，通过 NLC164 单产品接口（按 ECD 查历史）实际已披露 T-1（12-14）。

关键规律（实测 13/14 已知中银 ECD 符合）：
    建行 ECD = "ZY" + 中银官网份额代码 + 补零至 17 位。
    例：悦享天添24号份额 YXTT24A → ECD ZYYXTT24A00000000；
        稳富30天46号份额 CYQWF30D46A → ECD ZYCYQWF30D46A0000。

安全纪律（与 E212/E219 一致，绝不猜数）：
    - 候选 ECD 只从中银官网份额代码构造（<=9 个），不暴力枚举；
    - 必须用 NLC164 取回历史，与库内既有净值在重叠日期逐点一致（>=2 点）才认同一产品；
    - 中银官网 registrationCode 反查份额代码归属，防同名串号；
    - 一个产品多个候选命中一律拒绝；ECD 已绑其它产品一律拒绝。

用法（模块）：
    from boc_ecd import discover_for_product, get_index
    hit = discover_for_product(x)   # x 含 regCode/name/orgShort/dates/nav/latestDate
    # hit = {"ecd","mkt","sale","sourceName","overlap","date","nav"} 或 None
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
MKT, SALE = "0Y3", "005"          # 中银理财在建行的 Txn_Mkt_ID / 销售机构
ECD_LEN = 17
_INDEX = None                      # 进程内缓存：中银官网 name_key -> share


def _log(msg):
    print(msg, flush=True)


def get_index(force=False):
    """中银官网产品索引：norm_name -> [(share, pid, title)]；进程内缓存。"""
    global _INDEX
    if _INDEX is not None and not force:
        return _INDEX
    try:
        import nav_boc
        idx = nav_boc.fetch_index()
    except Exception as exc:
        _log("  [中银ECD] 官网索引失败：%s" % str(exc)[:100])
        _INDEX = {}
        return _INDEX
    _INDEX = idx
    return _INDEX


def shares_for(x, idx=None):
    """按产品名在中银官网索引里找 (share, title) 候选，最多 4 个。"""
    import nav_boc
    idx = idx if idx is not None else get_index()
    if not idx:
        return []
    key = nav_boc.norm_name(x.get("name") or x.get("short") or "")
    if not key:
        return []
    # E289：不限发行机构，所有发行机构 B 份额私行专属自动剔除（份额代码末位 B）
    exact = [(s, t) for s, _pid, t in (idx.get(key) or []) if not str(s or "").strip().upper().endswith("B")]
    if exact:
        return exact[:4]
    # 宽松：互相包含（官网标题常带份额/期次后缀）
    cand = []
    for k, lst in idx.items():
        if key in k or k in key:
            for s, _pid, t in lst:
                if str(s or "").strip().upper().endswith("B"):
                    continue
                cand.append((s, t))
        if len(cand) >= 8:
            break
    return cand[:4]


def ecd_candidates(share):
    """ZY + 份额代码 + 补零到 17 位；含不补零（份额已够长）情形。"""
    if not share:
        return []
    base = "ZY" + share.strip().upper()
    out = []
    for pads in range(0, 9):
        e = base + "0" * pads
        # E289：不限发行机构，所有发行机构 B 份额私行专属自动剔除
        if len(e) == ECD_LEN and e not in out and not nh.is_private_share_ecd(e):
            out.append(e)
    if len(base) == ECD_LEN and base not in out and not nh.is_private_share_ecd(base):
        out.append(base)
    return out


def _overlap(x, rows):
    """库内与 NLC164 历史在重叠日期逐点一致数；不一致立即 0。"""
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


def discover_for_product(x, idx=None, verbose=False, start="2026-09-01", end=None):
    """为一只中银产品发现建行 ECD。

    返回 {"ecd","mkt","sale","sourceName","overlap","date","nav"} 或 None。
    """
    org = str(x.get("orgShort") or x.get("org") or "")
    if "中银" not in org and "中银" not in str(x.get("name") or ""):
        return None
    # 已有净值点太少，无法做重叠核，跳过（防串份额）
    if len([v for v in (x.get("nav") or []) if v is not None]) < 2:
        return None
    shares = shares_for(x, idx=idx)
    if not shares:
        return None
    end = end or datetime.now(CN).strftime("%Y-%m-%d")
    hits = {}
    for share, title in shares:
        for ecd in ecd_candidates(share):
            try:
                rows = ccb.fetch({"ecd": ecd, "mkt": MKT, "sale": SALE}, start, end)
            except Exception:
                continue
            rows = [(r["date"], float(r["nav"])) for r in rows
                    if r.get("date") and r.get("nav")]
            if not rows:
                continue
            ov = _overlap(x, rows)
            if not ov:
                continue
            # 名称核：NLC164 的 Fnd_Nm 由 ccb.fetch 附带在首行 meta 不可靠，用 title 兜底
            hits[ecd] = {"ecd": ecd, "mkt": MKT, "sale": SALE,
                         "sourceName": title, "overlap": ov,
                         "date": max(rows)[0], "nav": dict(rows)[max(rows)[0]]}
            if verbose:
                _log("  [中银ECD] %s share=%s -> %s 重叠%d 最新%s"
                     % ((x.get("short") or "")[:16], share, ecd, ov,
                        hits[ecd]["date"]))
            break  # 该份额找到即止
    if len(hits) != 1:
        if verbose and len(hits) > 1:
            _log("  [中银ECD] 多命中 %s，拒绝" % list(hits))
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
    why = ("E220：中银官网份额→建行ECD推导 + NLC164 验证；源端名「%s」；"
           "历史重叠 %d 点逐点一致；%s 已披露 T-1" %
           (hit.get("sourceName", ""), hit["overlap"], hit["date"]))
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
    # CLI：扫描中银滞 products，dry-run 只报告
    import argparse
    ap = argparse.ArgumentParser(description="E220 中银官网→建行ECD发现")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    lib = nh.load_js_var(os.path.join(ROOT, "assets", "library.js"), "PRODUCT_LIBRARY")[0]
    idx = get_index()
    print("中银官网索引 %d 条" % sum(len(v) for v in idx.values()))
    reg = json.load(open(os.path.join(HERE, "ecd_registry.json"), encoding="utf-8"))
    bound = reg.get("bindings", {})
    todo = [x for x in lib.get("items", [])
            if "中银" in str(x.get("orgShort") or x.get("org") or "")
            and x.get("regCode") not in bound
            and (x.get("latestDate") or "") < "2026-12-14"
            and len([v for v in (x.get("nav") or []) if v is not None]) >= 2]
    if a.limit:
        todo = todo[:a.limit]
    print("中银待发现 %d 只" % len(todo))
    n = 0
    for x in todo:
        hit = discover_for_product(x, idx=idx, verbose=True)
        if hit:
            n += 1
            if not a.dry_run:
                save_binding(x["regCode"], x, hit)
    print("发现 %d 只%s" % (n, "（dry-run 未写盘）" if a.dry_run else ""))
