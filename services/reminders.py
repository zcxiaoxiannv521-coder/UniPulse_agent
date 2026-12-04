"""提醒记录生成、Worker 领取与发送结果回报。

设计：
- reminders 表已有 queued/sent/failed/cancelled 状态和 attempts；
- 不新增 processing 状态，领取期间用 claim_token + lease_expires_at 表示 in-flight；
- 领取用 BEGIN IMMEDIATE 串行化，避免两个 Worker 拿到同一条；
- 租约过期允许重新领取，不增加 attempts；只有明确的 failed 回报才重试；
- workspace 原有 id/event_id/at/status 字段保持不变，只追加字段。
"""
from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
from datetime import date, datetime, time, timedelta
from typing import Any

from database.connection import get_connection
from services import clock

ENV_LEASE_SECONDS = "UNIPULSE_REMINDER_LEASE_SECONDS"
ENV_MAX_ATTEMPTS = "UNIPULSE_REMINDER_MAX_ATTEMPTS"
ENV_CLAIM_LIMIT = "UNIPULSE_REMINDER_CLAIM_LIMIT"
ENV_LEAD_MINUTES = "UNIPULSE_REMINDER_LEAD_MINUTES"

DEFAULT_LEASE_SECONDS = 300
DEFAULT_MAX_ATTEMPTS = 4
DEFAULT_CLAIM_LIMIT = 20
MAX_CLAIM_LIMIT = 50
DEFAULT_LEAD_MINUTES = 10
RETRY_DELAYS_SECONDS = (60, 300, 900)
REMINDER_TYPES = {"task", "plan_item", "exam"}


class ReminderError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------- 配置
def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


def lease_seconds() -> int:
    return _env_int(ENV_LEASE_SECONDS, DEFAULT_LEASE_SECONDS)


def max_attempts() -> int:
    return _env_int(ENV_MAX_ATTEMPTS, DEFAULT_MAX_ATTEMPTS)


def claim_limit(value: int | None = None) -> int:
    configured = _env_int(ENV_CLAIM_LIMIT, DEFAULT_CLAIM_LIMIT)
    requested = configured if value is None else value
    return max(1, min(MAX_CLAIM_LIMIT, int(requested)))


def lead_minutes() -> int:
    return _env_int(ENV_LEAD_MINUTES, DEFAULT_LEAD_MINUTES, minimum=0)


def _now() -> datetime:
    return clock.get_now()


def _iso(value: datetime) -> str:
    return value.isoformat()


def _parse(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_now().tzinfo)
    return parsed


def _format_error(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:500] if text else None


def _token() -> str:
    return "rt_" + secrets.token_urlsafe(32)


# ---------------------------------------------------------------- 生成
def create_task_reminder(db: sqlite3.Connection, task: sqlite3.Row) -> str | None:
    """任务有 due_at 时生成一条截止提醒；没有 due_at 不生成。"""
    due = _parse(task["due_at"])
    if due is None:
        return None
    # 只给日期时按当天 09:00 提醒；有具体时刻则提前 lead 分钟。
    if len(str(task["due_at"]).strip()) == 10:
        remind_at = datetime.combine(due.date(), time(9, 0), tzinfo=due.tzinfo)
    else:
        remind_at = due - timedelta(minutes=lead_minutes())
    reminder_id = "rm_" + secrets.token_hex(8)
    source_key = f"task:{task['id']}"
    db.execute(
        """
        INSERT OR IGNORE INTO reminders
            (id, user_id, plan_item_id, remind_at, status, reminder_type,
             title, content, source_key, related_object_id)
        VALUES (?, ?, NULL, ?, 'queued', 'task', ?, ?, ?, ?)
        """,
        (
            reminder_id,
            task["user_id"],
            _iso(remind_at),
            f"任务提醒：{task['title']}",
            f"任务“{task['title']}”即将到期。",
            source_key,
            task["id"],
        ),
    )
    row = db.execute("SELECT id FROM reminders WHERE source_key = ?", (source_key,)).fetchone()
    return row["id"] if row else None


def create_plan_item_reminders(
    db: sqlite3.Connection, user_id: str, plan_id: str
) -> int:
    """为一份已确认计划里的学习/考试时间块补提醒。幂等：source_key 唯一。"""
    rows = db.execute(
        "SELECT id, start_at, title, item_type, task_id, exam_id "
        "FROM plan_items WHERE plan_id = ?",
        (plan_id,),
    ).fetchall()
    created = 0
    for item in rows:
        if item["item_type"] not in {"task", "exam"}:
            continue
        start = _parse(item["start_at"])
        if start is None:
            continue
        remind_at = start - timedelta(minutes=lead_minutes())
        source_key = f"plan_item:{item['id']}"
        db.execute(
            """
            INSERT OR IGNORE INTO reminders
                (id, user_id, plan_item_id, remind_at, status, reminder_type,
                 title, content, source_key, related_object_id)
            VALUES (?, ?, ?, ?, 'queued', 'plan_item', ?, ?, ?, ?)
            """,
            (
                "rm_" + secrets.token_hex(8),
                user_id,
                item["id"],
                _iso(remind_at),
                f"学习提醒：{item['title']}",
                f"{item['title']} 即将开始。",
                source_key,
                item["task_id"] or item["exam_id"] or item["id"],
            ),
        )
        created += 1
    return created


def cancel_task_reminders(db: sqlite3.Connection, user_id: str, task_id: str) -> int:
    """任务完成/删除后，取消还没发出的任务提醒和对应学习块提醒。"""
    cursor = db.execute(
        """
        UPDATE reminders
        SET status = 'cancelled', claim_token = NULL, claimed_at = NULL,
            lease_expires_at = NULL, next_retry_at = NULL
        WHERE user_id = ? AND status = 'queued'
          AND (
            source_key = ?
            OR plan_item_id IN (SELECT id FROM plan_items WHERE task_id = ?)
          )
        """,
        (user_id, f"task:{task_id}", task_id),
    )
    return cursor.rowcount or 0


def cancel_plan_reminders(db: sqlite3.Connection, user_id: str, plan_id: str) -> int:
    cursor = db.execute(
        """
        UPDATE reminders
        SET status = 'cancelled', claim_token = NULL, claimed_at = NULL,
            lease_expires_at = NULL, next_retry_at = NULL
        WHERE user_id = ? AND status IN ('queued', 'failed')
          AND plan_item_id IN (SELECT id FROM plan_items WHERE plan_id = ?)
        """,
        (user_id, plan_id),
    )
    return cursor.rowcount or 0


# ---------------------------------------------------------------- 有效性
def _candidate_rows(db: sqlite3.Connection, now: datetime, limit: int):
    return db.execute(
        """
        SELECT r.*, u.wecom_userid
        FROM reminders r
        JOIN users u ON u.id = r.user_id
        WHERE r.status = 'queued'
          AND r.remind_at <= ?
          AND (r.next_retry_at IS NULL OR r.next_retry_at <= ?)
          AND (r.claim_token IS NULL OR r.lease_expires_at IS NULL
               OR r.lease_expires_at <= ?)
          AND u.wecom_userid IS NOT NULL AND TRIM(u.wecom_userid) <> ''
        ORDER BY r.remind_at, r.id
        LIMIT ?
        """,
        (_iso(now), _iso(now), _iso(now), max(limit * 4, limit)),
    ).fetchall()


def _is_still_valid(db: sqlite3.Connection, row: sqlite3.Row) -> tuple[bool, dict | None]:
    rtype = row["reminder_type"] or "plan_item"
    plan_item = None
    if row["plan_item_id"]:
        plan_item = db.execute(
            """
            SELECT pi.id, pi.task_id, pi.exam_id, p.status AS plan_status
            FROM plan_items pi JOIN plans p ON p.id = pi.plan_id
            WHERE pi.id = ?
            """,
            (row["plan_item_id"],),
        ).fetchone()
        if plan_item is None or plan_item["plan_status"] != "confirmed":
            return False, None
        if plan_item["task_id"]:
            task = db.execute(
                "SELECT id, status, deleted_at FROM tasks WHERE id = ? AND user_id = ?",
                (plan_item["task_id"], row["user_id"]),
            ).fetchone()
            if task is None or task["deleted_at"] or task["status"] == "done":
                return False, None
        if plan_item["exam_id"]:
            exam = db.execute(
                "SELECT id, status FROM exams WHERE id = ? AND user_id = ?",
                (plan_item["exam_id"], row["user_id"]),
            ).fetchone()
            if exam is None or exam["status"] == "cancelled":
                return False, None
        return True, {
            "related_object_id": row["related_object_id"] or plan_item["task_id"] or plan_item["exam_id"] or row["plan_item_id"],
        }

    related = row["related_object_id"]
    if rtype == "task":
        task = db.execute(
            "SELECT id, status, deleted_at FROM tasks WHERE id = ? AND user_id = ?",
            (related, row["user_id"]),
        ).fetchone()
        if task is None or task["deleted_at"] or task["status"] == "done":
            return False, None
    elif rtype == "exam":
        exam = db.execute(
            "SELECT id, status FROM exams WHERE id = ? AND user_id = ?",
            (related, row["user_id"]),
        ).fetchone()
        if exam is None or exam["status"] == "cancelled":
            return False, None
    else:
        return False, None
    return True, {"related_object_id": related}


def _render_claim(row: sqlite3.Row, token: str, lease: datetime, related: dict) -> dict:
    return {
        "reminder_id": row["id"],
        "userid": row["user_id"],
        "wecom_userid": row["wecom_userid"],
        "reminder_time": row["remind_at"],
        "reminder_type": row["reminder_type"] or "plan_item",
        "title": row["title"] or "学习提醒",
        "content": row["content"] or row["title"] or "有一条学习提醒到时间了。",
        "related_object_id": related.get("related_object_id") or row["related_object_id"],
        "claim_token": token,
        "lease_expires_at": _iso(lease),
    }


def claim_due(
    *,
    limit: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> list[dict]:
    """原子领取到期提醒；返回 claim_token/lease。"""
    now = _now()
    lease = now + timedelta(seconds=lease_seconds())
    batch = claim_limit(limit)
    own = conn is None
    db = get_connection() if own else conn
    try:
        if own:
            db.execute("BEGIN IMMEDIATE")
        rows = _candidate_rows(db, now, batch)
        claimed = []
        for row in rows:
            if len(claimed) >= batch:
                break
            valid, related = _is_still_valid(db, row)
            if not valid:
                continue
            token = _token()
            cursor = db.execute(
                """
                UPDATE reminders
                SET claim_token = ?, claimed_at = ?, lease_expires_at = ?
                WHERE id = ? AND status = 'queued'
                  AND (claim_token IS NULL OR lease_expires_at IS NULL
                       OR lease_expires_at <= ?)
                """,
                (token, _iso(now), _iso(lease), row["id"], _iso(now)),
            )
            if cursor.rowcount == 1:
                claimed.append(_render_claim(row, token, lease, related or {}))
        if own:
            db.commit()
        return claimed
    except Exception:
        if own:
            db.rollback()
        raise
    finally:
        if own:
            db.close()


# ---------------------------------------------------------------- 回报
def _valid_sent_at(value: str | None) -> str:
    if value is None or not str(value).strip():
        return _iso(_now())
    parsed = _parse(str(value))
    if parsed is None:
        raise ReminderError("INVALID_SENT_AT", "sent_at 必须是 ISO 8601 时间")
    return _iso(parsed)


def report_result(
    reminder_id: str,
    *,
    claim_token: str,
    status: str,
    error_message: str | None = None,
    sent_at: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict:
    if status not in {"success", "failed"}:
        raise ReminderError("INVALID_REMINDER_STATUS", "status 只能是 success 或 failed")
    own = conn is None
    db = get_connection() if own else conn
    try:
        row = db.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
        if row is None:
            raise ReminderError("REMINDER_NOT_FOUND", "提醒不存在。")
        if row["status"] == "sent":
            if status == "success" and row["claim_token"] == claim_token:
                return {"reminder_id": reminder_id, "status": "sent", "duplicate": True,
                        "sent_at": row["sent_at"], "retry_count": row["attempts"]}
            raise ReminderError("REMINDER_ALREADY_SENT", "提醒已经发送成功，不能重复或降级。")
        if row["status"] != "queued":
            raise ReminderError("INVALID_REMINDER_STATE", "提醒当前状态不允许回报。")
        if not row["claim_token"] or not secrets.compare_digest(str(row["claim_token"]), str(claim_token)):
            raise ReminderError("INVALID_CLAIM", "claim_token 无效或已被新领取替换。")
        lease = _parse(row["lease_expires_at"])
        if lease is None or lease <= _now():
            raise ReminderError("CLAIM_EXPIRED", "领取租约已过期，请重新领取。")

        if status == "success":
            sent = _valid_sent_at(sent_at)
            cursor = db.execute(
                """
                UPDATE reminders
                SET status = 'sent', sent_at = ?, last_error = NULL,
                    claimed_at = NULL, lease_expires_at = NULL,
                    next_retry_at = NULL
                WHERE id = ? AND claim_token = ? AND status = 'queued'
                """,
                (sent, reminder_id, claim_token),
            )
            if cursor.rowcount != 1:
                db.rollback()
                latest = db.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
                if latest and latest["status"] == "sent" and latest["claim_token"] == claim_token:
                    return {"reminder_id": reminder_id, "status": "sent", "duplicate": True,
                            "sent_at": latest["sent_at"], "retry_count": latest["attempts"]}
                raise ReminderError("INVALID_REMINDER_STATE", "提醒状态已变化，请重新领取。")
            db.commit()
            return {"reminder_id": reminder_id, "status": "sent", "duplicate": False,
                    "sent_at": sent, "retry_count": row["attempts"]}

        attempts = int(row["attempts"] or 0) + 1
        limit = max_attempts()
        error = _format_error(error_message)
        if attempts >= limit:
            cursor = db.execute(
                """
                UPDATE reminders
                SET status = 'failed', attempts = ?, last_error = ?,
                    claim_token = NULL, claimed_at = NULL, lease_expires_at = NULL,
                    next_retry_at = NULL
                WHERE id = ? AND claim_token = ? AND status = 'queued'
                """,
                (attempts, error, reminder_id, claim_token),
            )
            if cursor.rowcount != 1:
                db.rollback()
                raise ReminderError("INVALID_REMINDER_STATE", "提醒状态已变化，请重新领取。")
            db.commit()
            return {"reminder_id": reminder_id, "status": "failed", "duplicate": False,
                    "retry_count": attempts, "last_error": error}
        delay = RETRY_DELAYS_SECONDS[min(attempts - 1, len(RETRY_DELAYS_SECONDS) - 1)]
        next_retry = _iso(_now() + timedelta(seconds=delay))
        cursor = db.execute(
            """
            UPDATE reminders
            SET status = 'queued', attempts = ?, last_error = ?,
                claim_token = NULL, claimed_at = NULL, lease_expires_at = NULL,
                next_retry_at = ?
            WHERE id = ? AND claim_token = ? AND status = 'queued'
            """,
            (attempts, error, next_retry, reminder_id, claim_token),
        )
        if cursor.rowcount != 1:
            db.rollback()
            raise ReminderError("INVALID_REMINDER_STATE", "提醒状态已变化，请重新领取。")
        db.commit()
        return {"reminder_id": reminder_id, "status": "queued", "duplicate": False,
                "retry_count": attempts, "next_retry_at": next_retry, "last_error": error}
    except Exception:
        if own:
            db.rollback()
        raise
    finally:
        if own:
            db.close()
