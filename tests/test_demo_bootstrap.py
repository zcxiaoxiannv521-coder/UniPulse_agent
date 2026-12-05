"""演示初始化：默认关闭、空库初始化、已存在数据拒绝覆盖。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from database.connection import get_connection, init_db
from demo import seed as seed_module
from services import demo_bootstrap


def _counts(path):
    conn = get_connection(path)
    try:
        return {
            table: conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
            for table in ("users", "exams", "tasks", "plans", "class_sessions", "courses")
        }
    finally:
        conn.close()


def _binding(path, user_id="us_demo_a"):
    conn = get_connection(path)
    try:
        row = conn.execute("SELECT wecom_userid FROM users WHERE id = ?", (user_id,)).fetchone()
        return row["wecom_userid"] if row else None
    finally:
        conn.close()


def test_disabled_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv(demo_bootstrap.ENV_ENABLED, raising=False)
    monkeypatch.delenv(demo_bootstrap.ENV_WECOM_USERID, raising=False)
    path = tmp_path / "empty.db"
    init_db(path)
    result = demo_bootstrap.bootstrap_demo_data(path)
    assert result["status"] == "disabled"
    assert _counts(path)["users"] == 0


def test_empty_database_initializes_demo_data_and_binding(tmp_path, monkeypatch):
    monkeypatch.setenv(demo_bootstrap.ENV_ENABLED, "1")
    monkeypatch.setenv(demo_bootstrap.ENV_WECOM_USERID, "wx_bootstrap_test")
    path = tmp_path / "demo.db"
    result = demo_bootstrap.bootstrap_demo_data(path)
    assert result["status"] == "initialized"
    assert _binding(path) == "wx_bootstrap_test"
    counts = _counts(path)
    assert counts["users"] == 1
    assert counts["exams"] >= 1
    assert counts["tasks"] >= 1
    assert counts["plans"] >= 1


def test_repeat_call_does_not_duplicate(tmp_path, monkeypatch):
    monkeypatch.setenv(demo_bootstrap.ENV_ENABLED, "1")
    monkeypatch.setenv(demo_bootstrap.ENV_WECOM_USERID, "wx_bootstrap_test")
    path = tmp_path / "demo.db"
    first = demo_bootstrap.bootstrap_demo_data(path)
    before = _counts(path)
    second = demo_bootstrap.bootstrap_demo_data(path)
    assert first["status"] == "initialized"
    assert second["status"] == "skipped"
    assert _counts(path) == before


def test_existing_user_is_not_overwritten(tmp_path, monkeypatch):
    monkeypatch.setenv(demo_bootstrap.ENV_ENABLED, "1")
    monkeypatch.setenv(demo_bootstrap.ENV_WECOM_USERID, "wx_bootstrap_test")
    path = tmp_path / "existing.db"
    init_db(path)
    conn = get_connection(path)
    with conn:
        conn.execute("INSERT INTO users (id, name) VALUES ('us_real', '真实用户')")
    conn.close()
    result = demo_bootstrap.bootstrap_demo_data(path)
    assert result["status"] == "skipped"
    assert _counts(path)["users"] == 1
    assert _binding(path, "us_demo_a") is None


def test_existing_binding_is_not_replaced(tmp_path, monkeypatch):
    monkeypatch.setenv(demo_bootstrap.ENV_ENABLED, "1")
    monkeypatch.setenv(demo_bootstrap.ENV_WECOM_USERID, "wx_new")
    path = tmp_path / "bound.db"
    init_db(path)
    conn = get_connection(path)
    with conn:
        seed_module.seed(conn)
    conn.close()
    from scripts import bind_wecom
    from contextlib import redirect_stdout
    import io
    with redirect_stdout(io.StringIO()):
        assert bind_wecom._bind(path, "wx_old", "us_demo_a") == 0
    result = demo_bootstrap.bootstrap_demo_data(path)
    assert result["status"] == "skipped"
    assert _binding(path) == "wx_old"


def test_missing_wecom_userid_fails(tmp_path, monkeypatch):
    monkeypatch.setenv(demo_bootstrap.ENV_ENABLED, "1")
    monkeypatch.delenv(demo_bootstrap.ENV_WECOM_USERID, raising=False)
    path = tmp_path / "missing.db"
    init_db(path)
    with pytest.raises(demo_bootstrap.DemoBootstrapError):
        demo_bootstrap.bootstrap_demo_data(path)
    assert _counts(path)["users"] == 0


def test_seed_failure_is_not_success(tmp_path, monkeypatch):
    monkeypatch.setenv(demo_bootstrap.ENV_ENABLED, "1")
    monkeypatch.setenv(demo_bootstrap.ENV_WECOM_USERID, "wx_bootstrap_test")
    path = tmp_path / "fail.db"

    def fail(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(demo_bootstrap.demo_seed, "seed", fail)
    with pytest.raises(demo_bootstrap.DemoBootstrapError):
        demo_bootstrap.bootstrap_demo_data(path)
    assert _counts(path)["users"] == 0


def test_seed_success_binding_failure_recovers(tmp_path, monkeypatch):
    monkeypatch.setenv(demo_bootstrap.ENV_ENABLED, "1")
    monkeypatch.setenv(demo_bootstrap.ENV_WECOM_USERID, "wx_bootstrap_test")
    path = tmp_path / "recover.db"
    calls = {"n": 0}
    real_bind = demo_bootstrap.bind_wecom._bind

    def flaky_bind(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("bind boom")
        return real_bind(*args, **kwargs)

    monkeypatch.setattr(demo_bootstrap.bind_wecom, "_bind", flaky_bind)
    with pytest.raises(demo_bootstrap.DemoBootstrapError):
        demo_bootstrap.bootstrap_demo_data(path)
    assert _counts(path)["users"] == 1
    result = demo_bootstrap.bootstrap_demo_data(path)
    assert result["status"] == "initialized"
    assert _binding(path) == "wx_bootstrap_test"


def test_other_business_table_prevents_initialization(tmp_path, monkeypatch):
    monkeypatch.setenv(demo_bootstrap.ENV_ENABLED, "1")
    monkeypatch.setenv(demo_bootstrap.ENV_WECOM_USERID, "wx_bootstrap_test")
    path = tmp_path / "data.db"
    init_db(path)
    conn = get_connection(path)
    with conn:
        conn.execute("INSERT INTO users (id, name) VALUES ('us_existing', '已有用户')")
        conn.execute("INSERT INTO courses (id, user_id, name) VALUES ('cr_1', 'us_existing', '已有课程')")
    conn.close()
    result = demo_bootstrap.bootstrap_demo_data(path)
    assert result["status"] == "skipped"
    assert _counts(path)["users"] == 1
    assert _counts(path)["courses"] == 1


def test_failure_releases_lock(tmp_path, monkeypatch):
    monkeypatch.setenv(demo_bootstrap.ENV_ENABLED, "1")
    monkeypatch.setenv(demo_bootstrap.ENV_WECOM_USERID, "wx_bootstrap_test")
    path = tmp_path / "lock.db"
    real_seed = demo_bootstrap.demo_seed.seed
    monkeypatch.setattr(demo_bootstrap.demo_seed, "seed", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(demo_bootstrap.DemoBootstrapError):
        demo_bootstrap.bootstrap_demo_data(path)
    monkeypatch.setattr(demo_bootstrap.demo_seed, "seed", real_seed)
    result = demo_bootstrap.bootstrap_demo_data(path)
    assert result["status"] == "initialized"


def test_concurrent_start_only_initializes_once(tmp_path, monkeypatch):
    import threading
    monkeypatch.setenv(demo_bootstrap.ENV_ENABLED, "1")
    monkeypatch.setenv(demo_bootstrap.ENV_WECOM_USERID, "wx_bootstrap_test")
    path = tmp_path / "race.db"
    results, errors = [], []
    barrier = threading.Barrier(2)

    def worker():
        try:
            barrier.wait(timeout=5)
            results.append(demo_bootstrap.bootstrap_demo_data(path)["status"])
        except Exception as exc:
            errors.append(type(exc).__name__)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads: t.start()
    for t in threads: t.join(timeout=15)
    assert _counts(path)["users"] == 1
    assert results.count("initialized") == 1
    assert all(value in {"skipped"} for value in results[1:]) or errors


def test_production_auth_does_not_enable_bootstrap(tmp_path, monkeypatch):
    monkeypatch.setenv("UNIPULSE_AUTH_MODE", "production")
    monkeypatch.delenv(demo_bootstrap.ENV_ENABLED, raising=False)
    path = tmp_path / "prod.db"
    init_db(path)
    result = demo_bootstrap.bootstrap_demo_data(path)
    assert result["status"] == "disabled"
    assert _counts(path)["users"] == 0


def test_unknown_state_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv(demo_bootstrap.ENV_ENABLED, "1")
    monkeypatch.setenv(demo_bootstrap.ENV_WECOM_USERID, "wx_bootstrap_test")
    path = tmp_path / "corrupt.db"
    init_db(path)
    monkeypatch.setattr(
        demo_bootstrap, "_state",
        lambda conn: {"status": "corrupt", "wecom_hash": "x"},
    )
    with pytest.raises(demo_bootstrap.DemoBootstrapError):
        demo_bootstrap.bootstrap_demo_data(path)
    assert _counts(path)["users"] == 0


def test_real_multiprocess_start_initializes_once(tmp_path, monkeypatch):
    monkeypatch.setenv(demo_bootstrap.ENV_ENABLED, "1")
    monkeypatch.setenv(demo_bootstrap.ENV_WECOM_USERID, "wx_bootstrap_test")
    path = tmp_path / "multi.db"
    root = Path(__file__).resolve().parents[1]
    code = (
        "import json,sys\n"
        "from services.demo_bootstrap import bootstrap_demo_data\n"
        "try:\n"
        "    print('OK:'+json.dumps(bootstrap_demo_data(sys.argv[1])))\n"
        "except Exception as e:\n"
        "    print('ERR:'+type(e).__name__+':'+str(e))\n"
    )
    env = dict(os.environ)
    env.update({
        "UNIPULSE_DEMO_BOOTSTRAP_ENABLED": "1",
        "UNIPULSE_DEMO_WECOM_USERID": "wx_bootstrap_test",
        "PYTHONPATH": str(root),
        "PYTHONIOENCODING": "utf-8",
    })
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(path)],
            cwd=str(root), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
        )
        for _ in range(3)
    ]
    outputs = [p.communicate(timeout=30)[0].strip() for p in processes]
    assert all(p.returncode == 0 for p in processes), outputs
    ok_lines = [line for line in outputs if line.startswith("OK:")]
    err_lines = [line for line in outputs if line.startswith("ERR:")]
    statuses = [json.loads(line[3:])["status"] for line in ok_lines]
    assert statuses.count("initialized") == 1
    assert all(status in {"initialized", "skipped"} for status in statuses)
    # 非阻塞锁竞争时，未拿到锁的进程会打印 DemoBootstrapError，而不是部分成功
    assert all("DemoBootstrapError" in line for line in err_lines)
    assert len(ok_lines) + len(err_lines) == 3
    assert _counts(path)["users"] == 1
    assert _binding(path) == "wx_bootstrap_test"
    conn = get_connection(path)
    try:
        state = conn.execute("SELECT status FROM demo_bootstrap_state WHERE id='demo'").fetchone()
    finally:
        conn.close()
    assert state["status"] == "complete"
