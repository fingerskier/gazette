"""SQLite item store in the user directory. Deduplicates by normalized URL."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .models import Item

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    publisher TEXT NOT NULL,
    published TEXT,
    kind TEXT NOT NULL,
    private INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS items_seen ON items(first_seen);
CREATE INDEX IF NOT EXISTS items_published ON items(published);
"""


class Store:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def add(self, items: list[Item], now: datetime | None = None) -> int:
        """Insert new items; return how many were new."""
        now = now or datetime.now(UTC)
        before = self.db.total_changes
        self.db.executemany(
            "INSERT OR IGNORE INTO items VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                (i.id, i.source_id, i.url, i.title, i.summary, i.publisher,
                 i.published.astimezone(UTC).isoformat() if i.published else None,
                 i.kind, int(i.private), now.isoformat())
                for i in items
            ],
        )
        self.db.commit()
        return self.db.total_changes - before

    def recent(self, hours: float, now: datetime | None = None) -> list[Item]:
        """Items published (or, lacking a date, first seen) within the window."""
        now = now or datetime.now(UTC)
        cutoff = (now - timedelta(hours=hours)).astimezone(UTC)
        # Date-only sources (e.g. the Federal Register) publish at midnight; compare those by day.
        rows = self.db.execute(
            "SELECT id, source_id, url, title, summary, publisher, published, kind, private FROM items "
            "WHERE COALESCE(published, first_seen) >= ? "
            "   OR (published LIKE '%T00:00:00+00:00' AND substr(published, 1, 10) >= ?) "
            "ORDER BY COALESCE(published, first_seen) DESC",
            (cutoff.isoformat(), cutoff.date().isoformat()),
        ).fetchall()
        return [
            Item(id=r[0], source_id=r[1], url=r[2], title=r[3], summary=r[4], publisher=r[5],
                 published=datetime.fromisoformat(r[6]) if r[6] else None,
                 kind=r[7], private=bool(r[8]))
            for r in rows
        ]

    def count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM items").fetchone()[0]
