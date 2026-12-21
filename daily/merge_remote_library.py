#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E304（2026-12-21）：提交/推送前按 regCode 语义合并远端产品库，根治并发覆盖。

背景：nav-ccb / daily-fetch 的补提交步骤在 `git rebase -X theirs origin/main`
冲突时整文件保留本地（旧 checkout）的 assets/library.js 与 daily/library.json，
并发轮次刚补进的产品/净值点会被旧库覆盖（10:59 线上丢失续补 10 只即此因）。

本脚本在每次 fetch 后、rebase 前执行：读 origin/main:daily/library.json 与本地
产品库按产品并集合并（远端独有产品保留、同一产品净值序列按日期并集），重建
library.json/library.js，让随后 `-X theirs` 保留的是「远端超集」而非旧库。
"""
import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import promote_newproducts as promo  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description="E304 合并远端产品库（防并发覆盖）")
    ap.add_argument("--ref", default="origin/main", help="远端 git 引用（默认 origin/main）")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()
    merged, added, changed = promo.merge_with_remote_library(a.ref, log=not a.quiet)
    if not a.quiet and not changed:
        print("E304 远端产品库与本地一致（%d 只），无需合并" % merged, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
