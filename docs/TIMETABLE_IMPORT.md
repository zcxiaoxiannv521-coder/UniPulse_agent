# 网页课表导入：给 C 的联调说明（2026-12-01）

## 1. 分支与状态

- 分支：`feature/backend-timetable-import`（基于 dev `b850f01`）
- 提交：见交付消息中的 commit SHA
- 解析器：`agent/unipulse/timetable_parser.py`，来自 A 的 `feat/a-backend-api@249a948`，原样复用未改动
- 迁移：新增 `timetable_imports` 表，`python -m database.connection` 自动创建；不改旧表、不删课程

## 2. 启动（B 服务）

```bash
export UNIPULSE_TIME_MODE=demo
export UNIPULSE_DEMO_NOW=2026-11-30T09:00:00+08:00
export UNIPULSE_AUTH_MODE=production
export UNIPULSE_TOKEN_SECRET=<≥32 位，仅 B 端>
export UNIPULSE_AGENT_SECRET=<≥32 位，A/B 同值>
python -m database.connection
python -m demo.seed --reset
python -m uvicorn api.app:app --host 0.0.0.0 --port 8000
```

C 连接：`UNIPULSE_API_BASE=http://<B 主机>:8000`（同机可 127.0.0.1；跨机必须 HTTPS）。

## 3. 身份 Token（不要放群聊/仓库）

网页使用用户 Token（不是 Agent Secret）：

```bash
python -m api.auth --user us_demo_a        # demo 模式直接签发
# 生产模式需 UNIPULSE_AUTH_MODE=production + UNIPULSE_TOKEN_SECRET
```

## 4. 接口契约

### 4.1 预览

`POST /v1/timetables/preview`，`multipart/form-data`：

| 字段 | 说明 |
|---|---|
| `file` | 学校导出的 `.doc`（Flat OPC XML）或同结构 `.docx`，≤20MB |
| `first_week_monday` | 用户填写的第 1 周周一，`YYYY-MM-DD`，必须是周一 |

响应 `{ok:true,data:{...}}`：

```json
{"preview_id":"tt_e511b43ce6cd4b60","status":"ready","can_confirm":true,
 "blocked_reason":"","source_filename":"sample_2026_fall.doc",
 "term_label":"2026学年度第一学期脱敏样例课表","first_week_monday":"2026-09-07",
 "date_from":"2026-09-07","date_to":"2026-12-23",
 "expires_at":"2026-11-30T09:30:00+08:00",
 "summary":{"unique_courses":2,"total_sessions":20,"new_count":20,
            "duplicate_count":0,"conflict_count":0,"missing_location_count":0},
 "rows":[{"course":"数据结构","teacher":"李老师","location":"教室A","week":1,
          "weekday":1,"start_at":"2026-09-07T08:00:00+08:00",
          "end_at":"2026-09-07T09:40:00+08:00","status":"new","reason":""}]}
```

- 统计是**展开后的实际课次**；`unique_courses` 是课程种类数
- `rows[].status`：`new` / `duplicate` / `conflict`
- `location` 缺失时为空串，页面显示「未提供」；`teacher` 缺失同样为空串
- 冲突时 `status=blocked`、`can_confirm=false`、`blocked_reason` 给出原因

### 4.2 确认

`POST /v1/timetables/{preview_id}/confirm`（无请求体）

```json
{"import_id":"tt_...","status":"applied","created_count":20,"skipped_count":0,
 "duplicate":false,"date_from":"2026-09-07","date_to":"2026-12-23",
 "message":"已导入 20 次课，跳过 0 条重复课次。"}
```

- 单事务批量写入；有冲突时 409，不写任何课次
- 重复确认幂等：`duplicate:true`，返回原 counts
- 预览后数据库变化导致新冲突 → 409 `TIMETABLE_CONFLICT_CHANGED`，需重新上传
- 重复课次跳过，不覆盖已有课程

### 4.3 查询（超时恢复）

`GET /v1/timetables/{preview_id}` 返回与预览相同的结构，另含 `applied`。
确认请求超时后**不要重新上传**，先用原 `preview_id` 查：`status=applied` 即已成功。

### 4.4 错误码

| HTTP | code | 页面提示 |
|---|---|---|
| 413 | `TIMETABLE_TOO_LARGE` | 文件超过 20MB |
| 422 | `INVALID_FILE` | 只支持学校导出的 .doc/.docx |
| 422 | `INVALID_DATE` | 请选择第 1 周周一 |
| 422 | `INVALID_TIMETABLE` | 解析失败，确认是学校导出的课表 |
| 422 | `TIMETABLE_TERM_MISMATCH` | 文件学期与所选周一不符 |
| 404 | `TIMETABLE_NOT_FOUND` | 草稿不存在或不属于当前用户 |
| 409 | `TIMETABLE_EXPIRED` | 草稿过期，重新上传 |
| 409 | `TIMETABLE_HAS_CONFLICTS` | 仍有冲突，不能导入 |
| 409 | `TIMETABLE_CONFLICT_CHANGED` | 预览后数据变化，重新上传 |
| 503 | `PARSER_NOT_AVAILABLE` | 后端未部署解析器 |

**没有取消接口**：未确认草稿 30 分钟自动过期，页面放弃即可。

## 5. 脱敏样例与预期

仓库内：

- `demo/timetable_samples/sample_2026_fall.doc`（合成脱敏文件，无个人信息）
- `demo/timetable_samples/expected_preview.json`

预期：第 1 周周一 `2026-09-07` 时，`total_sessions=20`、`new_count=20`、
`date_from=2026-09-07`、`date_to=2026-12-23`；确认后 `created_count=20`。

## 6. 确认后刷新

重新 `GET /v1/workspace`，`classes[]` 会包含新课次（含 `teacher`）。
`/v1/workspace` 不限制日期范围，导入的全部课次都能读到。

## 7. 隔离

所有接口使用 Bearer Token；不能传 `user_id`。别人的草稿查询/确认均 404。
