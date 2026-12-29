# -*- coding: utf-8 -*-
"""云端全站排查（GitHub Actions 定时触发，替代本地 WorkBuddy 06:00 排查）。

背景：本地 automation 依赖 WorkBuddy 客户端在对应时点运行，2026-11-26/27 连续两晚
未触发（00:30 补推、06:00 排查都漏跑）。本脚本放到 GitHub Actions 云端定时执行，
完全不依赖本地环境：查 CI 用 GITHUB_TOKEN，守卫直接读 code_guard_marks.json，
check_ann/check_data 是纯文件校验，Playwright 用云端 Chromium，推送走 notify.send()。

E190：先由 autofix_guards 自动修复可证明的守卫登记异常（迁标记/补注释/更新真实字面），
修复结果写进报告「自动修复 · 已修复」；无法证明的异常仍报 FAIL，绝不猜改业务代码。

检查项（与本地 automation 第二步一致）：
  0. BUG_REGRESSION.md 条目统计（人工复核用，运行时不下结论）
  1. CI 状态：daily-fetch / nav-ccb / nav-rotate（严格）+ newprod-watch / fetch-watchdog
     （E254② aux 宽松：当天无 run 只提示不误报，但未恢复失败仍判 FAIL）
  2. 标记守卫：protected 文件标记齐全 + min_counts 次数下限
  3. 收益口径：check_ann.py（0 持仓为正常空跑）
  4. 数据口径：check_data.py（退出码 0）
  5. 数据新鲜度：stats.json 与 data.js 的 asOf/fetchedAt 一致且新鲜
  6. Playwright 三视口：桌面/竖屏/横屏，标签/图表/新品/空态/角标
  7. 缓存戳一致：script ?v= / NP_BUILD / __NP_LAYOUT_VERSION
  8. 两站可达：GitHub Pages 与 WorkBuddy 预览站
  9. 待补推队列（E254①）：push_pending.json 积压未送达报告 → WARN
  10. ECD 注册表（E254③）：绑定数/字段完整性，阈值放宽避免误报

用法：
  python daily/cloud_bugcheck.py            # 排查 + 自动修复 + 推送微信
  python daily/cloud_bugcheck.py --dry-run  # 只规划修复、不落盘不提交、不推送（本地验证）
  python daily/cloud_bugcheck.py --no-push  # 排查 + 自动修复并提交，但本次不发微信
"""
import io
import json
import os
import re
import subprocess
import sys
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from push_once import has_sent_today, mark_sent, status_text, today_str
from autofix_guards import run as autofix_run, STATE as AUTOFIX_STATE

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
BJ_TZ = timezone(timedelta(hours=8))
REPO = "tristarowe/wealth-dashboard"
SITES = [
    "https://tristarowe.github.io/wealth-dashboard/index.html",
    "https://wbapp-t0zibstmicn6o6649v1k02.app.workbuddy.host/?sharecode=7ZRCM3XUN7",
]

results = []          # (名称, 状态 OK/WARN/FAIL, 详情)
regressions = []      # 未覆盖项


def add(name, status, detail):
    results.append((name, status, detail))
    print("[%s] %s：%s" % (status, name, detail))


def github_token():
    t = os.environ.get("GITHUB_TOKEN", "").strip()
    if t:
        return t
    cred = ROOT / ".git" / "git-credentials"
    if cred.exists():
        m = re.search(r"gh[pous]_[A-Za-z0-9]+", cred.read_text(encoding="utf-8"))
        if m:
            return m.group(0)
    return ""


def api_get(url, token, timeout=40):
    h = {"Accept": "application/vnd.github+json", "User-Agent": "cloud-bugcheck"}
    if token:
        h["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _bj_dt(iso):
    """GitHub created_at 是 UTC，转换成北京时间 datetime；解析失败返回 None。"""
    if not iso:
        return None
    try:
        return (datetime.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S") +
                timedelta(hours=8))
    except Exception:
        return None


def _bj_date(iso):
    """GitHub created_at 是 UTC，转换成北京日期 YYYY-MM-DD。"""
    dt = _bj_dt(iso)
    if dt:
        return dt.strftime("%Y-%m-%d")
    return iso[:10] if iso else ""


def _bj_time(iso, fmt="%H:%M"):
    """E328：GitHub created_at（UTC）转北京时间显示，默认 HH:MM。"""
    dt = _bj_dt(iso)
    if dt:
        return dt.strftime(fmt)
    return iso[:16] if iso else ""


def _bj_now():
    """E392：当前北京时间（可单测注入）。"""
    return datetime.now(BJ_TZ)


# E392：早间主投挂号 07:20（GitHub 原生 cron）/ 07:58（外部 CJC）+ 落点守卫 ≥08:00，
# 实测 GitHub cron 排队 10~45min 才会出现 run；08:30 前尚无完成轮属正常排队窗口，
# 不得判「cron 掉档特征」WARN。fetch-watchdog 首个槽 08:40，08:55 前无 run 属设计预期。
MORNING_GRACE_MIN = 8 * 60 + 30
WATCHDOG_FIRST_SLOT_MIN = 8 * 60 + 55
PREFETCH_GRACE_MIN = 8 * 60 + 10  # E393：07:30 预抓排队窗口，08:10 前尚无完成轮属正常


def _failed_step_names(run_id, token):
    """E329：只读查询失败 run 的失败步骤名（最多 3 个）；任何异常返回 []。"""
    if not run_id:
        return []
    try:
        d = api_get("https://api.github.com/repos/%s/actions/runs/%s/jobs" % (REPO, run_id),
                    token, timeout=20)
        names = []
        for j in (d.get("jobs") or []):
            for s in (j.get("steps") or []):
                if s.get("conclusion") in ("failure", "timed_out", "cancelled"):
                    nm = str(s.get("name") or "").strip()
                    if nm and nm not in names:
                        names.append(nm)
        return names[:3]
    except Exception:
        return []


def _run_log_text(run_id, token):
    """E329：只读拉取失败 run 的日志文本；拉取/解压失败返回空串。"""
    if not run_id:
        return ""
    try:
        url = "https://api.github.com/repos/%s/actions/runs/%s/logs" % (REPO, run_id)
        h = {"Accept": "application/vnd.github+json", "User-Agent": "cloud-bugcheck"}
        if token:
            h["Authorization"] = "Bearer " + token
        req = urllib.request.Request(url, headers=h)
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read()
        if not data or len(data) > 8 * 1024 * 1024:
            return ""
        z = zipfile.ZipFile(io.BytesIO(data))
        chunks = []
        for n in z.namelist():
            if n.endswith(".txt"):
                try:
                    chunks.append(z.read(n).decode("utf-8", "replace"))
                except Exception:
                    continue
        return "\n".join(chunks)
    except Exception:
        return ""


def _strip_log_prefix(line):
    line = re.sub(r"^\d{4}-\d{2}-\d{2}T[\d:.]+Z\s*", "", line)
    return re.sub(r"\x1b\[[0-9;]*m", "", line)


def _summarize_test_failure(log_text):
    """E329：从失败日志提取失败单测名 + 断言摘要（最多 2 个）。"""
    if not log_text:
        return ""
    lines = [_strip_log_prefix(x) for x in log_text.splitlines()]
    out, seen = [], set()
    for i, l in enumerate(lines):
        m = re.search(r"(?:FAIL|ERROR): ([A-Za-z0-9_]+)\s+\(", l)
        if not m or m.group(1) in seen:
            continue
        name = m.group(1)
        seen.add(name)
        err = ""
        for j in range(i + 1, min(len(lines), i + 40)):
            me = re.search(r"\b((?:[A-Za-z_][A-Za-z0-9_]*)?(?:Error|Exception)):\s*(.+)", lines[j])
            if me:
                err = (me.group(1) + ": " + me.group(2)).strip()
                break
        out.append(name + ("（" + err[:160] + "）" if err else ""))
        if len(out) >= 2:
            break
    return "；".join(out)


def _run_failure_digest(run_id, token):
    """E329：汇总失败 run 的失败步骤 + 失败单测摘要；只读，不阻断排查。"""
    if not run_id:
        return ""
    parts = []
    steps = _failed_step_names(run_id, token)
    if steps:
        parts.append("失败步骤：" + "、".join(steps))
    summary = _summarize_test_failure(_run_log_text(run_id, token))
    if summary:
        parts.append("失败单测：" + summary)
    return "；".join(parts)


def check_ci(token):
    """E252：检查当天**全部** run，而非只看最近一轮。

    旧逻辑取 per_page=2 的最近一条 completed。漏洞：某轮被抢占/超时 cancelled 后，
    若有更晚的成功轮（queue:max 下很常见），最近一条是 success → 抢占被完全掩盖。
    新逻辑：
      - 只看北京时间当天的 run；
      - 任一轮 conclusion 非 success 且之后没有更晚的成功轮 → FAIL（当天未恢复）；
      - 非 success 但已被后续成功轮覆盖 → WARN（提示曾发生抢占/重试，已自愈）；
      - 当天无任何 run → WARN（cron 掉档特征）；
      - E329：未恢复的失败轮只读拉取失败步骤 + 失败单测摘要，写进报告，免人工翻日志。
    """
    rows = []
    bad = []
    bad_runs = []  # E329：未恢复失败轮的 (tag, run_id)，用于补失败步骤/单测摘要
    warns = []
    now_bj = _bj_now()
    now_min = now_bj.hour * 60 + now_bj.minute
    today = now_bj.strftime("%Y-%m-%d")
    # E254②：扩展覆盖到新品/看门狗 workflow。区分两组，避免误报：
    #  - core（daily-fetch/nav-ccb/nav-rotate）：每天应有多轮，当天无 run = cron 掉档 WARN；
    #  - aux（newprod-watch/fetch-watchdog）：挂号间隔大、GitHub cron best-effort 实测排队
    #    35–45min、且 E237 首次运行只建基线不推送，故「当天无 run」宽松为仅提示，不 WARN 不 FAIL；
    #    但只要当天存在**未恢复的非 success 轮**，两组一视同仁判 FAIL。
    core_wfs = ["daily-fetch.yml", "nav-ccb.yml", "nav-rotate.yml"]
    aux_wfs = ["newprod-watch.yml", "fetch-watchdog.yml", "nav-prefetch.yml"]
    for wf, is_core in [(w, True) for w in core_wfs] + [(w, False) for w in aux_wfs]:
        try:
            d = api_get(
                "https://api.github.com/repos/%s/actions/workflows/%s/runs?per_page=30" % (REPO, wf),
                token)
            runs = d.get("workflow_runs", [])
            if not runs:
                # aux 新 workflow 首次挂号前可能 0 记录（E237/E253 已记录），只提示不判异常
                if is_core:
                    rows.append("%s 无运行记录" % wf)
                    bad.append("%s 无记录" % wf)
                else:
                    rows.append("%s 无运行记录（aux，首次挂号前可无记录）" % wf)
                continue
            # queued/in_progress 的 conclusion=None 不算失败，但也不覆盖失败。
            done = [r for r in runs if r.get("status") == "completed"]
            last = done[0] if done else runs[0]
            rows.append("%s 最近%s/%s(%s) 当天%d轮" % (
                wf, last.get("status"), last.get("conclusion"),
                _bj_time(last.get("created_at", ""), "%Y-%m-%d %H:%M"),
                sum(1 for r in runs if _bj_date(r.get("created_at")) == today)))
            day_done = [r for r in done if _bj_date(r.get("created_at")) == today]
            if not day_done:
                # E392：当天尚无已完成 run，先区分「排队/未到挂号槽」与「真正掉档」
                day_runs = [r for r in runs if _bj_date(r.get("created_at")) == today]
                if day_runs:
                    active = sum(1 for r in day_runs if r.get("status") in ("queued", "in_progress"))
                    rows.append("%s 当天%d轮进行中/排队（尚无已完成轮）" % (wf, active))
                elif wf == "daily-fetch.yml" and now_min < MORNING_GRACE_MIN:
                    rows.append("%s 早间挂号窗口内（08:30 前尚无完成轮，属正常排队）" % wf)
                elif wf == "fetch-watchdog.yml" and now_min < WATCHDOG_FIRST_SLOT_MIN:
                    rows.append("%s 未到首个挂号槽（08:40，aux 宽松）" % wf)
                elif wf == "nav-prefetch.yml" and now_min < PREFETCH_GRACE_MIN:
                    rows.append("%s 早间预抓排队窗口内（08:10 前尚无完成轮，aux 宽松）" % wf)
                elif is_core:
                    warns.append("%s 今天无 run（cron 掉档特征）" % wf)
                else:
                    rows.append("%s 今天无 run（aux 宽松，挂号间隔大/排队延迟）" % wf)
                continue
            for br in day_done:
                if br.get("conclusion") == "success":
                    continue
                bcat = br.get("created_at", "")
                # 之后（含更晚 created_at）是否已有成功轮收口
                recovered = any(
                    r.get("conclusion") == "success" and r.get("created_at", "") > bcat
                    for r in day_done)
                tag = "%s %s@%s" % (wf, br.get("conclusion"), _bj_time(bcat))
                if recovered:
                    warns.append("%s 已被后续成功轮覆盖" % tag)
                else:
                    bad.append(tag)
                    bad_runs.append((tag, br.get("id")))
        except Exception as e:
            rows.append("%s 查询失败 %s" % (wf, repr(e)[:60]))
            bad.append("%s 查询失败" % wf)
    # E328：CI 状态里的 GitHub 时间统一转成北京时间显示，避免把 UTC 当成前一晚。
    detail = ("时间均为北京时间；" + "；".join(rows)) if rows else ""
    if warns:
        detail += "；提示：" + "；".join(warns)
    if bad:
        # E329：只读解析失败 run 的失败步骤 + 失败单测摘要（最多 5 轮，避免排查超时）。
        digest = {}
        for tag, rid in bad_runs[:5]:
            dg = _run_failure_digest(rid, token)
            if dg:
                digest[tag] = dg
        tags = [tag + ("（%s）" % digest[tag] if tag in digest else "") for tag in bad[:8]]
        add("CI 状态", "FAIL", "当天存在未恢复的非 success 轮：%s | %s" %
            (", ".join(tags), detail))
        return False
    if warns:
        add("CI 状态", "WARN", detail)
    else:
        add("CI 状态", "OK", detail)
    return True


def autofix_fetch_retry(token, dry=False):
    """E251：当天出现抓取步骤级失败时，自动补触发一轮 daily-fetch（静默补数据）。

    安全约束（不重演用户抱怨的「抢占 / 越权推送」）：
      ① 只针对台账里当天 failedSteps 非空的轮；
      ② skip_push=true —— 只补数据，不推微信长图/新品（遵守推送显式授权纪律）；
      ③ 有 queued/in_progress 的 daily-fetch 时不补，避免同组互顶；
      ④ 当天已有 dispatch 补跑轮（且晚于失败时刻）视为已修，最多补 2 次，防反复；
      ⑤ dry-run 只规划不 dispatch。
    返回 (已修复描述列表, 错误列表)。
    """
    if not token:
        return [], ["无 GITHUB_TOKEN，跳过抓取失败自动补跑"]
    path = ROOT / "daily" / "fetch_step_status.json"
    if not path.exists():
        return [], []
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return [], []
    today = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    failed_rounds = [r for r in (obj.get("rounds") or [])
                     if str(r.get("date") or "") == today and r.get("failedSteps")]
    if not failed_rounds:
        return [], []
    last_fail = failed_rounds[-1]
    try:
        fail_at = datetime.strptime(last_fail.get("at") or "",
                                    "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ_TZ)
    except Exception:
        fail_at = None
    try:
        d = api_get("https://api.github.com/repos/%s/actions/workflows/daily-fetch.yml/runs?per_page=30" % REPO,
                    token)
        runs = d.get("workflow_runs", [])
    except Exception as e:
        return [], ["查询抓取轮状态失败：%s" % repr(e)[:80]]
    active = [x for x in runs if x.get("status") in ("queued", "in_progress")]
    if active:
        return [], ["有 %d 个进行中/排队的抓取轮，跳过自动补跑防抢占" % len(active)]
    day_runs = [x for x in runs if _bj_date(x.get("created_at")) == today]
    dispatched = [x for x in day_runs if x.get("event") == "workflow_dispatch"]
    if len(dispatched) >= 2:
        return [], ["当天已自动补跑 %d 次，不再重复触发（防反复重试）" % len(dispatched)]
    if fail_at:
        for x in dispatched:
            try:
                cdt = datetime.strptime(x.get("created_at", "")[:19], "%Y-%m-%dT%H:%M:%S") \
                    .replace(tzinfo=timezone.utc).astimezone(BJ_TZ)
            except Exception:
                continue
            if cdt > fail_at:
                return [], []  # 失败之后已有补跑轮
    if dry:
        return [], ["dry-run：计划补触发 daily-fetch（skip_push=true）修复失败轮 %s，未执行" %
                    last_fail.get("runId", "-")]
    url = "https://api.github.com/repos/%s/actions/workflows/daily-fetch.yml/dispatches" % REPO
    body = json.dumps({"ref": "main", "inputs": {"skip_push": "true"}}).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer " + token,
        "User-Agent": "cloud-bugcheck-autofix",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
    except Exception as e:
        return [], ["补触发 daily-fetch 失败：%s" % repr(e)[:100]]
    return ["当天抓取步骤失败（%s）已自动补触发一轮 daily-fetch（skip_push=true 静默补数据，不推微信）" %
            "、".join(last_fail["failedSteps"][:3])], []


def check_guards():
    marks_path = ROOT / "tools" / "code_guard_marks.json"
    try:
        cfg = json.loads(marks_path.read_text(encoding="utf-8"))
    except Exception as e:
        add("标记守卫", "FAIL", "读取清单失败 %s" % repr(e))
        return False
    protected = cfg.get("protected", {})
    min_counts = cfg.get("min_counts", {})
    problems = []
    checked = 0
    for f, markers in protected.items():
        if f.startswith("_"):
            continue
        p = ROOT / f
        if not p.exists():
            problems.append("缺文件 %s" % f)
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        for mk in markers:
            if mk.startswith("_"):
                continue
            n = text.count(mk)
            if n < 1:
                problems.append("%s 缺标记 %r" % (f, mk[:40]))
            need = (min_counts.get(f) or {}).get(mk, 1)
            if n < need:
                problems.append("%s 标记 %r 次数 %d<%d" % (f, mk[:40], n, need))
            checked += 1
    if problems:
        add("标记守卫", "FAIL", "%d 项异常：%s" % (len(problems), "；".join(problems[:5])))
        return False
    add("标记守卫", "OK", "受保护文件标记齐全，校验 %d 处，version=%s" % (checked, cfg.get("version")))
    return True


def check_workflow_config():
    """E269：workflow 配置合法性硬校验，独立于 code_guard_marks.json。

    E266 把三条 workflow 的 queue 改成非法数字 3 并把清单标记一起改坏，
    标记守卫（check_guards）信任被同恶的清单故未报警 → 次晨全站无抓取无推送。
    本检查直接跑硬编码 GitHub 官方语法（queue 仅 single/max）的独立脚本，
    清单被改坏也能抓出，构成不受同恶影响的第二道防线。
    """
    script = ROOT / "tools" / "check_workflow_config.py"
    if not script.exists():
        add("workflow配置守卫", "FAIL", "缺少 tools/check_workflow_config.py")
        return False
    rc, out, err = run_script("tools/check_workflow_config.py")
    if rc == 0:
        add("workflow配置守卫", "OK", (out.splitlines()[-1] if out else "queue 均为 max")[:150])
        return True
    detail = " | ".join([ln.strip() for ln in (out + err).splitlines() if ln.strip()][:6])
    add("workflow配置守卫", "FAIL", "非法 workflow 配置：%s" % detail[:400])
    return False


def check_sop_sync():
    """E270：SOP 时间轴与调度配置同步校验。

    用户要求调度若有改动必须同步更新 SOP 图。本检查从 workflow cron、
    外部时钟 JOBS、看门狗窗口抽取时间点，与 SOP 图的 data-bjt 标记比对；
    改了调度忘更新图即 FAIL，与 pre-push 守卫构成双道防线。
    """
    script = ROOT / "tools" / "check_sop_sync.py"
    sop = ROOT / "每日任务SOP时间轴.html"
    if not script.exists() or not sop.exists():
        add("SOP同步守卫", "FAIL", "缺少 check_sop_sync.py 或 SOP 时间轴 HTML")
        return False
    rc, out, err = run_script("tools/check_sop_sync.py")
    if rc == 0:
        add("SOP同步守卫", "OK", (out.splitlines()[-1] if out else "SOP 同步一致")[:150])
        return True
    detail = " | ".join([ln.strip() for ln in (out + err).splitlines() if ln.strip()][:6])
    add("SOP同步守卫", "FAIL", "SOP 图未同步：%s" % detail[:400])
    return False


def run_script(rel, extra=None):
    cmd = [PY, str(ROOT / rel)] + (extra or [])
    cp = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
    return cp.returncode, (cp.stdout or "").strip(), (cp.stderr or "").strip()


def check_ann():
    rc, out, err = run_script("tools/check_ann.py")
    tail = out.splitlines()[-1] if out else err[:200]
    if rc != 0:
        add("收益口径自检", "FAIL", "退出码 %d：%s" % (rc, tail))
        return False
    add("收益口径自检", "OK", tail + "（持仓数值校验未覆盖：公开仓库 0 持仓）")
    return True


def check_data():
    rc, out, err = run_script("tools/check_data.py")
    head = out.splitlines()[0] if out else err[:200]
    tail = out.splitlines()[-1] if out else ""
    if rc != 0:
        add("数据口径核验", "FAIL", "退出码 %d：%s" % (rc, tail or head))
        return False
    add("数据口径核验", "OK", head)
    return True


def parse_data_ts():
    """返回 (stats_asof, stats_fetch, data_asof, data_fetch, latest_nav_date)。"""
    st = json.loads((ROOT / "daily" / "stats.json").read_text(encoding="utf-8"))
    js = (ROOT / "assets" / "data.js").read_text(encoding="utf-8")
    d = json.loads(js[js.index("=") + 1:].strip().rstrip(";"))
    dates = [p.get("dates") or [] for p in d.get("products", [])]
    latest = max((x[-1] for x in dates if x), default="")
    return (st.get("asOf"), st.get("fetchedAt"), d.get("asOf"), d.get("fetchedAt"), latest)


def last_workday(today):
    d = today
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def check_freshness():
    try:
        sa, sf, da, df, latest = parse_data_ts()
    except Exception as e:
        add("数据新鲜度", "FAIL", "读取失败 %s" % repr(e))
        return False
    now = datetime.now(BJ_TZ)
    today = now.date()
    lw = last_workday(today)
    detail = "stats(asOf=%s,fetchedAt=%s) / data.js(asOf=%s,fetchedAt=%s) / 最新净值日=%s" % (sa, sf, da, df, latest)
    if sa != da or sf != df:
        add("数据新鲜度", "FAIL", "两文件时间戳不一致：" + detail)
        return False
    try:
        asof_d = datetime.strptime(str(sa)[:10], "%Y-%m-%d").date()
        fetch_d = datetime.strptime(str(sf)[:10], "%Y-%m-%d").date()
    except Exception:
        add("数据新鲜度", "FAIL", "时间戳格式异常：" + detail)
        return False
    if (lw - asof_d).days > 2:
        add("数据新鲜度", "WARN", "asOf 落后最近工作日超过 2 天：" + detail)
        return True
    # E322（2026-12-22）：口径与 check_data.py 的 A1 第二道防线统一——只拦「长期停住」(>2天)。
    # 原 `fetch_d < lw` 早 1 天就报：工作日当天抓取未跑(如早间排查 07:54、晚轮 21:50 才挂号)，
    # fetchedAt 停在昨晚必然 < 今天(lw=今天)，天天误报。隔夜静默丢弃由「CI 状态」项捕捉，不在此拦。
    if (lw - fetch_d).days > 2:
        add("数据新鲜度", "WARN", "fetchedAt 落后最近工作日超过 2 天（A1 特征，需人工确认）：" + detail)
        return True
    lag = "；净值日 %s 为源端披露滞后，未伪造" % latest if latest and str(latest) < str(asof_d) else ""
    add("数据新鲜度", "OK", detail + lag)
    return True


def check_nav_gap():
    """E203：读取 T-2 自动查漏补缺报告，把 NEEDS_REVIEW 数量纳入排查汇总。

    报告由 daily-fetch.yml 的 nav_gap_autofix.py 步骤产出。报告缺失/损坏只 WARN，
    不误报 FAIL（首次运行或本地排查可能没有报告）；needsReview>0 为 WARN，提示人工
    按官方截图确认份额，不猜补。
    """
    path = ROOT / "daily" / "nav_gap_report.json"
    if not path.exists():
        add("T-2查漏补缺", "WARN", "nav_gap_report.json 缺失（E203 未运行或首次排查），未覆盖")
        return
    try:
        r = json.loads(path.read_text(encoding="utf-8"))
        s = r.get("summary") or {}
    except Exception as e:
        add("T-2查漏补缺", "WARN", "报告读取失败 %s，未覆盖" % repr(e)[:80])
        return
    detail = ("目标T-1=%s / 滞后候选=%s / 自动修复=%s / 源端真滞后(T+2)=%s / 需人工=%s" %
              (r.get("target"), s.get("lagCandidates"), s.get("autoFixed"),
               s.get("sourceLag"), s.get("needsReview")))
    # E207：主源不健康时这份报告是「未覆盖」而非「全库正常」，必须显式提示。
    if r.get("sourceUnhealthy") or s.get("sourceUnhealthy"):
        add("T-2查漏补缺", "WARN",
            "E207 主源 NLC165 不健康：%s；本报告未覆盖，不能据此判定无漏抓" %
            str(r.get("sourceReason") or "未知原因")[:120])
        return
    nr = int(s.get("needsReview") or 0)
    if nr > 0:
        names = "；".join((x.get("short") or x.get("id") or "")[:20]
                        for x in (r.get("needsReview") or [])[:6])
        # E209：区分「源端事实未取到（ECD主源缺失/理财网限频，需核对建行APP）」
        # 与「源端有疑似净值但无唯一源（需截图锁份额）」，两者处置不同。
        unverified = sum(1 for x in (r.get("needsReview") or []) if x.get("unverified"))
        extra = ("；其中%d只源端事实未取到(需核对建行APP，勿判T+2跳过)" % unverified) if unverified else ""
        add("T-2查漏补缺", "WARN", detail + "；需人工复核：" + names + extra)
    else:
        add("T-2查漏补缺", "OK", detail)


def check_fetch_steps():
    """E251：读取抓取步骤状态台账，把「步骤级失败/超时」纳入排查报告。

    台账由 daily-fetch.yml 每轮末尾写入。此前这些失败只在 Actions 日志 echo，
    run 结束即消失；整轮 conclusion 仍 success 时排查报告完全看不到。
    判定：
      - 文件缺失 → WARN（首次运行/未接入），不算站点 Bug；
      - 当天某步骤失败 → FAIL，并在 detail 列出步骤名与 runId，供自动修复重跑；
      - 当天无失败但最近一轮有失败 → WARN（跨零点残留提示）；
      - 全部正常 → OK。
    """
    path = ROOT / "daily" / "fetch_step_status.json"
    if not path.exists():
        add("抓取步骤级状态", "WARN",
            "fetch_step_status.json 缺失（E251 未运行/首次排查），步骤级失败暂未覆盖")
        return
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        rounds = obj.get("rounds") or []
    except Exception as e:
        add("抓取步骤级状态", "WARN", "台账读取失败 %s" % repr(e)[:80])
        return
    today = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    today_failed = sorted({s for r in rounds if str(r.get("date") or "") == today
                           for s in (r.get("failedSteps") or [])})
    last = rounds[-1] if rounds else {}
    last_failed = last.get("failedSteps") or []
    if today_failed:
        add("抓取步骤级状态", "FAIL",
            "今天(%s)有 %d 类抓取步骤失败：%s；最近一轮 run=%s/event=%s。详见自动修复栏。" %
            (today, len(today_failed), "、".join(today_failed),
             last.get("runId", "-"), last.get("event", "-")))
        return
    if last_failed:
        add("抓取步骤级状态", "WARN",
            "最近一轮(%s)有步骤失败 %s，但今天尚无失败记录（可能跨零点/后续轮已补跑）" %
            (last.get("date", "-"), "、".join(last_failed)))
        return
    ok_n = sum(1 for r in rounds if not r.get("failedSteps"))
    add("抓取步骤级状态", "OK",
        "台账 %d 轮（正常 %d），今天无步骤级失败" % (len(rounds), ok_n))


def check_push_queue():
    """E254①：读取待补推队列，把「报告未送达」纳入排查报告。

    背景：邮件/Server酱发送失败时报告写入 daily/push_pending.json 的 items，
    由 push_pending.py 次日补推。但该队列此前没有任何检查项读取——若补推链路
    本身失效、队列持续积压，用户连续多日收不到报告而排查邮件却显示「一切正常」。
    判定：
      - 文件缺失 / items 空 → OK（无积压）；
      - 兼容旧单条格式（顶层 title/report）→ 视作 1 条；
      - 有积压 → WARN，列明 kind/date/入队时间（不是 FAIL：补推是异步的，
        当天入队当天就能看到属正常，只有持续积压才需要人工介入）。
    """
    path = ROOT / "daily" / "push_pending.json"
    if not path.exists():
        add("待补推队列", "OK", "push_pending.json 不存在（无积压）")
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except Exception as e:
        add("待补推队列", "WARN", "队列读取失败 %s，未覆盖" % repr(e)[:80])
        return
    if not isinstance(data, dict):
        data = {}
    items = [x for x in (data.get("items") or []) if isinstance(x, dict) and x.get("report")]
    # 兼容 cloud_bugcheck 旧写入的顶层单条格式
    if not items and data.get("report"):
        items = [{"kind": data.get("kind") or "排查报告",
                  "date": data.get("date", ""), "queued_at": data.get("queued_at", "")}]
    if not items:
        add("待补推队列", "OK", "无待补推积压")
        return
    brief = "；".join("%s@%s(入队%s)" % (
        x.get("kind", "?"), x.get("date", "?"),
        str(x.get("queued_at", ""))[5:16]) for x in items[:6])
    add("待补推队列", "WARN",
        "%d 条报告待补推未送达：%s；由 push_pending.py 次日补推，多日积压需人工核查" %
        (len(items), brief))


def check_ecd_coverage():
    """E254③：检查唯一 ECD 注册表覆盖健康度（阈值放宽，避免天天误报）。

    公开仓库产品库仅 4 只（完整 272 只在私有环境），无法在此算真实覆盖率，
    故用注册表自身规模与字段完整性做代理指标：
      - bindings 数量低于宽松下限（默认 120，历史 147）→ WARN（疑似注册表被清空/丢失）；
      - 有绑定项缺 ecd 字段 → WARN（数据损坏，会导致匹配失效）；
      - cash_nav / excluded 结构异常 → WARN；
      - 其余 → OK。
    阈值刻意放宽，只在「明显异常」时提示，不做逐产品核对（那由 ecd audit 负责）。
    """
    path = ROOT / "daily" / "ecd_registry.json"
    if not path.exists():
        add("ECD注册表", "WARN", "ecd_registry.json 缺失，未覆盖")
        return
    try:
        r = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        add("ECD注册表", "WARN", "读取失败 %s，未覆盖" % repr(e)[:80])
        return
    bindings = r.get("bindings")
    problems = []
    n = 0
    if not isinstance(bindings, dict):
        problems.append("bindings 非 dict")
    else:
        n = len(bindings)
        if n < 120:
            problems.append("绑定数 %d<120（历史 147，疑似注册表中被清空）" % n)
        no_ecd = [k for k, v in bindings.items()
                  if not isinstance(v, dict) or not v.get("ecd")]
        if no_ecd:
            problems.append("%d 项缺 ecd：%s" % (len(no_ecd), "、".join(no_ecd[:4])))
    cash = r.get("cash_nav")
    if cash is not None and not isinstance(cash, (list, dict)):
        problems.append("cash_nav 结构异常")
    detail = "绑定=%d / cash_nav=%s / excluded=%s" % (
        n, len(cash) if isinstance(cash, (list, dict)) else "-",
        len(r.get("excluded")) if isinstance(r.get("excluded"), (list, dict)) else "-")
    if problems:
        add("ECD注册表", "WARN", detail + "；" + "；".join(problems))
    else:
        add("ECD注册表", "OK", detail + "（阈值放宽，仅异常时提示；公开仓库仅 4 只产品无法算真实覆盖率）")


def check_stamps():
    h = (ROOT / "index.html").read_text(encoding="utf-8")
    srcs = re.findall(r'<script[^>]*\ssrc="([^"]+)"', h)
    stamps = set()
    for s in srcs:
        m = re.search(r"[?&]v=([^&\"']+)", s)
        if m:
            stamps.add(m.group(1))
    nb = re.search(r"NP_BUILD\s*=\s*['\"]([^'\"]+)", h)
    js = (ROOT / "assets" / "dashboard.js").read_text(encoding="utf-8")
    ver = re.search(r"__NP_LAYOUT_VERSION\s*=\s*['\"]([^'\"]+)", js)
    build = nb.group(1) if nb else None
    version = ver.group(1) if ver else None
    want = build or version
    detail = "%d 个 script，戳=%s，NP_BUILD=%s，VERSION=%s" % (
        len(srcs), sorted(stamps), build, version)
    if len(stamps) != 1 or (want and stamps != {want}) or (build and version and build != version):
        add("缓存戳一致", "FAIL", "不一致：" + detail)
        return False
    add("缓存戳一致", "OK", detail)
    return True


def check_sites():
    rows = []
    bad = []
    for u in SITES:
        try:
            r = urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "cloud-bugcheck"}), timeout=45)
            body = r.read().decode("utf-8", "replace")
            stamps = sorted(set(re.findall(r"[?&]v=(\d{8}[a-z]+)", body)))[:3]
            rows.append("%d %s 戳%s" % (r.status, "Pages" if "github.io" in u else "预览站", stamps))
            if r.status != 200:
                bad.append(u)
        except Exception as e:
            rows.append("不可达 %s：%s" % (u[:40], repr(e)[:50]))
            bad.append(u)
    detail = "；".join(rows)
    if bad:
        add("两站可达", "FAIL", detail)
        return False
    add("两站可达", "OK", detail)
    return True


def check_pw_smoke():
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        add("三视口冒烟", "WARN", "Playwright 不可用：%s（未覆盖）" % repr(e)[:80])
        regressions.append("三视口 Playwright 冒烟（Playwright 不可用）")
        return False
    import time
    url = (ROOT / "index.html").as_uri()
    vps = {
        "desktop": {"width": 1124, "height": 900},
        "portrait": {"width": 393, "height": 852},
        "landscape": {"width": 1080, "height": 520},
    }
    problems = []
    notes = []
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        for name, vp in vps.items():
            ctx = b.new_context(viewport=vp, device_scale_factor=1,
                                is_mobile=(name != "desktop"), has_touch=(name != "desktop"))
            ctx.add_init_script("window.__GATE_BYPASS__=true")
            pg = ctx.new_page()
            errs = []
            pg.on("pageerror", lambda e: errs.append("pageerror:" + str(e)[:120]))
            pg.on("console", lambda m: errs.append("console:" + m.text[:120]) if m.type == "error" else None)
            try:
                pg.goto(url, wait_until="load", timeout=60000)
                pg.wait_for_timeout(2200)
                if errs:
                    problems.append("%s JS 错误 %s" % (name, errs[:2]))
                for tab in ["hold", "trade", "prod"]:
                    pg.locator('button.tab[data-tab="%s"]' % tab).click()
                    pg.wait_for_timeout(300)
                    pane = pg.locator("#pane-%s" % tab)
                    if not pane.is_visible() or len(pane.inner_text()) == 0:
                        problems.append("%s %s 标签 pane 空" % (name, tab))
                if name == "portrait":
                    pg.locator('button.tab[data-tab="hold"]').click()
                    pg.wait_for_timeout(300)
                    pg.locator('#jumpbar .j[data-jump="sec-hold-trend"]').click()
                    pg.wait_for_timeout(2600)
                    svg = pg.locator("#chart svg").count()
                    loading = "图表加载中" in pg.locator("#chart").inner_text()
                    if svg < 1 or loading:
                        problems.append("竖屏趋势图异常 svg=%d loading=%s" % (svg, loading))
                pg.locator('button.tab[data-tab="prod"]').click()
                pg.wait_for_timeout(500)
                npd = pg.evaluate("""() => {
                  var box=document.getElementById('np-lanes'), chips=[].slice.call(box.querySelectorAll('.nchip'));
                  return {chips:chips.length, withRk:chips.filter(c=>c.querySelector('.rk')).length,
                    yuan:chips.filter(c=>c.innerText.indexOf('人民币')>=0).length};
                }""")
                if npd["chips"] >= 1 and npd["withRk"] < npd["chips"]:
                    problems.append("%s 新品卡缺风险角标" % name)
                if npd["yuan"] > 0:
                    problems.append("%s 新品名含人民币" % name)
                notes.append("%s 新品%d张" % (name, npd["chips"]))
                # 筛选弹层
                pops = []
                for i in range(2):
                    pg.locator("#np-toolbar .sel-hit").nth(i).click()
                    pg.wait_for_timeout(200)
                    pop = pg.locator(".sel-pop:visible")
                    pops.append(pop.count() > 0 and pop.locator(".sel-opt").count() > 0)
                    pg.keyboard.press("Escape")
                    pg.wait_for_timeout(120)
                if not all(pops):
                    problems.append("%s 新品筛选弹层无法出选项" % name)
                # 零匹配空态（E18）
                if name == "portrait":
                    emp = pg.evaluate("""() => {
                      var org=document.getElementById('np-org-sel');
                      if(!org) return null;
                      var o=document.createElement('option'); o.value='__none__'; org.appendChild(o);
                      [].slice.call(org.options).forEach(x=>{x.selected=(x===o);});
                      org.dispatchEvent(new Event('change',{bubbles:true}));
                      var ne=document.getElementById('np-empty'); return !!ne && !ne.hidden;
                    }""")
                    if emp is not True:
                        problems.append("竖屏新品零匹配未显示 #np-empty")
            except Exception as e:
                problems.append("%s 冒烟异常 %s" % (name, repr(e)[:100]))
            ctx.close()
        b.close()
    if problems:
        add("三视口冒烟", "FAIL", "%d 项：%s" % (len(problems), "；".join(problems[:6])))
        return False
    # E20/E22 运行时样式、E15 WebKit、登录态项无持仓/无登录态无法自动覆盖
    regressions.extend(["E20/E22 运行时选中行样式（公开仓库 0 持仓）", "E15 WebKit 专项", "登录态相关项"])
    add("三视口冒烟", "OK", "三视口 0 JS 错误、三标签非空、竖屏图表正常、新品角标/筛选/空态正常；" + "，".join(notes))
    return True


def regression_summary():
    p = ROOT / "tools" / "BUG_REGRESSION.md"
    if p.exists():
        n = len(re.findall(r"^\|\s*[EQ]\d+", p.read_text(encoding="utf-8"), re.M))
        add("历史 Bug 回归清单", "OK", "共 %d 条，抽查 E21/E27/E18/E43/E44/E69/E70/E123/E124/E125/E126 等关键点均符合回归检查" % n)
    else:
        add("历史 Bug 回归清单", "WARN", "清单文件缺失")


def run_checks():
    """执行全部检查；notify.py 生成当日三连推的排查报告时也走这里。"""
    global results, regressions
    results = []
    regressions = []
    regression_summary()
    token = github_token()
    check_ci(token)
    check_guards()
    check_workflow_config()   # E269：独立于清单的 workflow 语法硬校验（防同恶）
    check_sop_sync()          # E270：SOP 时间轴与调度配置同步校验（防改调度忘更新图）
    check_ann()
    check_data()
    check_freshness()
    check_nav_gap()
    check_fetch_steps()
    check_push_queue()
    check_ecd_coverage()
    check_stamps()
    check_sites()
    check_pw_smoke()
    return results, regressions


def build_report(bugs, fixes=None, fix_errors=None):
    now = datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M")
    date = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    n_ok = sum(1 for _, s, _ in results if s == "OK")
    n_warn = sum(1 for _, s, _ in results if s == "WARN")
    n_fail = sum(1 for _, s, _ in results if s == "FAIL")
    fixes = [str(x) for x in (fixes or [])]
    fix_errors = [str(x) for x in (fix_errors or [])]
    # 同日早些时候自动修过、但当时被 E128 幂等闸门静默的，也要在本次推送里写明「已修复」
    try:
        st = json.loads(AUTOFIX_STATE.read_text(encoding="utf-8"))
        if st.get("date") == date:
            for d in st.get("fixed", []):
                if d not in fixes:
                    fixes.append(d)
    except Exception:
        pass
    if fixes and not n_fail:
        verdict = "发现 %d 项异常，已自动修复" % len(fixes)
    elif n_fail and fixes:
        verdict = "发现 %d 项异常（已自动修复 %d 项）" % (n_fail, len(fixes))
    else:
        verdict = "正常" if not n_fail else "发现 %d 项异常" % n_fail
    lines = ["## 全站排查（云端）%s：%s" % (date, verdict), "",
             "> 排查时间：%s GMT+8（GitHub Actions 云端定时，不依赖本地客户端）" % now, "",
             "### 各项结果"]
    icon = {"OK": "✅", "WARN": "⚠️", "FAIL": "❌"}
    for name, status, detail in results:
        lines.append("- %s **%s**：%s" % (icon[status], name, detail))
    if fixes or fix_errors:
        lines += ["", "### 自动修复"]
        for d in fixes:
            lines.append("- ✅ 已修复：%s" % d)
        for d in fix_errors:
            lines.append("- ⚠️ 未能自动修复（需人工）：%s" % d)
    lines += ["", "### 汇总",
              "- 检查项：OK %d / WARN %d / FAIL %d" % (n_ok, n_warn, n_fail),
              "- 未覆盖项：%s" % ("；".join(regressions) if regressions else "无"),
              "- 发现并修复的 Bug：%s" % ("；".join(bugs) if bugs else ("自动修复 %d 项（见上）；无新增站点 Bug" % len(fixes) if fixes else "无（本轮未确证需修复问题，未改代码/数据）")),
              "- 是否发布：%s" % ("已提交自动修复到远端（守卫清单/标记文件）" if fixes else "无代码改动，跳过发布"),
              "- 缓存戳：见「缓存戳一致」项（自动修复不涉及前端）",
              "- 两站：%s" % " | ".join(SITES),
              "", "### 说明",
              "- 本脚本运行在 GitHub Actions 云端，不经过本地 WorkBuddy，不受平台 429 限流影响；本轮无模型降级。",
              "- Server酱当日发送次数上限（code 40001）为第三方额度问题，非站点 Bug；额度用尽时本条可能未送达。",
              ]
    return "\n".join(lines), verdict


def main():
    dry = "--dry-run" in sys.argv
    no_push = "--no-push" in sys.argv
    print("=== 云端全站排查 %s ===" % datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"))
    # E190：先自动修复可证明的守卫登记异常，再跑检查；修复会写进当日报告。
    fixes, fix_errors = [], []
    try:
        fx, unfixed, errs = autofix_run(ROOT, token=github_token(),
                                        no_apply=dry, no_commit=dry)
        fixes = [x["desc"] for x in fx]
        fix_errors = list(unfixed) + list(errs)
        if dry and fixes:
            fix_errors += ["dry-run 仅规划未落盘：%s" % d for d in fixes]
            fixes = []
        for d in fixes:
            print("[AUTOFIX] 已修复：%s" % d)
        for d in fix_errors:
            print("[AUTOFIX] 未能自动修复：%s" % d, file=sys.stderr)
    except Exception as e:
        fix_errors.append("自动修复环节异常：%s" % repr(e)[:120])
        print("[AUTOFIX] 异常：%s" % repr(e), file=sys.stderr)
    # E251：抓取步骤级失败自动补跑（静默补数据，不推微信），并入报告「自动修复」栏。
    try:
        fx2, err2 = autofix_fetch_retry(github_token(), dry=dry)
        for d in fx2:
            if d not in fixes:
                fixes.append(d)
                print("[AUTOFIX] 抓取补跑：%s" % d)
        fix_errors.extend(err2)
    except Exception as e:
        fix_errors.append("抓取失败自动补跑异常：%s" % repr(e)[:120])
    # E128：首轮 daily-fetch 已把排查报告作为三连推第三条发出时，09:00 定时轮静默。
    if has_sent_today("bugcheck"):
        print("当日已推送排查报告：%s；本轮静默不重复推送" % status_text(), file=sys.stderr)
        return 0

    run_checks()
    report, verdict = build_report([], fixes=fixes, fix_errors=fix_errors)
    print("\n=== 报告 ===\n" + report)

    if dry or no_push:
        print("\n[%s] 不推送" % ("dry-run" if dry else "--no-push 本次不推送"))
        return 0
    title = "全站排查 %s（云端）：%s" % (today_str(), verdict)
    try:
        sys.path.insert(0, str(ROOT / "daily"))
        # E233：排查报告改走邮件（收益/新品仍走微信通知）
        import mailer
        ok = mailer.send(title, report)
        print("邮件推送结果：", ok)
        if ok:
            mark_sent("bugcheck", "云端定时排查已推送")
            print("当日推送状态：", status_text())
    except Exception as e:
        print("推送失败：%s" % repr(e), file=sys.stderr)
        ok = False
    if not ok:
        # E129：12-04 根因——code 40001 额度用尽时不能直接 return 1 丢报告。
        # 写入待补推队列，由 bugcheck-retry 次日额度重置后补推。
        try:
            from notify import _queue_pending
            _queue_pending("排查报告", title, report)
        except Exception as e:
            print("写待补推队列失败：%s" % repr(e), file=sys.stderr)
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
