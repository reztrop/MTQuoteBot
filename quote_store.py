"""Persistent quote IDs and per-message coordination."""

import asyncio
import secrets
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
        columns = {row[1] for row in self.connection.execute("PRAGMA table_info(quotes)")}
        with self.connection:
            if "voice_message_id" not in columns:
                self.connection.execute("ALTER TABLE quotes ADD COLUMN voice_message_id INTEGER")
            if "voice_nonce" not in columns:
                self.connection.execute("ALTER TABLE quotes ADD COLUMN voice_nonce TEXT")
            self.connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS voice_message_ids "
                "ON quotes(voice_message_id) WHERE voice_message_id IS NOT NULL"
            )

    def get(self, message_id):
        return self.connection.execute(
            "SELECT original_channel_id, quote_message_id FROM quotes "
            "WHERE original_message_id = ?", (message_id,)
        ).fetchone()

    def save(self, message_id, channel_id, quote_id):
        with self.connection:
            self.connection.execute(
                "INSERT INTO quotes (original_message_id, original_channel_id, quote_message_id) VALUES (?, ?, ?) "
                "ON CONFLICT(original_message_id) DO UPDATE SET "
                "original_channel_id=excluded.original_channel_id, "
                "voice_message_id=CASE WHEN quotes.quote_message_id=excluded.quote_message_id "
                "THEN quotes.voice_message_id ELSE NULL END, "
                "voice_nonce=CASE WHEN quotes.quote_message_id=excluded.quote_message_id "
                "THEN quotes.voice_nonce ELSE NULL END, "
                "quote_message_id=excluded.quote_message_id",
                (message_id, channel_id, quote_id),
            )

    def import_quote(self, message_id, channel_id, quote_id):
        with self.connection:
            cursor = self.connection.execute(
                "INSERT OR IGNORE INTO quotes (original_message_id, original_channel_id, quote_message_id) VALUES (?, ?, ?)",
                (message_id, channel_id, quote_id),
            )
        return cursor.rowcount == 1

    def voice_id(self, message_id):
        row = self.connection.execute(
            "SELECT voice_message_id FROM quotes WHERE original_message_id = ?", (message_id,)
        ).fetchone()
        return row[0] if row else None

    def voice_nonce(self, message_id):
        with self.connection:
            row = self.connection.execute(
                "SELECT voice_nonce FROM quotes WHERE original_message_id = ?", (message_id,)
            ).fetchone()
            if row is None:
                raise KeyError(message_id)
            value = row[0] or secrets.token_hex(12)
            self.connection.execute(
                "UPDATE quotes SET voice_nonce = ? WHERE original_message_id = ?", (value, message_id)
            )
        return value

    def set_voice(self, message_id, voice_id):
        with self.connection:
            result = self.connection.execute(
                "UPDATE quotes SET voice_message_id = ? WHERE original_message_id = ?", (voice_id, message_id)
            )
            if result.rowcount != 1:
                raise KeyError(message_id)

    def clear_voice(self, message_id):
        with self.connection:
            self.connection.execute(
                "UPDATE quotes SET voice_message_id = NULL, voice_nonce = NULL "
                "WHERE original_message_id = ?", (message_id,)
            )

    def records(self):
        return self.connection.execute(
            "SELECT original_message_id, original_channel_id, quote_message_id, voice_message_id FROM quotes"
        ).fetchall()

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
