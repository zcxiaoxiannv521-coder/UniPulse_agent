"""WeCom file -> deterministic Word parsing -> official B class API. No model calls."""
import asyncio
from contextlib import closing
from datetime import date, datetime, timezone, timedelta
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import tempfile

from backend_client import BackendError
from task_store import TaskValidationError
from timetable_parser import parse_timetable, expand_rules


def parse_bytes(data, filename):
    if not isinstance(data, bytes) or not 0<len(data)<=20*1024*1024:
        raise TaskValidationError('请发送20MB以内的Word课表文件。')
    filename=filename.replace('\\','/').split('/')[-1]
    if Path(filename).suffix.lower() not in {'.doc','.docx'}:
        raise TaskValidationError('目前支持学校导出的Word课表（.doc XML或.docx），暂不支持截图。')
    try:
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/('upload'+Path(filename).suffix.lower())
            path.write_bytes(data)
            result=parse_timetable(path)
    except Exception:
        # Never echo file contents, names, paths or parser diagnostics into logs.
        raise TaskValidationError('未能识别课表格式，请发送学校原始导出的Word文件；本次未导入。') from None
    result['source_file']=filename
    if not result['rules'] or len(result['rules'])>300:
        raise TaskValidationError('课表为空或课程条目过多，本次未导入。')
    match=re.match(r'(\d{4})学年度第([一二])学期',result['title'])
    if not match:
        raise TaskValidationError('未识别到学年度和学期，请保留学校导出课表标题。')
    result['term']=match[0]
    return result


def class_key(payload):
    zone=timezone(timedelta(hours=8))
    times=[datetime.fromisoformat(payload[k]) for k in ('start_at','end_at')]
    if any(t.tzinfo is None for t in times):
        raise TaskValidationError('B返回的课程时间缺少时区，本次未导入。')
    return (payload['course'].strip(),(payload.get('location') or '').strip(),
            *(t.astimezone(zone).isoformat() for t in times))


class TimetableImporter:
    def __init__(self,store):
        self.store,self.client,self.path=store,store.client,store.path
        with self.db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS timetable_pending(scope TEXT PRIMARY KEY, term TEXT, parsed TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS timetable_terms(scope TEXT, term TEXT, monday TEXT, PRIMARY KEY(scope,term))')
            db.execute('CREATE TABLE IF NOT EXISTS timetable_entries(scope TEXT, entry_key TEXT, state TEXT, session_id TEXT, PRIMARY KEY(scope,entry_key))')
            db.execute('CREATE TABLE IF NOT EXISTS timetable_sources(scope TEXT, file_hash TEXT, term TEXT, parsed TEXT, PRIMARY KEY(scope,file_hash))')
            db.execute('CREATE TABLE IF NOT EXISTS timetable_term_imports(scope TEXT, term TEXT, monday TEXT, PRIMARY KEY(scope,term))')

    def db(self):
        from contextlib import contextmanager
        @contextmanager
        def connection():
            with closing(sqlite3.connect(self.path,timeout=5)) as db,db:
                yield db
        return connection()

    async def receive(self,data,filename,scope,progress=None):
        self.store._scope(scope)
        parsed=await asyncio.to_thread(parse_bytes,data,filename)
        with self.db() as db:
            db.execute('INSERT OR IGNORE INTO timetable_sources VALUES (?,?,?,?)',
                       (scope,hashlib.sha256(data).hexdigest(),parsed['term'],json.dumps(parsed,ensure_ascii=False)))
            db.execute('INSERT OR REPLACE INTO timetable_pending VALUES (?,?,?)',
                       (scope,parsed['term'],json.dumps(parsed,ensure_ascii=False)))
            row=db.execute('SELECT monday FROM timetable_terms WHERE scope=? AND term=?',(scope,parsed['term'])).fetchone()
        if not row:
            summary=parsed['summary']
            return (f"已解析{parsed['term']}：{summary['unique_courses']}门课程，预计{summary['dated_sessions_if_expanded']}次课。"
                    '\n请设置一次该学期第1周周一，例如：课表起始 2026-09-07。设置后立即导入，以后同学期发文件可直接导入。'
                    '\n日期请按该学期校历填写；这次尚未写入课表。')
        return await self.run(scope,parsed,row[0],progress)

    async def command(self,scope,text,progress=None):
        match=re.fullmatch(r'课表起始\s*[：:]?\s*(\d{4}-\d{2}-\d{2})[。！!]?',text.strip())
        if not match:
            return None
        self.store._scope(scope)
        try:
            day=date.fromisoformat(match[1])
        except ValueError:
            return '日期无效，请使用“课表起始 YYYY-MM-DD”。'
        if day.weekday()!=0:
            return '该日期不是周一，请填写第1周周一的日期；本次未导入。'
        with self.db() as db:
            row=db.execute('SELECT term,parsed FROM timetable_pending WHERE scope=?',(scope,)).fetchone()
            if not row:
                return '请先发送需要导入的Word课表文件。'
            parsed=json.loads(row[1])
            year=int(row[0][:4])
            if day.year not in {year,year+1}:
                return '起始日期年份与课表学年度不符，请核对；本次未导入。'
            imported=db.execute('SELECT monday FROM timetable_term_imports WHERE scope=? AND term=?',(scope,row[0])).fetchone()
            if imported and imported[0]!=day.isoformat():
                return '该学期已有导入记录，不能直接换日期再次导入；请先由管理员核对并处理旧课次，本次未新增。'
            db.execute('INSERT OR REPLACE INTO timetable_terms VALUES (?,?,?)',(scope,row[0],day.isoformat()))
        return await self.run(scope,parsed,day.isoformat(),progress)

    async def run(self,scope,parsed,monday,progress=None):
        self.store._scope(scope)
        sessions=expand_rules(parsed,monday)
        if len(sessions)>1500:
            raise TaskValidationError('单次最多导入1500次课，请拆分课表。')
        # Read B each time: local success receipts never resurrect deleted/cancelled classes.
        snapshot=await asyncio.to_thread(self.client.workspace,scope)
        if not isinstance(snapshot.get('classes'),list):
            raise TaskValidationError('B未返回有效课程列表，本次未导入。')
        existing={class_key(c) for c in snapshot['classes']}
        keys=[class_key(s['payload']) for s in sessions]
        for key in keys:
            start,end=datetime.fromisoformat(key[2]),datetime.fromisoformat(key[3])
            if (not 1<=len(key[0])<=60 or len(key[1])>120 or start>=end
                    or start.date()!=end.date() or end-start>timedelta(hours=12)
                    or not 2000<=start.year<=2100):
                raise TaskValidationError('课程名称、地点或上课时段超出B接口支持范围；本次未导入。')
        if len(set(keys))!=len(keys):
            raise TaskValidationError('文件中有重复课次，请先核对；本次未导入。')
        for i,key in enumerate(keys):
            for other in list(existing)+keys[:i]:
                if key!=other and key[2]<other[3] and other[2]<key[3]:
                    raise TaskValidationError('课表中存在时间冲突，未覆盖已有课程；请核对后重试。')
        added=skipped=0
        with self.db() as db:
            db.execute('INSERT OR IGNORE INTO timetable_term_imports VALUES (?,?,?)',(scope,parsed['term'],monday))
        for index,session in enumerate(sessions):
            payload=session['payload']
            key=class_key(payload)
            digest=hashlib.sha256(json.dumps(key,ensure_ascii=False).encode()).hexdigest()
            if key in existing:
                skipped+=1
                continue
            with self.db() as db:
                prior=db.execute('SELECT state FROM timetable_entries WHERE scope=? AND entry_key=?',(scope,digest)).fetchone()
                if prior:
                    return f'已新增{added}次课，跳过{skipped}次。部分课次曾导入或结果未确认，但B目前未显示它们；未自动补回，请先核对。'
                db.execute("INSERT INTO timetable_entries VALUES (?,?,'pending',NULL)",(scope,digest))
            try:
                result=await asyncio.to_thread(self.client.add_class,scope,payload)
                if not isinstance(result.get('session_id'),str):
                    raise BackendError('BAD_RESPONSE','课次写入结果未确认。',uncertain=True)
            except BackendError as exc:
                if not exc.uncertain:
                    with self.db() as db:
                        db.execute('DELETE FROM timetable_entries WHERE scope=? AND entry_key=?',(scope,digest))
                return f'已新增{added}次课，跳过{skipped}次；后续导入停止，未回滚已成功课次。'+str(exc)+' 请核对后重发文件。'
            with self.db() as db:
                db.execute("UPDATE timetable_entries SET state='done',session_id=? WHERE scope=? AND entry_key=?",
                           (result['session_id'],scope,digest))
            added+=1
            existing.add(key)
            if progress:
                await progress(f'正在导入课表：已新增{added}次，跳过{skipped}次，共{len(sessions)}次。')
        self.store._invalidate()
        return (f"已导入{parsed['term']}：新增{added}次课，跳过{skipped}次已有课程。"
                f'\n第1周周一：{monday}。网页刷新后可查看。'
                '\n教师、周次等原始信息保留在本地导入记录；B当前课程接口仅保存课程名、地点和具体上课时间。')
