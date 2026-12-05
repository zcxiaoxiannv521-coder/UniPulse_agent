"""课表导入界面。API 未接入时只显示不可用入口。"""
from datetime import date
from hashlib import sha256

import streamlit as st
from web.client import ClientError, TZ, parse_time
from web.timetable import (bind_session, change_input, can_confirm, queue,
                           reconcile, execute, validate_upload, lookup_import, ROW_STATES)


def _view_range(result):
    first = date.fromisoformat(result["date_from"])
    st.session_state["tt_view_week"] = first
    st.session_state["course_day"] = first


def _abandon(state):
    change_input(state, None)
    state["preview"] = None
    state["result"] = None


def render_import(client):
    state = bind_session(st.session_state, client)
    st.subheader("导入课表")
    st.caption("仅支持当前学校导出的特定 Word 课表格式（.doc / .docx），不超过 20MB；不支持截图或任意 Word 排版。")
    unavailable = client.is_demo
    if unavailable:
        st.info("当前为演示模式，Word 课表导入暂不可用。连接 B 的课表导入服务后才能解析和保存；这里不会模拟导入成功。")
    busy = state["phase"] != "idle"
    frozen = busy or state["unknown"]
    uploaded = st.file_uploader("选择 Word 课表", type=["doc", "docx"], max_upload_size=20,
                                key="tt_file", disabled=unavailable or frozen)
    monday = st.date_input("学期第1周周一", value=None, key="tt_monday", format="YYYY-MM-DD",
                           min_value=date(2000, 1, 1), max_value=date(2100, 12, 31),
                           disabled=unavailable or frozen,
                           help="请按学校校历填写；一般开学日期不一定是第1周周一。2026-09-07 仅为示例。")
    st.caption("请按学校校历填写；一般开学日期不一定是第1周周一。日期不会从文件名或当前日期自动推算。")
    valid, fingerprint, data = False, None, None
    if uploaded is not None and monday is not None:
        try:
            validate_upload(uploaded.name, uploaded.size, monday.isoformat())
            data = uploaded.getvalue()
            fingerprint = sha256(uploaded.name.encode() + b"\0" + data + monday.isoformat().encode()).hexdigest()
            valid = True
        except ClientError as exc:
            st.error(str(exc))
    elif monday is not None and monday.weekday() != 0:
        st.error("学期第1周周一必须选择周一。")
    if not busy:
        had_preview = bool(state["preview"])
        old = state["fingerprint"]
        change_input(state, fingerprint)
        if had_preview and old != fingerprint and not state["unknown"]:
            st.info("文件或起始日期已改变，旧预览已失效，请重新解析。")
    if state["preview"] and not busy:
        reconcile(state, client)  # 每次回到页面、刷新或交互都重新核对服务端身份/草稿状态。
    st.button("解析并预览", type="primary", key="tt_parse", disabled=unavailable or not valid or busy or state["unknown"] or state["attempted"],
              on_click=queue, args=(state, "preview"))
    p, result = state["preview"], state["result"]
    if p:
        st.caption("导入编号：" + p["preview_id"])
        if p["status"] != "applied":
            st.info("此时尚未写入正式课表。")
        st.write("学期：" + (p["term_label"] or "未提供"))
        st.write("文件：" + p["source_filename"])
        st.write("第1周周一：" + p["first_week_monday"])
        st.caption(f"课次日期范围：{p['date_from']} 至 {p['date_to']}；草稿有效至 {parse_time(p['expires_at']).astimezone(TZ):%Y-%m-%d %H:%M}（后端时间）")
        labels = [("课程种类", "unique_courses"), ("总课次", "total_sessions"), ("准备新增", "new_count"),
                  ("重复跳过", "duplicate_count"), ("存在冲突", "conflict_count"), ("缺地点课次", "missing_location_count")]
        cols = st.columns(3)
        for index, (label, key) in enumerate(labels):
            cols[index % 3].metric(label, p["summary"][key])
        st.caption("总课次及新增、重复、冲突、缺地点数量按实际展开课次统计。")
        if p["status"] == "applied":
            st.caption("以下是原解析预览明细；实际导入数量以确认结果为准。")
        st.dataframe([{"课程":r["course"], "教师":r["teacher"] or "未提供", "地点":r["location"] or "未提供",
                       "周次":f"第{r['week']}周", "星期":"周"+"一二三四五六日"[r["weekday"]-1],
                       "开始时间":parse_time(r["start_at"]).astimezone(TZ).strftime("%Y-%m-%d %H:%M"),
                       "结束时间":parse_time(r["end_at"]).astimezone(TZ).strftime("%Y-%m-%d %H:%M"),
                       "处理状态":ROW_STATES[r["status"]], "原因":r["reason"]} for r in p["rows"]],
                      hide_index=True, width="stretch")
        if p["status"] == "blocked":
            st.error(p["blocked_reason"] or "存在冲突，不能确认导入。")
            st.caption("若与已录入的旧课冲突，可在课表下方展开“删除某次课程”，核对后删除旧课，再重新解析文件。文件内部课次互相冲突时，请先修改源文件。")
        if p["status"] == "expired":
            st.warning("草稿已过期，不能继续确认。请取消后重新解析。")
        if state["unknown"]:
            st.warning("确认结果尚未核实，不能再次确认或重新上传。请查询原草稿状态；若仍未确认，稍后再查或联系 B 核对导入编号。")
        if not result:
            a, b, c = st.columns(3)
            a.button("确认导入", key="tt_confirm", disabled=not can_confirm(state), on_click=queue, args=(state, "confirm"))
            b.button("取消", key="tt_cancel", disabled=busy or state["unknown"], on_click=_abandon, args=(state,))
            c.button("查询导入状态", key="tt_check", disabled=busy, on_click=queue, args=(state, "check"))
            st.caption("取消仅放弃当前页面草稿；服务端未确认草稿在30分钟后过期，不会写入课程。")
    if state["error"]:
        st.error(state["error"])
    if result:
        st.success(f"已导入 {result['created_count']} 次课，跳过 {result['skipped_count']} 条重复课次。")
        st.caption(f"导入范围：{result['date_from']} 至 {result['date_to']}。课表来自重新读取的共享后端数据。")
        st.button("查看导入日期范围", key="tt_view_result", on_click=_view_range, args=(result,))
    with st.container(border=True):
        st.subheader("查询已有导入")
        st.caption("按原导入编号核对结果，不会重新上传或提交。清空文件或切换页面后仍可查询；整页刷新后可手动填写编号。")
        with st.form("tt_lookup_form"):
            lookup_id = st.text_input("导入编号", value=state.get("last_preview_id") or "", key="tt_lookup_id",
                                      placeholder="tt_ 开头的导入编号", disabled=unavailable or busy)
            queried = st.form_submit_button("查询已有导入状态", disabled=unavailable or busy)
        if queried:
            with st.spinner("正在核对原导入结果…"):
                lookup_import(state, client, lookup_id.strip())
        if state.get("lookup_error"):
            st.error(state["lookup_error"])
        found = state.get("lookup_result")
        if found:
            st.caption(f"编号：{found['preview_id']} · 文件：{found['source_filename']}")
            if found["status"] == "applied":
                counts = found["applied"]
                st.success(f"原导入已核实：新增 {counts['created_count']} 次课，跳过 {counts['skipped_count']} 条重复课次。")
                st.caption(f"导入范围：{found['date_from']} 至 {found['date_to']}")
                st.button("查看已核实导入的课表", key="tt_lookup_view", on_click=_view_range, args=(found,))
            elif found["status"] == "ready":
                st.info("该草稿尚未确认。此处仅查询，不会提交导入；需要继续导入时请核对文件和日期并重新解析。")
            elif found["status"] == "blocked":
                st.error(found["blocked_reason"] or "该草稿存在冲突，不能导入。")
            else:
                st.warning("该草稿已过期，不能确认；已保存的正式课表不受影响。")
    if state.get("request"):
        with st.spinner("正在解析并生成预览…" if state["phase"] == "preview" else "正在确认或查询导入结果，请勿重复点击…"):
            execute(state, client, uploaded.name if uploaded else None, data, monday.isoformat() if monday else None)
        st.rerun()  # app 顶部重新读取 workspace，失败时仍保留导入状态供重连。

