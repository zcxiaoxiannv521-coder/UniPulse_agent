"""UniPulse 单页：课表与待办，正式数据始终来自 B。"""
from datetime import timedelta
from hashlib import sha256
from html import escape
from pathlib import Path
import os
import sys

repo_root = str(Path(__file__).resolve().parents[1])
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

import streamlit as st
from web.client import ClientError, TZ, accept_access_link, clear_access, make_client, parse_time, week_bounds, workspace_now
from web.school_schedule import week_grid
from web.settings import get_api_base, local_test_token

st.set_page_config(page_title='UniPulse · 我的校园', page_icon='🟠', layout='wide', initial_sidebar_state='collapsed')
st.html('<style>' + Path(__file__).with_name('board_style.css').read_text(encoding='utf-8') + '</style>')


def complete_task(client, task, version):
    payload = {'status': 'done', 'remaining_minutes': 0, 'feedback': '在网页标记完成'}
    if 'actual_minutes' in task:
        payload['actual_minutes'] = task['actual_minutes']  # 保留原累计值，不虚构学习用时。
    try:
        client.record_progress(task['id'], payload, version)
        st.session_state['board_success'] = '已完成'
    except ClientError as exc:
        st.session_state['board_error'] = str(exc) + ' 请核对任务状态。'


def move_week(delta):
    st.session_state['board_week_offset'] = st.session_state.get('board_week_offset', 0) + delta


def this_week():
    st.session_state['board_week_offset'] = 0


def render_task(task, client, version, scope, now):
    done = task['status'] == 'done'
    key = 'board_done_' + sha256((scope + '|' + task['id']).encode()).hexdigest()
    st.session_state[key] = done  # 重读 B 后恢复真实状态，失败时不保留假勾选。
    with st.container(key='task-row-' + sha256(task['id'].encode()).hexdigest()[:12]):
        st.checkbox(task['title'], key=key, disabled=done,
                    on_change=complete_task, args=(client, task, version))
        if task.get('due_at'):
            due = parse_time(task['due_at']).astimezone(TZ)
            deadline = due.strftime('%m月%d日 %H:%M') + ' 截止'
            if due < now and not done:
                deadline = '已逾期 · ' + deadline
        else:
            deadline = '未设截止时间'
        if done:
            deadline = '已完成' + (' · ' + deadline if task.get('due_at') else '')
        elif task['status'] == 'doing':
            deadline = '进行中 · ' + deadline
        st.caption(deadline)
        if task.get('notes'):
            st.caption(task['notes'])


api_mode = bool(get_api_base())
if api_mode:
    try:
        accept_access_link(st.session_state, st.query_params, get_api_base())
    except ClientError as exc:
        st.error(str(exc))
        st.stop()
if api_mode and not st.session_state.get('api_token') and not local_test_token():
    st.info('请从企微重新获取个人看板链接。普通浏览器刷新后可能需要重新登录。')
    if os.getenv('UNIPULSE_LOCAL_TEST') == '1':
        with st.form('access_form'):
            token = st.text_input('本地测试凭据', type='password')
            if st.form_submit_button('读取我的工作台') and token.strip():
                st.session_state['api_token'] = token.strip()
                st.rerun()
    st.stop()
try:
    client = make_client(st.session_state)
    workspace = client.snapshot()
    now = workspace_now(workspace, client.is_demo).astimezone(TZ)
except ClientError as exc:
    if api_mode and exc.status == 401:
        clear_access(st.session_state)
        st.error('登录状态已失效，请从企微重新获取个人看板链接。')
    elif api_mode and exc.status == 403:
        st.error('当前看板会话没有访问该功能的权限。')
    else:
        st.error(str(exc))
    st.stop()

scope = 'demo' if client.is_demo else sha256((client.base + '|' + client.token).encode()).hexdigest()
if st.session_state.get('board_scope') != scope:
    for key in list(st.session_state):
        if key.startswith('board_'):
            del st.session_state[key]
    st.session_state['board_scope'] = scope

name = escape(workspace['profile']['display_name'])
st.markdown(f'<header class="board-mast"><div class="wordmark"><span class="pulse-mark">∿</span> UniPulse <span class="mast-divider">/</span><span class="mast-label">我的校园</span></div><span class="profile-name">{name}</span></header>', unsafe_allow_html=True)
st.markdown(f'<div class="board-intro"><div class="eyebrow">TODAY · {now:%Y.%m.%d}</div><h1>课表与待办，一眼就清楚<b class="title-dot">。</b></h1></div>', unsafe_allow_html=True)
if 'board_success' in st.session_state:
    st.success(st.session_state.pop('board_success'))
if 'board_error' in st.session_state:
    st.error(st.session_state.pop('board_error'))

today = now.date()
monday = week_bounds(today)[0] + timedelta(weeks=st.session_state.get('board_week_offset', 0))
sunday = monday + timedelta(days=6)
with st.container(key='board-layout'):
    left, right = st.columns([2.2, 1], gap='medium')
    with left, st.container(key='schedule-panel'):
        st.markdown('<div class="panel-heading"><span class="eyebrow">WEEKLY SCHEDULE</span><h2>我的课表</h2></div>', unsafe_allow_html=True)
        label, prev, current, nxt = st.columns([4, 1, 1, 1], vertical_alignment='center')
        with label:
            st.markdown(f'<div class="week-label">{monday:%Y年%m月%d日} — {sunday:%m月%d日}</div>', unsafe_allow_html=True)
        with prev:
            st.button('上周', on_click=move_week, args=(-1,), width='stretch')
        with current:
            st.button('本周', on_click=this_week, width='stretch')
        with nxt:
            st.button('下周', on_click=move_week, args=(1,), width='stretch')
        st.markdown(week_grid(workspace['classes'], monday, today), unsafe_allow_html=True)
    with right, st.container(key='tasks-panel'):
        active = [t for t in workspace['tasks'] if t['status'] != 'done']
        finished = [t for t in workspace['tasks'] if t['status'] == 'done']
        st.markdown(f'<div class="panel-heading"><span class="eyebrow">TO-DO LIST</span><h2>我的待办 <span class="task-count">{len(active)}</span></h2></div>', unsafe_allow_html=True)
        if not active:
            st.markdown('<div class="tasks-empty"><span>✓</span><p>暂无未完成任务</p></div>', unsafe_allow_html=True)
        for task in active:
            render_task(task, client, workspace['version'], scope, now)
        if finished:
            st.markdown(f'<div class="finished-heading">已完成 · {len(finished)}</div>', unsafe_allow_html=True)
            for task in finished:
                render_task(task, client, workspace['version'], scope, now)

st.caption('当前为演示数据，仅用于页面预览。' if client.is_demo else 'UniPulse · 课表与任务来自你的个人工作台')
