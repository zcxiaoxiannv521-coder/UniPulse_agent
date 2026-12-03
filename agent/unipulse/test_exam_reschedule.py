"""企微考试改期闭环：通知→匹配→预览→确认→超时核验。"""
import json
import unittest

from backend_client import BackendError
from backend_task_store import BackendTaskStore
from task_store import TaskValidationError
import tempfile
from pathlib import Path

SCOPE = json.dumps(["bot", "alice"])


class FakeClient:
    def __init__(self):
        self.calls = []
        self.candidates = [{"id": "ex_1", "type": "exam", "title": "机器学习期末考试", "date": "2026-12-04"}]
        self.preview = {"id": "pv_1", "status": "pending", "confirm_code": "T01",
                        "expected_version": 1, "old": "2026-12-04T14:00:00+08:00",
                        "new": "2026-12-02T14:00:00+08:00",
                        "expires_at": "2026-11-30T09:30:00+08:00",
                        "changes": [], "capacity": {"required_minutes": 230, "kept_minutes": 150, "unplaced_minutes": 80}}
        self.confirm_result = {"duplicate": False, "preview": self.preview}
        self.fail_confirm = None

    @staticmethod
    def scope_key(scope):
        return tuple(json.loads(scope))

    def request(self, scope, method, path, payload=None):
        self.calls.append((method, path, payload))
        if path == "/notices":
            return {"id": "nt_1", "text": payload["text"], "status": "new"}
        if path == "/notices/match":
            return {"candidates": self.candidates, "missing_fields": [], "ambiguous": len(self.candidates) > 1}
        if path == "/previews" and method == "POST":
            return self.preview
        if path.startswith("/actions/") and path.endswith("/confirm"):
            if self.fail_confirm == "uncertain":
                raise BackendError("NETWORK", "结果未确认", uncertain=True)
            return self.confirm_result
        if path.startswith("/previews/") and method == "GET":
            return self.preview
        raise AssertionError(path)


class ExamRescheduleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = BackendTaskStore(Path(self.tmp.name) / "state.sqlite3", "bot", client=FakeClient())

    def tearDown(self):
        self.tmp.cleanup()

    def test_preview_saves_notice_matches_and_creates_preview(self):
        result = self.store.plan_preview(SCOPE, "通知原文", "2026-12-02T14:00:00+08:00",
                                         title="机器学习", wecom_msg_id="msg_1")
        self.assertEqual(result["exam"]["id"], "ex_1")
        methods = [(m, p) for m, p, _ in self.store.client.calls]
        self.assertEqual(methods, [("POST", "/notices"), ("POST", "/notices/match"), ("POST", "/previews")])
        self.assertEqual(self.store.client.calls[0][2]["wecom_msg_id"], "msg_1")
        self.assertEqual(self.store.client.calls[2][2]["source_notice_ids"], ["nt_1"])

    def test_ambiguous_match_is_refused(self):
        self.store.client.candidates = [
            {"id": "ex_1", "title": "机器学习期末考试"},
            {"id": "ex_2", "title": "机器学习补考"},
        ]
        with self.assertRaises(TaskValidationError):
            self.store.plan_preview(SCOPE, "通知", "2026-12-02T14:00:00+08:00", title="机器学习")

    def test_confirm_timeout_checks_preview_and_detects_success(self):
        self.store.client.fail_confirm = "uncertain"
        self.store.client.preview = dict(self.store.client.preview, status="applied")
        result = self.store.confirm_exam_preview(SCOPE, "pv_1", expected_version=1)
        self.assertTrue(result["recovered"])
        self.assertTrue(result["duplicate"])

    def test_confirm_timeout_pending_raises(self):
        self.store.client.fail_confirm = "uncertain"
        with self.assertRaises(TaskValidationError):
            self.store.confirm_exam_preview(SCOPE, "pv_1", expected_version=1)


if __name__ == "__main__":
    unittest.main()
