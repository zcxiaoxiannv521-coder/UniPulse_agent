"""独立本机人工验收环境。非产品接口，不部署，不连接个人数据库。

仓库根目录运行：python -m web.tests.manual_timetable_runner
所有监听仅127.0.0.1；退出时清理子进程和临时数据库。
"""
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import http.client
import argparse
import sqlite3
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs


def panel_credentials(auth):
    """每次读取控制页重新签发；已有凭据继续按原有效期校验。"""
    return {label:auth.create_token(uid,ttl_minutes=240)
            for label,uid in [('用户甲','us_demo_a'),('用户乙','us_manual_b')]}


def restore_test_database(source, destination):
    """只复制显式指定的测试库，不在原文件上写入。"""
    source=Path(source).resolve()
    if not source.is_file():
        raise ValueError('指定的测试备份不存在。')
    with sqlite3.connect(source.as_uri()+'?mode=ro',uri=True) as src, sqlite3.connect(destination) as dst:
        src.backup(dst)


def main():
    os.environ.update(UNIPULSE_TIME_MODE='demo',UNIPULSE_DEMO_NOW='2026-11-30T09:00:00+08:00',
                      UNIPULSE_AUTH_MODE='production',UNIPULSE_TOKEN_SECRET=secrets.token_urlsafe(48))
    root=Path(__file__).resolve().parents[2]
    os.chdir(root)
    from api import app as app_module,auth
    from database.connection import get_connection,init_db
    from demo.seed import seed
    from services import queries,preview,scheduler
    import uvicorn

    options=argparse.ArgumentParser(description='本机独立脱敏人工验收')
    options.add_argument('--restore-db',type=Path,help='从已有脱敏测试备份复制恢复；原文件不修改')
    args=options.parse_args()
    temporary=tempfile.TemporaryDirectory(prefix='unipulse-manual-')
    db=Path(temporary.name)/'acceptance.sqlite3'
    if args.restore_db:
        restore_test_database(args.restore_db,db)
    init_db(db)
    conn=get_connection(db)
    if not args.restore_db:
        seed(conn)
    with conn:
        conn.execute("UPDATE users SET name='验收用户甲' WHERE id='us_demo_a'")
        conn.execute("INSERT OR IGNORE INTO users (id,name) VALUES ('us_manual_b','验收用户乙')")
    conn.close()
    for module in (queries,preview,scheduler):
        module.get_connection=lambda:get_connection(db)
    app_module.init_db=lambda:db
    app_module.DB_PATH=db
    control_nonce=secrets.token_urlsafe(32)
    state={'armed':False,'block_query':False,'confirm_requests':0,'blocked_queries':0,'backend_confirmed':0}
    lock=threading.Lock()
    backend=uvicorn.Server(uvicorn.Config(app_module.app,host='127.0.0.1',port=8056,log_level='error',access_log=False))
    backend_thread=threading.Thread(target=backend.run,daemon=True)
    backend_thread.start()
    for _ in range(100):
        if backend.started:
            break
        time.sleep(.05)
    if not backend.started:
        raise RuntimeError('独立验收后端未启动；未修改原数据。')

    class SilentHandler(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass

        def reply(self,status,body,content_type='text/html; charset=utf-8'):
            self.send_response(status)
            self.send_header('Content-Type',content_type)
            self.send_header('Content-Length',str(len(body)))
            self.send_header('Cache-Control','no-store')
            self.end_headers()
            self.wfile.write(body)

    class FaultProxy(SilentHandler):
        def dispatch(self):
            body=self.rfile.read(int(self.headers.get('Content-Length',0)))
            confirm=self.command=='POST' and self.path.endswith('/confirm') and '/timetables/' in self.path
            detail=self.command=='GET' and '/timetables/' in self.path
            with lock:
                if detail and state['block_query']:
                    state['blocked_queries']+=1
                    self.reply(503,rb'{"ok":false,"error":{"code":"ACCEPTANCE_NETWORK_FAILURE","message":"\u9a8c\u6536\u73af\u5883\u6682\u65f6\u4e2d\u65ad\u72b6\u6001\u67e5\u8be2\uff0c\u8bf7\u5728\u63a7\u5236\u9875\u6062\u590d\u8fde\u63a5\u3002"}}','application/json')
                    return
                if confirm:
                    state['confirm_requests']+=1
                should_drop=confirm and state['armed']
            connection=http.client.HTTPConnection('127.0.0.1',8056,timeout=60)
            try:
                headers={k:v for k,v in self.headers.items() if k.lower() not in {'host','connection'}}
                connection.request(self.command,self.path,body=body or None,headers=headers)
                response=connection.getresponse()
                data=response.read()
                if confirm and response.status==200:
                    with lock:
                        state['backend_confirmed']+=1
                if should_drop:
                    with lock:
                        state['armed']=False
                        state['block_query']=True
                    self.close_connection=True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.connection.close()
                    return
                self.reply(response.status,data,'application/json')
            except OSError:
                if not self.wfile.closed:
                    try:
                        self.reply(503,rb'{"ok":false,"error":{"code":"TEST_BACKEND_OFFLINE","message":"\u9a8c\u6536\u670d\u52a1\u6682\u65f6\u4e0d\u53ef\u7528"}}','application/json')
                    except OSError:
                        pass
            finally:
                connection.close()

        do_GET=dispatch
        do_POST=dispatch

    class Control(SilentHandler):
        def do_GET(self):
            with lock:
                current=dict(state)
            status='查询暂时中断，请先核对网页未误报成功，再恢复连接' if current['block_query'] else '已等待下一次确认：后端保存后将中断响应及查询' if current['armed'] else '连接正常'
            conn=get_connection(db)
            counts={name:conn.execute("SELECT COUNT(*) FROM class_sessions WHERE user_id=?",(uid,)).fetchone()[0] for name,uid in [('用户甲','us_demo_a'),('用户乙','us_manual_b')]}
            conn.close()
            tokens=panel_credentials(auth)
            fields=''.join(f'<h3>{name}的临时验收凭据</h3><textarea readonly rows="3" style="width:100%">{escape(token)}</textarea>' for name,token in tokens.items())
            page=f'''<!doctype html><meta charset="utf-8"><title>UniPulse 独立验收控制页</title>
<style>body{{font:17px system-ui;max-width:850px;margin:36px auto;padding:0 24px;background:#f2f6f3;color:#164b35}}button,a{{font-size:17px}}button{{padding:12px;margin:6px}}textarea{{font-size:14px;word-break:break-all}}.card{{background:white;padding:22px;border-radius:12px;margin:18px 0}}</style>
<h1>独立验收控制页</h1><p>本页每次刷新都会提供新凭据，复制后4小时内有效。凭据过期时刷新本页，重新复制；旧凭据仍按原有效期校验。</p><p>仅供本机脱敏测试，不连接原8545网页数据库；关闭程序后本测试库删除。</p>
<div class="card"><a href="http://127.0.0.1:8556/" target="_blank">打开独立验收网页</a><p>状态：{status}</p>
<form method="post"><input type="hidden" name="nonce" value="{control_nonce}"><button name="action" value="arm">启用一次确认断线</button><button name="action" value="restore">恢复连接</button></form>
<p>已收到确认请求：{current['confirm_requests']} 次；后端成功返回：{current['backend_confirmed']} 次；已中断查询：{current['blocked_queries']} 次。</p>
<p>独立数据库课次：用户甲 {counts['用户甲']}，用户乙 {counts['用户乙']}。刷新本页查看最新数值。</p></div>
<div class="card"><h2>先测断线恢复</h2><ol><li>复制用户甲凭据，在独立验收网页登录。</li><li>上传原脱敏样例，选2026-09-07，解析预览，暂不确认。</li><li>回本页点“启用一次确认断线”，再回网页点“确认导入”。</li><li>网页应显示结果尚未核实，不能重复确认；本页应只收到1次确认。</li><li>回本页点“恢复连接”，再回网页点“查询导入状态”。应恢复新增20的真实结果。</li></ol></div>
<div class="card"><h2>再测用户隔离</h2><ol><li>记录用户甲已导入课表后，在网页左侧点“清除本次会话凭据”。</li><li>用用户乙凭据登录。应显示验收用户乙，课表不含用户甲的课程，旧预览和结果不应出现。</li><li>用户乙上传同一样例并预览，应准备新增20、重复0。先不要确认。</li><li>清除凭据再用用户甲登录，应仍可按日期查看此前导入的课程。</li></ol>{fields}</div>'''
            self.reply(200,page.encode())

        def do_POST(self):
            form=parse_qs(self.rfile.read(int(self.headers.get('Content-Length',0))).decode())
            if not secrets.compare_digest(form.get('nonce',[''])[0],control_nonce):
                self.reply(403,b'Invalid request')
                return
            action=form.get('action',[''])[0]
            with lock:
                if action=='arm' and not state['block_query']:
                    state['armed']=True
                elif action=='restore':
                    state['armed']=False
                    state['block_query']=False
            self.send_response(303)
            self.send_header('Location','/')
            self.end_headers()

    proxy=ThreadingHTTPServer(('127.0.0.1',8057),FaultProxy)
    panel=ThreadingHTTPServer(('127.0.0.1',8058),Control)
    for http_server in (proxy,panel):
        threading.Thread(target=http_server.serve_forever,daemon=True).start()
    env=dict(os.environ)
    for key in list(env):
        if 'SECRET' in key or key.endswith('_API_KEY') or key in {'UNIPULSE_LOCAL_TEST','UNIPULSE_API_TOKEN'}:
            env.pop(key,None)
    env['UNIPULSE_API_BASE']='http://127.0.0.1:8057'
    process=subprocess.Popen([sys.executable,'-m','streamlit','run','web/app.py','--server.address','127.0.0.1','--server.port','8556','--server.headless','true','--browser.gatherUsageStats','false'],env=env)
    print('独立验收控制页：http://127.0.0.1:8058/；网页：http://127.0.0.1:8556/；原课表未修改。',flush=True)
    try:
        process.wait()
    except KeyboardInterrupt:
        pass
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        proxy.shutdown()
        panel.shutdown()
        proxy.server_close()
        panel.server_close()
        backend.should_exit=True
        backend_thread.join(timeout=5)
        temporary.cleanup()


if __name__=='__main__':
    main()
