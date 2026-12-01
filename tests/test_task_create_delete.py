"""任务创建/删除（软删除）测试：服务层 + 真实 HTTP 层。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from api import auth
from database.connection import get_connection, init_db
from demo import seed as seed_module
from services import clock, preview as preview_module, queries, scheduler as scheduler_module
from services import notices, queries, scheduler, tasks, workspace
from services.tasks import TaskError

U = seed_module.DEMO_USER_ID


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv(clock.ENV_TIME_MODE, "demo")
    monkeypatch.setenv(clock.ENV_DEMO_NOW, "2026-11-30T09:00:00+08:00")

    path = tmp_path / "tasks_api.db"
    init_db(path)
    connection = get_connection(path)
    seed_module.seed(connection)
    yield connection
    connection.close()


def _titles(conn, user=U):
    return [t["title"] for t in workspace.build_workspace(user, conn=conn)["tasks"]]


def test_create_task_with_defaults(conn):
    result = tasks.create_task(U, {"title": "  写实验报告  "}, conn=conn)
    task = result["task"]

    assert task["id"].startswith("tk_")
    assert task["title"] == "写实验报告"
    assert task["status"] == "todo"
    assert task["priority"] == 2
    assert task["is_optional"] is False
    assert task["splittable"] is True
    assert task["remaining_minutes"] == 0
    assert task["source"] == "manual"
    assert task["goal_id"] == seed_module.GOAL_ID      # 唯一 active goal 自动关联
    assert "version" not in task
    assert result["scheduling"]["reason"] == "AUTO_ACTIVE_GOAL"
    assert result["scheduling"]["eligible"] is True


def test_create_task_full_fields_and_workspace(conn):
    result = tasks.create_task(
        U,
        {"title": "复习第五章", "detail": "重点看 5.3",
         "due_at": "2026-12-03T20:00:00+08:00", "estimated_minutes": 90,
         "remaining_minutes": 60, "priority": 1, "is_optional": True,
         "splittable": False, "goal_id": seed_module.GOAL_ID, "source": "wecom"},
        conn=conn,
    )
    task = result["task"]
    assert task["detail"] == "重点看 5.3"
    assert task["due_at"].startswith("2026-12-03T20:00")
    assert task["estimated_minutes"] == 90
    assert task["remaining_minutes"] == 60
    assert task["goal_id"] == seed_module.GOAL_ID
    assert task["source"] == "wecom"
    assert "复习第五章" in _titles(conn)


def test_missing_title(conn):
    with pytest.raises(TaskError) as excinfo:
        tasks.create_task(U, {"detail": "没有标题"}, conn=conn)
    assert excinfo.value.code == "INVALID_TITLE"


def test_invalid_due_at(conn):
    for bad in ("12-01", "2026-13-01", "2026-12-01T18:00:00", "不是时间"):
        with pytest.raises(TaskError) as excinfo:
            tasks.create_task(U, {"title": "任务", "due_at": bad}, conn=conn)
        assert excinfo.value.code == "INVALID_DUE_AT"


def test_date_only_due_at_accepted(conn):
    task = tasks.create_task(U, {"title": "截止日任务", "due_at": "2026-12-02"}, conn=conn)["task"]
    assert task["due_at"] == "2026-12-02"


def test_invalid_minutes(conn):
    for field, value in (("estimated_minutes", 0), ("estimated_minutes", "60"),
                         ("estimated_minutes", 5000), ("remaining_minutes", -1),
                         ("remaining_minutes", 99999)):
        with pytest.raises(TaskError) as excinfo:
            tasks.create_task(U, {"title": "任务", field: value}, conn=conn)
        assert excinfo.value.code == "INVALID_ARGUMENT"


def test_invalid_priority_and_flags(conn):
    cases = [
        {"title": "任务", "priority": 4},
        {"title": "任务", "priority": "2"},
        {"title": "任务", "is_optional": "yes"},
        {"title": "任务", "splittable": 1},
    ]
    for payload in cases:
        with pytest.raises(TaskError) as excinfo:
            tasks.create_task(U, payload, conn=conn)
        assert excinfo.value.code == "INVALID_ARGUMENT"


def test_invalid_goal_or_source(conn):
    with pytest.raises(TaskError) as excinfo:
        tasks.create_task(U, {"title": "任务", "goal_id": "gl_missing"}, conn=conn)
    assert excinfo.value.code == "INVALID_GOAL"

    with pytest.raises(TaskError) as excinfo:
        tasks.create_task(U, {"title": "任务", "source": "wechat"}, conn=conn)
    assert excinfo.value.code == "INVALID_ARGUMENT"


def test_user_isolation(conn):
    with conn:
        conn.execute("INSERT INTO users (id, name) VALUES ('us_other', '别人')")

    tasks.create_task(U, {"title": "只有 A 能看到"}, conn=conn)

    assert "只有 A 能看到" in _titles(conn)
    assert "只有 A 能看到" not in _titles(conn, user="us_other")

    with pytest.raises(TaskError) as excinfo:
        tasks.delete_task("us_other", conn.execute(
            "SELECT id FROM tasks WHERE title = '只有 A 能看到'").fetchone()["id"], conn=conn)
    assert excinfo.value.code == "TASK_NOT_FOUND"


def test_delete_task_and_idempotent(conn):
    task_id = tasks.create_task(U, {"title": "待删除任务"}, conn=conn)["task"]["id"]

    first = tasks.delete_task(U, task_id, conn=conn)
    assert first["deleted"] is True and first["already_deleted"] is False
    assert "待删除任务" not in _titles(conn)

    second = tasks.delete_task(U, task_id, conn=conn)
    assert second["already_deleted"] is True

    with pytest.raises(TaskError) as excinfo:
        tasks.record_progress(U, task_id, {"status": "doing", "remaining_minutes": 10}, conn=conn)
    assert excinfo.value.code == "TASK_NOT_FOUND"


def test_delete_done_task_keeps_history(conn):
    task_id = tasks.create_task(
        U, {"title": "已完成任务", "estimated_minutes": 30}, conn=conn
    )["task"]["id"]
    tasks.record_progress(U, task_id,
                         {"status": "done", "remaining_minutes": 0, "actual_minutes": 30},
                         conn=conn)

    tasks.delete_task(U, task_id, conn=conn)

    assert "已完成任务" not in _titles(conn)
    logs = conn.execute(
        "SELECT COUNT(*) AS n FROM task_logs WHERE task_id = ?", (task_id,)
    ).fetchone()["n"]
    assert logs >= 1          # 历史保留


def test_delete_task_with_future_plan_block_refused(conn):
    task_id = tasks.create_task(U, {"title": "已排入未来计划"}, conn=conn)["task"]["id"]
    with conn:
        conn.execute(
            "INSERT INTO plan_items (id, plan_id, start_at, end_at, title, item_type, task_id) "
            "VALUES ('pi_future', ?, '2026-12-01T19:00:00+08:00', '2026-12-01T20:00:00+08:00', "
            "'已排入未来计划', 'task', ?)",
            (seed_module.PLAN_ID, task_id),
        )

    with pytest.raises(TaskError) as excinfo:
        tasks.delete_task(U, task_id, conn=conn)

    assert excinfo.value.code == "TASK_IN_PLAN"
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM plan_items WHERE id = 'pi_future'"
    ).fetchone()["n"] == 1
    assert "已排入未来计划" in _titles(conn)          # 任务仍可见


def test_delete_task_with_past_plan_block_allowed(conn):
    task_id = tasks.create_task(U, {"title": "只剩历史计划块"}, conn=conn)["task"]["id"]
    with conn:
        conn.execute(
            "INSERT INTO plan_items (id, plan_id, start_at, end_at, title, item_type, task_id) "
            "VALUES ('pi_past', ?, '2026-11-29T19:00:00+08:00', '2026-11-29T20:00:00+08:00', "
            "'只剩历史计划块', 'task', ?)",
            (seed_module.PLAN_ID, task_id),
        )

    result = tasks.delete_task(U, task_id, conn=conn)

    assert result["deleted"] is True
    assert "只剩历史计划块" not in _titles(conn)
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM plan_items WHERE id = 'pi_past'"
    ).fetchone()["n"] == 1


def test_deleted_task_not_in_scheduler_or_queries(conn):
    created = tasks.create_task(
        U, {"title": "排程用任务", "estimated_minutes": 30, "remaining_minutes": 30,
            "due_at": "2026-12-01T18:00:00+08:00"},
        conn=conn,
    )
    task_id = created["task"]["id"]

    before = scheduler.generate_schedule(U, seed_module.EXAM_ID, conn=conn)
    assert any(item["task_id"] == task_id for item in before["schedule_items"])

    tasks.delete_task(U, task_id, conn=conn)

    after = scheduler.generate_schedule(U, seed_module.EXAM_ID, conn=conn)
    assert all(item["task_id"] != task_id for item in after["schedule_items"])
    assert task_id not in [t["id"] for t in queries.get_tasks(U, conn=conn)["items"]]

    matched = notices.match_notice(
        U, {"type": "task", "title": "排程用任务"}, conn=conn
    )
    assert all(c["id"] != task_id for c in matched["candidates"])


def test_create_task_without_active_goal(conn):
    with conn:
        conn.execute("UPDATE goals SET status = 'paused' WHERE user_id = ?", (U,))

    result = tasks.create_task(U, {"title": "没有目标的任务"}, conn=conn)

    assert result["task"]["goal_id"] is None
    assert result["scheduling"] == {
        "eligible": False, "reason": "NO_ACTIVE_GOAL", "goal_id": None
    }
    assert "暂不会进入排程" in result["message"]


def test_create_task_with_multiple_active_goals(conn):
    with conn:
        conn.execute(
            "INSERT INTO exams (id, user_id, name, exam_date) "
            "VALUES ('ex_second', ?, '第二场考试', '2026-12-09')", (U,)
        )
        conn.execute(
            "INSERT INTO goals (id, user_id, exam_id, title, daily_limit_minutes, status, version) "
            "VALUES ('gl_second', ?, 'ex_second', '第二目标', 60, 'active', 1)", (U,)
        )

    result = tasks.create_task(U, {"title": "目标不明确的任务"}, conn=conn)

    assert result["task"]["goal_id"] is None
    assert result["scheduling"]["reason"] == "MULTIPLE_ACTIVE_GOALS"
    assert result["scheduling"]["eligible"] is False


def test_create_task_with_inactive_explicit_goal(conn):
    with conn:
        conn.execute("UPDATE goals SET status = 'paused' WHERE id = ?", (seed_module.GOAL_ID,))

    result = tasks.create_task(
        U, {"title": "绑定已停用目标", "goal_id": seed_module.GOAL_ID}, conn=conn
    )

    assert result["task"]["goal_id"] == seed_module.GOAL_ID
    assert result["scheduling"]["reason"] == "GOAL_NOT_ACTIVE"
    assert result["scheduling"]["eligible"] is False


def test_tasks_deleted_at_migration_is_idempotent(tmp_path):
    from database.connection import SCHEMA_PATH, get_connection, init_db

    legacy = "\n".join(
        line for line in SCHEMA_PATH.read_text(encoding="utf-8").splitlines()
        if "deleted_at        TEXT," not in line
    )
    path = tmp_path / "legacy_tasks.db"
    conn = get_connection(path)
    with conn:
        conn.executescript(legacy)
        conn.execute("INSERT INTO users (id, name) VALUES ('u1', '旧用户')")
        conn.execute(
            "INSERT INTO tasks (id, user_id, title, status) "
            "VALUES ('tk_old', 'u1', '旧任务', 'todo')"
        )
    conn.close()

    init_db(path)
    init_db(path)

    conn = get_connection(path)
    try:
        columns = [r["name"] for r in conn.execute("PRAGMA table_info('tasks')")]
        assert columns.count("deleted_at") == 1
        row = conn.execute(
            "SELECT title, deleted_at FROM tasks WHERE id = 'tk_old'"
        ).fetchone()
        assert row["title"] == "旧任务"
        assert row["deleted_at"] is None
    finally:
        conn.close()


# ---------------------------------------------------------------- HTTP 层
@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv(clock.ENV_TIME_MODE, "demo")
    monkeypatch.setenv(clock.ENV_DEMO_NOW, "2026-11-30T09:00:00+08:00")
    monkeypatch.delenv(auth.ENV_AUTH_MODE, raising=False)
    monkeypatch.delenv(auth.ENV_TOKEN_SECRET, raising=False)

    path = tmp_path / "tasks_http.db"
    init_db(path)
    seed_conn = get_connection(path)
    seed_module.seed(seed_conn)
    with seed_conn:
        seed_conn.execute("INSERT INTO users (id, name) VALUES ('us_other', '别人')")
    seed_conn.close()

    monkeypatch.setattr(queries, "get_connection", lambda: get_connection(path))
    monkeypatch.setattr(preview_module, "get_connection", lambda: get_connection(path))
    monkeypatch.setattr(scheduler_module, "get_connection", lambda: get_connection(path))
    monkeypatch.setattr(app_module, "init_db", lambda *a, **k: path)
    monkeypatch.setattr(app_module, "DB_PATH", path)

    with TestClient(app_module.app) as test_client:
        test_client.headers.update({"Authorization": "Bearer " + auth.create_token(U)})
        yield test_client


def test_http_create_and_query_workspace(client):
    resp = client.post(
        "/v1/tasks",
        json={"title": "企微里记的待办", "detail": "来自 A",
              "due_at": "2026-12-02T18:00:00+08:00", "source": "wecom"},
    )
    assert resp.status_code == 200
    task = resp.json()["data"]["task"]
    assert task["source"] == "wecom"

    workspace_data = client.get("/v1/workspace").json()["data"]
    assert any(t["id"] == task["id"] for t in workspace_data["tasks"])


def test_http_create_requires_auth(client):
    client.headers.pop("Authorization")
    assert client.post("/v1/tasks", json={"title": "x"}).status_code == 401


def test_http_delete_and_hide(client):
    task_id = client.post("/v1/tasks", json={"title": "要删的"}).json()["data"]["task"]["id"]

    assert client.delete(f"/v1/tasks/{task_id}").json()["data"]["deleted"] is True
    workspace_data = client.get("/v1/workspace").json()["data"]
    assert all(t["id"] != task_id for t in workspace_data["tasks"])

    again = client.delete(f"/v1/tasks/{task_id}").json()["data"]
    assert again["already_deleted"] is True


def test_http_other_user_cannot_delete(client):
    task_id = client.post("/v1/tasks", json={"title": "A 的任务"}).json()["data"]["task"]["id"]
    other = {"Authorization": "Bearer " + auth.create_token("us_other")}

    assert client.delete(f"/v1/tasks/{task_id}", headers=other).status_code == 404
    assert client.get("/v1/workspace", headers=other).json()["data"]["tasks"] == []


def test_http_invalid_input(client):
    assert client.post("/v1/tasks", json={"title": ""}).status_code == 422
    assert client.post(
        "/v1/tasks", json={"title": "x", "due_at": "2026-12-01T18:00:00"}
    ).status_code == 422
