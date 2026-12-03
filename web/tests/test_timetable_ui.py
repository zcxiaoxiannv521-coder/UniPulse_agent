"""Streamlit AppTest + Mock 后端：页面状态检查，不是浏览器或真实 HTTP。"""
from copy import deepcopy
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

from streamlit.testing.v1 import AppTest

from web.client import initial_workspace, ClientError
from web.tests.test_timetable import preview

APP = Path(__file__).resolve().parents[1]/"app.py"


def button(app,label):
    return next(b for b in app.button if b.label == label)


def test_demo_import_unavailable_manual_entry_preserved(monkeypatch):
    monkeypatch.setenv("UNIPULSE_API_BASE","")
    app = AppTest.from_file(str(APP)).run()
    app.sidebar.radio(key="page").set_value("课表").run()
    assert not app.exception
    assert button(app,"解析并预览").disabled
    assert button(app,"保存课程")
    assert any("不会模拟导入成功" in i.value for i in app.info)
    assert app.date_input(key="tt_monday").value is None


def test_upload_preview_confirm_refresh_and_date_navigation():
    workspace = initial_workspace()
    workspace["generated_at"] = "2026-11-30T09:00:00+08:00"
    fake = Mock(is_demo=False,base="http://127.0.0.1:8000",token="mock-user")
    fake.snapshot.return_value = workspace
    fake.preview_timetable.return_value = preview()
    fake.get_timetable.return_value = preview()
    result = {"import_id":"tt_test","status":"applied","created_count":1,"skipped_count":0,
              "date_from":"2026-09-07","date_to":"2026-09-07"}
    applied = preview()
    applied.update(status="applied",can_confirm=False,applied={"created_count":1,"skipped_count":0})
    def confirm(pid):
        fake.get_timetable.return_value = applied
        workspace["classes"].append({"id":"new-class","course":"测试课程","teacher":"",
            "location":"","start_at":"2026-09-07T08:00:00+08:00","end_at":"2026-09-07T09:00:00+08:00"})
        return result
    fake.confirm_timetable.side_effect = confirm
    file = Mock(size=5)
    file.name = "课表.doc"
    file.getvalue.return_value = b"file!"
    with patch("web.client.make_client",return_value=fake), patch("streamlit.file_uploader",return_value=file):
        app = AppTest.from_file(str(APP)).run()
        app.sidebar.radio(key="page").set_value("课表").run()
        app.date_input(key="tt_monday").set_value(date(2026,9,7)).run()
        button(app,"解析并预览").click().run()
        assert not app.exception
        assert any("此时尚未写入正式课表" in i.value for i in app.info)
        assert "未提供" in str(app.dataframe[0].value)
        assert not button(app,"确认导入").disabled
        fake.confirm_timetable.assert_not_called()
        button(app,"确认导入").click().run()
        assert not app.exception
        assert any("已导入 1 次课" in s.value for s in app.success)
        fake.confirm_timetable.assert_called_once()
        assert len(app.session_state["timetable_import"]["result"])
        button(app,"查看导入日期范围").click().run()
        assert app.date_input(key="tt_view_week").value == date(2026,9,7)
        assert "测试课程" in "\n".join(m.value for m in app.markdown)
        for name in ("首页","计划","任务","课表"):
            app.sidebar.radio(key="page").set_value(name).run()
            assert not app.exception


def test_changing_date_and_file_disables_old_confirmation():
    workspace = initial_workspace()
    workspace["generated_at"] = "2026-11-30T09:00:00+08:00"
    fake = Mock(is_demo=False,base="http://127.0.0.1:8000",token="mock-user")
    fake.snapshot.return_value = workspace
    fake.preview_timetable.return_value = preview()
    fake.get_timetable.return_value = preview()
    file = Mock(size=5)
    file.name = "课表.doc"
    file.getvalue.return_value = b"file!"
    with patch("web.client.make_client",return_value=fake), patch("streamlit.file_uploader",return_value=file):
        app = AppTest.from_file(str(APP)).run()
        app.sidebar.radio(key="page").set_value("课表").run()
        app.date_input(key="tt_monday").set_value(date(2026,9,7)).run()
        button(app,"解析并预览").click().run()
        app.date_input(key="tt_monday").set_value(date(2026,9,8)).run()
        assert not app.session_state["timetable_import"]["preview"]
        assert button(app,"解析并预览").disabled
        fake.confirm_timetable.assert_not_called()
        app.date_input(key="tt_monday").set_value(date(2026,9,7)).run()
        button(app,"解析并预览").click().run()
        file.getvalue.return_value = b"other"
        app.run()
        assert not app.session_state["timetable_import"]["preview"]
        fake.confirm_timetable.assert_not_called()


def test_logout_clears_private_state_and_shows_login(monkeypatch):
    from web.client import ApiClient
    monkeypatch.setenv('UNIPULSE_API_BASE','http://127.0.0.1:8000')
    monkeypatch.delenv('UNIPULSE_LOCAL_TEST',raising=False)
    monkeypatch.delenv('UNIPULSE_API_TOKEN',raising=False)
    workspace=initial_workspace()
    workspace['generated_at']='2026-11-30T09:00:00+08:00'
    with patch.object(ApiClient,'snapshot',return_value=workspace):
        app=AppTest.from_file(str(APP)).run()
        app.text_input[0].set_value('test-user-a')
        button(app,'读取我的工作台').click().run()
        assert not app.exception
        app.session_state['chat_history']=[{'role':'user','content':'private synthetic text'}]
        app.session_state['tt_monday']=date(2026,9,7)
        app.session_state['timetable_import']['preview']=preview()
        button(app,'清除本次会话凭据').click().run()
        assert not app.exception
        import pytest
        for key in ('api_token','chat_history','timetable_import','tt_monday'):
            with pytest.raises(KeyError):
                app.session_state[key]
        assert button(app,'读取我的工作台')


from web.tests.test_timetable_http import live_backend


def test_real_http_identity_switch_in_one_page_session(live_backend,monkeypatch):
    """AppTest + 真实本机HTTP；上传选择器使用脱敏文件替身，非浏览器实测。"""
    a,b,_=live_backend
    monkeypatch.setenv('UNIPULSE_API_BASE',a.base)
    monkeypatch.delenv('UNIPULSE_LOCAL_TEST',raising=False)
    monkeypatch.delenv('UNIPULSE_API_TOKEN',raising=False)
    raw=(APP.parents[1]/'demo/timetable_samples/sample_2026_fall.doc').read_bytes()
    file=Mock(size=len(raw))
    file.name='脱敏身份验收.doc'
    file.getvalue.return_value=raw
    with patch('streamlit.file_uploader',return_value=file):
        app=AppTest.from_file(str(APP)).run()
        app.text_input[0].set_value(a.token)
        button(app,'读取我的工作台').click().run()
        app.sidebar.radio(key='page').set_value('课表').run()
        app.date_input(key='tt_monday').set_value(date(2026,9,7)).run()
        button(app,'解析并预览').click().run()
        assert not app.exception
        old_id=app.session_state['timetable_import']['preview']['preview_id']
        button(app,'确认导入').click().run()
        assert any('已导入 20 次课' in s.value for s in app.success)
        assert len(a.snapshot()['classes']) >= 20
        app.session_state['chat_history']=[{'role':'user','content':'synthetic user A text'}]
        button(app,'清除本次会话凭据').click().run()
        assert not app.exception
        assert app.text_input[0].value == ''
        app.text_input[0].set_value(b.token)
        button(app,'读取我的工作台').click().run()
        assert not app.exception
        assert app.session_state['timetable_import']['preview'] is None
        assert app.session_state['timetable_import']['result'] is None
        assert app.date_input(key='tt_monday').value is None
        import pytest
        with pytest.raises(KeyError):
            app.session_state['chat_history']
        assert not b.snapshot()['classes']
        with pytest.raises(ClientError) as error:
            b.get_timetable(old_id)
        assert error.value.code == 'TIMETABLE_NOT_FOUND'
        app.date_input(key='tt_monday').set_value(date(2026,9,7)).run()
        button(app,'解析并预览').click().run()
        p=app.session_state['timetable_import']['preview']
        assert p['summary']['new_count']==20 and p['summary']['duplicate_count']==0
        assert not app.exception


def test_lookup_result_survives_input_clear_and_navigation():
    workspace=initial_workspace(); workspace['generated_at']='2026-11-30T09:00:00+08:00'
    fake=Mock(is_demo=False,base='http://127.0.0.1:8000',token='user-a')
    fake.snapshot.return_value=workspace
    fake.preview_timetable.return_value=preview()
    saved=preview(); saved.update(preview_id='tt_previous',status='applied',can_confirm=False,applied={'created_count':0,'skipped_count':1})
    fake.get_timetable.side_effect=lambda pid:deepcopy(saved if pid=='tt_previous' else preview())
    file=Mock(size=5); file.name='课表.doc'; file.getvalue.return_value=b'file!'
    with patch('web.client.make_client',return_value=fake), patch('streamlit.file_uploader',return_value=file) as upload:
        app=AppTest.from_file(str(APP)).run()
        app.sidebar.radio(key='page').set_value('课表').run()
        app.date_input(key='tt_monday').set_value(date(2026,9,7)).run()
        button(app,'解析并预览').click().run()
        app.text_input(key='tt_lookup_id').set_value('tt_previous')
        button(app,'查询已有导入状态').click().run()
        assert not app.exception
        assert any('原导入已核实：新增 0 次课，跳过 1 条' in s.value for s in app.success)
        upload.return_value=None
        app.run()
        assert app.session_state['timetable_import']['preview'] is None
        assert app.session_state['timetable_import']['last_preview_id']=='tt_previous'
        assert any('原导入已核实' in s.value for s in app.success)
        app.sidebar.radio(key='page').set_value('首页').run()
        app.sidebar.radio(key='page').set_value('课表').run()
        assert not app.exception
        assert app.text_input(key='tt_lookup_id').value=='tt_previous'
        fake.confirm_timetable.assert_not_called()
