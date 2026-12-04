# UniPulse 米橙色单页看板

分支 `feat/minimal-campus-board`，基于课次删除提交 `b0256ef`。

## 当前网页

仍由 `web/app.py` 启动，沿用 Streamlit 与现有 B HTTP API。
米黄色网格背景、橙色点缀、黑色文字；电脑左侧周课表、右侧全部个人任务。
保留学校 11 节课时间，不改课程数据。手机上下排列，课表在面板内横向滚动。

页面保留切周按钮、任务完成复选框；两个标题右侧各有一个“＋”：课表展开原上传表单，
待办加号打开米黄与橙色浮窗，标题本身不可点击。浮窗两行四框依次为
日期、待办事项／截止时间、备注，底部一个“添加”按钮；可用右上角关闭。
不填具体时刻时保留日期型截止，不自动补午夜或18点。没有侧栏、多页导航、统计、删除或聊天入口。
日期使用日历图标，截止时间显示时钟图标；空时间视觉占位为 `--:--`，输入后正常显示真实时分。
标题定位链接隐藏，避免被误当作按钮。
上传复用既有 B 解析预览/确认接口，需要真实个人身份和学期第1周周一；演示模式仅提示。
B 的既有能力和已实现的删除接口仍保留，不删除业务数据。
新增待办复用现有 POST /v1/tasks，成功后回复“已记下”并重读 B；不增加新业务接口。
原 Dashboard Session 白名单不允许创建任务，此分支仅为其增加 POST /v1/tasks，
用户仍只来自已认证身份，不能通过请求体指定其他账号，删除任务等权限保持原限制。
因此正式使用新增待办时，B 也需同步这一处权限更新。

勾选任务通过既有 progress 接口标记完成，保留当前累计用时；失败时重读 B 并恢复
真实勾选状态，不回退 Demo。不使用模型推断完成度。正式模式继续使用企微登录链接，
无凭据不读工作台，401 清理私有状态，403 保留当前身份。日期沿用 B generated_at。

旧多页页面仅保存在 `web/tests/fixtures/workspace_app.py` 中作为原有组件的测试夹具，
主入口不导入、也没有链接指向它。旧组件测试针对夹具运行；新页面由
`web/tests/test_minimal_board.py` 验证，包含真实本机 HTTP 完成任务和账号隔离。

## 本地预览

在仓库根目录运行：

```powershell
& 'D:\品言\agent比赛\unipulse\.venv\Scripts\python.exe' -m streamlit run web/app.py
```

未配置 UNIPULSE_API_BASE 时仍沿用原项目的显式演示模式。要读正式数据，C 的
UNIPULSE_API_BASE 继续配置同一个 B HTTPS 地址，并从企微获取个人登录链接。
本分支不包含 .env 或用户数据，未修改 A 机器人；B 仅增加上述已有接口的网页会话权限。

## 2026-12-04 验证

- Windows 完整回归：566 passed，7 subtests passed，105.04 秒。
- 后续任务提示与会话清理补测：新页面及客户端 34 passed，3 subtests passed。
- 标题加号、上传预览/确认、新增待办及 Dashboard 权限联调：72 passed，3 subtests passed。
- 待办四框浮窗、日期校验、日期型截止和原 HTTP 保存流程：11 passed。
- 原绿色 Streamlit 主题已统一为米黄背景、米白输入框和橙色按钮；浏览器已核验打开与关闭浮窗。
- 完整回归沿用 `--ignore=tests/test_standalone.py`，该独立启动器依赖 Unix fcntl。
- 浏览器检查：1440px 左右双栏且底部对齐；390px 上下排列，整页无横向溢出。
- 未执行线上课程或任务写入，未部署 Render/Streamlit。

测试命令：

```powershell
& 'D:\品言\agent比赛\unipulse\.venv\Scripts\python.exe' -m pytest tests web/tests --ignore=tests/test_standalone.py -q
& 'D:\品言\agent比赛\unipulse\.venv\Scripts\python.exe' -m pytest web/tests/test_minimal_board.py web/tests/test_client.py -q
```
