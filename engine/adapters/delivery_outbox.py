"""
Purpose: Persistent SQLite outbox: undelivered alerts survive a restart.
Version: v1 (2026-12-12) - first public release
Scope: PRODUCTION on one boat; offered as is - see the warning in README.md.
Architecture: rules engine (spec/Engine-Design.md).
Invocation: imported by the engine; run with python -m engine.
"""
from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

log = logging.getLogger("engine.outbox")

SCHEMA_VERSION = 1

_DDL = """
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id TEXT NOT NULL,
    rule TEXT NOT NULL,
    severity TEXT NOT NULL,
    message TEXT NOT NULL,
    channel TEXT NOT NULL,
    tier INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending', 'sending', 'sent', 'failed', 'acked', 'expired', 'cancelled')),
    created_at REAL NOT NULL,
    sent_at REAL,
    acked_at REAL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL,
    last_error TEXT,
    detail TEXT
);

CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox(status);
CREATE INDEX IF NOT EXISTS idx_outbox_alert ON outbox(alert_id);
CREATE INDEX IF NOT EXISTS idx_outbox_rule ON outbox(rule);

CREATE TABLE IF NOT EXISTS outbox_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


@dataclass
class OutboxRow:
    id: int
    alert_id: str
    rule: str
    severity: str
    message: str
    channel: str
    tier: int
    status: str
    created_at: float
    sent_at: float | None
    acked_at: float | None
    attempts: int
    next_retry_at: float | None
    last_error: str | None
    detail: str | None


class DeliveryOutbox:

    def __init__(self, path: str | Path = "var/delivery-outbox.sqlite",
                 clock: Callable[[], float] = time.time,
                 backoff_base: float = 10.0, backoff_max: float = 300.0,
                 max_attempts: int = 10):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.max_attempts = max_attempts
        self._conn = sqlite3.connect(str(self.path), isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()

    def _init_schema(self) -> None:
        cur = self._conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='outbox_meta'")
        if not cur.fetchone():
            cur.executescript(_DDL)
            cur.execute("INSERT INTO outbox_meta (key, value) VALUES ('schema_version', ?)",
                        (str(SCHEMA_VERSION),))
            log.info("outbox: schema v%d created at %s", SCHEMA_VERSION, self.path)

    def close(self) -> None:
        self._conn.close()

    def record_alert(self, alert_id: str, rule: str, severity: str, message: str,
                     channels: list[tuple[str, int]]) -> list[int]:
        now = self.clock()
        ids: list[int] = []
        for channel, tier in channels:
            cur = self._conn.execute(
                "INSERT INTO outbox (alert_id, rule, severity, message, channel, tier, status, "
                "created_at, next_retry_at) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (alert_id, rule, severity, message, channel, tier, now, now))
            ids.append(cur.lastrowid)
        return ids

    def mark_sending(self, row_id: int) -> None:
        self._conn.execute(
            "UPDATE outbox SET status='sending', attempts=attempts+1 WHERE id=?", (row_id,))

    def mark_sent(self, row_id: int) -> None:
        now = self.clock()
        self._conn.execute(
            "UPDATE outbox SET status='sent', sent_at=? WHERE id=?", (now, row_id))

    def mark_failed(self, row_id: int, error: str) -> None:
        now = self.clock()
        cur = self._conn.execute("SELECT attempts FROM outbox WHERE id=?", (row_id,))
        row = cur.fetchone()
        attempts = row[0] if row else 1
        if attempts >= self.max_attempts:
            self._conn.execute(
                "UPDATE outbox SET status='failed', last_error=? WHERE id=?", (error, row_id))
            return
        next_retry = now + min(self.backoff_max, self.backoff_base * 2 ** (attempts - 1))
        self._conn.execute(
            "UPDATE outbox SET status='pending', last_error=?, next_retry_at=? WHERE id=?",
            (error, next_retry, row_id))

    def mark_acked(self, alert_id: str) -> int:
        now = self.clock()
        cur = self._conn.execute(
            "UPDATE outbox SET status='acked', acked_at=? WHERE alert_id=? AND status IN ('pending', 'sending', 'sent')",
            (now, alert_id))
        return cur.rowcount

    def mark_cancelled(self, rule: str) -> int:
        cur = self._conn.execute(
            "UPDATE outbox SET status='cancelled' WHERE rule=? AND status='pending'", (rule,))
        return cur.rowcount

    def mark_expired(self, row_id: int) -> None:
        self._conn.execute("UPDATE outbox SET status='expired' WHERE id=?", (row_id,))

    def pending_deliveries(self, channel: str | None = None) -> list[OutboxRow]:
        now = self.clock()
        sql = ("SELECT id, alert_id, rule, severity, message, channel, tier, status, "
               "created_at, sent_at, acked_at, attempts, next_retry_at, last_error, detail "
               "FROM outbox WHERE status='pending' AND (next_retry_at IS NULL OR next_retry_at <= ?)")
        params: list = [now]
        if channel:
            sql += " AND channel=?"
            params.append(channel)
        sql += " ORDER BY tier ASC, created_at ASC"
        rows = self._conn.execute(sql, params).fetchall()
        return [OutboxRow(*r) for r in rows]

    def unacked_alerts(self, min_age_s: float) -> list[OutboxRow]:
        cutoff = self.clock() - min_age_s
        sql = ("SELECT id, alert_id, rule, severity, message, channel, tier, status, "
               "created_at, sent_at, acked_at, attempts, next_retry_at, last_error, detail "
               "FROM outbox WHERE status='sent' AND sent_at < ? "
               "ORDER BY tier ASC, created_at ASC")
        return [OutboxRow(*r) for r in self._conn.execute(sql, (cutoff,)).fetchall()]

    def alert_needs_escalation(self, alert_id: str, current_tier: int) -> bool:
        cur = self._conn.execute(
            "SELECT COUNT(*) FROM outbox WHERE alert_id=? AND tier<=? AND status='acked'",
            (alert_id, current_tier))
        return cur.fetchone()[0] == 0

    def stats(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) FROM outbox GROUP BY status").fetchall()
        return dict(rows)

    def recent(self, limit: int = 50) -> list[OutboxRow]:
        sql = ("SELECT id, alert_id, rule, severity, message, channel, tier, status, "
               "created_at, sent_at, acked_at, attempts, next_retry_at, last_error, detail "
               "FROM outbox ORDER BY created_at DESC LIMIT ?")
        return [OutboxRow(*r) for r in self._conn.execute(sql, (limit,)).fetchall()]

    def cleanup(self, max_age_days: int = 30) -> int:
        cutoff = self.clock() - max_age_days * 86400
        cur = self._conn.execute(
            "DELETE FROM outbox WHERE status IN ('sent', 'acked', 'cancelled', 'failed', 'expired') "
            "AND created_at < ?", (cutoff,))
        return cur.rowcount
