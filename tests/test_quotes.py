import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from quote_bot import QUOTE_EMOJI, QuoteBot, is_voice_message, native_card, original_ids, quote_embed
from quote_store import MessageLocks, QuoteStore


class StoreTests(unittest.TestCase):
    def test_saved_quotes_and_scan_cursor_survive_reopening(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "quotes.sqlite3"
            store = QuoteStore(path)
            store.save(1000, 100, 2000)
            store.finish_scan(2100)
            store.close()
            reopened = QuoteStore(path)
            self.assertEqual(reopened.get(1000), (100, 2000))
            self.assertEqual(reopened.scan_cursor(), 2100)
            reopened.close()

    def test_history_import_preserves_first_quote_and_supports_deletion(self):
        with tempfile.TemporaryDirectory() as directory:
            store = QuoteStore(Path(directory) / "quotes.sqlite3")
            self.assertTrue(store.import_quote(1000, 100, 2000))
            self.assertFalse(store.import_quote(1000, 100, 2001))
            self.assertEqual(store.get(1000), (100, 2000))
            store.remove(1000)
            self.assertIsNone(store.get(1000))
            store.close()


class LockTests(unittest.IsolatedAsyncioTestCase):
    async def test_waiters_share_lock_and_entries_are_released(self):
        locks = MessageLocks()
        active = 0
        peak = 0

        async def worker():
            nonlocal active, peak
            async with locks.hold(1):
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0)
                active -= 1

        await asyncio.gather(*(worker() for _ in range(40)))
        self.assertEqual(peak, 1)
        self.assertEqual(locks.entries, {})

    async def test_cancelled_waiter_keeps_holder_lock(self):
        locks = MessageLocks()

        async def waiter():
            async with locks.hold(1):
                self.fail("Cancelled waiter acquired the lock")

        async with locks.hold(1):
            task = asyncio.create_task(waiter())
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(locks.entries[1][1], 1)
        self.assertEqual(locks.entries, {})


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "quotes.sqlite3"
        self.bot = QuoteBot(QuoteStore(self.path))
        self.bot._connection.user = SimpleNamespace(id=999)
        self.bot.tracking_ready = True
        self.reaction = SimpleNamespace(emoji=QUOTE_EMOJI, count=3)
        self.original = SimpleNamespace(
            id=1000, content="A quote", attachments=[],
            flags=discord.MessageFlags(),
            author=SimpleNamespace(display_name="Example", display_avatar=SimpleNamespace(url="https://example.com/avatar.png")),
            jump_url="https://discord.com/channels/10/100/1000",
            reactions=[self.reaction],
        )
        self.original.channel = SimpleNamespace(id=100)
        self.source = SimpleNamespace(fetch_message=AsyncMock(return_value=self.original))
        self.quote = SimpleNamespace(id=2000, embeds=[discord.Embed(description="A quote")], attachments=[], edit=AsyncMock(), delete=AsyncMock())
        self.quotes = SimpleNamespace(
            guild=SimpleNamespace(id=10, filesize_limit=10 * 1024 * 1024),
            fetch_message=AsyncMock(return_value=self.quote),
            send=AsyncMock(return_value=self.quote),
        )
        self.bot.get_channel = Mock(return_value=self.source)
        self.bot.quote_channel = AsyncMock(return_value=self.quotes)

    async def asyncTearDown(self):
        await self.bot.close()
        self.directory.cleanup()

    async def test_simultaneous_reactions_create_one_quote(self):
        async def delayed_send(**kwargs):
            await asyncio.sleep(0)
            return self.quote

        self.quotes.send.side_effect = delayed_send
        await asyncio.gather(*(self.bot.sync_reaction(100, 1000, True) for _ in range(10)))
        self.quotes.send.assert_awaited_once()
        self.assertEqual(self.bot.store.get(1000), (100, 2000))
        self.assertEqual(self.bot.message_locks.entries, {})

    async def test_restarted_bot_updates_saved_quote_without_reposting(self):
        self.bot.store.save(1000, 100, 2000)
        self.bot.store.close()
        self.bot.store = QuoteStore(self.path)
        await self.bot.sync_reaction(100, 1000, True)
        self.quotes.send.assert_not_awaited()
        self.quote.edit.assert_awaited_once()

    async def test_reaction_removal_and_clear_update_footer_to_zero(self):
        self.bot.store.save(1000, 100, 2000)
        self.reaction.count = 2
        payload = SimpleNamespace(emoji=QUOTE_EMOJI, channel_id=100, message_id=1000)
        await self.bot.on_raw_reaction_remove(payload)
        self.assertEqual(self.quote.edit.call_args.kwargs["embed"].footer.text, "🟢 2 reactions")
        self.original.reactions = []
        await self.bot.on_raw_reaction_clear(payload)
        self.assertEqual(self.quote.edit.call_args.kwargs["embed"].footer.text, "🟢 0 reactions")
        self.assertEqual(self.bot.store.get(1000), (100, 2000))
        self.quotes.send.assert_not_awaited()

    async def test_removing_reactions_from_untracked_message_creates_nothing(self):
        await self.bot.sync_reaction(100, 1000, False)
        self.source.fetch_message.assert_not_awaited()
        self.quotes.send.assert_not_awaited()

    async def test_insufficient_reactions_create_nothing(self):
        self.reaction.count = 2
        await self.bot.sync_reaction(100, 1000, True)
        self.quotes.send.assert_not_awaited()
        self.assertIsNone(self.bot.store.get(1000))

    async def test_deleted_quote_can_be_recreated(self):
        self.bot.store.save(1000, 100, 2000)
        self.quotes.fetch_message.side_effect = discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Message")
        self.quotes.send.return_value = SimpleNamespace(id=2001)
        await self.bot.sync_reaction(100, 1000, True)
        self.quotes.send.assert_awaited_once()
        self.assertEqual(self.bot.store.get(1000), (100, 2001))

    async def test_inaccessible_quote_keeps_tracking_and_logs_error(self):
        self.bot.store.save(1000, 100, 2000)
        self.quotes.fetch_message.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Access")
        with self.assertLogs("quote_bot", level="ERROR"):
            await self.bot.sync_reaction(100, 1000, True)
        self.quotes.send.assert_not_awaited()
        self.assertEqual(self.bot.store.get(1000), (100, 2000))

    async def test_unrelated_reactions_are_ignored(self):
        self.bot.sync_reaction = AsyncMock()
        payload = SimpleNamespace(emoji="👍", user_id=100, channel_id=100, message_id=1000)
        await self.bot.on_raw_reaction_add(payload)
        await self.bot.on_raw_reaction_remove(payload)
        await self.bot.on_raw_reaction_clear_emoji(payload)
        self.bot.sync_reaction.assert_not_awaited()

    async def test_history_recovers_quotes_before_events_and_resumes_from_cursor(self):
        self.bot.tracking_ready = False
        self.bot.store.finish_scan(1500)
        historical = SimpleNamespace(
            id=2000, author=SimpleNamespace(id=999), content="",
            embeds=[quote_embed(self.original, 3)],
        )

        async def history(**kwargs):
            yield historical

        self.quotes.history = Mock(side_effect=history)
        await self.bot.sync_reaction(100, 1000, True)
        self.assertEqual(self.quotes.history.call_args.kwargs["after"].id, 1500)
        self.assertEqual(self.bot.store.scan_cursor(), 2000)
        self.assertEqual(self.bot.store.get(1000), (100, 2000))
        self.quotes.send.assert_not_awaited()
        self.quote.edit.assert_awaited_once()

    async def test_failed_history_import_blocks_creation_without_advancing_cursor(self):
        self.bot.tracking_ready = False
        self.bot.store.finish_scan(1500)
        self.bot.quote_channel.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Access")
        with self.assertLogs("quote_bot", level="ERROR"):
            await self.bot.sync_reaction(100, 1000, True)
        self.assertFalse(self.bot.tracking_ready)
        self.assertEqual(self.bot.store.scan_cursor(), 1500)
        self.quotes.send.assert_not_awaited()

    async def test_history_parser_rejects_other_bots_and_other_guilds(self):
        message = SimpleNamespace(author=SimpleNamespace(id=999), embeds=[quote_embed(self.original, 3)], content="")
        self.assertEqual(original_ids(message, 999, 10), (1000, 100))
        self.assertIsNone(original_ids(message, 123, 10))
        self.assertIsNone(original_ids(message, 999, 20))

    async def test_voice_and_long_attachment_content_fit_embed_limit(self):
        self.original.content = "a" * 4100
        self.original.flags = discord.MessageFlags(voice=True)
        embed = quote_embed(self.original, 3)
        self.assertEqual(len(embed.description), 4096)
        self.assertTrue(embed.description.startswith("🎙️ **Voice Message**"))



if __name__ == "__main__":
    unittest.main()
