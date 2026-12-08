"""云端定时器（cron-job.org）配置助手 —— E134。

背景（2026-12-08 事故）：早间 daily-fetch 07:30 未触发。根因是两层同时失效——
  ① 本机 07:30 没开机（事件日志 6005 显示 08:44 才开机），Windows 任务 / WorkBuddy
     automation 都依赖本机在线，只能开机后补跑；
  ② GitHub Actions 原生 cron 是 best-effort，当天北京 00:03→08:49 长达 8h46m
     所有 schedule 事件（含 hourly 看门狗）整轮停摆。
本地兜底与 GitHub cron 共用同一失效窗口，必须有一个 7×24 完全独立的外部时钟。

本脚本配合 cron-job.org（免费）使用：两个 job 在北京时间 08:05（主）/ 09:00（兜底）
直接 POST GitHub workflow_dispatch API，完全绕开本机与 GitHub cron。
重复触发是安全的：workflow 的 concurrency group=nav-data + queue:max 串行化不互相取消，
重复轮次因「无数据变化」快速结束，E128 推送标记保证一天只推一次三连推。

用法：
  python tools/cloud_clock.py            # 打印三个 job 的完整配置（token 占位，可安全分享）
  python tools/cloud_clock.py --header   # 打印真实 Authorization header（仅本机运行，勿外泄）
  python tools/cloud_clock.py --check    # 查询今天 07:00 后 daily-fetch 的 run 情况
  python tools/cloud_clock.py --test     # 真实 dispatch 一次（验证配置，返回 204 即成功）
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
API = "https://api.github.com/repos/%s/actions/workflows/%s" % (REPO, WF)
CRON_URL = API + "/dispatches"

# 两个时间点（北京时间），按实测耗时设计，不是拍脑袋：
#   2026-12-08 实测（近 10 次真实运行）：workflow_dispatch 排队仅 3–8 秒（GitHub cron 挂号
#   排队 35–45 分钟），但抓取整轮耗时 25–45 分钟，触发→微信推送 21–41 分钟。
#   故 08:05 触发 → 推送实际落点约 08:26–08:46；主 job 最坏 08:50 结束。
# 09:00 兜底：留 10 分钟余量，确保主 job 已结束、兜底真正生效。
#   原 08:20 备份点已移除：那时主 job 仍在跑，cancel-in-progress:false 会让它排队等待
#   而非抢占，备份价值失效；且默认 queue:single 下新 run 会取消已有 pending run，
#   08:20 的 pending 会被 08:37 的 nav-ccb 顶掉。三个 workflow 已改 queue:max（E135）。
JOBS = [
    ("CJC-MORNING-1", "05 08 * * *", "08:05", "主触发（推送约 08:26–08:46）"),
    ("CJC-MORNING-2", "00 09 * * *", "09:00", "兜底（主 job 最坏 08:50 结束，留 10 分钟余量）"),
]
PAYLOAD = {"ref": "main", "inputs": {"skip_push": "false", "wait_for_nav": "false"}}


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


def api(method, url, payload=None, tok=None):
    tok = tok or token()
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "wealth-cloud-clock",
        "Authorization": "Bearer " + tok,
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=45) as r:
                raw = r.read().decode("utf-8", "replace")
                return r.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")[:300]
        except Exception as exc:  # noqa: BLE001
            last = exc
    raise last


def show_config():
    print("=" * 72)
    print("cron-job.org 云端定时器配置（北京时间时区 Asia/Shanghai）")
    print("=" * 72)
    print("在 cron-job.org 创建 2 个 cronjob，逐项填写如下：\n")
    for name, cron, bjt, role in JOBS:
        print("-" * 72)
        print("Title      :", name)
        print("Schedule   :", cron, "(时区选 Asia/Shanghai → 每天 %s)" % bjt)
        print("           角色：%s" % role)
        print("URL        :", CRON_URL)
        print("Method     : POST")
        print("Headers    :")
        print("  Authorization: Bearer <GITHUB_TOKEN>")
        print("  Accept: application/vnd.github+json")
        print("  Content-Type: application/json")
        print("  X-GitHub-Api-Version: 2022-11-28")
        print("Body       :", json.dumps(PAYLOAD, separators=(",", ":")))
    print("-" * 72)
    print("\n说明：")
    print("1. <GITHUB_TOKEN> 用一个 fine-grained token：仅授权 wealth-dashboard 仓库，")
    print("   Permissions 只开 Actions: read and write，有效期设最长，随时可撤销。")
    print("2. 两个 job 故意错峰，任一成功即可；重复 dispatch 安全（详见模块文档）。")
    print("3. 用 --header 打印本机现有令牌的完整 header（勿贴到公开场合）。")
    print("4. 配好后用 --check 看今天是否已有 run；用 --test 可立即验证一个 job。")
    print("5. 务必在 cron-job.org 开启 job 失败通知（邮件/Webhook），否则它自身静默")
    print("   宕机时你只能等次日才发现又晚了。")


def show_header():
    t = token()
    if not t:
        print("未找到令牌：设置 GITHUB_TOKEN 或确认 .git/git-credentials 存在")
        return 1
    print("Authorization: Bearer " + t)
    print("Accept: application/vnd.github+json")
    print("Content-Type: application/json")
    print("X-GitHub-Api-Version: 2022-11-28")
    return 0


def check():
    now = datetime.now(BJ)
    threshold = datetime(now.year, now.month, now.day, 7, 0, tzinfo=BJ).astimezone(timezone.utc)
    status, body = api("GET", API + "/runs?per_page=30")
    if status != 200:
        print("查询失败 HTTP %s：%s" % (status, body))
        return 1
    hits = []
    for r in body.get("workflow_runs", []):
        try:
            c = datetime.strptime(r["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            continue
        if c >= threshold:
            hits.append((r["created_at"], r.get("event"), r.get("status"), r.get("conclusion")))
    print("今天（北京 %s）07:00 后 daily-fetch run 数：%d" % (now.strftime("%Y-%m-%d"), len(hits)))
    for h in hits[:10]:
        print("  ", h)
    if not hits:
        print("  !! 尚无 run —— 检查 cron-job.org 三个 job 的最近执行日志")
    return 0


def test_dispatch():
    status, body = api("POST", CRON_URL, PAYLOAD)
    if status in (200, 201, 204):
        print("dispatch 成功 HTTP %s —— 约 1-2 分钟后 GitHub 会出现新 run" % status)
        return 0
    print("dispatch 失败 HTTP %s：%s" % (status, body))
    return 1


def main():
    if "--header" in sys.argv:
        return show_header()
    if "--check" in sys.argv:
        return check()
    if "--test" in sys.argv:
        return test_dispatch()
    show_config()
    return 0


if __name__ == "__main__":
    sys.exit(main())
