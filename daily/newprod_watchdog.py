"""E260 新品哨兵调度加固看门狗（挂在每小时任务 nav-ccb 末尾，if: always）。

背景（2026-12-16）：
  - 新品哨兵 newprod-watch.yml 是「新建 workflow」，GitHub 对新建/刚改过 cron 的
    schedule 存在首次启用延迟（best-effort，且官方仅保证默认分支 + 错峰减延迟）；
  - 12-16 当天该 workflow 15:46 才推上 main，11:00/14:30 两个挂号点根本没生效，
    全天只有 1 次运行且是手动 workflow_dispatch（15:47）；
  - 本机外部 dispatch 自动化（external_dispatch.py 等）全部 PAUSED，Github 侧
    fetch-watchdog 也只覆盖 daily-fetch，没有任何东西兜底新品哨兵。
  => 新品哨兵目前完全依赖自身新建 cron，一旦首次启用延迟/高负载丢队，整个时段漏抓。

加固方案（沿用 morning_watchdog.py 的成功模式）：
  - nav-ccb（每小时 :37）实测稳定触发、cron 早已生效。挂在它末尾每小时跑一次；
  - 只在三个「落地窗口」内检查：11:10–11:50 / 14:40–15:20 / 17:40–18:20（北京），
    :37 的小时任务正好落在每个窗口内（11:37/14:37 略早→用 14:40 起点需注意，见下）；
  - 每个时段查当天该时段挂号时刻之后是否已有 newprod-watch run（含 queued/
    in_progress/completed 任意状态）；无则 API dispatch 一次补跑；
  - 哨兵自身用指纹基线 newprod_seen.json 去重，重复 dispatch 不会重复推送，幂等安全。

时段判定（北京时间，created_at 由 UTC 换算后按北京日比较）：
  挂号 11:00（UTC 03:00）→ 落地约 11:30；判定起点 11:05，窗口 11:05–13:00
  挂号 14:30（UTC 06:30）→ 落地约 15:00；判定起点 14:35，窗口 14:35–16:00
  挂号 17:30（UTC 09:30）→ 落地约 18:00；判定起点 17:35，窗口 17:35–19:00
  判定起点 = 挂号时刻 + 5 分钟。窗口跨 2 小时，让 nav-ccb 的 :37 轮每时段覆盖两次
  （如傍晚 17:37 + 18:37）：前一轮挂号刚过时若 run 尚未生成，后一轮再兜一次，
  降低「排队延迟导致 run 晚于 :37 生成而误判漏跑」的概率。重复 dispatch 由哨兵
  指纹基线去重，不会重复推送，仅多跑一次抓取，安全。

用法：
  python daily/newprod_watchdog.py            # 正常运行（GitHub Actions 内）
  python daily/newprod_watchdog.py --dry-run  # 只打印判定，不 dispatch（本地核验）
  python daily/newprod_watchdog.py --force    # 忽略「已有 run」去重（排障用）
  python daily/newprod_watchdog.py --slot-check   # E295 时段幂等闸门（newprod-watch.yml 开头调用）
  python daily/newprod_watchdog.py --slot-mark YYYY-MM-DD#时段名  # E295 标记该时段已完成
环境变量：GITHUB_TOKEN（CI 注入，需 actions: write；本地回退读 .git/git-credentials）。
"""
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

BJ = timezone(timedelta(hours=8))
REPO = "tristarowe/wealth-dashboard"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WF = "newprod-watch.yml"
API_BASE = "https://api.github.com/repos/%s/actions/workflows" % REPO

# (时段名, 判定起点小时, 判定起点分钟, 窗口结束小时, 挂号北京时间说明)
# 判定起点 = 挂号时刻 + 5 分钟；窗口跨 2 小时（结束小时 = 起点小时 + 2），让
# nav-ccb 每小时 :37 轮每时段覆盖两次（如傍晚 17:37 + 18:37）。
SLOTS = [
    ("上午", 11, 5,  13, "11:00 挂号 / 约 11:30 落地"),
    ("午后", 14, 35, 16, "14:30 挂号 / 约 15:00 落地"),
    ("傍晚", 17, 35, 19, "17:30 挂号 / 约 18:00 落地"),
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
        "User-Agent": "newprod-watchdog",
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
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def current_slot(now):
    """返回当前北京时间所处的时段索引；不在任何窗口返回 None。"""
    for i, (_name, sh, sm, eh, _desc) in enumerate(SLOTS):
        start = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
        end = now.replace(hour=eh, minute=0, second=0, microsecond=0)
        if start <= now < end:
            return i
    return None


STATE_PATH = os.path.join(ROOT, "daily", "newprod_slot_done.json")


def slot_key(now=None):
    """E295：当前北京时段幂等键 YYYY-MM-DD#时段名；不在任何时段返回空串。"""
    now = now or datetime.now(BJ)
    idx = current_slot(now)
    if idx is None:
        return ""
    return "%s#%s" % (now.strftime("%Y-%m-%d"), SLOTS[idx][0])


def load_slot_done():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("done"), dict):
            return data
    except Exception:
        pass
    return {"done": {}}


def is_slot_done(key):
    if not key or "#" not in key:
        return False
    date, name = key.split("#", 1)
    return name in (load_slot_done().get("done") or {}).get(date, [])


def api_slot_started(key):
    """E388：API 兜底时段闸门。

    同窗口双调度（小时看门狗 + 外部 CJC）虽由 concurrency single 串行，但若前一轮
    推送后 git rebase 失败、newprod_slot_done.json 未落盘 main，后一轮仍读到旧基线
    而重复推送。故在推送前用 Actions API 检查：本时段是否已有更早的已完成 run；
    有则一律视为已执行，直接跳过（与 check_slot 的「已有 run 不补发」口径一致）。
    """
    tok = token()
    run_id = os.environ.get("GITHUB_RUN_ID") or ""
    if not tok or not key or "#" not in key or not run_id.isdigit():
        return False
    date_s, name = key.split("#", 1)
    idx = next((i for i, s in enumerate(SLOTS) if s[0] == name), None)
    if idx is None:
        return False
    _n, sh, sm, eh, _desc = SLOTS[idx]
    try:
        start_bj = datetime.strptime(date_s, "%Y-%m-%d").replace(hour=sh, minute=sm, tzinfo=BJ)
    except ValueError:
        return False
    start = start_bj.astimezone(timezone.utc)
    end = start_bj.replace(hour=eh).astimezone(timezone.utc)
    try:
        runs = api("GET", API_BASE + "/" + WF + "/runs?per_page=30").get("workflow_runs", [])
    except Exception as exc:  # noqa: BLE001  网络/权限失败回退本地基线
        print("E388 API 兜底闸门查询失败（回退本地基线）：%s" % str(exc)[:120], file=sys.stderr)
        return False
    for r in runs:
        rid = str(r.get("id") or "")
        c = parse_created(r.get("created_at"))
        if (rid.isdigit() and int(rid) < int(run_id) and c and start <= c < end
                and r.get("status") == "completed"):
            print("E388 API 兜底闸门：本时段已有更早的已完成 run %s（%s），跳过防重推" %
                  (rid, r.get("created_at")))
            return True
    return False


def mark_slot_done(key):
    """E295：标记某时段已完成（只保留最近 7 天），同时间段第二次触发直接退出。"""
    if not key or "#" not in key:
        return False
    date, name = key.split("#", 1)
    state = load_slot_done()
    done = state.setdefault("done", {})
    arr = done.setdefault(date, [])
    if name not in arr:
        arr.append(name)
    for old in sorted(done.keys())[:-7]:
        done.pop(old, None)
    state["updated"] = datetime.now(BJ).strftime("%Y-%m-%d %H:%M:%S")
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, STATE_PATH)
    return True


def check_slot(idx, now, dry, force):
    name, sh, sm, eh, desc = SLOTS[idx]
    threshold = now.replace(hour=sh, minute=sm, second=0, microsecond=0).astimezone(timezone.utc)
    runs = api("GET", API_BASE + "/" + WF + "/runs?per_page=50").get("workflow_runs", [])
    today = []
    for r in runs:
        c = parse_created(r.get("created_at"))
        if c and c >= threshold:
            today.append((r.get("created_at"), r.get("status"), r.get("conclusion"),
                          r.get("event")))
    if today and not force:
        print("看门狗[%s]：%s 之后已有 %d 个 %s run（最新 %s / %s / %s / event=%s），不补发" %
              (name, "%02d:%02d" % (sh, sm), len(today), WF,
               today[0][0], today[0][1], today[0][2], today[0][3]))
        return
    print("看门狗[%s]：%s 之后无 %s run（%s），补发" % (name, "%02d:%02d" % (sh, sm), WF, desc))
    if dry:
        print("[dry-run] 不实际 dispatch")
        return
    api("POST", API_BASE + "/" + WF + "/dispatches", {"ref": "main"})
    print("看门狗[%s]：已 dispatch %s（ref=main）" % (name, WF))


def main():
    if "--slot-check" in sys.argv:
        key = slot_key()
        done = is_slot_done(key) or api_slot_started(key)
        skip = "true" if done else "false"
        print("E295 时段闸门：slot_key=%s done=%s skip=%s" % (key or "(不在时段)", done, skip))
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a", encoding="utf-8") as f:
                f.write("skip=%s\nslot_key=%s\n" % (skip, key))
        return 0
    if "--slot-mark" in sys.argv:
        i = sys.argv.index("--slot-mark")
        key = (sys.argv[i + 1] if len(sys.argv) > i + 1 and not sys.argv[i + 1].startswith("--")
               else slot_key())
        ok = mark_slot_done(key)
        print("E295 标记时段完成：slot_key=%s ok=%s" % (key or "(空)", ok))
        return 0 if ok else 1
    dry = "--dry-run" in sys.argv
    force = "--force" in sys.argv
    now = datetime.now(BJ)
    idx = current_slot(now)
    if idx is None:
        wins = " / ".join("%02d:%02d-%02d:00" % (s[1], s[2], s[3]) for s in SLOTS)
        print("看门狗：北京时间 %s 不在新品哨兵窗口（%s），跳过" %
              (now.strftime("%Y-%m-%d %H:%M"), wins))
        return 0

    tok = token()
    if not tok and not dry:
        print("::warning::看门狗无 GitHub token，无法检查/补发", file=sys.stderr)
        return 0

    try:
        check_slot(idx, now, dry, force)
    except Exception as exc:
        # API 失败只告警不让每小时任务失败
        print("::warning::新品哨兵看门狗检查失败：%s" % str(exc)[:150], file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
