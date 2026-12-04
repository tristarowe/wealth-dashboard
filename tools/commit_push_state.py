# -*- coding: utf-8 -*-
"""把 daily/push_state.json 的当日推送标记安全提交到 main（E128）。

只在 GitHub Actions 里运行：工作区是当次 main 的干净 checkout，推送/排查脚本改完标记后
调本脚本。rebase 撞车时按「并集」合并 sent/skipped，避免两个工作流互相吃掉对方的标记。
"""
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REL = "daily/push_state.json"
TARGET = ROOT / REL
BJ_TZ = timezone(timedelta(hours=8))
PARTS = ("income", "newprod", "bugcheck")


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
        d = {}
    if not isinstance(d, dict):
        d = {}
    out = {"date": "", "sent": [], "skipped": [], "updatedAt": "",
           "completed": False, "runId": "", "note": ""}
    out.update(d)
    for k in ("sent", "skipped"):
        v = out.get(k)
        out[k] = [x for x in v if x in PARTS] if isinstance(v, list) else []
    if isinstance(out.get("reasons"), dict):
        out["reasons"] = {k: str(v) for k, v in out["reasons"].items() if k in PARTS}
    else:
        out.pop("reasons", None)
    return out


def merge_state(ours_text, theirs_text):
    """rebase 冲突时合并两份状态：日期取较新，sent/skipped 取并集。"""
    a, b = parse(ours_text), parse(theirs_text)
    newer = a if str(a.get("updatedAt", "")) >= str(b.get("updatedAt", "")) else b
    out = {
        "date": newer.get("date", ""),
        "sent": list(dict.fromkeys(a["sent"] + b["sent"])),
        "skipped": [],
        "updatedAt": newer.get("updatedAt", ""),
        "completed": False,
        "runId": newer.get("runId", ""),
        "note": newer.get("note", "") or "当日推送幂等标记；由 notify.py / cloud_bugcheck.py / notify_report.py 维护。",
    }
    for p in a["skipped"] + b["skipped"]:
        if p not in out["sent"] and p not in out["skipped"]:
            out["skipped"].append(p)
    reasons = {}
    reasons.update(a.get("reasons") or {})
    reasons.update(b.get("reasons") or {})
    if reasons:
        out["reasons"] = reasons
    handled = set(out["sent"]) | set(out["skipped"])
    out["completed"] = all(p in handled for p in PARTS)
    return json.dumps(out, ensure_ascii=False, indent=2) + "\n"


def main():
    if not TARGET.exists():
        print("推送标记文件不存在，跳过：", REL)
        return 0
    run(["git", "config", "user.name", "github-actions[bot]"])
    run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"])
    run(["git", "add", "--", REL])
    if run(["git", "diff", "--cached", "--quiet"], check=False).returncode == 0:
        print("推送标记无变化")
        return 0
    today = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    run(["git", "commit", "-m", "chore: daily push state %s (E128)" % today])

    ok = False
    for i in range(1, 4):
        run(["git", "fetch", "origin", "main"], check=False)
        cp = run(["git", "rebase", "origin/main"], check=False)
        if cp.returncode == 0:
            ok = True
            break
        # 只有状态文件冲突才自动合并；其他冲突不猜解法，直接退出等人处理。
        st = run(["git", "status", "--porcelain"], check=False).stdout
        if REL not in st:
            print("rebase 冲突不在推送标记文件，保留现场供人工处理：\n" + st, file=sys.stderr)
            return 1
        ours = run(["git", "show", ":2:%s" % REL], check=False).stdout
        theirs = run(["git", "show", ":3:%s" % REL], check=False).stdout
        if not ours or not theirs:
            print("无法读取冲突双方状态，终止：", file=sys.stderr)
            run(["git", "rebase", "--abort"], check=False)
            return 1
        TARGET.write_text(merge_state(ours, theirs), encoding="utf-8")
        run(["git", "add", "--", REL])
        cp = run(["git", "-c", "core.editor=true", "rebase", "--continue"], check=False)
        if cp.returncode == 0:
            ok = True
            break
        run(["git", "rebase", "--abort"], check=False)
        time.sleep(2)
    if not ok:
        print("推送标记 rebase 三次失败", file=sys.stderr)
        return 1
    # 对应命令：git push origin HEAD:main（禁用 force，失败即中止）
    run(["git", "push", "origin", "HEAD:main"])
    print("推送标记已提交：", REL)
    return 0


if __name__ == "__main__":
    sys.exit(main())
