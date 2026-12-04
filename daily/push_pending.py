"""Server酱额度重置后补推排队报告（12-04 E129）。

Server酱免费版每天 5 条。09:00 排查报告常因前面 daily-fetch 已发多条而撞
code 40001；notify.py / cloud_bugcheck.py 遇到 40001 会把未送达内容写入
daily/push_pending.json 的 items 队列（按「日期+类型」去重）。

本脚本在额度重置后补推队列内容：
  - 成功：从队列移除该条
  - 仍受限（40001）：保留队列，等下一轮
  - 队列清空：删除文件，避免残留

同时兼容 cloud_bugcheck.py 写入的旧单条格式（title/report 顶层字段）。
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PENDING = ROOT / "daily" / "push_pending.json"
BJ_TZ = timezone(timedelta(hours=8))


def _items(data):
    if not isinstance(data, dict):
        return []
    items = data.get("items")
    if isinstance(items, list):
        return [x for x in items if isinstance(x, dict) and x.get("report")]
    # 旧单条格式
    if data.get("report"):
        return [{
            "kind": "排查报告",
            "title": data.get("title") or "全站排查报告（补推）",
            "report": data["report"],
            "queued_at": data.get("queued_at", ""),
        }]
    return []


def main():
    if not PENDING.exists():
        print("无待补推报告，跳过")
        return 0
    try:
        data = json.loads(PENDING.read_text(encoding="utf-8") or "{}")
    except Exception as e:
        print("待补推文件解析失败：%s" % repr(e), file=sys.stderr)
        return 1

    items = _items(data)
    if not items:
        PENDING.unlink()
        print("队列为空，已清理文件")
        return 0

    sys.path.insert(0, str(ROOT / "daily"))
    from notify import send

    remain = []
    for it in items:
        title = "（补推）" + (it.get("title") or "全站排查报告").replace("（补推）", "").strip()
        report = it.get("report") or ""
        print("补推：%s（%s）" % (it.get("kind", "报告"), it.get("date", "")))
        try:
            ok = send(title, report)
        except Exception as e:
            print("补推异常：%s" % repr(e), file=sys.stderr)
            ok = False
        if not ok:
            remain.append(it)

    if remain:
        data["items"] = remain
        PENDING.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print("仍有 %d 条未送达，保留队列" % len(remain), file=sys.stderr)
    else:
        # 全部送达：清掉队列，同时把当日推送标记补记为已发送
        PENDING.unlink()
        try:
            from push_once import mark_sent
            for it in items:
                kind = it.get("kind", "")
                part = {"收益长图": "income", "新品预告": "newprod", "排查报告": "bugcheck"}.get(kind)
                if part:
                    mark_sent(part, "额度恢复后补推成功")
            print("补推全部成功，队列已清除")
        except Exception as e:
            print("补记推送标记失败：%s" % repr(e), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
