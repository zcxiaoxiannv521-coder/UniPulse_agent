# 网页删除课次与清空课表

工作分支：`feat/timetable-delete`；基线：云部署分支 `5d0317c`。

## 网页入口

个人看板 → 课表 → “删除课次 / 清空课表”。

- “选择课次”：选择一个或多个具体日期的课次。
- “清空当前课表”：展示当前账号全部日期的课次，包括过去与未来。
- 核对课程、日期、时间、地点和数量，勾选确认后才能点击“确认删除课次”。
- 修改选择、切换账号或课次版本变化后，确认勾选失效。
- 提交后重新读取 B；失败不会修改网页本地数据或显示模拟成功。网络异常时先刷新核对。

“清空”只删除本次展示并确认的课次。确认后他处新建的课次会保留，不进行无限范围删除。

## B 接口

新增 `POST /v1/classes/delete`，沿用 Bearer 身份校验，允许 Dashboard Session 调用。
身份只来自认证结果，请求体不指定系统用户。

```json
{
  "session_ids": ["cs_example"],
  "expected_versions": {"cs_example": 1}
}
```

`GET /v1/workspace` 的每个 `classes` 项新增整数 `version`，供删除前校验。
单次请求为 1—5000 个不重复课次；前端清空超过上限时要求分批选择。

成功返回原有 `{ok, data}` 信封，data 包含：

```json
{
  "deleted_count": 1,
  "already_deleted_count": 0,
  "message": "已删除 1 个课次。历史记录保留，已有学习计划未自动重排。"
}
```

全部检查与更新在同一个 SQLite 写事务内完成。存在他人或不存在的课次时返回
404 `CLASS_NOT_FOUND`；活动课次版本过期时返回 409 `CLASS_VERSION_CONFLICT`；
参数无效返回 422。整批失败不部分删除。已取消课次的重复请求幂等。

删除复用 `class_sessions.status='cancelled'` 并递增 version，不增加数据库表结构。
既有查询、冲突检查与排程已排除 cancelled 课次。课程档案、考试、任务、
学习计划、通知和原导入回执保留；原导入回执表示当时导入结果，不代表当前课次仍存在。
删除后重新导入应重新解析并创建新预览，不重复确认旧回执。

## 部署与验证范围

需 B、C 部署本分支相同提交，且 C 继续连接同一个 B。仅重启 A 机器人不会更新云端网页。
可先更新 B 再更新 C：新版网页遇到旧 B 缺少课次 version 时会显示未支持提示。

不附带 .env、不迁移旧任务、不修改或删除线上数据库。所有新增测试使用临时脱敏数据库。
测试包括服务事务、账号隔离、真实本机 TCP/HTTP、Dashboard Session 权限和 Streamlit AppTest。
这些测试不等于 Render/Streamlit 线上删除验收。

```powershell
& 'D:\品言\agent比赛\unipulse\.venv\Scripts\python.exe' -m pytest tests web/tests --ignore=tests/test_standalone.py -q
```

该基线后端启动时直接导入 Linux 的 fcntl，无法在 Windows 导入。此分支保留 Linux
flock，Windows 使用标准库 msvcrt 非阻塞文件锁，已纳入现有初始化与并发测试。
上面的 Windows 命令排除了 `tests/test_standalone.py`：独立启动器自身仍使用 fcntl，
不是本次网页删除功能的依赖，此分支未扩展修改该启动器。

2026-12-04 Windows 验证结果：560 passed、7 subtests passed，耗时 153.06 秒；
2 条现有 websockets 弃用警告。`git diff --check` 通过。
