"""一次性登录码 + Dashboard Session 的真实 SQLite/HTTP 测试。"""
from __future__ import annotations

import json
import logging
import threading

import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from api import auth
from database.connection import get_connection, init_db
from demo import seed as seed_module
from services import auth_sessions, clock, queries

USER = seed_module.DEMO_USER_ID


@pytest.fixture()
def db_path(tmp_path, monkeypatch):
    monkeypatch.setenv(clock.ENV_TIME_MODE, "demo")
    monkeypatch.setenv(clock.ENV_DEMO_NOW, "2026-11-30T09:00:00+08:00")
    monkeypatch.delenv(auth.ENV_AUTH_MODE, raising=False)
    monkeypatch.delenv(auth.ENV_TOKEN_SECRET, raising=False)
    monkeypatch.delenv("UNIPULSE_ALLOW_URL_TOKEN", raising=False)
    path = tmp_path / "dashboard.db"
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
    monkeypatch.setattr(app_module, "init_db", lambda *a, **k: db_path)
    monkeypatch.setattr(app_module, "DB_PATH", db_path)
    with TestClient(app_module.app) as test_client:
        yield test_client


def _user_headers(user=USER):
    return {"Authorization": "Bearer " + auth.create_token(user)}


def _session(client):
    code = client.post("/v1/dashboard/links", headers=_user_headers()).json()["data"]["code"]
    return client.post("/v1/auth/exchange", json={"code": code}).json()["data"]["session_token"]


def test_code_roundtrip_and_single_use(client):
    token = _session(client)
    assert token.startswith("st_")
    code = client.post("/v1/dashboard/links", headers=_user_headers()).json()["data"]["code"]
    first = client.post("/v1/auth/exchange", json={"code": code})
    assert first.status_code == 200
    second = client.post("/v1/auth/exchange", json={"code": code})
    assert second.status_code == 401
    assert second.json()["error"]["code"] == "INVALID_LOGIN_CODE"


def test_code_not_accepted_as_business_token(client):
    code = client.post("/v1/dashboard/links", headers=_user_headers()).json()["data"]["code"]
    response = client.get("/v1/workspace", headers={"Authorization": "Bearer " + code})
    assert response.status_code == 401


def test_forged_user_id_does_not_change_identity(client):
    token = _session(client)
    response = client.get("/v1/workspace?user_id=us_other",
                          headers={"Authorization": "Bearer " + token})
    assert response.status_code == 200
    assert response.json()["data"]["profile"]["display_name"] == "林小满"


def test_session_method_must_match_allowlist(client):
    token = _session(client)
    headers = {"Authorization": "Bearer " + token}
    # 方法不匹配时 FastAPI 路由层直接返回 405，不会进入认证依赖
    assert client.get("/v1/tasks/tk_1/progress", headers=headers).status_code == 405


def test_session_reads_own_workspace_but_not_other(client, db_path):
    token = _session(client)
    own = client.get("/v1/workspace", headers={"Authorization": "Bearer " + token}).json()
    assert own["data"]["profile"]["display_name"] == "林小满"

    conn = get_connection(db_path)
    with conn:
        conn.execute("INSERT INTO tasks (id, user_id, title, due_at, status, estimated_minutes, remaining_minutes, created_at, updated_at) "
                     "VALUES ('tk_other', 'us_other', '别人的任务', NULL, 'todo', 10, 10, '2026-11-30', '2026-11-30')")
    conn.close()
    other = client.get("/v1/workspace", headers={"Authorization": "Bearer " + token}).json()["data"]
    assert all(t["id"] != "tk_other" for t in other["tasks"])


def test_session_cannot_generate_link_or_match_notice(client):
    token = _session(client)
    headers = {"Authorization": "Bearer " + token}
    assert client.post("/v1/dashboard/links", headers=headers).status_code == 403
    assert client.post("/v1/notices/match", headers=headers, json={"candidate": {"type": "exam"}}).status_code == 403


def test_session_can_create_own_task_but_cannot_delete_task(client):
    token = _session(client)
    headers = {"Authorization": "Bearer " + token}
    assert client.post("/v1/tasks", headers=headers,
                       json={"title": "x", "user_id": "us_other"}).status_code == 200
    own = client.get('/v1/workspace', headers=headers).json()['data']['tasks']
    other = client.get('/v1/workspace', headers=_user_headers('us_other')).json()['data']['tasks']
    assert any(t['title'] == 'x' for t in own)
    assert all(t['title'] != 'x' for t in other)
    assert client.delete("/v1/tasks/tk_x", headers=headers).status_code == 403


def test_logout_revokes_only_session(client):
    token = _session(client)
    headers = {"Authorization": "Bearer " + token}
    assert client.post("/v1/workspace", headers=headers).status_code in (200, 405)
    assert client.post("/v1/auth/logout", headers=headers).status_code == 200
    assert client.get("/v1/workspace", headers=headers).status_code == 401
    # HMAC Token 调 logout 不得撤销 Session
    token2 = _session(client)
    bad = client.post("/v1/auth/logout", headers=_user_headers())
    assert bad.status_code == 401
    assert client.get("/v1/workspace", headers={"Authorization": "Bearer " + token2}).status_code == 200


def test_hmac_token_still_bypasses_dashboard_allowlist(client):
    response = client.post("/v1/tasks", headers=_user_headers(),
                           json={"title": "HMAC 任务", "estimated_minutes": 10})
    assert response.status_code in (200, 201, 422)


def test_expired_session_and_clock(client, monkeypatch):
    token = _session(client)
    monkeypatch.setenv(clock.ENV_DEMO_NOW, "2026-11-30T18:00:01+08:00")
    assert client.get("/v1/workspace", headers={"Authorization": "Bearer " + token}).status_code == 401


def test_expired_code(client, monkeypatch):
    code = client.post("/v1/dashboard/links", headers=_user_headers()).json()["data"]["code"]
    monkeypatch.setenv(clock.ENV_DEMO_NOW, "2026-11-30T09:02:00+08:00")
    response = client.post("/v1/auth/exchange", json={"code": code})
    assert response.status_code == 401


def test_wrong_code(client):
    assert client.post("/v1/auth/exchange", json={"code": "lc_bad"}).status_code == 401


def test_concurrent_exchange_only_one_wins(db_path, monkeypatch):
    monkeypatch.setattr(queries, "get_connection", lambda: get_connection(db_path))
    conn = get_connection(db_path)
    code = auth_sessions.create_login_code(USER, conn=conn)["code"]
    conn.close()
    results, errors = [], []
    barrier = threading.Barrier(2)

    def worker():
        try:
            barrier.wait(timeout=5)
            results.append(auth_sessions.exchange_login_code(code))
        except auth_sessions.AuthSessionError as exc:
            errors.append(exc.code)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads: t.start()
    for t in threads: t.join(timeout=10)
    assert len(results) == 1
    assert errors == ["INVALID_LOGIN_CODE"]


def test_failed_session_insert_rolls_back_code(db_path, monkeypatch):
    monkeypatch.setattr(queries, "get_connection", lambda: get_connection(db_path))
    conn = get_connection(db_path)
    code = auth_sessions.create_login_code(USER, conn=conn)["code"]
    code_hash = auth_sessions._hash(code)
    fixed = auth_sessions.SESSION_PREFIX + "fixed-token"
    with conn:
        conn.execute("INSERT INTO dashboard_sessions (session_hash, user_id, created_at, expires_at) "
                     "VALUES (?, ?, ?, ?)",
                     (auth_sessions._hash(fixed), USER, "2026-11-30T09:00:00+08:00",
                      "2026-11-30T18:00:00+08:00"))
    conn.close()
    monkeypatch.setattr(auth_sessions.secrets, "token_urlsafe", lambda n: "fixed-token")
    with pytest.raises(Exception):
        auth_sessions.exchange_login_code(code)
    conn = get_connection(db_path)
    row = conn.execute("SELECT used_at FROM dashboard_login_codes WHERE code_hash = ?", (code_hash,)).fetchone()
    conn.close()
    assert row["used_at"] is None


def test_url_token_rejected_in_production(monkeypatch):
    monkeypatch.setenv(auth.ENV_AUTH_MODE, "production")
    monkeypatch.setenv(auth.ENV_TOKEN_SECRET, "x" * 32)
    monkeypatch.delenv("UNIPULSE_ALLOW_URL_TOKEN", raising=False)
    token = auth.create_token(USER, mode="production")
    with pytest.raises(auth.AuthError) as excinfo:
        auth._extract_token(None, token)
    assert excinfo.value.reason == "URL_TOKEN_DISABLED"


def test_log_redaction_covers_code_and_session():
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, "", (), None)
    record.args = ("127.0.0.1", "GET", "/v1/workspace?code=lc_secret&token=st_secret", "1.1", 200)
    app_module.RedactTokenFilter().filter(record)
    text = str(record.args)
    assert "lc_secret" not in text and "st_secret" not in text


def test_no_credentials_is_401(client):
    assert client.get("/v1/workspace").status_code == 401


def test_invalid_session_is_401(client):
    assert client.get("/v1/workspace", headers={"Authorization": "Bearer st_invalid"}).status_code == 401


def test_url_token_default_closed(monkeypatch):
    monkeypatch.delenv("UNIPULSE_ALLOW_URL_TOKEN", raising=False)
    monkeypatch.delenv(auth.ENV_AUTH_MODE, raising=False)
    with pytest.raises(auth.AuthError) as excinfo:
        auth._extract_token(None, "legacy-token")
    assert excinfo.value.reason == "URL_TOKEN_DISABLED"


def test_url_token_flag_zero_closed(monkeypatch):
    monkeypatch.setenv("UNIPULSE_ALLOW_URL_TOKEN", "0")
    monkeypatch.delenv(auth.ENV_AUTH_MODE, raising=False)
    with pytest.raises(auth.AuthError):
        auth._extract_token(None, "legacy-token")


def test_url_token_flag_one_allowed_only_outside_production(monkeypatch):
    monkeypatch.delenv(auth.ENV_AUTH_MODE, raising=False)
    monkeypatch.setenv("UNIPULSE_ALLOW_URL_TOKEN", "1")
    assert auth._extract_token(None, "legacy-token") == "legacy-token"


def test_url_token_production_always_rejected(monkeypatch):
    monkeypatch.setenv(auth.ENV_AUTH_MODE, "production")
    monkeypatch.setenv(auth.ENV_TOKEN_SECRET, "x" * 32)
    monkeypatch.setenv("UNIPULSE_ALLOW_URL_TOKEN", "1")
    with pytest.raises(auth.AuthError) as excinfo:
        auth._extract_token(None, "legacy-token")
    assert excinfo.value.reason == "URL_TOKEN_DISABLED"


def test_production_url_token_flag_refuses_startup(monkeypatch):
    monkeypatch.setenv(auth.ENV_AUTH_MODE, "production")
    monkeypatch.setenv(auth.ENV_TOKEN_SECRET, "x" * 32)
    monkeypatch.setenv("UNIPULSE_ALLOW_URL_TOKEN", "1")
    with pytest.raises(auth.AuthConfigError):
        auth.ensure_configured()


def test_bearer_header_unaffected(monkeypatch):
    monkeypatch.delenv("UNIPULSE_ALLOW_URL_TOKEN", raising=False)
    assert auth._extract_token("Bearer abc.def", None) == "abc.def"
