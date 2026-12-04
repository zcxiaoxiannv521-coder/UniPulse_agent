"""C 端一次性 code 兑换与 Session 生命周期测试。"""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from web.client import ClientError, accept_access_link
from web.client import initial_workspace


APP = Path(__file__).resolve().parents[2] / "web/app.py"


def _state():
    state = initial_workspace()
    state["generated_at"] = "2026-11-30T09:00:00+08:00"
    return state


def test_accept_link_exchanges_code_and_clears_it():
    class Query(dict):
        def get_all(self, key):
            return [self[key]]
    session, query = {}, Query(code="lc_test")
    with patch("web.client.exchange_login_code", return_value="st_session") as exchange:
        assert accept_access_link(session, query, "http://127.0.0.1:8000") is True
    exchange.assert_called_once_with("http://127.0.0.1:8000", "lc_test")
    assert session["api_token"] == "st_session"
    assert "code" not in query


def test_old_token_url_is_rejected():
    class Query(dict):
        def get_all(self, key):
            return [self[key]]
    query = Query(token="legacy")
    try:
        accept_access_link({}, query, "http://127.0.0.1:8000")
    except ClientError as exc:
        assert "旧的登录链接" in str(exc)
    else:
        raise AssertionError("旧 token 链接必须被拒绝")
    assert "token" not in query


def test_rerun_does_not_exchange_code_twice():
    with patch.dict(os.environ, {"UNIPULSE_API_BASE": "http://127.0.0.1:8000"}), \
         patch("web.client.exchange_login_code", return_value="st_once") as exchange, \
         patch("web.client.ApiClient.snapshot", return_value=_state()):
        app = AppTest.from_file(APP, default_timeout=45)
        app.query_params["code"] = "lc_once"
        app.run()
        app.run()
        assert exchange.call_count == 1
        assert app.session_state["api_token"] == "st_once"
        assert "code" not in app.query_params


def test_403_does_not_clear_valid_session():
    from web.client import ClientError
    with patch.dict(os.environ, {"UNIPULSE_API_BASE": "http://127.0.0.1:8000"}), \
         patch("web.client.ApiClient.snapshot", side_effect=ClientError("没有权限", status=403)):
        app = AppTest.from_file(APP, default_timeout=45)
        app.session_state["api_token"] = "st_valid"
        app.run()
        assert "api_token" in app.session_state
        assert any("没有访问该功能的权限" in e.value for e in app.error)


def test_logout_failure_still_clears_local_session():
    with patch.dict(os.environ, {"UNIPULSE_API_BASE": "http://127.0.0.1:8000"}), \
         patch("web.client.ApiClient.snapshot", return_value=_state()), \
         patch("web.client.ApiClient.logout", side_effect=ClientError("网络失败")):
        app = AppTest.from_file(APP.parent / "tests/fixtures/workspace_app.py", default_timeout=45)
        app.session_state["api_token"] = "st_valid"
        app.run()
        next(b for b in app.button if b.label == "退出登录").click().run()
        assert "api_token" not in app.session_state
        assert any("未能确认" in e.value for e in app.error)
