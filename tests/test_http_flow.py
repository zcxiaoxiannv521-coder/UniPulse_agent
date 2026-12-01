"""HTTP 业务闭环集成测试：通知 → 匹配 → 预览 → 确认 → workspace。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from api import auth
from database.connection import get_connection, init_db
from demo import seed as seed_module
from services import clock, preview as preview_module, queries, scheduler as scheduler_module

FORMAL_TABLES = ("exams", "class_sessions", "tasks", "plans", "plan_items", "reminders")


@pytest.fixture()
def db_path(tmp_path, monkeypatch):
    monkeypatch.setenv(clock.ENV_TIME_MODE, "demo")
    monkeypatch.setenv(clock.ENV_DEMO_NOW, "2026-11-30T09:00:00+08:00")
    monkeypatch.delenv(auth.ENV_AUTH_MODE, raising=False)
    monkeypatch.delenv(auth.ENV_TOKEN_SECRET, raising=False)

    path = tmp_path / "flow.db"
    init_db(path)
    conn = get_connection(path)
    seed_module.seed(conn)
    with conn:
        conn.execute("INSERT INTO users (id, name) VALUES ('us_other', '另一位同学')")
    conn.close()
    return path


@pytest.fixture()
def client(db_path, monkeypatch):
    monkeypatch.setattr(queries, "get_connection", lambda: get_connection(db_path))
    monkeypatch.setattr(preview_module, "get_connection", lambda: get_connection(db_path))
    monkeypatch.setattr(scheduler_module, "get_connection", lambda: get_connection(db_path))
    monkeypatch.setattr(app_module, "init_db", lambda *args, **kwargs: db_path)
    monkeypatch.setattr(app_module, "DB_PATH", db_path)

    with TestClient(app_module.app) as test_client:
        yield test_client


def _headers(user_id: str = seed_module.DEMO_USER_ID) -> dict:
    return {"Authorization": f"Bearer {auth.create_token(user_id)}"}


def _formal(db_path):
    conn = get_connection(db_path)
    try:
        return {table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table}")]
                for table in FORMAL_TABLES}
    finally:
        conn.close()


def _counts(db_path):
    conn = get_connection(db_path)
    try:
        return (
            conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM plan_items").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0],
        )
    finally:
        conn.close()


def test_full_chain_from_notice_to_workspace(client, db_path):
    # 1. 保存通知 + 去重
    first = client.post(
        "/v1/notices",
        json={"text": "教务处通知：机器学习期末考试提前至 12 月 2 日 14:00。",
              "wecom_msg_id": "flow-msg-1"},
        headers=_headers(),
    ).json()["data"]
    again = client.post(
        "/v1/notices",
        json={"text": "重复投递", "wecom_msg_id": "flow-msg-1"},
        headers=_headers(),
    ).json()["data"]

    assert first["duplicate"] is False
    assert again["duplicate"] is True
    assert again["id"] == first["id"]
    assert again["text"].startswith("教务处通知")

    # 2. 候选匹配：日期不同仍返回原考试，并给出差异
    matched = client.post(
        "/v1/notices/match",
        json={"candidate": {"type": "exam", "title": "机器学习期末考试",
                            "course": "机器学习", "date": "2026-12-02",
                            "start_at": "2026-12-02T14:00:00+08:00",
                            "location": "教三302"}},
        headers=_headers(),
    ).json()["data"]
    candidate = matched["candidates"][0]
    assert candidate["id"] == seed_module.EXAM_ID
    assert "date" not in candidate["matched_fields"]
    assert any("日期不一致" in diff for diff in candidate["differences"])
    assert matched["needs_user_confirmation"] is True

    # 3. 创建预览：正式数据不变
    formal_before = _formal(db_path)
    version = client.get("/v1/workspace", headers=_headers()).json()["data"]["version"]
    preview = client.post(
        "/v1/previews",
        json={"event_id": candidate["id"], "new_start": "2026-12-02T14:00:00+08:00",
              "expected_version": version, "source_notice_ids": [first["id"]]},
        headers=_headers(),
    ).json()["data"]

    assert preview["status"] == "pending"
    assert _formal(db_path) == formal_before

    # 4. 读取预览
    detail = client.get(f"/v1/previews/{preview['id']}", headers=_headers()).json()["data"]
    assert detail["old"].startswith("2026-12-04")
    assert detail["new"].startswith("2026-12-02")
    assert detail["source_notice_ids"] == [first["id"]]
    assert detail["confirm_code"] == preview["confirm_code"]

    # 5. 确认
    confirmed = client.post(
        f"/v1/actions/{preview['id']}/confirm",
        json={"confirm_code": detail["confirm_code"]},
        headers=_headers(),
    ).json()["data"]
    assert confirmed["ok"] is True
    assert confirmed["applied"]["plan_version"] == 2

    # 6. workspace
    workspace = client.get("/v1/workspace", headers=_headers()).json()["data"]
    assert workspace["events"][0]["start_at"].startswith("2026-12-02")
    assert workspace["plans"][0]["version"] == 2
    assert workspace["version"] == 2

    # 通知状态由预览结果派生：确认后应为「已应用」
    applied_notice = next(n for n in workspace["notices"] if n["id"] == first["id"])
    assert applied_notice["status"] == "已应用"
    assert preview["id"] in applied_notice["preview_ids"]


def test_repeat_confirm_is_idempotent(client, db_path):
    preview = client.post(
        "/v1/previews",
        json={"event_id": seed_module.EXAM_ID, "new_start": "2026-12-02T14:00:00+08:00",
              "expected_version": 1},
        headers=_headers(),
    ).json()["data"]
    code = preview["confirm_code"]

    client.post(f"/v1/actions/{preview['id']}/confirm", json={"confirm_code": code},
                headers=_headers())
    before = _counts(db_path)
    again = client.post(f"/v1/actions/{preview['id']}/confirm", json={"confirm_code": code},
                        headers=_headers()).json()["data"]

    assert again["duplicate"] is True
    assert _counts(db_path) == before


def test_other_user_cannot_see_notice_preview_or_plan(client):
    preview = client.post(
        "/v1/previews",
        json={"event_id": seed_module.EXAM_ID, "new_start": "2026-12-02T14:00:00+08:00",
              "expected_version": 1},
        headers=_headers(),
    ).json()["data"]

    other = _headers("us_other")
    assert client.get(f"/v1/previews/{preview['id']}", headers=other).status_code == 404
    assert client.post(f"/v1/actions/{preview['id']}/confirm",
                       json={"confirm_code": preview["confirm_code"]},
                       headers=other).status_code == 404

    workspace = client.get("/v1/workspace", headers=other).json()["data"]
    assert workspace["events"] == []
    assert workspace["plans"] == []
    assert workspace["notices"] == []


def test_wrong_confirm_code_does_not_write(client, db_path):
    preview = client.post(
        "/v1/previews",
        json={"event_id": seed_module.EXAM_ID, "new_start": "2026-12-02T14:00:00+08:00",
              "expected_version": 1},
        headers=_headers(),
    ).json()["data"]

    before = _formal(db_path)
    resp = client.post(f"/v1/actions/{preview['id']}/confirm",
                       json={"confirm_code": "T99"}, headers=_headers())

    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "CONFIRM_CODE_MISMATCH"
    assert _formal(db_path) == before


def test_version_conflict_does_not_write(client, db_path):
    preview = client.post(
        "/v1/previews",
        json={"event_id": seed_module.EXAM_ID, "new_start": "2026-12-02T14:00:00+08:00",
              "expected_version": 1},
        headers=_headers(),
    ).json()["data"]

    before = _formal(db_path)
    resp = client.post(f"/v1/actions/{preview['id']}/confirm",
                       json={"confirm_code": preview["confirm_code"], "expected_version": 99},
                       headers=_headers())

    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "VERSION_CONFLICT"
    assert _formal(db_path) == before
