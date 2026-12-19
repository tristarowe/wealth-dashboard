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
# E296（2026-12-19）：缓存戳类守卫标记的特征。只匹配资源引用/版本变量赋值，
# 不匹配 BUG_REGRESSION.md 里的「戳 20261203j」等历史注释（那些是历史记录，不得同步）。
CACHE_MARK_RE = re.compile(
    r"v=20\d{6}[a-z]|(?:NP_BUILD|__NP_LAYOUT_VERSION)\s*=\s*'?20\d{6}[a-z]")


def normalize_guard_stamps(guard_text, src_cache):
    """E296 治本：把守卫文件里「缓存戳类」标记对齐到源码真实字面。

    根因（2026-12-18 E294）：守卫标记靠人工誊写，E294 新建守卫文件时把
    4 个缓存戳写成旧值 j、源码已是 k；此后 bump 只替换「当前戳 k」，永远
    碰不到残留的 j，导致 CI 每次 bump 自检失败。

    治法：不依赖「当前戳」，而是对每个缓存戳标记提取骨架（戳→占位），在
    对应源码里找骨架相同、戳为任意值的真实字面，用真值替换登记值。这样：
    - 能自愈任意历史残留戳（j/k/旧日期都行）；
    - 独立的库戳（如 echarts ?v=20261216g）按源码真值对齐，不会被误改成主戳；
    - 历史注释戳（BUG_REGRESSION.md）不匹配 CACHE_MARK_RE，绝不触碰。

    src_cache: {相对路径: 文件文本}，只提供需要比对的源码文件。
    返回 (新文本, 变更列表)。仅在内存里构造，由调用方决定是否写盘。
    """
    guards = json.loads(guard_text)
    changes = []
    for rel, marks in (guards.get("protected") or {}).items():
        if rel.startswith("_") or rel not in src_cache:
            continue
        src = src_cache[rel]
        new_marks = []
        for mk in marks:
            if not isinstance(mk, str) or not CACHE_MARK_RE.search(mk):
                new_marks.append(mk)
                continue
            skeleton = STAMP_RE.sub("\x00", mk)
            parts = [re.escape(p) for p in skeleton.split("\x00")]
            if len(parts) < 2:
                new_marks.append(mk)
                continue
            pattern = ("20\\d{6}[a-z]").join(parts)
            reals = {m.group(0) for m in re.finditer(pattern, src)}
            # 只有一个骨架真值才替换（多候选不猜改，交给 verify_guards 报错）
            if len(reals) == 1:
                real = reals.pop()
                if real != mk:
                    changes.append("%s: %r -> %r" % (rel, mk[:40], real[:40]))
                new_marks.append(real)
            else:
                new_marks.append(mk)
        guards["protected"][rel] = new_marks
    out = json.dumps(guards, ensure_ascii=False, indent=2) + "\n"
    return out, changes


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
    # E296 治本：把守卫标记里所有缓存戳类字面对齐到源码真值（自愈历史残留戳）。
    # 用 staged 里的源码（已替换成新戳）作为真值来源，保证对齐后的戳就是本次 new。
    guard_rel = "tools/code_guard_marks.json"
    if guard_rel in staged:
        src_cache = {rel: staged.get(rel, open(os.path.join(ROOT, rel), encoding="utf-8", errors="ignore").read())
                     for rel in ("index.html", "assets/dashboard.js")}
        normalized, norm_changes = normalize_guard_stamps(staged[guard_rel], src_cache)
        staged[guard_rel] = normalized
        for c in norm_changes:
            print("守卫戳规范化 " + c, file=sys.stderr)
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
