"""CI 数据自愈：清除数据文件中的 git 冲突标记（A18 复发防线）。

背景（2026-11-28 / 11-30 / 12-01 三次事故）：rebase 冲突残留的 <<<<<<< 被推上 main，
早间轮次「净值攻坚」步骤启动即抛「无法解析 window.PRODUCT_LIBRARY」退出，
同一秒整轮失败，后续所有步骤（含微信推送）全部 skipped，用户当天没收到推送。
单纯重试对这种确定性损坏无效，必须在攻坚之前把结构性污染清掉。

口径：与 daily/nav_official.py 的 A18 防线一致——保留 ours（<<<<<<< 与 =======
之间）侧，丢弃 theirs 侧；只做结构性清洗，不改动任何净值/交易内容。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 覆盖 workflow「提交数据」git add 范围 + nav_official.py 的 CONFLICT_GUARD_FILES，
# 避免 autostash 把冲突标记留在两者之外的文件里再被后续步骤带上 main。
DATA_FILES = [
    "assets/data.js",
    "assets/library.js",
    "assets/newproducts.js",
    "assets/transactions.js",
    "assets/risk_levels.js",
    "daily/library.json",
    "daily/stats.json",
    "daily/newproducts.json",
    "daily/risk_levels.json",
    "daily/trades.json",
]

MARKS = ("<<<<<<<", "=======", ">>>>>>>")


def strip_conflict_markers(path):
    """清除冲突标记，保留 ours 侧；返回是否发生过写入。"""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    lines = text.splitlines()
    if not any(s.rstrip().startswith(MARKS) for s in lines):
        return False
    kept, mode = [], None
    for ln in lines:
        s = ln.rstrip()
        if s.startswith("<<<<<<<"):
            mode = "ours"
            continue
        if s.startswith("======="):
            mode = "theirs"
            continue
        if s.startswith(">>>>>>>"):
            mode = None
            continue
        if mode in (None, "ours"):
            kept.append(ln)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("\n".join(kept) + "\n")
    return True


def has_marks(path):
    try:
        return any(s.rstrip().startswith(MARKS)
                   for s in path.read_text(encoding="utf-8").splitlines())
    except (OSError, UnicodeDecodeError):
        return False


def main():
    fixed, bad = [], []
    for rel in DATA_FILES:
        p = ROOT / rel
        if not p.exists():
            continue
        if strip_conflict_markers(p):
            fixed.append(rel)
        if has_marks(p):
            bad.append(rel)
    if fixed:
        print("数据自愈：已清除冲突标记 -> " + ", ".join(fixed), flush=True)
    else:
        print("数据自愈：未发现冲突标记，数据文件完好", flush=True)
    if bad:
        print("::error::数据自愈失败，仍残留冲突标记：" + ", ".join(bad), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
