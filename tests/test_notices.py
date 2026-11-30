"""services/notices.py 的测试：保存、校验、用户隔离、只读副作用。"""

from __future__ import annotations

import pytest

from database.connection import get_connection, init_db
from demo import seed as seed_module
from services import clock, notices


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv(clock.ENV_TIME_MODE, "demo")
    monkeypatch.setenv(clock.ENV_DEMO_NOW, "2026-11-30T09:00:00+08:00")

    path = tmp_path / "notices.db"
    init_db(path)
    connection = get_connection(path)
    seed_module.seed(connection)
    yield connection
    connection.close()


def test_save_notice(conn):
    saved = notices.save_notice(
        seed_module.DEMO_USER_ID, "  教务通知：考试调整至 12 月 2 日  ", conn=conn
    )

    assert saved["id"].startswith("nt_")
    assert saved["text"] == "教务通知：考试调整至 12 月 2 日"   # 去掉首尾空白
    assert saved["status"] == "待解析"
    assert saved["channel"] == notices.CHANNEL_UNKNOWN
    assert saved["received_at"].endswith("+08:00")
    assert saved["message"]

    row = conn.execute(
        "SELECT * FROM notifications WHERE id = ?", (saved["id"],)
    ).fetchone()
    assert row["user_id"] == seed_module.DEMO_USER_ID
    assert row["raw_text"] == saved["text"]
    assert row["status"] == "parsed"


def test_empty_notice_rejected(conn):
    with pytest.raises(notices.NoticeError) as excinfo:
        notices.save_notice(seed_module.DEMO_USER_ID, "   \n  ", conn=conn)
    assert excinfo.value.code == "EMPTY_NOTICE"


def test_too_long_notice_rejected(conn):
    with pytest.raises(notices.NoticeError) as excinfo:
        notices.save_notice(
            seed_module.DEMO_USER_ID, "通" * (notices.MAX_NOTICE_LENGTH + 1), conn=conn
        )
    assert excinfo.value.code == "NOTICE_TOO_LONG"


def test_notice_is_user_scoped(conn):
    saved = notices.save_notice(seed_module.DEMO_USER_ID, "A 的通知", conn=conn)
    with conn:
        conn.execute("INSERT INTO users (id, name) VALUES ('us_other', '别人')")

    assert notices.get_notice("us_other", saved["id"], conn=conn) is None
    assert notices.get_notice(seed_module.DEMO_USER_ID, saved["id"], conn=conn)


def test_assert_notices_owned(conn):
    saved = notices.save_notice(seed_module.DEMO_USER_ID, "A 的通知", conn=conn)
    with conn:
        conn.execute("INSERT INTO users (id, name) VALUES ('us_other', '别人')")

    assert notices.assert_notices_owned(
        seed_module.DEMO_USER_ID, [saved["id"]], conn=conn
    ) == [saved["id"]]

    with pytest.raises(notices.NoticeError) as excinfo:
        notices.assert_notices_owned("us_other", [saved["id"]], conn=conn)
    assert excinfo.value.code == "NOTICE_NOT_FOUND"


def test_save_does_not_touch_exam_or_plan(conn):
    def snapshot():
        return (
            [tuple(r) for r in conn.execute("SELECT * FROM exams")],
            [tuple(r) for r in conn.execute("SELECT * FROM plans")],
            [tuple(r) for r in conn.execute("SELECT * FROM plan_items")],
        )

    before = snapshot()
    notices.save_notice(seed_module.DEMO_USER_ID, "任意通知原文", conn=conn)
    after = snapshot()

    assert before == after


# ---------------------------------------------------------------- 去重（B2）
def test_save_with_msg_id_first_time(conn):
    saved = notices.save_notice(
        seed_module.DEMO_USER_ID, "考试提前", wecom_msg_id="msg-001", conn=conn
    )
    assert saved["duplicate"] is False
    assert saved["status"] == "待解析"


def test_duplicate_msg_id_returns_original(conn):
    first = notices.save_notice(
        seed_module.DEMO_USER_ID, "考试提前到 12-02", wecom_msg_id="msg-002", conn=conn
    )
    again = notices.save_notice(
        seed_module.DEMO_USER_ID, "完全不同的内容", wecom_msg_id="msg-002", conn=conn
    )

    assert again["duplicate"] is True
    assert again["id"] == first["id"]
    assert again["text"] == "考试提前到 12-02"       # 原文不被覆盖
    assert again["received_at"] == first["received_at"]
    assert again["status"] == first["status"]

    count = conn.execute(
        "SELECT COUNT(*) AS n FROM notifications WHERE wecom_msg_id = 'msg-002'"
    ).fetchone()["n"]
    assert count == 1


def test_different_msg_ids_both_saved(conn):
    notices.save_notice(seed_module.DEMO_USER_ID, "A", wecom_msg_id="msg-a", conn=conn)
    notices.save_notice(seed_module.DEMO_USER_ID, "B", wecom_msg_id="msg-b", conn=conn)

    rows = conn.execute(
        "SELECT raw_text FROM notifications WHERE wecom_msg_id IN ('msg-a','msg-b')"
    ).fetchall()
    assert {row["raw_text"] for row in rows} == {"A", "B"}


def test_legacy_call_without_msg_id(conn):
    first = notices.save_notice(seed_module.DEMO_USER_ID, "没有消息 ID", conn=conn)
    second = notices.save_notice(seed_module.DEMO_USER_ID, "没有消息 ID", conn=conn)

    assert first["duplicate"] is False
    assert second["duplicate"] is False
    assert first["id"] != second["id"]


def test_same_msg_id_across_users_isolated(conn):
    with conn:
        conn.execute("INSERT INTO users (id, name) VALUES ('us_other', '别人')")

    a = notices.save_notice(
        seed_module.DEMO_USER_ID, "用户 A 的通知", wecom_msg_id="same-id", conn=conn
    )
    b = notices.save_notice("us_other", "用户 B 的通知", wecom_msg_id="same-id", conn=conn)

    assert a["id"] != b["id"]
    assert a["duplicate"] is False and b["duplicate"] is False
    assert b["text"] == "用户 B 的通知"              # 不泄露其他用户原文


def test_concurrent_same_msg_id_creates_one(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setenv(clock.ENV_TIME_MODE, "demo")
    monkeypatch.setenv(clock.ENV_DEMO_NOW, "2026-11-30T09:00:00+08:00")
    path = tmp_path / "concurrent.db"
    init_db(path)
    setup = get_connection(path)
    seed_module.seed(setup)
    setup.close()

    def save(index):
        connection = get_connection(path)
        try:
            return notices.save_notice(
                seed_module.DEMO_USER_ID, f"并发 {index}", wecom_msg_id="race-1", conn=connection
            )
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(save, range(6)))

    check = get_connection(path)
    try:
        count = check.execute(
            "SELECT COUNT(*) AS n FROM notifications WHERE wecom_msg_id = 'race-1'"
        ).fetchone()["n"]
    finally:
        check.close()

    assert count == 1
    assert len({r["id"] for r in results}) == 1
    assert sum(1 for r in results if r["duplicate"]) == 5


def test_old_schema_is_migrated(tmp_path):
    """旧库 wecom_msg_id 是全局 UNIQUE，init_db 后应迁移成按用户唯一。"""
    path = tmp_path / "legacy.db"
    connection = get_connection(path)
    with connection:
        connection.executescript(
            """
            CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT NOT NULL);
            CREATE TABLE notifications (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                wecom_msg_id TEXT UNIQUE,
                raw_text TEXT NOT NULL,
                received_at TEXT NOT NULL,
                published_at TEXT,
                parse_json TEXT,
                status TEXT NOT NULL DEFAULT 'parsed'
                       CHECK (status IN ('parsed','needs_clarification','applied','duplicate','ignored')),
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            INSERT INTO users (id, name) VALUES ('us_x', '旧用户');
            INSERT INTO notifications (id, user_id, wecom_msg_id, raw_text, received_at)
            VALUES ('nt_old', 'us_x', NULL, '旧通知', '2026-11-01T09:00:00+08:00');
            """
        )
    connection.close()

    init_db(path)

    connection = get_connection(path)
    try:
        columns = [
            row["name"]
            for row in connection.execute("PRAGMA index_info('idx_notes_msg')")
        ]
        assert columns == ["user_id", "wecom_msg_id"]
        old = connection.execute(
            "SELECT raw_text FROM notifications WHERE id = 'nt_old'"
        ).fetchone()
        assert old["raw_text"] == "旧通知"
    finally:
        connection.close()
