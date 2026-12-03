# UniPulse 云部署说明（Render + Streamlit Cloud）

> 本文只写配置步骤与变量名，不含任何真实密钥。
> 未实际部署过，不能把本文当作部署成功证明。

## 0. 架构

```text
手机企微 / 浏览器
   ├─ C: Streamlit Community Cloud (HTTPS)
   └─ A: 企微 Agent 机器人
            │
            ▼ HTTPS
        B: Render FastAPI
            │
            ▼
        /var/data/unipulse.db (Persistent Disk)
```

A、C 必须连接**同一个 B**；C 只读 B，不保存业务数据库。

## 1. B：Render Web Service

1. 新建 Web Service，连接 GitHub 仓库；
2. Runtime 选 Python；
3. Build Command：

```bash
pip install -r requirements.txt
```

4. Start Command：

```bash
uvicorn api.app:app --host 0.0.0.0 --port $PORT
```

5. Health Check Path：`/health`；
6. 实例数保持 **1**，不要开多 worker（SQLite 不适合并发写）。

## 2. Persistent Disk

1. 在 Render 服务中 Add Disk；
2. Name：`unipulse-data`；
3. Mount Path：`/var/data`；
4. Size：1GB 起（按需）；
5. **Persistent Disk 需要付费实例**，免费 Web Service 的磁盘是临时的，重启/重新部署会丢数据。

## 3. B 环境变量

| 变量 | 用途 |
|---|---|
| `UNIPULSE_AUTH_MODE=production` | 正式 Token 模式 |
| `UNIPULSE_TOKEN_SECRET` | 用户 Token 签名（≥32 位，Render Secret） |
| `UNIPULSE_AGENT_SECRET` | A 换 Token 的服务密钥（≥32 位，Render Secret） |
| `UNIPULSE_DB_PATH=/var/data/unipulse.db` | SQLite 持久化路径 |
| `UNIPULSE_TIME_MODE=real` | 正式时钟；演示用 `demo` |
| `UNIPULSE_TIMEZONE=Asia/Shanghai` | 时区 |
| `UNIPULSE_PREVIEW_TTL_MINUTES` | 可选，改期预览有效期（默认 30） |
| `UNIPULSE_DASHBOARD_TOKEN_TTL_MINUTES` | 可选，用户 Token 有效期（默认 120） |

**不要**把真实密钥写进 `render.yaml` 或仓库；在 Render Dashboard 里填。

首次启动后，用 Render Shell 初始化测试数据/绑定身份：

```bash
python -m demo.seed            # 仅演示数据
python -m scripts.bind_wecom --wecom-userid <测试userid> --user-id <测试用户> --db /var/data/unipulse.db
```

> 不要把 `demo.seed --reset` 用在正式数据上。

## 4. C：Streamlit Community Cloud

1. 新建 App，仓库同上；
2. Main file path：`web/app.py`；
3. **Requirements file**：填写 `web/requirements.txt`（不要用根目录的 B 依赖，里面没有 streamlit）；
4. Python 版本按 Cloud 默认即可。

## 5. C 的 Secrets

在 Streamlit Cloud 的 App Secrets 中配置：

```toml
UNIPULSE_API_BASE = "https://<render-service>.onrender.com"
```

C 读取顺序：**环境变量 → st.secrets → 默认值**；缺少配置时页面提示提供凭据，不会崩溃。

**禁止**在公开 Cloud 上配置：

- `UNIPULSE_LOCAL_TEST`
- `UNIPULSE_API_TOKEN`

否则所有访客会共享同一个用户身份，造成跨用户数据泄露。

## 6. A：企微机器人

```ini
UNIPULSE_BASE_URL=https://<render-service>.onrender.com
UNIPULSE_DASHBOARD_BASE_URL=https://<streamlit-app>.streamlit.app
UNIPULSE_AGENT_SECRET=<与 B 相同>
```

- `UNIPULSE_BASE_URL` 必须是 HTTPS（A 的客户端拒绝远程 HTTP）；
- 机器人只需改地址，不需要改代码；
- 机器人重启后生效。

## 7. 健康检查与数据库位置

```bash
curl https://<render-service>.onrender.com/health
```

返回 JSON 中 `database` 应为 `/var/data/unipulse.db`，`database_exists` 为 `true`。

## 8. 重启后数据验证

1. 在网页创建/导入一条测试课程或任务；
2. Render Dashboard 选择 **Restart Service**；
3. 重新打开网页/调用 `/v1/workspace`；
4. 数据仍存在 → 持久化磁盘生效；
5. 若数据丢失，检查 `UNIPULSE_DB_PATH` 是否指向 `/var/data/...`，以及 Disk 是否挂载成功。

## 9. 已知限制

- Render Persistent Disk 需要付费实例；
- SQLite 单实例，不能水平扩容；
- C 的看板链接当前把短时 Token 放在 URL，公网部署时需注意泄露风险；
- 首次部署后没有任何用户数据，需要手动 seed/绑定。

## 10. Render Free 演示初始化（无 Shell）

Render Free Web Service **不提供 Shell、SSH、One-off Jobs 或 Persistent Disk**，
因此不能登录服务器执行：

```bash
python -m demo.seed
python -m scripts.bind_wecom ...
```

本项目提供可选的启动初始化：

| 变量 | 用途 |
|---|---|
| `UNIPULSE_DEMO_BOOTSTRAP_ENABLED=1` | 显式开启（默认关闭） |
| `UNIPULSE_DEMO_WECOM_USERID` | 演示企微 UserID，绑定到 `us_demo_a` |

行为：

1. 服务启动先执行 `init_db()`；
2. 若开关开启且数据库**完全为空**，执行 `demo.seed`（不带 `--reset`）；
3. 把指定企微 UserID 绑定到 `us_demo_a`；
4. 若已有任何用户/考试/任务/计划/课程/通知，**跳过初始化，不覆盖数据**；
5. 初始化失败会让服务启动失败，不会假装成功；
6. 同一数据库用文件锁避免并发初始化。

Render 免费实例重启/休眠/重新部署后 SQLite 数据会丢失，下次启动会重新初始化。
**演示过程中新增的数据不会恢复。**

**禁止**在真实生产用户数据库上开启该开关；正式部署保持
`UNIPULSE_DEMO_BOOTSTRAP_ENABLED=0`。

### 免费 Render 配置示例（不要挂 Disk）

```ini
UNIPULSE_AUTH_MODE=production
UNIPULSE_TOKEN_SECRET=<随机>
UNIPULSE_AGENT_SECRET=<随机，与 A 相同>
UNIPULSE_TIME_MODE=demo
UNIPULSE_DEMO_NOW=2026-11-30T09:00:00+08:00
UNIPULSE_TIMEZONE=Asia/Shanghai
UNIPULSE_LOGIN_CODE_TTL_SECONDS=600
UNIPULSE_DEMO_BOOTSTRAP_ENABLED=1
UNIPULSE_DEMO_WECOM_USERID=<演示企微 userid>
```

不需要 `UNIPULSE_DB_PATH`；使用应用目录内的默认 SQLite。

### 初始化状态与恢复

`demo_bootstrap_state` 表记录：

- `in_progress`：开始 seed / 绑定后尚未完成；
- `complete`：seed 与绑定均成功。

空库判断覆盖全部业务表：

```
users, user_preferences, courses, class_sessions, exams, goals,
tasks, task_logs, plans, plan_items, previews, notifications,
reminders, timetable_imports, dashboard_login_codes, dashboard_sessions
```

`demo_bootstrap_state` 不参与空库判断；出现未知表时 fail-closed，拒绝初始化。

恢复规则：

- 只有 `in_progress` 状态会继续；
- 必须只有 `us_demo_a` 一个用户，且绑定为空或与配置一致；
- 其他用户、其他绑定、演示用户之外的残留数据 → 拒绝恢复；
- 完成后重复启动直接 `already_initialized`，不重复 seed/绑定；
- 失败会保留 `in_progress`，下次启动重试；不会执行 `seed --reset`。
