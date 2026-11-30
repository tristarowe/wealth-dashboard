"""从 Supabase 拉取云端登记的交易与新品，覆盖页面底稿。

主通道：Supabase（FREE 长期有效）。任何异常只跳过、不中断流水线，
页面随后使用仓库内底稿渲染，推送不失败。
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

# 与 fetch_newproducts.py / dashboard.js 同源的工作日口径（2026-11-30 修）：
# GitHub runner 是 UTC，早间北京时间 8 点前后 UTC 仍是前一日，预告窗口统一按北京时间。
CN = timezone(timedelta(hours=8))
MARKET_HOLIDAYS = [
    ("2026-01-01", "2026-01-03"),
    ("2026-02-15", "2026-02-22"),
    ("2026-04-04", "2026-04-06"),
    ("2026-05-01", "2026-05-05"),
    ("2026-06-19", "2026-06-21"),
    ("2026-09-25", "2026-09-27"),
    ("2026-10-01", "2026-10-07"),
]


def is_market_closed(d):
    """周末或法定节假日（与 fetch_newproducts.py 同源）。"""
    if d.weekday() >= 5:
        return True
    s = d.strftime("%Y-%m-%d")
    return any(lo <= s <= hi for lo, hi in MARKET_HOLIDAYS)


def add_workdays(day_str, n):
    """从 day_str 起第 n 个工作日；add_workdays(today, 6) = 含今天共 7 个工作日的末日。"""
    d = datetime.strptime(day_str, "%Y-%m-%d")
    left = max(1, int(n))
    while left > 0:
        d += timedelta(days=1)
        if not is_market_closed(d):
            left -= 1
    return d.strftime("%Y-%m-%d")

ROOT = Path(__file__).resolve().parent.parent
SB_JS = ROOT / "assets" / "supabase-config.js"
TRADE_JS = ROOT / "assets" / "transactions.js"
NP_JS = ROOT / "assets" / "newproducts.js"
DROP = {"_id", "_openid", "updatedAt", "created_at", "owner"}

SB_MAP = {
    "apply_date": "applyDate",
    "confirm_date": "confirmDate",
    "confirm_nav": "confirmNav",
    "sale_channel": "saleChannel",
}


def read_js(path):
    text = path.read_text(encoding="utf-8")
    start = text.index("=", text.index("window.")) + 1
    body = text[start:].strip()
    if body.endswith(";"):
        body = body[:-1]
    return text[: text.index("window.")], json.loads(body)


def write_js(path, prefix, var, data):
    path.write_text(
        prefix + f"window.{var} = " + json.dumps(data, ensure_ascii=False, indent=2) + ";\n",
        encoding="utf-8",
    )
    print("已更新", path.name)


def supabase_config():
    if not SB_JS.exists():
        return "", "", "trades", "newproducts"
    _, cfg = read_js(SB_JS)
    return (
        (cfg.get("url") or "").rstrip("/"),
        cfg.get("key") or "",
        cfg.get("table") or "trades",
        cfg.get("npTable") or "newproducts",
    )


def read_key():
    """云端读取密钥：优先 service_role（RLS 开启后仍能读全量），回退前端 anon key。
       service_role 只在服务端环境变量/GitHub Secret 中存在，绝不写进仓库文件。"""
    import os
    return (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or "").strip()


def sb_get(table, params):
    url, anon_key, tx_table, np_table = supabase_config()
    key = read_key() or anon_key
    if not (url and key):
        print("未配置 Supabase，跳过云端拉取")
        return []
    name = tx_table if table == "trades" else np_table
    try:
        # 新版 sb_secret_ / sb_publishable_ 不是 JWT，只走 apikey 头
        # （放 Authorization: Bearer 会被当 JWT 校验而 401）。旧版 eyJ... JWT 仍需 Bearer。
        hdr = {"apikey": key}
        if not key.startswith("sb_"):
            hdr["Authorization"] = "Bearer " + key
        resp = requests.get(
            f"{url}/rest/v1/{name}",
            params=params,
            headers=hdr,
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:  # noqa: BLE001
        print(f"Supabase 读取 {name} 失败，跳过：", exc)
        return []


def supabase_trades():
    rows = sb_get("trades", {"select": "*", "order": "confirm_date.asc,id.asc"})
    out = []
    for row in rows:
        item = {}
        for k, v in row.items():
            if k in DROP:
                continue
            item[SB_MAP.get(k, k)] = v
        if isinstance(item.get("amount"), float):
            item["amount"] = round(item["amount"], 2)
        out.append(item)
    return out


def supabase_newproducts():
    rows = sb_get("newproducts", {"select": "data"})
    out = []
    for row in rows:
        data = row.get("data") or {}
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                continue
        out.append(data)
    return out


def merge_newproducts(rows, current):
    """云端条目按登记编码覆盖页面底稿，其余保留；再按机构重建泳道。

    2026-11-24 修复三处新品预告污染：
    ① 已成立产品不再算新品——云端 newproducts 表混入了「成立后并入产品库」的
       历史条目（establish <= 今天），前端虽二次过滤但 window/机构列表已被污染。
    ② 无募集起始日的手工产品不算新品预告——这类条目来自云端手工登记（如悦享天添24号），
       已经在产品库里，不应出现在待募集时间轴。
    ③ window 只按保留下来的有效新品计算，不再被历史产品把 start 拉到过去。

    2026-11-30 再修：old 逻辑把 end 压到「最晚募集结束日」，覆盖抓取脚本的
    7 工作日窗口——11-30 只剩 11.30/12.01/12.02 三列。窗口统一改为
    「含今天共 7 个工作日」（start=北京时间今天，end=add_workdays(today,6)），
    与 fetch_newproducts.py + dashboard.js 同源；start 仍不早于今天。
    """
    today = datetime.now(CN).strftime("%Y-%m-%d")
    merged = {}
    order = []

    def is_live_new(item):
        """仅保留「仍未成立 + 有明确募集起始日」的待募集新品。"""
        est = str(item.get("establish") or "").strip()
        if est and est <= today:
            return False
        rs = str(item.get("raiseStart") or "").strip()
        return bool(rs)

    def put(item):
        k = item.get("regCode") or item.get("name") or ""
        if not k:
            return
        if not is_live_new(item):
            return
        if k not in merged:
            order.append(k)
        merged[k] = item

    for item in current.get("items") or []:
        put(dict(item))
    for item in rows:
        put(dict(item))

    items = [merged[k] for k in order]
    lanes = []
    index = {}
    for p in items:
        ch = p.get("channel") or p.get("issuer") or "未登记机构"
        if ch not in index:
            index[ch] = {"channel": ch, "products": []}
            lanes.append(index[ch])
        index[ch]["products"].append(p)
    for lane in lanes:
        lane["products"].sort(key=lambda x: (x.get("raiseStart") or "", x.get("name") or ""))
    lanes.sort(key=lambda l: (l["products"][0].get("raiseStart") or "", l["channel"]))

    # 2026-11-30：窗口 = 含今天共 7 个工作日（北京口径），与抓取脚本/前端同源。
    # 不再按产品最晚募集结束日压窄 end（旧逻辑导致泳道只剩 3 列）。
    window = dict(current.get("window") or {})
    window["start"] = today
    window["end"] = add_workdays(today, 6)

    out = dict(current)
    out["items"] = items
    out["lanes"] = lanes
    out["window"] = window
    out["institutions"] = [l["channel"] for l in lanes]
    out["source"] = "云端登记 + 官网公告"
    return out


def sanitize_tx(t):
    """公开底稿只保留后台抓净值所需的产品归属，去除全部金额/日期/份额/渠道等隐私明细。
       真实交易明细只存 Supabase（RLS 保护），登录后前端云端读取。"""
    out = {}
    for k in ("id", "pid"):
        if t.get(k) not in (None, ""):
            out[k] = t[k]
    return out


def pull():
    tx = supabase_trades()
    if tx:
        prefix, current = read_js(TRADE_JS)
        # 脱敏：公开文件只留 id+pid；后台 nav_holdings_t1 / nav_rotate 仅依赖 pid 抓净值
        current["items"] = [sanitize_tx(t) for t in
                            sorted(tx, key=lambda t: (t.get("confirmDate") or "", t.get("id") or ""))]
        # asOf 只升不降，保持日期戳单调（守卫要求）
        fetched = max([str(t.get("confirmDate") or "") for t in tx] or [""])
        if fetched > str(current.get("asOf", "")):
            current["asOf"] = fetched
        current["source"] = "产品归属底稿（金额明细见云端，登录后可见）"
        write_js(TRADE_JS, prefix, "TRANSACTIONS", current)
        print("Supabase 交易 %d 笔（公开底稿已脱敏：仅 id+pid）" % len(tx))
    else:
        print("云端暂无交易，保留页面底稿")

    np = supabase_newproducts()
    if np:
        prefix, current = read_js(NP_JS)
        write_js(NP_JS, prefix, "NEW_PRODUCTS", merge_newproducts(np, current))
        print("Supabase 新品 %d 款" % len(np))
    else:
        print("云端暂无新品，保留页面底稿")


def main():
    pull()
    return 0


if __name__ == "__main__":
    sys.exit(main())
