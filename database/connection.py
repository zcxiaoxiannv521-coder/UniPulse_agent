"""数据库连接工具。

所有模块（services / api / tests）都通过这里拿数据库连接，
不要在别处直接写 sqlite3.connect(...)，方便以后统一换数据库。

用法：
    from database.connection import get_connection, init_db

    conn = get_connection()      # 拿一个连接
    rows = conn.execute("SELECT * FROM tasks").fetchall()
    conn.close()
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

# 项目根目录 = 本文件所在目录(database) 的上一级
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"

ENV_DB_PATH = "UNIPULSE_DB_PATH"
ENV_DATA_DIR = "UNIPULSE_DATA_DIR"


def resolve_db_path() -> Path:
    """解析数据库文件路径（部署时可用环境变量指向持久化磁盘）。

    优先级：
      1. UNIPULSE_DB_PATH（完整文件路径）
      2. UNIPULSE_DATA_DIR/unipulse.db
      3. 项目内 data/unipulse.db（本地默认）
    """
    explicit = (os.environ.get(ENV_DB_PATH) or "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    data_dir = (os.environ.get(ENV_DATA_DIR) or "").strip()
    if data_dir:
        return (Path(data_dir).expanduser().resolve() / "unipulse.db")
    return (DATA_DIR / "unipulse.db").resolve()


DB_PATH = resolve_db_path()


def get_connection(db_path: str | Path | None = None) -> sqlite3.Connection:
    """返回 SQLite 连接；不传路径时使用 resolve_db_path()。"""
    """返回一个 SQLite 连接。

    - row_factory = sqlite3.Row：查询结果可以像字典一样用 row["name"] 取值
    - 打开外键约束，保证 plan_items 不会挂在不存在的 plan 上
    """
    db_path = Path(db_path) if db_path is not None else resolve_db_path()
    db_path = db_path.expanduser().resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


_NOTIFICATIONS_TABLE_SQL = """
CREATE TABLE notifications (
    id            TEXT PRIMARY KEY,
    user_id       TEXT NOT NULL,
    wecom_msg_id  TEXT,
    raw_text      TEXT NOT NULL,
    received_at   TEXT NOT NULL,
    published_at  TEXT,
    parse_json    TEXT,
    status        TEXT NOT NULL DEFAULT 'parsed'
                  CHECK (status IN ('parsed', 'needs_clarification', 'applied', 'duplicate', 'ignored')),
    created_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
)
"""

_NOTIFICATION_COLUMNS = (
    "id, user_id, wecom_msg_id, raw_text, received_at, published_at, "
    "parse_json, status, created_at"
)


def _has_global_msg_unique(conn: sqlite3.Connection) -> bool:
    """旧表把 wecom_msg_id 声明成列级 UNIQUE（全局唯一）。"""
    for index in conn.execute("PRAGMA index_list('notifications')"):
        if not index["unique"]:
            continue
        columns = [
            row["name"]
            for row in conn.execute(f"PRAGMA index_info('{index['name']}')")
        ]
        if columns == ["wecom_msg_id"]:
            return True
    return False


def _migrate_notifications_msg_unique(conn: sqlite3.Connection) -> bool:
    """把 wecom_msg_id 从全局唯一迁移成 (user_id, wecom_msg_id) 联合唯一。

    旧库的 wecom_msg_id 目前全是 NULL，重建时原样保留；NULL 不参与唯一冲突。
    """
    if not _has_global_msg_unique(conn):
        return False

    with conn:
        conn.execute("ALTER TABLE notifications RENAME TO notifications_legacy")
        conn.execute("DROP INDEX IF EXISTS idx_notes_user")
        conn.execute("DROP INDEX IF EXISTS idx_notes_msg")
        conn.execute(_NOTIFICATIONS_TABLE_SQL)
        conn.execute(
            f"INSERT INTO notifications ({_NOTIFICATION_COLUMNS}) "
            f"SELECT {_NOTIFICATION_COLUMNS} FROM notifications_legacy"
        )
        conn.execute("DROP TABLE notifications_legacy")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_notes_user ON notifications(user_id, status)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_notes_msg "
            "ON notifications(user_id, wecom_msg_id)"
        )
    return True


def _migrate_plans_goal_version(conn: sqlite3.Connection) -> bool:
    """给旧库 plans 表补 goal_version 列，并按当前目标版本回填。"""
    columns = [row["name"] for row in conn.execute("PRAGMA table_info('plans')")]
    if "goal_version" in columns:
        return False

    with conn:
        conn.execute("ALTER TABLE plans ADD COLUMN goal_version INTEGER")
        conn.execute(
            """
            UPDATE plans
            SET goal_version = (SELECT version FROM goals WHERE goals.id = plans.goal_id)
            WHERE goal_id IS NOT NULL
            """
        )
        conn.execute(
            "UPDATE plans SET goal_version = 0 WHERE goal_version IS NULL AND goal_id IS NULL"
        )
    return True


def _migrate_tasks_start_at(conn: sqlite3.Connection) -> bool:
    """给旧库 tasks 补 start_at；不重建表、不清数据。"""
    columns = [row["name"] for row in conn.execute("PRAGMA table_info('tasks')")]
    if "start_at" in columns:
        return False
    with conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN start_at TEXT")
    return True


def _migrate_reminders_delivery(conn: sqlite3.Connection) -> bool:
    """给旧库 reminders 补主动发送字段；不重建表、不清数据。"""
    columns = [row["name"] for row in conn.execute("PRAGMA table_info('reminders')")]
    additions = {
        "reminder_type": "TEXT NOT NULL DEFAULT 'plan_item'",
        "title": "TEXT",
        "content": "TEXT",
        "source_key": "TEXT",
        "related_object_id": "TEXT",
        "claim_token": "TEXT",
        "claimed_at": "TEXT",
        "lease_expires_at": "TEXT",
        "sent_at": "TEXT",
        "next_retry_at": "TEXT",
    }
    changed = False
    with conn:
        for name, ddl in additions.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE reminders ADD COLUMN {name} {ddl}")
                changed = True
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_reminders_retry "
            "ON reminders(status, next_retry_at)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_reminders_source "
            "ON reminders(source_key)"
        )
    return changed


def _migrate_tasks_deleted_at(conn: sqlite3.Connection) -> bool:
    """给旧库 tasks 表补 deleted_at 列（软删除）。"""
    columns = [row["name"] for row in conn.execute("PRAGMA table_info('tasks')")]
    if "deleted_at" in columns:
        return False
    with conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN deleted_at TEXT")
    return True


def init_db(db_path: str | Path | None = None) -> Path:
    """执行 schema.sql，建好所有表（已存在则跳过），并迁移旧结构。"""
    target = Path(db_path) if db_path is not None else resolve_db_path()
    conn = get_connection(target)
    try:
        with conn:
            conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        _migrate_notifications_msg_unique(conn)
        _migrate_plans_goal_version(conn)
        _migrate_tasks_deleted_at(conn)
        _migrate_tasks_start_at(conn)
        _migrate_reminders_delivery(conn)
    finally:
        conn.close()
    return target.expanduser().resolve()


if __name__ == "__main__":
    # 直接运行本文件即可建库：python -m database.connection
    path = init_db()
    print(f"✅ 数据库已初始化：{path}")
