#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SOP 时间轴同步校验（E270，防"改了调度忘了更新图"）。

背景（2026-12-17 用户要求）
------------------------------------------------
用户要求把全天任务的时间点/时长/前后关系做成一张 SOP 图，并明确：
"但凡有改动需同步更新这个图"。光靠人记不可靠，故加一道自动校验。

原理（信任根取自配置源码，不取自图本身）
------------------------------------------------
- 从所有 .github/workflows/*.yml 的 `cron:` 抽取时间点；
- 从 tools/cloud_clock.py 的 JOBS 抽取外部时钟 bjt 时间；
- 从 daily/*_watchdog.py 抽取看门狗窗口起点；
- 把 UTC cron 换算成北京时间（小时 +8，分钟不变）；
- 检查 SOP 图 `每日任务SOP时间轴.html` 的 data-bjt 标记是否覆盖每个时间点。

任何调度改动（新增/修改 cron、外部 job、看门狗窗口）若没同步更新图，
本脚本返回非 0，推送前 pre-push 守卫与每日 09:00 排查都会拦下。

用法：
    python tools/check_sop_sync.py           # 校验，失败 exit 1
    python tools/check_sop_sync.py --list     # 列出抽取到的全部时间点
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOP = ROOT / "每日任务SOP时间轴.html"
WF_DIR = ROOT / ".github" / "workflows"

# 需要校验的 workflow（有 schedule 定时触发的）
SCHEDULED_WF = [
    # E393：新增 07:30 快源预抓 nav-prefetch.yml，SOP 图须同步 07:30 节点
    "daily-fetch.yml", "nav-prefetch.yml", "nav-ccb.yml", "nav-rotate.yml", "newprod-watch.yml",
    "bugcheck-cloud.yml", "bugcheck-retry.yml", "fetch-watchdog.yml", "weekly-expand.yml",
]


def utc_cron_to_bjt(minute, hour, weekday=None):
    """把 UTC 的 (分, 时) 换算成北京时间 HH:MM 字符串。分钟数不变，小时 +8。"""
    if hour == "*":
        return None  # 每小时任务，单独按 :MM 处理
    h = (int(hour) + 8) % 24
    return "%02d:%02d" % (h, int(minute))


def extract_workflow_times():
    """返回 (具体时间点集合, 每小时分钟标签集合)。"""
    points, hourly = set(), set()
    for wf in SCHEDULED_WF:
        p = WF_DIR / wf
        if not p.exists():
            continue
        text = p.read_text(encoding="utf-8")
        for m in re.finditer(r'cron:\s*"(\d+)\s+(\d+|\*)\s+\*\s+\*\s+(\d|\*)"', text):
            minute, hour = m.group(1), m.group(2)
            if hour == "*":
                hourly.add(":%02d" % int(minute))
            else:
                bjt = utc_cron_to_bjt(minute, hour)
                if bjt:
                    points.add(bjt)
    return points, hourly


def extract_cloud_clock_times():
    """从 cloud_clock.py JOBS 的 bjt= 字段抽取外部时钟北京时间。"""
    p = ROOT / "tools" / "cloud_clock.py"
    text = p.read_text(encoding="utf-8")
    points, hourly = set(), set()
    for m in re.finditer(r'bjt="([^"]+)"', text):
        bjt = m.group(1).strip()
        if bjt.startswith("每小时 :"):
            mm = bjt.replace("每小时 :", "")
            hourly.add(":%02d" % int(mm))
        elif re.fullmatch(r"\d{2}:\d{2}", bjt):
            points.add(bjt)
    return points, hourly


def extract_watchdog_windows():
    """从看门狗脚本抽取窗口起点（判定起点），作为需覆盖的时间点。"""
    points = set()
    # newprod_watchdog.py: ("上午", 11, 5, ...), ("午后", 14, 35, ...)
    p = ROOT / "daily" / "newprod_watchdog.py"
    if p.exists():
        text = p.read_text(encoding="utf-8")
        for m in re.finditer(r'\(\s*"[^"]+"\s*,\s*(\d{1,2})\s*,\s*(\d{1,2})\s*,', text):
            points.add("%02d:%02d" % (int(m.group(1)), int(m.group(2))))
    # morning_watchdog.py: WINDOW_START=7, WINDOW_START_MIN=30
    p = ROOT / "daily" / "morning_watchdog.py"
    if p.exists():
        text = p.read_text(encoding="utf-8")
        h = re.search(r'WINDOW_START\s*=\s*(\d+)', text)
        mi = re.search(r'WINDOW_START_MIN\s*=\s*(\d+)', text)
        if h and mi:
            points.add("%02d:%02d" % (int(h.group(1)), int(mi.group(1))))
    return points


def sop_marks():
    """返回 SOP 图里 data-bjt 标记的集合（去掉区间/后缀，取可比较的时间点）。"""
    if not SOP.exists():
        return set()
    text = SOP.read_text(encoding="utf-8")
    marks = set()
    for m in re.finditer(r'data-bjt="([^"]+)"', text):
        v = m.group(1).strip()
        marks.add(v)
    return marks


def check():
    """返回问题列表；空列表表示同步一致。"""
    problems = []
    if not SOP.exists():
        return ["缺少 SOP 图：%s" % SOP.name]

    wf_points, wf_hourly = extract_workflow_times()
    cc_points, cc_hourly = extract_cloud_clock_times()
    wd_points = extract_watchdog_windows()

    all_points = wf_points | cc_points | wd_points
    all_hourly = wf_hourly | cc_hourly

    text = SOP.read_text(encoding="utf-8")
    marks = sop_marks()

    # 具体时间点：必须在图中出现（精确 HH:MM，或作为区间 HH:MM-HH:MM 的起点）
    for pt in sorted(all_points):
        hit = pt in marks or ("data-bjt=\"%s-" % pt) in text
        if not hit:
            problems.append("SOP 图缺少时间点 %s（配置里有对应 cron/job/看门狗窗口）" % pt)

    # 每小时任务：图中应有 :MM 标记
    for mm in sorted(x for x in all_hourly if "%" not in x):
        if mm not in text:
            problems.append("SOP 图缺少每小时任务标记 %s" % mm)

    return problems


def main():
    args = sys.argv[1:]
    if "--list" in args:
        wfp, wfh = extract_workflow_times()
        ccp, cch = extract_cloud_clock_times()
        wdp = extract_watchdog_windows()
        print("workflow 时间点:", sorted(wfp))
        print("外部时钟时间点:", sorted(ccp))
        print("看门狗窗口起点:", sorted(wdp))
        print("每小时分钟:", sorted(x for x in (wfh | cch) if "%" not in x))
        print("图中标记:", sorted(sop_marks()))
        return 0
    problems = check()
    if problems:
        print("!! SOP 时间轴未同步更新：", file=sys.stderr)
        for p in problems:
            print("   - " + p, file=sys.stderr)
        print("请更新 %s 后重试。" % SOP.name, file=sys.stderr)
        return 1
    print("SOP 时间轴同步校验通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
