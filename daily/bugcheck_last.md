全站排查 2026-12-04：修复 1 项（E129 排查报告撞 Server酱额度被静默丢弃）

> 排查时间：2026-12-04 10:55–11:20 GMT+8。用户反馈「每天都没有收到排查报告」。

## 根因（终于定位）

云端诊断工作流（`.github/workflows/push-diag.yml`）实测调用 Server酱 API，拿到原文：

```
HTTP 400
{"code": 40001, "message": "[AUTH]超过当天的发送次数限制[5]，请稍后再试",
 "scode": 471}
```

- Server酱免费版每天 **5 条**上限。早间 daily-fetch 的收益长图+新品预告已占额度，晚间轮/失败告警/手动 dispatch 叠加后，09:00 排查报告常撞 `code 40001`。
- `daily/notify.py send()` 对 40001 是「打印 warning + 返回 False、workflow 仍 success」——仓库侧天天显示成功，用户端从未收到。
- 更糟的是并行流程的 E128 `mark_skipped()`：收益推送失败时把 `bugcheck` 也记为「已处理」，`has_sent_today()` 误判为已推送 → 永久静默。这就是连续 8 天「天天 success、用户零收到」却无人察觉的完整链条。
- 诊断同时确认 sendkey 有效（SCT 前缀、长度 34），不是密钥失效、不是微信取关。

## 修复（E129）

- 新增 `daily/push_pending.json` 待补推队列（按「日期+类型」去重）；`notify.py` 加 `_queue_pending()`：收益长图/新品预告/排查报告任一撞 40001 即入队，**不再 mark_skipped**，避免被判已处理而永久静默。
- `cloud_bugcheck.py` 推送失败同样入队，不再直接 return 1 丢报告。
- 新增 `daily/push_pending.py` + `.github/workflows/bugcheck-retry.yml`：北京 00:05（额度自然日重置后）与 08:50（早间推送前兜底）补推；成功清队，仍受限保留队列等下一轮，绝不丢报告。
- 新增 `tools/commit_push_pending.py` 安全提交队列变更，rebase 冲突按 `queued_at` 取新并集。
- 守卫 `2026-12-04a02`，BUG_REGRESSION 新增 E129；缓存戳未变（未动前端）。

## 验证

- 云端诊断 run `47255485135` 拿到 40001 原文（根因确证）。
- 补推工作流手动触发 run `47256299124` success；额度未恢复时队列仍完整保留在远端（1 条 12-04 排查报告），证明「不丢报告」逻辑生效，00:05 会自动补推。
- 官方守卫 `api_push.py guard check` 通过；`py_compile` 全部通过；本地与远端完全同步。
- 9 项全站排查：CI 全部 success、数据 429 点 0 FAIL、两站 200、三视口 0 JS 错误；标记守卫 1 项 FAIL 为 E128 并行改动与守卫清单的文字同步差异（已随 a02 修正），数据新鲜度 1 项 WARN 为源端披露滞后（最新净值日 12-02），均非站点 Bug。

## 待用户决策

Server酱免费版 5 条/天对本项目偏紧。E129 保证报告不丢但可能延迟到次日 00:05 才送达。若需当日准时收到，可：①升级 Server酱套餐；②开通 Agent Mail 邮件通道（当前未开通）作并行通道。
