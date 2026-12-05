import json
import re
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from long_term_memory import retrieval_query, search_terms
from task_deletion import plan_deletion


CHINA_TIMEZONE = timezone(timedelta(hours=8))


class TaskValidationError(ValueError):
    pass


def first_task_date(task):
    dates = [task.get("start_at"), task.get("due_at"), task.get("event_at")]
    dates.extend(item["due_at"] for item in task.get("deadlines", []))
    return min((value for value in dates if value), default="9999-99-99")


def validate_date(value):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 40:
        raise TaskValidationError("请提供明确日期或带时区的时间。")
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return date.fromisoformat(value).isoformat()
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError("missing timezone")
        return parsed.astimezone(CHINA_TIMEZONE).isoformat(timespec="seconds")
    except ValueError:
        raise TaskValidationError("日期无效，请补充具体日期；时间需包含时区。") from None


def validate_tasks(tasks):
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= 5:
        raise TaskValidationError("一次请整理 1 到 5 条待办。")
    validated = []
    for task in tasks:
        if not isinstance(task, dict) or set(task) - {"title", "due_at", "notes", "event_at", "deadlines"}:
            raise TaskValidationError("待办字段不正确，请重新整理。")
        title = task.get("title")
        notes = task.get("notes", "")
        due_at = task.get("due_at")
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 120:
            raise TaskValidationError("待办标题需为 1 到 120 个字符。")
        if not isinstance(notes, str) or len(notes) > 1000:
            raise TaskValidationError("待办备注不能超过 1000 个字符。")
        item = {"title": title.strip(), "due_at": validate_date(due_at), "notes": notes.strip()}
        if task.get("event_at") is not None:
            item["event_at"] = validate_date(task["event_at"])
        deadlines = task.get("deadlines", [])
        if not isinstance(deadlines, list) or len(deadlines) > 5:
            raise TaskValidationError("一项通知最多整理五个关键截止点。")
        if deadlines:
            item["deadlines"] = []
        for deadline in deadlines:
            if not isinstance(deadline, dict) or set(deadline) - {"title", "due_at", "condition"}:
                raise TaskValidationError("截止事项格式不正确，请重新整理。")
            name, condition = deadline.get("title"), deadline.get("condition", "")
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 or not isinstance(condition, str) or len(condition) > 100:
                raise TaskValidationError("请简要说明截止事项及适用条件。")
            when = validate_date(deadline.get("due_at"))
            if when is None:
                raise TaskValidationError("关键截止点必须有原文支持的明确日期。")
            item["deadlines"].append({"title": name.strip(), "due_at": when, "condition": condition.strip()})
        validated.append(item)
    return validated


class TaskStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS task_previews ("
                "action_id TEXT PRIMARY KEY, scope TEXT NOT NULL, source_message_id TEXT NOT NULL, "
                "source_text TEXT NOT NULL, tasks_json TEXT NOT NULL, expires_at REAL NOT NULL, "
                "status TEXT NOT NULL, UNIQUE(scope, source_message_id))"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS tasks ("
                "task_id TEXT PRIMARY KEY, scope TEXT NOT NULL, action_id TEXT NOT NULL, "
                "position INTEGER NOT NULL, title TEXT NOT NULL, due_at TEXT, notes TEXT NOT NULL, "
                "status TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(action_id, position))"
            )
            connection.execute("CREATE INDEX IF NOT EXISTS tasks_scope ON tasks(scope)")
            if "details_json" not in {row[1] for row in connection.execute("PRAGMA table_info(tasks)")}:
                connection.execute("ALTER TABLE tasks ADD COLUMN details_json TEXT NOT NULL DEFAULT '{}'")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS task_focus (scope TEXT PRIMARY KEY, action_id TEXT NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS task_deletions (scope TEXT NOT NULL, message_id TEXT NOT NULL, "
                "reply TEXT NOT NULL, PRIMARY KEY(scope, message_id))"
            )

    def prepare(self, scope, message_id, tasks, source_text):
        tasks = validate_tasks(tasks)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT action_id, tasks_json, expires_at, status FROM task_previews "
                "WHERE scope = ? AND source_message_id = ?", (scope, message_id),
            ).fetchone()
            if existing:
                return self._preview(existing)
            action_id = "T" + uuid4().hex[:10].upper()
            expires_at = time.time() + 1800
            connection.execute(
                "UPDATE task_previews SET status = 'superseded' WHERE scope = ? AND status = 'pending'",
                (scope,),
            )
            connection.execute(
                "INSERT INTO task_previews VALUES (?, ?, ?, ?, ?, ?, 'pending')",
                (action_id, scope, message_id, source_text, json.dumps(tasks, ensure_ascii=False), expires_at),
            )
        return {"action_id": action_id, "tasks": tasks, "expires_at": expires_at, "status": "pending"}

    @staticmethod
    def _preview(row):
        return {"action_id": row[0], "tasks": json.loads(row[1]), "expires_at": row[2], "status": row[3]}

    def get_pending(self, scope):
        with closing(sqlite3.connect(self.path)) as connection:
            row = connection.execute(
                "SELECT action_id, tasks_json, expires_at, status FROM task_previews "
                "WHERE scope = ? AND status = 'pending' AND expires_at > ? ORDER BY rowid DESC LIMIT 1",
                (scope, time.time()),
            ).fetchone()
        return self._preview(row) if row else None

    def get_focus(self, scope):
        with closing(sqlite3.connect(self.path)) as connection:
            row = connection.execute(
                "SELECT preview.action_id, preview.tasks_json, preview.expires_at, preview.status "
                "FROM task_previews AS preview JOIN task_focus AS focus "
                "ON preview.scope = focus.scope AND preview.action_id = focus.action_id "
                "WHERE focus.scope = ?", (scope,),
            ).fetchone()
        return self._preview(row) if row else None

    def set_focus(self, scope, action_id):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            if action_id is None:
                connection.execute("DELETE FROM task_focus WHERE scope = ?", (scope,))
            else:
                row = connection.execute(
                    "SELECT 1 FROM task_previews WHERE scope = ? AND action_id = ?", (scope, action_id),
                ).fetchone()
                if row is None:
                    raise TaskValidationError("无法关联刚才的待办，请重新描述。")
                connection.execute(
                    "INSERT INTO task_focus VALUES (?, ?) ON CONFLICT(scope) DO UPDATE SET action_id = excluded.action_id",
                    (scope, action_id),
                )

    @staticmethod
    def _insert_tasks(connection, scope, action_id, tasks):
        created_at = datetime.now(CHINA_TIMEZONE).isoformat(timespec="seconds")
        for position, task in enumerate(tasks):
            details = {key: task[key] for key in ("event_at", "deadlines") if key in task}
            connection.execute(
                "INSERT INTO tasks (task_id, scope, action_id, position, title, due_at, notes, status, created_at, details_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'todo', ?, ?)",
                (uuid4().hex, scope, action_id, position, task["title"], task["due_at"], task["notes"],
                 created_at, json.dumps(details, ensure_ascii=False)),
            )

    def save(self, scope, message_id, tasks, source_text):
        tasks = validate_tasks(tasks)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT action_id, status FROM task_previews WHERE scope = ? AND source_message_id = ?",
                (scope, message_id),
            ).fetchone()
            if existing:
                action_id, status = existing
                if status != "applied":
                    raise TaskValidationError("这条旧消息已有处理记录，请用新消息说明要保存的事项。")
            else:
                action_id = "T" + uuid4().hex[:10].upper()
                connection.execute(
                    "INSERT INTO task_previews VALUES (?, ?, ?, ?, ?, ?, 'applied')",
                    (action_id, scope, message_id, source_text, json.dumps(tasks, ensure_ascii=False), time.time()),
                )
                self._insert_tasks(connection, scope, action_id, tasks)
            return self._saved_tasks(connection, scope, action_id)

    def _saved_tasks(self, connection, scope, action_id):
        rows = connection.execute(
            "SELECT title, due_at, notes, details_json FROM tasks WHERE scope = ? AND action_id = ? ORDER BY position",
            (scope, action_id),
        ).fetchall()
        if not rows:
            raise TaskValidationError("这条消息对应的待办已删除。")
        return [self._task(row) for row in rows]

    def confirm(self, scope, action_id):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT action_id, tasks_json, expires_at, status FROM task_previews "
                "WHERE scope = ? AND action_id = ?", (scope, action_id),
            ).fetchone()
            if row is None:
                raise TaskValidationError("没有找到这条待办，请重新告诉我想记录什么。")
            preview = self._preview(row)
            if preview["status"] != "applied":
                if preview["status"] != "pending":
                    raise TaskValidationError("刚才的安排已取消或有了新版本，请先核对新内容。")
                if preview["expires_at"] <= time.time():
                    raise TaskValidationError("刚才的安排已超过 30 分钟，请重新告诉我要记录什么。")
                self._insert_tasks(connection, scope, action_id, preview["tasks"])
                connection.execute(
                    "UPDATE task_previews SET status = 'applied' WHERE scope = ? AND action_id = ?",
                    (scope, action_id),
                )
            return self._saved_tasks(connection, scope, action_id)

    @staticmethod
    def _task(row):
        return {"title": row[0], "due_at": row[1], "notes": row[2], **json.loads(row[3])}

    def cancel(self, scope, action_id):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT status FROM task_previews WHERE scope = ? AND action_id = ?", (scope, action_id),
            ).fetchone()
            if row is None:
                raise TaskValidationError("没有找到这条待办，请重新告诉我想取消什么。")
            if row[0] == "applied":
                raise TaskValidationError("这组待办已经保存，取消预览不会删除已保存待办。")
            connection.execute(
                "UPDATE task_previews SET status = 'cancelled' WHERE scope = ? AND action_id = ? AND status = 'pending'",
                (scope, action_id),
            )

    def cancel_pending(self, scope):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute(
                "UPDATE task_previews SET status = 'cancelled' WHERE scope = ? AND status = 'pending'", (scope,),
            )
            connection.execute("DELETE FROM task_focus WHERE scope = ?", (scope,))

    def delete_tasks(self, scope, message_id, titles=None, expired=False):
        if titles is None:
            titles = []
        if (not isinstance(titles, list) or len(titles) > 20 or type(expired) is not bool
                or any(not isinstance(t, str) or not 1 <= len(t.strip()) <= 220 for t in titles)):
            raise TaskValidationError("请告诉我要删除的事项名称，或说“清理过期任务”。")
        if not titles and not expired:
            raise TaskValidationError("你想删掉哪项待办？")
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            prior = connection.execute(
                "SELECT reply FROM task_deletions WHERE scope = ? AND message_id = ?", (scope, message_id),
            ).fetchone()
            if prior:
                return prior[0]
            rows = connection.execute(
                "SELECT task_id, title, due_at, notes, details_json FROM tasks WHERE scope = ? ORDER BY rowid",
                (scope,),
            )
            tasks = {row[0]: self._task(row[1:]) for row in rows}
            changes, reply = plan_deletion(tasks, [t.strip() for t in titles], expired, datetime.now(CHINA_TIMEZONE))
            for task_id, indexes in changes.items():
                if None in indexes:
                    connection.execute("DELETE FROM tasks WHERE scope = ? AND task_id = ?", (scope, task_id))
                else:
                    task = tasks[task_id]
                    details = {key: task[key] for key in ("event_at", "deadlines") if key in task}
                    details["deadlines"] = [d for i, d in enumerate(task["deadlines"]) if i not in indexes]
                    connection.execute("UPDATE tasks SET details_json = ? WHERE scope = ? AND task_id = ?",
                                       (json.dumps(details, ensure_ascii=False), scope, task_id))
            connection.execute("INSERT INTO task_deletions VALUES (?, ?, ?)", (scope, message_id, reply))
            return reply

    def list_tasks(self, scope, query="", offset=0, status="active"):
        return self._list_tasks(scope, query, offset, by_date=True, status=status)

    def complete_task(self, scope, message_id, title):
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 220:
            raise TaskValidationError("请告诉我已完成的事项名称。")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            request_id = "complete:" + message_id
            prior = db.execute("SELECT reply FROM task_deletions WHERE scope=? AND message_id=?",
                               (scope, request_id)).fetchone()
            if prior:
                return prior[0]
            rows = db.execute("SELECT task_id,title FROM tasks WHERE scope=?", (scope,)).fetchall()
            matched = [r for r in rows if r[1] == title.strip()] or [r for r in rows if title.strip() in r[1]]
            if len(matched) != 1:
                return "没找到这项任务。" if not matched else "匹配到多项，请指明：" + "、".join(r[1] for r in matched[:4])
            db.execute("UPDATE tasks SET status='done' WHERE scope=? AND task_id=?", (scope, matched[0][0]))
            reply = "已标记完成：" + matched[0][1] + "。"
            db.execute("INSERT INTO task_deletions VALUES (?,?,?)", (scope, request_id, reply))
            return reply

    def _list_tasks(self, scope, query, offset, *, by_date, status="active"):
        if not isinstance(query, str) or len(query) > 200 or type(offset) is not int or not 0 <= offset <= 10000:
            raise TaskValidationError("查询条件不正确，请换个关键词。")
        if not isinstance(status, str) or status not in {"active", "done", "all"}:
            raise TaskValidationError("任务状态请使用 active、done 或 all。")
        conditions = "scope = ?" + {"active": " AND status != 'done'", "done": " AND status = 'done'", "all": ""}[status]
        parameters = [scope]
        terms = search_terms(query)
        if terms:
            conditions += " AND (" + " OR ".join("instr(lower(title || ' ' || notes || ' ' || details_json), ?) > 0" for term in terms) + ")"
            parameters.extend(term.lower() for term in terms)
        with closing(sqlite3.connect(self.path)) as connection:
            order = "created_at DESC, rowid DESC"
            if by_date:
                connection.create_function("first_task_date", 2, lambda due, details: first_task_date({"due_at": due, **json.loads(details)}))
                order = "first_task_date(due_at, details_json), " + order
            total = connection.execute("SELECT COUNT(*) FROM tasks WHERE " + conditions, parameters).fetchone()[0]
            rows = connection.execute(
                f"SELECT title, due_at, notes, details_json, status FROM tasks WHERE {conditions} ORDER BY {order} LIMIT 20 OFFSET ?",
                [*parameters, offset],
            ).fetchall()
        return {"total": total, "tasks": [{**self._task(row[:4]), **({"status": row[4]} if status != "active" else {})} for row in rows]}

    def get_context(self, scope, query):
        recent = self._list_tasks(scope, "", 0, by_date=False)
        query = retrieval_query(query)
        matched = self._list_tasks(scope, query, 0, by_date=False) if query else {"tasks": []}
        selected = []
        seen = set()
        size = 0
        for task in [*matched["tasks"], *recent["tasks"]]:
            key = json.dumps(task, ensure_ascii=False, sort_keys=True)
            length = len(key)
            if key not in seen and size + length <= 8000 and len(selected) < 20:
                selected.append(task)
                seen.add(key)
                size += length
        return {"total": recent["total"], "tasks": selected, "omitted": recent["total"] > len(selected)}
