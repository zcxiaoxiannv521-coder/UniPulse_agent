"""Bounded download/decryption of files received through trusted WeCom callbacks."""
import asyncio
import re
import ssl
import time
from urllib.parse import urlparse, urljoin, unquote

import aiohttp
import certifi
from aibot.crypto_utils import decrypt_file
from task_store import TaskValidationError

LIMIT=20*1024*1024
HOSTS={'work.weixin.qq.com','qyapi.weixin.qq.com','wework.qpic.cn','wework.weixin.qq.com'}


class SafeSDKLogger:
    # SDK download/network diagnostics can include signed URLs. Keep details out of logs.
    def debug(self,*args): pass
    def info(self,*args): pass
    def warn(self,*args): print('企微通道提示：请检查连接或配置。',flush=True)
    def error(self,*args): print('企微通道出现错误，请检查连接或配置。',flush=True)


def validate_url(url):
    if not isinstance(url,str):
        raise TaskValidationError('文件下载信息不完整，请重新发送。')
    try:
        parsed=urlparse(url)
        valid=(parsed.scheme=='https' and parsed.hostname in HOSTS and not parsed.username and not parsed.password
               and parsed.port in {None,443})
    except ValueError:
        valid=False
    if not valid:
        raise TaskValidationError('文件下载来源暂不支持，本次未导入。')


async def download_file(info):
    url=info.get('url')
    validate_url(url)
    if isinstance(info.get('size'),int) and info['size']>LIMIT:
        raise TaskValidationError('请发送20MB以内的课表文件。')
    try:
        timeout=aiohttp.ClientTimeout(total=30)
        connector=aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where()))
        async with aiohttp.ClientSession(timeout=timeout,trust_env=False,connector=connector) as session:
            for attempt in range(4):
                validate_url(url)
                async with session.get(url,allow_redirects=False) as response:
                    if response.status in {301,302,303,307,308}:
                        url=urljoin(url,response.headers.get('Location',''))
                        continue
                    response.raise_for_status()
                    if response.content_length and response.content_length>LIMIT+1024:
                        raise TaskValidationError('请发送20MB以内的课表文件。')
                    data=bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        data.extend(chunk)
                        if len(data)>LIMIT+1024:
                            raise TaskValidationError('请发送20MB以内的课表文件。')
                    header=response.headers.get('Content-Disposition','')
                    match=re.search(r"filename\*=UTF-8''([^;]+)|filename=\"?([^\";]+)",header,re.I)
                    name=unquote((match[1] or match[2]).strip()) if match else (info.get('filename') or 'upload.doc')
                    raw=bytes(data)
                    if info.get('aeskey'):
                        raw=decrypt_file(raw,info['aeskey'])
                    if len(raw)>LIMIT:
                        raise TaskValidationError('请发送20MB以内的课表文件。')
                    return raw,name
        raise TaskValidationError('文件下载重定向过多，请重新发送。')
    except TaskValidationError:
        raise
    except Exception:
        raise TaskValidationError('文件下载或解密未成功，请重新发送；本次未导入。') from None


async def handle_timetable_file(client,frame,bot_id,importer,lock,stream_id,download=download_file):
    from conversation_store import conversation_scope
    body=frame.get('body',{})
    try:
        scope=conversation_scope(body,bot_id)
        info=body.get('file')
        if not isinstance(info,dict):
            raise TaskValidationError('没有读到文件信息，请重新发送。')
        async with lock:
            await client.reply_stream(frame,stream_id,'正在读取课表文件。',False)
            last_update=0
            async def progress(content):
                nonlocal last_update
                if time.monotonic()-last_update>=2:
                    await client.reply_stream(frame,stream_id,content,False)
                    last_update=time.monotonic()
            data,name=await download(info)
            result=await importer.receive(data,name,scope,progress)
            await client.reply_stream(frame,stream_id,result,True)
    except (TaskValidationError,ValueError) as exc:
        await client.reply_stream(frame,stream_id,str(exc),True)
    except Exception:
        await client.reply_stream(frame,stream_id,'课表导入未完成，请重新发送文件核对已成功课次。',True)
