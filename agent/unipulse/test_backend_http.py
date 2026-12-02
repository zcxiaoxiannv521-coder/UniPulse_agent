"""Real localhost HTTP -> unmodified B FastAPI -> temporary SQLite evidence."""
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from backend_client import BackendClient, BackendError
from backend_task_store import BackendTaskStore


class ActualHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import uvicorn
        from database.connection import get_connection, init_db
        from demo import seed
        from services import queries, preview, scheduler
        from api import app as app_module
        cls.temp=tempfile.TemporaryDirectory()
        cls.db_path=Path(cls.temp.name)/'official-b.db'
        cls.agent_secret='temporary-http-test-agent-secret-123456'
        cls.env=patch.dict(os.environ,{'UNIPULSE_TIME_MODE':'demo','UNIPULSE_DEMO_NOW':'2026-11-30T09:00:00+08:00',
                                      'UNIPULSE_AUTH_MODE':'production','UNIPULSE_TOKEN_SECRET':'temporary-signing-secret-for-http-tests-123456',
                                      'UNIPULSE_AGENT_SECRET':cls.agent_secret})
        cls.env.start()
        init_db(cls.db_path)
        with closing(get_connection(cls.db_path)) as db:
            seed.seed(db)
            with db:
                db.execute('UPDATE users SET wecom_userid=? WHERE id=?',('test_alice',seed.DEMO_USER_ID))
                db.execute("INSERT INTO users(id,name,wecom_userid) VALUES ('us_test_bob','测试同学','test_bob')")
        cls.patches=[patch.object(queries,'get_connection',side_effect=lambda:get_connection(cls.db_path)),
                     patch.object(preview,'get_connection',side_effect=lambda:get_connection(cls.db_path)),
                     patch.object(scheduler,'get_connection',side_effect=lambda:get_connection(cls.db_path)),
                     patch.object(app_module,'init_db',return_value=cls.db_path),
                     patch.object(app_module,'DB_PATH',cls.db_path)]
        for item in cls.patches:
            item.start()
        cls.server=uvicorn.Server(uvicorn.Config(app_module.app,host='127.0.0.1',port=0,log_level='error',access_log=False,ws='none'))
        cls.thread=threading.Thread(target=cls.server.run,daemon=True)
        cls.thread.start()
        deadline=time.monotonic()+10
        while not cls.server.started and cls.thread.is_alive() and time.monotonic()<deadline:
            time.sleep(.01)
        if not cls.server.started:
            raise RuntimeError('临时B服务未能启动')
        port=cls.server.servers[0].sockets[0].getsockname()[1]
        cls.base='http://127.0.0.1:'+str(port)
        cls.evidence=[]

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit=True
        cls.thread.join(timeout=10)
        for item in reversed(cls.patches):
            item.stop()
        cls.env.stop()
        cls.temp.cleanup()

    def client(self,secret=None):
        client=BackendClient(self.base,secret or self.agent_secret)
        client._http.event_hooks['response']=[lambda response:self.evidence.append({
            'method':response.request.method,'path':response.request.url.path,'status':response.status_code})]
        self.addCleanup(client.close)
        return client

    def test_real_http_task_lifecycle_and_isolation(self):
        client=self.client()
        alice=json.dumps(['test-bot','test_alice'])
        bob=json.dumps(['test-bot','test_bob'])
        with tempfile.TemporaryDirectory() as directory:
            store=BackendTaskStore(Path(directory)/'a-state.db','test-bot',client)
            result=store.save(bob,'http-create',[{'title':'HTTP验收待办','event_at':'2026-12-06',
                'deadlines':[{'title':'报名','due_at':'2026-12-02','condition':'仅乘车同学'}],
                'estimated_minutes':60}],'')
            self.assertFalse(result[0]['scheduling']['eligible'])
            data=client.workspace(bob)
            task=next(row for row in data['tasks'] if row['title']=='HTTP验收待办')
            self.assertFalse(any(row['id']==task['id'] for row in client.workspace(alice)['tasks']))
            with self.assertRaises(BackendError) as exc:
                client.delete_task(alice,task['id'])
            self.assertEqual(exc.exception.status,404)
            store.record_progress(bob,'http-progress','HTTP验收待办',status='partial',remaining_minutes=30,actual_minutes=20,feedback='读到一半')
            store.record_task_time(bob,'http-time','HTTP验收待办',10)
            store.record_task_time(bob,'http-time','HTTP验收待办',10)
            task=next(row for row in client.workspace(bob)['tasks'] if row['id']==task['id'])
            self.assertEqual((task['actual_minutes'],task['remaining_minutes'],task['status']),(30,30,'doing'))
            store.complete_task(bob,'http-complete','HTTP验收待办')
            self.assertEqual(store.list_tasks(bob,status='done')['total'],1)
            store.delete_tasks(bob,'http-delete',['HTTP验收待办'])
            self.assertEqual(store.list_tasks(bob,status='all')['total'],0)
            from database.connection import get_connection
            with closing(get_connection(self.db_path)) as db:
                row=db.execute('SELECT deleted_at,detail FROM tasks WHERE id=?',(task['id'],)).fetchone()
                self.assertIsNotNone(row['deleted_at'])
                self.assertIn('仅乘车同学',row['detail'])
                self.assertIn('2026-12-06',row['detail'])
        print('REAL_HTTP: identity/create/workspace/progress/time/complete/delete/isolation passed; temporary data only.')

    def test_real_http_workspace_exposes_detail_and_due(self):
        """B 补齐任务字段后，A 从 workspace 能读到 detail 与 due_at。"""
        client=self.client()
        alice=json.dumps(['test-bot','test_alice'])
        with tempfile.TemporaryDirectory() as directory:
            store=BackendTaskStore(Path(directory)/'a-state.db','test-bot',client)
            store.save(alice,'http-fields',[{'title':'字段验收待办','notes':'备注内容',
                'due_at':'2026-12-02T18:00:00+08:00','estimated_minutes':60}],'')
            row=next(r for r in client.workspace(alice)['tasks'] if r['title']=='字段验收待办')
            self.assertEqual(row['detail'],'备注内容')
            self.assertTrue(row['due_at'].startswith('2026-12-02T18:00'))
            listed=store.list_tasks(alice,'字段验收待办')['tasks']
            self.assertEqual(listed[0]['notes'],'备注内容')
            self.assertTrue(listed[0]['due_at'].startswith('2026-12-02T18:00'))

    def test_a_adapter_to_c_web_app_test_completion(self):
        """Synthetic identity + actual HTTP + Streamlit AppTest; NOT a real browser/WeCom."""
        from streamlit.testing.v1 import AppTest
        from web.client import ApiClient
        from database.connection import get_connection
        with closing(get_connection(self.db_path)) as db, db:
            db.execute("INSERT INTO users(id,name,wecom_userid) VALUES (?,?,?)",
                       ('us_cross_entry', '跨入口测试用户', 'synthetic_cross_entry'))
        client = self.client()
        scope = json.dumps(['test-bot', 'synthetic_cross_entry'])
        with tempfile.TemporaryDirectory() as directory:
            store = BackendTaskStore(Path(directory) / 'cross-entry.db', 'test-bot', client)
            store.save(scope, 'cross-entry-create', [{'title': '跨入口完成验收',
                       'notes': '验证A写入、C完成、A重新读取',
                       'due_at': '2026-12-03T18:00:00+08:00', 'estimated_minutes': 30}], '')
            token = client.identity(scope).token
            web_client = ApiClient(self.base, token)
            before = web_client.snapshot()
            task = next(t for t in before['tasks'] if t['title'] == '跨入口完成验收')
            self.assertEqual(task['detail'], '验证A写入、C完成、A重新读取')
            with patch.dict(os.environ, {'UNIPULSE_API_BASE': self.base,
                            'UNIPULSE_LOCAL_TEST': '', 'UNIPULSE_API_TOKEN': ''}):
                app = AppTest.from_file(str(ROOT / 'web' / 'app.py'), default_timeout=45)
                app.session_state['api_token'] = token
                app.run()
                self.assertFalse(app.exception)
                app.sidebar.radio(key='page').set_value('任务').run()
                self.assertFalse(app.exception)
                self.assertTrue(any('验证A写入、C完成、A重新读取' in t.value for t in app.markdown))
                app.selectbox(key='feedback_task').set_value(task['id']).run()
                app.radio(key='progress_mode').set_value('报告明确进度').run()
                next(t for t in app.selectbox if t.label == '本次明确状态').set_value('done')
                app.number_input(key='remain_' + task['id']).set_value(0)
                next(b for b in app.button if b.label == '保存明确反馈').click().run()
                self.assertFalse(app.exception)
            after = next(t for t in web_client.snapshot()['tasks'] if t['id'] == task['id'])
            self.assertEqual((after['status'], after['remaining_minutes']), ('done', 0))
            rows = store.list_tasks(scope, '跨入口完成验收', status='done')['tasks']
            self.assertEqual(len(rows), 1)
            self.assertFalse(any(t['id'] == task['id'] for t in client.workspace(json.dumps(['test-bot', 'test_alice']))['tasks']))

    def test_real_http_planned_task_is_not_deleted(self):
        client=self.client()
        alice=json.dumps(['test-bot','test_alice'])
        with self.assertRaises(BackendError) as exc:
            client.delete_task(alice,'tk_demo_ch3')
        self.assertEqual((exc.exception.status,exc.exception.code),(409,'TASK_IN_PLAN'))
        self.assertTrue(any(t['id']=='tk_demo_ch3' for t in client.workspace(alice)['tasks']))

    def test_real_http_binding_and_secret_failures(self):
        with self.assertRaises(BackendError) as exc:
            self.client().workspace(json.dumps(['test-bot','unbound']))
        self.assertEqual((exc.exception.status,exc.exception.code),(404,'USER_NOT_BOUND'))
        with self.assertRaises(BackendError) as exc:
            self.client('wrong-but-long-enough-secret-123456').workspace(json.dumps(['test-bot','test_alice']))
        self.assertEqual((exc.exception.status,exc.exception.code),(401,'INVALID_AGENT_SECRET'))

    def test_real_http_timetable_import_is_visible_to_workspace(self):
        import asyncio
        from timetable_import import TimetableImporter
        from test_timetable_import import sample
        client=self.client()
        scope=json.dumps(['test-bot','test_bob'])
        with tempfile.TemporaryDirectory() as directory:
            store=BackendTaskStore(Path(directory)/'a-state.db','test-bot',client)
            importer=TimetableImporter(store)
            async def execute():
                await importer.receive(sample(),'测试课表.doc',scope)
                result=await importer.command(scope,'课表起始 2026-09-07')
                self.assertIn('新增2次',result)
                result=await importer.receive(sample(),'再次发送.doc',scope)
                self.assertIn('跳过2次',result)
            asyncio.run(execute())
            rows=[c for c in client.workspace(scope)['classes'] if c['course']=='测试课程']
            self.assertEqual(len(rows),2)
            self.assertEqual(rows[0]['start_at'],'2026-09-07T08:00:00+08:00')
        print('REAL_HTTP: Word timetable -> class API -> workspace; repeated import skipped.')


if __name__=='__main__':
    unittest.main()
