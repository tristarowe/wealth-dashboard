#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E292：从建行 NLC165 缓存重建「私行 ECD 权威名单」daily/private_ecd_list.json。

判据：源端产品名含真私行字样（私行/私享/私人银行/高净值）的 ECD。
      不匹配房贷专享/代工优享/医护优享/机构专享等「渠道专享」字样。
用法：python daily/gen_private_ecd_list.py [--cache 路径]
正常由维护者手工运行（私行名单相对稳定，不随每日抓取自动重写，避免漂移）。
"""
import argparse, json, os
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
CN = timezone(timedelta(hours=8))
PRIVATE_WORDS = ("私行", "私享", "私人银行", "高净值")
CACHE = os.path.join(HERE, ".nlc165_cache.json")
OUT = os.path.join(HERE, "private_ecd_list.json")


def build(cache_path, existing=None):
    """从 NLC165 缓存提取私行 ECD，并与既有名单做并集。

    E292 防自指污染：私行名单是判定根，但 .nlc165_cache.json 的写入同样经过
    is_private_share_ecd 过滤——E292 生效后私行 ECD 不再进缓存。若每次重建都用
    过滤后的缓存覆盖名单，私行 ECD 会被逐步抹掉（与 E269「信任根污染」同类）。
    因此默认增量合并：新名单 = 缓存命中 ∪ 既有名单，只增不减；仅 --replace
    人工确认后才全量重建。
    """
    with open(cache_path, encoding="utf-8") as f:
        obj = json.load(f)
    ecd2name = {}
    for name, ecds in (obj.get("ecd_by_name") or {}).items():
        for e in ecds:
            ecd2name[e] = name
    ecds = {e for e, name in ecd2name.items()
            if any(w in str(name) for w in PRIVATE_WORDS)}
    kept = set(existing or [])
    ecds |= kept
    return {
        "_doc": ("E292：私行专属 ECD 权威名单。由建行 NLC165 源端产品名含真私行字样"
                 "（私行/私享/私人银行/高净值）的 ECD 固化而成；仅这些 ECD 判为私行剔除，"
                 "公开 B 份额（如信银 11 只名称=…理财产品的 B）不再误删。"
                 "名单随源端变化用 gen_private_ecd_list.py 增量合并（只增不减，"
                 "避免过滤后缓存反向抹掉名单）；确需全量重建用 --replace。"),
        "generatedAt": datetime.now(CN).strftime("%Y-%m-%d %H:%M"),
        "private_keywords": list(PRIVATE_WORDS),
        "count": len(ecds),
        "ecds": sorted(ecds),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", default=CACHE)
    ap.add_argument("--out", default=OUT)
    ap.add_argument("--replace", action="store_true",
                    help="全量重建（不合并既有名单）；仅在确认缓存未被 E292 过滤时使用")
    a = ap.parse_args()
    existing = None
    if not a.replace and os.path.exists(a.out):
        try:
            existing = json.load(open(a.out, encoding="utf-8")).get("ecds") or []
        except Exception:
            existing = None
    obj = build(a.cache, existing)
    tmp = a.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, a.out)
    print("私行 ECD 名单已%s：%d 条 -> %s" %
          ("全量重建" if a.replace else "增量合并", obj["count"], a.out))


if __name__ == "__main__":
    main()
