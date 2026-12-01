"""B3：通知状态与预览/确认/取消结果保持一致（派生状态）。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from api import auth
from database.connection import get_connection, init_db
from demo import seed as seed_module
from services import clock, notices, preview, queries, scheduler as scheduler_module, workspace

U = seed_module.DEMO_USER_ID
EXAM_ID = seed_module.EXAM_ID


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv(clock.ENV_TIME_MODE, "demo")
    monkeypatch.setenv(clock.ENV_DEMO_NOW, "2026-11-30T09:00:00+08:00")

    path = tmp_path / "notice_status.db"
    init_db(path)
    connection = get_connection(path)
    seed_module.seed(connection)
    yield connection
    connection.close()


def _save(conn, text="考试提前到 12-02 14:00", msg_id=None):
    return notices.save_notice(U, text, wecom_msg_id=msg_id, conn=conn)


def _status(conn, notice_id):
    notices_list = workspace.build_workspace(U, conn=conn)["notices"]
    return next(n for n in notices_list if n["id"] == notice_id)


def test_new_notice_is_pending_parse(conn):
    saved = _save(conn)
    rendered = _status(conn, saved["id"])

    assert rendered["status"] == "待解析"
    assert rendered["preview_ids"] == []


def test_preview_moves_notice_to_pending_confirm(conn):
    saved = _save(conn)
    created = preview.create_exam_change_preview(
        U, EXAM_ID, "2026-12-02T14:00:00+08:00",
        notice_ids=[saved["id"]], conn=conn,
    )

    rendered = _status(conn, saved["id"])
    assert rendered["status"] == "待确认"
    assert rendered["preview_ids"] == [created["preview_id"]]


def test_confirm_marks_notice_applied(conn):
    saved = _save(conn)
    created = preview.create_exam_change_preview(
        U, EXAM_ID, "2026-12-02T14:00:00+08:00",
        notice_ids=[saved["id"]], conn=conn,
    )
    preview.confirm_preview(U, created["preview_id"], created["confirm_code"], conn=conn)

    rendered = _status(conn, saved["id"])
    assert rendered["status"] == "已应用"

    # 通知表原始状态不被改写，状态是派生出来的
    row = conn.execute(
        "SELECT status FROM notifications WHERE id = ?", (saved["id"],)
    ).fetchone()
    assert row["status"] == "parsed"


def test_cancel_marks_notice_cancelled(conn):
    saved = _save(conn)
    created = preview.create_exam_change_preview(
        U, EXAM_ID, "2026-12-02T14:00:00+08:00",
        notice_ids=[saved["id"]], conn=conn,
    )
    preview.cancel_preview(U, created["preview_id"], conn=conn)

    rendered = _status(conn, saved["id"])
    assert rendered["status"] == "已取消"


def test_expired_preview_shows_expired(conn):
    saved = _save(conn)
    created = preview.create_exam_change_preview(
        U, EXAM_ID, "2026-12-02T14:00:00+08:00",
        notice_ids=[saved["id"]], conn=conn,
    )
    with conn:
        conn.execute(
            "UPDATE previews SET expires_at = '2026-11-29T00:00:00+08:00' WHERE id = ?",
            (created["preview_id"],),
        )

    rendered = _status(conn, saved["id"])
    assert rendered["status"] == "已过期"


def test_applied_wins_over_other_previews(conn):
    saved = _save(conn)
    first = preview.create_exam_change_preview(
        U, EXAM_ID, "2026-12-02T14:00:00+08:00",
        notice_ids=[saved["id"]], conn=conn,
    )
    preview.confirm_preview(U, first["preview_id"], first["confirm_code"], conn=conn)

    second = preview.create_exam_change_preview(
        U, EXAM_ID, "2026-12-03T14:00:00+08:00",
        notice_ids=[saved["id"]], conn=conn,
    )
    preview.cancel_preview(U, second["preview_id"], conn=conn)

    rendered = _status(conn, saved["id"])
    assert rendered["status"] == "已应用"
    assert set(rendered["preview_ids"]) == {first["preview_id"], second["preview_id"]}


def test_repeat_confirm_does_not_duplicate(conn):
    saved = _save(conn)
    created = preview.create_exam_change_preview(
        U, EXAM_ID, "2026-12-02T14:00:00+08:00",
        notice_ids=[saved["id"]], conn=conn,
    )
    preview.confirm_preview(U, created["preview_id"], created["confirm_code"], conn=conn)
    before = conn.execute("SELECT COUNT(*) AS n FROM previews").fetchone()["n"]

    again = preview.confirm_preview(
        U, created["preview_id"], created["confirm_code"], conn=conn
    )

    assert again["duplicate"] is True
    assert conn.execute("SELECT COUNT(*) AS n FROM previews").fetchone()["n"] == before
    assert _status(conn, saved["id"])["status"] == "已应用"


def test_failed_confirm_keeps_pending_confirm(conn):
    saved = _save(conn)
    created = preview.create_exam_change_preview(
        U, EXAM_ID, "2026-12-02T14:00:00+08:00",
        notice_ids=[saved["id"]], conn=conn,
    )

    with pytest.raises(preview.PreviewError):
        preview.confirm_preview(U, created["preview_id"], "T99", conn=conn)

    assert _status(conn, saved["id"])["status"] == "待确认"


def test_multiple_notices_on_one_preview(conn):
    first = _save(conn, "第一条通知", msg_id="msg-a")
    second = _save(conn, "第二条通知", msg_id="msg-b")
    created = preview.create_exam_change_preview(
        U, EXAM_ID, "2026-12-02T14:00:00+08:00",
        notice_ids=[first["id"], second["id"]], conn=conn,
    )

    assert _status(conn, first["id"])["status"] == "待确认"
    assert _status(conn, second["id"])["status"] == "待确认"

    preview.confirm_preview(U, created["preview_id"], created["confirm_code"], conn=conn)
    assert _status(conn, first["id"])["status"] == "已应用"
    assert _status(conn, second["id"])["status"] == "已应用"


def test_other_users_notice_not_affected(conn):
    with conn:
        conn.execute("INSERT INTO users (id, name) VALUES ('us_other', '别人')")

    mine = _save(conn)
    theirs = notices.save_notice("us_other", "别人的通知", conn=conn)

    created = preview.create_exam_change_preview(
        U, EXAM_ID, "2026-12-02T14:00:00+08:00",
        notice_ids=[mine["id"]], conn=conn,
    )
    preview.confirm_preview(U, created["preview_id"], created["confirm_code"], conn=conn)

    other_workspace = workspace.build_workspace("us_other", conn=conn)
    rendered = next(n for n in other_workspace["notices"] if n["id"] == theirs["id"])
    assert rendered["status"] == "待解析"


def test_preview_detail_keeps_source_notice_ids(conn):
    saved = _save(conn)
    created = preview.create_exam_change_preview(
        U, EXAM_ID, "2026-12-02T14:00:00+08:00",
        notice_ids=[saved["id"]], conn=conn,
    )

    detail = preview.get_preview(U, created["preview_id"], conn=conn)
    assert detail["source_notice_ids"] == [saved["id"]]


# ---------------------------------------------------------------- HTTP 层
@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv(clock.ENV_TIME_MODE, "demo")
    monkeypatch.setenv(clock.ENV_DEMO_NOW, "2026-11-30T09:00:00+08:00")
    monkeypatch.delenv(auth.ENV_AUTH_MODE, raising=False)
    monkeypatch.delenv(auth.ENV_TOKEN_SECRET, raising=False)

    path = tmp_path / "notice_status_http.db"
    init_db(path)
    seed_conn = get_connection(path)
    seed_module.seed(seed_conn)
    seed_conn.close()

    monkeypatch.setattr(queries, "get_connection", lambda: get_connection(path))
    monkeypatch.setattr(preview, "get_connection", lambda: get_connection(path))
    monkeypatch.setattr(scheduler_module, "get_connection", lambda: get_connection(path))
    monkeypatch.setattr(app_module, "init_db", lambda *a, **k: path)
    monkeypatch.setattr(app_module, "DB_PATH", path)

    with TestClient(app_module.app) as test_client:
        test_client.headers.update(
            {"Authorization": "Bearer " + auth.create_token(U)}
        )
        yield test_client


def test_http_workspace_reflects_notice_status_flow(client):
    notice = client.post(
        "/v1/notices", json={"text": "考试提前到 12-02", "wecom_msg_id": "status-msg-1"}
    ).json()["data"]

    ws = client.get("/v1/workspace").json()["data"]
    rendered = next(n for n in ws["notices"] if n["id"] == notice["id"])
    assert rendered["status"] == "待解析"

    created = client.post(
        "/v1/previews",
        json={"event_id": EXAM_ID, "new_start": "2026-12-02T14:00:00+08:00",
              "expected_version": ws["version"], "source_notice_ids": [notice["id"]]},
    ).json()["data"]

    ws = client.get("/v1/workspace").json()["data"]
    rendered = next(n for n in ws["notices"] if n["id"] == notice["id"])
    assert rendered["status"] == "待确认"

    client.post(
        f"/v1/actions/{created['id']}/confirm",
        json={"confirm_code": created["confirm_code"]},
    )

    ws = client.get("/v1/workspace").json()["data"]
    rendered = next(n for n in ws["notices"] if n["id"] == notice["id"])
    assert rendered["status"] == "已应用"
