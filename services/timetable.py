"""网页 Word 课表上传：解析、预览草稿、确认导入（事务）。

复用 A 的纯解析器 `agent/unipulse/timetable_parser.py`：
    parse_timetable(path) -> dict(periods/rules/title/...)
    expand_rules(parsed, first_week_monday) -> list[{payload, metadata}]

本模块只负责：文件校验、草稿、重复/冲突判断、事务写入、导入记录。
"""

from __future__ import annotations

import importlib.util
import io
import json
import re
import secrets
import sqlite3
import tempfile
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

from services import clock
from services.classes import _insert_session
from services.queries import _connection, _load_user

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_ROWS = 1000
MAX_EXPANDED_SESSIONS = 800
PREVIEW_TTL_MINUTES = 30
ALLOWED_SUFFIXES = (".doc", ".docx")
PARSER_RELATIVE = Path("agent") / "unipulse" / "timetable_parser.py"


class TimetableError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _load_parser():
    path = Path(__file__).resolve().parent.parent / PARSER_RELATIVE
    if not path.exists():
        raise TimetableError(
            "PARSER_NOT_AVAILABLE",
            "课表解析器尚未部署（缺少 agent/unipulse/timetable_parser.py），本次没有导入。",
        )
    spec = importlib.util.spec_from_file_location("unipulse_timetable_parser", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _validate_file(filename: str, data: bytes) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise TimetableError("INVALID_FILE", "只支持学校导出的 .doc（Flat OPC XML）或 .docx 课表")
    if not data:
        raise TimetableError("INVALID_FILE", "上传的文件为空")
    if len(data) > MAX_FILE_BYTES:
        raise TimetableError("TIMETABLE_TOO_LARGE", "课表文件不能超过 20MB")

    if zipfile.is_zipfile(io.BytesIO(data)):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if "word/document.xml" not in archive.namelist():
                    raise TimetableError("INVALID_FILE", "不是 Word 文档结构")
                if archive.getinfo("word/document.xml").file_size > 40 * 1024 * 1024:
                    raise TimetableError("INVALID_FILE", "课表正文过大")
        except TimetableError:
            raise
        except Exception as exc:  # zipfile.BadZipFile 等
            raise TimetableError("INVALID_FILE", "无法读取 Word 文件") from exc
    else:
        upper = data.upper()
        if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
            raise TimetableError("INVALID_FILE", "不支持带 DTD/实体声明的文件")
        head = data.lstrip()[:200]
        if not head.startswith(b"<"):
            raise TimetableError("INVALID_FILE", "无法识别的课表文件格式")
    return suffix


def _parse_upload(data: bytes, filename: str, first_monday: date, tmp_dir: Path | None = None):
    parser = _load_parser()
    suffix = _validate_file(filename, data)
    target_dir = tmp_dir or Path(tempfile.mkdtemp(prefix="unipulse-tt-"))
    target = target_dir / f"upload{suffix}"
    try:
        target.write_bytes(data)
        parsed = parser.parse_timetable(target)
        sessions = parser.expand_rules(parsed, first_monday.isoformat())
    except TimetableError:
        raise
    except ValueError as exc:
        raise TimetableError("INVALID_TIMETABLE", f"课表解析失败：{exc}") from exc
    finally:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
    return parsed, sessions


def _parse_monday(value: str) -> date:
    if not isinstance(value, str) or not value.strip():
        raise TimetableError("INVALID_DATE", "first_week_monday 不能为空")
    try:
        monday = date.fromisoformat(value.strip())
    except ValueError as exc:
        raise TimetableError("INVALID_DATE", "first_week_monday 必须是 YYYY-MM-DD") from exc
    if monday.isoweekday() != 1:
        raise TimetableError("INVALID_DATE", "first_week_monday 必须是周一")
    if not 2000 <= monday.year <= 2100:
        raise TimetableError("INVALID_DATE", "first_week_monday 年份超出合理范围")
    return monday


def _parse_dt(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise TimetableError("INVALID_TIMETABLE", "课表里的时间格式不正确") from exc
    if parsed.tzinfo is None:
        raise TimetableError("INVALID_TIMETABLE", "课表里的时间必须带时区")
    return parsed.astimezone(clock.get_timezone())


def _rows_from_expansion(sessions: list[dict], source_filename: str) -> list[dict]:
    if not isinstance(sessions, list) or not sessions:
        raise TimetableError("INVALID_TIMETABLE", "课表里没有识别到任何课程")
    if len(sessions) > MAX_EXPANDED_SESSIONS:
        raise TimetableError("INVALID_TIMETABLE", "展开后的课次过多，请检查周次或分批导入")

    rows = []
    for item in sessions:
        payload = item.get("payload") or {}
        meta = item.get("metadata") or {}
        course = str(payload.get("course") or "").strip()
        if not course:
            raise TimetableError("INVALID_TIMETABLE", "存在没有课程名的课次")
        start = _parse_dt(payload.get("start_at"))
        end = _parse_dt(payload.get("end_at"))
        if end <= start or end.date() != start.date():
            raise TimetableError("INVALID_TIMETABLE", f"「{course}」的时间段不合法")
        rows.append(
            {
                "course": course[:60],
                "teacher": str(meta.get("teacher") or ""),
                "location": str(payload.get("location") or ""),
                "week": meta.get("week"),
                "weekday": start.date().isoweekday(),
                "session_date": start.date().isoformat(),
                "start_at": start.isoformat(),
                "end_at": end.isoformat(),
                "source_file": str(meta.get("source_file") or source_filename),
            }
        )
    return rows


def _normalize_location(value: str) -> str:
    return (value or "").strip().lower()


def _overlaps(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
    return a_start < b_end and b_start < a_end


def _existing_sessions(db, user_id: str, date_from: date, date_to: date) -> list[dict]:
    rows = db.execute(
        """
        SELECT s.session_date, s.start_time, s.end_time, s.location, c.name AS course_name
        FROM class_sessions s
        JOIN courses c ON c.id = s.course_id AND c.user_id = s.user_id
        WHERE s.user_id = ? AND s.status <> 'cancelled'
          AND s.session_date BETWEEN ? AND ?
        """,
        (user_id, date_from.isoformat(), date_to.isoformat()),
    ).fetchall()
    tz = clock.get_timezone()
    existing = []
    for row in rows:
        existing.append(
            {
                "course": row["course_name"],
                "date": row["session_date"],
                "start": datetime.fromisoformat(
                    f"{row['session_date']}T{row['start_time']}:00"
                ).replace(tzinfo=tz),
                "end": datetime.fromisoformat(
                    f"{row['session_date']}T{row['end_time']}:00"
                ).replace(tzinfo=tz),
                "location": _normalize_location(row["location"]),
            }
        )
    return existing


def _analyse(rows: list[dict], existing: list[dict]) -> tuple[list[dict], dict]:
    accepted: list[dict] = []
    result = []
    for row in rows:
        start = datetime.fromisoformat(row["start_at"])
        end = datetime.fromisoformat(row["end_at"])
        key = (
            row["course"],
            row["session_date"],
            start.strftime("%H:%M"),
            end.strftime("%H:%M"),
            _normalize_location(row["location"]),
        )
        duplicate = any(
            (item["course"], item["date"], item["start"].strftime("%H:%M"),
             item["end"].strftime("%H:%M"), item["location"]) == key
            for item in existing
        )
        is_conflict = False
        if not duplicate:
            is_conflict = any(
                _overlaps(start, end, item["start"], item["end"]) for item in existing
            )
            if not is_conflict:
                is_conflict = any(
                    _overlaps(start, end, item["start"], item["end"]) for item in accepted
                )
        if duplicate:
            status, reason = "duplicate", "已有相同课次，确认时跳过"
        elif is_conflict:
            status, reason = "conflict", "与已有或本文件内课次时间冲突"
        else:
            status, reason = "new", ""
            accepted.append(
                {"course": row["course"], "date": row["session_date"], "start": start,
                 "end": end, "location": _normalize_location(row["location"])}
            )
        result.append(
            {
                **{k: row[k] for k in ("course", "teacher", "location", "week",
                                       "weekday", "session_date", "start_at", "end_at")},
                "status": status,
                "reason": reason,
            }
        )

    summary = {
        "unique_courses": len({row["course"] for row in rows}),
        "total_sessions": len(rows),
        "new_count": sum(1 for row in result if row["status"] == "new"),
        "duplicate_count": sum(1 for row in result if row["status"] == "duplicate"),
        "conflict_count": sum(1 for row in result if row["status"] == "conflict"),
        "missing_location_count": sum(1 for row in rows if not row["location"].strip()),
    }
    return result, summary


def create_preview(
    user_id: str,
    filename: str,
    data: bytes,
    first_week_monday: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> dict:
    monday = _parse_monday(first_week_monday)
    _validate_file(filename, data)          # 文件不合法时不必依赖解析器存在
    parsed, sessions = _parse_upload(data, filename, monday)
    rows = _rows_from_expansion(sessions, filename)

    title = str(parsed.get("title") or "")
    years = [int(y) for y in re.findall(r"(20\d{2})", title)]
    if years and abs(monday.year - years[0]) > 1:
        raise TimetableError(
            "TIMETABLE_TERM_MISMATCH",
            f"文件里的学期（{title[:40]}）与第 1 周周一（{monday.isoformat()}）明显不符",
        )

    now = clock.get_now()
    preview_id = f"tt_{secrets.token_hex(8)}"
    expires = now + timedelta(minutes=PREVIEW_TTL_MINUTES)

    with _connection(conn) as db:
        _load_user(db, user_id)
        date_from = min(date.fromisoformat(r["session_date"]) for r in rows)
        date_to = max(date.fromisoformat(r["session_date"]) for r in rows)
        existing = _existing_sessions(db, user_id, date_from, date_to)
        analysed, summary = _analyse(rows, existing)
        status = "blocked" if summary["conflict_count"] else "ready"

        with db:
            db.execute(
                """
                INSERT INTO timetable_imports
                    (id, user_id, source_filename, term_label, first_week_monday,
                     status, summary_json, rows_json, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (preview_id, user_id, filename[:255], title[:120], monday.isoformat(),
                 status, json.dumps(summary, ensure_ascii=False),
                 json.dumps(analysed, ensure_ascii=False), expires.isoformat()),
            )

    date_from = min(item["session_date"] for item in analysed)
    date_to = max(item["session_date"] for item in analysed)
    blocked_reason = ""
    if summary["conflict_count"]:
        blocked_reason = f"有 {summary['conflict_count']} 条课次与已有课表时间冲突，需先处理"
    return {
        "preview_id": preview_id,
        "status": status,
        "can_confirm": status == "ready",
        "blocked_reason": blocked_reason,
        "source_filename": filename,
        "term_label": title,
        "first_week_monday": monday.isoformat(),
        "date_from": date_from,
        "date_to": date_to,
        "expires_at": expires.isoformat(),
        "summary": summary,
        "rows": analysed,
    }


def _load_import(db, user_id: str, preview_id: str) -> sqlite3.Row:
    row = db.execute(
        "SELECT * FROM timetable_imports WHERE id = ? AND user_id = ?",
        (preview_id, user_id),
    ).fetchone()
    if row is None:
        raise TimetableError("TIMETABLE_NOT_FOUND", "导入草稿不存在或不属于当前用户")
    return row


def _payload(row: sqlite3.Row) -> dict:
    status = row["status"]
    expired = (
        status != "applied"
        and datetime.fromisoformat(row["expires_at"]) <= clock.get_now()
    )
    rows = json.loads(row["rows_json"])
    summary = json.loads(row["summary_json"])
    final_status = "expired" if expired else status
    blocked_reason = ""
    if final_status == "blocked":
        blocked_reason = f"有 {summary.get('conflict_count', 0)} 条课次与已有课表时间冲突，需先处理"
    return {
        "preview_id": row["id"],
        "status": final_status,
        "can_confirm": final_status == "ready",
        "blocked_reason": blocked_reason,
        "source_filename": row["source_filename"],
        "term_label": row["term_label"],
        "first_week_monday": row["first_week_monday"],
        "date_from": min(item["session_date"] for item in rows) if rows else None,
        "date_to": max(item["session_date"] for item in rows) if rows else None,
        "expires_at": row["expires_at"],
        "summary": summary,
        "rows": rows,
        "applied": summary.get("applied"),
    }


def get_import(user_id: str, preview_id: str, *, conn=None) -> dict:
    with _connection(conn) as db:
        _load_user(db, user_id)
        return _payload(_load_import(db, user_id, preview_id))


def confirm_import(user_id: str, preview_id: str, *, conn=None) -> dict:
    now = clock.get_now()
    with _connection(conn) as db:
        _load_user(db, user_id)
        row = _load_import(db, user_id, preview_id)

        if row["status"] == "applied":
            summary = json.loads(row["summary_json"]).get("applied", {})
            rows = json.loads(row["rows_json"])
            return {
                "import_id": row["id"], "status": "applied",
                "created_count": summary.get("created_count", 0),
                "skipped_count": summary.get("skipped_count", 0),
                "duplicate": True,
                "date_from": min(item["session_date"] for item in rows),
                "date_to": max(item["session_date"] for item in rows),
                "message": "该课表已经导入过，没有重复写入。",
            }
        if datetime.fromisoformat(row["expires_at"]) <= now:
            raise TimetableError("TIMETABLE_EXPIRED", "导入草稿已过期，请重新上传课表")

        rows = json.loads(row["rows_json"])
        if any(item["status"] == "conflict" for item in rows):
            raise TimetableError("TIMETABLE_HAS_CONFLICTS", "草稿里还有未解决的冲突，不能确认导入")

        date_from = min(date.fromisoformat(r["session_date"]) for r in rows)
        date_to = max(date.fromisoformat(r["session_date"]) for r in rows)
        created = 0
        skipped = 0

        with db:
            # 冲突复检与写入在同一写事务内，避免复检后又被并发插入
            db.execute("BEGIN IMMEDIATE")
            existing = _existing_sessions(db, user_id, date_from, date_to)
            refreshed, summary = _analyse(rows, existing)
            if summary["conflict_count"]:
                raise TimetableError(
                    "TIMETABLE_CONFLICT_CHANGED",
                    "预览后课表发生变化，出现了新的时间冲突，请重新上传",
                )
            pending = [item for item in refreshed if item["status"] == "new"]
            skipped = sum(1 for item in refreshed if item["status"] == "duplicate")

            course_ids: dict[str, str] = {}
            for item in pending:
                course_name = item["course"]
                if course_name not in course_ids:
                    found = db.execute(
                        "SELECT id FROM courses WHERE user_id = ? AND name = ? LIMIT 1",
                        (user_id, course_name),
                    ).fetchone()
                    if found is None:
                        course_id = f"cr_{secrets.token_hex(6)}"
                        db.execute(
                            "INSERT INTO courses (id, user_id, name, teacher, location) "
                            "VALUES (?, ?, ?, ?, ?)",
                            (course_id, user_id, course_name,
                             item["teacher"] or None, item["location"] or None),
                        )
                    else:
                        course_id = found["id"]
                    course_ids[course_name] = course_id

                start = datetime.fromisoformat(item["start_at"])
                end = datetime.fromisoformat(item["end_at"])
                _insert_session(
                    db,
                    user_id=user_id,
                    course_id=course_ids[course_name],
                    session_date=item["session_date"],
                    start_time=start.strftime("%H:%M"),
                    end_time=end.strftime("%H:%M"),
                    location=item["location"],
                )
                created += 1

            applied_summary = {**summary, "applied": {
                "created_count": created, "skipped_count": skipped}}
            db.execute(
                "UPDATE timetable_imports SET status = 'applied', applied_at = ?, "
                "summary_json = ? WHERE id = ? AND user_id = ?",
                (now.isoformat(), json.dumps(applied_summary, ensure_ascii=False),
                 preview_id, user_id),
            )

    return {
        "import_id": preview_id,
        "status": "applied",
        "created_count": created,
        "skipped_count": skipped,
        "duplicate": False,
        "date_from": min(item["session_date"] for item in rows),
        "date_to": max(item["session_date"] for item in rows),
        "message": f"已导入 {created} 次课，跳过 {skipped} 条重复课次。",
    }
