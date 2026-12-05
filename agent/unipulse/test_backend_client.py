import asyncio
from contextlib import redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from backend_client import BackendClient, BackendError
from backend_task_store import BackendTaskStore
from agent_tools import AgentHarness
from task_store import TaskStore, TaskValidationError

SECRET='test-agent-secret-not-real-1234567890'
ALICE=json.dumps(['bot-a','alice'])
BOB=json.dumps(['bot-a','bob'])


class FakeB:
    def __init__(self):
        self.calls=[]
        self.tokens={}
        self.tasks={'alice':{},'bob':{}}
        self.sequence=0
        self.fail_once=False
        self.fail_all=False
        self.create_timeout=False
        self.expire_all=False
        self.bad_identity=None
        self.no_goal=True
        self.dashboard_codes=0
        self.error_status=None
        self.bad_link_payload=False

    def ok(self,data):
        return httpx.Response(200,json={'ok':True,'data':data})

    def error(self,status,code):
        return httpx.Response(status,json={'ok':False,'error':{'code':code,'message':SECRET}})

    def __call__(self,request):
        path=request.url.path
        body=json.loads(request.content) if request.content else {}
        self.calls.append((request.method,path,body,dict(request.headers)))
        if self.fail_all:
            raise httpx.ConnectError('secret='+SECRET,request=request)
        if path=='/v1/agent/identity':
            if self.bad_identity:
                return self.error(*self.bad_identity)
            if request.headers.get('X-Agent-Secret')!=SECRET:
                return self.error(401,'INVALID_AGENT_SECRET')
            user=body.get('wecom_userid')
            if user not in self.tasks:
                return self.error(404,'USER_NOT_BOUND')
            token='test-token-'+str(len(self.tokens))
            self.tokens[token]=user
            return self.ok({'token':token,'user_id':'us_'+user,'expires_in':900})
        if self.fail_once or self.expire_all:
            self.fail_once=False
            return self.error(401,'TOKEN_EXPIRED')
        user=self.tokens.get(request.headers.get('Authorization','').removeprefix('Bearer '))
        if user is None:
            return self.error(401,'MISSING_TOKEN')
        if path=='/v1/dashboard/links':
            if self.error_status:
                return self.error(*self.error_status)
            if self.bad_link_payload:
                return self.ok({'expires_in':90})
            self.dashboard_codes+=1
            return self.ok({'code':'lc_test_%d'%self.dashboard_codes,'expires_in':90,
                            'expires_at':'2026-11-30T09:01:30+08:00'})
        if path=='/v1/workspace':
            return self.ok({'tasks':list(self.tasks[user].values()),'profile':{'display_name':user}})
        if path=='/v1/tasks' and request.method=='POST':
            self.sequence+=1
            tid='tk_'+str(self.sequence)
            row={'id':tid,'title':body['title'],'detail':body.get('detail',''), 'start_at':body.get('start_at'), 'due_at':body.get('due_at'),
                 'status':'todo','remaining_minutes':body.get('remaining_minutes',body.get('estimated_minutes',0)),
                 'actual_minutes':0}
            self.tasks[user][tid]=row
            if self.create_timeout:
                raise httpx.ReadTimeout('contains '+SECRET,request=request)
            return self.ok({'task':row,'scheduling':{'eligible':not self.no_goal,'reason':'NO_ACTIVE_GOAL' if self.no_goal else 'AUTO_ACTIVE_GOAL'}})
        if path.startswith('/v1/tasks/'):
            tid=path.split('/')[3]
            row=self.tasks[user].get(tid)
            if row is None:
                return self.error(404,'TASK_NOT_FOUND')
            if request.method=='DELETE':
                if row.get('planned'):
                    return self.error(409,'TASK_IN_PLAN')
                del self.tasks[user][tid]
                return self.ok({'deleted':True,'task_id':tid})
            if path.endswith('/progress'):
                payload=body['payload']
                row.update(payload)
                if row['status']=='partial':
                    row['status']='doing'
                return self.ok({'task':row,'message':'updated'})
            if path.endswith('/time'):
                row['actual_minutes']=body['actual_minutes']
                return self.ok({'task':row,'message':'time'})
            if path.endswith('/schedule'):
                row.update(body)
                return self.ok({'task':row,'message':'schedule'})
        return self.error(404,'NOT_FOUND')


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.server=FakeB()
        self.now=0
        self.client=BackendClient('http://127.0.0.1:8000',SECRET,transport=httpx.MockTransport(self.server),clock=lambda:self.now)
        self.addCleanup(self.client.close)

    def identities(self):
        return [c for c in self.server.calls if c[1]=='/v1/agent/identity']

    def test_tokens_are_isolated_by_bot_and_user_and_cached(self):
        a=self.client.identity(ALICE)
        b=self.client.identity(BOB)
        self.assertNotEqual(a.token,b.token)
        self.assertEqual(self.client.identity(ALICE).token,a.token)
        self.client.identity(json.dumps(['bot-b','alice']))
        self.assertEqual(len(self.identities()),3)
        self.assertNotIn(a.token,repr(a))

    def test_refresh_seventy_five_seconds_before_expiry(self):
        first=self.client.identity(ALICE)
        self.now=824
        self.assertEqual(self.client.identity(ALICE).token,first.token)
        self.now=825
        self.assertNotEqual(self.client.identity(ALICE).token,first.token)

    def test_401_refreshes_once(self):
        self.client.identity(ALICE)
        self.server.fail_once=True
        self.client.workspace(ALICE)
        self.assertEqual(len(self.identities()),2)
        self.server.expire_all=True
        before=len(self.identities())
        with self.assertRaises(BackendError):
            self.client.workspace(ALICE)
        self.assertEqual(len(self.identities())-before,1)

    def test_unbound_wrong_secret_and_unconfigured_backend(self):
        cases=[(404,'USER_NOT_BOUND','绑定'),(401,'INVALID_AGENT_SECRET','不匹配'),
               (503,'AGENT_SECRET_NOT_CONFIGURED','尚未配置')]
        for status,code,expected in cases:
            self.server.bad_identity=(status,code)
            with self.assertRaises(BackendError) as exc:
                self.client.identity(ALICE)
            self.assertIn(expected,str(exc.exception))
            self.assertNotIn(SECRET,str(exc.exception))

    def test_network_errors_and_remote_transport_validation(self):
        self.server.fail_all=True
        with self.assertRaises(BackendError) as exc:
            self.client.workspace(ALICE)
        self.assertNotIn(SECRET,str(exc.exception))
        for url in ['http://example.com','https://a:b@example.com','https://example.com?token=a']:
            with self.assertRaises(BackendError):
                BackendClient(url,SECRET)


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'state.sqlite3'
        self.server=FakeB()
        self.client=BackendClient('http://127.0.0.1:8000',SECRET,transport=httpx.MockTransport(self.server))
        self.addCleanup(self.client.close)
        self.store=BackendTaskStore(self.path,'bot-a',self.client)

    def save(self,title='复习机器学习第三章',message='save',**extra):
        return self.store.save(ALICE,message,[{'title':title,**extra}],'')

    async def test_dashboard_link_uses_one_time_code_not_hmac_token(self):
        from urllib.parse import urlsplit, parse_qs
        with patch.dict('os.environ', {'UNIPULSE_DASHBOARD_BASE_URL': 'http://127.0.0.1:8550'}):
            reply = await AgentHarness(self.store).handle('打开看板', 'unused', ALICE, 'link', [])
            self.assertTrue(reply.sensitive)
            link = self.store.dashboard_link(ALICE)
            parts = urlsplit(link)
            self.assertEqual(parts.netloc, '127.0.0.1:8550')
            query = parse_qs(parts.query)
            self.assertIn('code', query)
            self.assertNotIn('token', query)
            code = query['code'][0]
            self.assertTrue(code.startswith('lc_'))
            first_call = next(c for c in self.server.calls if c[1] == '/v1/dashboard/links')
            self.assertEqual(first_call[0], 'POST')
            auth = first_call[3].get('authorization') or first_call[3].get('Authorization')
            self.assertTrue(auth.startswith('Bearer '))
            # 每次生成新的 code；不把 code 或 HMAC Token 放进 URL 的 token 参数
            second = parse_qs(urlsplit(self.store.dashboard_link(ALICE)).query)['code'][0]
            self.assertNotEqual(code, second)
        for base in ['', 'http://remote.invalid', 'https://user:pass@host.invalid',
                     'https://host.invalid?token=ignored', 'https://host.invalid#fragment']:
            with patch.dict('os.environ', {'UNIPULSE_DASHBOARD_BASE_URL': base}):
                with self.assertRaises(TaskValidationError):
                    self.store.dashboard_link(ALICE)

    async def test_dashboard_link_errors_are_explicit(self):
        base = {'UNIPULSE_DASHBOARD_BASE_URL': 'http://127.0.0.1:8550'}
        with patch.dict('os.environ', base):
            self.server.bad_link_status = False
            # 401：身份失效
            self.server.error_status = (401, 'MISSING_TOKEN')
            with self.assertRaises(TaskValidationError) as info:
                self.store.dashboard_link(ALICE)
            self.assertIn('身份凭证无效', str(info.exception))
            # 403：无权限
            self.server.error_status = (403, 'FORBIDDEN')
            with self.assertRaises(TaskValidationError) as info:
                self.store.dashboard_link(ALICE)
            self.assertIn('无权', str(info.exception))
            # 500：后端不可用
            self.server.error_status = (500, 'INTERNAL_ERROR')
            with self.assertRaises(TaskValidationError) as info:
                self.store.dashboard_link(ALICE)
            self.assertIn('暂时无法', str(info.exception))
            # 没有 code 字段
            self.server.error_status = None
            self.server.bad_link_payload = True
            with self.assertRaises(TaskValidationError) as info:
                self.store.dashboard_link(ALICE)
            self.assertIn('登录码', str(info.exception))
    async def test_creation_preserves_details_without_merging_deadlines_and_reports_ineligible(self):
        task={'title':'大会','event_at':'2026-12-06T14:00:00+08:00','deadlines':[
            {'title':'报名','due_at':'2026-12-02','condition':'乘车同学'},
            {'title':'节目','due_at':'2026-12-03','condition':'负责人'}]}
        result=await asyncio.to_thread(AgentHarness(self.store).save_tasks,ALICE,'save',[task],'')
        self.assertIn('已记下',result.text)
        self.assertIn('尚未安排进学习计划',result.text)
        payload=next(c[2] for c in self.server.calls if c[1]=='/v1/tasks')
        self.assertNotIn('due_at',payload)
        for phrase in ['2026-12-06','报名','2026-12-02','乘车同学','节目','2026-12-03','负责人']:
            self.assertIn(phrase,payload['detail'])

    async def test_successful_duplicate_create_is_not_reposted_or_resurrected(self):
        self.save()
        self.save()
        self.assertEqual(len(self.server.tasks['alice']),1)
        self.server.tasks['alice'].clear()
        with self.assertRaises(TaskValidationError):
            self.save()
        self.assertEqual(sum(c[1]=='/v1/tasks' for c in self.server.calls),1)

    async def test_timeout_after_server_commit_is_not_automatically_retried(self):
        self.server.create_timeout=True
        with self.assertRaises(BackendError):
            self.save()
        self.server.create_timeout=False
        with self.assertRaises(TaskValidationError):
            self.save()
        self.assertEqual(len(self.server.tasks['alice']),1)
        self.assertEqual(sum(c[1]=='/v1/tasks' for c in self.server.calls),1)

    async def test_workspace_is_authority_and_legacy_tasks_are_not_imported(self):
        TaskStore(self.path).save(ALICE,'old',[{'title':'旧本地任务'}],'')
        store=BackendTaskStore(self.path,'bot-a',self.client)
        self.assertEqual(store.list_tasks(ALICE)['total'],0)
        self.assertEqual(len(self.server.tasks['alice']),0)
        self.save()
        row=next(iter(self.server.tasks['alice'].values()))
        row['status']='done'
        self.assertEqual(store.list_tasks(ALICE)['total'],0)
        self.assertEqual(store.list_tasks(ALICE,status='done')['total'],1)

    async def test_delete_success_planned_conflict_and_other_user_protection(self):
        self.save()
        row=next(iter(self.server.tasks['alice'].values()))
        row['planned']=True
        with self.assertRaises(BackendError) as exc:
            self.store.delete_tasks(ALICE,'del',titles=[row['title']])
        self.assertEqual(exc.exception.code,'TASK_IN_PLAN')
        self.assertEqual(len(self.server.tasks['alice']),1)
        with self.assertRaises(BackendError):
            self.client.delete_task(BOB,row['id'])
        with self.assertRaises(TaskValidationError):
            self.store.list_tasks(json.dumps(['bot-b','alice']))
        row['planned']=False
        self.assertIn('已删除',self.store.delete_tasks(ALICE,'del',titles=[row['title']]))
        self.assertIn('已删除',self.store.delete_tasks(ALICE,'del',titles=[row['title']]))

    async def test_completion_omits_invented_actual_minutes_and_partial_progress_is_exact(self):
        self.save(estimated_minutes=90)
        self.store.record_progress(ALICE,'part','第三章',status='partial',remaining_minutes=40,actual_minutes=25,feedback='读到一半')
        row=next(iter(self.server.tasks['alice'].values()))
        self.assertEqual((row['status'],row['remaining_minutes'],row['actual_minutes']),('doing',40,25))
        self.store.complete_task(ALICE,'done','第三章')
        call=[c for c in self.server.calls if c[1].endswith('/progress')][-1]
        self.assertEqual(call[2],{'payload':{'status':'done','remaining_minutes':0}})
        self.assertEqual(row['actual_minutes'],25)

    async def test_recording_time_does_not_repeat_or_infer_progress(self):
        self.save(estimated_minutes=90)
        self.store.record_task_time(ALICE,'time','第三章',30)
        self.store.record_task_time(ALICE,'time','第三章',30)
        row=next(iter(self.server.tasks['alice'].values()))
        self.assertEqual((row['actual_minutes'],row['remaining_minutes'],row['status']),(30,90,'todo'))
        self.assertEqual(sum(c[1].endswith('/time') for c in self.server.calls),1)

    async def test_agent_never_claims_success_when_backend_is_down(self):
        self.save()
        self.server.fail_all=True
        result=await AgentHarness(self.store).handle('删除复习机器学习第三章','',ALICE,'del',[])
        self.assertNotIn('已删除',result.text)
        self.assertIn('无法连接',result.text)
        self.assertEqual(len(self.server.tasks['alice']),1)

    async def test_local_confirmation_and_B_confirmation_are_separate(self):
        draft=self.store.prepare(ALICE,'draft',[{'title':'普通待办'}],'')
        result=await AgentHarness(self.store).handle('确认 '+draft['action_id'],'',ALICE,'confirm-local',[])
        self.assertIn('已记下',result.text)
        result=await AgentHarness(self.store).handle('确认 T01','',ALICE,'confirm-b',[])
        self.assertIn('尚未接入',result.text)
        self.assertFalse(any('/actions/' in c[1] for c in self.server.calls))

    async def test_one_turn_fetches_workspace_once_and_next_turn_reads_web_changes(self):
        self.save()
        reply={'content':'','tool_calls':[{'function':{'name':'list_tasks','arguments':'{}'}}]}
        agent=AgentHarness(self.store)
        before=sum(c[1]=='/v1/workspace' for c in self.server.calls)
        with patch('agent_tools.generate_message',new=AsyncMock(return_value=reply)):
            await agent.handle('查一下近期的任务','',ALICE,'q1',[])
        self.assertEqual(sum(c[1]=='/v1/workspace' for c in self.server.calls)-before,1)
        next(iter(self.server.tasks['alice'].values()))['status']='done'
        result=await agent.handle('已完成任务','',ALICE,'q2',[])
        self.assertIn('已完成',result.text)

    async def test_no_credentials_in_ledger_or_error_logs(self):
        self.save()
        self.server.fail_all=True
        output=io.StringIO()
        with redirect_stdout(output),redirect_stderr(output):
            result=await AgentHarness(self.store).handle('查看待办','',ALICE,'q',[])
        raw=self.path.read_bytes()
        self.assertNotIn(SECRET.encode(),raw)
        self.assertNotIn(b'test-token-',raw)
        self.assertNotIn(SECRET,output.getvalue()+result.text)


if __name__=='__main__':
    unittest.main()


class TaskScheduleTests(unittest.TestCase):
    def test_update_task_schedule_is_scoped_to_current_user(self):
        server = FakeB()
        server.tasks['alice']['tk_1'] = {
            'id': 'tk_1', 'title': '数据结构考试', 'status': 'todo',
            'remaining_minutes': 0, 'actual_minutes': 0,
            'start_at': '2026-12-06T15:00:00+08:00',
            'due_at': '2026-12-06T17:00:00+08:00',
        }
        client = BackendClient('http://127.0.0.1:8000', SECRET,
                               transport=httpx.MockTransport(server), clock=lambda: 0)
        self.addCleanup(client.close)
        with tempfile.TemporaryDirectory() as directory:
            store = BackendTaskStore(Path(directory) / 'a.db', 'bot-a', client)
            result = store.update_task_schedule(
                ALICE, '数据结构考试',
                start_at='2026-12-06T17:00:00+08:00',
                due_at='2026-12-06T19:00:00+08:00',
            )
            self.assertIn('已更新', result['message'])
            row = server.tasks['alice']['tk_1']
            self.assertEqual(row['start_at'], '2026-12-06T17:00:00+08:00')
            self.assertEqual(row['due_at'], '2026-12-06T19:00:00+08:00')
            self.assertEqual(server.tasks['bob'], {})
            call = [c for c in server.calls if c[1] == '/v1/tasks/tk_1/schedule'][-1]
            self.assertEqual(call[0], 'POST')
