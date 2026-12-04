"""明确展示删除范围后调用 B；不写网页本地课表。"""
import hashlib
import json

import streamlit as st

from web.client import ClientError, TZ, parse_time


def render_delete(client, sessions):
    with st.expander("删除课次 / 清空课表", expanded=False):
        if client.is_demo:
            st.info("连接个人看板后才能删除正式课次。")
            return
        scope = hashlib.sha256((client.base + '|' + client.token).encode()).hexdigest()
        if st.session_state.get('tt_delete_scope') != scope:
            for key in list(st.session_state):
                if key.startswith('tt_delete_'):
                    del st.session_state[key]
            st.session_state['tt_delete_scope'] = scope
        if not sessions:
            st.info("当前课表没有可删除的课次。")
            return
        if any(type(s.get('version')) is not int or s['version'] < 1 for s in sessions):
            st.info("当前后端尚未支持课次删除，请联系 B 部署支持版本。")
            return
        mode = st.radio("删除范围", ["选择课次", "清空当前课表"], key='tt_delete_mode')
        by_id = {s['id']: s for s in sessions}

        def label(sid):
            s = by_id[sid]
            start = parse_time(s['start_at']).astimezone(TZ)
            end = parse_time(s['end_at']).astimezone(TZ)
            return f"{start:%Y-%m-%d %H:%M}–{end:%H:%M} {s['course']} {s['location']}"

        if mode == '选择课次':
            ids = st.multiselect("选择要删除的课次", list(by_id), format_func=label,
                                 key='tt_delete_selection')
        else:
            ids = list(by_id)
            st.warning("将删除当前账号全部日期的课次，包括过去和未来课次。")
        selected = [by_id[sid] for sid in ids]
        if not selected:
            return
        if len(selected) > 5000:
            st.warning("一次最多删除 5000 个课次，请分批选择。")
            return
        st.write(f"准备删除 {len(selected)} 个课次：")
        st.dataframe([{'课次': label(s['id'])} for s in selected], hide_index=True, width='stretch')
        st.caption("历史记录仍保留；已有学习计划不会自动重排。其他账号的课表不受影响。")
        # 账号、目标集合或课次版本变化后，必须重新勾选确认。
        fingerprint = hashlib.sha256(json.dumps(
            [scope, mode, sorted((s['id'], s['version']) for s in selected)]
        ).encode()).hexdigest()
        checked = st.checkbox(f"我确认删除以上 {len(selected)} 个课次", key='tt_delete_confirm_' + fingerprint)
        if st.button("确认删除课次", disabled=not checked, key='tt_delete_submit'):
            try:
                result = client.delete_classes(selected)
                st.session_state['flash'] = result['message']
            except ClientError as exc:
                st.session_state['flash_error'] = str(exc) + " 请刷新课表核对结果。"
            st.rerun()
