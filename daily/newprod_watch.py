# -*- coding: utf-8 -*-
"""新品增量哨兵（E237）：在早间主轮之外的时间段抓新品，只有出现「新增产品」才推微信。

背景（用户 2026-12-16 需求）：
  新品公告集中在工作日 10:00–17:00 发布（14–17 点最密），早间 08:xx 主轮只能抓到
  截至当时的公告，当天下午新发布的要等次日早间才进推送。用户要求「其他时间段分别
  抓新品，有新增就推微信，没有新增就不推」。

机制（勿回退）：
  1. 本脚本不负责抓取本身——由工作流先跑 fetch_newproducts.py 落盘 newproducts.json，
     本脚本只读该结果，避免重复抓、重复写库。
  2. 指纹基线 daily/newprod_seen.json 记录已经推送过的产品（指纹 = regCode 优先，
     退化为 name|establish|noticeCode）。首次运行只用当前库初始化基线，**不推送**
     （早间主轮当天已推过，若首次就把存量当新增会重复轰炸）。
  3. 之后每次比较「当前非成立新品指纹 - 基线指纹」，有新增才推：
     - 生成小红书图文（调 xhs_note.py --force，含图床上传）；
     - 用 Server酱推一条「建行新品」（与早间同标题同风格），正文 = 图文 + 本轮新增清单；
     - 推送成功后把新增指纹并入基线；无新增则完全静默。
  4. 独立 Server酱调用 + 独立基线，**不碰 push_state.json**（早间三连推幂等不受影响）。
     每天最多推 3 条（工作流 3 个时段），与早间 2 条合计 5 条，正好在免费额度内；
     额度用尽（code 40001）按警告处理、不写基线，下轮可重试。
  5. 夜间（北京 20:00–06:00）不推送，仅记录。
  6. E332（2026-12-22，用户要求）：推送正文末尾附带「机构×持有期·近一月典型收益矩阵」竖版图
     （xhs_note.py 生成并写入 meta.heatmapImage/heatmapImageUrl）；增量轮同样换本轮唯一文件名上传，
     避免微信按 URL 缓存旧图。

CLI：
  python daily/newprod_watch.py                 # 正式：检测+生成图+推送+更新基线
  python daily/newprod_watch.py --dry-run       # 只检测，不生成图/不推送/不写基线
  python daily/newprod_watch.py --skip-generate # 检测+推送但复用已有图文（图床已有时）
  python daily/newprod_watch.py --asof 2026-12-16 --init  # 手动重建基线（把当前库全量标记为已推）
"""
import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
DAILY = Path(__file__).resolve().parent
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))
import exclusive_tag as ET     # noqa: E402  E386 展示层专享后缀简写唯一源
import xhs_note as XN          # noqa: E402  E387 机构→持有期→期号排序唯一源

NP_JSON = DAILY / "newproducts.json"
SEEN_JSON = DAILY / "newprod_seen.json"
XHS_META = DAILY / "xhs_note_meta.json"
XHS_NOTE = DAILY / "xhs_note.md"
KEY_FILE = DAILY / "serverchan.key"

BJ = timezone(timedelta(hours=8))
DIVIDER = "─" * 22


def now_bj():
    return datetime.now(BJ)


def fingerprint(it):
    """产品稳定指纹：登记编码优先，退化到 名称|成立日|公告销售代码。"""
    reg = str(it.get("regCode") or "").strip()
    if reg:
        return "R:" + reg.upper()
    name = str(it.get("name") or "").strip()
    est = str(it.get("establish") or "").strip()
    code = str(it.get("noticeCode") or "").strip()
    return "N:%s|%s|%s" % (name, est, code)


def load_current():
    """读未成立新品（与早间小红书同源：establish > today）。"""
    if not NP_JSON.exists():
        return [], []
    try:
        d = json.loads(NP_JSON.read_text(encoding="utf-8"))
    except Exception:
        return [], []
    today = now_bj().strftime("%Y-%m-%d")
    items = d.get("items") or []
    future = [it for it in items if (it.get("establish") or "") > today]
    return items, future


def load_seen():
    if not SEEN_JSON.exists():
        return None
    try:
        d = json.loads(SEEN_JSON.read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("seen"), list):
            return d
    except Exception:
        pass
    return None


def save_seen(state):
    tmp = SEEN_JSON.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(SEEN_JSON)


def mark_pushed(items):
    """E358：早间按哨兵格式推送窗口内全部新品后并入基线，防当日哨兵轮重复推同批。

    与 E331 同口径：先并入远端基线，只增不减，绝不把远端已推指纹抹掉。"""
    if not items:
        return 0
    all_items, _ = load_current()
    by_reg = {str(it.get("regCode") or "").strip(): it for it in all_items if it.get("regCode")}
    by_short = {str(it.get("short") or it.get("name") or "").strip(): it for it in all_items}
    add, names = {}, []
    for it in items:
        full = (by_reg.get(str(it.get("regCode") or "").strip())
                or by_short.get(str(it.get("short") or it.get("name") or "").strip()))
        if full:
            k = fingerprint(full)
            add[k] = full
            names.append(short_of(full))
    if not add:
        return 0
    state = load_seen() or {"seen": [], "history": []}
    old = set(state.get("seen") or []) | set(remote_seen_keys())
    state["seen"] = sorted(old | set(add))
    state["lastCheck"] = state["lastPush"] = now_bj().strftime("%Y-%m-%d %H:%M:%S")
    hist = state.setdefault("history", [])
    hist.append({"at": state["lastPush"], "new": len(add),
                 "names": names[:12], "note": "E358 早间无当日新品，按哨兵格式全量推送窗口新品"})
    state["history"] = hist[-30:]
    save_seen(state)
    return len(add)


REMOTE_SEEN_API = ("https://api.github.com/repos/tristarowe/wealth-dashboard/"
                   "contents/daily/newprod_seen.json")


def remote_seen_keys():
    """E331：推送前向 GitHub 复核远端指纹基线，防并发/旧 checkout 重复推送同一只新品。

    只读、无 token 或任何网络/解析异常都静默返回空集，绝不阻断正常推送；
    主防线是 newprod-watch.yml 的 queue: single 串行，本函数是第二层兜底。
    """
    tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if not tok:
        return set()
    try:
        req = urllib.request.Request(
            REMOTE_SEEN_API,
            headers={"Authorization": "Bearer " + tok,
                     "Accept": "application/vnd.github+json",
                     "User-Agent": "newprod-watch"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        raw = base64.b64decode(data.get("content") or "").decode("utf-8")
        seen = (json.loads(raw) or {}).get("seen") or []
        return set(seen)
    except Exception:  # noqa: BLE001
        return set()


def short_of(it):
    """微信新增清单里的短名：优先短名，退化到全名去掉机构前缀。
    E386：末尾括号专享后缀经 ET.shorten_suffix() 缩写（代工专享→代工、房贷专享→房贷）。"""
    s = str(it.get("short") or it.get("name") or "").strip()
    return ET.shorten_suffix(s)[:40]


def build_desp(new_items, note_body, image_url, heatmap_url=None, heatmap_note=None,
               origin_zip=None, origin_zip_mirror=None,
               short_heatmap_url=None, short_heatmap_note=None):
    """E239：输出风格与早间 notify.compose_xhs_push 完全一致——标题「建行新品」、
    正文 = 竖版图 + 点开放大 + 实线分隔线 + 文案全文，不单独造「快讯」格式。
    本轮新增产品在文案末尾补一段「本轮新增」清单，其余逐字同早间推送。
    E332：heatmap_url 非空时在末尾再附「满月产品近一个月收益矩阵」竖版图。
    E338：收益矩阵图下再附该图的小红书标题 + 文案（与早间主轮同源）。
    E377：原图下载改走 ZIP 直下（无损原图，避免微信网页保存压缩/加背景）。
    E387：「本轮新增」清单与图文正文统一按「发行机构 → 持有期 → 期号」排序。
    E404：再附第二张「未满月新品日均万收矩阵」及其专属小红书文案（两张图文案各不相同）。"""
    new_items = sorted(new_items or [], key=XN.sort_key_issuer_hold_issue)
    label_main = "机构×持有期·满月产品近一个月收益矩阵"
    label_short = "机构×持有期·未满月新品日均万收矩阵"
    lines = []
    if image_url:
        lines += [f"![建行新品]({image_url})", ""]
        if origin_zip:
            lab = "⬇️ 下载原图（无损 PNG，ZIP 直下，解压即原图，不压缩不加背景）"
            lines += [f"[{lab}]({origin_zip})"]
            if origin_zip_mirror:
                lines.append(f"[原图备用下载链接]({origin_zip_mirror})")
        else:
            lines.append(f"[点此查看原图（可放大）]({image_url})")
        lines += ["", DIVIDER, ""]
    if note_body:
        lines.append(md_hard_breaks(note_body))
    # 本轮新增清单（附在图文之后，不改变早间图文主体）
    lines += ["", DIVIDER, "", "本轮新增 %d 只：" % len(new_items)]
    for it in new_items:
        seg = ["· " + short_of(it)]
        est = str(it.get("establish") or "")
        if est:
            seg.append("成立 " + est)
        lines.append(" ".join(seg))
    first = True
    for _url, _note, _label in ((heatmap_url, heatmap_note, label_main),
                                (short_heatmap_url, short_heatmap_note, label_short)):
        if not _url:
            continue
        lines += ["", DIVIDER, "", f"![{_label}]({_url})", ""]
        if first:
            if origin_zip:
                lab = "⬇️ 下载原图（无损 PNG，ZIP 直下，解压即原图，不压缩不加背景）（含收益矩阵原图）"
                lines.append(f"[{lab}]({origin_zip})")
                if origin_zip_mirror:
                    lines.append(f"[原图备用下载链接]({origin_zip_mirror})")
            else:
                lines.append(f"[点此查看原图（可放大）]({_url})")
        cap = heatmap_caption(_note, _label)
        if cap:
            lines.append(cap)
        first = False
    return "\n".join(lines)


def heatmap_caption(heatmap_note, label="机构×持有期·满月产品近一个月收益矩阵"):
    """E338/E404：复用 notify.heatmap_caption（收益矩阵图下方的小红书文案区块）；label 区分两张图。"""
    if not heatmap_note:
        return ""
    try:
        sys.path.insert(0, str(DAILY))
        import notify as N
    except Exception as exc:  # noqa: BLE001
        print("::warning::E338 文案区块复用失败（不阻断推送）：%s" % exc, file=sys.stderr)
        return ""
    return N.heatmap_caption(heatmap_note, label)


def md_hard_breaks(text):
    """与 notify.md_hard_breaks 同口径：非空行行尾补两个空格，避免 Server酱吞换行。"""
    out = []
    for line in text.split("\n"):
        out.append((line + "  ") if line.strip() else line)
    return "\n".join(out)


def send_wx(title, desp):
    key = os.environ.get("SERVERCHAN_SENDKEY", "").strip()
    if not key and KEY_FILE.exists():
        key = KEY_FILE.read_text(encoding="utf-8").strip()
    if not key:
        print("未配置 SERVERCHAN_SENDKEY，跳过推送", file=sys.stderr)
        return None  # None = 无额度/未配置，不写基线
    try:
        resp = requests.post(
            f"https://sctapi.ftqq.com/{key}.send",
            data={"title": title[:32], "desp": desp},
            timeout=30,
        )
    except Exception as exc:  # noqa: BLE001
        print("微信推送请求失败：%s" % str(exc)[:160], file=sys.stderr)
        return None
    data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    print("Server酱返回：", resp.status_code, data)
    if data.get("code") == 40001:
        print("::warning::Server酱当日额度用尽，本条未送达（不写基线，下轮重试）", file=sys.stderr)
        return None
    if resp.status_code != 200 or data.get("code") not in (0, None):
        print("::warning::微信推送失败：%s" % resp.text[:200], file=sys.stderr)
        return None
    return True


def generate_xhs():
    """调 xhs_note.py 重新生成当日图文并上传图床（含新增产品）。

    E253（2026-12-16）：哨兵在 11:30/15:00/18:00 三个非早间时段运行，微信推送的
    小红书图第一条泳道须剔除当日泳道——当日新品早间 08:05 主轮已推过，午间/下午
    增量轮不再重复展示。早间主轮（daily-fetch.yml 直调 xhs_note.py）不加此参数，
    行为不变。故这里必须带 --drop-today。"""
    cmd = [sys.executable, str(DAILY / "xhs_note.py"), "--force", "--drop-today"]
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    r = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=600)
    print(r.stdout[-1200:])
    if r.returncode != 0:
        print("::warning::小红书图文生成失败：%s" % r.stderr[-400:], file=sys.stderr)
        return None
    try:
        meta = json.loads(XHS_META.read_text(encoding="utf-8"))
    except Exception:
        return None
    urls = [u for u in (meta.get("imageUrls") or []) if u]
    body = XHS_NOTE.read_text(encoding="utf-8").strip() if XHS_NOTE.exists() else ""

    # E256（2026-12-16）：同一天早间主轮与三个哨兵轮次此前共用唯一文件名
    # xhs-YYYYMMDD-01.png → 唯一 CDN URL。微信/Server酱按 URL 缓存图片，
    # 15:52 那轮虽已用 --drop-today 正确生成了「剔除今日」新图，微信却仍展示
    # 早间缓存的旧图（带今日泳道、无新增）。故每轮增量推送必须改用「本轮唯一
    # 文件名 + 唯一 URL」：把当日图复制成带轮次时间戳的快照再上传，逼微信重新拉取。
    image_url = urls[0] if urls else None
    # E332：收益矩阵竖版图直链（meta 由 xhs_note.py 写入）
    heatmap_url = (meta.get("heatmapImageUrl") or "").strip() or None
    # E338：收益矩阵图的小红书标题 + 文案（随图附在推送里）
    heatmap_note = meta.get("heatmapNote") or {}
    # E404：第二张「未满月新品日均万收矩阵」直链 + 专属文案
    short_url = (meta.get("heatmapShortImageUrl") or "").strip() or None
    short_note = meta.get("heatmapShortNote") or {}
    try:
        made = [ROOT / p for p in (meta.get("images") or []) if p]
        src = made[0] if made else None
        if src and src.exists():
            stamp = now_bj().strftime("%Y%m%d-%H%M%S%f")
            uniq = src.with_name(f"{src.stem}-w{stamp}{src.suffix}")
            shutil.copyfile(src, uniq)
            sys.path.insert(0, str(DAILY))
            from img_host import upload_self
            fresh = upload_self(uniq)
            if fresh:
                image_url = fresh
                print("E256 本轮唯一图链：", image_url)
            # E332：收益矩阵图同样复制成本轮唯一文件名再上传，避免微信缓存旧图
            hrel = meta.get("heatmapImage") or ""
            hsrc = ROOT / str(hrel).replace("\\", "/") if hrel else None
            if hsrc and hsrc.exists():
                huniq = hsrc.with_name(f"{hsrc.stem}-w{stamp}{hsrc.suffix}")
                shutil.copyfile(hsrc, huniq)
                hfresh = upload_self(huniq)
                if hfresh:
                    heatmap_url = hfresh
                    print("E332 收益矩阵本轮唯一图链：", heatmap_url)
                elif heatmap_url:
                    heatmap_url = f"{heatmap_url}?t={int(time.time())}"
            # E404：未满月日均万收矩阵同样换本轮唯一文件名再上传
            srel = meta.get("heatmapShortImage") or ""
            ssrc = ROOT / str(srel).replace("\\", "/") if srel else None
            if ssrc and ssrc.exists():
                suniq = ssrc.with_name(f"{ssrc.stem}-w{stamp}{ssrc.suffix}")
                shutil.copyfile(ssrc, suniq)
                sfresh = upload_self(suniq)
                if sfresh:
                    short_url = sfresh
                    print("E404 未满月万收矩阵本轮唯一图链：", short_url)
                elif short_url:
                    short_url = f"{short_url}?t={int(time.time())}"
    except Exception as exc:  # noqa: BLE001
        print("::warning::E256 唯一图链上传失败，回退原图链：%s" % exc, file=sys.stderr)
        # 兜底：即便上传失败也在 URL 后加时间戳参数，尽量击穿缓存
        if image_url:
            image_url = f"{image_url}?t={int(time.time())}"
        if heatmap_url:
            heatmap_url = f"{heatmap_url}?t={int(time.time())}"
        if short_url:
            short_url = f"{short_url}?t={int(time.time())}"
    return image_url, body, heatmap_url, heatmap_note, short_url, short_note


def main():
    ap = argparse.ArgumentParser(description="新品增量哨兵（E237）")
    ap.add_argument("--dry-run", action="store_true", help="只检测，不生成图/不推送/不写基线")
    ap.add_argument("--skip-generate", action="store_true", help="复用已有图文，不重新生成")
    ap.add_argument("--init", action="store_true", help="把当前库全量标记为已推（重建基线，不推送）")
    ap.add_argument("--asof", default="", help="基准日期说明（仅日志用）")
    args = ap.parse_args()

    all_items, future = load_current()
    cur = {fingerprint(it): it for it in future}
    seen = load_seen()

    # E255：首次运行不再「全量建基线、不推送」——改为把**早间主轮已推的当日/在募泳道**
    # （raiseStart <= today）标记为已推，把**未来泳道**（raiseStart > today，早间 08:05
    # 图里未展示）当作增量推送。这样今天首轮哨兵就能真正推一条，而不会静默空转。
    # --init 仍保留「全量重建基线不推送」语义（手动压制增量用）。
    if seen is None and not args.init:
        today = now_bj().strftime("%Y-%m-%d")
        seeded = {fingerprint(it): it for it in all_items
                  if (it.get("raiseStart") or "") <= today}
        state = {
            "seen": sorted(seeded.keys()),
            "lastCheck": now_bj().strftime("%Y-%m-%d %H:%M:%S"),
            "lastPush": "",
            "history": [],
            "note": "E255：首次运行按早间已推口径建基线（raiseStart<=today=%d 只），未来泳道作为增量待推" % len(seeded),
        }
        if not args.dry_run:
            save_seen(state)
        print("INIT 基线（早间已推口径）：已推 %d 只，未来泳道 %d 只待本轮检测（dry_run=%s）"
              % (len(seeded), len(cur) - len(seeded), args.dry_run))
        seen = state  # 继续走下面的增量检测，本轮即推送未来泳道新品

    if args.init:
        state = {
            "seen": sorted(cur.keys()),
            "lastCheck": now_bj().strftime("%Y-%m-%d %H:%M:%S"),
            "lastPush": "",
            "history": [],
            "note": "手动 --init：全量标记为已推，不推送",
        }
        if not args.dry_run:
            save_seen(state)
        print("INIT 全量基线：%d 只（dry_run=%s），本轮不推送" % (len(cur), args.dry_run))
        print("RESULT new=0 pushed=0 init=1")
        return 0

    old = set(seen.get("seen") or [])
    new_keys = sorted(set(cur.keys()) - old)
    # E331：推送前复核远端基线，把「远端已推但本地 checkout 旧」的指纹剔除；
    # 同时并入 old，避免写回基线时把远端已推指纹抹掉（防基线回退）。
    remote = remote_seen_keys()
    if remote:
        deduped = sorted(set(new_keys) - remote)
        if len(deduped) != len(new_keys):
            print("E331 远端基线复核：剔除已推 %d 只" % (len(new_keys) - len(deduped)))
        new_keys = deduped
        old = old | remote
    print("检测：当前 %d 只，基线 %d 只，新增 %d 只" % (len(cur), len(old), len(new_keys)))
    for k in new_keys[:20]:
        print("  + %s | %s" % (k, short_of(cur[k])))

    if not new_keys:
        state = dict(seen)
        state["lastCheck"] = now_bj().strftime("%Y-%m-%d %H:%M:%S")
        if not args.dry_run:
            save_seen(state)
        print("RESULT new=0 pushed=0")
        return 0

    if args.dry_run:
        print("RESULT new=%d pushed=0 dry_run=1" % len(new_keys))
        return 0

    # 夜间不推送，但也不写基线（留到白天轮补推）
    hour = now_bj().hour
    if hour >= 20 or hour < 6:
        print("夜间时段（北京 %02d:xx）不推送，本轮不写基线" % hour, file=sys.stderr)
        print("RESULT new=%d pushed=0 night=1" % len(new_keys))
        return 0

    image_url, body, heatmap_url, heatmap_note = (None, "", None, None)
    short_url, short_note = None, None
    if args.skip_generate:
        try:
            meta = json.loads(XHS_META.read_text(encoding="utf-8"))
            urls = [u for u in (meta.get("imageUrls") or []) if u]
            image_url = urls[0] if urls else None
            heatmap_url = (meta.get("heatmapImageUrl") or "").strip() or None
            # E338：复用当日 meta 里的矩阵文案
            heatmap_note = meta.get("heatmapNote") or None
            # E404：未满月日均万收矩阵直链 + 文案
            short_url = (meta.get("heatmapShortImageUrl") or "").strip() or None
            short_note = meta.get("heatmapShortNote") or None
            body = XHS_NOTE.read_text(encoding="utf-8").strip() if XHS_NOTE.exists() else ""
        except Exception:
            pass
    else:
        got = generate_xhs()
        if got:
            image_url, body, heatmap_url, heatmap_note, short_url, short_note = got

    # E377：原图 ZIP 直下（本轮唯一文件名，避免微信缓存上一轮 ZIP）；失败则回退旧链接
    origin_zip = origin_zip_mirror = None
    try:
        sys.path.insert(0, str(DAILY))
        import notify as _notify_mod
        _zu, _zm = _notify_mod.xhs_origin_zip_today("-w" + now_bj().strftime("%H%M%S"))
        if _zu:
            origin_zip, origin_zip_mirror = _zu, _zm or None
    except Exception as exc:  # noqa: BLE001
        print("::warning::E377 哨兵原图 ZIP 构造失败（回退旧链接）：%s" % str(exc)[:160], file=sys.stderr)
    desp = build_desp([cur[k] for k in new_keys], body, image_url, heatmap_url, heatmap_note,
                      origin_zip=origin_zip, origin_zip_mirror=origin_zip_mirror,
                      short_heatmap_url=short_url or None,
                      short_heatmap_note=short_note)
    # E239：与早间推送标题完全一致（用户要求不要单独的「建行新品快讯」）
    ok = send_wx("建行新品", desp)
    if not ok:
        print("RESULT new=%d pushed=0 send_failed=1" % len(new_keys))
        return 0

    state = dict(seen)
    state["seen"] = sorted(old | set(new_keys))
    state["lastCheck"] = state["lastPush"] = now_bj().strftime("%Y-%m-%d %H:%M:%S")
    hist = state.setdefault("history", [])
    hist.append({"at": state["lastPush"], "new": len(new_keys),
                 "names": [short_of(cur[k]) for k in new_keys[:12]]})
    state["history"] = hist[-30:]
    save_seen(state)
    print("RESULT new=%d pushed=1" % len(new_keys))
    return 0


if __name__ == "__main__":
    sys.exit(main())
