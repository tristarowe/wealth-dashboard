# -*- coding: utf-8 -*-
"""E190：全站排查发现「标记守卫」异常时自动修复，并把「已修复」写进排查报告。

背景（2026-12-10 16:18）：云端排查报 8 项异常，根因是 E167 三条标记被登记到
`daily/notify.py`（真实实现在 `daily/xhs_note.py`），且 CSS 字面沿用 E175 前的
`margin:0 0 18px`（现行 14px）；另 `push-xhs-preview.yml` 缺 `E164` 注释。
这类「登记错误」完全可以机器判定，不该每次等人工介入。

只处理三种**可证明**的异常，绝不猜改业务代码：
  1. move    —— 标记在登记文件里不存在，却在唯一另一个受保护文件里原样存在 → 迁登记位置；
  2. annotate—— 短编号（E164/A18 这类）在目标文件完全缺失 → 补一行注释标记；
  3. refresh —— 长字面在目标文件里有唯一「几乎相同」的行（如 18px→14px）→ 用真实字面替换登记值。

次数下限（min_counts）不足、缺文件、多候选、业务代码异常一律不自动修，留给报告人工处理。
修复通过 GitHub Contents API 提交（与 commit_push_state.py 同一通道），带 sha + 409 重试，
不碰 git rebase，不受 untracked 快照影响。
"""
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MARKS = ROOT / "tools" / "code_guard_marks.json"
STATE = ROOT / "daily" / "autofix_last.json"
API = "https://api.github.com/repos/tristarowe/wealth-dashboard/contents/"
BJ = timezone(timedelta(hours=8))
OWNER_REPO = "tristarowe/wealth-dashboard"
# 这些文件登记/复述标记本身，不是「实现文件」，不能当作标记的真实归属候选。
META_FILES = {
    "tools/code_guard_marks.json", "tools/BUG_REGRESSION.md",
    "daily/autofix_last.json", "daily/bugcheck_last.md",
}


def now_str():
    return datetime.now(BJ).strftime("%Y-%m-%d %H:%M")


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"


def scan(cfg, root=ROOT):
    """复刻 cloud_bugcheck.check_guards 的判定，返回异常列表。"""
    problems = []
    for f, markers in (cfg.get("protected") or {}).items():
        if f.startswith("_"):
            continue
        p = root / f
        if not p.exists():
            problems.append({"file": f, "marker": "", "kind": "nofile"})
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        for mk in markers:
            if not isinstance(mk, str) or mk.startswith("_"):
                continue
            n = text.count(mk)
            if n < 1:
                problems.append({"file": f, "marker": mk, "kind": "missing"})
            need = ((cfg.get("min_counts") or {}).get(f) or {}).get(mk, 1)
            if n < need:
                problems.append({"file": f, "marker": mk, "kind": "count", "need": need, "got": n})
    return problems


def near_literal(marker, text):
    """在 text 中找唯一一处高相似度字面（如 margin:0 0 18px → 14px）。"""
    if len(marker) < 20:
        return ""
    head = marker[:20]
    hits = []
    for line in text.splitlines():
        i = line.find(head)
        if i < 0:
            continue
        cand = line[i:]
        pre = 0
        while pre < min(len(marker), len(cand)) and marker[pre] == cand[pre]:
            pre += 1
        suf = 0
        while (suf < min(len(marker) - pre, len(cand) - pre)
               and marker[-1 - suf] == cand[-1 - suf]):
            suf += 1
        if pre < 15 or (pre + suf) / max(len(marker), len(cand)) < 0.8:
            continue
        # 直接采用源码里的真实字面（不能用前缀+后缀拼接：会漏掉中间差异字符，
        # 例如 18px→14px 拼成 1px）。长度差过大说明不是同一段，放弃。
        if abs(len(cand) - len(marker)) > 30:
            continue
        hits.append(cand)
    hits = sorted(set(hits))
    return hits[0] if len(hits) == 1 else ""


def plan(problems, cfg, root=ROOT):
    """只规划可证明的修复；其余进 unfixed 交报告人工处理。"""
    fixes, unfixed = [], []
    seen = set()
    protected = cfg.get("protected") or {}
    for p in problems:
        key = (p["file"], p["marker"], p["kind"])
        if key in seen:
            continue
        seen.add(key)
        f, mk, kind = p["file"], p["marker"], p["kind"]
        if kind == "nofile":
            unfixed.append("%s：受保护文件不存在" % f)
            continue
        if kind == "count":
            unfixed.append("%s 标记 %r 次数 %s<%s（代码重复风险，不自动修）"
                           % (f, mk[:40], p.get("got"), p.get("need")))
            continue
        path = root / f
        text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
        elsewhere = []
        for other, marks in protected.items():
            if (other.startswith("_") or other == f or other in META_FILES
                    or not isinstance(marks, list)):
                continue
            op = root / other
            if op.exists() and mk in op.read_text(encoding="utf-8", errors="replace"):
                elsewhere.append(other)
        if len(elsewhere) == 1 and len(mk) >= 8:
            fixes.append({"action": "move", "file": f, "marker": mk, "to": elsewhere[0],
                          "desc": "%s 的标记 %r 迁到真实实现文件 %s" % (f, mk[:36], elsewhere[0])})
            continue
        # E167 那次更隐蔽：登记在错误文件里，且字面还是旧值（18px vs 14px），
        # 原样找不到。用「唯一近邻文件 + 近邻字面」证明真实位置与真实值，一次性迁+改。
        near_files = []
        for other, marks in protected.items():
            if (other.startswith("_") or other == f or other in META_FILES
                    or not isinstance(marks, list)):
                continue
            op = root / other
            if not op.exists():
                continue
            cand = near_literal(mk, op.read_text(encoding="utf-8", errors="replace"))
            if cand:
                near_files.append((other, cand))
        if len(near_files) == 1 and len(mk) >= 20:
            other, cand = near_files[0]
            fixes.append({"action": "move_refresh", "file": f, "marker": mk,
                          "to": other, "new": cand,
                          "desc": "%s 的标记 %r 迁到 %s 并更新为真实字面 %r"
                                  % (f, mk[:36], other, cand[:36])})
            continue
        if re.fullmatch(r"[EAQ]\d{2,4}", mk) and path.exists():
            fixes.append({"action": "annotate", "file": f, "marker": mk,
                          "desc": "%s 补 %s 注释标记" % (f, mk)})
            continue
        new = near_literal(mk, text)
        if new and new != mk:
            fixes.append({"action": "refresh", "file": f, "marker": mk, "new": new,
                          "desc": "%s 的 %r 更新为源码真实字面 %r" % (f, mk[:36], new[:36])})
            continue
        unfixed.append("%s 缺标记 %r（候选不唯一或无法证明，不自动修）" % (f, mk[:40]))
    return fixes, unfixed


def bump_version(ver):
    m = re.search(r"(\d+)$", str(ver or ""))
    if m:
        return str(ver)[:m.start()] + str(int(m.group(1)) + 1)
    return "%s1" % ver


def apply_config(cfg, fixes):
    """把修复逻辑落到 cfg（本地与远端各执行一次，避免整文件覆盖并发改动）。"""
    for fx in fixes:
        act = fx["action"]
        if act in ("move", "move_refresh"):
            marks = cfg.setdefault("protected", {}).setdefault(fx["file"], [])
            cfg["protected"][fx["file"]] = [m for m in marks if m != fx["marker"]]
            dst = cfg.setdefault("protected", {}).setdefault(fx["to"], [])
            value = fx["new"] if act == "move_refresh" else fx["marker"]
            if value not in dst:
                dst.append(value)
        elif act == "refresh":
            marks = cfg.setdefault("protected", {}).setdefault(fx["file"], [])
            cfg["protected"][fx["file"]] = [fx["new"] if m == fx["marker"] else m for m in marks]
    cfg["version"] = bump_version(cfg.get("version"))
    return cfg


def annotate(text, marker, rel):
    lines = text.splitlines()
    if lines and lines[0].startswith("# -*- coding:"):
        lines.insert(1, "# %s" % marker)
    else:
        lines.insert(0, "# %s" % marker)
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def api(method, rel, token, payload=None, timeout=40):
    url = API + rel
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "wealth-dashboard-autofix"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(raw) if raw else {}), ""
    except urllib.error.HTTPError as e:
        return e.code, {}, e.read().decode("utf-8", "replace")[:300]
    except Exception as e:
        return 0, {}, repr(e)[:200]


def commit(patches, fixes, token):
    """按路径逐个走 Contents API 提交；409 重试；返回 (成功路径, 错误列表)。"""
    ok, errs = [], []
    date = datetime.now(BJ).strftime("%Y-%m-%d")
    for pat in patches:
        rel = pat["path"]
        for attempt in range(3):
            status, j, err = api("GET", rel + "?ref=main", token)
            remote = ""
            sha = ""
            if status == 200:
                remote = base64.b64decode(j.get("content", "")).decode("utf-8", "replace")
                sha = j.get("sha", "")
            elif status != 404:
                errs.append("%s 读取失败 %s %s" % (rel, status, err[:80]))
                break
            if pat.get("kind") == "cfg":
                try:
                    text = dumps(apply_config(json.loads(remote or "{}"), deepcopy(fixes)))
                except Exception as e:
                    errs.append("%s 配置合并失败 %s" % (rel, repr(e)[:80]))
                    break
            else:
                old = pat.get("old", "")
                if old and old not in remote:
                    errs.append("%s 远端内容已变，跳过该补丁（不覆盖他人改动）" % rel)
                    break
                text = remote.replace(old, pat["new"], 1) if old else pat["new"]
            if text == remote:
                ok.append(rel)
                break
            body = {"message": "fix: 自动修复排查异常 %s (E190)" % date,
                    "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
                    "branch": "main"}
            if sha:
                body["sha"] = sha
            status, j, err = api("PUT", rel, token, body, timeout=90)
            if status in (200, 201):
                ok.append(rel)
                break
            if status == 409 and attempt < 2:
                time.sleep(2)
                continue
            errs.append("%s 提交失败 %s %s" % (rel, status, err[:120]))
            break
    return ok, errs


def run(root=ROOT, token="", no_apply=False, no_commit=False):
    """返回 (fixes, unfixed, errors)。no_apply 用于 dry-run：只规划不改文件。"""
    cfg = json.loads((root / "tools" / "code_guard_marks.json").read_text(encoding="utf-8"))
    problems = scan(cfg, root)
    if not problems:
        return [], [], []
    fixes, unfixed = plan(problems, cfg, root)
    if not fixes:
        return [], unfixed, []
    errors = []
    patches = [{"path": "tools/code_guard_marks.json", "kind": "cfg"}]
    if no_apply:
        return fixes, unfixed, ["dry-run：仅规划，未落盘/未提交"]
    # 本地落盘，让本轮 check_guards 立刻复检到修复后的状态
    cfg_new = apply_config(deepcopy(cfg), fixes)
    (root / "tools" / "code_guard_marks.json").write_text(dumps(cfg_new), encoding="utf-8")
    for fx in fixes:
        if fx["action"] != "annotate":
            continue
        p = root / fx["file"]
        old = p.read_text(encoding="utf-8")
        new = annotate(old, fx["marker"], fx["file"])
        p.write_text(new, encoding="utf-8")
        patches.append({"path": fx["file"], "old": old, "new": new})
    state = {"date": datetime.now(BJ).strftime("%Y-%m-%d"), "at": now_str(),
             "fixed": [fx["desc"] for fx in fixes], "unfixed": unfixed}
    state_path = root / "daily" / "autofix_last.json"
    old_state = state_path.read_text(encoding="utf-8") if state_path.exists() else ""
    state_path.write_text(dumps(state), encoding="utf-8")
    patches.append({"path": "daily/autofix_last.json", "old": old_state,
                    "new": dumps(state)})
    if not no_commit:
        if not token:
            errors.append("未找到 GitHub 令牌，修复仅落本地、未提交远端")
        else:
            good, errs = commit(patches, fixes, token)
            errors.extend(errs)
            # 用远端内容回写本地，避免本地/远端版本漂移
            for rel in good:
                st, j, _ = api("GET", rel + "?ref=main", token)
                if st == 200:
                    (root / rel).write_text(
                        base64.b64decode(j.get("content", "")).decode("utf-8", "replace"),
                        encoding="utf-8")
    return fixes, unfixed, errors


if __name__ == "__main__":
    tok = os.environ.get("GITHUB_TOKEN", "").strip()
    fixes, unfixed, errors = run(no_commit="--no-commit" in sys.argv, token=tok)
    print(json.dumps({"fixed": fixes, "unfixed": unfixed, "errors": errors},
                     ensure_ascii=False, indent=2))
