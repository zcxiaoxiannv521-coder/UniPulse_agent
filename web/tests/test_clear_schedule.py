"""Exercise the clear control on the signed-in single-page timetable."""
from pathlib import Path
from unittest.mock import Mock, patch

from streamlit.testing.v1 import AppTest

from web.client import initial_workspace


APP = Path(__file__).resolve().parents[1] / 'app.py'


def test_clear_requires_confirmation_for_the_current_set(monkeypatch):
    monkeypatch.setenv('UNIPULSE_API_BASE', 'http://127.0.0.1:8000')
    ws = initial_workspace()
    ws['generated_at'] = ws['demo_now']
    for session in ws['classes']:
        session['version'] = 1
    fake = Mock(is_demo=False, base='http://127.0.0.1:8000', token='test-dashboard')
    fake.snapshot.return_value = ws

    def clear(sessions):
        assert sessions == ws['classes']
        ws['classes'] = []
        return {'message': '已清除课次。'}

    fake.delete_classes.side_effect = clear
    app = AppTest.from_file(APP, default_timeout=45)
    app.session_state['api_token'] = fake.token
    with patch('web.client.make_client', return_value=fake):
        app.run()
        app.button(key='board_clear_schedule').click().run()
        assert app.button(key='board_clear_submit').disabled
        app.button(key='board_clear_cancel').click().run()
        fake.delete_classes.assert_not_called()
        app.button(key='board_clear_schedule').click().run()
        next(c for c in app.checkbox if c.label == '我确认清除以上全部课次').check().run()
        assert not app.button(key='board_clear_submit').disabled

        # A changed timetable invalidates the confirmation from the prior render.
        ws['classes'][0]['version'] += 1
        app.button(key='board_clear_submit').click().run()
        assert app.button(key='board_clear_submit').disabled
        fake.delete_classes.assert_not_called()

        next(c for c in app.checkbox if c.label == '我确认清除以上全部课次').check().run()
        app.button(key='board_clear_submit').click().run()
        assert not app.exception
        fake.delete_classes.assert_called_once()
        assert app.button(key='board_clear_schedule').disabled
        assert app.success and app.success[0].value == '已清除课次。'
        assert ws['tasks']
