"""一次性：在 GitHub Actions 里真实推送一条「建行新品」图文到微信，验证渲染效果。

与 daily/notify.py 早间那条「建行新品」推送完全一致：
  标题「建行新品」；正文 = 竖版图 + 点开放大 + 实线分隔线 + 文案全文。
图片直链优先取 xhs_note_meta.json 的 imageUrls，缺失则用 GitHub Pages 直链。
不写 push_state、不影响日常幂等，仅用于人工核对微信真实样式。

E164：人工验证入口；E165：正文分段改由 notify.compose_xhs_push 统一拼装（含硬换行）。
"""
import json
import os
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
KEY = os.environ.get("SERVERCHAN_SENDKEY", "").strip()
DIVIDER = "─" * 22

# 复用 notify 的拼装/硬换行逻辑，保证验证入口与早间真实推送逐字一致
sys.path.insert(0, str(ROOT / "daily"))
from notify import compose_xhs_push  # noqa: E402

meta = json.loads((ROOT / "daily" / "xhs_note_meta.json").read_text(encoding="utf-8"))
note = (ROOT / "daily" / "xhs_note.md").read_text(encoding="utf-8").strip()

urls = [u for u in (meta.get("imageUrls") or []) if u]
if not urls:
    for rel in (meta.get("images") or [])[:1]:
        urls.append("https://tristarowe.github.io/wealth-dashboard/" + str(rel).replace("\\", "/"))
if not urls:
    raise SystemExit("无可用的小红书图片直链，无法推送")

image_url = urls[0]
title, desp = compose_xhs_push(image_url, note)

print("title:", title)
print("image:", image_url)
print("desp chars:", len(desp))
if not KEY:
    raise SystemExit("未配置 SERVERCHAN_SENDKEY，无法推送")

resp = requests.post(
    f"https://sctapi.ftqq.com/{KEY}.send",
    data={"title": title[:32], "desp": desp},
    timeout=30,
)
data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
print("Server酱返回：", resp.status_code, data)
if data.get("code") == 40001:
    print("Server酱当日额度已满，本条未送达")
elif resp.status_code != 200 or data.get("code") not in (0, None):
    raise SystemExit(f"推送失败：{resp.text[:200]}")
else:
    print("推送成功，请到微信查看「建行新品」这条")
