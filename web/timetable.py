"""C 的课表导入状态机：只保存会话内草稿，不保存上传原文或 Token。"""
from datetime import date
from hashlib import sha256
from pathlib import PurePath
import re

from web.client import ClientError, parse_time

MAX_BYTES = 20 * 1024 * 1024
SUMMARY = ("unique_courses", "total_sessions", "new_count", "duplicate_count", "conflict_count", "missing_location_count")
ROW_STATES = {"new": "准备新增", "duplicate": "重复跳过", "conflict": "存在冲突"}


def validate_upload(filename, size, monday):
    if PurePath(filename.lower()).suffix not in {".doc", ".docx"}:
        raise ClientError("只支持学校导出的 .doc 或 .docx 课表。")
    if size <= 0 or size > MAX_BYTES:
        raise ClientError("请选择非空且不超过 20MB 的文件。")
    try:
        value = date.fromisoformat(monday)
        if value.weekday() != 0:
            raise ValueError
    except (TypeError, ValueError):
        raise ClientError("请按学校校历选择学期第1周周一，必须是周一。") from None


def validate_result(data, preview_id, query=False):
    id_key = "preview_id" if query else "import_id"
    if not isinstance(data, dict) or data.get(id_key) != preview_id or data.get("status") != "applied":
        raise ClientError("无法确认导入结果，请查询原草稿状态。")
    result = data.get("applied") if query else data
    if not isinstance(result, dict) or any(type(result.get(k)) is not int or result[k] < 0 for k in ("created_count", "skipped_count")):
        raise ClientError("后端缺少真实新增/跳过数量，请查询原草稿状态。")
    for key in ("date_from", "date_to"):
        try:
            date.fromisoformat(data[key])
        except (KeyError, TypeError, ValueError):
            raise ClientError("后端缺少导入日期范围，请查询原草稿状态。") from None
    return {**data, **result}


def validate_preview(data, expected_id=None):
    try:
        if not isinstance(data, dict) or not isinstance(data["preview_id"], str) or not data["preview_id"]:
            raise ValueError
        if expected_id is not None and data["preview_id"] != expected_id:
            raise ValueError
        status = data["status"]
        if status not in {"ready", "blocked", "expired", "applied"} or type(data["can_confirm"]) is not bool:
            raise ValueError
        if data["can_confirm"] != (status == "ready"):
            raise ValueError
        if any(not isinstance(data[k], str) for k in ("source_filename", "term_label", "first_week_monday", "blocked_reason")):
            raise ValueError
        validate_upload(data["source_filename"], 1, data["first_week_monday"])
        parse_time(data["expires_at"])
        for key in ("date_from", "date_to"):
            date.fromisoformat(data[key])
        summary, rows = data["summary"], data["rows"]
        if not isinstance(summary, dict) or any(type(summary.get(k)) is not int or summary[k] < 0 for k in SUMMARY):
            raise ValueError
        if not isinstance(rows, list) or not rows or len(rows) != summary["total_sessions"]:
            raise ValueError
        counts = {s: 0 for s in ROW_STATES}
        for row in rows:
            if any(not isinstance(row.get(k), str) for k in ("course", "teacher", "location", "reason")):
                raise ValueError
            if type(row.get("week")) is not int or row["week"] < 1 or type(row.get("weekday")) is not int or not 1 <= row["weekday"] <= 7:
                raise ValueError
            if parse_time(row["end_at"]) <= parse_time(row["start_at"]):
                raise ValueError
            counts[row["status"]] += 1
        # applied 查询的 rows 是原草稿，summary 会被后端复检更新；不能当作最新逐项结果。
        if status != "applied" and any(counts[s] != summary[k] for s, k in (("new", "new_count"), ("duplicate", "duplicate_count"), ("conflict", "conflict_count"))):
            raise ValueError
        if status == "ready" and summary["conflict_count"]:
            raise ValueError
    except (KeyError, ValueError, TypeError, ClientError):
        raise ClientError("课表预览返回字段不完整或不一致，未允许确认。") from None
    return data


def bind_session(session, client):
    scope = "demo" if client.is_demo else sha256((str(client.base) + "\0" + str(client.token)).encode()).hexdigest()
    state = session.get("timetable_import")
    if not state or state["scope"] != scope:
        for key in list(session):
            if key.startswith("tt_"):
                del session[key]
        state = {"scope": scope, "fingerprint": None, "preview": None, "result": None,
                 "attempted": False, "unknown": False, "checked": False, "phase": "idle", "error": "",
                 "last_preview_id": "", "lookup_result": None, "lookup_error": ""}
        session["timetable_import"] = state
    return state


def change_input(state, fingerprint):
    if state["fingerprint"] != fingerprint:
        # 确认请求已发出且结果未知时，仍保留原编号供查询，但新输入不可确认旧草稿。
        if state["unknown"]:
            state["fingerprint"] = fingerprint
            state["checked"] = False
            return
        scope = state["scope"]
        history = {k:state.get(k) for k in ("last_preview_id", "lookup_result", "lookup_error")}
        if state.get("preview") and not history.get("last_preview_id"):
            history["last_preview_id"] = state["preview"]["preview_id"]
        state.clear()
        state.update(scope=scope, fingerprint=fingerprint, preview=None, result=None,
                     attempted=False, unknown=False, checked=False, phase="idle", error="", **history)


def lookup_import(state, client, preview_id):
    """按原编号只读恢复结果；从不新建草稿或重新确认。"""
    state["lookup_result"] = None
    state["lookup_error"] = ""
    if not isinstance(preview_id, str) or not re.fullmatch(r"tt_[A-Za-z0-9_-]{1,100}", preview_id):
        state["lookup_error"] = "请输入有效的导入编号（以 tt_ 开头）。"
        return
    try:
        p = client.get_timetable(preview_id)
        validate_preview(p, preview_id)
        if p["status"] == "applied":
            validate_result(p, preview_id, query=True)
        state["lookup_result"] = p
        state["last_preview_id"] = preview_id
        # 只更新相同的当前草稿；查询别的记录不能解锁待核实的确认。
        current = state.get("preview")
        if current and current["preview_id"] == preview_id:
            state["preview"], state["checked"] = p, True
            if p["status"] == "applied":
                state["result"] = validate_result(p, preview_id, query=True)
                state["unknown"], state["error"] = False, ""
            elif p["status"] == "expired":
                state["unknown"] = False
    except ClientError as exc:
        state["lookup_error"] = str(exc)


def can_confirm(state):
    p = state["preview"]
    return bool(p and state["checked"] and p["status"] == "ready" and p["can_confirm"]
                and not p["summary"]["conflict_count"] and not state["attempted"]
                and not state["unknown"] and state["phase"] == "idle")


def queue(state, action):
    if state["phase"] != "idle" or (action == "confirm" and not can_confirm(state)):
        return
    if action == "preview" and (state["unknown"] or state["attempted"]):
        return
    if action == "confirm":
        state["attempted"] = True  # 回调中先锁定，旧页面重复点击也不重复请求。
    state["phase"] = action
    state["request"] = action


def reconcile(state, client):
    state["checked"] = False
    if not state["preview"]:
        return
    try:
        p = client.get_timetable(state["preview"]["preview_id"])
        state["preview"] = p
        if p["status"] == "applied":
            state["result"] = validate_result(p, p["preview_id"], query=True)
            state["unknown"] = False
        elif p["status"] == "expired":
            state["unknown"] = False
        state["checked"] = True
        state["error"] = ""
    except ClientError as exc:
        state["error"] = str(exc)


def execute(state, client, filename=None, data=None, monday=None):
    action = state.pop("request", None)
    if not action:
        return False
    state["error"] = ""
    try:
        if action == "preview":
            state["preview"] = client.preview_timetable(filename, data, monday)
            state["last_preview_id"] = state["preview"]["preview_id"]
            state["lookup_result"], state["lookup_error"] = None, ""
            state["checked"] = True
        elif action == "confirm":
            pid = state["preview"]["preview_id"]
            state["unknown"] = True
            try:
                state["result"] = client.confirm_timetable(pid)
                state["unknown"] = False
                state["preview"]["status"] = "applied"
                state["preview"]["can_confirm"] = False
            except ClientError:
                # 无论超时、断线、响应不合法或业务拒绝，都先核实原编号。
                reconcile(state, client)
                if not state["result"]:
                    raise ClientError("本次确认尚未得到成功结果。请查询原草稿状态，不要重新上传重复提交。") from None
        elif action == "check":
            reconcile(state, client)
    except ClientError as exc:
        state["error"] = str(exc)
    finally:
        state["phase"] = "idle"
    return True
