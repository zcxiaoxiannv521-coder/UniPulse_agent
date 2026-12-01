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
