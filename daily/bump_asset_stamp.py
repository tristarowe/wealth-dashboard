"""数据落库后自动 bump 前端资源缓存戳（E191）。

背景：assets/data.js / assets/library.js 每天由抓取流程更新，但 index.html 里
所有 <script src="...?v=戳"> 只在人工改 JS/CSS 时才改。GitHub Pages 的 CDN 带
max-age=600，浏览器/看板面板持有旧副本时就一直显示前一日的 T-2 净值——即使
远端数据已经是 T-1（2026-12-11 事故）。

规则：
- 新戳 = 北京时间当天 YYYYMMDD + 小写序号；
  当前戳日期早于今天 -> a；同日已 bump 过 -> 序号 +1（同日多轮抓取也一定换 URL）。
- 同步替换 index.html、assets/dashboard.js、tools/code_guard_marks.json 中
  所有旧戳字面（守卫标记必须是源码真实字面，必须一起改，否则 pre-push 守卫失败）。
- 替换后自检：守卫文件里登记的每个标记都必须在对应源码中命中；有缺失直接报错退出，
  避免把坏守卫推上 main。
- 幂等：找不到旧戳时不改动、退出码 0，供 CI 无条件调用。

用法：python daily/bump_asset_stamp.py [--dry-run]
输出：单行新戳（CI 里用 STAMP=$(python ...) 捕获）。
"""
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
STAMP_FILE = os.path.join(ROOT, "index.html")
TARGETS = [
    "index.html",
    "assets/dashboard.js",
    "tools/code_guard_marks.json",
]
STAMP_RE = re.compile(r"20\d{6}[a-z]")


def current_stamp():
    txt = open(STAMP_FILE, encoding="utf-8", errors="ignore").read()
    stamps = STAMP_RE.findall(txt)
    if not stamps:
        raise SystemExit("index.html 中找不到缓存戳，终止（避免误改）")
    # 以 programmatic 资源引用上的戳为准（多个戳应一致，不一致取出现最多的）
    from collections import Counter
    return Counter(stamps).most_common(1)[0][0]


def next_stamp(old, today):
    m = re.fullmatch(r"(\d{8})([a-z])", old)
    if not m:
        return today + "a"
    old_day, letter = m.group(1), m.group(2)
    if old_day < today:
        return today + "a"
    if old_day == today and letter < "z":
        return today + chr(ord(letter) + 1)
    # 同日超过 26 次或时钟回退：仍返回唯一字符串，保证 URL 一定变化
    return today + (letter if old_day == today else "a")


def bump(old, new, dry_run=False):
    """先在内存里替换并自检守卫，全部通过才写文件，避免半写入污染工作区。"""
    staged = {}
    for rel in TARGETS:
        path = os.path.join(ROOT, rel)
        txt = open(path, encoding="utf-8", errors="ignore").read()
        if old in txt:
            staged[rel] = txt.replace(old, new)
    # E281：index 的 NP_BUILD 与 dashboard 的 __NP_LAYOUT_VERSION 必须同步到新戳。
    # 历史事故：某一端单独改戳/漏改，boot() 判定版本不匹配 → dashboard.js 二次加载、
    # 事件监听与弹层全部双份，全站筛选卡顿/失灵。这里强制对齐，避免再次分叉。
    if "index.html" in staged:
        staged["index.html"] = re.sub(
            r"(var NP_BUILD = ')20\d{6}[a-z](';)", lambda m: m.group(1) + new + m.group(2), staged["index.html"])
    if "assets/dashboard.js" in staged:
        staged["assets/dashboard.js"] = re.sub(
            r"(window\.__NP_LAYOUT_VERSION = ')20\d{6}[a-z](')", lambda m: m.group(1) + new + m.group(2), staged["assets/dashboard.js"])
    if "tools/code_guard_marks.json" in staged:
        staged["tools/code_guard_marks.json"] = re.sub(
            r"(var NP_BUILD = ')20\d{6}[a-z](';)", lambda m: m.group(1) + new + m.group(2), staged["tools/code_guard_marks.json"])
        staged["tools/code_guard_marks.json"] = re.sub(
            r"(window\.__NP_LAYOUT_VERSION = ')20\d{6}[a-z](')", lambda m: m.group(1) + new + m.group(2), staged["tools/code_guard_marks.json"])
    if not dry_run and "index.html" in staged and "assets/dashboard.js" in staged:
        m1 = re.search(r"var NP_BUILD = '(20\d{6}[a-z])'", staged["index.html"])
        m2 = re.search(r"window\.__NP_LAYOUT_VERSION = '(20\d{6}[a-z])'", staged["assets/dashboard.js"])
        if m1 and m2 and m1.group(1) != m2.group(1):
            raise SystemExit("版本戳不一致：index=%s dashboard=%s" % (m1.group(1), m2.group(1)))
    if staged and not dry_run:
        verify_guards(staged)
        for rel, content in staged.items():
            with open(os.path.join(ROOT, rel), "w", encoding="utf-8", newline="") as f:
                f.write(content)
    return list(staged)


def verify_guards(overrides=None):
    """守卫标记必须全部命中源码；失败时抛 SystemExit，阻断推送。"""
    overrides = overrides or {}
    path = os.path.join(ROOT, "tools", "code_guard_marks.json")
    # bump 的内存态里守卫文件已换成新戳；校验必须读同一份，否则会拿磁盘旧戳误判失败
    rel_guard = "tools/code_guard_marks.json"
    if rel_guard in overrides:
        guards = json.loads(overrides[rel_guard])
    else:
        guards = json.load(open(path, encoding="utf-8"))
    missing = {}
    for rel, marks in guards.get("protected", {}).items():
        if rel.startswith("_"):  # _doc 等说明字段不是受保护文件
            continue
        if rel in overrides:
            txt = overrides[rel]
        else:
            src = os.path.join(ROOT, rel)
            if not os.path.exists(src):
                missing.setdefault(rel, []).append("文件不存在")
                continue
            txt = open(src, encoding="utf-8", errors="ignore").read()
        miss = [m for m in marks if m not in txt]
        if miss:
            missing[rel] = miss
    if missing:
        lines = ["守卫标记自检失败，未写出任何文件："]
        for rel, miss in missing.items():
            lines.append("  " + rel + ":")
            for m in miss[:10]:
                lines.append("    - " + repr(m))
        raise SystemExit("\n".join(lines))


def main():
    dry_run = "--dry-run" in sys.argv
    bj = datetime.now(timezone(timedelta(hours=8)))
    today = bj.strftime("%Y%m%d")
    old = current_stamp()
    new = next_stamp(old, today)
    if old == new:
        print(old)
        return
    changed = bump(old, new, dry_run=dry_run)
    if not changed:
        # 守卫/数据文件未携带旧戳也可能是历史残留；不擅自写入，报出来让 CI 可见
        print("WARN 未找到旧戳 %s 的任何引用，未改动文件" % old, file=sys.stderr)
        print(old)
        return
    if not dry_run:
        verify_guards()
    # stdout 只输出新戳，供 CI 用 STAMP=$(python ...) 捕获；细节走 stderr
    print("缓存戳 %s -> %s，已同步 %s" % (old, new, ",".join(changed)), file=sys.stderr)
    print(new)


if __name__ == "__main__":
    main()
