# A/B 后端接口契约（Agent 调用后端）

> **依据：** `feature/backend` `f86c280`；2026-11-30 整合至 `dev`，保留 `810d0db` 的 C 网页成果。
> **核对日期：** 2026-11-30（整合核对）
> **原则：** 本文只写代码里**真实存在**的函数与路由。规划中或未实现的能力统一放在第 9 节，
> 不在第 2–3 节冒充契约。

---

## 0. 结论先行

| 场景 | 现在能不能跑 | 原因 |
|---|---|---|
| 保存通知原文 | ✅ 可以 | `POST /v1/notices` |
| 读课程/考试/任务/计划/目标/待确认 | ✅ 可以 | `GET /v1/workspace`、`GET /api/v1/*` |
| 生成考试改期预览 | ✅ 可以 | `POST /v1/previews` |
| 用户确认后写正式计划 | ✅ 可以 | `POST /v1/actions/{id}/confirm` |
| 取消预览 | ✅ 可以 | `POST /v1/actions/{id}/cancel` |
| 任务进度 / 实际用时 | ✅ 可以 | `POST /v1/tasks/{id}/progress`、`/time` |
| 保存目标 / 录入课表 | ✅ 可以 | `POST /v1/goals`、`/v1/classes` |
| **通知解析（提取日期/考试/课程）** | ❌ 会失败 | B 没有解析实现，属 A 职责 |
| **通知与已有考试/课程匹配** | ✅ 可以 | `POST /v1/notices/match`（只读，返回候选） |
| **按 `wecom_msg_id` 去重** | ✅ 可以 | `save_notice(..., wecom_msg_id=...)`，返回 `duplicate` |
| **确认后查看通知状态** | ✅ 可以 | workspace 由预览派生：待解析/待确认/已应用/已取消/已过期 |
| **`/v1/agent/messages`** | ❌ 404 | A 主责，尚未实现 |
| **把 A 本地 task_store 当作正式任务** | ❌ 不成立 | B 的正式任务在 `tasks` 表，两者未同步 |

---

## 1. 身份传递

### 1.1 HTTP 方式（推荐给 A）

```http
Authorization: Bearer <token>
```

也支持 `?token=<token>`（手机点链接场景）。

Token 由 B 签发：

```bash
python -m api.auth --user us_demo_a          # 演示模式
# 正式模式需先设置 UNIPULSE_AUTH_MODE=production 与 UNIPULSE_TOKEN_SECRET
```

### 1.2 服务层直调（A 在 `agent/` 内直接 import）

```python
from services import notices, preview, queries, workspace, tasks, goals, classes
```

函数的第一个参数 `user_id` **必须**来自企微回调的可信身份，不能从消息文本或模型输出里取。

### 1.3 安全约束

- 请求体里的 `user_id` 一律忽略（`/v1/goals`、`/v1/classes` 有专门测试）
- 所有查询都带 `WHERE user_id = ?`
- 别人的考试/预览/任务 → 404，不泄露是否存在

---

## 2. Agent 可调用工具清单

| 工具 | 后端函数 | HTTP 路由 | 输入 | 返回 | 真实可用 |
|---|---|---|---|---|---|
| 保存通知 | `notices.save_notice` | `POST /v1/notices` | `{text, wecom_msg_id?, expected_version?}` | `{id, text, status, channel, received_at, duplicate, message}` | ✅ |
| 候选匹配 | `notices.match_notice` | `POST /v1/notices/match` | `{candidate:{type,title?,course?,date?,start_at?,end_at?,location?,source_excerpt?}}` | `{type, candidates, missing_fields, ambiguous, needs_user_confirmation}` | ✅ |
| 读取通知 | `notices.get_notice` | 无 HTTP | `user_id, notice_id` | `{id, text, status, channel, received_at, published_at}` 或 `None` | ✅ 仅服务层 |
| 工作台 | `workspace.build_workspace` | `GET /v1/workspace` | — | 17 个键（见 3.2） | ✅ |
| 上下文 | `queries.get_context` | 无 HTTP | `user_id, date_from?, date_to?` | 13 个键（见 3.3） | ✅ 仅服务层 |
| 课表 | `queries.get_courses` | `GET /api/v1/courses` | `from?`, `to?` | `{date_from, date_to, items}` | ✅ |
| 考试 | `queries.get_exams` | `GET /api/v1/exams` | — | `{items}` | ✅ |
| 任务 | `queries.get_tasks` | `GET /api/v1/tasks` | `status?` | `{items}` | ✅ |
| 当前计划 | `queries.get_current_plan` | `GET /api/v1/plans/current` | — | `{plan, items}` | ✅ |
| 排程预演 | `scheduler.generate_schedule` | 无 HTTP | `user_id, exam_id` | 排程结果（含缺口） | ✅ 仅服务层 |
| 改期预览 | `preview.create_exam_change_preview` | `POST /v1/previews` | `{event_id, new_start, expected_version?, source_notice_ids?}` | 预览详情 | ✅ |
| 重排预览 | `preview.create_preview` | 无 HTTP | `user_id, exam_id` | 预览详情 | ✅ 仅服务层 |
| 预览详情 | `preview.get_preview` | `GET /v1/previews/{id}` | `preview_id` | 14 个键（见 3.5） | ✅ |
| 确认 | `preview.confirm_preview` | `POST /v1/actions/{id}/confirm` | `{confirm_code, expected_version?}` | `{ok, duplicate, preview_id, applied, reminders, verified_at}` | ✅ |
| 取消 | `preview.cancel_preview` | `POST /v1/actions/{id}/cancel` | `{}` | `{message, preview}`（preview.status=cancelled） | ✅ |
| 创建任务 | `tasks.create_task` | `POST /v1/tasks` | `{title, detail?, due_at?, estimated_minutes?, remaining_minutes?, priority?, is_optional?, splittable?, goal_id?, source?}` | `{task, scheduling, message}` | ✅ |
| 删除任务 | `tasks.delete_task` | `DELETE /v1/tasks/{id}` | — | `{task_id, deleted, already_deleted, message}` | ✅ |
| 任务进度 | `tasks.record_progress` | `POST /v1/tasks/{id}/progress` | `{payload:{status, remaining_minutes?, actual_minutes?, feedback?}}` | `{task, actual_minutes, message}` | ✅ |
| 实际用时 | `tasks.record_time` | `POST /v1/tasks/{id}/time` | `{actual_minutes}` | `{task, actual_minutes, message}` | ✅ |
| 保存目标 | `goals.save_goal` | `POST /v1/goals` | `{payload:{title, event_id, daily_max_minutes, scope?, availability?}}` | `{goal, created, message}` | ✅ |
| 录入课表 | `classes.add_class` | `POST /v1/classes` | `{payload:{course, start_at, end_at, location?}}` | `{class, course_id, session_id, message}` | ✅ |
| Agent 对话 | — | `POST /v1/agent/messages` | — | — | ❌（A 主责） |

---

## 3. 关键接口细节

### 3.1 保存通知

```http
POST /v1/notices
Authorization: Bearer <token>
{"text": "教务通知：机器学习期末考试提前至 12 月 2 日 14:00。", "expected_version": 1}
```

返回（实测）：

```json
{
  "ok": true,
  "data": {
    "id": "nt_d3085199d20e",
    "text": "教务通知：机器学习期末考试提前至 12 月 2 日 14:00，复习范围不变。",
    "status": "待解析",
    "channel": "未标注",
    "received_at": "2026-11-30T09:00:00+08:00",
    "published_at": null,
    "message": "原文已保存，等待后续处理。"
  }
}
```

- 只保存原文，**不做任何解析**
- `status` 落库是 `parsed`，展示时映射成「待解析」（`parse_json` 为空）
- **去重（2026-11-29 起）**：传 `wecom_msg_id` 时按 `(user_id, wecom_msg_id)` 唯一；
  重复提交返回原记录且 `duplicate: true`，不覆盖原文、不更新时间/状态；
  不同用户的相同消息 ID 互不影响；并发由唯一索引保证只有一条

### 3.2 工作台（一次拿全量）

`GET /v1/workspace` 返回 17 个顶层键：

```
activity, availability, classes, events, generated_at, goals, notices,
pending, plans, preferences, profile, reminders, schema_version,
study_blocks, tasks, time_mode, version
```

- `version`：工作台版本（每次确认计划 +1），前端用它判断冲突
- `pending`：待确认预览，含 `id`、`confirm_code`、`status`、`expires_at`、`expected_version`
- `plans[]`：`goal_version`、`active_goal_version`、`needs_adjustment`（目标变了要重新生成计划）
- `notices[]`：`status` 为 待解析/待确认/已应用/已取消/已过期，`preview_ids` 为关联预览
- `events`：考试（`id/title/start_at/location/version`）
- `classes`：具体日期课次（`id/course/start_at/end_at/location`）
- `goals`：目标（`id/title/event_id/daily_max_minutes/scope/availability/version`）

### 3.3 上下文（A 直调更合适）

```python
queries.get_context(user_id, date_from=None, date_to=None)
```

顶层键（实测）：

```
as_of, data_version, exams, goals, missing, plan, plan_items,
preferences, range, sessions, tasks, time_mode, user
```

`missing` 表达"数据不全"，例如 `NO_CLASS_DATA_IN_RANGE`、`NO_ACTIVE_GOAL`。A 应提示补全，
而不是当成"没有课"。

### 3.4 生成改期预览

```http
POST /v1/previews
{"event_id": "ex_demo_ml_final",
 "new_start": "2026-12-02T14:00:00+08:00",
 "expected_version": 1,
 "source_notice_ids": ["nt_..."]}
```

要点：

- `new_start` 必须带时区，且晚于当前业务时间
- 考试时间没变化 → 409 `EXAM_TIME_UNCHANGED`
- 考试在时间上已结束 → 409 `EXAM_IN_PAST`
- `source_notice_ids` 必须是当前用户的通知，否则 404
- 生成的是**草稿**，不改考试、不改计划

### 3.5 预览详情

`GET /v1/previews/{id}` 返回（实测）：

```json
{
  "id": "pv_58c18574156d",
  "kind": "exam_change",
  "status": "pending",
  "confirm_code": "T01",
  "expires_at": "2026-11-30T09:30:00+08:00",
  "expected_version": 1,
  "event_id": "ex_demo_ml_final",
  "event_version": 1,
  "old": "2026-12-04T14:00:00+08:00",
  "new": "2026-12-02T14:00:00+08:00",
  "capacity": {
    "required_minutes": 230,
    "kept_minutes": 150,
    "unplaced_minutes": 80,
    "basis": "基于当前正式计划中的可移动时间块计算；没有寻找计划之外的空档，也不是全局最优排程。"
  },
  "changes": [
    {"label": "考试时间", "before": "2026-12-04T14:00:00+08:00", "after": "2026-12-02T14:00:00+08:00"},
    {"label": "移出：模拟练习", "before": "12-02 15:00–16:20", "after": "不再安排"}
  ],
  "preserved": ["未受影响"],
  "source_notice_ids": ["nt_..."]
}
```

Agent 向用户解释时，应直接引用 `capacity.unplaced_minutes` 与 `changes`，
**不要**把"排程成功"说成"计划已确认"。

### 3.6 确认

```http
POST /v1/actions/{preview_id}/confirm
{"confirm_code": "T01", "expected_version": 1}
```

返回（实测）：

```json
{
  "ok": true,
  "data": {
    "ok": true,
    "duplicate": false,
    "preview_id": "pv_58c18574156d",
    "applied": {
      "plan_id": "pl_2cacf8854cdf",
      "plan_version": 2,
      "plan_status": "confirmed",
      "items_written": 2,
      "removed": [...], "kept": [...], "added": [],
      "exam": {"exam_id": "ex_demo_ml_final", "old_start_at": "...", "new_start_at": "...", "exam_version": 2},
      "confirmed_at": "2026-11-30T09:00:00+08:00"
    },
    "reminders": {"cancelled": 0, "queued": 0},
    "verified_at": "2026-11-30T09:00:00+08:00",
    "message": "已确认，正式计划更新为第 2 版。"
  }
}
```

重复确认：`duplicate: true`，`message` 为「此预览已经确认过，没有重复修改。」，
不会新增计划、不会递增版本。

### 3.10 候选匹配（只读）

```http
POST /v1/notices/match
{"candidate": {"type": "exam", "title": "机器学习期末考试", "date": "2026-12-02",
               "start_at": "2026-12-02T14:00:00+08:00",
               "source_excerpt": "考试提前至 12 月 2 日 14:00"}}
```

返回（实测，改期场景：通知写 12-02、记录是 12-04）：

```json
{"ok": true, "data": {
  "type": "exam",
  "candidates": [
    {"id": "ex_demo_ml_final", "type": "exam", "title": "机器学习期末考试",
     "date": "2026-12-04", "start_at": "2026-12-04T14:00:00+08:00",
     "location": "教三 302",
     "matched_fields": ["title", "course", "location"],
     "differences": [
       "日期不一致：通知 2026-12-02，记录 2026-12-04",
       "时间不一致：通知 2026-12-02T14:00:00+08:00，记录 2026-12-04T14:00:00+08:00"
     ],
     "reason": "匹配：title、course、location；差异：日期不一致：……；时间不一致：……"}
  ],
  "missing_fields": [],
  "ambiguous": false,
  "needs_user_confirmation": true
}}
```

**业务对象 ID：** 在 `candidates[i].id`；顶层没有 `candidate_id`。A 选好候选后，
用该 `id` 作为 `POST /v1/previews` 的 `event_id`。多候选/空候选/缺字段时必须追问用户。

匹配规则（可解释，无置信度评分）：

| 类型 | 参与字段 | 命中条件 |
|---|---|---|
| exam | title/course、date、start_at、location | 标题/课程名匹配，或日期匹配；时间/地点只作为佐证与差异说明 |
| class | course、date、start_at、end_at、location | 给日期 → 只保留当天课次；不给日期 → 靠课程名 |
| task | title、course（课程或目标/考试名） | 标题或课程名匹配 |
| unknown | — | 返回 `missing_fields: ["type"]`，不猜 |

- `differences` 会给出具体冲突（日期/时间/地点），例如「时间不一致：通知 09:00，记录 14:00」
- 多个候选 → `ambiguous: true`，A 必须追问，不能替用户选
- 信息不足 → `missing_fields` 给出缺的字段
- 只读：不改考试、课表、任务、计划、通知（有逐表快照测试）

### 3.7 取消

```http
POST /v1/actions/{preview_id}/cancel
{}
```

只把草稿标记为 `cancelled`，不动正式数据。返回：

```json
{"ok": true, "data": {
  "message": "已取消；考试、任务和计划都没有修改。",
  "preview": {"id": "pv_...", "status": "cancelled", "...": "其余字段同预览详情"}
}}
```

---

## 4. 错误码

HTTP 层统一返回：

```json
{"ok": false, "error": {"code": "...", "message": "..."}}
```

| 错误码 | HTTP | 含义 | Agent 应怎么处理 |
|---|---|---|---|
| `PREVIEW_NOT_FOUND` | 404 | 预览不存在或不属于当前用户 | 告诉用户"没有这条待确认" |
| `PREVIEW_EXPIRED` | 409 | 预览过期 | 重新生成 |
| `PREVIEW_NOT_PENDING` | 409 | 已确认/已取消 | 告知已完成，不要重复提交 |
| `VERSION_CONFLICT` | 409 | 正式计划版本变了 | 重新生成预览 |
| `EXAM_VERSION_CONFLICT` | 409 | 考试被改过 | 重新生成预览 |
| `GOAL_VERSION_CONFLICT` | 409 | 目标被改过 | 重新生成预览 |
| `EXAM_TIME_UNCHANGED` | 409 | 新时间与当前相同 | 告知无需改期 |
| `EXAM_IN_PAST` | 409 | 考试已结束 | 告知无法排程 |
| `EXAM_NOT_FOUND` | 404 | 考试不存在/不属于用户 | 让用户确认是哪场考试 |
| `GOAL_NOT_FOUND` | 404 | 该考试没有 active 目标 | 先录目标 |
| `USER_NOT_FOUND` | 404 | 用户不存在 | 检查身份 |
| `NOTICE_NOT_FOUND` | 404 | 通知不存在/不属于用户 | 提示重新提交通知 |
| `EMPTY_NOTICE` / `NOTICE_TOO_LONG` | 422 | 通知为空/超长 | 让用户补全 |
| `TASK_NOT_FOUND` | 404 | 任务不存在 | 提示任务已删除 |
| `TASK_ALREADY_DONE` | 409 | 已完成任务不能改回未完成 | 告知已完成 |
| `CLASS_TIME_CONFLICT` | 409 | 课表时间冲突 | 用返回的 message 告诉用户冲突对象 |
| `CROSS_DAY_NOT_SUPPORTED` | 422 | 课次跨天 | 拆成两条或让用户改时间 |
| `INVALID_*`（TIME/COURSE/LOCATION/TITLE/TEXT/DAILY_LIMIT/STATUS/...） | 422 | 输入校验失败 | 把 message 转述给用户 |

---

## 5. 用户确认流程

```
用户发通知
  → A 解析（A 的职责）
  → A 调 POST /v1/notices/match；缺字段或多候选时先追问，确认对象与新时间
  → A 调 POST /v1/previews 生成草稿，拿到 preview_id + confirm_code
  → A 回复用户："已生成调整草稿：考试提前到 12-02；必做任务无缺口，选做任务「模拟练习」有 80 分钟未排入计划。回复 T01 确认，或忽略取消。"
  → 用户回 "确认" / "T01" / "好"
  → A 调 POST /v1/actions/{preview_id}/confirm，带 confirm_code
  → B 在单事务里：更新考试、写新计划（version+1）、旧计划 superseded、失效旧提醒
```

关键约束：

- **用户不需要输入 `preview_id`**：A 自己保存 `用户 → 最近一条 pending preview` 的映射
- 用户回复"确认"时，A 必须关联到**唯一一条 pending**；有多条时先追问是哪一条
- `/v1` 的确认接口在请求体没带 `confirm_code` 时会读取预览自身的确认码（兼容 C 的旧调用）；
  **新接入方请显式传 `confirm_code`**
- `/api/v1/previews/{id}/confirm` 是严格版本，**必须**带确认码
- 模型不能决定"直接写正式数据"：B 只提供草稿 + 用户确认后的提交，没有"跳过确认"的接口

---

## 6. 版本校验

| 校验 | 位置 | 行为 |
|---|---|---|
| `base_plan_id` + `base_version` | 确认事务内 | 计划变了 → 409 `VERSION_CONFLICT` |
| `goal_id` + `goal_version`（B8） | 确认事务内 | 目标变了/被停用 → 409 `GOAL_VERSION_CONFLICT` |
| `exam_version` | 改期确认 | 考试被改过 → 409 `EXAM_VERSION_CONFLICT` |
| `expected_version`（请求参数） | 确认前 | 与当前计划版本不一致 → 409 `VERSION_CONFLICT` |
| 预览有效期 | 确认前 + 事务内 | 过期 → 409 `PREVIEW_EXPIRED` |

失败时**不会**写入计划、考试、时间块、提醒（有逐表快照测试）。

---

## 7. 重复请求与幂等

| 场景 | 现状 |
|---|---|
| 重复确认同一预览 | ✅ 幂等：`duplicate: true`，返回首次结果，不重复建计划 |
| 重复生成预览 | ✅ 相同 `base_version + goal_version + diff` 会复用待确认草稿 |
| 同一条企微消息重复投递 | ✅ 传 `wecom_msg_id` 后按用户去重；不传则仍每次新增 |
| 用户重复说"确认" | 第二次调用返回 `duplicate: true`，A 可回"已经确认过了" |

建议 A 侧按 `msg_id` 做本地去重，并把最近一次的 `preview_id` 与 `confirm_code` 存在会话里。

---

## 8. A/B 职责边界

| 事情 | 归属 | 说明 |
|---|---|---|
| 企微收发、签名校验 | A | B 不接触企微 |
| 意图识别、LLM 调用 | A | B 不调用模型 |
| 通知解析（提取日期/科目/考试名） | A | B 只存原文 |
| 通知与考试/课程/任务匹配 | B；A 提供解析候选 | `notices.match_notice` / `POST /v1/notices/match`，只读返回候选；歧义由 A 追问 |
| 可信身份（user_id） | A | 从企微回调取，禁止模型生成 |
| 排程、缺口计算 | B | `services/scheduler.py` |
| 预览生成/确认/取消 | B | 事务、版本校验都在 B |
| 正式数据写入 | B | A 不能直接写库 |
| 网页展示 | C | 同一份数据库 |
| 本地记忆/会话状态 | A | B 不提供记忆服务 |

**必须由 B 执行、不能让模型直接决定的：** 正式计划写入、版本冲突判断、
目标/考试关联校验、时间冲突校验、幂等确认。

---

## 9. 尚未实现的能力（B 侧缺口）

| # | 缺口 | 影响 | 最小新增建议 |
|---|---|---|---|
| 1 | ~~`match_notice` 未实现~~ | 已于 2026-11-29 实现（`POST /v1/notices/match`） | — |
| 2 | ~~通知去重~~ | 已于 2026-11-29 实现（`wecom_msg_id` + 联合唯一索引） | — |
| 3 | 通知状态回写 | 确认后通知仍是"待解析" | 确认事务里把 `source_notice_ids` 标为 `applied` |
| 4 | 无 `GET /v1/notices/{id}` | A 只能通过 workspace 读通知列表 | 加一个只读接口 |
| 5 | `/v1/agent/messages` | 网页对话入口 404 | A 主责 |
| 6 | A 本地 `task_store` 与 B `tasks` 表未同步 | 两边任务不一致 | 以 B 的 `tasks` 为唯一事实源，A 只做展示/映射 |

---

## 10. 真实调用示例（2026-11-29 实测）

### 示例 1：保存通知

```bash
curl -s -X POST http://127.0.0.1:8155/v1/notices \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"text":"教务通知：机器学习期末考试提前至 12 月 2 日 14:00，复习范围不变。","expected_version":1}'
```

```json
{"ok": true, "data": {
  "id": "nt_d3085199d20e",
  "text": "教务通知：机器学习期末考试提前至 12 月 2 日 14:00，复习范围不变。",
  "status": "待解析", "channel": "未标注",
  "received_at": "2026-11-30T09:00:00+08:00",
  "published_at": null, "message": "原文已保存，等待后续处理。"}}
```

### 示例 2：查询考试/课程候选

```bash
curl -s http://127.0.0.1:8155/v1/workspace -H "Authorization: Bearer $TOKEN"
```

```json
{"ok": true, "data": {
  "events": [{"id": "ex_demo_ml_final", "title": "机器学习期末考试",
              "start_at": "2026-12-04T14:00:00+08:00",
              "location": "教三 302", "version": 1, "source": "",
              "source_notice_id": null}],
  "classes": [{"id": "cs_demo_01", "course": "机器学习",
               "start_at": "2026-11-30T10:00:00+08:00",
               "end_at": "2026-11-30T11:30:00+08:00", "location": "教三 302"}],
  "...": "其余 15 个键略"}}
```

> 上面是工作台查询示例。匹配请调用 `POST /v1/notices/match`（详见第 3.10 节），A 负责提供解析候选并处理歧义，不应再将此接口视为未实现。

### 示例 3：预览 → 详情 → 确认

```bash
# 生成
curl -s -X POST http://127.0.0.1:8155/v1/previews \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"event_id":"ex_demo_ml_final","new_start":"2026-12-02T14:00:00+08:00",
       "expected_version":1,"source_notice_ids":["nt_d3085199d20e"]}'
# { "id": "pv_58c18574156d", "confirm_code": "T01", ... }

# 确认
curl -s -X POST http://127.0.0.1:8155/v1/actions/pv_58c18574156d/confirm \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"confirm_code":"T01"}'
```

确认结果：计划 `v1 → v2`，考试 `12-04 14:00 → 12-02 14:00`，
`移出：模拟练习`，`kept` 两条，`duplicate: false`。

---

## 11. 现在接入会怎样（逐流程）

| 流程 | 结果 | 失败点 |
|---|---|---|
| 用户贴通知 → 存库（含去重） | ✅ 能跑 | 传 `wecom_msg_id` 即可 |
| 用户问"我最近有什么安排" | ✅ 能跑 | 用 `get_context` / `workspace` |
| 通知 → 识别是哪场考试 | ⚠️ 一半 | A 负责解析，B 负责匹配（`/v1/notices/match`）；A 必须自己决定解析质量 |
| 通知 → 生成改期预览 | ✅ 能跑（前提是 A 已确定 `event_id` 与新时间） | 依赖上一步 |
| 用户回"确认" → 写正式计划 | ✅ 能跑 | 必须带 `confirm_code`；A 要自己关联到唯一 pending |
| 重复消息 / 重复确认 | ✅ | 确认幂等 ✅；通知去重 ✅（需传 `wecom_msg_id`） |
| 确认后回看通知 | ⚠️ 部分 | 通知状态不会变成「已应用」 |
| 网页对话入口 | ❌ 404 | `/v1/agent/messages` 未实现 |

**整合结论（2026-11-30）：** 后端已具备“保存通知并去重 → 匹配结构化候选 → 生成预览 → 用户确认 → 写正式计划”的能力。A 仍需完成自然语言解析、追问、企微收发、可信身份绑定、会话与工具调度、网页 Agent 对话入口；最后由团队完成端到端联调。匹配接口可用不等于 Agent 已接通。


---

## 12. 计划有效性与通知状态（2026-12-01）

### 12.1 目标变化后计划是否还有效

workspace 的 `plans[0]` 新增：

```json
{"goal_version": 1, "active_goal_version": 2, "needs_adjustment": true}
```

A 的规则：

- `needs_adjustment == true` → 告诉用户「目标改了，当前计划需要重新生成」，不要继续按旧计划执行
- 是否重新生成由用户决定；B 不会自动改计划
- 旧计划仍可追溯（`plans` 表保留 superseded 版本）

### 12.2 通知处理状态

`GET /v1/workspace` 的 `notices[i].status`：

| 状态 | 含义 | A 应怎么处理 |
|---|---|---|
| 待解析 | 只保存了原文 | 解析 → 匹配 → 生成预览 |
| 待确认 | 有 pending 预览 | 提醒用户回复确认码 |
| 已应用 | 已确认并写入计划 | 不要再重复生成相同预览 |
| 已取消 | 用户取消了草稿 | 可以重新生成 |
| 已过期 | 预览超时 | 重新生成 |

`preview_ids` 给出关联的全部预览，A 可用它做会话恢复；通知表本身的状态不被改写。


---

## 13. 任务字段映射（A → B）

| A 字段（本地 task_store） | B 字段 | 状态 | 处理建议 |
|---|---|---|---|
| title | `tasks.title` | ✅ 已统一 | 去空白，≤120 字 |
| due_at | `tasks.due_at` | ✅ 已统一 | `YYYY-MM-DD` 或带时区 ISO |
| notes | `tasks.detail` | ✅ 已统一 | ≤2000 字 |
| event_at（活动时间） | 无独立列 | ⚠️ 仅 A 保存 | A 写入 `detail`（如「活动时间：…」），不要静默丢弃 |
| deadlines[]（多个截止点） | 只有单个 `due_at` | ⚠️ 仅 A 保存 | **不要压缩成一个截止**：每个截止点建一条子任务，或完整写入 `detail` 并说明 |
| deadlines[].condition | 无 | ⚠️ 仅 A 保存 | 写入 `detail`（如「仅南校乘车同学」） |
| source_text（通知原文） | `notifications.raw_text` | ⚠️ 未接 | 先 `POST /v1/notices` 保存原文；任务只引用通知 ID 或摘要 |
| status | `tasks.status` | ✅ 创建为 `todo`，之后用进度接口 | 不要直接改状态 |
| priority / estimated / remaining / flags | 同名 | ✅ 已统一 | — |

### goal 关联与排程资格

- 不传 `goal_id`：B 按 active goal 数量决定（1 个自动关联；0/多个不关联）
- 返回 `scheduling.eligible` 明确任务是否可进入排程；**A 不要在 eligible=false 时告诉用户“已排入计划”**
- 显式传入已停用目标时仍保存，但 `eligible=false`（`GOAL_NOT_ACTIVE`）

### 软删除规则

- 任务若已出现在**当前 confirmed 计划**的未来时间块中，删除返回 `409 TASK_IN_PLAN`；
  A 应回复“该任务已排入计划，请先完成或重新生成计划”，不要擅自绕过
- 只有历史块（旧计划/已过去）时允许删除；历史计划块与用时记录保留

**原则：** B 暂不支持的字段（event_at、多截止、condition）必须由 A 显式放进 `detail` 或拆任务，
**不能让它们消失**；B 不为了映射而重构排程器。

## 14. 企微身份映射（2026-12-01 已实现）

现状：`users.wecom_userid TEXT UNIQUE` 列已存在，但没有任何代码写入或反查；
A 目前用 `[bot_id, sender.userid]` 作本地 scope，与 B 的 `users.id` 完全无关。

### 14.1 绑定（由 B 运维执行，不开放 HTTP）

- 只允许服务端命令行/管理脚本绑定：`python -m api.auth --bind-wecom <wecom_userid> --user <user_id>`
  （本轮未实现，仅设计）
- 执行者必须能在服务器上运行命令（即 B 的部署者），不经过任何公开接口
- `wecom_userid` 唯一：一个企微用户只能绑一个 B 用户；重复绑定需先解绑
- 解绑同样是运维操作；**不存在**“用户自称企微 ID 就能绑定”的路径
- 禁止由 LLM 输出或聊天内容决定 `user_id`

### 14.2 A 获取可信身份

推荐（未实现）：A 配置服务端凭证 `UNIPULSE_AGENT_SECRET`，调用
`POST /v1/agent/identity {wecom_userid}` → 返回 `{user_id}`（或短期 Token）。
- 该接口只接受服务端密钥，不对普通用户开放
- 查不到绑定时返回 404 `USER_NOT_BOUND`，A 回复“请联系管理员绑定”
- 备选（仅演示）：运维预先为每个用户签发 Token，配置到 A；Token 过期需重签

### 14.3 风险

- 若把绑定做成公开接口，任何知道他人企微 ID 的人都能占用其数据（**禁止**）
- 若 A 用模型生成 `user_id`，会越权（**禁止**）
- 服务端密钥必须只存在环境变量，不进入仓库/日志


### 14.4 换取身份的接口契约（已实现）

```http
POST /v1/agent/identity
X-Agent-Secret: <服务的 AGENT_SECRET>
{"wecom_userid": "zhangsan"}
```

成功：`{"ok": true, "data": {"user_id": "us_...", "token": "<短期 Token>", "expires_in": 900}}`
未绑定：`404 USER_NOT_BOUND`
密钥错误：`401 INVALID_AGENT_SECRET`

安全设计：

1. `UNIPULSE_AGENT_SECRET` ≥32 位随机值，只存 B 与 A 的环境变量；请求头比较使用常量时间比较
2. B 只按 `wecom_userid` 查 `users.wecom_userid`，请求体**不接受** `user_id`
3. 返回**短期 Token**（建议 15 分钟，`create_token(ttl_minutes=15)`），而不是裸 `user_id`；
   Token 带 `mode` 与 `uid`，沿用现有 HMAC 校验
4. 过期：Token 自然过期；A 每次会话最多换一次，失败重新换
5. 撤销：删除/清空该用户的 `wecom_userid`，或轮换 `AGENT_SECRET`（同时轮换即全部失效）
6. 重放：接口是幂等的“换取”，不修改任何状态；生产建议加 `timestamp + nonce` 并拒绝超过 60 秒的请求
7. 绑定只能由 B 运维执行；不提供任何公开绑定接口，模型/用户输入不能决定身份
8. 实现状态：已实现（端点 + CLI + 17 项测试），不改现有认证结构

### 14.5 A 的实际调用方式

```python
# 启动配置（A 侧环境变量）
# UNIPULSE_BASE_URL=http://<B 主机>:8000
# UNIPULSE_AGENT_SECRET=<与 B 一致，≥32 位>

def token_for(wecom_userid: str) -> str:
    # 每条消息取一次；缓存到 expires_in 前 1 分钟
    resp = requests.post(
        f"{BASE}/v1/agent/identity",
        headers={"X-Agent-Secret": AGENT_SECRET},
        json={"wecom_userid": wecom_userid},
        timeout=5,
    )
    if resp.status_code == 404:
        raise NotBound("该企微用户尚未绑定系统账号")
    if resp.status_code == 401:
        raise ConfigError("Agent 服务密钥不正确")
    data = resp.json()["data"]
    return data["token"]
```

注意：

- 请求体只放 `wecom_userid`；**不要**放 `user_id`
- Token 15 分钟过期；过期后重新换取，不要长期缓存
- 401/503 属于配置问题，不要重试轰炸；404 提示用户联系管理员
- 换取到 Token 后，所有 `/v1/*` 调用都带 `Authorization: Bearer <token>`


### 14.6 工作台任务字段（A 查询用）

A 回答“我的待办”时，应直接读 `GET /v1/workspace` 的 `tasks[]`，不要用本地库：

- `detail`：备注（A 的多截止/条件/活动时间只能写进这里）
- `due_at`：原样；日期型截止不代表当天 00:00
- `remaining_minutes` / `actual_minutes`：进度与累计用时
- `scheduling.eligible`：是否进入排程；`reason` 为 `NO_GOAL`/`GOAL_NOT_ACTIVE`/`NO_REMAINING`/`DONE` 时
  不要说“已排入计划”
- 已完成任务：`status=done`，`scheduling.reason=DONE`


## 15. 网页课表导入（B 新增，给 C/网页用）

- `POST /v1/timetables/preview`：multipart（`file` + `first_week_monday`），只生成草稿
- `POST /v1/timetables/{id}/confirm`：单事务批量写入 `courses/class_sessions`，幂等
- `GET /v1/timetables/{id}`：草稿/结果查询
- 解析由 A 的 `agent/unipulse/timetable_parser.py` 提供（`parse_timetable` + `expand_rules`），
  B 不重复实现；该文件未部署时返回 503 `PARSER_NOT_AVAILABLE`
- 导入后 `GET /v1/workspace` 的 `classes[]` 立即可见；A/C 读同一份数据
