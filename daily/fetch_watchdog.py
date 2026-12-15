# -*- coding: utf-8 -*-
"""E230 抓取看门狗：远端主链路自愈兜底。

背景（2026-12-15 自检发现）：
  ① GitHub cron 的 daily-fetch 连续两天（12-14/12-15）没有一次成功运行
     （schedule best-effort 掉档，备份 cron 同样未触发）；
  ② 实际依赖的外部 dispatch 调度器一天发了 5 次，全部被 nav-data 并发组
     的「pending 只保留一个」规则互相顶掉（cancelled），全天零成功。
本看门狗放在独立并发组、与外部调度器错峰，缺一轮才补一发，且补发前
先确认没有排队/进行中的抓取轮，杜绝自相残杀。

判定「今天是否已有成功轮」：读 push_state.json 的 date。早间推送轮成功
会写当天日期；晚轮只更新数据不推微信，不影响判定。若当天抓取成功但
推送失败（date 未更新），补跑一轮抓取是幂等的，顺带给推送二次机会。
"""
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

REPO = os.environ.get("GITHUB_REPOSITORY", "tristarowe/wealth-dashboard")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
API = "https://api.github.com/repos/%s" % REPO
STATE = os.path.join(os.path.dirname(__file__), "push_state.json")


def _headers():
    h = {"Accept": "application/vnd.github+json", "User-Agent": "fetch-watchdog"}
    if TOKEN:
        h["Authorization"] = "Bearer %s" % TOKEN
    return h


def _today_bj():
    """北京时间今天，YYYY-MM-DD（watchdog 三个时点都在早间，与推送轮同日）。"""
    return (datetime.now(timezone(timedelta(hours=8)))).strftime("%Y-%m-%d")


def pushed_today():
    try:
        with open(STATE, encoding="utf-8") as f:
            return (json.load(f).get("date") or "") >= _today_bj()
    except (OSError, ValueError):
        return False


def active_fetch_runs():
    """是否存在排队/进行中的 daily-fetch（有则不补发，避免并发顶掉）。"""
    url = API + "/actions/workflows/daily-fetch.yml/runs?per_page=10"
    req = urllib.request.Request(url, headers=_headers())
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.load(r)
    return [x for x in data.get("workflow_runs", [])
            if x.get("status") in ("queued", "in_progress")]


def dispatch_fetch():
    url = API + "/actions/workflows/daily-fetch.yml/dispatches"
    body = json.dumps({"ref": "main"}).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers=_headers())
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()


def main():
    if pushed_today():
        print("WATCHDOG: 今天(%s)已有成功推送轮，秒退" % _today_bj())
        return 0
    act = active_fetch_runs()
    if act:
        print("WATCHDOG: 检测到 %d 个进行中/排队的抓取轮（如 %s），不补发防互顶"
              % (len(act), act[0].get("created_at", "")))
        return 0
    if not TOKEN:
        print("WATCHDOG: 缺 GITHUB_TOKEN，无法补发")
        return 1
    dispatch_fetch()
    print("WATCHDOG: 今天(%s)尚无成功推送轮且无进行中轮 → 已补触发一次 daily-fetch"
          % _today_bj())
    return 0


if __name__ == "__main__":
    sys.exit(main())
