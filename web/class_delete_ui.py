"""Delete individual sessions or clear the signed-in user's timetable."""
from hashlib import sha256

import streamlit as st

from web.client import ClientError, TZ, parse_time
from web.timetable import change_input


def _can_delete(sessions, import_state):
    if import_state and (import_state.get('unknown') or import_state.get('phase') != 'idle'):
        st.warning('请先查询并核实正在处理的导入结果，再删除课程。')
        return False
    if not sessions:
        st.info('当前没有可删除的课次。')
        return False
    if any(type(s.get('version')) is not int or s['version'] < 1 for s in sessions):
        st.info('当前后端尚未支持课次删除，请先更新后端服务。')
        return False
    return True


def _invalidate_import_preview(state):
    if state:
        # Even blocked previews must be regenerated against the updated timetable.
        change_input(state, None)
        state.update(preview=None, result=None, attempted=False, checked=False,
                     lookup_result=None, error='')


def render_clear_schedule(client, sessions, scope):
    import_state = st.session_state.get('timetable_import')
    if not _can_delete(sessions, import_state):
        return
    count = len(sessions)
    if count > 5000:
        st.warning('一次最多清除 5000 个课次。')
        return
    st.warning(f'将清除当前账号全部日期的 {count} 个课次。待办、考试和已有学习计划会保留。')
    targets = sorted((row['id'], row['version']) for row in sessions)
    fingerprint = sha256(repr((scope, targets)).encode()).hexdigest()
    checked = st.checkbox('我确认清除以上全部课次', key='board_clear_confirm_' + fingerprint)
    confirm, cancel = st.columns(2)
    if cancel.button('取消', key='board_clear_cancel'):
        st.session_state['board_clear_schedule_open'] = False
        st.rerun()
    if confirm.button('确认清空', key='board_clear_submit', disabled=not checked) and checked:
        st.session_state['board_clear_schedule_open'] = False
        try:
            result = client.delete_classes(sessions)
        except ClientError as exc:
            st.session_state['board_error'] = str(exc) + ' 请先核对重新读取的课表。'
        else:
            _invalidate_import_preview(import_state)
            st.session_state['board_success'] = result['message']
        st.rerun()


def render_delete(client, sessions):
    scope = 'demo' if client.is_demo else sha256((client.base + '|' + client.token).encode()).hexdigest()
    if st.session_state.get('class_delete_scope') != scope:
        for name in list(st.session_state):
            if name.startswith('class_delete_'):
                del st.session_state[name]
        st.session_state['class_delete_scope'] = scope
    with st.expander('删除某次课程', expanded=False):
        if client.is_demo:
            st.info('页面演示仅供查看，不能删除真实课次。请从企微进入个人看板。')
            return
        if st.session_state.get('class_delete_error'):
            st.warning(st.session_state['class_delete_error'])
        state = st.session_state.get('timetable_import')
        if not _can_delete(sessions, state):
            return
        options = sorted(sessions, key=lambda s: (s['start_at'], s['course'], s['id']))
        by_id = {s['id']: s for s in options}
        # A changed identity or list gets a new widget, never an old confirmation.
        fingerprint = sha256(repr((scope, [(s['id'], s['version']) for s in options])).encode()).hexdigest()
        def label(sid):
            s = by_id[sid]
            start = parse_time(s['start_at']).astimezone(TZ)
            end = parse_time(s['end_at']).astimezone(TZ)
            return f"{start:%Y-%m-%d %H:%M}—{end:%H:%M}  {s['course']}  {s['location'] or '地点未提供'}"
        sid = st.selectbox('选择要删除的某次课程（包含所有日期）', list(by_id),
                           index=None, placeholder='请选择具体日期和课程', format_func=label,
                           key='class_delete_select_' + fingerprint)
        st.caption('仅删除选定日期这一课次，不删除同名课程的其他日期。历史记录保留，已有学习计划不会自动重排。')
        if not sid:
            return
        selected = by_id[sid]
        st.write('准备删除：' + label(sid))
        key = sha256((fingerprint + sid).encode()).hexdigest()
        checked = st.checkbox('我确认删除以上这一次课程', key='class_delete_confirm_' + key)
        attempted = st.session_state.get('class_delete_attempted') == key
        if st.button('确认删除这次课', key='class_delete_submit', disabled=not checked or attempted):
            st.session_state['class_delete_attempted'] = key
            try:
                result = client.delete_classes([selected])
            except ClientError as exc:
                st.session_state['class_delete_error'] = str(exc) + ' 删除结果未核实，请重新读取课表；不会自动重复提交。'
                st.rerun()
            else:
                st.session_state.pop('class_delete_error', None)
                _invalidate_import_preview(state)
                st.session_state['board_success'] = (
                    f"已删除 {result['deleted_count']} 次课，已删除过 {result['already_deleted_count']} 次。"
                    '课表已重新读取；若要导入，请重新解析文件。')
                st.rerun()
        if attempted or st.session_state.get('class_delete_attempted') == key:
            if st.button('重新读取课表', key='class_delete_reload'):
                st.session_state.pop('class_delete_attempted', None)
                st.session_state.pop('class_delete_error', None)
                st.rerun()
