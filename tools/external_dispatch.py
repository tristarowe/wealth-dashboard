"""GitHub 之外的早间调度器：直接 dispatch daily-fetch.yml（2026-12-03 E107）。

背景：GitHub Actions 原生 cron 是 best-effort，连续两天出现「挂号事件整轮不生成 run」
（12-03 主 07:30 + 备份 08:15 双丢）。看门狗虽已提前到 07:30，但它本身仍挂在 GitHub
小时任务上。这里再放一层完全在 GitHub 之外的定时器：Windows 计划任务 / WorkBuddy
自动化在北京时间 07:30 运行本脚本，用 GitHub REST API 直接 dispatch 早间流程。

设计要点：
  - 去重：先查当天 07:00（北京）后是否已有 daily-fetch run（含 queued / in_progress /
    completed 任意状态）；有则跳过，避免与 GitHub 07:30 cron 或看门狗重复挂号。
  - 参数固定 skip_push=false（有数据变化才推送，夜间规则不变）+ wait_for_nav=true
    （早于 08:00 启动先挂号、等到 08:00 再抓，避免 07:42 那种 0/104 抓空）。
  - 夜间绝不 dispatch：只允许北京时间 06:50–11:59 执行。
  - token 从环境变量 GITHUB_TOKEN 或本地 .git/git-credentials 读取，不落盘、不打印。
  - API 失败重试 3 次；任何异常都写日志并返回 0，不让外部定时器产生失败噪音。

用法：
  python tools/external_dispatch.py             # 正常调度
  python tools/external_dispatch.py --dry-run   # 只判定，不 dispatch
  python tools/external_dispatch.py --force     # 忽略「已有 run」去重（排障用）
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
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
API_BASE = "https://api.github.com/repos/%s/actions/workflows" % REPO
LOG = os.path.join(os.path.dirname(ROOT), ".workbuddy", "logs", "external_dispatch.log")


def log(msg):
    line = "[%s] %s" % (datetime.now(BJ).strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line)
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def token():
    t = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if t:
        return t
    cred = os.path.join(ROOT, ".git", "git-credentials")
    if os.path.exists(cred):
        with open(cred, encoding="utf-8", errors="ignore") as f:
            m = re.search(r"(?:gh[pous]_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+)", f.read())
            if m:
                return m.group(0)
    return ""


def api(method, url, payload=None):
    tok = token()
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "wealth-external-dispatcher",
        "Authorization": "Bearer " + tok,
    }
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=45) as r:
                raw = r.read().decode("utf-8", "replace")
                return json.loads(raw) if raw else {}
        except Exception as exc:  # noqa: BLE001 - 外部调度器不能因网络抖动中断
            last = exc
            log("API %s %s 第 %d/3 次失败：%s" % (method, url.split("/")[-1], attempt + 1, str(exc)[:120]))
    raise last


def parse_created(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def today_runs(now):
    threshold = datetime(now.year, now.month, now.day, 7, 0, tzinfo=BJ).astimezone(timezone.utc)
    runs = api("GET", API_BASE + "/" + WF + "/runs?per_page=30").get("workflow_runs", [])
    hits = []
    for r in runs:
        c = parse_created(r.get("created_at"))
        if c and c >= threshold:
            hits.append((r.get("created_at"), r.get("status"), r.get("conclusion")))
    return hits


def main():
    force = "--force" in sys.argv
    dry = "--dry-run" in sys.argv
    now = datetime.now(BJ)
    if not (6 <= now.hour < 12):
        log("北京时间 %s 不在 06:50–11:59 允许窗口，跳过（保持夜间不推送）" % now.strftime("%H:%M"))
        return 0
    if now.hour == 6 and now.minute < 50:
        log("北京时间 %s 早于 06:50，跳过" % now.strftime("%H:%M"))
        return 0

    if not token():
        log("缺少 GITHUB_TOKEN 且 .git/git-credentials 无可用令牌，跳过")
        return 0

    try:
        hits = today_runs(now)
    except Exception as exc:  # noqa: BLE001
        log("查询今日 run 失败（%s），保守跳过，避免重复 dispatch" % str(exc)[:120])
        return 0
    if hits and not force:
        log("今日 07:00 后已有 %d 个 daily-fetch run（最新 %s / %s / %s），跳过" %
            (len(hits), hits[0][0], hits[0][1], hits[0][2]))
        return 0

    inputs = {"skip_push": "false", "wait_for_nav": "true"}
    if dry:
        log("[dry-run] 将 dispatch %s ref=main inputs=%s（今日 run 数 %d）" % (WF, inputs, len(hits)))
        return 0
    try:
        api("POST", API_BASE + "/" + WF + "/dispatches", {"ref": "main", "inputs": inputs})
    except Exception as exc:  # noqa: BLE001
        log("dispatch %s 失败：%s" % (WF, str(exc)[:150]))
        return 0
    log("已 dispatch %s（ref=main, inputs=%s），GitHub cron 丢事件也照常起早间流程" % (WF, inputs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
