"""补推排队报告（12-04 E129；12-16 E233 排查报告改走邮件）。

队列写入 daily/push_pending.json 的 items（按「日期+类型」去重）。补推按类型路由：
  - 排查报告：走邮件（mailer.send，E233）
  - 收益长图 / 新品预告：仍走微信（notify.send）

  - 成功：从队列移除该条
  - 失败：保留队列，等下一轮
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
    from notify import send as wx_send  # 收益长图 / 新品预告仍走微信
    import mailer  # E233：排查报告走邮件

    remain = []
    for it in items:
        title = "（补推）" + (it.get("title") or "全站排查报告").replace("（补推）", "").strip()
        report = it.get("report") or ""
        kind = it.get("kind", "")
        # E233：排查报告走邮件，其余（收益长图/新品预告）仍走微信
        sender = mailer.send if kind == "排查报告" else wx_send
        print("补推：%s（%s）via %s" % (kind or "报告", it.get("date", ""),
                                        "邮件" if sender is mailer.send else "微信"))
        try:
            ok = sender(title, report)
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
                part = {"万收全榜": "rank3m", "收益长图": "income",
                        "新品预告": "newprod", "排查报告": "bugcheck"}.get(kind)
                if part:
                    mark_sent(part, "补推成功（排查报告走邮件）" if part == "bugcheck" else "额度恢复后补推成功")
            print("补推全部成功，队列已清除")
        except Exception as e:
            print("补记推送标记失败：%s" % repr(e), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
