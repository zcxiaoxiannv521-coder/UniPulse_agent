"""B2：目标变化后的计划有效性（goal_version + needs_adjustment）。"""

from __future__ import annotations

import pytest

from database.connection import SCHEMA_PATH, get_connection, init_db
from demo import seed as seed_module
from services import clock, goals, preview, queries, workspace

U = seed_module.DEMO_USER_ID
EXAM_ID = seed_module.EXAM_ID
GOAL_ID = seed_module.GOAL_ID


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv(clock.ENV_TIME_MODE, "demo")
    monkeypatch.setenv(clock.ENV_DEMO_NOW, "2026-11-30T09:00:00+08:00")

    path = tmp_path / "plan_validity.db"
    init_db(path)
    connection = get_connection(path)
    seed_module.seed(connection)
    yield connection
    connection.close()


def _plan(conn):
    return workspace.build_workspace(U, conn=conn)["plans"][0]


def test_seed_plan_is_valid(conn):
    plan = _plan(conn)
    assert plan["needs_adjustment"] is False
    assert plan["goal_version"] == 1
    assert plan["active_goal_version"] == 1
    assert plan["status"] == "confirmed"


def test_goal_change_marks_plan_needs_adjustment(conn):
    goals.save_goal(
        U,
        {"title": "准备机器学习期末考试", "scope": "第三、四章",
         "event_id": EXAM_ID, "daily_max_minutes": 45, "availability": ""},
        conn=conn,
    )

    plan = _plan(conn)

    assert plan["needs_adjustment"] is True
    assert plan["goal_version"] == 1
    assert plan["active_goal_version"] == 2
    assert plan["status"] == "confirmed"     # 状态不被隐式改写
    assert plan["version"] == 1              # 历史计划版本不变


def test_regenerate_plan_clears_adjustment(conn):
    goals.save_goal(
        U,
        {"title": "准备机器学习期末考试", "scope": "第三、四章",
         "event_id": EXAM_ID, "daily_max_minutes": 90, "availability": ""},
        conn=conn,
    )
    created = preview.create_preview(U, EXAM_ID, conn=conn)
    preview.confirm_preview(U, created["preview_id"], created["confirm_code"], conn=conn)

    plan = _plan(conn)

    assert plan["needs_adjustment"] is False
    assert plan["goal_version"] == 2
    assert plan["version"] == 2
    assert plan["status"] == "confirmed"


def test_old_plan_history_is_traceable(conn):
    goals.save_goal(
        U,
        {"title": "准备机器学习期末考试", "scope": "", "event_id": EXAM_ID,
         "daily_max_minutes": 60, "availability": ""},
        conn=conn,
    )
    created = preview.create_preview(U, EXAM_ID, conn=conn)
    preview.confirm_preview(U, created["preview_id"], created["confirm_code"], conn=conn)

    rows = conn.execute(
        "SELECT version, status, goal_version FROM plans WHERE user_id = ? ORDER BY version",
        (U,),
    ).fetchall()

    assert [(r["version"], r["status"]) for r in rows] == [
        (1, "superseded"),
        (2, "confirmed"),
    ]
    assert [r["goal_version"] for r in rows] == [1, 2]


def test_other_user_unaffected(conn):
    with conn:
        conn.execute("INSERT INTO users (id, name) VALUES ('us_other', '别人')")
        conn.execute(
            "INSERT INTO exams (id, user_id, name, exam_date) "
            "VALUES ('ex_other', 'us_other', '别人的考试', '2026-12-09')"
        )
        conn.execute(
            "INSERT INTO goals (id, user_id, exam_id, title, daily_limit_minutes, status, version) "
            "VALUES ('gl_other', 'us_other', 'ex_other', '别人的目标', 30, 'active', 1)"
        )
        conn.execute(
            "INSERT INTO plans (id, user_id, goal_id, goal_version, status, version) "
            "VALUES ('pl_other', 'us_other', 'gl_other', 1, 'confirmed', 1)"
        )

    goals.save_goal(
        U,
        {"title": "准备机器学习期末考试", "scope": "", "event_id": EXAM_ID,
         "daily_max_minutes": 45, "availability": ""},
        conn=conn,
    )

    other = conn.execute(
        "SELECT goal_version, version, status FROM plans WHERE id = 'pl_other'"
    ).fetchone()
    assert tuple(other) == (1, 1, "confirmed")


def test_goal_paused_marks_adjustment(conn):
    with conn:
        conn.execute("UPDATE goals SET status = 'paused' WHERE id = ?", (GOAL_ID,))

    plan = _plan(conn)
    assert plan["needs_adjustment"] is True


def test_get_current_plan_exposes_same_fields(conn):
    current = queries.get_current_plan(U, conn=conn)["plan"]

    assert current["needs_adjustment"] is False
    assert current["goal_version"] == 1
    assert current["active_goal_version"] == 1


def test_old_plan_table_is_migrated(tmp_path):
    """旧库 plans 没有 goal_version 列，init_db 应补列并按当前目标版本回填。"""
    schema = SCHEMA_PATH.read_text(encoding="utf-8")
    legacy = "\n".join(
        line for line in schema.splitlines()
        if "goal_version    INTEGER," not in line
    )

    path = tmp_path / "legacy_plans.db"
    connection = get_connection(path)
    with connection:
        connection.executescript(legacy)
        connection.execute("INSERT INTO users (id, name) VALUES ('us_x', '旧用户')")
        connection.execute(
            "INSERT INTO exams (id, user_id, name, exam_date) "
            "VALUES ('ex_x', 'us_x', '旧考试', '2026-12-04')"
        )
        connection.execute(
            "INSERT INTO goals (id, user_id, exam_id, title, daily_limit_minutes, status, version) "
            "VALUES ('gl_x', 'us_x', 'ex_x', '旧目标', 90, 'active', 3)"
        )
        connection.execute(
            "INSERT INTO plans (id, user_id, goal_id, status, version) "
            "VALUES ('pl_x', 'us_x', 'gl_x', 'confirmed', 1)"
        )
    connection.close()

    init_db(path)

    connection = get_connection(path)
    try:
        columns = [row["name"] for row in connection.execute("PRAGMA table_info('plans')")]
        assert "goal_version" in columns
        row = connection.execute(
            "SELECT goal_version FROM plans WHERE id = 'pl_x'"
        ).fetchone()
        assert row["goal_version"] == 3        # 回填当前目标版本
    finally:
        connection.close()
