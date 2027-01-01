"""通过 Server酱 把看板长图 + 当日摘要推送到个人微信。"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

# E233：排查报告改走邮件（收益长图/新品预告仍走微信 Server酱）
import mailer
from img_host import upload, upload_origin_zip
from push_once import (already_pushed_today, force_enabled, has_sent_today,
                       mark_sent, mark_skipped, status_text, today_str)

ROOT = Path(__file__).resolve().parent.parent
STATS = Path(__file__).resolve().parent / "stats.json"
META = Path(__file__).resolve().parent / "shot_meta.json"
XHS_NOTE = Path(__file__).resolve().parent / "xhs_note.md"
XHS_META = Path(__file__).resolve().parent / "xhs_note_meta.json"

KEY = os.environ.get("SERVERCHAN_SENDKEY", "").strip()
KEY_FILE = Path(__file__).resolve().parent / "serverchan.key"
if not KEY and KEY_FILE.exists():
    KEY = KEY_FILE.read_text(encoding="utf-8").strip()

# 实线分隔符：直接用文字线，颜色随正文字体，和正文一致
DIVIDER = "─" * 22

# 2026-11-24：用户要求取消「夜间新品预告推送」。
# nightly 这一轮（北京 21:50 GitHub cron / 22:00 Gitee dispatch）保留了看板长图与当日收益，
# 只不再发「新品预告」那条；早间那轮（07:20/07:30）照常发新品预告。
# 用北京时间判断而非 event.schedule，因 Gitee 走 workflow_dispatch 无 schedule 字段。
NIGHT_SKIP_NEWPROD = True
BJ_TZ = timezone(timedelta(hours=8))

# E377：微信里点图片链接只会打开网页预览，保存/下载会被再次压缩并加白边背景。
# 所有推送的「查看原图」统一改为直接下载原图 ZIP（ZIP_STORED 不压缩画质），解压即原图。
ORIGIN_ZIP_LABEL = "⬇️ 下载原图（无损 PNG，ZIP 直下，解压即原图，不压缩不加背景）"

# E404：收益矩阵 2.0 两张图的推送标签（与 daily/xhs_heatmap.py 的 HEAT_LABEL/HEAT_SHORT_LABEL 一致）
HEAT_LABEL = "机构×持有期·满月产品近一个月收益矩阵"
HEAT_SHORT_LABEL = "机构×持有期·未满月新品日均万收矩阵"


def _origin_link_lines(primary, mirror="", label=ORIGIN_ZIP_LABEL):
    """E377：原图 ZIP 直下链接（主链 + 备用链）；未提供时返回空列表（调用方走旧兜底）。"""
    if not primary:
        return []
    out = [f"[{label}]({primary})"]
    if mirror:
        out.append(f"[原图备用下载链接]({mirror})")
    return out


def xhs_origin_zip_today(unique_suffix=""):
    """E377：把当天小红书主图 + 收益矩阵原图打包成 ZIP 直下，返回 (主链, 备用链)。
    unique_suffix 供哨兵增量轮拼唯一文件名，避免微信缓存上一轮 ZIP。"""
    if not XHS_META.exists():
        return "", ""
    try:
        meta = json.loads(XHS_META.read_text(encoding="utf-8"))
    except ValueError:
        return "", ""
    tag = (meta.get("asOf") or "").strip()
    if tag != datetime.now(BJ_TZ).strftime("%Y%m%d"):
        return "", ""
    items = []
    for i, rel in enumerate(meta.get("images") or [], 1):
        p = ROOT / str(rel).replace("\\", "/")
        if p.is_file():
            items.append((p, f"{tag}_建行新品_{i}_原图.png"))
    hm = str(meta.get("heatmapImage") or "").replace("\\", "/")
    if hm:
        hp = ROOT / hm
        if hp.is_file():
            items.append((hp, f"{tag}_收益矩阵_原图.png"))
    # E404：未满月新品日均万收矩阵原图一并打包
    hs = str(meta.get("heatmapShortImage") or "").replace("\\", "/")
    if hs:
        hsp = ROOT / hs
        if hsp.is_file():
            items.append((hsp, f"{tag}_收益矩阵_未满月日均万收_原图.png"))
    if not items:
        return "", ""
    return upload_origin_zip(f"xhs-{tag}-hd{unique_suffix}.zip", items)


def is_night_run():
    """是否夜间轮次：北京时间 20:00–次日 05:59（E109）。

    2026-12-03 事故：晚间轮 23:58 挂号、00:28 才结束，旧窗口只到 23:59，
    跨零点后按「白天轮」处理，失败告警在 00:30 推到微信。窗口改为跨零点，
    夜间轮次无论排队到几点都保持静默，由早间看门狗/排查兜底。
    可设 NP_FORCE_NEWPROD=1 强制发、=0 强制跳过。
    """
    force = os.environ.get("NP_FORCE_NEWPROD", "").strip()
    if force == "1":
        return False
    if force == "0":
        return True
    hour = datetime.now(BJ_TZ).hour
    return hour >= 20 or hour < 6


def _note_shot_error(msg):
    """E330：长图缺失/上传失败时留痕，供微信正文与排查报告看到真实原因。"""
    err = Path(__file__).resolve().parent / "shot_error.txt"
    text = err.read_text(encoding="utf-8").strip() if err.exists() else ""
    if msg not in text:
        err.write_text((text + "\n" if text else "") + msg, encoding="utf-8")


def compose(stats, img_url, income, img_link=None, origin_zip=None, origin_zip_mirror=None):
    title = "理财产品收益看板"
    lines = [
        f"**当日收益总计**：{income or '—'} 元",
        f"**本月产品表现**：正收益 {stats['pos']} · 回撤 {stats['neg']} · 挂0 {stats['flat']}",
    ]
    if img_url:
        lines += ["", DIVIDER, f"![看板长图]({img_url})"]
        if origin_zip:
            lines += _origin_link_lines(origin_zip, origin_zip_mirror or "")
        else:
            lines.append(f"[点此查看原图（可放大）]({img_link or img_url})")
    return title, "\n\n".join(lines)


def compose_new_products(groups, img_url, img_link=None, origin_zip=None, origin_zip_mirror=None):
    blocks = []
    groups = sorted(
        groups,
        key=lambda g: min((it.get("date", "") for it in g.get("items") or []), default=""),
    )
    for g in groups:
        lines = [g.get("channel", "")]
        for i, it in enumerate(g.get("items") or [], 1):
            parts = [
                f"（{i}）{it.get('date', '')}",
                it.get("name", ""),
                it.get("risk", ""),
                it.get("quota", ""),
            ]
            lines.append("，".join(p for p in parts if p and p != "—"))
        blocks.append("\n\n".join(lines))
    desp = "\n\n".join(blocks)
    if img_url:
        desp += f"\n\n{DIVIDER}\n\n"
        desp += f"![新品预告]({img_url})"
        # E377：原图下载改走 ZIP 直下（避免微信网页保存压缩/加背景）
        if origin_zip:
            for ln in _origin_link_lines(origin_zip, origin_zip_mirror or ""):
                desp += f"\n\n{ln}"
        else:
            desp += f"\n\n[点此查看原图（可放大）]({img_link or img_url})"
    return "新品预告", desp


def _heatmap_url_today(url_key, image_key):
    """E332/E404：读取当天某张收益矩阵图直链（meta.asOf 须为北京时间当天）。
    直链缺失时现传本地图兜底；当天没有/上传失败返回空串（不阻断新品推送）。"""
    if not XHS_META.exists():
        return ""
    try:
        meta = json.loads(XHS_META.read_text(encoding="utf-8"))
    except ValueError:
        return ""
    if (meta.get("asOf") or "") != datetime.now(BJ_TZ).strftime("%Y%m%d"):
        return ""
    u = (meta.get(url_key) or "").strip()
    if u:
        return u
    rel = meta.get(image_key) or ""
    if rel:
        p = ROOT / str(rel).replace("\\", "/")
        if p.exists():
            got, _ = upload(p)
            return got or ""
    return ""


def heatmap_today():
    """E332：当天「满月产品近一个月收益矩阵」直链（meta.heatmapImageUrl）。"""
    return _heatmap_url_today("heatmapImageUrl", "heatmapImage")


def heatmap_short_today():
    """E404：当天「未满月新品日均万收矩阵」直链（meta.heatmapShortImageUrl）。"""
    return _heatmap_url_today("heatmapShortImageUrl", "heatmapShortImage")


def xhs_today():
    """E158：读取当天小红书图文（xhs_note.py 早间先于 notify 生成）。
    元数据 asOf 必须是北京时间当天紧凑日期且图片直链齐全，否则返回 None 走原新品预告兜底。
    E332：返回三元组 (主图直链, 文案, 收益矩阵竖版图直链或空串)，供同一条新品推送附带。"""
    if not XHS_NOTE.exists() or not XHS_META.exists():
        return None
    try:
        meta = json.loads(XHS_META.read_text(encoding="utf-8"))
    except ValueError:
        return None
    if (meta.get("asOf") or "") != datetime.now(BJ_TZ).strftime("%Y%m%d"):
        return None
    urls = [u for u in (meta.get("imageUrls") or []) if u]
    if not urls:
        # 直链缺失时现传本地图（早间 xhs_note.py 通常已上传；此处兜底避免退回旧推送）
        for rel in meta.get("images") or []:
            p = ROOT / str(rel).replace("\\", "/")
            if p.exists():
                got, _ = upload(p)
                if got:
                    urls.append(got)
                    break
    if not urls:
        return None
    try:
        body = XHS_NOTE.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not body:
        return None
    return urls[0], body, heatmap_today()


def md_hard_breaks(text):
    """E165：Server酱 Turbo 渲染时把单个换行吞成空格，产品/攻略步骤会连成一长段。
    给每个非空行行尾补两个空格 → Markdown 硬换行，微信里每行独立成行。
    空行保持空行（段落分隔），不改文案文件本身（小红书复制仍干净）。"""
    out = []
    for line in text.split("\n"):
        out.append((line + "  ") if line.strip() else line)
    return "\n".join(out)


def _heatmap_note_today(key):
    """E338/E404：读取当天某张收益矩阵图的小红书标题 + 文案（meta[key]）。
    当天缺 meta / 缺文案返回 None（推送仍只附图，不阻断）。"""
    if not XHS_META.exists():
        return None
    try:
        meta = json.loads(XHS_META.read_text(encoding="utf-8"))
    except ValueError:
        return None
    if (meta.get("asOf") or "") != datetime.now(BJ_TZ).strftime("%Y%m%d"):
        return None
    note = meta.get(key) or {}
    body = (note.get("body") or "").strip()
    if not body:
        return None
    return {"title": (note.get("title") or "").strip(), "body": body}


def heatmap_note_today():
    """E338：当天「满月产品近一个月收益矩阵」的小红书标题 + 文案（meta.heatmapNote）。"""
    return _heatmap_note_today("heatmapNote")


def heatmap_note_short_today():
    """E404：当天「未满月新品日均万收矩阵」的小红书标题 + 文案（meta.heatmapShortNote）。"""
    return _heatmap_note_today("heatmapShortNote")


def append_heatmap(desp, heatmap_url, heatmap_note=None, origin_zip=None, origin_zip_mirror=None,
                   short_heatmap_url=None, short_heatmap_note=None):
    """E332/E404：把两张收益矩阵竖版图（满月产品近一个月 / 未满月新品日均万收）附在推送末尾
    （同一条推送，不新增条数）；每张图下各附自己的小红书标题 + 文案（各图文案不同）。
    E377：原图下载改走 ZIP 直下（无损原图，避免微信网页保存压缩/加背景），ZIP 含两张矩阵原图。"""
    first = True
    for url, note, label in ((heatmap_url, heatmap_note, HEAT_LABEL),
                             (short_heatmap_url, short_heatmap_note, HEAT_SHORT_LABEL)):
        if not url:
            continue
        desp += f"\n\n{DIVIDER}\n\n![{label}]({url})"
        if first and origin_zip:
            for ln in _origin_link_lines(origin_zip, origin_zip_mirror or "",
                                        ORIGIN_ZIP_LABEL + "（含收益矩阵原图）"):
                desp += f"\n\n{ln}"
        elif first:
            desp += f"\n\n[点此查看原图（可放大）]({url})"
        desp += heatmap_caption(note, label)
        first = False
    return desp


def heatmap_caption(heatmap_note, label=HEAT_LABEL):
    """E338/E404：收益矩阵图下方的小红书文案区块（标题 + 正文），供推送复用；label 区分是哪张图。"""
    if not heatmap_note:
        return ""
    title = (heatmap_note.get("title") or "").strip()
    body = (heatmap_note.get("body") or "").strip()
    if not body:
        return ""
    out = f"\n\n{DIVIDER}\n\n📊 {label}（小红书文案，可直接复制发布）\n\n"
    if title:
        out += f"标题：{title}\n\n"
    out += md_hard_breaks(body)
    return out


def rank_3m_today():
    """E362：读取当天「建行近3个月新品万收全榜」(imageUrl, note)；缺失/异常返回 None，不阻断推送。"""
    try:
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_3m_rank as R3
        return R3.rank_today()
    except Exception as exc:  # noqa: BLE001
        print("E362 万收全榜读取异常（跳过附图）：%s" % str(exc)[:160], file=sys.stderr)
        return None


def rank_3m_caption(note):
    """E362：万收全榜图下方的小红书标题 + 文案区块（整段可复制发布）。"""
    if not note:
        return ""
    title = (note.get("title") or "").strip()
    body = (note.get("body") or "").strip()
    if not body:
        return ""
    # E363：区块标题与排行榜主标题同步为「建行近3个月新品排行榜」
    out = f"\n\n{DIVIDER}\n\n📊 建行近3个月新品排行榜（小红书文案，可直接复制发布）\n\n"
    if title:
        out += f"标题：{title}\n\n"
    out += md_hard_breaks(body)
    return out


def append_3m_rank(desp, url, note=None):
    """E362：把万收全榜长图 + 小红书标题文案附在「收益看板」同一条推送末尾（不新增推送条数）。
    E370 起收益看板不再调用，保留为独立推送正文的图块拼装工具。"""
    if not url:
        return desp
    u = f"{url}{'&' if '?' in url else '?'}t={int(time.time())}"
    return (desp + f"\n\n{DIVIDER}\n\n"
            f"![建行近3个月新品万收全榜]({u})\n\n"
            f"[点此查看原图（可放大）]({u})" + rank_3m_caption(note))


def rank_3m_bundle_today(allow_stale=False):
    """E370：读取当天万收全榜全套（长图/分页/封面/文案）；异常返回 None，不阻断其它推送。
    E374：allow_stale=True 仅供人工预览跨午夜复核，生产 push_rank3m 仍严格当天。"""
    try:
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_3m_rank as R3
        return R3.rank_bundle_today(allow_stale=allow_stale)
    except Exception as exc:  # noqa: BLE001
        print("E370 万收全榜读取异常：%s" % str(exc)[:160], file=sys.stderr)
        return None


def compose_3m_rank(bundle):
    """E370：万收全榜独立推送正文——长图 + 3:4 高清分页 + 顶部封面（+ 小红书文案）。"""
    t = int(time.time())

    def stamped(u):
        return f"{u}{'&' if '?' in u else '?'}t={t}"

    note = bundle.get("note") or {}
    title = (note.get("title") or "").strip() or "建行近3个月新品万收全榜"
    pages = bundle.get("pages") or []
    blocks = []
    # E372/E373：置顶「一键下载全部图片」轻量 ZIP（微信里图片被压缩/打不开时可整包快速下载），附另一域名备用链
    if bundle.get("zip"):
        zu = stamped(bundle["zip"])
        tip = (f"📦 **一键下载全部图片**（长图 + {len(pages)} 张分页 + 封面 + 文案，轻量 ZIP，下载更快）\n\n"
               f"[点此一键下载全部图片]({zu})")
        if bundle.get("zipMirror"):
            tip += f"\n\n[备用下载链接（主链打不开时点这个）]({stamped(bundle['zipMirror'])})"
        # E376：另附 3x PNG 原始画质高清包，需要无损原图时点这条（体积较大、下载稍慢）
        if bundle.get("hdZip"):
            tip += (f"\n\n[高清原图包（3x PNG 原始画质，约 9.9MB，下载稍慢）]"
                    f"({stamped(bundle['hdZip'])})")
            if bundle.get("hdZipMirror"):
                tip += f"\n\n[高清原图包备用链接]({stamped(bundle['hdZipMirror'])})"
        tip += "\n\n（轻量包是 JPG 预览版；要无损原始画质请点上方「高清原图包」，解压即 3x PNG 原图）"
        blocks.append(tip)
    long_u = stamped(bundle["long"])
    blocks.append(f"![建行近3个月新品万收全榜]({long_u})")
    if pages:
        blocks.append(f"{DIVIDER}\n\n**高清分页（3:4，共 {len(pages)} 张）**")
        for i, p in enumerate(pages, 1):
            pu = stamped(p["url"])
            blocks.append(f"![分页{i}]({pu})")
    if bundle.get("cover"):
        cu = stamped(bundle["cover"])
        blocks.append(f"{DIVIDER}\n\n**3:4 顶部封面（小红书首图用）**")
        blocks.append(f"![封面3:4]({cu})")
    # E377：不再把轻量预览 JPG 链接标成「查看原图」（微信打开会被二次压缩/加背景）
    blocks.append("📌 以上为轻量预览图（1242 宽 JPG）；点击页面顶部「高清原图包」"
                  "直接下载 3x PNG 原始画质 ZIP，解压即原图（不压缩、不加背景）。")
    return title, "\n\n".join(blocks) + rank_3m_caption(note)


def push_rank3m():
    """E370：万收全榜独立微信推送（长图+分页+封面），早间最先发，不再混在收益看板里。"""
    if has_sent_today("rank3m") and not force_enabled():
        print("当日万收全榜已推送：%s；本轮跳过" % status_text(), file=sys.stderr)
        return 0
    bundle = rank_3m_bundle_today()
    if not bundle:
        print("万收全榜缺失或未生成，跳过独立推送", file=sys.stderr)
        mark_skipped("rank3m", "万收全榜缺失或未生成")
        return 0
    title, desp = compose_3m_rank(bundle)
    if "--test" in sys.argv:
        title = "【测试】" + title
    if not send(title, desp):
        _queue_pending("万收全榜", title, desp)
        print("Server酱额度用尽：万收全榜已入队待补推", file=sys.stderr)
        return 0
    mark_sent("rank3m", "万收全榜（长图+分页+封面）已单独推送")
    return 0


def compose_xhs_push(image_url, note_body, heatmap_url=None, heatmap_note=None,
                     origin_zip=None, origin_zip_mirror=None,
                     short_heatmap_url=None, short_heatmap_note=None):
    """E158：把小红书图文塞进原「新品预告」推送位——标题「建行新品」，
    正文 = 竖版图（可点开放大）+ 分隔线 + 文案全文，不新增推送条数、不额外花额度。
    E165：正文经 md_hard_breaks 处理，避免 Server酱把多段挤成一段。
    E332：heatmap_url 非空时在末尾追加收益矩阵竖版图（可点开放大）。
    E338：同时附收益矩阵图的小红书标题 + 文案。
    E404：再附第二张「未满月新品日均万收矩阵」及其专属文案。
    E377：原图下载改走 ZIP 直下（无损原图，避免微信网页保存压缩/加背景）。"""
    lines = [f"![建行新品]({image_url})"]
    if origin_zip:
        lines += _origin_link_lines(origin_zip, origin_zip_mirror or "")
    else:
        lines.append(f"[点此查看原图（可放大）]({image_url})")
    desp = "\n\n".join(lines) + f"\n\n{DIVIDER}\n\n{md_hard_breaks(note_body)}"
    desp = append_heatmap(desp, heatmap_url, heatmap_note,
                          origin_zip=origin_zip, origin_zip_mirror=origin_zip_mirror,
                          short_heatmap_url=short_heatmap_url, short_heatmap_note=short_heatmap_note)
    return "建行新品", desp


def compose_sentinel_format(new_items, note_body, image_url, heatmap_url=None, heatmap_note=None,
                            origin_zip=None, origin_zip_mirror=None,
                            short_heatmap_url=None, short_heatmap_note=None):
    """E357：直接复用新品哨兵 daily/newprod_watch.py:build_desp，保证「无新品也推送」与哨兵逐字同格式。
    延迟导入避免与 newprod_watch.heatmap_caption 的懒加载形成循环依赖。
    E377：透传原图 ZIP 直下链接。E404：透传第二张未满月矩阵与其文案。"""
    sys.path.insert(0, str(ROOT / "daily"))
    import newprod_watch as NW
    if origin_zip:
        return NW.build_desp(new_items, note_body, image_url, heatmap_url, heatmap_note,
                             origin_zip=origin_zip, origin_zip_mirror=origin_zip_mirror,
                             short_heatmap_url=short_heatmap_url,
                             short_heatmap_note=short_heatmap_note)
    return NW.build_desp(new_items, note_body, image_url, heatmap_url, heatmap_note,
                         short_heatmap_url=short_heatmap_url, short_heatmap_note=short_heatmap_note)


def _today_new_products(today=None):
    """E325：9 点前门禁——返回 raiseStart == 北京时间今天的未成立新品（与 xhs_note E313 同口径）。"""
    path = ROOT / "assets" / "newproducts.js"
    if not path.exists():
        return []
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text[text.index("=") + 1:].strip().rstrip(";"))
    except (ValueError, OSError):
        return []
    today = today or datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    return [p for p in (data.get("items") or []) if (p.get("raiseStart") or "") == today]


def _window_new_products(today=None):
    """E358：早间无当日新品时，取窗口内新品（与 xhs_note 出图同一份），按哨兵格式推送。
    E401：恢复 E149 严格口径，不纳入募集已开始但未成立的旧窗口新品；窗口内 0 只即不出
    新品图（正常），收益矩阵图照常随本条推送一起发出。"""
    try:
        sys.path.insert(0, str(ROOT / "daily"))
        import xhs_note as XN
        return XN.load_products(today or datetime.now(BJ_TZ).strftime("%Y-%m-%d"))
    except Exception as exc:  # noqa: BLE001
        print("E358 窗口新品读取失败：%s" % repr(exc)[:160], file=sys.stderr)
        return []


def _mark_sentinel_seen(items):
    """E358：早间已按哨兵格式推送全部新品，并入哨兵基线，防当日哨兵轮重复推同批。"""
    try:
        sys.path.insert(0, str(ROOT / "daily"))
        import newprod_watch as NW
        return NW.mark_pushed(items)
    except Exception as exc:  # noqa: BLE001
        print("::warning::E358 哨兵基线并入失败（不阻断推送）：%s" % repr(exc)[:160], file=sys.stderr)
        return 0


def fallback_groups():
    """截图元数据缺失时，用页面底稿拼出新品预告分组（只保留未成立的产品）。"""
    path = ROOT / "assets" / "newproducts.js"
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    try:
        data = json.loads(text[text.index("=") + 1:].strip().rstrip(";"))
    except ValueError:
        return []
    today = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    groups = []
    for lane in data.get("lanes") or []:
        items = []
        for p in lane.get("products") or []:
            # E401：与 _window_new_products / xhs_note.load_products 同口径（E149 募集起始日 >= 今日）
            if (p.get("raiseStart") or "") < today:
                continue
            start = p.get("raiseStart") or ""
            items.append({
                "date": start[5:].replace("-", ".") if len(start) == 10 else start,
                "name": p.get("name") or "",
                "quota": f"{p['quotaWan']:g}万" if p.get("quotaWan") else "",
                "risk": p.get("risk") or "",
            })
        if items:
            groups.append({"channel": lane.get("channel") or "", "items": items})
    return groups


def cloud_bugcheck_report():
    """生成当日排查报告正文（E128）：首轮推送把它作为第三条一起发出。

    排查脚本自身失败也要留一条可送出的降级说明，不能让「当日已推送」标记因为
    非关键检查异常而永远写不下去；真正的检查明细仍写入 Actions 日志。
    """
    fallback = (
        "## 全站排查（当日汇总）%s：排查脚本异常\n\n"
        "- ⚠️ 本轮排查脚本执行失败，未能完成全部检查；详见 GitHub Actions 日志。\n"
        "- 收益与新品数据不受影响，已按当日汇总正常推送。\n"
    ) % today_str()
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import cloud_bugcheck
        cloud_bugcheck.run_checks()
        report, _verdict = cloud_bugcheck.build_report([])
        return report or fallback
    except Exception as exc:
        return fallback + "\n- 异常：%s\n" % repr(exc)[:180]


# E129：Server酱 40001 额度耗尽时把未送达报告写入待补推队列，
# 不再 mark_skipped（那会被 has_sent_today 误判为已处理而永久静默）。
def _queue_pending(kind, title, desp):
    """Server酱 40001 额度用尽时，把未送达的报告写入待补推队列。

    队列按 (日期, 类型) 存一条，次日额度重置后由 push_pending.py 补推。
    绝不 mark_skipped——skip 会被 has_sent_today 当成"已处理"而永久静默。
    """
    try:
        p = ROOT / "daily" / "push_pending.json"
        data = {}
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8") or "{}")
        if not isinstance(data, dict):
            data = {}
        items = data.get("items") or []
        items = [x for x in items if not (x.get("kind") == kind and x.get("date") == today_str())]
        items.append({
            "kind": kind,
            "date": today_str(),
            "title": title,
            "report": desp[:12000],
            "queued_at": datetime.now(BJ_TZ).isoformat(timespec="seconds"),
        })
        data["items"] = items
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print("已入队待补推：%s" % kind, file=sys.stderr)
    except Exception as e:
        print("写入待补推队列失败：%s" % repr(e), file=sys.stderr)


def send(title, desp):
    resp = requests.post(
        f"https://sctapi.ftqq.com/{KEY}.send",
        data={"title": title[:32], "desp": desp},
        timeout=30,
    )
    data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    print("Server酱返回：", resp.status_code, data)
    # Server酱免费版每天 5 条上限（code 40001）：第三方额度问题，不是站点 Bug。
    # 数据已成功抓取提交，不能因为额度用尽把整个 daily-fetch 变红（2026-11-26 22:43 即此情况）。
    # 判为警告并返回 False，调用方跳过后续推送，workflow 保持 success。
    if data.get("code") == 40001:
        print("::warning::Server酱 当日发送次数已达上限，本条未送达（第三方额度，数据不受影响）",
              file=sys.stderr)
        return False
    if resp.status_code != 200 or data.get("code") not in (0, None):
        raise SystemExit(f"推送失败：{resp.text[:200]}")
    return True


def main():
    # 微信推送只允许 GitHub Actions 触发，避免本地/Gitee 流水线重复推送
    if os.environ.get("GITHUB_ACTIONS") != "true" and os.environ.get("FORCE_PUSH") != "1":
        print("非 GitHub Actions 环境，跳过微信推送（本地测试可设 FORCE_PUSH=1）")
        return 0

    if not KEY:
        print("未配置 SERVERCHAN_SENDKEY，跳过推送")
        return 0

    if "--fail" in sys.argv:
        # 夜间失败告警静默（E109 夜间门禁仍保留在普通推送分支）；E128 起白天也不单独推。
        # E128：失败告警不再单独推微信，只在 Actions 日志留痕；真正的异常会在首轮
        # 三连推的排查报告里汇总，后续轮次静默补数据。
        msg = os.environ.get("FAIL_MSG", "任务失败，请查看运行日志")
        print("失败告警仅记录日志，不单独推送微信：%s" % msg, file=sys.stderr)
        return 0

    # 2026-11-26 用户要求：晚间轮次（北京 20:00 后，实际约 22:30）整轮不推微信，
    # 收益长图与新品预告都取消；只保留早间 07:00 轮。数据照常抓取提交。
    # 需要临时补推时设 NP_FORCE_PUSH=1。
    if is_night_run() and os.environ.get("NP_FORCE_PUSH", "").strip() != "1":
        print("夜间轮次：整轮不推送微信（收益长图+新品预告均跳过，早间轮次正常）", file=sys.stderr)
        return 0

    # E370：万收全榜独立推送（长图+3:4分页+封面），workflow 在生成后立即调用，
    # 是早间最早一条微信，排在收益看板/新品推送之前，也不占用收益看板那条正文。
    if "--rank3m" in sys.argv:
        return push_rank3m()

    # E128：北京自然日内首轮已完成收益推送后，后续轮次只静默补数据。
    # 排查报告可能由 09:00 云端任务先推，此时收益仍可补发，但报告不重复。
    if has_sent_today("income") and not force_enabled():
        print("当日已推送（收益）：%s；本轮静默补数据" % status_text(), file=sys.stderr)
        return 0
    if already_pushed_today() and not force_enabled():
        print("当日已推送完成：%s；本轮静默补数据" % status_text(), file=sys.stderr)
        return 0

    if not STATS.exists():
        print("缺少 stats.json，跳过推送", file=sys.stderr)
        return 1
    stats = json.loads(STATS.read_text(encoding="utf-8"))
    income = ""
    if META.exists():
        income = json.loads(META.read_text(encoding="utf-8")).get("todayIncome", "")

    # E330：长图失败必须如实留痕、如实标记，不得再标成「收益长图已推送」掩盖问题
    shot_failed = (os.environ.get("SHOT_FAILED") or "").strip() == "1"
    img_url = None
    img_link = None
    snap = ROOT / "snapshots" / f"{stats['asOf']}.jpg"
    if not snap.exists():
        snap = ROOT / "snapshots" / f"{stats['asOf']}.png"
    if snap.exists():
        img_url, img_link = upload(snap)
        if img_url:
            img_url = f"{img_url}?t={int(time.time())}"
        else:
            print("长图上传失败，回退文字推送", file=sys.stderr)
            _note_shot_error("看板长图上传失败（图床未就绪）：%s" % snap.name)
    else:
        print("缺少长图，回退文字推送：", snap, file=sys.stderr)
        _note_shot_error("看板长图文件缺失（shot.py 未生成或被清理）：%s" % snap.name)

    # E377：看板长图「原图」= shot.py 保留的原始导出 PNG，打成 ZIP 直下（不压缩画质）
    origin_zip = origin_zip_mirror = None
    shot_png = ROOT / "snapshots" / f"{stats['asOf']}.png"
    if shot_png.exists():
        origin_zip, origin_zip_mirror = upload_origin_zip(
            f"shot-{stats['asOf']}-hd.zip",
            [(shot_png, f"{stats['asOf']}_看板长图_原图.png")])
    title, desp = compose(stats, img_url, income, img_link,
                          origin_zip=origin_zip, origin_zip_mirror=origin_zip_mirror)
    if not img_url:
        desp += "\n\n（长图生成失败，已回退文字推送）"
        err = Path(__file__).resolve().parent / "shot_error.txt"
        if err.exists():
            desp += f"\n\n截图错误：{err.read_text(encoding='utf-8').strip()[:180]}"
    elif shot_failed:
        print("SHOT_FAILED=1 但长图已存在并上传，按实际结果认定成功", file=sys.stderr)
    # E370：万收全榜已改为早间单独的「--rank3m」推送（长图+分页+封面），收益看板不再混入。
    # 2026-12-01：抓取步骤失败已在 workflow 里重试三次后消化，不再阻断本条推送。
    # 如实标注异常步骤，避免用户把滞后净值误当成当日完整数据。
    alerts = []
    for var, label in (
        ("NAV_ATTACK_FAILED", "净值攻坚"),
        ("FETCH_DATA_FAILED", "基础净值抓取"),
        ("NAV_OFFICIAL_FAILED", "建信系净值刷新"),
        ("SYNC_NAV_FAILED", "净值底稿同步"),
    ):
        if os.environ.get(var) == "1":
            alerts.append(label)
    if alerts:
        desp += ("\n\n⚠️ 本轮部分抓取步骤异常：" + "、".join(alerts)
                 + "，以上为已获取的数据（净值可能滞后）。")
    if "--test" in sys.argv:
        title = "【测试】" + title
    if not send(title, desp):
        # 12-04 根因：Server酱免费版每天 5 条，09:00 排查报告常撞 code 40001。
        # 旧逻辑把 newprod/bugcheck 都 mark_skipped（=已处理），导致排查看起来
        # "已完成"却从未送达，用户连续多天收不到且不告警。
        # 修复：把未送出的每条写入待补推队列，由 bugcheck-retry 次日补推；
        # 不 mark_skipped，避免 has_sent_today 误判为已处理而永久静默。
        _queue_pending("收益长图", title, desp)
        print("Server酱额度用尽：收益长图已入队待补推（不当作已处理）", file=sys.stderr)
        return 0
    mark_sent("income", "收益长图已推送" if img_url else "长图缺失，已回退文字推送")

    # 夜间轮次只发收益长图，跳过新品预告那条（用户 2026-11-24 要求）
    if NIGHT_SKIP_NEWPROD and is_night_run():
        print("夜间轮次：跳过新品预告推送（早间轮次照常）", file=sys.stderr)
        # 2026-11-24：长图缺失时已回退文字推送且 Server酱 返回成功，不应再判整体失败
        return 0

    # E358（2026-12-25，用户定案，取代 E357 空态卡）：
    # 9 点前当日无新品也推送，但**不画「今日暂无首发新品」空态图**——
    # 直接把窗口内全部新品（与 xhs_note 出图同一份）按新品哨兵格式推送，
    # 同时在成功推送后并入哨兵基线防当日重复推；有当日新品时下方原微信推送逻辑完全不变。
    no_today_new_before9 = datetime.now(BJ_TZ).hour < 9 and not _today_new_products()
    if no_today_new_before9:
        window_items = _window_new_products()
        xhs = xhs_today()
        if xhs:
            image_url, body, hm_url = xhs
            hm_note = heatmap_note_today()
        else:
            image_url, body, hm_url, hm_note = None, "", heatmap_today(), heatmap_note_today()
        # E404：第二张「未满月新品日均万收矩阵」及其专属文案
        hm_short_url = heatmap_short_today()
        hm_short_note = heatmap_note_short_today()
        # E377：原图 ZIP 直下（含当日小红书 PNG + 两张收益矩阵 PNG）
        xhs_zip, xhs_zip_mirror = xhs_origin_zip_today() if (image_url or hm_url or hm_short_url) else ("", "")
        desp = compose_sentinel_format(window_items, body, image_url, hm_url, hm_note,
                                       origin_zip=xhs_zip or None,
                                       origin_zip_mirror=xhs_zip_mirror or None,
                                       short_heatmap_url=hm_short_url or None,
                                       short_heatmap_note=hm_short_note)
        if not image_url:
            # E401：无新品不出图属正常，此时若收益矩阵图已就绪则一起推送（图+文案+原图ZIP）；
            # 仅「有新品但没出图」才判为生成失败，杜绝误报。
            if window_items:
                desp += "\n\n（新品预告图片生成失败，本条仅文字）"
            elif hm_url or hm_short_url:
                desp += "\n\n（今日无新品，本条附收益矩阵图）"
            else:
                desp += "\n\n（窗口内无待预告新品，本条仅文字）"
        np_title = "【测试】建行新品" if "--test" in sys.argv else "建行新品"
        if send(np_title, desp):
            mark_sent("newprod", "无当日新品，按哨兵格式推送窗口内全部 %d 只新品" % len(window_items)
                      + ("（附收益矩阵图）" if (hm_url or hm_short_url) else ""))
            _mark_sentinel_seen(window_items)
        else:
            _queue_pending("新品预告", np_title, desp)
            print("Server酱额度用尽：无新品哨兵格式推送已入队待补推", file=sys.stderr)
    else:
        newprod_url = None
        newprod_link = None
        newprod = ROOT / "snapshots" / f"newprod-{stats['asOf']}.png"
        if newprod.exists():
            newprod_url, newprod_link = upload(newprod)
            if newprod_url:
                newprod_url = f"{newprod_url}?t={int(time.time())}"
            else:
                print("新品预告图上传失败，跳过该条推送", file=sys.stderr)
        else:
            print("缺少新品预告图：", newprod, file=sys.stderr)

        # E158：早间第二条推送位改推小红书图文（标题「建行新品」），仍是原来那一条，
        # 不新增推送、不额外花 Server酱 额度；当日图文缺失时回退原新品预告，避免空推送。
        xhs = xhs_today()
        np_items = []
        if not xhs:
            if META.exists():
                np_items = json.loads(META.read_text(encoding="utf-8")).get("newProducts") or []
            if not np_items:
                np_items = fallback_groups()
                if np_items:
                    print("截图元数据缺失，改用页面底稿生成新品预告", file=sys.stderr)
        if xhs or np_items:
            if xhs:
                # E377：原图 ZIP 直下（含当日小红书 PNG + 两张收益矩阵 PNG）
                xhs_zip, xhs_zip_mirror = xhs_origin_zip_today()
                np_title, np_desp = compose_xhs_push(
                    *xhs, heatmap_note=heatmap_note_today(),
                    short_heatmap_url=heatmap_short_today() or None,
                    short_heatmap_note=heatmap_note_short_today(),
                    origin_zip=xhs_zip or None, origin_zip_mirror=xhs_zip_mirror or None)
                print("早间新品推送改用小红书图文（E158）：", np_title, file=sys.stderr)
            else:
                # E377：仅在回退到新品预告图时上传其原图 ZIP（常规小红书路径不额外上传）
                newprod_zip, newprod_zip_mirror = None, None
                if newprod.exists() and newprod_url:
                    newprod_zip, newprod_zip_mirror = upload_origin_zip(
                        f"newprod-{stats['asOf']}-hd.zip",
                        [(newprod, f"newprod-{stats['asOf']}_新品预告_原图.png")])
                np_title, np_desp = compose_new_products(
                    np_items, newprod_url, newprod_link,
                    origin_zip=newprod_zip, origin_zip_mirror=newprod_zip_mirror)
                # E332：兜底文字版新品预告也附带当日收益矩阵竖版图（有则附、无则跳过）
                # E338：同时附带收益矩阵图的小红书标题 + 文案
                # E377：收益矩阵原图同样走 ZIP 直下
                # E404：再附未满月新品日均万收矩阵及其专属文案
                xhs_zip, xhs_zip_mirror = xhs_origin_zip_today()
                np_desp = append_heatmap(np_desp, heatmap_today(), heatmap_note_today(),
                                         origin_zip=xhs_zip or None,
                                         origin_zip_mirror=xhs_zip_mirror or None,
                                         short_heatmap_url=heatmap_short_today() or None,
                                         short_heatmap_note=heatmap_note_short_today())
                if not newprod_url:
                    np_desp += "\n\n（新品预告图片生成失败，本条仅文字）"
            if "--test" in sys.argv:
                np_title = "【测试】" + np_title
            if send(np_title, np_desp):
                mark_sent("newprod", "建行新品图文已推送" if xhs else "新品预告已推送")
            else:
                _queue_pending("新品预告", np_title, np_desp)
                print("Server酱额度用尽：新品预告已入队待补推", file=sys.stderr)
        else:
            print("无新品预告数据，跳过该条推送", file=sys.stderr)
            mark_skipped("newprod", "无新品预告数据")

    # E128：同一天只推一次，收益 + 新品之后把排查报告作为第三条一起发出。
    # E233：排查报告改走邮件；收益/新品仍走微信。若 09:00 云端已推过报告则跳过，避免重复。
    if has_sent_today("bugcheck"):
        print("当日排查报告已推送，本轮跳过该条：", status_text(), file=sys.stderr)
    else:
        rp_title = "全站排查 %s（当日汇总）" % today_str()
        rp_desp = cloud_bugcheck_report()
        if "--test" in sys.argv:
            rp_title = "【测试】" + rp_title
        if mailer.send(rp_title, rp_desp):
            mark_sent("bugcheck", "首轮三连推已包含排查报告（邮件）")
        else:
            _queue_pending("排查报告", rp_title, rp_desp)
            print("排查报告邮件未送达，已入队待补推（不当作已处理）", file=sys.stderr)

    # 2026-11-24：推送本身成功（send 未抛异常即成功）就返回 0；
    # 长图/新品图缺失已回退文字推送，不能让整条 CI 误报 failure
    # （2026-11-24 早晨两条 Server酱均 200 SUCCESS 却因缺图返回 1）。
    return 0


if __name__ == "__main__":
    sys.exit(main())
