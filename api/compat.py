"""给成员 C 网页用的 /v1 兼容接口。

为什么单独一层：
    C 的页面已经按 `GET /v1/workspace` + `{ok: true, data: ...}` 信封写好，
    而 B 已有的 `/api/v1/*` 是裸对象。为了不破坏已有 API，也不让 C 重写页面，
    这里加一层**薄适配**：只做参数转换和字段映射，业务全部调用 services。

约定：
    成功  {"ok": true,  "data": {...}}
    失败  {"ok": false, "error": {"code": "...", "message": "..."}}
    认证沿用 Bearer token / ?token=，user_id 只从认证依赖取。

映射关系：
    C 的 event  = B 的 exam（语义一致：都是一场考试事件）
    C 的 action = B 的 preview（同一张 previews 表）
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, File, Form, Header, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictInt, StrictStr

from api import auth
from services import (
    auth_sessions, classes, goals, notices, preview, queries, reminders,
    scheduler, tasks, timetable, workspace,
)
from services.notices import NoticeError
from services.classes import ClassError
from services.goals import GoalError
from services.tasks import TaskError
from services.timetable import TimetableError
from services.preview import PreviewError
from services.reminders import ReminderError

router = APIRouter(prefix="/v1", tags=["C 兼容接口"])


def _ok(data: dict) -> dict:
    return {"ok": True, "data": data}


def _fail(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"ok": False, "error": {"code": code, "message": message}},
    )


_STATUS_BY_CODE = {
    "PREVIEW_NOT_FOUND": 404,
    "USER_NOT_FOUND": 404,
    "EXAM_NOT_FOUND": 404,
    "GOAL_NOT_FOUND": 404,
    "VERSION_CONFLICT": 409,
    "EXAM_VERSION_CONFLICT": 409,
    "GOAL_VERSION_CONFLICT": 409,
    "PREVIEW_EXPIRED": 409,
    "PREVIEW_NOT_PENDING": 409,
    "EXAM_TIME_UNCHANGED": 409,
    "EXAM_IN_PAST": 409,
    "NOTICE_NOT_FOUND": 404,
    "EMPTY_NOTICE": 422,
    "NOTICE_TOO_LONG": 422,
    "TASK_NOT_FOUND": 404,
    "TASK_ALREADY_DONE": 409,
    "TASK_IN_PLAN": 409,
    "TIMETABLE_NOT_FOUND": 404,
    "TIMETABLE_EXPIRED": 409,
    "TIMETABLE_HAS_CONFLICTS": 409,
    "TIMETABLE_CONFLICT_CHANGED": 409,
    "TIMETABLE_TOO_LARGE": 413,
    "PARSER_NOT_AVAILABLE": 503,
    "USER_NOT_BOUND": 404,
    "INVALID_AGENT_SECRET": 401,
    "AGENT_SECRET_NOT_CONFIGURED": 503,
    "TOKEN_SECRET_NOT_CONFIGURED": 503,
    "INVALID_STATUS": 422,
    "INVALID_REMAINING": 422,
    "INVALID_ACTUAL": 422,
    "INVALID_FEEDBACK": 422,
    "INVALID_ARGUMENT": 422,
    "INVALID_TITLE": 422,
    "INVALID_START_AT": 422,
    "INVALID_DUE_AT": 422,
    "INVALID_SCHEDULE": 422,
    "NO_SCHEDULE_FIELDS": 422,
    "INVALID_TEXT": 422,
    "INVALID_EVENT": 422,
    "INVALID_DAILY_LIMIT": 422,
    "INVALID_COURSE": 422,
    "INVALID_LOCATION": 422,
    "INVALID_TIME": 422,
    "CROSS_DAY_NOT_SUPPORTED": 422,
    "CLASS_TIME_CONFLICT": 409,
    "CLASS_NOT_FOUND": 404,
    "CLASS_VERSION_CONFLICT": 409,
    "REMINDER_NOT_FOUND": 404,
    "INVALID_CLAIM": 409,
    "CLAIM_EXPIRED": 409,
    "REMINDER_ALREADY_SENT": 409,
    "INVALID_REMINDER_STATE": 409,
    "INVALID_REMINDER_STATUS": 422,
    "INVALID_SENT_AT": 422,
}


def _error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, PreviewError):
        return _fail(_STATUS_BY_CODE.get(exc.code, 422), exc.code, exc.message)
    if isinstance(exc, NoticeError):
        return _fail(_STATUS_BY_CODE.get(exc.code, 422), exc.code, exc.message)
    if isinstance(exc, TaskError):
        return _fail(_STATUS_BY_CODE.get(exc.code, 422), exc.code, exc.message)
    if isinstance(exc, TimetableError):
        return _fail(_STATUS_BY_CODE.get(exc.code, 422), exc.code, exc.message)
    if isinstance(exc, GoalError):
        return _fail(_STATUS_BY_CODE.get(exc.code, 422), exc.code, exc.message)
    if isinstance(exc, ClassError):
        return _fail(_STATUS_BY_CODE.get(exc.code, 422), exc.code, exc.message)
    if isinstance(exc, ReminderError):
        return _fail(_STATUS_BY_CODE.get(exc.code, 422), exc.code, exc.message)
    if isinstance(exc, scheduler.SchedulerError):
        return _fail(_STATUS_BY_CODE.get(exc.code, 422), exc.code, exc.message)
    raise exc


class ReminderClaimRequest(BaseModel):
    """A 后台 Worker 领取到期提醒；limit 可选。"""

    limit: int = Field(default=20, ge=1, le=50, description="本批最多领取条数")


class ReminderResultRequest(BaseModel):
    """A 回报企微发送结果；reminder_id 在 URL 中。"""

    claim_token: str = Field(min_length=8, max_length=200)
    status: Literal["success", "failed"]
    error_message: str | None = Field(default=None, max_length=500)
    sent_at: str | None = Field(default=None, description="ISO 8601；成功时填写")


class PreviewCreateRequest(BaseModel):
    """C 的改期预览请求体。"""

    event_id: str = Field(description="考试事件 ID（等于 B 的 exam_id）")
    new_start: str = Field(description="拟议的新考试开始时间（ISO 8601，带时区）")
    expected_version: int | None = Field(
        default=None, description="调用方看到的正式计划版本"
    )
    source_notice_ids: list[str] = Field(
        default_factory=list, description="关联的通知 ID，取第一个作为来源"
    )


class NoticeCreateRequest(BaseModel):
    """C 的 `save_notice(text, expected_version)` 请求体。"""

    text: str = Field(description="通知原文（1—20000 字）")
    wecom_msg_id: str | None = Field(
        default=None,
        description="企微消息 ID；传入时按 (user_id, wecom_msg_id) 去重",
    )
    expected_version: int | None = Field(
        default=None,
        description="调用方看到的工作台版本；通知是追加写入，这里只记录不校验",
    )


class NoticeMatchRequest(BaseModel):
    """A 把解析结果交给 B 做候选匹配的请求体（只读）。"""

    candidate: dict = Field(
        description="type/title/course/date/start_at/end_at/location/source_excerpt"
    )


class GoalSaveRequest(BaseModel):
    """C 的 save_goal 请求体。"""

    payload: dict = Field(description="title / event_id / daily_max_minutes / scope / availability")
    expected_version: int | None = Field(default=None, description="工作台版本，仅记录")


class ClassDeleteRequest(BaseModel):
    session_ids: list[StrictStr] = Field(min_length=1, max_length=classes.MAX_DELETE_SESSIONS)
    expected_versions: dict[str, StrictInt]


class ClassAddRequest(BaseModel):
    """C 的 add_class 请求体。"""

    payload: dict = Field(description="course / location / start_at / end_at")
    expected_version: int | None = Field(default=None, description="工作台版本，仅记录")


class TaskProgressPayload(BaseModel):
    status: str = Field(description="todo / doing / partial / done")
    remaining_minutes: int = Field(description="用户报告的剩余预估（分钟）")
    actual_minutes: int | None = Field(default=None, description="累计实际用时（分钟）")
    feedback: str | None = Field(default=None, description="进度说明")


class TaskProgressRequest(BaseModel):
    """C 的 record_progress 请求体。"""

    payload: TaskProgressPayload
    expected_version: int | None = Field(default=None, description="工作台版本，仅记录")


class AgentIdentityRequest(BaseModel):
    """Agent 服务换取用户短期 Token 的请求体。"""

    wecom_userid: str = Field(description="企业微信 UserID（只用于查绑定，不是 user_id）")


class TaskCreateRequest(BaseModel):
    """A/B 创建正式任务的请求体。"""

    title: str = Field(description="任务标题（1—120 字）")
    detail: str | None = Field(default=None, description="补充说明（≤2000 字）")
    start_at: str | None = Field(default=None, description="开始时间：YYYY-MM-DD 或带时区的 ISO 8601")
    due_at: str | None = Field(default=None, description="截止时间：YYYY-MM-DD 或带时区的 ISO 8601")
    estimated_minutes: int | None = Field(default=None, description="预计总耗时（1—1440）")
    remaining_minutes: int | None = Field(default=None, description="剩余耗时（0—2880，默认同预计）")
    priority: int | None = Field(default=None, description="优先级 1/2/3，默认 2")
    is_optional: bool | None = Field(default=None, description="是否选做，默认 false")
    splittable: bool | None = Field(default=None, description="是否可拆分，默认 true")
    goal_id: str | None = Field(default=None, description="可选：关联目标（须属于当前用户）")
    source: str | None = Field(default=None, description="manual / wecom，默认 manual")


class TaskScheduleRequest(BaseModel):
    """修改任务的开始时间/截止时间；至少提供一个。"""

    start_at: str | None = Field(default=None, description="开始时间")
    due_at: str | None = Field(default=None, description="截止时间")


class TaskTimeRequest(BaseModel):
    """C 的 record_time 请求体（累计实际用时，覆盖式上报）。"""

    actual_minutes: int = Field(description="累计实际学习分钟数")
    expected_version: int | None = Field(default=None, description="工作台版本，仅记录")


class ConfirmRequest(BaseModel):
    confirm_code: str | None = Field(default=None, description="确认码，如 T03")
    expected_version: int | None = Field(default=None, description="正式计划版本")


@router.get("/workspace", summary="工作台数据（C 的页面主接口）")
def get_workspace(identity: auth.Identity = Depends(auth.require_identity)) -> dict:
    """一次返回 C 页面需要的全部数据。只读。"""
    return _ok(workspace.build_workspace(identity.user_id))


@router.post("/notices", summary="保存通知原文")
def create_notice_route(
    payload: NoticeCreateRequest,
    identity: auth.Identity = Depends(auth.require_identity),
) -> dict:
    """保存一条通知原文（只入库，不解析、不改考试、不生成预览）。

    成功返回 `{id, text, status, channel, received_at, published_at, message}`，
    之后 `GET /v1/workspace` 的 `notices` 里就能看到它。
    """
    try:
        saved = notices.save_notice(
            identity.user_id, payload.text, wecom_msg_id=payload.wecom_msg_id
        )
    except NoticeError as exc:
        return _error_response(exc)
    return _ok(saved)


@router.post("/notices/match", summary="通知候选匹配（只读）")
def match_notice_route(
    payload: NoticeMatchRequest,
    identity: auth.Identity = Depends(auth.require_identity),
) -> dict:
    """把 A 解析出的结构化信息匹配到当前用户的考试/课次/任务。

    只读：不修改考试、课表、任务、计划或通知。
    """
    try:
        result = notices.match_notice(identity.user_id, payload.candidate)
    except NoticeError as exc:
        return _error_response(exc)
    return _ok(result)


@router.post("/goals", summary="保存学习目标")
def save_goal_route(
    payload: GoalSaveRequest,
    identity: auth.Identity = Depends(auth.require_identity),
) -> dict:
    """保存/更新当前用户的学习目标（同一考试已存在则更新并 version+1）。

    只保存目标与约束，不生成或修改学习计划。
    """
    try:
        result = goals.save_goal(identity.user_id, payload.payload)
    except GoalError as exc:
        return _error_response(exc)
    return _ok(result)


class DashboardExchangeRequest(BaseModel):
    code: str = Field(description="一次性看板登录码")


@router.post("/dashboard/links", summary="生成一次性看板登录码")
def dashboard_link_route(
    identity: auth.Identity = Depends(auth.require_identity),
) -> dict:
    """只能由普通用户 Token 调用；Session 不能生成新的登录码。"""
    if identity.scope != "user":
        return _fail(403, "FORBIDDEN", "看板会话不能生成新的登录链接")
    try:
        result = auth_sessions.create_login_code(identity.user_id)
    except auth_sessions.AuthSessionError as exc:
        return _fail(400, exc.code, exc.message)
    return _ok(result)


@router.post("/auth/exchange", summary="兑换一次性看板登录码")
def dashboard_exchange_route(payload: DashboardExchangeRequest) -> dict:
    try:
        result = auth_sessions.exchange_login_code(payload.code)
    except auth_sessions.AuthSessionError:
        return _fail(401, "INVALID_LOGIN_CODE", "登录链接无效或已过期，请回企微重新获取。")
    return _ok(result)


@router.post("/auth/logout", summary="撤销当前看板会话")
def dashboard_logout_route(
    authorization: str | None = Header(default=None),
    identity: auth.Identity = Depends(auth.require_dashboard_session),
) -> dict:
    raw = (authorization or "").partition(" ")[2].strip()
    auth_sessions.revoke_dashboard_session(raw)
    return _ok({"message": "已退出登录，本次会话已撤销。"})


@router.post("/timetables/preview", summary="上传 Word 课表生成导入草稿")
async def timetable_preview_route(
    file: UploadFile = File(description="学校导出的 .doc/.docx 课表"),
    first_week_monday: str = Form(description="第 1 周周一，YYYY-MM-DD"),
    identity: auth.Identity = Depends(auth.require_identity),
) -> dict:
    """解析并生成草稿；不写正式课程。"""
    data = await file.read(timetable.MAX_FILE_BYTES + 1)
    if len(data) > timetable.MAX_FILE_BYTES:
        return _fail(413, "TIMETABLE_TOO_LARGE", "课表文件不能超过 20MB")
    try:
        result = timetable.create_preview(
            identity.user_id,
            file.filename or "timetable",
            data,
            first_week_monday,
        )
    except TimetableError as exc:
        return _error_response(exc)
    return _ok(result)


@router.post("/timetables/{preview_id}/confirm", summary="确认导入课表草稿")
def timetable_confirm_route(
    preview_id: str,
    identity: auth.Identity = Depends(auth.require_identity),
) -> dict:
    try:
        result = timetable.confirm_import(identity.user_id, preview_id)
    except TimetableError as exc:
        return _error_response(exc)
    return _ok(result)


@router.get("/timetables/{preview_id}", summary="课表导入草稿详情")
def timetable_detail_route(
    preview_id: str,
    identity: auth.Identity = Depends(auth.require_identity),
) -> dict:
    try:
        result = timetable.get_import(identity.user_id, preview_id)
    except TimetableError as exc:
        return _error_response(exc)
    return _ok(result)


@router.post("/classes", summary="录入一节具体日期课程")
def add_class_route(
    payload: ClassAddRequest,
    identity: auth.Identity = Depends(auth.require_identity),
) -> dict:
    """录入一次具体日期的上课记录（课程档案按名称复用）。"""
    try:
        result = classes.add_class(identity.user_id, payload.payload)
    except ClassError as exc:
        return _error_response(exc)
    return _ok(result)


@router.post("/agent/identity", summary="Agent 换取用户短期 Token")
def agent_identity_route(
    payload: AgentIdentityRequest,
    x_agent_secret: str | None = Header(default=None, alias="X-Agent-Secret"),
) -> dict:
    """用服务端密钥把企微 UserID 换成该用户的 15 分钟短期 Token。

    - 请求体不接受 user_id；身份只来自 users.wecom_userid 的唯一映射
    - 未配置/过短的 AGENT_SECRET 返回 503，不会使用任何默认密钥
    """
    try:
        auth.verify_agent_secret(x_agent_secret)
    except auth.AgentAuthError as exc:
        status = 503 if exc.code == "AGENT_SECRET_NOT_CONFIGURED" else 401
        return _fail(status, exc.code, exc.message)

    wecom_userid = payload.wecom_userid.strip()
    if not wecom_userid or len(wecom_userid) > 128:
        return _fail(422, "INVALID_ARGUMENT", "wecom_userid 不能为空且不超过 128 字")

    user = queries.get_user_by_wecom(wecom_userid)
    if user is None:
        return _fail(404, "USER_NOT_BOUND", "该企业微信用户尚未绑定系统账号")

    try:
        token, expires_in = auth.issue_agent_token(user["id"])
    except auth.AuthConfigError as exc:
        return _fail(503, "TOKEN_SECRET_NOT_CONFIGURED", str(exc))

    return _ok({"user_id": user["id"], "token": token, "expires_in": expires_in})


def _agent_auth_error(exc: auth.AgentAuthError) -> JSONResponse:
    status = 503 if exc.code == "AGENT_SECRET_NOT_CONFIGURED" else 401
    return _fail(status, exc.code, exc.message)


@router.post("/reminders/claim", summary="A Worker 领取到期提醒", response_model=None)
def claim_reminders_route(
    payload: ReminderClaimRequest | None = None,
    x_agent_secret: str | None = Header(default=None, alias="X-Agent-Secret"),
) -> dict | JSONResponse:
    """A 的后台 Worker 统一轮询；用户范围由 B 根据有效期和业务状态决定。"""
    try:
        auth.verify_agent_secret(x_agent_secret)
    except auth.AgentAuthError as exc:
        return _agent_auth_error(exc)
    try:
        items = reminders.claim_due(limit=payload.limit if payload else None)
    except Exception:
        # 不把数据库/内部堆栈暴露给 Worker；真实错误留给服务日志。
        return _fail(500, "REMINDER_CLAIM_FAILED", "领取提醒失败，请稍后重试。")
    return _ok({"reminders": items, "count": len(items)})


@router.post("/reminders/{reminder_id}/result", summary="A 回报提醒发送结果", response_model=None)
def report_reminder_result_route(
    reminder_id: str,
    payload: ReminderResultRequest,
    x_agent_secret: str | None = Header(default=None, alias="X-Agent-Secret"),
) -> dict | JSONResponse:
    try:
        auth.verify_agent_secret(x_agent_secret)
    except auth.AgentAuthError as exc:
        return _agent_auth_error(exc)
    try:
        result = reminders.report_result(
            reminder_id,
            claim_token=payload.claim_token,
            status=payload.status,
            error_message=payload.error_message,
            sent_at=payload.sent_at,
        )
    except ReminderError as exc:
        return _error_response(exc)
    except Exception:
        return _fail(500, "REMINDER_RESULT_FAILED", "回报提醒结果失败，请稍后重试。")
    return _ok(result)


@router.post("/tasks", summary="创建任务")
def create_task_route(
    payload: TaskCreateRequest,
    identity: auth.Identity = Depends(auth.require_identity),
) -> dict:
    """把用户明确的任务写入团队数据库；身份只来自 Token。"""
    try:
        result = tasks.create_task(
            identity.user_id, payload.model_dump(exclude_none=True)
        )
    except TaskError as exc:
        return _error_response(exc)
    return _ok(result)


@router.post("/tasks/{task_id}/schedule", summary="修改任务开始/截止时间")
def update_task_schedule_route(
    task_id: str,
    payload: TaskScheduleRequest,
    identity: auth.Identity = Depends(auth.require_identity),
) -> dict:
    try:
        result = tasks.update_task_schedule(
            identity.user_id, task_id, payload.model_dump(exclude_none=True)
        )
    except TaskError as exc:
        return _error_response(exc)
    return _ok(result)


@router.delete("/tasks/{task_id}", summary="删除任务（软删除）")
def delete_task_route(
    task_id: str,
    identity: auth.Identity = Depends(auth.require_identity),
) -> dict:
    """软删除当前用户的任务；计划块与用时记录保留，重复删除幂等。"""
    try:
        result = tasks.delete_task(identity.user_id, task_id)
    except TaskError as exc:
        return _error_response(exc)
    return _ok(result)


@router.post("/tasks/{task_id}/progress", summary="记录任务进度")
def record_progress_route(
    task_id: str,
    payload: TaskProgressRequest,
    identity: auth.Identity = Depends(auth.require_identity),
) -> dict:
    """用户明确报告的进度：状态 + 剩余工作量（可选累计用时与说明）。

    - 只有 `status="done"` 才会把任务标记完成
    - 已完成任务不能被静默改回未完成（409）
    - 不修改正式计划与时间块
    """
    try:
        result = tasks.record_progress(
            identity.user_id,
            task_id,
            payload.payload.model_dump(exclude_none=True),
        )
    except TaskError as exc:
        return _error_response(exc)
    return _ok(result)


@router.post("/tasks/{task_id}/time", summary="记录累计实际用时")
def record_time_route(
    task_id: str,
    payload: TaskTimeRequest,
    identity: auth.Identity = Depends(auth.require_identity),
) -> dict:
    """只记录累计学习时长，不改剩余工作量、不改状态、不动计划。"""
    try:
        result = tasks.record_time(
            identity.user_id, task_id, payload.actual_minutes
        )
    except TaskError as exc:
        return _error_response(exc)
    return _ok(result)


@router.post("/previews", summary="按新考试时间生成改期预览")
def create_preview_route(
    payload: PreviewCreateRequest,
    identity: auth.Identity = Depends(auth.require_identity),
) -> dict:
    """验证考试归属，按拟议的新时间算排程，生成待确认预览（不改正式数据）。"""
    try:
        if payload.source_notice_ids:
            notices.assert_notices_owned(identity.user_id, payload.source_notice_ids)
        detail = preview.create_exam_change_preview(
            identity.user_id,
            payload.event_id,
            payload.new_start,
            expected_version=payload.expected_version,
            notice_ids=payload.source_notice_ids,
        )
    except (PreviewError, NoticeError, scheduler.SchedulerError) as exc:
        return _error_response(exc)
    return _ok(workspace.to_client_preview(detail))


@router.get("/previews/{preview_id}", summary="预览详情")
def get_preview_route(
    preview_id: str,
    identity: auth.Identity = Depends(auth.require_identity),
) -> dict:
    try:
        detail = preview.get_preview(identity.user_id, preview_id)
    except PreviewError as exc:
        return _error_response(exc)
    return _ok(workspace.to_client_preview(detail))


@router.post("/actions/{preview_id}/confirm", summary="确认并提交预览")
def confirm_action_route(
    preview_id: str,
    payload: ConfirmRequest | None = None,
    identity: auth.Identity = Depends(auth.require_identity),
) -> dict:
    """确认预览：同一事务内更新考试时间、计划与提醒。

    C 当前的 `confirm_action` 只发空对象；这里在没带 `confirm_code` 时读取
    预览自身的确认码。`/api/v1` 的严格版本仍然强制要求确认码。
    """
    try:
        code = payload.confirm_code if payload else None
        if not code:
            detail = preview.get_preview(identity.user_id, preview_id)
            code = detail.get("confirm_code")
        result = preview.confirm_preview(
            identity.user_id,
            preview_id,
            code,
            expected_version=payload.expected_version if payload else None,
        )
    except (PreviewError, scheduler.SchedulerError) as exc:
        return _error_response(exc)

    message = (
        "此预览已经确认过，没有重复修改。"
        if result.get("duplicate")
        else f"已确认，正式计划更新为第 {result['applied']['plan_version']} 版。"
    )
    return _ok({"message": message, **result})


@router.post("/actions/{preview_id}/cancel", summary="取消预览")
def cancel_action_route(
    preview_id: str,
    identity: auth.Identity = Depends(auth.require_identity),
) -> dict:
    """取消草稿，不改正式计划。"""
    try:
        detail = preview.cancel_preview(identity.user_id, preview_id)
    except PreviewError as exc:
        return _error_response(exc)
    return _ok(
        {
            "message": "已取消；考试、任务和计划都没有修改。",
            "preview": workspace.to_client_preview(detail),
        }
    )



@router.post("/classes/delete", summary="删除本人选定课次，保留历史")
def delete_classes_route(payload: ClassDeleteRequest,
                         identity: auth.Identity = Depends(auth.require_identity)):
    try:
        return _ok(classes.delete_classes(identity.user_id, payload.session_ids, payload.expected_versions))
    except ClassError as exc:
        return _error_response(exc)
