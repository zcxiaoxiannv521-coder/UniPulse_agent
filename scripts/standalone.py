"""Run the submitted B API, C web, and A Agent on one operator-owned machine.

No public listener, mock identity, automatic binding, or implicit data reset.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime, timezone, timedelta
from urllib.request import build_opener, ProxyHandler

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
STATE = ROOT / ".runtime" / "standalone"
USER = "us_joint_a"
BASE = "http://127.0.0.1:8050"
WEB = "http://127.0.0.1:8550"
AGENT = ROOT / "agent" / "unipulse"


class OperatorError(ValueError):
    """A deliberately credential-free message that may be shown to the operator."""


def private_write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        output.write(value)


def prepare(state=STATE, db_path=None):
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    state.chmod(0o700)
    path = state / "service.json"
    if not path.exists():
        private_write(path, json.dumps({"token_secret": secrets.token_urlsafe(48),
                                       "agent_secret": secrets.token_urlsafe(48)}))
    path.chmod(0o600)
    config = json.loads(path.read_text(encoding="utf-8"))
    if any(not isinstance(config.get(k), str) or len(config[k]) < 32
           for k in ("token_secret", "agent_secret")):
        raise OperatorError("本地服务配置损坏；请保留文件并检查，不会自动更换密钥。")
    env_path = state / "agent.env"
    if not env_path.exists():
        private_write(env_path, "# 只在本机填写，不发送到聊天或 GitHub。\n"
                      "WECHAT_BOT_ID=\nWECHAT_BOT_SECRET=\nDEEPSEEK_API_KEY=\n"
                      "LLM_PROVIDER=deepseek\nDEEPSEEK_MODEL=deepseek-flash\n")
    from database.connection import DB_PATH, init_db, get_connection
    db_path = db_path or DB_PATH
    init_db(db_path)
    with closing(get_connection(db_path)) as db, db:
        db.execute("INSERT OR IGNORE INTO users(id,name) VALUES (?,?)", (USER, "独立联调用户"))
    return config


def role_env(role, config):
    # Child processes do not inherit unrelated model/bot credentials or test shortcuts.
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("UNIPULSE_", "WECHAT_", "DEEPSEEK_", "ZHIPU_"))
           and not k.endswith(("_TOKEN", "_SECRET", "_API_KEY"))}
    env.update(PYTHONUNBUFFERED="1", TZ="Asia/Shanghai")
    if role == "backend":
        env.update(UNIPULSE_AUTH_MODE="production", UNIPULSE_TIME_MODE="real",
                   UNIPULSE_TOKEN_SECRET=config["token_secret"],
                   UNIPULSE_AGENT_SECRET=config["agent_secret"])
    elif role == "web":
        env["UNIPULSE_API_BASE"] = BASE
    elif role == "agent":
        from dotenv import dotenv_values
        allowed = {"WECHAT_BOT_ID", "WECHAT_BOT_SECRET", "DEEPSEEK_API_KEY", "ZHIPU_API_KEY",
                   "LLM_PROVIDER", "DEEPSEEK_MODEL"}
        values = dotenv_values(STATE / "agent.env")
        env.update({k: v for k, v in values.items() if k in allowed and v})
        env.update(UNIPULSE_BASE_URL=BASE, UNIPULSE_AGENT_SECRET=config["agent_secret"],
                   UNIPULSE_DASHBOARD_BASE_URL=WEB,
                   TASK_BACKEND="http", AGENT_RUNTIME="native",
                   UNIPULSE_IDENTITY_CAPTURE=str(STATE / "sender.json"))
    else:
        raise ValueError("未知进程角色")
    return env


def issue_token(config, state=STATE):
    from api.auth import create_token
    previous = os.environ.copy()
    try:
        os.environ.update(role_env("backend", config))
        token = create_token(USER, ttl_minutes=240, mode="production")
    finally:
        os.environ.clear()
        os.environ.update(previous)
    path = state / "web-token.txt"
    private_write(path, token + "\n")
    return path


def acquire_agent_lock(bot_id, state=STATE):
    """Prevent duplicate menu launches for this bot in this local checkout."""
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    name = "agent-" + hashlib.sha256(bot_id.encode()).hexdigest()[:24] + ".lock"
    fd = os.open(state / name, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise OperatorError("本机已有同一机器人的 Agent 在运行，请保留原窗口；不要重复启动。") from None
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    os.set_inheritable(fd, True)
    return fd


def health():
    try:
        with build_opener(ProxyHandler({})).open(BASE + "/health", timeout=2) as response:
            return json.load(response)
    except (OSError, ValueError):
        return None


def bind_sender(state=STATE, db_path=None):
    from database.connection import DB_PATH, get_connection
    from dotenv import dotenv_values
    if not (state / "sender.json").exists():
        raise OperatorError("尚未收到真实私聊身份；请先启动企微 Agent，再私聊机器人发送一条消息。")
    data = json.loads((state / "sender.json").read_text(encoding="utf-8"))
    values = dotenv_values(state / "agent.env")
    age = datetime.now(timezone.utc) - datetime.fromisoformat(data["received_at"])
    sender = data.get("sender_userid")
    if (data.get("source") != "authenticated_sdk_private_message" or
            not values.get("WECHAT_BOT_ID") or data.get("bot_id") != values["WECHAT_BOT_ID"] or
            not isinstance(sender, str) or not sender.strip() or
            not timedelta(0) <= age <= timedelta(hours=24)):
        raise OperatorError("身份记录不符合当前机器人或已过期，请重新从真实企微私聊获取。")
    with closing(get_connection(db_path or DB_PATH)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT wecom_userid FROM users WHERE id=?", (USER,)).fetchone()
        owner = db.execute("SELECT id FROM users WHERE wecom_userid=?", (sender,)).fetchone()
        if row is None or row[0] not in (None, sender) or (owner and owner[0] != USER):
            raise OperatorError("已有身份绑定冲突；未覆盖，请人工核对。")
        db.execute("UPDATE users SET wecom_userid=? WHERE id=?", (sender, USER))


def start(config):
    for port in (8050, 8550):
        with socket.socket() as check:
            if check.connect_ex(("127.0.0.1", port)) == 0:
                raise OperatorError(f"端口 {port} 已占用；请使用现有服务或先停止旧进程。")
    children = []
    try:
        children.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "api.app:app",
            "--host", "127.0.0.1", "--port", "8050", "--no-access-log", "--log-level", "warning"],
            cwd=ROOT, env=role_env("backend", config)))
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if children[0].poll() is not None:
                raise OperatorError("后端启动失败，网页未启动。")
            result = health()
            if result:
                break
            time.sleep(0.2)
        else:
            raise OperatorError("后端未就绪，网页未启动。")
        children.append(subprocess.Popen([sys.executable, "-m", "streamlit", "run", "web/app.py",
            "--server.address", "127.0.0.1", "--server.port", "8550",
            "--browser.gatherUsageStats", "false", "--server.headless", "true"],
            cwd=ROOT, env=role_env("web", config)))
        print(f"网页：{WEB}；后端：{BASE}；测试用户：{USER}", flush=True)
        print(f"访问凭据已保存到 {issue_token(config)}（4小时有效，未输出内容）。", flush=True)
        print("此窗口保持运行；按 Ctrl+C 停止本次服务。旧验收环境未修改。", flush=True)
        while all(p.poll() is None for p in children):
            time.sleep(1)
    finally:
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def main():
    parser = argparse.ArgumentParser(description="UniPulse 独立联调助手")
    parser.add_argument("action", choices=("prepare", "start", "token", "doctor", "agent", "bind"))
    args = parser.parse_args()
    try:
        config = prepare()
        if args.action == "start":
            start(config)
        elif args.action == "token":
            print(f"新凭据已写入 {issue_token(config)}（4小时有效）。")
        elif args.action == "bind":
            bind_sender()
            print(f"已将本机捕获的真实企微身份绑定到 {USER}；未输出身份或凭据。")
        elif args.action in {"doctor", "agent"}:
            env = role_env("agent", config)
            provider = env.get("LLM_PROVIDER", "deepseek")
            required = ("WECHAT_BOT_ID", "WECHAT_BOT_SECRET",
                        "ZHIPU_API_KEY" if provider == "zhipu" else "DEEPSEEK_API_KEY")
            missing = [key for key in required if not env.get(key, "").strip()]
            if args.action == "doctor":
                print(f"后端：{'可连接' if health() else '未启动或不可连接'}；测试用户：{USER}")
                print("企微与模型配置：" + ("待填写 " + "、".join(missing) if missing else "字段已填写，尚需真实连接验证"))
                print(f"配置文件：{STATE / 'agent.env'}")
            elif missing:
                raise OperatorError("请在本机 agent.env 填写：" + "、".join(missing) + "；当前未启动企微连接。")
            elif not health():
                raise OperatorError("请先启动独立后端和网页。")
            else:
                acquire_agent_lock(env["WECHAT_BOT_ID"])
                os.chdir(AGENT)
                os.execve(sys.executable, [sys.executable, "wechat_smoke_test.py"], env)
        else:
            print(f"独立环境已准备；真实企微身份尚需获取和绑定。配置目录：{STATE}")
        return 0
    except KeyboardInterrupt:
        return 0
    except OperatorError as error:
        print(str(error), file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError):
        # Never stringify an exception containing a private record or dotenv content.
        print("操作未完成。请检查端口、私密配置和身份记录；使用 doctor 查看缺少的配置。", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
