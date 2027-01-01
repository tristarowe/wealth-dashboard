"""生成小红书待发布图文（E144，半自动：生成图+文案，人工在小红书 App 发布）。

2026-12-09 用户需求：新品预告抓取完成后，自动生成适合小红书的竖版 3:4 图 + 配套文案，
存入待发布目录，人工复制发布。不做账号自动化（小红书无官方发布 API，模拟登录有封号与
合规风险，2026-03 平台公告禁止全自动无人值守发布，2026-09 多渠道分发新规要求人工终审）。

设计要点：
- 输入：daily/newproducts.json（原始库 items，未成立新品）或 assets/newproducts.js 兜底；
  与 notify.py 的 fallback_groups 同源，只保留未成立（establish >= 今天）的产品。
- 图片：Playwright 渲染内嵌 HTML，视口 1080×1440（3:4），中文字体走系统栈；
  E341：截图 device_scale_factor=2，实际输出 2160×2880，放大查看清晰；
  产品多时自动分页，每页固定 3:4，生成 01/02… 多张；首图为封面（标题+日期+数量+提示）。
  2026-12-09 E145：内容页改「泳道模式」——按募集起始日分泳道，只列有新品的日子（剔除空日期）。
  2026-12-09 E146：去掉封面页；泳道页标题「建行新品」；产品名用简称（prodDispName 口径）；
  文案标题 9点前「MM.DD【今日9点】建行新品首发|N只预售」、9点后「MM.DD【未来一周】建行新品速览|N只预售」（E320，英文|，小红书20字内），正文按募集起始日分段、删去来源说明句。
  2026-12-22 E340（用户定案）：文案标题改「MM.DD【建行新品】今日9点首发｜N只预售」/「MM.DD【建行新品】未来一周最新速览｜N只预售」（全角｜，句式统一以【建行新品】开头）；E320 的旧模板作废。
  2026-12-09 E147：简称与网页新品卡片 npShortName() 完全一致（保留机构前缀、去「人民币」）；
  泳道改为日期横向成列、列内卡片竖排（对齐网页新品预告）；16 只新品压进一张图、去掉右上角品牌水印。
  2026-12-09 E148：今日募集日泳道高亮并标「今日」；下半段新增 9:00 抢购建议流程图（盘前准备/9:00 抢购两列），
  文案同步精简版流程（含仅当日可搜、9点前无效、余额只留购买金额、资金冻结确认、持仓页撤销）。
  2026-12-09 E150：攻略文案按截图逐词修正（搜索关键字 / 进入产品页购买 / 全部买入→连点确定→资金冻结），
  整体改莫兰迪浅色系；E151：与网页预告窗口（add_workdays(today,6)）同源过滤，去掉窗口外产品。
  2026-12-09 E152：提高配色对比度消除灰蒙蒙；泳道铺满上半屏、抢购攻略收拢贴底无留白。
  2026-12-09 E153：卡片曾改统一网格行高；E154 曾按线上模块保留 7 个工作日空列；
  E155 用户定案作废空列口径：删除无新品泳道、只画有产品的日期列，表头紧贴标题；文案标签含 #建行理财 #建行新品 #理财新品。
  2026-12-09 E156：用户三选一改选 C 清爽天蓝；卡片改等高（同一行卡片拉伸到统一高度）；「今日」徽章移到表头日期同行右侧（原在日期下一行）。
  2026-12-09 E157：删右上角「N只在售」胶囊徽章；图片标题与文案标题「N只在售」改「N只预售」。
  2026-12-09 E158：图片正中间（卡片区与攻略区之间空白）加长分割线水印「📕95088452077」；微信新品推送位改为推该图文（标题「建行新品」），不新增推送条数、不额外花额度。
- 文案：daily/xhs_note.md（标题 + 正文 + 话题标签 + 图片直链），手机复制即用。
- 图床：复用 img_host.upload_self 上传到 snapshots/xhs/（GitHub CDN/Pages），拿直链写进文案；
  上传失败不阻断，图仍落本地 snapshots/xhs/ 供人工取用。
- 幂等：同一 asOf 已有 xhs_note.md 且图齐全则跳过（除非 --force）。
- 触发：由 daily-fetch.yml 在「生成看板长图」后调用，仅早间轮次（夜间由 is_night 判定跳过），
  有新品才生成。
  2026-12-21 E300：撤销 E291 压单行缩字号（用户反馈「为什么要牺牲字体大小不换行」），删除 FIT_ORPHAN_SCRIPT
  注入，产品名统一 var(--d-nm) 自然换行（含单字换行），E290 名称区两行高与对齐保持。
  2026-12-21 E314（用户反馈）：取消 E247/E290/E300 遗留的名称区固定两行高（单行产品卡片更紧凑），
  .card 改 justify-content:space-between 让 meta 沉底 → 5 列等多列同行募集/成立日期对齐同一水平线。
  2026-12-21 E315（用户确认）：字号档位只上调 1/2 列——1列 2.4→2.6（47px）、2列 2.0→2.3（41px）；
  3 列起仍按 E173 原 2.0 基准计算（LANE_SCALE_BASE3），3-5 列档位不变。
  2026-12-21 E316（用户建议）：单泳道拆分阈值 5→4（>4 即拆）；拆组改为「产品数最多的发行机构
  单独一组、其余零散机构合并一组」（5 只 2+3，避免 E274 信银优先造成的 1+4 失衡）；同机构则按数量对半分。
  2026-12-22 E332（用户要求）：每次生成新品图文时同步生成「机构×持有期·近一月典型收益矩阵」
  竖版图（daily/xhs_heatmap.py），路径/直链写入 xhs_note_meta.json 的 heatmapImage/heatmapImageUrl；
  notify.py 与 newprod_watch.py 的新品推送都会把它附在同一条推送末尾，不新增推送条数。
  2026-12-31 E404（用户定案）：拆两张收益矩阵——满月产品近一个月收益矩阵（meta heatmapImage/heatmapNote）
  + 未满月新品日均万收矩阵（meta heatmapShortImage/heatmapShortNote），两张图各自文案、同条推送。
  2026-12-28 E387（用户定案）：新品图文与推送清单排序统一为「发行机构 → 持有期升序 → 期号升序」，
  与网页新品预告（E309，补齐末级期号）逐项一致；机构拼音序表 ISSUER_ORDER 与 JS 同源。
  E275 的 sort_key_hold_then_issue() 保留供万收全榜（xhs_3m_rank.py）使用，不回退。
  2026-12-31 E401（用户定案，取代 E400）：「今天 9 点前无首发新品、未来也无新品」时不生成
  新品预告图属正常（E149 口径不变，绝不纳入募集已开始但未成立的旧窗口新品）；但 E332 收益矩阵图
  仍须照常生成并写进当日 meta，供 notify.py 随早间「建行新品」推送一起发出（图 + 文案 + 原图 ZIP）。

用法：
  python daily/xhs_note.py [--force] [--no-upload]
"""
import argparse
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DAILY = Path(__file__).resolve().parent
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))
if str(DAILY) not in sys.path:
    sys.path.insert(0, str(DAILY))
import exclusive_tag as ET     # noqa: E402  E386 展示层专享后缀简写唯一源
import xhs_blank_wm as BWM     # noqa: E402  E411 空白区域水印

NP_JSON = DAILY / "newproducts.json"
NP_JS = ROOT / "assets" / "newproducts.js"
OUT_DIR = ROOT / "snapshots" / "xhs"
NOTE = DAILY / "xhs_note.md"
META = DAILY / "xhs_note_meta.json"
BJ_TZ = timezone(timedelta(hours=8))

# E145 泳道模式：内容页按募集起始日分泳道，泳道内产品用官网全称（较长），
# 因此每页容量按「泳道条数 + 产品条数」双重约束，避免全称换行挤压重叠。
LANES_PER_PAGE = 4      # 每页最多泳道数（每条泳道含日期标题 + 卡片）
ITEMS_PER_PAGE = 8      # 每页最多产品卡片数（全称单行 + meta，1080×1440 下 8 条仍留白充足）
# 小红书笔记正文上限 1000 字，正文列表最多列 20 条，其余引导看图
BODY_ITEM_LIMIT = 20
WD = ['一', '二', '三', '四', '五', '六', '日']


def is_night_run():
    force = os.environ.get("NP_FORCE_NEWPROD", "").strip()
    if force == "1":
        return False
    if force == "0":
        return True
    hour = datetime.now(BJ_TZ).hour
    return hour >= 20 or hour < 6


def today_str():
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d")


def _parse_payload_text(text, is_js=False):
    """把新品数据文件文本解析成 payload；JS 底稿为 `var X = {...};` 形式。"""
    try:
        if is_js:
            return json.loads(text[text.index("=") + 1:].strip().rstrip(";"))
        return json.loads(text)
    except (ValueError, IndexError):
        return None


def _head_payload(path, is_js=False):
    """读 git HEAD 中该文件的内容（本地补跑时工作区可能被回退成旧快照）。
    非 git 仓库 / HEAD 无该文件 / git 不可用一律返回 None，绝不阻断出图。"""
    import subprocess
    try:
        rel = path.relative_to(ROOT).as_posix()
        r = subprocess.run(["git", "-C", str(ROOT), "show", f"HEAD:{rel}"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return _parse_payload_text(r.stdout, is_js)
    except Exception:
        pass
    return None


def load_freshest_payload():
    """E273（2026-12-17，用户反馈「没按最新新品数据出图」）：数据取
    「本地工作区 vs git HEAD」中 fetchedAt 更新者，防本地文件被回退成旧快照。
    根因：12-17 本地补跑时 daily/newproducts.json 被回退成 03:42 旧版（9 只缺信银 3 只），
    云端 HEAD 已是 10:34（12 只），直接读本地就出了缺新品的旧图。
    两种场景都正确：① CI 抓取后本地新于 HEAD → 取本地（早间主轮不受影响）；
    ② 本地工作区被回退、HEAD 更新 → 取 HEAD（防止旧图）。仅内存选新，不改磁盘文件。"""
    for path, is_js in ((NP_JSON, False), (NP_JS, True)):
        local = None
        if path.exists():
            local = _parse_payload_text(path.read_text(encoding="utf-8"), is_js)
        head = _head_payload(path, is_js)
        ts_l = (local or {}).get("fetchedAt") or ""
        ts_h = (head or {}).get("fetchedAt") or ""
        chosen = head if ts_h > ts_l else local
        if chosen and chosen.get("items"):
            return chosen
    return None


# E275（2026-12-17，用户规则）：产品排序=持有期升序、同持有期按期号升序。
# 持有期口径对齐 make_data_pdf 产品库「持有期」：N天 / 中文数字天 / N个月(×30) / 日开(判0)。
_CN_NUM = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _cn_to_int(s):
    """中文数字串→整数（支持到「十/十一/十四/二十/三十/六个月」这种量级）。"""
    s = (s or "").strip()
    if s.isdigit():
        return int(s)
    if "十" in s:
        a, _, b = s.partition("十")
        tens = _CN_NUM.get(a, 1) if a else 1
        ones = _CN_NUM.get(b, 0) if b else 0
        return tens * 10 + ones
    if len(s) == 1 and s in _CN_NUM:
        return _CN_NUM[s]
    return None


def hold_period_days(p):
    """持有期换算成天数用于排序：日开=0；N天=N；N个月=N×30；解析不出=None（排末尾）。"""
    # E276（2026-12-17 用户反馈）：贝淳27/28期 name 无持有期字样，但 noticeTitle 写「每日开放」，
    # 属日开（持有期最短=0），此前只看 name→判 None 排末尾是错的。改为 name + noticeTitle 合并判断。
    name = str(p.get("name") or p.get("short") or "")
    notice = str(p.get("noticeTitle") or "")
    text = name + " " + notice
    # 先取明确天数（对齐 make_data_pdf「优先取 N 天」口径）：
    # 「日开45号（90天持有期）」这类日开是系列名、真实持有期 90 天，不能被误判成 0。
    m = re.search(r"(\d+|[零一二两三四五六七八九十]+)\s*天", text)
    if m:
        v = _cn_to_int(m.group(1))
        if v is not None:
            return v
    # N 个月 / 中文数字个月（六个月=180）
    m = re.search(r"(\d+|[零一二两三四五六七八九十]+)\s*个?月", text)
    if m:
        v = _cn_to_int(m.group(1))
        if v is not None:
            return v * 30
    # 无明确天数再判日开类（含 noticeTitle 的「每日开放」）→ 0（最短）
    if re.search(r"日开|日日开|每日开放|天天[利盈购]|天添|现金管理类?", text):
        return 0
    return None


def issue_number(p):
    """期号/号数：取名称末尾「N号」「N期」的数字；无则极大值（排后）。"""
    name = str(p.get("name") or p.get("short") or "")
    hits = re.findall(r"(\d+)\s*[号期]", name)
    return int(hits[-1]) if hits else 10 ** 9


def sort_key_hold_then_issue(p):
    """E275：持有期升序（None 排末尾），同持有期按期号升序，末级名称保证稳定。
    E387：仅保留供万收全榜（xhs_3m_rank.py）使用；新品图文/推送改走下方机构优先键。"""
    d = hold_period_days(p)
    return (d is None, d if d is not None else 0, issue_number(p), p.get("name") or "")


# E387：发行机构拼音序唯一源（与 assets/dashboard.js:NP_ISSUER_ORDER 逐项一致，
# 顺序取 Chromium localeCompare('zh')，覆盖规则引擎白名单全部 16 家理财公司）。
ISSUER_ORDER = (
    "贝莱德建信理财有限责任公司",
    "工银理财有限责任公司",
    "光大理财有限责任公司",
    "广银理财有限责任公司",
    "华夏理财有限责任公司",
    "建信理财有限责任公司",
    "交银理财有限责任公司",
    "民生理财有限责任公司",
    "农银理财有限责任公司",
    "平安理财有限责任公司",
    "浦银理财有限责任公司",
    "信银理财有限责任公司",
    "兴银理财有限责任公司",
    "招银理财有限责任公司",
    "中银理财有限责任公司",
    "中邮理财有限责任公司",
)
_ISSUER_RANK = {s: i for i, s in enumerate(ISSUER_ORDER)}


def issuer_rank(p):
    """E387：机构拼音序排名；空/'待核实' 与白名单外机构排末尾。"""
    s = str((p or {}).get("issuer") or "").strip()
    if not s or s == "待核实":
        return len(ISSUER_ORDER) + 1
    return _ISSUER_RANK.get(s, len(ISSUER_ORDER))


def sort_key_issuer_hold_issue(p):
    """E387：发行机构升序 → 持有期升序（None 排末尾）→ 期号升序 → 名称保证稳定。"""
    d = hold_period_days(p)
    return (issuer_rank(p), str((p or {}).get("issuer") or "").strip(),
            d is None, d if d is not None else 0,
            issue_number(p), p.get("name") or "")


def load_products(today):
    """返回 [{name, issuer, short, raiseStart, establish, risk, quotaWan, riskRaw, mode}]，只保留未成立新品。
    today 为基准日（YYYY-MM-DD）：正常取当天；--asof 供本地验证/补跑用指定日期。
    E149：只保留募集起始日 >= T 日的产品；E401 重申——「募集已开始但未成立」的旧窗口新品
    不是今日 9 点前首发/未来新品，不得纳入预告（E400 的 include_started 口径作废）。"""
    payload = load_freshest_payload()  # E273：本地/HEAD 取 fetchedAt 新者，防旧快照出旧图
    items = (payload or {}).get("items") or []
    # E151：与网页新品预告窗口同源，窗口外产品（如 12-09 混入的 12-21 募集三只）不进图文。
    # 底稿 window.end 由 fetch_newproducts.add_workdays(today, 6) 生成。
    window_end = ((payload or {}).get("window") or {}).get("end") or ""
    out = []
    for p in items:
        # E149：只保留募集起始日 >= T 日的产品，剔除 T-1 及更早
        if (p.get("raiseStart") or "") < today:
            continue
        anchor = p.get("raiseStart") or (p.get("establish") or "")
        if window_end and anchor > window_end:
            continue
        out.append({
            "name": p.get("name") or "",
            "short": p.get("short") or p.get("name") or "",
            "regCode": p.get("regCode") or "",  # E358：与哨兵基线按登记编码精确对齐
            # E348：专享后缀唯一源必须透传到出图/文案层，不能只靠 short 括号正则兜底
            "exclusiveTag": p.get("exclusiveTag") or "",
            "noticeTitle": p.get("noticeTitle") or "",  # E276：持有期解析需读公告标题（如「每日开放」=日开）
            "issuer": p.get("issuer") or "",
            "raiseStart": p.get("raiseStart") or "",
            "raiseEnd": p.get("raiseEnd") or "",
            "establish": p.get("establish") or "",
            "risk": p.get("risk") or "",
            "riskRaw": p.get("riskRaw") or "",
            "mode": p.get("mode") or "",
            "quotaWan": p.get("quotaWan"),
        })
    # E275（2026-12-17）：持有期升序、同持有期按期号升序；
    # E387（2026-12-28，用户定案）：新品图文/推送升级为「发行机构 → 持有期 → 期号」，与网页 E309 一致。
    out.sort(key=lambda x: sort_key_issuer_hold_issue(x))
    return out


def org_short(issuer):
    """发行机构简称：去掉有限公司等后缀与「理财」。"""
    s = (issuer or "").replace("有限责任公司", "").replace("股份有限公司", "").replace("有限公司", "").replace("公司", "")
    s = s.replace("理财", "")
    return s.strip() or (issuer or "")[:6]


def prod_name(p):
    """与前端 prodDispName()（E141/E142/E143）同一口径的展示名。

    数据层 short 常带「（稳利）/最短持有期/持有期」等冗余；小红书图文与看板必须一致，
    否则同一产品两处显示不同名。规则逐条对齐 assets/dashboard.js，改动需同步两处。
    """
    # E347：专享标签作为简称后缀，先于去括号清洗取出，清洗/持有期回填完成后再追回末尾；
    # E386：展示层统一用 ET.short_tag() 缩写（代工优享→代工、房贷专享→房贷），
    # 权威 exclusiveTag/short 不动；与 assets/dashboard.js:prodDispName() 逐字一致。
    _excl = str(p.get("exclusiveTag") or "").strip()
    if not _excl:
        _em = re.search(r"[（(][^）)]*(?:专享|优享|专属|尊享|专项|私享)[^）)]*[）)]",
                        str(p.get("short") or ""))
        if _em:
            _excl = _em.group(0).strip("（）()")
    _excl = ET.short_tag(_excl)
    s = str(p.get("short") or p.get("name") or "—")
    s = re.sub(r"[（(][^）)]*[）)]", "", s)
    # E147：网页 prodDispName 的系列前缀正则无 g 标志，只替换首次；这里 count=1 对齐
    s = re.sub(r"[\u4e00-\u9fa5]{2,6}[·•\-－—]", "", s, count=1)
    s = re.sub(r"最短持有期|最低持有期|最短持有|最低持有|持有期|固定收益类|固收类|增强型|增强类|理财产品|理财计划", "", s)
    s = re.sub(r"固收稳利|固收稳益|增利稳健|固收增利|固收增强|固收精选|固收添益|固收|稳健", "", s)  # E277：补「固收稳益」；E403：补「稳健」（安盈象固收稳健188/225号 稳健=风格词非系列名）
    s = re.sub(r"产品(?=第\d+期|$)", "", s)
    s = re.sub(r"按日开放式|按日开放", "日开", s)
    s = re.sub(r"现金管理类产品|现金管理类", "现金管理", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    # E147：对齐网页 orgShort || org || issuer 的兜底顺序
    org = org_short(p.get("orgShort") or p.get("org") or p.get("issuer"))
    if org and not s.startswith(org):
        s = org + s
    # E288（2026-12-18 用户规则，与 assets/dashboard.js prodDispName 同步）；E289 重申：
    # 简称结构不变 = 发行机构 + 品类 + 持有期（或期号）+ 期号（或持有期）。
    # ① 持有期与期号先后按全称原顺序：末尾括号持有期→期号+持有期（日开56号（14天持有期）→ 日开56号14天），
    #    主体内持有期在期号前→持有期+期号（月月鑫最短持有30天178号 → 月月鑫30天178号）；
    # ② 全称数字写法原样保留（阿拉伯/中文/大写数字不互转，七天不写7天、十四天不写14天）；
    # ③ 简称已有持有期时也按全称原文与顺序校正；简称无持有期时补一次；其余品类清洗规则不变。
    term_re = re.compile(r"[0-9零一二三四五六七八九十百千万壹贰叁肆伍陆柒捌玖拾佰仟]+\s*天")
    # E301（2026-12-21 用户反馈）：持有期可能只写在公告标题（如贝嘉双债添利 noticeTitle="…（最低持有120天）…"、
    # name 无持有期）。E276 已让排序 hold_period_days 读 name+noticeTitle，但简称这里只读 name 导致
    # 持有期漏补。改为与排序同口径：name + noticeTitle 合并提取，网页 prodDispName 同步改。
    full = str(p.get("name") or "") + " " + str(p.get("noticeTitle") or "")
    m = re.search(r"(?:最短持有|最低持有)?\s*([0-9零一二三四五六七八九十百千万壹贰叁肆伍陆柒捌玖拾佰仟]+\s*天)\s*(?:持有期|最低持有|持有)?", full)
    term_text = re.sub(r"\s+", "", m.group(1)) if m else ""
    if term_text:
        full_issue = re.search(r"第?\d+\s*(?:号|期)", full)
        term_after_issue = (not full_issue) or (full.find(m.group(1)) > full_issue.start())
        base_term = term_re.search(s)
        if base_term:
            issue = re.match(r"^(.*?)(第?\d+\s*(?:号|期))([A-Za-z]?)$", s)
            base_term_after_issue = bool(issue and base_term.start() >= len(issue.group(1)) + len(issue.group(2)))
            order_wrong = bool(full_issue and issue and base_term_after_issue != term_after_issue)
            if re.sub(r"\s+", "", base_term.group(0)) != term_text or order_wrong:
                if not order_wrong:
                    s = term_re.sub(term_text, s, count=1)
                else:
                    s = term_re.sub("", s, count=1)
                    issue = re.match(r"^(.*?)(第?\d+\s*(?:号|期))([A-Za-z]?)$", s)
                    if issue and not term_after_issue:
                        s = issue.group(1) + term_text + issue.group(2) + issue.group(3)
                    elif issue:
                        s = issue.group(1) + issue.group(2) + term_text + issue.group(3)
                    else:
                        s += term_text
        else:
            issue = re.match(r"^(.*?)(第?\d+\s*(?:号|期))([A-Za-z]?)$", s)
            if issue and not term_after_issue:
                s = issue.group(1) + term_text + issue.group(2) + issue.group(3)
            elif issue:
                s = issue.group(1) + issue.group(2) + term_text + issue.group(3)
            else:
                s += term_text
    # E361（全站展示名去「人民币」币种字眼）：与 assets/dashboard.js:prodDispName() 逐字同步；
    # 此时括号修饰已剥、专享后缀尚未追回，不会误伤「数字人民币专享」标签。
    s = s.replace("人民币", "")
    if _excl:
        _suf = "（%s）" % _excl
        if _suf not in s:
            s += _suf
    return s or "—"


def short_label(p):
    """E147：与网页新品卡片 npShortName() 完全一致 = prodDispName() 去「人民币」。
    E361：prod_name 已统一去币种，兜底用负向后顾保护「数字人民币专享」后缀。
    网页保留机构前缀（如「中邮鸿运14天9号」「交银稳享灵动慧利日开127号90天」）。"""
    return re.sub(r"(?<!数字)人民币", "", prod_name(p)).strip() or "—"


def quota_text(p):
    q = p.get("quotaWan")
    if q:
        try:
            return f"{q:g}万"
        except (TypeError, ValueError):
            return ""
    return ""


def md_day(s):
    if len(s) == 10:
        return s[5:].replace("-", ".")
    return s or "—"


def late_establish(start, establish):
    """E176：成立日相对募集起始日（T，即泳道日期）超过 2 个自然日 → 卡片里标红提醒。
    日期缺失或格式异常一律不标红（宁可不提示，不可误报）。"""
    try:
        return (datetime.strptime(establish, "%Y-%m-%d")
                - datetime.strptime(start, "%Y-%m-%d")).days > 2
    except (TypeError, ValueError):
        return False


def lane_day_label(day):
    """泳道日期标题（E154 对齐线上新品预告模块：募集起始日）：12.07 周日。解析失败只回退原文。"""
    try:
        d = datetime.strptime(day, "%Y-%m-%d")
        return f"{d.month:02d}.{d.day:02d} 周{WD[d.weekday()]}"
    except (ValueError, TypeError):
        return day or "日期待定"


def group_lanes(products):
    """E154 泳道按「募集起始日」分组，与线上新品预告模块时间轴一致，剔除无新品的日期。
    返回 [(day, [product,...]), ...]，按日期升序，产品保持入参顺序。"""
    groups = {}
    for p in products:
        day = p.get("raiseStart") or p.get("establish") or "日期待定"
        groups.setdefault(day, []).append(p)
    return sorted(groups.items(), key=lambda kv: (kv[0] == "日期待定", kv[0]))


LANE_SPLIT_THRESHOLD = 4  # E274：单泳道拆 2 组；E316（2026-12-21）：阈值 5→4（>4 即拆），表头/日期泳道不变


def issuer_short(issuer):
    """E274：机构简称——「信银理财有限责任公司」→「信银理财」，仅用于宽泳道拆分排序。"""
    s = (issuer or "").strip()
    for suffix in ("有限责任公司", "股份有限公司", "有限公司"):
        s = s.replace(suffix, "")
    return s or "其他机构"


def split_wide_lanes(lane_rows):
    """E274（2026-12-17）+ E316（2026-12-21，用户建议「发行机构多的为一组、其他零散为一组」）：
    日期泳道保持不变、表头仍是日期；仅当某日期泳道产品数 >LANE_SPLIT_THRESHOLD（>4）时拆成 2 组：
    产品数最多的发行机构单独一组，其余零散机构合并为另一组（5 只时如 2+3，比 1+4 平衡）；
    并列时信银优先、其次贝莱德；若全部同一发行机构，则按数量对半分。
    返回 [(同一日期, [产品...]), ...]；≤4 只的泳道原样返回。"""
    out = []
    for day, items in lane_rows:
        if len(items) <= LANE_SPLIT_THRESHOLD:
            out.append((day, items))
            continue
        by_issuer = {}
        for p in items:
            k = issuer_short(p.get("issuer"))
            by_issuer.setdefault(k, []).append(p)
        if len(by_issuer) == 1:
            half = (len(items) + 1) // 2
            parts = [items[:half], items[half:]]
        else:
            groups = sorted(
                by_issuer.items(),
                key=lambda kv: (-len(kv[1]), 0 if "信银" in kv[0] else 1 if "贝莱德" in kv[0] else 2, kv[0]),
            )
            main_group = groups[0][1]
            rest = [p for _, g in groups[1:] for p in g]
            parts = [main_group, rest]
        for part in parts:
            out.append((day, part))  # 表头沿用同一日期，不动
    return out


def full_window_lanes(products, base_date):
    """E154：按底稿 window（含今天 7 个工作日）生成完整泳道，空日期保留「无新品」占位，
    与线上新品预告模块逐列对齐。"""
    payload = {}
    if NP_JSON.exists():
        try:
            payload = json.loads(NP_JSON.read_text(encoding="utf-8"))
        except ValueError:
            payload = {}
    win = payload.get("window") or {}
    start_s, end_s = win.get("start") or base_date, win.get("end") or base_date
    try:
        cur = datetime.strptime(start_s, "%Y-%m-%d")
        end = datetime.strptime(end_s, "%Y-%m-%d")
    except (ValueError, TypeError):
        cur = end = datetime.strptime(base_date, "%Y-%m-%d")
    buckets = dict(group_lanes(products))
    days = []
    while cur <= end and len(days) < 7:
        if cur.weekday() < 5:  # 窗口内跳过周末（与前端 isMarketClosed 同源）
            key = cur.strftime("%Y-%m-%d")
            days.append((key, buckets.get(key, [])))
        cur += timedelta(days=1)
    return days or [(base_date, buckets.get(base_date, []))]


def build_pages(products):
    """E145 按泳道分页：返回 [[(day_label, [product,...]), ...], ...]，每页受泳道数与产品数双约束。
    单条泳道产品超过 ITEMS_PER_PAGE 时拆到下一页（泳道标题重复），保证全称换行不挤压。"""
    lanes = group_lanes(products)
    if not lanes:
        return []
    pages = []
    cur, cur_items = [], 0
    for day, items in lanes:
        # 单泳道超容量：先切出 ITEMS_PER_PAGE 一块，剩余作为新泳道续页
        chunks = [items[i:i + ITEMS_PER_PAGE] for i in range(0, len(items), ITEMS_PER_PAGE)]
        for ci, chunk in enumerate(chunks):
            label = lane_day_label(day) + ("（续）" if ci else "")
            if cur and (len(cur) >= LANES_PER_PAGE or cur_items + len(chunk) > ITEMS_PER_PAGE):
                pages.append(cur)
                cur, cur_items = [], 0
            cur.append((label, chunk))
            cur_items += len(chunk)
    if cur:
        pages.append(cur)
    return pages


CSS = """
:root{
  /* E156 C版清爽天蓝配色（用户三选一定案） */
  --ink:#2B4051;--ink-strong:#173B57;--ink-soft:#46657C;--muted:#7A93A5;
  --accent:#2B7AC7;--accent-deep:#1F5F9E;
  /* E175：B 柔和卡片配色——浅灰底 / 白容器 / 胶囊浅蓝表头 / 细边框白卡 */
  /* E179：表头 Q 版明亮天蓝——普通 #D2E9F7 细边 #AFD8EE、今日 #8CCBF0 描边 #2B9BD0（用户四档 P/Q/R/S 选 Q） */
  --pagebar:#2B7AC7;--head-bg:#D2E9F7;--head-bd:#AFD8EE;
  --today-bg:#8CCBF0;--today-ink:#123A5A;--today-bd:#2B9BD0;
  --tag-bg:#1E7FB0;--tag-ink:#FFFFFF;
  --card-bg:#FFFFFF;--card-bd:#E6EDF4;
  --rk-bg:#E6F1FB;--rk-ink:#1F5F9E;
  --guide-bg:#FFFFFF;--guide-bd:#E6EDF4;
  --notice-bg:#FFF6DC;--notice-bd:#F0D98C;--notice-ink:#7A6320;
  --col-bg:#F2F7FC;--h4:#1F5F9E;--bar:#2B7AC7;
  --step-n:#2B7AC7;--buy-h4:#B5613F;--buy-bar:#C9754F;--buy-n:#B5613F;
  --badge:#2B7AC7;--badge-ink:#FFFFFF;--title-em:#2B7AC7;
}
*{box-sizing:border-box;margin:0;padding:0}
html,body{width:1080px;height:1440px;overflow:hidden}
body{position:relative;font-family:"PingFang SC","Microsoft YaHei","Noto Sans CJK SC","Noto Sans CJK JP",sans-serif;
  color:var(--ink);padding:26px 22px 20px;display:flex;flex-direction:column;-webkit-font-smoothing:antialiased;
  background:#F4F7FA}
/* E158：水印落在泳道卡片区与抢购攻略之间的空白区正中——flex 空槽吸收剩余空间，
   产品数不同导致空白高度变化时仍自动居中；字体半透明 */
.wm-slot{flex:1;min-height:52px;display:flex;align-items:center;justify-content:center;pointer-events:none}
.xhs-wm{width:100%;display:flex;align-items:center;gap:20px;z-index:2}
/* E178：分割线存在感降低（2px/.28 → 1px/.12）；水印数字字重 800→600、字号 30→24、胶囊收紧 */
.xhs-wm::before,.xhs-wm::after{content:"";flex:1;height:1px;border-radius:1px;
  background:linear-gradient(90deg,rgba(43,122,199,0),rgba(43,122,199,.12))}
.xhs-wm::after{background:linear-gradient(90deg,rgba(43,122,199,.12),rgba(43,122,199,0))}
.xhs-wm span{flex:none;font-size:24px;font-weight:600;letter-spacing:1px;
  color:rgba(31,95,158,.42);background:rgba(255,255,255,.42);
  border:2px solid rgba(43,122,199,.18);border-radius:18px;
  padding:6px 16px;white-space:nowrap}
/* E158：右上角落款 */
.xhs-sign{position:absolute;top:30px;right:26px;font-size:23px;font-weight:700;
  color:rgba(122,147,165,.62);letter-spacing:1px;z-index:2;pointer-events:none}
/* E167：标题下方分割线；表头随之下移一点（E175 柔和化为渐变细线） */
/* E175：柔和卡片——标题去竖条、渐变淡入淡出的细分割线 */
.pagehead{flex:none;display:flex;align-items:flex-end;padding-left:2px;border-left:none;
  padding-bottom:8px;margin-bottom:8px}
.title-rule{flex:none;height:2px;margin:0 0 14px;border-radius:2px;
  background:linear-gradient(90deg,rgba(43,122,199,0),rgba(43,122,199,.22) 12%,rgba(43,122,199,.22) 88%,rgba(43,122,199,0))}
/* E174：标题 54→46px（用户嫌过于突出；表头日期 40px，46px 层级清楚又不抢卡片） */
.pagehead h2{font-size:46px;font-weight:900;color:var(--ink-strong);letter-spacing:1px;line-height:1.1}
.pagehead h2 em{font-style:normal;color:var(--title-em)}
.pagehead .sub{font-size:19px;color:var(--ink-soft);margin-top:8px;font-weight:600}
.pagehead .badge{flex:none;background:var(--badge);color:var(--badge-ink);font-size:21px;font-weight:800;
  border-radius:30px;padding:12px 22px;letter-spacing:1px;box-shadow:0 4px 12px rgba(0,0,0,.06)}
/* E175：柔和卡片——产品区收进一个白色大容器，胶囊形表头 */
/* E178：按用户选定 F 版——白底只填充产品卡片，外层容器透明无边框（表头胶囊保留） */
.lanes{flex:none;display:grid;grid-template-columns:repeat(var(--cols),minmax(0,1fr));
  grid-template-rows:auto repeat(var(--rows),minmax(0,1fr));gap:12px 14px;align-content:start;align-items:stretch;
  background:transparent;border-radius:0;padding:16px 14px;border:none}
.lane-hd{min-width:0;background:var(--head-bg);border:1px solid var(--head-bd);border-radius:24px;
  padding:10px 8px;text-align:center;font-size:var(--d-day);font-weight:900;color:var(--ink-strong);
  display:flex;flex-direction:column;align-items:center;justify-content:center;gap:3px}
/* E156：日期与「今日」徽章同一行，徽章紧跟在「周三」右侧；只数单独第二行 */
.lane-hd .hd-top{display:flex;flex-wrap:wrap;align-items:center;justify-content:center;gap:4px 7px;line-height:1.2}
.lane-hd .cnt{font-size:var(--d-cnt);font-weight:700;color:var(--ink-soft);line-height:1.2}
.lane-hd.today{background:var(--today-bg);color:var(--today-ink);border-color:var(--today-bd);box-shadow:none}
.lane-hd.today .cnt{color:var(--today-ink)}
.today-tag{display:inline-block;background:var(--tag-bg);color:var(--tag-ink);font-size:var(--d-tag);font-weight:900;
  border-radius:5px;padding:1px 8px;letter-spacing:1px;line-height:1.2}
/* E175：柔和卡片——细边框白卡 + 左侧细色条，阴影极轻 */
/* E314（2026-12-21，用户反馈）：取消名称区固定两行高 → 单行产品名的卡片更紧凑、无多余空白；
   卡片名称顶对齐、meta 沉底（space-between）→ 多列同行卡片高低不一时，募集/成立日期仍对齐同一水平线。 */
.card{min-width:0;height:100%;background:var(--card-bg);border:1px solid var(--card-bd);border-radius:12px;
  padding:13px 12px;border-left:5px solid var(--c);display:flex;flex-direction:column;justify-content:space-between;gap:8px;
  box-shadow:0 2px 6px rgba(20,50,80,.04)}
/* E314：名称区不再固定两行高；meta 两行 flex，label 定宽 → 日期横纵对齐。 */
.card .top{display:flex;align-items:flex-start;gap:6px}
/* E170：A 清爽卡片——字号按列宽等比放大（--d-* 由渲染时按 2列×2.0 等档位注入） */
.card .nm{flex:1;min-width:0;font-size:var(--d-nm);font-weight:800;
  color:var(--ink-strong);line-height:1.36;overflow-wrap:break-word;word-break:normal}
/* E217：募集/成立各占一行，label 定宽 → 所有卡片日期横向、纵向都对齐 */
.card .meta{font-size:var(--d-meta);color:var(--ink-soft);line-height:1.35;
  display:flex;flex-direction:column;gap:1px}
.card .meta .kv{display:flex;align-items:center;gap:4px;min-width:0}
.card .meta .k{flex:none;width:2em;color:var(--muted);white-space:nowrap}
.card .meta .v{color:var(--ink-strong);font-weight:800;white-space:nowrap}
/* E218：R 角标固定在「成立」行最右侧（margin-left:auto 推到行尾），与成立日期同排、不换行 */
.card .meta .rk{margin-left:auto;flex:none;font-family:ui-monospace,Menlo,monospace;font-size:var(--d-rk);
  font-weight:800;color:var(--rk-ink);background:var(--rk-bg);border-radius:5px;padding:1px 7px;white-space:nowrap}
/* E176：成立日超过募集起始日 T+2（自然日）标红提醒 */
.card .meta .v.late{color:#C62828;font-weight:900}
/* E175：柔和卡片——攻略白底细边、圆角小容器 */
/* E179：抢购攻略 G1 适度拉高——容器内边距 14/13、gap 8，步骤行距 1.38、行间距 7（G2 折行弃用） */
/* E180：声明贴底（取消 .warn 底部 52px 留白）+ 攻略再拉高一档 W1（行距 1.44、行间距 9，左右内边距不变防折行） */
.guide{flex:none;margin-top:0;background:var(--guide-bg);border:1px solid var(--guide-bd);border-radius:16px;
  padding:16px 14px 15px;display:flex;flex-direction:column;gap:9px;box-shadow:none}
.guide h3{font-size:38px;font-weight:900;color:var(--ink-strong);letter-spacing:1px}
.guide .notice{background:var(--notice-bg);border:2px solid var(--notice-bd);border-radius:11px;
  padding:9px 12px;font-size:23px;color:var(--notice-ink);line-height:1.4;font-weight:600}
.guide .cols{display:flex;gap:9px}
/* E178：按用户要求，攻略两列去掉蓝底填充改细边框（标题/序号保留原配色） */
.guide .col{flex:1;min-width:0;background:transparent;border:1px solid #DCE6EE;border-radius:10px;padding:12px 12px}
.guide .col.buy{flex:1.2}
.guide .col h4{font-size:29px;font-weight:900;color:var(--h4);margin-bottom:8px;
  display:flex;align-items:center;gap:9px}
.guide .col h4:before{content:"";width:8px;height:26px;background:var(--bar);border-radius:3px}
.guide .step{display:flex;align-items:flex-start;gap:6px;font-size:25px;color:var(--ink);line-height:1.44;margin-bottom:9px}
.guide .step .n{flex:none;width:32px;height:32px;border-radius:50%;background:var(--step-n);color:#fff;
  font-size:18px;font-weight:900;display:flex;align-items:center;justify-content:center}
.guide .step b{color:var(--ink-strong)}
.guide .col.buy h4{color:var(--buy-h4)}
.guide .col.buy h4:before{background:var(--buy-bar)}
.guide .col.buy .step .n{background:var(--buy-n)}
.guide .col.buy .step{margin-bottom:9px}
/* E180：声明文字贴到图片最底边（原底部留白 52px → 0，仅剩 body 自身 20px 内边距） */
.warn{flex:none;text-align:center;font-size:21px;color:var(--muted);margin:5px 0 0;font-weight:600}
/* E243：单列卡片≥5 时启用紧凑版式（.lanes.compact）——压缩卡片内边距/攻略行距，
   让 6 行卡片 + 抢购攻略在 1080×1440 内完整显示，不再裁掉攻略底部。字号仍走 --d-* 保持可读。 */
.lanes.compact{padding:10px 12px;gap:8px 12px}
.lanes.compact .card{padding:8px 10px;gap:5px}
/* E314：紧凑版同样不再预留名称区两行高；meta 沉底保证跨列日期对齐。 */
.compact~.wm-slot{min-height:34px}
.guide.compact{padding:10px 12px;gap:6px}
.guide.compact h3{font-size:31px}
.guide.compact .notice{font-size:19px;padding:6px 10px;line-height:1.3}
.guide.compact .col{padding:8px 10px}
.guide.compact .col h4{font-size:23px;margin-bottom:5px}
.guide.compact .step{font-size:20px;line-height:1.3;margin-bottom:5px}
.guide.compact .step .n{width:26px;height:26px;font-size:15px}
.warn.compact{font-size:19px;margin-top:3px}
/* E170：版式「A 清爽卡片」泳道网格——时间轴 .tl/.row 结构已废弃删除；
   卡片/表头字号统一走 --d-* 变量，按列宽等比放大：单列×2.4、双列×2.0、三列×1.42、四列×1.10。 */
"""


def render_html_cover(date_cn, count, org_count, day_range):
    cards = (
        f'<div class="kicker">银行理财 · 新品速览</div>'
        f'<h1>本周<em>新品</em><br>预告清单</h1>'
        f'<div class="date">{html.escape(date_cn)} · {html.escape(day_range)}</div>'
        f'<div class="stats">'
        f'<div class="stat"><div class="n">{count}</div><div class="l">只在售新品</div></div>'
        f'<div class="stat"><div class="n">{org_count}</div><div class="l">发行机构</div></div>'
        f'<div class="stat"><div class="n">3:4</div><div class="l">竖版·手机友好</div></div>'
        f'</div>'
        f'<div class="tip">数据来自各银行官网公告与销售文件要素表，仅作信息汇总；'
        f'理财非存款，投资须谨慎，请以产品说明书为准。</div>'
        f'<div class="foot">翻页查看全部新品 →</div>'
    )
    return f"<!doctype html><html><head><meta charset=utf-8><style>{CSS}</style></head><body class='cover'><div class='brand'>WEALTH DASHBOARD</div>{cards}</body></html>"


# E173：A 清爽卡片——字号档位定案（用户逐档确认）：2 列固定 ×2.0（产品名 36px），
# 3 列起在列宽等比基础上 ×1.25 → 3列1.81(33px) / 4列1.44(26px) / 5列1.20(22px)；1 列 ×2.4(43px)。
LANE_SCALE_REF_N = 2      # 基准列数
LANE_SCALE_REF = 2.3      # E315：2 列基准档位（产品名 41px；原 E173 为 2.0/36px）
LANE_SCALE_POW = 0.8      # 按列宽等比衰减（列越少字越大，但不像 1/n 那样线性暴增）
LANE_SCALE_MAX = 2.6      # E315：单列上限（产品名 47px；原 E173 为 2.4/43px），超出交给 measure_bottom 实测降档
LANE_SCALE_WIDE = 1.25    # E173：3 列起放大系数（2→3 列原落差 10px 太陡，用户定 3/4/5 列用 ×1.25）
LANE_SCALE_BASE3 = 2.0    # E315：3 列起仍按 E173 原 2.0 基准计算（只上调 1/2 列，3-5 列档位不变）
FONT_BASE = {"day": 20, "cnt": 14, "nm": 18, "rk": 12, "meta": 13, "tag": 12}


def scale_for_lanes(n_lanes):
    """按泳道列数取字号档位（E173 定案，E315 上调 1/2 列）：
    1列×2.6(47px) / 2列×2.3(41px) / 3列×1.81(33px) / 4列×1.44(26px) / 5列×1.20(22px)。
    2 列取 LANE_SCALE_REF；3 列起仍按 E173 原 2.0 基准（LANE_SCALE_BASE3）×LANE_SCALE_WIDE，下限 0.5。"""
    n = max(n_lanes, 1)
    if n == 1:
        return LANE_SCALE_MAX
    if n == 2:
        return LANE_SCALE_REF
    base = LANE_SCALE_BASE3 * (LANE_SCALE_REF_N / n) ** LANE_SCALE_POW
    return round(max(0.5, LANE_SCALE_WIDE * base), 2)


# E300（2026-12-21 用户反馈，撤销 E291）：产品名称统一字号自然换行，不再为消除「单字换行」
# 逐级缩小字号——E291 的孤字缩字号脚本导致同图内部分卡片字号偏小、大小不一，用户明确要求
# 「不要牺牲字体大小不换行」。所有 .card .nm 一律使用 var(--d-nm)，允许自然换行（含孤字换行）；
# 名称区两行高（E290 顶对齐 + 单行产品下方留一行空白）曾保持不变；E314（2026-12-21）按用户反馈取消两行高，
# 单行产品卡片更紧凑，改为 meta 沉底（space-between）保证多列同行日期对齐。


def render_html_page(lane_rows, date_cn, total_count, today="", scale_override=None, force_compact=None, compact_guide=None):
    """E170 A 清爽卡片页：lane_rows = [(募集起始日, [产品...]), ...]，只保留有产品的日期列。
    表头行 + 卡片行按列对齐（grid-column/grid-row 显式定位），同行卡片等高；
    产品名独占整行宽度、R 角标落在「募集·成立」行右端，字号按列数等比放大
    （1列×2.6 / 2列×2.3 / 3列×1.81 …），调用方可传 scale_override 实测降档。
    E257：force_compact 允许调用方强制紧凑版式——溢出时优先压缩间距而非降字号，保住 E173 字号定案。
    E258：compact_guide 独立控制攻略区是否紧凑（None=跟随 force_compact）。压卡片不等于压攻略，
          攻略默认保持 E180 W1 舒展档（步骤25px/行距1.44/间距9），只在极端多卡片场景才压缩。"""
    colors = ["#2B7AC7", "#6AA9DA", "#1F5F9E", "#8FC2E8", "#4A90C9", "#A9D2EE"]
    n_lanes = max(len(lane_rows), 1)
    scale = scale_override if scale_override is not None else scale_for_lanes(n_lanes)
    scale = round(scale, 2)
    vars_css = (
        ":root{--d-day:%dpx;--d-cnt:%dpx;--d-nm:%dpx;--d-rk:%dpx;--d-meta:%dpx;--d-tag:%dpx}"
        % tuple(round(FONT_BASE[k] * scale) for k in ("day", "cnt", "nm", "rk", "meta", "tag"))
    )
    heads, cards = [], []
    ci = 0
    max_rows = 1
    # E274（2026-12-17，用户「表头不用分列成 2 组，共用一个即可」）：
    # 相邻同日期泳道（宽泳道拆出的多列）只画一个表头，grid-column 横跨这些列，
    # 计数显示该日合计只数；卡片仍各归各列。未拆分的普通泳道行为完全不变。
    head_info = {}
    _i = 0
    while _i < len(lane_rows):
        _d = lane_rows[_i][0]
        _j = _i + 1
        while _j < len(lane_rows) and lane_rows[_j][0] == _d:
            _j += 1
        head_info[_i] = (_j - _i, sum(len(lane_rows[_k][1]) for _k in range(_i, _j)))
        _i = _j
    for li, (day, items) in enumerate(lane_rows):
        if li in head_info:
            span, shown_count = head_info[li]
            is_today = bool(today) and day == today
            tag = '<span class="today-tag">今日</span>' if is_today else ""
            col_css = f"grid-column:{li + 1}" + (f" / span {span}" if span > 1 else "")
            heads.append(
                f'<div class="lane-hd{" today" if is_today else ""}" '
                f'style="{col_css};grid-row:1">'
                f'<div class="hd-top">{html.escape(lane_day_label(day))}{tag}</div>'
                f'<div class="cnt">{shown_count} 只</div></div>'
            )
        for ri, p in enumerate(items):
            c = colors[ci % len(colors)]
            ci += 1
            st = p.get("raiseStart") or ""
            en = p.get("raiseEnd") or ""
            span = md_day(st) + (f"→{md_day(en)}" if en and en != st else "")
            est = md_day(p["establish"]) if p.get("establish") else "—"
            late_cls = " late" if late_establish(st, p.get("establish") or "") else ""
            rk = html.escape(p.get("risk") or "")
            # E218：R 角标移到「成立」行最右侧；募集/成立各占一行，label 定宽对齐。
            cards.append(
                f'<div class="card" style="grid-column:{li + 1};grid-row:{ri + 2};--c:{c}">'
                '<div class="top"><span class="nm">' + html.escape(short_label(p)) + '</span></div>'
                + '<div class="meta">'
                + f'<span class="kv"><span class="k">募集</span><span class="v">{html.escape(span)}</span></span>'
                + f'<span class="kv"><span class="k">成立</span><span class="v{late_cls}">{html.escape(est)}</span>'
                + (f'<span class="rk">{rk}</span>' if rk else "")
                + '</span>'
                + '</div>'
                + '</div>'
            )
        max_rows = max(max_rows, len(items))
    # E243：单列卡片多（≥5 行）时卡片区走紧凑版式，防 1440px 画布把抢购攻略裁掉
    # E257：调用方也可强制紧凑——定案字号装不下时先压缩间距，不再降字号破坏 E173 定案
    # E258：卡片紧凑与攻略紧凑解耦——压卡片不等于压攻略。攻略默认保持 E180 W1 舒展档，
    #       只有 compact_guide=True 显式要求（极端多卡片空间不够）时才压缩攻略。
    tight = max_rows >= 5 if force_compact is None else force_compact
    guide_tight = tight if compact_guide is None else compact_guide
    lane_cls = 'lanes compact' if tight else 'lanes'
    guide_cls = 'guide compact' if guide_tight else 'guide'
    warn_cls = 'warn compact' if guide_tight else 'warn'
    # E358（2026-12-25，用户定案）：取消 E357 的「无新品状态播报」空态卡——
    # 早间无当日新品时改推窗口内全部新品，与新品哨兵同内容同格式，绝不画空态图。
    # E411（用户定案）：泳道网格空白格按空白区大小加淡淡水印「@美美FIRE了」
    blank_html = ""
    if lane_rows and max_rows > 0:
        occ = [[ri < len(items) for (_day, items) in lane_rows] for ri in range(max_rows)]
        parts = []
        for r0, r1, c0, c1 in BWM.blank_rects(occ):
            gs = "grid-column:%d / span %d;grid-row:%d / span %d" % (
                c0 + 1, c1 - c0 + 1, r0 + 2, r1 - r0 + 1)
            parts.append(BWM.html_div(gs))
        blank_html = "".join(parts)
    lanes = (
        f'<div class="{lane_cls}" style="--cols:{n_lanes};--rows:{max_rows}">'
        + "".join(heads) + "".join(cards) + blank_html + '</div>'
    ) if lane_rows else ""
    guide = (
        f'<div class="{guide_cls}"><h3>抢购攻略</h3>'
        '<div class="notice">⚠️ 仅当日新品可搜 · 9点前买入无效 · 余额只留购买金额（其它可暂存龙钱宝）</div>'
        '<div class="cols">'
        '<div class="col"><h4>抢前准备</h4>'
        '<div class="step"><span class="n">1</span><div>建行APP理财产品→<b>搜索关键字</b></div></div>'
        '<div class="step"><span class="n">2</span><div>收益率按<b>降序</b>排列</div></div>'
        '<div class="step"><span class="n">3</span><div>选中产品 → <b>加入关注</b></div></div>'
        '<div class="step"><span class="n">4</span><div>临近9点，打开<b>悬浮时钟</b></div></div>'
        '</div>'
        '<div class="col buy"><h4>9:00 抢购</h4>'
        '<div class="step"><span class="n">5</span><div>打开「我的关注」，9:00 <b>进入产品页购买</b></div></div>'
        '<div class="step"><span class="n">6</span><div><b>全部买入</b>→连点确定→【<b>资金冻结</b>】即成功</div></div>'
        '<div class="step"><span class="n">7</span><div>想取消交易：回<b>持仓页</b>撤销</div></div>'
        '</div></div></div>'
    )
    body = (
        f'<div class="pagehead"><div><h2>建行新品 · <em>{total_count}</em> 只预售</h2></div></div>'
        + '<div class="title-rule"></div>'
        + lanes
        + '<div class="wm-slot">' + BWM.html_div("", "bwm-slot")
        + '<div class="xhs-wm"><span>📕meimeifire</span></div></div>'
        + guide
        + f'<div class="{warn_cls}">理财非存款 · 投资须谨慎 · 以产品说明书为准</div>'
        + '<div class="xhs-sign">From 美美FIRE了</div>'
    )
    # E411：空白区域水印样式（.bwm 容器查询自适应字号）+ wm-slot 定位
    bw_css = (BWM.BLANK_WM_CSS
              + ".wm-slot{position:relative;container-type:size}\n"
              + ".xhs-wm{position:relative;z-index:2}\n"
              + ".bwm-slot{position:absolute;inset:0;z-index:1}\n")
    return (f"<!doctype html><html><head><meta charset=utf-8>"
            f"<style>{CSS}{vars_css}{bw_css}</style></head><body>{body}</body></html>")


def measure_bottom(doc):
    """E170：渲染一页并返回内容最低点的 y 坐标（用于判断卡片区是否撑出 1080×1440 画布）。"""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        channel = os.environ.get("PW_CHANNEL", "").strip()
        browser = p.chromium.launch(channel=channel) if channel else p.chromium.launch()
        page = browser.new_page(viewport={"width": 1080, "height": 1440}, device_scale_factor=1)
        page.set_content(doc, wait_until="load")
        page.wait_for_timeout(120)
        y = page.evaluate(
            "() => Math.max(...[...document.body.children].map(e => e.getBoundingClientRect().bottom))"
        )
        browser.close()
    return float(y)


def shoot(pages_html, out_dir, date_compact):
    """Playwright 逐页渲染并截图为 PNG，返回生成的文件列表。
    E341（2026-12-22，用户反馈「小红书图片放大看模糊」）：device_scale_factor 1→2，
    CSS 布局仍是 1080×1440，实际输出 2160×2880（2x 原生），放大查看文字锐利；
    measure_bottom 仍用 DSF=1（只测 DOM 布局，与画质无关，省一半渲染开销）。"""
    from playwright.sync_api import sync_playwright

    out_dir.mkdir(parents=True, exist_ok=True)
    made = []
    with sync_playwright() as p:
        channel = os.environ.get("PW_CHANNEL", "").strip()
        browser = p.chromium.launch(channel=channel) if channel else p.chromium.launch()
        page = browser.new_page(viewport={"width": 1080, "height": 1440}, device_scale_factor=2)
        for i, doc in enumerate(pages_html):
            page.set_content(doc, wait_until="load")
            page.wait_for_timeout(250)
            name = f"xhs-{date_compact}-{i+1:02d}.png"
            path = out_dir / name
            page.screenshot(path=str(path), full_page=False)
            made.append(path)
            print("saved", path, path.stat().st_size, "bytes", flush=True)
        browser.close()
    return made


def xhs_title(base_date, count, before9=False):
    """E313（2026-12-21，用户规则）：9 点前只推当日新品，9 点后推未来一周。
    E319 曾改全角竖线模板；E320（2026-12-21，用户确认）按小红书 20 字上限压缩并改英文 |。
    E340（2026-12-22，用户定案）：统一「MM.DD【建行新品】…」句式，分隔符回全角｜：
      9 点前：12.22【建行新品】今日9点首发｜5只预售
      9 点后：12.22【建行新品】未来一周最新速览｜11只预售
      口径：中文 1 字、英文/数字 0.5 字。"""
    date_cn = datetime.strptime(base_date, "%Y-%m-%d").strftime("%m.%d")
    if before9:
        return f"{date_cn}【建行新品】今日9点首发｜{count}只预售"
    return f"{date_cn}【建行新品】未来一周最新速览｜{count}只预售"


def only_today_products(products, base_date):
    """E313：9 点前只保留当日募集起始的新品，未来日期新品剔除（图片和文案同步）。"""
    return [p for p in products if (p.get("raiseStart") or "") == base_date]


def lanes_to_note_segments(lane_rows, limit):
    """E326（2026-12-22）：把图的泳道转成文案分段，使文案顺序与图片逐项对齐。

    图里单日>4只会经 split_wide_lanes 拆成 2 组（E274/E316），同日期在 lane_rows 里出现两次。
    文案必须与图共用这份 lane_rows：同日期合并成一个【日期】标题（与图共用表头一致），
    产品严格按 lane_rows 展开顺序（先第一组、后第二组）输出，总数截到 limit。
    这样「文案列出顺序」= 「图上从左到右、逐列读到的顺序」，不再各算各的。"""
    segs = []
    taken = 0
    for day, items in lane_rows:
        if taken >= limit:
            break
        part = list(items[: limit - taken])
        if not part:
            continue
        if segs and segs[-1][0] == day:
            segs[-1][1].extend(part)
        else:
            segs.append((day, part))
        taken += len(part)
    return segs


def compose_note(products, image_urls, base_date, before9=False, lane_rows=None):
    # E206：标题日期由「12月14日」改「12.14」点号格式（与图片泳道 lane_day_label 一致）
    # E313/E319/E320/E340：标题模板 9点前「【建行新品】今日9点首发｜N只预售」，9点后「【建行新品】未来一周最新速览｜N只预售」（E340 用户定案，全角｜）
    title = xhs_title(base_date, len(products), before9=before9)
    lines = [
        f"# {title}",
        "",
    ]
    # E154/E326：正文按募集起始日分段（非空段，与图片泳道一致），段内用简称。
    # E326：main 传入与图片同源、已拆组的 lane_rows；未传时回退 group_lanes(products)，
    #       兼容 compose_note([], [], ...) 等外部/测试调用。
    source_rows = lane_rows if lane_rows is not None else group_lanes(products)
    shown_segs = lanes_to_note_segments(source_rows, BODY_ITEM_LIMIT)
    seg_count = 0
    for day, day_items in shown_segs:
        if seg_count:
            lines.append("")
        lines.append(f"【{lane_day_label(day)}】")
        seg_count += 1
        for p in day_items:
            # E147：简称已带机构前缀（与网页一致），不再额外加【机构】标签
            bits = [short_label(p)]
            if p.get("risk"):
                bits.append(p["risk"])
            q = quota_text(p)
            if q:
                bits.append(f"额度{q}")
            lines.append(" · ".join(bits))
    if len(products) > BODY_ITEM_LIMIT:
        lines.append(f"…… 另有 {len(products) - BODY_ITEM_LIMIT} 只见图片")
    # E358：取消 E357 空态文案；窗口内无新品时 main() 直接跳过出图，不产出空态图/文案。
    lines += [
        "",
        "【抢购攻略】",
        "‼️ 仅当日新品可搜 · 9点前买入无效 · 余额只留购买金额（其它可暂存龙钱宝）",
        "【抢前准备】",
        "① 建行APP理财产品→搜索关键字",
        "② 收益率降序排列",
        "③ 选中产品→加入关注",
        "④ 临近9点打开悬浮时钟",
        "",
        "【9:00 抢购】",
        "⑤ 打开「我的关注」，9:00 进入产品页购买",
        "⑥ 全部买入→连点确定→【资金冻结】即成功",
        "⑦ 撤销：回持仓页操作",
        "",
        "💡 理财非存款，投资须谨慎；以产品说明书为准，不构成投资建议。",
        "",
        "#建行理财 #建行新品 #理财新品 #银行理财 #新品预告 #稳健理财 #低风险理财 #存钱打卡 #理财日记",
        "",
    ]
    if image_urls:
        lines.append("竖版配图（保存后随笔记发布）：")
        for i, u in enumerate(image_urls, 1):
            lines.append(f"{i}. {u}")
    return title, "\n".join(lines)


def already_done(date_compact, expected):
    if not NOTE.exists() or not META.exists():
        return False
    try:
        meta = json.loads(META.read_text(encoding="utf-8"))
    except ValueError:
        return False
    if meta.get("asOf") != date_compact:
        return False
    return all((OUT_DIR / n).exists() for n in expected)


def generate_heatmap(base_date, upload=True, out_dir=OUT_DIR):
    """E332/E401/E404：生成当日两张收益矩阵（满月产品近一个月 / 未满月新品日均万收）与各自小红书文案。
    返回 dict（heatmapImage/heatmapImageUrl/heatmapNote 为满月矩阵，heatmapShort* 为未满月矩阵）；
    无论有无新品都调用——E401 无新品日也必须随早间推送一起发出。"""
    sys.path.insert(0, str(DAILY))
    import xhs_heatmap

    def _rel(p):
        return str(Path(p).relative_to(ROOT)).replace("\\", "/") if p else ""

    hm = xhs_heatmap.generate(asof=base_date, upload=upload, out_dir=out_dir)
    out = {
        "heatmapImage": _rel(hm.get("portrait")),
        "heatmapImageUrl": hm.get("portraitUrl") or "",
        "heatmapNote": hm.get("note") or {},
        "heatmapShortImage": _rel(hm.get("shortPortrait")),
        "heatmapShortImageUrl": hm.get("shortPortraitUrl") or "",
        "heatmapShortNote": hm.get("shortNote") or {},
    }
    print("E404 满月收益矩阵图：", out["heatmapImage"], out["heatmapImageUrl"], flush=True)
    print("E404 未满月日均万收矩阵图：", out["heatmapShortImage"],
          out["heatmapShortImageUrl"], flush=True)
    return out


def heatmap_only_done(date_compact, heatmap_name):
    """E401/E404：无新品日幂等——当日 meta 已标记 noNewProducts、满月矩阵图存在且未满月矩阵图亦齐全。"""
    if not already_done(date_compact, [heatmap_name]):
        return False
    try:
        meta = json.loads(META.read_text(encoding="utf-8"))
    except ValueError:
        return False
    if not (meta.get("noNewProducts") and meta.get("heatmapImage")):
        return False
    short_rel = str(meta.get("heatmapShortImage") or "")
    if short_rel and not (OUT_DIR / Path(short_rel).name).exists():
        return False
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="忽略当日幂等，强制重新生成")
    ap.add_argument("--no-upload", action="store_true", help="只落本地，不上传图床")
    ap.add_argument("--asof", default="", help="基准日期 YYYY-MM-DD（本地验证/补跑用；默认北京时间当天）")
    ap.add_argument("--keep-today", action="store_true", help="补跑/验证用：强制保留今日泳道（早间 9 点前默认保留）")
    # E253（2026-12-16，用户要求）：非早间时段的新品哨兵推送，小红书图第一条泳道须剔除
    # 当日泳道（当日新品早间 08:05 主轮已推过，午间/下午增量轮不再重复展示）。
    # 早间主轮（daily-fetch.yml 调 xhs_note.py 无此参数）行为不变，仍保留今日泳道。
    ap.add_argument("--drop-today", action="store_true",
                    help="E253：强制剔除当日泳道（非早间哨兵轮次用），只推未来日期新品")
    args = ap.parse_args()

    if is_night_run():
        print("夜间轮次：跳过小红书图文生成（早间轮次执行）", file=sys.stderr)
        return 0

    base_date = args.asof or today_str()
    products = load_products(base_date)

    # E272（2026-12-17，用户规则）：微信 9 点后推送的建行新品图一律剔除当日泳道、不含今日新品。
    # 故默认阈值由 E171 的「18:00 前保留」收紧为「9:00 前保留」——早间主轮（daily-fetch.yml
    # 约 08:05 跑、hour<9）仍保留今日新品（当天 9:00 抢购主角），9 点起的任何生成默认都剔除今日。
    # 历史 E171：曾只在 18:00 后剔除，导致 9 点后的哨兵/补跑仍带今日新品，用户明确要求改为 9 点。
    now_bj = datetime.now(BJ_TZ)
    # E253：--drop-today 强制剔除当日泳道（非早间哨兵轮次）；与 --keep-today 冲突时以剔除为准。
    keep_today = args.keep_today or (base_date == today_str() and now_bj.hour < 9)
    if args.drop_today:
        keep_today = False
    future = [p for p in products if (p.get("raiseStart") or "") > base_date]
    # E313（2026-12-21，用户规则）：9 点前只推当日新品，其他未来日期新品剔除（图片+文案同步）；
    # 9 点后（哨兵/补跑）仍按 E253/E272 只推未来日期新品，标题用【建行新品】未来一周最新速览。
    before9 = (not args.drop_today) and base_date == today_str() and now_bj.hour < 9
    if before9:
        today_items = only_today_products(products, base_date)
        if today_items:
            # 有当日新品：E313 原逻辑一字不动，标题「今日9点首发」，仅推当日
            print("E313 9点前只推当日新品：保留 %d 只当日，剔除 %d 只未来日期"
                  % (len(today_items), len(products) - len(today_items)), file=sys.stderr)
            products = today_items
        else:
            # E358（2026-12-25，用户定案取代 E357 空态卡）：
            # 当日无新品时不再画空态状态卡，而是把窗口内新品按哨兵格式出图推送；
            # 标题切「未来一周最新速览」，与哨兵图文逐项一致。
            # E401（用户定案取代 E400）：严格走 E149 口径，不纳入募集已开始但未成立的旧窗口新品；
            # 窗口内 0 只即不出新品图（正常），但仍须生成收益矩阵图供推送。
            before9 = False
            products = load_products(base_date)
            print("E358 当日无新品：不出空态卡，改推窗口内全部 %d 只新品（同新品哨兵格式）"
                  % len(products), file=sys.stderr)
    elif keep_today:
        print("保留今日泳道（当天 9:00 前 / --keep-today）", file=sys.stderr)
    elif future:
        if args.drop_today:
            print("E253 剔除当日泳道：非早间哨兵轮次，当日新品早间已推不再重复", file=sys.stderr)
        products = future
    else:
        print("剔除今日后无未来新品，保留全量出图", file=sys.stderr)
    date_compact = base_date.replace("-", "")
    if not products:
        # E358：窗口内确实一只新品都没有时不画空态图（E401：新品预告图不生成属正常）；
        # E401：但收益矩阵图与当日 meta 必须照常落盘，否则 notify.py 读不到矩阵图导致漏推。
        hm_name = f"xhs-heatmap-{date_compact}-01.png"
        if not args.force and heatmap_only_done(date_compact, hm_name):
            print("E401 无新品：仅收益矩阵图已生成，跳过（--force 强制）", file=sys.stderr)
            return 0
        heatmap_image, heatmap_url, heatmap_note = "", "", {}
        heatmap_short_image, heatmap_short_url, heatmap_short_note = "", "", {}
        try:
            hm = generate_heatmap(base_date, upload=not args.no_upload, out_dir=OUT_DIR)
            heatmap_image, heatmap_url, heatmap_note = (
                hm["heatmapImage"], hm["heatmapImageUrl"], hm["heatmapNote"])
            heatmap_short_image, heatmap_short_url, heatmap_short_note = (
                hm["heatmapShortImage"], hm["heatmapShortImageUrl"], hm["heatmapShortNote"])
        except Exception as exc:  # noqa: BLE001
            print("E332 收益矩阵图生成失败（不阻断无新品推送）：%s" % str(exc)[:160], file=sys.stderr)
        try:
            META.write_text(json.dumps({
                "asOf": date_compact,
                "generatedAt": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
                "title": "",
                "count": 0,
                "orgCount": 0,
                "pages": 0,
                "images": [],
                "imageUrls": [],
                "heatmapImage": heatmap_image,
                "heatmapImageUrl": heatmap_url,
                "heatmapNote": heatmap_note,
                # E404：未满月新品日均万收矩阵（第二张，各自文案）
                "heatmapShortImage": heatmap_short_image,
                "heatmapShortImageUrl": heatmap_short_url,
                "heatmapShortNote": heatmap_short_note,
                "noNewProducts": True,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:  # noqa: BLE001
            print("E401 无新品 meta 写入失败：%s" % str(exc)[:160], file=sys.stderr)
        print("E358 窗口内无新品：跳过小红书图文生成（不画空态卡）；E401 仅生成收益矩阵图供推送",
              file=sys.stderr)
        return 0

    # E154：图片泳道逐列对齐线上新品预告模块（含空日期列）；文案仍只分段非空的募集日
    lane_rows = group_lanes(products)  # E155：删除无新品泳道，只画有产品的日期列
    lane_rows = split_wide_lanes(lane_rows)  # E274：单泳道>5只按机构拆2组，表头/日期不变
    total_pages = 1

    def expected_names():
        # E332/E404：两张收益矩阵竖版图也纳入幂等检查，缺失时下次自动补生成
        return [f"xhs-{date_compact}-01.png", f"xhs-heatmap-{date_compact}-01.png",
                f"xhs-heatmap-short-{date_compact}-01.png"]

    if not args.force and already_done(date_compact, expected_names()):
        print(f"当日 {date_compact} 小红书图文已生成，跳过（--force 强制）", file=sys.stderr)
        return 0

    _dt = datetime.strptime(base_date, "%Y-%m-%d")
    date_cn = f"{_dt.month:02d}月{_dt.day:02d}日 周{WD[_dt.weekday()]}"

    # E173/E257：字号严格按列数定案（2列×2.0=36px / 3列33 / 4列26 / 5列22）。
    # E257：定案字号是用户逐档确认的长期口径，绝不为防溢出而降档（那会让 2列36px 掉到 28px，
    #       用户看到「字体和之前不一致」）。防溢出改为两步：
    #       ① 定案字号先试普通版式；装不下就强制紧凑版式压缩间距（字号不变）；
    #       ② 只有紧凑版式下定案字号仍溢出，才二分降档兜底（E243 保留，极端多卡片场景）。
    n_lanes = max(len(lane_rows), 1)
    max_rows = max([len(items) for _, items in lane_rows] or [1])
    declared = scale_for_lanes(n_lanes)   # E173 定案字号，锁死不降

    doc = render_html_page(lane_rows, date_cn, len(products), today=base_date,
                           scale_override=declared)
    scale = declared
    if measure_bottom(doc) > 1440:
        # ① E258：保住定案字号 + 攻略保持 E180 W1 舒展，只压缩卡片区间距腾空间
        #    （水印区 wm-slot 是 flex:1，会自动吸收卡片压缩省下的空间，攻略不该被压扁）
        doc_cards = render_html_page(lane_rows, date_cn, len(products), today=base_date,
                                     scale_override=declared, force_compact=True, compact_guide=False)
        if measure_bottom(doc_cards) <= 1440:
            doc = doc_cards   # 定案字号 + 卡片紧凑 + 攻略舒展，字号和攻略都不降档
        else:
            # ② 极端场景：连「卡片紧凑 + 攻略舒展」都溢出，才把攻略也压缩（E243 保留）
            doc_tight = render_html_page(lane_rows, date_cn, len(products), today=base_date,
                                         scale_override=declared, force_compact=True, compact_guide=True)
            if measure_bottom(doc_tight) <= 1440:
                doc = doc_tight
            else:
                # ③ 极端场景（全紧凑+定案字号仍溢出）才二分降档兜底，下限 0.5
                hi = declared
                lo = 0.5
                best_doc, best_scale = None, lo
                for _ in range(16):  # 二分收敛到 0.02 精度
                    mid = round((hi + lo) / 2, 2)
                    d = render_html_page(lane_rows, date_cn, len(products), today=base_date,
                                         scale_override=mid, force_compact=True, compact_guide=True)
                    if measure_bottom(d) <= 1440:
                        best_doc, best_scale = d, mid
                        lo = mid
                    else:
                        hi = mid
                    if hi - lo <= 0.02:
                        break
                if best_doc is None:  # 0.5+全紧凑仍装不下的理论兜底
                    best_scale = lo
                    best_doc = render_html_page(lane_rows, date_cn, len(products), today=base_date,
                                                scale_override=lo, force_compact=True, compact_guide=True)
                doc, scale = best_doc, best_scale
    print(f"泳道卡片字号档位 scale={scale}（E173定案 {declared}；{n_lanes} 列 {len(products)} 只 / 单列最多 {max_rows} 行）", flush=True)
    docs = [doc]
    made = shoot(docs, OUT_DIR, date_compact)

    # 图床上传（失败不阻断）：只上传图片，拿直链
    urls = []
    if not args.no_upload:
        try:
            sys.path.insert(0, str(DAILY))
            from img_host import upload_self
            for p in made:
                u = upload_self(p)
                if u:
                    urls.append(u)
        except Exception as exc:  # noqa: BLE001
            print("图床上传异常（图仍落本地）：", exc, file=sys.stderr)

    # E332/E401：生成「机构×持有期·近一月典型收益矩阵」竖版图，随每次推送一起推。
    # 生成失败不阻断新品图文，仅记录日志。
    heatmap_image, heatmap_url, heatmap_note = "", "", {}
    heatmap_short_image, heatmap_short_url, heatmap_short_note = "", "", {}
    try:
        hm = generate_heatmap(base_date, upload=not args.no_upload, out_dir=OUT_DIR)
        heatmap_image, heatmap_url, heatmap_note = (
            hm["heatmapImage"], hm["heatmapImageUrl"], hm["heatmapNote"])
        heatmap_short_image, heatmap_short_url, heatmap_short_note = (
            hm["heatmapShortImage"], hm["heatmapShortImageUrl"], hm["heatmapShortNote"])
    except Exception as exc:  # noqa: BLE001
        print("E332 收益矩阵图生成失败（不阻断新品图文）：%s" % str(exc)[:160], file=sys.stderr)

    # E326：文案与图片共用同一份 lane_rows（已按 E274/E316 拆组），保证文案逐项顺序=图上泳道顺序
    title, body = compose_note(products, urls, base_date, before9=before9, lane_rows=lane_rows)
    NOTE.write_text(body, encoding="utf-8")
    print("saved", NOTE, len(body), "chars", flush=True)

    meta = {
        "asOf": date_compact,
        "generatedAt": datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "title": title,
        "count": len(products),
        "orgCount": len({p["issuer"] for p in products if p["issuer"]}),
        "pages": total_pages,
        "images": [str(p.relative_to(ROOT)).replace("\\", "/") for p in made],
        "imageUrls": urls,
        # E332：收益矩阵竖版图（随新品推送一起推）
        "heatmapImage": heatmap_image.replace("\\", "/"),
        "heatmapImageUrl": heatmap_url,
        # E338：收益矩阵图的小红书标题 + 文案（随新品推送附在图下方）
        "heatmapNote": heatmap_note,
        # E404：未满月新品日均万收矩阵（第二张，各自文案）
        "heatmapShortImage": heatmap_short_image.replace("\\", "/"),
        "heatmapShortImageUrl": heatmap_short_url,
        "heatmapShortNote": heatmap_short_note,
    }
    META.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print("done:", title, "|", len(products), "products |", total_pages, "pages", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
