"""任务进度反馈与实际用时记录。

两条独立的语义，不要混：
    record_progress  用户明确报告"做到了哪一步"：状态 + 剩余工作量（+ 累计用时 + 备注）
    record_time      只报告"花了多少时间"：累计用时，不改剩余工作量、不改状态

为什么需要 task_logs 表：
    `tasks` 表只有 estimated_minutes / remaining_minutes，没有"实际用时"和"反馈"字段。
    把学习时长写进 remaining_minutes 会把"投入时间"当成"完成进度"，是错的；
    改 estimated_minutes 又会破坏原计划。所以新增一张只追加的 task_logs：
        - 累计用时 = SUM(minutes)
        - 每条只存"本次增量"，不覆盖历史
    本表由 `database/schema.sql` 的 CREATE TABLE IF NOT EXISTS 创建，老库启动时自动补上，
    不需要数据迁移。

与 C 的约定（web/client.py）：
    POST /v1/tasks/{id}/progress
        {"payload": {"status","remaining_minutes","actual_minutes","feedback"},
         "expected_version": N}
    POST /v1/tasks/{id}/time
        {"actual_minutes": N, "expected_version": N}

状态说明：
    C 会发 partial，但数据库 CHECK 只允许 todo/doing/done，
    因此 partial 落库为 doing（对外仍显示"进行中"），这是 schema 限制。
"""

from __future__ import annotations

import secrets
import sqlite3
from datetime import date, datetime

from services import clock, reminders
from services.queries import _connection, _load_user, _normalize_time

MAX_MINUTES = 10080          # 与 C 的前端限制一致（一周分钟数）
MAX_FEEDBACK_LENGTH = 500
MAX_TITLE_LENGTH = 120       # 与 A 的任务标题上限一致
MAX_DETAIL_LENGTH = 2000
MAX_ESTIMATED_MINUTES = 1440
MAX_REMAINING_MINUTES = 2880
TASK_SOURCES = ("manual", "wecom")

# C 可能发 partial；数据库只接受 todo/doing/done
INPUT_STATUSES = ("todo", "doing", "partial", "done")
STATUS_TO_DB = {"todo": "todo", "doing": "doing", "partial": "doing", "done": "done"}


class TaskError(Exception):
    """任务操作失败。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _load_task(db: sqlite3.Connection, user_id: str, task_id: str) -> sqlite3.Row:
    row = db.execute(
        "SELECT * FROM tasks WHERE id = ? AND user_id = ? AND deleted_at IS NULL",
        (task_id, user_id),
    ).fetchone()
    if row is None:
        raise TaskError("TASK_NOT_FOUND", f"任务 {task_id!r} 不存在或不属于当前用户")
    return row


def _actual_minutes(db: sqlite3.Connection, user_id: str, task_id: str) -> int:
    row = db.execute(
        "SELECT COALESCE(SUM(minutes), 0) AS total FROM task_logs "
        "WHERE user_id = ? AND task_id = ?",
        (user_id, task_id),
    ).fetchone()
    return int(row["total"] or 0)


def _require_minutes(value, field: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TaskError("INVALID_ARGUMENT", f"{field} 必须是整数分钟")
    if value < minimum or value > MAX_MINUTES:
        raise TaskError(
            "INVALID_ARGUMENT", f"{field} 必须在 {minimum}—{MAX_MINUTES} 之间"
        )
    return value


def _append_log(
    db: sqlite3.Connection,
    *,
    user_id: str,
    task_id: str,
    kind: str,
    minutes: int,
    feedback: str | None,
) -> None:
    db.execute(
        """
        INSERT INTO task_logs (id, user_id, task_id, kind, minutes, feedback)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (f"tl_{secrets.token_hex(6)}", user_id, task_id, kind, minutes, feedback),
    )


def _task_view(row: sqlite3.Row, actual_minutes: int, feedback: str | None) -> dict:
    return {
        "id": row["id"],
        "title": row["title"],
        "status": row["status"],
        "remaining_minutes": int(row["remaining_minutes"] or 0),
        "actual_minutes": actual_minutes,
        "feedback": feedback or "",
    }


def _clean_text(value, field: str, max_length: int, *, required: bool = False) -> str | None:
    if value is None:
        if required:
            raise TaskError("INVALID_TITLE", f"{field} 不能为空")
        return None
    if not isinstance(value, str):
        code = "INVALID_TITLE" if field == "title" else "INVALID_ARGUMENT"
        raise TaskError(code, f"{field} 必须是文本")
    text = value.strip()
    if not text:
        if required:
            raise TaskError("INVALID_TITLE", f"{field} 不能为空")
        return None
    if len(text) > max_length:
        code = "INVALID_TITLE" if field == "title" else "INVALID_ARGUMENT"
        raise TaskError(code, f"{field} 不能超过 {max_length} 字")
    return text


def _validate_date_field(value, field: str) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise TaskError(f"INVALID_{field.upper()}", f"{field} 必须是文本")
    text = value.strip()
    if len(text) == 10:
        try:
            date.fromisoformat(text)
        except ValueError as exc:
            raise TaskError(f"INVALID_{field.upper()}", f"{field} 的日期格式应为 YYYY-MM-DD") from exc
        return text
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise TaskError(
            f"INVALID_{field.upper()}", f"{field} 需要 YYYY-MM-DD 或带时区的 ISO 8601"
        ) from exc
    if parsed.tzinfo is None:
        raise TaskError(f"INVALID_{field.upper()}", f"{field} 带时间时必须包含时区，例如 +08:00")
    return text


def _validate_due_at(value) -> str | None:
    return _validate_date_field(value, "due_at")


def _require_int(value, field: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TaskError("INVALID_ARGUMENT", f"{field} 必须是整数")
    if value < minimum or value > maximum:
        raise TaskError(
            "INVALID_ARGUMENT", f"{field} 必须在 {minimum}—{maximum} 之间"
        )
    return value


def _require_flag(value, field: str) -> bool:
    if not isinstance(value, bool):
        raise TaskError("INVALID_ARGUMENT", f"{field} 必须是布尔值")
    return value


def _full_task_view(row: sqlite3.Row, actual_minutes: int) -> dict:
    return {
        "id": row["id"],
        "goal_id": row["goal_id"],
        "title": row["title"],
        "detail": row["detail"] or "",
        "start_at": row["start_at"],
        "due_at": row["due_at"],
        "estimated_minutes": (
            int(row["estimated_minutes"]) if row["estimated_minutes"] is not None else None
        ),
        "remaining_minutes": int(row["remaining_minutes"] or 0),
        "actual_minutes": actual_minutes,
        "priority": int(row["priority"]),
        "is_optional": bool(row["is_optional"]),
        "splittable": bool(row["splittable"]),
        "status": row["status"],
        "source": row["source"],
    }


def create_task(
    user_id: str,
    payload: dict,
    *,
    conn: sqlite3.Connection | None = None,
) -> dict:
    """创建一条正式任务（写入团队数据库）。

    只接受用户明确提供的字段；所有查询与写入都限定当前 user_id。
    """
    if not isinstance(payload, dict):
        raise TaskError("INVALID_ARGUMENT", "payload 必须是对象")

    title = _clean_text(payload.get("title"), "title", MAX_TITLE_LENGTH, required=True)
    detail = _clean_text(payload.get("detail"), "detail", MAX_DETAIL_LENGTH)
    start_at = _validate_date_field(payload.get("start_at"), "start_at")
    due_at = _validate_due_at(payload.get("due_at"))

    estimated = payload.get("estimated_minutes")
    if estimated is not None:
        estimated = _require_int(
            estimated, "estimated_minutes", 1, MAX_ESTIMATED_MINUTES
        )
    remaining = payload.get("remaining_minutes")
    if remaining is None:
        remaining = estimated or 0
    else:
        remaining = _require_int(
            remaining, "remaining_minutes", 0, MAX_REMAINING_MINUTES
        )

    priority = payload.get("priority", 2)
    priority = _require_int(priority, "priority", 1, 3)

    is_optional = payload.get("is_optional", False)
    is_optional = _require_flag(is_optional, "is_optional")
    splittable = payload.get("splittable", True)
    splittable = _require_flag(splittable, "splittable")

    requested_goal = payload.get("goal_id")
    goal_id = (
        _clean_text(requested_goal, "goal_id", 64)
        if requested_goal is not None
        else None
    )

    source = payload.get("source") or "manual"
    if source not in TASK_SOURCES:
        raise TaskError(
            "INVALID_ARGUMENT", "source 只能是 manual 或 wecom"
        )

    task_id = f"tk_{secrets.token_hex(6)}"
    now = clock.get_now()

    with _connection(conn) as db:
        try:
            _load_user(db, user_id)
        except Exception as exc:                      # queries.UserNotFoundError
            raise TaskError("USER_NOT_FOUND", f"用户 {user_id!r} 不存在") from exc
        scheduling = {"eligible": False, "reason": "NO_ACTIVE_GOAL", "goal_id": None}
        if goal_id is not None:
            goal = db.execute(
                "SELECT id, status FROM goals WHERE id = ? AND user_id = ?",
                (goal_id, user_id),
            ).fetchone()
            if goal is None:
                raise TaskError(
                    "INVALID_GOAL", f"目标 {goal_id!r} 不存在或不属于当前用户"
                )
            scheduling = {
                "eligible": goal["status"] == "active",
                "reason": "EXPLICIT_GOAL" if goal["status"] == "active" else "GOAL_NOT_ACTIVE",
                "goal_id": goal_id,
            }
        else:
            active_goals = db.execute(
                "SELECT id FROM goals WHERE user_id = ? AND status = 'active' ORDER BY id",
                (user_id,),
            ).fetchall()
            if len(active_goals) == 1:
                goal_id = active_goals[0]["id"]
                scheduling = {
                    "eligible": True,
                    "reason": "AUTO_ACTIVE_GOAL",
                    "goal_id": goal_id,
                }
            elif len(active_goals) > 1:
                scheduling = {
                    "eligible": False,
                    "reason": "MULTIPLE_ACTIVE_GOALS",
                    "goal_id": None,
                }
            else:
                scheduling = {
                    "eligible": False,
                    "reason": "NO_ACTIVE_GOAL",
                    "goal_id": None,
                }

        with db:
            db.execute(
                """
                INSERT INTO tasks (id, user_id, goal_id, title, detail, start_at, due_at,
                                   estimated_minutes, remaining_minutes, priority,
                                   is_optional, splittable, status, source,
                                   created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'todo', ?, ?, ?)
                """,
                (
                    task_id,
                    user_id,
                    goal_id,
                    title,
                    detail,
                    start_at,
                    due_at,
                    estimated,
                    remaining,
                    priority,
                    1 if is_optional else 0,
                    1 if splittable else 0,
                    source,
                    now.isoformat(),
                    now.isoformat(),
                ),
            )
            task_row = db.execute(
                "SELECT * FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id)
            ).fetchone()
            reminders.create_task_reminder(db, task_row)
        row = _load_task(db, user_id, task_id)
        actual = _actual_minutes(db, user_id, task_id)

    message = (
        "任务已创建，并关联到目标，可参与排程。"
        if scheduling["eligible"]
        else "任务已创建，但未关联有效目标，暂不会进入排程。"
    )
    return {
        "task": _full_task_view(row, actual),
        "scheduling": scheduling,
        "message": message,
    }


def update_task_schedule(
    user_id: str,
    task_id: str,
    payload: dict,
    *,
    conn: sqlite3.Connection | None = None,
) -> dict:
    """修改任务的开始时间/截止时间；只更新明确提供的字段。"""
    if not isinstance(payload, dict):
        raise TaskError("INVALID_ARGUMENT", "payload 必须是对象")
    if "start_at" not in payload and "due_at" not in payload:
        raise TaskError("NO_SCHEDULE_FIELDS", "请提供 start_at 或 due_at。")
    start_at = _validate_date_field(payload.get("start_at"), "start_at") if "start_at" in payload else None
    due_at = _validate_date_field(payload.get("due_at"), "due_at") if "due_at" in payload else None
    if start_at and due_at:
        start = datetime.fromisoformat(start_at[:10]) if len(start_at) == 10 else datetime.fromisoformat(start_at)
        due = datetime.fromisoformat(due_at[:10]) if len(due_at) == 10 else datetime.fromisoformat(due_at)
        if due < start:
            raise TaskError("INVALID_SCHEDULE", "截止时间不能早于开始时间。")
    with _connection(conn) as db:
        _load_user(db, user_id)
        task = _load_task(db, user_id, task_id)
        fields, values = [], []
        if "start_at" in payload:
            fields.append("start_at = ?")
            values.append(start_at)
        if "due_at" in payload:
            fields.append("due_at = ?")
            values.append(due_at)
        fields.append("updated_at = datetime('now', 'localtime')")
        values.extend([task_id, user_id])
        with db:
            db.execute(
                f"UPDATE tasks SET {', '.join(fields)} WHERE id = ? AND user_id = ?",
                tuple(values),
            )
        updated = _load_task(db, user_id, task_id)
        actual = _actual_minutes(db, user_id, task_id)
    return {"task": _full_task_view(updated, actual), "message": "任务的开始/截止时间已更新。"}


def delete_task(
    user_id: str,
    task_id: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> dict:
    """软删除任务：保留历史（计划块、用时/反馈记录），workspace 不再展示。"""
    with _connection(conn) as db:
        try:
            _load_user(db, user_id)
        except Exception as exc:                      # queries.UserNotFoundError
            raise TaskError("USER_NOT_FOUND", f"用户 {user_id!r} 不存在") from exc
        row = db.execute(
            "SELECT id, deleted_at FROM tasks WHERE id = ? AND user_id = ?",
            (task_id, user_id),
        ).fetchone()
        if row is None:
            raise TaskError(
                "TASK_NOT_FOUND", f"任务 {task_id!r} 不存在或不属于当前用户"
            )
        if row["deleted_at"]:
            return {
                "task_id": task_id,
                "deleted": True,
                "already_deleted": True,
                "message": "任务已经删除过，没有重复操作。",
            }

        now = clock.get_now()
        blocks = db.execute(
            """
            SELECT pi.start_at
            FROM plan_items pi
            JOIN plans p ON p.id = pi.plan_id
            WHERE p.user_id = ? AND p.status = 'confirmed' AND pi.task_id = ?
            """,
            (user_id, task_id),
        ).fetchall()
        future = 0
        for block in blocks:
            try:
                start = datetime.fromisoformat(block["start_at"])
            except (TypeError, ValueError):
                continue
            if start > now:
                future += 1
        if future:
            raise TaskError(
                "TASK_IN_PLAN",
                f"任务已排入当前正式计划（{future} 个未来时间块），"
                "请先完成、调整计划或重新生成计划后再删除",
            )

        with db:
            db.execute(
                "UPDATE tasks SET deleted_at = ?, "
                "updated_at = datetime('now', 'localtime') "
                "WHERE id = ? AND user_id = ? AND deleted_at IS NULL",
                (now.isoformat(), task_id, user_id),
            )
            reminders.cancel_task_reminders(db, user_id, task_id)
        return {
            "task_id": task_id,
            "deleted": True,
            "already_deleted": False,
            "message": "任务已删除；已有计划块和用时记录保留。",
        }


def record_progress(
    user_id: str,
    task_id: str,
    payload: dict,
    *,
    conn: sqlite3.Connection | None = None,
) -> dict:
    """记录用户明确报告的进度（状态 + 剩余工作量）。

    - 只有明确给 status='done' 才会把任务标记完成
    - 已完成的任务不能被静默改回未完成
    - 累计用时只能增加（历史记录不可抹掉）
    - 不触碰正式计划与时间块
    """
    if not isinstance(payload, dict):
        raise TaskError("INVALID_ARGUMENT", "payload 必须是对象")

    status = payload.get("status")
    if status not in INPUT_STATUSES:
        raise TaskError(
            "INVALID_STATUS", f"status 必须是 {'/'.join(INPUT_STATUSES)} 之一"
        )

    remaining = _require_minutes(payload.get("remaining_minutes"), "remaining_minutes")
    if status != "done" and remaining <= 0:
        raise TaskError(
            "INVALID_REMAINING", "未完成任务必须给出大于 0 的剩余估时；完成请选 done"
        )

    actual_value = payload.get("actual_minutes")
    actual = (
        None
        if actual_value is None
        else _require_minutes(actual_value, "actual_minutes")
    )

    feedback_value = payload.get("feedback")
    feedback = None
    if feedback_value is not None:
        if not isinstance(feedback_value, str):
            raise TaskError("INVALID_FEEDBACK", "feedback 必须是文本")
        feedback = feedback_value.strip()
        if len(feedback) > MAX_FEEDBACK_LENGTH:
            raise TaskError(
                "INVALID_FEEDBACK", f"反馈不能超过 {MAX_FEEDBACK_LENGTH} 字"
            )

    now = clock.get_now()
    db_status = STATUS_TO_DB[status]
    if status == "done":
        remaining = 0

    with _connection(conn) as db:
        _load_user(db, user_id)
        task = _load_task(db, user_id, task_id)
        current_actual = _actual_minutes(db, user_id, task_id)

        if task["status"] == "done" and status != "done":
            raise TaskError(
                "TASK_ALREADY_DONE",
                "任务已完成，不能通过进度反馈直接改回未完成",
            )

        delta = 0
        if actual is not None:
            delta = actual - current_actual
            if delta < 0:
                raise TaskError(
                    "INVALID_ACTUAL", "累计用时不能减少（历史记录不可抹掉）"
                )

        with db:
            if delta > 0 or feedback:
                _append_log(
                    db,
                    user_id=user_id,
                    task_id=task_id,
                    kind="progress",
                    minutes=delta if delta > 0 else 0,
                    feedback=feedback,
                )
            db.execute(
                "UPDATE tasks SET status = ?, remaining_minutes = ?, "
                "updated_at = datetime('now', 'localtime') "
                "WHERE id = ? AND user_id = ?",
                (db_status, remaining, task_id, user_id),
            )
            if db_status == "done":
                reminders.cancel_task_reminders(db, user_id, task_id)
            updated = _load_task(db, user_id, task_id)

        total_actual = current_actual + max(delta, 0)
        message = (
            "任务已完成，剩余估时已归零。"
            if db_status == "done"
            else "进度已保存，剩余工作量按你的报告更新。"
        )
        return {
            "task": _task_view(updated, total_actual, feedback),
            "actual_minutes": total_actual,
            "message": message,
        }


def record_time(
    user_id: str,
    task_id: str,
    actual_minutes: int,
    *,
    conn: sqlite3.Connection | None = None,
) -> dict:
    """记录累计实际用时（覆盖式上报，内部按增量入库）。

    只记时间：不改任务状态，不改 remaining_minutes，也不动正式计划。
    """
    actual = _require_minutes(actual_minutes, "actual_minutes")

    with _connection(conn) as db:
        _load_user(db, user_id)
        task = _load_task(db, user_id, task_id)
        current_actual = _actual_minutes(db, user_id, task_id)
        delta = actual - current_actual
        if delta < 0:
            raise TaskError(
                "INVALID_ACTUAL", "累计用时不能减少（历史记录不可抹掉）"
            )

        with db:
            if delta > 0:
                _append_log(
                    db,
                    user_id=user_id,
                    task_id=task_id,
                    kind="time",
                    minutes=delta,
                    feedback=None,
                )
            db.execute(
                "UPDATE tasks SET updated_at = datetime('now', 'localtime') "
                "WHERE id = ? AND user_id = ?",
                (task_id, user_id),
            )

    if delta == 0:
        message = "累计用时没有变化。"
    else:
        message = f"已记录累计学习 {actual} 分钟；剩余工作量没有变化。"

    return {
        "task": _task_view(task, actual, None),
        "actual_minutes": actual,
        "message": message,
    }


def list_logs(
    user_id: str, task_id: str, *, conn: sqlite3.Connection | None = None
) -> list[dict]:
    """查看某任务的历史记录（测试与排查用）。"""
    with _connection(conn) as db:
        _load_task(db, user_id, task_id)
        rows = db.execute(
            # 同一秒内可能写入多条，用 rowid 保证"插入顺序"
            "SELECT * FROM task_logs WHERE user_id = ? AND task_id = ? "
            "ORDER BY created_at, rowid",
            (user_id, task_id),
        ).fetchall()
    return [
        {
            "id": row["id"],
            "kind": row["kind"],
            "minutes": int(row["minutes"] or 0),
            "feedback": row["feedback"],
            "created_at": _normalize_time(row["created_at"]),
        }
        for row in rows
    ]
