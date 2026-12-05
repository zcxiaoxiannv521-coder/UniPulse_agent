from streamlit.testing.v1 import AppTest

HARNESS='''
import streamlit as st
from web.class_delete_ui import render_delete
from web.client import ClientError
class Fake:
 is_demo=False
 base='https://test.invalid'
 token='test-only'
 def delete_classes(self,selected):
  st.session_state['calls']=st.session_state.get('calls',0)+1
  if st.session_state.get('fail'):raise ClientError('测试断线')
  st.session_state['removed']=True
  return {'deleted_count':1,'already_deleted_count':0}
s={'id':'cs_test','version':1,'course':'测试课程','start_at':'2026-12-05T08:00:00+08:00','end_at':'2026-12-05T09:40:00+08:00','location':'教室'}
render_delete(Fake(), [] if st.session_state.get('removed') else [s])
'''
def choose(a):
 a.selectbox[0].select('cs_test').run()
 assert a.button[0].disabled
 a.checkbox[0].check().run()
 return a

def test_confirm_then_invalidate_preview():
 a=AppTest.from_string(HARNESS).run()
 a.session_state['timetable_import']={'scope':'test','unknown':False,'phase':'idle','fingerprint':'old','preview':{'preview_id':'tt_old'},'last_preview_id':'tt_old'}
 choose(a).button[0].click().run()
 assert not a.exception
 assert a.session_state['calls']==1
 assert a.session_state['timetable_import']['preview'] is None
 assert not a.selectbox
 a.run(); assert a.session_state['calls']==1

def test_failure_never_success_or_automatic_retry():
 a=AppTest.from_string(HARNESS).run();a.session_state['fail']=True
 choose(a).button[0].click().run();assert not a.exception
 assert a.warning and a.button[0].disabled
 a.run();assert a.session_state['calls']==1
 assert 'board_success' not in a.session_state

def test_unknown_import_blocks_deletion():
 a=AppTest.from_string(HARNESS).run()
 a.session_state['timetable_import']={'unknown':True,'phase':'idle'}
 a.run();assert a.warning and not a.selectbox

def test_demo_cannot_delete():
 a=AppTest.from_string(HARNESS.replace('is_demo=False','is_demo=True')).run()
 assert a.info and not a.selectbox

def test_identity_switch_clears_old_selection_and_attempt():
 a=AppTest.from_string(HARNESS).run()
 choose(a)
 a.session_state['class_delete_attempted']='old-attempt'
 a.session_state['class_delete_scope']='different-user'
 a.run()
 assert a.selectbox[0].value is None
 assert not a.checkbox
 assert 'class_delete_attempted' not in a.session_state
