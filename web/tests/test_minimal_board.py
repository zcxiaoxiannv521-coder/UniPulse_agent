"""当前单页看板的交互与 B 数据一致性验证。"""
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from streamlit.testing.v1 import AppTest
from web.client import ClientError, initial_workspace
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
    assert [b.label for b in app.button] == ['上周','本周','下周']
    assert '我的课表' in text(app) and '我的待办' in text(app)
    assert '第11节' in text(app) and '高等数学' in text(app)
    assert '2026年11月30日' in text(app)
    app.button[2].click().run()
    assert '2026年12月07日' in text(app)
    app.button[1].click().run()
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
