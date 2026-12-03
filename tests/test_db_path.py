"""数据库路径环境变量与幂等初始化测试（只使用临时目录）。"""
from __future__ import annotations

from database.connection import DATA_DIR, get_connection, init_db, resolve_db_path


def test_default_path_unchanged(monkeypatch):
    monkeypatch.delenv("UNIPULSE_DB_PATH", raising=False)
    monkeypatch.delenv("UNIPULSE_DATA_DIR", raising=False)
    assert resolve_db_path() == (DATA_DIR / "unipulse.db").resolve()


def test_data_dir_env(monkeypatch, tmp_path):
    monkeypatch.delenv("UNIPULSE_DB_PATH", raising=False)
    monkeypatch.setenv("UNIPULSE_DATA_DIR", str(tmp_path / "data"))
    assert resolve_db_path() == (tmp_path / "data" / "unipulse.db").resolve()


def test_db_path_env_wins(monkeypatch, tmp_path):
    monkeypatch.setenv("UNIPULSE_DATA_DIR", str(tmp_path / "ignored"))
    target = tmp_path / "disk" / "custom.db"
    monkeypatch.setenv("UNIPULSE_DB_PATH", str(target))
    assert resolve_db_path() == target.resolve()


def test_parent_directory_created(monkeypatch, tmp_path):
    target = tmp_path / "nested" / "dir" / "x.db"
    monkeypatch.setenv("UNIPULSE_DB_PATH", str(target))
    conn = get_connection()
    try:
        assert target.parent.is_dir()
    finally:
        conn.close()


def test_init_db_preserves_existing_data(monkeypatch, tmp_path):
    target = tmp_path / "persist" / "unipulse.db"
    monkeypatch.setenv("UNIPULSE_DB_PATH", str(target))
    init_db()
    conn = get_connection()
    try:
        with conn:
            conn.execute("INSERT INTO users (id, name) VALUES ('u1', '测试用户')")
    finally:
        conn.close()

    init_db()

    conn = get_connection()
    try:
        row = conn.execute("SELECT name FROM users WHERE id = 'u1'").fetchone()
        assert row is not None and row["name"] == "测试用户"
    finally:
        conn.close()
