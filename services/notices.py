"""通知保存（只存原文，不解析、不改考试、不生成预览）。

安全边界：
    通知原文属于不可信外部数据，只作为普通字符串存进 `notifications.raw_text`。
    不执行其中任何文字，也不据此自动改考试或计划。

与 C 的约定：
    C 的 `ApiClient.save_notice(text, expected_version)` 发
        POST /v1/notices  {"text": "...", "expected_version": 1}
    `expected_version` 只是演示端的并发标记；通知是追加写入，不影响计划版本，
    这里接收但不做冲突校验（见 docs/API_CONTRACT.md）。
"""

from __future__ import annotations

import re
import secrets
import sqlite3
from datetime import date, datetime

from services import clock
from services.queries import _connection, _load_user, _normalize_time

# 与 C 的输入限制保持一致（web/client.py 里也是 20000）
MAX_NOTICE_LENGTH = 20000

# 企微消息 ID 的长度上限（防止异常长字符串）
MAX_WECOM_MSG_ID_LENGTH = 128

MATCH_TYPES = {"exam", "class", "task", "unknown"}

# 数据库没有 channel 列，这是**展示用默认值**，不代表真实来源
CHANNEL_UNKNOWN = "未标注"

NOTICE_STATUS_LABELS = {
    "parsed": "已解析",
    "needs_clarification": "待确认",
    "applied": "已应用",
    "duplicate": "重复",
    "ignored": "已忽略",
}


class NoticeError(Exception):
    """通知保存/校验失败。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def render_notice(
    row: sqlite3.Row,
    *,
    status_label: str | None = None,
    preview_ids: list[str] | None = None,
) -> dict:
    """把 notifications 行转成 C 需要的结构。

    status_label/preview_ids 由 workspace 根据预览结果派生后传入；
    不传时退回通知表自身状态（保存接口仍显示"待解析"）。
    """
    if status_label is not None:
        label = status_label
    elif row["status"] == "parsed" and not row["parse_json"]:
        label = "待解析"
    else:
        label = NOTICE_STATUS_LABELS.get(row["status"], row["status"])

    return {
        "id": row["id"],
        "text": row["raw_text"],
        "status": label,
        "channel": CHANNEL_UNKNOWN,
        "received_at": _normalize_time(row["received_at"]),
        "published_at": _normalize_time(row["published_at"]),
        "preview_ids": preview_ids or [],
    }


def get_notice(
    user_id: str, notice_id: str, *, conn: sqlite3.Connection | None = None
) -> dict | None:
    """按用户读取一条通知；不属于该用户时返回 None。"""
    with _connection(conn) as db:
        row = db.execute(
            "SELECT * FROM notifications WHERE id = ? AND user_id = ?",
            (notice_id, user_id),
        ).fetchone()
    return render_notice(row) if row else None


def assert_notices_owned(
    user_id: str,
    notice_ids: list[str],
    *,
    conn: sqlite3.Connection | None = None,
) -> list[str]:
    """校验这些通知都属于该用户；有任何一个不属于就报错。"""
    ids = [notice_id for notice_id in dict.fromkeys(notice_ids) if notice_id]
    if not ids:
        return []

    with _connection(conn) as db:
        placeholders = ", ".join("?" for _ in ids)
        rows = db.execute(
            f"SELECT id FROM notifications WHERE user_id = ? AND id IN ({placeholders})",
            (user_id, *ids),
        ).fetchall()

    owned = {row["id"] for row in rows}
    missing = [notice_id for notice_id in ids if notice_id not in owned]
    if missing:
        raise NoticeError(
            "NOTICE_NOT_FOUND",
            f"通知不存在或不属于当前用户：{', '.join(missing)}",
        )
    return ids


def save_notice(
    user_id: str,
    text: str,
    *,
    wecom_msg_id: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict:
    """保存一条通知原文。

    - `wecom_msg_id` 为空：保持原有行为，直接新增
    - `wecom_msg_id` 非空：按 (user_id, wecom_msg_id) 去重，重复时返回原记录
      （不覆盖原文、不更新状态与时间，也不会看到其他用户的通知）
    """
    if not isinstance(text, str):
        raise NoticeError("EMPTY_NOTICE", "通知原文必须是文本")

    raw = text.strip()
    if not raw:
        raise NoticeError("EMPTY_NOTICE", "通知原文不能为空")
    if len(raw) > MAX_NOTICE_LENGTH:
        raise NoticeError(
            "NOTICE_TOO_LONG", f"通知原文不能超过 {MAX_NOTICE_LENGTH} 字"
        )

    msg_id = _clean_msg_id(wecom_msg_id)
    now = clock.get_now()
    notice_id = f"nt_{secrets.token_hex(6)}"

    with _connection(conn) as db:
        try:
            _load_user(db, user_id)
        except Exception as exc:                      # queries.UserNotFoundError
            raise NoticeError("USER_NOT_FOUND", f"用户 {user_id!r} 不存在") from exc

        duplicate = False
        if msg_id is None:
            with db:
                db.execute(
                    """
                    INSERT INTO notifications (id, user_id, wecom_msg_id, raw_text,
                                               received_at, published_at, parse_json, status)
                    VALUES (?, ?, NULL, ?, ?, NULL, NULL, 'parsed')
                    """,
                    (notice_id, user_id, raw, now.isoformat()),
                )
            row = db.execute(
                "SELECT * FROM notifications WHERE id = ? AND user_id = ?",
                (notice_id, user_id),
            ).fetchone()
        else:
            with db:
                cursor = db.execute(
                    """
                    INSERT INTO notifications (id, user_id, wecom_msg_id, raw_text,
                                               received_at, published_at, parse_json, status)
                    VALUES (?, ?, ?, ?, ?, NULL, NULL, 'parsed')
                    ON CONFLICT(user_id, wecom_msg_id) DO NOTHING
                    """,
                    (notice_id, user_id, msg_id, raw, now.isoformat()),
                )
            if cursor.rowcount == 0:
                duplicate = True
                row = db.execute(
                    "SELECT * FROM notifications WHERE user_id = ? AND wecom_msg_id = ?",
                    (user_id, msg_id),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT * FROM notifications WHERE id = ? AND user_id = ?",
                    (notice_id, user_id),
                ).fetchone()

    rendered = render_notice(row)
    rendered["duplicate"] = duplicate
    rendered["message"] = (
        "这条消息已经保存过，没有重复创建。" if duplicate else "原文已保存，等待后续处理。"
    )
    return rendered


# ---------------------------------------------------------------- 候选匹配
_PUNCT_RE = re.compile(r"[\s\u3000，。、：:；;（）()【】\[\]“”\"'·\-—_/]+")


def _clean_msg_id(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise NoticeError("INVALID_ARGUMENT", "wecom_msg_id 必须是文本")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_WECOM_MSG_ID_LENGTH:
        raise NoticeError(
            "INVALID_ARGUMENT", f"wecom_msg_id 不能超过 {MAX_WECOM_MSG_ID_LENGTH} 字"
        )
    return cleaned


def _clean_text(value, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise NoticeError("INVALID_ARGUMENT", f"{field} 必须是文本")
    cleaned = value.strip()
    return cleaned or None


def _parse_day(value) -> date | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise NoticeError("INVALID_TIME", "date 必须是 YYYY-MM-DD 字符串")
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise NoticeError("INVALID_TIME", "date 必须是 YYYY-MM-DD 格式") from exc


def _parse_aware(value, field: str):
    """解析带时区的 ISO 时间；无时区一律拒绝，不假设 UTC。"""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise NoticeError("INVALID_TIME", f"{field} 必须是带时区的 ISO 8601 字符串")
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise NoticeError(
            "INVALID_TIME", f"{field} 格式不正确，需要带时区的 ISO 8601"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise NoticeError("INVALID_TIME", f"{field} 必须带时区，例如 +08:00")
    return parsed.astimezone(clock.get_timezone())


def _norm(value: str) -> str:
    return _PUNCT_RE.sub("", value.lower())


def _text_match(left: str | None, right: str | None) -> bool:
    """归一化后相等，或较短一方包含于较长一方（至少 2 字）。"""
    if not left or not right:
        return False
    a, b = _norm(left), _norm(right)
    if not a or not b:
        return False
    if a == b:
        return True
    return min(len(a), len(b)) >= 2 and (a in b or b in a)


def _hhmm(value: datetime) -> str:
    return value.strftime("%H:%M")


def _iso(date_text: str, hhmm: str | None) -> str | None:
    if not hhmm:
        return None
    moment = datetime.fromisoformat(f"{date_text}T{hhmm}:00").replace(
        tzinfo=clock.get_timezone()
    )
    return moment.isoformat()


def _overlap(start: datetime | None, end: datetime | None,
             other_start: datetime, other_end: datetime) -> bool:
    if start is None:
        return False
    left_end = end or start
    return start < other_end and other_start < left_end


def _reason(matched: list[str], diffs: list[str]) -> str:
    text = "匹配：" + "、".join(matched) if matched else "匹配：无"
    if diffs:
        text += "；差异：" + "；".join(diffs)
    return text


def _match_exams(db, user_id, title, course, day, start, location):
    rows = db.execute(
        """
        SELECT e.*, c.name AS course_name
        FROM exams e LEFT JOIN courses c ON c.id = e.course_id
        WHERE e.user_id = ? AND e.status <> 'cancelled'
        """,
        (user_id,),
    ).fetchall()

    found = []
    for row in rows:
        matched, diffs = [], []

        if title:
            if _text_match(title, row["name"]):
                matched.append("title")
            else:
                diffs.append(f"标题不一致：通知 {title}，记录 {row['name']}")
        if course:
            if _text_match(course, row["course_name"]) or _text_match(course, row["name"]):
                matched.append("course")
            else:
                diffs.append(
                    f"课程不一致：通知 {course}，记录 {row['course_name'] or '未填写'}"
                )
        if day is not None:
            if row["exam_date"] == day.isoformat():
                matched.append("date")
            else:
                diffs.append(f"日期不一致：通知 {day.isoformat()}，记录 {row['exam_date']}")
        if start is not None:
            if not row["start_time"]:
                diffs.append(f"时间不一致：通知 {start.isoformat()}，记录 未填写")
            else:
                exam_start = datetime.fromisoformat(
                    f"{row['exam_date']}T{row['start_time']}:00"
                ).replace(tzinfo=clock.get_timezone())
                if start == exam_start:
                    matched.append("start_at")
                else:
                    diffs.append(
                        f"时间不一致：通知 {start.isoformat()}，记录 {exam_start.isoformat()}"
                    )
        if location:
            if _text_match(location, row["location"]):
                matched.append("location")
            else:
                diffs.append(f"地点不一致：通知 {location}，记录 {row['location'] or '未填写'}")

        # 只有标题/课程/日期之一命中才算候选；地点或时间单独命中太弱
        if not ({"title", "course", "date"} & set(matched)):
            continue

        found.append(
            {
                "id": row["id"],
                "type": "exam",
                "title": row["name"],
                "date": row["exam_date"],
                "start_at": _iso(row["exam_date"], row["start_time"]),
                "end_at": _iso(row["exam_date"], row["end_time"]),
                "location": row["location"],
                "matched_fields": matched,
                "differences": diffs,
                "reason": _reason(matched, diffs),
            }
        )

    missing = []
    if not (title or course):
        missing.append("title")
    if day is None and start is None:
        missing.append("date")
    return found, missing


def _match_classes(db, user_id, title, course, day, start, end, location):
    rows = db.execute(
        """
        SELECT s.*, c.name AS course_name
        FROM class_sessions s JOIN courses c ON c.id = s.course_id
        WHERE s.user_id = ? AND s.status <> 'cancelled'
        """,
        (user_id,),
    ).fetchall()

    found = []
    for row in rows:
        matched, diffs = [], []
        names = [x for x in (course, title) if x]
        if row["course_name"] and any(_text_match(x, row["course_name"]) for x in names):
            matched.append("course")
        elif course:
            diffs.append(f"课程不一致：通知 {course}，记录 {row['course_name'] or '未填写'}")
        if day is not None:
            if row["session_date"] == day.isoformat():
                matched.append("date")
            else:
                diffs.append(f"日期不一致：通知 {day.isoformat()}，记录 {row['session_date']}")
        if start is not None:
            s_start = datetime.fromisoformat(
                f"{row['session_date']}T{row['start_time']}:00"
            ).replace(tzinfo=clock.get_timezone())
            s_end = datetime.fromisoformat(
                f"{row['session_date']}T{row['end_time']}:00"
            ).replace(tzinfo=clock.get_timezone())
            if _overlap(start, end, s_start, s_end):
                matched.append("start_at")
            else:
                diffs.append(
                    f"时间不一致：通知 {_hhmm(start)}，记录 {row['start_time']}–{row['end_time']}"
                )
        if location:
            if _text_match(location, row["location"]):
                matched.append("location")
            else:
                diffs.append(f"地点不一致：通知 {location}，记录 {row['location'] or '未填写'}")

        # 给了日期 → 只保留当天的课次；没给日期 → 靠课程名
        if day is not None and "date" not in matched:
            continue
        if day is None and "course" not in matched:
            continue

        found.append(
            {
                "id": row["id"],
                "type": "class",
                "title": row["course_name"],
                "course": row["course_name"],
                "date": row["session_date"],
                "start_at": _iso(row["session_date"], row["start_time"]),
                "end_at": _iso(row["session_date"], row["end_time"]),
                "location": row["location"],
                "matched_fields": matched,
                "differences": diffs,
                "reason": _reason(matched, diffs),
            }
        )

    missing = []
    if not (course or title):
        missing.append("course")
    if day is None:
        missing.append("date")
    return found, missing


def _match_tasks(db, user_id, title, course, location):
    rows = db.execute(
        """
        SELECT t.*, c.name AS course_name, g.title AS goal_title,
               e.name AS exam_name
        FROM tasks t
        LEFT JOIN courses c ON c.id = t.course_id
        LEFT JOIN goals g ON g.id = t.goal_id
        LEFT JOIN exams e ON e.id = g.exam_id
        WHERE t.user_id = ? AND t.deleted_at IS NULL
        """,
        (user_id,),
    ).fetchall()

    found = []
    for row in rows:
        matched, diffs = [], []
        if title:
            if _text_match(title, row["title"]):
                matched.append("title")
            else:
                diffs.append(f"标题不一致：通知 {title}，记录 {row['title']}")
        course_names = [row["course_name"], row["exam_name"], row["goal_title"]]
        if course and any(_text_match(course, name) for name in course_names if name):
            matched.append("course")
        if location and row["course_id"]:
            diffs.append("地点不在任务上：任务只有课程地点，未参与比对")

        if not matched:
            continue

        found.append(
            {
                "id": row["id"],
                "type": "task",
                "title": row["title"],
                "course": row["course_name"] or row["exam_name"],
                "due_at": row["due_at"],
                "status": row["status"],
                "remaining_minutes": row["remaining_minutes"],
                "matched_fields": matched,
                "differences": diffs,
                "reason": _reason(matched, diffs),
            }
        )

    missing = []
    if not (title or course):
        missing.append("title")
    return found, missing


def match_notice(
    user_id: str,
    candidate: dict,
    *,
    conn: sqlite3.Connection | None = None,
) -> dict:
    """把 A 解析出的结构化候选，匹配到当前用户已有的考试/课次/任务。

    只读：不修改任何正式数据。信息不足时返回 missing_fields，绝不猜。
    """
    if not isinstance(candidate, dict):
        raise NoticeError("INVALID_ARGUMENT", "candidate 必须是对象")

    raw_type = candidate.get("type") or "unknown"
    if not isinstance(raw_type, str):
        raise NoticeError("INVALID_ARGUMENT", "type 必须是字符串")
    ctype = raw_type.strip().lower()
    if ctype not in MATCH_TYPES:
        raise NoticeError(
            "INVALID_ARGUMENT", "type 只能是 exam / class / task / unknown"
        )

    title = _clean_text(candidate.get("title"), "title")
    course = _clean_text(candidate.get("course"), "course")
    location = _clean_text(candidate.get("location"), "location")
    excerpt = _clean_text(candidate.get("source_excerpt"), "source_excerpt")
    day = _parse_day(candidate.get("date"))
    start = _parse_aware(candidate.get("start_at"), "start_at")
    end = _parse_aware(candidate.get("end_at"), "end_at")

    if start is not None and end is not None and end <= start:
        raise NoticeError("INVALID_TIME", "end_at 必须晚于 start_at")

    with _connection(conn) as db:
        try:
            _load_user(db, user_id)
        except Exception as exc:                      # queries.UserNotFoundError
            raise NoticeError("USER_NOT_FOUND", f"用户 {user_id!r} 不存在") from exc

        if ctype == "exam":
            found, missing = _match_exams(db, user_id, title, course, day, start, location)
        elif ctype == "class":
            found, missing = _match_classes(
                db, user_id, title, course, day, start, end, location
            )
        elif ctype == "task":
            found, missing = _match_tasks(db, user_id, title, course, location)
        else:
            found, missing = [], ["type"]

    found.sort(key=lambda item: (-len(item["matched_fields"]), item["type"], item["id"]))

    return {
        "type": ctype,
        "candidates": found,
        "missing_fields": missing,
        "ambiguous": len(found) > 1,
        "needs_user_confirmation": bool(found),
        "source_excerpt": excerpt,
        "query": {
            "title": title,
            "course": course,
            "date": day.isoformat() if day else None,
            "start_at": start.isoformat() if start else None,
            "end_at": end.isoformat() if end else None,
            "location": location,
        },
    }
