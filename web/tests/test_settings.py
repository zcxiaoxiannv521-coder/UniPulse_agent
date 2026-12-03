"""配置读取：环境变量优先，缺少配置时安全降级。"""
from unittest.mock import patch

import streamlit as st

from web.settings import get_api_base, get_setting, local_test_token


def test_env_wins(monkeypatch):
    monkeypatch.setenv("UNIPULSE_API_BASE", "https://api.example.test")
    assert get_api_base() == "https://api.example.test"


def test_missing_is_empty(monkeypatch):
    monkeypatch.delenv("UNIPULSE_API_BASE", raising=False)
    assert get_api_base() == ""
    assert get_setting("NOT_A_REAL_SETTING", "fallback") == "fallback"


def test_local_test_token_requires_explicit_env(monkeypatch):
    monkeypatch.delenv("UNIPULSE_LOCAL_TEST", raising=False)
    monkeypatch.setenv("UNIPULSE_API_TOKEN", "secret-token")
    assert local_test_token() == ""


def test_local_test_token_reads_env_when_enabled(monkeypatch):
    monkeypatch.setenv("UNIPULSE_LOCAL_TEST", "1")
    monkeypatch.setenv("UNIPULSE_API_TOKEN", "local-token")
    assert local_test_token() == "local-token"


def test_secrets_fallback(monkeypatch):
    monkeypatch.delenv("UNIPULSE_API_BASE", raising=False)
    with patch.object(st, "secrets", {"UNIPULSE_API_BASE": "https://secret.example"}, create=True):
        assert get_api_base() == "https://secret.example"


def test_env_wins_over_secrets(monkeypatch):
    monkeypatch.setenv("UNIPULSE_API_BASE", "https://env.example")
    with patch.object(st, "secrets", {"UNIPULSE_API_BASE": "https://secret.example"}, create=True):
        assert get_api_base() == "https://env.example"
