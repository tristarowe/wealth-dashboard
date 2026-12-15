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
import time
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
local_rel = None
for rel in (meta.get("images") or []):
    local_rel = ROOT / str(rel).replace("\\", "/")
    break

# E218（2026-12-15）：微信服务号模板消息的图片由「微信服务端」抓取 desp 里的 URL，
# 用的是服务端 UA。实测决定性事实：
#   - qu.ax 对服务端 UA 返回 text/html 落地页（非图片）→ 微信必然裂图（12-15 第二版现场）；
#   - jsDelivr / GitHub Pages 对所有 UA 都稳定返回 image/png，境内可达。
# 第一版裂图根因：图片 commit(03:16:22) 到推送(03:17:44) 仅 82 秒，Pages CDN 未同步。
# 结论：内嵌图回到 jsDelivr/Pages，且推送前必须用「服务端 UA」实测 URL 真返回图片且
# 字节数达标，否则拒绝推送（杜绝再次把落地页/404 交给微信）。不再使用 qu.ax。
CDN = "https://cdn.jsdelivr.net/gh/tristarowe/wealth-dashboard@main/"
PAGES = "https://tristarowe.github.io/wealth-dashboard/"

def _rel_url():
    if local_rel and local_rel.exists():
        return str(local_rel.relative_to(ROOT)).replace("\\", "/")
    return None

# E218 实测补充：jsDelivr 对 @main 有强缓存，?t= 无法强制回源，改图后 3 分钟仍返回旧图；
# 必须 purge.jsdelivr.net 才刷新。GitHub Pages 直读源、无此问题 → 优先 Pages。
# 候选顺序：GitHub Pages（无强缓存）> jsDelivr（需 purge）> meta.imageUrls。
candidates = []
rel = _rel_url()
if rel:
    candidates.append(PAGES + rel)
    candidates.append(CDN + rel)
for u in urls:
    if u not in candidates:
        candidates.append(u)

# 微信服务端抓取常用 UA（curl / 通用客户端），不能用浏览器 UA 自欺欺人。
SERVER_UA = "curl/7.68.0"

# 本地图的精确字节数——用于识别 CDN 是否返回了旧图（新/旧布局字节数不同）。
local_bytes = len(local_rel.read_bytes()) if (local_rel and local_rel.exists()) else 0

def verify_image_url(u):
    """服务端 UA 实测：200 + image/* + 字节数与本地图一致（防 CDN 返回旧图）。
    返回 (ok, detail)。"""
    try:
        # jsDelivr 强缓存：推送前先 purge，确保回源取到最新图。
        if "jsdelivr.net" in u:
            try:
                requests.get("https://purge.jsdelivr.net/" + u.split("cdn.jsdelivr.net/", 1)[1].split("?")[0],
                             timeout=20)
            except Exception:  # noqa: BLE001
                pass
            time.sleep(3)
        sep = "&" if "?" in u else "?"
        r = requests.get(u + sep + "t=" + str(int(time.time())),
                         headers={"User-Agent": SERVER_UA}, timeout=30)
        ct = r.headers.get("Content-Type", "").split(";")[0]
        # 内容一致性：字节数须与本地图完全相同（±2 容忍 HTTP 传输差异）；
        # 若本地图不可用（local_bytes=0）则退化为「image/* 且 >100KB」。
        if local_bytes:
            ok = (r.status_code == 200 and ct.startswith("image/") and abs(len(r.content) - local_bytes) <= 2)
        else:
            ok = (r.status_code == 200 and ct.startswith("image/") and len(r.content) >= 100000)
        return ok, "HTTP %s %s len=%d local=%d" % (r.status_code, ct, len(r.content), local_bytes)
    except Exception as exc:  # noqa: BLE001
        return False, repr(exc)[:120]

image_url = ""
for u in candidates:
    ok, detail = verify_image_url(u)
    print("image check:", u[:70], "->", detail, "OK" if ok else "SKIP")
    if ok:
        image_url = u
        break
if not image_url:
    raise SystemExit("所有候选图链经服务端UA校验均未返回最新图，拒绝推送")

# 加时间戳强制微信服务端重新抓取（避免命中上次裂图的缓存）
sep = "&" if "?" in image_url else "?"
image_url = image_url + sep + "t=" + str(int(time.time()))

print("wechat image:", image_url)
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
