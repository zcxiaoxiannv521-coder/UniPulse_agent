import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path


def search_terms(text):
    terms = []
    for word in re.findall(r"[A-Za-z0-9_]{2,}|[\u4e00-\u9fff]+", text):
        candidates = [word[:40]] if not re.fullmatch(r"[\u4e00-\u9fff]+", word) else [word[index:index + 2] for index in range(len(word) - 1)]
        for candidate in candidates:
            if candidate not in terms:
                terms.append(candidate)
                if len(terms) == 20:
                    return terms
    return terms


def retrieval_query(text):
    selected = []
    for term in search_terms(text):
        if len(" ".join([*selected, term])) > 200:
            break
        selected.append(term)
    return " ".join(selected)


class LongTermMemory:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS memory_notes ("
                "id INTEGER PRIMARY KEY, scope TEXT NOT NULL, content TEXT NOT NULL, "
                "recorded_at TEXT NOT NULL, UNIQUE(scope, content))"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS memory_inputs ("
                "scope TEXT NOT NULL, message_id TEXT NOT NULL, PRIMARY KEY(scope, message_id))"
            )

    def remember(self, scope, message_id, content):
        if not isinstance(content, str) or not 1 <= len(content.strip()) <= 1500:
            raise ValueError("请把要长期记住的内容分成每段不超过 1500 字发送。")
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute("INSERT OR IGNORE INTO memory_inputs VALUES (?, ?)", (scope, message_id))
            if cursor.rowcount == 0:
                return False
            connection.execute(
                "INSERT OR IGNORE INTO memory_notes (scope, content, recorded_at) VALUES (?, ?, ?)",
                (scope, content.strip(), datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")),
            )
        return True

    def search(self, scope, query="", offset=0):
        terms = search_terms(query)
        conditions = "scope = ?"
        parameters = [scope]
        if terms:
            conditions += " AND (" + " OR ".join("instr(lower(content), ?) > 0" for term in terms) + ")"
            parameters.extend(term.lower() for term in terms)
        with closing(sqlite3.connect(self.path)) as connection:
            total = connection.execute("SELECT COUNT(*) FROM memory_notes WHERE " + conditions, parameters).fetchone()[0]
            rows = connection.execute(
                "SELECT id, content, recorded_at FROM memory_notes WHERE " + conditions + " ORDER BY id DESC LIMIT 20 OFFSET ?",
                [*parameters, offset],
            ).fetchall()
        return {"total": total, "items": [{"id": row[0], "content": row[1], "recorded_at": row[2]} for row in rows]}

    def context(self, scope, query):
        recent = self.search(scope)
        query = retrieval_query(query)
        matched = self.search(scope, query) if query else {"items": []}
        selected = []
        seen = set()
        size = 0
        for note in [*matched["items"], *recent["items"]]:
            if note["id"] in seen:
                continue
            if size + len(note["content"]) > 8000 or len(selected) >= 12:
                continue
            selected.append({"content": note["content"], "recorded_at": note["recorded_at"]})
            seen.add(note["id"])
            size += len(note["content"])
        return {"total": recent["total"], "items": selected, "omitted": recent["total"] > len(selected)}

    def forget(self, scope, content=None):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            if content is None:
                cursor = connection.execute("DELETE FROM memory_notes WHERE scope = ?", (scope,))
            else:
                cursor = connection.execute("DELETE FROM memory_notes WHERE scope = ? AND content = ?", (scope, content))
        return cursor.rowcount
