import json
import sqlite3
from contextlib import closing
from pathlib import Path


def conversation_scope(body, bot_id):
    if body.get("chattype") != "single":
        raise ValueError("请在企业微信私聊中使用，个人对话记忆不会在群聊中读取。")
    sender = body.get("from")
    user_id = sender.get("userid") if isinstance(sender, dict) else None
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("无法确认当前企微用户，请重新进入机器人私聊后发送消息。")
    return json.dumps([bot_id, user_id], ensure_ascii=False, separators=(",", ":"))


class ConversationStore:
    def __init__(self, path, max_turns=12, max_context_chars=12000):
        if max_turns < 1 or max_context_chars < 1:
            raise ValueError("对话历史上限必须大于零。")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_turns = max_turns
        self.max_context_chars = max_context_chars
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS conversation_turns ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "scope TEXT NOT NULL, message_id TEXT NOT NULL, "
                "user_content TEXT NOT NULL, assistant_content TEXT NOT NULL, "
                "UNIQUE(scope, message_id))"
            )

    def get_history(self, scope):
        with closing(sqlite3.connect(self.path)) as connection:
            rows = connection.execute(
                "SELECT user_content, assistant_content FROM conversation_turns "
                "WHERE scope = ? ORDER BY id DESC LIMIT ?",
                (scope, self.max_turns),
            ).fetchall()
        selected = []
        total_chars = 0
        for user_content, assistant_content in rows:
            turn_chars = len(user_content) + len(assistant_content)
            if total_chars + turn_chars > self.max_context_chars:
                # A single long latest turn should not hide the entire conversation.
                if not selected:
                    budget = self.max_context_chars
                    user_limit = min(len(user_content), max((budget + 1) // 2, budget - len(assistant_content)))
                    def excerpt(value, limit):
                        if len(value) <= limit:
                            return value
                        if limit < 4:
                            return value[:limit]
                        head = limit // 2
                        return value[:head] + "…" + value[-(limit - head - 1):]
                    selected.append((excerpt(user_content, user_limit), excerpt(assistant_content, budget - user_limit)))
                break
            selected.append((user_content, assistant_content))
            total_chars += turn_chars
        messages = []
        for user_content, assistant_content in reversed(selected):
            messages.extend([
                {"role": "user", "content": user_content},
                {"role": "assistant", "content": assistant_content},
            ])
        return messages

    def get_reply(self, scope, message_id):
        with closing(sqlite3.connect(self.path)) as connection:
            row = connection.execute(
                "SELECT assistant_content FROM conversation_turns "
                "WHERE scope = ? AND message_id = ?",
                (scope, message_id),
            ).fetchone()
        return row[0] if row else None

    def save_turn(self, scope, message_id, user_content, assistant_content):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute(
                "INSERT OR IGNORE INTO conversation_turns "
                "(scope, message_id, user_content, assistant_content) VALUES (?, ?, ?, ?)",
                (scope, message_id, user_content, assistant_content),
            )
            connection.execute(
                "DELETE FROM conversation_turns WHERE scope = ? AND id NOT IN "
                "(SELECT id FROM conversation_turns WHERE scope = ? ORDER BY id DESC LIMIT ?)",
                (scope, scope, self.max_turns),
            )

    def clear(self, scope):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("DELETE FROM conversation_turns WHERE scope = ?", (scope,))
