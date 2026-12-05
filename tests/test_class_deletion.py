"""课次删除：临时数据库中的隔离、过期确认、事务与重新录入。"""
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.compat import router
from database.connection import get_connection, init_db
from demo.seed import seed
from services import auth_sessions, classes, queries, workspace

USER = 'us_demo_a'


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv('UNIPULSE_TIME_MODE', 'demo')
    monkeypatch.setenv('UNIPULSE_DEMO_NOW', '2026-11-30T09:00:00+08:00')
    path = tmp_path / 'delete.db'
    init_db(path)
    conn = get_connection(path)
    seed(conn)
    with conn:
        conn.execute("INSERT INTO users(id,name) VALUES ('us_other','测试乙')")
    yield conn
    conn.close()


def targets(db):
    return workspace.build_workspace(USER, conn=db)['classes']


def delete(db, rows):
    return classes.delete_classes(USER, [s['id'] for s in rows],
                                  {s['id']: s['version'] for s in rows}, conn=db)


def test_single_repeat_and_readd(db):
    before = targets(db)
    selected = before[:1]
    other_tables = {t: list(map(tuple, db.execute('SELECT * FROM ' + t)))
                    for t in ('courses', 'exams', 'tasks', 'plans', 'plan_items')}
    assert delete(db, selected)['deleted_count'] == 1
    assert len(targets(db)) == len(before) - 1
    assert delete(db, selected)['already_deleted_count'] == 1
    row = db.execute('SELECT status,version FROM class_sessions WHERE id=?', (selected[0]['id'],)).fetchone()
    assert tuple(row) == ('cancelled', selected[0]['version'] + 1)
    for t, snapshot in other_tables.items():
        assert list(map(tuple, db.execute('SELECT * FROM ' + t))) == snapshot
    s = selected[0]
    classes.add_class(USER, {k: s[k] for k in ('course','start_at','end_at','location')}, conn=db)
    assert len(targets(db)) == len(before)


def test_mixed_other_user_is_atomic(db):
    rows = targets(db)
    alien = classes.add_class('us_other', {'course':'他人课程','start_at':'2026-12-05T08:00:00+08:00',
                  'end_at':'2026-12-05T09:00:00+08:00'}, conn=db)
    with pytest.raises(classes.ClassError, match='不属于') as exc:
        classes.delete_classes(USER, [rows[0]['id'], alien['session_id']],
                              {rows[0]['id']:1, alien['session_id']:1}, conn=db)
    assert exc.value.code == 'CLASS_NOT_FOUND'
    assert targets(db) == rows
    assert len(workspace.build_workspace('us_other', conn=db)['classes']) == 1


def test_stale_version_rejects_entire_batch(db):
    rows = targets(db)
    with db:
        db.execute('UPDATE class_sessions SET version=version+1 WHERE id=?', (rows[1]['id'],))
    with pytest.raises(classes.ClassError) as exc:
        delete(db, rows)
    assert exc.value.code == 'CLASS_VERSION_CONFLICT'
    assert len(targets(db)) == len(rows)


def test_sql_failure_rolls_back_all(db):
    rows = targets(db)
    with db:
        db.execute("CREATE TRIGGER fail_delete BEFORE UPDATE ON class_sessions "
                   "WHEN OLD.id = '" + rows[1]['id'] + "' BEGIN SELECT RAISE(ABORT,'test failure'); END")
    with pytest.raises(sqlite3.IntegrityError):
        delete(db, rows)
    assert targets(db) == rows


def test_clear_only_confirmed_snapshot(db):
    rows = targets(db)
    added = classes.add_class(USER, {'course':'确认后新增','start_at':'2026-12-07T08:00:00+08:00',
                                    'end_at':'2026-12-07T09:00:00+08:00'}, conn=db)
    assert delete(db, rows)['deleted_count'] == len(rows)
    assert [s['id'] for s in targets(db)] == [added['session_id']]


def test_dashboard_session_can_clear_own_schedule_through_api(db, monkeypatch):
    db_path = db.execute('PRAGMA database_list').fetchone()['file']
    monkeypatch.setattr(queries, 'get_connection', lambda: get_connection(db_path))
    classes.add_class('us_other', {'course': '他人课程', 'start_at': '2026-12-05T08:00:00+08:00',
                                  'end_at': '2026-12-05T09:00:00+08:00'}, conn=db)
    login_code = auth_sessions.create_login_code(USER, conn=db)['code']
    token = auth_sessions.exchange_login_code(login_code, conn=db)['session_token']
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, headers={'Authorization': 'Bearer ' + token}) as client:
        before = client.get('/v1/workspace').json()['data']
        versions = {session['id']: session['version'] for session in before['classes']}
        assert versions
        response = client.post('/v1/classes/delete', json={
            'session_ids': list(versions), 'expected_versions': versions,
        })
        assert response.status_code == 200
        assert response.json()['data']['deleted_count'] == len(versions)
        after = client.get('/v1/workspace').json()['data']
    assert after['classes'] == []
    for key in ('tasks', 'events', 'plans'):
        assert after[key] == before[key]
    assert len(workspace.build_workspace('us_other', conn=db)['classes']) == 1


@pytest.mark.parametrize('ids,versions', [([], {}), (['x','x'], {'x':1}), (['x'], {}),
                                         (['x'], {'x':True}), (['x'], {'x':0}), (['x'], {'x':1,'y':1})])
def test_invalid_confirmation(db, ids, versions):
    with pytest.raises(classes.ClassError) as exc:
        classes.delete_classes(USER, ids, versions, conn=db)
    assert exc.value.code == 'INVALID_ARGUMENT'
