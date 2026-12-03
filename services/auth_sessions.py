"""一次性看板登录码与 Dashboard Session（只存哈希）。"""
from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
from datetime import datetime, timedelta

from services import clock
from services.queries import _connection

CODE_PREFIX = "lc_"
SESSION_PREFIX = "st_"
DEFAULT_CODE_TTL_SECONDS = 90
DEFAULT_SESSION_TTL_MINUTES = 8 * 60


class AuthSessionError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return clock.get_now()


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _code_ttl() -> int:
    raw = (os.environ.get("UNIPULSE_LOGIN_CODE_TTL_SECONDS") or "").strip()
    if not raw:
        return DEFAULT_CODE_TTL_SECONDS
    try:
        value = int(raw)
    except ValueError as exc:
        raise AuthSessionError("CONFIG", "UNIPULSE_LOGIN_CODE_TTL_SECONDS 必须是整数") from exc
    if value <= 0:
        raise AuthSessionError("CONFIG", "UNIPULSE_LOGIN_CODE_TTL_SECONDS 必须大于 0")
    return value


def _session_ttl_minutes() -> int:
    raw = (os.environ.get("UNIPULSE_SESSION_TTL_MINUTES") or "").strip()
    if not raw:
        return DEFAULT_SESSION_TTL_MINUTES
    try:
        value = int(raw)
    except ValueError as exc:
        raise AuthSessionError("CONFIG", "UNIPULSE_SESSION_TTL_MINUTES 必须是整数") from exc
    if value <= 0:
        raise AuthSessionError("CONFIG", "UNIPULSE_SESSION_TTL_MINUTES 必须大于 0")
    return value


def create_login_code(user_id: str, *, conn: sqlite3.Connection | None = None) -> dict:
    if not isinstance(user_id, str) or not user_id:
        raise AuthSessionError("INVALID_USER", "用户标识无效")
    now = _now()
    code = CODE_PREFIX + secrets.token_urlsafe(32)
    expires = now + timedelta(seconds=_code_ttl())
    with _connection(conn) as db:
        user = db.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
        if user is None:
            raise AuthSessionError("USER_NOT_FOUND", "用户不存在")
        with db:
            db.execute(
                "INSERT INTO dashboard_login_codes (code_hash, user_id, created_at, expires_at) "
                "VALUES (?, ?, ?, ?)",
                (_hash(code), user_id, now.isoformat(), expires.isoformat()),
            )
    return {
        "code": code,
        "expires_in": _code_ttl(),
        "expires_at": expires.isoformat(),
    }


def exchange_login_code(code: str, *, conn: sqlite3.Connection | None = None) -> dict:
    if not isinstance(code, str) or not code.startswith(CODE_PREFIX) or len(code) > 200:
        raise AuthSessionError("INVALID_LOGIN_CODE", "登录链接无效或已过期，请回企微重新获取。")
    now = _now()
    ttl = _session_ttl_minutes()
    expires = now + timedelta(minutes=ttl)
    session_token = SESSION_PREFIX + secrets.token_urlsafe(32)
    code_hash = _hash(code)
    with _connection(conn) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT user_id, used_at, expires_at FROM dashboard_login_codes WHERE code_hash = ?",
                (code_hash,),
            ).fetchone()
            if (row is None or row["used_at"] is not None
                    or _parse(row["expires_at"]) <= now):
                raise AuthSessionError(
                    "INVALID_LOGIN_CODE", "登录链接无效或已过期，请回企微重新获取。"
                )
            cursor = db.execute(
                "UPDATE dashboard_login_codes SET used_at = ? "
                "WHERE code_hash = ? AND used_at IS NULL AND expires_at > ?",
                (now.isoformat(), code_hash, now.isoformat()),
            )
            if cursor.rowcount != 1:
                raise AuthSessionError(
                    "INVALID_LOGIN_CODE", "登录链接无效或已过期，请回企微重新获取。"
                )
            db.execute(
                "INSERT INTO dashboard_sessions (session_hash, user_id, created_at, expires_at) "
                "VALUES (?, ?, ?, ?)",
                (_hash(session_token), row["user_id"], now.isoformat(), expires.isoformat()),
            )
    return {
        "session_token": session_token,
        "expires_in": ttl * 60,
        "token_type": "Bearer",
    }


def validate_dashboard_session(token: str, *, conn: sqlite3.Connection | None = None) -> dict | None:
    if not isinstance(token, str) or not token.startswith(SESSION_PREFIX) or len(token) > 200:
        return None
    now = _now()
    with _connection(conn) as db:
        row = db.execute(
            "SELECT user_id, expires_at, revoked_at FROM dashboard_sessions WHERE session_hash = ?",
            (_hash(token),),
        ).fetchone()
    if row is None or row["revoked_at"] is not None or _parse(row["expires_at"]) <= now:
        return None
    return {"user_id": row["user_id"], "expires_at": row["expires_at"]}


def revoke_dashboard_session(token: str, *, conn: sqlite3.Connection | None = None) -> bool:
    if not isinstance(token, str) or not token.startswith(SESSION_PREFIX) or len(token) > 200:
        return False
    now = _now()
    with _connection(conn) as db:
        with db:
            cursor = db.execute(
                "UPDATE dashboard_sessions SET revoked_at = ? "
                "WHERE session_hash = ? AND revoked_at IS NULL",
                (now.isoformat(), _hash(token)),
            )
    return cursor.rowcount == 1
