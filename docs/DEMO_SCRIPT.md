# UniPulse 演示脚本与干净环境运行手册

> **更新：** 2026-12-01
> **适用：** 答辩演示、录屏、队友复现
> **原则：** 每一步都有可观察的输出；不依赖开发者本机残留数据；不伪造企微接入

---

## 1. 演示前提

| 项 | 要求 |
|---|---|
| Python | 3.11+（本机为 3.14） |
| 依赖 | `pip install -r requirements.txt -r web/requirements.txt` |
| 时间模式 | 必须 `UNIPULSE_TIME_MODE=demo` |
| 演示数据 | `python -m demo.seed`（可 `--reset` 重置） |
| 身份 | 演示 Token：`python -m api.auth --user us_demo_a` |

> 演示数据锚定 **2026-11-30 09:00 +08:00**。
> 真实日期超过 2026-12-04 后，**不要用 real 模式跑演示数据**（会返回 `EXAM_IN_PAST`）。

---

## 2. 干净环境启动（按顺序）

```bash
# 0) 进入仓库、建环境（只第一次）
cd UniPulse_agent
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt -r web/requirements.txt

# 1) 固定演示时钟
export UNIPULSE_TIME_MODE=demo
export UNIPULSE_DEMO_NOW="2026-11-30T09:00:00+08:00"
export UNIPULSE_TIMEZONE=Asia/Shanghai

# 2) 初始化数据库（会自动迁移旧结构）
python -m database.connection

# 3) 写入演示数据（可重复执行；--reset 清空后重建）
python -m demo.seed

# 4) 启动后端（保持这个终端）
python -m uvicorn api.app:app --host 0.0.0.0 --port 8000

# 5) 新终端：签发演示 Token
source .venv/bin/activate
python -m api.auth --user us_demo_a
# 输出形如 Token：eyJ...（复制下来）

# 6) 新终端：启动网页（API 模式）
export UNIPULSE_API_BASE=http://127.0.0.1:8000
export UNIPULSE_LOCAL_TEST=1
export UNIPULSE_API_TOKEN="<上一步的 Token>"
streamlit run web/app.py
```

**健康检查：**

```bash
curl -s http://127.0.0.1:8000/health
# {"status":"ok",...,"time_mode":"demo"}
```

---

## 3. 重置演示数据

```bash
# 保留结构，只重建演示数据
python -m demo.seed --reset

# 期望输出
# ✅ 演示数据已写入：.../data/unipulse.db
#    用户 us_demo_a（林小满）
#    考试：机器学习期末考试 2026-12-04 14:00
#    任务 3 条，计划 1 份，时间块 3 个
#    通知 1 条
```

> 重置会清掉演示用户的预览和确认结果，适合每次演示前执行。

---

## 4. 固定演示流程（约 3 分钟）

场景：**机器学习期末考试从 2026-12-04 14:00 提前到 2026-12-02 14:00**（地点不变，教三 302）。

### 步骤 1：用户发送通知（企微或网页录入）

```
教务通知：机器学习期末考试提前至 12 月 2 日 14:00，地点不变（教三 302）。
```

- 真实企微：A 收到消息后转给 B 的 `POST /v1/notices`
- 备用：网页「录入通知与校对改期」或 curl（见第 5 节）

**期望：** 通知入库，状态「待解析」，`duplicate: false`。

### 步骤 2：Agent 解析并调用匹配

candidate：

```json
{"type":"exam","title":"机器学习期末考试","course":"机器学习",
 "date":"2026-12-02","start_at":"2026-12-02T14:00:00+08:00",
 "location":"教三302","source_excerpt":"…"}
```

**期望：**

```
候选 ex_demo_ml_final
matched_fields: ["title","course","location"]
differences: 日期不一致（12-02 vs 12-04）、时间不一致
needs_user_confirmation: true
```

### 步骤 3：Agent 向用户说明差异

> 「系统里这门考试现在是 12 月 4 日 14:00，通知说改到 12 月 2 日 14:00。需要我先生成调整预览给你确认吗？」

### 步骤 4：生成预览并展示确认编号

`POST /v1/previews`，`event_id` = 候选 ID，`new_start` = `2026-12-02T14:00:00+08:00`，
`expected_version` = workspace 的 `version`，`source_notice_ids` = 通知 ID。

**期望：**

```
预览 pv_xxx，确认码 T01，状态 pending
old 2026-12-04T14:00 → new 2026-12-02T14:00
必做任务无缺口；选做任务「模拟练习」有 80 分钟未排入计划
考试与计划都还没变
```

把 old/new、差异和确认编号 `T01` 一起展示给用户，然后等用户回复。（`T01` 到这一步才出现。）

### 步骤 5：用户确认

`POST /v1/actions/{preview_id}/confirm`，body `{"confirm_code":"T01"}`。

**期望：**

```
已确认，正式计划更新为第 2 版
考试 2026-12-02 14:00（moved，version 2）
计划 v1 superseded、v2 confirmed
```

### 步骤 6：网页刷新

**期望：** 首页「最近考试/截止」显示 12 月 02 日；计划页显示「正式计划 v2 · 已确认」，
`needs_adjustment=false`；来源通知状态「已应用」。

### 步骤 7：重复消息验证

再次发送同一条企微消息（同一 `wecom_msg_id`）。

**期望：** `duplicate: true`，通知总数不变，原文不变。

### 步骤 8：重复确认验证

再次确认同一个预览。

**期望：** `duplicate: true`，「此预览已经确认过，没有重复修改。」，计划版本不变。

### 步骤 9：展示目标变化后的计划状态（可选）

网页「编辑目标」把每日上限改成 45 分钟 → 保存。

**期望：** workspace 的 `plans[0].needs_adjustment=true`；
C 若已接入该字段，显示「计划待调整」；旧计划版本仍是 v2，不被自动改写。

### 步骤 10：展示历史与追溯

```bash
sqlite3 data/unipulse.db "SELECT version,status,goal_version FROM plans ORDER BY version;"
# 1|superseded|1
# 2|confirmed|1
```

---

## 5. 备用演示路径（企微不可用时）

**必须如实说明：这是网页/HTTP 演示，不是企微真实接入。**

```bash
TOKEN="<python -m api.auth --user us_demo_a 的输出>"

# 1. 保存通知
curl -s -X POST http://127.0.0.1:8000/v1/notices \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"text":"教务通知：机器学习期末考试提前至 12 月 2 日 14:00。",
       "wecom_msg_id":"demo-msg-001"}'

# 2. 匹配
curl -s -X POST http://127.0.0.1:8000/v1/notices/match \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"candidate":{"type":"exam","title":"机器学习期末考试",
       "date":"2026-12-02","start_at":"2026-12-02T14:00:00+08:00"}}'

# 3. 预览（event_id 用上一步 candidates[0].id）
curl -s -X POST http://127.0.0.1:8000/v1/previews \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"event_id":"ex_demo_ml_final","new_start":"2026-12-02T14:00:00+08:00",
       "expected_version":1}'

# 4. 确认（preview_id / confirm_code 用上一步返回值）
curl -s -X POST http://127.0.0.1:8000/v1/actions/<preview_id>/confirm \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"confirm_code":"T01"}'

# 5. 看板
curl -s http://127.0.0.1:8000/v1/workspace -H "Authorization: Bearer $TOKEN"
```

**备用材料：** 提前录一段 3 分钟屏幕录像，覆盖步骤 1–6；现场网络故障时直接播放。

---

## 6. 常见启动失败

| 现象 | 原因 | 处理 |
|---|---|---|
| `ClockConfigError: UNIPULSE_TIME_MODE=... 无效` | 拼写错误 | 只允许 `real` 或 `demo` |
| `ClockConfigError: 必须带时区` | `UNIPULSE_DEMO_NOW` 没写 `+08:00` | 补时区 |
| `AuthConfigError: 正式模式必须设置 UNIPULSE_TOKEN_SECRET` | production 缺密钥 | 设 ≥32 位随机值，或演示用 demo 模式 |
| 启动报 `address already in use` | 端口占用 | `lsof -ti tcp:8000 \| xargs kill` 后重试 |
| 网页显示「无法连接后端」 | 后端未启动/地址错 | 先 `curl /health`，再检查 `UNIPULSE_API_BASE` |
| 网页 401 | Token 过期（默认 2 小时） | 重新 `python -m api.auth` 并重启网页 |
| 课表为空 | 时间模式不是 demo | `export UNIPULSE_TIME_MODE=demo` 后重启后端与网页 |
| `EXAM_IN_PAST` | real 模式 + 演示数据过期 | 切回 demo 模式 |
| 预览确认 409 | 计划/目标版本变了 | 重新生成预览 |

---

## 7. 验收前自查清单

- [ ] `python -m services.clock` 显示 `mode=demo`、时间 `2026-11-30`
- [ ] `curl /health` 返回 `time_mode: "demo"`
- [ ] `python -m demo.seed --reset` 成功
- [ ] 网页首页能看到 3 个任务、考试 12-04、计划 v1
- [ ] 粘贴通知 → 匹配差异正确 → 预览 → 确认 → 看板变成 12-02 / v2
- [ ] 重复消息与重复确认都是幂等
- [ ] 目标改动后 `needs_adjustment` 变 true（如演示该段）
- [ ] 备用录像可播放
