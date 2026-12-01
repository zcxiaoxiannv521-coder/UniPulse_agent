"""真实 TCP/HTTP 联调：真实解析器、临时数据库，不是 TestClient。"""
from pathlib import Path
import socket
import threading
import time

import pytest
import uvicorn

from api import app as app_module, auth
from database.connection import get_connection, init_db
from demo.seed import seed
from services import queries, preview, scheduler
from web.client import ApiClient, ClientError

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def live_backend(tmp_path, monkeypatch):
    monkeypatch.setenv("UNIPULSE_TIME_MODE","demo")
    monkeypatch.setenv("UNIPULSE_DEMO_NOW","2026-11-30T09:00:00+08:00")
    monkeypatch.setenv("UNIPULSE_AUTH_MODE","demo")
    db = tmp_path / "real_http.db"
    init_db(db)
    conn = get_connection(db)
    seed(conn)
    with conn:
        conn.execute("INSERT INTO users (id,name) VALUES ('us_other','脱敏用户乙')")
    conn.close()
    for module in (queries,preview,scheduler):
        monkeypatch.setattr(module,"get_connection",lambda:get_connection(db))
    monkeypatch.setattr(app_module,"init_db",lambda:db)
    monkeypatch.setattr(app_module,"DB_PATH",db)
    sock = socket.socket()
    sock.bind(("127.0.0.1",0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app_module.app,log_level="error",access_log=False))
    thread = threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(.02)
        assert server.started
        yield (ApiClient(f"http://127.0.0.1:{port}",auth.create_token("us_demo_a")),
               ApiClient(f"http://127.0.0.1:{port}",auth.create_token("us_other")),db)
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        sock.close()


def test_real_http_upload_preview_confirm_query_workspace_and_isolation(live_backend):
    a,b,db = live_backend
    raw = (ROOT/"demo/timetable_samples/sample_2026_fall.doc").read_bytes()
    before = a.snapshot()
    draft = a.preview_timetable("脱敏课表.doc",raw,"2026-09-07")
    assert draft["summary"]["total_sessions"] == 20 and draft["summary"]["unique_courses"] == 2
    assert len(a.snapshot()["classes"]) == len(before["classes"])
    with pytest.raises(ClientError) as denied:
        b.get_timetable(draft["preview_id"])
    assert denied.value.code == "TIMETABLE_NOT_FOUND"
    with pytest.raises(ClientError):
        b.confirm_timetable(draft["preview_id"])
    result = a.confirm_timetable(draft["preview_id"])
    assert (result["created_count"],result["skipped_count"]) == (20,0)
    updated = a.snapshot()
    assert len(updated["classes"]) == len(before["classes"])+20
    assert any(c["teacher"] for c in updated["classes"] if c["course"] == "数据结构")
    repeated = a.confirm_timetable(draft["preview_id"])
    assert repeated["duplicate"] and len(a.snapshot()["classes"]) == len(updated["classes"])
    assert a.get_timetable(draft["preview_id"])["status"] == "applied"
    duplicate = a.preview_timetable("重复课表.doc",raw,"2026-09-07")
    assert duplicate["summary"]["duplicate_count"] == 20
    assert a.confirm_timetable(duplicate["preview_id"])["created_count"] == 0
    expired = a.preview_timetable("过期课表.doc",raw,"2026-09-07")
    conn = get_connection(db)
    with conn:
        conn.execute("UPDATE timetable_imports SET expires_at='2026-11-01T00:00:00+08:00' WHERE id=?",(expired["preview_id"],))
    conn.close()
    assert a.get_timetable(expired["preview_id"])["status"] == "expired"
    with pytest.raises(ClientError) as error:
        a.confirm_timetable(expired["preview_id"])
    assert error.value.code == "TIMETABLE_EXPIRED"


def test_real_http_conflict_appearing_after_preview_never_claims_success(live_backend):
    from web.timetable import bind_session, queue, execute
    a,b,db = live_backend
    raw = (ROOT/"demo/timetable_samples/sample_2026_fall.doc").read_bytes()
    draft = a.preview_timetable("脱敏课表.doc",raw,"2026-09-07")
    row = draft["rows"][0]
    a.add_class({"course":"冲突课程","location":"教室乙","start_at":row["start_at"],"end_at":row["end_at"]},a.snapshot()["version"])
    before = len(a.snapshot()["classes"])
    state = bind_session({},a)
    state.update(preview=draft,checked=True)
    queue(state,"confirm")
    execute(state,a)
    assert state["result"] is None and state["unknown"]
    assert len(a.snapshot()["classes"]) == before
    assert "成功结果" in state["error"]
    blocked = a.preview_timetable("重新解析.doc",raw,"2026-09-07")
    assert blocked["status"] == "blocked" and not blocked["can_confirm"]
