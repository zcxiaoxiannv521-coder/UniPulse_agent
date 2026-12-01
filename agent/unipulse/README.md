# UniPulse A：正式 HTTP 接入 B（P0）

本版基于 dev `080ec5d`，位于 `feat/a-backend-api`。只修改 A；B/C 的业务代码保持原样。旧本地联调版本仍在原工作区，不会自动合并、提交或推送。

## 1. 当前能做什么

- 从可信企微回调读取用户，通过 B 的身份接口换取短期 Token；不会自行建用户或签发 Token。
- 普通个人安排直接保存，成功后回复“已记下”，不要求额外确认。
- 查询、按名称删除、标记完成、部分进度和实际用时均调用 B API。网页和聊天查询以 B 返回的数据为准。
- 同名多项会询问；计划中的任务按 B 的 `TASK_IN_PLAN` 拒绝删除，不擅自删计划块。
- 只有用户说实际花了多久才记录用时；只说完成不会编造时长。重复消息不重复累计。
- 多截止、活动时间和适用条件完整写入 B 的 detail；不会压缩成一个截止日期。
- 任务保存与排程分开：eligible=false 时明确说已保存但尚不能参与排程；eligible=true 也不代表已安排进学习计划。

## 2. 先准备配置

`.env` 只放本地，不上传。当前开发机已复用原企微及模型配置，无需重填这些密钥。正式服务仍需补：

```ini
TASK_BACKEND=http
UNIPULSE_BASE_URL=https://团队B后端域名
UNIPULSE_AGENT_SECRET=与B运行环境相同的Agent服务密钥
```

本机开发可使用 `http://127.0.0.1:8000`；远程地址使用 HTTPS。A 不再需要 `UNIPULSE_TOKEN_SECRET`，签名密钥只留在 B。

同机部署时，可以由同一个维护者给 A、B 配置相同的 Agent Secret，不必由不同人操作；企微 Bot Secret、模型密钥与 Agent Secret 用途不同，不可互相代替。不要把这些值发到聊天。

B 运维还需要用 B 自己的 `scripts.bind_wecom` 将真实 sender.userid 绑定到正确的系统用户。A 不自动绑定或创建用户。未绑定会明确提示联系管理员，不会使用演示账号冒充当前用户。

## 3. 启动与云端运行

安装 A 的依赖：

```powershell
python -m pip install -r requirements-langchain.txt
python wechat_smoke_test.py
```

当前开发机可以使用原虚拟环境：

```powershell
cd 'D:\品言\agent比赛\UniPulse_agent_formal\agent\unipulse'
& 'D:\品言\agent比赛\unipulse\.venv\Scripts\python.exe' wechat_smoke_test.py
```

先停止旧机器人再启动新版本，避免同一个 Bot 的多进程连接互相影响。正式版不会调用旧 `start_dashboard.py`，B/C 应按各自说明独立运行。

云端提供 Dockerfile 和 compose.yaml，由维护者在服务器配置 `.env` 并执行：

```bash
docker compose up -d --build
```

A 通过出站长连接接企微、通过 HTTPS 接 B，无需开放 A 的网页端口。`data/` 挂载到持久卷，用于会话、长期文字记忆和去重账本。普通用户只使用企微或团队网页，不运行命令。这里只提供容器配置，尚未实际构建镜像或部署云端。

企微组织权限、外部用户开放与网页登录仍由通道/团队部署决定，云部署不会自动放开权限。

## 4. 本地数据和重复消息

原 SQLite 保留聊天、文字记忆、旧普通待办预览及 HTTP 操作回执。旧 tasks 表可以保留历史数据，但正式模式不从中查询任务、不向其中写正式任务，也不自动批量导入。

Token 仅存在内存缓存，按 bot_id+userid 隔离，提前75秒刷新；业务请求401最多重新换取一次。网络失败明确说明结果未确认，不回退本地库。操作回执只含请求哈希、B 任务 ID、排程资格和回报文本，不含 Token、Agent Secret 或完整 workspace。

B 的 POST /tasks 暂无客户端幂等键；创建已提交但响应丢失时，A 保留未确认回执并拒绝自动重发，请先查询核对。任务创建批次逐项提交，出现部分成功会明确说明，不能承诺后端跨多项原子事务。

## 5. 当前边界

- 当前 B workspace.tasks 没有返回 detail/due_at。A 已保存完整信息，但重查时不从旧库或回执补充权威字段，因此日期/备注完整重现仍需 B 提供查询字段。这是已记录的 B 查询缺口，不修改 B/C 来绕过。
- 正式接口暂不支持删除 detail 中单个截止点；“清理过期子事项”本轮明确不执行，不擅自删整项。
- 正式考试改期、目标接入与主动提醒属于下一阶段，本版入口不启动提醒 Worker，也没有 B 的确认工具。旧本地 T 编号只兼容普通待办草稿，不能确认 B 的考试预览。
- 本轮没有完成网页备用聊天 `/v1/agent/messages`、网页自动刷新或免手填凭据登录；C 当前按原有方式刷新 B 数据。
- B 按 wecom_userid 绑定系统用户；A 的 Token 缓存按机器人与用户分开。若业务数据也要求机器人间完全隔离，需要 B 扩展身份契约，A 不自行伪造绑定。

## 6. 验证

```powershell
python -m unittest discover -p 'test_*.py' -v
```

`test_backend_client.py` 使用模拟 HTTP，验证缓存、刷新、错误码与去重；`test_backend_http.py` 启动真实本机 TCP 服务，使用未修改的 B FastAPI 与临时 SQLite，验证正式接口。它不读取个人数据、不使用真实企微凭据。

最终结果、真实 HTTP 请求状态、未完成项和 Git 状态见 `FORMAL_INTEGRATION_REPORT.md` 与 `HTTP_ACCEPTANCE.json`。Mock、本机真实HTTP、真实企微和云端验收分别记录，不互相代替。
