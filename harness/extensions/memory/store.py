from __future__ import annotations

import asyncio
import datetime as dt
import json
import math
import re
import sqlite3
import struct
from pathlib import Path
from typing import Any

from ...kernel.types import canonical_json, new_id, now_ts
from ...tokenization import count_tokens, truncate_tokens

MEMORY_SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS daily_episodes (
    episode_id          TEXT PRIMARY KEY,
    day                 TEXT NOT NULL,
    conversation_id     TEXT NOT NULL,
    turn_id             TEXT NOT NULL UNIQUE,
    category            TEXT NOT NULL,
    importance          INTEGER NOT NULL,
    confidence          REAL NOT NULL,
    summary             TEXT NOT NULL,
    structured_json     TEXT NOT NULL,
    search_text         TEXT NOT NULL,
    created_at          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_daily_day ON daily_episodes(day DESC);

CREATE TABLE IF NOT EXISTS evergreen_slots (
    slot_id             TEXT PRIMARY KEY,
    slot_key            TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'active',
    supersedes_id       TEXT,
    note                TEXT NOT NULL,
    importance          INTEGER NOT NULL,
    confidence          REAL NOT NULL,
    tags_json           TEXT NOT NULL,
    source_conv_id      TEXT NOT NULL,
    source_turn_id      TEXT NOT NULL,
    valid_from          REAL NOT NULL,
    expired_at          REAL,
    updated_at          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evergreen_active ON evergreen_slots(status, slot_key);

CREATE TABLE IF NOT EXISTS reflections (
    reflection_id       TEXT PRIMARY KEY,
    status              TEXT NOT NULL DEFAULT 'active',
    lesson              TEXT NOT NULL,
    trigger_pattern     TEXT NOT NULL,
    recommendation      TEXT NOT NULL,
    confidence          REAL NOT NULL,
    importance          INTEGER NOT NULL,
    tags_json           TEXT NOT NULL,
    hit_count           INTEGER NOT NULL DEFAULT 0,
    positive_feedback   INTEGER NOT NULL DEFAULT 0,
    negative_feedback   INTEGER NOT NULL DEFAULT 0,
    last_used_at        REAL,
    source_conv_id      TEXT NOT NULL,
    source_turn_id      TEXT NOT NULL,
    created_at          REAL NOT NULL,
    updated_at          REAL NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    item_id UNINDEXED,
    item_kind UNINDEXED,
    content,
    tokenize = 'unicode61'
);

CREATE TABLE IF NOT EXISTS memory_embeddings (
    item_id             TEXT PRIMARY KEY,
    item_kind           TEXT NOT NULL,
    model               TEXT NOT NULL,
    dim                 INTEGER NOT NULL,
    vector_blob         BLOB NOT NULL,
    updated_at          REAL NOT NULL
);
"""


def _pack_vector(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *[float(x) for x in vec])


def _unpack_vector(blob: bytes, dim: int) -> list[float]:
    return list(struct.unpack(f"<{dim}f", blob))


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _fts_query_string(raw_query: str) -> str:
    tokens = re.findall(r"[\w\u4e00-\u9fff]+", raw_query.strip())
    if not tokens:
        return ""
    return " OR ".join(f'"{tok}"' for tok in tokens[:12])


class MemoryStore:
    """Dedicated SQLite WAL + FTS5 + optional local vector store (.falco/memory.sqlite)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path).resolve()
        self._lock = asyncio.Lock()
        self._conn: sqlite3.Connection | None = None

    def _connect_sync(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.executescript(MEMORY_SCHEMA_SQL)
        conn.commit()
        return conn

    async def open(self) -> None:
        async with self._lock:
            if self._conn is None:
                self._conn = await asyncio.to_thread(self._connect_sync)

    async def close(self) -> None:
        async with self._lock:
            if self._conn is not None:
                conn = self._conn
                self._conn = None
                await asyncio.to_thread(conn.close)

    def _require(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("MemoryStore is not open")
        return self._conn

    async def _run_write(self, fn):
        async with self._lock:
            conn = self._require()

            def _wrapped():
                try:
                    res = fn(conn)
                    conn.commit()
                    return res
                except Exception:
                    conn.rollback()
                    raise

            return await asyncio.to_thread(_wrapped)

    async def _run_read(self, fn):
        async with self._lock:
            conn = self._require()
            return await asyncio.to_thread(fn, conn)

    # ------------------------------------------------------------------
    # Daily Episodes (Idempotent on turn_id)
    # ------------------------------------------------------------------

    async def insert_daily_episode(
        self,
        *,
        conversation_id: str,
        turn_id: str,
        category: str,
        importance: int,
        confidence: float,
        summary: str,
        structured: dict[str, Any],
        day: str | None = None,
        created_at: float | None = None,
        embedding: tuple[str, list[float]] | None = None,
    ) -> tuple[str, bool]:
        """Insert daily episode idempotently by turn_id. Returns (episode_id, created)."""
        ts = created_at if created_at is not None else now_ts()
        day_str = day or dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%d")
        ep_id = new_id("ep")
        tags = structured.get("tags") or []
        search_text = f"{summary} {canonical_json(structured)} {' '.join(str(t) for t in tags)}"

        def _op(conn: sqlite3.Connection) -> tuple[str, bool]:
            existing = conn.execute(
                "SELECT episode_id FROM daily_episodes WHERE turn_id = ?", (turn_id,)
            ).fetchone()
            if existing is not None:
                return str(existing["episode_id"]), False

            conn.execute(
                """
                INSERT INTO daily_episodes (
                    episode_id, day, conversation_id, turn_id, category,
                    importance, confidence, summary, structured_json, search_text, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ep_id,
                    day_str,
                    conversation_id,
                    turn_id,
                    category,
                    max(1, min(10, int(importance))),
                    max(0.0, min(1.0, float(confidence))),
                    summary,
                    canonical_json(structured),
                    search_text,
                    ts,
                ),
            )
            conn.execute(
                "INSERT INTO memory_fts (item_id, item_kind, content) VALUES (?, 'daily', ?)",
                (ep_id, search_text),
            )
            if embedding is not None:
                model_name, vec = embedding
                conn.execute(
                    """
                    INSERT OR REPLACE INTO memory_embeddings (item_id, item_kind, model, dim, vector_blob, updated_at)
                    VALUES (?, 'daily', ?, ?, ?, ?)
                    """,
                    (ep_id, model_name, len(vec), _pack_vector(vec), ts),
                )
            return ep_id, True

        return await self._run_write(_op)

    # ------------------------------------------------------------------
    # Evergreen Slots (ADD / UPDATE / SUPERSEDE)
    # ------------------------------------------------------------------

    async def apply_evergreen_op(
        self,
        *,
        action: str,
        slot_key: str,
        note: str,
        importance: int,
        confidence: float,
        tags: list[str],
        source_conv_id: str,
        source_turn_id: str,
        embedding: tuple[str, list[float]] | None = None,
    ) -> dict[str, Any]:
        ts = now_ts()
        act = action.upper()
        norm_key = slot_key.strip().lower() or "general.note"
        new_slot_id = new_id("slot")
        fts_content = f"{norm_key} {note} {' '.join(tags)}"

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            existing_rows = conn.execute(
                "SELECT * FROM evergreen_slots WHERE slot_key = ? AND status = 'active' ORDER BY updated_at DESC",
                (norm_key,),
            ).fetchall()

            superseded_ids: list[str] = []
            if existing_rows and act in ("UPDATE", "SUPERSEDE", "ADD"):
                # Supersede previous active slot(s) for this slot_key to guarantee single active truth per key
                for row in existing_rows:
                    old_id = str(row["slot_id"])
                    superseded_ids.append(old_id)
                    conn.execute(
                        """
                        UPDATE evergreen_slots
                        SET status = 'superseded', expired_at = ?, updated_at = ?
                        WHERE slot_id = ?
                        """,
                        (ts, ts, old_id),
                    )
                    conn.execute("DELETE FROM memory_fts WHERE item_id = ?", (old_id,))

            supersedes_id = superseded_ids[0] if superseded_ids else None
            conn.execute(
                """
                INSERT INTO evergreen_slots (
                    slot_id, slot_key, status, supersedes_id, note,
                    importance, confidence, tags_json, source_conv_id,
                    source_turn_id, valid_from, expired_at, updated_at
                ) VALUES (?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    new_slot_id,
                    norm_key,
                    supersedes_id,
                    note,
                    max(1, min(10, int(importance))),
                    max(0.0, min(1.0, float(confidence))),
                    canonical_json(tags),
                    source_conv_id,
                    source_turn_id,
                    ts,
                    ts,
                ),
            )
            conn.execute(
                "INSERT INTO memory_fts (item_id, item_kind, content) VALUES (?, 'evergreen', ?)",
                (new_slot_id, fts_content),
            )
            if embedding is not None:
                model_name, vec = embedding
                conn.execute(
                    """
                    INSERT OR REPLACE INTO memory_embeddings (item_id, item_kind, model, dim, vector_blob, updated_at)
                    VALUES (?, 'evergreen', ?, ?, ?, ?)
                    """,
                    (new_slot_id, model_name, len(vec), _pack_vector(vec), ts),
                )
            return {
                "slot_id": new_slot_id,
                "slot_key": norm_key,
                "action": "SUPERSEDE" if superseded_ids else act,
                "superseded_ids": superseded_ids,
            }

        return await self._run_write(_op)

    async def list_evergreen_slots(self, *, status: str | None = "active") -> list[dict[str, Any]]:
        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            if status:
                rows = conn.execute(
                    "SELECT * FROM evergreen_slots WHERE status = ? ORDER BY importance DESC, updated_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM evergreen_slots ORDER BY updated_at DESC"
                ).fetchall()
            return [dict(r) for r in rows]

        return await self._run_read(_op)

    # ------------------------------------------------------------------
    # Reflections (Independent Quota & Utility Governance)
    # ------------------------------------------------------------------

    async def add_reflection(
        self,
        *,
        lesson: str,
        trigger_pattern: str,
        recommendation: str,
        confidence: float,
        importance: int,
        tags: list[str],
        source_conv_id: str,
        source_turn_id: str,
        min_confidence: float = 0.65,
        max_active: int = 32,
        embedding: tuple[str, list[float]] | None = None,
    ) -> str | None:
        if confidence < min_confidence:
            return None
        ts = now_ts()
        ref_id = new_id("refl")
        fts_text = f"{lesson} {trigger_pattern} {recommendation} {' '.join(tags)}"

        def _op(conn: sqlite3.Connection) -> str:
            conn.execute(
                """
                INSERT INTO reflections (
                    reflection_id, status, lesson, trigger_pattern, recommendation,
                    confidence, importance, tags_json, hit_count, positive_feedback,
                    negative_feedback, last_used_at, source_conv_id, source_turn_id,
                    created_at, updated_at
                ) VALUES (?, 'active', ?, ?, ?, ?, ?, ?, 0, 0, 0, NULL, ?, ?, ?, ?)
                """,
                (
                    ref_id,
                    lesson,
                    trigger_pattern,
                    recommendation,
                    max(0.0, min(1.0, float(confidence))),
                    max(1, min(10, int(importance))),
                    canonical_json(tags),
                    source_conv_id,
                    source_turn_id,
                    ts,
                    ts,
                ),
            )
            conn.execute(
                "INSERT INTO memory_fts (item_id, item_kind, content) VALUES (?, 'reflection', ?)",
                (ref_id, fts_text),
            )
            if embedding is not None:
                model_name, vec = embedding
                conn.execute(
                    """
                    INSERT OR REPLACE INTO memory_embeddings (item_id, item_kind, model, dim, vector_blob, updated_at)
                    VALUES (?, 'reflection', ?, ?, ?, ?)
                    """,
                    (ref_id, model_name, len(vec), _pack_vector(vec), ts),
                )

            # Enforce independent quota: demote lowest-utility reflections when active > max_active
            active_rows = conn.execute(
                """
                SELECT reflection_id,
                       (importance * 0.5 + confidence * 5.0 + positive_feedback * 2.0 - negative_feedback * 3.0 + hit_count * 0.2) AS utility
                FROM reflections
                WHERE status = 'active'
                ORDER BY utility DESC, updated_at DESC
                """
            ).fetchall()
            if len(active_rows) > max_active:
                for victim in active_rows[max_active:]:
                    vid = str(victim["reflection_id"])
                    conn.execute(
                        "UPDATE reflections SET status = 'disabled', updated_at = ? WHERE reflection_id = ?",
                        (ts, vid),
                    )
                    conn.execute("DELETE FROM memory_fts WHERE item_id = ?", (vid,))
            return ref_id

        return await self._run_write(_op)

    async def record_reflection_feedback(
        self, reflection_id: str, *, positive: bool
    ) -> dict[str, Any] | None:
        ts = now_ts()

        def _op(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(
                "SELECT * FROM reflections WHERE reflection_id = ?", (reflection_id,)
            ).fetchone()
            if row is None:
                return None
            pos = int(row["positive_feedback"]) + (1 if positive else 0)
            neg = int(row["negative_feedback"]) + (0 if positive else 1)
            # Auto-disable reflection if negative feedback clearly outweighs positive
            new_status = "disabled" if (neg >= 2 and neg > pos) else str(row["status"])
            conn.execute(
                """
                UPDATE reflections
                SET positive_feedback = ?, negative_feedback = ?, status = ?, updated_at = ?
                WHERE reflection_id = ?
                """,
                (pos, neg, new_status, ts, reflection_id),
            )
            if new_status == "disabled":
                conn.execute("DELETE FROM memory_fts WHERE item_id = ?", (reflection_id,))
            updated = conn.execute(
                "SELECT * FROM reflections WHERE reflection_id = ?", (reflection_id,)
            ).fetchone()
            return dict(updated)

        return await self._run_write(_op)

    async def list_reflections(self, *, status: str | None = "active") -> list[dict[str, Any]]:
        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            if status:
                rows = conn.execute(
                    "SELECT * FROM reflections WHERE status = ? ORDER BY importance DESC, updated_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM reflections ORDER BY updated_at DESC").fetchall()
            return [dict(r) for r in rows]

        return await self._run_read(_op)

    # ------------------------------------------------------------------
    # Hybrid Search (FTS5 BM25 + Daily 30d Decay + Optional Vector RRF)
    # ------------------------------------------------------------------

    async def search_hybrid(
        self,
        query: str,
        *,
        limit: int = 8,
        daily_half_life_days: float = 30.0,
        daily_lookback_days: int = 180,
        query_vector: list[float] | None = None,
        now_timestamp: float | None = None,
    ) -> list[dict[str, Any]]:
        now_val = now_timestamp if now_timestamp is not None else now_ts()
        cutoff_ts = now_val - (daily_lookback_days * 86400.0)
        fts_q = _fts_query_string(query)
        raw_like = f"%{query.strip()}%"

        def _op(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            # 1. FTS5 BM25 ranking
            fts_ranks: dict[str, tuple[int, str]] = {}
            if fts_q:
                try:
                    rows = conn.execute(
                        """
                        SELECT item_id, item_kind, bm25(memory_fts) AS score
                        FROM memory_fts
                        WHERE memory_fts MATCH ?
                        ORDER BY score ASC
                        LIMIT 40
                        """,
                        (fts_q,),
                    ).fetchall()
                    for rank, r in enumerate(rows, start=1):
                        fts_ranks[str(r["item_id"])] = (rank, str(r["item_kind"]))
                except sqlite3.OperationalError:
                    pass

            # Fallback substring search if FTS5 unicode61 misses CJK substrings
            if not fts_ranks and query.strip():
                like_rows = conn.execute(
                    "SELECT item_id, item_kind FROM memory_fts WHERE content LIKE ? LIMIT 40",
                    (raw_like,),
                ).fetchall()
                for rank, r in enumerate(like_rows, start=1):
                    fts_ranks[str(r["item_id"])] = (rank, str(r["item_kind"]))

            # 2. Optional local vector cosine ranking
            vec_ranks: dict[str, tuple[int, str]] = {}
            if query_vector:
                emb_rows = conn.execute("SELECT item_id, item_kind, dim, vector_blob FROM memory_embeddings").fetchall()
                scored_vecs: list[tuple[float, str, str]] = []
                for er in emb_rows:
                    dim = int(er["dim"])
                    if dim != len(query_vector):
                        continue
                    vec = _unpack_vector(er["vector_blob"], dim)
                    sim = _cosine_similarity(query_vector, vec)
                    if sim > 0:
                        scored_vecs.append((sim, str(er["item_id"]), str(er["item_kind"])))
                scored_vecs.sort(key=lambda x: -x[0])
                for rank, (_, iid, ikind) in enumerate(scored_vecs[:40], start=1):
                    vec_ranks[iid] = (rank, ikind)

            candidate_ids = set(fts_ranks.keys()) | set(vec_ranks.keys())
            if not candidate_ids:
                return []

            results: list[dict[str, Any]] = []
            for iid in candidate_ids:
                ikind = (fts_ranks.get(iid) or vec_ranks.get(iid))[1]  # type: ignore[index]
                # RRF fusion score
                rrf = 0.0
                if iid in fts_ranks:
                    rrf += 1.0 / (60.0 + fts_ranks[iid][0])
                if iid in vec_ranks:
                    rrf += 1.0 / (60.0 + vec_ranks[iid][0])

                if ikind == "daily":
                    row = conn.execute(
                        "SELECT * FROM daily_episodes WHERE episode_id = ?", (iid,)
                    ).fetchone()
                    if row is None or float(row["created_at"]) < cutoff_ts:
                        continue
                    age_days = max(0.0, (now_val - float(row["created_at"])) / 86400.0)
                    decay = 0.5 ** (age_days / max(1.0, daily_half_life_days))
                    final_score = rrf * decay * (0.7 + 0.05 * int(row["importance"]))
                    results.append(
                        {
                            "item_id": iid,
                            "kind": "daily",
                            "day": row["day"],
                            "category": row["category"],
                            "importance": int(row["importance"]),
                            "summary": row["summary"],
                            "score": round(final_score, 6),
                            "decay_factor": round(decay, 4),
                        }
                    )
                elif ikind == "evergreen":
                    row = conn.execute(
                        "SELECT * FROM evergreen_slots WHERE slot_id = ? AND status = 'active'",
                        (iid,),
                    ).fetchone()
                    if row is None:
                        continue
                    final_score = rrf * (1.0 + 0.06 * int(row["importance"]))
                    results.append(
                        {
                            "item_id": iid,
                            "kind": "evergreen",
                            "slot_key": row["slot_key"],
                            "importance": int(row["importance"]),
                            "summary": f"[{row['slot_key']}] {row['note']}",
                            "score": round(final_score, 6),
                        }
                    )
                elif ikind == "reflection":
                    row = conn.execute(
                        "SELECT * FROM reflections WHERE reflection_id = ? AND status = 'active'",
                        (iid,),
                    ).fetchone()
                    if row is None:
                        continue
                    # Utility modifier from positive/negative feedback
                    utility_mult = max(
                        0.2,
                        1.0 + 0.15 * int(row["positive_feedback"]) - 0.3 * int(row["negative_feedback"]),
                    )
                    final_score = rrf * utility_mult * (0.9 + 0.05 * int(row["importance"]))
                    results.append(
                        {
                            "item_id": iid,
                            "kind": "reflection",
                            "importance": int(row["importance"]),
                            "summary": f"Lesson: {row['lesson']} -> {row['recommendation']}",
                            "score": round(final_score, 6),
                        }
                    )

            results.sort(key=lambda item: -item["score"])
            top = results[: max(1, limit)]

            # Increment hit_count on returned reflections
            for item in top:
                if item["kind"] == "reflection":
                    conn.execute(
                        "UPDATE reflections SET hit_count = hit_count + 1, last_used_at = ? WHERE reflection_id = ?",
                        (now_val, item["item_id"]),
                    )
            return top

        return await self._run_write(_op)

    async def build_volatile_profile(self, *, max_tokens: int = 300) -> str:
        slots = await self.list_evergreen_slots(status="active")
        if not slots:
            return ""
        lines: list[str] = []
        used = 0
        for s in slots:
            line = f"- {s['slot_key']}: {s['note']}"
            toks = count_tokens(line)
            if used + toks > max_tokens:
                if not lines:
                    lines.append(truncate_tokens(line, max_tokens))
                break
            lines.append(line)
            used += toks
        return "\n".join(lines)
