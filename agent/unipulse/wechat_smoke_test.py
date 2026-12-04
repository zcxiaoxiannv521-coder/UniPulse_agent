import asyncio
import contextlib
import os
import sqlite3
import time
from pathlib import Path
from uuid import uuid4


def main():
    try:
        from aibot import WSClient, WSClientOptions, generate_req_id
        from dotenv import load_dotenv
        from llm_client import ModelRequestError
        from model_config import get_model_config
        from conversation_store import ConversationStore, conversation_scope
        from task_store import TaskStore, TaskValidationError
        from backend_task_store import create_task_store
        from reminder_worker import ReminderWorker, worker_enabled
        from agent_tools import AgentHarness, AgentReply
        from timetable_import import TimetableImporter
        from wechat_files import SafeSDKLogger, handle_timetable_file
        from identity_capture import capture_sender
    except ModuleNotFoundError:
        raise SystemExit("缺少依赖，请先按 README.md 安装 requirements.txt。")

    config_path = Path(__file__).with_name(".env")
    load_dotenv(config_path, encoding="utf-8-sig")
    bot_id = os.getenv("WECHAT_BOT_ID", "").strip()
    secret = os.getenv("WECHAT_BOT_SECRET", "").strip()
    if not bot_id or not secret:
        raise SystemExit(f"请先在 {config_path} 填写 Bot ID 和 Secret，然后重新运行。")
    try:
        model_config = get_model_config()
    except ValueError as error:
        raise SystemExit(str(error)) from None
    api_key = os.getenv(model_config.key_env, "").strip()
    if not api_key:
        raise SystemExit(f"请在 {config_path} 填写 {model_config.key_env}=你的{model_config.name}密钥，保存后重新运行。")

    runtime_name = os.getenv("AGENT_RUNTIME", "native").strip().lower()
    runtime = None
    if runtime_name == "langchain":
        try:
            from langchain_runtime import LangChainRuntime
            runtime = LangChainRuntime.from_config(model_config, api_key)
        except ImportError:
            raise SystemExit("请先在项目环境中安装 requirements-langchain.txt。") from None
        except ValueError:
            raise SystemExit("请检查 LangChain 配置：LLM_PROVIDER=deepseek，并填写 DeepSeek 模型名及密钥。") from None
    elif runtime_name != "native":
        raise SystemExit("AGENT_RUNTIME 请填写 native 或 langchain。")

    client = WSClient(WSClientOptions(bot_id=bot_id, secret=secret, logger=SafeSDKLogger()))
    authenticated = False
    model_lock = asyncio.Semaphore(1)
    try:
        memory = ConversationStore(Path(__file__).parent / "data" / "conversations.sqlite3")
        tasks = create_task_store(Path(__file__).parent / "data" / "tasks.sqlite3", bot_id)
        agent = AgentHarness(tasks, runtime=runtime)
        timetable = TimetableImporter(tasks)
        reminder_worker = ReminderWorker(tasks.client, client.send_message) if worker_enabled() else None
    except (OSError, sqlite3.Error):
        raise SystemExit("无法打开本地数据，请检查 unipulse/data 文件夹的读写权限。")
    except ValueError as error:
        raise SystemExit(str(error)) from None

    @client.on("authenticated")
    def on_authenticated():
        nonlocal authenticated
        authenticated = True
        print(f"企微认证成功！当前模型：{model_config.name} / {model_config.model}。", flush=True)
        print(f"Agent 运行方式：{runtime_name}", flush=True)
        print("任务数据：B 正式 HTTP API。", flush=True)
        if reminder_worker is not None:
            started = reminder_worker.start()
            print(
                "主动提醒 Worker：已启动（每 {} 秒领取一次，批量 {}）。".format(
                    reminder_worker.poll_interval, reminder_worker.claim_limit
                ) if started else "主动提醒 Worker：已在运行。",
                flush=True,
            )
        else:
            print("主动提醒 Worker：已关闭（UNIPULSE_REMINDER_WORKER_ENABLED）。", flush=True)
        if model_config.provider == "deepseek":
            print("DeepSeek API 按用量计费；已关闭思考模式，保留对话记忆和业务工具。", flush=True)

    @client.on("message.file")
    async def on_file(frame):
        await handle_timetable_file(client,frame,bot_id,timetable,model_lock,generate_req_id('stream'))

    @client.on("disconnected")
    def on_disconnected(_reason):
        nonlocal authenticated
        authenticated = False
        print("企微连接已断开，暂时无法收发消息；请保留此窗口等待重连，并确认其他电脑未运行同一机器人。", flush=True)

    @client.on("reconnecting")
    def on_reconnecting(attempt):
        print(f"正在重新连接企微（第{attempt}次），认证成功后再继续测试。", flush=True)

    @client.on("message.text")
    async def on_text(frame):
        body = frame.get("body", {})
        text = body.get("text", {}).get("content", "").strip()
        if not text:
            return
        stream_id = generate_req_id("stream")
        try:
            if len(text) > 8000:
                await client.reply_stream(frame, stream_id, "这段内容过长，请分成几段发送。", True)
                return
            try:
                scope = conversation_scope(body, bot_id)
                if capture_sender(body, bot_id, authenticated=authenticated):
                    print("已收到真实私聊身份；请在本机执行绑定操作，未自动绑定。", flush=True)
            except ValueError as error:
                await client.reply_stream(frame, stream_id, str(error), True)
                return
            message_id = body.get("msgid")
            if not isinstance(message_id, str) or not message_id:
                message_id = uuid4().hex
            async with model_lock:
                if text.strip().startswith('课表起始'):
                    last_import_update=0.0
                    async def import_progress(content):
                        nonlocal last_import_update
                        if time.monotonic()-last_import_update>=2:
                            await client.reply_stream(frame,stream_id,content,False)
                            last_import_update=time.monotonic()
                    try:
                        reply=await timetable.command(scope,text,import_progress)
                    except TaskValidationError as error:
                        reply=str(error)
                    if reply is not None:
                        await client.reply_stream(frame,stream_id,reply,True)
                        return
                if text in {"清空记忆", "清空对话", "新对话"}:
                    memory.clear(scope)
                    tasks.cancel_pending(scope)
                    await client.reply_stream(frame, stream_id, "已清空最近聊天并取消待确认安排，已保存任务和长期记录仍保留。", True)
                    return
                reply = memory.get_reply(scope, message_id)
                result = None
                if reply is None:
                    if text.strip() in {"提醒状态", "提醒设置", "开启提醒", "关闭提醒"}:
                        reminder_reply = (
                            "主动提醒 Worker 已启用；到期提醒会按 B 的记录发送到你的企微。"
                            if reminder_worker is not None
                            else "主动提醒 Worker 当前未启用；任务和进度仍可正常操作。"
                        )
                        memory.save_turn(scope, message_id, text, reminder_reply)
                        await client.reply_stream(frame, stream_id, reminder_reply, True)
                        return
                    history = memory.get_history(scope)
                    started_at = time.monotonic()
                    last_update = 0.0
                    has_output = False
                    update_lock = asyncio.Lock()

                    async def show_partial(content):
                        nonlocal last_update, has_output
                        async with update_lock:
                            now = time.monotonic()
                            if has_output and now - last_update < 1:
                                return
                            await client.reply_stream(frame, stream_id, content, False)
                            has_output = True
                            last_update = now

                    async def show_waiting():
                        nonlocal has_output, last_update
                        await asyncio.sleep(0.8)
                        async with update_lock:
                            if not has_output:
                                await client.reply_stream(frame, stream_id, "我看看。", False)
                                has_output = True
                                last_update = time.monotonic()

                    waiting_task = asyncio.create_task(show_waiting())
                    try:
                        result = await agent.handle(text, api_key, scope, message_id, history, on_text=show_partial)
                        reply = result.text
                    except ModelRequestError as error:
                        print(f"模型调用未成功：{error}", flush=True)
                        reply = str(error)
                        result = AgentReply(reply)
                    else:
                        if result.reset_history:
                            memory.clear(scope)
                        elif not result.sensitive:
                            memory.save_turn(scope, message_id, text, reply)
                    finally:
                        waiting_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await waiting_task
                    print(f"本次处理用时 {time.monotonic() - started_at:.1f} 秒。", flush=True)
                await client.reply_stream(frame, stream_id, reply, True)
                if result is not None:
                    agent.reply_sent(scope, result)
            print("已处理并回复一条文本消息。", flush=True)
        except (OSError, sqlite3.Error):
            print("本地数据读写失败，本次结果未核验。", flush=True)
            await client.reply_stream(frame, stream_id, "本地数据读写失败，本次结果未核验；请检查程序后发送“我的待办”核对。", True)
        except Exception as error:
            print(f"回复失败（{type(error).__name__}），请检查网络并重试。", flush=True)

    @client.on("error")
    def on_error(error):
        if isinstance(error, ImportError) and "python-socks" in str(error):
            print("当前企微连接需要 SOCKS 代理组件。请安装 requirements-standalone.txt 后停止旧进程，再从菜单选择3重新启动。", flush=True)
            return
        print(f"连接出现错误（{type(error).__name__}），请检查机器人配置和网络。", flush=True)

    print("正在连接企业微信；按 Ctrl+C 停止。", flush=True)
    try:
        client.run()
    except KeyboardInterrupt:
        print("测试程序已停止。")
    finally:
        if reminder_worker is not None:
            reminder_worker.request_stop()
        tasks.client.close()


if __name__ == "__main__":
    main()
