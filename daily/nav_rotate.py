"""非建信产品：按最旧净值优先轮换补抓（中国理财网限频，单次少量）。

用法：python daily/nav_rotate.py --limit 5
说明：每轮只挑净值落后于产品库整体最新日（空净值排最后），抓完即停；
      连续 2 次触发人机验证则提前结束，把额度留给下一轮。
      配合 hourly 工作流，约 24 轮可覆盖产品库全部非建信产品。
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import nav_boc  # noqa: E402
import nav_bulk  # noqa: E402
import promote_newproducts as promo  # noqa: E402


def commit(files, message):
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("NAV_NO_COMMIT") == "1":
        return
    subprocess.run(["git", "add"] + files, check=False, timeout=120)
    diff = subprocess.run(["git", "diff", "--cached", "--quiet"], check=False)
    if diff.returncode == 0:
        return
    subprocess.run(["git", "-c", "user.name=github-actions[bot]",
                    "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                    "commit", "-m", message], check=False, timeout=120)
    ident = ["git", "-c", "user.name=github-actions[bot]",
             "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com"]
    for _ in range(3):
        subprocess.run(ident + ["pull", "--rebase", "--autostash", "origin", "main"],
                       check=False, timeout=120)
        if subprocess.run(ident + ["push", "origin", "HEAD:main"],
                          check=False, timeout=180).returncode == 0:
            return
        time.sleep(5)


def holding_codes():
    """真实持仓产品的登记编码集合。

    来源 = 交易记录里所有 pid（含已清仓外的全部历史持仓）对应的 regCode，
    覆盖 assets/data.js 与 assets/library.js。旧版只读 data.js 的 4 只，
    漏掉了产品库里的大量持仓，导致中国理财网轮换没优先补它们。
    """
    codes = set()
    tx_js = os.path.join(ROOT, "assets", "transactions.js")
    pids = set()
    if os.path.exists(tx_js):
        try:
            tx = json.loads(re.search(
                r"window\.TRANSACTIONS\s*=\s*(\{.*\})\s*;?\s*$",
                open(tx_js, encoding="utf-8").read(), re.S).group(1))
            pids = set(it["pid"] for it in tx.get("items", []))
        except Exception:
            pids = set()
    # pid -> regCode：按 JSON 解析 data.js + library.js（比正则稳，紧凑/缩进两种都能读）
    def js_items(path, var):
        txt = open(path, encoding="utf-8", errors="ignore").read()
        m = re.search(r"window\.%s\s*=\s*(\{.*\})\s*;?\s*$" % re.escape(var), txt, re.S)
        if not m:
            return []
        try:
            obj = json.loads(m.group(1))
        except Exception:
            return []
        return obj.get("items") or obj.get("products") or []

    reg_by_pid = {}
    reg_by_pid.update({x.get("id"): x.get("regCode") for x in
                       js_items(os.path.join(ROOT, "assets", "data.js"), "REPORT_DATA") if x.get("regCode")})
    reg_by_pid.update({x.get("id"): x.get("regCode") for x in
                       js_items(os.path.join(ROOT, "assets", "library.js"), "PRODUCT_LIBRARY") if x.get("regCode")})
    # E182：新品预告期以 np:Z7 作临时 id（与前端 canonicalPidById 同源），
    # 入库后交易记录里的 pid 仍是 np:+登记编码，而库里 id 是 LZ+登记编码，
    # 直接按 id 查必然落空（曾致浦银177A/稳富9号持仓永远进不了优先补抓名单）。
    # 按登记编码归一：np: 前缀剥掉后即为 regCode。
    reg_codes = set(x.get("regCode") for x in
                    js_items(os.path.join(ROOT, "assets", "library.js"), "PRODUCT_LIBRARY")
                    if x.get("regCode"))
    reg_codes.update(x.get("regCode") for x in
                     js_items(os.path.join(ROOT, "assets", "data.js"), "REPORT_DATA")
                     if x.get("regCode"))
    for pid in pids:
        if pid in reg_by_pid:
            codes.add(reg_by_pid[pid])
        elif isinstance(pid, str) and pid.startswith("np:"):
            reg = pid[3:]
            if reg in reg_codes:
                codes.add(reg)
    # 兜底：至少保留 data.js 里的产品（旧行为），即使交易记录解析失败
    data_js = os.path.join(ROOT, "assets", "data.js")
    if os.path.exists(data_js):
        codes.update(re.findall(r'"regCode"\s*:\s*"([^"]+)"',
                                open(data_js, encoding="utf-8", errors="ignore").read()))
    return codes


# 已有官网直连源的机构：建信（nav_official）、中银（nav_boc）、
# 农银/信银/兴银（nav_sites，2026-11-22 第一批）、民生（nav_sites，2026-11-23 第二批）。
# 这些产品不再占用中国理财网的限频额度，轮换把配额留给没有官网源的产品。
OFFICIAL_ORGS = ("建信", "中银", "农银", "信银", "兴银", "民生")


def main():
    ap = argparse.ArgumentParser(description="非建信产品净值轮换补抓")
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--gap", type=float, default=2.0)
    ap.add_argument("--prefer", choices=["auto", "empty", "lag"], default="auto",
                    help="优先补无净值的新品(empty)还是落后产品(lag)")
    ap.add_argument("--retry-days", type=int, default=3,
                    help="无净值产品抓空后多少天内不再重试，避免浪费限频额度")
    ap.add_argument("--allow-cw", action="store_true",
                    help="E284：手动启用中国理财网轮换（默认停用，仅应急）")
    a = ap.parse_args()

    # 中银官网接口免登录、不限频，先补中银，省下中国理财网的限频额度
    boc_ok = 0
    try:
        boc_ok = nav_boc.run(limit=20, delay=0.8)
    except Exception as exc:
        print("中银官网补抓跳过：%s" % str(exc)[:120], flush=True)

    if not a.allow_cw:
        print("E284：默认停用中国理财网轮换（--allow-cw 可手动应急），仅保留中银官网补抓", flush=True)
        if boc_ok:
            try:
                import sync_nav_data
                sync_nav_data.sync_files(write=True)
            except Exception as exc:
                print("data.js 净值同步跳过：%s" % str(exc)[:120], flush=True)
            commit([promo.LIB_JS, promo.LIB_JSON], "data: 中银官网补抓净值")
        return 0

    lib = promo.load_json(promo.LIB_JSON, {"items": []})
    items = lib.get("items") or []
    pool = [x for x in items
            if not (x.get("orgShort") or "").startswith(OFFICIAL_ORGS)]
    # 以产品库整体最新净值日为基准：只补落后的，尚无净值的排最后，避免浪费限频额度
    asof = max((x.get("latestDate") or "") for x in items) or ""
    today = datetime.now().strftime("%Y-%m-%d")
    lag = [x for x in pool if (x.get("latestDate") or "") and x["latestDate"] < asof
           and (x.get("navTried") or "") < today]
    lag.sort(key=lambda x: x["latestDate"])
    cutoff = (datetime.now() - timedelta(days=a.retry_days)).strftime("%Y-%m-%d")
    # 无净值的按成立日倒序（新品优先），排除近期抓空过的
    empty = [x for x in pool if not (x.get("latestDate") or "")
             and (x.get("navTried") or "") < cutoff]
    empty.sort(key=lambda x: x.get("inception") or "", reverse=True)
    # 持仓产品最先抓：净值直接影响盈亏与当日收益，其余额度再轮换
    holds = holding_codes()
    holding = [x for x in pool if x.get("regCode") in holds
               and (x.get("latestDate") or "") < asof
               and (x.get("navTried") or "") < today]
    holding.sort(key=lambda x: x.get("latestDate") or "")
    rest = [x for x in (empty + lag if a.prefer == "empty" else lag + empty)
            if x.get("regCode") not in holds]
    todo = (holding + rest)[: a.limit]
    print("本轮 %d 只（持仓 %d 只优先，落后 %d 只，无净值 %d 只，基准 %s，优先 %s）"
          % (len(todo), len(holding), len(lag), len(empty), asof, a.prefer), flush=True)

    ok, blocked = 0, 0
    for i, x in enumerate(todo, 1):
        print("[%d/%d] %s %s" % (i, len(todo), x["regCode"], (x.get("short") or "")[:20]), flush=True)
        try:
            rows, meta = nav_bulk.fetch(x["regCode"])
        except Exception as exc:
            msg = str(exc)
            print("  失败：%s" % msg[:80], flush=True)
            blocked = blocked + 1 if "验证" in msg else blocked
            if blocked >= 2:
                print("  连续触发人机验证，提前结束", flush=True)
                break
            continue
        blocked = 0
        if meta.get("risk") and not x.get("risk"):
            x["risk"] = meta["risk"]
        old = x.get("latestDate") or ""
        if len(rows) >= 2 and (rows[-1]["date"] > old or len(rows) > len(x.get("nav") or [])):
            fresh = promo.to_item(x, rows)
            x.update({k: fresh[k] for k in ("dates", "nav", "per10k", "latestDate", "latestNav")})
            ok += 1
            print("  OK %d 条，最新 %s" % (len(rows), x["latestDate"]), flush=True)
        else:
            # 今日已抓过且无新净值：当天不再重复占用额度（抓空的新品另按 retry-days 冷却）
            x["navTried"] = today
            print("  仍无新净值", flush=True)
        if a.gap:
            time.sleep(a.gap)

    promo.save(items)
    # 按 regCode 把 library 较新净值同步回填 data.js，避免持仓底稿落后于产品库
    try:
        import sync_nav_data
        sc, sd = sync_nav_data.sync_files(write=True)
        if sc:
            print("已按登记编码回填 data.js：%d 只 %s" % (sc, sd), flush=True)
    except Exception as exc:
        print("data.js 净值同步跳过：%s" % str(exc)[:120], flush=True)
    asof = max((x.get("latestDate") or "") for x in items) or ""
    left = sum(1 for x in items
               if not (x.get("orgShort") or "").startswith(OFFICIAL_ORGS)
               and (x.get("latestDate") or "") < asof)
    print("完成：更新 %d 只，整体最新 %s，仍落后 %d 只" % (ok, asof, left), flush=True)
    if ok or boc_ok:
        commit([promo.LIB_JS, promo.LIB_JSON], "data: 轮换补抓非建信净值 %s" % asof)
    return 0


if __name__ == "__main__":
    sys.exit(main())
