# A/B 正式接入验收报告

基线：GitHub dev `080ec5d` + B 任务字段提交 `b3d5c57`（`feature/backend-task-fields`，已在 2026-12-01 合并进本分支）。工作区：`D:\品言\agent比赛\UniPulse_agent_formal`。分支：`feat/a-backend-api`。

## 1. 修改文件清单

全部位于 `agent/unipulse/`，未修改 B 的 api/database/services 或 C 的 web。

- 新增 `backend_client.py`：HTTP、可信身份换取、Token 缓存/刷新、超时与错误码。
- 新增 `backend_task_store.py`：正式任务适配、字段映射、回执账本、创建/查询/删除/完成/进度/用时。
- 修改 `agent_tools.py`、`llm_client.py`、`langchain_runtime.py`：工具绑定、进度/用时能力、排程资格说明、同步 HTTP 离开企微事件循环、每轮 workspace 快照复用。
- 修改 `wechat_smoke_test.py`：任务后端改为 HTTP，不启动提醒 Worker；企微 SDK、身份来源、流式收发及消息去重主流程保留。
- `shared_task_store.py` 只保留兼容导入；`start_dashboard.py` 说明旧启动器已停用，不启动或修改 B/C。
- 修改 `.env.example`、`requirements.txt`、`README.md`，新增 Dockerfile、compose.yaml、.dockerignore。
- 新增 `test_backend_client.py`、`test_backend_http.py`、`HTTP_ACCEPTANCE.json` 与本报告；保留原任务删除、LangChain 测试及会话/记忆/日期模块。
- 旧主动提醒代码留在原工作区，本正式分支没有导入该 Worker，也未带入旧的本地共享库测试。

## 2. 身份换取和 Token 缓存

可信回调先提取 bot_id 与 sender.userid，再调用 POST /v1/agent/identity，仅该请求携带 X-Agent-Secret。A 不绑定或创建 B 用户，不读取签名密钥，不自行签发 Token。

Token 仅存在内存，缓存键为 bot_id+userid，提前75秒刷新；业务请求401最多重新换取一次并重试一次。身份接口401不循环重试。404 USER_NOT_BOUND、401 INVALID_AGENT_SECRET、503 AGENT_SECRET_NOT_CONFIGURED 均给出固定且不泄密的提示。

A/B 需要同值 Agent Secret；可以由同机维护者配置，不要求必须由不同同学操作。Token 不放聊天历史、任务库、操作账本或日志。任意后端错误正文不直接转发给用户。

## 3. 任务 API 流程

- 创建：验证所有提案 → title/notes/due_at/估时/标志映射 → 活动与多截止完整写 detail → POST /v1/tasks → 收到成功及 task/scheduling 后回报。
- 排程：eligible=false 明确说明已保存但不能排程，并解释原因；eligible=true 不宣称已安排学习计划。
- 查询：GET /v1/workspace 的 tasks 为唯一任务源。每轮普通对话复用一次 B 快照，下一轮重新读取；写入成功立即失效快照。
- 删除：先从该用户 workspace 匹配唯一任务 → DELETE /v1/tasks/{id}；尊重软删除与409 TASK_IN_PLAN，不修改计划块或绕过 B 规则。多目标出现部分成功会明确回报，不伪装原子事务。
- 完成：POST /v1/tasks/{id}/progress，status=done、remaining_minutes=0；只说完成时不发送虚构的 actual_minutes。
- 部分进度：准确传递用户明确给出的状态、剩余分钟数、可选累计用时及说明。
- 用时：POST /v1/tasks/{id}/time，按 B 的累计值语义提交；本次增量先读取 B 的累计值再相加，同一企微消息回执去重，不改变完成状态和剩余工作量。

B 当前创建接口无客户端幂等键。若 POST 已提交但响应超时，A 保留“未确认”记录且不自动重发，要求先查询核对；不能承诺跨网络故障恰好一次。多实例并行累计用时仍受 B 的覆盖式接口限制，首版应运行单 A 实例。

## 4. 本地任务库承担什么

保留会话、长期文字记录、旧普通待办草稿兼容状态和最小操作回执。HTTP 账本只保存 scope/message_id、操作类型、请求哈希、B ID、排程资格及回执文本，不保存 Token 或完整 workspace。

旧 tasks 表不删除、不自动导入、不作为正式查询源。正式模式失败不会退回本地库。旧本地 T 编号只能处理有效普通待办草稿，不能调用 B 的考试改期确认。

## 5. 是否消除正式任务双份存储

正式 HTTP 路径只通过 B 创建和修改正式任务，只通过 B 查询。A 不双写正式 tasks；历史本地数据仍保留，不能把“唯一权威源”说成所有历史文件物理上只剩一份。

## 6. 自动化测试

A 的全部交付测试：24 项通过，0失败、0错误、0跳过。另运行未修改的 B/C 基线测试：403项通过，7项子检查通过，耗时114.70秒。两组测试分别执行，均未使用真实企微凭据。

- 模拟 HTTP 16 项：两个用户和不同机器人缓存隔离、75秒刷新、401一次重试、未绑定、错误/未配置密钥、服务不可用、字段保存、排程资格、重复创建/超时保护、完成/部分进度/用时、越权、确认区分、不虚报成功、日志/账本不含凭据。
- 本机真实 HTTP 3 项：见下一节。
- 原任务删除 3 项、LangChain 2 项回归通过，含单项工具直接回执和多步工具循环。

命令：在 A 目录运行 `python -m unittest discover -p 'test_*.py' -v`。

## 7. 实际 HTTP 联调证据

由 uvicorn 在本机动态端口启动未修改的官方 B FastAPI，经真实 TCP HTTP 调用；使用临时 SQLite、临时测试密钥和测试身份，不使用 MockTransport/TestClient 代替这一层。

验证了身份换取、创建、workspace、部分进度、用时、完成、删除及两用户隔离；数据库核验软删除字段与完整 detail；计划内任务返回409、越权返回404、未绑定返回404、错误密钥返回401。请求方法/路径/状态保存在 `HTTP_ACCEPTANCE.json`，无 Token、Secret 或个人信息。

HTTP状态统计：{"404": 2, "401": 1, "200": 18, "409": 1}。

## 8. 真实企微仍需验证

A已反馈当前使用版本的功能完成企微测试。以下自动验收不使用真实企微凭据；正式HTTP版本与团队指定B部署的完整联合验收仍需单独记录，不能以Mock或临时HTTP测试替代。还需：

1. B 服务部署到已知地址，A/B 设置相同 Agent Secret，B 运维绑定真实 sender.userid 到正确系统用户。
2. 停止旧机器人，使用正式目录启动，实际发保存/查询/删除/完成/进度/用时消息。
3. 在 C 的同一用户页面刷新，核对企微写入；网页标完成后在企微重查。
4. 核对真实重复投递、Token 到期与 B 断网恢复。网络恢复后未知创建结果先查询，不自动重发。

新正式目录可复用原Bot/模型配置（密钥不输出）；正式部署需核对UNIPULSE_BASE_URL、UNIPULSE_AGENT_SECRET和用户绑定。验收脚本未切换运行中的旧机器人，也未迁移个人任务。

## 9. 未完成项与接口缺口

- ~~B workspace.tasks 未返回 detail/due_at~~：B 已在 `b3d5c57` 补齐工作台任务字段
  （detail/due_at/estimated/priority/标志/source/时间戳与 `scheduling`），本分支已合并；
  新增真实 HTTP 测试验证 A 能读到 `detail` 与 `due_at`。A 仍不从旧本地库补齐权威数据。
- 考试改期 notices→match→previews→confirm、结构化目标、主动提醒均下一阶段；不以本地预览/文字记忆冒充。
- 仍需真实企微账号 + 团队 B 部署完成联合验收（见第 8 节）。
- 批量清理过期子事项、detail 中单个截止点删除不在 B 当前任务 API 能力内，本轮明确不执行。
- 网页备用聊天、免手填凭据登录、自动刷新未在本轮改 C。
- 云端提供 A 的容器配置，但未构建镜像、购买或部署服务器、配置公网域名。普通用户未来只用企微/网页，维护者负责部署。
- B 仅按 wecom_userid 绑定；缓存虽按机器人隔离，业务数据的跨机器人独立归属需要 B 另行定义。

## 10. Git 状态与下一步

验收基线为 `080ec5d`；`feat/a-backend-api` 是独立A分支，全部交付文件仅在agent/unipulse内，B/C跟踪文件与基线一致。后续上传提交号以Git记录为准，不修改或合并dev/main。

原 `unipulse` 与 `UniPulse_agent_upload` 工作区保留原本地联调成果，旧工作区改动不会混入。用户已于2026年12月1日授权上传本正式分支，精简进度见ABC_PROGRESS_20261201.md。下一步由团队核对B地址、Agent密钥、用户绑定及当前企微实测版本，完成正式环境双向数据验收后再安排合并与发布。
