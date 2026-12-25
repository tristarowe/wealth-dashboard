#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E360：非持仓专享产品换绑普通份额（交银官网完整历史可证）。

用户 2026-12-25 定案：以后默认绑定普通份额，没有普通份额再考虑代工，
最后才考虑其他专享份额；私行份额绝不绑定。持仓产品按用户实际持有锁定。

本脚本只处理「官网普通份额完整历史可逐日覆盖库内专享历史」的产品，
严格校验日期轴与首点锚，杜绝串份额/混份额污染收益。
"""
import json
import re
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "daily"))
from sources import bocom  # noqa: E402

sys.path.insert(0, str(ROOT / "tools"))
import exclusive_tag as ET  # noqa: E402

# (regCode, 普通份额官网基金代码, 原专享ECD, 原专享展示标签)
TARGETS = [
    ("Z7000926001674", "5811226578", "JY581122657900000", "专享"),
    ("Z7000926001562", "5811226658", "JY581122665900000", "专享"),
    ("Z7000926002487", "5811226901", "JY581122690200000", "喜财优享"),
]
# 尚未披露净值、但可预登记普通份额代码的产品
PRE_REGISTER = [("Z7000926002784", "5811226965", "喜财优享")]


def per10k_series(navs):
    out = [0.0]
    for a, b in zip(navs, navs[1:]):
        out.append(round((b - a) / a * 10000, 2) if a else 0.0)
    return out


def main():
    lib_path = ROOT / "daily" / "library.json"
    lib = json.loads(lib_path.read_text(encoding="utf-8"))
    items = {x["regCode"]: x for x in lib["items"]}
    reg_path = ROOT / "daily" / "ecd_registry.json"
    registry = json.loads(reg_path.read_text(encoding="utf-8"))
    bindings = registry["bindings"]
    excluded = registry["excluded"]

    changed = []
    for reg, fc, old_ecd, old_tag in TARGETS:
        x = items[reg]
        rows = bocom.fetch({"fundcode": fc}, x.get("inception") or "2026-01-01",
                           datetime.now().strftime("%Y-%m-%d"))
        dedup = {}
        for r in rows:
            if r["nav"] > 0:
                dedup[r["date"]] = r["nav"]
        dates = sorted(dedup)
        assert dates, "%s 官网普通份额 %s 无净值" % (reg, fc)
        # 硬校验：首点锚 + 日期轴全覆盖，杜绝串产品/混份额
        assert dates[0] == x["dates"][0], "%s 首点不符 %s != %s" % (reg, dates[0], x["dates"][0])
        assert not (set(x["dates"]) - set(dates)), "%s 普通份额历史缺 %d 天，拒换" % (
            reg, len(set(x["dates"]) - set(dates)))
        assert bindings.get(reg, {}).get("ecd") == old_ecd, "%s 当前绑定与预期不符" % reg
        assert x.get("exclusiveTag") == old_tag, "%s 专享标签与预期不符" % reg

        navs = [dedup[d] for d in dates]
        x["dates"] = dates
        x["nav"] = navs
        x["per10k"] = per10k_series(navs)
        x["latestDate"] = dates[-1]
        x["latestNav"] = navs[-1]
        x["source"] = ("E360 换绑普通份额·交银理财官网(%s)；已用普通份额完整历史替换专享份额 %s"
                       % (fc, old_ecd))
        assert x["short"].endswith("（%s）" % old_tag), "%s 简称后缀与预期不符" % reg
        x["short"] = x["short"][:-(len(old_tag) + 2)]
        x["exclusiveTag"] = ""

        bindings.pop(reg, None)
        excluded[reg] = ("E360 非持仓专享份额换绑普通份额：解绑建行专享 ECD %s，"
                         "改走交银理财官网普通份额 %s（完整历史 %d 点，首点 %s 锚吻合）"
                         % (old_ecd, fc, len(dates), dates[0]))
        changed.append((reg, x["short"], old_ecd, fc, len(dates), navs[-1]))

    for reg, fc, old_tag in PRE_REGISTER:
        x = items[reg]
        assert x.get("exclusiveTag") == old_tag
        assert x["short"].endswith("（%s）" % old_tag), "%s 简称后缀与预期不符" % reg
        x["short"] = x["short"][:-(len(old_tag) + 2)]
        x["exclusiveTag"] = ""
        # 公告标题若含专享字样，同步改为普通份额公告标题，防 exclusive_tag_of 从 noticeTitle 误读
        nt = x.get("noticeTitle") or ""
        if old_tag in nt:
            x["noticeTitle"] = nt.replace("（%s）" % old_tag, "").replace(old_tag, "")
        excluded[reg] = ("E360 非持仓专享份额换绑普通份额：普通份额尚未披露净值，"
                         "预登记交银官网普通份额代码 %s，禁止回退专享 %s" % (fc, old_tag))

    registry["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lib_path.write_text(json.dumps(lib, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    js_path = ROOT / "assets" / "library.js"
    js_path.write_text("window.PRODUCT_LIBRARY = " + json.dumps(lib, ensure_ascii=False, indent=2)
                       + ";\n", encoding="utf-8")
    reg_path.write_text(json.dumps(registry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 更新 BOCOM_FUNDCODES（普通份额代码）
    nh_path = ROOT / "daily" / "nav_holdings_t1.py"
    nh_txt = nh_path.read_text(encoding="utf-8")
    nh_txt = nh_txt.replace(
        '    # E288（2026-12-18 用户确认）：133号库内为建行专享份额 5811226659（原误用普通5811226658）；\n'
        '    # 127号为建行喜财优享份额 5811226902（原普通5811226901非建行代销）。\n'
        '    "Z7000926001562": "5811226659",  # 稳享灵动慧利日开133号（7天持有期，专享份额）\n'
        '    "Z7000926002487": "5811226902",  # 稳享灵动慧利日开127号（90天持有期，喜财优享份额）\n',
        '    # E360（2026-12-25，用户定案取代 E288）：非持仓产品一律默认普通份额，\n'
        '    # 133/127/78 号改回交银官网普通份额代码；持仓产品按实际持有份额锁定不受影响。\n'
        '    "Z7000926001562": "5811226658",  # 稳享灵动慧利日开133号（7天持有期，普通份额）\n'
        '    "Z7000926002487": "5811226901",  # 稳享灵动慧利日开127号（90天持有期，普通份额）\n'
        '    "Z7000926002784": "5811226965",  # 稳享灵动慧利日开78号（180天持有期，普通份额，12-30成立）\n')
    nh_txt = nh_txt.replace('    "Z7000926001674": "5811226579",  # 稳享固收精选日日开12号\n',
                            '    "Z7000926001674": "5811226578",  # 稳享固收精选日日开12号（E360 普通份额）\n')
    nh_path.write_text(nh_txt, encoding="utf-8")

    # 更新 nav_sites.py：交银官网按 BOCOM_FUNDCODES 精确锁普通份额，避免名称检索命中专享
    ns_path = ROOT / "daily" / "nav_sites.py"
    ns_txt = ns_path.read_text(encoding="utf-8")
    old = '    same = [h for h in hits if _loose_match(h)] if len(hits) > 1 else hits\n'
    new = ('    # E360：登记编码精确锁普通份额优先（避免同名检索先命中专享/喜财优享版本）\n'
           '    import nav_holdings_t1 as _nh\n'
           '    lock_fc = (_nh.BOCOM_FUNDCODES or {}).get(reg)\n'
           '    if lock_fc:\n'
           '        locked = [h for h in hits if str(h.get("c_fundcode") or "").strip() == lock_fc]\n'
           '        if locked:\n'
           '            hits = locked\n'
           '    same = [h for h in hits if _loose_match(h)] if len(hits) > 1 else hits\n')
    assert old in ns_txt
    ns_txt = ns_txt.replace(old, new, 1)
    ns_path.write_text(ns_txt, encoding="utf-8")

    for row in changed:
        print("REBIND", *row, sep=" | ")
    print("PRE_REGISTER", len(PRE_REGISTER), "items; registry/bindings", len(bindings))


if __name__ == "__main__":
    main()
