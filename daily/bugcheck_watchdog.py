"""06:00 全站排查看门狗（E128 后仅记录日志，不再单独推微信）：
检查本地自动化是否产生排查报告 dispatch，未产生时在 Actions 日志留痕。

工作背景：2026-11-25 06:00 的「全站每日排查与修复」在本地第一轮模型调用即遇到
平台 429（使用量超限，09:11 才重置），任务没有执行到第五步的 workflow_dispatch，
用户因此完全收不到推送。看门狗只依赖 GitHub Actions + Server酱 Secret，
不依赖本地 WorkBuddy 运行环境，能在当天 07:30 发现漏推并告警。
"""
import os
import sys
from datetime import datetime, timedelta, timezone

import requests

BJ_TZ = timezone(timedelta(hours=8))
REPO = "tristarowe/wealth-dashboard"
WF = "bugcheck-report.yml"


def main():
    key = os.environ.get("SERVERCHAN_SENDKEY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not key or not token:
        print("缺少 SERVERCHAN_SENDKEY 或 GITHUB_TOKEN，跳过")
        return 0

    now = datetime.now(BJ_TZ)
    r = requests.get(
        f"https://api.github.com/repos/{REPO}/actions/workflows/{WF}/runs",
        params={"per_page": 15, "event": "workflow_dispatch"},
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        },
        timeout=30,
    )
    r.raise_for_status()

    # 06:00 排查正常应在 05:50–07:30（北京）之间 dispatch；只看是否发出，
    # 不看 conclusion——Actions 排队造成 conclusion 迟到不属于漏推。
    start = now.replace(hour=5, minute=50, second=0, microsecond=0)
    # 手动补跑/延迟触发也算已送达：窗口上界取 max(07:30, 当前时刻)。
    end = max(now.replace(hour=7, minute=30, second=0, microsecond=0), now)
    hits = []
    for run in r.json().get("workflow_runs", []):
        t = datetime.strptime(run["created_at"], "%Y-%m-%dT%H:%M:%SZ")
        t = t.replace(tzinfo=timezone.utc).astimezone(BJ_TZ)
        if start <= t <= end:
            hits.append((t.isoformat(), run.get("conclusion")))
    if hits:
        print("当天已发出排查报告，跳过告警：", hits[:2])
        return 0

    # E128：失败告警仅记录日志，不单独推送微信；漏推异常由首轮排查报告汇总。
    # 当日首轮三连推里的排查报告会汇总异常，后续轮次静默补数据。
    print("全站排查未在窗口内 dispatch：%s（北京时间）；仅记录日志，不单独推送微信。"
          % now.strftime("%Y-%m-%d %H:%M"), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
