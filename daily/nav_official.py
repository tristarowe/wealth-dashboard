"""建信理财：官网 chart + 建行官网 NLC165 双源合并刷新产品库净值（免登录、无限流）。

用法：python daily/nav_official.py [--no-nlc] [--dry-run]

为什么是双源（2026-11-19 修订）
--------------------------------
建信理财官网 chart 接口自带约一个交易日的披露时滞：T 日上午去取，最新只到 T-2；
而建行官网代销净值列表（NLC165）通常已披露 T-1。若只认 chart，产品库会永远比
建行 App 里看到的净值慢一天（例：嘉鑫稳利最低持有7天第63期 11-19 上午 chart 只到
11-17，建行官网已有 11-18）。

取数口径（固定规则，后续改动须遵守）
------------------------------------
1) 历史序列以 chart 为主（起点=成立日、连续、完整）；
2) 最新披露点以「两源中日期更晚者」为准，建行官网 NLC165 用于补齐尾部 T-1；
3) NLC165 匹配优先级：渠道代码 ECD（ccb_map，精确）> 产品名归一（兜底）；
   名称兜底额外做同日期净值一致性校验（偏差 >2% 视为不同份额，拒绝该点，
   防止 A/B 份额串净值）；
4) 合并按日期取并集，latestDate 只前进不回退，任一源更旧都不会截断已有历史。
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import promote_newproducts as promo  # noqa: E402
import nav_holdings_t1 as nlc  # noqa: E402  复用 NLC165 全量拉取与名称归一

CHART = "https://www.wealthccb.com/website/v1/api/product/chart"
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.wealthccb.com/"}
# 名称兜底命中时，同日期两源净值允许的最大相对偏差（防 A/B 份额串净值）
NAME_TOLERANCE = 0.02


def future_nav_cutoff():
    """返回建信官网 chart 允许入库的最新净值日上限 = T-1（今天-1，北京时间）。

    E296b：建信官网 chart 偶发把净值日 drivDt 提前标注到今天/明天（周末尤其明显），
    而建行 APP 实盘当日只披露到 T-1。这类超前点不是真实净值，绝不能入库——否则
    check_data 的"未来净值日"断言会 FAIL，连带 daily-fetch 终检步骤 23 失败、CI 全红。
    抽成独立函数便于回归测试注入固定日期，不依赖运行时钟。
    """
    return (datetime.now(nlc.CN) - timedelta(days=1)).strftime("%Y-%m-%d")


def chart_rows(ecd, timeout=30):
    # E264：timeout 由主循环预算控制（夜间源端卡顿时缩短到 8s 快速跳过，避免
    # 单只耗满 30s × 26 只 = 780s 撞外层 600s 被 kill，导致已抓数据全丢）。
    r = requests.get(CHART, params={"id": ecd}, headers=HEADERS, timeout=timeout)
    r.raise_for_status()
    data = (r.json() or {}).get("data") or []
    rows = []
    cutoff = future_nav_cutoff()
    for it in data:
        d = str(it.get("drivDt") or "")
        if len(d) == 8 and d.isdigit():
            d = "%s-%s-%s" % (d[:4], d[4:6], d[6:])
        nav = it.get("netVal")
        if not d or nav is None:
            continue
        # E296b：过滤官网超前标注的未披露净值日（> T-1），只入库已披露的真实净值。
        if d > cutoff:
            continue
        rows.append({"date": d, "nav": float(nav), "per10k": it.get("tenthPft")})
    rows.sort(key=lambda x: x["date"])
    return rows


def nlc_point(x, by_name, by_ecd, cmap):
    """建行官网最新披露点 (date, nav, 来源)；ECD 精确优先，名称归一兜底。"""
    ecd = cmap.get(str(x.get("regCode") or ""))
    if ecd and ecd in by_ecd:
        d, v = by_ecd[ecd]
        return d, v, "建行官网ECD"
    hit = by_name.get(nlc.name_key(x.get("name")))
    if not hit:
        return None
    return hit[0], hit[1], "建行官网名称"


def same_share(rows, d, v):
    """名称兜底一致性校验：同日 chart 净值与 NLC 净值偏差过大视为不同份额。"""
    for r in rows:
        if r["date"] == d and r["nav"]:
            return abs(v - r["nav"]) / r["nav"] <= NAME_TOLERANCE
    # 同日无对照点时，用 chart 最新点做量级校验（净值水平不应跳变）
    if rows and rows[-1]["nav"]:
        return abs(v - rows[-1]["nav"]) / rows[-1]["nav"] <= NAME_TOLERANCE
    return True


def apply(x, rows, point=None):
    """按日期合并 chart 序列与建行官网单点，返回 (是否变化, 追加来源标记)。

    - 以原序列为底座 → 并入 chart 全量 → 并入 NLC 最新点，取并集；
    - latestDate 只前进不回退（任一源更旧都不会截断历史）；
    - per10k：chart 官方万分收益优先，缺失按前后净值差重算，未变动的历史点保留原值。
    """
    old_dates = list(x.get("dates") or [])
    old_nav = list(x.get("nav") or [])
    old_per = list(x.get("per10k") or [])
    old_nav_by_date = {d: v for d, v in zip(old_dates, old_nav)}

    merged = dict(old_nav_by_date)
    pft = {}
    has_pft = any((r.get("per10k") or 0) for r in rows[1:])
    for r in rows:
        merged[r["date"]] = round(r["nav"], 6)
        if has_pft and r.get("per10k") is not None:
            pft[r["date"]] = round(float(r["per10k"] or 0), 2)

    src = ""
    if point:
        d, v, tag = point
        merged[d] = round(v, 6)
        src = tag

    # E296b：写入端统一防线——无论来自 chart / NLC 单点 / 库内残留，凡净值日 > T-1
    # 的超前点一律剔除，杜绝官网提前标注的未披露净值（或历史漏网未来点）被 latestDate 顶上去。
    # 与 chart_rows 的过滤形成双保险；这是最后一道闸，合并后才生效。
    cutoff = future_nav_cutoff()
    merged = {d: v for d, v in merged.items() if d <= cutoff}

    dates = sorted(merged)
    nav = [round(merged[d], 6) for d in dates]

    per = [None]
    for k in range(1, len(nav)):
        d = dates[k]
        if d in pft:
            per.append(pft[d])
            continue
        prev_d = dates[k - 1]
        unchanged = (d in old_nav_by_date and prev_d in old_nav_by_date
                     and abs(old_nav_by_date[d] - nav[k]) < 1e-9
                     and abs(old_nav_by_date[prev_d] - nav[k - 1]) < 1e-9)
        idx = old_dates.index(d) if d in old_dates else -1
        if unchanged and 0 < idx < len(old_per):
            per.append(old_per[idx])
        elif nav[k - 1]:
            per.append(round((nav[k] - nav[k - 1]) * 10000, 2))
        else:
            per.append(None)

    changed = merged != old_nav_by_date
    x.update({"dates": dates, "nav": nav, "per10k": per,
              "latestDate": dates[-1], "latestNav": nav[-1]})
    return changed, src


MARK_CONFLICT = ("<<<<<<<", "=======", ">>>>>>>")

# 2026-12-02 E101：autostash 恢复冲突时，git 可能把标记写进「本次 commit 文件列表之外」
# 的工作区文件（实测 data.js 被写进 <<<<<<< Updated upstream / >>>>>>> Stashed changes），
# 随后被 daily-fetch 的「提交数据」步骤 git add 推上 main，前端 REPORT_DATA 解析失败、
# 全站数据空白。防线扫描范围必须覆盖所有会被提交的前端数据文件，而非只扫本次 files。
CONFLICT_GUARD_FILES = (
    "assets/data.js", "assets/library.js", "assets/newproducts.js",
    "assets/transactions.js", "assets/risk_levels.js",
    "daily/library.json", "daily/stats.json", "daily/newproducts.json",
    "daily/risk_levels.json", "daily/trades.json",
)


def _strip_conflict_markers(files):
    """A18 防线：rebase 冲突时 git 会把 <<<<<<< 写进文件，若静默吞错就会被 commit/push
    上远端（11-28、11-30、12-01 三次事故），页面 JS 解析报 Unexpected token '<<'、
    产品库归零。此处在 add 之前逐文件扫描：有标记就保留 HEAD 侧、丢弃冲突侧，
    返回仍残留标记的文件列表（非空则本轮放弃推送）。"""
    bad = []
    # 扫描范围 = 本次提交文件 + 全量前端数据文件（去重、保序）。
    scan = list(dict.fromkeys(list(files) + list(CONFLICT_GUARD_FILES)))
    for f in scan:
        try:
            text = open(f, encoding="utf-8").read()
        except OSError:
            continue
        if not any(l.startswith(MARK_CONFLICT) for l in text.splitlines()):
            continue
        lines = text.splitlines()
        kept, mode = [], None
        for ln in lines:
            s = ln.rstrip()
            if s.startswith("<<<<<<<"):
                mode = "ours"; continue
            if s.startswith("======="):
                mode = "theirs"; continue
            if s.startswith(">>>>>>>"):
                mode = None; continue
            if mode in (None, "ours"):
                kept.append(ln)
        open(f, "w", encoding="utf-8", newline="").write("\n".join(kept) + "\n")
        text2 = open(f, encoding="utf-8").read()
        if any(l.startswith(MARK_CONFLICT) for l in text2.splitlines()):
            bad.append(f)
    return bad


def commit(files, message):
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    ident = ["git", "-c", "user.name=github-actions[bot]",
             "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com"]

    def fetch_and_merge(tag):
        """E304：fetch 后按 regCode 合并 origin/main 产品库，防 rebase -X theirs 覆盖并发数据。"""
        subprocess.run(["git", "fetch", "origin", "main"], check=False, timeout=120)
        merged, added, changed = promo.merge_with_remote_library("origin/main")
        if changed:
            print("E304 %s合并远端产品库：共 %d 只（保留远端独有 %d 只）" % (
                tag, merged, added), flush=True)
        return changed

    # E304（2026-12-21）：提交前先合并远端产品库（origin/main 独有产品/更新净值点先并入本地库）
    fetch_and_merge("提交前")
    # A18 防线 1：add 之前清理冲突标记（防止上一轮已污染的工作区被再次提交）
    if _strip_conflict_markers(files):
        print("ERROR: 冲突标记无法清除，放弃提交（A18 防线）", file=sys.stderr)
        return
    subprocess.run(["git", "add"] + files, check=False, timeout=120)
    diff = subprocess.run(["git", "diff", "--cached", "--quiet"], check=False)
    if diff.returncode == 0:
        return
    subprocess.run(ident + ["commit", "-m", message], check=False, timeout=120)
    for _ in range(3):
        # E264：加 -X theirs —— rebase 中 ours=origin/main、theirs=本轮本地提交，
        # 每个冲突文件自动保留本轮版本。此前不带策略时，残留的本地提交
        # （如 fetch_data 内部 promote 产生的「新品成立后并入产品库」）在 replay
        # 到 assets/newproducts.js 时 content 冲突直接 abort，数据丢弃。
        # E304（2026-12-21）：并发覆盖根治——每轮 rebase 前先 fetch 并把 origin/main
        # 产品库按 regCode 合并进本轮提交（amend），本地 library 成为远端超集后再
        # rebase -X theirs，避免旧 checkout 整文件覆盖并发轮次刚补进的产品/净值点。
        if fetch_and_merge("推送前"):
            if _strip_conflict_markers(files):
                print("ERROR: 合并远端产品库后仍有冲突标记，放弃提交（A18 防线）", file=sys.stderr)
                return
            subprocess.run(["git", "add"] + files, check=False, timeout=120)
            if subprocess.run(["git", "diff", "--cached", "--quiet"], check=False).returncode != 0:
                subprocess.run(ident + ["commit", "--amend", "--no-edit"], check=False, timeout=120)
        r = subprocess.run(ident + ["rebase", "-X", "theirs", "origin/main"],
                           check=False, timeout=120)
        # A18 防线 2：rebase 冲突后 git 会把标记写进文件，必须先清标记再 continue/push。
        # 若 rebase 处于中间态，先解决为 ours（本轮已抓到的净值）再继续。
        if r.returncode != 0:
            if _strip_conflict_markers(files):
                subprocess.run(ident + ["rebase", "--abort"], check=False, timeout=60)
                break
            for f in files:
                subprocess.run(["git", "add", "--", f], check=False, timeout=60)
            c = subprocess.run(ident + ["rebase", "--continue"], check=False, timeout=120,
                               env={**os.environ, "GIT_EDITOR": "true"})
            if c.returncode != 0:
                subprocess.run(ident + ["rebase", "--abort"], check=False, timeout=60)
                break
        # A18 防线 3：push 之前再扫一次，绝不把带标记的文件推上远端
        if _strip_conflict_markers(files):
            print("ERROR: rebase 后仍有冲突标记，放弃推送（A18 防线）", file=sys.stderr)
            subprocess.run(ident + ["rebase", "--abort"], check=False, timeout=60)
            return
        subprocess.run(["git", "add"] + files, check=False, timeout=120)
        if subprocess.run(ident + ["push", "origin", "HEAD:main"],
                          check=False, timeout=180).returncode == 0:
            return
        time.sleep(5)


def main():
    ap = argparse.ArgumentParser(description="建信官网 chart + 建行官网 NLC165 双源刷新产品库净值")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--no-nlc", action="store_true", help="只用建信官网 chart，不补建行官网 T-1")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不写文件")
    ap.add_argument("--gap", type=float, default=0.15, help="NLC165 分页间隔秒")
    # 小时轮转用：建信官网 chart 免登录、不限频，可按「净值最落后优先」少量多轮补齐，
    # 避免周末/节假日净值下午才发布时，整库一直停在 T-2 直到次日 08:00
    ap.add_argument("--lag", action="store_true",
                    help="配合 --limit：按 latestDate 升序取最落后的若干只（小时轮转用）")
    # E264：脚本级预算（秒）。外层 workflow 用 timeout 600 硬杀，一旦撞线 python 被 SIGTERM，
    # save()/commit() 不执行，前面抓到的净值全丢。这里留 90s 安全边际给落盘提交，
    # 默认 480s：到点优雅停止抓取、照常 save+commit，避免整轮数据丢失。
    ap.add_argument("--budget", type=int, default=480,
                    help="抓取阶段预算秒数（留余量给落盘提交；0=不限，默认480）")
    ap.add_argument("--chart-timeout", type=int, default=0,
                    help="chart 单只请求超时秒数（0=按预算自适应，夜间卡顿时缩短）")
    a = ap.parse_args()

    deadline = (time.monotonic() + a.budget) if a.budget > 0 else None

    def left():
        return deadline is None or time.monotonic() < deadline

    # 夜间/预算紧张时缩短 chart 单只超时：30s 长超时在源端卡死时会耗光预算。
    chart_to = a.chart_timeout or (8 if deadline else 30)

    lib = promo.load_json(promo.LIB_JSON, {"items": []})
    items = lib.get("items") or []
    cmap = promo.load_json(os.path.join(HERE, "ccb_map.json"), {})

    by_name, by_ecd = {}, {}
    if not a.no_nlc and left():
        # E264：预算只剩一半时不启动 NLC165 全量（最多 400 页慢源），优先把时间留给
        # chart 补点 + 落盘提交；NLC 尾部 T-1 由下一小时轮次补，绝非丢弃。
        if deadline is None or time.monotonic() < deadline - a.budget / 2:
            print("抓取建行官网 NLC165 全量（补 T-1）...", flush=True)
            by_name, by_ecd = nlc.pull_nlc165(a.gap)
        else:
            print("预算过半，跳过 NLC165 全量，优先 chart 补点（下一轮补 T-1）", flush=True)
        print("  NLC165 有效净值 名称 %d / ECD %d" % (len(by_name), len(by_ecd)), flush=True)

    todo = [x for x in items
            if (x.get("orgShort") or "").startswith("建信")
            and cmap.get(str(x.get("regCode") or ""))]
    if a.lag:
        todo.sort(key=lambda x: (x.get("latestDate") or "", str(x.get("regCode") or "")))
    if a.limit:
        todo = todo[: a.limit]
    print("建信待刷新 %d 只%s" % (len(todo), "（最落后优先）" if a.lag else ""), flush=True)

    ok, fail, adv_nlc, tail_mismatch, lagging = 0, 0, 0, [], []
    t1 = (datetime.now(nlc.CN) - timedelta(days=1)).strftime("%Y-%m-%d")
    for i, x in enumerate(todo, 1):
        # E264：到预算即优雅停止抓取，下方照常 save()+commit() 保住已抓数据。
        if not left():
            print("达到抓取预算 %ss，提前收尾（%d/%d 已处理），已抓数据照常落盘" %
                  (a.budget, i - 1, len(todo)), flush=True)
            break
        reg = str(x.get("regCode") or "")
        ecd = cmap[reg]
        try:
            rows = chart_rows(ecd, timeout=chart_to)
        except Exception as exc:
            rows = []
            if not (by_ecd or by_name):
                print("[%d/%d] %s chart 失败：%s" % (i, len(todo), reg, str(exc)[:80]), flush=True)
        point = nlc_point(x, by_name, by_ecd, cmap)
        if point and point[2] == "建行官网名称" and not same_share(rows, point[0], point[1]):
            tail_mismatch.append((reg, x.get("short") or x.get("name"), point[0], point[1]))
            point = None
        if len(rows) < 2 and not point:
            if not rows:
                print("[%d/%d] %s 两源均无净值" % (i, len(todo), reg), flush=True)
                fail += 1
            continue
        old = x.get("latestDate") or ""
        changed, src = apply(x, rows, point)
        if x.get("latestDate") and old and x["latestDate"] < old:
            # E296b：允许把"未来净值日"（old > T-1）自愈修正回合法范围（新值 <= T-1），
            # 这是剔除官网超前标注/库内漏网未来点的正确行为，不是数据倒退。
            # 真正的合法数据倒退（old、new 都 <= T-1 却 new < old）仍然拦截。
            future_fix = old > t1 and x["latestDate"] <= t1
            if not future_fix:
                raise SystemExit("严重异常：%s latestDate 回退 %s -> %s" % (reg, old, x["latestDate"]))
        ok += 1
        if x["latestDate"] > old:
            if src.startswith("建行官网"):
                adv_nlc += 1
            print("[%d/%d] %s %s → %s  [%s]%s" % (
                i, len(todo), reg, old or "-", x["latestDate"], src or "建信官网",
                "" if changed else "（同值）"), flush=True)
        if x["latestDate"] < t1:
            lagging.append((reg, x.get("short") or x.get("name"), x["latestDate"], src or "建信官网"))

    print("\n=== 刷新 %d 只，失败 %d 只，T-1(%s) 达标 %d/%d（其中建行官网补点 %d 只）===" % (
        ok, fail, t1, ok - len(lagging), ok, adv_nlc), flush=True)
    for reg, short, d, s in sorted(lagging, key=lambda r: r[2])[:20]:
        print("  [滞后] %-16s %-30s %s  %s" % (reg, short, d, s), flush=True)
    if tail_mismatch:
        print("  名称匹配被一致性校验拦下 %d 只（疑不同份额，已放弃该点）：" % len(tail_mismatch),
              flush=True)
        for reg, short, d, v in tail_mismatch[:10]:
            print("    %-16s %-30s %s nav=%s" % (reg, short, d, v), flush=True)

    asof = max((x.get("latestDate") or "") for x in items) or ""
    if a.dry_run:
        print("DRY-RUN：未写文件，产品库最新净值日 %s" % asof, flush=True)
        return 0
    promo.save(items)
    print("完成：产品库最新净值日 %s" % asof, flush=True)
    commit([promo.LIB_JS, promo.LIB_JSON],
           "data: 建信官网刷新产品库净值 %s" % asof)
    return 0


if __name__ == "__main__":
    sys.exit(main())
