"""Persistent quote IDs and per-message coordination."""

import asyncio
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path


class QuoteStore:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path)
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS quotes (
                original_message_id INTEGER PRIMARY KEY,
                original_channel_id INTEGER NOT NULL,
                quote_message_id INTEGER NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY,
                value INTEGER NOT NULL
            );
            """
        )

    def get(self, message_id):
        return self.connection.execute(
            "SELECT original_channel_id, quote_message_id FROM quotes "
            "WHERE original_message_id = ?", (message_id,)
        ).fetchone()

    def save(self, message_id, channel_id, quote_id):
        with self.connection:
            self.connection.execute(
                "INSERT INTO quotes VALUES (?, ?, ?) "
                "ON CONFLICT(original_message_id) DO UPDATE SET "
                "original_channel_id=excluded.original_channel_id, "
                "quote_message_id=excluded.quote_message_id",
                (message_id, channel_id, quote_id),
            )

    def import_quote(self, message_id, channel_id, quote_id):
        with self.connection:
            cursor = self.connection.execute(
                "INSERT OR IGNORE INTO quotes VALUES (?, ?, ?)",
                (message_id, channel_id, quote_id),
            )
        return cursor.rowcount == 1

    def remove(self, message_id):
        with self.connection:
            self.connection.execute(
                "DELETE FROM quotes WHERE original_message_id = ?", (message_id,)
            )

    def scan_cursor(self):
        row = self.connection.execute(
            "SELECT value FROM metadata WHERE key = 'scan_cursor'"
        ).fetchone()
        return row[0] if row else None

    def finish_scan(self, cursor):
        if cursor is None:
            return
        with self.connection:
            self.connection.execute(
                "INSERT INTO metadata VALUES ('scan_cursor', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (cursor,)
            )

    def close(self):
        self.connection.close()


class MessageLocks:
    """Keep the same lock alive until its final holder or waiter leaves."""

    def __init__(self):
        self.entries = {}

    @asynccontextmanager
    async def hold(self, message_id):
        lock, users = self.entries.get(message_id, (asyncio.Lock(), 0))
        self.entries[message_id] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            _, users = self.entries[message_id]
            if users == 1:
                del self.entries[message_id]
            else:
                self.entries[message_id] = (lock, users - 1)
