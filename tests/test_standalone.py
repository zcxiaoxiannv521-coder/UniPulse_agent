"""Standalone operator setup, identity capture, and role isolation; no live WeCom."""
from contextlib import closing
from datetime import datetime, timezone, timedelta
import importlib.util
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

import pytest

from database.connection import get_connection
from scripts import standalone as runner


def test_prepare_preserves_keys_user_data_and_unbound_identity(tmp_path):
    state, db_path = tmp_path / "private", tmp_path / "test.db"
    first = runner.prepare(state, db_path)
    with closing(get_connection(db_path)) as db, db:
        db.execute("UPDATE users SET name='保留原名字' WHERE id=?", (runner.USER,))
    assert runner.prepare(state, db_path) == first
    with closing(get_connection(db_path)) as db:
        row = db.execute("SELECT name,wecom_userid FROM users WHERE id=?", (runner.USER,)).fetchone()
        assert tuple(row) == ("保留原名字", None)
    assert state.stat().st_mode & 0o777 == 0o700
    for name in ("service.json", "agent.env"):
        assert (state / name).stat().st_mode & 0o777 == 0o600


def test_web_does_not_inherit_agent_secrets_or_demo_shortcuts(tmp_path, monkeypatch):
    config = runner.prepare(tmp_path / "private", tmp_path / "test.db")
    for key in ("UNIPULSE_AGENT_SECRET", "UNIPULSE_TOKEN_SECRET", "UNIPULSE_API_TOKEN",
                "UNIPULSE_LOCAL_TEST", "WECHAT_BOT_SECRET", "DEEPSEEK_API_KEY", "UNRELATED_API_KEY"):
        monkeypatch.setenv(key, "test-private-value")
    web = runner.role_env("web", config)
    assert {k for k in web if k.startswith("UNIPULSE_")} == {"UNIPULSE_API_BASE"}
    assert not any(k.endswith(("_SECRET", "_API_KEY", "_TOKEN")) for k in web)
    backend = runner.role_env("backend", config)
    assert backend["UNIPULSE_AUTH_MODE"] == "production"
    assert backend["UNIPULSE_TIME_MODE"] == "real"
    assert "DEEPSEEK_API_KEY" not in backend


def test_token_is_private_and_valid_for_new_service(tmp_path, monkeypatch):
    from api.auth import decode_token
    config = runner.prepare(tmp_path / "private", tmp_path / "test.db")
    path = runner.issue_token(config, tmp_path / "private")
    assert path.stat().st_mode & 0o777 == 0o600
    monkeypatch.setenv("UNIPULSE_AUTH_MODE", "production")
    monkeypatch.setenv("UNIPULSE_TOKEN_SECRET", config["token_secret"])
    assert decode_token(path.read_text().strip()).user_id == runner.USER


def test_agent_uses_same_base_without_signing_secret(tmp_path, monkeypatch):
    state = tmp_path / "private"
    config = runner.prepare(state, tmp_path / "test.db")
    monkeypatch.setattr(runner, "STATE", state)
    runner.private_write(state / "agent.env", "WECHAT_BOT_ID=test-bot\nUNIPULSE_BASE_URL=https://wrong.invalid\nUNIPULSE_TOKEN_SECRET=bad\n")
    env = runner.role_env("agent", config)
    assert env["UNIPULSE_BASE_URL"] == runner.BASE
    assert env["UNIPULSE_DASHBOARD_BASE_URL"] == runner.WEB
    assert env["UNIPULSE_AGENT_SECRET"] == config["agent_secret"]
    assert "UNIPULSE_TOKEN_SECRET" not in env
    assert env["TASK_BACKEND"] == "http"
    assert env["AGENT_RUNTIME"] == "native"


def test_capture_requires_auth_private_sender_and_first_message(tmp_path, monkeypatch):
    agent_dir = runner.AGENT
    with patch.object(sys, "path", [str(agent_dir), *sys.path]):
        spec = importlib.util.spec_from_file_location("standalone_identity_capture", agent_dir / "identity_capture.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    target = tmp_path / "sender.json"
    monkeypatch.setenv("UNIPULSE_IDENTITY_CAPTURE", str(target))
    body = {"chattype": "single", "from": {"userid": "synthetic-unit-sender"}}
    assert not module.capture_sender(body, "test-bot", authenticated=False)
    assert not module.capture_sender({**body, "chattype": "group"}, "test-bot", authenticated=True)
    assert not target.exists()
    assert module.capture_sender(body, "test-bot", authenticated=True)
    assert not module.capture_sender(body, "other-bot", authenticated=True)
    assert target.stat().st_mode & 0o777 == 0o600
    assert json.loads(target.read_text())["bot_id"] == "test-bot"


def test_bind_checks_bot_age_and_existing_owner(tmp_path):
    state, db_path = tmp_path / "private", tmp_path / "test.db"
    runner.prepare(state, db_path)
    runner.private_write(state / "agent.env", "WECHAT_BOT_ID=test-bot\n")
    record = {"source": "authenticated_sdk_private_message", "bot_id": "other-bot",
              "sender_userid": "synthetic-unit-sender", "received_at": datetime.now(timezone.utc).isoformat()}
    runner.private_write(state / "sender.json", json.dumps(record))
    with pytest.raises(ValueError):
        runner.bind_sender(state, db_path)
    record["bot_id"] = "test-bot"
    record["received_at"] = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    runner.private_write(state / "sender.json", json.dumps(record))
    with pytest.raises(ValueError):
        runner.bind_sender(state, db_path)
    record["received_at"] = datetime.now(timezone.utc).isoformat()
    runner.private_write(state / "sender.json", json.dumps(record))
    runner.bind_sender(state, db_path)
    runner.bind_sender(state, db_path)
    with closing(get_connection(db_path)) as db, db:
        db.execute("INSERT INTO users(id,name,wecom_userid) VALUES('other','其他','occupied')")
    record["sender_userid"] = "occupied"
    runner.private_write(state / "sender.json", json.dumps(record))
    with pytest.raises(ValueError):
        runner.bind_sender(state, db_path)
    with closing(get_connection(db_path)) as db:
        assert db.execute("SELECT wecom_userid FROM users WHERE id=?", (runner.USER,)).fetchone()[0] == "synthetic-unit-sender"


def test_duplicate_agent_launch_is_blocked_until_old_process_releases_lock(tmp_path):
    first = runner.acquire_agent_lock('synthetic-bot', tmp_path)
    try:
        with pytest.raises(runner.OperatorError):
            runner.acquire_agent_lock('synthetic-bot', tmp_path)
        other = runner.acquire_agent_lock('another-bot', tmp_path)
        os.close(other)
    finally:
        os.close(first)
    next_launch = runner.acquire_agent_lock('synthetic-bot', tmp_path)
    os.close(next_launch)
