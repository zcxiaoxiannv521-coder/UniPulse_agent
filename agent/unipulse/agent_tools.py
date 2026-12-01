import json
import html
import re
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime

from llm_client import generate_message
from long_term_memory import LongTermMemory
from task_dates import day_label, simple_errand
from task_store import CHINA_TIMEZONE, TaskValidationError, first_task_date, validate_tasks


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

@dataclass
class AgentReply:
    text: str
    focus_action_id: str | None = None
    reset_history: bool = False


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
        for field, label, warning in (("due_at", "截止时间", "已过期"), ("event_at", "活动时间", "已过去")):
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

    def reply_sent(self, scope, reply):
        self.task_store.set_focus(scope, reply.focus_action_id)

    def query_tasks(self, scope, query="", offset=0):
        result = self.task_store.list_tasks(scope, query, offset)
        print("工具调用：list_tasks；状态：已查询。", flush=True)
        if not result["tasks"]:
            return AgentReply("没有找到相关待办。" if query or offset else "现在还没有已保存的待办。")
        heading = "你的待办：\n" if result["total"] <= 20 else f"共找到 {result['total']} 条，显示第 {offset + 1}—{offset + len(result['tasks'])} 条：\n"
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
        return AgentReply("已记下：" + ("\n\n" if len(saved) > 1 else "") + format_tasks(saved))

    def confirm(self, scope, preview):
        tasks = self.task_store.confirm(scope, preview["action_id"])
        print("操作：confirm_tasks；状态：已保存并重查。", flush=True)
        return AgentReply("已记下：" + ("\n\n" if len(tasks) > 1 else "") + format_tasks(tasks), preview["action_id"])

    async def handle(self, text, api_key, scope, message_id, history, on_text=None):
        try:
            normalized = text.strip(" \t\r\n。！!?.？~～").lower()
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
                return self.confirm(scope, {"action_id": action_id})
            if normalized in CONFIRM_WORDS:
                focused = self.task_store.get_focus(scope)
                if focused:
                    return self.confirm(scope, focused)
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
                return self.query_tasks(scope)
            if normalized in {"清理过期任务", "清除过期任务", "删除过期任务", "过期任务清除"}:
                return AgentReply(self.task_store.delete_tasks(scope, message_id, expired=True))
            pending = self.task_store.get_pending(scope)
            clean_text = html.unescape(text).replace("\u00a0", " ")
            errand = simple_errand(clean_text, datetime.now(CHINA_TIMEZONE).date())
            if errand:
                return self.save_tasks(scope, message_id, [errand], text)
            notice_mode = is_notice(clean_text)
            available_tools = TOOLS
            deletion_requested = bool(re.search(r"删|清理|清除|移除|去掉|从.{0,12}划掉", clean_text))
            if deletion_requested and not notice_mode:
                available_tools = [*TOOLS, DELETE_TOOL]
            if notice_mode:
                available_tools = deepcopy(TOOLS[:1])
                available_tools[0]["function"]["parameters"]["properties"]["tasks"]["maxItems"] = 1
                available_tools[0]["function"]["description"] = "从当前通知提取并保存一个主任务，保留活动时间和必要截止点。"
            context = {
                "saved_tasks": self.task_store.get_context(scope, text),
                "long_term_notes": self.long_memory.context(scope, text),
            }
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
            return self.execute_calls(tool_calls, scope, message_id, text, notice_mode, deletion_requested)
        except TaskValidationError as error:
            return AgentReply(str(error))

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
            if name == "delete_tasks":
                if (not deletion_requested or notice_mode or len(tool_calls) != 1
                        or set(arguments) - {"titles", "expired"}):
                    raise TaskValidationError("请单独告诉我要删除的具体事项，这次没有执行。")
                if arguments.get("expired") and not re.search(r"过期|超期|逾期|已截止", text):
                    raise TaskValidationError("请指明要删除的事项，或说“清理过期任务”。")
                return AgentReply(self.task_store.delete_tasks(scope, message_id, **arguments))
            if notice_mode and name != "save_tasks":
                raise TaskValidationError("这条通知尚未整理成待办，请重发一次；本次没有保存。")
            if name in {"list_tasks", "search_memory"} and not set(arguments) - {"query", "offset"}:
                query, offset = arguments.get("query", ""), arguments.get("offset", 0)
                if not isinstance(query, str) or len(query) > 200 or type(offset) is not int or not 0 <= offset <= 10000:
                    raise TaskValidationError("查询条件不正确，请换个关键词。")
                queries.append((name, query, offset))
            elif name == "save_tasks" and set(arguments) == {"tasks"}:
                proposed_tasks.extend(validate_tasks(arguments["tasks"]))
            else:
                raise TaskValidationError("这个操作还没接入，暂时没有执行。")
        if proposed_tasks:
            proposed_tasks = validate_tasks(proposed_tasks)
            if notice_mode and len(proposed_tasks) != 1:
                raise TaskValidationError("这条通知还需要合并成一个主任务，请重试；本次没有保存。")
        parts = []
        for name, query, offset in queries:
            if name == "list_tasks":
                parts.append(self.query_tasks(scope, query, offset).text)
            else:
                parts.append(self.query_memory(scope, query, offset).text)
                parts.append(self.query_tasks(scope, query, offset).text)
        if proposed_tasks:
            parts.append(self.save_tasks(scope, message_id, proposed_tasks, text).text)
        return AgentReply("\n\n".join(parts))
