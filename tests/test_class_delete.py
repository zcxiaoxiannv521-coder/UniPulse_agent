import pytest
from api import auth
from services import classes, timetable, workspace
from tests.test_timetable_import import conn, client, U, _sessions, _fake_parse


def entry(conn):
    return workspace.build_workspace(U, conn=conn)['classes'][0]


def test_single_delete_keeps_other_dates_and_history(conn):
    rows=workspace.build_workspace(U, conn=conn)['classes']; s=rows[0]
    result=classes.delete_classes(U,[s['id']],{s['id']:s['version']},conn=conn)
    assert result['deleted_count']==1
    assert {x['id'] for x in workspace.build_workspace(U,conn=conn)['classes']}=={x['id'] for x in rows[1:]}
    assert conn.execute('SELECT status FROM class_sessions WHERE id=?',(s['id'],)).fetchone()['status']=='cancelled'
    assert classes.delete_classes(U,[s['id']],{s['id']:s['version']},conn=conn)['already_deleted_count']==1


def test_cross_user_atomic_rejection(conn):
    s=entry(conn)
    with pytest.raises(classes.ClassError,match='不属于'):
        classes.delete_classes('us_other',[s['id']],{s['id']:s['version']},conn=conn)
    with pytest.raises(classes.ClassError):
        classes.delete_classes(U,[s['id'],'cs_absent'],{s['id']:s['version'],'cs_absent':1},conn=conn)
    assert s['id'] in {x['id'] for x in workspace.build_workspace(U,conn=conn)['classes']}


def test_version_conflict(conn):
    s=entry(conn)
    with pytest.raises(classes.ClassError) as exc:
        classes.delete_classes(U,[s['id']],{s['id']:s['version']+1},conn=conn)
    assert exc.value.code=='CLASS_VERSION_CONFLICT'


def test_conflict_delete_then_reparse_and_confirm(conn,monkeypatch):
    payload=_sessions(weeks=(1,))[0]['payload']
    old=classes.add_class(U,{**payload,'course':'旧课程'},conn=conn)['session_id']
    monkeypatch.setattr(timetable,'_parse_upload',_fake_parse(_sessions(weeks=(1,))))
    blocked=timetable.create_preview(U,'样例.doc',b'<xml/>','2026-09-07',conn=conn)
    assert blocked['status']=='blocked'
    s=next(x for x in workspace.build_workspace(U,conn=conn)['classes'] if x['id']==old)
    classes.delete_classes(U,[old],{old:s['version']},conn=conn)
    ready=timetable.create_preview(U,'样例.doc',b'<xml/>','2026-09-07',conn=conn)
    assert ready['status']=='ready'
    assert timetable.confirm_import(U,ready['preview_id'],conn=conn)['created_count']==1
    new=next(x for x in workspace.build_workspace(U,conn=conn)['classes'] if x['course']=='测试课程')
    classes.delete_classes(U,[new['id']],{new['id']:new['version']},conn=conn)
    assert timetable.create_preview(U,'样例.doc',b'<xml/>','2026-09-07',conn=conn)['summary']['new_count']==1


def test_http_delete_and_requery(client):
    s=client.get('/v1/workspace').json()['data']['classes'][0]
    body={'session_ids':[s['id']],'expected_versions':{s['id']:s['version']}}
    assert client.post('/v1/classes/delete',json=body).json()['data']['deleted_count']==1
    assert s['id'] not in {x['id'] for x in client.get('/v1/workspace').json()['data']['classes']}
    assert client.post('/v1/classes/delete',json=body).json()['data']['already_deleted_count']==1


def test_http_identity_and_input(client):
    s=client.get('/v1/workspace').json()['data']['classes'][0]
    body={'session_ids':[s['id']],'expected_versions':{s['id']:s['version']}}
    assert client.post('/v1/classes/delete',json=body,headers={'Authorization':'Bearer '+auth.create_token('us_other')}).status_code==404
    assert client.post('/v1/classes/delete',json={**body,'expected_versions':{s['id']:True}}).status_code==422
    assert client.post('/v1/classes/delete',json=body,headers={'Authorization':'Bearer invalid'}).status_code==401

def test_dashboard_session_can_delete_only_its_own_class(client):
    code=client.post('/v1/dashboard/links').json()['data']['code']
    token=client.post('/v1/auth/exchange',json={'code':code}).json()['data']['session_token']
    headers={'Authorization':'Bearer '+token}
    s=client.get('/v1/workspace',headers=headers).json()['data']['classes'][0]
    result=client.post('/v1/classes/delete',headers=headers,json={
        'session_ids':[s['id']],'expected_versions':{s['id']:s['version']}})
    assert result.status_code==200
    assert result.json()['data']['deleted_count']==1
