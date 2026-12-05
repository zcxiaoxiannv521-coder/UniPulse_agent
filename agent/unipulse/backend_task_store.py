"""Official task adapter. Only workspace/API responses are authoritative; no B SQL/imports."""
import hashlib
import json
import os
import sqlite3
import time
from contextvars import ContextVar
from contextlib import closing
from urllib.parse import urlparse, urlencode, quote

from backend_client import BackendClient, BackendError
from long_term_memory import search_terms
from task_store import TaskStore, TaskValidationError, first_task_date, validate_tasks


class BackendTaskStore(TaskStore):
    backend_mode = 'http'

    def __init__(self, path, bot_id, client=None):
        super().__init__(path)  # Keeps old preview compatibility and local conversation state only.
        self.bot_id, self.client = bot_id, client or BackendClient.from_env()
        self._turn = ContextVar('backend_turn', default=None)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS backend_operations ('
                       'scope TEXT, message_id TEXT, operation TEXT, sequence INTEGER, '
                       'request_hash TEXT NOT NULL, state TEXT NOT NULL, result TEXT, '
                       'PRIMARY KEY(scope,message_id,operation,sequence))')

    def _scope(self, scope):
        if self.client.scope_key(scope)[0] != self.bot_id:
            raise TaskValidationError('当前消息不属于这个机器人，本次没有执行。')
        return scope

    def _workspace(self, scope):
        self._scope(scope)
        turn=self._turn.get()
        if turn is not None and turn['scope']==scope:
            if turn['workspace'] is None:
                turn['workspace']=self.client.workspace(scope)
            return turn['workspace']
        return self.client.workspace(scope)

    def begin_turn(self,scope):
        self._scope(scope)
        return self._turn.set({'scope':scope,'workspace':None})

    def end_turn(self,token):
        self._turn.reset(token)

    def dashboard_link(self, scope):
        base = os.getenv('UNIPULSE_DASHBOARD_BASE_URL', '').strip()
        parsed = urlparse(base)
        if (parsed.scheme not in {'http', 'https'} or not parsed.hostname or
                parsed.username or parsed.password or parsed.query or parsed.fragment or
                (parsed.scheme == 'http' and parsed.hostname not in {'localhost', '127.0.0.1', '::1'})):
            raise TaskValidationError('网页入口尚未正确配置，请检查 UNIPULSE_DASHBOARD_BASE_URL。')
        try:
            created = self.client.request(self._scope(scope), 'POST', '/dashboard/links', {})
        except BackendError as exc:
            if exc.status == 401:
                raise TaskValidationError('用户身份凭证无效，请重新发送消息建立身份认证。') from None
            if exc.status == 403:
                raise TaskValidationError('当前身份无权生成看板链接，请确认账号是否已绑定。') from None
            raise TaskValidationError('暂时无法生成看板链接，请稍后重试。') from None
        code = created.get('code') if isinstance(created, dict) else None
        if not isinstance(code, str) or not code.startswith('lc_'):
            raise TaskValidationError('B 后端没有返回有效的一次性登录码，本次未生成链接。')
        return base.rstrip('/') + '/?' + urlencode({'code': code})

    def _invalidate(self):
        turn=self._turn.get()
        if turn is not None:
            turn['workspace']=None

    def _operation(self, scope, message_id, operation, sequence, payload, send, *, retry_safe=False):
        self._scope(scope)
        digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        key = (scope, message_id, operation, sequence)
        if not isinstance(message_id, str) or not message_id:
            raise TaskValidationError('缺少消息标识，本次没有执行。')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT request_hash,state,result FROM backend_operations '
                             'WHERE scope=? AND message_id=? AND operation=? AND sequence=?', key).fetchone()
            if old:
                if old[1] == 'done':
                    return json.loads(old[2]), True
                if not retry_safe:
                    raise TaskValidationError('这条消息的操作结果尚未确认，未重复创建；请先查看任务列表核对。')
                if old[0] != digest:
                    raise TaskValidationError('该消息已有不同的操作记录，请用新消息说明。')
            else:
                db.execute("INSERT INTO backend_operations VALUES (?,?,?,?,?,'pending',NULL)", (*key, digest))
        try:
            result = send()
        except BackendError as exc:
            if not exc.uncertain:
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute('DELETE FROM backend_operations WHERE scope=? AND message_id=? AND operation=? AND sequence=?', key)
            raise
        self._invalidate()
        # Store only receipts/IDs/scheduling, never identity tokens, whole workspace or task content.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE backend_operations SET state='done',result=? "
                       'WHERE scope=? AND message_id=? AND operation=? AND sequence=?',
                       (json.dumps(result, ensure_ascii=False), *key))
        return result, False

    @staticmethod
    def _mapped(task):
        if not isinstance(task,dict):
            raise TaskValidationError('任务格式无效。')
        extra = {'priority', 'estimated_minutes', 'remaining_minutes', 'estimated', 'remaining', 'splittable', 'is_optional'}
        base = validate_tasks([{k:v for k,v in task.items() if k not in extra}])[0]
        detail = base['notes']
        if base.get('event_at'):
            detail += ('\n' if detail else '') + '活动时间：' + base['event_at']
        for item in base.get('deadlines', []):
            detail += ('\n' if detail else '') + item['title'] + '截止：' + item['due_at']
            if item.get('condition'):
                detail += '；适用条件：' + item['condition']
        if len(detail) > 2000:
            raise TaskValidationError('活动与截止信息超过 B 的2000字备注上限，请拆分说明；本次未保存。')
        payload = {'title':base['title'], 'detail':detail, 'source':'wecom'}
        if base.get('event_at'):
            payload['start_at'] = base['event_at']
        if base['due_at'] is not None:
            payload['due_at'] = base['due_at']
        for key, lower, upper in [('priority',1,3), ('estimated_minutes',1,1440), ('remaining_minutes',0,2880)]:
            value = task.get(key, task.get({'estimated_minutes':'estimated','remaining_minutes':'remaining'}.get(key, key)))
            if value is not None:
                if type(value) is not int or not lower <= value <= upper:
                    raise TaskValidationError('优先级或任务估时无效，本次未保存。')
                payload[key] = value
        for key in ('splittable', 'is_optional'):
            if key in task:
                if type(task[key]) is not bool:
                    raise TaskValidationError('任务拆分/选做设置无效，本次未保存。')
                payload[key] = task[key]
        return base, payload

    def validate_proposals(self, tasks):
        if not isinstance(tasks, list) or not 1 <= len(tasks) <= 5:
            raise TaskValidationError('一次请整理1到5项任务。')
        for task in tasks:
            self._mapped(task)
        return tasks

    @staticmethod
    def _view(row, status='active'):
        # If B omits a field, do not patch it from the old A task database or receipt cache.
        return {'title':row['title'], 'start_at':row.get('start_at'), 'due_at':row.get('due_at'), 'notes':row.get('detail') or '',
                **({'status':row['status']} if status != 'active' else {})}

    def _list_tasks(self, scope, query, offset, *, by_date, status='active'):
        if (not isinstance(query, str) or len(query)>200 or type(offset) is not int or not 0<=offset<=10000
                or not isinstance(status,str) or status not in {'active','done','all'}):
            raise TaskValidationError('查询条件不正确，请换个关键词。')
        rows = self._workspace(scope)['tasks']
        rows = [r for r in rows if status=='all' or (r['status']=='done')==(status=='done')]
        terms = search_terms(query)
        if terms:
            rows = [r for r in rows if any(t.lower() in (r['title']+' '+r.get('detail','')).lower() for t in terms)]
        values = [self._view(r,status) for r in rows]
        if by_date:
            values.sort(key=first_task_date)
        else:
            values.reverse()
        return {'total':len(values), 'tasks':values[offset:offset+20]}

    def save(self, scope, message_id, tasks, source_text):
        self.validate_proposals(tasks)
        mapped = [self._mapped(task) for task in tasks]
        saved = []
        for index, (base, payload) in enumerate(mapped):
            def send(payload=payload):
                result = self.client.create_task(self._scope(scope), payload)
                task = result.get('task', {})
                scheduling=result.get('scheduling')
                if (not isinstance(task.get('id'), str) or not isinstance(scheduling, dict)
                        or type(scheduling.get('eligible')) is not bool or not isinstance(scheduling.get('reason'),str)):
                    raise BackendError('BAD_RESPONSE', '任务创建响应不完整，保存结果尚未确认；请先查询任务。', uncertain=True)
                return {'id':task['id'], 'scheduling':result['scheduling']}
            try:
                receipt, duplicate = self._operation(scope,message_id,'create',index,payload,send)
            except TaskValidationError as exc:
                if saved:
                    raise TaskValidationError(f'前{len(saved)}项已保存，后续任务结果未确认，请先查任务列表。'+str(exc)) from None
                raise
            if duplicate:
                rows = [r for r in self._workspace(scope)['tasks'] if r['id']==receipt['id']]
                if not rows:
                    raise TaskValidationError('这条消息对应的任务已删除或不可见，不会重新创建。')
                base = self._view(rows[0])
            else:
                base = {**base, 'scheduling':receipt['scheduling']}
            saved.append(base)
        return saved

    def _resolve(self, scope, title):
        if not isinstance(title,str) or not 1<=len(title.strip())<=220:
            raise TaskValidationError('请提供具体任务名称。')
        rows = self._workspace(scope)['tasks']
        matched = [r for r in rows if r['title']==title.strip()] or [r for r in rows if title.strip() in r['title']]
        if len(matched)!=1:
            raise TaskValidationError('没找到这项任务。' if not matched else '匹配到多项，请指明：'+'、'.join(r['title'] for r in matched[:4]))
        return matched[0]

    def update_task_schedule(self, scope, title, start_at=None, due_at=None):
        self._scope(scope)
        if start_at is None and due_at is None:
            raise TaskValidationError('请说明要改开始时间还是截止时间。')
        row = self._resolve(scope, title)
        payload = {}
        if start_at is not None:
            payload['start_at'] = start_at
        if due_at is not None:
            payload['due_at'] = due_at
        result = self.client.update_task_schedule(self._scope(scope), row['id'], payload)
        task = result.get('task') if isinstance(result, dict) else None
        if not isinstance(task, dict) or task.get('id') != row['id']:
            raise BackendError('BAD_RESPONSE', '任务时间更新结果未能确认，请刷新任务列表核对。', uncertain=True)
        return {'message': f'已更新「{row["title"]}」的开始/截止时间。', 'task': task}

    def delete_tasks(self, scope, message_id, titles=None, expired=False):
        self._scope(scope)
        if expired:
            raise TaskValidationError('正式接口暂不支持批量清理子截止项；本次未删除，请指定完整任务名称。')
        if (not isinstance(titles,list) or not 1<=len(titles)<=20
                or any(not isinstance(t,str) or not 1<=len(t.strip())<=220 for t in titles)):
            raise TaskValidationError('请提供要删除的任务名称。')
        if any('/' in t for t in titles if isinstance(t,str)):
            raise TaskValidationError('B 当前只支持整项任务删除，尚不支持删除备注中的单个截止点；本次未删除。')
        # Resolve every target before any write. Replays use a saved operation receipt only.
        prior = self._receipt(scope,message_id,'delete')
        if prior is not None:
            return prior['message']
        rows = [self._resolve(scope,title) for title in titles]
        done=[]
        for i,row in enumerate(rows):
            try:
                result, _ = self._operation(scope,message_id,'delete-item',i,{'id':row['id']},
                    lambda row=row: self._delete_receipt(scope,row), retry_safe=True)
                done.append(row['title'])
            except BackendError as exc:
                if done:
                    raise TaskValidationError('已删除：'+'、'.join(done)+'；其余未完成。'+str(exc)) from None
                raise
        result={'message':'已删除：'+'、'.join(done)+'。'}
        self._remember_receipt(scope,message_id,'delete',result)
        return result['message']

    def _delete_receipt(self, scope, row):
        result = self.client.delete_task(self._scope(scope),row['id'])
        if result.get('deleted') is not True:
            raise BackendError('BAD_RESPONSE','删除结果未能确认，请先查询任务。',uncertain=True)
        return {'id':row['id']}

    def _receipt(self,scope,message_id,operation):
        self._scope(scope)
        with closing(sqlite3.connect(self.path)) as db:
            row=db.execute("SELECT result FROM backend_operations WHERE scope=? AND message_id=? AND operation=? AND sequence=-1 AND state='done'",
                           (scope,message_id,operation)).fetchone()
        return json.loads(row[0]) if row else None

    def _remember_receipt(self,scope,message_id,operation,result):
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("INSERT OR REPLACE INTO backend_operations VALUES (?,?,?,-1,'receipt','done',?)",
                       (scope,message_id,operation,json.dumps(result,ensure_ascii=False)))

    def complete_task(self,scope,message_id,title):
        return self.record_progress(scope,message_id,title,status='done',remaining_minutes=0)

    def record_progress(self,scope,message_id,title,*,status,remaining_minutes,actual_minutes=None,feedback=None):
        prior=self._receipt(scope,message_id,'progress')
        if prior is not None:
            return prior['message']
        if not isinstance(status,str) or status not in {'todo','doing','partial','done'} or type(remaining_minutes) is not int or not 0<=remaining_minutes<=10080:
            raise TaskValidationError('请明确说明任务状态和剩余分钟数。')
        row=self._resolve(scope,title)
        payload={'status':status,'remaining_minutes':0 if status=='done' else remaining_minutes}
        if actual_minutes is not None:
            if type(actual_minutes) is not int or not 0<=actual_minutes<=10080:
                raise TaskValidationError('累计实际学习分钟数无效。')
            payload['actual_minutes']=actual_minutes
        if feedback is not None:
            if not isinstance(feedback,str) or len(feedback)>500:
                raise TaskValidationError('进度说明最多500字。')
            payload['feedback']=feedback
        def send():
            result=self.client.progress(self._scope(scope),row['id'],payload)
            if result.get('task',{}).get('status') != ('doing' if status=='partial' else status):
                raise BackendError('BAD_RESPONSE','进度更新结果尚未确认，请先查任务状态。',uncertain=True)
            return {'message':('已标记完成：' if status=='done' else '已更新进度：')+row['title']+'。'}
        result,_=self._operation(scope,message_id,'progress-item',0,{'id':row['id'],**payload},send)
        self._remember_receipt(scope,message_id,'progress',result)
        return result['message']

    def record_task_time(self,scope,message_id,title,minutes,mode='increment'):
        prior=self._receipt(scope,message_id,'time')
        if prior is not None:
            return prior['message']
        if type(minutes) is not int or not 0<=minutes<=10080 or not isinstance(mode,str) or mode not in {'increment','total'}:
            raise TaskValidationError('请说明实际学习分钟数，以及本次用时还是累计用时。')
        row=self._resolve(scope,title)
        if mode=='increment' and type(row.get('actual_minutes')) is not int:
            raise TaskValidationError('B尚未返回累计用时，不能安全叠加；请明确提供累计实际分钟数。')
        total=minutes+(row.get('actual_minutes',0) if mode=='increment' else 0)
        def send():
            result=self.client.record_time(self._scope(scope),row['id'],total)
            if result.get('task',{}).get('actual_minutes')!=total:
                raise BackendError('BAD_RESPONSE','用时记录结果尚未确认，请先查询任务。',uncertain=True)
            return {'message':f'已记录用时：{row["title"]}，累计{total}分钟；未更改完成状态和剩余估时。'}
        # A timed-out cumulative write must not be recomputed as another increment.
        result,_=self._operation(scope,message_id,'time-item',0,{'id':row['id'],'total':total},send)
        self._remember_receipt(scope,message_id,'time',result)
        return result['message']

    def save_notice(self, scope, text, wecom_msg_id=None):
        self._scope(scope)
        payload = {'text': text}
        if wecom_msg_id:
            payload['wecom_msg_id'] = wecom_msg_id
        return self.client.request(scope, 'POST', '/notices', payload)

    def match_notice(self, scope, candidate):
        self._scope(scope)
        return self.client.request(scope, 'POST', '/notices/match', {'candidate': candidate})

    def get_exam_preview(self, scope, preview_id):
        self._scope(scope)
        return self.client.request(scope, 'GET', '/previews/' + quote(preview_id, safe=''))

    def plan_preview(self, scope, notice_text, new_start, title=None, course=None, date=None,
                     wecom_msg_id=None):
        """保存通知 → 匹配考试 → 生成 B 的改期预览；不修改正式数据。"""
        self._scope(scope)
        notice = self.save_notice(scope, notice_text, wecom_msg_id=wecom_msg_id)
        candidate = {'type': 'exam', 'source_excerpt': notice_text[:500]}
        if title:
            candidate['title'] = title
        if course:
            candidate['course'] = course
        if date:
            candidate['date'] = date
        matched = self.match_notice(scope, candidate)
        candidates = matched.get('candidates') or []
        if not candidates:
            raise TaskValidationError('没有匹配到当前用户的考试；请核对考试名称，或先在网页建立考试。')
        if len(candidates) > 1:
            names = '、'.join(item.get('title') or item.get('id') for item in candidates[:5])
            raise TaskValidationError(f'匹配到多场考试：{names}。请说明是哪一场。')
        exam = candidates[0]
        preview = self.client.request(scope, 'POST', '/previews', {
            'event_id': exam['id'], 'new_start': new_start,
            'source_notice_ids': [notice['id']],
        })
        return {'notice': notice, 'exam': exam, 'preview': preview, 'matched': matched}

    def confirm_exam_preview(self, scope, preview_id, expected_version=None):
        """确认 B 的考试改期预览；超时后用 GET 预览核实，避免重复确认。"""
        self._scope(scope)
        payload = {}
        if expected_version is not None:
            payload['expected_version'] = expected_version
        try:
            return self.client.request(
                scope, 'POST', '/actions/' + quote(preview_id, safe='') + '/confirm', payload
            )
        except BackendError as exc:
            if not exc.uncertain:
                raise
            try:
                current = self.get_exam_preview(scope, preview_id)
            except BackendError:
                raise exc
            if current.get('status') == 'applied':
                return {'duplicate': True, 'recovered': True, 'preview': current,
                        'message': '确认请求超时，但查询显示已经生效，未重复提交。'}
            raise TaskValidationError(
                '确认请求超时，当前预览仍未生效；请稍后重试，或到网页计划页核对。'
            )

    def confirm(self,scope,action_id):
        with closing(sqlite3.connect(self.path)) as db:
            row=db.execute('SELECT source_message_id,tasks_json,status,expires_at FROM task_previews WHERE scope=? AND action_id=?',(scope,action_id)).fetchone()
        if not row or row[2]!='pending' or row[3]<=time.time():
            raise TaskValidationError('旧本地待办草稿已失效；这不是 B 的考试改期预览，本次未确认。')
        result=self.save(scope,row[0],json.loads(row[1]),'')
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("UPDATE task_previews SET status='applied' WHERE scope=? AND action_id=?",(scope,action_id))
        return result


def create_task_store(path,bot_id):
    mode=os.getenv('TASK_BACKEND','http').strip().lower()
    if mode!='http':
        raise TaskValidationError('正式接入请配置 TASK_BACKEND=http；旧本地/共享库模式不会自动回退或迁移。')
    return BackendTaskStore(path,bot_id)
