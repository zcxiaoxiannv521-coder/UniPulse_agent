"""统一读取部署配置：环境变量优先，其次 Streamlit Secrets。

- 不读取、不写回 Secret 的值到日志或页面；
- 缺少 Secrets 时安全返回默认值，不让应用启动失败；
- UNIPULSE_API_TOKEN / UNIPULSE_LOCAL_TEST 故意只从环境变量读取，
  避免 Streamlit Cloud 的 Secrets 让所有访客共享一个身份。
"""
from __future__ import annotations

import os


def get_setting(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    if value is not None and str(value).strip():
        return str(value).strip()
    try:
        import streamlit as st

        secrets = getattr(st, "secrets", None)
        if secrets is not None:
            try:
                secret = secrets.get(name)
            except Exception:
                secret = None
            if isinstance(secret, str) and secret.strip():
                return secret.strip()
            if isinstance(secret, (int, float)):
                return str(secret)
    except Exception:
        pass
    return default


def get_api_base() -> str:
    return get_setting("UNIPULSE_API_BASE", "")


def local_test_token() -> str:
    """仅本地测试可通过环境变量注入 Token；Secrets 不参与，避免公开共享身份。"""
    if os.getenv("UNIPULSE_LOCAL_TEST") == "1":
        return (os.getenv("UNIPULSE_API_TOKEN") or "").strip()
    return ""
