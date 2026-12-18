"""手工添加产品：（每日主链路：daily-fetch.yml → fetch_data.py 末尾调用 update_manual_products；E287 纳入抓取规则）每日自动补抓最新净值（含成立日起完整历史），写回 Supabase。

- 只处理 newproducts 表中 kind=manual 的记录；
- 必须填写登记编码（regCode）才能抓取，未填写则跳过；
- 净值来源：中国理财网（与主数据同一适配器，按份额自动匹配）；
- E285：自动回填真实成立日 inception，并从成立日起抓取完整历史（不再截断 320 点、不再固定 460 天窗口）；
- 单只产品失败只跳过，不影响整条流水线。
"""
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import sources  # noqa: E402
from pull_cloud import supabase_config, read_key  # noqa: E402

REG_RE = re.compile(r"^[A-Za-z0-9]{6,}$")
# E242：建行 ECD 格式——用户手工添加时把 ECD 填进了 regCode 字段（如民生富竹14天17号
# 「FBAE32217A0000000」）。ECD 不是 Z7 登记编码，不能走中国理财网；必须走建行 NLC164。
# 建行 ECD 形如 FBAE/FABE/FABA… + 数字，长度约 17；Z7 登记编码以 Z+12位数字开头。
ECD_RE = re.compile(r"^(?:FB|ZY|FABE|FBAE)[A-Z0-9]{8,20}$", re.I)
# 民生系列 ECD 的 NLC164 市场/销售参数（与 ecd_registry 富竹系一致，实测 mkt=0MS/sale=005 命中）
ECD_MKT_DEFAULT = "0MS"
ECD_SALE_DEFAULT = "005"


def sb_headers(key):
    # E233：新版 sb_secret_/sb_publishable_ 不是 JWT，只走 apikey 头；
    # 旧版 eyJ... JWT 仍需 Bearer。与 pull_cloud.sb_get 保持一致。
    hdr = {"apikey": key}
    if not key.startswith("sb_"):
        hdr["Authorization"] = "Bearer " + key
    return hdr


def load_manual():
    url, anon_key, _, np_table = supabase_config()
    # E233：手工产品表开 RLS，anon key 读到 0 行 → 手工添加的产品永不更新。
    # 优先用 service_role（CI 注入 SUPABASE_SERVICE_ROLE_KEY）绕过 RLS。
    key = read_key() or anon_key
    if not (url and key):
        return "", "", "", []
    try:
        resp = requests.get(
            f"{url}/rest/v1/{np_table}",
            params={"select": "key,data", "key": "like.manual:*"},
            headers=sb_headers(key),
            timeout=30,
        )
        resp.raise_for_status()
        rows = resp.json()
    except Exception as exc:  # noqa: BLE001
        print("读取云端手工产品失败，跳过：", exc)
        return "", "", "", []
    out = []
    for row in rows:
        data = row.get("data") or {}
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                continue
        if isinstance(data, dict) and data.get("kind") == "manual":
            out.append((row.get("key"), data))
    return url, key, np_table, out


def _series_from_rows(rows, inception=""):
    """E285：去重升序，返回自成立日起的完整净值序列（不再截断 MAX_HISTORY）。
    inception 非空时过滤掉成立日前的占位点（如建行 NLC164 募集期 1.0000 占位）。"""
    dedup = {}
    for r in rows or []:
        if r.get("date") and r.get("nav") is not None:
            dedup[r["date"]] = float(r["nav"])
    out = [{"date": d, "nav": dedup[d]} for d in sorted(dedup)]
    if inception:
        out = [x for x in out if x["date"] >= inception]
    return out


def fetch_series(reg, today, inception=""):
    rows = sources.fetch("chinawealth", {"regCode": reg}, "2000-01-01", today) or []
    return _series_from_rows(rows, inception)


def fetch_series_ecd(ecd, today, inception="", mkt=ECD_MKT_DEFAULT):
    """E242/E285：手工产品填了建行 ECD（存进 regCode 字段）时，走建行 NLC164 抓历史净值。

    与 ecd_registry 主线同源（sources.ccb.fetch，mkt/sale 由注册表口径，民生系列实测 0MS/005）。
    E285：从宽起点（2015-01-01）抓取完整历史，按成立日 inception 过滤掉募集期占位点，不截断。
    """
    rows = sources.fetch("ccb", {"ecd": ecd, "mkt": mkt, "sale": ECD_SALE_DEFAULT},
                         "2015-01-01", today) or []
    return _series_from_rows(rows, inception)


def norm_date(s):
    """把 2026/04/02、2026-4-2 等统一成 YYYY-MM-DD；无法识别返回空串。"""
    m = re.match(r"^\s*(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", str(s or ""))
    if not m:
        return ""
    return "%04d-%02d-%02d" % (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _cw_detail_retry(reg, tries=3):
    """E285：中国理财网 get_detail 带重试（限频/验证失败时重试，避免成立日/全称永久缺失）。"""
    import time
    for attempt in range(tries):
        try:
            import chinawealth_nv as CN
            client = CN.ChinaWealthClient()
            client.init_license()
            detail = client.get_detail(reg) or {}
            basic = detail.get("prodBasicInfoVo") or {}
            if basic.get("prodName") or basic.get("prodSdate"):
                return basic
        except Exception as exc:  # noqa: BLE001
            print("  ! 理财网详情抓取失败(%d/%d)：%s" % (attempt + 1, tries, str(exc)[:100]))
        if attempt + 1 < tries:
            time.sleep(1.5)
    return {}


def fetch_inception(reg, is_ecd, full_name=""):
    """E285：自动回填真实成立日（官方源，绝不编造）。

    - Z7 登记编码 → 中国理财网 get_detail(reg).prodBasicInfoVo.prodSdate；
    - 建行 ECD → 先用官方全称（NLCZST Fnd_Nm）在理财网反查 Z7，再取 prodSdate；
    - 实测：FBAE32217A0000000（民生富竹14天17号）→ Z7007926000132 → 2026/04/02 → 2026-04-02。
    抓不到返回空串，下次抓取再试。
    """
    if is_ecd:
        full = (full_name or "").strip() or fetch_full_name(reg, True)
        if not full:
            return ""
        z7 = resolve_reg_by_name(full)
        if not z7:
            print("  ! ECD 反查 Z7 失败，暂无法获取成立日：%s" % full)
            return ""
        basic = _cw_detail_retry(z7)
    else:
        basic = _cw_detail_retry(reg)
    inc = norm_date((basic or {}).get("prodSdate"))
    if inc:
        print("  -> 理财网官方成立日：%s" % inc)
    return inc


def fetch_full_name(reg, is_ecd):
    """E246：补全手工产品官方全称。

    手工补录时用户填的 name 多为简称（如「民生富竹14天17号」）。官方全称取权威源端：
      - 建行 ECD：NLCZST 说明书接口的 Fnd_Nm（实测 FBAE32217A0000000 →
        「民生理财富竹固收14天持有期17号理财产品」）；
      - Z7 登记编码：中国理财网 get_detail 的 prodBasicInfoVo.prodName。
    抓不到返回空串，绝不编造；抓到后写回云端 data['fullName']，前端悬浮/详情页展示。
    """
    if is_ecd:
        try:
            from urllib.parse import urlencode
            from sources import ccb
            cl = ccb._Client()
            cl.init()
            params = {
                **ccb.COMMON, "TXCODE": "NLCZST", "IvsmPd_ECD": reg,
                "Txn_Mkt_ID": ECD_MKT_DEFAULT,
                "FndCo_Agnc_Sale_InsID": ECD_SALE_DEFAULT,
                "PD_Grp_ECD": "40", "Ctrl_Ind_Cgy": "09",
            }
            resp = cl.session.get(ccb.BASE, params=params, timeout=30)
            flag = (resp.json() or {}).get("result")
            if str(flag).lower() != "y":
                return ""
            fn = "%s%s%s%s%s.txt" % (reg, ECD_MKT_DEFAULT, ECD_SALE_DEFAULT, "40", "09")
            url = "https://wealth.ccb.com/newsinfo/finance/" + fn
            doc = cl.session.get(url, timeout=30, headers={"Referer": ccb.DETAIL}).json()
            full = str((doc or {}).get("Fnd_Nm") or "").strip()
            if full:
                print("  -> 建行 NLCZST 官方全称：%s" % full)
            return full
        except Exception as exc:  # noqa: BLE001
            print("  ! 建行全称抓取失败：%s" % str(exc)[:120])
            return ""
    try:
        basic = _cw_detail_retry(reg)
        full = str((basic or {}).get("prodName") or "").strip()
        if full:
            print("  -> 理财网官方全称：%s" % full)
        return full
    except Exception as exc:  # noqa: BLE001
        print("  ! 理财网全称抓取失败：%s" % str(exc)[:120])
        return ""


def resolve_reg_by_name(name):
    """手工产品未填登记编码时，按名称在中国理财网反查（精确匹配优先）。
    反查成功会写回 data['regCode']，以后无需再查。"""
    try:
        import nav_bulk
        data = nav_bulk._call(
            lambda: nav_bulk.client().search_products(name=name, page=1, size=20)) or {}
        items = data.get("list") or []
        if not items:
            return ""
        exact = [it for it in items if (it.get("prodName") or "").strip() == name.strip()]
        it = exact[0] if exact else items[0]
        return str(it.get("prodRegCode") or "").strip()
    except Exception as exc:  # noqa: BLE001
        print("  ! 按名称反查登记编码失败：%s" % str(exc)[:120])
        return ""


def update_one(url, key, np_table, row_key, data, today):
    reg = str(data.get("regCode") or "").strip()
    name = data.get("name") or reg
    if not REG_RE.match(reg):
        # 优化：未填登记编码时按名称反查，避免手工产品永远无法自动更新
        print("  未填登记编码，按名称反查：%s" % name)
        found = resolve_reg_by_name(name)
        if found:
            print("  -> 反查到登记编码 %s（将写回云端）" % found)
            data["regCode"] = found
            reg = found
        else:
            print("  跳过（名称反查无结果）：%s" % name)
            return False

    is_ecd = bool(ECD_RE.match(reg))
    # E246：补全官方全称（用户手填 name 多为简称）。只在尚未写回时抓一次，
    # 之后随 data 整体写回云端，前端悬浮 title / 详情页「产品全称」栏展示。
    # E285：提前到成立日解析之前，ECD 产品需用官方全称反查 Z7 才能取到成立日。
    if not data.get("fullName"):
        full = fetch_full_name(reg, is_ecd)
        if full:
            data["fullName"] = full

    # E285：自动回填真实成立日（官方源：中国理财网 prodSdate），已存在则沿用
    inception = norm_date(data.get("inception") or "")
    if not inception:
        try:
            inception = fetch_inception(reg, is_ecd, data.get("fullName") or "")
        except Exception as exc:  # noqa: BLE001
            print("  ! 成立日解析失败（跳过回填）：%s" % str(exc)[:120])
            inception = ""
    if inception:
        data["inception"] = inception
    else:
        print("  ! 未取到成立日，下次抓取重试：%s" % name)

    try:
        # E242：regCode 字段实际填的是建行 ECD（如民生富竹14天17号 FBAE32217A0000000）
        # → 走建行 NLC164；否则按 Z7 登记编码走中国理财网。
        if is_ecd:
            print("  识别为建行 ECD，走 NLC164：%s" % reg)
            series = fetch_series_ecd(reg, today, inception)
            if not series:
                # 民生系列 mkt=0MS；其它机构（中银等）可能是 0Y3，逐一尝试
                for mkt in ("0Y3", "0Y1"):
                    try:
                        series = fetch_series_ecd(reg, today, inception, mkt=mkt)
                        if series:
                            print("  -> mkt=%s 命中" % mkt)
                            break
                    except Exception:
                        pass
        else:
            series = fetch_series(reg, today, inception)
    except Exception as exc:  # noqa: BLE001
        print("  跳过（抓取失败）：%s %s" % (name, str(exc)[:160]))
        return False
    if not series:
        print("  跳过（暂无净值）：%s" % name)
        return False

    latest = series[-1]
    changed = data.get("navDate") != latest["date"] or float(data.get("nav") or 0) != latest["nav"]
    data["nav"] = latest["nav"]
    data["navDate"] = latest["date"]
    # E285：history 写回成立日起完整序列（不再截断 320 点）
    data["history"] = series
    data["autoFetchedAt"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    try:
        resp = requests.patch(
            f"{url}/rest/v1/{np_table}",
            params={"key": "eq." + row_key},
            json={"data": data},
            headers=dict(sb_headers(key), Prefer="return=minimal"),
            timeout=30,
        )
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        print("  写回云端失败：%s %s" % (name, exc))
        return False

    print("  %s：%s %s%s" % (
        name, latest["date"], latest["nav"],
        "" if changed else "（无变化）",
    ))
    return True


def update_manual_products():
    url, key, np_table, items = load_manual()
    if not items:
        print("云端暂无手工产品，跳过自动抓取")
        return 0
    today = datetime.now().strftime("%Y-%m-%d")
    print("手工产品自动抓取：共 %d 只" % len(items))
    ok = 0
    for row_key, data in items:
        try:
            if update_one(url, key, np_table, row_key, data, today):
                ok += 1
        except Exception as exc:  # noqa: BLE001
            print("  处理失败（跳过）：%s %s" % (data.get("name") or row_key, exc))
    print("手工产品抓取完成：%d/%d" % (ok, len(items)))
    return ok


def main():
    update_manual_products()
    return 0


if __name__ == "__main__":
    sys.exit(main())
