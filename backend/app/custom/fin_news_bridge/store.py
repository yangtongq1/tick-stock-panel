"""SQLite-backed storage for news pushed by fin-news-terminal."""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS news (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'flash',
    title TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'finance',
    sentiment TEXT NOT NULL DEFAULT 'neutral',
    importance INTEGER NOT NULL DEFAULT 0,
    related_stocks TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL DEFAULT '',
    fetched_at TEXT NOT NULL DEFAULT '',
    UNIQUE(source, source_id)
);
CREATE INDEX IF NOT EXISTS idx_fin_news_published ON news(published_at DESC);
CREATE INDEX IF NOT EXISTS idx_fin_news_category ON news(category);
CREATE INDEX IF NOT EXISTS idx_fin_news_sentiment ON news(sentiment);
"""


class FinNewsBridgeStore:
    def __init__(self, data_dir: Path) -> None:
        self.base = Path(data_dir) / "user_data" / "fin_news_bridge"
        self.base.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(str(self.base / "news.sqlite"), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            self.conn.executescript(_SCHEMA)
            self.conn.commit()

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    def upsert_many(self, items: list[dict]) -> int:
        now = datetime.now(UTC).isoformat()
        inserted = 0
        with self.lock:
            for item in items:
                related = ",".join(str(x) for x in item.get("related_stocks") or [])
                cur = self.conn.execute(
                    "INSERT OR IGNORE INTO news "
                    "(source, source_id, type, title, content, url, category, sentiment, "
                    "importance, related_stocks, published_at, fetched_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        item["source"],
                        item["source_id"],
                        item.get("type", "flash"),
                        item.get("title", ""),
                        item.get("content", ""),
                        item.get("url", ""),
                        item.get("category", "finance"),
                        item.get("sentiment", "neutral"),
                        int(item.get("importance", 0)),
                        related,
                        item.get("published_at", ""),
                        now,
                    ),
                )
                inserted += 1 if cur.rowcount == 1 else 0
            self.conn.commit()
        return inserted

    def query(
        self,
        *,
        category: str | None = None,
        source: str | None = None,
        sentiment: str | None = None,
        q: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[dict], int]:
        where: list[str] = []
        args: list[str | int] = []
        if category:
            where.append("category=?")
            args.append(category)
        if source:
            where.append("source=?")
            args.append(source)
        if sentiment:
            where.append("sentiment=?")
            args.append(sentiment)
        if q:
            where.append("(title LIKE ? OR content LIKE ?)")
            args.extend([f"%{q}%", f"%{q}%"])
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        with self.lock:
            total = self.conn.execute(f"SELECT COUNT(*) FROM news {clause}", args).fetchone()[0]
            rows = self.conn.execute(
                f"SELECT * FROM news {clause} ORDER BY published_at DESC, id DESC LIMIT ? OFFSET ?",
                [*args, limit, offset],
            ).fetchall()
        return [_row_to_dict(r) for r in rows], int(total)

    def sentiment(self, symbol: str, limit: int = 100) -> dict:
        sym = str(symbol)
        patterns = [
            f"{sym}",
            f"{sym},%",
            f"%,{sym},%",
            f"%,{sym}",
        ]
        where = "(" + " OR ".join(["related_stocks LIKE ?"] * len(patterns)) + ")"
        args = patterns
        with self.lock:
            counts = {key: 0 for key in ("positive", "negative", "neutral")}
            for sentiment in counts:
                counts[sentiment] = int(
                    self.conn.execute(
                        f"SELECT COUNT(*) FROM news WHERE {where} AND sentiment=?",
                        [*args, sentiment],
                    ).fetchone()[0]
                )
            rows = self.conn.execute(
                f"SELECT * FROM news WHERE {where} ORDER BY published_at DESC, id DESC LIMIT ?",
                [*args, limit],
            ).fetchall()
        return {
            "symbol": sym,
            "counts": counts,
            "items": [_row_to_dict(r) for r in rows],
        }


def _row_to_dict(row: sqlite3.Row) -> dict:
    data = dict(row)
    data["related_stocks"] = [
        item for item in (data.get("related_stocks") or "").split(",") if item
    ]
    return data

