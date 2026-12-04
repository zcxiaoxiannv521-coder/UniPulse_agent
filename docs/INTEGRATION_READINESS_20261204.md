# 2026-12-04 网页、A/B 与主动提醒核验

候选分支：`feat/minimal-campus-board`。已合并 B 云部署分支 `94e2d17`（含 `4f28a03` 提醒 API）。
工作目录：`D:\品言\agent比赛\UniPulse_board`。未直接修改 dev/main。

## 核验结论

1. 待办浮窗约 400px，随桌面待办栏宽度适配；窗口外框和关闭按钮一起收紧，完整显示日期。
2. 网页 Session 新增任务通过已有 `POST /v1/tasks`，A 通过 `GET /v1/workspace` 读取。
   候选代码的真实本机 TCP/HTTP 测试已验证新增、字段保存、账号隔离及网页完成后 A 查询 done。
3. 当前线上部署仍对 Dashboard Session 的 `POST /v1/tasks` 返回 403 `DASHBOARD_SCOPE_DENIED`。
   本分支已在 `api/auth.py` 放行该路径，仅作用于已认证用户，不允许请求体选择他人身份。
   必须部署这版 B 后才能完成真实网页到企微的验收；本轮线上测试请求被拒绝，未创建测试任务。
4. 主动提醒暂不能标为正式验收完成：运行中的 A 来自旧 `UniPulse_agent_cloud`，没有 Worker 文件，
   入口仍关闭提醒。候选 Worker 已改为 SDK 文档支持的 markdown 消息；默认关闭，需显式启用。
   失败回报只保留错误类型/错误码，不保存异常正文中的潜在密钥。

## 真实云端证据（不含凭据或真实企微 userid）

- B：`https://unipulse-backend-6tb9.onrender.com`，health 与 OpenAPI 返回 200。
- 从本机已保存的真实企微私聊 scope 换身份成功，A workspace 查询成功。
- 真实绑定当前指向云端演示用户，而非旧内网 us_joint_a；本轮未修改任何身份绑定。
- 通过同一身份兑换 Dashboard Session 成功，随后网页创建任务返回上述 403。
- OpenAPI 已有 `POST /v1/reminders/claim` 与 `POST /v1/reminders/{reminder_id}/result`。
- B 返回 `time_mode=real`，`generated_at=2026-12-04T22:12:25.702478+08:00`。
- 部分检查也出现过 NETWORK，网络可达不是持续可用保证。
- 未调用线上 claim 领取队列，未向企微发送提醒，不能用这些证据替代真实收信验收。

## 源码链路

- `api/auth.py`：Dashboard Session 允许创建自己的任务，继续禁止直接删除任务等超出范围操作。
- `api/compat.py`：任务与提醒接口薄适配，身份来自认证依赖。
- `services/tasks.py`：创建时生成到期提醒，完成/删除时取消未发送提醒。
- `services/reminders.py`：领取租约、重试和回报；任务/计划失效时不发送。
- `agent/unipulse/reminder_worker.py`：读取 B 队列、校验企微 errcode、回报；失败不虚报成功。
- `web/tests/test_agent_board_sync.py`：网页 Session 写入 → A BackendClient 查询同一任务 → 网页完成 → A 查询 done。

## 由你操作的部署顺序

1. Render 的 B 服务部署本候选分支（或先合并到约定的发布分支）；保留现有服务密钥、
   Token 签名配置、数据库路径与身份绑定，不执行 seed --reset。
   入口仍是 `uvicorn api.app:app --host 0.0.0.0 --port $PORT`。
2. C 的 Streamlit 部署同一候选代码，入口 `web/app.py`；其 `UNIPULSE_API_BASE`
   指向上面的同一 B。公开网页不配置固定用户 Token。
3. 从真实企微重新打开个人看板，网页添加脱敏任务，再在企微查询待办；核对标题、备注、截止时间。
   网页完成后，企微查已完成任务。这部分不依赖主动提醒，也不要求先重启 A。
4. 提醒单独验收：先保留/合并运行目录未提交的修改，再更新 A。仅运行一个 Bot 实例，
   经明确启用 `UNIPULSE_REMINDER_WORKER_ENABLED=true` 后，用一个测试账号完成到期、实际收信、
   B sent 回报、失败重试和重连验证。未完成前保持 false。

提醒限制：B 使用固定 demo 时钟时，租约与 A 真实时间可能不一致；生产保持 real。
企微发送后若回报丢失，或进程在两步之间重启，仍不能承诺跨进程恰好一次。

## 自动验证

- B/C 完整回归：598 passed，7 subtests passed（115.10 秒）；仅排除 Windows 无法加载的独立启动器测试。
- 新增同 B 同账号同步与浮窗复测：12 passed。
- A Worker：15 项模拟测试通过（不代表真实企微发送成功）。
- 浏览器确认紧凑浮窗、四字段及日期可读；本机预览仍是明确标注的演示数据。

运行目录 `UniPulse_agent_cloud` 的 backend_task_store.py 和 test_backend_client.py
存在未提交修改，本轮未覆盖；该目录未切换分支、未重启或开启提醒。候选代码不含 .env。
