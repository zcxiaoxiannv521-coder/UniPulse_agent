"""B HTTP boundary. Credentials live only in this client's memory/environment."""
import json
import ipaddress
import os
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import quote, urlparse

import httpx

from task_store import TaskValidationError


class BackendError(TaskValidationError):
    def __init__(self, code, message, *, status=None, uncertain=False):
        super().__init__(message)
        self.code, self.status, self.uncertain = code, status, uncertain


@dataclass
class _Identity:
    token: str = field(repr=False)
    user_id: str
    expires_at: float


class BackendClient:
    def __init__(self, base_url, agent_secret, *, transport=None, clock=time.monotonic, timeout=8,
                 allow_http_origin=''):
        parsed = urlparse(base_url)
        lan_http = False
        if (parsed.scheme == 'http' and parsed.path in ('', '/') and allow_http_origin
                and base_url.rstrip('/') == allow_http_origin.rstrip('/')):
            try:
                address = ipaddress.ip_address(parsed.hostname)
                lan_http = any(address in ipaddress.ip_network(network) for network in
                               ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))
            except ValueError:
                pass
        if (parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment
                or (parsed.scheme == 'http' and parsed.hostname not in {'localhost', '127.0.0.1', '::1'} and not lan_http)):
            raise BackendError('CONFIG', '请使用本机 HTTP 或远程 HTTPS；内网联调需显式设置 UNIPULSE_ALLOW_LAN_HTTP=1，或指定匹配的 UNIPULSE_ALLOW_HTTP_ORIGIN。')
        if not agent_secret or len(agent_secret.strip()) < 32:
            raise BackendError('CONFIG', '请在本地环境配置 UNIPULSE_AGENT_SECRET，与 B 服务保持一致（至少32位）；不要发到聊天中。')
        self.base_url = base_url.rstrip('/')
        self._secret, self._clock = agent_secret.strip(), clock
        self._tokens, self._locks = {}, {}
        self._guard = threading.Lock()
        self._http = httpx.Client(transport=transport, timeout=httpx.Timeout(timeout, connect=min(3, timeout)),
                                  follow_redirects=False, trust_env=False)

    @classmethod
    def from_env(cls):
        base_url = os.getenv('UNIPULSE_BASE_URL', 'http://127.0.0.1:8000').strip()
        allowed_origin = os.getenv('UNIPULSE_ALLOW_HTTP_ORIGIN', '').strip()
        if not allowed_origin and os.getenv('UNIPULSE_ALLOW_LAN_HTTP', '0').strip() == '1':
            allowed_origin = base_url
        return cls(base_url,
                   os.getenv('UNIPULSE_AGENT_SECRET', ''),
                   allow_http_origin=allowed_origin)

    def close(self):
        self._http.close()
        self._tokens.clear()

    @staticmethod
    def scope_key(scope):
        try:
            parts = json.loads(scope)
        except (TypeError, ValueError):
            parts = None
        if (not isinstance(parts, list) or len(parts) != 2
                or not all(isinstance(p, str) and p.strip() for p in parts)):
            raise BackendError('IDENTITY', '无法确认企微私聊身份，本次没有操作。')
        return tuple(parts)

    def _send(self, method, path, *, headers, payload=None):
        try:
            response = self._http.request(method, self.base_url + '/v1' + path, headers=headers, json=payload)
        except httpx.HTTPError:
            raise BackendError('NETWORK', '暂时无法连接 B 后端；本次操作结果未能确认，请先查询任务核对。',
                               uncertain=method != 'GET' and path != '/agent/identity') from None
        try:
            body = response.json()
        except ValueError:
            body = {}
        if 200 <= response.status_code < 300 and isinstance(body, dict) and body.get('ok') is True and isinstance(body.get('data'), dict):
            return body['data']
        error = body.get('error', {}) if isinstance(body, dict) else {}
        code = error.get('code', 'BACKEND_ERROR') if isinstance(error, dict) else 'BACKEND_ERROR'
        messages = {
            'USER_NOT_BOUND': '你的企微账号尚未绑定系统用户，请联系管理员绑定。',
            'AGENT_SECRET_NOT_CONFIGURED': 'B 后端尚未配置 Agent 服务密钥，请联系维护者检查配置。',
            'TOKEN_SECRET_NOT_CONFIGURED': 'B 后端签名配置异常，请联系维护者检查。',
            'INVALID_AGENT_SECRET': 'A/B 的 Agent 服务密钥不匹配，请联系维护者检查配置。',
            'TASK_IN_PLAN': '该任务仍在当前计划的未来安排中，暂不能删除；请先调整计划，或标记完成并保留记录。',
            'TASK_NOT_FOUND': '任务不存在或不属于当前用户，本次未修改。',
            'TASK_ALREADY_DONE': '该任务已完成，本次没有重复更新。',
            'CLASS_TIME_CONFLICT': '课程与已有课次时间冲突，未覆盖原课表，请核对后重试。',
        }
        message = messages.get(code, 'B 后端暂时无法完成操作，请核对输入或稍后重试。')
        if response.status_code == 401 and code not in messages:
            message = '后端访问凭据已失效，请重新发送消息。'
        # Do not forward arbitrary response text: it can contain credentials or private IDs.
        raise BackendError(str(code), message, status=response.status_code,
                           uncertain=method != 'GET' and path != '/agent/identity' and response.status_code >= 500)

    def identity(self, scope, *, rejected_token=None):
        key = self.scope_key(scope)
        with self._guard:
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            cached = self._tokens.get(key)
            if cached and cached.token != rejected_token and cached.expires_at - self._clock() > 75:
                return cached
            started = self._clock()
            data = self._send('POST', '/agent/identity', headers={'X-Agent-Secret': self._secret},
                              payload={'wecom_userid': key[1]})
            token, uid, ttl = data.get('token'), data.get('user_id'), data.get('expires_in')
            if (not isinstance(token, str) or not token or not isinstance(uid, str) or not uid
                    or type(ttl) not in (int, float) or ttl <= 0):
                raise BackendError('BAD_RESPONSE', 'B 返回的身份信息不完整，本次没有执行任务操作。')
            cached = _Identity(token, uid, started + ttl)
            self._tokens[key] = cached
            return cached

    def request(self, scope, method, path, payload=None):
        identity = self.identity(scope)
        for attempt in range(2):
            try:
                return self._send(method, path, headers={'Authorization': 'Bearer ' + identity.token}, payload=payload)
            except BackendError as exc:
                if exc.status != 401 or attempt == 1:
                    raise
                identity = self.identity(scope, rejected_token=identity.token)

    def workspace(self, scope):
        result = self.request(scope, 'GET', '/workspace')
        rows=result.get('tasks')
        if (not isinstance(rows,list) or any(not isinstance(row,dict)
                or not all(isinstance(row.get(k),str) for k in ('id','title','status'))
                or row['status'] not in {'todo','doing','done'} for row in rows)):
            raise BackendError('BAD_RESPONSE', 'B 返回的任务列表不完整，请稍后重试。')
        return result

    def create_task(self, scope, payload):
        return self.request(scope, 'POST', '/tasks', payload)

    def delete_task(self, scope, task_id):
        return self.request(scope, 'DELETE', '/tasks/' + quote(task_id, safe=''))

    def progress(self, scope, task_id, payload):
        return self.request(scope, 'POST', '/tasks/' + quote(task_id, safe='') + '/progress', {'payload': payload})

    def record_time(self, scope, task_id, actual_minutes):
        return self.request(scope, 'POST', '/tasks/' + quote(task_id, safe='') + '/time', {'actual_minutes': actual_minutes})

    def add_class(self, scope, payload):
        return self.request(scope, 'POST', '/classes', {'payload': payload})
