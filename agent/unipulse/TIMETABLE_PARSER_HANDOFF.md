# 课表解析器交接给 B

代码位于 A 分支 `feat/a-backend-api` 的 `agent/unipulse/timetable_parser.py`。它是纯 Python 标准库模块，不依赖 Agent、模型、企微 SDK、数据库或 HTTP 客户端，不会保存正式课次。

## B 可以直接复用的函数

从仓库根目录运行时：

```python
from pathlib import Path
from agent.unipulse.timetable_parser import parse_timetable, expand_rules

parsed = parse_timetable(Path("/temporary/upload.doc"))
sessions = expand_rules(parsed, "2026-09-07")
```

`2026-09-07` 只是示例，真实日期应由用户按校历提供，必须是第1周周一。

`parse_timetable(path)` 返回：

- `title`、`source_file`：原始标题和文件名。
- `periods`：节次与实际时间的映射。
- `rules`：课程规则，包括 course、teacher、location、weeks、weekday、period_start/end、start_time/end_time。
- `summary`：unique_courses、weekly_rules、dated_sessions_if_expanded、missing_location_rules。
- `weekday` 从0到6分别表示周一至周日，不能按文档物理列号自行推断。

`expand_rules(parsed, first_monday)` 返回列表，每项包含：

```json
{
  "payload": {
    "course": "课程名",
    "location": "地点",
    "start_at": "2026-09-07T08:00:00+08:00",
    "end_at": "2026-09-07T09:40:00+08:00"
  },
  "metadata": {
    "week": 1,
    "teacher": "教师",
    "source_file": "原文件名"
  }
}
```

## B 仍需实现的部分

解析器不是网页上传 API。B 需要在自己的上传接口中验证身份和日期，将文件字节写入临时目录中的固定文件名，调用解析器，再实现草稿、重复/冲突检查、确认、事务与导入记录；临时文件用完删除。

不要直接把 A 的 `timetable_import.py` 当成 B 的批量确认服务。该模块服务于企微流程，调用既有单次课程 HTTP 接口，并没有提供网页批量事务接口。

教师、学期和周次等metadata应由B的导入明细保存，不要因现有class接口没有字段而静默丢弃。原个人课表没有上传GitHub；测试使用脱敏合成文件。

## 支持范围与验证

支持本次学校导出的 Flat OPC XML `.doc` 及同结构 `.docx`，处理横向/纵向合并与周次展开。不是通用Word解析器，不支持任意二进制DOC、截图或任意排版。

已有边界：压缩文件20MB、正文XML40MB、行列范围与周次范围检查、拒绝DTD/实体声明。B还需设置上传限制、展开课次数上限和错误码，不把解析错误原文直接写入公开日志。

读取三份本地样例得到：2025秋14门/227次，2025春17门/273次，2026秋13门/221次；日期展开必须分别指定对应学期第1周周一，不能默认把三个学期合并。

脱敏解析/导入测试：`test_timetable_import.py`。HTTP联调测试：`test_backend_http.py`。结果见 `TIMETABLE_ACCEPTANCE.json`；真实企微文件收发尚未验收。
