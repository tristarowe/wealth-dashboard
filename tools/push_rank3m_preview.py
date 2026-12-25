"""E371：人工验证入口——在 GitHub Actions 里真实推送一条「万收全榜」独立微信
（长图 + 3:4 高清分页 + 顶部封面 + 小红书文案），核对与正式 `notify.py --rank3m` 一致的渲染效果。

- 拼装直接复用 notify.rank_3m_bundle_today() / notify.compose_3m_rank()，与正式推送逐字一致；
- 推送前用微信服务端常见 UA 逐张校验长图/分页/封面的 URL（200 + image/* + PNG 签名 + 字节一致），
  避免裂图；标题加「【预览】」前缀便于区分；
- 不写 push_state、不影响日常推送幂等，仅用于人工核对样式。
"""
import json
import os
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "daily"))
import notify  # noqa: E402

KEY = os.environ.get("SERVERCHAN_SENDKEY", "").strip()
PAGES = "https://tristarowe.github.io/wealth-dashboard/"
CDN = "https://cdn.jsdelivr.net/gh/tristarowe/wealth-dashboard@main/"
SERVER_UA = "curl/7.68.0"


def expect_bytes(rel):
    """本地根目录 snapshots/ 同名图的字节数（用于识别 CDN 旧图/坏图）；不存在返回 0。"""
    if not rel:
        return 0
    p = ROOT / "snapshots" / Path(str(rel)).name
    return len(p.read_bytes()) if p.exists() else 0


def verify_image_url(u, rel):
    """服务端 UA 实测：200 + 正确 Content-Type + 文件签名（PNG/ZIP）+ 字节数与本地一致。返回 (ok, detail)。"""
    eb = expect_bytes(rel)
    try:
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
        low = str(u).split("?")[0].lower()
        if low.endswith(".zip"):
            sig_ok = r.content.startswith(b"PK\x03\x04")
            type_ok = "zip" in ct.lower() or ct == "application/octet-stream"
        elif low.endswith((".jpg", ".jpeg")):
            sig_ok = r.content.startswith(b"\xff\xd8\xff")
            type_ok = ct.startswith("image/")
        else:
            sig_ok = r.content.startswith(b"\x89PNG\r\n\x1a\n")
            type_ok = ct.startswith("image/")
        if eb:
            ok = r.status_code == 200 and type_ok and sig_ok and abs(len(r.content) - eb) <= 2
        else:
            ok = r.status_code == 200 and type_ok and sig_ok and len(r.content) >= 100000
        return ok, "HTTP %s %s sig=%s len=%d local=%d" % (r.status_code, ct, sig_ok, len(r.content), eb)
    except Exception as exc:  # noqa: BLE001
        return False, repr(exc)[:120]


def pick_url(rel, fallback):
    """按 jsDelivr CDN → Pages → meta 原链顺序，选出服务端 UA 校验通过的那条；全失败返回空串。
    E372/E373：CDN 优先（与生产 upload_self 一致，且微信内加载更快）；图片统一上传在仓库根
    snapshots/<basename>，候选必须用基名拼根路径，否则会误用源目录 snapshots/xhs/ 导致 404。"""
    cands = []
    if rel:
        name = Path(str(rel)).name
        cands += [CDN + "snapshots/" + name, PAGES + "snapshots/" + name]
    if fallback and fallback not in cands:
        cands.append(fallback)
    for u in cands:
        ok, detail = verify_image_url(u, rel)
        print("image check:", u[:80], "->", detail, "OK" if ok else "SKIP")
        if ok:
            return u
    return ""


def main():
    # E374：人工预览允许跨午夜复核最新 meta；生产 notify.py --rank3m 仍严格校验当天，防错推旧图
    bundle = notify.rank_3m_bundle_today(allow_stale=True)
    if not bundle:
        raise SystemExit("万收全榜 meta 缺失，无法预览推送")
    meta_path = ROOT / "daily" / "xhs_3m_rank_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))

    long_u = pick_url(str(meta.get("image") or ""), bundle["long"])
    if not long_u:
        raise SystemExit("所有长图候选链经服务端 UA 校验均失败，拒绝推送")
    cover_u = pick_url(str(meta.get("cover") or ""), bundle.get("cover") or "")
    if not cover_u:
        print("::warning::顶部封面 URL 校验失败，本次不附封面")
    pages = []
    for item in meta.get("pages") or []:
        pu = pick_url(str(item.get("image") or ""), item.get("imageUrl") or "")
        if not pu:
            raise SystemExit("分页 %s 图像校验失败，拒绝推送" % item.get("page"))
        pages.append({"page": item.get("page"), "url": pu})

    zip_u = ""
    zip_mirror = ""
    if meta.get("allZip"):
        zip_u = pick_url(str(meta.get("allZip") or ""), bundle.get("zip") or "")
        if zip_u:
            name = Path(str(meta.get("allZip"))).name
            mirror = (PAGES + "snapshots/" + name) if "cdn.jsdelivr.net" in zip_u else (CDN + "snapshots/" + name)
            ok, detail = verify_image_url(mirror, str(meta.get("allZip") or ""))
            print("zip mirror check:", mirror[:90], "->", detail, "OK" if ok else "SKIP")
            zip_mirror = mirror if ok else ""
        else:
            print("::warning::一键下载 ZIP 校验失败，本次不附下载链接")

    # E376：3x PNG 原始画质高清包（体积约 9.9MB），同样校验主/备域名
    hd_zip_u = ""
    hd_zip_mirror = ""
    if meta.get("hdZip"):
        hd_zip_u = pick_url(str(meta.get("hdZip") or ""), bundle.get("hdZip") or "")
        if hd_zip_u:
            name = Path(str(meta.get("hdZip"))).name
            mirror = (PAGES + "snapshots/" + name) if "cdn.jsdelivr.net" in hd_zip_u else (CDN + "snapshots/" + name)
            ok, detail = verify_image_url(mirror, str(meta.get("hdZip") or ""))
            print("hd zip mirror check:", mirror[:90], "->", detail, "OK" if ok else "SKIP")
            hd_zip_mirror = mirror if ok else ""
        else:
            print("::warning::高清原图包 ZIP 校验失败，本次不附高清下载链接")

    bundle["long"] = long_u
    bundle["cover"] = cover_u
    bundle["pages"] = pages
    bundle["zip"] = zip_u
    bundle["zipMirror"] = zip_mirror
    bundle["hdZip"] = hd_zip_u
    bundle["hdZipMirror"] = hd_zip_mirror
    title, desp = notify.compose_3m_rank(bundle)
    title = "【预览】" + title
    print("title:", title)
    print("long:", long_u)
    print("pages:", len(pages))
    print("zip:", zip_u, "mirror:", bool(zip_mirror))
    print("hdZip:", hd_zip_u, "mirror:", bool(hd_zip_mirror))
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
        print("推送成功，请到微信查看「万收全榜」独立推送效果")


if __name__ == "__main__":
    main()
