import json
import html
import re
import asyncio
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime

from llm_client import generate_message
from long_term_memory import LongTermMemory
from task_dates import day_label, simple_errand
from task_store import CHINA_TIMEZONE, TaskValidationError, first_task_date, validate_tasks
from task_commands import explicit_task_command, mutation_blocked, completion_signal, deletion_signal


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "save_tasks",
            "description": "将用户提到的具体个人待办或转发通知中的行动项直接保存，成功后由程序回报。仅查询、举例或假设时不调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array", "minItems": 1, "maxItems": 5,
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string", "description": "简短的动作和对象，如“查看奖学金名单”。日期填入时间字段，地点和提交方式放在备注。最多120字。"},
                                "due_at": {"type": ["string", "null"], "description": "明确截止用YYYY-MM-DD或带+08:00的ISO时间；未知传null，提醒时间不等于截止"},
                                "notes": {"type": "string", "description": "有依据的地点或补充说明，最多1000字"},
                                "priority":{"type":"integer","description":"用户明确给出的优先级1/2/3，不明确时省略"},
                                "estimated_minutes":{"type":"integer","description":"用户给出的预计总分钟数，未提供则省略"},
                                "remaining_minutes":{"type":"integer","description":"用户明确给出的剩余分钟数，未提供则省略"},
                                "splittable":{"type":"boolean","description":"用户是否允许拆分任务，不明确时省略"},
                                "is_optional":{"type":"boolean","description":"用户是否明确表示选做，不明确时省略"},
                                "event_at": {"type": ["string", "null"], "description": "活动举办或开会时间，与事项截止分开；未知传null"},
                                "deadlines": {
                                    "type": "array", "maxItems": 5,
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "title": {"type": "string", "description": "简短的截止事项"},
                                            "due_at": {"type": "string", "description": "原文截止日期或带+08:00的ISO时间"},
                                            "condition": {"type": "string", "description": "如仅南校乘车同学、部门负责人；普遍适用则留空"},
                                        },
                                        "required": ["title", "due_at", "condition"], "additionalProperties": False,
                                    },
                                },
                            },
                            "required": ["title", "due_at", "notes"], "additionalProperties": False,
                        },
                    },
                },
                "required": ["tasks"], "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_tasks",
            "description": "用户想知道自己有哪些事情要做、有没有遗漏、某件事是否记过时，读取此人的已保存待办。泛问所有安排时留空参数；查特定事项才传关键词。回顾刚才聊了什么时使用聊天历史。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "可选事项关键词，查找较早保存的任务"},
                    "offset": {"type": "integer", "description": "分页偏移，默认0，每页20条"},
                    "status": {"type": "string", "enum": ["active", "done", "all"], "description": "active查未完成，done查已完成，all查全部；查询某任务是否完成时用all"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_memory",
            "description": "检索用户明确保存的长期目标、偏好及相关待办；列表不全或需要旧信息时使用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要找的目标或事项关键词"},
                    "offset": {"type": "integer", "description": "分页偏移，默认0"},
                },
                "required": ["query"], "additionalProperties": False,
            },
        },
    },
]

CONFIRM_WORDS = {"确认", "确认保存", "好", "好的", "可以", "行", "没问题", "就这个", "就这样", "保存吧", "记下来吧", "对", "是的", "嗯", "ok", "yes"}
DELETE_TOOL = {
    "type": "function",
    "function": {
        "name": "delete_tasks",
        "description": "按用户明确指示删除本人已保存的待办或子截止事项。一次调用可处理多项。过期时间由程序核对。",
        "parameters": {
            "type": "object",
            "properties": {
                "titles": {"type": "array", "maxItems": 20, "items": {"type": "string"},
                           "description": "用户要删除的名称。子项可用 主任务 / 子事项 精确指定。"},
                "expired": {"type": "boolean", "description": "仅当明确要求清理所有过期事项时为真；限定某个活动、日期或事项时用 titles。"},
            },
            "additionalProperties": False,
        },
    },
}
CANCEL_WORDS = {"取消", "取消保存", "算了", "先不记", "不用了", "不保存", "不要保存", "先不保存"}

COMPLETE_TOOL = {"type": "function", "function": {
    "name": "complete_task", "description": "用户明确报告已完成、已提交，或要求标记完成时，更新真实完成状态，保留任务记录。",
    "parameters": {"type": "object", "properties": {"title": {"type": "string"}},
                   "required": ["title"], "additionalProperties": False}}}
PROGRESS_TOOL = {"type":"function","function":{
    "name":"record_task_progress","description":"用户明确报告任务部分进度时，记录状态与用户给出的剩余分钟数。实际用时可选，不猜完成比例或时长。",
    "parameters":{"type":"object","properties":{
        "title":{"type":"string"},"status":{"type":"string","enum":["todo","doing","partial","done"]},
        "remaining_minutes":{"type":"integer"},"actual_minutes":{"type":"integer"},"feedback":{"type":"string"}},
        "required":["title","status","remaining_minutes"],"additionalProperties":False}}}
TIME_TOOL = {"type":"function","function":{
    "name":"record_task_time","description":"用户报告实际学习用时时调用。minutes是分钟，mode=increment表示本次增量，total表示用户明确提供的累计值；只记时长不标记完成、不减剩余工作量。",
    "parameters":{"type":"object","properties":{
        "title":{"type":"string"},"minutes":{"type":"integer"},"mode":{"type":"string","enum":["increment","total"]}},
        "required":["title","minutes","mode"],"additionalProperties":False}}}
UPDATE_TASK_TOOL = {"type": "function", "function": {
    "name": "update_task_schedule",
    "description": "修改已保存事项（作业、考试、课程或其他待办）的开始时间或截止时间。用户说某个已有事项改到某天/某个时间时使用；考试也按任务处理，不要调用 preview_exam_change。",
    "parameters": {"type": "object", "properties": {
        "title": {"type": "string", "description": "已保存任务的名称"},
        "start_at": {"type": ["string", "null"], "description": "新的开始时间，ISO 8601（带 +08:00）或 YYYY-MM-DD；不改则省略"},
        "due_at": {"type": ["string", "null"], "description": "新的截止时间，ISO 8601（带 +08:00）或 YYYY-MM-DD；不改则省略"}},
        "required": ["title"], "additionalProperties": False}}}

PREVIEW_TOOL = {"type": "function", "function": {
    "name": "preview_exam_change",
    "description": "旧的考试改期预览工具，仅用于已有考试记录且用户明确要求传统改期预览；普通任务修改开始/截止时间请使用 update_task_schedule。",
    "parameters": {"type": "object", "properties": {
        "notice_text": {"type": "string", "description": "用户粘贴的通知原文（保留原文，用于保存与展示）"},
        "title": {"type": "string", "description": "通知里的考试/课程名称（可选）"},
        "new_start": {"type": "string", "description": "明确的新考试时间，必须带+08:00时区"}},
        "required": ["notice_text", "new_start"], "additionalProperties": False}}}

@dataclass
class AgentReply:
    text: str
    focus_action_id: str | None = None
    reset_history: bool = False
    sensitive: bool = False


def is_notice(text):
    if len(text) < 120 or not re.search(r"通知|公告|活动安排", text[:160]):
        return False
    if re.match(r"(?:请)?(?:帮我)?(?:查询|查找|搜索|解释|分析|翻译|判断|检查)", text.strip()):
        return False
    return bool(re.search(r"\d{1,2}月\d{1,2}日", text) and ("截止" in text or text.count("\n") >= 2))


def date_label(value, now):
    parsed = datetime.fromisoformat(value if len(value) > 10 else value + "T23:59:59+08:00")
    label = day_label(parsed.date(), now.date())
    if len(value) > 10:
        label += parsed.strftime(" %H:%M")
    return label, parsed < now


def format_tasks(tasks, *, first_number=None):
    blocks = []
    now = datetime.now(CHINA_TIMEZONE)
    for number, task in enumerate(sorted(tasks, key=first_task_date), start=first_number or 1):
        prefix = f"{number}. " if first_number is not None or len(tasks) > 1 else ""
        indent = " " * len(prefix)
        title = " ".join(task["title"].splitlines())
        notes = " ".join(task["notes"].splitlines())
        # Older records sometimes put the full instruction in the title and its short action in notes.
        if notes and title.endswith(notes) and re.match(r"^\d{1,2}月\d{1,2}日", title) and len(title) > len(notes):
            title, notes = notes, title
        title = re.sub(r"([\\*_])", r"\\\1", title)
        lines = [f"{prefix}**{title}**"]
        if task.get("status"):
            lines.append(f"{indent}- 状态：" + {"done": "已完成", "doing": "进行中", "todo": "未完成"}.get(task["status"], task["status"]))
        for field, label, warning in (("start_at", "开始时间", "已过去"), ("due_at", "截止时间", "已过期"), ("event_at", "活动时间", "已过去")):
            if task.get(field):
                when, past = date_label(task[field], now)
                lines.append(f"{indent}- {label}：{when}" + (f"（{warning}）" if past else ""))
        deadlines = sorted(task.get("deadlines", []), key=lambda item: (date_label(item["due_at"], now)[1], item["due_at"]))
        for deadline in deadlines:
            when, past = date_label(deadline["due_at"], now)
            qualifiers = [deadline["condition"], "已过期，需核对是否补办" if past else ""]
            detail = "；".join(filter(None, qualifiers))
            lines.append(f"{indent}- {deadline['title']}：{when} 截止" + (f"（{detail}）" if detail else ""))
        if notes:
            lines.append(f"{indent}- 备注：{notes}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def preview_reply(preview):
    if preview["status"] != "pending":
        return AgentReply("刚才的安排已经处理过了，可以问我“我的待办”。")
    return AgentReply(
        "我帮你记下这件事，确认吗？\n" + format_tasks(preview["tasks"])
        if len(preview["tasks"]) == 1 else "这几件事都记为待办，确认吗？\n" + format_tasks(preview["tasks"]),
        preview["action_id"],
    )


class AgentHarness:
    def __init__(self, task_store, long_memory=None, runtime=None):
        self.runtime = runtime
        self.task_store = task_store
        self.long_memory = long_memory if long_memory is not None else LongTermMemory(task_store.path.with_name("long_term_memory.sqlite3"))
        self._exam_pending = {}

    def reply_sent(self, scope, reply):
        self.task_store.set_focus(scope, reply.focus_action_id)

    def query_tasks(self, scope, query="", offset=0, status="active"):
        result = self.task_store.list_tasks(scope, query, offset, status=status)
        print("工具调用：list_tasks；状态：已查询。", flush=True)
        if not result["tasks"]:
            return AgentReply("没有找到相关任务。" if query or offset else ("暂无已完成任务。" if status == "done" else "现在还没有未完成的待办。"))
        heading = {"active": "你的待办：\n", "done": "已完成的任务：\n", "all": "你的全部任务：\n"}[status] if result["total"] <= 20 else f"共找到 {result['total']} 条，显示第 {offset + 1}—{offset + len(result['tasks'])} 条：\n"
        return AgentReply(heading + "\n" + format_tasks(result["tasks"], first_number=offset + 1))

    def query_memory(self, scope, query="", offset=0):
        result = self.long_memory.search(scope, query, offset)
        if not result["items"]:
            return AgentReply("没有找到长期记录。你可以说“记住：……”来保存目标或偏好。")
        lines = [f"{number}. {note['content'][:500]}" + ("（较长内容已收起）" if len(note["content"]) > 500 else "") for number, note in enumerate(result["items"][:10], start=offset + 1)]
        if result["total"] > offset + len(lines):
            lines.append(f"共 {result['total']} 条，可按关键词继续查找。")
        return AgentReply("我长期记着这些：\n" + "\n".join(lines))

    def save_tasks(self, scope, message_id, tasks, text):
        saved = self.task_store.save(scope, message_id, tasks, text)
        reply="已记下：" + ("\n\n" if len(saved) > 1 else "") + format_tasks(saved)
        if any(t.get('scheduling',{}).get('eligible') is False for t in saved):
            reply+='\n任务已保存，但暂不具备排程资格，尚未安排进学习计划。'
            reasons={'NO_ACTIVE_GOAL':'尚无有效学习目标','MULTIPLE_ACTIVE_GOALS':'存在多个目标，尚未明确关联目标','GOAL_NOT_ACTIVE':'关联目标未启用'}
            labels={reasons.get(t.get('scheduling',{}).get('reason')) for t in saved if t.get('scheduling',{}).get('eligible') is False}
            if any(labels):
                reply+='原因：'+'；'.join(sorted(label for label in labels if label))+'。'
        return AgentReply(reply)

    def _context(self,scope,text):
        return {
            "saved_tasks":self.task_store.get_context(scope,text),
            "completed_tasks":[{k:t[k] for k in ('title','due_at','status') if k in t}
                               for t in self.task_store.list_tasks(scope,status='done')['tasks'][:8]],
            "long_term_notes":self.long_memory.context(scope,text),
            "backend_mode":getattr(self.task_store,'backend_mode','local'),
            "reminders_enabled":False if getattr(self.task_store,'backend_mode','')=='http' else None,
        }

    def confirm(self, scope, preview):
        tasks = self.task_store.confirm(scope, preview["action_id"])
        print("操作：confirm_tasks；状态：已保存并重查。", flush=True)
        return AgentReply("已记下：" + ("\n\n" if len(tasks) > 1 else "") + format_tasks(tasks), preview["action_id"])

    def build_tools(self, notice_mode=False):
        """可用工具列表：改期工具只要后端支持就始终暴露，是否调用由提示词约束。"""
        tools = [*TOOLS, DELETE_TOOL, COMPLETE_TOOL, UPDATE_TASK_TOOL]
        if hasattr(self.task_store, "record_progress"):
            tools += [PROGRESS_TOOL, TIME_TOOL]
        # 统一任务模型：不再向模型暴露旧的考试改期工具；
        # 任务时间修改走 update_task_schedule。
        if notice_mode:
            tools = deepcopy(tools)
            save = next((t for t in tools if t["function"]["name"] == "save_tasks"), None)
            if save is not None:
                save["function"]["parameters"]["properties"]["tasks"]["maxItems"] = 1
                save["function"]["description"] = (
                    "从当前通知提取并保存一个主任务；普通课程/作业通知使用此工具。"
                )
            tools = [t for t in tools if t["function"]["name"] != "delete_tasks"]
        return tools

    def _format_exam_preview(self, result):
        notice = result["notice"]
        exam = result["exam"]
        preview = result["preview"]
        capacity = preview.get("capacity") or {}
        lines = [
            "通知原文：" + (notice.get("text") or "").strip()[:500],
            f"匹配考试：{exam.get('title') or exam.get('id')}（{exam.get('date') or ''}）",
            "原时间：" + (preview.get("old") or "未提供"),
            "新时间：" + (preview.get("new") or "未提供"),
        ]
        affected = [
            item for item in preview.get("changes", [])
            if str(item.get("label", "")).startswith(("学习块调整", "移出", "新增"))
        ]
        if affected:
            lines.append("受影响计划：")
            for item in affected[:5]:
                lines.append(f"- {item.get('label')}：{item.get('before')} → {item.get('after')}")
        else:
            lines.append("受影响计划：无学习块变化。")
        unplaced = int(capacity.get("unplaced_minutes") or 0)
        if unplaced:
            lines.append(
                f"排程缺口：需要 {capacity.get('required_minutes', 0)} 分钟，"
                f"已排 {capacity.get('kept_minutes', 0)} 分钟，未排 {unplaced} 分钟。"
            )
        else:
            lines.append(
                f"排程缺口：无（需要 {capacity.get('required_minutes', 0)} 分钟，"
                f"已排 {capacity.get('kept_minutes', 0)} 分钟）。"
            )
        lines.append("目前只是改期预览，考试时间和正式计划尚未修改。")
        code = preview.get("confirm_code")
        lines.append(f"回复「确认 {code}」应用；{preview.get('expires_at')} 前有效。")
        return "\n".join(lines)

    def _confirm_exam(self, scope, code=None):
        pending = self._exam_pending.get(scope)
        if not pending:
            return AgentReply("现在没有待确认的考试改期预览；如果刚重启过机器人，A 目前不能自动恢复草稿，请重新发送通知生成预览。")
        if code:
            allowed = {str(pending["code"]).lower(), str(pending["id"]).lower()}
            if code.strip().lower() not in allowed:
                return AgentReply("确认编号不匹配，本次没有提交；请使用预览里给出的编号。")
        try:
            result = self.task_store.confirm_exam_preview(
                scope, pending["id"], expected_version=pending.get("version")
            )
        except TaskValidationError as error:
            code = getattr(error, "code", None)
            messages = {
                "PREVIEW_EXPIRED": "预览已过期，考试和计划都没有修改；请重新发送通知生成新预览。",
                "VERSION_CONFLICT": "考试或计划已有更新，本次没有提交；请重新获取最新课表/计划后再生成预览。",
                "PREVIEW_NOT_PENDING": "该预览已经确认或取消，本次没有重复提交。",
                "EXAM_NOT_FOUND": "未找到对应考试，本次没有修改。",
                "NOTICE_NOT_FOUND": "原始通知记录不存在，本次没有修改。",
            }
            if code in {"PREVIEW_EXPIRED", "PREVIEW_NOT_PENDING"}:
                self._exam_pending.pop(scope, None)
            return AgentReply(messages.get(code, str(error)))

        self._exam_pending.pop(scope, None)
        duplicate = bool(result.get("duplicate"))
        prefix = "这次改期已经确认过，没有重复写入。" if duplicate else "已确认并写入正式数据。"
        applied = result.get("applied") or {}
        expected_start = pending.get("new")
        try:
            workspace = self.task_store._workspace(scope)
        except TaskValidationError:
            return AgentReply(prefix + "\n后端确认结果已返回，但工作台复核失败；请稍后在网页核对。")

        exams = workspace.get("exams") or workspace.get("events") or []
        exam = next((e for e in exams if e.get("id") == pending["exam_id"]), None)
        plans = workspace.get("plans") or []
        plan = next((p for p in plans if p.get("id") == applied.get("plan_id")), None)
        exam_change = applied.get("exam") or {}
        problems = []
        if exam is None:
            problems.append("考试未在工作台找到")
        else:
            if expected_start and exam.get("start_at") != expected_start:
                problems.append(f"考试时间为 {exam.get('start_at')}，与预览的新时间 {expected_start} 不一致")
            expected_version = exam_change.get("exam_version")
            if expected_version is not None and int(exam.get("version") or 0) != int(expected_version):
                problems.append(f"考试版本为 {exam.get('version')}，与确认结果 {expected_version} 不一致")
        if plan is None:
            problems.append("确认后的计划未在工作台找到")
        else:
            if applied.get("plan_version") is not None and int(plan.get("version") or 0) != int(applied["plan_version"]):
                problems.append(f"计划版本为 {plan.get('version')}，与确认结果 {applied['plan_version']} 不一致")
        if problems:
            return AgentReply(prefix + "\n但工作台复核发现不一致：" + "；".join(problems) + "。请到网页核对，不要当作已同步。")

        lines = [prefix]
        lines.append(
            f"考试：{exam.get('title') or pending['exam_id']}，"
            f"{exam.get('start_at')}（版本 {exam.get('version')}）"
        )
        lines.append(
            f"当前计划：第 {plan.get('version')} 版，"
            f"needs_adjustment={bool(plan.get('needs_adjustment'))}"
        )
        return AgentReply("\n".join(lines))

    async def handle(self, text, api_key, scope, message_id, history, on_text=None):
        token=None
        try:
            if hasattr(self.task_store,'begin_turn'):
                token=self.task_store.begin_turn(scope)
            normalized = text.strip(" \t\r\n。！!?.？~～").lower()
            if normalized in {"打开看板", "打开我的任务看板", "查看网页", "打开网页", "发一下计划表", "任务网页"}:
                if hasattr(self.task_store, "dashboard_link"):
                    return AgentReply("[打开我的任务看板](" + self.task_store.dashboard_link(scope) + ")\n链接短时有效，请勿转发。", sensitive=True)
                return AgentReply("当前 Agent 尚未提供网页入口，请检查网页链接配置。")
            exam_confirm = re.fullmatch(r"确认\s*([A-Za-z0-9_-]{3,})", normalized)
            if exam_confirm and scope in self._exam_pending:
                return await asyncio.to_thread(self._confirm_exam, scope, exam_confirm.group(1))
            quick = explicit_task_command(text)
            if quick:
                action, title = quick
                candidates = (await asyncio.to_thread(self.task_store.list_tasks,scope,query=title,status='all'))['tasks']
                if any(title in t["title"] for t in candidates):
                    if action == "delete":
                        return AgentReply(await asyncio.to_thread(self.task_store.delete_tasks,scope,message_id,titles=[title]))
                    return AgentReply(await asyncio.to_thread(self.task_store.complete_task,scope,message_id,title))
            if hasattr(self.task_store, "quick_preview"):
                quick_preview = self.task_store.quick_preview(scope, text)
                if quick_preview is not None:
                    return AgentReply(quick_preview)
            remember = re.fullmatch(r"(?:请)?(?:帮我)?(?:长期)?记住[：:，,\s]*(.+)", text, re.DOTALL)
            if remember and not text.rstrip().endswith(("?", "？")) and remember.group(1).strip("？?。 ") not in {"了吗", "了么", "吗", "什么", "了没有"}:
                content = remember.group(1).strip()
                try:
                    changed = self.long_memory.remember(scope, message_id, content)
                except ValueError as error:
                    return AgentReply(str(error))
                print("长期记忆：已处理明确保存请求。", flush=True)
                return AgentReply("已长期记住：" + content if changed else "这条保存请求已经处理过了，可以问我“我的长期记忆”核对。")
            if normalized == "清空长期记忆":
                count = self.long_memory.forget(scope)
                return AgentReply(f"已清除 {count} 条长期记录和最近聊天上下文，已保存待办仍保留。", reset_history=True)
            forget = re.fullmatch(r"(?:请)?忘记(?:这条)?[：:\s]+(.+)", text, re.DOTALL)
            if forget:
                count = self.long_memory.forget(scope, forget.group(1).strip())
                return AgentReply("已忘记这条长期记录，并清空最近聊天上下文。" if count else "没有找到完全相同的记录，可以先问我“我的长期记忆”。", reset_history=bool(count))
            if normalized in {"我的长期记忆", "长期记忆", "你记住了什么"}:
                return self.query_memory(scope)
            legacy_command = re.fullmatch(r"(确认|取消)(?:保存)?\s*(T[0-9A-F]{10})", text, re.IGNORECASE)
            if legacy_command:
                operation, action_id = legacy_command.group(1), legacy_command.group(2).upper()
                if operation == "取消":
                    self.task_store.cancel(scope, action_id)
                    return AgentReply("好，这件事先不记。")
                return await asyncio.to_thread(self.confirm,scope,{"action_id":action_id})
            if normalized in CONFIRM_WORDS:
                focused = self.task_store.get_focus(scope)
                if focused:
                    return await asyncio.to_thread(self.confirm,scope,focused)
                pending = self.task_store.get_pending(scope)
                if pending:
                    return preview_reply(pending)
                if normalized in {"确认", "确认保存"}:
                    return AgentReply("你想确认哪件事？告诉我要记录的内容就好。")
            if normalized in CANCEL_WORDS:
                focused = self.task_store.get_focus(scope) or self.task_store.get_pending(scope)
                if focused:
                    self.task_store.cancel(scope, focused["action_id"])
                    return AgentReply("好，先不记：" + format_tasks(focused["tasks"]))
                return AgentReply("好。")
            if normalized in {"我的待办", "查看待办", "待办列表"}:
                return await asyncio.to_thread(self.query_tasks,scope)
            if normalized in {"已完成任务", "我的已完成任务", "查看已完成任务"}:
                return await asyncio.to_thread(self.query_tasks,scope,status='done')
            if normalized in {"全部任务", "查看全部任务", "我的全部任务"}:
                return await asyncio.to_thread(self.query_tasks,scope,status='all')
            if normalized in {"清理过期任务", "清除过期任务", "删除过期任务", "过期任务清除"}:
                return AgentReply(await asyncio.to_thread(self.task_store.delete_tasks,scope,message_id,expired=True))
            if getattr(self.task_store,'backend_mode','')=='http' and re.fullmatch(r'(?:确认|取消)\s*T\d+',text.strip(),re.I):
                return AgentReply('本轮尚未接入 B 的正式考试改期确认；本次未修改考试或计划，请使用网页的有效预览确认入口。')
            pending = self.task_store.get_pending(scope)
            clean_text = html.unescape(text).replace("\u00a0", " ")
            errand = simple_errand(clean_text, datetime.now(CHINA_TIMEZONE).date())
            if errand:
                return await asyncio.to_thread(self.save_tasks,scope,message_id,[errand],text)
            notice_mode = is_notice(clean_text)
            # 能力始终对模型可见；是否调用由系统提示的业务规则约束，不靠关键词猜测。
            available_tools = self.build_tools(notice_mode)
            deletion_requested = not mutation_blocked(clean_text, "delete")
            if completion_signal(clean_text) and not deletion_signal(clean_text):
                deletion_requested = False
            context = await asyncio.to_thread(self._context,scope,text)
            draft = pending["tasks"] if pending else None
            if self.runtime is not None:
                def execute(calls):
                    return self.execute_calls(calls, scope, message_id, text, notice_mode, deletion_requested).text
                reply = await self.runtime.run(clean_text, history, available_tools, draft, context, notice_mode, execute)
                return AgentReply(reply)
            message = await generate_message(
                clean_text, api_key, history=history, tools=available_tools, on_text=on_text,
                notice_mode=notice_mode, task_context=draft, persistent_context=context,
            )
            tool_calls = message.get("tool_calls") or []
            if not tool_calls:
                return AgentReply(message["content"].strip())
            return await asyncio.to_thread(self.execute_calls,tool_calls,scope,message_id,text,notice_mode,deletion_requested)
        except TaskValidationError as error:
            return AgentReply(str(error))
        finally:
            if token is not None:
                self.task_store.end_turn(token)

    def execute_calls(self, tool_calls, scope, message_id, text, notice_mode, deletion_requested):
        if len(tool_calls) > 4:
            return AgentReply("事项比较多，先分成几件告诉我吧，这次还没有保存。")
        proposed_tasks = []
        queries = []
        for tool_call in tool_calls:
            function = tool_call.get("function", {})
            arguments_text = function.get("arguments", "{}")
            if not isinstance(arguments_text, str) or len(arguments_text) > 12000:
                raise TaskValidationError("刚才没整理好，请换句话告诉我，这次还没有保存。")
            try:
                arguments = json.loads(arguments_text)
            except ValueError:
                raise TaskValidationError("刚才没整理好，请重试，这次还没有保存。") from None
            if not isinstance(arguments, dict):
                raise TaskValidationError("刚才没整理好，请重新描述。")
            name = function.get("name")
            if name in {'record_task_progress','record_task_time'}:
                allowed={'title','status','remaining_minutes','actual_minutes','feedback'} if name=='record_task_progress' else {'title','minutes','mode'}
                required={'title','status','remaining_minutes'} if name=='record_task_progress' else {'title','minutes','mode'}
                if (notice_mode or len(tool_calls)!=1 or set(arguments)-allowed or not required<=set(arguments)
                        or mutation_blocked(text,'complete') or not hasattr(self.task_store,'record_progress')):
                    raise TaskValidationError('请明确说明任务及实际进度或用时，本次未修改。')
                method=self.task_store.record_progress if name=='record_task_progress' else self.task_store.record_task_time
                return AgentReply(method(scope,message_id,**arguments))
            if name == "complete_task":
                if (notice_mode or len(tool_calls) != 1 or set(arguments) != {"title"}
                        or mutation_blocked(text, "complete")):
                    raise TaskValidationError("请明确指出已完成的事项，这次没有更新。")
                return AgentReply(self.task_store.complete_task(scope, message_id, arguments["title"]))
            if name == "update_task_schedule":
                if (notice_mode or len(tool_calls) != 1
                        or set(arguments) - {"title", "start_at", "due_at"}
                        or not isinstance(arguments.get("title"), str)
                        or ("start_at" not in arguments and "due_at" not in arguments)
                        or mutation_blocked(text, "complete")):
                    raise TaskValidationError("请明确要修改的已保存事项，以及新的开始时间或截止时间。")
                result = self.task_store.update_task_schedule(
                    scope, arguments["title"],
                    start_at=arguments.get("start_at"),
                    due_at=arguments.get("due_at"),
                )
                return AgentReply(result["message"])
            if name == "preview_exam_change":
                if (len(tool_calls) != 1
                        or not {"notice_text", "new_start"} <= set(arguments)
                        or set(arguments) - {"notice_text", "title", "new_start"}
                        or not hasattr(self.task_store, "plan_preview")
                        or re.search(r"不要|假如|如果", text)):
                    raise TaskValidationError("本次未生成改期预览，请明确通知原文和新考试时间。")
                existing = self._exam_pending.get(scope)
                if existing:
                    raise TaskValidationError(
                        f"已经有一份待确认的改期预览（{existing.get('code')}）。"
                        "请先确认它，或等它过期后再生成新的预览。"
                    )
                result = self.task_store.plan_preview(
                    scope,
                    notice_text=arguments["notice_text"],
                    new_start=arguments["new_start"],
                    title=arguments.get("title"),
                    wecom_msg_id=message_id,
                )
                preview = result["preview"]
                self._exam_pending[scope] = {
                    "id": preview.get("id"),
                    "code": preview.get("confirm_code"),
                    "version": preview.get("expected_version"),
                    "exam_id": result["exam"].get("id"),
                    "new": preview.get("new"),
                }
                print("工具调用：preview_exam_change；状态：已生成 B 预览，等待用户确认。", flush=True)
                return AgentReply(self._format_exam_preview(result))
            if name == "delete_tasks":
                if (not deletion_requested or notice_mode or len(tool_calls) != 1
                        or set(arguments) - {"titles", "expired"}):
                    raise TaskValidationError("请单独告诉我要删除的具体事项，这次没有执行。")
                if arguments.get("expired") and not re.search(r"过期|超期|逾期|已截止", text):
                    raise TaskValidationError("请指明要删除的事项，或说“清理过期任务”。")
                return AgentReply(self.task_store.delete_tasks(scope, message_id, **arguments))
            if notice_mode and name != "save_tasks":
                raise TaskValidationError("这条通知尚未整理成待办，请重发一次；本次没有保存。")
            if name in {"list_tasks", "search_memory"} and not set(arguments) - ({"query", "offset", "status"} if name == "list_tasks" else {"query", "offset"}):
                query, offset = arguments.get("query", ""), arguments.get("offset", 0)
                status = arguments.get("status", "active")
                if not isinstance(status, str) or status not in {"active", "done", "all"}:
                    raise TaskValidationError("任务状态不正确，请重新查询。")
                if not isinstance(query, str) or len(query) > 200 or type(offset) is not int or not 0 <= offset <= 10000:
                    raise TaskValidationError("查询条件不正确，请换个关键词。")
                queries.append((name, query, offset, status))
            elif name == "save_tasks" and set(arguments) == {"tasks"}:
                validator=getattr(self.task_store,'validate_proposals',validate_tasks)
                proposed_tasks.extend(validator(arguments['tasks']))
            else:
                raise TaskValidationError("这个操作还没接入，暂时没有执行。")
        if proposed_tasks:
            proposed_tasks = getattr(self.task_store,'validate_proposals',validate_tasks)(proposed_tasks)
            if notice_mode and len(proposed_tasks) != 1:
                raise TaskValidationError("这条通知还需要合并成一个主任务，请重试；本次没有保存。")
        parts = []
        for name, query, offset, status in queries:
            if name == "list_tasks":
                parts.append(self.query_tasks(scope, query, offset, status=status).text)
            else:
                parts.append(self.query_memory(scope, query, offset).text)
                parts.append(self.query_tasks(scope, query, offset).text)
        if proposed_tasks:
            parts.append(self.save_tasks(scope, message_id, proposed_tasks, text).text)
        return AgentReply("\n\n".join(parts))
