#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E212：NLC165 展示列表缺失产品的唯一 ECD 自动发现。

根因：NLC165 只是建行官网「净值列表」的展示子集（m=1: 7951 行 / m=2: 2584 行），
大量持仓产品整条不在列表里；若注册表又没有 ECD，旧查漏会把「没查到」误判为
「源端真滞后」。NLC164 按 ECD 查单产品历史时返回 Fnd_Nm，可按编码段反查产品全名。

本脚本只对「未绑定唯一 ECD + 库内净值滞后」的产品执行：
  1. 按 daily/ecd_patterns.json 生成候选 ECD（机构/日期前缀 +  serial）；
  2. 并发查 NLC164，取回 Fnd_Nm 与历史净值；
  3. 名称/身份核 + 至少 2 个重叠日期逐点一致，才认定为同一产品；
  4. 唯一命中才写 daily/ecd_registry.json；多命中一律拒绝，避免串份额。
已扫过的 (登记编码, 编码前缀) 写入 daily/ecd_discovery_state.json，后续不再重复扫。

E227（2026-12-15）：产品库内所有已成立产品都应绑定有效 ECD。原脚本只扫
「未绑定且滞后」的产品，已到 T-1 的产品永远不被审计；新增 --all-products，
把所有未绑定产品都纳入编码段发现（同样严格要求唯一命中+历史重叠核）。

用法：
    python daily/ecd_discover.py                 # 扫描未绑定且滞后的产品
    python daily/ecd_discover.py --all-products  # E227：扫描全部未绑定产品
    python daily/ecd_discover.py --dry-run       # 只报告，不写注册表
    python daily/ecd_discover.py --limit-products 3 --workers 16
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import islice
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import nav_holdings_t1 as nh  # noqa: E402
from sources import ccb  # noqa: E402

CN = timezone(timedelta(hours=8))
PATTERNS = os.path.join(HERE, "ecd_patterns.json")
REGISTRY = os.path.join(HERE, "ecd_registry.json")
STATE = os.path.join(HERE, "ecd_discovery_state.json")
LIB_JS = os.path.join(ROOT, "assets", "library.js")


def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def make_clients(n):
    clients = []
    for _ in range(n):
        c = ccb._Client()
        c.init()
        clients.append(c)
    return clients


def query(client, ecd, mkt, sale, start, end):
    """返回 (Fnd_Nm, [(date,nav),...])；失败返回 (None,[])。"""
    params = {**ccb.COMMON, "TXCODE": "NLC164", "PD_Grp_ECD": "40",
              "Ctrl_Ind_Cgy": "09", "IvsmPd_ECD": ecd,
              "Txn_Mkt_ID": mkt, "FndCo_Agnc_Sale_InsID": sale,
              "SrtDt": start.replace("-", ""), "TmDt": end.replace("-", ""),
              "REC_IN_PAGE": "1000", "PAGE_JUMP": "1"}
    for attempt in range(2):
        try:
            r = client.session.get(ccb.BASE, params=params, timeout=20)
            text = r.text.strip()
            if text.startswith("<") or "交易失败" in text[:200]:
                raise RuntimeError("CCB error page")
            d = r.json()
            if str(d.get("SUCCESS")).lower() != "true":
                return None, []
            rows = []
            for item in d.get("Index_Group") or []:
                raw = str(item.get("Qtn_Dt") or "")
                val = item.get("Exp_YldRto")
                if len(raw) == 8 and val not in ("", None):
                    rows.append(("%s-%s-%s" % (raw[:4], raw[4:6], raw[6:]), float(val)))
            rows.sort()
            return str(d.get("Fnd_Nm") or ""), rows
        except Exception:
            if attempt == 0:
                try:
                    client.init()
                except Exception:
                    return None, []
            else:
                return None, []
    return None, []


def ecd_candidates(cfg, prefix):
    lo, hi = int(cfg.get("serial_from", 0)), int(cfg.get("serial_to", 10000))
    for serial in range(lo, hi):
        if cfg.get("templates"):
            for tpl in cfg["templates"]:
                for share in cfg.get("shares") or [""]:
                    try:
                        ecd = tpl.format(prefix=prefix, serial=serial, share=share)
                    except (KeyError, IndexError):
                        continue
                    # E288/E289：不限发行机构，所有发行机构 B 份额私行专属自动剔除
                    if not nh.is_private_share_ecd(ecd):
                        yield ecd
        else:
            try:
                ecd = cfg["template"].format(prefix=prefix, serial=serial)
            except (KeyError, IndexError):
                continue
            if not nh.is_private_share_ecd(ecd):
                yield ecd


def product_no(text):
    m = re.search(r"(\d+)\s*号", str(text or ""))
    return m.group(1) if m else ""


def org_token(org):
    for k in ("浦银理财", "光大理财", "建信理财", "中银理财", "招银理财", "交银理财",
              "中邮理财", "民生理财", "信银理财", "兴银理财", "华夏理财", "贝莱德建信"):
        if k in str(org or ""):
            return k
    return ""


def name_matches(x, src_name):
    """名称/身份核；对「最短持有期」与「最短持有N天」写法差异用编号+机构兜底。"""
    if not src_name:
        return False
    n1, n2 = nh.name_key(x.get("name") or x.get("short")), nh.name_key(src_name)
    if n1 and n1 == n2:
        return True
    if nh.identity_key(x.get("name")) == nh.identity_key(src_name):
        return True
    no = product_no(x.get("short")) or product_no(x.get("name"))
    tok = org_token(x.get("org") or x.get("orgShort")) or org_token(x.get("name"))
    return bool(no and tok and no in src_name and tok in src_name)


def overlap_count(x, rows):
    """库内与源端重叠日期逐点一致数；至少 2 点才认同一产品。"""
    src = dict(rows)
    same, checked = 0, 0
    for d, v in zip(x.get("dates") or [], x.get("nav") or []):
        if d not in src:
            continue
        checked += 1
        if abs(float(v) - src[d]) < 5e-5:
            same += 1
        else:
            return 0
    return same if same >= 2 and checked >= 2 else 0


def discover(limit_products=0, workers=16, dry_run=False, start="2026-09-01",
             end=None, verbose=True, budget_seconds=90, all_products=False,
             orgs=None, max_candidates=300):
    end = end or datetime.now(CN).strftime("%Y-%m-%d")
    pat = load_json(PATTERNS, {}).get("institutions") or {}
    state = load_json(STATE, {"products": {}})
    state.setdefault("products", {})
    reg_obj = load_json(REGISTRY, {"bindings": {}})
    bindings = reg_obj.setdefault("bindings", {})
    bound_ecds = {str(v.get("ecd") or "") for v in bindings.values()}
    reg_map = {str(k): str(v.get("ecd") or "") for k, v in bindings.items() if v.get("ecd")}

    lib, _ = nh.load_js_var(LIB_JS, "PRODUCT_LIBRARY")
    alias = load_json(os.path.join(HERE, "reg_alias.json"), {"aliases": {}}).get("aliases") or {}
    cmap = load_json(os.path.join(HERE, "ccb_map.json"), {})
    ecd_reg = nh.load_ecd_registry()

    today = datetime.now(CN).date().isoformat()
    _t1 = None
    try:
        from nav_gap_autofix import target_info
        _, _t1, _ = target_info()
    except Exception:
        _t1 = today
    todo = []
    for x in lib.get("items") or []:
        reg = str(x.get("regCode") or "")
        if not reg or reg in reg_map or reg in alias or reg in cmap or ecd_reg.get(reg):
            continue
        # E227：--all-products 时不再按新鲜度过滤。已到 T-1 的产品同样需要绑定唯一源，
        # 否则前端正常但注册表缺 ECD，下一次名称写法变化就会漏抓。
        if not all_products and (x.get("latestDate") or "") >= (_t1 or today):
            continue
        # 没有至少2个历史点的产品（新发/未成立）无法做重叠验证，禁止扫描，
        # 避免每天为占位产品空跑数十万次请求。
        if len([v for v in (x.get("nav") or []) if v is not None]) < 2:
            continue
        org = str(x.get("orgShort") or x.get("org") or "")
        if not any(k in org for k in pat):
            continue
        if orgs and not any(org.startswith(w) for w in orgs):
            continue
        todo.append(x)
    if limit_products:
        todo = todo[:int(limit_products)]

    if not todo:
        if verbose:
            print("E212 无未绑定且滞后的产品需要发现 ECD", flush=True)
        return []

    clients = make_clients(max(1, min(int(workers), 32)))
    found = []
    for x in todo:
        reg = str(x.get("regCode") or "")
        org = str(x.get("orgShort") or x.get("org") or "")
        inst = next(k for k in pat if k in org)
        cfg = pat[inst]
        mkt, sale = cfg["mkt"], cfg.get("sale", "005")
        pstate = state["products"].setdefault(
            reg, {"done_prefixes": [], "bindings": [], "prefix_progress": {}})
        done = set(pstate.get("done_prefixes") or [])
        progress = pstate.setdefault("prefix_progress", {})
        product_start = time.time()
        for prefix in cfg.get("prefixes") or []:
            if prefix in done:
                continue
            if budget_seconds and time.time() - product_start > float(budget_seconds):
                if verbose:
                    print("    本轮时间预算 %.0fs 用尽，剩余编码段下轮继续" % float(budget_seconds), flush=True)
                break
            # E227：单个编码段最多 max_candidates 个候选。GDEW 这类 serial_to=10000
            # 的段曾单只跑 855s，把整条抓取链路拖死；改为分批推进、记录进度。
            offset = int(progress.get(prefix) or 0)
            ecds = list(islice(ecd_candidates(cfg, prefix), offset,
                               offset + int(max_candidates)))
            if not ecds:
                done.add(prefix)
                continue
            if verbose:
                print("  [ECD发现] %s %-18s 编码段 %s[%d+%d] ..." % (
                    reg, x.get("short", "")[:18], prefix, offset, len(ecds)), flush=True)
            t0 = time.time()
            hits = {}
            with ThreadPoolExecutor(max_workers=len(clients)) as ex:
                for ecd, (name, rows) in zip(ecds, ex.map(
                        lambda e: query(clients[abs(hash(e)) % len(clients)], e, mkt, sale, start, end), ecds)):
                    if name and name_matches(x, name):
                        ov = overlap_count(x, rows)
                        if ov:
                            hits[ecd] = {"name": name, "overlap": ov, "rows": rows}
            progress[prefix] = offset + len(ecds)
            if len(ecds) < int(max_candidates):
                done.add(prefix)  # 本批已到编码段末尾
            if len(hits) > 1:
                if verbose:
                    print("    ! 多命中 %d 个 ECD，拒绝绑定：%s" % (len(hits), list(hits)[:5]), flush=True)
                continue
            if not hits:
                if verbose:
                    print("    未命中（%.1fs）" % (time.time() - t0), flush=True)
                continue
            ecd, info = next(iter(hits.items()))
            if ecd in bound_ecds and bindings.get(reg, {}).get("ecd") != ecd:
                if verbose:
                    print("    ! ECD %s 已绑其他产品，拒绝" % ecd, flush=True)
                continue
            why = ("E227：NLC165展示列表缺失，NLC164编码段反查发现；源端名「%s」；"
                   "历史重叠 %d 点逐点一致" % (info["name"], info["overlap"]))
            if not dry_run:
                bindings[reg] = {
                    "ecd": ecd, "short": x.get("short"), "why": why,
                    "mkt": mkt, "sale": sale,
                    "sourceName": info["name"], "overlap": info["overlap"],
                    "discoveredAt": datetime.now(CN).strftime("%Y-%m-%d %H:%M"),
                }
                pstate.setdefault("bindings", []).append({
                    "ecd": ecd, "name": info["name"], "at": datetime.now(CN).strftime("%Y-%m-%d %H:%M")})
            found.append({"reg": reg, "short": x.get("short"), "ecd": ecd,
                          "name": info["name"], "overlap": info["overlap"]})
            done.add(prefix)
            if verbose:
                print("    [发现] %s -> %s  %s（重叠%d点）" % (reg, ecd, info["name"][:40], info["overlap"]), flush=True)
            break
        pstate["done_prefixes"] = sorted(done)
    if not dry_run and found:
        reg_obj["updated"] = datetime.now(CN).strftime("%Y-%m-%d")
        save_json(REGISTRY, reg_obj)
    save_json(STATE, state)
    if verbose:
        print("E212 发现并绑定 %d 条唯一源" % len(found), flush=True)
    return found


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="E212 NLC165缺失产品唯一ECD自动发现")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit-products", type=int, default=0)
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--start", default="2026-09-01")
    ap.add_argument("--end", default=None)
    ap.add_argument("--budget-seconds", type=float, default=90,
                    help="每只产品最多扫描秒数，默认90；剩余编码段下轮继续")
    ap.add_argument("--all-products", action="store_true",
                    help="E227：扫描全部未绑定产品，不再要求 latestDate < T-1")
    ap.add_argument("--org", default="", help="只跑指定机构前缀，逗号分隔（如 浦银,光大）")
    ap.add_argument("--max-candidates", type=int, default=300,
                    help="E227：每编码段每轮最多试探多少候选，默认300，防单只拖死全链路")
    a = ap.parse_args()
    orgs = [s.strip() for s in a.org.split(",") if s.strip()]
    discover(limit_products=a.limit_products, workers=a.workers, dry_run=a.dry_run,
             start=a.start, end=a.end, budget_seconds=a.budget_seconds,
             all_products=a.all_products, orgs=orgs,
             max_candidates=a.max_candidates)
