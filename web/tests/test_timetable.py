"""Mock/状态机测试，不代表真实 HTTP 或浏览器验收。"""
from copy import deepcopy
from datetime import date
import io
import json
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

import pytest

from web.client import ApiClient, ClientError, DemoClient, initial_workspace
from web.timetable import (MAX_BYTES, bind_session, can_confirm, change_input,
                           execute, queue, reconcile, validate_preview, validate_upload)


def preview():
    return {"preview_id":"tt_test", "status":"ready", "can_confirm":True, "blocked_reason":"",
            "source_filename":"课表.doc", "term_label":"脱敏学期", "first_week_monday":"2026-09-07",
            "date_from":"2026-09-07", "date_to":"2026-09-07", "expires_at":"2026-11-30T09:30:00+08:00",
            "summary":{"unique_courses":1,"total_sessions":1,"new_count":1,"duplicate_count":0,"conflict_count":0,"missing_location_count":1},
            "rows":[{"course":"测试课程","teacher":"","location":"","week":1,"weekday":1,
                     "start_at":"2026-09-07T08:00:00+08:00","end_at":"2026-09-07T09:00:00+08:00","status":"new","reason":""}]}


def state_and_client():
    client = Mock(is_demo=False, base="http://127.0.0.1:8000", token="user-a")
    state = bind_session({}, client)
    state["fingerprint"] = "file-a"
    state["preview"] = preview()
    state["checked"] = True
    client.get_timetable.return_value = preview()
    return state, client


@pytest.mark.parametrize("name,size,monday", [
    ("x.png",1,"2026-09-07"), ("x.doc",MAX_BYTES+1,"2026-09-07"),
    ("x.docx",0,"2026-09-07"), ("x.doc",1,"2026-09-08"),
    ("x.doc",1,""), ("x.doc",1,None), ("x.doc",1,"not-a-date")])
def test_invalid_input(name,size,monday):
    with pytest.raises(ClientError):
        validate_upload(name,size,monday)


@pytest.mark.parametrize("name", ["课表.doc","课表.docx","课表.DOCX"])
def test_valid_input(name):
    validate_upload(name, MAX_BYTES, "2026-09-07")


def test_multipart_preserves_filename_date_bytes_and_auth():
    c = ApiClient("http://127.0.0.1:8000", "private-user-token")
    response = Mock()
    response.__enter__ = Mock(return_value=io.StringIO(json.dumps({"ok":True,"data":preview()})))
    response.__exit__ = Mock(return_value=False)
    c.opener = Mock()
    c.opener.open.return_value = response
    result = c.preview_timetable("课表.doc",b"private-sample-bytes","2026-09-07")
    request = c.opener.open.call_args.args[0]
    assert request.full_url.endswith("/v1/timetables/preview")
    assert "multipart/form-data" in request.get_header("Content-type")
    assert request.get_header("Authorization") == "Bearer private-user-token"
    assert 'filename="课表.doc"'.encode() in request.data
    assert b"private-sample-bytes" in request.data and b"2026-09-07" in request.data
    assert b"user_id" not in request.data and result["preview_id"] == "tt_test"


def test_preview_request_never_writes_confirmation():
    state, client = state_and_client()
    state["preview"] = None
    client.preview_timetable.return_value = preview()
    queue(state,"preview")
    execute(state,client,"课表.doc",b"sample","2026-09-07")
    client.preview_timetable.assert_called_once()
    client.confirm_timetable.assert_not_called()
    assert state["result"] is None and can_confirm(state)


def test_conflict_cannot_queue_confirmation():
    state, client = state_and_client()
    state["preview"]["status"] = "blocked"
    state["preview"]["can_confirm"] = False
    state["preview"]["summary"]["conflict_count"] = 1
    queue(state,"confirm")
    execute(state,client)
    client.confirm_timetable.assert_not_called()


def test_repeated_click_only_one_batch_confirm():
    state, client = state_and_client()
    client.confirm_timetable.return_value = {"status":"applied","created_count":1,"skipped_count":0}
    queue(state,"confirm")
    queue(state,"confirm")
    execute(state,client)
    queue(state,"confirm")
    execute(state,client)
    client.confirm_timetable.assert_called_once_with("tt_test")


@pytest.mark.parametrize("error", [ClientError("超时"),ClientError("格式错误"),ClientError("不可用",code="PARSER_NOT_AVAILABLE")])
def test_unknown_result_queries_original_id_and_does_not_claim_success(error):
    state, client = state_and_client()
    client.confirm_timetable.side_effect = error
    queue(state,"confirm")
    execute(state,client)
    assert state["result"] is None and state["unknown"] and not can_confirm(state)
    client.get_timetable.assert_called_once_with("tt_test")
    queue(state,"preview")
    queue(state,"confirm")
    execute(state,client)
    client.confirm_timetable.assert_called_once()
    client.preview_timetable.assert_not_called()


def test_query_recovers_applied_with_real_counts():
    state, client = state_and_client()
    client.confirm_timetable.side_effect = ClientError("超时")
    applied = preview()
    applied.update(status="applied",can_confirm=False,applied={"created_count":1,"skipped_count":0})
    client.get_timetable.return_value = applied
    queue(state,"confirm")
    execute(state,client)
    assert state["result"]["created_count"] == 1 and not state["unknown"]
    assert not can_confirm(state)


def test_query_failure_can_recover_without_resubmission():
    state, client = state_and_client()
    client.confirm_timetable.side_effect = ClientError("断线")
    client.get_timetable.side_effect = ClientError("断线")
    queue(state,"confirm")
    execute(state,client)
    assert state["unknown"] and not state["checked"]
    client.get_timetable.side_effect = None
    applied = preview()
    applied.update(status="applied",can_confirm=False,applied={"created_count":0,"skipped_count":1})
    client.get_timetable.return_value = applied
    queue(state,"check")
    execute(state,client)
    assert state["result"]["skipped_count"] == 1
    client.confirm_timetable.assert_called_once()


def test_expired_draft_disables_confirm():
    state,client = state_and_client()
    expired = preview()
    expired.update(status="expired",can_confirm=False)
    client.get_timetable.return_value = expired
    reconcile(state,client)
    assert not can_confirm(state)


@pytest.mark.parametrize("fingerprint", ["different-file","different-date",None])
def test_changed_input_invalidates_old_preview(fingerprint):
    state,client = state_and_client()
    change_input(state,fingerprint)
    queue(state,"confirm")
    execute(state,client)
    assert state["preview"] is None
    client.confirm_timetable.assert_not_called()


def test_unknown_result_preserves_original_id_after_input_change():
    state,client = state_and_client()
    state["unknown"] = True
    change_input(state,"different-file")
    assert state["preview"]["preview_id"] == "tt_test" and not can_confirm(state)


def test_identity_and_service_change_clear_preview_and_uploaded_widgets():
    session = {}
    a = ApiClient("http://127.0.0.1:8000","user-a")
    state = bind_session(session,a)
    state["preview"] = preview()
    session["tt_file"] = "private-upload"
    session["tt_monday"] = date(2026,9,7)
    b = ApiClient("http://127.0.0.1:8000","user-b")
    assert bind_session(session,b)["preview"] is None
    assert "tt_file" not in session and "tt_monday" not in session
    state = bind_session(session,b)
    state["preview"] = preview()
    assert bind_session(session,ApiClient("http://127.0.0.1:8001","user-b"))["preview"] is None
    assert "user-b" not in repr(session)


def test_separate_sessions_do_not_share_drafts():
    c = ApiClient("http://127.0.0.1:8000","user-a")
    a,b = {},{}
    bind_session(a,c)["preview"] = preview()
    assert bind_session(b,c)["preview"] is None


@pytest.mark.parametrize("mutation", [
    lambda p:p.update(can_confirm=True,status="blocked"),
    lambda p:p["summary"].update(total_sessions=200),
    lambda p:p["rows"][0].update(teacher=None),
    lambda p:p["rows"][0].update(weekday=0),
    lambda p:p["summary"].update(conflict_count=1),
])
def test_bad_responses_cannot_enable_confirmation(mutation):
    p = preview()
    mutation(p)
    with pytest.raises(ClientError):
        validate_preview(p)


def test_no_mock_success_when_real_backend_fails():
    c = ApiClient("http://127.0.0.1:8000","a")
    c.opener = Mock()
    c.opener.open.side_effect = URLError("offline")
    with pytest.raises(ClientError):
        c.preview_timetable("课表.doc",b"file","2026-09-07")
    assert not hasattr(DemoClient(initial_workspace()),"preview_timetable")


def test_backend_without_import_endpoint_is_explicitly_unavailable():
    c = ApiClient("http://127.0.0.1:8000","a")
    c.opener = Mock()
    c.opener.open.side_effect = HTTPError("http://127.0.0.1:8000/v1/timetables/preview",404,"missing",{},io.BytesIO(b'{"detail":"Not Found"}'))
    with pytest.raises(ClientError,match="暂不可用") as error:
        c.preview_timetable("课表.doc",b"file","2026-09-07")
    assert error.value.code == "TIMETABLE_NOT_AVAILABLE"


def test_input_clear_retains_last_id_for_readonly_query():
    state,client=state_and_client()
    change_input(state,None)
    assert state['preview'] is None and not can_confirm(state)
    assert state['last_preview_id']=='tt_test'
    from web.timetable import lookup_import
    p=preview(); p.update(status='applied',can_confirm=False,applied={'created_count':0,'skipped_count':1})
    client.get_timetable.return_value=p
    lookup_import(state,client,'tt_test')
    assert state['lookup_result']['applied']['skipped_count']==1
    assert state['preview'] is None and not can_confirm(state)
    client.confirm_timetable.assert_not_called()
    client.preview_timetable.assert_not_called()


def test_readonly_lookup_ready_never_enables_old_confirmation():
    from web.timetable import lookup_import
    state,client=state_and_client()
    change_input(state,None)
    lookup_import(state,client,'tt_test')
    assert state['lookup_result']['status']=='ready'
    assert not can_confirm(state)
    queue(state,'confirm'); execute(state,client)
    client.confirm_timetable.assert_not_called()


def test_failed_lookup_clears_stale_success_and_identity_clears_history():
    from web.timetable import lookup_import
    state,client=state_and_client()
    state['lookup_result']=preview()
    client.get_timetable.side_effect=ClientError('不存在或不属于当前用户',code='TIMETABLE_NOT_FOUND')
    lookup_import(state,client,'tt_test')
    assert state['lookup_result'] is None and state['lookup_error']
    state=bind_session({'timetable_import':state},ApiClient('http://127.0.0.1:8000','new-user'))
    assert not state['last_preview_id'] and state['lookup_result'] is None


def test_same_id_lookup_recovers_unknown_without_confirmation():
    from web.timetable import lookup_import
    state,client=state_and_client()
    state['unknown']=True; state['attempted']=True
    p=preview();p.update(status='applied',can_confirm=False,applied={'created_count':1,'skipped_count':0})
    client.get_timetable.return_value=p
    lookup_import(state,client,'tt_test')
    assert state['result']['created_count']==1 and not state['unknown']
    client.get_timetable.assert_called_once_with('tt_test')
    client.confirm_timetable.assert_not_called()
