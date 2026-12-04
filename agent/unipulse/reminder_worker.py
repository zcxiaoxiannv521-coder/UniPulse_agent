"""A 端主动提醒 Worker：轮询 B、发送企微消息、回报结果。

只使用 B 的 Agent Secret 接口；不修改 B 状态、不维护 retry_count。
"""
from __future__ import annotations

import asyncio
import contextlib
import os
from datetime import datetime
from typing import Any, Awaitable, Callable

from backend_client import BackendClient, BackendError

ENV_ENABLED = 'UNIPULSE_REMINDER_WORKER_ENABLED'
ENV_INTERVAL = 'UNIPULSE_REMINDER_POLL_INTERVAL_SECONDS'
ENV_LIMIT = 'UNIPULSE_REMINDER_CLAIM_LIMIT'
ENV_SEND_TIMEOUT = 'UNIPULSE_REMINDER_SEND_TIMEOUT_SECONDS'
ENV_REPORT_ATTEMPTS = 'UNIPULSE_REMINDER_REPORT_ATTEMPTS'

DEFAULT_INTERVAL = 30
DEFAULT_LIMIT = 20
DEFAULT_SEND_TIMEOUT = 20
DEFAULT_REPORT_ATTEMPTS = 3
_TERMINAL_REPORT_CODES = {
    'CLAIM_EXPIRED', 'INVALID_CLAIM', 'REMINDER_ALREADY_SENT',
    'INVALID_REMINDER_STATE', 'REMINDER_NOT_FOUND',
}


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = (os.getenv(name) or '').strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def worker_enabled() -> bool:
    raw = (os.getenv(ENV_ENABLED) or 'true').strip().lower()
    return raw not in {'0', 'false', 'no', 'off'}


def _parse_time(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed


class ReminderWorker:
    """单个进程内唯一的提醒轮询任务。"""

    def __init__(
        self,
        backend,
        send_message: Callable[[str, dict], Awaitable[Any]],
        *,
        poll_interval: int | None = None,
        claim_limit: int | None = None,
        send_timeout: int | None = None,
        report_attempts: int | None = None,
        logger=print,
    ):
        self.backend = backend
        self._send_message = send_message
        self.poll_interval = poll_interval or _env_int(ENV_INTERVAL, DEFAULT_INTERVAL, minimum=5)
        self.claim_limit = min(50, max(1, claim_limit or _env_int(ENV_LIMIT, DEFAULT_LIMIT)))
        self.send_timeout = send_timeout or _env_int(ENV_SEND_TIMEOUT, DEFAULT_SEND_TIMEOUT)
        self.report_attempts = report_attempts or _env_int(ENV_REPORT_ATTEMPTS, DEFAULT_REPORT_ATTEMPTS)
        self._logger = logger
        self._task: asyncio.Task | None = None
        self._stop: asyncio.Event | None = None
        self._deferred: list[dict] = []
        self._sent_ids: set[str] = set()

    def start(self) -> bool:
        """在已运行的事件循环中启动；重复调用不会创建第二个任务。"""
        if self._task is not None and not self._task.done():
            return False
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._run())
        return True

    def request_stop(self) -> None:
        if self._stop is not None:
            self._stop.set()

    async def stop(self) -> None:
        self.request_stop()
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _run(self) -> None:
        while self._stop is not None and not self._stop.is_set():
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # 单轮内部错误不能杀死后台任务。
                self._logger(f'[提醒] Worker 单轮异常（{type(exc).__name__}），继续下一轮。', flush=True)
            if self._stop is None or self._stop.is_set():
                break
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.poll_interval)
            except asyncio.TimeoutError:
                pass

    async def _retry_deferred(self) -> None:
        remaining = []
        for deferred in self._deferred:
            ok, terminal = await self._report(deferred)
            if not ok and not terminal:
                remaining.append(deferred)
        self._deferred = remaining

    def _deferred_ids(self) -> set[str]:
        return {item['reminder_id'] for item in self._deferred}

    async def run_once(self) -> dict:
        """执行一轮：先补回报，再领取并处理；任何外部异常不抛出。"""
        summary = {'claimed': 0, 'sent': 0, 'failed': 0, 'skipped': 0}
        try:
            await self._retry_deferred()
            items = await asyncio.to_thread(self.backend.claim_reminders, self.claim_limit)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._logger(f'[提醒] 领取失败（{type(exc).__name__}），等待下一轮。', flush=True)
            return summary
        if not isinstance(items, list):
            self._logger('[提醒] B 返回格式异常，等待下一轮。', flush=True)
            return summary
        summary['claimed'] = len(items)
        deferred_ids = self._deferred_ids() | self._sent_ids
        for item in items:
            if self._stop is not None and self._stop.is_set():
                break
            reminder_id = item.get('reminder_id') if isinstance(item, dict) else None
            if not isinstance(reminder_id, str) or not reminder_id:
                summary['skipped'] += 1
                continue
            if reminder_id in deferred_ids:
                # 上一次已发送但结果未成功回报：不要重复发送。
                summary['skipped'] += 1
                continue
            try:
                result = await self._process(item)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._logger(f'[提醒] 处理 {reminder_id} 异常（{type(exc).__name__}）。', flush=True)
                summary['failed'] += 1
                continue
            summary[result] = summary.get(result, 0) + 1
        return summary

    async def _process(self, item: dict) -> str:
        reminder_id = item['reminder_id']
        lease = _parse_time(item.get('lease_expires_at'))
        now = datetime.now().astimezone()
        if lease is None or lease <= now:
            self._logger(f'[提醒] {reminder_id} 租约已过期，跳过并等待重新领取。', flush=True)
            return 'skipped'
        target = item.get('wecom_userid')
        if not isinstance(target, str) or not target.strip():
            self._logger(f'[提醒] {reminder_id} 缺少企微目标，跳过。', flush=True)
            return 'skipped'
        text = self._message(item)
        try:
            response = await asyncio.wait_for(
                self._send_message(target, {'msgtype': 'text', 'text': {'content': text}}),
                timeout=self.send_timeout,
            )
            error = self._wecom_error(response)
        except asyncio.TimeoutError:
            error = '企业微信发送超时'
        except Exception as exc:
            error = f'{type(exc).__name__}: {str(exc)[:160]}'
        sent_at = datetime.now().astimezone().isoformat()
        if error:
            self._logger(f'[提醒] {reminder_id} 企微发送失败，回报 failed。', flush=True)
            payload = {
                'reminder_id': reminder_id,
                'claim_token': item.get('claim_token'),
                'status': 'failed',
                'error_message': error,
            }
            ok, terminal = await self._report(payload)
            if not ok and not terminal:
                self._deferred.append(payload)
            return 'failed'
        self._logger(f'[提醒] {reminder_id} 发送成功。', flush=True)
        self._sent_ids.add(reminder_id)
        payload = {
            'reminder_id': reminder_id,
            'claim_token': item.get('claim_token'),
            'status': 'success',
            'sent_at': sent_at,
        }
        ok, terminal = await self._report(payload)
        if not ok and not terminal:
            self._deferred.append(payload)
        return 'sent'

    def _message(self, item: dict) -> str:
        reminder_type = item.get('reminder_type')
        label = {'task': '任务提醒', 'plan_item': '学习提醒', 'exam': '考试提醒'}.get(reminder_type, '学习提醒')
        title = str(item.get('title') or '').strip()
        content = str(item.get('content') or '').strip()
        body = f'【UniPulse {label}】\n\n'
        if title:
            body += title + '\n'
        if content and content != title:
            body += content + '\n'
        body += '\n请记得按计划完成今天的学习任务。'
        return body[:3000]

    @staticmethod
    def _wecom_error(response) -> str | None:
        """必须看企微回执，不能仅凭“没抛异常”判定成功。"""
        if not isinstance(response, dict):
            return '企业微信未返回可识别的回执'
        errcode = response.get('errcode')
        if errcode is None and isinstance(response.get('body'), dict):
            errcode = response['body'].get('errcode')
        if errcode is None:
            return '企业微信回执缺少 errcode'
        if errcode not in (0, '0'):
            errmsg = response.get('errmsg') or (response.get('body') or {}).get('errmsg') or ''
            return f'企业微信回执错误 errcode={errcode} {str(errmsg)[:120]}'.strip()
        return None

    async def _report(self, payload: dict) -> tuple[bool, bool]:
        """返回 (reported, terminal)。terminal 表示旧 token 不应再重试。"""
        for attempt in range(1, self.report_attempts + 1):
            try:
                await asyncio.to_thread(
                    self.backend.report_reminder_result,
                    payload['reminder_id'],
                    payload.get('claim_token') or '',
                    payload['status'],
                    error_message=payload.get('error_message'),
                    sent_at=payload.get('sent_at'),
                )
                return True, False
            except asyncio.CancelledError:
                raise
            except BackendError as exc:
                if exc.code in _TERMINAL_REPORT_CODES:
                    self._logger(f"[提醒] {payload['reminder_id']} 回报终止（{exc.code}）。", flush=True)
                    return False, True
                if exc.status in {401, 403, 404}:
                    self._logger(f"[提醒] {payload['reminder_id']} 回报被拒绝（{exc.status}）。", flush=True)
                    return False, True
                if attempt < self.report_attempts:
                    await asyncio.sleep(1)
            except Exception as exc:
                if attempt < self.report_attempts:
                    await asyncio.sleep(1)
                else:
                    self._logger(f"[提醒] {payload['reminder_id']} 回报失败（{type(exc).__name__}）。", flush=True)
        return False, False
