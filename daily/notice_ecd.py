#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E236（2026-12-16）：建行新品公告标题「销售代码」→ 建行 ECD 实时登记。

根因（2026-12-16 用户反馈「昨天没抓到这3个新品」）：
    建行新品公告（finance2/wealth.ccb.com 的 productnews/newsdetail）标题里
    就带销售代码，例如「（南极星）稳富7天持有期10号-CYQWFQQPZ7D10A-风险揭示书…」。
    旧链路只在**产品入库后**才由 E220/E227 走中银官网份额/编码段扫描补 ECD，
    新品预告阶段登记编码（regCode）与 ECD 之间没有桥，导致：
      ① 新品预告抓到了产品，但没有 ECD → 成立入库后查漏要重新发现，慢一拍；
      ② 若某轮新品抓取产物没落盘（如 12-15/16 的 CI），连产品都漏，
         更谈不上 ECD。
    用户定案：公告标题既有 ECD，应在**抓新品时**就匹配登记，无需等入库。

关键规律（与 E220 同源，实测 3/3 稳富新品 + 13/14 已知中银 ECD 符合）：
    建行 ECD = "ZY" + 公告标题销售代码 + 补零至 17 位。
    CYQWFQQPZ7D10A（14 位）→ ZYCYQWFQQPZ7D10A0（17 位，补 1 个 0）
    CYQWFQQPZ14D08A（15 位）→ ZYCYQWFQQPZ14D08A（17 位，不补）

安全纪律（绝不猜数，与 E212/E219/E220 一致）：
    - 只从中银官网体系（销售代码 CYQWF/CY 前缀 + 标题含「中银理财/南极星」）
      构造候选，不对其它机构套用 ZY 前缀；
    - 必须用 NLC164 按候选 ECD 取回真实历史/当日净值，取不到一律不登记；
    - 候选 ECD 已被其它 regCode 绑定一律拒绝（防串份额）；
    - 只写「新品库里登记编码未绑定」的产品，幂等可重复跑。

用法：
    from notice_ecd import register_from_notices
    added = register_from_notices(items)   # items = newproducts.json 的 items/established
    # 返回 [{"regCode","ecd",...}, ...]

CLI：
    python daily/notice_ecd.py            # 从 daily/newproducts.json 登记（实写注册表）
    python daily/notice_ecd.py --dry-run  # 只报告不写
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (HERE, ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import nav_holdings_t1 as nh  # noqa: E402

CN = timezone(timedelta(hours=8))
REGISTRY = os.path.join(HERE, "ecd_registry.json")
NEWPRODUCTS = os.path.join(HERE, "newproducts.json")
ECD_LEN = 17
MKT, SALE = "0Y3", "005"          # 中银理财在建行的 Txn_Mkt_ID / 销售机构

# 标题里的销售代码：-XXXXXXXXXX-（两段短横线之间，纯大写字母数字，10~20 位）
CODE_RE = re.compile(r"-([A-Z0-9]{10,20})-")
# 中银官网体系判定：标题/名称含中银理财或南极星，且销售代码以 CY 开头
BOC_HINT = re.compile(r"中银理财|南极星")
BOC_CODE = re.compile(r"^CY[A-Z0-9]+$")


def ecd_from_code(code):
    """ZY + 销售代码 + 补零到 17 位；仅返回长度恰为 17 的候选。"""
    if not code or not BOC_CODE.match(code):
        return ""
    base = "ZY" + code.strip().upper()
    if len(base) > ECD_LEN:
        return ""
    return base + "0" * (ECD_LEN - len(base))


def notice_code_of(title):
    """从公告/产品名里抽销售代码。"""
    m = CODE_RE.search(title or "")
    return m.group(1) if m else ""


def _nlc164_ok(ecd, start, end):
    """NLC164 实盘验证：取回历史最新点即认为该 ECD 存在对应产品。

    新品认购期净值=1.0 是真实打底值（E183/E202），不当占位过滤。
    """
    try:
        return nh.pull_nlc164_latest(ecd, MKT, SALE, start, end)
    except Exception:
        return None


def register_from_notices(items, dry_run=False, start=None, end=None):
    """扫描新品条目，把标题销售代码可推导且 NLC164 验证通过的登记到注册表。

    items: newproducts.json 的 items + established 列表；每条需含
           regCode/name（或 sourceName/title）。
    返回新增登记列表。
    """
    obj = json.load(open(REGISTRY, encoding="utf-8"))
    bindings = obj.setdefault("bindings", {})
    used = {str(v.get("ecd") or "") for k, v in bindings.items()}
    added = []
    now = datetime.now(CN).strftime("%Y-%m-%d %H:%M")
    today = datetime.now(CN).strftime("%Y-%m-%d")
    start = start or (datetime.now(CN) - timedelta(days=30)).strftime("%Y-%m-%d")
    end = end or today

    for it in items or []:
        reg = str(it.get("regCode") or "").strip()
        if not reg or reg in bindings:
            continue
        title = (it.get("sourceName") or it.get("noticeTitle") or
                 it.get("title") or it.get("name") or "")
        if not BOC_HINT.search(title):
            continue
        # 优先用抓取时存下的 noticeCode（E236 主链路），再回退从标题正则提取
        code = str(it.get("noticeCode") or "").strip() or notice_code_of(title)
        ecd = ecd_from_code(code)
        if not ecd or ecd in used:
            continue
        hit = _nlc164_ok(ecd, start, end)
        if not hit:
            print("  [E236] %s code=%s ECD=%s NLC164 无数据，跳过" % (reg, code, ecd))
            continue
        date, nav = hit
        rec = {
            "ecd": ecd, "short": it.get("short") or it.get("name") or "",
            "why": ("E236：建行新品公告标题销售代码 %s → 推导建行 ECD %s + "
                    "NLC164 实盘验证（%s 净值 %.6f）；无需等入库" % (code, ecd, date, nav)),
            "mkt": MKT, "sale": SALE, "sourceName": title,
            "noticeCode": code, "overlap": 1, "discoveredAt": now,
            "via": "notice_ecd", "verifiedDate": date, "verifiedNav": nav,
        }
        if dry_run:
            print("  [E236][dry-run] 可登记 %s → %s（NLC164 %s %.6f）" % (reg, ecd, date, nav))
        else:
            bindings[reg] = rec
            used.add(ecd)
        added.append(dict(regCode=reg, **rec))

    if added and not dry_run:
        obj["updated"] = datetime.now(CN).strftime("%Y-%m-%d")
        tmp = REGISTRY + ".tmp"
        json.dump(obj, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        os.replace(tmp, REGISTRY)
    return added


def main():
    ap = argparse.ArgumentParser(description="E236 新品公告标题→建行ECD登记")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    d = json.load(open(NEWPRODUCTS, encoding="utf-8"))
    items = list(d.get("items") or []) + list(d.get("established") or [])
    print("== E236 扫描新品库 %d 条（asOf %s）" % (len(items), d.get("asOf")))
    added = register_from_notices(items, dry_run=a.dry_run)
    print("完成：新增登记 %d 条" % len(added))
    for x in added:
        print("  + %s → %s (%s)" % (x["regCode"], x["ecd"], x.get("short", "")[:24]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
