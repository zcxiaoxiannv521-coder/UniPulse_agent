"""模拟工具调用测试：工具暴露、原文传递、pending、确认与核验。

不调用真实 LLM；真实模型验收需在企微里单独执行。
"""
import asyncio
import json
import unittest
from pathlib import Path

import llm_client
from agent_tools import AgentHarness, AgentReply
from backend_client import BackendError
from task_store import TaskValidationError

SCOPE = json.dumps(["bot", "alice"])
NOTICE = "机器学习期末考试提前至 2026-12-02 14:00，复习范围不变。"


class FakeStore:
    path = Path("/tmp/fake_agent_state.sqlite3")

    def __init__(self):
        self.preview_calls = []
        self.confirm_calls = []
        self.workspace_result = {
            "events": [{"id": "ex_1", "title": "机器学习期末考试",
                        "start_at": "2026-12-02T14:00:00+08:00", "version": 2}],
            "plans": [{"id": "pl_2", "version": 2, "needs_adjustment": False}],
        }
        self.confirm_error = None

    def get_context(self, scope, text):
        return []

    def list_tasks(self, scope, status="active"):
        return {"tasks": [], "total": 0}

    def get_focus(self, scope):
        return None

    def get_pending(self, scope):
        return None

    def plan_preview(self, scope, notice_text, new_start, title=None, wecom_msg_id=None):
        self.preview_calls.append(dict(notice_text=notice_text, new_start=new_start,
                                       title=title, wecom_msg_id=wecom_msg_id))
        return {
            "notice": {"id": "nt_1", "text": notice_text},
            "exam": {"id": "ex_1", "title": "机器学习期末考试", "date": "2026-12-04"},
            "preview": {
                "id": "pv_1", "confirm_code": "T01", "expected_version": 1,
                "old": "2026-12-04T14:00:00+08:00", "new": new_start,
                "expires_at": "2026-11-30T09:30:00+08:00",
                "changes": [{"label": "移出：模拟练习", "before": "12-02 15:00–16:20",
                             "after": "不再安排"}],
                "capacity": {"required_minutes": 230, "kept_minutes": 150,
                             "unplaced_minutes": 80},
            },
        }

    def update_task_schedule(self, scope, title, start_at=None, due_at=None):
        self.update_calls = getattr(self, "update_calls", [])
        self.update_calls.append({"title": title, "start_at": start_at, "due_at": due_at})
        return {"message": f"已更新「{title}」的开始/截止时间。"}

    def confirm_exam_preview(self, scope, preview_id, expected_version=None):
        if self.confirm_error:
            raise self.confirm_error
        self.confirm_calls.append(preview_id)
        return {"duplicate": False, "applied": {
            "plan_id": "pl_2", "plan_version": 2,
            "exam": {"exam_id": "ex_1", "exam_version": 2,
                     "new_start_at": "2026-12-02T14:00:00+08:00"}}}

    def _workspace(self, scope):
        return self.workspace_result


class ExamToolTests(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.harness = AgentHarness(self.store, runtime=None)

    def test_preview_tool_exposed_in_both_modes(self):
        for notice_mode in (False, True):
            names = [t["function"]["name"] for t in self.harness.build_tools(notice_mode)]
            self.assertNotIn("preview_exam_change", names)
            self.assertIn("update_task_schedule", names)
            self.assertIn("save_tasks", names)

    def test_prompt_contains_reschedule_rules(self):
        prompt = llm_client.build_prompt(NOTICE, tools=[], task_context=None,
                                         persistent_context=None, notice_mode=True)
        for phrase in ("所有已保存事项",
                       "update_task_schedule",
                       "不要调用 preview_exam_change",
                       "没有明确新时间就追问"):
            self.assertIn(phrase, prompt)

    def test_ordinary_notices_are_directed_to_tasks(self):
        for text in ("本周五数据结构课程正常上课，请大家按时参加。",
                     "请同学们提交课程作业。"):
            prompt = llm_client.build_prompt(text, tools=[], task_context=None,
                                             persistent_context=None, notice_mode=True)
            self.assertIn("所有已保存事项", prompt)
            self.assertIn("update_task_schedule", prompt)

    def test_preview_passes_original_notice_and_new_start(self):
        reply = self.harness.execute_calls([{
            "function": {"name": "preview_exam_change",
                         "arguments": json.dumps({"notice_text": NOTICE,
                                                  "title": "机器学习",
                                                  "new_start": "2026-12-02T14:00:00+08:00"})}
        }], SCOPE, "msg_1", NOTICE, False, False)
        self.assertIn("目前只是改期预览", reply.text)
        self.assertIn("确认 T01", reply.text)
        self.assertEqual(self.store.preview_calls[0]["notice_text"], NOTICE)
        self.assertEqual(self.store.preview_calls[0]["wecom_msg_id"], "msg_1")

    def test_task_schedule_tool_updates_task_not_exam_preview(self):
        reply = self.harness.execute_calls([{
            "function": {"name": "update_task_schedule",
                         "arguments": json.dumps({
                             "title": "数据结构考试",
                             "start_at": "2026-12-06T17:00:00+08:00",
                             "due_at": "2026-12-06T19:00:00+08:00",
                         })}
        }], SCOPE, "msg_task_update", "数据结构考试改到下午五点了", False, False)
        self.assertIn("已更新", reply.text)
        self.assertEqual(self.store.update_calls[0]["title"], "数据结构考试")
        self.assertEqual(self.store.update_calls[0]["start_at"], "2026-12-06T17:00:00+08:00")
        self.assertEqual(self.store.preview_calls, [])

    def test_second_preview_refused_while_pending(self):
        self.harness.execute_calls([{
            "function": {"name": "preview_exam_change",
                         "arguments": json.dumps({"notice_text": NOTICE,
                                                  "new_start": "2026-12-02T14:00:00+08:00"})}
        }], SCOPE, "m1", NOTICE, False, False)
        with self.assertRaises(TaskValidationError):
            self.harness.execute_calls([{
                "function": {"name": "preview_exam_change",
                             "arguments": json.dumps({"notice_text": NOTICE,
                                                      "new_start": "2026-12-03T14:00:00+08:00"})}
            }], SCOPE, "m2", NOTICE, False, False)
        self.assertEqual(len(self.store.preview_calls), 1)

    def test_wrong_code_keeps_pending(self):
        self.harness._exam_pending[SCOPE] = {"id": "pv_1", "code": "T01", "version": 1,
                                             "exam_id": "ex_1", "new": "2026-12-02T14:00:00+08:00"}
        reply = self.harness._confirm_exam(SCOPE, "T99")
        self.assertIn("不匹配", reply.text)
        self.assertIn(SCOPE, self.harness._exam_pending)
        self.assertEqual(self.store.confirm_calls, [])

    def test_correct_code_confirms_and_verifies_workspace(self):
        self.harness._exam_pending[SCOPE] = {"id": "pv_1", "code": "T01", "version": 1,
                                             "exam_id": "ex_1", "new": "2026-12-02T14:00:00+08:00"}
        reply = self.harness._confirm_exam(SCOPE, "T01")
        self.assertIn("已确认", reply.text)
        self.assertIn("第 2 版", reply.text)
        self.assertIn("needs_adjustment", reply.text)
        self.assertNotIn(SCOPE, self.harness._exam_pending)

    def test_expired_clears_pending_and_is_explicit(self):
        self.store.confirm_error = BackendError("PREVIEW_EXPIRED", "expired", status=409)
        self.harness._exam_pending[SCOPE] = {"id": "pv_1", "code": "T01", "version": 1,
                                             "exam_id": "ex_1", "new": "2026-12-02T14:00:00+08:00"}
        reply = self.harness._confirm_exam(SCOPE, "T01")
        self.assertIn("已过期", reply.text)
        self.assertNotIn(SCOPE, self.harness._exam_pending)

    def test_workspace_mismatch_is_reported(self):
        self.store.workspace_result["events"][0]["start_at"] = "2026-12-04T14:00:00+08:00"
        self.harness._exam_pending[SCOPE] = {"id": "pv_1", "code": "T01", "version": 1,
                                             "exam_id": "ex_1", "new": "2026-12-02T14:00:00+08:00"}
        reply = self.harness._confirm_exam(SCOPE, "T01")
        self.assertIn("不一致", reply.text)

    def test_plain_confirm_without_code_does_not_submit(self):
        self.harness._exam_pending[SCOPE] = {"id": "pv_1", "code": "T01", "version": 1,
                                             "exam_id": "ex_1", "new": "2026-12-02T14:00:00+08:00"}
        reply = asyncio.run(self.harness.handle("确认", None, SCOPE, "m4", []))
        self.assertNotIn("已确认", reply.text)
        self.assertEqual(self.store.confirm_calls, [])
        self.assertIn(SCOPE, self.harness._exam_pending)

    def test_plain_positive_reply_does_not_confirm_exam(self):
        class FakeRuntime:
            async def run(self, *args, **kwargs):
                return "好的，收到。"
        self.harness.runtime = FakeRuntime()
        self.harness._exam_pending[SCOPE] = {"id": "pv_1", "code": "T01", "version": 1,
                                             "exam_id": "ex_1", "new": "2026-12-02T14:00:00+08:00"}
        reply = asyncio.run(self.harness.handle("好的", None, SCOPE, "m3", []))
        self.assertNotIn("已确认", reply.text)
        self.assertEqual(self.store.confirm_calls, [])
        self.assertIn(SCOPE, self.harness._exam_pending)


if __name__ == "__main__":
    unittest.main()
