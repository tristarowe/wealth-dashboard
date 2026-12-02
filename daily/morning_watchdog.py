"""早间 daily-fetch 漏触发看门狗（挂在每小时任务 nav-ccb / nav-rotate 末尾）。

背景：GitHub 原生 cron 是 best-effort，2026-12-02 早间挂号 07:30 的 daily-fetch
整个 run 都没生成（既不是排队也不是失败，是调度事件丢失），导致当天没数据没推送。
小时任务（nav-ccb :37 / nav-rotate :07）实测稳定触发，挂在它们上面兜底可把
「整天漏跑」压到极低概率；daily-fetch 自身再加一个错峰 cron 做第二层冗余。

判定口径（全部按北京时间）：
  - 只在 08:00–11:59 窗口检查，避免夜间误触发（保持夜间不推送规则）；
  - 查 daily-fetch.yml 最近 50 个 run，只要有一个 created_at 落在「今天 07:00 之后」
    （含 queued / in_progress / completed 任意状态），就认为早间轮已触发，直接退出；
  - 一个都没有 → 通过 GitHub API dispatch 一次补跑（skip_push=false，正常推送，
    因为这次补跑就是迟到的早间轮，用户要的就是它的推送）。

用法：
  python daily/morning_watchdog.py            # 正常运行（GitHub Actions 内）
  python daily/morning_watchdog.py --dry-run  # 只打印判定，不 dispatch（本地核验）
环境变量：GITHUB_TOKEN（CI 注入，需 actions: write；本地回退读 .git/git-credentials）。
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BJ = timezone(timedelta(hours=8))
REPO = "tristarowe/wealth-dashboard"
WF = "daily-fetch.yml"
API = "https://api.github.com/repos/%s/actions/workflows/%s" % (REPO, WF)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WINDOW_START = 8
WINDOW_END = 12


def token():
    t = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if t:
        return t
    cred = os.path.join(ROOT, ".git", "git-credentials")
    if os.path.exists(cred):
        with open(cred, encoding="utf-8", errors="ignore") as f:
            m = re.search(r"gh[pous]_[A-Za-z0-9]+", f.read())
            if m:
                return m.group(0)
    return ""


def api(method, url, payload=None):
    tok = token()
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "wealth-morning-watchdog",
        "Authorization": "Bearer " + tok,
    }
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=45) as r:
                raw = r.read().decode("utf-8", "replace")
                return json.loads(raw) if raw else {}
        except Exception as exc:
            if attempt == 2:
                raise
            print("API 重试 %d/3：%s" % (attempt + 1, str(exc)[:100]), file=sys.stderr)


def parse_created(s):
    # GitHub 返回 UTC，形如 2026-12-02T01:05:02Z
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def main():
    dry = "--dry-run" in sys.argv
    now = datetime.now(BJ)
    if not (WINDOW_START <= now.hour < WINDOW_END):
        print("看门狗：北京时间 %s 不在早间窗口 %d:00–%d:00，跳过" %
              (now.strftime("%Y-%m-%d %H:%M"), WINDOW_START, WINDOW_END))
        return 0

    tok = token()
    if not tok and not dry:
        print("::warning::看门狗无 GitHub token，无法检查/补发", file=sys.stderr)
        return 0

    runs = api("GET", API + "/runs?per_page=50").get("workflow_runs", [])
    threshold = datetime(now.year, now.month, now.day, 7, 0, tzinfo=BJ).astimezone(timezone.utc)
    today = []
    for r in runs:
        c = parse_created(r.get("created_at"))
        if c and c >= threshold:
            today.append((r.get("created_at"), r.get("status"), r.get("conclusion")))
    if today:
        print("看门狗：今天 07:00 后已有 %d 个 daily-fetch run（最新 %s / %s / %s），不补发" %
              (len(today), today[0][0], today[0][1], today[0][2]))
        return 0

    print("看门狗：今天 07:00 后无 daily-fetch run，补发早间轮（正常推送）")
    if dry:
        print("[dry-run] 不实际 dispatch")
        return 0
    api("POST", API + "/dispatches", {"ref": "main", "inputs": {"skip_push": "false"}})
    print("看门狗：已 dispatch %s（ref=main, skip_push=false）" % WF)
    return 0


if __name__ == "__main__":
    sys.exit(main())
