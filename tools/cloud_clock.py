"""云端定时器（cron-job.org）配置助手 —— E134 / E262 / E394。

背景（2026-12-08 事故）：早间 daily-fetch 07:30 未触发。根因是两层同时失效——
  ① 本机 07:30 没开机（事件日志 6005 显示 08:44 才开机），Windows 任务 / WorkBuddy
     automation 都依赖本机在线，只能开机后补跑；
  ② GitHub Actions 原生 cron 是 best-effort，当天北京 00:03→08:49 长达 8h46m
     所有 schedule 事件（含 hourly 看门狗）整轮停摆。
本地兜底与 GitHub cron 共用同一失效窗口，必须有一个 7×24 完全独立的外部时钟。

本脚本配合 cron-job.org（免费）使用：job 在国际云端直接 POST GitHub workflow_dispatch
API，完全绕开本机与 GitHub cron。重复触发是安全的（详见下文「去重」）。

2026-12-16 E262 扩展：从「只覆盖早间净值」扩到 6 个 job——
  · CJC-MORNING-1/2（E134/E135 原有，不动）：dispatch daily-fetch.yml
  · CJC-NEWPROD-1/2/3（E262 新增）：dispatch newprod-watch.yml，覆盖新品三时段，
    根治 12-16 下午「GitHub 全局 cron 丢事件致 17:30 新品整段未落地」。
  · CJC-WATCHDOG-HOURLY（E262 新增）：dispatch nav-ccb.yml，其末尾挂了
    morning_watchdog.py + newprod_watchdog.py（E260），每小时给看门狗一次执行机会，
    即使 GitHub schedule 全局停摆也能兜底补跑净值/新品。

2026-12-16 E265 扩展：扩到 7 个 job——
  · CJC-EVENING（E265 新增）：21:55 dispatch daily-fetch.yml，兜底 21:50 晚轮
    （GitHub 原生 cron 单点、两个看门狗窗口均不覆盖）。payload 用 skip_push=true
    显式静默：长图/小红书图/微信推送/推送标记全跳过，只更数据，复刻晚轮语义。
    21:50 原生与 21:55 兜底都只更数据不推，重复由 nav-data 组串行 +「无数据变化」
    快速结束去重，安全。

2026-12-17 E271 扩展：扩到 8 个 job——
  · CJC-BUGCHECK-DAILY（E271 新增）：每日 06:00 dispatch bugcheck-cloud.yml，
    给「每日全站排查 + 排查报告邮件」加外部闹钟。根治 12-17 早间排查邮件漏发：
    本地 WorkBuddy automation 06:00 未按时触发 + GitHub 原生 09:00 cron 丢事件 +
    watchdog 只记日志三重失效，导致当天没有任何一路 dispatch 邮件。外部时钟不依赖
    本机与 GitHub cron，06:00 准时唤起云端全站排查并发出报告邮件。
    payload 只需 {"ref":"main"}——bugcheck-cloud.yml 的 workflow_dispatch 无 inputs，
    传多余 inputs 会 422（E263 教训）。重复 dispatch 安全：concurrency group
    bugcheck-cloud 串行 + cloud_bugcheck 的 push_once bugcheck 当日闸门，一天只发一封。

2026-12-29 E394 扩展：扩到 9 个 job——
  · CJC-NAV-PREFETCH（E394 新增）：每日 07:45 dispatch nav-prefetch.yml，
    给 E393 双阶段①「07:30 快源预抓」加独立外部时钟。GitHub 原生早间槽实测
    0 准时、排队 10~45min，而预抓窗口仅 07:15–07:59，排队 >29min 落地即跳过；
    外部时钟 dispatch 延迟 3–8 秒，07:45 触发恰在快源披露 07:44–07:49 之后、
    08:00 主轮之前，且留 10–15min 完成与提交。payload 仅 {"ref":"main"}
    （nav-prefetch.yml 的 workflow_dispatch 无 inputs，多传会 422）。
    重复触发由 07:15–07:59 窗口守卫 + finishedDate 当日幂等 + nav-data 串行组去重。

去重（重复 dispatch 安全）：
  - 净值：concurrency group=nav-data + queue:max 串行化；「无数据变化」快速结束；
    E128 推送标记保证一天只推一次三连推。
  - 新品：newprod_watch.py 用 newprod_seen.json 指纹基线去重，无新增静默；每天最多 3 条。
  - E260 newprod_watchdog 查「当天该时段起点后有无 newprod-watch run」，有则跳过。
    外部时钟的 11:10/14:40/17:40 特意落在 watchdog 窗口起点（11:05/14:35/17:35）
    之后，使 watchdog 能识别到已有 run 而不再 dispatch，避免无谓重复抓取。

用法：
  python tools/cloud_clock.py              # 打印全部 9 个 job 的完整配置（token 占位，可安全分享）
  python tools/cloud_clock.py --header     # 打印真实 Authorization header（仅本机运行，勿外泄）
  python tools/cloud_clock.py --check      # 查询今天 07:00 后 daily-fetch 的 run 情况
  python tools/cloud_clock.py --check-newprod   # 查询今天新品三时段的 newprod-watch run
  python tools/cloud_clock.py --test       # 真实 dispatch 一次早间 job（验证配置，返回 204 即成功）
  python tools/cloud_clock.py --test-newprod   # 真实 dispatch 一次新品哨兵（验证配置）
  python tools/cloud_clock.py --test-watchdog  # 真实 dispatch 一次 nav-ccb 看门狗（验证配置）
  python tools/cloud_clock.py --test-evening   # 真实 dispatch 一次晚轮兜底（验证配置，skip_push 静默）
  python tools/cloud_clock.py --test-bugcheck  # 真实 dispatch 一次排查邮件闹钟（验证配置）
  python tools/cloud_clock.py --check-bugcheck # 查询今天 06:00 后 bugcheck-cloud 的 run
  python tools/cloud_clock.py --test-prefetch  # 真实 dispatch 一次 07:45 快源预抓（验证配置）
  python tools/cloud_clock.py --check-prefetch # 查询今天 07:00 后 nav-prefetch 的 run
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
API_BASE = "https://api.github.com/repos/%s/actions/workflows" % REPO

# 早间净值载荷（E134/E135）
# E284（2026-12-18）：CJC-MORNING-1 提前到 07:58 并带 wait_for_nav=true——
# 早于 08:00 挂号占位，daily-fetch 内部守卫循环到 ≥08:00:00 再抓；
# 07:58 轮完成推送后，09:00 的 CJC-MORNING-2 会被 workflow 白天幂等闸门秒退。
PAYLOAD_MORNING1 = {"ref": "main", "inputs": {"skip_push": "false", "wait_for_nav": "true"}}
PAYLOAD = {"ref": "main", "inputs": {"skip_push": "false", "wait_for_nav": "false"}}
# 新品哨兵载荷（E262）：正常监测、真推送；不要 init_baseline=true（会重建基线不推送）
PAYLOAD_NEWPROD = {"ref": "main", "inputs": {"init_baseline": "false", "dry_run": "false"}}
# 小时看门狗载荷（E262）：nav-ccb 默认 limit=26，只刷新少量，重点在末尾两个 watchdog
PAYLOAD_WATCHDOG = {"ref": "main", "inputs": {"limit": "26"}}
# 晚轮兜底载荷（E265）：skip_push=true 显式静默——只更新数据、不生成图、不推微信。
# 21:50 原生晚轮靠 notify.py 夜间门禁不推；外部兜底用 skip_push 双保险，绝不会误推。
PAYLOAD_EVENING = {"ref": "main", "inputs": {"skip_push": "true", "wait_for_nav": "false"}}
# 排查邮件闹钟载荷（E271）：bugcheck-cloud.yml 的 workflow_dispatch 无 inputs，
# 只能传 ref，传多余 inputs 会 422（E263 教训）。重复触发由 push_once 当日闸门去重。
PAYLOAD_BUGCHECK = {"ref": "main"}
# 快源预抓闹钟载荷（E394）：nav-prefetch.yml 的 workflow_dispatch 无 inputs，
# 只能传 ref，传多余 inputs 会 422（E263 教训）。窗口守卫 + 当日幂等保证重复安全。
PAYLOAD_PREFETCH = {"ref": "main"}

# 每个 job: name / cron(北京时间) / bjt / role / wf / payload
# 时间按 E134 实测设计：云端 dispatch 排队仅 3–8 秒，抓取整轮 ~4 分钟；
# 新品三时段 11:10/14:40/17:40 落在 E260 watchdog 窗口起点之后（11:05/14:35/17:35），
# 让 watchdog 查到已有 run 而跳过；小时看门狗 :35 错开 GitHub 原生 nav-ccb 的 :37。
JOBS = [
    dict(name="CJC-MORNING-1", cron="58 7 * * *", bjt="07:58",
         role="早间净值主触发（07:58 挂号，wait_for_nav=true 等到 08:00 再抓；E284）",
         wf=WF, payload=PAYLOAD_MORNING1),
    dict(name="CJC-MORNING-2", cron="00 09 * * *", bjt="09:00",
         role="早间净值兜底（主轮已推送则被白天幂等闸门秒退；E284）",
         wf=WF, payload=PAYLOAD),
    dict(name="CJC-NEWPROD-1", cron="10 11 * * *", bjt="11:10",
         role="新品哨兵上午时段（覆盖上午发布；dispatch newprod-watch.yml，E262）",
         wf="newprod-watch.yml", payload=PAYLOAD_NEWPROD),
    dict(name="CJC-NEWPROD-2", cron="40 14 * * *", bjt="14:40",
         role="新品哨兵午后时段（覆盖午后发布，E262）",
         wf="newprod-watch.yml", payload=PAYLOAD_NEWPROD),
    dict(name="CJC-NEWPROD-3", cron="40 17 * * *", bjt="17:40",
         role="新品哨兵傍晚时段（覆盖傍晚发布，E262；根治 12-16 17:30 未落地）",
         wf="newprod-watch.yml", payload=PAYLOAD_NEWPROD),
    dict(name="CJC-WATCHDOG-HOURLY", cron="35 * * * *", bjt="每小时 :35",
         role="小时看门狗（dispatch nav-ccb.yml 触发末尾 morning/newprod watchdog，E262）",
         wf="nav-ccb.yml", payload=PAYLOAD_WATCHDOG),
    dict(name="CJC-EVENING", cron="55 21 * * *", bjt="21:55",
         role="晚间净值兜底（dispatch daily-fetch.yml，skip_push=true 静默只更数据，E265）",
         wf=WF, payload=PAYLOAD_EVENING),
    dict(name="CJC-BUGCHECK-DAILY", cron="0 6 * * *", bjt="06:00",
         role="排查报告邮件闹钟（每日 06:00 dispatch bugcheck-cloud.yml，全站排查+邮件，E271）",
         wf="bugcheck-cloud.yml", payload=PAYLOAD_BUGCHECK),
    dict(name="CJC-NAV-PREFETCH", cron="45 7 * * *", bjt="07:45",
         role="快源预抓外部时钟（每日 07:45 dispatch nav-prefetch.yml，E393 双阶段① 独立兜底，E394）",
         wf="nav-prefetch.yml", payload=PAYLOAD_PREFETCH),
]


def job_url(wf):
    return API_BASE + "/" + wf + "/dispatches"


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
    print("cron-job.org 云端定时器配置（时区统一选 Asia/Shanghai，共 %d 个 job）" % len(JOBS))
    print("=" * 72)
    print("前 2 个为早间净值（E134/E135 原有，勿改）；中间 4 个为 E262 新增；"
          "第 7 个为 E265 晚轮兜底；第 8 个为 E271 排查邮件闹钟；"
          "末 1 个为 E394 快源预抓外部时钟。\n")
    for j in JOBS:
        print("-" * 72)
        print("Title      :", j["name"])
        print("Schedule   :", j["cron"], "(Asia/Shanghai → %s)" % j["bjt"])
        print("           角色：%s" % j["role"])
        print("URL        :", job_url(j["wf"]))
        print("Method     : POST")
        print("Headers    :")
        print("  Authorization: Bearer <GITHUB_TOKEN>")
        print("  Accept: application/vnd.github+json")
        print("  Content-Type: application/json")
        print("  X-GitHub-Api-Version: 2022-11-28")
        print("Body       :", json.dumps(j["payload"], separators=(",", ":")))
    print("-" * 72)
    print("\n说明：")
    print("1. <GITHUB_TOKEN> 用一个 fine-grained token：仅授权 wealth-dashboard 仓库，")
    print("   Permissions 只开 Actions: read and write，有效期设最长，随时可撤销。")
    print("2. 同一 workflow 的多个 job 错峰互为冗余；重复 dispatch 由各自基线去重，安全。")
    print("3. 用 --header 打印本机现有令牌的完整 header（勿贴到公开场合）。")
    print("4. --check 查早间净值 run；--check-newprod 查新品三时段；--check-bugcheck 查排查闹钟 run；"
          "--check-prefetch 查快源预抓 run。")
    print("5. --test / --test-newprod / --test-watchdog / --test-evening / --test-bugcheck /"
          " --test-prefetch 立即验证（204 成功）。")
    print("6. 务必给每个 job 开启失败通知（邮件/Webhook），否则 cron-job.org 自身静默")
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


def _parse_created(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def _check_workflow(wf, hour, label):
    now = datetime.now(BJ)
    threshold = datetime(now.year, now.month, now.day, hour, 0, tzinfo=BJ).astimezone(timezone.utc)
    # 查询 run 列表要用 /runs，不是 /dispatches（后者只接受 POST，GET 返回 404）
    status, body = api("GET", API_BASE + "/" + wf + "/runs?per_page=30")
    if status != 200:
        print("查询失败 HTTP %s：%s" % (status, body))
        return 1
    hits = []
    for r in body.get("workflow_runs", []):
        c = _parse_created(r.get("created_at"))
        if c and c >= threshold:
            hits.append((r.get("created_at"), r.get("event"), r.get("status"), r.get("conclusion")))
    print("今天（北京 %s）%02d:00 后 %s run 数：%d" % (now.strftime("%Y-%m-%d"), hour, label, len(hits)))
    for h in hits[:12]:
        print("  ", h)
    if not hits:
        print("  !! 尚无 run —— 检查 cron-job.org 对应 job 的最近执行日志")
    return 0


def check():
    return _check_workflow(WF, 7, "daily-fetch")


def check_newprod():
    return _check_workflow("newprod-watch.yml", 10, "newprod-watch（新品三时段）")


def check_bugcheck():
    return _check_workflow("bugcheck-cloud.yml", 6, "bugcheck-cloud（排查邮件闹钟）")


def check_prefetch():
    return _check_workflow("nav-prefetch.yml", 7, "nav-prefetch（07:45 快源预抓）")


def _test_job(name):
    job = next((j for j in JOBS if j["name"] == name), None)
    if job is None:
        print("未知 job:", name)
        return 1
    status, body = api("POST", job_url(job["wf"]), job["payload"])
    if status in (200, 201, 204):
        print("dispatch %s 成功 HTTP %s —— 约 1-2 分钟后 GitHub 会出现新 run" % (name, status))
        return 0
    print("dispatch %s 失败 HTTP %s：%s" % (name, status, body))
    return 1


def test_dispatch():
    return _test_job("CJC-MORNING-1")


def main():
    if "--header" in sys.argv:
        return show_header()
    if "--check" in sys.argv:
        return check()
    if "--check-newprod" in sys.argv:
        return check_newprod()
    if "--check-bugcheck" in sys.argv:
        return check_bugcheck()
    if "--check-prefetch" in sys.argv:
        return check_prefetch()
    if "--test-prefetch" in sys.argv:
        return _test_job("CJC-NAV-PREFETCH")
    if "--test-bugcheck" in sys.argv:
        return _test_job("CJC-BUGCHECK-DAILY")
    if "--test-newprod" in sys.argv:
        return _test_job("CJC-NEWPROD-1")
    if "--test-watchdog" in sys.argv:
        return _test_job("CJC-WATCHDOG-HOURLY")
    if "--test-evening" in sys.argv:
        return _test_job("CJC-EVENING")
    if "--test" in sys.argv:
        return test_dispatch()
    show_config()
    return 0


if __name__ == "__main__":
    sys.exit(main())
