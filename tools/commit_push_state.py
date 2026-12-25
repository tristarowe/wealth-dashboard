# -*- coding: utf-8 -*-
"""把 daily/push_state.json 的当日推送标记安全提交到 main（E128/E131）。

2026-12-07 E131 修复：原实现用 git commit + rebase + push，但 notify.py 推送时
img_host.py 会通过 GitHub Contents API 把长图提交到 snapshots/，本地工作区这些图是
untracked 文件。rebase 撞上「untracked working tree files would be overwritten」失败；
脚本判断冲突不在 push_state.json 就退出，外层 `|| true` 又把失败吞掉，导致标记从
12-06 起再没写回远端——幂等闸门形同虚设，后续轮次仍会重复推微信。

改为直接走 GitHub Contents API（与 img_host.py 同一通道）：
  1. GET 远端当前 push_state.json（拿 sha 与并发方写入内容）
  2. 与本地（notify.py 刚写入）按日期合并：同日并集、跨日以新日期为准
  3. PUT 带 sha 写回；409 冲突则重新 GET 合并，最多 3 次
完全不碰 git，不受 untracked 快照、并发数据提交、rebase 中间态影响。
E131 GitHub Contents API 直写；409 冲突则重新 GET 合并；并发合并跨日以较新日期为准。
"""
import base64
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
REL = "daily/push_state.json"
TARGET = ROOT / REL
BJ_TZ = timezone(timedelta(hours=8))
PARTS = ("rank3m", "income", "newprod", "bugcheck")
OWNER = "tristarowe"
REPO = "wealth-dashboard"
BRANCH = "main"
API = "https://api.github.com/repos/%s/%s/contents/%s" % (OWNER, REPO, REL)


def get_token():
    """令牌优先级：GitHub Actions 内置 > 本地 github.token > git-credentials。"""
    tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if tok:
        return tok
    tf = ROOT / "daily" / "github.token"
    if tf.exists():
        tok = tf.read_text(encoding="utf-8", errors="replace").strip()
        if tok:
            return tok
    cred = ROOT / ".git" / "git-credentials"
    if cred.exists():
        m = re.search(r"gh[A-Za-z0-9_]{20,}", cred.read_text(encoding="utf-8", errors="replace"))
        if m:
            return m.group(0)
    return ""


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
    """并发合并两份状态：同日 sent/skipped 取并集；跨日以较新日期为准。

    E131：旧实现无条件并集 sent，会把「昨天已推」带进今天的标记，让今天的
    排查报告被误判为已处理而永久静默。跨日时状态按北京自然日维度，必须整体
    以新日期一侧为准。
    """
    a, b = parse(ours_text), parse(theirs_text)
    if a.get("date") != b.get("date"):
        newer = a if str(a.get("updatedAt", "")) >= str(b.get("updatedAt", "")) else b
        out = dict(newer)
        handled = set(out["sent"]) | set(out["skipped"])
        out["completed"] = all(p in handled for p in PARTS)
        return json.dumps(out, ensure_ascii=False, indent=2) + "\n"
    out = {
        "date": a.get("date", ""),
        "sent": list(dict.fromkeys(a["sent"] + b["sent"])),
        "skipped": [],
        "updatedAt": a.get("updatedAt", "") if str(a.get("updatedAt", "")) >= str(b.get("updatedAt", "")) else b.get("updatedAt", ""),
        "completed": False,
        "runId": a.get("runId", "") or b.get("runId", ""),
        "note": a.get("note", "") or b.get("note", "") or "当日推送幂等标记；由 notify.py / cloud_bugcheck.py / notify_report.py 维护。",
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


def fetch_remote(session, headers):
    """返回 (远端文本, sha)；远端不存在返回 (None, None)。"""
    r = session.get(API, headers=headers, params={"ref": BRANCH}, timeout=30)
    if r.status_code == 404:
        return None, None
    r.raise_for_status()
    j = r.json()
    text = base64.b64decode(j.get("content", "")).decode("utf-8", errors="replace")
    return text, j.get("sha")


def put_remote(session, headers, text, sha):
    body = {
        "message": "chore: daily push state %s (E131)" % datetime.now(BJ_TZ).strftime("%Y-%m-%d"),
        "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
        "branch": BRANCH,
    }
    if sha:
        body["sha"] = sha
    return session.put(API, headers=headers, json=body, timeout=90)


def main():
    if not TARGET.exists():
        print("推送标记文件不存在，跳过：", REL)
        return 0
    tok = get_token()
    if not tok:
        print("未找到 GitHub 令牌，跳过推送标记提交", file=sys.stderr)
        return 1

    headers = {
        "Authorization": "token " + tok,
        "Accept": "application/vnd.github+json",
        "User-Agent": "wealth-dashboard-push-state",
    }
    local = TARGET.read_text(encoding="utf-8")
    session = requests.Session()

    for attempt in range(1, 4):
        try:
            remote, sha = fetch_remote(session, headers)
        except Exception as exc:
            print("读取远端标记失败：%r" % exc, file=sys.stderr)
            return 1
        if remote is None:
            merged = local
        elif parse(remote) == parse(local):
            print("推送标记与远端一致，无需提交")
            return 0
        else:
            merged = merge_state(local, remote)
        try:
            resp = put_remote(session, headers, merged, sha)
        except Exception as exc:
            print("提交远端标记失败：%r" % exc, file=sys.stderr)
            return 1
        if resp.status_code in (200, 201):
            print("推送标记已提交：", REL)
            return 0
        if resp.status_code == 409 and attempt < 3:
            print("标记并发更新，重试 %d/3" % attempt, file=sys.stderr)
            time.sleep(2)
            continue
        print("推送标记提交失败：%s %s" % (resp.status_code, resp.text[:240]), file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
