#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E393 双阶段抓取·第一阶段：07:30 预抓理财子官网快源，只写产品库。

为什么拆成两阶段（2026-12-29 净值披露时间实测结论）
------------------------------------------------
快源（农银/信银/兴银/民生/浦银/交银理财子公司直连官网）在 07:44–07:49
已能抓到 T-1 净值；而主源建行代销 NLC165 / 建信官网 chart 在 08:00 前
尚未挂出（11-27 E82 事故 07:42 落点 T-1 达标 0/104，08:04–08:07 稳定
103/104）。故主轮 ≥08:00 落点守卫保持不变，另开 07:30 预抓窗口把快源
T-1 提前 15–30 分钟落库，不推送、不生成长图、不触碰主守卫。

口径（改动须同步 抓取规则.md / tools/BUG_REGRESSION.md）
------------------------------------------------
1) 快源清单唯一取自 nav_sites.SITES，不另建名单，避免双份漂移；
2) 合并/份额判定/防串净值全部复用 nav_sites（latestDate 只进不退）；
3) 只写产品库（library.js / library.json）与本脚本状态文件，
   —— 绝不写持仓底稿 data.js、绝不 bump 缓存戳、绝不推送微信；
4) 时间窗 07:15–07:59（北京时间）：排队延迟到 08:00 后直接跳过，
   不与 08:00 主轮重叠抢 nav-data 串行组；
5) 当日幂等：状态文件 finishedDate == 今天即跳过，重复 dispatch 无副作用；
6) 由 nav-prefetch.yml 统一提交（--no-self-commit），全轮单一提交点（E136）。
"""
import argparse
import json
import os
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import nav_holdings_t1 as nlc  # noqa: E402  CN 时区
import nav_sites as NS  # noqa: E402  快源唯一源

STATE = os.path.join(HERE, "prefetch_fast_state.json")
WINDOW_START_MIN = 7 * 60 + 15  # 北京 07:15
WINDOW_END_MIN = 8 * 60         # 北京 08:00（不含，主轮起点）


def fast_orgs():
    """快源机构清单唯一源：直接取自 nav_sites.SITES。"""
    return [s[0] for s in NS.SITES]


def in_window(now):
    """仅在北京 07:15–07:59 允许预抓，防延迟落地撞 08:00 主轮。"""
    mins = now.hour * 60 + now.minute
    return WINDOW_START_MIN <= mins < WINDOW_END_MIN


def already_done(state, today):
    """当日已完成过预抓即幂等跳过。"""
    return bool(isinstance(state, dict) and state.get("finishedDate") == today)


def read_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def write_state(state):
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE)


def main(argv=None):
    ap = argparse.ArgumentParser(description="E393 07:30 快源预抓（只写产品库，不推送）")
    ap.add_argument("--dry-run", action="store_true", help="透传 nav_sites --dry-run")
    # E395：仅人工演练手动触发时由 workflow_dispatch.force_window 传入，
    # 定时与外部闹钟（无 inputs）绝不传，窗口守卫照常生效。
    ap.add_argument("--force-window", action="store_true",
                    help="仅人工演练：忽略 07:15–07:59 窗口守卫立即真跑（不改不推送/不 bump 缓存戳口径）")
    a = ap.parse_args(argv)

    now = datetime.now(nlc.CN)
    today = now.strftime("%Y-%m-%d")
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")

    if not in_window(now) and not a.force_window:
        print("E393 预抓窗口 07:15–07:59 之外（当前北京 %s），跳过预抓，"
              "避免与 08:00 主轮重叠" % stamp, flush=True)
        return 0
    state = read_state()
    if already_done(state, today):
        print("E393 今日(%s)已完成快源预抓（%s），幂等跳过" %
              (today, state.get("finishedAt")), flush=True)
        return 0

    orgs = fast_orgs()
    print("E393 快源预抓启动 %s：%s（只写产品库，不推送）%s" %
          (stamp, "/".join(orgs), " [E395 人工演练 force-window]" if a.force_window else ""),
          flush=True)
    write_state({"startedDate": today, "startedAt": stamp,
                 "finishedDate": "", "finishedAt": "", "orgs": orgs,
                 "exitCode": None, "forceWindow": bool(a.force_window)})

    args = ["--org", ",".join(orgs), "--no-self-commit"]
    if a.dry_run:
        args.append("--dry-run")
    rc = NS.main(args)

    done = datetime.now(nlc.CN)
    write_state({"startedDate": today, "startedAt": stamp,
                 "finishedDate": today, "finishedAt": done.strftime("%Y-%m-%d %H:%M:%S"),
                 "orgs": orgs, "exitCode": rc, "dryRun": bool(a.dry_run),
                 "forceWindow": bool(a.force_window)})
    print("E393 快源预抓结束 %s（exit=%d），仅产品库已更新" %
          (done.strftime("%H:%M:%S"), rc), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
