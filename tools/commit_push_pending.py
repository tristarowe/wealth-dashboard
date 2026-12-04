# -*- coding: utf-8 -*-
"""把 daily/push_pending.json 的待补推队列安全提交到 main（12-04 E129）。

只在 GitHub Actions 里运行。补推成功会把条目从队列移除，需要提交回仓库；
仍受限（40001）时保留队列，也要提交供下一轮读取。
冲突时按条目 queued_at 取并集（去重 kind+date），避免两个工作流互相吃掉队列。
"""
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REL = "daily/push_pending.json"
TARGET = ROOT / REL
BJ_TZ = timezone(timedelta(hours=8))


def run(args, check=True):
    cp = subprocess.run(args, cwd=ROOT, capture_output=True, text=True,
                        encoding="utf-8", errors="replace")
    if check and cp.returncode != 0:
        print("命令失败：%s\n%s%s" % (" ".join(args), cp.stdout, cp.stderr), file=sys.stderr)
        raise SystemExit(cp.returncode)
    return cp


def parse(text):
    try:
        d = json.loads(text)
    except Exception:
        return []
    if isinstance(d, list):
        return [x for x in d if isinstance(x, dict)]
    if isinstance(d, dict) and isinstance(d.get("items"), list):
        return [x for x in d["items"] if isinstance(x, dict)]
    if isinstance(d, dict) and d.get("report"):
        return [d]
    return []


def key_of(x):
    return (str(x.get("kind", "")), str(x.get("date", "")))


def merge_items(a, b):
    out = {}
    for x in a + b:
        k = key_of(x)
        # 同一 (kind,date) 取更新的一条
        if k not in out or str(x.get("queued_at", "")) >= str(out[k].get("queued_at", "")):
            out[k] = x
    return list(out.values())


def main():
    if not TARGET.exists():
        print("待补推队列文件不存在，跳过：", REL)
        return 0
    run(["git", "config", "user.name", "github-actions[bot]"])
    run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"])
    run(["git", "add", "--", REL])
    if run(["git", "diff", "--cached", "--quiet"], check=False).returncode == 0:
        print("待补推队列无变化")
        return 0
    today = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    run(["git", "commit", "-m", "chore: push pending queue %s (E129)" % today])

    ok = False
    for _ in range(3):
        run(["git", "fetch", "origin", "main"], check=False)
        cp = run(["git", "rebase", "origin/main"], check=False)
        if cp.returncode == 0:
            ok = True
            break
        st = run(["git", "status", "--porcelain"], check=False).stdout
        if REL not in st:
            print("rebase 冲突不在待补推队列，保留现场供人工处理：\n" + st, file=sys.stderr)
            return 1
        ours = run(["git", "show", ":2:%s" % REL], check=False).stdout
        theirs = run(["git", "show", ":3:%s" % REL], check=False).stdout
        items = merge_items(parse(ours), parse(theirs))
        TARGET.write_text(json.dumps({"items": items}, ensure_ascii=False, indent=2) + "\n",
                          encoding="utf-8")
        run(["git", "add", "--", REL])
        cp = run(["git", "-c", "core.editor=true", "rebase", "--continue"], check=False)
        if cp.returncode == 0:
            ok = True
            break
        run(["git", "rebase", "--abort"], check=False)
        time.sleep(2)
    if not ok:
        print("待补推队列 rebase 三次失败", file=sys.stderr)
        return 1
    run(["git", "push", "origin", "HEAD:main"])
    print("待补推队列已提交：", REL)
    return 0


if __name__ == "__main__":
    sys.exit(main())
