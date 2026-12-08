"""SQLite item store in the user directory. Deduplicates by normalized URL."""

from __future__ import annotations

import json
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
CREATE TABLE IF NOT EXISTS fetches (
    source_id TEXT NOT NULL,
    at TEXT NOT NULL,
    ok INTEGER NOT NULL,
    items INTEGER NOT NULL,
    new INTEGER NOT NULL,
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS fetches_source ON fetches(source_id, at);
CREATE TABLE IF NOT EXISTS judgments (
    item_id TEXT NOT NULL,
    question TEXT NOT NULL,
    qhash TEXT NOT NULL,
    answer TEXT NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY (item_id, question)
);
"""


COLUMNS = "id, source_id, url, title, summary, publisher, published, kind, private, text"


def _row(r) -> Item:
    return Item(id=r[0], source_id=r[1], url=r[2], title=r[3], summary=r[4], publisher=r[5],
                published=datetime.fromisoformat(r[6]) if r[6] else None,
                kind=r[7], private=bool(r[8]), text=r[9])


class Store:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(items)")}
        if "text" not in cols:
            self.db.execute("ALTER TABLE items ADD COLUMN text TEXT NOT NULL DEFAULT ''")
            self.db.commit()

    def close(self) -> None:
        self.db.close()

    def add(self, items: list[Item], now: datetime | None = None) -> int:
        """Insert new items; return how many were new."""
        now = now or datetime.now(UTC)
        before = self.db.total_changes
        self.db.executemany(
            "INSERT OR IGNORE INTO items "
            "(id, source_id, url, title, summary, publisher, published, kind, private, first_seen, text) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (i.id, i.source_id, i.url, i.title, i.summary, i.publisher,
                 i.published.astimezone(UTC).isoformat() if i.published else None,
                 i.kind, int(i.private), now.isoformat(), i.text)
                for i in items
            ],
        )
        new = self.db.total_changes - before
        # Keep the fullest text we have seen for an item.
        self.db.executemany(
            "UPDATE items SET text = ? WHERE id = ? AND length(text) < length(?)",
            [(i.text, i.id, i.text) for i in items if i.text],
        )
        self.db.commit()
        return new

    def recent(self, hours: float, now: datetime | None = None) -> list[Item]:
        """Items published (or, lacking a date, first seen) within the window."""
        now = now or datetime.now(UTC)
        cutoff = (now - timedelta(hours=hours)).astimezone(UTC)
        # Date-only sources (e.g. the Federal Register) publish at midnight; compare those by day.
        rows = self.db.execute(
            f"SELECT {COLUMNS} FROM items "
            "WHERE COALESCE(published, first_seen) >= ? "
            "   OR (published LIKE '%T00:00:00+00:00' AND substr(published, 1, 10) >= ?) "
            "ORDER BY COALESCE(published, first_seen) DESC",
            (cutoff.isoformat(), cutoff.date().isoformat()),
        ).fetchall()
        return [_row(r) for r in rows]

    def search(self, terms: list[str], limit: int = 20) -> list[Item]:
        """Items whose title or summary contain every term (case-insensitive), newest first."""
        terms = [t for t in terms if t]
        if not terms:
            return []
        where = " AND ".join("(title || ' ' || summary) LIKE ?" for _ in terms)
        rows = self.db.execute(
            f"SELECT {COLUMNS} FROM items WHERE {where} "
            "ORDER BY COALESCE(published, first_seen) DESC LIMIT ?",
            [f"%{t}%" for t in terms] + [limit],
        ).fetchall()
        return [_row(r) for r in rows]

    def count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM items").fetchone()[0]

    def known(self, ids: list[str]) -> set[str]:
        found: set[str] = set()
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            marks = ",".join("?" * len(chunk))
            found.update(r[0] for r in self.db.execute(f"SELECT id FROM items WHERE id IN ({marks})", chunk))
        return found

    def log_fetches(self, rows: list[tuple[str, bool, int, int, str]], at: datetime) -> None:
        """Record one fetch per source: (source_id, ok, items, new, error)."""
        self.db.executemany(
            "INSERT INTO fetches (source_id, at, ok, items, new, error) VALUES (?,?,?,?,?,?)",
            [(sid, at.isoformat(), int(ok), n, new, err) for sid, ok, n, new, err in rows],
        )
        self.db.commit()

    def health(self, runs: int = 5) -> dict[str, dict]:
        """Latest fetch per source plus how many of the last `runs` fetches failed."""
        out: dict[str, dict] = {}
        rows = self.db.execute(
            "SELECT source_id, at, ok, items, new, error FROM fetches ORDER BY source_id, at DESC"
        ).fetchall()
        for sid, at, ok, n, new, err in rows:
            h = out.setdefault(sid, {"at": at, "ok": bool(ok), "items": n, "new": new, "error": err,
                                     "recent": []})
            if len(h["recent"]) < runs:
                h["recent"].append(bool(ok))
        return out

    def judgments(self, ids: list[str]) -> dict[str, dict[str, tuple[str, dict]]]:
        """Stored classifier answers: {item_id: {question: (qhash, answer)}}."""
        out: dict[str, dict[str, tuple[str, dict]]] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            marks = ",".join("?" * len(chunk))
            for item_id, q, h, ans in self.db.execute(
                f"SELECT item_id, question, qhash, answer FROM judgments WHERE item_id IN ({marks})", chunk
            ):
                out.setdefault(item_id, {})[q] = (h, json.loads(ans))
        return out

    def save_judgments(self, rows: list[tuple[str, str, str, dict]], at: datetime | None = None) -> None:
        at = at or datetime.now(UTC)
        self.db.executemany(
            "INSERT OR REPLACE INTO judgments (item_id, question, qhash, answer, at) VALUES (?,?,?,?,?)",
            [(i, q, h, json.dumps(a), at.isoformat()) for i, q, h, a in rows],
        )
        self.db.commit()

    def daily_counts(self, days: int, now: datetime | None = None) -> dict[str, list[int]]:
        """Items per day for the last `days` days (oldest first), keyed by source."""
        now = now or datetime.now(UTC)
        start = (now - timedelta(days=days - 1)).date()
        day = "substr(COALESCE(published, first_seen), 1, 10)"
        rows = self.db.execute(
            f"SELECT source_id, {day}, COUNT(*) FROM items WHERE {day} >= ? GROUP BY 1, 2",
            (start.isoformat(),),
        ).fetchall()
        out: dict[str, list[int]] = {}
        for key, day, n in rows:
            idx = (datetime.fromisoformat(day).date() - start).days
            if 0 <= idx < days:
                out.setdefault(key, [0] * days)[idx] = n
        return out
