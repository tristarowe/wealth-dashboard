#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E339：一键导出「机构×持有期·近一月典型收益矩阵」的小红书文案 Markdown。

用途：把随新品推送一起发出的矩阵图配套文案（标题 + 正文）落成一个 md 文件，
方便直接复制到小红书发布，或留档核对。

- 文案与标题**不是手写**，而是调用 daily/xhs_heatmap.py 的 heat_note()，
  由当轮矩阵数据自动生成（样本/机构/持有期数、领先组合、灰框反例都跟着数据走），
  因此永远与图上的格子同源，不会出现「文案说一套、图是另一套」。
- 默认同时出竖版配图（1080×1440），并把图名写进 md。

用法：
    python tools/export_xhs_caption_md.py                     # 导出今天（按 library.json 的 asOf）
    python tools/export_xhs_caption_md.py --date 2026-12-21   # 指定基准日
    python tools/export_xhs_caption_md.py --out D:/x.md       # 指定输出路径
    python tools/export_xhs_caption_md.py --no-image          # 只出文案不出图
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DAILY = ROOT / "daily"
sys.path.insert(0, str(DAILY))


def _asof_of(library: Path) -> str:
    try:
        lib = json.loads(library.read_text(encoding="utf-8"))
        return (lib.get("asOf") or "").strip()
    except Exception:
        return ""


def build_md(note: dict, image_name: str, asof: str) -> str:
    title = note.get("title") or ""
    body = note.get("body") or ""
    lines = [
        "# 小红书文案 · 机构×持有期·近一月典型收益矩阵（%s）" % (asof or "近期"),
        "",
        "> 本文件由 `daily/xhs_heatmap.py` 的 `heat_note()` 自动生成，数字与图上格子同源；",
        "> 每日样本变化后重新执行 `python tools/export_xhs_caption_md.py` 即可刷新。",
        "",
        "## 标题",
        "",
        title,
        "",
        "## 正文（可直接复制发布）",
        "",
        body,
        "",
    ]
    if image_name:
        lines += ["## 配图", "", "同目录 `%s`（竖版 1080×1440，发布用这张）。" % image_name, ""]
    lines += ["---", "", "推送链路：新品推送（早间主轮 / 三时段哨兵）会自动带上本段文案与标题，",
              "与矩阵图同条发出，不新增推送条数。", ""]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="导出收益矩阵小红书文案 Markdown")
    ap.add_argument("--date", default="", help="基准日 YYYY-MM-DD，默认取 library.json 的 asOf")
    ap.add_argument("--out", default="", help="输出 md 路径，默认 <仓库同级工作区>/小红书文案_<日期>_收益矩阵.md")
    ap.add_argument("--out-dir", default="", help="配图输出目录，默认与 md 同目录")
    ap.add_argument("--no-image", action="store_true", help="只出文案，不生成配图")
    args = ap.parse_args(argv)

    import xhs_heatmap as H

    asof = args.date.strip() or _asof_of(H.LIB)
    out_dir = Path(args.out_dir).expanduser() if args.out_dir else (ROOT.parent)
    out_dir.mkdir(parents=True, exist_ok=True)

    image_name = ""
    if args.no_image:
        lib = json.loads(H.LIB.read_text(encoding="utf-8"))
        a = H.date.fromisoformat(asof or (lib.get("asOf") or "").strip())
        rows = H.collect_rows(lib, a)
        model = H.build_model(rows)
        model["asof"] = a.isoformat()
        note = H.heat_note(model)
    else:
        res = H.generate(asof=asof or None, upload=False, out_dir=str(out_dir), variant="portrait")
        note = res.get("note") or {}
        images = res.get("images") or []
        if images:
            image_name = Path(images[0]).name

    if not note:
        print("生成失败：heat_note() 未返回文案", file=sys.stderr)
        return 2

    stamp = asof.replace("-", "") or "latest"
    out_path = Path(args.out).expanduser() if args.out else (out_dir / ("小红书文案_%s_收益矩阵.md" % stamp))
    out_path.write_text(build_md(note, image_name, asof), encoding="utf-8", newline="\n")

    print("标题：%s" % note.get("title", ""))
    print("文案：%s" % out_path)
    if image_name:
        print("配图：%s" % (out_dir / image_name))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
