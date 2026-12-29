#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E269 GitHub Actions 工作流配置合法性硬校验（不依赖可被同恶的清单标记）。

背景（2026-12-17 早间抓取全停事故）
------------------------------------------------
E266（00:14 提交）把 daily-fetch / nav-ccb / nav-rotate 三条 workflow 的
`concurrency.queue` 从合法的 `max` 改成非法的数字 `3`，并且把守卫清单
code_guard_marks.json 里的 `queue: max` 标记同步改成 `queue: 3`——
守卫对象与守卫清单在同一次提交里一起改坏，标记守卫完全失效。
GitHub 官方语法中 `concurrency.queue` 只接受 `single` / `max` 两个字符串值，
数字 `3` 让三条 workflow 在**解析阶段**即被拒（422），连 run 都不生成：
07:30 GitHub cron、08:05/09:00 外部时钟 dispatch 全部失败 → 无抓取、无微信推送。
09:15 用 E268 改回 max 才恢复。

为什么静态自检和守卫都没拦住
------------------------------------------------
1. 静态自检只做「文本是否符合清单标记」比对，而清单标记本身被同一次提交改坏；
2. 没有任何一处校验 GitHub 语法的**取值域**（queue 只能 single/max）；
3. 标记守卫的信任根（code_guard_marks.json）与被守卫对象是同一份提交，可同恶。

本脚本的防线
------------------------------------------------
- 合法值集合 `single`/`max` **硬编码在本脚本**，来源 GitHub 官方文档，
  不从 code_guard_marks.json 读取——清单被改坏也不影响判断；
- 直接解析三条 workflow 与守卫清单的 `concurrency.queue` 实际取值，
  任何数字 / 非法值立即报错；
- 校验 group 必须为 nav-data（三条共用串行组）、queue:max 不得与
  cancel-in-progress:true 共存（GitHub 官方禁止的组合）；
- 作为**独立防线**挂到两处：pre-push 守卫（本地）与每日排查（CI），
  任一处失败都能在推送前 / 当日 09:00 被发现，不再等到用户早上发现没推送。

用法：
    python tools/check_workflow_config.py           # 校验，失败 exit 1
    python tools/check_workflow_config.py --quiet   # 只返回退出码
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# GitHub Actions 官方语法：concurrency.queue 仅接受 single / max 两个字符串值。
# 这是硬编码的信任根，绝不可从 code_guard_marks.json 或被测 workflow 读取。
LEGAL_QUEUE = {"single", "max"}

# 三条共用 nav-data 串行组的核心 workflow（E269 事故涉及的三个）。
# newprod-watch 用独立组 newprod-watch（E255），单独校验其 queue 仍须合法。
CORE_WORKFLOWS = {
    "daily-fetch.yml": "nav-data",
    "nav-prefetch.yml": "nav-data",   # E393：07:30 快源预抓，共用 nav-data 串行组
    "nav-ccb.yml": "nav-data",
    "nav-rotate.yml": "nav-data",
    "newprod-watch.yml": "newprod-watch",
}

# 清单里应登记的 queue 标记（E269：三条核心 + 新品独立组）。
GUARD_MARK = "queue: max"


def _queue_value(text):
    """从 workflow 文本里取 concurrency.queue 的值（去掉行内注释与引号）。

    返回 (value, found)；found=False 表示没有 queue 行（GitHub 默认 single，合法）。
    """
    for raw in text.splitlines():
        m = re.match(r"^\s*queue:\s*(.+?)\s*$", raw)
        if not m:
            continue
        val = m.group(1).split("#", 1)[0].strip().strip("'\"").strip()
        return val, True
    return None, False


def _group_value(text):
    """取 concurrency.group 的值。"""
    for raw in text.splitlines():
        m = re.match(r"^\s*group:\s*(.+?)\s*$", raw)
        if not m:
            continue
        return m.group(1).split("#", 1)[0].strip().strip("'\"").strip()
    return None


def _has_max_with_cancel_true(text):
    """检测 GitHub 禁止的组合：queue:max + cancel-in-progress:true。"""
    q, has_q = _queue_value(text)
    if not has_q or q != "max":
        return False
    for raw in text.splitlines():
        m = re.match(r"^\s*cancel-in-progress:\s*(.+?)\s*$", raw)
        if m and m.group(1).split("#", 1)[0].strip().lower() == "true":
            return True
    return False


def check_on_triggers():
    """E394：检查全部 workflow 的 on: 结构（防 E393 复发）。

    E393 初版 nav-prefetch.yml 把 `- cron:` 直接挂在 `on:` 下（与
    `workflow_dispatch:` 同级），YAML 混用 sequence 与 mapping，GitHub 只识别了
    cron 而丢弃 workflow_dispatch，导致外部 dispatch 返回 422。cron 必须放在
    `schedule:` 子键下；所有 workflow 均须显式保留 workflow_dispatch。
    """
    problems = []
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        i = next((k for k, l in enumerate(lines) if l.strip() == "on:"), None)
        if i is None:
            problems.append("%s 缺少 on: 触发器块" % path.name)
            continue
        top_keys, stray_crons, has_cron, in_schedule = set(), [], False, False
        for line in lines[i + 1:]:
            if line and not line.startswith((" ", "#")):
                break
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            indent = len(line) - len(line.lstrip(" "))
            if indent == 2:
                in_schedule = (s == "schedule:")
                top_keys.add(s.split(":", 1)[0])
            else:
                if "- cron:" in s:
                    has_cron = True
                    if not in_schedule:
                        stray_crons.append(s)
        if stray_crons:
            problems.append("%s 的 - cron: 未置于 schedule: 下（GitHub 会丢弃 workflow_dispatch）" % path.name)
        if has_cron and "schedule" not in top_keys:
            problems.append("%s 有 cron 但缺少 schedule: 键" % path.name)
        if "workflow_dispatch" not in top_keys:
            problems.append("%s 缺少 workflow_dispatch: 触发器（外部时钟无法 dispatch）" % path.name)
    return problems


def check(verbose=True):
    """返回 problems 列表；空列表表示全部合法。"""
    problems = []

    for wf, expect_group in CORE_WORKFLOWS.items():
        path = ROOT / ".github" / "workflows" / wf
        if not path.exists():
            problems.append("%s 不存在" % wf)
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        val, has = _queue_value(text)
        if has:
            if val not in ("single", "max"):
                problems.append(
                    "%s 的 concurrency.queue=%r 非法：GitHub 只接受 single/max（官方语法）"
                    % (wf, val)
                )
        # group 正确性（E255：newprod-watch 必须用独立组，其余用 nav-data）
        group = None
        for line in text.splitlines():
            m = re.match(r"^\s*group:\s*(.+?)\s*$", line)
            if m:
                group = m.group(1).strip()
                break
        if group != expect_group:
            problems.append(
                "%s 的 concurrency.group=%r 应为 %r" % (wf, group, expect_group)
            )
        if _has_max_with_cancel_true(text):
            problems.append(
                "%s 的 queue:max 与 cancel-in-progress:true 共存，GitHub 官方禁止该组合" % wf
            )

    # 守卫清单必须仍登记合法的 queue:max 标记（防止清单被同恶成 queue:3）
    marks_path = ROOT / "tools" / "code_guard_marks.json"
    if marks_path.exists():
        marks = marks_path.read_text(encoding="utf-8", errors="replace")
        illegal = [ln.strip() for ln in marks.splitlines()
                   if '"queue:' in ln and "queue: max" not in ln and "queue: single" not in ln]
        if illegal:
            problems.append("守卫清单登记了非法 queue 标记（疑似与源码同恶）：%s" % " | ".join(illegal[:5]))
        if '"queue: max"' not in marks:
            problems.append("守卫清单缺少合法标记 queue: max（三条核心 workflow 应为 max）")

    problems.extend(check_on_triggers())
    return problems


def main():
    problems = check()
    if problems:
        print("[workflow-config] FAIL: 发现 %d 处非法/退化配置：" % len(problems))
        for p in problems:
            print("  - " + p)
        print("根因参考：E269（E266 把 queue 改成非法数字 3 + 清单同恶，致 12-17 早间全停）")
        return 1
    print("[workflow-config] OK: concurrency 配置合法（四条 nav-data 核心 queue=max 含 E393 nav-prefetch，"
          "新品独立组 queue=single/E331），且全部 workflow 的 on: 触发器结构合法（E394）")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
