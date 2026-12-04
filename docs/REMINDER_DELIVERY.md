# 主动提醒 Worker 接口契约（B → A）

> 候选 A Worker 默认关闭。显式启用前先查看 `INTEGRATION_READINESS_20261204.md`；
> 接口部署和模拟测试通过不等于真实企微提醒已验收。发送使用 SDK 支持的 markdown 消息。

## 认证

两个接口都使用 Agent 服务身份：

```http
X-Agent-Secret: <与 B 的 UNIPULSE_AGENT_SECRET 相同>
```

不要使用用户 Bearer Token，不要接受客户端传入 `userid`。B 从提醒记录和 `users.wecom_userid` 反查发送目标。

## 1. 领取到期提醒

```http
POST /v1/reminders/claim
Content-Type: application/json
X-Agent-Secret: ...
```

```json
{"limit": 20}
```

`limit` 可选，默认 20，最大 50。

成功：

```json
{
  "ok": true,
  "data": {
    "count": 1,
    "reminders": [
      {
        "reminder_id": "rm_...",
        "userid": "us_demo_a",
        "wecom_userid": "wx_...",
        "reminder_time": "2026-11-30T19:00:00+08:00",
        "reminder_type": "plan_item",
        "title": "学习提醒：复习第三章",
        "content": "复习第三章 即将开始。",
        "related_object_id": "tk_...",
        "claim_token": "rt_...",
        "lease_expires_at": "2026-11-30T19:05:00+08:00"
      }
    ]
  }
}
```

规则：

- 只领取已到期、`queued`、未到 `next_retry_at`、租约空闲的提醒；
- 领取只设置 `claim_token/claimed_at/lease_expires_at`，不把状态改成 `processing`；
- 默认租约 300 秒；租约过期后允许其他 Worker 重新领取；
- 领取接口不增加重试次数；只有明确的 `failed` 回报才增加。

## 2. 回报发送结果

```http
POST /v1/reminders/{reminder_id}/result
Content-Type: application/json
X-Agent-Secret: ...
```

成功发送：

```json
{
  "claim_token": "rt_...",
  "status": "success",
  "sent_at": "2026-11-30T19:00:03+08:00"
}
```

失败：

```json
{
  "claim_token": "rt_...",
  "status": "failed",
  "error_message": "企业微信发送超时"
}
```

成功返回：

```json
{"ok": true, "data": {"reminder_id": "rm_...", "status": "sent", "duplicate": false}}
```

失败返回：

```json
{
  "ok": true,
  "data": {
    "reminder_id": "rm_...",
    "status": "queued",
    "retry_count": 1,
    "next_retry_at": "2026-11-30T19:01:00+08:00",
    "last_error": "企业微信发送超时"
  }
}
```

达到最大尝试次数后返回 `status: "failed"`，不会再被领取。

## 重试策略

默认最多 4 次失败尝试（即最多 3 次重试）：

| 失败次数 | 下次可领取 |
|---|---|
| 1 | 60 秒后 |
| 2 | 300 秒后 |
| 3 | 900 秒后 |
| 4 | 最终 failed |

环境变量：

- `UNIPULSE_REMINDER_LEASE_SECONDS`，默认 300
- `UNIPULSE_REMINDER_MAX_ATTEMPTS`，默认 4
- `UNIPULSE_REMINDER_CLAIM_LIMIT`，默认 20
- `UNIPULSE_REMINDER_LEAD_MINUTES`，默认 10（计划时间块提前量）

## 幂等与错误

| 情况 | HTTP | code |
|---|---|---|
| claim_token 不匹配 | 409 | `INVALID_CLAIM` |
| 租约过期 | 409 | `CLAIM_EXPIRED` |
| 已成功后再回报失败 | 409 | `REMINDER_ALREADY_SENT` |
| 状态已被其他回报改变 | 409 | `INVALID_REMINDER_STATE` |
| 提醒不存在 | 404 | `REMINDER_NOT_FOUND` |
| 非法 status | 422 | 参数校验 |

同一成功结果重复回报（相同 claim_token）返回成功且 `duplicate: true`，不会重复发送。

## A 的 Worker 循环建议

1. 每 30–60 秒调用 claim；
2. 对每条提醒使用返回的 `wecom_userid` 发送；
3. 成功后立即回报 success；
4. 失败回报 failed，由 B 排重试；
5. 租约过期（`CLAIM_EXPIRED`）不要本地重试，重新 claim；
6. 不要在 A 本地维护 retry_count。
