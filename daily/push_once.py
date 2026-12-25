# -*- coding: utf-8 -*-
"""当日推送幂等标记（E128）。

北京自然日维度记录四类推送是否已处理：
  rank3m   建行近3个月新品万收全榜（E370：长图+3:4分页独立首条推送）
  income   收益长图 + 当日摘要
  newprod  新品预告（无数据时记为 skipped）
  bugcheck 全站排查报告

工作流会在推送成功后提交 daily/push_state.json。后续轮次读取该文件即可静默补数据，
不再重复推微信；失败告警一律不单独推送，只在 Actions 日志留痕。

临时排障可用 PUSH_ONCE_FORCE=1 绕过本文件的闸门（夜间门禁不受影响）。
"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE = Path(__file__).resolve().parent / "push_state.json"
BJ_TZ = timezone(timedelta(hours=8))
PARTS = ("rank3m", "income", "newprod", "bugcheck")
LABELS = {"rank3m": "万收全榜", "income": "收益长图", "newprod": "新品预告", "bugcheck": "排查报告"}
FORCE_ENV = "PUSH_ONCE_FORCE"


def today_str():
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d")


def force_enabled():
    return os.environ.get(FORCE_ENV, "").strip() == "1"


def empty_state():
    return {
        "date": "",
        "sent": [],
        "skipped": [],
        "updatedAt": "",
        "completed": False,
        "runId": "",
        "note": "当日推送幂等标记；由 notify.py / cloud_bugcheck.py / notify_report.py 维护。",
    }


def load_state():
    if not STATE.exists():
        return empty_state()
    try:
        data = json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return empty_state()
    if not isinstance(data, dict):
        return empty_state()
    out = empty_state()
    out.update(data)
    for key in ("sent", "skipped"):
        val = out.get(key)
        out[key] = [x for x in val if x in PARTS] if isinstance(val, list) else []
    return out


def save_state(state):
    """原子写入，避免 Actions 日志/并发读取时读到半截 JSON。"""
    tmp = STATE.with_suffix(".json.tmp")
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(STATE)


def has_sent_today(part):
    """指定类型今天是否已推送；PUSH_ONCE_FORCE=1 时一律视为未推送。"""
    if part not in PARTS or force_enabled():
        return False
    s = load_state()
    return s.get("date") == today_str() and part in s.get("sent", [])


def already_pushed_today():
    """当天三类推送是否都已处理（sent 或 skipped）。"""
    if force_enabled():
        return False
    s = load_state()
    if s.get("date") != today_str():
        return False
    handled = set(s.get("sent", [])) | set(s.get("skipped", []))
    return bool(s.get("completed")) or all(p in handled for p in PARTS)


def _record(part, bucket, reason=""):
    if part not in PARTS:
        return load_state()
    s = load_state()
    if s.get("date") != today_str():
        s = empty_state()
    s["date"] = today_str()
    s["updatedAt"] = datetime.now(BJ_TZ).isoformat(timespec="seconds")
    s["runId"] = os.environ.get("GITHUB_RUN_ID", "").strip() or s.get("runId", "")
    if part not in s["sent"] and part not in s["skipped"]:
        s[bucket].append(part)
    elif bucket == "sent" and part in s["skipped"]:
        s["skipped"].remove(part)
        s["sent"].append(part)
    if reason:
        s.setdefault("reasons", {})[part] = reason
    handled = set(s["sent"]) | set(s["skipped"])
    s["completed"] = all(p in handled for p in PARTS)
    save_state(s)
    return s


def mark_sent(part, reason=""):
    return _record(part, "sent", reason)


def mark_skipped(part, reason=""):
    return _record(part, "skipped", reason)


def status_text():
    s = load_state()
    date = s.get("date") or "未记录"
    sent = "/".join(LABELS.get(p, p) for p in s.get("sent", [])) or "无"
    skipped = "/".join(LABELS.get(p, p) for p in s.get("skipped", [])) or "无"
    return "日期=%s，已推=%s，跳过=%s，完成=%s" % (
        date, sent, skipped, "是" if s.get("completed") else "否")
