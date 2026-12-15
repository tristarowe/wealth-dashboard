"""E223 后台静默重检：对滞后产品按 E222 新规则（ECD 发现 + 逐级抓取）重新检测。

- 只处理 latestDate < T-1 的产品（默认 2026-12-14）
- 有 ECD：走不限频建行 NLC164；无 ECD：用 cw_ecd 理财网份额→建行 ECD 发现
- 严格重叠核（>=2 点逐点一致、差 <5e-5）+ 单日万收 ±5 护栏才落地
- 日志写 tools/bg_recheck_laggards.log，只落地可验证事实，不猜数
"""
import sys, os, json, time
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "daily"))
import nav_holdings_t1 as nh
import cw_ecd
from sources import ccb

CN = timezone(timedelta(hours=8))
LOG = os.path.join(ROOT, "tools", "bg_recheck_laggards.log")
T1 = "2026-12-14"
START = "2026-06-01"
END = "2026-12-15"


def log(msg):
    line = datetime.now(CN).strftime("%H:%M:%S") + " " + msg
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def main():
    lib = json.load(open(os.path.join(ROOT, "daily", "library.json"), encoding="utf-8"))
    reg = json.load(open(os.path.join(ROOT, "daily", "ecd_registry.json"), encoding="utf-8"))
    bind = reg.get("bindings", {})
    alias = json.load(open(os.path.join(ROOT, "daily", "reg_alias.json"), encoding="utf-8"))
    cmap = json.load(open(os.path.join(ROOT, "daily", "ccb_map.json"), encoding="utf-8"))
    lag = [x for x in lib["items"]
           if (x.get("latestDate") or "") < T1
           and len([v for v in (x.get("nav") or []) if v is not None]) >= 2]
    log("E223 后台重检启动：滞后产品 %d 只" % len(lag))
    try:
        c = ccb._Client(); c.init()
    except Exception as exc:
        log("建行会话初始化失败：%s" % str(exc)[:100]); return
    changed = False
    fixed = []
    for n, x in enumerate(lag, 1):
        rcode = x["regCode"]
        short = (x.get("short") or "")[:20]
        b = bind.get(rcode, {})
        ecd = b.get("ecd") or (alias.get(rcode) or {}).get("ecd") or cmap.get(rcode)
        src = "registry"
        if not ecd:
            try:
                hit = cw_ecd.discover_for_product(x, start=START, end=END)
            except Exception as exc:
                log("%d %s ECD发现异常：%s（待重试）" % (n, short, str(exc)[:60]))
                time.sleep(2.5); continue
            if not hit:
                log("%d %s 未发现ECD（份额 unavailable / 身份核不过，待重试不判滞后）" % (n, short))
                time.sleep(2.5); continue
            ecd = hit["ecd"]; b = hit; src = "E222发现"
            if cw_ecd.save_binding(rcode, x, hit):
                bind[rcode] = hit
                log("%d %s 绑定ECD %s" % (n, short, ecd))
        mkt = b.get("mkt") or cw_ecd.mkt_for(x) or "066"
        sale = b.get("sale", "005")
        try:
            rows = ccb.fetch({"ecd": ecd, "mkt": mkt, "sale": sale}, START, END)
        except Exception as exc:
            log("%d %s NLC164失败：%s" % (n, short, str(exc)[:60]))
            time.sleep(1); continue
        rows = [(z["date"], float(z["nav"])) for z in rows if z.get("date") and z.get("nav")]
        rmap = dict(rows)
        ov = [(dd, x["nav"][i], rmap[dd]) for i, dd in enumerate(x["dates"]) if dd in rmap]
        bad = [o for o in ov if abs(o[1] - o[2]) >= 5e-5]
        if len(ov) < 2 or bad:
            log("%d %s 重叠核不过(%d/%d一致) 拒绝" % (n, short, len(ov) - len(bad), len(ov)))
            continue
        cur = x["latestDate"]; curnav = x.get("latestNav"); added = []
        for dd, nav in sorted(rows):
            if dd <= cur:
                continue
            prev = added[-1][1] if added else curnav
            imp = (nav - prev) * 10000
            if imp < -5 or imp > 5:
                log("%d %s 跳过异常点 %s 万收%+.2f" % (n, short, dd, imp))
                continue
            if nh.apply_point(x, dd, nav):
                added.append((dd, nav)); cur = dd
        if added:
            x["source"] = "建行NLC164（E223后台重检·%s·重叠%d点一致）" % (src, len(ov))
            x.pop("seedBase", None)
            changed = True; fixed.append((short, added))
            log("%d %s 补入 %s" % (n, short, added))
        else:
            log("%d %s 无新点（源端最新即当前 / 真实滞后）" % (n, short))
        time.sleep(1.0)
    if changed:
        lib["items"].sort(key=lambda z: z.get("inception") or "", reverse=True)
        mx = max([z.get("latestDate", "") for z in lib["items"]])
        if mx > lib.get("asOf", ""): lib["asOf"] = mx
        lib["fetchedAt"] = datetime.now(CN).strftime("%Y-%m-%d %H:%M")
        tmp = os.path.join(ROOT, "daily", "library.json.tmp")
        json.dump(lib, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        os.replace(tmp, os.path.join(ROOT, "daily", "library.json"))
        open(os.path.join(ROOT, "assets", "library.js"), "w", encoding="utf-8").write(
            "window.PRODUCT_LIBRARY = " + json.dumps(lib, ensure_ascii=False) + ";\n")
        log("重检完成：修复 %d 只，library.json/library.js 已写回，asOf=%s" % (len(fixed), lib["asOf"]))
    else:
        log("重检完成：无可落地新点（全部为真实滞后或已到位）")


if __name__ == "__main__":
    main()
