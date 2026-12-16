"""把 WorkBuddy「每日全站排查」的报告正文通过邮件推送（E233）。

2026-12-16 用户要求：排查报告改走邮件，收益长图/新品预告仍走微信。
由 .github/workflows/bugcheck-report.yml 的 workflow_dispatch 触发；SMTP 凭据只存在于
GitHub Actions Secret，本地不落盘。标题/正文来自环境变量 PUSH_TITLE / PUSH_REPORT。
直接复用 mailer.send()，不经过 notify.main() 的 GITHUB_ACTIONS 环境闸门。
"""
import os
import sys

from mailer import send
from push_once import has_sent_today, mark_sent, status_text


def main():
    title = (os.environ.get("PUSH_TITLE") or "全站排查报告").strip()
    report = (os.environ.get("PUSH_REPORT") or "").strip()
    if not report:
        print("报告正文为空，跳过推送")
        return 0
    if has_sent_today("bugcheck"):
        print("当日已推送排查报告，跳过：", status_text(), file=sys.stderr)
        return 0
    if send(title, report):
        mark_sent("bugcheck", "手动排查报告已邮件推送")
        print("当日推送状态：", status_text())
    return 0


if __name__ == "__main__":
    sys.exit(main())
