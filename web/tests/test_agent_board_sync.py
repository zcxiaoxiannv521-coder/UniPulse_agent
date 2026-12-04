"""真实本机 HTTP：同一 B 上网页 Session 创建任务，A 客户端读取同一条。"""
import json
import sys
from pathlib import Path

from database.connection import get_connection
from web.client import ApiClient
from web.tests.test_timetable_http import live_backend

AGENT_DIR = Path(__file__).resolve().parents[2] / 'agent/unipulse'
sys.path.insert(0, str(AGENT_DIR))
from backend_client import BackendClient


def test_web_create_agent_query_and_web_complete(live_backend, monkeypatch):
    a, other, db_path = live_backend
    secret = 'temporary-sync-agent-secret-not-real-123456789'
    monkeypatch.setenv('UNIPULSE_AGENT_SECRET', secret)
    db = get_connection(db_path)
    with db:
        db.execute("UPDATE users SET wecom_userid='wx_sync_test' WHERE id='us_demo_a'")
    db.close()
    agent = BackendClient(a.base, secret)
    try:
        scope = json.dumps(['isolated-test-bot','wx_sync_test'])
        identity = agent.identity(scope)
        assert identity.user_id == 'us_demo_a'
        bearer = ApiClient(a.base, identity.token)
        code = bearer._request('POST','/dashboard/links')['code']
        session = bearer._request('POST','/auth/exchange',{'code':code})['session_token']
        web = ApiClient(a.base, session)
        made = web.create_task({'title':'网页到机器人脱敏验证','detail':'同一B任务源',
                               'due_at':'2026-12-05T18:00:00+08:00','source':'manual'})
        row = next(t for t in agent.workspace(scope)['tasks'] if t['id'] == made['task']['id'])
        assert row['title'] == '网页到机器人脱敏验证'
        assert row['detail'] == '同一B任务源' and row['status'] == 'todo'
        assert row['due_at'] == '2026-12-05T18:00:00+08:00'
        assert all(t['id'] != row['id'] for t in other.snapshot()['tasks'])
        web.record_progress(row['id'], {'status':'done','remaining_minutes':0}, 1)
        assert next(t for t in agent.workspace(scope)['tasks'] if t['id'] == row['id'])['status'] == 'done'
    finally:
        agent.close()
