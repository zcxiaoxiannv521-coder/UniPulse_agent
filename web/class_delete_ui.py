"""仅删除用户明确选择的单次课；不修改课程档案或其他日期。"""
from hashlib import sha256
import streamlit as st
from web.client import ClientError, TZ, parse_time
from web.timetable import change_input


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
        if state and (state.get('unknown') or state.get('phase') != 'idle'):
            st.warning('请先查询并核实正在处理的导入结果，再删除课程。')
            return
        if not sessions:
            st.info('当前没有可删除的课次。')
            return
        if any(type(s.get('version')) is not int or s['version'] < 1 for s in sessions):
            st.info('当前后端尚未支持课次删除，请先更新后端服务。')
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
                if state:
                    # Even blocked previews must be regenerated against the updated timetable.
                    change_input(state, None)
                    state.update(preview=None, result=None, attempted=False, checked=False,
                                 lookup_result=None, error='')
                st.session_state['board_success'] = (
                    f"已删除 {result['deleted_count']} 次课，已删除过 {result['already_deleted_count']} 次。"
                    '课表已重新读取；若要导入，请重新解析文件。')
                st.rerun()
        if attempted or st.session_state.get('class_delete_attempted') == key:
            if st.button('重新读取课表', key='class_delete_reload'):
                st.session_state.pop('class_delete_attempted', None)
                st.session_state.pop('class_delete_error', None)
                st.rerun()
