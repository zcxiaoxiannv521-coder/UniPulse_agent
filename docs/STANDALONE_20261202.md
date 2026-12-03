# UniPulse 独立联调环境（2026-12-02）

复用仓库已提交的 A Agent、B HTTP 服务和 C 网页，由当前电脑独立运行，不依赖 B 的电脑在线。企微和网页通过 HTTP 读写同一份任务、课表；没有另造一个仅在网页生效的正式任务库。

## 1. 入口

| 项目 | 本机地址/位置 |
|---|---|
| 网页 | http://127.0.0.1:8550 |
| 后端 | http://127.0.0.1:8050 |
| 测试用户 | `us_joint_a`，初始不绑定企微身份 |
| 操作菜单 | 仓库根目录 `独立联调.command` |
| 企微与模型配置 | `.runtime/standalone/agent.env`，只在本机填写 |
| 网页凭据 | `.runtime/standalone/web-token.txt`，4小时有效 |
| 数据库 | 当前检出目录的 `data/unipulse.db` |

只监听本机，上述地址在其他电脑无效。本轮没有发布公网、合并 dev/main、替换 B 服务或删除原验收数据。认证采用独立随机密钥，业务时钟使用真实时间；production 认证模式不代表已完成生产部署验收。

## 2. 本机操作菜单

双击 `独立联调.command`：

1. **启动网页和后端**：保持窗口运行。重复启动遇到端口占用会停止，不会自动结束其他服务。Ctrl+C 停止本次两个进程。
2. **打开企微与模型配置**：本机填写 `WECHAT_BOT_ID`、`WECHAT_BOT_SECRET`、`DEEPSEEK_API_KEY`。机器人配置来自有权限管理的企微机器人，模型密钥来自自己的模型账户，不需要 B 的原密钥。不要将凭据发到聊天、截图或 GitHub。
3. **启动真实企微 Agent**：配置齐全且后端可连接才启动。沿用 A 提交的 native 工具运行方式和 DeepSeek 配置；未实际连接前不视为验收通过。
4. **绑定真实身份**：先在已经认证连接的机器人中私聊发“查看任务”。首次可能提示未绑定。程序将真实私聊发送者身份保存在本机私密文件，再在另一个菜单窗口选4，绑定到 `us_joint_a`。不自动绑定、不覆盖已有冲突。仅捕获首个私聊身份，24小时有效，必须与当前 Bot ID 一致。更换身份时由本机操作者核对后移除旧 `sender.json` 再获取。
5. **更新并复制网页凭据**：将凭据复制到本机剪贴板，粘贴到网页“本次会话的测试访问凭据”。凭据不打印到终端，更新凭据不删除数据。
6. **检查配置状态**：仅报告字段是否填写与后端是否连接，不展示密钥。字段填写不等于实际服务验证成功。

网页侧栏保留首页、课表、计划、任务。任务卡增加后端返回的备注、截止时间。课表已存在时无需重新导入，可选2026-09-07所在周查看样例。网页凭据仅保存在当前会话，Agent Secret 不进入网页进程。

## 3. 接通真实企微后的验收

1. 终端显示企微认证成功后，按上述步骤获取并绑定真实私聊身份。
2. 私聊创建任务：“创建一个测试任务，标题为跨入口验收，备注为网页完成后回企微核对，截止时间为2026年12月4日18点，预计30分钟。”实际测试时可换成新的未来日期。
3. 按实际返回完成必要确认，在企微查询标题、备注、截止时间。
4. 网页重新读取工作台，进入任务，核对同一任务字段。
5. 选择该任务 → 报告明确进度 → 已完成，剩余估时0 → 保存明确反馈。
6. 回企微重新查询，应从共享后端读取到 `done`。
7. 记录真实企微界面与 HTTP 摘要，遮盖凭据、个人身份。网络失败或未绑定要记录阻塞，不用演示数据替代。

真实 SDK 私聊回调提供 sender.userid，Agent 通过 `/v1/agent/identity` 换取用户 Token。网页不传 user_id 指定他人身份。Agent 的正式任务来自 HTTP，本地 A 数据库仅保留对话、草稿与最小回执。

## 4. 新电脑安装

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-standalone.txt
.venv/bin/python -m scripts.standalone start
```

另一个终端按需运行：

```sh
.venv/bin/python -m scripts.standalone doctor
.venv/bin/python -m scripts.standalone token
.venv/bin/python -m scripts.standalone agent
.venv/bin/python -m scripts.standalone bind
```

先填写 agent.env 再启动 agent，收到真实私聊后再 bind。本轮电脑使用已有 `../unipulse-venv/bin/python`，菜单会自动选择该环境；新电脑创建 `.venv`。

`.runtime/`、环境配置、数据库、上传文件、A对话数据不入Git。重启保留密钥和用户数据，不清空课程或自动重绑身份。公网使用需要另行配置 HTTPS、主机、持续进程和发布验收。

## 5. 来源与改动

| 来源/文件 | 处理 |
|---|---|
| C基础 `4301e17` | 保留四页与C7导入验收成果；对应GitHub文件树基础 `1751c8b` |
| B `feature/backend-timetable-import` / `daede3f` | C基础已包含其导入服务，不覆盖B业务实现 |
| A `feat/a-backend-api` / `249a948` | 导入 `agent/unipulse` 正式HTTP适配代码；原有报告为历史证据，不能作为本轮企微验收 |
| `scripts/standalone.py` | 准备、启动、私密凭据、角色配置隔离、真实身份绑定 |
| `独立联调.command`、`requirements-standalone.txt` | 操作菜单、统一依赖 |
| `agent/unipulse/identity_capture.py`、`wechat_smoke_test.py` | 可选的已认证私聊身份捕获，不打印身份、不自动绑定 |
| `web/client.py` | 本机请求绕过系统代理，保留禁止凭据随重定向转发的保护 |
| `web/app.py` | 任务备注、截止时间显示 |
| `tests/test_standalone.py`、`web/tests/test_ui.py`、`agent/unipulse/test_backend_http.py` | 隔离、保存、绑定、字段与跨入口验证 |

继续使用 B 的 `/v1/agent/identity`、`/v1/workspace`、`/v1/tasks`、progress/time、`/v1/timetables/...`，没有另改接口契约。

## 6. 验证与边界

| 层次 | 本轮结果 |
|---|---|
| B/C自动化 | 490项通过，另7项子检查通过；3条第三方弃用提示 |
| A自动化 | 35项中33项通过，2项可选LangChain测试因依赖未装跳过；独立运行使用native |
| 临时真实HTTP + AppTest | A适配器写入 → C任务页面完成 → A重查done，备注、截止、用户隔离通过；身份是明确标记的合成测试夹具，不是真实企微身份 |
| 持久独立服务 | 后端与网页健康检查200；手工HTTP创建测试任务，AppTest四页及完成操作通过，重查done；Word预览20、确认新增20，workspace20课次；再预览新增0、重复20 |
| Mock/单元 | 密钥/Token文件权限、数据保留、网页/Agent密钥隔离、捕获与绑定冲突/过期校验通过；不作为企微验收 |
| 真实浏览器 | 本轮未执行，AppTest不是浏览器，不提供虚构截图 |
| 真实企微和模型 | 未执行：缺少本机Bot ID、Bot Secret、API Key，真实userid未绑定。持久数据库未写入伪造企微身份 |

持久环境仅有脱敏课表和一条标记为本机HTTP测试创建的已完成任务。未启用主动提醒、网页聊天代理、公网访问，也未声称通知理解与自主重排已全部验收。

待完成：本机填写三项凭据 → 认证与真实身份绑定 → 真企微/网页往返测试 → 浏览器验收及截图 → 团队安排合并发布。前几步不需要B再启动服务，仍需合法可用的企微机器人和模型账户配置。

## 7. 企微启动时反复出现 ImportError

2026-12-03 本机复现：系统配置了SOCKS代理，WebSocket连接组件需要额外的 `python-socks[asyncio]`。已在A依赖清单中补齐固定版本2.8.2，独立依赖清单会一并安装。参见[WebSocket官方代理说明](https://websockets.readthedocs.io/en/stable/topics/proxies.html)。

安装完成后，已经运行的旧进程不会自动重新载入组件：在报错终端按 Ctrl+C，再打开菜单选3启动。无需因为这项依赖错误更换机器人密钥或关闭电脑代理。连接建立成功和机器人身份认证成功是两项不同的验证，不等于模型或企微任务往返已验收。
