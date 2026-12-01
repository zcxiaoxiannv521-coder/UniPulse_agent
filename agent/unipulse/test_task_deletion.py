import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from task_deletion import plan_deletion
from task_store import CHINA_TIMEZONE, TaskStore, TaskValidationError


class TaskDeletionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = TaskStore(Path(directory.name) / "tasks.db")
        self.tasks = [
            {"title": "答辩前准备正装", "due_at": "2000-01-01"},
            {"title": "全员大会", "event_at": "2099-12-06", "deadlines": [
                {"title": "填写问卷", "due_at": "2000-11-28", "condition": ""},
                {"title": "填写乘车信息", "due_at": "2000-11-28", "condition": "乘车同学"},
                {"title": "上报节目", "due_at": "2099-12-02", "condition": "各部门"},
            ]},
            {"title": "买水杯"},
        ]
        self.store.save("a", "original", self.tasks, "")
        self.store.save("b", "original", self.tasks, "")

    def test_expiry_prunes_parts_and_retries_do_not_touch_new_tasks(self):
        reply = self.store.delete_tasks("a", "remove", expired=True)
        for title in ["答辩前准备正装", "填写问卷", "填写乘车信息"]:
            self.assertIn(title, reply)
        saved = self.store.list_tasks("a")["tasks"]
        self.assertEqual([t["title"] for t in saved], ["全员大会", "买水杯"])
        self.assertEqual(saved[0]["deadlines"], self.tasks[1]["deadlines"][2:])
        self.assertEqual(saved[0]["event_at"], "2099-12-06")
        self.store.save("a", "new", self.tasks[:1], "")
        self.assertEqual(TaskStore(self.store.path).delete_tasks("a", "remove", expired=True), reply)
        self.assertEqual(self.store.list_tasks("a")["total"], 3)
        other = self.store.list_tasks("b")
        self.assertEqual(other["total"], 3)
        self.assertEqual(next(t for t in other["tasks"] if t["title"] == "全员大会")["deadlines"],
                         self.tasks[1]["deadlines"])

    def test_beijing_date_without_time_lasts_the_whole_day(self):
        now = datetime(2026, 11, 30, 17, tzinfo=CHINA_TIMEZONE)
        tasks = {date: {"title": date, "due_at": date} for date in
                 ["2026-11-29", "2026-11-30", "2026-11-30T16:59:00+08:00", "2026-11-30T17:01:00+08:00"]}
        changes, _ = plan_deletion(tasks, [], True, now)
        self.assertEqual(set(changes), {"2026-11-29", "2026-11-30T16:59:00+08:00"})

    def test_named_delete_resolves_whole_batch_before_writing(self):
        reply = self.store.delete_tasks("a", "unclear", ["正装", "填写"])
        self.assertIn("匹配到多项", reply)
        self.assertEqual(self.store.list_tasks("a")["total"], 3)
        self.store.delete_tasks("a", "named", ["正装", "全员大会 / 填写问卷"])
        meeting = self.store.list_tasks("a")["tasks"][0]
        self.assertEqual(meeting["deadlines"], self.tasks[1]["deadlines"][1:])
        self.assertEqual(self.store.list_tasks("a")["total"], 2)
        with self.assertRaises(TaskValidationError):
            self.store.delete_tasks("a", "invalid", [""])
