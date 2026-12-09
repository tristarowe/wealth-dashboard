# -*- coding: utf-8 -*-
"""生成「微信直达」方案的推送效果图稿（模拟 Server酱 推送在微信里的详情页）。"""
import base64
import re
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
IMG = ROOT / "snapshots" / "xhs" / "xhs-20261209-01.png"
NOTE = ROOT / "daily" / "xhs_note.md"
OUT_HTML = ROOT / "snapshots" / "xhs" / "wechat_push_preview.html"
OUT_PNG = ROOT / "snapshots" / "xhs" / "wechat_push_preview.png"

PUSH_TITLE = "建行新品"
PUSH_TIME = "2026-12-09 08:46"
PUSH_IMG_URL = "https://cdn.jsdelivr.net/gh/tristarowe/wealth-dashboard@main/snapshots/xhs/xhs-20261209-01.png"
DIVIDER = "─" * 22


def render_note(md: str) -> str:
    out = []
    for raw in md.splitlines():
        s = raw.strip()
        if not s:
            continue
        if s.startswith("#建行理财"):
            out.append(f'<div class="tags">{s}</div>')
        elif s.startswith("【"):
            out.append(f'<div class="grp">{s}</div>')
        elif s.startswith(("‼️", "💡")):
            out.append(f'<div class="tip">{s}</div>')
        elif re.match(r"^\d+\s", s):
            out.append(f'<div class="step">{s}</div>')
        elif s.startswith("# "):
            continue
        else:
            out.append(f'<div class="line">{s}</div>')
    return "".join(out)


def main():
    b64 = base64.b64encode(IMG.read_bytes()).decode("ascii")
    note = NOTE.read_text(encoding="utf-8")
    note_title = note.splitlines()[0].lstrip("# ").strip()
    html = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<style>
* {{ margin:0; padding:0; box-sizing:border-box; }}
body {{ background:#dadada; font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
        display:flex; flex-direction:column; align-items:center; padding:18px 0 26px; }}
.banner {{ width:414px; color:#555; font-size:13px; margin-bottom:10px; padding-left:4px; }}
.phone {{ width:414px; background:#fff; border-radius:10px; overflow:hidden;
          box-shadow:0 10px 36px rgba(0,0,0,.18); }}
.navbar {{ height:46px; background:#f7f7f7; border-bottom:1px solid #e6e6e6;
           display:flex; align-items:center; justify-content:space-between; padding:0 14px; }}
.navbar .back {{ font-size:24px; color:#333; line-height:1; }}
.navbar b {{ font-size:16px; font-weight:600; color:#191919; }}
.navbar .dots {{ font-size:18px; color:#333; letter-spacing:2px; }}
.article {{ padding:22px 18px 30px; }}
h1 {{ font-size:22px; line-height:1.42; color:#191919; font-weight:700; }}
.meta {{ color:#9a9a9a; font-size:13px; margin:11px 0 16px; }}
.hr {{ height:1px; background:#ededed; margin-bottom:18px; }}
.intro {{ font-size:15px; line-height:1.75; color:#333; margin-bottom:14px; }}
.shot {{ width:100%; display:block; border-radius:5px; }}
.cap {{ text-align:center; color:#aaa; font-size:12px; margin:7px 0 20px; }}
.copytip {{ background:#eef6fc; border-left:3px solid #2B7AC7; color:#31566A;
            font-size:13px; padding:9px 11px; border-radius:0 4px 4px 0; margin-bottom:16px; }}
.divider {{ display:flex; align-items:center; gap:10px; color:#888; font-size:13px; margin:0 0 14px; }}
.divider::before,.divider::after {{ content:""; flex:1; height:1px; background:#e8e8e8; }}
.note-title {{ font-size:16px; font-weight:700; color:#191919; margin-bottom:10px; }}
.line,.step {{ font-size:14px; line-height:1.72; color:#333; }}
.grp {{ font-size:14px; font-weight:600; color:#2B7AC7; margin:12px 0 3px; }}
.tip {{ font-size:13px; line-height:1.65; color:#9a6400; background:#fff8ea;
        padding:8px 10px; border-radius:4px; margin:10px 0; }}
.tags {{ color:#576b95; font-size:14px; line-height:1.7; margin-top:16px; }}
.footer {{ width:414px; margin-top:14px; color:#777; font-size:12px; line-height:1.7; padding:0 4px; }}
</style></head><body>
<div class="banner">方案 1 · 微信直达 — 早间推送在微信里的效果（模拟 Server酱 详情页）</div>
<div class="phone">
  <div class="navbar"><span class="back">‹</span><b>Server酱</b><span class="dots">···</span></div>
  <div class="article">
    <h1>{PUSH_TITLE}</h1>
    <div class="meta">Server酱 · {PUSH_TIME}</div>
    <div class="hr"></div>
    <div class="intro">👇 长按下方图片保存，再复制下面的文案，打开小红书新建笔记粘贴即可发布。</div>
    <img class="shot" src="data:image/png;base64,{b64}" alt="建行新品">
    <div class="cap"><a href="{PUSH_IMG_URL}" style="color:#576b95;text-decoration:none">点此查看原图（可放大）</a></div>
    <div class="copytip">文案从下方标题开始，一直到话题标签结束，整段复制即可</div>
    <div class="divider">{DIVIDER}</div>
    <div class="note-title">{note_title}</div>
    <div class="note">{render_note(note)}</div>
  </div>
</div>
<div class="footer">发布三步：① 长按图保存 ② 复制文案 ③ 小红书 APP → ＋ → 选图 → 粘贴 → 发布</div>
</body></html>"""
    OUT_HTML.write_text(html, encoding="utf-8")
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 450, "height": 900}, device_scale_factor=2)
        page.goto(OUT_HTML.as_uri(), wait_until="networkidle")
        page.screenshot(path=str(OUT_PNG), full_page=True)
        browser.close()
    print("HTML:", OUT_HTML)
    print("PNG :", OUT_PNG)


if __name__ == "__main__":
    main()
