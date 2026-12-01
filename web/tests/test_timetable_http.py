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


@pytest.mark.parametrize('failure', ['lost_confirm_response', 'lost_response_and_first_query', 'confirm_never_reached_backend'])
def test_real_tcp_disconnect_recovery_without_reposting(live_backend, failure):
    """本机真实转发代理注入断线；业务服务、解析器和数据库均真实运行。"""
    import http.client
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlsplit
    from web.timetable import bind_session, can_confirm, execute, queue

    backend, _, _ = live_backend
    target = urlsplit(backend.base)
    counts = {'preview': 0, 'confirm': 0, 'detail': 0}
    flags = {'drop_next_detail': False}

    class DisconnectProxy(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # 测试代理也不输出认证头或文件内容。

        def drop_connection(self):
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()

        def dispatch(self):
            body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
            is_confirm = self.path.endswith('/confirm')
            is_preview = self.path.endswith('/timetables/preview')
            is_detail = self.command == 'GET' and '/timetables/' in self.path
            if is_preview:
                counts['preview'] += 1
            if is_confirm:
                counts['confirm'] += 1
                if failure == 'confirm_never_reached_backend':
                    self.drop_connection()
                    return
            if is_detail:
                counts['detail'] += 1
                if flags['drop_next_detail']:
                    flags['drop_next_detail'] = False
                    self.drop_connection()
                    return
            connection = http.client.HTTPConnection(target.hostname, target.port, timeout=5)
            try:
                headers = {k: v for k, v in self.headers.items() if k.lower() not in {'host', 'connection'}}
                connection.request(self.command, self.path, body=body or None, headers=headers)
                response = connection.getresponse()
                data = response.read()
                if is_confirm:
                    assert response.status == 200
                    flags['drop_next_detail'] = failure == 'lost_response_and_first_query'
                    self.drop_connection()
                    return
                self.send_response(response.status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            finally:
                connection.close()

        do_GET = dispatch
        do_POST = dispatch

    proxy = ThreadingHTTPServer(('127.0.0.1', 0), DisconnectProxy)
    thread = threading.Thread(target=proxy.serve_forever, daemon=True)
    thread.start()
    try:
        client = ApiClient(f'http://127.0.0.1:{proxy.server_port}', backend.token)
        original_count = len(backend.snapshot()['classes'])
        raw = (ROOT / 'demo/timetable_samples/sample_2026_fall.doc').read_bytes()
        draft = client.preview_timetable('脱敏断线样例.doc', raw, '2026-09-07')
        state = bind_session({}, client)
        state.update(preview=draft, checked=True)
        queue(state, 'confirm')
        execute(state, client)
        if failure == 'lost_confirm_response':
            assert not state['unknown'] and state['result']['created_count'] == 20
        else:
            assert state['unknown'] and state['result'] is None and not can_confirm(state)
        # 旧窗口的再次点击不能重新上传或再次确认。
        queue(state, 'confirm')
        queue(state, 'preview')
        execute(state, client)
        assert counts['confirm'] == 1 and counts['preview'] == 1
        queue(state, 'check')
        execute(state, client)
        if failure == 'confirm_never_reached_backend':
            assert state['result'] is None and state['unknown']
            assert len(backend.snapshot()['classes']) == original_count
            assert backend.get_timetable(draft['preview_id'])['status'] == 'ready'
        else:
            assert state['result']['created_count'] == 20 and not state['unknown']
            assert len(backend.snapshot()['classes']) == original_count + 20
            assert backend.get_timetable(draft['preview_id'])['status'] == 'applied'
        assert counts['confirm'] == 1
    finally:
        proxy.shutdown()
        proxy.server_close()
        thread.join(timeout=5)
