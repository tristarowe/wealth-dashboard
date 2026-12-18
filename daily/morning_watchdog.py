"""早间漏触发看门狗（挂在每小时任务 nav-ccb / nav-rotate 末尾）。

背景：GitHub 原生 cron 是 best-effort，调度事件可能整轮丢失（无 run 生成）。
  - 2026-12-02 早间 07:30 的 daily-fetch 整个 run 没生成 → 当天没数据没推送；
  - 同日 09:00 的 bugcheck-cloud 排查也没生成 → 用户问「今天怎么没有排查」。
小时任务（nav-ccb :37 / nav-rotate :07）实测稳定触发，挂在它们上面兜底可把
「整天漏跑」压到极低概率；两个 workflow 各自再加错峰 cron 做第二层冗余。

判定口径（全部按北京时间）：
  - 2026-12-03：窗口由 08:00 提前到 07:30——GitHub cron 连续两天整轮丢失，
    09:00 才补发太晚。提前到 07:30 可让 07:xx 落点的小时任务尽早补发，
    补跑先挂号占位、在 daily-fetch 内部等到 08:00 再抓（见 wait_for_nav），
    既不抓空、也避免 08:00 后重复补发；
  - 只在 07:30–11:59 窗口检查，避免夜间误触发（保持夜间不推送规则）；
  - daily-fetch：查当天 07:00 后是否有 run —— 无则 dispatch 补跑（带 wait_for_nav=true）；
  - bugcheck-cloud：查当天 09:00 后是否有 run —— 无则 dispatch 补跑；
    判定起点未到（当前 < 09:00）时直接跳过，防窗口提前后在 07:xx 误补发；
  - 含 queued / in_progress / completed 任意状态都算已触发；已触发则跳过。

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
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# E284（2026-12-18）：窗口起点 07:30 → 08:10。外部 cron-job.org CJC-MORNING-1
# 07:58 稳定触发，看门狗只在 08:10 后仍无当日 run 时才补发，避免与外部轮重复排队；
# 判定阈值仍从 07:00 起（TARGETS 的 start_hour=7），能识别 07:58 外部轮不重复 dispatch。
WINDOW_START = 8
WINDOW_START_MIN = 10     # 08:10 整开始检查；08:00–08:09 不触发（等外部 07:58 轮）
WINDOW_END = 12
API_BASE = "https://api.github.com/repos/%s/actions/workflows" % REPO

# (workflow 文件名, 当天判定起点北京时间小时, 中文说明, dispatch inputs)
# daily-fetch 带 wait_for_nav=true：补跑若落在 08:00 前，先挂号占位、内部等到 08:00 再抓，
# 避免源端未披露时抓空（2026-11-27 事故：07:42 落点当天 T-1 达标 0/104）。
TARGETS = [
    ("daily-fetch.yml", 7, "早间数据抓取", {"skip_push": "false", "wait_for_nav": "true"}),
    ("bugcheck-cloud.yml", 9, "每日全站排查", {}),
]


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


def check_one(wf, start_hour, label, inputs, now, dry):
    api_url = API_BASE + "/" + wf
    threshold = datetime(now.year, now.month, now.day, start_hour, 0, tzinfo=BJ).astimezone(timezone.utc)
    # 2026-12-03：窗口提前到 07:30 后，09:00 起点的 bugcheck 在 07:xx/08:xx 会被误判为「漏跑」。
    # 判定起点未到就跳过，避免每天提前 dispatch 一个多余的全站排查。
    if now.astimezone(timezone.utc) < threshold:
        print("看门狗：%s 判定起点 %02d:00 未到（当前 %s），跳过" %
              (wf, start_hour, now.strftime("%H:%M")))
        return
    runs = api("GET", api_url + "/runs?per_page=50").get("workflow_runs", [])
    today = []
    for r in runs:
        c = parse_created(r.get("created_at"))
        if c and c >= threshold:
            today.append((r.get("created_at"), r.get("status"), r.get("conclusion")))
    if today:
        print("看门狗：今天 %02d:00 后已有 %d 个 %s run（最新 %s / %s / %s），不补发" %
              (start_hour, len(today), wf, today[0][0], today[0][1], today[0][2]))
        return
    print("看门狗：今天 %02d:00 后无 %s run，补发%s" % (start_hour, wf, label))
    if dry:
        print("[dry-run] 不实际 dispatch")
        return
    api("POST", api_url + "/dispatches", {"ref": "main", "inputs": inputs})
    print("看门狗：已 dispatch %s（ref=main, inputs=%s）" % (wf, inputs))


def main():
    dry = "--dry-run" in sys.argv
    now = datetime.now(BJ)
    # E284：窗口起点 08:10。hour==8 时要求分钟 >= 10。
    in_window = (WINDOW_START < now.hour < WINDOW_END) or \
                (now.hour == WINDOW_START and now.minute >= WINDOW_START_MIN)
    if not in_window:
        print("看门狗：北京时间 %s 不在早间窗口 %d:%02d–%d:00，跳过" %
              (now.strftime("%Y-%m-%d %H:%M"), WINDOW_START, WINDOW_START_MIN, WINDOW_END))
        return 0

    tok = token()
    if not tok and not dry:
        print("::warning::看门狗无 GitHub token，无法检查/补发", file=sys.stderr)
        return 0

    for wf, start_hour, label, inputs in TARGETS:
        try:
            check_one(wf, start_hour, label, inputs, now, dry)
        except Exception as exc:
            # 单个 workflow 检查失败不影响另一个
            print("::warning::看门狗检查 %s 失败：%s" % (wf, str(exc)[:150]), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
