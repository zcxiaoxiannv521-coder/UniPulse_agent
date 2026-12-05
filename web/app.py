"""UniPulse 单页：课表与待办，正式数据始终来自 B。"""
from datetime import date, datetime, timedelta
from hashlib import sha256
from html import escape
from pathlib import Path
import os
import sys

repo_root = str(Path(__file__).resolve().parents[1])
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

import streamlit as st
from web.client import DemoClient, initial_workspace, ClientError, TZ, accept_access_link, clear_access, make_client, parse_time, week_bounds, workspace_now
from web.school_schedule import week_grid
from web.settings import get_api_base, local_test_token
from web.timetable_ui import render_import
from web.class_delete_ui import render_clear_schedule, render_delete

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


def toggle_panel(key):
    st.session_state[key] = not st.session_state.get(key, False)


def close_task_dialog():
    st.session_state['board_task_form'] = False


@st.dialog('添加待办', width='large', on_dismiss=close_task_dialog)
def task_form(client, today):
    with st.form('board_new_task'):
        date_box, title_box = st.columns(2, gap='small')
        with date_box:
            due = st.date_input('日期', value=today, format='YYYY/MM/DD', label_visibility='collapsed')
        with title_box:
            title = st.text_input('待办事项', placeholder='添加待办事项', max_chars=120, label_visibility='collapsed')
        time_box, notes_box = st.columns(2, gap='small')
        with time_box:
            due_time = st.time_input('截止时间', value=None, step=60, label_visibility='collapsed')
        with notes_box:
            notes = st.text_input('备注', placeholder='备注（选填）', max_chars=2000, label_visibility='collapsed')
        if st.form_submit_button('添加', type='primary', width='stretch'):
            if due is None:
                st.error('请选择日期。')
                return
            if not title.strip():
                st.error('请填写任务标题。')
                return
            payload = {'title': title.strip(), 'detail': notes.strip() or None, 'source': 'manual'}
            if due_time is not None:
                payload['due_at'] = datetime.combine(due, due_time, TZ).isoformat()
            else:
                payload['due_at'] = due.isoformat()
            try:
                client.create_task(payload)
            except ClientError as exc:
                st.error(str(exc))
                if exc.status is None or exc.status >= 500:
                    st.warning('保存结果尚未确认，请先刷新核对任务列表，不要重复提交。')
            else:
                st.session_state['board_task_form'] = False
                st.session_state['board_success'] = '已记下（仅本次演示）' if client.is_demo else '已记下'
                st.rerun()


def render_task(task, client, version, scope, now):
    done = task['status'] == 'done'
    key = 'board_done_' + sha256((scope + '|' + task['id']).encode()).hexdigest()
    st.session_state[key] = done  # 重读 B 后恢复真实状态，失败时不保留假勾选。
    with st.container(key='task-row-' + sha256(task['id'].encode()).hexdigest()[:12]):
        st.checkbox(task['title'], key=key, disabled=done or public_preview,
                    on_change=complete_task, args=(client, task, version))
        if task.get('start_at'):
            start = task['start_at']
            if len(start) == 10:
                st.caption('开始：' + date.fromisoformat(start).strftime('%m月%d日'))
            else:
                st.caption('开始：' + parse_time(start).astimezone(TZ).strftime('%m月%d日 %H:%M'))
        if task.get('due_at'):
            if len(task['due_at']) == 10:
                due = date.fromisoformat(task['due_at'])
                deadline = due.strftime('%m月%d日') + ' 截止'
                overdue = due < now.date()
            else:
                due = parse_time(task['due_at']).astimezone(TZ)
                deadline = due.strftime('%m月%d日 %H:%M') + ' 截止'
                overdue = due < now
            if overdue and not done:
                deadline = '已逾期 · ' + deadline
        else:
            deadline = '未设截止时间'
        if done:
            deadline = '已完成' + (' · ' + deadline if task.get('due_at') else '')
        elif task['status'] == 'doing':
            deadline = '进行中 · ' + deadline
        st.caption(deadline)
        notes = task.get('notes') or task.get('detail')
        if notes:
            st.caption(notes)


# Public preview is an explicit, read-only fixture view; it never selects an API client.
public_preview = st.session_state.get('public_page_preview', False)
# A fresh personal link always follows the existing authentication path.
if any(key in st.query_params for key in ('code', 'token')) or st.session_state.get('api_token'):
    public_preview = False
    st.session_state.pop('public_page_preview', None)
api_mode = bool(get_api_base())
if api_mode and not public_preview:
    try:
        accept_access_link(st.session_state, st.query_params, get_api_base())
    except ClientError as exc:
        st.error(str(exc))
        st.stop()
if api_mode and not public_preview and not st.session_state.get('api_token') and not local_test_token():
    st.info('请从企微重新获取个人看板链接。普通浏览器刷新后可能需要重新登录。')
    st.caption('只想看看页面？无需企业微信，演示不会读取任何个人数据。')
    if st.button('查看页面演示', type='primary'):
        st.session_state['public_page_preview'] = True
        st.rerun()
    if os.getenv('UNIPULSE_LOCAL_TEST') == '1':
        with st.form('access_form'):
            token = st.text_input('本地测试凭据', type='password')
            if st.form_submit_button('读取我的工作台') and token.strip():
                st.session_state['api_token'] = token.strip()
                st.rerun()
    st.stop()
try:
    client = DemoClient(initial_workspace()) if public_preview else make_client(st.session_state)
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

if public_preview:
    st.info('页面演示：以下均为脱敏示例，仅供查看，不连接真实后台，也不调用 Agent。')
    if st.button('退出页面演示'):
        st.session_state.pop('public_page_preview', None)
        for key in list(st.session_state):
            if key.startswith('board_'):
                del st.session_state[key]
        st.rerun()
name = '演示访客' if public_preview else escape(workspace['profile']['display_name'])
st.markdown(f'<header class="board-mast"><div class="wordmark"><span class="pulse-mark">∿</span> UniPulse <span class="mast-divider">/</span><span class="mast-label">我的校园</span></div><span class="profile-name">{name}</span></header>', unsafe_allow_html=True)
st.markdown(f'<div class="board-intro"><div class="eyebrow">TODAY · {now:%Y.%m.%d}</div><h1>课表与待办，一眼就清楚<b class="title-dot">。</b></h1></div>', unsafe_allow_html=True)
if 'board_success' in st.session_state:
    st.success(st.session_state.pop('board_success'))
if 'board_error' in st.session_state:
    st.error(st.session_state.pop('board_error'))

today = now.date()
import_day = st.session_state.pop('tt_view_week', None)
if import_day is not None:
    st.session_state['board_week_offset'] = (week_bounds(import_day)[0] - week_bounds(today)[0]).days // 7
monday = week_bounds(today)[0] + timedelta(weeks=st.session_state.get('board_week_offset', 0))
sunday = monday + timedelta(days=6)
with st.container(key='board-layout'):
    left, right = st.columns([2.2, 1], gap='medium')
    with left, st.container(key='schedule-panel'):
        sessions = workspace['classes']
        with st.container(key='schedule-heading'):
            header = st.columns([9, 1] if client.is_demo else [6, 2, 1], vertical_alignment='center')
            heading, add = header[0], header[-1]
            heading.markdown('<div class="panel-heading"><span class="eyebrow">WEEKLY SCHEDULE</span><h2>我的课表</h2></div>', unsafe_allow_html=True)
            if not client.is_demo:
                header[1].button('清空课表', key='board_clear_schedule', disabled=not sessions,
                                 on_click=toggle_panel, args=('board_clear_schedule_open',))
            add.button('＋', key='board_upload_plus', help='上传课表', width='stretch', on_click=toggle_panel, args=('board_upload_form',))
        if not client.is_demo and sessions and st.session_state.get('board_clear_schedule_open'):
            render_clear_schedule(client, sessions, scope)
        if st.session_state.get('board_upload_form'):
            if client.is_demo:
                st.info('当前是演示预览，仅展示页面样式。正式上传需要连接 B，并从企微登录你的个人看板。')
            else:
                render_import(client)
        with st.container(key='week-controls'):
            label, prev, current, nxt = st.columns([4, 1, 1, 1], vertical_alignment='center')
            with label:
                st.markdown(f'<div class="week-label">{monday:%Y年%m月%d日} — {sunday:%m月%d日}</div>', unsafe_allow_html=True)
            with prev:
                st.button('上周', on_click=move_week, args=(-1,), width='stretch')
            with current:
                st.button('本周', on_click=this_week, width='stretch')
            with nxt:
                st.button('下周', on_click=move_week, args=(1,), width='stretch')
        st.markdown(week_grid(sessions, monday, today), unsafe_allow_html=True)
        render_delete(client, sessions)
    with right, st.container(key='tasks-panel'):
        active = [t for t in workspace['tasks'] if t['status'] != 'done']
        finished = [t for t in workspace['tasks'] if t['status'] == 'done']
        with st.container(key='task-heading'):
            heading, add = st.columns([9, 1], vertical_alignment='center')
            heading.markdown(f'<div class="panel-heading"><span class="eyebrow">TO-DO LIST</span><h2>我的待办 <span class="task-count">{len(active)}</span></h2></div>', unsafe_allow_html=True)
            add.button('＋', key='board_task_plus', disabled=public_preview, help='添加待办', width='stretch', on_click=toggle_panel, args=('board_task_form',))
        if not active:
            st.markdown('<div class="tasks-empty"><span>✓</span><p>暂无未完成任务</p></div>', unsafe_allow_html=True)
        for task in active:
            render_task(task, client, workspace['version'], scope, now)
        if finished:
            st.markdown(f'<div class="finished-heading">已完成 · {len(finished)}</div>', unsafe_allow_html=True)
            for task in finished:
                render_task(task, client, workspace['version'], scope, now)

st.caption('当前为演示数据，仅用于页面预览。' if client.is_demo else 'UniPulse · 课表与任务来自你的个人工作台')
if not public_preview and st.session_state.get('board_task_form'):
    task_form(client, today)


