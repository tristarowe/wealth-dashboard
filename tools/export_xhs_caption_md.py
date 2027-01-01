#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""E339/E404：一键导出两张收益矩阵（满月产品近一个月 / 未满月新品日均万收）的小红书文案 Markdown。

用途：把随新品推送一起发出的两张矩阵图配套文案（各自标题 + 正文）落成一个 md 文件，
方便直接复制到小红书发布，或留档核对。

- 文案与标题**不是手写**，而是调用 daily/xhs_heatmap.py 的 heat_note()，
  由当轮矩阵数据自动生成（领先组合、灰框反例都跟着数据走），
  因此永远与图上的格子同源，不会出现「文案说一套、图是另一套」。
- 两张图各输出一份文案，互不复用（E404）。
- 默认同时出两张竖版配图（1080×1440），并把图名写进 md。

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

NOTE_HEADERS = (
    ("main", "一、满月产品 · 近一个月收益矩阵"),
    ("short", "二、未满月新品 · 日均万收矩阵"),
)


def _asof_of(library: Path) -> str:
    try:
        lib = json.loads(library.read_text(encoding="utf-8"))
        return (lib.get("asOf") or "").strip()
    except Exception:
        return ""


def build_md(notes: dict, images: dict, asof: str) -> str:
    """notes: {"main": note, "short": note}；images: {"main": 文件名, "short": 文件名}。"""
    lines = [
        "# 小红书文案 · 机构×持有期收益矩阵（%s）" % (asof or "近期"),
        "",
        "> 本文件由 `daily/xhs_heatmap.py` 的 `heat_note()` 自动生成，数字与图上格子同源；",
        "> 两张图各一份文案（满月产品近一个月 / 未满月新品日均万收）。",
        "> 每日样本变化后重新执行 `python tools/export_xhs_caption_md.py` 即可刷新。",
        "",
    ]
    for kind, header in NOTE_HEADERS:
        note = notes.get(kind) or {}
        if not note:
            continue
        lines += [
            "---",
            "",
            "## " + header,
            "",
            "### 标题",
            "",
            note.get("title") or "",
            "",
            "### 正文（可直接复制发布）",
            "",
            note.get("body") or "",
            "",
        ]
        if images.get(kind):
            lines += ["### 配图", "",
                      "同目录 `%s`（竖版 1080×1440，发布用这张）。" % images[kind], ""]
    lines += ["---", "", "推送链路：新品推送（早间主轮 / 三时段哨兵）会自动带上两张矩阵图与各自文案，",
              "与图同条发出，不新增推送条数。", ""]
    return "\n".join(lines)


def _notes_no_image(asof: str):
    import xhs_heatmap as H
    lib = json.loads(H.LIB.read_text(encoding="utf-8"))
    a = H.date.fromisoformat(asof or (lib.get("asOf") or "").strip())
    rows = H.collect_rows(lib, a)
    model = H.build_model(rows)
    model["asof"] = a.isoformat()
    note = H.heat_note(model)
    data = H.collect_matrices(lib, a)
    smodel = H.build_model(data["short"], H.short_holds(data["short"]))
    smodel["asof"] = a.isoformat()
    snote = H.heat_note(smodel, "short")
    return {"main": note, "short": snote}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="导出两张收益矩阵小红书文案 Markdown")
    ap.add_argument("--date", default="", help="基准日 YYYY-MM-DD，默认取 library.json 的 asOf")
    ap.add_argument("--out", default="", help="输出 md 路径，默认 <仓库同级工作区>/小红书文案_<日期>_收益矩阵.md")
    ap.add_argument("--out-dir", default="", help="配图输出目录，默认与 md 同目录")
    ap.add_argument("--no-image", action="store_true", help="只出文案，不生成配图")
    args = ap.parse_args(argv)

    import xhs_heatmap as H

    asof = args.date.strip() or _asof_of(H.LIB)
    out_dir = Path(args.out_dir).expanduser() if args.out_dir else (ROOT.parent)
    out_dir.mkdir(parents=True, exist_ok=True)

    images = {}
    if args.no_image:
        notes = _notes_no_image(asof)
    else:
        res = H.generate(asof=asof or None, upload=False, out_dir=str(out_dir))
        notes = {"main": res.get("note") or {}, "short": res.get("shortNote") or {}}
        for kind, key in (("main", "portrait"), ("short", "shortPortrait")):
            if res.get(key):
                images[kind] = Path(res[key]).name

    if not notes.get("main"):
        print("生成失败：heat_note() 未返回文案", file=sys.stderr)
        return 2

    stamp = asof.replace("-", "") or "latest"
    out_path = Path(args.out).expanduser() if args.out else (out_dir / ("小红书文案_%s_收益矩阵.md" % stamp))
    out_path.write_text(build_md(notes, images, asof), encoding="utf-8", newline="\n")

    for kind in ("main", "short"):
        n = notes.get(kind) or {}
        print("标题：%s" % n.get("title", ""))
    print("文案：%s" % out_path)
    for name in images.values():
        print("配图：%s" % (out_dir / name))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
