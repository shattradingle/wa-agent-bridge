from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_DB = Path(os.environ.get("WA_BRIDGE_DATA_DIR", "./data")) / "chat.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    text TEXT NOT NULL,
    wa_id TEXT
);
CREATE INDEX IF NOT EXISTS messages_ts ON messages (ts);

CREATE TABLE IF NOT EXISTS pending_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    summary TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt REAL
);
CREATE INDEX IF NOT EXISTS pending_status ON pending_items (status, updated);

CREATE TABLE IF NOT EXISTS suppressed_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    summary TEXT NOT NULL,
    reason TEXT NOT NULL,
    ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tool_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_msg TEXT NOT NULL,
    raw_output TEXT NOT NULL,
    final_reply TEXT NOT NULL,
    exit_code INTEGER NOT NULL,
    duration_s REAL NOT NULL,
    status TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tool_runs_created ON tool_runs (created_at DESC);
"""


@dataclass(frozen=True)
class Message:
    id: int
    role: str
    text: str
    ts: float
    wa_id: str | None


@dataclass(frozen=True)
class PendingItem:
    id: int
    kind: str
    summary: str
    detail: str
    status: str
    created: float
    updated: float
    attempts: int = 0
    next_attempt: float | None = None


@dataclass(frozen=True)
class ToolRun:
    id: int
    user_msg: str
    raw_output: str
    final_reply: str
    exit_code: int
    duration_s: float
    status: str
    created_at: float


@dataclass(frozen=True)
class SuppressedEntry:
    id: int
    kind: str
    summary: str
    reason: str
    ts: float


def _message(row: sqlite3.Row) -> Message:
    return Message(
        int(row["id"]), str(row["role"]), str(row["text"]), float(row["ts"]), row["wa_id"]
    )


def _pending(row: sqlite3.Row) -> PendingItem:
    next_at = row["next_attempt"]
    return PendingItem(
        id=int(row["id"]),
        kind=str(row["kind"]),
        summary=str(row["summary"]),
        detail=str(row["detail"]),
        status=str(row["status"]),
        created=float(row["created"]),
        updated=float(row["updated"]),
        attempts=int(row["attempts"]),
        next_attempt=None if next_at is None else float(next_at),
    )


def _tool_run(row: sqlite3.Row) -> ToolRun:
    return ToolRun(
        int(row["id"]),
        str(row["user_msg"]),
        str(row["raw_output"]),
        str(row["final_reply"]),
        int(row["exit_code"]),
        float(row["duration_s"]),
        str(row["status"]),
        float(row["created_at"]),
    )


def _suppressed(row: sqlite3.Row) -> SuppressedEntry:
    return SuppressedEntry(
        int(row["id"]), str(row["kind"]), str(row["summary"]), str(row["reason"]), float(row["ts"])
    )


class Memory:
    """SQLite store. One connection guarded by a lock because HTTP is threaded."""

    def __init__(self, path: Path | str = DEFAULT_DB) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, timeout=5.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(pending_items)")}
        for col, ddl in (
            ("attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("next_attempt", "REAL"),
        ):
            if col not in cols:
                self._conn.execute(f"ALTER TABLE pending_items ADD COLUMN {col} {ddl}")

    def _rows(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def _write(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self._lock, self._conn:
            cursor = self._conn.execute(sql, params)
            return int(cursor.lastrowid or 0)

    def add_message(
        self, role: str, text: str, ts: float | None = None, wa_id: str | None = None
    ) -> int:
        return self._write(
            "INSERT INTO messages (ts, role, text, wa_id) VALUES (?, ?, ?, ?)",
            (time.time() if ts is None else ts, role, text, wa_id),
        )

    def recent_messages(self, limit: int = 12) -> list[Message]:
        rows = self._rows(
            "SELECT * FROM (SELECT * FROM messages ORDER BY ts DESC, id DESC LIMIT ?) "
            "ORDER BY ts ASC, id ASC",
            (limit,),
        )
        return [_message(row) for row in rows]

    def add_pending(
        self,
        kind: str,
        summary: str,
        detail: str,
        status: str,
        *,
        next_attempt: float | None = None,
    ) -> int:
        now = time.time()
        return self._write(
            "INSERT INTO pending_items "
            "(kind, summary, detail, status, created, updated, next_attempt) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (kind, summary, detail, status, now, now, next_attempt),
        )

    def claim_due_batched(self, now: float, cooldown_s: float) -> list[PendingItem]:
        """Move due batched items to 'sending' atomically to avoid duplicate flushes."""
        cutoff = now - cooldown_s
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT * FROM pending_items WHERE status = 'batched' AND created <= ? "
                "ORDER BY created ASC, id ASC",
                (cutoff,),
            ).fetchall()
            items = [_pending(row) for row in rows]
            for item in items:
                self._conn.execute(
                    "UPDATE pending_items SET status = 'sending', updated = ? WHERE id = ?",
                    (now, item.id),
                )
        return items

    def recover_stale_sending(self, now: float) -> int:
        """Return rows stranded in 'sending' to the queue.

        Only a flush claims 'sending' and only that flush clears it, so a crash
        between claim and mark hides the row from every later tick forever. At
        startup such a row can only be a leftover from a dead process.
        """
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE pending_items SET status = 'batched', updated = ? WHERE status = 'sending'",
                (now,),
            )
            return int(cursor.rowcount or 0)

    def due_retry_sends(self, now: float) -> list[PendingItem]:
        rows = self._rows(
            "SELECT * FROM pending_items WHERE status = 'retry_send' "
            "AND next_attempt IS NOT NULL AND next_attempt <= ? ORDER BY id ASC",
            (now,),
        )
        return [_pending(row) for row in rows]

    def schedule_retry(self, item_id: int, attempts: int, next_attempt: float) -> None:
        self._write(
            "UPDATE pending_items SET status = 'retry_send', attempts = ?, "
            "next_attempt = ?, updated = ? WHERE id = ?",
            (attempts, next_attempt, time.time(), item_id),
        )

    def latest_pending(self, statuses: Sequence[str]) -> PendingItem | None:
        if not statuses:
            return None
        marks = ",".join("?" for _ in statuses)
        rows = self._rows(
            f"SELECT * FROM pending_items WHERE status IN ({marks}) "
            "ORDER BY updated DESC, id DESC LIMIT 1",
            tuple(statuses),
        )
        return _pending(rows[0]) if rows else None

    def update_pending_status(self, item_id: int, status: str) -> None:
        self._write(
            "UPDATE pending_items SET status = ?, updated = ?, next_attempt = NULL WHERE id = ?",
            (status, time.time(), item_id),
        )

    def ignored_pending(self, kind: str, summary: str) -> bool:
        rows = self._rows(
            "SELECT 1 FROM pending_items "
            "WHERE kind = ? AND summary = ? AND status = 'ignored' LIMIT 1",
            (kind, summary),
        )
        return bool(rows)

    def add_suppressed(self, kind: str, summary: str, reason: str) -> int:
        return self._write(
            "INSERT INTO suppressed_log (kind, summary, reason, ts) VALUES (?, ?, ?, ?)",
            (kind, summary, reason, time.time()),
        )

    def list_pending(self, limit: int = 50) -> list[PendingItem]:
        rows = self._rows("SELECT * FROM pending_items ORDER BY id DESC LIMIT ?", (limit,))
        return [_pending(row) for row in rows]

    def list_suppressed(self, limit: int = 50) -> list[SuppressedEntry]:
        rows = self._rows("SELECT * FROM suppressed_log ORDER BY id DESC LIMIT ?", (limit,))
        return [_suppressed(row) for row in rows]

    def record_tool_run(
        self,
        user_msg: str,
        raw_output: str,
        final_reply: str,
        exit_code: int,
        duration_s: float,
        status: str,
    ) -> int:
        return self._write(
            "INSERT INTO tool_runs "
            "(user_msg, raw_output, final_reply, exit_code, duration_s, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_msg, raw_output, final_reply, exit_code, duration_s, status, time.time()),
        )

    def recent_tool_runs(self, limit: int = 5) -> list[ToolRun]:
        rows = self._rows(
            "SELECT * FROM tool_runs ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)
        )
        return [_tool_run(row) for row in rows]

    def latest_tool_run(self) -> ToolRun | None:
        rows = self.recent_tool_runs(1)
        return rows[0] if rows else None

    def get_meta(self, key: str) -> str | None:
        rows = self._rows("SELECT value FROM meta WHERE key = ?", (key,))
        return str(rows[0]["value"]) if rows else None

    def get_meta_float(self, key: str) -> float | None:
        value = self.get_meta(key)
        if value is None:
            return None
        try:
            return float(value)
        except ValueError as exc:
            raise ValueError(f"meta {key!r} is not a float: {value!r}") from exc

    def set_meta(self, key: str, value: str) -> None:
        self._write(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()
