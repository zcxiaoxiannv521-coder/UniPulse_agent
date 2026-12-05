"""可选的演示库启动初始化（仅免费演示环境使用）。

默认关闭；只有显式设置 UNIPULSE_DEMO_BOOTSTRAP_ENABLED=1 才执行。
状态表 demo_bootstrap_state 记录 in_progress/complete，用于中途失败后安全恢复。
"""
from __future__ import annotations

import hashlib
import io
import os
from contextlib import contextmanager, redirect_stdout
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from database.connection import get_connection, init_db, resolve_db_path
from services import clock
from demo import seed as demo_seed
from scripts import bind_wecom

ENV_ENABLED = "UNIPULSE_DEMO_BOOTSTRAP_ENABLED"
ENV_WECOM_USERID = "UNIPULSE_DEMO_WECOM_USERID"
DEMO_USER_ID = demo_seed.DEMO_USER_ID
STATE_ID = "demo"

# schema.sql 中所有业务表；不包含 sqlite 系统表和 demo_bootstrap_state。
BUSINESS_TABLES = (
    "users", "user_preferences", "courses", "class_sessions", "exams",
    "goals", "tasks", "task_logs", "plans", "plan_items", "previews",
    "notifications", "reminders", "timetable_imports",
    "dashboard_login_codes", "dashboard_sessions",
)


class DemoBootstrapError(RuntimeError):
    """初始化失败；调用方应阻止服务带着错误状态启动。"""


def _enabled() -> bool:
    return (os.environ.get(ENV_ENABLED) or "").strip() == "1"


def _wecom_userid() -> str:
    return (os.environ.get(ENV_WECOM_USERID) or "").strip()


def _hash_wecom(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _resolved(db_path: str | Path | None) -> Path:
    return (Path(db_path) if db_path is not None else resolve_db_path()).expanduser().resolve()


@contextmanager
def startup_lock(db_path: str | Path | None = None):
    """在 init_db、认证检查和 demo bootstrap 全程持有数据库文件锁。"""
    target = _resolved(db_path)
    lock_path = target.with_name(target.name + ".bootstrap.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock = open(lock_path, "a+b")
    locked = False
    try:
        try:
            if os.name == "nt":
                if lock.seek(0, os.SEEK_END) == 0:
                    lock.write(b"\0")
                    lock.flush()
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as exc:
            raise DemoBootstrapError("另一个演示初始化进程正在运行，服务不会启动。") from exc
        yield target
    finally:
        try:
            if locked:
                if os.name == "nt":
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        finally:
            lock.close()


def _known_tables(conn) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    names = {row["name"] for row in rows}
    unknown = names - set(BUSINESS_TABLES) - {"demo_bootstrap_state"}
    if unknown:
        raise DemoBootstrapError("数据库包含未知表，无法安全判断是否为空库。")
    missing = set(BUSINESS_TABLES) - names
    if missing:
        raise DemoBootstrapError("数据库缺少业务表，无法安全初始化。")
    return names


def _counts(conn) -> dict[str, int]:
    return {
        table: int(conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])
        for table in BUSINESS_TABLES
    }


def _is_empty(conn) -> bool:
    return all(value == 0 for value in _counts(conn).values())


def _state(conn):
    return conn.execute(
        "SELECT status, wecom_hash FROM demo_bootstrap_state WHERE id = ?", (STATE_ID,)
    ).fetchone()


def _set_state(conn, status: str, wecom_hash: str, *, completed: bool = False) -> None:
    now = clock.get_now().isoformat()
    with conn:
        conn.execute(
            "INSERT INTO demo_bootstrap_state "
            "(id, status, wecom_hash, started_at, completed_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET status=excluded.status, "
            "wecom_hash=excluded.wecom_hash, completed_at=excluded.completed_at",
            (STATE_ID, status, wecom_hash, now, now if completed else None),
        )


def _validate_recovery(conn, wecom_hash: str) -> None:
    """只允许恢复仅含演示用户、且绑定未被换成别人的中间状态。"""
    rows = conn.execute("SELECT id, wecom_userid FROM users").fetchall()
    ids = {row["id"] for row in rows}
    if ids - {DEMO_USER_ID}:
        raise DemoBootstrapError("数据库中已有非演示用户，拒绝自动恢复初始化。")
    if rows:
        row = rows[0]
        bound = row["wecom_userid"]
        if bound and _hash_wecom(bound) != wecom_hash:
            raise DemoBootstrapError("演示用户已绑定其他企微身份，拒绝覆盖。")
    if not ids:
        counts = _counts(conn)
        if any(value for table, value in counts.items() if table != "users"):
            raise DemoBootstrapError("数据库含演示用户之外的数据，拒绝自动恢复初始化。")


def bootstrap_demo_data(db_path: str | Path | None = None, *, lock_held: bool = False) -> dict:
    """按需初始化演示数据；默认不执行。

    lock_held=True 仅供 FastAPI lifespan 在其 startup_lock 内调用。
    """
    if not _enabled():
        return {"enabled": False, "status": "disabled"}
    if lock_held:
        return _bootstrap_locked(db_path)
    with startup_lock(db_path) as target:
        return _bootstrap_locked(target)


def _bootstrap_locked(db_path: str | Path | None = None) -> dict:
    wecom = _wecom_userid()
    if not wecom:
        raise DemoBootstrapError(
            f"已启用演示初始化，但 {ENV_WECOM_USERID} 为空；服务不会启动。"
        )
    wecom_hash = _hash_wecom(wecom)

    target = _resolved(db_path)
    init_db(target)
    conn = get_connection(target)
    try:
        _known_tables(conn)
        state = _state(conn)
        if state is not None and state["status"] not in {"in_progress", "complete"}:
            raise DemoBootstrapError("演示初始化状态损坏，拒绝继续。")
        if state is not None and state["status"] == "complete":
            if state["wecom_hash"] != wecom_hash:
                raise DemoBootstrapError("演示初始化已完成，但配置的企微身份与记录不一致。")
            rows = conn.execute("SELECT id, wecom_userid FROM users").fetchall()
            if len(rows) != 1 or rows[0]["id"] != DEMO_USER_ID:
                raise DemoBootstrapError("演示初始化标记完成，但演示用户数据不完整。")
            bound = rows[0]["wecom_userid"]
            if not bound or _hash_wecom(bound) != wecom_hash:
                raise DemoBootstrapError("演示初始化标记完成，但企微绑定不完整。")
            return {"enabled": True, "status": "skipped", "reason": "already_initialized"}

        if state is None:
            if not _is_empty(conn):
                return {"enabled": True, "status": "skipped", "reason": "database_not_empty"}
            _set_state(conn, "in_progress", wecom_hash)
        else:
            if state["wecom_hash"] != wecom_hash:
                raise DemoBootstrapError("检测到未完成的初始化，但企微身份配置已变化，拒绝覆盖。")
            _validate_recovery(conn, wecom_hash)

        try:
            counts = demo_seed.seed(conn, reset=False)
        except Exception as exc:
            raise DemoBootstrapError(f"演示数据写入失败：{type(exc).__name__}") from exc
        try:
            with redirect_stdout(io.StringIO()):
                code = bind_wecom._bind(target, wecom, DEMO_USER_ID)
        except Exception as exc:
            raise DemoBootstrapError(f"企微身份绑定失败：{type(exc).__name__}") from exc
        if code != 0:
            raise DemoBootstrapError("企微身份绑定未成功，服务不会启动。")
        _set_state(conn, "complete", wecom_hash, completed=True)
        return {"enabled": True, "status": "initialized", "counts": counts}
    finally:
        conn.close()
