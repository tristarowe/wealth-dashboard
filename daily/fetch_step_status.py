# -*- coding: utf-8 -*-
"""E251：抓取步骤级状态台账 —— 把 daily-fetch 各步骤的失败/超时标记落盘，供排查报告读取。

背景（2026-12-16 用户问「抓取超时/被抢占/不抓/抓漏/抓取失败是否已加入排查」）：
  daily-fetch.yml 里每个抓取步骤失败时只 echo 到 Actions 日志的 GITHUB_ENV 标记：
    NAV_ATTACK_FAILED / FETCH_DATA_FAILED / NAV_OFFICIAL_FAILED / SYNC_NAV_FAILED /
    NAV_GAP_AUTOFIX_FAILED
  这些标记 proj 生命周期随 run 结束即消失；cloud_bugcheck 的 9 个检查项没有任何一项
  读取它们。后果：某一轮净值攻坚两次超时、基础抓取三次失败，只要整轮 conclusion 仍
  是 success（步骤被 `|| true` 或「记标记继续」吞掉），排查报告和邮件都看不到。

设计：
  - 由 daily-fetch.yml 在每轮抓取末尾（提交数据之后）调用，把上述 GITHUB_ENV 标记
    连同 run id / 触发方式 / 北京时间写进 daily/fetch_step_status.json；
  - 台账保留最近 N 轮（默认 14）历史，便于排查判断「今天是否曾失败过、是否反复失败」；
  - 通过 GitHub Contents API 直写（与 commit_push_state.py 同通道），不碰 git，
    不受 untracked 快照/rebase 影响；GET sha + PUT，409 重试 3 次；
  - 只记录事实，不改数、不推送。自动修复由排查侧读本台账后触发补跑（见 cloud_bugcheck）。

env 变量（均由 workflow 注入）：
  GITHUB_TOKEN          写回远端所需
  GITHUB_RUN_ID / GITHUB_RUN_ATTEMPT / GITHUB_EVENT_NAME
  NAV_ATTACK_FAILED / FETCH_DATA_FAILED / NAV_OFFICIAL_FAILED /
  SYNC_NAV_FAILED / NAV_GAP_AUTOFIX_FAILED   （"1"=该步骤失败）
  FAST_PUSH              （"true"=极速模式，部分步骤本就是跳过而非失败）

用法：
  python daily/fetch_step_status.py            # 采集 env 标记 → 写本地 → 提交远端
  python daily/fetch_step_status.py --dry-run  # 只打印将写入的台账，不落盘不提交
"""
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REL = "daily/fetch_step_status.json"
TARGET = ROOT / REL
BJ = timezone(timedelta(hours=8))
OWNER = "tristarowe"
REPO = "wealth-dashboard"
BRANCH = "main"
API = "https://api.github.com/repos/%s/%s/contents/%s" % (OWNER, REPO, REL)
MAX_ROUNDS = 14

# 步骤失败标记 → 可读名称。值 == "1" 视为该步骤失败。
STEP_FLAGS = (
    ("NAV_ATTACK_FAILED", "净值攻坚(NLC165持仓+全库)"),
    ("FETCH_DATA_FAILED", "基础净值抓取(data.js)"),
    ("NAV_OFFICIAL_FAILED", "建信系净值刷新"),
    ("SYNC_NAV_FAILED", "净值底稿同步"),
    ("NAV_GAP_AUTOFIX_FAILED", "T-2自动查漏补缺"),
    ("SHOT_FAILED", "看板长图生成(shot.py)"),  # E330
)
# 极速模式下这些步骤按 E231 主动跳过，不算失败（env 里 FAST_PUSH=true）。
FAST_SKIPPED = ("净值攻坚(NLC165持仓+全库)", "建信系净值刷新",
                "T-2自动查漏补缺")


def now_bj():
    return datetime.now(BJ).strftime("%Y-%m-%d %H:%M:%S")


def get_token():
    tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if tok:
        return tok
    tf = ROOT / "daily" / "github.token"
    if tf.exists():
        tok = tf.read_text(encoding="utf-8", errors="replace").strip()
        if tok:
            return tok
    cred = ROOT / ".git" / "git-credentials"
    if cred.exists():
        m = re.search(r"gh[A-Za-z0-9_]{20,}", cred.read_text(encoding="utf-8", errors="replace"))
        if m:
            return m.group(0)
    return ""


def collect_round():
    """从 env 采集本轮状态。返回一轮记录 dict。"""
    fast = (os.environ.get("FAST_PUSH") or "").strip().lower() == "true"
    failed = []
    for flag, label in STEP_FLAGS:
        if (os.environ.get(flag) or "").strip() == "1":
            if fast and label in FAST_SKIPPED:
                continue  # 极速模式本就跳过，不是失败
            failed.append(label)
    return {
        "at": now_bj(),
        "date": datetime.now(BJ).strftime("%Y-%m-%d"),
        "runId": os.environ.get("GITHUB_RUN_ID", ""),
        "attempt": os.environ.get("GITHUB_RUN_ATTEMPT", "1"),
        "event": os.environ.get("GITHUB_EVENT_NAME", ""),
        "fastPush": fast,
        "failedSteps": failed,
    }


def load_local():
    try:
        obj = json.loads(TARGET.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def merge_round(obj, rnd):
    """把本轮并入台账：同一 runId 覆盖，否则追加；只保留最近 MAX_ROUNDS 轮。"""
    out = dict(obj)
    rounds = [x for x in (out.get("rounds") or []) if isinstance(x, dict)]
    rid = str(rnd.get("runId") or "")
    idx = next((i for i, x in enumerate(rounds)
                if str(x.get("runId") or "") == rid and rid), None)
    if idx is not None:
        rounds[idx] = rnd
    else:
        rounds.append(rnd)
    rounds = rounds[-MAX_ROUNDS:]
    out["rounds"] = rounds
    out["updatedAt"] = rnd["at"]
    out["note"] = ("E251 抓取步骤级状态台账；由 daily-fetch 每轮末尾写入，"
                   "cloud_bugcheck.check_fetch_steps 读取，供排查报告发现步骤级失败/超时。")
    return out


def summarize(obj):
    """最近一轮 + 当天是否有失败，供报告快速判定。"""
    rounds = obj.get("rounds") or []
    last = rounds[-1] if rounds else {}
    today = datetime.now(BJ).strftime("%Y-%m-%d")
    today_failed = sorted({step for x in rounds
                           if str(x.get("date") or "") == today
                           for step in (x.get("failedSteps") or [])})
    return {
        "lastRound": last,
        "todayHasFailure": bool(today_failed),
        "todayFailedSteps": today_failed,
        "roundCount": len(rounds),
    }


def fetch_remote(session, headers):
    r = session.get(API, headers=headers, params={"ref": BRANCH}, timeout=30)
    if r.status_code == 404:
        return "", ""
    r.raise_for_status()
    j = r.json()
    text = base64.b64decode(j.get("content", "")).decode("utf-8", "replace")
    return text, j.get("sha", "")


def put_remote(session, headers, text, sha):
    body = {
        "message": "chore: 抓取步骤状态台账 E251 %s" % datetime.now(BJ).strftime("%Y-%m-%d"),
        "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
        "branch": BRANCH,
    }
    if sha:
        body["sha"] = sha
    return session.put(API, headers=headers, json=body, timeout=90)


def commit(obj, token):
    try:
        import requests
    except ImportError:
        print("缺 requests，台账仅落本地、未提交远端", file=sys.stderr)
        return False
    headers = {"Authorization": "token " + token,
               "Accept": "application/vnd.github+json",
               "User-Agent": "wealth-dashboard-fetch-status"}
    session = requests.Session()
    for attempt in range(1, 4):
        try:
            remote, sha = fetch_remote(session, headers)
        except Exception as exc:
            print("读取远端台账失败：%r" % exc, file=sys.stderr)
            return False
        base = {}
        if remote:
            try:
                base = json.loads(remote)
            except Exception:
                base = {}
        # 远端有更新的轮次时以远端为基础合入本轮，避免覆盖并发轮
        merged = merge_round(base if base else obj, obj.get("rounds", [])[-1])
        text = json.dumps(merged, ensure_ascii=False, indent=2) + "\n"
        if remote and json.dumps(base, ensure_ascii=False, sort_keys=True) == json.dumps(
                merged, ensure_ascii=False, sort_keys=True):
            print("台账与远端一致，无需提交")
            return True
        try:
            resp = put_remote(session, headers, text, sha)
        except Exception as exc:
            print("提交台账失败：%r" % exc, file=sys.stderr)
            return False
        if resp.status_code in (200, 201):
            print("抓取步骤状态台账已提交：", REL)
            return True
        if resp.status_code == 409 and attempt < 3:
            print("台账并发更新，重试 %d/3" % attempt, file=sys.stderr)
            time.sleep(2)
            continue
        print("台账提交失败：%s %s" % (resp.status_code, resp.text[:200]), file=sys.stderr)
        return False
    return False


def main():
    dry = "--dry-run" in sys.argv
    rnd = collect_round()
    obj = merge_round(load_local(), rnd)
    text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    s = summarize(obj)
    print("[E251] 本轮失败步骤：%s" % (", ".join(rnd["failedSteps"]) or "无"))
    print("[E251] 当天失败步骤：%s；台账 %d 轮" %
          (", ".join(s["todayFailedSteps"]) or "无", s["roundCount"]))
    if dry:
        print("[dry-run] 将写入：\n" + text)
        return 0
    TARGET.write_text(text, encoding="utf-8")
    token = get_token()
    if not token:
        print("未找到 GitHub 令牌，台账仅落本地", file=sys.stderr)
        return 0
    return 0 if commit(obj, token) else 0  # 台账写失败不阻断抓取主链路


if __name__ == "__main__":
    sys.exit(main())
