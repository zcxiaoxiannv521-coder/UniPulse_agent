# C 网页 Word 课表导入交付与验收记录

日期：2026-12-01。范围：电脑网页；不包含 OCR、任意 Word 排版、云端部署或新增模型接入。

## 代码基线

- 远端 dev：`b850f019dbf6ea94860677af307c3f8785aaf60d`。
- B 接口基线：`feature/backend-timetable-import`，`daede3f5bd8be86e4d309bc0316958ea20f84de0`，比上述 dev 多一个提交。
- 本轮 C 分支：`feat/c-timetable-import-20261201`，直接基于 B 的导入提交建立，包含该提交及其 dev 历史。
- 不修改 B/A 的业务实现；未合并 dev/main，未发布。

## 修改文件清单

| 文件 | 用途 |
|---|---|
| `web/app.py` | 课表页接入导入入口；按周选择查看历史学期；保留首页、课表、计划、任务和手动录课 |
| `web/client.py` | multipart 上传、查询、一次批量确认；校验真实响应；旧后端明确提示不可用 |
| `web/timetable.py` | 输入/响应校验、用户及服务隔离、输入变更失效、防重复确认、结果未知后查询 |
| `web/timetable_ui.py` | 文件和日期设置、统计/明细、确认取消、状态查询、导入日期跳转 |
| `web/tests/test_timetable.py` | Mock 客户端和会话状态测试 |
| `web/tests/test_timetable_ui.py` | Streamlit AppTest，使用 Mock 文件及后端，验证页面和刷新路径 |
| `web/tests/test_timetable_http.py` | 真实 TCP/HTTP、真实 A 解析器、独立临时数据库联调 |
| `web/README.md`、`web/API_CONTRACT.md` | 新入口和接口适配说明 |
| `PROJECT_STATUS.md` | 补充 C7 本轮进度，不将浏览器待测写成通过 |
| 本文及 `web/docs/evidence/C_TIMETABLE_20261201.json` | 交付、证据边界和人工步骤 |

## 与 B 对齐后的接口

最终契约见 `docs/TIMETABLE_IMPORT.md`、`docs/API_CONTRACT.md` 8.1.7。

| 方法/路径 | 请求 | 页面行为 |
|---|---|---|
| POST `/v1/timetables/preview` | Bearer 用户 Token；multipart：`file`、`first_week_monday` | 只创建草稿；预览显示“此时尚未写入正式课表” |
| GET `/v1/timetables/{preview_id}` | 同一用户 Token | 每次回到导入页核对状态；确认失败后优先查询原编号 |
| POST `/v1/timetables/{preview_id}/confirm` | 同一用户 Token，无请求体 | 一次批量确认，不循环发送单次课程请求 |
| GET `/v1/workspace` | 同一用户 Token | 确认后重新读取所有课次 |

成功响应为 `{ok:true,data:{...}}`。预览字段包括 `preview_id/status/can_confirm/blocked_reason/source_filename/term_label/first_week_monday/date_from/date_to/expires_at/summary/rows`。

- 状态：`ready` 可确认、`blocked` 冲突阻断、`expired` 过期、`applied` 已导入。
- 明细 `status`：`new` 准备新增、`duplicate` 重复跳过、`conflict` 存在冲突。
- `weekday` 是 1–7（周一至周日）；不同于 A 解析规则内部的 0–6。
- 统计按展开后的真实课次；`unique_courses` 是课程种类。
- 教师或地点为空时显示“未提供”；不从旧缓存拼出权威数据。
- 确认结果使用 `created_count/skipped_count`；查询成功结果使用 `applied.created_count/skipped_count`，不能使用旧预览数字冒充。
- 草稿 30 分钟过期，使用 B 的时间和状态；没有服务端取消接口。页面取消只放弃页面引用，不写正式课表。
- B 确认时再次校验冲突。`TIMETABLE_CONFLICT_CHANGED` 不得报成功。
- 超时、断线、非法响应后不自动重提确认，也不自动生成新导入。先查原编号；查询仍为 ready 或失败时保留“结果未核实”状态，禁用再次确认/新上传，提示稍后重查或让 B 核对编号。过期后可取消并重新解析。
- B 已有同名课程时复用课程档案，正式课表教师来自首次保存的 `courses.teacher`。预览教师与正式档案可能不同，网页不擅自覆盖；此为 B 当前边界。

## 身份、文件与配置

`UNIPULSE_API_BASE` 必须与 A 连接同一套 B 服务。远程仅允许 HTTPS，本机可 HTTP。网页使用当前会话用户 Token；不传 user_id，不接收 Agent Secret。

文件大小及扩展名、周一日期前后端各校验一次。初始日期为空，不推算真实学期起点。页面仅支持学校导出的 Flat OPC XML .doc 或同结构 .docx。

不使用全局缓存；上传内容只保留在 Streamlit 当前会话和当次请求内，不写仓库、不输出日志。状态作用域由后端地址和 Token 摘要确定；更换服务或凭据清除上传控件和旧草稿。浏览器整页刷新会开启新会话，旧草稿不自动恢复；切换页面时若上传控件被销毁则放弃旧预览，保留的草稿会重新查询。确认结果未知时保留原编号用于查询。

演示模式禁用文件和解析按钮，不模拟真实导入成功。旧后端没有接口、解析器未部署或共享服务失败都明确报错。

## 自动化与真实 HTTP 验证

从仓库根目录执行：

```bash
python -m pytest -q
```

分层说明：

1. **Mock/状态机**：格式、大小、周一校验；multipart/auth；冲突禁确认；重复点击一次确认；断网/超时/无效响应不报成功；原编号恢复；过期；换文件/日期；会话与身份隔离；旧后端不可用。
2. **AppTest + Mock**：演示入口禁用；真实模式页面预览（未写入）、缺失字段展示、确认后重新读取工作台、跳转历史周；换文件/日期旧预览不可确认；四页仍可打开。AppTest 不等于浏览器实测。
3. **真实 TCP/HTTP**：本机随机端口 Uvicorn、真实 A 解析器、临时 SQLite，使用仓库脱敏样例。预览 2 门/20 课次且正式课表不变 → 确认新增20 → 重复确认不增 → 重新上传重复跳过20 → 查询过期草稿 → 用户乙查询/确认用户甲草稿均失败。另验预览后新增冲突课程，确认不写入且页面状态机不宣告成功。

这些是真实本机 HTTP 联调，不代表已连接 B 同伴的远程部署或完成企微同步。

完整回归：**471 passed、7 subtests passed、3 warnings**；本轮新增38项（Mock/状态机33、AppTest+Mock 3、真实TCP/HTTP 2）。测试汇总见同目录 evidence JSON；3条第三方弃用提示不影响通过结果。

## 浏览器操作记录与未完成项

2026-12-01 已启动独立本机验收后端与网页，网页健康检查返回 `ok`。浏览器自动化尝试打开预览一次、查询浏览器状态两次，三次均在30秒后连接超时，无法操作文件选择器或截取真实页面。

**浏览器上传实测与截图尚未完成，不能标记通过。** 未使用其他浏览器驱动绕过此限制。也没有伪造截图或将 AppTest 当作浏览器验收。

人工验收步骤：

1. 启动 B 导入版本的后端，使用独立脱敏库；不要重置团队真实库。按 B 文档创建测试用户 Token。
2. 设置 `UNIPULSE_API_BASE=http://127.0.0.1:8000`，运行 `streamlit run web/app.py`；在网页输入本次测试用户 Token。Agent Secret 只在 A/B 服务端。
3. 进入“课表”：确认手动录课仍在、上传入口明显、起始日期为空。
4. 上传 `demo/timetable_samples/sample_2026_fall.doc`，选择 `2026-09-07`（仅该样例的校历），点击“解析并预览”。应显示 2 门/20 课次、尚未写入；缺失字段不补猜。
5. 改日期为周二，旧预览应消失且不能解析/确认；重新选择周一并解析。
6. 确认导入，应新增20。点击“查看导入日期范围”，应跳到9月7日所在周，能看到数据结构；改查看日为9月9日，能看到大学英语。
7. 重复解析同一课表，应20次重复；确认新增0、跳过20。确认处理中按钮禁用。
8. 用冲突/过期/断网环境检查阻断与原编号查询；更换用户后不可继续确认上个人的草稿。
9. 切换首页、计划、任务、课表；手动录入一节不冲突课程，刷新后仍存在。

团队后续：B 提供实际部署地址及测试身份，完成同一服务的远程联调；浏览器可用后补齐上述人工操作和截图；评审后再决定推送/合并/发布。本轮没有更改公开演示链接，也未部署新版本。
