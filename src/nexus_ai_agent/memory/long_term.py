from __future__ import annotations

import sqlite3
import struct
from pathlib import Path
from typing import Any

from nexus_ai_agent.llm.provider import LLMProvider


def _is_real_user_id(user_id: object) -> bool:
    """A personal principal is a positive, non-bool integer — never a group id."""
    return isinstance(user_id, int) and not isinstance(user_id, bool) and user_id > 0


def memory_scope_id(user_id: int | None) -> str | None:
    """Return the deterministic personal-memory scope for a user.

    The scope is stable across requests (``mem:u:<id>``) and belongs to exactly
    one user — it is never a shared or group scope.  A missing or ambiguous
    identity (``None``, ``0``, a boolean, a non-integer, or a negative group
    id) returns ``None``, which callers must treat as *fail closed*: no personal
    read, no personal write, no shared fallback.
    """
    if not _is_real_user_id(user_id):
        return None
    return f"mem:u:{user_id}"


def is_private_audience(chat_id: int | None, user_id: int | None) -> bool:
    """True only for a provable 1:1 chat (Telegram private chat_id == user_id).

    Group and unknown audiences are not private: the prompt context is shared
    by every member of a group, so personal memory must never be injected
    there (most restrictive safe default).  A missing or ambiguous identity is
    never a private audience.
    """
    return _is_real_user_id(chat_id) and _is_real_user_id(user_id) and chat_id == user_id


class LongTermMemory:
    DIM = 384

    def __init__(self, vector_path: str, llm: LLMProvider) -> None:
        self._path = vector_path
        self._llm = llm
        self._conn: sqlite3.Connection | None = None
        self._use_vec: bool = False

    def _conn_(self) -> sqlite3.Connection:
        """
        Create/open the sqlite store and best-effort enable sqlite-vec.

        This module must be offline-safe:
          - If sqlite-vec can't be loaded, we still store content and allow basic retrieval.
        """
        if self._conn is not None:
            return self._conn

        if self._path == ":memory:":
            conn = sqlite3.connect(":memory:", check_same_thread=False)
        else:
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self._path, check_same_thread=False)

        try:
            import sqlite_vec

            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
            self._use_vec = True
        except Exception:
            self._use_vec = False

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id TEXT NOT NULL,
                content TEXT NOT NULL,
                embedding BLOB
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_thread
            ON memories(thread_id)
            """
        )
        conn.commit()

        self._conn = conn
        return conn

    async def store(
        self,
        thread_id: str,
        text: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        _ = metadata
        embedding = await self._llm.embed(text)
        blob = struct.pack(f"{len(embedding)}f", *embedding)
        conn = self._conn_()
        conn.execute(
            "INSERT INTO memories (thread_id, content, embedding) VALUES (?,?,?)",
            (thread_id, text, blob),
        )
        conn.commit()

    async def search(
        self,
        thread_id: str,
        query: str,
        top_k: int = 3,
    ) -> list[str]:
        conn = self._conn_()

        # Fallback: simple recency-based retrieval if vec unavailable.
        if not self._use_vec:
            rows = conn.execute(
                "SELECT content FROM memories WHERE thread_id=? ORDER BY id DESC LIMIT ?",
                (thread_id, top_k),
            ).fetchall()
            return [r[0] for r in rows]

        embedding = await self._llm.embed(query)
        blob = struct.pack(f"{len(embedding)}f", *embedding)
        try:
            rows = conn.execute(
                """
                SELECT content FROM memories
                WHERE thread_id=?
                ORDER BY vec_distance_cosine(embedding, ?) ASC
                LIMIT ?
                """,
                (thread_id, blob, top_k),
            ).fetchall()
            return [r[0] for r in rows]
        except Exception:
            rows = conn.execute(
                "SELECT content FROM memories WHERE thread_id=? ORDER BY id DESC LIMIT ?",
                (thread_id, top_k),
            ).fetchall()
            return [r[0] for r in rows]

    async def format_context(self, results: list[str]) -> str:
        if not results:
            return ""
        joined = "\n- ".join(results)
        return f"Relevant memories:\n- {joined}"
