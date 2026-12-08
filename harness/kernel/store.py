from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from .types import (
    ConversationRecord,
    Entry,
    EntryKind,
    ExternalOperationRecord,
    RuntimeEvent,
    SubmissionRecord,
    WaitRecord,
    canonical_json,
    new_id,
    now_ts,
    sha256_json,
    uuid7_str,
)

RUNTIME_SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS conversations (
    conversation_id     TEXT PRIMARY KEY,
    parent_id           TEXT,
    owner_task_id       TEXT,
    title               TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'idle',
    generation          INTEGER NOT NULL DEFAULT 1,
    provider_session_id TEXT NOT NULL,
    created_at          REAL NOT NULL,
    updated_at          REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS entries (
    seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id            TEXT NOT NULL UNIQUE,
    conversation_id     TEXT NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
    turn_id             TEXT,
    parent_entry_id     TEXT,
    parent_tool_call_id TEXT,
    kind                TEXT NOT NULL,
    payload_json        TEXT NOT NULL,
    meta_json           TEXT NOT NULL DEFAULT '{}',
    model_visible       INTEGER NOT NULL DEFAULT 1,
    created_at          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_entries_conv_seq ON entries(conversation_id, seq);
CREATE INDEX IF NOT EXISTS idx_entries_conv_kind ON entries(conversation_id, kind, seq);
CREATE INDEX IF NOT EXISTS idx_entries_conv_turn ON entries(conversation_id, turn_id, seq);

CREATE TABLE IF NOT EXISTS documents (
    conversation_id     TEXT NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
    kind                TEXT NOT NULL,
    version             INTEGER NOT NULL DEFAULT 1,
    data_json           TEXT NOT NULL,
    updated_at          REAL NOT NULL,
    PRIMARY KEY (conversation_id, kind)
);

CREATE TABLE IF NOT EXISTS submissions (
    submission_id       TEXT PRIMARY KEY,
    conversation_id     TEXT NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
    request_id          TEXT NOT NULL,
    request_hash        TEXT NOT NULL,
    mode                TEXT NOT NULL,
    status              TEXT NOT NULL,
    result_entry_id     TEXT,
    error_message       TEXT,
    created_at          REAL NOT NULL,
    updated_at          REAL NOT NULL,
    UNIQUE (conversation_id, request_id)
);

CREATE TABLE IF NOT EXISTS waits (
    wait_id             TEXT PRIMARY KEY,
    conversation_id     TEXT NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
    turn_id             TEXT NOT NULL,
    tool_call_id        TEXT,
    kind                TEXT NOT NULL,
    status              TEXT NOT NULL,
    payload_json        TEXT NOT NULL,
    resolution_json     TEXT,
    created_at          REAL NOT NULL,
    resolved_at         REAL
);
CREATE INDEX IF NOT EXISTS idx_waits_conv_status ON waits(conversation_id, status);

CREATE TABLE IF NOT EXISTS external_operations (
    operation_id        TEXT PRIMARY KEY,
    conversation_id     TEXT NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
    turn_id             TEXT NOT NULL,
    tool_call_id        TEXT NOT NULL,
    tool_name           TEXT NOT NULL,
    request_hash        TEXT NOT NULL,
    wait_id             TEXT,
    status              TEXT NOT NULL,
    receipt_json        TEXT,
    created_at          REAL NOT NULL,
    updated_at          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_extops_conv_status ON external_operations(conversation_id, status);
"""


class EventBus:
    """In-process pub/sub event bus with bounded subscriber queues and overflow signaling."""

    def __init__(self, max_queue_size: int = 128) -> None:
        self._max_queue_size = max_queue_size
        self._subscribers: dict[str, set[asyncio.Queue[RuntimeEvent | None]]] = {}
        self._global_listeners: list[Callable[[RuntimeEvent], Any]] = []

    def add_listener(self, listener: Callable[[RuntimeEvent], Any]) -> Callable[[], None]:
        self._global_listeners.append(listener)

        def _unsubscribe() -> None:
            try:
                self._global_listeners.remove(listener)
            except ValueError:
                pass

        return _unsubscribe

    def listener_count(self) -> int:
        return len(self._global_listeners)

    def publish(self, event: RuntimeEvent) -> None:
        for listener in list(self._global_listeners):
            try:
                res = listener(event)
                if asyncio.iscoroutine(res):
                    asyncio.create_task(res)
            except Exception:
                # Telemetry/observer errors must never disrupt the kernel.
                pass

        targets = list(self._subscribers.get(event.conversation_id, set())) + list(
            self._subscribers.get("*", set())
        )
        for queue in targets:
            if queue.full():
                # Signal lag/overflow with a synthetic refresh event after clearing oldest items.
                try:
                    while not queue.empty():
                        queue.get_nowait()
                    queue.put_nowait(
                        RuntimeEvent(
                            event_type="snapshot_required",
                            conversation_id=event.conversation_id,
                            payload={"reason": "subscriber_lag"},
                        )
                    )
                except asyncio.QueueFull:
                    pass
                continue
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

    async def subscribe(self, conversation_id: str) -> AsyncIterator[RuntimeEvent]:
        queue: asyncio.Queue[RuntimeEvent | None] = asyncio.Queue(maxsize=self._max_queue_size)
        bucket = self._subscribers.setdefault(conversation_id, set())
        bucket.add(queue)
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            bucket.discard(queue)
            if not bucket:
                self._subscribers.pop(conversation_id, None)

    def close(self) -> None:
        for bucket in list(self._subscribers.values()):
            for queue in list(bucket):
                try:
                    queue.put_nowait(None)
                except asyncio.QueueFull:
                    pass
        self._subscribers.clear()


class RuntimeStore:
    """Durable SQLite WAL store with single-writer asyncio lock and off-loop execution."""

    def __init__(self, db_path: Path, *, event_bus: EventBus | None = None) -> None:
        self.db_path = Path(db_path).resolve()
        self.event_bus = event_bus or EventBus()
        self._write_lock = asyncio.Lock()
        self._conn: sqlite3.Connection | None = None

    def _connect_sync(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.executescript(RUNTIME_SCHEMA_SQL)
        conn.commit()
        return conn

    async def open(self) -> None:
        async with self._write_lock:
            if self._conn is None:
                self._conn = await asyncio.to_thread(self._connect_sync)

    async def close(self) -> None:
        async with self._write_lock:
            if self._conn is not None:
                conn = self._conn
                self._conn = None
                await asyncio.to_thread(conn.close)

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("RuntimeStore is not open")
        return self._conn

    async def _run_write(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        async with self._write_lock:
            conn = self._require_conn()

            def _wrapped() -> Any:
                try:
                    result = fn(conn)
                    conn.commit()
                    return result
                except Exception:
                    conn.rollback()
                    raise

            return await asyncio.to_thread(_wrapped)

    async def _run_read(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        # Serialize on the single sqlite3 connection to stay strictly thread-safe.
        async with self._write_lock:
            conn = self._require_conn()
            return await asyncio.to_thread(fn, conn)

    # ------------------------------------------------------------------
    # Conversations
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_conv(row: sqlite3.Row) -> ConversationRecord:
        return ConversationRecord(
            conversation_id=row["conversation_id"],
            parent_id=row["parent_id"],
            owner_task_id=row["owner_task_id"],
            title=row["title"],
            status=row["status"],
            generation=int(row["generation"]),
            provider_session_id=row["provider_session_id"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    async def create_conversation(
        self,
        *,
        conversation_id: str | None = None,
        title: str = "",
        parent_id: str | None = None,
        owner_task_id: str | None = None,
        initial_docs: dict[str, dict[str, Any]] | None = None,
    ) -> ConversationRecord:
        conv_id = conversation_id or new_id("conv")
        provider_session_id = uuid7_str()
        ts = now_ts()

        def _op(conn: sqlite3.Connection) -> ConversationRecord:
            conn.execute(
                """
                INSERT INTO conversations (
                    conversation_id, parent_id, owner_task_id, title,
                    status, generation, provider_session_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'idle', 1, ?, ?, ?)
                """,
                (conv_id, parent_id, owner_task_id, title, provider_session_id, ts, ts),
            )
            if initial_docs:
                for doc_kind, data in initial_docs.items():
                    conn.execute(
                        """
                        INSERT INTO documents (conversation_id, kind, version, data_json, updated_at)
                        VALUES (?, ?, 1, ?, ?)
                        """,
                        (conv_id, doc_kind, canonical_json(data), ts),
                    )
            row = conn.execute(
                "SELECT * FROM conversations WHERE conversation_id = ?", (conv_id,)
            ).fetchone()
            return self._row_to_conv(row)

        return await self._run_write(_op)

    async def get_conversation(self, conversation_id: str) -> ConversationRecord | None:
        def _op(conn: sqlite3.Connection) -> ConversationRecord | None:
            row = conn.execute(
                "SELECT * FROM conversations WHERE conversation_id = ?", (conversation_id,)
            ).fetchone()
            return self._row_to_conv(row) if row else None

        return await self._run_read(_op)

    async def list_conversations(
        self, *, include_children: bool = False, limit: int = 100
    ) -> list[ConversationRecord]:
        def _op(conn: sqlite3.Connection) -> list[ConversationRecord]:
            if include_children:
                rows = conn.execute(
                    "SELECT * FROM conversations ORDER BY updated_at DESC LIMIT ?", (limit,)
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM conversations
                    WHERE parent_id IS NULL
                    ORDER BY updated_at DESC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [self._row_to_conv(r) for r in rows]

        return await self._run_read(_op)

    async def list_descendant_ids(self, conversation_id: str) -> list[str]:
        """Return all descendant child conversation IDs (excluding root) via recursive CTE."""
        def _op(conn: sqlite3.Connection) -> list[str]:
            rows = conn.execute(
                """
                WITH RECURSIVE descendants(id) AS (
                    SELECT conversation_id FROM conversations WHERE parent_id = ?
                    UNION ALL
                    SELECT c.conversation_id FROM conversations c
                    JOIN descendants d ON c.parent_id = d.id
                )
                SELECT id FROM descendants
                """,
                (conversation_id,),
            ).fetchall()
            return [str(r[0]) for r in rows]

        return await self._run_read(_op)

    async def delete_conversation_tree(self, conversation_id: str) -> list[str]:
        """Atomically delete a conversation and all of its descendant subagent conversations."""
        def _op(conn: sqlite3.Connection) -> list[str]:
            rows = conn.execute(
                """
                WITH RECURSIVE descendants(id) AS (
                    SELECT conversation_id FROM conversations WHERE conversation_id = ?
                    UNION ALL
                    SELECT c.conversation_id FROM conversations c
                    JOIN descendants d ON c.parent_id = d.id
                )
                SELECT id FROM descendants
                """,
                (conversation_id,),
            ).fetchall()
            ids = [str(r[0]) for r in rows]
            if not ids:
                return []
            placeholders = ",".join("?" for _ in ids)
            conn.execute(
                f"DELETE FROM conversations WHERE conversation_id IN ({placeholders})",
                tuple(ids),
            )
            return ids

        return await self._run_write(_op)

    async def delete_conversation(self, conversation_id: str) -> bool:
        deleted = await self.delete_conversation_tree(conversation_id)
        return bool(deleted)

    async def update_conversation_status(
        self,
        conversation_id: str,
        *,
        status: str | None = None,
        title: str | None = None,
        bump_generation: bool = False,
    ) -> ConversationRecord:
        ts = now_ts()

        def _op(conn: sqlite3.Connection) -> ConversationRecord:
            parts: list[str] = ["updated_at = ?"]
            params: list[Any] = [ts]
            if status is not None:
                parts.append("status = ?")
                params.append(status)
            if title is not None:
                parts.append("title = ?")
                params.append(title)
            if bump_generation:
                parts.append("generation = generation + 1")
            params.append(conversation_id)
            conn.execute(
                f"UPDATE conversations SET {', '.join(parts)} WHERE conversation_id = ?",
                tuple(params),
            )
            row = conn.execute(
                "SELECT * FROM conversations WHERE conversation_id = ?", (conversation_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Conversation not found: {conversation_id}")
            return self._row_to_conv(row)

        return await self._run_write(_op)

    async def health_check(self) -> bool:
        def _op(conn: sqlite3.Connection) -> bool:
            row = conn.execute("SELECT 1").fetchone()
            return row is not None and row[0] == 1

        return await self._run_read(_op)

    # ------------------------------------------------------------------
    # Entries (Transcript + System Behavior Nodes)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_entry(row: sqlite3.Row) -> Entry:
        return Entry(
            seq=int(row["seq"]),
            entry_id=row["entry_id"],
            conversation_id=row["conversation_id"],
            turn_id=row["turn_id"],
            parent_entry_id=row["parent_entry_id"],
            parent_tool_call_id=row["parent_tool_call_id"],
            kind=row["kind"],
            payload=json.loads(row["payload_json"]),
            meta=json.loads(row["meta_json"] or "{}"),
            model_visible=bool(row["model_visible"]),
            created_at=float(row["created_at"]),
        )

    async def append_entry(
        self,
        conversation_id: str,
        *,
        kind: EntryKind,
        payload: dict[str, Any],
        turn_id: str | None = None,
        parent_entry_id: str | None = None,
        parent_tool_call_id: str | None = None,
        meta: dict[str, Any] | None = None,
        model_visible: bool = True,
        entry_id: str | None = None,
        publish_event_type: str | None = None,
    ) -> Entry:
        eid = entry_id or new_id("ent")
        ts = now_ts()
        meta_obj = meta or {}

        def _op(conn: sqlite3.Connection) -> Entry:
            conn.execute(
                """
                INSERT INTO entries (
                    entry_id, conversation_id, turn_id, parent_entry_id,
                    parent_tool_call_id, kind, payload_json, meta_json,
                    model_visible, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eid,
                    conversation_id,
                    turn_id,
                    parent_entry_id,
                    parent_tool_call_id,
                    kind,
                    canonical_json(payload),
                    canonical_json(meta_obj),
                    1 if model_visible else 0,
                    ts,
                ),
            )
            conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE conversation_id = ?",
                (ts, conversation_id),
            )
            row = conn.execute("SELECT * FROM entries WHERE entry_id = ?", (eid,)).fetchone()
            return self._row_to_entry(row)

        entry = await self._run_write(_op)
        if publish_event_type:
            self.event_bus.publish(
                RuntimeEvent(
                    event_type=publish_event_type,
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    seq=entry.seq,
                    payload=entry.to_dict(),
                )
            )
        return entry

    async def list_entries(
        self,
        conversation_id: str,
        *,
        after_seq: int = 0,
        model_visible_only: bool = False,
        kinds: tuple[str, ...] | None = None,
        limit: int | None = None,
    ) -> list[Entry]:
        def _op(conn: sqlite3.Connection) -> list[Entry]:
            clauses = ["conversation_id = ?", "seq > ?"]
            params: list[Any] = [conversation_id, after_seq]
            if model_visible_only:
                clauses.append("model_visible = 1")
            if kinds:
                placeholders = ",".join("?" for _ in kinds)
                clauses.append(f"kind IN ({placeholders})")
                params.extend(kinds)
            sql = f"SELECT * FROM entries WHERE {' AND '.join(clauses)} ORDER BY seq ASC"
            if limit is not None:
                sql += " LIMIT ?"
                params.append(limit)
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [self._row_to_entry(r) for r in rows]

        return await self._run_read(_op)

    async def get_latest_entry(
        self, conversation_id: str, *, kinds: tuple[str, ...] | None = None
    ) -> Entry | None:
        def _op(conn: sqlite3.Connection) -> Entry | None:
            clauses = ["conversation_id = ?"]
            params: list[Any] = [conversation_id]
            if kinds:
                placeholders = ",".join("?" for _ in kinds)
                clauses.append(f"kind IN ({placeholders})")
                params.extend(kinds)
            sql = f"SELECT * FROM entries WHERE {' AND '.join(clauses)} ORDER BY seq DESC LIMIT 1"
            row = conn.execute(sql, tuple(params)).fetchone()
            return self._row_to_entry(row) if row else None

        return await self._run_read(_op)

    async def get_trajectory(
        self,
        conversation_id: str,
        *,
        before_seq: int | None = None,
        limit: int = 50,
        include_system: bool = True,
    ) -> dict[str, Any]:
        safe_limit = max(1, min(limit, 500))

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            clauses = ["conversation_id = ?"]
            params: list[Any] = [conversation_id]
            if before_seq is not None:
                clauses.append("seq < ?")
                params.append(before_seq)
            if not include_system:
                clauses.append("model_visible = 1")

            sql = (
                f"SELECT * FROM entries WHERE {' AND '.join(clauses)} "
                "ORDER BY seq DESC LIMIT ?"
            )
            params.append(safe_limit + 1)
            rows = conn.execute(sql, tuple(params)).fetchall()
            has_more = len(rows) > safe_limit
            page_rows = rows[:safe_limit]
            # Return chronological order for UI rendering.
            entries = [self._row_to_entry(r) for r in reversed(page_rows)]
            next_before_seq = entries[0].seq if (has_more and entries) else None
            return {
                "conversation_id": conversation_id,
                "entries": [e.to_dict() for e in entries],
                "has_more": has_more,
                "next_before_seq": next_before_seq,
            }

        return await self._run_read(_op)

    # ------------------------------------------------------------------
    # Documents (Per-conversation typed state JSON)
    # ------------------------------------------------------------------

    async def get_document(
        self, conversation_id: str, kind: str, *, default: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            row = conn.execute(
                "SELECT data_json FROM documents WHERE conversation_id = ? AND kind = ?",
                (conversation_id, kind),
            ).fetchone()
            if row is None:
                return dict(default) if default is not None else {}
            return json.loads(row["data_json"])

        return await self._run_read(_op)

    async def put_document(
        self, conversation_id: str, kind: str, data: dict[str, Any]
    ) -> int:
        ts = now_ts()

        def _op(conn: sqlite3.Connection) -> int:
            row = conn.execute(
                "SELECT version FROM documents WHERE conversation_id = ? AND kind = ?",
                (conversation_id, kind),
            ).fetchone()
            new_version = (int(row["version"]) + 1) if row else 1
            conn.execute(
                """
                INSERT INTO documents (conversation_id, kind, version, data_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id, kind) DO UPDATE SET
                    version = excluded.version,
                    data_json = excluded.data_json,
                    updated_at = excluded.updated_at
                """,
                (conversation_id, kind, new_version, canonical_json(data), ts),
            )
            return new_version

        return await self._run_write(_op)

    async def update_document(
        self,
        conversation_id: str,
        kind: str,
        mutator: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        default: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ts = now_ts()

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            row = conn.execute(
                "SELECT version, data_json FROM documents WHERE conversation_id = ? AND kind = ?",
                (conversation_id, kind),
            ).fetchone()
            current = (
                json.loads(row["data_json"])
                if row is not None
                else (dict(default) if default is not None else {})
            )
            updated = mutator(current)
            new_version = (int(row["version"]) + 1) if row else 1
            conn.execute(
                """
                INSERT INTO documents (conversation_id, kind, version, data_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id, kind) DO UPDATE SET
                    version = excluded.version,
                    data_json = excluded.data_json,
                    updated_at = excluded.updated_at
                """,
                (conversation_id, kind, new_version, canonical_json(updated), ts),
            )
            return updated

        return await self._run_write(_op)

    # ------------------------------------------------------------------
    # Submissions (Idempotent request_id)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_submission(row: sqlite3.Row) -> SubmissionRecord:
        return SubmissionRecord(
            submission_id=row["submission_id"],
            conversation_id=row["conversation_id"],
            request_id=row["request_id"],
            request_hash=row["request_hash"],
            mode=row["mode"],
            status=row["status"],
            result_entry_id=row["result_entry_id"],
            error_message=row["error_message"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    async def create_or_get_submission(
        self,
        conversation_id: str,
        *,
        request_id: str,
        request_payload: dict[str, Any],
        mode: str,
    ) -> tuple[SubmissionRecord, bool]:
        """Return (submission, created). Raises ValueError on request_id payload conflict."""
        req_hash = sha256_json(request_payload)
        sub_id = new_id("sub")
        ts = now_ts()

        def _op(conn: sqlite3.Connection) -> tuple[SubmissionRecord, bool]:
            existing = conn.execute(
                "SELECT * FROM submissions WHERE conversation_id = ? AND request_id = ?",
                (conversation_id, request_id),
            ).fetchone()
            if existing is not None:
                if existing["request_hash"] != req_hash:
                    raise ValueError(
                        f"Idempotency conflict: request_id '{request_id}' reused with different payload"
                    )
                return self._row_to_submission(existing), False

            conn.execute(
                """
                INSERT INTO submissions (
                    submission_id, conversation_id, request_id, request_hash,
                    mode, status, result_entry_id, error_message, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'queued', NULL, NULL, ?, ?)
                """,
                (sub_id, conversation_id, request_id, req_hash, mode, ts, ts),
            )
            row = conn.execute(
                "SELECT * FROM submissions WHERE submission_id = ?", (sub_id,)
            ).fetchone()
            return self._row_to_submission(row), True

        return await self._run_write(_op)

    async def update_submission(
        self,
        submission_id: str,
        *,
        status: str,
        result_entry_id: str | None = None,
        error_message: str | None = None,
    ) -> SubmissionRecord:
        ts = now_ts()

        def _op(conn: sqlite3.Connection) -> SubmissionRecord:
            conn.execute(
                """
                UPDATE submissions
                SET status = ?, result_entry_id = COALESCE(?, result_entry_id),
                    error_message = ?, updated_at = ?
                WHERE submission_id = ?
                """,
                (status, result_entry_id, error_message, ts, submission_id),
            )
            row = conn.execute(
                "SELECT * FROM submissions WHERE submission_id = ?", (submission_id,)
            ).fetchone()
            return self._row_to_submission(row)

        return await self._run_write(_op)

    async def get_submission(self, submission_id: str) -> SubmissionRecord | None:
        def _op(conn: sqlite3.Connection) -> SubmissionRecord | None:
            row = conn.execute(
                "SELECT * FROM submissions WHERE submission_id = ?", (submission_id,)
            ).fetchone()
            return self._row_to_submission(row) if row else None

        return await self._run_read(_op)

    # ------------------------------------------------------------------
    # Durable Waits (HITL approval / clarification / external reconcile)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_wait(row: sqlite3.Row) -> WaitRecord:
        return WaitRecord(
            wait_id=row["wait_id"],
            conversation_id=row["conversation_id"],
            turn_id=row["turn_id"],
            tool_call_id=row["tool_call_id"],
            kind=row["kind"],
            status=row["status"],
            payload=json.loads(row["payload_json"]),
            resolution=json.loads(row["resolution_json"]) if row["resolution_json"] else None,
            created_at=float(row["created_at"]),
            resolved_at=float(row["resolved_at"]) if row["resolved_at"] is not None else None,
        )

    async def create_wait(
        self,
        conversation_id: str,
        *,
        turn_id: str,
        tool_call_id: str | None,
        kind: str,
        payload: dict[str, Any],
    ) -> WaitRecord:
        wait_id = new_id("wait")
        ts = now_ts()

        def _op(conn: sqlite3.Connection) -> WaitRecord:
            conn.execute(
                """
                INSERT INTO waits (
                    wait_id, conversation_id, turn_id, tool_call_id,
                    kind, status, payload_json, resolution_json, created_at, resolved_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?, NULL, ?, NULL)
                """,
                (wait_id, conversation_id, turn_id, tool_call_id, kind, canonical_json(payload), ts),
            )
            conn.execute(
                "UPDATE conversations SET status = 'waiting', updated_at = ? WHERE conversation_id = ?",
                (ts, conversation_id),
            )
            row = conn.execute("SELECT * FROM waits WHERE wait_id = ?", (wait_id,)).fetchone()
            return self._row_to_wait(row)

        wait = await self._run_write(_op)
        await self.append_entry(
            conversation_id,
            kind="wait",
            turn_id=turn_id,
            parent_tool_call_id=tool_call_id,
            payload={"wait_id": wait.wait_id, "kind": kind, **payload},
            model_visible=False,
            publish_event_type="wait_created",
        )
        return wait

    async def get_wait(self, wait_id: str) -> WaitRecord | None:
        def _op(conn: sqlite3.Connection) -> WaitRecord | None:
            row = conn.execute("SELECT * FROM waits WHERE wait_id = ?", (wait_id,)).fetchone()
            return self._row_to_wait(row) if row else None

        return await self._run_read(_op)

    async def list_pending_waits(self, conversation_id: str) -> list[WaitRecord]:
        def _op(conn: sqlite3.Connection) -> list[WaitRecord]:
            rows = conn.execute(
                """
                SELECT * FROM waits
                WHERE conversation_id = ? AND status = 'pending'
                ORDER BY created_at ASC
                """,
                (conversation_id,),
            ).fetchall()
            return [self._row_to_wait(r) for r in rows]

        return await self._run_read(_op)

    async def resolve_wait_record(
        self,
        wait_id: str,
        *,
        status: str,
        resolution: dict[str, Any],
    ) -> WaitRecord:
        ts = now_ts()

        def _op(conn: sqlite3.Connection) -> WaitRecord:
            row = conn.execute("SELECT * FROM waits WHERE wait_id = ?", (wait_id,)).fetchone()
            if row is None:
                raise KeyError(f"Wait not found: {wait_id}")
            if row["status"] != "pending":
                raise ValueError(f"Wait '{wait_id}' already resolved with status={row['status']}")
            conn.execute(
                """
                UPDATE waits
                SET status = ?, resolution_json = ?, resolved_at = ?
                WHERE wait_id = ?
                """,
                (status, canonical_json(resolution), ts, wait_id),
            )
            updated = conn.execute("SELECT * FROM waits WHERE wait_id = ?", (wait_id,)).fetchone()
            return self._row_to_wait(updated)

        wait = await self._run_write(_op)
        await self.append_entry(
            wait.conversation_id,
            kind="wait_resolution",
            turn_id=wait.turn_id,
            parent_tool_call_id=wait.tool_call_id,
            payload={"wait_id": wait.wait_id, "status": status, "resolution": resolution},
            model_visible=False,
            publish_event_type="wait_resolved",
        )
        return wait

    # ------------------------------------------------------------------
    # External Operations Ledger (Idempotency & Outcome Reconciliation)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_extop(row: sqlite3.Row) -> ExternalOperationRecord:
        return ExternalOperationRecord(
            operation_id=row["operation_id"],
            conversation_id=row["conversation_id"],
            turn_id=row["turn_id"],
            tool_call_id=row["tool_call_id"],
            tool_name=row["tool_name"],
            request_hash=row["request_hash"],
            wait_id=row["wait_id"],
            status=row["status"],
            receipt=json.loads(row["receipt_json"]) if row["receipt_json"] else None,
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    async def create_external_operation(
        self,
        conversation_id: str,
        *,
        turn_id: str,
        tool_call_id: str,
        tool_name: str,
        request_hash: str,
        wait_id: str | None = None,
        status: str = "executing",
    ) -> ExternalOperationRecord:
        op_id = new_id("extop")
        ts = now_ts()

        def _op(conn: sqlite3.Connection) -> ExternalOperationRecord:
            conn.execute(
                """
                INSERT INTO external_operations (
                    operation_id, conversation_id, turn_id, tool_call_id,
                    tool_name, request_hash, wait_id, status, receipt_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    op_id,
                    conversation_id,
                    turn_id,
                    tool_call_id,
                    tool_name,
                    request_hash,
                    wait_id,
                    status,
                    ts,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM external_operations WHERE operation_id = ?", (op_id,)
            ).fetchone()
            return self._row_to_extop(row)

        return await self._run_write(_op)

    async def update_external_operation(
        self,
        operation_id: str,
        *,
        status: str,
        receipt: dict[str, Any] | None = None,
    ) -> ExternalOperationRecord:
        ts = now_ts()

        def _op(conn: sqlite3.Connection) -> ExternalOperationRecord:
            conn.execute(
                """
                UPDATE external_operations
                SET status = ?, receipt_json = ?, updated_at = ?
                WHERE operation_id = ?
                """,
                (status, canonical_json(receipt) if receipt is not None else None, ts, operation_id),
            )
            row = conn.execute(
                "SELECT * FROM external_operations WHERE operation_id = ?", (operation_id,)
            ).fetchone()
            return self._row_to_extop(row)

        return await self._run_write(_op)

    async def find_external_operation(
        self,
        conversation_id: str,
        *,
        tool_name: str,
        request_hash: str,
        statuses: tuple[str, ...] | None = None,
    ) -> ExternalOperationRecord | None:
        def _op(conn: sqlite3.Connection) -> ExternalOperationRecord | None:
            clauses = ["conversation_id = ?", "tool_name = ?", "request_hash = ?"]
            params: list[Any] = [conversation_id, tool_name, request_hash]
            if statuses:
                placeholders = ",".join("?" for _ in statuses)
                clauses.append(f"status IN ({placeholders})")
                params.extend(statuses)
            sql = (
                f"SELECT * FROM external_operations WHERE {' AND '.join(clauses)} "
                "ORDER BY updated_at DESC LIMIT 1"
            )
            row = conn.execute(sql, tuple(params)).fetchone()
            return self._row_to_extop(row) if row else None

        return await self._run_read(_op)

    async def list_external_operations(
        self, conversation_id: str, *, status: str | None = None
    ) -> list[ExternalOperationRecord]:
        def _op(conn: sqlite3.Connection) -> list[ExternalOperationRecord]:
            if status:
                rows = conn.execute(
                    """
                    SELECT * FROM external_operations
                    WHERE conversation_id = ? AND status = ?
                    ORDER BY created_at DESC
                    """,
                    (conversation_id, status),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM external_operations
                    WHERE conversation_id = ?
                    ORDER BY created_at DESC
                    """,
                    (conversation_id,),
                ).fetchall()
            return [self._row_to_extop(r) for r in rows]

        return await self._run_read(_op)

    # ------------------------------------------------------------------
    # Crash-Tail Reconciliation on Startup
    # ------------------------------------------------------------------

    async def reconcile_crash_tail(self) -> dict[str, int]:
        """Recover orphaned 'running' conversations and 'executing' external ops after crash."""
        ts = now_ts()

        def _op(conn: sqlite3.Connection) -> dict[str, int]:
            running_convs = conn.execute(
                "SELECT conversation_id, generation FROM conversations WHERE status = 'running'"
            ).fetchall()
            for row in running_convs:
                cid = row["conversation_id"]
                conn.execute(
                    """
                    UPDATE conversations
                    SET status = 'interrupted', generation = generation + 1, updated_at = ?
                    WHERE conversation_id = ?
                    """,
                    (ts, cid),
                )
                conn.execute(
                    """
                    INSERT INTO entries (
                        entry_id, conversation_id, turn_id, parent_entry_id,
                        parent_tool_call_id, kind, payload_json, meta_json,
                        model_visible, created_at
                    ) VALUES (?, ?, NULL, NULL, NULL, 'watchdog', ?, ?, 0, ?)
                    """,
                    (
                        new_id("ent"),
                        cid,
                        canonical_json(
                            {
                                "event": "crash_tail_reconciled",
                                "previous_status": "running",
                                "new_status": "interrupted",
                            }
                        ),
                        canonical_json({"source": "reconcile_crash_tail"}),
                        ts,
                    ),
                )

            cur_sub = conn.execute(
                """
                UPDATE submissions
                SET status = 'cancelled', error_message = 'interrupted_by_process_restart', updated_at = ?
                WHERE status = 'running'
                """,
                (ts,),
            )

            executing_ops = conn.execute(
                "SELECT * FROM external_operations WHERE status = 'executing'"
            ).fetchall()
            for row in executing_ops:
                conn.execute(
                    """
                    UPDATE external_operations
                    SET status = 'outcome_unknown', updated_at = ?
                    WHERE operation_id = ?
                    """,
                    (ts, row["operation_id"]),
                )
                conn.execute(
                    """
                    INSERT INTO entries (
                        entry_id, conversation_id, turn_id, parent_entry_id,
                        parent_tool_call_id, kind, payload_json, meta_json,
                        model_visible, created_at
                    ) VALUES (?, ?, ?, NULL, ?, 'policy_decision', ?, ?, 0, ?)
                    """,
                    (
                        new_id("ent"),
                        row["conversation_id"],
                        row["turn_id"],
                        row["tool_call_id"],
                        canonical_json(
                            {
                                "event": "external_operation_outcome_unknown",
                                "operation_id": row["operation_id"],
                                "tool_name": row["tool_name"],
                                "request_hash": row["request_hash"],
                            }
                        ),
                        canonical_json({"source": "reconcile_crash_tail"}),
                        ts,
                    ),
                )

            return {
                "reconciled_conversations": len(running_convs),
                "reconciled_submissions": cur_sub.rowcount,
                "reconciled_external_operations": len(executing_ops),
            }

        return await self._run_write(_op)
