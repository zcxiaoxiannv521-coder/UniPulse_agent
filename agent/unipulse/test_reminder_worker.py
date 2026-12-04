"""A 端主动提醒 Worker 的 Mock 测试（不连接真实企微/B）。"""
from __future__ import annotations

import asyncio
import json
import unittest
from datetime import datetime, timedelta

import httpx

from backend_client import BackendClient, BackendError
from reminder_worker import ReminderWorker, worker_enabled

SECRET = 'test-agent-secret-012345678901234567890123456789'


def _item(reminder_id='rm_1', **overrides):
    data = {
        'reminder_id': reminder_id,
        'userid': 'us_demo_a',
        'wecom_userid': 'wx_demo',
        'reminder_time': '2026-11-30T19:00:00+08:00',
        'reminder_type': 'plan_item',
        'title': '复习第三章',
        'content': '复习第三章即将开始。',
        'related_object_id': 'tk_1',
        'claim_token': 'rt_token_' + reminder_id,
        'lease_expires_at': (datetime.now().astimezone() + timedelta(minutes=5)).isoformat(),
    }
    data.update(overrides)
    return data


class FakeBackend:
    def __init__(self, items=None):
        self.items = list(items or [])
        self.claim_error = None
        self.result_error = None
        self.result_calls = []
        self.claim_calls = 0

    def claim_reminders(self, limit):
        self.claim_calls += 1
        if self.claim_error:
            raise self.claim_error
        return self.items

    def report_reminder_result(self, reminder_id, claim_token, status, *, error_message=None, sent_at=None):
        if self.result_error:
            raise self.result_error
        self.result_calls.append({
            'reminder_id': reminder_id, 'claim_token': claim_token,
            'status': status, 'error_message': error_message, 'sent_at': sent_at,
        })
        return {'reminder_id': reminder_id, 'status': 'sent'}


class FakeWecom:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = list(responses or [{'errcode': 0}])

    async def send(self, target, body):
        self.calls.append((target, body))
        response = self.responses.pop(0) if self.responses else {'errcode': 0}
        if isinstance(response, Exception):
            raise response
        return response


class ReminderWorkerTests(unittest.TestCase):
    def run_async(self, coro):
        return asyncio.run(coro)

    def test_empty_claim_waits_without_error(self):
        backend = FakeBackend([])
        worker = ReminderWorker(backend, FakeWecom().send, logger=lambda *a, **k: None)
        summary = self.run_async(worker.run_once())
        self.assertEqual(summary['claimed'], 0)
        self.assertEqual(backend.claim_calls, 1)

    def test_success_sends_to_wecom_user_and_reports(self):
        backend = FakeBackend([_item()])
        wecom = FakeWecom([{'errcode': 0}])
        worker = ReminderWorker(backend, wecom.send, logger=lambda *a, **k: None)
        summary = self.run_async(worker.run_once())
        self.assertEqual(summary['sent'], 1)
        self.assertEqual(wecom.calls[0][0], 'wx_demo')
        self.assertEqual(wecom.calls[0][1]['msgtype'], 'markdown')
        self.assertIn('UniPulse 学习提醒', wecom.calls[0][1]['markdown']['content'])
        self.assertEqual(backend.result_calls[0]['status'], 'success')
        self.assertEqual(backend.result_calls[0]['claim_token'], 'rt_token_rm_1')

    def test_send_failure_reports_failed(self):
        backend = FakeBackend([_item()])
        wecom = FakeWecom([{'errcode': 40001, 'errmsg': 'invalid user'}])
        worker = ReminderWorker(backend, wecom.send, logger=lambda *a, **k: None)
        summary = self.run_async(worker.run_once())
        self.assertEqual(summary['failed'], 1)
        self.assertEqual(backend.result_calls[0]['status'], 'failed')
        self.assertIn('40001', backend.result_calls[0]['error_message'])

    def test_missing_errcode_is_failure(self):
        backend = FakeBackend([_item()])
        worker = ReminderWorker(backend, FakeWecom([{}]).send, logger=lambda *a, **k: None)
        self.run_async(worker.run_once())
        self.assertEqual(backend.result_calls[0]['status'], 'failed')

    def test_claim_failure_does_not_raise(self):
        backend = FakeBackend([])
        backend.claim_error = RuntimeError('B down')
        worker = ReminderWorker(backend, FakeWecom().send, logger=lambda *a, **k: None)
        summary = self.run_async(worker.run_once())
        self.assertEqual(summary['claimed'], 0)

    def test_one_failed_send_does_not_stop_others(self):
        backend = FakeBackend([_item('rm_1'), _item('rm_2')])
        wecom = FakeWecom([Exception('wecom down'), {'errcode': 0}])
        worker = ReminderWorker(backend, wecom.send, logger=lambda *a, **k: None)
        summary = self.run_async(worker.run_once())
        self.assertEqual(summary['failed'], 1)
        self.assertEqual(summary['sent'], 1)
        self.assertEqual(len(backend.result_calls), 2)

    def test_report_temporary_failure_retries(self):
        backend = FakeBackend([_item()])
        worker = ReminderWorker(
            backend, FakeWecom().send, report_attempts=3, logger=lambda *a, **k: None
        )
        backend.result_error = BackendError('NETWORK', 'temporary', status=None)
        # 第一次 run_once：发送成功但回报失败，进入 deferred
        first = self.run_async(worker.run_once())
        self.assertEqual(first['sent'], 1)
        self.assertEqual(len(worker._deferred), 1)
        # 手动制造 deferred 场景
        payload = {'reminder_id': 'rm_1', 'claim_token': 'rt_token_rm_1',
                   'status': 'success', 'sent_at': '2026-11-30T19:00:03+08:00'}
        worker._deferred = [payload]
        backend.result_error = None
        second = self.run_async(worker.run_once())
        self.assertEqual(second['claimed'], 1)
        self.assertEqual(second['skipped'], 1)
        self.assertEqual(worker._deferred, [])
        self.assertEqual(backend.result_calls[-1]['status'], 'success')

    def test_deferred_reminder_is_not_sent_twice(self):
        backend = FakeBackend([_item()])
        wecom = FakeWecom()
        worker = ReminderWorker(backend, wecom.send, logger=lambda *a, **k: None)
        worker._deferred = [{
            'reminder_id': 'rm_1', 'claim_token': 'rt_token_rm_1',
            'status': 'success', 'sent_at': '2026-11-30T19:00:03+08:00',
        }]
        worker._sent_ids.add('rm_1')
        first = self.run_async(worker.run_once())
        self.assertEqual(first['skipped'], 1)
        self.assertEqual(len(wecom.calls), 0)

    def test_terminal_report_does_not_keep_retrying(self):
        backend = FakeBackend([_item()])
        backend.result_error = BackendError('CLAIM_EXPIRED', 'expired', status=409)
        worker = ReminderWorker(backend, FakeWecom().send, report_attempts=3, logger=lambda *a, **k: None)
        self.run_async(worker.run_once())
        self.assertEqual(worker._deferred, [])

    def test_worker_start_is_idempotent_and_stop_works(self):
        async def scenario():
            worker = ReminderWorker(FakeBackend([]), FakeWecom().send, poll_interval=30, logger=lambda *a, **k: None)
            self.assertTrue(worker.start())
            self.assertFalse(worker.start())
            await asyncio.sleep(0.02)
            await worker.stop()
            self.assertIsNone(worker._task)
        self.run_async(scenario())

    def test_empty_deferred_and_stop_event(self):
        async def scenario():
            worker = ReminderWorker(FakeBackend([]), FakeWecom().send, logger=lambda *a, **k: None)
            worker.start()
            worker.request_stop()
            await worker.stop()
        self.run_async(scenario())

    def test_loop_survives_single_round_exception(self):
        async def scenario():
            worker = ReminderWorker(FakeBackend([]), FakeWecom().send, poll_interval=5, logger=lambda *a, **k: None)
            calls = {'n': 0}

            async def boom():
                calls['n'] += 1
                raise RuntimeError('boom')

            worker.run_once = boom
            self.assertTrue(worker.start())
            await asyncio.sleep(0.02)
            self.assertIsNotNone(worker._task)
            self.assertFalse(worker._task.done())
            await worker.stop()

        self.run_async(scenario())

    def test_enabled_flag(self):
        import os
        old = os.environ.get('UNIPULSE_REMINDER_WORKER_ENABLED')
        try:
            os.environ.pop('UNIPULSE_REMINDER_WORKER_ENABLED', None)
            self.assertFalse(worker_enabled())
            os.environ['UNIPULSE_REMINDER_WORKER_ENABLED'] = 'true'
            self.assertTrue(worker_enabled())
            os.environ['UNIPULSE_REMINDER_WORKER_ENABLED'] = 'false'
            self.assertFalse(worker_enabled())
        finally:
            if old is None:
                os.environ.pop('UNIPULSE_REMINDER_WORKER_ENABLED', None)
            else:
                os.environ['UNIPULSE_REMINDER_WORKER_ENABLED'] = old

    def test_send_exception_does_not_persist_credentials(self):
        backend = FakeBackend([_item()])
        wecom = FakeWecom([RuntimeError('secret-like-value-do-not-store')])
        worker = ReminderWorker(backend, wecom.send, logger=lambda *a, **k: None)
        self.run_async(worker.run_once())
        self.assertEqual(backend.result_calls[0]['status'], 'failed')
        self.assertNotIn('secret-like-value', backend.result_calls[0]['error_message'])


class BackendReminderContractTests(unittest.TestCase):
    def test_claim_and_result_use_agent_secret_and_paths(self):
        calls = []

        def handler(request):
            calls.append(request)
            if request.url.path.endswith('/claim'):
                return httpx.Response(200, json={'ok': True, 'data': {'reminders': []}})
            return httpx.Response(200, json={'ok': True, 'data': {'status': 'sent'}})

        client = BackendClient('http://127.0.0.1:8000', SECRET,
                               transport=httpx.MockTransport(handler))
        try:
            self.assertEqual(client.claim_reminders(20), [])
            client.report_reminder_result('rm_1', 'rt_x', 'success', sent_at='2026-11-30T19:00:03+08:00')
        finally:
            client.close()
        self.assertEqual(calls[0].url.path, '/v1/reminders/claim')
        self.assertEqual(calls[0].headers['X-Agent-Secret'], SECRET)
        self.assertEqual(json.loads(calls[0].content), {'limit': 20})
        self.assertEqual(calls[1].url.path, '/v1/reminders/rm_1/result')
        self.assertEqual(json.loads(calls[1].content)['claim_token'], 'rt_x')


if __name__ == '__main__':
    unittest.main()
