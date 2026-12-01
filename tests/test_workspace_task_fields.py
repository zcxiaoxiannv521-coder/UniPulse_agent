"""工作台任务字段完整性与 A/C 一致性测试（HTTP + 只读校验）。"""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from api import auth
from database.connection import get_connection, init_db
from demo import seed as seed_module
from services import clock, preview as preview_module, queries, scheduler as scheduler_module
from web.client import ApiClient

U = seed_module.DEMO_USER_ID


@pytest.fixture()
def db_path(tmp_path, monkeypatch):
    monkeypatch.setenv(clock.ENV_TIME_MODE, "demo")
    monkeypatch.setenv(clock.ENV_DEMO_NOW, "2026-11-30T09:00:00+08:00")
    monkeypatch.delenv(auth.ENV_AUTH_MODE, raising=False)
    monkeypatch.delenv(auth.ENV_TOKEN_SECRET, raising=False)

    path = tmp_path / "task_fields.db"
    init_db(path)
    conn = get_connection(path)
    seed_module.seed(conn)
    with conn:
        conn.execute("INSERT INTO users (id, name) VALUES ('us_other', '别人')")
    conn.close()
    return path


@pytest.fixture()
def client(db_path, monkeypatch):
    monkeypatch.setattr(queries, "get_connection", lambda: get_connection(db_path))
    monkeypatch.setattr(preview_module, "get_connection", lambda: get_connection(db_path))
    monkeypatch.setattr(scheduler_module, "get_connection", lambda: get_connection(db_path))
    monkeypatch.setattr(app_module, "init_db", lambda *a, **k: db_path)
    monkeypatch.setattr(app_module, "DB_PATH", db_path)

    with TestClient(app_module.app) as test_client:
        test_client.headers.update(
            {"Authorization": "Bearer " + auth.create_token(U)}
        )
        yield test_client


def _task(client, task_id):
    workspace = client.get("/v1/workspace").json()["data"]
    return next(t for t in workspace["tasks"] if t["id"] == task_id)


def _create(client, **overrides):
    payload = {"title": "字段测试任务", "detail": "备注内容",
               "due_at": "2026-12-02T18:00:00+08:00",
               "estimated_minutes": 90, "remaining_minutes": 60,
               "priority": 1, "is_optional": False, "splittable": False,
               "source": "wecom"}
    payload.update(overrides)
    resp = client.post("/v1/tasks", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["task"]


def test_workspace_returns_full_task_fields(client):
    created = _create(client)
    task = _task(client, created["id"])

    assert task["title"] == "字段测试任务"
    assert task["detail"] == "备注内容"
    assert task["due_at"].startswith("2026-12-02T18:00")
    assert task["estimated_minutes"] == 90
    assert task["remaining_minutes"] == 60
    assert task["priority"] == 1
    assert task["is_optional"] is False
    assert task["splittable"] is False
    assert task["status"] == "todo"
    assert task["source"] == "wecom"
    assert task["goal_id"] == seed_module.GOAL_ID
    assert task["course_id"] == ""
    assert task["created_at"] and task["updated_at"]
    assert task["scheduling"] == {"eligible": True, "reason": "ELIGIBLE"}


def test_workspace_keeps_c_required_keys(client):
    _create(client)
    workspace = client.get("/v1/workspace").json()["data"]

    # C 的严格校验要求这些键和类型（web/client.py）
    for task in workspace["tasks"]:
        assert isinstance(task["id"], str)
        assert isinstance(task["goal_id"], str)
        assert isinstance(task["title"], str)
        assert isinstance(task["remaining_minutes"], int)
        assert isinstance(task["actual_minutes"], int)
        assert isinstance(task["status"], str)
        assert isinstance(task["version"], int)

    # 直接用 C 的 ApiClient 校验整个 workspace 结构
    client_obj = ApiClient("http://127.0.0.1:8000")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(client_obj, "_request", Mock(return_value=workspace))
        assert client_obj.snapshot() == workspace


def test_detail_and_due_at_round_trip(client):
    created = _create(client, title="带备注和截止", detail="只在周三晚上做",
                      due_at="2026-12-02")
    task = _task(client, created["id"])

    assert task["detail"] == "只在周三晚上做"
    assert task["due_at"] == "2026-12-02"


def test_scheduling_reasons(client, db_path):
    # NO_REMAINING：有目标但剩余为 0，不会进入排程
    zero = _create(client, title="没有剩余", remaining_minutes=0)
    assert _task(client, zero["id"])["scheduling"] == {
        "eligible": False, "reason": "NO_REMAINING"
    }

    conn = get_connection(db_path)
    try:
        with conn:
            conn.execute("UPDATE goals SET status = 'paused' WHERE user_id = ?", (U,))
    finally:
        conn.close()

    # NO_GOAL：没有 active goal 且未显式指定
    plain = client.post("/v1/tasks", json={"title": "没有目标"}).json()["data"]["task"]
    assert _task(client, plain["id"])["scheduling"] == {
        "eligible": False, "reason": "NO_GOAL"
    }

    # GOAL_NOT_ACTIVE：显式指定了已停用的目标
    inactive = client.post(
        "/v1/tasks", json={"title": "停用目标", "goal_id": seed_module.GOAL_ID}
    ).json()["data"]["task"]
    assert _task(client, inactive["id"])["scheduling"] == {
        "eligible": False, "reason": "GOAL_NOT_ACTIVE"
    }


def test_user_isolation(client):
    created = _create(client, title="A 的任务")
    other = {"Authorization": "Bearer " + auth.create_token("us_other")}

    workspace = client.get("/v1/workspace", headers=other).json()["data"]
    assert all(t["id"] != created["id"] for t in workspace["tasks"])


def test_deleted_task_absent(client):
    created = _create(client, title="会被删掉")
    assert client.delete(f"/v1/tasks/{created['id']}").status_code == 200

    workspace = client.get("/v1/workspace").json()["data"]
    assert all(t["id"] != created["id"] for t in workspace["tasks"])


def test_progress_updates_remaining_and_actual(client):
    created = _create(client, title="进度任务", remaining_minutes=60)

    resp = client.post(
        f"/v1/tasks/{created['id']}/progress",
        json={"payload": {"status": "doing", "remaining_minutes": 30,
                          "actual_minutes": 30}},
    )
    assert resp.status_code == 200

    task = _task(client, created["id"])
    assert task["status"] == "doing"
    assert task["remaining_minutes"] == 30
    assert task["actual_minutes"] == 30


def test_done_status_seen_by_workspace(client):
    created = _create(client, title="完成任务")
    client.post(
        f"/v1/tasks/{created['id']}/progress",
        json={"payload": {"status": "done", "remaining_minutes": 0}},
    )

    task = _task(client, created["id"])
    assert task["status"] == "done"
    assert task["scheduling"] == {"eligible": False, "reason": "DONE"}


def test_task_in_plan_delete_conflict(client, db_path):
    created = _create(client, title="已排入计划")
    conn = get_connection(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO plan_items (id, plan_id, start_at, end_at, title, item_type, task_id) "
                "VALUES ('pi_http', ?, '2026-12-01T19:00:00+08:00', "
                "'2026-12-01T20:00:00+08:00', '已排入计划', 'task', ?)",
                (seed_module.PLAN_ID, created["id"]),
            )
    finally:
        conn.close()

    resp = client.delete(f"/v1/tasks/{created['id']}")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "TASK_IN_PLAN"
    assert _task(client, created["id"])["title"] == "已排入计划"


def test_workspace_is_read_only(client, db_path):
    """工作台查询不应产生任何写入（行数与内容都不变）。"""
    conn = get_connection(db_path)
    tables = ("tasks", "plan_items", "plans", "task_logs", "previews", "notifications")
    try:
        before = {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in tables}
    finally:
        conn.close()

    client.get("/v1/workspace")

    conn = get_connection(db_path)
    try:
        after = {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in tables}
    finally:
        conn.close()
    assert before == after


def test_invalid_token_cannot_read_tasks(client):
    bad = {"Authorization": "Bearer not-a-token"}
    assert client.get("/v1/workspace", headers=bad).status_code == 401
