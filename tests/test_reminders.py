"""主动提醒：生成、领取、租约、回报、重试与兼容性。"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from api import auth
from database.connection import get_connection, init_db
from demo import seed as seed_module
from services import clock, preview, queries, reminders, scheduler, tasks

AGENT_SECRET = "test-agent-secret-012345678901234567890123456789"
AGENT_HEADERS = {"X-Agent-Secret": AGENT_SECRET}
DEMO = seed_module.DEMO_USER_ID


@pytest.fixture()
def db_path(tmp_path, monkeypatch):
    monkeypatch.setenv(clock.ENV_TIME_MODE, "demo")
    monkeypatch.setenv(clock.ENV_DEMO_NOW, "2026-11-30T09:00:00+08:00")
    monkeypatch.setenv("UNIPULSE_REMINDER_LEAD_MINUTES", "0")
    monkeypatch.setenv("UNIPULSE_REMINDER_MAX_ATTEMPTS", "3")
    monkeypatch.setenv(auth.ENV_AGENT_SECRET, AGENT_SECRET)
    monkeypatch.delenv(auth.ENV_AUTH_MODE, raising=False)
    path = tmp_path / "reminders.db"
    init_db(path)
    conn = get_connection(path)
    seed_module.seed(conn)
    with conn:
        conn.execute("UPDATE users SET wecom_userid = 'wx_demo' WHERE id = ?", (DEMO,))
    conn.close()
    return path


@pytest.fixture()
def client(db_path, monkeypatch):
    monkeypatch.setattr(queries, "get_connection", lambda: get_connection(db_path))
    monkeypatch.setattr(preview, "get_connection", lambda: get_connection(db_path))
    monkeypatch.setattr(scheduler, "get_connection", lambda: get_connection(db_path))
    monkeypatch.setattr(reminders, "get_connection", lambda: get_connection(db_path))
    monkeypatch.setattr(app_module, "init_db", lambda *args, **kwargs: db_path)
    monkeypatch.setattr(app_module, "DB_PATH", db_path)
    with TestClient(app_module.app) as test_client:
        yield test_client


def _bearer(user_id=DEMO):
    return {"Authorization": f"Bearer {auth.create_token(user_id)}"}


def _create_due_task(client, title="复习第三章", due="2026-11-30T08:00:00+08:00"):
    resp = client.post(
        "/v1/tasks", headers=_bearer(),
        json={"title": title, "due_at": due, "estimated_minutes": 30},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["task"]["id"]


def _claim(client, limit=20):
    return client.post("/v1/reminders/claim", headers=AGENT_HEADERS, json={"limit": limit})


def _row(db_path, reminder_id):
    conn = get_connection(db_path)
    try:
        return conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
    finally:
        conn.close()


def _insert_plan_item(db_path, item_id="pi_test", user_id=DEMO):
    conn = get_connection(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO plans (id, user_id, status, version) "
                "VALUES ('pl_test', ?, 'confirmed', 1)",
                (user_id,),
            )
            conn.execute(
                "INSERT OR IGNORE INTO plan_items (id, plan_id, start_at, end_at, title, item_type) "
                "VALUES (?, 'pl_test', '2026-11-30T10:00:00+08:00', "
                "'2026-11-30T11:00:00+08:00', '复习第三章', 'task')",
                (item_id,),
            )
    finally:
        conn.close()
    return item_id


# ---------------------------------------------------------------- 生成
def test_task_creation_generates_reminder(client, db_path):
    task_id = _create_due_task(client)
    conn = get_connection(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM reminders WHERE source_key = ?", (f"task:{task_id}",)
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row["user_id"] == DEMO
    assert row["reminder_type"] == "task"
    assert row["status"] == "queued"
    assert row["title"].startswith("任务提醒")


def test_plan_item_reminder_generation_is_idempotent(client, db_path):
    item_id = _insert_plan_item(db_path)
    conn = get_connection(db_path)
    try:
        with conn:
            first = reminders.create_plan_item_reminders(conn, DEMO, "pl_test")
            second = reminders.create_plan_item_reminders(conn, DEMO, "pl_test")
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM reminders WHERE source_key = ?",
            (f"plan_item:{item_id}",),
        ).fetchone()["n"]
    finally:
        conn.close()
    assert first == 1
    assert count == 1


def test_completed_task_cancels_reminder(client, db_path):
    task_id = _create_due_task(client)
    resp = client.post(
        f"/v1/tasks/{task_id}/progress", headers=_bearer(),
        json={"payload": {"status": "done", "remaining_minutes": 0}},
    )
    assert resp.status_code == 200, resp.text
    conn = get_connection(db_path)
    try:
        row = conn.execute(
            "SELECT status FROM reminders WHERE source_key = ?", (f"task:{task_id}",)
        ).fetchone()
    finally:
        conn.close()
    assert row["status"] == "cancelled"


def test_deleted_task_cancels_reminder(client, db_path):
    task_id = _create_due_task(client)
    resp = client.delete(f"/v1/tasks/{task_id}", headers=_bearer())
    assert resp.status_code == 200, resp.text
    conn = get_connection(db_path)
    try:
        row = conn.execute(
            "SELECT status FROM reminders WHERE source_key = ?", (f"task:{task_id}",)
        ).fetchone()
    finally:
        conn.close()
    assert row["status"] == "cancelled"


def test_cancelled_plan_reminder_cannot_be_claimed(client, db_path):
    item_id = _insert_plan_item(db_path)
    conn = get_connection(db_path)
    try:
        with conn:
            reminders.create_plan_item_reminders(conn, DEMO, "pl_test")
            reminders.cancel_plan_reminders(conn, DEMO, "pl_test")
    finally:
        conn.close()
    assert _claim(client).json()["data"]["count"] == 0
    conn = get_connection(db_path)
    try:
        row = conn.execute(
            "SELECT status FROM reminders WHERE source_key = ?",
            (f"plan_item:{item_id}",),
        ).fetchone()
    finally:
        conn.close()
    assert row["status"] == "cancelled"


# ---------------------------------------------------------------- 领取
def test_claim_requires_agent_secret(client):
    assert client.post("/v1/reminders/claim", json={}).status_code == 401


def test_due_reminder_can_be_claimed(client):
    _create_due_task(client)
    resp = _claim(client)
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["count"] == 1
    item = data["reminders"][0]
    assert item["userid"] == DEMO
    assert item["wecom_userid"] == "wx_demo"
    assert item["claim_token"].startswith("rt_")
    assert item["lease_expires_at"]


def test_future_reminder_not_claimable(client):
    _create_due_task(client, due="2026-11-30T10:00:00+08:00")
    assert _claim(client).json()["data"]["count"] == 0


def test_claimed_reminder_cannot_be_claimed_again(client):
    _create_due_task(client)
    assert _claim(client).json()["data"]["count"] == 1
    assert _claim(client).json()["data"]["count"] == 0


def test_expired_lease_can_be_reclaimed(client, db_path):
    _create_due_task(client)
    item = _claim(client).json()["data"]["reminders"][0]
    conn = get_connection(db_path)
    try:
        with conn:
            conn.execute(
                "UPDATE reminders SET lease_expires_at = ? WHERE id = ?",
                ("2026-11-30T08:59:00+08:00", item["reminder_id"]),
            )
    finally:
        conn.close()
    assert _claim(client).json()["data"]["count"] == 1


def test_claim_batch_limit(client):
    for i in range(3):
        _create_due_task(client, title=f"任务{i}")
    assert _claim(client, limit=2).json()["data"]["count"] == 2


def test_claim_user_scope_is_server_side(client, db_path):
    conn = get_connection(db_path)
    try:
        with conn:
            conn.execute("INSERT INTO users (id, name, wecom_userid) VALUES ('us_other', '乙', 'wx_other')")
    finally:
        conn.close()
    tasks.create_task("us_other", {"title": "乙的任务", "due_at": "2026-11-30T08:00:00+08:00"})
    _create_due_task(client, title="甲的任务")
    reminders_out = _claim(client).json()["data"]["reminders"]
    assert {item["wecom_userid"] for item in reminders_out} == {"wx_demo", "wx_other"}


# ---------------------------------------------------------------- 回报
def test_success_result_marks_sent_and_is_idempotent(client, db_path):
    _create_due_task(client)
    item = _claim(client).json()["data"]["reminders"][0]
    payload = {"claim_token": item["claim_token"], "status": "success"}
    first = client.post(f"/v1/reminders/{item['reminder_id']}/result", headers=AGENT_HEADERS, json=payload)
    assert first.status_code == 200, first.text
    assert first.json()["data"]["status"] == "sent"
    second = client.post(f"/v1/reminders/{item['reminder_id']}/result", headers=AGENT_HEADERS, json=payload)
    assert second.status_code == 200
    assert second.json()["data"]["duplicate"] is True
    assert _claim(client).json()["data"]["count"] == 0
    assert _row(db_path, item["reminder_id"])["status"] == "sent"


def test_failed_result_retries_and_respects_next_retry(client, db_path):
    _create_due_task(client)
    item = _claim(client).json()["data"]["reminders"][0]
    resp = client.post(
        f"/v1/reminders/{item['reminder_id']}/result", headers=AGENT_HEADERS,
        json={"claim_token": item["claim_token"], "status": "failed", "error_message": "企微超时"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["status"] == "queued"
    assert data["retry_count"] == 1
    # 未到 next_retry_at
    assert _claim(client).json()["data"]["count"] == 0


def test_failed_result_reaches_final_failure(client, db_path, monkeypatch):
    monkeypatch.setenv("UNIPULSE_REMINDER_MAX_ATTEMPTS", "1")
    _create_due_task(client)
    item = _claim(client).json()["data"]["reminders"][0]
    resp = client.post(
        f"/v1/reminders/{item['reminder_id']}/result", headers=AGENT_HEADERS,
        json={"claim_token": item["claim_token"], "status": "failed", "error_message": "失败"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["status"] == "failed"
    assert _claim(client).json()["data"]["count"] == 0


def test_invalid_claim_token_cannot_report(client):
    _create_due_task(client)
    item = _claim(client).json()["data"]["reminders"][0]
    resp = client.post(
        f"/v1/reminders/{item['reminder_id']}/result", headers=AGENT_HEADERS,
        json={"claim_token": "rt_wrong_token", "status": "success"},
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "INVALID_CLAIM"


def test_expired_claim_cannot_overwrite_new_state(client, db_path):
    _create_due_task(client)
    old = _claim(client).json()["data"]["reminders"][0]
    conn = get_connection(db_path)
    try:
        with conn:
            conn.execute(
                "UPDATE reminders SET lease_expires_at = ? WHERE id = ?",
                ("2026-11-30T08:59:00+08:00", old["reminder_id"]),
            )
    finally:
        conn.close()
    new = _claim(client).json()["data"]["reminders"][0]
    assert new["claim_token"] != old["claim_token"]
    resp = client.post(
        f"/v1/reminders/{old['reminder_id']}/result", headers=AGENT_HEADERS,
        json={"claim_token": old["claim_token"], "status": "success"},
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "INVALID_CLAIM"


def test_sent_reminder_cannot_be_downgraded(client):
    _create_due_task(client)
    item = _claim(client).json()["data"]["reminders"][0]
    client.post(
        f"/v1/reminders/{item['reminder_id']}/result", headers=AGENT_HEADERS,
        json={"claim_token": item["claim_token"], "status": "success"},
    )
    resp = client.post(
        f"/v1/reminders/{item['reminder_id']}/result", headers=AGENT_HEADERS,
        json={"claim_token": item["claim_token"], "status": "failed", "error_message": "x"},
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "REMINDER_ALREADY_SENT"


def test_unknown_reminder_returns_404(client):
    resp = client.post(
        "/v1/reminders/rm_missing/result", headers=AGENT_HEADERS,
        json={"claim_token": "rt_missing_token", "status": "success"},
    )
    assert resp.status_code == 404


# ---------------------------------------------------------------- 并发/兼容
def test_concurrent_claim_returns_item_once(client, db_path):
    _create_due_task(client)
    results = []
    barrier = threading.Barrier(2)

    def worker():
        barrier.wait(timeout=5)
        try:
            results.append(reminders.claim_due(limit=5))
        except Exception as exc:  # SQLite lock is acceptable; no duplicate allowed
            results.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    claimed = [item for result in results if isinstance(result, list) for item in result]
    assert len(claimed) == 1


def test_workspace_keeps_legacy_reminder_fields(client):
    _create_due_task(client)
    resp = client.get("/v1/workspace", headers=_bearer())
    assert resp.status_code == 200
    rows = resp.json()["data"]["reminders"]
    assert rows
    row = rows[0]
    assert {"id", "event_id", "at", "status"} <= set(row)
    assert row["status"] == "queued"


def test_expired_lease_report_is_rejected(client, db_path):
    _create_due_task(client)
    item = _claim(client).json()["data"]["reminders"][0]
    conn = get_connection(db_path)
    try:
        with conn:
            conn.execute(
                "UPDATE reminders SET lease_expires_at = ? WHERE id = ?",
                ("2026-11-30T08:59:00+08:00", item["reminder_id"]),
            )
    finally:
        conn.close()
    resp = client.post(
        f"/v1/reminders/{item['reminder_id']}/result", headers=AGENT_HEADERS,
        json={"claim_token": item["claim_token"], "status": "success"},
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "CLAIM_EXPIRED"
    assert _row(db_path, item["reminder_id"])["status"] == "queued"


def test_invalid_result_status_is_rejected(client):
    _create_due_task(client)
    item = _claim(client).json()["data"]["reminders"][0]
    resp = client.post(
        f"/v1/reminders/{item['reminder_id']}/result", headers=AGENT_HEADERS,
        json={"claim_token": item["claim_token"], "status": "unknown"},
    )
    assert resp.status_code == 422


def test_claim_limit_is_bounded(client):
    resp = client.post("/v1/reminders/claim", headers=AGENT_HEADERS, json={"limit": 51})
    assert resp.status_code == 422


def test_cancelled_exam_plan_item_is_not_claimable(client, db_path):
    conn = get_connection(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO plans (id, user_id, status, version) "
                "VALUES ('pl_exam_test', ?, 'confirmed', 1)", (DEMO,)
            )
            conn.execute(
                "INSERT OR IGNORE INTO plan_items "
                "(id, plan_id, start_at, end_at, title, item_type, exam_id) "
                "VALUES ('pi_exam_test', 'pl_exam_test', "
                "'2026-11-30T10:00:00+08:00', '2026-11-30T11:00:00+08:00', "
                "'考试提醒', 'exam', 'ex_demo_ml_final')"
            )
            reminders.create_plan_item_reminders(conn, DEMO, "pl_exam_test")
            conn.execute("UPDATE exams SET status = 'cancelled' WHERE id = 'ex_demo_ml_final'")
    finally:
        conn.close()
    assert _claim(client).json()["data"]["count"] == 0


def test_old_reminders_table_is_migrated_without_reset(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE reminders (
            id TEXT PRIMARY KEY, user_id TEXT NOT NULL, plan_item_id TEXT,
            remind_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
            attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        )
        """
    )
    conn.execute(
        "INSERT INTO reminders (id, user_id, remind_at) VALUES ('rm_old', 'us_old', '2026-11-30T10:00:00+08:00')"
    )
    conn.commit()
    conn.close()
    init_db(path)
    conn = get_connection(path)
    try:
        cols = {row["name"] for row in conn.execute("PRAGMA table_info('reminders')")}
        row = conn.execute("SELECT * FROM reminders WHERE id = 'rm_old'").fetchone()
    finally:
        conn.close()
    assert {"claim_token", "lease_expires_at", "next_retry_at", "source_key"} <= cols
    assert row["id"] == "rm_old"
