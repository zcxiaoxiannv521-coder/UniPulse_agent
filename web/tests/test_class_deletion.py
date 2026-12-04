"""真实本机 HTTP + AppTest；不连接线上数据库或真实企微。"""
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from streamlit.testing.v1 import AppTest

from web.client import ApiClient, ClientError, initial_workspace
from web.tests.test_timetable_http import live_backend

APP = Path(__file__).resolve().parents[1] / 'tests' / 'fixtures' / 'workspace_app.py'


def button(app, label):
    return next(b for b in app.button if b.label == label)


def test_real_http_dashboard_session_delete_isolation_and_reimport(live_backend):
    a, b, _ = live_backend
    rows = a.snapshot()['classes']
    code = a._request('POST', '/dashboard/links')['code']
    token = a._request('POST', '/auth/exchange', {'code': code})['session_token']
    dashboard = ApiClient(a.base, token)
    with pytest.raises(ClientError) as exc:
        b.delete_classes(rows[:1])
    assert exc.value.status == 404
    assert len(a.snapshot()['classes']) == len(rows)
    with pytest.raises(ClientError) as exc:
        dashboard.delete_classes([{**rows[0], 'version': rows[0]['version'] + 1}])
    assert exc.value.status == 409
    assert dashboard.delete_classes(rows[:1])['deleted_count'] == 1
    assert a.delete_classes(rows[:1])['already_deleted_count'] == 1
    assert len(dashboard.snapshot()['classes']) == len(rows) - 1
    s = rows[0]
    dashboard.add_class({k: s[k] for k in ('course','start_at','end_at','location')}, 1)
    assert len(a.snapshot()['classes']) == len(rows)


def test_real_http_anonymous_denied_and_invalid_body(live_backend):
    a, _, _ = live_backend
    with pytest.raises(ClientError) as exc:
        ApiClient(a.base)._request('POST', '/classes/delete', {'session_ids':['x'], 'expected_versions':{'x':1}})
    assert exc.value.status == 401
    for body in ({'session_ids':[], 'expected_versions':{}},
                 {'session_ids':['x'], 'expected_versions':{'x':True}}):
        with pytest.raises(ClientError) as exc:
            a._request('POST', '/classes/delete', body)
        assert exc.value.status == 422


def test_web_confirmation_resets_on_selection_and_version_change():
    ws = initial_workspace()
    ws['generated_at'] = '2026-11-30T09:00:00+08:00'
    for s in ws['classes']:
        s['version'] = 1
    fake = Mock(is_demo=False, base='http://127.0.0.1:8000', token='synthetic-ui-user')
    fake.snapshot.return_value = ws

    def remove(rows):
        ids = {s['id'] for s in rows}
        ws['classes'] = [s for s in ws['classes'] if s['id'] not in ids]
        return {'message': f'已删除 {len(ids)} 个课次。'}

    fake.delete_classes.side_effect = remove
    with patch('web.client.make_client', return_value=fake):
        app = AppTest.from_file(str(APP), default_timeout=45).run()
        app.sidebar.radio(key='page').set_value('课表').run()
        app.multiselect(key='tt_delete_selection').set_value([ws['classes'][0]['id']]).run()
        assert button(app, '确认删除课次').disabled
        next(c for c in app.checkbox if c.key.startswith('tt_delete_confirm_')).check().run()
        assert not button(app, '确认删除课次').disabled
        ws['classes'][0]['version'] += 1
        app.run()
        assert button(app, '确认删除课次').disabled
        next(c for c in app.checkbox if c.key.startswith('tt_delete_confirm_')).check().run()
        app.multiselect(key='tt_delete_selection').set_value([ws['classes'][1]['id']]).run()
        assert button(app, '确认删除课次').disabled
        fake.delete_classes.assert_not_called()
        next(c for c in app.checkbox if c.key.startswith('tt_delete_confirm_')).check().run()
        button(app, '确认删除课次').click().run()
        assert not app.exception
        fake.delete_classes.assert_called_once()
        assert any('已删除 1 个课次' in s.value for s in app.success)
        app.radio(key='tt_delete_mode').set_value('清空当前课表').run()
        assert button(app, '确认删除课次').disabled
        assert any('全部日期' in w.value for w in app.warning)
        next(c for c in app.checkbox if c.key.startswith('tt_delete_confirm_')).check().run()
        button(app, '确认删除课次').click().run()
        assert not app.exception
        assert ws['classes'] == []


def test_web_old_backend_and_errors_do_not_fake_success():
    ws = initial_workspace()
    ws['generated_at'] = '2026-11-30T09:00:00+08:00'
    fake = Mock(is_demo=False, base='http://127.0.0.1:8000', token='synthetic-ui-user')
    fake.snapshot.return_value = ws
    with patch('web.client.make_client', return_value=fake):
        app = AppTest.from_file(str(APP), default_timeout=45).run()
        app.sidebar.radio(key='page').set_value('课表').run()
        assert not app.exception
        assert any('尚未支持课次删除' in s.value for s in app.info)
        for s in ws['classes']:
            s['version'] = 1
        fake.delete_classes.side_effect = ClientError('后端暂时不可用')
        app.run()
        app.multiselect(key='tt_delete_selection').set_value([ws['classes'][0]['id']]).run()
        next(c for c in app.checkbox if c.key.startswith('tt_delete_confirm_')).check().run()
        button(app, '确认删除课次').click().run()
        assert not app.exception
        assert any('后端暂时不可用' in e.value for e in app.error)
        assert ws['classes']
        assert not any('已删除' in s.value for s in app.success)
