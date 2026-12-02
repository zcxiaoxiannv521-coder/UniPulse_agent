import asyncio
import copy
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock
import xml.etree.ElementTree as ET
import zipfile

from backend_client import BackendError
from task_store import TaskValidationError
from timetable_import import TimetableImporter,parse_bytes
from timetable_parser import W
from wechat_files import handle_timetable_file,validate_url

SCOPE=json.dumps(['bot','alice'])
OTHER=json.dumps(['bot','bob'])


def sample():
    doc=ET.Element(W+'document')
    body=ET.SubElement(doc,W+'body')
    ET.SubElement(ET.SubElement(body,W+'p'),W+'t').text='2026学年度第一学期测试课程表'
    tbl=ET.SubElement(body,W+'tbl')
    for index,values in enumerate([
        ['', '星期日','星期一','星期二','星期三','星期四','星期五','星期六'],
        ['第1节08:00~08:45','','1-2每周/本(专必)测试课程/测试教师/教室A/20人','','','','',''],
        ['第2节08:55~09:40','','','','','','','']]):
        row=ET.SubElement(tbl,W+'tr')
        for column,text in enumerate(values):
            cell=ET.SubElement(row,W+'tc')
            if column==2 and index:
                merge=ET.SubElement(ET.SubElement(cell,W+'tcPr'),W+'vMerge')
                if index==1: merge.set(W+'val','restart')
            ET.SubElement(ET.SubElement(cell,W+'p'),W+'t').text=text
    return ET.tostring(doc,encoding='utf-8')


class FakeStore:
    def __init__(self,path):
        self.path=path
        self.client=self
        self.records={SCOPE:[],OTHER:[]}
        self.calls=0
        self.fail_after=None
        self.unknown=False
    def _scope(self,scope):
        if json.loads(scope)[0]!='bot': raise TaskValidationError('身份不匹配')
    def _invalidate(self): pass
    def workspace(self,scope): return {'classes':copy.deepcopy(self.records[scope])}
    def add_class(self,scope,payload):
        self.calls+=1
        if self.fail_after==self.calls and not self.unknown:
            raise BackendError('NETWORK','连接失败',uncertain=True)
        record={**payload,'id':'cs_'+str(self.calls)}
        self.records[scope].append(record)
        if self.fail_after==self.calls:
            raise BackendError('NETWORK','结果未确认',uncertain=True)
        return {'session_id':record['id'],'class':record}


class ImportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store=FakeStore(Path(self.temp.name)/'state.db')
        self.importer=TimetableImporter(self.store)

    async def test_file_parses_then_date_command_imports_and_repeated_file_skips(self):
        result=await self.importer.receive(sample(),'课表.doc',SCOPE)
        self.assertIn('尚未写入',result)
        self.assertEqual(self.store.calls,0)
        result=await self.importer.command(SCOPE,'课表起始 2026-09-07')
        self.assertIn('新增2次',result)
        self.assertEqual([r['start_at'][:10] for r in self.store.records[SCOPE]],['2026-09-07','2026-09-14'])
        self.assertEqual(self.store.records[SCOPE][0]['end_at'],'2026-09-07T09:40:00+08:00')
        restarted=TimetableImporter(self.store)
        result=await restarted.receive(sample(),'又发送了一次.doc',SCOPE)
        self.assertIn('跳过2次',result)
        self.assertEqual(self.store.calls,2)
        self.assertIn('不能直接换日期',await restarted.command(SCOPE,'课表起始 2026-09-14'))
        self.assertEqual(self.store.calls,2)

    async def test_wrong_weekday_and_user_isolation(self):
        await self.importer.receive(sample(),'课表.doc',SCOPE)
        self.assertIn('不是周一',await self.importer.command(SCOPE,'课表起始 2026-03-01'))
        self.assertIn('先发送',await self.importer.command(OTHER,'课表起始 2026-09-07'))
        self.assertEqual(self.store.calls,0)

    async def test_conflicts_are_checked_before_writes(self):
        self.store.records[SCOPE]=[{'course':'已有课','location':'B','start_at':'2026-09-07T08:30:00+08:00','end_at':'2026-09-07T10:00:00+08:00'}]
        await self.importer.receive(sample(),'课表.doc',SCOPE)
        with self.assertRaises(TaskValidationError):
            await self.importer.command(SCOPE,'课表起始 2026-09-07')
        self.assertEqual(self.store.calls,0)

    async def test_timeout_after_commit_is_reconciled_without_duplicate(self):
        await self.importer.receive(sample(),'课表.doc',SCOPE)
        self.store.fail_after=2
        self.store.unknown=True
        result=await self.importer.command(SCOPE,'课表起始 2026-09-07')
        self.assertIn('后续导入停止',result)
        self.store.fail_after=None
        result=await self.importer.receive(sample(),'课表.doc',SCOPE)
        self.assertIn('跳过2次',result)
        self.assertEqual(self.store.calls,2)

    async def test_known_previous_entry_not_resurrected_when_removed_in_B(self):
        await self.importer.receive(sample(),'课表.doc',SCOPE)
        await self.importer.command(SCOPE,'课表起始 2026-09-07')
        self.store.records[SCOPE].pop()
        result=await self.importer.receive(sample(),'课表.doc',SCOPE)
        self.assertIn('未自动补回',result)
        self.assertEqual(self.store.calls,2)

    async def test_real_file_handler_download_parse_and_private_scope(self):
        client=type('Client',(),{'reply_stream':AsyncMock()})()
        frame={'body':{'chattype':'single','from':{'userid':'alice'},'file':{'url':'https://work.weixin.qq.com/download','aeskey':'test-only'}}}
        download=AsyncMock(return_value=(sample(),'课表.doc'))
        await handle_timetable_file(client,frame,'bot',self.importer,asyncio.Lock(),'stream',download)
        self.assertIn('已解析',client.reply_stream.call_args.args[2])
        self.assertTrue(client.reply_stream.call_args.args[3])
        frame['body']['chattype']='group'
        await handle_timetable_file(client,frame,'bot',self.importer,asyncio.Lock(),'stream2',download)
        self.assertEqual(download.await_count,1)

    def test_docx_xml_and_invalid_files(self):
        parsed=parse_bytes(sample(),'课表.doc')
        self.assertEqual(parsed['summary']['weekly_rules'],1)
        archive=io.BytesIO()
        with zipfile.ZipFile(archive,'w') as z:
            z.writestr('word/document.xml',sample())
        self.assertEqual(parse_bytes(archive.getvalue(),'课表.docx')['summary'],parsed['summary'])
        for data,name in [(b'not a word file','课表.doc'),(sample(),'file.exe'),(b'<!DOCTYPE x><x/>','课表.doc')]:
            with self.assertRaises(TaskValidationError): parse_bytes(data,name)

    def test_download_allowlist(self):
        validate_url('https://work.weixin.qq.com/download?key=not-real')
        for url in ['http://work.weixin.qq.com/x','https://127.0.0.1/x','https://work.weixin.qq.com.evil.test/x','https://a:b@work.weixin.qq.com/x']:
            with self.assertRaises(TaskValidationError): validate_url(url)


if __name__=='__main__': unittest.main()
