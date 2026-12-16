# -*- coding: utf-8 -*-
"""诊断/补抓：打印云端手工产品全部字段（需 service_role），并可 --fetch 立即补抓写回。

用法（CI，注入 SUPABASE_SERVICE_ROLE_KEY）：
  python tools/inspect_manual.py            # 只读，打印字段
  python tools/inspect_manual.py --fetch    # 打印 + 立即补抓所有手工产品（含 ECD 走 NLC164）
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "daily"))
import fetch_manual as FM  # noqa: E402


def main():
    do_fetch = "--fetch" in sys.argv
    if not os.environ.get("SUPABASE_SERVICE_ROLE_KEY"):
        print("未注入 SUPABASE_SERVICE_ROLE_KEY，无法读 RLS 保护的手工产品表")
        return 0
    url, key, np_table, items = FM.load_manual()
    print("手工产品共 %d 只（表 %s）" % (len(items), np_table))
    for row_key, data in items:
        print("---", row_key)
        print(json.dumps(data, ensure_ascii=False, indent=2))
    if do_fetch:
        print("=== 立即补抓手工产品 ===")
        FM.update_manual_products()
    return 0


if __name__ == "__main__":
    sys.exit(main())
