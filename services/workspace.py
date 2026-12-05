"""把 B 的后端数据整理成 C 网页实际使用的 workspace 结构。

C 的页面（`web/client.py` 的 `ApiClient.snapshot`）要求这些键：
    version, profile, plans, goals, events, classes, tasks,
    study_blocks, reminders, notices, pending, activity

本模块只读：从现有表里取值并做**字段映射**，不写库、不重复业务逻辑。

映射原则：
    - 有真实字段的，直接映射（如 classes ← class_sessions）
    - 没有数据来源的，返回空数组 / 明确空值，不编造
    - `tasks.actual_minutes` 用「预计 - 剩余」推导（两者都存在时），并注明
    - `study_blocks.status` 固定为 confirmed：只输出当前正式计划里的块

已知缺口（对应 docs/C_INTEGRATION_GAPS.md / T11）：
    - goals.scope / availability 没有字段，返回空字符串
    - plans.event_version 用考试当前 version 代替（计划随考试版本失效）
    - reminders.event_id 由 plan_item → plan → goal → exam 反查，可能为空
    - activity 无表，返回空数组
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from services import clock
from services.notices import CHANNEL_UNKNOWN, render_notice
from services.queries import (
    _combine,
    _connection,
    _latest_confirmed_plan,
    _load_user,
    _normalize_time,
    _parse_iso,
    _plan_items,
    plan_needs_adjustment,
)

# 通知状态 → C 页面显示的标签（C 的 STATUS 表里没有这几个英文值）
NOTICE_STATUS_LABELS = {
    "parsed": "已解析",
    "needs_clarification": "待确认",
    "applied": "已应用",
    "duplicate": "重复",
    "ignored": "已忽略",
}

# 保留原因 → 给用户看的中文
KEPT_REASON_LABELS = {
    "task_done": "已完成任务",
    "locked": "锁定时间块",
    "started": "已开始时间块",
    "fixed_event": "固定课表/考试",
    "not_in_scope": "不属于重排范围",
    "unchanged": "未受影响",
}


def _iso_or_none(value: Any) -> str | None:
    return _normalize_time(value) if isinstance(value, str) else None


def _blocks_text(blocks: list[dict]) -> str:
    if not blocks:
        return "—"
    parts = []
    for block in blocks:
        start = _parse_iso(block.get("start_at"))
        end = _parse_iso(block.get("end_at"))
        if start and end:
            parts.append(f"{start:%m-%d %H:%M}–{end:%H:%M}")
        elif start:
            parts.append(f"{start:%m-%d %H:%M}")
    return "、".join(parts) or "—"


def capacity_of(preview_row: dict) -> dict:
    """把排程/预览的缺口翻译成 C 的 capacity 三项。"""
    summary = preview_row.get("summary") or {}
    required = int(summary.get("total_requested_minutes") or 0)
    kept = int(summary.get("scheduled_required_minutes") or 0) + int(
        summary.get("scheduled_optional_minutes") or 0
    )
    unplaced = max(0, required - kept)
    return {
        "required_minutes": required,
        "kept_minutes": kept,
        "unplaced_minutes": unplaced,
        "basis": (
            "基于当前正式计划中的可移动时间块计算；没有寻找计划之外的空档，"
            "也不是全局最优排程。"
        ),
    }


def to_client_preview(detail: dict) -> dict:
    """把 B 的预览详情转成 C 的 action（pending / preview）结构。"""
    exam = detail.get("exam") or {}
    proposed = detail.get("proposed_exam") or {}
    diff = detail.get("diff") or {}

    old_start = proposed.get("old_start_at") or exam.get("start_at")
    new_start = proposed.get("new_start_at") or exam.get("start_at")

    changes: list[dict] = []
    if proposed:
        changes.append(
            {"label": "考试时间", "before": old_start, "after": new_start}
        )
    for item in diff.get("changed", []):
        changes.append(
            {
                "label": f"学习块调整：{item.get('title', '')}",
                "before": _blocks_text(item.get("before", [])),
                "after": _blocks_text(item.get("after", [])),
            }
        )
    for item in diff.get("removed", []):
        changes.append(
            {
                "label": f"移出：{item.get('title', '')}",
                "before": _blocks_text(item.get("blocks", [])),
                "after": "不再安排",
            }
        )
    for item in diff.get("added", []):
        changes.append(
            {
                "label": f"新增：{item.get('title', '')}",
                "before": "—",
                "after": _blocks_text(item.get("blocks", [])),
            }
        )

    preserved = [
        KEPT_REASON_LABELS.get(item.get("reason"), item.get("reason"))
        for item in diff.get("kept", [])
        if item.get("reason") in KEPT_REASON_LABELS
    ]
    # 去重但保持顺序
    preserved = list(dict.fromkeys(preserved))

    status = detail.get("status")
    preview = {
        "id": detail.get("preview_id"),
        "confirm_code": detail.get("confirm_code"),
        "kind": "exam_change",
        "event_id": exam.get("id") or proposed.get("exam_id"),
        "expected_version": detail.get("base_version"),
        "event_version": proposed.get("exam_version"),
        "old": old_start or "",
        "new": new_start or "",
        "status": "applied" if status == "confirmed" else status,
        "expires_at": detail.get("expires_at"),
        "source_notice_ids": detail.get("source_notice_ids")
        or ([proposed["source_notice_id"]] if proposed.get("source_notice_id") else []),
        "changes": changes,
        "preserved": preserved,
        "capacity": capacity_of(detail),
    }
    # 提醒排期还没做：没有真实 remind_at 时就不输出这个键，
    # 避免 C 的客户端把它当成日期去解析。
    return preview


def _row_to_detail(row: sqlite3.Row) -> dict:
    capacity = json.loads(row["capacity_json"] or "{}")
    return {
        "preview_id": row["id"],
        "confirm_code": row["confirm_code"],
        "status": row["status"],
        "base_version": row["base_version"],
        "expires_at": row["expires_at"],
        "exam": capacity.get("exam"),
        "proposed_exam": capacity.get("proposed_exam"),
        "source_notice_ids": capacity.get("source_notice_ids"),
        "summary": capacity.get("summary"),
        "diff": json.loads(row["diff_json"] or "{}"),
    }


def build_workspace(user_id: str, *, conn: sqlite3.Connection | None = None) -> dict:
    """组装 C 需要的 workspace（只读）。"""
    now = clock.get_now()
    today = now.date()

    with _connection(conn) as db:
        user = _load_user(db, user_id)
        plan = _latest_confirmed_plan(db, user_id)
        plan_items = _plan_items(db, user_id, plan["id"]) if plan else []

        goal_rows = db.execute(
            """
            SELECT id, exam_id, title, daily_limit_minutes, status, version
            FROM goals WHERE user_id = ? ORDER BY created_at
            """,
            (user_id,),
        ).fetchall()
        goal_by_id = {row["id"]: row for row in goal_rows}

        exam_rows = db.execute(
            """
            SELECT e.id, e.course_id, c.name AS course_name, e.name, e.exam_date,
                   e.start_time, e.end_time, e.location, e.status, e.version,
                   e.source_notice_id
            FROM exams e
            LEFT JOIN courses c ON c.id = e.course_id AND c.user_id = e.user_id
            WHERE e.user_id = ? AND e.status <> 'cancelled'
            ORDER BY e.exam_date, COALESCE(e.start_time, '00:00')
            """,
            (user_id,),
        ).fetchall()

        session_rows = db.execute(
            """
            SELECT s.id, s.course_id, c.name AS course_name, c.teacher AS course_teacher,
                   s.session_date, s.start_time, s.end_time, s.location, s.status, s.version
            FROM class_sessions s
            JOIN courses c ON c.id = s.course_id AND c.user_id = s.user_id
            WHERE s.user_id = ? AND s.status <> 'cancelled'
            ORDER BY s.session_date, s.start_time
            """,
            (user_id,),
        ).fetchall()

        task_rows = db.execute(
            """
            SELECT id, goal_id, course_id, title, detail, due_at, estimated_minutes,
                   remaining_minutes, priority, is_optional, splittable, status,
                   source, created_at, updated_at
            FROM tasks WHERE user_id = ? AND deleted_at IS NULL
            ORDER BY due_at IS NULL, due_at, priority, title
            """,
            (user_id,),
        ).fetchall()

        goal_pref_rows = db.execute(
            """
            SELECT scope, key, value_json FROM user_preferences
            WHERE user_id = ? AND key IN ('goal_scope', 'goal_availability')
            """,
            (user_id,),
        ).fetchall()

        log_sum_rows = db.execute(
            """
            SELECT task_id, COALESCE(SUM(minutes), 0) AS total
            FROM task_logs WHERE user_id = ? GROUP BY task_id
            """,
            (user_id,),
        ).fetchall()
        feedback_rows = db.execute(
            """
            SELECT task_id, feedback FROM task_logs
            WHERE user_id = ? AND feedback IS NOT NULL AND feedback <> ''
            ORDER BY created_at DESC, id DESC
            """,
            (user_id,),
        ).fetchall()

        notice_rows = db.execute(
            """
            SELECT * FROM notifications WHERE user_id = ?
            ORDER BY received_at DESC LIMIT 50
            """,
            (user_id,),
        ).fetchall()

        preview_link_rows = db.execute(
            """
            SELECT id, status, expires_at, capacity_json
            FROM previews WHERE user_id = ?
            """,
            (user_id,),
        ).fetchall()

        reminder_rows = db.execute(
            """
            SELECT r.id, r.remind_at, r.status, r.reminder_type, r.title,
                   r.content, r.related_object_id, r.attempts, r.next_retry_at,
                   r.sent_at, pi.plan_id
            FROM reminders r
            LEFT JOIN plan_items pi ON pi.id = r.plan_item_id
            WHERE r.user_id = ?
            ORDER BY r.remind_at
            """,
            (user_id,),
        ).fetchall()

        preview_rows = db.execute(
            """
            SELECT id, confirm_code, status, base_version, expires_at,
                   diff_json, capacity_json
            FROM previews WHERE user_id = ? AND status = 'pending'
            ORDER BY created_at
            """,
            (user_id,),
        ).fetchall()

    # ---- 映射 ----
    events = []
    exam_by_id = {}
    for exam in exam_rows:
        start_at = _combine(exam["exam_date"], exam["start_time"] or "00:00")
        event = {
            "id": exam["id"],
            "title": exam["name"],
            "start_at": start_at.isoformat() if start_at else None,
            "location": exam["location"] or "",
            "version": int(exam["version"]),
            # 数据库没有 source 列；C 要求 str，给空串而不是 null
            "source": "",
            "source_notice_id": exam["source_notice_id"],
        }
        events.append(event)
        exam_by_id[exam["id"]] = event

    classes = []
    for session in session_rows:
        start_at = _combine(session["session_date"], session["start_time"])
        end_at = _combine(session["session_date"], session["end_time"])
        classes.append(
            {
                "id": session["id"],
                "course": session["course_name"],
                "start_at": start_at.isoformat() if start_at else None,
                "end_at": end_at.isoformat() if end_at else None,
                "location": session["location"] or "",
                "teacher": session["course_teacher"] or "",
                "version": int(session["version"]),
            }
        )

    actual_by_task = {row["task_id"]: int(row["total"] or 0) for row in log_sum_rows}
    feedback_by_task: dict[str, str] = {}
    for row in feedback_rows:
        feedback_by_task.setdefault(row["task_id"], row["feedback"])

    tasks = []
    for task in task_rows:
        remaining = int(task["remaining_minutes"] or 0)
        goal = goal_by_id.get(task["goal_id"])

        # 任务能否进入排程：只做事实判断，不猜测
        if task["status"] == "done":
            eligible, reason = False, "DONE"
        elif not task["goal_id"]:
            eligible, reason = False, "NO_GOAL"
        elif goal is None:
            eligible, reason = False, "GOAL_NOT_FOUND"
        elif goal["status"] != "active":
            eligible, reason = False, "GOAL_NOT_ACTIVE"
        elif remaining <= 0:
            eligible, reason = False, "NO_REMAINING"
        else:
            eligible, reason = True, "ELIGIBLE"

        tasks.append(
            {
                "id": task["id"],
                "goal_id": task["goal_id"] or "",
                "course_id": task["course_id"] or "",
                "title": task["title"],
                "detail": task["detail"] or "",
                # 截止时间保留原样：日期型截止不代表“当天 00:00”
                "due_at": task["due_at"],
                "estimated_minutes": (
                    int(task["estimated_minutes"])
                    if task["estimated_minutes"] is not None
                    else None
                ),
                "remaining_minutes": remaining,
                "actual_minutes": actual_by_task.get(task["id"], 0),
                "priority": int(task["priority"]),
                "is_optional": bool(task["is_optional"]),
                "splittable": bool(task["splittable"]),
                "status": task["status"],
                "source": task["source"],
                "created_at": _normalize_time(task["created_at"]),
                "updated_at": _normalize_time(task["updated_at"]),
                "feedback": feedback_by_task.get(task["id"], ""),
                "required": not bool(task["is_optional"]),
                "included": True,          # 没有"移出范围"的字段
                # tasks 表没有 version 列；C 的客户端要求 int，这里用 1 占位
                "version": 1,
                # 能否参与排程及原因（B 派生，不写库）
                "scheduling": {"eligible": eligible, "reason": reason},
            }
        )

    study_blocks = [
        {
            "id": item["id"],
            "task_id": item["task_id"],
            "plan_id": item["plan_id"],
            "plan_version": int(plan["version"]) if plan else 0,
            "start_at": item["start_at"],
            "end_at": item["end_at"],
            "status": "confirmed",
            "locked": bool(item["is_locked"]),
        }
        for item in plan_items
        if item.get("task_id")
    ]

    goal_texts: dict[str, dict[str, str]] = {}
    for row in goal_pref_rows:
        try:
            value = json.loads(row["value_json"])
        except (TypeError, ValueError):
            value = row["value_json"]
        goal_texts.setdefault(row["scope"], {})[row["key"]] = (
            value if isinstance(value, str) else str(value)
        )

    goals = []
    for goal in goal_rows:
        goals.append(
            {
                "id": goal["id"],
                "title": goal["title"],
                "event_id": goal["exam_id"],
                "daily_max_minutes": int(goal["daily_limit_minutes"]),
                # 这两项存在 user_preferences（scope=goal:<id>），不是 goals 的列
                "scope": goal_texts.get(f"goal:{goal['id']}", {}).get(
                    "goal_scope", ""
                ),
                "availability": goal_texts.get(f"goal:{goal['id']}", {}).get(
                    "goal_availability", ""
                ),
                "status": goal["status"],
                "version": int(goal["version"]),
            }
        )

    plans = []
    if plan is not None:
        goal = goal_by_id.get(plan["goal_id"])
        exam = exam_by_id.get(goal["exam_id"]) if goal else None
        plan_goal_version = (
            int(plan["goal_version"]) if plan["goal_version"] is not None else None
        )
        plans.append(
            {
                "id": plan["id"],
                "goal_id": plan["goal_id"],
                "goal_version": plan_goal_version,
                "active_goal_version": int(goal["version"]) if goal else None,
                "needs_adjustment": plan_needs_adjustment(
                    plan["goal_id"], plan_goal_version, goal
                ),
                "version": int(plan["version"]),
                "status": plan["status"],
                # 计划跟着考试版本失效：用考试当前 version 代替
                "event_version": exam["version"] if exam else 0,
                "source_notice_ids": [],
                "summary": plan["note"] or "",
            }
        )

    notice_preview_map = _notice_preview_map(preview_link_rows, now)
    notices = []
    for row in notice_rows:
        entries = notice_preview_map.get(row["id"], [])
        preview_ids, label = _notice_display(entries)
        notices.append(
            render_notice(row, status_label=label, preview_ids=preview_ids)
        )

    reminders = []
    for row in reminder_rows:
        reminders.append(
            {
                "id": row["id"],
                "event_id": "",     # 没有直接字段；C 要求 str，用空串
                "at": _normalize_time(row["remind_at"]),
                "status": row["status"],
                "reminder_type": row["reminder_type"] or "plan_item",
                "title": row["title"] or "",
                "content": row["content"] or "",
                "related_object_id": row["related_object_id"] or "",
                "attempts": int(row["attempts"] or 0),
                "next_retry_at": _normalize_time(row["next_retry_at"]) if row["next_retry_at"] else None,
                "sent_at": _normalize_time(row["sent_at"]) if row["sent_at"] else None,
            }
        )

    pending = []
    for row in preview_rows:
        expires = _parse_iso(row["expires_at"])
        if expires is not None and expires <= now:
            continue
        pending.append(to_client_preview(_row_to_detail(row)))

    return {
        "version": int(plan["version"]) if plan else 0,
        "profile": {"display_name": user["name"], "timezone": user["timezone"]},
        "goals": goals,
        "events": events,
        "classes": classes,
        "tasks": tasks,
        "study_blocks": study_blocks,
        "plans": plans,
        "reminders": reminders,
        "notices": notices,
        "pending": pending,
        "activity": [],
        "availability": [],
        "preferences": {},
        "schema_version": 2,
        "generated_at": now.isoformat(),
        "time_mode": clock.get_mode(),
    }


_NOTICE_PREVIEW_PRIORITY = (
    ("confirmed", "已应用"),
    ("pending", "待确认"),
    ("cancelled", "已取消"),
    ("expired", "已过期"),
)


def _notice_preview_map(preview_rows, now: datetime) -> dict[str, list[tuple[str, str]]]:
    """通知 → [(预览ID, 有效状态)]，状态由预览表派生，不额外写通知表。"""
    mapping: dict[str, list[tuple[str, str]]] = {}
    for row in preview_rows:
        capacity = json.loads(row["capacity_json"] or "{}")
        notice_ids = capacity.get("source_notice_ids") or []
        if not notice_ids:
            proposed = capacity.get("proposed_exam") or {}
            if proposed.get("source_notice_id"):
                notice_ids = [proposed["source_notice_id"]]

        status = row["status"]
        if status == "pending":
            try:
                if datetime.fromisoformat(row["expires_at"]) <= now:
                    status = "expired"
            except (TypeError, ValueError):
                pass

        for notice_id in notice_ids:
            mapping.setdefault(notice_id, []).append((row["id"], status))
    return mapping


def _notice_display(entries: list[tuple[str, str]]) -> tuple[list[str], str | None]:
    if not entries:
        return [], None
    statuses = {status for _, status in entries}
    for status, label in _NOTICE_PREVIEW_PRIORITY:
        if status in statuses:
            return [preview_id for preview_id, _ in entries], label
    return [preview_id for preview_id, _ in entries], None

