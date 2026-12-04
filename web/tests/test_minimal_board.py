"""当前单页看板的交互与 B 数据一致性验证。"""
from pathlib import Path
from datetime import date, time
from unittest.mock import Mock, patch

import pytest
from streamlit.testing.v1 import AppTest
from web.client import ApiClient, ClientError, initial_workspace
from web.tests.test_timetable_http import live_backend

APP = Path(__file__).resolve().parents[1] / 'app.py'


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    for k in ('UNIPULSE_API_BASE','UNIPULSE_LOCAL_TEST','UNIPULSE_API_TOKEN'):
        monkeypatch.delenv(k, raising=False)


def run():
    return AppTest.from_file(APP, default_timeout=45).run()


def text(app):
    return '\n'.join(m.value for m in app.markdown)


def test_only_two_panels_and_week_controls():
    app = run()
    assert not app.exception
    assert not app.sidebar.radio
    assert not app.radio and not app.selectbox and not app.file_uploader
    assert not app.chat_input and not app.metric
    assert [b.label for b in app.button] == ['＋','上周','本周','下周','＋']
    assert '我的课表' in text(app) and '我的待办' in text(app)
    assert '第11节' in text(app) and '高等数学' in text(app)
    assert '2026年11月30日' in text(app)
    app.button(key='board_upload_plus').click().run()
    assert any('正式上传需要连接 B' in i.value for i in app.info)
    next(b for b in app.button if b.label == '下周').click().run()
    assert '2026年12月07日' in text(app)
    next(b for b in app.button if b.label == '本周').click().run()
    assert '2026年11月30日' in text(app)


def test_checkbox_saves_and_preserves_time_in_demo():
    app = run()
    task = app.session_state['demo_workspace']['tasks'][0]
    actual = task['actual_minutes']
    title = task['title']
    next(c for c in app.checkbox if c.label == title).check().run()
    assert not app.exception
    saved = next(t for t in app.session_state['demo_workspace']['tasks'] if t['title'] == title)
    assert saved['status'] == 'done' and saved['remaining_minutes'] == 0
    assert saved['actual_minutes'] == actual
    checkbox = next(c for c in app.checkbox if c.label == title)
    assert checkbox.disabled and checkbox.value
    assert '已完成' in text(app)


def test_backend_failure_restores_checkbox_and_no_demo_fallback():
    ws = initial_workspace()
    ws['generated_at'] = '2026-11-30T09:00:00+08:00'
    fake = Mock(is_demo=False, base='http://127.0.0.1:8000', token='synthetic-user')
    fake.snapshot.return_value = ws
    fake.record_progress.side_effect = ClientError('服务暂不可用')
    with patch('web.client.make_client', return_value=fake):
        app = run()
        title = ws['tasks'][0]['title']
        next(c for c in app.checkbox if c.label == title).check().run()
        assert not app.exception
        assert not next(c for c in app.checkbox if c.label == title).value
        assert any('服务暂不可用' in e.value for e in app.error)
        assert not app.success
        assert '演示数据' not in '\n'.join(c.value for c in app.caption)


def test_no_identity_no_workspace_request(monkeypatch):
    monkeypatch.setenv('UNIPULSE_API_BASE','http://127.0.0.1:8000')
    with patch('web.client.ApiClient.snapshot') as snapshot:
        app = run()
        snapshot.assert_not_called()
        assert not app.checkbox and not app.button
        assert any('企微' in i.value for i in app.info)


def test_real_http_complete_is_seen_in_b_and_other_user_untouched(live_backend,monkeypatch):
    a, b, _ = live_backend
    monkeypatch.setenv('UNIPULSE_API_BASE',a.base)
    before = a.snapshot()
    other_before = b.snapshot()['tasks']
    task = next(t for t in before['tasks'] if t['status'] != 'done')
    app = AppTest.from_file(APP, default_timeout=45)
    app.session_state['api_token'] = a.token
    app.run()
    assert not app.exception
    next(c for c in app.checkbox if c.label == task['title']).check().run()
    assert not app.exception
    saved = next(t for t in a.snapshot()['tasks'] if t['id'] == task['id'])
    assert saved['status'] == 'done' and saved['actual_minutes'] == task['actual_minutes']
    assert b.snapshot()['tasks'] == other_before


def test_empty_states_and_escaped_profile():
    ws = initial_workspace()
    ws['tasks'] = []
    ws['classes'] = []
    ws['profile']['display_name'] = '<script>bad</script>'
    fake = Mock(is_demo=True)
    fake.snapshot.return_value = ws
    with patch('web.client.make_client', return_value=fake):
        app = run()
        assert not app.exception
        assert '暂无未完成任务' in text(app)
        assert '&lt;script&gt;' in text(app)
        assert not app.checkbox


def test_expired_session_clears_board_state(monkeypatch):
    monkeypatch.setenv('UNIPULSE_API_BASE','http://127.0.0.1:8000')
    with patch('web.client.ApiClient.snapshot', side_effect=ClientError('expired', status=401)):
        app = AppTest.from_file(APP, default_timeout=45)
        app.session_state['api_token'] = 'synthetic-expired'
        app.session_state['board_week_offset'] = 2
        app.run()
        assert any('已失效' in e.value for e in app.error)
        with pytest.raises(KeyError):
            app.session_state['board_week_offset']


def test_single_page_upload_preview_confirm_and_view_import_week():
    from web.tests.test_timetable import preview
    ws = initial_workspace()
    ws['generated_at'] = '2026-11-30T09:00:00+08:00'
    fake = Mock(is_demo=False, base='http://127.0.0.1:8000', token='synthetic-upload-user')
    fake.snapshot.return_value = ws
    fake.preview_timetable.return_value = preview()
    fake.get_timetable.return_value = preview()
    result = {'import_id':'tt_test','status':'applied','created_count':1,'skipped_count':0,
              'date_from':'2026-09-07','date_to':'2026-09-07'}
    def confirm(pid):
        applied = preview()
        applied.update(status='applied',can_confirm=False,applied={'created_count':1,'skipped_count':0})
        fake.get_timetable.return_value = applied
        ws['classes'].append({'id':'imported','course':'测试上传课程','location':'',
                             'start_at':'2026-09-07T08:00:00+08:00','end_at':'2026-09-07T09:00:00+08:00'})
        return result
    fake.confirm_timetable.side_effect = confirm
    file = Mock(size=5)
    file.name = '脱敏课表.doc'
    file.getvalue.return_value = b'file!'
    with patch('web.client.make_client',return_value=fake),patch('streamlit.file_uploader',return_value=file):
        app = run()
        app.button(key='board_upload_plus').click().run()
        assert not app.exception
        assert app.date_input(key='tt_monday').value is None
        fake.preview_timetable.assert_not_called()
        app.date_input(key='tt_monday').set_value(date(2026,9,7)).run()
        app.button(key='tt_parse').click().run()
        assert not app.exception
        fake.confirm_timetable.assert_not_called()
        assert not app.button(key='tt_confirm').disabled
        app.button(key='tt_confirm').click().run()
        assert not app.exception
        fake.confirm_timetable.assert_called_once()
        assert any('已导入 1 次课' in s.value for s in app.success)
        app.button(key='tt_view_result').click().run()
        assert not app.exception
        assert '2026年09月07日' in text(app)
        assert '测试上传课程' in text(app)
        assert not app.sidebar.radio


def test_task_plus_reuses_backend_create_with_dashboard_identity(live_backend,monkeypatch):
    a, b, _ = live_backend
    code = a._request('POST','/dashboard/links')['code']
    token = a._request('POST','/auth/exchange',{'code':code})['session_token']
    monkeypatch.setenv('UNIPULSE_API_BASE',a.base)
    app = AppTest.from_file(APP,default_timeout=45)
    app.session_state['api_token'] = token
    app.run()
    app.button(key='board_task_plus').click().run()
    next(t for t in app.text_input if t.label == '待办事项').set_value('脱敏新增待办')
    next(t for t in app.text_input if t.label == '备注').set_value('接口验证备注')
    next(d for d in app.date_input if d.label == '日期').set_value(date(2026,12,9))
    next(t for t in app.time_input if t.label == '截止时间').set_value(time(18))
    next(btn for btn in app.button if btn.label == '添加').click().run()
    assert not app.exception
    assert any('已记下' in s.value for s in app.success)
    created = next(t for t in a.snapshot()['tasks'] if t['title'] == '脱敏新增待办')
    assert created['detail'] == '接口验证备注'
    assert created['due_at'].startswith('2026-12-09T18:00')
    assert all(t['title'] != '脱敏新增待办' for t in b.snapshot()['tasks'])
    assert next(c for c in app.checkbox if c.label == '脱敏新增待办')
    assert any(c.value == '接口验证备注' for c in app.caption)


def test_demo_task_plus_does_not_need_confirmation():
    app = run()
    before = len(app.session_state['demo_workspace']['tasks'])
    app.button(key='board_task_plus').click().run()
    assert [t.label for t in app.text_input] == ['待办事项','备注']
    assert [d.label for d in app.date_input] == ['日期']
    assert [t.label for t in app.time_input] == ['截止时间']
    assert app.time_input[0].value is None
    next(t for t in app.text_input if t.label == '待办事项').set_value('演示新待办')
    next(b for b in app.button if b.label == '添加').click().run()
    assert not app.exception
    assert len(app.session_state['demo_workspace']['tasks']) == before + 1
    assert app.session_state['demo_workspace']['tasks'][-1]['due_at'] == '2026-11-30'
    assert any('仅本次演示' in s.value for s in app.success)


def test_modal_empty_date_cannot_create_task():
    app = run()
    before = len(app.session_state['demo_workspace']['tasks'])
    app.button(key='board_task_plus').click().run()
    app.date_input[0].set_value(None)
    next(t for t in app.text_input if t.label == '待办事项').set_value('日期待填写')
    next(b for b in app.button if b.label == '添加').click().run()
    assert not app.exception
    assert any('请选择日期' in e.value for e in app.error)
    assert len(app.session_state['demo_workspace']['tasks']) == before
