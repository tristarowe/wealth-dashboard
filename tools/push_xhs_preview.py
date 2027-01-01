"""一次性：在 GitHub Actions 里真实推送一条「建行新品」图文到微信，验证渲染效果。

与 daily/notify.py 早间那条「建行新品」推送完全一致：
  标题「建行新品」；正文 = 竖版图 + 点开放大 + 实线分隔线 + 文案全文。
图片直链优先取 xhs_note_meta.json 的 imageUrls，缺失则用 GitHub Pages 直链。
不写 push_state、不影响日常幂等，仅用于人工核对微信真实样式。

E164：人工验证入口；E165：正文分段改由 notify.compose_xhs_push 统一拼装（含硬换行）。
E332：与早间真实推送一致，同步附带「机构×持有期·近一月典型收益矩阵」竖版图（校验失败则不附）。
E401：无今日/未来新品时 meta 的 images/imageUrls 为空且 noNewProducts=True——此时不生成/不推送
新品预告图属正常，但仍须按早间同一套哨兵格式把收益矩阵图 + 文案 + 原图 ZIP 一起推送。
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
from notify import compose_sentinel_format, compose_xhs_push  # noqa: E402

meta = json.loads((ROOT / "daily" / "xhs_note_meta.json").read_text(encoding="utf-8"))
note = (ROOT / "daily" / "xhs_note.md").read_text(encoding="utf-8").strip()

urls = [u for u in (meta.get("imageUrls") or []) if u]
local_rel = None
for rel in (meta.get("images") or []):
    local_rel = ROOT / str(rel).replace("\\", "/")
    break
heatmap_only = bool(meta.get("noNewProducts")) or local_rel is None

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

# E221（2026-12-15）：字节数一致 ≠ 图片有效。12-15 裂图真凶是 core.autocrlf=true
# 把 PNG 签名 89 50 4E 47 0D 0A 1A 0A 中的 0D 0A 转成 0A，文件头损坏，
# 微信必然打不开，但字节数只差 0、Content-Type 仍是 image/png，旧校验放行了坏图。
# 推送前必须用 PIL verify() 验证本地图是真的可解码图片 + PNG 签名正确。
def assert_local_image_valid(path=None):
    """E401：path 缺省校验主图；仅收益矩阵图模式校验矩阵图，避免无主图时误拒推送。"""
    from PIL import Image as _Image
    p = path if path is not None else local_rel
    if not p or not p.exists():
        raise SystemExit("本地图不存在，拒绝推送")
    raw = p.read_bytes()
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise SystemExit(
            "E221 本地图 PNG 签名损坏（%s）：疑似被 git 换行转换破坏，拒绝推送" %
            raw[:8].hex())
    try:
        im = _Image.open(p)
        im.verify()
    except Exception as exc:
        raise SystemExit("E221 本地图无法解码（%s），拒绝推送" % str(exc)[:80])
    print("local image verified: PNG %s %dB" % (raw[:8].hex(), len(raw)))

hm_rel = str(meta.get("heatmapImage") or "").replace("\\", "/")
hm_local = (ROOT / hm_rel) if hm_rel else None
# E404：第二张「未满月新品日均万收矩阵」
hs_rel = str(meta.get("heatmapShortImage") or "").replace("\\", "/")
hs_local = (ROOT / hs_rel) if hs_rel else None
if heatmap_only:
    if not (hm_local and hm_local.exists()):
        raise SystemExit("E401 仅收益矩阵图模式但矩阵图不存在，拒绝推送")
    assert_local_image_valid(hm_local)
    if hs_local and hs_local.exists():
        assert_local_image_valid(hs_local)
else:
    assert_local_image_valid()

def verify_image_url(u, expect_bytes=None):
    """服务端 UA 实测：200 + image/* + 字节数与本地图一致（防 CDN 返回旧图）。
    E332：expect_bytes 可传入另一张本地图（收益矩阵竖版图）的字节数做同样一致性校验。
    返回 (ok, detail)。"""
    eb = local_bytes if expect_bytes is None else expect_bytes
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
        # E221：远端返回的字节本身必须是有效 PNG（签名正确），防 CDN 缓存了
        # 被换行转换破坏的坏图——只验字节数/Content-Type 会让坏图蒙混过关。
        png_ok = r.content.startswith(b"\x89PNG\r\n\x1a\n")
        # 内容一致性：字节数须与本地图完全相同（±2 容忍 HTTP 传输差异）；
        # 若本地图不可用（local_bytes=0）则退化为「image/* 且 >100KB」。
        if eb:
            ok = (r.status_code == 200 and ct.startswith("image/") and png_ok
                  and abs(len(r.content) - eb) <= 2)
        else:
            ok = (r.status_code == 200 and ct.startswith("image/") and png_ok
                  and len(r.content) >= 100000)
        return ok, "HTTP %s %s pngsig=%s len=%d local=%d" % (
            r.status_code, ct, png_ok, len(r.content), eb)
    except Exception as exc:  # noqa: BLE001
        return False, repr(exc)[:120]

image_url = ""
if not heatmap_only:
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

# E332/E401：收益矩阵竖版图（随新品推送一起推）；同样用服务端 UA 校验字节一致，
# 校验失败则不附；仅收益矩阵图模式下校验失败直接拒推（否则会发空推送）。
hm_url = ""
hm_bytes = len(hm_local.read_bytes()) if (hm_local and hm_local.exists()) else 0
hm_candidates = []
if hm_rel:
    hm_candidates += [PAGES + hm_rel, CDN + hm_rel]
if meta.get("heatmapImageUrl"):
    hm_candidates.append(meta["heatmapImageUrl"])
for u in hm_candidates:
    ok, detail = verify_image_url(u, expect_bytes=hm_bytes)
    print("heatmap check:", u[:70], "->", detail, "OK" if ok else "SKIP")
    if ok:
        hm_url = u
        break
if hm_url:
    hm_url = hm_url + ("&" if "?" in hm_url else "?") + "t=" + str(int(time.time()))
elif heatmap_only:
    raise SystemExit("E401 仅收益矩阵图模式但矩阵图链校验失败，拒绝空推送")
else:
    print("::warning::收益矩阵图链校验失败，本次不附收益矩阵图")

# E404：未满月日均万收矩阵链校验（失败则不附；仅矩阵模式下满月图已在则允许只推满月）
hs_url = ""
hs_bytes = len(hs_local.read_bytes()) if (hs_local and hs_local.exists()) else 0
hs_candidates = []
if hs_rel:
    hs_candidates += [PAGES + hs_rel, CDN + hs_rel]
if meta.get("heatmapShortImageUrl"):
    hs_candidates.append(meta["heatmapShortImageUrl"])
for u in hs_candidates:
    ok, detail = verify_image_url(u, expect_bytes=hs_bytes)
    print("short heatmap check:", u[:70], "->", detail, "OK" if ok else "SKIP")
    if ok:
        hs_url = u
        break
if hs_url:
    hs_url = hs_url + ("&" if "?" in hs_url else "?") + "t=" + str(int(time.time()))
else:
    print("::warning::未满月日均万收矩阵链校验失败，本次不附该图")

# E377：原图 ZIP 直下（小红书 PNG + 两张收益矩阵 PNG）；上传失败则退化旧链接
origin_items = []
for _i, _rel in enumerate(meta.get("images") or [], 1):
    _p = ROOT / str(_rel).replace("\\", "/")
    if _p.is_file():
        origin_items.append((_p, f"{meta.get('asOf') or 'xhs'}_建行新品_{_i}_原图.png"))
if hm_local and hm_local.is_file():
    origin_items.append((hm_local, f"{meta.get('asOf') or 'xhs'}_收益矩阵_原图.png"))
if hs_local and hs_local.is_file():
    origin_items.append((hs_local, f"{meta.get('asOf') or 'xhs'}_收益矩阵_未满月日均万收_原图.png"))
zip_url, zip_mirror = "", ""
if origin_items:
    from img_host import upload_origin_zip
    zip_url, zip_mirror = upload_origin_zip(f"xhs-{meta.get('asOf') or 'today'}-hd.zip", origin_items)
print("origin zip:", zip_url or "(none)")

print("wechat image:", image_url or "(none, heatmap-only)")
print("heatmap image:", hm_url or "(none)")
print("short heatmap image:", hs_url or "(none)")
if heatmap_only:
    # E401：与 notify.py 早间无新品分支逐字同源（哨兵格式 + 两张矩阵图 + 各自文案 + ZIP）
    desp = compose_sentinel_format([], "", None, hm_url, meta.get("heatmapNote") or {},
                                   origin_zip=zip_url or None,
                                   origin_zip_mirror=zip_mirror or None,
                                   short_heatmap_url=hs_url or None,
                                   short_heatmap_note=meta.get("heatmapShortNote") or {},
                                   )
    desp += "\n\n（今日无新品，本条附收益矩阵图）"
    title = "建行新品"
else:
    title, desp = compose_xhs_push(image_url, note, hm_url or None,
                                   heatmap_note=meta.get("heatmapNote") or None,
                                   origin_zip=zip_url or None, origin_zip_mirror=zip_mirror or None,
                                   short_heatmap_url=hs_url or None,
                                   short_heatmap_note=meta.get("heatmapShortNote") or {})

print("title:", title)
print("image:", image_url)
print("origin zip:", zip_url or "(none)")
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
