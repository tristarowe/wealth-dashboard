"""api_push 的 urllib 稳通道外壳：守卫逻辑与 api_push.py 完全一致，仅把 requests 换成带退避重试的 urllib。

不改 api_push.py 本体。凭据从主工作区读取（worktree 的 .git 是指针文件）。
用法：python tools/api_push_urllib.py "提交信息" [--check] <文件...>
"""
import base64
import hashlib
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CRED = Path("C:/Users/luomeiting/WorkBuddy/2026-11-17-13-31-43/wealth-dashboard/.git/git-credentials")
MARKS = ROOT / "tools" / "code_guard_marks.json"
STATE = ROOT / "tools" / ".sync_state.json"
REPO = "tristarowe/wealth-dashboard"
BRANCH = "main"
API = f"https://api.github.com/repos/{REPO}"
SHRINK_RATIO = 0.6
_opener = urllib.request.build_opener()
_token = None


def token():
    global _token
    if _token is None:
        s = CRED.read_text(encoding="utf-8").strip()
        _token = re.search(r"gh[pous]_[A-Za-z0-9]+", s).group(0)
    return _token


def req(method, url, body=None, timeout=60):
    """带退避重试的 urllib 请求；返回 (status, json_or_bytes)。"""
    headers = {"Authorization": "Bearer " + token(), "Accept": "application/vnd.github+json",
               "User-Agent": "wealth-api-urllib", "Content-Type": "application/json"}
    data = json.dumps(body).encode("utf-8") if body is not None else None
    last = None
    for i in range(6):
        try:
            r = _opener.open(urllib.request.Request(url, data=data, headers=headers, method=method), timeout=timeout)
            raw = r.read()
            # E390：204/空响应（如 workflow_dispatch）直接返回，不触发 json.loads 异常重试导致重复 dispatch；
            # 非 JSON 响应（如日志 ZIP）原样返回 bytes。
            if not raw:
                return r.status, {}
            if "json" not in r.headers.get("Content-Type", ""):
                return r.status, raw
            return r.status, json.loads(raw)
        except urllib.error.HTTPError as e:
            last = e
            if e.code < 500:
                try:
                    return e.code, json.loads(e.read())
                except Exception:
                    return e.code, {}
        except Exception as e:
            last = e
        time.sleep(1.5 * (i + 1))
    raise last


def blob_sha(data: bytes) -> str:
    h = hashlib.sha1()
    h.update(b"blob %d\0" % len(data)); h.update(data)
    return h.hexdigest()


def line_count(text):
    return text.count("\n") + (0 if text.endswith("\n") else 1)


# E389：二进制文件禁止 CRLF→LF 规范化（PNG 签名固定含 0D0A，替换即损坏图片）
BINARY_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico",
    ".zip", ".gz", ".pdf", ".woff", ".woff2", ".ttf", ".otf",
    ".bin", ".pyc", ".xlsx", ".pptx", ".docx",
})


def workspace_bytes(rel):
    wp = ROOT / rel
    if not wp.is_file():
        return None
    d = wp.read_bytes()
    if wp.suffix.lower() in BINARY_EXTS or b"\0" in d:
        return d  # E389：二进制原字节直传，保护 PNG/JPG/ZIP 签名与内容
    return d.replace(b"\r\n", b"\n")


def head_blob(path):
    r = subprocess.run(("git", "rev-parse", "HEAD:" + path), cwd=ROOT, capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def main():
    args = sys.argv[1:]
    check_only = "--check" in args
    pos = [a for a in args if a != "--check"]
    if len(pos) < 2:
        print("用法: api_push_urllib.py '提交信息' [--check] <文件...>")
        return 1
    message, paths = pos[0], pos[1:]

    data = json.loads(MARKS.read_text(encoding="utf-8"))
    protected = {k: v for k, v in data.get("protected", {}).items() if not k.startswith("_")}
    min_counts = {k: v for k, v in (data.get("min_counts") or {}).items() if not k.startswith("_")}
    state = json.loads(STATE.read_text(encoding="utf-8")).get("files", {}) if STATE.exists() else {}

    st, ref = req("GET", f"{API}/git/ref/heads/{BRANCH}")
    head = ref["object"]["sha"]
    st, cmt = req("GET", f"{API}/git/commits/{head}")
    base = cmt["tree"]["sha"]
    st, tree = req("GET", f"{API}/git/trees/{head}?recursive=1")
    remote = {i["path"]: i["sha"] for i in tree.get("tree", []) if i.get("type") == "blob"}
    print("远端 HEAD", head[:8])

    problems, payload = [], []
    for rel in paths:
        d = workspace_bytes(rel)
        if d is None:
            print("工作区文件不存在:", rel, file=sys.stderr); return 1
        lsha, rsha = blob_sha(d), remote.get(rel)
        payload.append((rel, d, lsha))
        if rel not in protected:
            continue
        text = d.decode("utf-8", "ignore")
        for m in protected[rel] or []:
            need = int((min_counts.get(rel) or {}).get(m, 1) or 1)
            got = text.count(m)
            if got < need:
                problems.append(f"{rel} 缺少标记「{m}」(需≥{need},实际{got})")
        if rsha and rsha != lsha:
            bsha = state.get(rel)
            if bsha is None:
                hsha = head_blob(rel)
                if hsha and hsha != rsha:
                    problems.append(f"{rel} 未登记基线且本地 HEAD 与远端不同")
            elif bsha != rsha:
                problems.append(f"{rel} 远端在本机上次同步后已变更(基线 {bsha[:8]} ≠ 远端 {rsha[:8]})")
            st, robj = req("GET", f"{API}/git/blobs/{rsha}")
            if st == 200:
                old = base64.b64decode(robj["content"]).decode("utf-8", "ignore")
                lo, ln = line_count(old), line_count(text)
                if lo > 50 and ln < lo * SHRINK_RATIO:
                    problems.append(f"{rel} 行数骤减(远端 {lo} → 本地 {ln})")

    if problems:
        print("!! 拒绝推送（整批不写）：", file=sys.stderr)
        for p in problems:
            print("   -", p, file=sys.stderr)
        return 2
    if check_only:
        print(f"校验通过（未推送）。本次将推送 {len(payload)} 个文件。")
        return 0

    entries = []
    for rel, d, lsha in payload:
        st, obj = req("POST", f"{API}/git/blobs", {"content": base64.b64encode(d).decode("ascii"), "encoding": "base64"})
        if st not in (200, 201):
            print("上传失败", rel, st, file=sys.stderr); return 1
        if obj["sha"] != lsha:
            print("blob sha 不一致", rel, file=sys.stderr); return 1
        entries.append({"path": rel, "mode": "100644", "type": "blob", "sha": lsha})
        print("  ", rel, lsha[:8])
    st, nt = req("POST", f"{API}/git/trees", {"base_tree": base, "tree": entries})
    if st not in (200, 201):
        print("建树失败", st, file=sys.stderr); return 1
    st, nc = req("POST", f"{API}/git/commits", {"message": message, "tree": nt["sha"], "parents": [head]})
    if st not in (200, 201):
        print("建提交失败", st, file=sys.stderr); return 1
    new = nc["sha"]
    st, up = req("PATCH", f"{API}/git/refs/heads/{BRANCH}", {"sha": new, "force": False})
    if st not in (200, 201):
        print("更新分支失败", st, file=sys.stderr); return 1
    raw = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    raw.setdefault("files", {}).update({rel: sha for rel, _d, sha in payload})
    raw["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    STATE.write_text(json.dumps(raw, ensure_ascii=False, indent=1), encoding="utf-8")
    print("已推送", new[:8], "->", message)
    return 0


if __name__ == "__main__":
    sys.exit(main())
