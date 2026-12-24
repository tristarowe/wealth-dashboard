#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E347：全库专享简称后缀回填工具（可重复运行，默认只读预览）。

用法
----
    python tools/apply_exclusive_suffix.py                 # 预览变更清单，不写盘
    python tools/apply_exclusive_suffix.py --apply         # 写回仓库内数据文件
    python tools/apply_exclusive_suffix.py --root <dir> --apply   # 对指定目录内的同名文件回填

规则唯一源：tools/exclusive_tag.py + tools/exclusive_tags_override.json。
只追加/规范后缀与 exclusiveTag 字段，不改动净值、日期、全称、风险等级等任何其它字段。
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import exclusive_tag as et  # noqa: E402

DEFAULT_FILES = [
    "daily/library.json",
    "assets/library.js",
    "daily/newproducts.json",
    "assets/newproducts.js",
    "assets/data.js",
]
LIST_KEYS = ("items", "established", "products")
# E349：新品数据同时保存 items（Python/小红书链路）与 lanes[].products（网页 renderNewProds 渲染源），
# 两者必须同源；回填工具漏了 lanes 会导致网页后缀不显示（E347/E348 踩坑）。
NESTED_LISTS = (("lanes", "products"),)


def load_authority(root):
    """加载唯一源注册表与 NLC165 源端展示名索引。"""
    reg_path = os.path.join(root, "daily", "ecd_registry.json")
    nlc_path = os.path.join(root, "daily", ".nlc165_cache.json")
    try:
        with open(reg_path, encoding="utf-8") as f:
            registry = json.load(f)
    except Exception:
        registry = {}
    ecd_names = collections.defaultdict(list)
    try:
        with open(nlc_path, encoding="utf-8") as f:
            nlc = json.load(f)
        for nm, ecds in (nlc.get("ecd_by_name") or {}).items():
            for e in ecds or []:
                ecd_names[e].append(nm)
    except Exception:
        pass
    overrides = et.load_overrides()
    return registry, ecd_names, overrides


def source_names_for(item, registry, ecd_names):
    rc = str(item.get("regCode") or "")
    ecd = ((registry.get("bindings") or {}).get(rc) or {}).get("ecd") or \
          ((registry.get("cash_nav") or {}).get(rc) or {}).get("ecd") or ""
    return ecd_names.get(ecd, [])


def process_item(item, registry, ecd_names, overrides):
    tag = et.exclusive_tag_of(item, registry,
                              source_names_for(item, registry, ecd_names), overrides)
    old_short = str(item.get("short") or "")
    new_short, norm_tag = et.normalize_short(old_short, tag)
    tag = tag or norm_tag
    changed = []
    if new_short != old_short:
        item["short"] = new_short
        changed.append(("short", old_short, new_short))
    if tag:
        if item.get("exclusiveTag") != tag:
            old_tag = item.get("exclusiveTag") or ""
            item["exclusiveTag"] = tag
            changed.append(("exclusiveTag", old_tag, tag))
    elif "exclusiveTag" in item:
        item.pop("exclusiveTag", None)
        changed.append(("exclusiveTag", "(removed)", ""))
    return changed


def iter_items(data):
    """遍历数据文件中所有产品对象：顶层列表 + 嵌套分组（如 lanes[].products）。

    E349：网页新品预告 renderNewProds() 读的是 NP.lanes[].products 而非 NP.items，
    回填必须覆盖两份副本，否则网页/微信图出现「有后缀 vs 无后缀」分裂。
    """
    for key in LIST_KEYS:
        for item in data.get(key) or []:
            if isinstance(item, dict):
                yield item
    for parent_key, child_key in NESTED_LISTS:
        for group in data.get(parent_key) or []:
            if not isinstance(group, dict):
                continue
            for item in group.get(child_key) or []:
                if isinstance(item, dict):
                    yield item


def process_file(path, registry, ecd_names, overrides, apply=False):
    raw = open(path, encoding="utf-8").read()
    prefix = ""
    suffix = ""
    i = raw.find("{")
    if i < 0:
        return []
    head = raw[:i]
    if "window." in head:
        prefix = head
        suffix = raw[raw.rfind("}") + 1:]
        body = raw[i:raw.rfind("}") + 1]
    else:
        body = raw[i:raw.rfind("}") + 1]
    indent = 2 if ("\n" in body[:80] and body[:80].lstrip().startswith("{")) else None
    data = json.loads(body)
    changes = []
    for item in iter_items(data):
        cs = process_item(item, registry, ecd_names, overrides)
        if cs:
            changes.append((str(item.get("regCode") or item.get("id") or ""),
                            str(item.get("short") or ""), cs))
    if apply and changes:
        out_body = json.dumps(data, ensure_ascii=False, indent=indent)
        if indent is None:
            out_body = out_body.replace(", ", ",").replace(": ", ":")
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(prefix + out_body + suffix)
    return changes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="写回文件（默认只读预览）")
    ap.add_argument("--root", default=ROOT, help="目标根目录（默认仓库根）")
    ap.add_argument("--files", nargs="*", default=DEFAULT_FILES)
    a = ap.parse_args()
    registry, ecd_names, overrides = load_authority(ROOT)
    total = 0
    for rel in a.files:
        p = os.path.join(a.root, rel)
        if not os.path.exists(p):
            print("SKIP", rel)
            continue
        ch = process_file(p, registry, ecd_names, overrides, a.apply)
        total += len(ch)
        print("===", rel, "变更", len(ch), "条", "(已写盘)" if a.apply and ch else "")
        for rc, short, cs in ch:
            print("  ", rc, short, "->", [(k, v) for k, _, v in cs])
    print("合计变更", total, "条")


if __name__ == "__main__":
    main()
