"""Agent 身份换取接口、绑定 CLI 与短期 Token 测试。"""

from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from api import auth
from database.connection import get_connection, init_db
from demo import seed as seed_module
from scripts import bind_wecom
from services import clock, preview as preview_module, queries, scheduler as scheduler_module

AGENT_SECRET = "agent-secret-" + "x" * 32
WECOM_A = "wx_demo_a"
WECOM_B = "wx_other"


@pytest.fixture()
def db_path(tmp_path, monkeypatch):
    monkeypatch.setenv(clock.ENV_TIME_MODE, "demo")
    monkeypatch.setenv(clock.ENV_DEMO_NOW, "2026-11-30T09:00:00+08:00")
    monkeypatch.delenv(auth.ENV_AUTH_MODE, raising=False)
    monkeypatch.delenv(auth.ENV_TOKEN_SECRET, raising=False)
    monkeypatch.setenv(auth.ENV_AGENT_SECRET, AGENT_SECRET)

    path = tmp_path / "identity.db"
    init_db(path)
    conn = get_connection(path)
    seed_module.seed(conn)
    with conn:
        conn.execute(
            "INSERT INTO users (id, name, wecom_userid) VALUES ('us_other', '别人', ?)",
            (WECOM_B,),
        )
        conn.execute(
            "UPDATE users SET wecom_userid = ? WHERE id = ?",
            (WECOM_A, seed_module.DEMO_USER_ID),
        )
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
        yield test_client


def _agent_headers(secret=AGENT_SECRET):
    return {"X-Agent-Secret": secret}


# ---------------------------------------------------------------- 密钥校验
def test_agent_secret_helpers(monkeypatch):
    monkeypatch.setenv(auth.ENV_AGENT_SECRET, AGENT_SECRET)
    auth.verify_agent_secret(AGENT_SECRET)          # 不抛异常

    with pytest.raises(auth.AgentAuthError) as excinfo:
        auth.verify_agent_secret("wrong" * 10)
    assert excinfo.value.code == "INVALID_AGENT_SECRET"

    with pytest.raises(auth.AgentAuthError):
        auth.verify_agent_secret(None)

    monkeypatch.delenv(auth.ENV_AGENT_SECRET)
    with pytest.raises(auth.AgentAuthError) as excinfo:
        auth.verify_agent_secret(AGENT_SECRET)
    assert excinfo.value.code == "AGENT_SECRET_NOT_CONFIGURED"

    monkeypatch.setenv(auth.ENV_AGENT_SECRET, "short")
    with pytest.raises(auth.AgentAuthError) as excinfo:
        auth.verify_agent_secret("short")
    assert excinfo.value.code == "AGENT_SECRET_NOT_CONFIGURED"


# ---------------------------------------------------------------- HTTP 正常链路
def test_identity_issues_short_token(client):
    resp = client.post(
        "/v1/agent/identity", json={"wecom_userid": WECOM_A}, headers=_agent_headers()
    )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["user_id"] == seed_module.DEMO_USER_ID
    assert data["expires_in"] == 900

    identity = auth.decode_token(data["token"])
    assert identity.user_id == seed_module.DEMO_USER_ID
    assert identity.mode == "demo"
    assert identity.expires_at - identity.issued_at == 900


def test_issued_token_can_read_workspace(client):
    token = client.post(
        "/v1/agent/identity", json={"wecom_userid": WECOM_A}, headers=_agent_headers()
    ).json()["data"]["token"]

    workspace = client.get(
        "/v1/workspace", headers={"Authorization": "Bearer " + token}
    ).json()["data"]
    assert workspace["profile"]["display_name"] == "林小满"


def test_issued_token_can_create_and_delete_task(client):
    token = client.post(
        "/v1/agent/identity", json={"wecom_userid": WECOM_A}, headers=_agent_headers()
    ).json()["data"]["token"]
    headers = {"Authorization": "Bearer " + token}

    created = client.post(
        "/v1/tasks", json={"title": "企微身份创建的任务", "source": "wecom"},
        headers=headers,
    ).json()["data"]["task"]

    workspace = client.get("/v1/workspace", headers=headers).json()["data"]
    assert any(t["id"] == created["id"] for t in workspace["tasks"])

    assert client.delete(f"/v1/tasks/{created['id']}", headers=headers).status_code == 200
    workspace = client.get("/v1/workspace", headers=headers).json()["data"]
    assert all(t["id"] != created["id"] for t in workspace["tasks"])


def test_body_user_id_is_ignored(client):
    resp = client.post(
        "/v1/agent/identity",
        json={"wecom_userid": WECOM_A, "user_id": "us_other"},
        headers=_agent_headers(),
    )

    assert resp.json()["data"]["user_id"] == seed_module.DEMO_USER_ID


def test_two_users_are_isolated(client):
    token = client.post(
        "/v1/agent/identity", json={"wecom_userid": WECOM_B}, headers=_agent_headers()
    ).json()["data"]["token"]

    workspace = client.get(
        "/v1/workspace", headers={"Authorization": "Bearer " + token}
    ).json()["data"]
    assert workspace["profile"]["display_name"] == "别人"
    assert workspace["tasks"] == []
    assert workspace["events"] == []


# ---------------------------------------------------------------- HTTP 失败分支
def test_wrong_or_missing_secret(client):
    assert client.post(
        "/v1/agent/identity", json={"wecom_userid": WECOM_A},
        headers=_agent_headers("wrong-secret"),
    ).status_code == 401
    assert client.post(
        "/v1/agent/identity", json={"wecom_userid": WECOM_A}
    ).status_code == 401

    body = client.post(
        "/v1/agent/identity", json={"wecom_userid": WECOM_A}
    ).json()
    assert body["error"]["code"] == "INVALID_AGENT_SECRET"


def test_unconfigured_or_short_secret(client, monkeypatch):
    monkeypatch.delenv(auth.ENV_AGENT_SECRET)
    resp = client.post(
        "/v1/agent/identity", json={"wecom_userid": WECOM_A},
        headers=_agent_headers(),
    )
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "AGENT_SECRET_NOT_CONFIGURED"

    monkeypatch.setenv(auth.ENV_AGENT_SECRET, "short")
    resp = client.post(
        "/v1/agent/identity", json={"wecom_userid": WECOM_A},
        headers=_agent_headers("short"),
    )
    assert resp.status_code == 503


def test_production_mode_never_uses_default_secret(client, monkeypatch):
    monkeypatch.setenv(auth.ENV_AUTH_MODE, "production")
    monkeypatch.setenv(auth.ENV_TOKEN_SECRET, "t" * 40)
    monkeypatch.delenv(auth.ENV_AGENT_SECRET)

    resp = client.post(
        "/v1/agent/identity", json={"wecom_userid": WECOM_A},
        headers=_agent_headers(),
    )
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "AGENT_SECRET_NOT_CONFIGURED"


def test_production_token_mode(client, monkeypatch):
    monkeypatch.setenv(auth.ENV_AUTH_MODE, "production")
    monkeypatch.setenv(auth.ENV_TOKEN_SECRET, "t" * 40)

    data = client.post(
        "/v1/agent/identity", json={"wecom_userid": WECOM_A}, headers=_agent_headers()
    ).json()["data"]

    identity = auth.decode_token(data["token"], mode="production")
    assert identity.mode == "production"
    assert identity.user_id == seed_module.DEMO_USER_ID


def test_unbound_wecom(client):
    resp = client.post(
        "/v1/agent/identity", json={"wecom_userid": "wx_nobody"},
        headers=_agent_headers(),
    )
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "USER_NOT_BOUND"


def test_expired_agent_token_rejected(client):
    old = auth.create_token(
        seed_module.DEMO_USER_ID, ttl_minutes=15, now=time.time() - 20 * 60
    )
    resp = client.get("/v1/workspace", headers={"Authorization": "Bearer " + old})
    assert resp.status_code == 401


def test_empty_wecom_userid(client):
    resp = client.post(
        "/v1/agent/identity", json={"wecom_userid": "   "}, headers=_agent_headers()
    )
    assert resp.status_code == 422


# ---------------------------------------------------------------- 绑定 CLI
def _cli_db(tmp_path):
    path = tmp_path / "cli.db"
    init_db(path)
    conn = get_connection(path)
    with conn:
        conn.execute("INSERT INTO users (id, name) VALUES ('us_a', 'A')")
        conn.execute("INSERT INTO users (id, name) VALUES ('us_b', 'B')")
    conn.close()
    return path


def test_cli_bind_and_idempotent(tmp_path, capsys):
    path = _cli_db(tmp_path)

    assert bind_wecom.main(
        ["--wecom-userid", "wx_a", "--user-id", "us_a", "--db", str(path)]
    ) == 0
    assert bind_wecom.main(
        ["--wecom-userid", "wx_a", "--user-id", "us_a", "--db", str(path)]
    ) == 0

    conn = get_connection(path)
    try:
        assert conn.execute(
            "SELECT wecom_userid FROM users WHERE id = 'us_a'"
        ).fetchone()[0] == "wx_a"
    finally:
        conn.close()


def test_cli_rejects_conflicts(tmp_path):
    path = _cli_db(tmp_path)
    bind_wecom.main(["--wecom-userid", "wx_a", "--user-id", "us_a", "--db", str(path)])

    # 同一企微换绑到另一个用户
    assert bind_wecom.main(
        ["--wecom-userid", "wx_a", "--user-id", "us_b", "--db", str(path)]
    ) == 2
    # 同一用户换绑另一个企微
    assert bind_wecom.main(
        ["--wecom-userid", "wx_b", "--user-id", "us_a", "--db", str(path)]
    ) == 2
    # 用户不存在
    assert bind_wecom.main(
        ["--wecom-userid", "wx_c", "--user-id", "us_missing", "--db", str(path)]
    ) == 2


def test_cli_unbind(tmp_path):
    path = _cli_db(tmp_path)
    bind_wecom.main(["--wecom-userid", "wx_a", "--user-id", "us_a", "--db", str(path)])

    assert bind_wecom.main(["--unbind", "--wecom-userid", "wx_a", "--db", str(path)]) == 0
    conn = get_connection(path)
    try:
        assert conn.execute(
            "SELECT wecom_userid FROM users WHERE id = 'us_a'"
        ).fetchone()[0] is None
    finally:
        conn.close()

    # 绑定后可再绑到其他人
    assert bind_wecom.main(
        ["--wecom-userid", "wx_a", "--user-id", "us_b", "--db", str(path)]
    ) == 0


def test_cli_does_not_leak_secrets(tmp_path, capsys):
    path = _cli_db(tmp_path)
    bind_wecom.main(["--wecom-userid", "wx_a", "--user-id", "us_a", "--db", str(path)])
    output = capsys.readouterr().out

    assert AGENT_SECRET not in output
    assert "Token" not in output
    assert "secret" not in output.lower()
